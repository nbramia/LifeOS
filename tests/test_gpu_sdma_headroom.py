"""SDMA queue headroom read from a synthetic KFD sysfs tree."""
import pytest

from api.services.gpu_memory import get_sdma_queue_headroom

pytestmark = pytest.mark.unit


def _node(topology, name, engines, per_engine):
    node = topology / name
    node.mkdir(parents=True)
    (node / "properties").write_text(
        f"cpu_cores_count 0\nnum_sdma_engines {engines}\nnum_sdma_queues_per_engine {per_engine}\n"
    )


def _proc(procs, pid, types):
    for i, t in enumerate(types):
        q = procs / str(pid) / "queues" / str(i)
        q.mkdir(parents=True)
        (q / "type").write_text(f"{t}\n")


def test_counts_sdma_queues_across_processes(tmp_path):
    topology, procs = tmp_path / "nodes", tmp_path / "proc"
    _node(topology, "0", 0, 0)  # the CPU node
    _node(topology, "1", 1, 6)
    _proc(procs, 100, [0, 0, 1, 0])
    _proc(procs, 200, [0, 1])
    (procs / "300").mkdir()  # a process with no queues directory

    assert get_sdma_queue_headroom(procs, topology) == (2, 6)


def test_no_sdma_capacity_reads_as_unknown(tmp_path):
    topology, procs = tmp_path / "nodes", tmp_path / "proc"
    _node(topology, "0", 0, 0)
    procs.mkdir()

    assert get_sdma_queue_headroom(procs, topology) is None


def test_missing_kfd_reads_as_unknown(tmp_path):
    assert get_sdma_queue_headroom(tmp_path / "proc", tmp_path / "nodes") is None
