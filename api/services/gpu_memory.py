"""Free-memory readings and the minimums embedding work requires."""
import os
from pathlib import Path

# Minimum free GPU memory (MB) required to run embeddings alongside the LLM.
# Modern sentence-transformer embedding models can peak at 15-22 GB transient
# allocations during forward pass on long sequences, well beyond the model's
# resident weights (3-4 GB). If less than this is free, embedding work must free
# the LLM or stand aside rather than risk a HIP/CUDA OOM that falls back to CPU
# (~10x slower, OOM-risky).
#
# Override with LIFEOS_EMBEDDING_MEMORY_THRESHOLD_MB if your embedding model
# / batch size has a different working-set ceiling.
EMBEDDING_MEMORY_THRESHOLD_MB = int(os.environ.get("LIFEOS_EMBEDDING_MEMORY_THRESHOLD_MB", "28000"))

# Minimum free system RAM (MB) required to run embedding phases.
# Model loading temporarily needs ~4 GB system RAM even when targeting GPU.
# Below this threshold, embedding work is skipped to avoid OOM-killing
# other processes (Chrome, Claude Code, etc.).
EMBEDDING_RAM_THRESHOLD_MB = 4_000


DRM_SYSFS_ROOT = Path("/sys/class/drm")
MEMINFO_PATH = Path("/proc/meminfo")
KFD_TOPOLOGY_NODES = Path("/sys/class/kfd/kfd/topology/nodes")


_MAX_COUNTER = 2**62


def _read_int(path: Path) -> int | None:
    """A counter file's integer, or None when unreadable, negative or implausibly large."""
    try:
        value = int(path.read_text().strip())
    except (OSError, ValueError):
        return None
    return value if 0 <= value <= _MAX_COUNTER else None


def _meminfo_available_kb(meminfo_path: Path) -> int | None:
    try:
        for line in meminfo_path.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def is_unified_memory_gpu(topology_dir: Path = KFD_TOPOLOGY_NODES) -> bool:
    """True when the GPU shares system RAM (an APU), so GTT counts toward its memory.

    LIFEOS_GPU_UNIFIED_MEMORY (1/true/yes/on or 0/false/no/off, any case)
    overrides detection. Otherwise a KFD GPU node (simd_count > 0) marks an APU
    when it also has CPU cores (one combined node) or reports no local memory
    (local_mem_size 0, the GPU and CPU being separate nodes). A discrete card
    reports its VRAM size in local_mem_size; an unreadable topology is not
    unified.
    """
    override = os.environ.get("LIFEOS_GPU_UNIFIED_MEMORY", "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False
    try:
        for node in topology_dir.iterdir():
            props = {}
            for line in (node / "properties").read_text().splitlines():
                key, _, value = line.partition(" ")
                props[key] = value
            if int(props.get("simd_count", 0)) > 0 and (
                int(props.get("cpu_cores_count", 0)) > 0 or int(props.get("local_mem_size", 1)) == 0
            ):
                return True
    except Exception:
        pass
    return False


def get_gpu_memory_pool_bytes(
    drm_root: Path = DRM_SYSFS_ROOT,
    meminfo_path: Path = MEMINFO_PATH,
    topology_dir: Path = KFD_TOPOLOGY_NODES,
    host_reserve_mb: int = 0,
) -> tuple[int, int] | None:
    """Return (used, available) bytes of the memory the GPU can allocate, or None.

    Dedicated VRAM counts always. On a unified-memory APU the GPU also draws
    from system RAM through GTT: GTT used counts as used, and free GTT counts as
    available, capped by MemAvailable less ``host_reserve_mb``. A discrete GPU
    counts VRAM only. None when a counter is unreadable or implausible
    (used > total), or on an APU when MemAvailable cannot be read.
    """
    try:
        for card_dir in drm_root.iterdir():
            device = card_dir / "device"
            vram_total = _read_int(device / "mem_info_vram_total")
            vram_used = _read_int(device / "mem_info_vram_used")
            if vram_total is None or vram_used is None:
                continue
            if vram_used > vram_total:
                return None
            used, avail = vram_used, vram_total - vram_used
            gtt_files = (device / "mem_info_gtt_total", device / "mem_info_gtt_used")
            if any(f.exists() for f in gtt_files) and is_unified_memory_gpu(topology_dir):
                gtt_total, gtt_used = (_read_int(f) for f in gtt_files)
                if gtt_total is None or gtt_used is None or gtt_used > gtt_total:
                    return None
                ram_kb = _meminfo_available_kb(meminfo_path)
                if ram_kb is None:
                    return None
                gtt_free = min(gtt_total - gtt_used, max(0, ram_kb * 1024 - host_reserve_mb * 1024 * 1024))
                used += gtt_used
                avail += gtt_free
            return used, avail
    except Exception:
        pass
    return None


def get_available_gpu_memory_mb(
    drm_root: Path = DRM_SYSFS_ROOT,
    meminfo_path: Path = MEMINFO_PATH,
    topology_dir: Path = KFD_TOPOLOGY_NODES,
    host_reserve_mb: int = EMBEDDING_RAM_THRESHOLD_MB,
) -> int | None:
    """Get memory the GPU can still allocate, in MB, from AMDGPU sysfs, or None.

    See get_gpu_memory_pool_bytes; ``host_reserve_mb`` of RAM (default the
    embedding RAM threshold) is kept for the host before GTT is counted.
    """
    pool = get_gpu_memory_pool_bytes(drm_root, meminfo_path, topology_dir, host_reserve_mb)
    return None if pool is None else pool[1] // (1024 * 1024)


def get_available_system_ram_mb() -> int | None:
    """Get available system RAM in MB from /proc/meminfo, or None if unavailable."""
    try:
        meminfo = Path("/proc/meminfo").read_text()
        for line in meminfo.splitlines():
            if line.startswith("MemAvailable:"):
                # MemAvailable is in kB
                kb = int(line.split()[1])
                return kb // 1024
    except Exception:
        pass
    return None


# KFD (the amdgpu compute driver) lists each process's hardware queues under
# this directory; a queue whose ``type`` is 1 is an SDMA (copy) queue. Every
# process that opens a GPU context holds one for its lifetime.
KFD_PROC_DIR = Path("/sys/class/kfd/kfd/proc")
KFD_TOPOLOGY_DIR = Path("/sys/class/kfd/kfd/topology/nodes")
_KFD_SDMA_QUEUE_TYPE = "1"


def get_sdma_queue_headroom(
    proc_dir: Path = KFD_PROC_DIR, topology_dir: Path = KFD_TOPOLOGY_DIR
) -> tuple[int, int] | None:
    """Return (SDMA queues in use, SDMA queue capacity) for AMD GPUs, or None.

    The capacity is the topology's engines times queues per engine, summed over
    GPU nodes. When every queue is taken, the next process to open a GPU
    context fails to get one, the condition that has frozen an iGPU host. A
    host without KFD, or one whose readings are unreadable, returns None.
    """
    try:
        capacity = 0
        for node in topology_dir.iterdir():
            props = {}
            for line in (node / "properties").read_text().splitlines():
                key, _, value = line.partition(" ")
                props[key] = value
            capacity += int(props.get("num_sdma_engines", 0)) * int(
                props.get("num_sdma_queues_per_engine", 0)
            )
        if capacity <= 0:
            return None
        in_use = 0
        for proc in proc_dir.iterdir():
            queues = proc / "queues"
            if not queues.is_dir():
                continue
            for queue in queues.iterdir():
                try:
                    if (queue / "type").read_text().strip() == _KFD_SDMA_QUEUE_TYPE:
                        in_use += 1
                except OSError:
                    continue  # the process exited mid-scan
        return in_use, capacity
    except Exception:
        return None
