"""Restart decisions in scripts/server-watchdog.sh.

The watchdog restarts lifeos-api only when it stays unresponsive: a failed
probe is retried before it counts, a server still starting up is left alone,
a restart needs consecutive failed checks, and while the host is under PSI
pressure it holds off longer instead of cold-starting under the same load.
These tests drive the script through stubbed curl, lsof, systemctl and
server.sh, and a fake /proc/pressure directory.
"""

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "server-watchdog.sh"

# curl answers from a queue of exit codes in $FAKE_CURL_RESULTS (one per call,
# last one repeats), recording each call.
CURL_SHIM = """#!/usr/bin/env bash
echo "curl $*" >> "$WATCHDOG_ACTIONS"
n=$(grep -c '^curl' "$WATCHDOG_ACTIONS")
IFS=, read -ra codes <<< "$FAKE_CURL_RESULTS"
idx=$(( n - 1 ))
[ "$idx" -ge "${#codes[@]}" ] && idx=$(( ${#codes[@]} - 1 ))
exit "${codes[$idx]}"
"""

LSOF_SHIM = """#!/usr/bin/env bash
echo 4242
"""

SYSTEMCTL_SHIM = """#!/usr/bin/env bash
if [ "$1" = "show" ]; then
    echo "${FAKE_ACTIVE_ENTER_MONOTONIC:-0}"
fi
exit 0
"""

SERVER_SH_SHIM = """#!/usr/bin/env bash
echo "server.sh $*" >> "$WATCHDOG_ACTIONS"
exit 0
"""

CALM = {"cpu": 5.0, "io": 3.0, "memory": 0.0}
HOST_UPTIME_S = 100_000  # a fake host clock, independent of the machine running the tests


@pytest.fixture
def sandbox(tmp_path):
    bin_dir = tmp_path / "bin"
    state_dir = tmp_path / "state"
    pressure_dir = tmp_path / "pressure"
    for d in (bin_dir, state_dir, pressure_dir):
        d.mkdir()
    for name, body in (("curl", CURL_SHIM), ("lsof", LSOF_SHIM), ("systemctl", SYSTEMCTL_SHIM)):
        p = bin_dir / name
        p.write_text(body)
        p.chmod(0o755)
    server_sh = tmp_path / "server.sh"
    server_sh.write_text(SERVER_SH_SHIM)
    server_sh.chmod(0o755)
    env_file = tmp_path / ".env"
    env_file.write_text("")  # no Telegram token: alerts are never sent
    actions = tmp_path / "actions.log"
    uptime_file = tmp_path / "uptime"

    class Sandbox:
        failures_file = state_dir / "server-watchdog-failures.count"
        log_file = state_dir / "server-watchdog.log"

        def tick(self, curl_results="0", *, pressure=None, started_s_ago=3600):
            actions.write_text("")
            for resource, value in (pressure or CALM).items():
                (pressure_dir / resource).write_text(
                    f"some avg10={value:.2f} avg60={value:.2f} avg300={value:.2f} total=1\n"
                    "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
                )
            uptime_file.write_text(f"{HOST_UPTIME_S}.00 1.00\n")
            entered_us = (HOST_UPTIME_S - started_s_ago) * 1_000_000
            env = {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "WATCHDOG_ACTIONS": str(actions),
                "FAKE_CURL_RESULTS": curl_results,
                "FAKE_ACTIVE_ENTER_MONOTONIC": str(entered_us),
                "LIFEOS_WATCHDOG_UPTIME_FILE": str(uptime_file),
                "ENV_FILE": str(env_file),
                "LIFEOS_WATCHDOG_STATE_DIR": str(state_dir),
                "LIFEOS_WATCHDOG_SERVER_SH": str(server_sh),
                "LIFEOS_WATCHDOG_PRESSURE_DIR": str(pressure_dir),
                "LIFEOS_WATCHDOG_RETRY_DELAY_S": "0",
            }
            result = subprocess.run(
                ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30
            )
            assert result.returncode == 0, result.stderr
            return actions.read_text().splitlines()

        def failures(self):
            return int(self.failures_file.read_text().strip()) if self.failures_file.exists() else 0

    return Sandbox()


def _restarts(actions):
    return [a for a in actions if a == "server.sh restart"]


def test_healthy_server_is_left_alone(sandbox):
    assert _restarts(sandbox.tick("0")) == []
    assert sandbox.failures() == 0


def test_a_slow_first_probe_that_answers_on_retry_is_not_a_failure(sandbox):
    actions = sandbox.tick("28,0")
    assert len([a for a in actions if a.startswith("curl")]) == 2
    assert _restarts(actions) == []
    assert sandbox.failures() == 0


def test_one_failed_check_does_not_restart(sandbox):
    assert _restarts(sandbox.tick("28")) == []
    assert sandbox.failures() == 1


def test_two_consecutive_failed_checks_restart(sandbox):
    sandbox.tick("28")
    assert _restarts(sandbox.tick("28")) == ["server.sh restart"]


def test_a_success_between_failures_resets_the_count(sandbox):
    sandbox.tick("28")
    sandbox.tick("0")
    assert _restarts(sandbox.tick("28")) == []
    assert sandbox.failures() == 1


def test_a_server_still_starting_up_is_not_counted_or_restarted(sandbox):
    for _ in range(3):
        assert _restarts(sandbox.tick("7", started_s_ago=120)) == []
    assert sandbox.failures() == 0
    assert "starting up" in sandbox.log_file.read_text()


@pytest.mark.parametrize(
    "pressure",
    [
        {"cpu": 55.0, "io": 3.0, "memory": 0.0},
        {"cpu": 5.0, "io": 57.7, "memory": 0.0},
        {"cpu": 5.0, "io": 3.0, "memory": 12.0},
    ],
    ids=["cpu", "io", "memory"],
)
def test_under_host_pressure_it_holds_off_until_the_longer_threshold(sandbox, pressure):
    for _ in range(5):
        assert _restarts(sandbox.tick("28", pressure=pressure)) == []
    assert "holding off restart" in sandbox.log_file.read_text()
    assert _restarts(sandbox.tick("28", pressure=pressure)) == ["server.sh restart"]


def test_without_psi_it_falls_back_to_the_plain_rule(sandbox, tmp_path):
    for f in (tmp_path / "pressure").iterdir():
        f.unlink()
    sandbox_pressure = {}
    sandbox.tick("28", pressure=sandbox_pressure)
    assert _restarts(sandbox.tick("28", pressure=sandbox_pressure)) == ["server.sh restart"]


def test_nothing_listening_still_runs_the_health_check(sandbox, tmp_path):
    (tmp_path / "bin" / "lsof").write_text("#!/usr/bin/env bash\nexit 1\n")
    actions = sandbox.tick("7")
    assert any(a.startswith("curl") for a in actions)
    assert sandbox.failures() == 1
