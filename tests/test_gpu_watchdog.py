"""Tests for the active-reclaim logic in scripts/gpu-watchdog.sh.

Beyond alerting on VRAM saturation, the watchdog has an active safety
valve: on sustained saturation it stops the local LLM service to release
VRAM + GPU queues, then restarts it once VRAM drains — a network wedge
that leaves GPU work hung near 100% VRAM would otherwise require a manual
reboot.

These tests drive the script through fake sysfs VRAM values and fake
systemctl/sudo/curl binaries, asserting the stop/start decisions without a GPU.
"""

import os
import subprocess
from pathlib import Path

import pytest

# Without this the whole module is deselected by the `unit and not slow` scope
# the pre-push hook runs, so the reclaim state machine would never be exercised
# automatically. These shell out to bash with stubbed binaries — no GPU, no
# network, ~1s for the module — so `unit` is the right home for them.
pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "gpu-watchdog.sh"

# Fake binaries the watchdog shells out to. Each appends its argv to
# $WATCHDOG_ACTIONS so tests can assert what was invoked.
SYSTEMCTL_SHIM = """#!/usr/bin/env bash
echo "systemctl $*" >> "$WATCHDOG_ACTIONS"
if [ "$1" = "is-active" ]; then
    [ "${FAKE_LLM_ACTIVE:-1}" = "1" ] && exit 0 || exit 3
fi
exit 0
"""

# ``sudo -n systemctl <verb> <svc>`` — records the wrapped command (minus -n)
# and returns FAKE_SUDO_RC (0 = allowlist present, non-zero = denied).
SUDO_SHIM = """#!/usr/bin/env bash
args=("$@")
[ "${args[0]:-}" = "-n" ] && args=("${args[@]:1}")
echo "sudo ${args[*]}" >> "$WATCHDOG_ACTIONS"
exit "${FAKE_SUDO_RC:-0}"
"""

CURL_SHIM = """#!/usr/bin/env bash
[ -n "${FAKE_CURL_FAIL:-}" ] && exit 22
echo "curl $*" >> "$WATCHDOG_ACTIONS"
exit 0
"""

# Empty per-PID breakdown — keeps the alert path off the real GPU during tests.
ROCM_SMI_SHIM = """#!/usr/bin/env bash
exit 0
"""


@pytest.fixture
def sandbox(tmp_path):
    """A scratch environment: fake VRAM sysfs, state dir, and recording shims."""
    state_dir = tmp_path / "state"
    card_dir = tmp_path / "card"
    bin_dir = tmp_path / "bin"
    for d in (state_dir, card_dir, bin_dir):
        d.mkdir()

    for name, body in (
        ("systemctl", SYSTEMCTL_SHIM),
        ("sudo", SUDO_SHIM),
        ("curl", CURL_SHIM),
        ("rocm-smi", ROCM_SMI_SHIM),
    ):
        p = bin_dir / name
        p.write_text(body)
        p.chmod(0o755)

    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=xtoken\nTELEGRAM_CHAT_ID=123\n")

    actions_file = tmp_path / "actions.log"

    class Sandbox:
        def __init__(self):
            self.state_dir = state_dir
            self.card_dir = card_dir
            self.actions_file = actions_file
            self.marker = state_dir / "gpu-watchdog-reclaimed.marker"
            self.strikes = state_dir / "gpu-watchdog-strikes.count"

        def tick(self, pct, *, fake_sudo_rc="0", fake_llm_active="1", extra_env=None):
            """Run one watchdog invocation at ``pct``% VRAM; return CompletedProcess."""
            (card_dir / "mem_info_vram_total").write_text("100")
            (card_dir / "mem_info_vram_used").write_text(str(pct))
            return self.tick_env(extra_env, fake_sudo_rc, fake_llm_active)

        def tick_env(self, extra_env=None, fake_sudo_rc="0", fake_llm_active="1"):
            env = {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "LIFEOS_VRAM_STATE_DIR": str(state_dir),
                "LIFEOS_VRAM_CARD_DIR": str(card_dir),
                "ENV_FILE": str(env_file),
                "LIFEOS_WATCHDOG_CURL": str(bin_dir / "curl"),
                "WATCHDOG_ACTIONS": str(actions_file),
                "FAKE_SUDO_RC": fake_sudo_rc,
                "FAKE_LLM_ACTIVE": fake_llm_active,
                # Alert threshold 80, hard-reclaim ceiling 90, restore < 50,
                # two strikes to act — keeps the arithmetic obvious in tests.
                "LIFEOS_VRAM_ALERT_PCT": "80",
                "LIFEOS_VRAM_RECLAIM_PCT": "90",
                "LIFEOS_VRAM_RESTART_PCT": "50",
                "LIFEOS_VRAM_RECLAIM_STRIKES": "2",
            }
            if extra_env:
                env.update(extra_env)
            return subprocess.run(
                ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30
            )

        def tick_pool(self, vram, gtt, *, mem_available=None, unified="1", extra_env=None):
            """Run one tick with explicit byte values; gtt is (used, total) or None."""
            (card_dir / "mem_info_vram_used").write_text(str(vram[0]))
            (card_dir / "mem_info_vram_total").write_text(str(vram[1]))
            if gtt:
                (card_dir / "mem_info_gtt_used").write_text(str(gtt[0]))
                (card_dir / "mem_info_gtt_total").write_text(str(gtt[1]))
            meminfo = state_dir.parent / "meminfo"
            meminfo.write_text(f"MemAvailable: {(200 * GIB if mem_available is None else mem_available) // 1024} kB\n")
            env = {"LIFEOS_MEMINFO_FILE": str(meminfo), "LIFEOS_GPU_UNIFIED_MEMORY": unified}
            env.update(extra_env or {})
            return self.tick_env(env)

        def actions(self):
            if not actions_file.exists():
                return []
            return actions_file.read_text().splitlines()

    return Sandbox()


def _stops(actions):
    return [a for a in actions if a == "sudo systemctl stop lifeos-llm.service"]


def _starts(actions):
    return [a for a in actions if a == "sudo systemctl start lifeos-llm.service"]


def test_single_saturated_tick_does_not_reclaim(sandbox):
    """One tick over the ceiling only arms a strike — it must not stop the LLM."""
    result = sandbox.tick(95)
    assert result.returncode == 0
    assert _stops(sandbox.actions()) == []
    assert sandbox.strikes.read_text().strip() == "1"
    assert not sandbox.marker.exists()


def test_two_consecutive_saturated_ticks_reclaim(sandbox):
    """The second consecutive over-ceiling tick stops the LLM and marks it."""
    sandbox.tick(95)
    result = sandbox.tick(96)
    assert result.returncode == 0
    assert len(_stops(sandbox.actions())) == 1
    assert sandbox.marker.exists()


def test_no_double_stop_while_marker_present(sandbox):
    """Once stopped, further saturated ticks must not re-stop the LLM."""
    sandbox.tick(95)
    sandbox.tick(96)  # stops here
    sandbox.tick(97)  # marker present — must not stop again
    assert len(_stops(sandbox.actions())) == 1


def test_restore_after_vram_drains(sandbox):
    """With the marker set, a tick below RESTART_PCT restarts the LLM."""
    sandbox.marker.write_text("")  # pretend a prior tick stopped it
    result = sandbox.tick(20)  # well below restore threshold
    assert result.returncode == 0
    assert len(_starts(sandbox.actions())) == 1
    assert not sandbox.marker.exists()


def test_marker_held_until_vram_drains(sandbox):
    """A tick still above RESTART_PCT must not restart yet (marker persists)."""
    sandbox.marker.write_text("")
    result = sandbox.tick(70)  # above restore threshold (50)
    assert result.returncode == 0
    assert _starts(sandbox.actions()) == []
    assert sandbox.marker.exists()


def test_below_ceiling_resets_strikes(sandbox):
    """A tick between the alert line and the ceiling clears the strike run."""
    sandbox.tick(95)  # strike 1
    result = sandbox.tick(85)  # saturated-alert band but below ceiling
    assert result.returncode == 0
    assert _stops(sandbox.actions()) == []
    assert not sandbox.strikes.exists()  # reset


def test_sudo_denied_degrades_to_alert_only(sandbox):
    """Without the passwordless allowlist, reclaim attempts but doesn't mark."""
    sandbox.tick(95, fake_sudo_rc="1")
    result = sandbox.tick(96, fake_sudo_rc="1")
    assert result.returncode == 0
    # It tried (sudo invoked) but the stop "failed", so no marker is written.
    assert len(_stops(sandbox.actions())) == 1
    assert not sandbox.marker.exists()


def test_reclaim_disabled_never_stops(sandbox):
    """LIFEOS_VRAM_RECLAIM_PCT above 100 disables active reclaim entirely."""
    env = {"LIFEOS_VRAM_RECLAIM_PCT": "101"}
    sandbox.tick(99, extra_env=env)
    result = sandbox.tick(99, extra_env=env)
    assert result.returncode == 0
    assert _stops(sandbox.actions()) == []


def test_llm_not_running_skips_reclaim(sandbox):
    """If the LLM service isn't active, there's nothing for this valve to free."""
    sandbox.tick(95, fake_llm_active="0")
    result = sandbox.tick(96, fake_llm_active="0")
    assert result.returncode == 0
    assert _stops(sandbox.actions()) == []
    assert not sandbox.marker.exists()


def test_alert_still_fires_at_saturation(sandbox):
    """Regression: the original Telegram alert path still runs below the ceiling."""
    result = sandbox.tick(85)  # above alert (80), below ceiling (90)
    assert result.returncode == 0
    assert any(a.startswith("curl ") for a in sandbox.actions())


JOURNALCTL_SHIM = """#!/usr/bin/env bash
cat "$FAKE_KERNEL_LOG"
"""


def _sdma_env(sandbox, tmp_path, kernel_log: str):
    bin_dir = tmp_path / "bin"
    shim = bin_dir / "journalctl"
    shim.write_text(JOURNALCTL_SHIM)
    shim.chmod(0o755)
    log = tmp_path / "kernel.log"
    log.write_text(kernel_log)
    proc_root = tmp_path / "proc"
    kfd = tmp_path / "kfd"
    for pid, cmd in (("3101", "/opt/bench/crispasr --model synthetic"), ("3300", "llama-server -m synthetic.gguf")):
        (proc_root / pid).mkdir(parents=True)
        (proc_root / pid / "cmdline").write_bytes(cmd.replace(" ", "\0").encode() + b"\0")
    for pid in ("3101", "3300"):
        (kfd / pid).mkdir(parents=True)
    return {
        "FAKE_KERNEL_LOG": str(log),
        "JOURNALCTL_CMD": str(shim),
        "LIFEOS_PROC_ROOT": str(proc_root),
        "LIFEOS_KFD_PROC_DIR": str(kfd),
    }


SDMA_LOG = (
    "kernel: amdgpu 0000:c5:00.0: No more SDMA queue to allocate (8 total queues)\n"
    "kernel: amdgpu: process pid 3101 DQM create queue type 1 failed. ret -12\n"
    "kernel: amdgpu 0000:c5:00.0: No more SDMA queue to allocate (8 total queues)\n"
    "kernel: amdgpu: process pid 3999 DQM create queue type 1 failed. ret -12\n"
)


def test_sdma_alert_names_refused_processes_and_current_holders(sandbox, tmp_path):
    result = sandbox.tick(10, extra_env=_sdma_env(sandbox, tmp_path, SDMA_LOG))
    assert result.returncode == 0, result.stderr
    sent = sandbox.actions_file.read_text()
    assert "2 occurrence(s)" in sent
    assert "pid 3101: `/opt/bench/crispasr --model synthetic`" in sent
    assert "pid 3999: `(exited)`" in sent
    assert "pid 3300: `llama-server -m synthetic.gguf`" in sent


def test_no_sdma_failure_sends_nothing(sandbox, tmp_path):
    result = sandbox.tick(10, extra_env=_sdma_env(sandbox, tmp_path, "kernel: nothing to see\n"))
    assert result.returncode == 0, result.stderr
    assert not [a for a in sandbox.actions() if a.startswith("curl")]


HANG_LOG = (
    "kernel: amdgpu 0000:c5:00.0: ring gfx_0.0.0 timeout, signaled seq=101, emitted seq=103\n"
    "kernel: amdgpu 0000:c5:00.0:  Process Xwayland pid 3961 thread Xwayland:cs0 pid 3981\n"
    "kernel: amdgpu 0000:c5:00.0: Starting gfx_0.0.0 ring reset\n"
    "kernel: amdgpu 0000:c5:00.0: MES failed to respond to msg=RESET\n"
    "kernel: amdgpu 0000:c5:00.0: GPU reset begin!. Source:  1\n"
    "kernel: amdgpu 0000:c5:00.0: VRAM is lost due to GPU reset!\n"
    "kernel: amdgpu 0000:c5:00.0: GPU reset begin!. Source:  3\n"
)


def test_gpu_hang_alerts_with_hung_process_resets_and_holders(sandbox, tmp_path):
    result = sandbox.tick(10, extra_env=_sdma_env(sandbox, tmp_path, HANG_LOG))
    assert result.returncode == 0, result.stderr
    sent = sandbox.actions_file.read_text()
    assert "LifeOS GPU Hang" in sent
    assert '"ring gfx_0.0.0 timeout" (2 line(s))' in sent
    assert "reset the GPU 2 time(s)" in sent
    assert "VRAM was lost" in sent
    assert "Process Xwayland pid 3961" in sent
    assert "pid 3300: `llama-server -m synthetic.gguf`" in sent
    assert "SDMA Queues Exhausted" not in sent


def test_gpu_hang_alert_respects_its_cooldown(sandbox, tmp_path):
    env = _sdma_env(sandbox, tmp_path, HANG_LOG)
    sandbox.tick(10, extra_env=env)
    sandbox.tick(10, extra_env=env)
    assert sandbox.actions_file.read_text().count("LifeOS GPU Hang") == 1


def test_quiet_kernel_log_sends_no_hang_alert(sandbox, tmp_path):
    sandbox.tick(10, extra_env=_sdma_env(sandbox, tmp_path, "kernel: all fine\n"))
    assert not sandbox.actions_file.exists() or "GPU Hang" not in sandbox.actions_file.read_text()


MES_ONLY_LOG = (
    "kernel: amdgpu 0000:c5:00.0: MES failed to respond to msg=REMOVE_QUEUE\n"
    "kernel: amdgpu 0000:c5:00.0: GPU reset begin!. Source:  3\n"
    "kernel: amdgpu: Failed to suspend process pid 3101\n"
    "kernel: amdgpu 0000:c5:00.0: VRAM is lost due to GPU reset!\n"
)


def test_mes_hang_without_named_job_still_alerts_and_names_stuck_processes(sandbox, tmp_path):
    result = sandbox.tick(10, extra_env=_sdma_env(sandbox, tmp_path, MES_ONLY_LOG))
    assert result.returncode == 0, result.stderr
    sent = sandbox.actions_file.read_text()
    assert '"MES failed to respond" (1 line(s))' in sent
    assert "pid 3101: `/opt/bench/crispasr --model synthetic`" in sent
    assert "VRAM was lost" in sent


def test_failed_hang_send_retries_on_next_tick(sandbox, tmp_path):
    env = _sdma_env(sandbox, tmp_path, MES_ONLY_LOG)
    sandbox.tick(10, extra_env={**env, "FAKE_CURL_FAIL": "1"})
    sandbox.tick(10, extra_env=env)
    assert sandbox.actions_file.read_text().count("LifeOS GPU Hang") == 1


GIB = 1024**3


def _telegram_texts(sandbox):
    return [a for a in sandbox.actions() if a.startswith("curl ")]


def test_gtt_pool_mostly_free_does_not_alert(sandbox):
    """Dedicated VRAM nearly full but the GTT pool mostly free: no alert, no strikes."""
    result = sandbox.tick_pool((int(0.9 * GIB), 1 * GIB), (30 * GIB, 96 * GIB))
    assert result.returncode == 0
    assert _telegram_texts(sandbox) == []
    assert _stops(sandbox.actions()) == []
    assert not sandbox.strikes.exists()


def test_gtt_pool_saturated_alerts_with_pool_numbers(sandbox):
    """Pool at/above the threshold alerts, worded as GPU memory with pool totals."""
    result = sandbox.tick_pool((1 * GIB, 1 * GIB), (80 * GIB, 96 * GIB))
    assert result.returncode == 0
    sent = "\n".join(sandbox.actions_file.read_text().splitlines())
    assert "GPU memory at 83% (81.0 / 97.0 GB)" in sent
    assert "VRAM" not in sent
    stamp = sandbox.state_dir / "gpu-watchdog-alert.stamp"
    assert stamp.exists()
    log = (sandbox.state_dir / "gpu-watchdog.log").read_text()
    assert "GPU memory SATURATED: 83% (81.0/97.0 GB)" in log


def test_gtt_pool_recovery_sends_payload_and_clears_stamp(sandbox):
    sandbox.tick_pool((1 * GIB, 1 * GIB), (80 * GIB, 96 * GIB))
    stamp = sandbox.state_dir / "gpu-watchdog-alert.stamp"
    assert stamp.exists()
    sandbox.actions_file.write_text("")
    result = sandbox.tick_pool((int(0.9 * GIB), 1 * GIB), (30 * GIB, 96 * GIB))
    assert result.returncode == 0
    sent = sandbox.actions_file.read_text()
    assert "LifeOS GPU Memory Recovered" in sent
    assert "GPU memory back to 31% (30.9 / 97.0 GB)." in sent
    assert not stamp.exists()


def test_shared_ram_exhaustion_alerts_even_with_gtt_free(sandbox):
    """60 GiB GTT used, lots of GTT free, but only 2 GiB of RAM left: the GPU cannot get it."""
    result = sandbox.tick_pool(
        (1 * GIB, 1 * GIB), (60 * GIB, 96 * GIB), mem_available=2 * GIB
    )
    assert result.returncode == 0
    assert "GPU memory at 96% (61.0 / 63.0 GB)" in sandbox.actions_file.read_text()


def test_discrete_gpu_with_gtt_files_alerts_on_full_vram(sandbox, tmp_path):
    """A discrete card also exposes idle GTT counters; they must not mask full VRAM."""
    topo = tmp_path / "topology" / "1"
    topo.mkdir(parents=True)
    (topo / "properties").write_text("cpu_cores_count 0\nsimd_count 96\nlocal_mem_size 25769803776\n")
    result = sandbox.tick_pool(
        (23 * GIB, 24 * GIB), (1 * GIB, 64 * GIB),
        unified="", extra_env={"LIFEOS_KFD_TOPOLOGY_DIR": str(tmp_path / "topology")},
    )
    assert result.returncode == 0
    assert "GPU memory at 95% (23.0 / 24.0 GB)" in sandbox.actions_file.read_text()


@pytest.mark.parametrize(
    "nodes",
    [
        ["cpu_cores_count 32\nsimd_count 0\nlocal_mem_size 0\n", "cpu_cores_count 0\nsimd_count 80\nlocal_mem_size 0\n"],
        ["cpu_cores_count 16\nsimd_count 80\nlocal_mem_size 1073741824\n"],
    ],
)
def test_apu_topology_counts_gtt(sandbox, tmp_path, nodes):
    for i, props in enumerate(nodes):
        node = tmp_path / "topology" / str(i)
        node.mkdir(parents=True)
        (node / "properties").write_text(props)
    result = sandbox.tick_pool(
        (int(0.9 * GIB), 1 * GIB), (30 * GIB, 96 * GIB),
        unified="", extra_env={"LIFEOS_KFD_TOPOLOGY_DIR": str(tmp_path / "topology")},
    )
    assert result.returncode == 0
    assert _telegram_texts(sandbox) == []


@pytest.mark.parametrize("bad", ["", "garbage", "18446744073709547520"])
def test_unreadable_gtt_skips_tick_without_state_change(sandbox, bad):
    sandbox.tick_pool((1 * GIB, 1 * GIB), (80 * GIB, 96 * GIB))
    stamp = sandbox.state_dir / "gpu-watchdog-alert.stamp"
    stamp.write_text("1")  # an old alert, which a recovery would clear
    sandbox.marker.write_text("")  # a reclaim, which a restore would clear
    sandbox.actions_file.write_text("")
    (sandbox.card_dir / "mem_info_gtt_used").write_text(bad)
    result = sandbox.tick_env({"LIFEOS_GPU_UNIFIED_MEMORY": "1"})
    assert result.returncode == 0
    assert stamp.exists()
    assert sandbox.marker.exists()
    assert sandbox.actions_file.read_text() == ""
    assert "skipping check" in (sandbox.state_dir / "gpu-watchdog.log").read_text() or "unreadable" in (
        sandbox.state_dir / "gpu-watchdog.log"
    ).read_text()


def test_used_above_total_skips_tick(sandbox):
    sandbox.tick_pool((1 * GIB, 1 * GIB), (80 * GIB, 96 * GIB))
    stamp = sandbox.state_dir / "gpu-watchdog-alert.stamp"
    stamp.write_text("1")
    sandbox.marker.write_text("")
    sandbox.actions_file.write_text("")
    result = sandbox.tick_pool((1 * GIB, 1 * GIB), (97 * GIB, 96 * GIB))
    assert result.returncode == 0
    assert stamp.exists() and sandbox.marker.exists()
    assert sandbox.actions_file.read_text() == ""


def test_missing_mem_available_on_apu_skips_tick(sandbox, tmp_path):
    sandbox.tick_pool((1 * GIB, 1 * GIB), (80 * GIB, 96 * GIB))
    stamp = sandbox.state_dir / "gpu-watchdog-alert.stamp"
    stamp.write_text("1")
    sandbox.actions_file.write_text("")
    empty = tmp_path / "empty-meminfo"
    empty.write_text("MemTotal: 1 kB\n")
    result = sandbox.tick_env({"LIFEOS_GPU_UNIFIED_MEMORY": "1", "LIFEOS_MEMINFO_FILE": str(empty)})
    assert result.returncode == 0
    assert stamp.exists()
    assert sandbox.actions_file.read_text() == ""
    assert "MemAvailable unreadable" in (sandbox.state_dir / "gpu-watchdog.log").read_text()


def test_exact_zero_mem_available_alerts(sandbox):
    result = sandbox.tick_pool((1 * GIB, 1 * GIB), (10 * GIB, 96 * GIB), mem_available=0)
    assert result.returncode == 0
    assert "GPU memory at 100%" in sandbox.actions_file.read_text()


@pytest.mark.parametrize("value", ["ON", "True", "YES"])
def test_override_from_env_file_and_case(sandbox, tmp_path, value):
    """The unit has no EnvironmentFile: the override is also read from .env."""
    env_file = tmp_path / "override.env"
    env_file.write_text(f"TELEGRAM_BOT_TOKEN=xtoken\nTELEGRAM_CHAT_ID=123\nLIFEOS_GPU_UNIFIED_MEMORY={value}\n")
    topo = tmp_path / "topology" / "1"
    topo.mkdir(parents=True)
    (topo / "properties").write_text("cpu_cores_count 0\nsimd_count 96\nlocal_mem_size 25769803776\n")
    result = sandbox.tick_pool(
        (int(0.9 * GIB), 1 * GIB), (30 * GIB, 96 * GIB), unified="",
        extra_env={"LIFEOS_KFD_TOPOLOGY_DIR": str(tmp_path / "topology")},
    )
    assert "GPU memory at" in sandbox.actions_file.read_text()  # discrete: VRAM 90% alerts
    sandbox.actions_file.write_text("")
    (sandbox.state_dir / "gpu-watchdog-alert.stamp").unlink()
    result = sandbox.tick_pool(
        (int(0.9 * GIB), 1 * GIB), (30 * GIB, 96 * GIB), unified="",
        extra_env={"LIFEOS_KFD_TOPOLOGY_DIR": str(tmp_path / "topology"), "ENV_FILE": str(env_file)},
    )
    assert result.returncode == 0
    assert _telegram_texts(sandbox) == []  # the .env override made it unified


def _pressure_tick(sandbox, gtt_used, mem_available):
    return sandbox.tick_pool(
        (1 * GIB, 1 * GIB), (gtt_used, 96 * GIB), mem_available=mem_available,
        extra_env={"LIFEOS_VRAM_RECLAIM_PCT": "90", "LIFEOS_VRAM_RESTART_PCT": "50"},
    )


def test_apu_restore_waits_for_memory_the_llm_held(sandbox):
    """CPU pressure keeps RAM scarce after the stop: no restart until it frees up."""
    # LLM holds 40 GiB; CPU work leaves 3 GiB available: 95% used.
    _pressure_tick(sandbox, 40 * GIB, 3 * GIB)
    _pressure_tick(sandbox, 40 * GIB, 3 * GIB)
    assert len(_stops(sandbox.actions())) == 1
    assert sandbox.marker.read_text().strip() == "41.0"
    # The LLM stopped: GTT drains, but CPU still holds the RAM (30 GiB avail).
    # 1 GiB used of 31 -> 3%, below the restart line, but 30 < 41 + 8.
    for _ in range(3):
        _pressure_tick(sandbox, 0, 30 * GIB)
    assert _starts(sandbox.actions()) == []
    assert sandbox.marker.exists()
    # Pressure gone: 60 GiB available >= 49.
    _pressure_tick(sandbox, 0, 60 * GIB)
    assert len(_starts(sandbox.actions())) == 1
    assert not sandbox.marker.exists()


def test_apu_restore_not_blocked_by_other_resident_gpu_user(sandbox):
    """Another model stays loaded after the stop: the restore needs only what the LLM freed."""
    extra = {"LIFEOS_VRAM_RECLAIM_PCT": "90", "LIFEOS_VRAM_RESTART_PCT": "70"}
    # LLM 30 GiB + another model 50 GiB in GTT, CPU work leaves 5 GiB: 95% used.
    for _ in range(2):
        sandbox.tick_pool((1 * GIB, 1 * GIB), (80 * GIB, 96 * GIB),
                          mem_available=5 * GIB, extra_env=extra)
    assert len(_stops(sandbox.actions())) == 1
    assert sandbox.marker.read_text().strip() == "81.0"
    # LLM stopped, the other model stays: 51 GiB used, 46 GiB of GTT free and
    # 60 GiB of RAM available -> 46 available, 53% used. The LLM freed 30 GiB,
    # so 30 + 8 = 38 <= 46: restart (the whole 81 GiB would never come free).
    sandbox.tick_pool((1 * GIB, 1 * GIB), (50 * GIB, 96 * GIB),
                      mem_available=60 * GIB, extra_env=extra)
    assert len(_starts(sandbox.actions())) == 1
    assert not sandbox.marker.exists()


def test_empty_marker_restores_on_percentage_alone(sandbox):
    sandbox.marker.write_text("")
    _pressure_tick(sandbox, 0, 30 * GIB)
    assert len(_starts(sandbox.actions())) == 1


def test_unreadable_vram_skips_tick(sandbox):
    (sandbox.card_dir / "mem_info_vram_total").write_text("100")
    (sandbox.card_dir / "mem_info_vram_used").write_text("nope")
    result = sandbox.tick_env()
    assert result.returncode == 0
    assert not sandbox.actions_file.exists() or sandbox.actions_file.read_text() == ""


def test_hang_alert_with_many_matching_lines_survives_sigpipe(sandbox, tmp_path):
    """Thousands of hang lines must not kill the script through head closing the pipe."""
    log = "".join(
        f"kernel: amdgpu 0000:c5:00.0: ring gfx_0.0.0 timeout, signaled seq={i}\n" for i in range(20000)
    )
    result = sandbox.tick(10, extra_env=_sdma_env(sandbox, tmp_path, log))
    assert result.returncode == 0, result.stderr
    assert '"ring gfx_0.0.0 timeout" (20000 line(s))' in sandbox.actions_file.read_text()


def test_alert_lists_top_consumers_from_drm_fdinfo(sandbox, tmp_path):
    """Vulkan users are invisible to rocm-smi; the alert reads DRM fdinfo instead.

    Two fds sharing one drm-client-id must count once, and vram + gtt are summed.
    """
    proc_root = tmp_path / "fakeproc"
    gib = 1024 * 1024  # KiB per GiB

    def fd(pid, name, client, vram, gtt):
        d = proc_root / pid / "fdinfo"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(
            f"pos:\t0\ndrm-driver:\tamdgpu\ndrm-client-id:\t{client}\n"
            f"drm-memory-vram:\t{vram} KiB\ndrm-memory-gtt:\t{gtt} KiB\n"
        )

    (proc_root / "100").mkdir(parents=True)
    (proc_root / "100" / "comm").write_text("small-proc\n")
    fd("100", "5", 7, 1 * gib, 0)
    (proc_root / "200").mkdir(parents=True)
    (proc_root / "200" / "comm").write_text("llama-server\n")
    fd("200", "5", 9, 0, 40 * gib)
    fd("200", "6", 9, 0, 40 * gib)  # same client id: must not double count
    fd("200", "7", 11, 10 * gib, 0)  # second client: adds 10 GB
    (proc_root / "300").mkdir(parents=True)  # no DRM fds
    (proc_root / "300" / "comm").write_text("bash\n")

    result = sandbox.tick(85, extra_env={"LIFEOS_PROC_ROOT": str(proc_root)})
    assert result.returncode == 0
    curl = sandbox.actions_file.read_text()  # the alert text spans several lines
    big = "PID 200 (llama-server): 50.0 GB"
    small = "PID 100 (small-proc): 1.0 GB"
    assert big in curl and small in curl
    assert curl.index(big) < curl.index(small)
    assert "PID 300" not in curl


def _fd(proc_root, pid, name, text, comm=b"proc\n"):
    d = proc_root / str(pid) / "fdinfo"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text)
    (proc_root / str(pid) / "comm").write_bytes(comm)


def _alert(sandbox, proc_root, extra=None):
    env = {"LIFEOS_PROC_ROOT": str(proc_root)}
    env.update(extra or {})
    assert sandbox.tick(85, extra_env=env).returncode == 0
    return sandbox.actions_file.read_text()


def test_shared_client_counts_for_lowest_pid_only(sandbox, tmp_path):
    root = tmp_path / "p1"
    body = "drm-pdev:\t0000:c5:00.0\ndrm-client-id:\t5\ndrm-memory-gtt:\t{} KiB\n"
    _fd(root, 50, "3", body.format(2 * 1024 * 1024), b"parent\n")
    _fd(root, 60, "3", body.format(2 * 1024 * 1024), b"child\n")  # inherited fd
    out = _alert(sandbox, root)
    assert "PID 50 (parent): 2.0 GB" in out
    assert "PID 60" not in out


def test_same_client_id_on_different_devices_are_distinct(sandbox, tmp_path):
    root = tmp_path / "p2"
    _fd(root, 50, "3", "drm-pdev:\tA\ndrm-client-id:\t5\ndrm-memory-gtt:\t1048576 KiB\n")
    _fd(root, 60, "3", "drm-pdev:\tB\ndrm-client-id:\t5\ndrm-memory-gtt:\t1048576 KiB\n")
    out = _alert(sandbox, root)
    assert "PID 50 (proc): 1.0 GB" in out and "PID 60 (proc): 1.0 GB" in out


def test_units_resident_preference_and_total_ignored(sandbox, tmp_path):
    root = tmp_path / "p3"
    # mixed units: 1 GiB vram (MiB) + 512 MiB gtt (bytes) = 1.5 GB
    _fd(root, 10, "3", "drm-client-id:\t1\ndrm-memory-vram:\t1024 MiB\ndrm-memory-gtt:\t536870912\n")
    # resident-only: 3 GiB
    _fd(root, 20, "3", "drm-client-id:\t2\ndrm-resident-gtt:\t3 GiB\n")
    # both keys: resident (2 GiB) wins over memory (9 GiB), total ignored (50 GiB)
    _fd(root, 30, "3", "drm-client-id:\t3\ndrm-resident-vram:\t2 GiB\ndrm-memory-vram:\t9 GiB\ndrm-total-vram:\t50 GiB\n")
    out = _alert(sandbox, root)
    assert out.index("PID 20 (proc): 3.0 GB") < out.index("PID 30 (proc): 2.0 GB") < out.index("PID 10 (proc): 1.5 GB")


def test_invalid_utf8_comm_does_not_empty_the_list(sandbox, tmp_path):
    root = tmp_path / "p4"
    _fd(root, 10, "3", "drm-client-id:\t1\ndrm-memory-gtt:\t1048576 KiB\n", comm=b"bad\xff\xfename\n")
    _fd(root, 20, "3", "drm-client-id:\t2\ndrm-memory-gtt:\t2097152 KiB\n", comm=b"good\n")
    out = _alert(sandbox, root)
    assert "PID 20 (good): 2.0 GB" in out and "PID 10 (bad" in out


def test_slow_drm_scan_times_out_and_falls_back_to_ps(sandbox, tmp_path):
    shim = tmp_path / "bin" / "python3"
    shim.write_text("#!/usr/bin/env bash\n[ \"$1\" = - ] && exec sleep 30\nexit 0\n")
    shim.chmod(0o755)
    out = _alert(sandbox, tmp_path / "p5", {"LIFEOS_DRM_SCAN_TIMEOUT": "1"})
    assert "RSS" in out
