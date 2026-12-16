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


def _meminfo(tmp_path, available_kb):
    path = tmp_path / "meminfo"
    path.write_text(f"MemTotal: 999999999 kB\nMemAvailable: {available_kb} kB\n")
    return path


def test_vram_only(tmp_path):
    root = _card(tmp_path, vram_total=10 * GIB, vram_used=4 * GIB)
    assert get_available_gpu_memory_mb(root, _meminfo(tmp_path, 1)) == 6 * 1024


def test_vram_plus_gtt_with_plenty_of_ram(tmp_path):
    root = _card(
        tmp_path, vram_total=1 * GIB, vram_used=int(0.9 * GIB), gtt_total=96 * GIB, gtt_used=30 * GIB
    )
    meminfo = _meminfo(tmp_path, 100 * GIB // 1024)
    expected = (1 * GIB - int(0.9 * GIB) + 66 * GIB) // MIB
    assert get_available_gpu_memory_mb(root, meminfo) == expected


def test_mem_available_caps_gtt_free(tmp_path):
    root = _card(tmp_path, vram_total=1 * GIB, vram_used=1 * GIB, gtt_total=96 * GIB, gtt_used=30 * GIB)
    meminfo = _meminfo(tmp_path, 20 * GIB // 1024)
    assert get_available_gpu_memory_mb(root, meminfo) == 20 * 1024


def test_unreadable_meminfo_uses_gtt_free(tmp_path):
    root = _card(tmp_path, vram_total=1 * GIB, vram_used=1 * GIB, gtt_total=96 * GIB, gtt_used=30 * GIB)
    assert get_available_gpu_memory_mb(root, tmp_path / "missing") == 66 * 1024


def test_missing_files_returns_none(tmp_path):
    assert get_available_gpu_memory_mb(tmp_path / "nope", _meminfo(tmp_path, 1)) is None
    root = _card(tmp_path)  # card dir with no mem_info files
    assert get_available_gpu_memory_mb(root, _meminfo(tmp_path, 1)) is None
