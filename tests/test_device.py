"""The host's devices (models/device.py): which one ``auto`` means, and what the figures ask of torch."""

from models import device as devices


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
