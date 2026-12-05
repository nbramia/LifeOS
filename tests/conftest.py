"""
Pytest configuration and shared fixtures for LifeOS tests.

Test Categories:
- unit: Fast tests with no external dependencies (< 100ms each)
- slow: Tests requiring ChromaDB, sentence-transformers, or file watchers
- integration: Tests requiring running server or external APIs
- browser: Playwright browser tests
- requires_server: Tests requiring API server to be running

Run categories:
- pytest -m unit              # Fast unit tests only (~60s)
- pytest -m "not slow"        # Skip slow tests
- pytest -m "not integration" # Skip integration tests
- pytest -m browser           # Browser tests only
- pytest                      # All tests
- pytest -n auto              # Parallel execution (requires pytest-xdist)
"""
import gc
import os
import re
import shutil
import subprocess
import tempfile

import pytest
# pytest-playwright registers as a pytest plugin via entry_points, so it is
# already loaded for every pytest invocation in this venv regardless of
# marker selection -- this import adds no new cost. The module-scoped
# playwright/browser fixture overrides at the bottom of this file delegate
# to upstream's own bodies through it instead of copying them.
import pytest_playwright.pytest_playwright as _pw_plugin

# Lightweight (no chromadb/torch at module scope) -- used below to build
# _LIVE_VECTORSTORE_COLLECTIONS without hardcoding these as string literals.
from api.services.calendar_indexer import CALENDAR_COLLECTION
from api.services.person_indexer import PERSON_COLLECTION
from api.services.slack_indexer import SLACK_COLLECTION

# git exports GIT_DIR (absolute when the invoker is a linked worktree) to hook
# subprocesses — and the pre-push hook runs this suite. Tests that spawn `git`
# in tmp fixture repos would inherit it and silently operate on the REAL repo:
# committing fixture files onto real branches, flipping core.bare, rewriting
# user identity. Scrub before any test runs so fixture git calls always
# resolve via their own cwd.
for _var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
    os.environ.pop(_var, None)


def pytest_sessionfinish(session, exitstatus):
    """Remove runtime state created inside a verifier-owned source snapshot."""
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    hermetic = (
        not hasattr(session.config, "workerinput")
        and os.environ.get("PYTHONDONTWRITEBYTECODE") == "1"
        and "LIFEOS_PARALLEL_BROWSER_FREE" in os.environ
        and os.path.isabs(os.environ.get("LIFEOS_CHROMA_PATH", ""))
        and not os.path.lexists(os.path.join(project_root, ".git"))
    )
    if not hermetic:
        return
    for runtime_dir in ("data", "vault", "logs"):
        shutil.rmtree(os.path.join(project_root, runtime_dir), ignore_errors=True)


@pytest.fixture(scope="session")
def candidate_base_url():
    """Return the URL of the owned candidate, failing closed otherwise.

    Server-dependent tests opt into this fixture explicitly.  The runner
    supplies all three values below from the same sanitized candidate
    environment; checking the instance-only identity route prevents a stale
    production/other-worktree listener from satisfying a health check.  The
    token is compared in memory and never included in an assertion message.
    """
    import httpx

    raw_url = os.environ.get("LIFEOS_TEST_BASE_URL", "").strip()
    expected_candidate = os.environ.get("LIFEOS_TEST_CANDIDATE_ID", "").strip()
    expected_token = os.environ.get("LIFEOS_TEST_TOKEN", "").strip()
    assert raw_url and expected_candidate and expected_token, (
        "owned candidate environment is required: run through the candidate "
        "server.sh test-instance"
    )
    base_url = raw_url.rstrip("/")
    try:
        response = httpx.get(f"{base_url}/_test_instance/identity", timeout=5.0)
    except httpx.HTTPError as exc:
        pytest.fail(f"owned candidate identity is unreachable: {exc}")
    assert response.status_code == 200, (
        "owned candidate identity endpoint missing or wrong instance "
        f"(status {response.status_code})"
    )
    try:
        identity = response.json()
    except ValueError as exc:
        pytest.fail(f"owned candidate identity was not JSON: {exc}")
    assert identity.get("candidate_id") == expected_candidate, (
        "candidate identity does not match the runner's owned candidate"
    )
    assert identity.get("token") == expected_token, (
        "candidate ownership token does not match the runner's owned instance"
    )
    return base_url


# ---------------------------------------------------------------------------
# Force CPU-only embeddings under pytest.
#
# This host's iGPU has only 8 SDMA queues. `pytest -n auto` (see
# scripts/test.sh) spawns one worker process per core (16 here), and any
# worker that touches EmbeddingService would independently try to load the
# GPU model — several processes grabbing GPU compute queues at once is
# exactly the concurrency pattern that exhausted the queues and preceded the
# 2026-07-10 host freeze. Tests don't need GPU throughput, so hide the GPU
# unconditionally rather than relying on every future test to remember to.
#
# This MUST be a pytest_configure hook, not an autouse fixture. Fixtures run
# per-test, after collection — by which point pytest has already imported
# every test module (and conftest fixture module), and any of those imports
# could have already pulled in torch/ROCm, which reads these env vars once
# at process start and caches the visible-device list. pytest_configure runs
# immediately after conftest.py itself is imported but *before* pytest
# collects/imports any test module, so it's the latest point that's still
# early enough to change what torch sees.
#
# `scripts/test.sh` also exports these (defense in depth) so anything that
# runs outside pytest itself (e.g. a helper script test.sh shells out to)
# still gets a CPU-only embedding model.
def _force_cpu_embeddings_for_tests() -> None:
    for _var in ("HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES"):
        os.environ.setdefault(_var, "")


# Every Telegram send also appends to the operator's bot-notices log
# (api/services/bot_notices.py). Point it at a throwaway file for the whole
# session, subprocesses included, so no test writes to the real log.
def _isolate_bot_notice_log() -> None:
    os.environ["BOT_NOTICE_LOG"] = os.path.join(
        tempfile.mkdtemp(prefix="lifeos-test-bot-notices-"), "notices.jsonl"
    )


def pytest_configure(config):
    """Register custom markers."""
    _force_cpu_embeddings_for_tests()
    _isolate_bot_notice_log()
    config.addinivalue_line("markers", "unit: Fast unit tests")
    config.addinivalue_line("markers", "slow: Slow tests (ChromaDB, embeddings)")
    config.addinivalue_line("markers", "integration: Integration tests (server required)")
    config.addinivalue_line("markers", "browser: Browser tests using Playwright")
    config.addinivalue_line(
        "markers",
        "requires_server: Requires API server running. On a browser test this is "
        "what excludes it from the server-free set the pre-push hook runs.",
    )
    config.addinivalue_line("markers", "requires_db: Requires direct database access (may conflict with running server)")
    config.addinivalue_line(
        "markers",
        "allow_anthropic_api: Test is explicitly allowed to hit api.anthropic.com "
        "(used for the canary test that verifies the ban itself works).",
    )
    config.addinivalue_line(
        "markers",
        "allow_cli_spawn: Test is explicitly allowed to spawn the real "
        "`claude`/`codex` CLI (normally banned — see the CLI spawn guard).",
    )
    _install_anthropic_request_guard()
    _install_cli_spawn_guard()


# ---------------------------------------------------------------------------
# Unmarked-test guard
#
# The pre-push hook and scripts/test.sh both select tests by marker
# expression (`-m "unit and not slow"` / the negative filter). A test file
# that carries none of the recognized category markers is silently deselected
# from BOTH — it still collects and "exists", so nothing in CI or on push
# reports it as missing, and a regression guard living in that file can go
# unrun on push indefinitely without anyone noticing.
#
# tryfirst=True so this sees every collected item before pytest's own -m
# deselection hook removes anything — a brand-new unmarked file must fail
# collection even when the current invocation is filtering to `-m unit`.
# ---------------------------------------------------------------------------

_RECOGNIZED_TEST_MARKERS = ("unit", "browser", "integration", "slow", "requires_server")

# The actual hook implementation lives below, merged into the pre-existing
# pytest_collection_modifyitems (search "Parallel execution configuration") —
# a module can only bind one function under that name, so this can't be a
# second top-level def.


# ---------------------------------------------------------------------------
# Anthropic API call guard
#
# Bleeds happen when a test forgets to mock the LLM client and silently makes
# a real billed call. Guard installs a process-wide httpx transport hook that
# raises if any test attempts a request to api.anthropic.com (or the platform
# console). Tests can opt in to a real call with @pytest.mark.allow_anthropic_api
# — used for the deliberate canary that confirms the guard fires.
# ---------------------------------------------------------------------------

_ANTHROPIC_HOSTS = ("api.anthropic.com", "platform.claude.com")
_anthropic_guard_active = False


def _install_anthropic_request_guard() -> None:
    """Patch httpx so any request to Anthropic's API hosts raises during
    pytest collection. The patch is installed once and stays active for the
    full pytest run. Tests carrying `@pytest.mark.allow_anthropic_api`
    bypass the check.
    """
    global _anthropic_guard_active
    if _anthropic_guard_active:
        return
    import httpx

    original_send = httpx.Client.send
    original_async_send = httpx.AsyncClient.send

    def _is_allowed() -> bool:
        # Read the current test's request fixture indirectly via the pytest
        # node-tracking attribute set by `pytest_runtest_setup`.
        node = getattr(_install_anthropic_request_guard, "_current_node", None)
        if node is None:
            return False
        return node.get_closest_marker("allow_anthropic_api") is not None

    def _guard(request):
        host = (request.url.host or "").lower()
        for blocked in _ANTHROPIC_HOSTS:
            if host == blocked or host.endswith("." + blocked):
                if _is_allowed():
                    return
                raise RuntimeError(
                    f"Test attempted a real Anthropic API call to {request.url}. "
                    "Mock the LLM client (httpx.MockTransport, AsyncMock, etc.) "
                    "or mark the test @pytest.mark.allow_anthropic_api if a "
                    "real call is intended."
                )

    def patched_send(self, request, *args, **kwargs):
        _guard(request)
        return original_send(self, request, *args, **kwargs)

    async def patched_async_send(self, request, *args, **kwargs):
        _guard(request)
        return await original_async_send(self, request, *args, **kwargs)

    httpx.Client.send = patched_send
    httpx.AsyncClient.send = patched_async_send
    _anthropic_guard_active = True



# ---------------------------------------------------------------------------
# Agent CLI spawn guard + default-route isolation
# ---------------------------------------------------------------------------

_BANNED_CLI_BINARIES = frozenset({"claude", "codex"})
_cli_spawn_guard_active = False


def _banned_cli_name(args):
    if isinstance(args, (str, bytes, os.PathLike)):
        argv0 = args
    else:
        try:
            argv0 = next(iter(args))
        except (TypeError, StopIteration):
            return None
    if isinstance(argv0, bytes):
        argv0 = argv0.decode("utf-8", "replace")
    elif not isinstance(argv0, str):
        argv0 = str(argv0)
    name = os.path.basename(argv0.split()[0] if " " in argv0 else argv0)
    return name if name in _BANNED_CLI_BINARIES else None


def _install_cli_spawn_guard() -> None:
    global _cli_spawn_guard_active
    if _cli_spawn_guard_active:
        return
    import subprocess
    original_init = subprocess.Popen.__init__

    def patched_init(self, args, *rest, **kwargs):
        banned = _banned_cli_name(args)
        if banned is not None:
            node = getattr(_install_anthropic_request_guard, "_current_node", None)
            allowed = node is not None and node.get_closest_marker("allow_cli_spawn")
            if not allowed:
                raise RuntimeError(
                    f"Test attempted to spawn the real `{banned}` CLI: {args!r}. "
                    "Inject a fake spawn_fn / stub executor, or mark "
                    "@pytest.mark.allow_cli_spawn."
                )
        return original_init(self, args, *rest, **kwargs)

    subprocess.Popen.__init__ = patched_init
    _cli_spawn_guard_active = True


@pytest.fixture(autouse=True)
def _isolate_agent_default_route(monkeypatch):
    from config.settings import settings as _settings
    monkeypatch.setattr(_settings, "agent_default_route", "", raising=False)


# ---------------------------------------------------------------------------
# Git worktree hermeticity guard
#
# `git_worktree.ensure_worktree`/`finalize_worktree_session` run real `git`/
# `gh` subprocesses against whatever directory a dispatch/finalize path hands
# them. A test that drives `Worker._dispatch` (or calls these functions
# directly) with a path that resolves to a real checkout -- including one
# resolved indirectly, e.g. `directory_resolver.resolve_working_directory`
# mapping an ordinary-sounding task title to the operator's own `~/Code/...`
# tree -- runs those commands for real: creating sibling worktrees, checking
# out branches, and (via `finalize_worktree_session`) pushing and opening
# pull requests against the real repository. Every git/gh subprocess this
# module issues funnels through the single `_run()` seam (both the default
# local runner and any host-resolved ssh runner), so patching that one
# function -- when the runner it ends up using is the real local runner or a
# real ssh runner `make_ssh_runner` built, never a test's own canned-response
# stand-in -- makes every call path that could actually touch a real
# filesystem or network provably hermetic: cwd (and any absolute-path
# argument, for the handful of calls that carry the path in argv instead of
# cwd) must resolve under `tempfile.gettempdir()`, and a `git push`/`gh` call
# is additionally rejected outright unless the repo's configured `origin`
# remote is itself a local path under that same temp root. A call that
# supplies neither a cwd nor any absolute-path argument (only the unit tests
# exercising `_run`'s own timeout/OSError conversion call it that way) has
# nothing to check and is left alone -- no production call shape omits both.
# ---------------------------------------------------------------------------

def _is_hermetic_path(path: str) -> bool:
    """True when ``path`` resolves under the process's temp root -- the
    only place a test is ever allowed to point a real git/gh subprocess."""
    if not path:
        return False
    try:
        resolved = os.path.realpath(path)
    except (OSError, ValueError):
        return False
    temp_root = os.path.realpath(tempfile.gettempdir())
    return resolved == temp_root or resolved.startswith(temp_root + os.sep)


_SCP_LIKE_REMOTE_RE = re.compile(r"^[^/\s]+@[^/\s]+:")


def _is_local_hermetic_remote(url: str) -> bool:
    """True when a configured ``origin`` URL is a filesystem path under the
    temp root, never a network remote (``https://``, ``ssh://``, or the
    `user@host:path` scp shorthand all read as non-local)."""
    if not url or "://" in url or _SCP_LIKE_REMOTE_RE.match(url):
        return False
    return _is_hermetic_path(url)


def _read_remote_origin_url(cwd: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            cwd=cwd, capture_output=True, text=True, timeout=10,
        )
    except OSError:
        return None
    value = result.stdout.strip() if result.returncode == 0 else ""
    return value or None


def _assert_hermetic_git_worktree_call(cmd, cwd: str | None) -> None:
    candidates = [cwd] if cwd else []
    candidates.extend(arg for arg in cmd if isinstance(arg, str) and arg.startswith("/"))
    for candidate in candidates:
        if not _is_hermetic_path(candidate):
            raise RuntimeError(
                "Test issued a real git_worktree subprocess call outside a "
                f"temp directory: cmd={cmd!r} cwd={cwd!r} (path {candidate!r} "
                f"is not under {tempfile.gettempdir()!r}). Build the test "
                "against a real tmp_path git repo (see "
                "test_agent_worker_git_worktree.py's `_init_repo_with_origin`), "
                "or patch ensure_worktree/finalize_worktree_session/the "
                "resolved runner so no real git call reaches a real checkout."
            )
    if cwd and cmd and (cmd[0] == "gh" or (cmd[0] == "git" and "push" in cmd)):
        origin = _read_remote_origin_url(cwd)
        if origin and not _is_local_hermetic_remote(origin):
            raise RuntimeError(
                f"Test issued `{' '.join(str(c) for c in cmd)}` in {cwd!r} "
                f"against a non-local remote {origin!r}. The repo's `origin` "
                "must point at a local bare repo under a temp directory, "
                "never a real remote."
            )


@pytest.fixture(autouse=True)
def _guard_git_worktree_hermeticity(monkeypatch):
    """Make every `git`/`gh` subprocess `git_worktree.py` issues fail loudly
    when it isn't confined to a temp directory -- see the module comment
    above.

    Only enforced when the runner `_run()` ends up using is the real one
    (the unpatched `_local_runner`, or a closure `make_ssh_runner` actually
    built) -- a handful of tests inject their own canned-response `runner`
    that never calls a real subprocess at all (e.g.
    `test_pull_request_state_uses_injected_remote_runner`'s fake, keyed
    purely on argv), and a real subprocess call that a test has separately
    neutralized (`monkeypatch.setattr(git_worktree, "_local_runner", ...)`,
    or patching `git_worktree.subprocess.run` itself, as the ssh-argv
    construction tests do) is left to that test's own arrangement -- this
    guard only has real filesystem/network side effects to prevent in the
    first place when the real runner is the one about to run.
    """
    from api.services.agent_worker import git_worktree

    real_local_runner = git_worktree._local_runner
    original_make_ssh_runner = git_worktree.make_ssh_runner
    original_run = git_worktree._run

    def tagged_make_ssh_runner(target, *, connect_timeout=None):
        real_runner = original_make_ssh_runner(target, connect_timeout=connect_timeout)
        real_runner._lifeos_real_git_worktree_runner = True
        return real_runner

    def guarded_run(cmd, *, cwd=None, timeout=git_worktree.DEFAULT_TIMEOUT, runner=None, input=None):
        effective_runner = runner if runner is not None else git_worktree._local_runner
        is_real_runner = (
            effective_runner is real_local_runner
            or getattr(effective_runner, "_lifeos_real_git_worktree_runner", False)
        )
        if is_real_runner:
            _assert_hermetic_git_worktree_call(cmd, cwd)
        return original_run(cmd, cwd=cwd, timeout=timeout, runner=runner, input=input)

    monkeypatch.setattr(git_worktree, "make_ssh_runner", tagged_make_ssh_runner)
    monkeypatch.setattr(git_worktree, "_run", guarded_run)


# ---------------------------------------------------------------------------
# directory_resolver gh hermeticity guard
#
# `directory_resolver.py`'s `_resolve_github_owner`, `_github_repos`, and
# `ensure_cloned` all funnel their real `gh` subprocess call through the
# single `_run_gh` seam. A test that exercises any of these without mocking
# anything gh-related would otherwise hit the real `gh` binary — on a
# developer machine with `gh` authenticated (as this box's `gh auth status`
# shows), that means a real `gh api user`/`gh repo list` network call, and
# `gh repo clone` writing a real repository into whatever directory the test
# happened to resolve. On GitHub Actions this is just as real a risk: `gh`
# is commonly pre-authenticated there via `GITHUB_TOKEN`, so the same test
# could reach the network or clone onto the runner instead of failing
# closed the way an unauthenticated `gh` would.
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _guard_directory_resolver_gh_hermeticity(monkeypatch):
    """Make `directory_resolver._run_gh` raise before any real `gh`
    subprocess call — unless a test has already neutralized it itself by
    replacing `directory_resolver.subprocess.run` (the same escape hatch
    the git-worktree guard above grants for `git_worktree.subprocess.run`).

    Every caller of `_run_gh` already wraps it in a broad `except
    Exception: return []/""/False` (its documented no-gh-available
    fallback), so a test that mocks nothing sees exactly the same
    "gh unavailable" behavior an unauthenticated CI runner would produce —
    not a real network call or a real `gh repo clone`. A test that wants to
    observe the raise directly calls `directory_resolver._run_gh(...)`
    itself (see `tests/test_directory_resolver_gh_hermetic_guard.py`).
    """
    from api.services import directory_resolver

    real_subprocess_run = subprocess.run
    original_run_gh = directory_resolver._run_gh

    def guarded_run_gh(cmd, *, timeout):
        if directory_resolver.subprocess.run is real_subprocess_run:
            raise RuntimeError(
                "Test issued a real gh subprocess call — mock "
                "directory_resolver._github_repos / _resolve_github_owner / "
                "ensure_cloned, or patch directory_resolver.subprocess.run, "
                "instead of letting a unit test reach real gh."
            )
        return original_run_gh(cmd, timeout=timeout)

    monkeypatch.setattr(directory_resolver, "_run_gh", guarded_run_gh)


def pytest_runtest_setup(item):
    """Hand the active test item to the guard so it can check markers."""
    _install_anthropic_request_guard._current_node = item


@pytest.fixture(scope="session")
def server_available(candidate_base_url):
    """Require the active test to use the owned candidate instance."""
    # ``candidate_base_url`` performs the identity check and fails closed for
    # a missing, stale, or wrong listener; never silently probe production.
    return bool(candidate_base_url)


def establish_interaction_schema() -> None:
    """Create the ``interactions`` table the ``db_available`` probe reads.

    ``get_interaction_db_path()`` resolves inside the candidate's own data
    directory, which holds no schema until something constructs the default
    ``InteractionStore``. A module that needs the table establishes it here
    so its outcomes do not depend on which other modules the run selected;
    ``CREATE TABLE IF NOT EXISTS`` makes the call a no-op against a database
    that already has it.

    Every failure is swallowed on purpose. The genuine preconditions this
    cannot satisfy -- a running server holding the write lock, an
    unresolvable path -- belong to ``db_available``'s probe and must reach
    ``require_db``'s skip rather than error the fixture that called this.
    """
    try:
        from api.services.interaction_store import InteractionStore, get_interaction_db_path

        InteractionStore(db_path=get_interaction_db_path(), strict=False)
    except Exception:
        pass


def interaction_db_readable() -> bool:
    """Report whether the ``interactions`` table can be read right now."""
    import sqlite3
    try:
        from api.services.interaction_store import get_interaction_db_path
        db_path = get_interaction_db_path()
        conn = sqlite3.connect(db_path, timeout=1.0)
        # Try to execute a simple query to check for lock
        conn.execute("SELECT 1 FROM interactions LIMIT 1")
        conn.close()
        return True
    except sqlite3.OperationalError:
        return False
    except Exception:
        return False


def runtime_databases_populated() -> bool:
    """Report whether the runtime databases hold records to verify.

    Tests that check the correctness of a developer's own indexed data need
    records, not merely a schema. Each database is opened read-only so a
    probe never creates or migrates one.
    """
    import sqlite3
    try:
        from api.services.interaction_store import get_interaction_db_path
        from api.services.person_entity import PersonEntityStore

        probes = (
            (get_interaction_db_path(), "interactions"),
            (str(PersonEntityStore.CRM_DB_PATH), "person_entities"),
        )
    except Exception:
        return False
    for db_path, table in probes:
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
            try:
                if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None:
                    return False
            finally:
                conn.close()
        except Exception:
            return False
    return True


@pytest.fixture(scope="module")
def interaction_schema():
    """Establish this module's own ``interactions``-table prerequisite.

    Module-scoped so it is set up before the function-scoped probe that
    reads the table. ``_isolate_integration_persistent_stores`` leaves the
    default store path alone for every ``require_db`` user, so the path this
    resolves once per module is the one each of that module's tests sees.
    """
    establish_interaction_schema()


@pytest.fixture
def db_available():
    """
    Check if the interactions database is available for direct access.

    When the server is running, it may hold a lock on the SQLite database,
    preventing tests from accessing it directly. This fixture detects that
    situation and allows tests to skip gracefully.

    Must be function-scoped, not session-scoped: `get_interaction_db_path()`
    resolves through `settings.chroma_path`, which
    `_isolate_integration_persistent_stores` (autouse, function-scoped)
    redirects to a fresh per-test path for every `integration`-marked test.
    A session-scoped probe would run once, against whichever path was live
    for the first test that ever requested it, and then be reused as a
    stale answer for every other test's own (differently redirected) path —
    autouse fixtures of the same scope are set up before an explicitly
    requested one, so a function-scoped probe here observes the same
    redirected path the test body itself will use.
    """
    return interaction_db_readable()


@pytest.fixture(autouse=False)
def require_db(interaction_schema, db_available):
    """Skip test if database is not available (e.g., locked by running server)."""
    if not db_available:
        pytest.skip("Database is locked (server may be running). Stop server to run these tests.")


@pytest.fixture
def require_populated_db(require_db):
    """Skip test if the runtime databases hold no records to verify."""
    if not runtime_databases_populated():
        pytest.skip("Runtime databases hold no records. These tests verify an indexed install.")


@pytest.fixture(scope="session")
def test_vault_path(tmp_path_factory):
    """
    Create a temporary vault directory for tests.

    Session-scoped to avoid recreating for every test.
    """
    vault = tmp_path_factory.mktemp("test_vault")
    # Create standard folders
    (vault / "Granola").mkdir()
    (vault / "Work").mkdir()
    (vault / "Personal").mkdir()
    return vault


@pytest.fixture(scope="session")
def test_data_path(tmp_path_factory):
    """
    Create a temporary data directory for ChromaDB and SQLite.

    Session-scoped to share across tests that need persistence.
    """
    return tmp_path_factory.mktemp("test_data")


@pytest.fixture(scope="function")
def mock_settings(test_vault_path, test_data_path, monkeypatch):
    """
    Mock settings for testing.

    Uses temporary paths to avoid affecting real data.
    """
    from config.settings import Settings

    mock = Settings(
        vault_path=test_vault_path,
        chroma_path=test_data_path / "chromadb",
        local_llm_url="http://localhost:8080",
    )

    # Patch the global settings
    monkeypatch.setattr("config.settings.settings", mock)
    return mock


@pytest.fixture(autouse=True)
def _isolate_vault_indexer_stores(tmp_path, monkeypatch):
    """Stop tests from wiping the production vault index.

    ``IndexerService.index_all()`` treats every path in its state file that is
    absent from the current vault as "deleted" and purges it from the Chroma +
    BM25 stores. Tests (test_people, test_integration, test_indexer) build a
    tiny tmp vault and call ``index_all()``; with the real stores attached that
    purge deletes every production note from the ``lifeos_vault`` collection and
    ``data/bm25_index.db``, then rewrites ``data/vault_index_state.json`` with
    the tmp paths. This silently destroyed the live vault index on every test
    run. Redirect the indexer's three stores to throwaway, per-test locations so
    no test can touch production data. The indexer's own ``vector_store`` /
    ``bm25_index`` are reused for the post-index search assertions, so the tests
    stay self-consistent and green.
    """
    import re

    import api.services.indexer as indexer_mod
    from api.services.bm25_index import BM25Index
    from api.services.vectorstore import VectorStore

    monkeypatch.setattr(
        indexer_mod.IndexerService,
        "INDEX_STATE_FILE",
        str(tmp_path / "vault_index_state.json"),
    )

    bm25_db = str(tmp_path / "bm25_index.db")
    monkeypatch.setattr(
        indexer_mod, "BM25Index", lambda *a, **k: BM25Index(db_path=bm25_db)
    )

    from api.services import vault_index_lock, vault_tag_store as tag_store_mod

    monkeypatch.setattr(vault_index_lock, "VAULT_INDEX_LOCK_PATH", tmp_path / "vault_index.lock")

    tags_db = str(tmp_path / "vault_tags.db")
    monkeypatch.setattr(
        tag_store_mod, "get_vault_tags_db_path", lambda *args, **kwargs: tags_db
    )

    collection = "test_vault_" + re.sub(r"[^A-Za-z0-9]", "_", tmp_path.name)[:400]
    created: list = []

    def _isolated_vector_store(*args, **kwargs):
        kwargs["collection_name"] = collection
        store = VectorStore(*args, **kwargs)
        created.append(store)
        return store

    monkeypatch.setattr(indexer_mod, "VectorStore", _isolated_vector_store)

    yield

    # Drop the throwaway collection from the ChromaDB server (best effort).
    if created:
        try:
            created[0]._client.delete_collection(collection)
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _isolate_slow_crm_schema(request, tmp_path, monkeypatch):
    """Give real slow indexer cases a complete per-test CRM schema."""
    if request.node.get_closest_marker("slow") is None:
        yield
        return

    from api.services.person_entity import PersonEntityStore
    from api.services.interaction_store import InteractionStore, get_interaction_db_path
    from api.services.source_entity import SourceEntityStore
    import api.services.task_manager as task_manager_mod
    from api.utils import db_paths

    crm_path = tmp_path / "crm.db"
    # SourceEntityStore resolves its default path through settings rather
    # than PersonEntityStore.CRM_DB_PATH. Keep both existing schemas in the
    # same owned database if a slow path constructs either default store.
    monkeypatch.setattr(db_paths.settings, "chroma_path", tmp_path / "chromadb")
    monkeypatch.setattr(PersonEntityStore, "CRM_DB_PATH", crm_path)
    monkeypatch.setattr(task_manager_mod, "DEFAULT_INDEX_PATH", tmp_path / "task_index.json")
    monkeypatch.setattr(task_manager_mod, "_task_manager", None)
    SourceEntityStore(db_path=str(crm_path))
    InteractionStore(db_path=get_interaction_db_path(), strict=False)
    yield


@pytest.fixture(autouse=True)
def _isolate_integration_persistent_stores(request, tmp_path, monkeypatch):
    """Keep integration defaults out of the candidate source snapshot."""
    if request.node.get_closest_marker("integration") is None:
        yield
        return
    if "require_db" in request.fixturenames:
        # These tests are explicitly designed to read the real,
        # developer-supplied interactions/CRM database -- require_db's own
        # skip-if-unavailable mechanism already gates them, so redirecting
        # the default store path here as well would make them permanently
        # unable to see real data in any context, defeating their
        # documented purpose of verifying it.
        yield
        return

    import api.services.person_entity as person_entity_mod
    import api.services.link_override as link_override_mod
    import api.services.sync_health as sync_health_mod
    from api.utils import db_paths

    # CRM routes use PersonEntityStore's static default, while source-entity
    # paths resolve from chroma_path.  Sync health has its own static SQLite
    # path.  Redirect only those demonstrated write defaults to this test's
    # pytest-owned directory; explicit test paths and skip conditions remain
    # unchanged.
    runtime_data = tmp_path / "runtime"
    runtime_data.mkdir()
    monkeypatch.setattr(db_paths.settings, "chroma_path", runtime_data / "chromadb")
    monkeypatch.setattr(person_entity_mod.PersonEntityStore, "CRM_DB_PATH", runtime_data / "crm.db")
    monkeypatch.setattr(person_entity_mod, "_entity_store", None)
    monkeypatch.setattr(
        link_override_mod,
        "_link_override_store",
        link_override_mod.LinkOverrideStore(runtime_data / "crm.db"),
    )
    monkeypatch.setattr(sync_health_mod, "SYNC_HEALTH_DB_PATH", runtime_data / "sync_health.db")
    yield


@pytest.fixture(autouse=True)
def _isolate_default_crm_db_path(request, tmp_path, monkeypatch):
    """Redirect a default-constructed ``RelationshipStore``'s database path
    to a path owned by this test.

    ``RelationshipStore.__init__`` falls back to ``get_crm_db_path()`` when
    no ``db_path`` is given, and ``_init_db()`` connects to that path
    (creating the file) before issuing ``CREATE TABLE IF NOT EXISTS`` -- a
    concurrent process connecting to the same file inside that window sees
    an empty database and raises
    ``sqlite3.OperationalError: no such table: relationships``. Every test
    that skips this fixture resolves the same shared path, since
    ``get_crm_db_path()`` derives from ``settings.chroma_path``. Rebinding
    ``db_paths``'s own ``settings`` name covers every caller of
    ``get_crm_db_path()`` -- relationships, source entities, tone analysis,
    person facts -- because they all read it through that one function,
    while stores that reach ``settings.chroma_path`` through their own
    module (usage tracking, conversations, the keyword index) keep the
    real setting. Tests marked ``slow`` or ``integration`` carry their own
    redirection above and are left alone here.
    """
    if request.node.get_closest_marker("slow") is not None:
        yield
        return
    if request.node.get_closest_marker("integration") is not None:
        yield
        return

    from types import SimpleNamespace

    from api.utils import db_paths

    monkeypatch.setattr(
        db_paths, "settings", SimpleNamespace(chroma_path=tmp_path / "chromadb")
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_default_task_manager_paths(request, tmp_path, monkeypatch):
    """Redirect ``get_task_manager()``'s default singleton to a vault and
    index path owned by this test.

    ``TaskManager.__init__`` loads/creates its index file and rewrites
    ``vault/LifeOS/Tasks/Dashboard.md`` unconditionally, and
    ``get_task_manager()`` is the only call site that constructs one with
    every argument defaulted -- reachable, for example, from
    ``agent_system_prompt._get_existing_tags()`` while building a chat
    system prompt. Rebinding ``task_manager``'s own ``settings`` name and
    index constant gives that default construction an owned vault and index
    path without touching ``settings.vault_path``, which directory
    resolution and other subsystems read directly. ``get_task_manager``
    itself is left intact, so a test that injects its own manager by
    setting the ``_task_manager`` singleton still has that manager served
    to the code under test. Tests marked ``slow`` or ``integration`` carry
    their own redirection above and are left alone here.
    """
    if request.node.get_closest_marker("slow") is not None:
        yield
        return
    if request.node.get_closest_marker("integration") is not None:
        yield
        return

    from types import SimpleNamespace

    import api.services.task_manager as task_manager_mod

    monkeypatch.setattr(
        task_manager_mod, "settings", SimpleNamespace(vault_path=tmp_path / "vault")
    )
    monkeypatch.setattr(
        task_manager_mod, "DEFAULT_INDEX_PATH", tmp_path / "task_index.json"
    )
    monkeypatch.setattr(task_manager_mod, "_task_manager", None)
    yield


@pytest.fixture(autouse=True)
def _isolate_default_person_entity_store_path(request, tmp_path, monkeypatch):
    """Redirect a default-constructed ``PersonEntityStore``'s database path
    to a path owned by this test.

    ``PersonEntityStore.CRM_DB_PATH`` is a ``Path(__file__)``-derived class
    attribute, not something resolved through ``settings`` -- every xdist
    worker that skips this fixture resolves the same repo-root file.
    ``__init__`` falls back to it when no ``db_path`` is given, and
    ``_init_db()`` connects to that path (creating the file) before issuing
    ``CREATE TABLE IF NOT EXISTS`` -- a concurrent worker connecting to the
    same file inside that window sees an empty database and raises
    ``sqlite3.OperationalError: no such table: person_entities``. Patch the
    class attribute directly and reset the ``_entity_store`` singleton so
    the next default construction picks up the new path.
    ``get_person_entity_store`` itself is left intact, so a test that
    injects its own store by setting the ``_entity_store`` singleton still
    has that store served to the code under test. Tests marked ``slow`` or
    ``integration`` carry their own redirection above and are left alone
    here.
    """
    if request.node.get_closest_marker("slow") is not None:
        yield
        return
    if request.node.get_closest_marker("integration") is not None:
        yield
        return

    import api.services.person_entity as person_entity_mod

    monkeypatch.setattr(
        person_entity_mod.PersonEntityStore, "CRM_DB_PATH", tmp_path / "crm.db"
    )
    monkeypatch.setattr(person_entity_mod, "_entity_store", None)
    yield


# Collection names `VectorStore` actually writes to on a real install:
# `VectorStore`'s own class default (also what `get_vector_store()`'s
# process-wide singleton resolves to) plus every non-vault indexer's own
# explicit collection constant (imported at the top of this file).
#
# `CALENDAR_COLLECTION` is dead in practice: `CalendarIndexer` writes through
# the vault-default `get_vector_store()` singleton instead of a collection of
# its own -- kept in the guard's blocklist anyway,
# in case that ever changes.
_LIVE_VECTORSTORE_COLLECTIONS = frozenset(
    {
        "lifeos_vault",  # VectorStore's own class default -- not exported as a constant
        PERSON_COLLECTION,
        SLACK_COLLECTION,
        CALENDAR_COLLECTION,
    }
)


@pytest.fixture(autouse=True)
def _guard_live_vectorstore_collections(request, monkeypatch):
    """Fail loudly if a test constructs a ``VectorStore`` against a real
    production collection on the live ChromaDB server.

    ``VectorStore`` always opens a real HTTP connection
    (``chromadb.HttpClient`` to ``settings.chroma_url``, which defaults to
    the maintainer's real server) — unlike the SQLite-backed stores
    elsewhere in this file, there is no local persist-dir to redirect to.
    ``_isolate_vault_indexer_stores`` above isolates the vault-indexing path
    by renaming the collection before construction; this fixture is the
    backstop for every *other* call site. 45 rows with
    ``/tmp/tmpXXXXXXXX/vault/...`` file_paths and real vault ``note_type``
    values turned up in the live ``lifeos_vault`` collection —
    debris from `test_indexer.py`/`test_integration.py`/`test_people.py`'s
    `tempfile.TemporaryDirectory()`-based vault fixtures, predating (or
    bypassing) that per-collection isolation.

    Rather than patch each of the many ``VectorStore()`` / ``get_vector_store()``
    call sites individually (``api/routes/{admin,ask,chat,search}.py``,
    ``api/services/{hybrid_search,person_indexer,slack_indexer,calendar_indexer}.py``),
    this patches the class's ``__init__`` in place: every one of those call
    sites imported the same class object (``from api.services.vectorstore
    import VectorStore``, or via ``get_vector_store()`` which resolves the
    bare name in ``vectorstore.py``'s own globals either way), so mutating
    its ``__init__`` catches all of them regardless of which module's
    namespace holds the reference — unlike the ``SessionStore`` isolation
    below, which has to swap the *class name* because that default
    argument is bound once at class-definition time; here we're validating an
    incoming argument, not changing a default, so patching the method
    in place is enough and doesn't disturb ``_isolate_vault_indexer_stores``'s
    own wrapper (it still resolves to the same, now-guarded, class).

    One caller is structurally outside this guard's reach:
    ``api/services/relationship_discovery.py``'s Slack-discovery path calls
    ``chromadb.HttpClient`` directly rather than going through
    ``VectorStore`` at all (read-only; already patched in its own tests).

    Every current caller in the test suite is fully mocked, so no test
    currently needs to opt in — but a future test that genuinely requires
    the real service can with ``@pytest.mark.uses_live_vectorstore``.
    """
    if request.node.get_closest_marker("uses_live_vectorstore"):
        return

    import inspect

    import api.services.vectorstore as vectorstore_mod

    _real_init = vectorstore_mod.VectorStore.__init__
    _real_sig = inspect.signature(_real_init)

    def _guarded_init(self, *args, **kwargs):
        # Bind against the real __init__'s own signature (rather than
        # hardcoding its parameter names/defaults here) so a future change
        # to that signature can't silently make this check stop working.
        bound = _real_sig.bind_partial(self, *args, **kwargs)
        bound.apply_defaults()
        collection_name = bound.arguments.get("collection_name")
        if collection_name in _LIVE_VECTORSTORE_COLLECTIONS:
            pytest.fail(
                f"{request.node.nodeid} constructed "
                f"VectorStore(collection_name={collection_name!r}), which "
                "points at a live production ChromaDB collection. Isolate "
                "the test with a throwaway collection name (see "
                "_isolate_vault_indexer_stores above), or mark it "
                "@pytest.mark.uses_live_vectorstore if it must legitimately "
                "talk to the live store (#828)."
            )
        _real_init(self, *args, **kwargs)

    monkeypatch.setattr(vectorstore_mod.VectorStore, "__init__", _guarded_init)


def runs_in_fast_unit_lane(marker_names: set[str]) -> bool:
    """Whether a test with these markers is in the ``fast-unit`` lane."""
    from scripts.test_lane_registry import classify

    return classify(marker_names) == "fast-unit"


@pytest.fixture(autouse=True)
def _fast_unit_tests_never_reach_a_chroma_server(request, monkeypatch):
    """A ``fast-unit`` test cannot open a connection to a ChromaDB server.

    ``_guard_live_vectorstore_collections`` refuses production collection
    names, but a throwaway name still opens a real connection, and on the
    maintainer's host the server on the default port holds the live index. The
    lane runs on hosts with no server at all. Both reasons end the same way:
    the test builds its stores in process (``chromadb.EphemeralClient``) or
    mocks ``chromadb.HttpClient`` itself, which replaces this refusal for the
    test's duration. ``@pytest.mark.uses_live_vectorstore`` opts out.
    """
    marker_names = {mark.name for mark in request.node.iter_markers()}
    if "uses_live_vectorstore" in marker_names or not runs_in_fast_unit_lane(marker_names):
        return

    import chromadb

    def _refuse_server_connection(*args, **kwargs):
        pytest.fail(
            f"{request.node.nodeid} is a fast-unit test but opened a ChromaDB server "
            "connection. Use chromadb.EphemeralClient or mock chromadb.HttpClient; "
            "the server on the default port holds the live index."
        )

    monkeypatch.setattr(chromadb, "HttpClient", _refuse_server_connection)


@pytest.fixture(autouse=True)
def _reset_vectorstore_singletons(monkeypatch):
    """Clear every process-wide singleton that can hold a live
    VectorStore/HybridSearch/*Indexer instance, around every test.

    A handful of modules memoize a real instance in a module-level global
    the first time their getter is called: ``api.services.vectorstore``'s
    own ``get_vector_store()``; ``api.routes.search`` and ``api.routes.ask``
    each have their own separate ``get_vector_store()`` / ``get_hybrid_search()``
    pair; ``api.services.slack_indexer.get_slack_indexer()`` and
    ``api.services.calendar_indexer.get_calendar_indexer()`` (the latter
    also cached a second time, under the same name, in ``api.main`` once
    startup calls it) each hold a real ``VectorStore``-backed indexer that
    *writes* to a live collection. If a future test legitimately populates
    one of these with a real, live-connected instance (via
    ``@pytest.mark.uses_live_vectorstore``), xdist reusing one process for
    many tests (``--dist loadscope`` groups by module, but a worker still
    runs many modules over its lifetime) means a *later*, unmarked test in
    the same worker that calls the same getter would silently receive that
    already-constructed live instance without ever calling
    ``VectorStore.__init__`` again — completely bypassing the guard above,
    which can only see construction, not reuse. Reset before and after
    every test so no test can ever inherit another test's cached singleton,
    live or otherwise.
    """
    import api.main as main_mod
    import api.routes.ask as ask_route_mod
    import api.routes.search as search_route_mod
    import api.services.calendar_indexer as calendar_indexer_mod
    import api.services.slack_indexer as slack_indexer_mod
    import api.services.vectorstore as vectorstore_mod

    def _clear():
        monkeypatch.setattr(vectorstore_mod, "_vector_store", None)
        monkeypatch.setattr(search_route_mod, "_vector_store", None)
        monkeypatch.setattr(search_route_mod, "_hybrid_search", None)
        monkeypatch.setattr(ask_route_mod, "_hybrid_search", None)
        monkeypatch.setattr(slack_indexer_mod, "_slack_indexer", None)
        monkeypatch.setattr(calendar_indexer_mod, "_calendar_indexer", None)
        monkeypatch.setattr(main_mod, "_calendar_indexer", None)

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _isolate_telegram_state_file(tmp_path, monkeypatch):
    """Keep tests off the production Telegram offset file.

    ``TelegramBotListener._STATE_FILE`` defaults to the process-global relative
    path ``data/telegram_state.json``. Any listener built without patching it —
    notably the ones ``api.main``'s lifespan starts for a real ``TestClient``
    app — reads and (via ``_save_last_update_id``) writes that shared file, which
    is the suspected source of the order-dependent flake in
    ``test_primary_uses_legacy_state_file``. Redirect the legacy/primary state
    file to a per-test tmp path so no test touches or leaks the shared default;
    the telegram tests that patch ``_STATE_FILE`` themselves simply nest over
    this. Mirrors ``_isolate_vault_indexer_stores`` above.
    """
    from api.services.telegram import TelegramBotListener

    monkeypatch.setattr(
        TelegramBotListener, "_STATE_FILE", tmp_path / "telegram_state.json"
    )


@pytest.fixture(autouse=True)
def _isolate_conversation_store_db(tmp_path, monkeypatch):
    """Stop tests from opening (and migrating) the production conversations DB.

    ``ConversationStore()`` with no ``db_path`` resolves its path from
    ``settings.chroma_path`` (``get_conversation_db_path()``) — i.e. the real
    ``data/conversations.db`` on whatever machine runs the suite. Any helper or
    fixture that builds a default ``ConversationStore()`` (e.g. the agent-worker
    dispatch helpers that construct ``Worker()`` without an explicit store) would
    otherwise open and run migrations against production data. Redirect the
    default path to a per-test tmp file so no test can ever touch the live DB,
    mirroring ``_isolate_vault_indexer_stores`` above. Tests that inject their own
    ``db_path`` are unaffected (the redirect only changes the default).
    """
    import api.services.conversation_store as conv_store_mod

    monkeypatch.setattr(
        conv_store_mod,
        "get_conversation_db_path",
        lambda: str(tmp_path / "conversations.db"),
    )


@pytest.fixture(autouse=True)
def _stub_conversation_titler(monkeypatch):
    """Stop an ordinary turn-completion test from firing a real background
    call to the local LLM.

    ``conversation_titler.schedule_retitle()`` is wired into the `finally` of
    every native chat turn (``api/routes/chat.py``) and the Hermes/voice
    persistence tees (``api/routes/hermes_proxy.py``, ``api/routes/voice.py``)
    — unlike ``query_router``/``agent_viz_summary`` (mocked per-test, called
    from a handful of call sites), this fires from every turn-completing test
    in the whole suite whenever a conversation happens to reach exactly 2
    user messages. There's no Anthropic-style host guard for the local
    routing LLM it calls (``generate_text`` → the local llama-server), so an
    unmocked test would either hang/slow down waiting on a real model or
    leave a dangling ``asyncio.create_task`` if none is running. Each of the
    three call sites imported the function by name (``from
    api.services.conversation_titler import schedule_retitle``), so it's
    patched at each of those three module namespaces, not just the source
    module. Tests that actually exercise titling behavior — see
    tests/test_conversation_titler.py — call ``conversation_titler``'s
    functions directly instead of relying on this default.
    """
    noop = lambda conversation_id: None  # noqa: E731
    import api.routes.chat as chat_mod
    import api.routes.hermes_proxy as hermes_mod
    import api.routes.voice as voice_mod

    monkeypatch.setattr(chat_mod, "schedule_retitle", noop)
    monkeypatch.setattr(hermes_mod, "schedule_retitle", noop)
    monkeypatch.setattr(voice_mod, "schedule_retitle", noop)


@pytest.fixture(autouse=True)
def _isolate_gmail_draft_ledger(tmp_path, monkeypatch):
    """Stop tests from opening (and writing to) the production Gmail draft
    send-gate ledger.

    ``GmailDraftLedger`` is a process-wide singleton keyed off
    ``settings.chroma_path`` — the real ``data/gmail_draft_ledger.db`` on
    whatever machine runs the suite. It's read and written from three call
    sites now: the `/api/gmail/drafts` and `/api/gmail/send` routes, and the
    in-process `create_email_draft`/`send_email_draft` agent tools. Any test
    exercising any of those without patching it would touch production data.
    Redirect the shared singleton itself (not just one call site's imported
    name) to a per-test tmp instance, mirroring
    ``_isolate_conversation_store_db`` above. Tests that need to seed or
    inspect specific ledger entries (e.g. ``tests/test_gmail_draft_send_gate.py``)
    still patch this same singleton with their own instance, which simply
    overrides this default for that test.
    """
    import api.services.gmail_draft_ledger as ledger_mod

    monkeypatch.setattr(
        ledger_mod,
        "_draft_ledger",
        ledger_mod.GmailDraftLedger(str(tmp_path / "gmail_draft_ledger.db")),
    )


@pytest.fixture(autouse=True)
def _isolate_usage_store_db(tmp_path, monkeypatch):
    """Stop tests from opening (and writing to) the production usage-
    tracking DB.

    ``UsageStore`` is a process-wide singleton (``get_usage_store()``) keyed
    off ``settings.chroma_path`` — the real ``data/usage.db`` on whatever
    machine runs the suite. ``build_turn_context()``
    (``api/services/agent_system_prompt.py``) calls it on every call to
    look up session-to-date cost, so any test exercising
    ``GET /api/chat/turn-context`` or the Hermes envelope without patching
    it would open (and, via ``record_usage()``, write to) production data.
    The native orchestrator's own system prompt (``build_system_prompt()``)
    does not call ``build_turn_context()`` and is unaffected. Redirect the
    shared singleton itself to a per-test tmp instance, mirroring
    ``_isolate_gmail_draft_ledger`` above — every caller that imports
    ``get_usage_store`` (``hermes_proxy.py``, ``agent_system_prompt.py``,
    ``chat.py``, ...) reads the same patched global, so a test can seed rows
    through any one of them and see them from any other. Tests that need
    their own isolated instance (e.g. tests/test_hermes_proxy.py,
    tests/test_usage_store.py) still patch a specific call site's imported
    name with their own store, which simply overrides this default for that
    test.
    """
    import api.services.usage_store as usage_store_mod

    monkeypatch.setattr(
        usage_store_mod,
        "_usage_store",
        usage_store_mod.UsageStore(str(tmp_path / "usage.db")),
    )


@pytest.fixture(autouse=True)
def _isolate_hermes_persona_thread_store_db(tmp_path, monkeypatch):
    """Stop tests from opening (and writing to) the production Hermes-
    Telegram reply-thread persona mapping.

    ``HermesPersonaThreadStore`` is a process-wide singleton
    (``get_persona_thread_store()``) keyed off ``settings.chroma_path`` —
    the real ``data/hermes_persona_threads.db`` on whatever machine runs the
    suite. Redirect the shared singleton itself to a per-test tmp instance,
    mirroring ``_isolate_usage_store_db`` above.
    """
    import api.services.hermes_persona_thread_store as thread_store_mod

    monkeypatch.setattr(
        thread_store_mod,
        "_persona_thread_store",
        thread_store_mod.HermesPersonaThreadStore(str(tmp_path / "hermes_persona_threads.db")),
    )


@pytest.fixture(autouse=True)
def _isolate_hermes_question_thread_store_db(tmp_path, monkeypatch):
    """Stop tests from opening (and writing to) the production Hermes task
    question anchor table.

    ``HermesQuestionThreadStore`` is a process-wide singleton
    (``get_question_thread_store()``) keyed off ``settings.chroma_path`` —
    the real ``data/hermes_question_threads.db`` on whatever machine runs
    the suite. Redirect the shared singleton itself to a per-test tmp
    instance, mirroring ``_isolate_hermes_persona_thread_store_db`` above.
    """
    import api.services.hermes_question_thread_store as question_store_mod

    monkeypatch.setattr(
        question_store_mod,
        "_question_thread_store",
        question_store_mod.HermesQuestionThreadStore(
            str(tmp_path / "hermes_question_threads.db"),
        ),
    )


@pytest.fixture(autouse=True)
def _isolate_session_store_db(tmp_path, monkeypatch):
    """Stop tests from opening (and writing to) the production agent-session
    store.

    Unlike ``ConversationStore`` (which resolves its default path by calling
    ``get_conversation_db_path()`` fresh on every construction, so patching
    that resolver is enough), ``SessionStore``'s default ``db_path`` is a
    plain default argument bound to ``DEFAULT_DB_PATH`` once, when
    ``session_store.py`` is imported — reassigning the module-level
    ``DEFAULT_DB_PATH`` constant afterward has no effect on later bare
    ``SessionStore()`` calls. So instead of patching the path, patch the
    class itself: every call site except a couple of always-overridden ones
    (``Worker.__init__``'s ``session_store or SessionStore()`` fallback,
    never hit because every test constructs ``Worker(session_store=...)``
    explicitly; ``api/routes/agents.py``'s lazy singleton, always
    monkeypatched directly by the handful of tests that touch it) imports
    ``SessionStore`` LOCALLY, inside the function that uses it, specifically
    so tests can replace the class in place —
    ``api/routes/hermes_proxy.py::_resolve_caller_session_id`` documents this
    explicitly. Its caller, ``_build_envelope()``, does a caller-session
    lookup; ``tests/test_hermes_proxy.py`` sandboxes its own tests with a
    per-test fixture doing exactly this, but every *other* test that reaches
    the Hermes envelope path relies on this autouse fixture instead, to
    avoid writing real rows into the operator's live
    ``data/agent_sessions.db``.

    Tests that construct ``SessionStore(db_path=...)`` directly are
    unaffected two ways over: most import the real class at module
    collection time, prior to this fixture running, so patching the name
    afterward doesn't touch their already-bound reference; and for the local-
    import call sites that DO pass an explicit path (e.g.
    ``tests/test_agent_worker_mcp_exposure.py``'s
    ``SessionStore(db_path=mcp_server.AGENT_SESSIONS_DB)``), the replacement
    below is a subclass that only substitutes the tmp path for the *default*
    argument — an explicit ``db_path`` still passes straight through, same
    as the real class. (A lambda that ignored its arguments and always
    returned one shared instance — the shape ``test_hermes_proxy.py``'s own
    narrower fixture below uses, safely, because the one call site it
    targets never passes an explicit path — would break every explicit-path
    call site an autouse, suite-wide version of it touches.)
    ``tests/test_hermes_proxy.py``'s own ``agent_session_store`` fixture
    composes cleanly for the same reason this file's other isolation
    fixtures do: autouse fixtures set up before a test's explicitly-requested
    ones in the same scope, so its later ``monkeypatch.setattr`` on this same
    class name simply overrides this default for that test.
    """
    import api.services.agent_worker.session_store as session_store_mod

    _RealSessionStore = session_store_mod.SessionStore
    _default_path = tmp_path / "agent_sessions.db"

    class _TestSessionStore(_RealSessionStore):
        def __init__(self, db_path=_default_path):
            super().__init__(db_path)

    monkeypatch.setattr(session_store_mod, "SessionStore", _TestSessionStore)


@pytest.fixture(autouse=True)
def _isolate_transcript_store_dir(tmp_path, monkeypatch):
    """Stop tests from touching the production agent-transcript directory.

    ``TranscriptStore`` has the identical bound-at-import-time default-
    argument shape as ``SessionStore`` above, so it needs the same
    class-patching treatment rather than a ``DEFAULT_TRANSCRIPTS_DIR``
    reassignment. Nothing on the Hermes envelope path touches
    ``TranscriptStore`` — only
    ``agent_viz_summary_prefetch.py``'s (disabled-by-default-in-tests) busy
    check and ``api/routes/agents.py``'s lazy singleton (already
    monkeypatched directly by the tests that use it) construct a bare one —
    but it's the same bug shape, so it gets the same blanket default rather
    than waiting for a second incident to prove it's needed. Same subclass
    trick as ``_isolate_session_store_db`` above — only the default argument
    is replaced, so an explicit ``transcripts_dir`` still passes through.
    """
    import api.services.agent_worker.transcript_store as transcript_store_mod

    _RealTranscriptStore = transcript_store_mod.TranscriptStore
    _default_dir = tmp_path / "agent_transcripts"

    class _TestTranscriptStore(_RealTranscriptStore):
        def __init__(self, transcripts_dir=_default_dir):
            super().__init__(transcripts_dir)

    monkeypatch.setattr(transcript_store_mod, "TranscriptStore", _TestTranscriptStore)


@pytest.fixture(autouse=True)
def _isolate_claude_model_resolution(tmp_path, monkeypatch):
    """Keep Claude family-name resolution off the network and off the real
    models cache.

    Any code path that reaches the Anthropic client boundary resolves a
    family name (`haiku`/`sonnet`/`opus`) through
    `claude_models.resolve_claude_model`, which would otherwise call
    Anthropic's models list whenever an API key is configured and read or
    write `data/claude_models.json`. Every test gets an unreachable list
    (families resolve from `LATEST_KNOWN`) and a per-test cache path; a
    resolver test replaces `_fetch_model_ids` with its own fake.
    """
    from api.services import claude_models

    def _no_models_list():
        return None

    monkeypatch.setattr(claude_models, "_fetch_model_ids", _no_models_list)
    monkeypatch.setattr(claude_models, "CACHE_PATH", tmp_path / "claude_models.json")
    claude_models.reset_cache()
    yield
    claude_models.reset_cache()


@pytest.fixture(autouse=True)
def _reset_turn_registry():
    """Reset the chat-turn registry (`api/services/chat_turns.py`)
    before and after every test.

    It's a process-wide singleton holding live `asyncio.Task`s — a turn left
    registered by one test (e.g. one that starts `ask_stream()` and never
    lets its background task finish) would otherwise leak into the next
    test's registry lookups, and a still-running task from a torn-down test
    could touch a store another test has already swapped out. Mirrors
    ``_isolate_conversation_store_db`` above for the same singleton-leakage
    reason.
    """
    from api.services import chat_turns

    chat_turns.reset_turn_registry()
    yield
    chat_turns.reset_turn_registry()


@pytest.fixture(autouse=True)
def _reset_hermes_model_readout():
    """Snapshot and restore `model_readout.py`'s process-wide Hermes-chat
    globals (`_hermes_chat_last_model`, `_hermes_chat_last_observed_at`)
    around every test.

    Defence-in-depth, not a fix for a currently-reproducible leak: any test
    that drives a real Hermes turn's `usage` event through
    `_HermesTurnPersister._handle_usage` (directly, or via `HermesExecutor`/
    the `/chat` Hermes proxy route) calls `record_hermes_chat_turn_model` as
    a side effect and never restores it on its own —
    `tests/test_hermes_proxy.py`, `tests/test_agent_worker_hermes_executor.py`,
    and `tests/test_usage_store.py` all do this. `tests/test_model_readout.py`
    carries its own independent autouse reset that protects its own
    assertions regardless of run order — removing this fixture in both
    directions shows no test currently observes a leak (149/149 pass
    either way). Kept here as ONE definition rather than three copies so
    every current and future test gets the reset for free — it's a plain
    module-global read/write, so the cost of running it for every test
    (even ones that never touch Hermes) is negligible, and it guards
    against the same *shape* of order-dependent failure that relying
    solely on `test_model_readout.py`'s own fixture would risk, even
    though no test currently reproduces that specific failure.
    """
    from api.services import model_readout

    saved_model = model_readout._hermes_chat_last_model
    saved_observed_at = model_readout._hermes_chat_last_observed_at
    yield
    model_readout._hermes_chat_last_model = saved_model
    model_readout._hermes_chat_last_observed_at = saved_observed_at


@pytest.fixture(scope="session")
def embedding_service():
    """
    Session-scoped embedding service to avoid repeated model loading.

    Loading sentence-transformers is slow (~2s), so we share one instance.
    """
    try:
        from api.services.embeddings import EmbeddingService
        return EmbeddingService()
    except Exception:
        pytest.skip("Embedding service not available")


# Parallel execution configuration
#
# Also the unmarked-test guard: the pre-push hook and scripts/test.sh
# both select tests by marker expression (`-m "unit and not slow"` / the
# negative filter). A test file that carries none of the recognized category
# markers is silently deselected from BOTH — it still collects and "exists",
# so nothing in CI or on push reports it as missing, and a regression guard
# living in that file can go unrun on push indefinitely without anyone
# noticing.
#
# tryfirst=True so the guard below sees every collected item before pytest's
# own -m deselection hook removes anything — a brand-new unmarked file must
# fail collection even when the current invocation is filtering to `-m unit`.
@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """
    Auto-mark tests based on location/name for better organization.

    Tests in test_*_api.py get the 'unit' marker by default.
    Tests with 'browser' in name get the 'browser' marker.
    """
    for item in items:
        # Browser tests
        if "browser" in item.name or "playwright" in str(item.fspath):
            item.add_marker(pytest.mark.browser)

        # A name-substring auto-mark (e.g. inferring `integration` from
        # "integration" or "real_" appearing in a test's name) is deliberately
        # not used here: it would silently add `integration` to any test
        # merely *named* something like test_real_dns_failed_..., landing
        # that test in the push gate's scope via a false positive rather than
        # an explicit marker. Every test carries an explicit, correct marker
        # instead (enforced by the guard below).

    unmarked = [
        item.nodeid
        for item in items
        if not any(item.get_closest_marker(name) for name in _RECOGNIZED_TEST_MARKERS)
    ]
    if not unmarked:
        return

    preview = "\n".join(f"  {nodeid}" for nodeid in unmarked[:20])
    if len(unmarked) > 20:
        preview += f"\n  ...and {len(unmarked) - 20} more"

    raise pytest.UsageError(
        f"{len(unmarked)} test(s) carry none of the recognized category markers "
        f"({', '.join(_RECOGNIZED_TEST_MARKERS)}) and would be silently excluded "
        "from both the pre-push gate (`-m \"unit and not slow\"`) and "
        "`scripts/test.sh`'s default scope. Add exactly one, either as a "
        "decorator or a module-level `pytestmark = pytest.mark.<name>` if it "
        "applies to the whole file:\n"
        "  @pytest.mark.unit            - fast, fully isolated (no real data or live services)\n"
        "  @pytest.mark.integration     - needs real production data or a live external service\n"
        "  @pytest.mark.requires_server - needs an identity-checked owned candidate\n"
        "  @pytest.mark.slow            - loads real ML models / ChromaDB / other heavy processing\n"
        "  @pytest.mark.browser         - Playwright browser test\n\n"
        f"Unmarked test(s):\n{preview}"
    )


@pytest.fixture
def production_test_data():
    """
    Load production test data if available, else return None.

    This fixture allows tests to optionally use real production data
    (gitignored) while still passing with generic data in open-source.
    """
    try:
        from tests.fixtures.production_test_data import (
            WORK_DOMAIN,
            TEST_WORK_CONTACT,
            COLLEAGUE_NAMES,
            TEST_PERSONAL_CONTACT,
            TEST_FAMILY_CONTACT,
        )
        return {
            "work_domain": WORK_DOMAIN,
            "test_work_contact": TEST_WORK_CONTACT,
            "colleagues": COLLEAGUE_NAMES,
            "test_personal_contact": TEST_PERSONAL_CONTACT,
            "test_family_contact": TEST_FAMILY_CONTACT,
        }
    except ImportError:
        return None


def pytest_runtest_teardown(item, nextitem):
    """
    Force garbage collection after each test to reduce memory pressure.

    With 1600+ tests, accumulated objects (DB connections, mock objects,
    ChromaDB clients) can push memory to 100%. This hook cleans up after
    each test to keep memory usage bounded.
    """
    _install_anthropic_request_guard._current_node = None
    gc.collect()


@pytest.fixture(autouse=True)
def reset_singletons_after_test():
    """
    Reset lightweight singletons after each test to prevent pollution.

    Singletons that persist across tests can cause:
    - Stale data from previous tests
    - Mock objects leaking between tests
    - Settings changes not taking effect

    This resets fast singletons only (no model reloads).
    """
    yield
    try:
        from tests.reset_singletons import reset_lightweight_singletons
        reset_lightweight_singletons()
    except ImportError:
        pass  # Skip if module not available (shouldn't happen)


@pytest.fixture(scope="session", autouse=True)
def reset_ml_singletons_at_session_end():
    """
    Reset ML singletons at end of test session.

    This ensures the embedding model and other ML resources are
    properly cleaned up when all tests complete.
    """
    yield
    try:
        from tests.reset_singletons import reset_ml_singletons
        reset_ml_singletons()
    except ImportError:
        pass


@pytest.fixture(autouse=True)
def _no_local_telegram_bots_override(tmp_path_factory, monkeypatch):
    """Keep a real config/telegram_bots.local.json out of the test run.

    The registry loader prefers the untracked local override over the tracked
    template. Tests monkeypatch ``_TELEGRAM_BOTS_FILE`` (the template), so on a
    machine that actually has a local override the loader would read that
    instead of the fixture and the tests would depend on developer state.
    Point the local path at somewhere that cannot exist.
    """
    missing = tmp_path_factory.mktemp("no-local-bots") / "telegram_bots.local.json"
    monkeypatch.setattr("config.settings._TELEGRAM_BOTS_LOCAL_FILE", missing, raising=False)


# ---------------------------------------------------------------------------
# pytest-playwright's browser fixtures, re-scoped from session to module.
#
# Why: pytest-playwright's `playwright`/`browser_type`/`browser` fixtures are
# session-scoped upstream -- one Chromium process and one Playwright driver
# connection shared for a worker's whole lifetime. The sync API's driver
# connection runs its event loop inside a *greenlet*, not a real OS thread
# (playwright/sync_api/_context_manager.py, PlaywrightContextManager.__enter__):
# `self._loop.run_until_complete(self._connection.run_as_sync())` is entered
# once and from then on is only ever *parked* via greenlet switches whenever
# the test thread calls back into Playwright -- the call does not return
# until `pw.stop()` (the `playwright` fixture's teardown) runs. `asyncio`'s
# per-thread "currently running loop" marker is cleared only in
# `run_forever`'s `finally`, which fires only when that call genuinely
# returns. With a session-scoped driver, therefore, once ANY test in a
# worker process has used Playwright's sync API the marker stays pointed at
# Playwright's loop for the rest of that worker's life, across every other
# test file the worker runs afterward -- and the next `async def` test on
# that worker (pytest-asyncio, `asyncio_mode = "auto"`) fails with
# `RuntimeError: Runner.run() cannot be called from a running event loop`
# despite having nothing to do with Playwright. `--dist loadscope` groups tests
# by class for tests inside a class, by module for top-level functions, and
# hands scope groups to workers largest-first (pytest-xdist's
# `--loadscope-reorder` is on by default; command-line order only breaks
# ties), so which groups share a worker process, and in what sequence, shifts
# with the selection -- a worker can run a browser file's scope group and
# then an unrelated file's async test in the same process. The minimal,
# deterministic reproducer needs no xdist at all -- a single process running
# a browser file before an `async def` test:
#   pytest tests/test_voice_mic_block_ui_browser.py tests/test_agents_board_api.py::TestBoardStream -q
# The failure that module scope prevents is also reproducible against the
# session-scoped upstream fixtures the way it actually showed up in the full
# suite, under real parallelism:
#   pytest tests/test_agents_assignment_ui_browser.py tests/test_agents_board_ui_browser.py \
#          tests/test_agents_host_filter_ui_browser.py tests/test_agents_board_api.py -n 4
# -- with the browser files listed first; the async tests must land on a
# worker whose driver loop is already parked, and under the size-ordered
# hand-out this file order gets them there reliably on a four-worker run
# while the reverse order does not. See AGENTS.md § Testing.
#
# Module scope tears the driver connection -- and the loop it parks -- down
# at the end of every test FILE, before any other file's tests (including
# unrelated async ones) run on the same worker. `context`/`page` build on
# `browser` at function scope upstream (their definitions carry no `scope=`
# argument, and nothing in this repo overrides them), so this only changes
# how often the underlying browser process itself is recycled; per-test
# context/page isolation is untouched. All five fixtures move together:
# pytest forbids a broader-scoped fixture depending on a narrower one, so
# any of them left at session scope while `playwright` is module-scoped
# raises ScopeMismatch.
#
# Each override delegates to pytest_playwright's own fixture body via
# `.__wrapped__` (the plain function `@pytest.fixture` wraps on pytest >= 8's
# `FixtureFunctionDefinition`) instead of copying it, so what the fixtures
# DO always matches the installed plugin; only their scope differs.
# tests/test_fixture_scope_isolation.py fails loudly if a pytest-playwright
# upgrade renames or reshapes any of the five, rather than this delegation
# silently passing arguments in the wrong shape.
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def playwright():
    yield from _pw_plugin.playwright.__wrapped__()


@pytest.fixture(scope="module")
def browser_type(playwright, browser_name):
    return _pw_plugin.browser_type.__wrapped__(playwright, browser_name)


@pytest.fixture(scope="module")
def browser_context_args(pytestconfig, playwright, device, base_url, _pw_artifacts_folder):
    return _pw_plugin.browser_context_args.__wrapped__(
        pytestconfig, playwright, device, base_url, _pw_artifacts_folder
    )


@pytest.fixture(scope="module")
def launch_browser(browser_type_launch_args, browser_type, connect_options):
    return _pw_plugin.launch_browser.__wrapped__(
        browser_type_launch_args, browser_type, connect_options
    )


@pytest.fixture(scope="module")
def browser(launch_browser):
    yield from _pw_plugin.browser.__wrapped__(launch_browser)


# A guard test for this delegation lives in
# tests/test_fixture_scope_isolation.py, not here -- conftest.py is a plugin
# module pytest never collects tests from.


@pytest.fixture(autouse=True)
def _no_host_sdma_reading(monkeypatch):
    """Tests see no SDMA queue reading unless they set one.

    The embedding service and the vault index job read the host GPU's queue
    state from KFD sysfs. On a busy host that reading would make a test wait
    for a queue or move to the CPU, so it reads as unknown here. Tests of the
    reader import the function directly and pass it synthetic paths.
    """
    from api.services import gpu_memory

    monkeypatch.setattr(gpu_memory, "get_sdma_queue_headroom", lambda *a, **k: None)
