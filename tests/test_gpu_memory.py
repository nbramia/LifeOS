"""Tests for get_available_gpu_memory_mb: free VRAM plus free GTT capped by MemAvailable."""

import pytest

from api.services.gpu_memory import get_available_gpu_memory_mb

pytestmark = pytest.mark.unit

GIB = 1024**3
MIB = 1024**2


def _card(tmp_path, **files):
    device = tmp_path / "drm" / "card1" / "device"
    device.mkdir(parents=True)
    for name, value in files.items():
        (device / f"mem_info_{name}").write_text(str(value))
    return tmp_path / "drm"


@pytest.fixture(autouse=True)
def _no_override(monkeypatch):
    monkeypatch.delenv("LIFEOS_GPU_UNIFIED_MEMORY", raising=False)


def _topology(tmp_path, simd, cores):
    node = tmp_path / "topology" / "1"
    node.mkdir(parents=True, exist_ok=True)
    (node / "properties").write_text(f"cpu_cores_count {cores}\nsimd_count {simd}\n")
    return tmp_path / "topology"


def _meminfo(tmp_path, available_kb):
    path = tmp_path / "meminfo"
    path.write_text(f"MemTotal: 999999999 kB\nMemAvailable: {available_kb} kB\n")
    return path


def _get(tmp_path, root, available_kb, simd=80, cores=16, **kw):
    return get_available_gpu_memory_mb(
        root, _meminfo(tmp_path, available_kb), _topology(tmp_path, simd, cores), **kw
    )


def test_vram_only(tmp_path):
    root = _card(tmp_path, vram_total=10 * GIB, vram_used=4 * GIB)
    assert _get(tmp_path, root, 1) == 6 * 1024


def test_apu_vram_plus_gtt_with_plenty_of_ram(tmp_path):
    root = _card(
        tmp_path, vram_total=1 * GIB, vram_used=int(0.9 * GIB), gtt_total=96 * GIB, gtt_used=30 * GIB
    )
    expected = (1 * GIB - int(0.9 * GIB) + 66 * GIB) // MIB
    assert _get(tmp_path, root, 100 * GIB // 1024) == expected


def test_mem_available_caps_gtt_free_and_vram_stays_additive(tmp_path):
    root = _card(
        tmp_path, vram_total=2 * GIB, vram_used=1 * GIB, gtt_total=96 * GIB, gtt_used=30 * GIB
    )
    # 20 GiB RAM available, 4000 MB reserved for the host.
    assert _get(tmp_path, root, 20 * GIB // 1024) == 1024 + 20 * 1024 - 4000


def test_host_reserve_is_configurable_and_floors_at_zero(tmp_path):
    root = _card(tmp_path, vram_total=2 * GIB, vram_used=1 * GIB, gtt_total=96 * GIB, gtt_used=0)
    assert _get(tmp_path, root, 20 * GIB // 1024, host_reserve_mb=0) == 1024 + 20 * 1024
    assert _get(tmp_path, root, 1 * GIB // 1024, host_reserve_mb=8000) == 1024


def test_unreadable_meminfo_uses_gtt_free(tmp_path):
    root = _card(tmp_path, vram_total=1 * GIB, vram_used=1 * GIB, gtt_total=96 * GIB, gtt_used=30 * GIB)
    got = get_available_gpu_memory_mb(root, tmp_path / "missing", _topology(tmp_path, 80, 16))
    assert got == 66 * 1024


def test_discrete_gpu_ignores_gtt(tmp_path):
    root = _card(tmp_path, vram_total=24 * GIB, vram_used=23 * GIB, gtt_total=64 * GIB, gtt_used=0)
    assert _get(tmp_path, root, 100 * GIB // 1024, simd=96, cores=0) == 1024


def test_override_env(tmp_path, monkeypatch):
    root = _card(tmp_path, vram_total=1 * GIB, vram_used=1 * GIB, gtt_total=96 * GIB, gtt_used=0)
    monkeypatch.setenv("LIFEOS_GPU_UNIFIED_MEMORY", "0")
    assert _get(tmp_path, root, 100 * GIB // 1024) == 0
    monkeypatch.setenv("LIFEOS_GPU_UNIFIED_MEMORY", "1")
    assert _get(tmp_path, root, 100 * GIB // 1024, simd=0, cores=0) == 96 * 1024


def test_unreadable_gtt_on_apu_returns_none(tmp_path):
    root = _card(tmp_path, vram_total=1 * GIB, vram_used=0, gtt_total="junk", gtt_used=0)
    assert _get(tmp_path, root, 100 * GIB // 1024) is None


def test_missing_files_returns_none(tmp_path):
    assert _get(tmp_path, tmp_path / "nope", 1) is None
    root = _card(tmp_path)  # card dir with no mem_info files
    assert _get(tmp_path, root, 1) is None
