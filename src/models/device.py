"""
The host's devices: which one models run on, the memory each device's models hold and has free, how work on an
Apple GPU takes turns, and giving memory back.

``resolve`` tells what ``auto`` means here, without importing torch where the install or the host says it: torch
costs about a second and 175 MB at startup, for a service that may only ever forward to model servers. The figures
ask torch only once a model has imported it (``imported_torch``), since nothing is on a GPU before that, and
importing it just to measure would cost that second for nothing.

A CUDA GPU has memory of its own, so beside one, the models on it and the models in RAM are counted apart
(``pool``). On a Mac the GPU shares the RAM: one memory, as on a machine without a GPU.

PyTorch's MPS backend is not thread-safe: two models using an Apple GPU at once (generating, or one loading while
another generates) crash the process with a failed Metal assertion. Work on MPS therefore takes turns
(``one_at_a_time``); CPU and CUDA models still run in parallel.
"""

import contextlib
import ctypes
import os
import platform
import sys
import threading
from importlib import metadata
from typing import Any
from collections.abc import Callable

from .memory import GB

# There on a Linux host with NVIDIA's kernel driver, in a container given its GPUs, and in WSL2 (its GPU, /dev/dxg).
GPU_DEVICES = ("/proc/driver/nvidia/version", "/dev/dxg")

# Held by work on MPS, which takes turns across all models (the module's docstring).
_MPS_LOCK = threading.Lock()


# ------------------------------------------------------------ which device
def _virtual_mac() -> bool:
    """Whether this Mac is a virtual machine, whose guest Metal may not reach a GPU: torch is asked then (and when
    it cannot be told)."""
    import subprocess

    from core import procs

    try:
        found = subprocess.run(["sysctl", "-n", "kern.hv_vmm_present"], capture_output=True, text=True, timeout=5,
                               env=procs.child_env())
    except (OSError, subprocess.SubprocessError):
        return True
    return found.stdout.strip() != "0"


def resolve(requested: str = "auto") -> str:
    """Resolve 'auto' to the best available torch device, else honor the request. Told without importing torch where
    the install or the host says it: torch's CPU build (Linux's default install), Apple silicon (MPS) but in a virtual
    machine, a Linux host without a GPU of NVIDIA's (unless torch is a ROCm build, which finds AMD's GPUs as CUDA)."""
    if requested and requested != "auto":
        return requested
    try:
        version = metadata.version("torch")
    except metadata.PackageNotFoundError:
        return "cpu"
    if version.endswith("+cpu"):
        return "cpu"
    if sys.platform == "darwin" and platform.machine() == "arm64" and not _virtual_mac():
        return "mps"
    if sys.platform == "linux" and "+rocm" not in version and not any(map(os.path.exists, GPU_DEVICES)):
        return "cpu"
    try:
        import torch
    except ImportError:
        return "cpu"
    if torch.cuda.is_available():
        return "cuda"
    mps = getattr(torch.backends, "mps", None)
    if mps is not None and mps.is_available():
        return "mps"
    return "cpu"


def is_cuda(device: str) -> bool:
    """Whether ``device`` is a CUDA GPU ("cuda", or one by its index, "cuda:1"): the one question every check asks."""
    return device == "cuda" or device.startswith("cuda:")


def imported_torch():
    """torch if a model already imported it; never import it just to measure. Not while a thread is still importing it
    (a model loading beside this one): the module half made has no ``cuda`` or ``mps`` yet."""
    torch = sys.modules.get("torch")
    return None if torch is None or getattr(torch.__spec__, "_initializing", False) else torch


# ------------------------------------------------------------------ memory
def pool(device: str) -> str:
    """The memory a model on ``device`` takes: "gpu" for a CUDA GPU's own, else "ram" (an MPS GPU shares it)."""
    return "gpu" if is_cuda(device) else "ram"


def device_bytes(device: str) -> int:
    """Memory this process holds on ``device``: what the allocator reserved, not just what tensors use."""
    torch = imported_torch()
    if torch is None and (is_cuda(device) or device == "mps"):
        return 0  # nothing imported torch (DEFAULT_DEVICE names the device without it), so nothing is on the GPU
    if is_cuda(device) and torch is not None and torch.cuda.is_available():
        return torch.cuda.memory_reserved()
    if device == "mps" and torch is not None and torch.backends.mps.is_available():
        return torch.mps.driver_allocated_memory()
    return rss_bytes()


def rss_bytes() -> int:
    try:
        import psutil

        return psutil.Process(os.getpid()).memory_info().rss
    except ImportError:
        return 0


def free_bytes(device: str) -> int | None:
    """Memory still free for a new model on ``device``, across every process, or None if unknown.

    On a Mac the GPU shares system memory, so free system memory is the
    figure that also accounts for model servers running beside this process.
    A CUDA GPU's is unknown until a model has imported torch, which sizing a
    model does not (the first GET /models/estimate shows none).
    """
    torch = imported_torch()
    if is_cuda(device):
        if torch is None or not torch.cuda.is_available():
            return None  # the RAM free says nothing of the GPU's
        free, _total = torch.cuda.mem_get_info()
        return free
    try:
        import psutil

        return psutil.virtual_memory().available
    except ImportError:
        return None


def describe(device: str) -> dict[str, Any]:
    """The device figures /models/status and /admin show."""
    free = free_bytes(device)
    return {
        "device_memory_gb": device_bytes(device) / GB,
        "free_memory_gb": None if free is None else free / GB,
    }


def gpus() -> list[dict[str, Any]]:
    """The CUDA GPUs and what this process holds on each, for the /admin dashboard; none until a model imported
    torch (``imported_torch``)."""
    torch = imported_torch()
    if torch is None or not torch.cuda.is_available():
        return []
    found = []
    for index in range(torch.cuda.device_count()):
        props = torch.cuda.get_device_properties(index)
        found.append({
            "index": index,
            "name": props.name,
            "allocated_gb": torch.cuda.memory_allocated(index) / GB,
            "reserved_gb": torch.cuda.memory_reserved(index) / GB,
            "total_gb": props.total_memory / GB,
        })
    return found


# --------------------------------------------------------- turns, release
def one_at_a_time(fn: Callable, *args, **kwargs) -> Any:
    """``fn`` run while no other model's work runs on MPS (the module's docstring)."""
    with _MPS_LOCK:
        return fn(*args, **kwargs)


def trim_heap() -> None:
    """Hand freed heap memory back to the OS (glibc keeps it otherwise, so RSS only grows)."""
    if not sys.platform.startswith("linux"):
        return
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL("libc.so.6").malloc_trim(0)


def release() -> None:
    """Run the GC, drop cached device allocations and hand freed heap back to the OS, which it does whether or not a
    model imported torch: one that never did (rules, a predictor's client) leaves freed heap behind too."""
    import gc

    gc.collect()
    # Not imported yet, torch holds no memory to give back; importing it here would hold up the next load a second, and
    # torch half made by a model loading beside this one has no cuda yet.
    torch = imported_torch()
    if torch is not None:
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        mps = getattr(torch.backends, "mps", None)
        if mps is not None and mps.is_available() and hasattr(torch, "mps"):
            torch.mps.empty_cache()
    trim_heap()
