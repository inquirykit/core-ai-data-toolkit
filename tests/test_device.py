"""The host's devices (models/device.py): which one ``auto`` means, and what the figures ask of torch."""

import pytest

from models import device as devices

# The real figure, which tests/conftest.py replaces for every other test.
FREE_BYTES = devices.free_bytes


@pytest.fixture(autouse=True)
def the_host_is_asked(monkeypatch):
    monkeypatch.setattr(devices, "free_bytes", FREE_BYTES)


def test_auto_is_told_without_importing_torch_where_the_install_or_host_says_it(monkeypatch, tmp_path):
    """Starting the service does not import torch (about a second and 175 MB) to ask what the host says."""
    import platform
    import sys
    from importlib import metadata
    from types import SimpleNamespace

    gpu = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: True), backends=SimpleNamespace())
    monkeypatch.setitem(sys.modules, "torch", gpu)  # what importing torch would give, were it asked
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(devices, "GPU_DEVICES", (str(tmp_path / "nvidia"), str(tmp_path / "dxg")))
    monkeypatch.setattr(metadata, "version", lambda name: "2.9.1+cpu")
    assert devices.resolve("auto") == "cpu"
    monkeypatch.setattr(metadata, "version", lambda name: "2.9.1")
    assert devices.resolve("auto") == "cpu"  # no NVIDIA driver
    monkeypatch.setattr(metadata, "version", lambda name: "2.9.1+rocm6.4")
    assert devices.resolve("auto") == "cuda"
    monkeypatch.setattr(metadata, "version", lambda name: "2.9.1")
    (tmp_path / "dxg").write_text("")  # WSL2's GPU
    assert devices.resolve("auto") == "cuda"
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    del sys.modules["torch"]
    monkeypatch.setattr(devices, "_virtual_mac", lambda: False)
    assert devices.resolve("auto") == "mps" and "torch" not in sys.modules
    assert devices.resolve("cpu") == "cpu"
    # A virtual Mac may have no Metal: torch says.
    no_metal = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False),
                               backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False)))
    monkeypatch.setitem(sys.modules, "torch", no_metal)
    monkeypatch.setattr(devices, "_virtual_mac", lambda: True)
    assert devices.resolve("auto") == "cpu"



def test_a_mac_is_virtual_when_sysctl_says_so_or_cannot_tell(monkeypatch):
    """kern.hv_vmm_present is 0 on a Mac's own hardware and 1 in a virtual machine, whose guest Metal may reach no GPU;
    a Mac that cannot be asked (no sysctl, a timeout, no such key) is taken for a virtual one, so torch is asked."""
    import subprocess
    from types import SimpleNamespace

    def answering(stdout):
        return lambda *args, **kwargs: SimpleNamespace(stdout=stdout)

    monkeypatch.setattr(subprocess, "run", answering("0\n"))
    assert devices._virtual_mac() is False
    monkeypatch.setattr(subprocess, "run", answering("1\n"))
    assert devices._virtual_mac() is True
    monkeypatch.setattr(subprocess, "run", answering(""))  # the key is not there
    assert devices._virtual_mac() is True

    def failing(error):
        def run(*args, **kwargs):
            raise error
        return run

    monkeypatch.setattr(subprocess, "run", failing(FileNotFoundError("sysctl")))
    assert devices._virtual_mac() is True
    monkeypatch.setattr(subprocess, "run", failing(subprocess.TimeoutExpired("sysctl", 5)))
    assert devices._virtual_mac() is True

def test_a_gpu_holds_nothing_before_torch_is_imported(monkeypatch):
    """DEFAULT_DEVICE=cuda or mps names the device without importing torch: a model loaded with no estimate is
    measured from 0 on the device, not from this process's RAM."""
    monkeypatch.setattr(devices, "imported_torch", lambda: None)
    assert devices.device_bytes("cuda") == devices.device_bytes("mps") == 0
    assert devices.free_bytes("cuda") is None


def test_torch_still_being_imported_is_not_looked_at(monkeypatch):
    """While a model loading beside another imports torch in its thread, the module is half made (no cuda yet): the
    memory figures and the dashboard's GPUs go without it, rather than fail."""
    import importlib.machinery
    import sys
    import types

    half = types.ModuleType("torch")
    half.__spec__ = importlib.machinery.ModuleSpec("torch", None)
    half.__spec__._initializing = True
    monkeypatch.setitem(sys.modules, "torch", half)
    assert devices.imported_torch() is None
    assert devices.gpus() == []


def test_a_cuda_device_is_cuda_to_every_check():
    """Its pool, the dtype auto loads it in and where its weights are placed ask one question (``is_cuda``), with
    the GPU's index or without, so no two checks disagree."""
    from models.base import dtype_name

    for device in ("cuda", "cuda:1"):
        assert devices.is_cuda(device) and devices.pool(device) == "gpu" and dtype_name(None, device) == "float16"
    for device in ("cpu", "mps"):
        assert not devices.is_cuda(device) and devices.pool(device) == "ram" and dtype_name(None, device) == "float32"


def test_releasing_memory_always_trims_the_heap_and_asks_no_torch_being_imported(monkeypatch):
    """A model unloaded leaves freed heap behind whether or not torch was ever imported (a rules model, an AutoGluon
    predictor's client); and torch half made in another thread (a model loading beside it) is not looked at."""
    import importlib.machinery
    import sys
    import types

    trimmed = []
    monkeypatch.setattr(devices, "trim_heap", lambda: trimmed.append(True))
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    devices.release()
    assert trimmed == [True] and "torch" not in sys.modules
    half = types.ModuleType("torch")
    half.__spec__ = importlib.machinery.ModuleSpec("torch", None)
    half.__spec__._initializing = True
    monkeypatch.setitem(sys.modules, "torch", half)
    devices.release()  # it has no cuda yet: asking would fail
    assert trimmed == [True, True]
