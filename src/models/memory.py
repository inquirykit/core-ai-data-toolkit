"""
How much memory a model needs.

The cache budgets loaded models by their size: an estimate made before
loading (from safetensors headers, so nothing is downloaded or allocated) or,
when there is no estimate, what loading actually took. What a device holds and
has free, and which memory a device's models take, are models/device.py's.
"""

import json
import logging
import os
import struct
from collections.abc import Sequence
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

GB = 1024 ** 3

# Weights are not everything: activations, the KV cache and allocator slack
# come on top. Accelerate's estimator suggests up to 20% for inference.
OVERHEAD = 1.2

# Bytes per element of the dtypes safetensors headers name.
_DTYPE_BYTES = {
    "F64": 8, "I64": 8, "U64": 8,
    "F32": 4, "I32": 4, "U32": 4,
    "F16": 2, "BF16": 2, "I16": 2, "U16": 2,
    "F8_E4M3": 1, "F8_E5M2": 1, "I8": 1, "U8": 1, "BOOL": 1,
}


# Bytes per element of the dtypes a model is loaded in, by torch's names for them (torch_dtype).
_TORCH_DTYPE_BYTES = {
    "float64": 8, "double": 8, "int64": 8, "long": 8,
    "float32": 4, "float": 4, "int32": 4, "int": 4,
    "float16": 2, "half": 2, "bfloat16": 2, "int16": 2, "short": 2,
    "float8_e4m3fn": 1, "float8_e5m2": 1, "int8": 1, "uint8": 1, "bool": 1,
}


def element_size(dtype: Any) -> int | None:
    """Bytes per parameter of ``dtype``, torch's name for it (or a torch dtype a model gave); None for one unknown,
    whose model is sized in the dtypes it is stored in."""
    if isinstance(dtype, str):
        return _TORCH_DTYPE_BYTES.get(dtype)
    return getattr(dtype, "itemsize", None)


# ---------------------------------------------------------------- estimates
def _header_params(path: Path) -> dict[str, int]:
    """dtype -> parameter count, read from one safetensors file's header."""
    with path.open("rb") as f:
        (length,) = struct.unpack("<Q", f.read(8))
        header = json.loads(f.read(length))
    counts: dict[str, int] = {}
    for name, tensor in header.items():
        if name == "__metadata__":
            continue
        n = 1
        for dim in tensor["shape"]:
            n *= dim
        counts[tensor["dtype"]] = counts.get(tensor["dtype"], 0) + n
    return counts


def _local_dir(model_id: str) -> Path | None:
    """A directory holding the model's files without downloading: a path, or the Hub cache."""
    path = Path(model_id).expanduser()
    if path.is_dir():
        return path
    try:
        from huggingface_hub import snapshot_download

        return Path(snapshot_download(model_id, local_files_only=True, allow_patterns=["*.json"]))
    except Exception:
        return None


def _param_counts(model_id: str) -> dict[str, int] | None:
    local = _local_dir(model_id)
    if local is not None:
        files = sorted(local.glob("*.safetensors"))
        if files:
            counts: dict[str, int] = {}
            for file in files:
                for dtype, n in _header_params(file).items():
                    counts[dtype] = counts.get(dtype, 0) + n
            return counts
    if os.environ.get("HF_HUB_OFFLINE", "").lower() in ("1", "true", "yes"):
        return None
    try:
        from huggingface_hub import get_safetensors_metadata

        return dict(get_safetensors_metadata(model_id, timeout=10).parameter_count)
    except Exception:
        return None


def estimate_bytes(model_id: str, element_size: int | None = None) -> int | None:
    """Memory ``model_id`` needs once loaded, or None when it cannot be told.

    ``element_size`` is the bytes per parameter of the dtype it will be
    loaded in; None keeps the dtypes it is stored in.
    """
    try:
        counts = _param_counts(model_id)
    except Exception:
        logger.debug("No size estimate for %s", model_id, exc_info=True)
        return None
    if not counts:
        return None
    total = sum(n * (element_size or _DTYPE_BYTES.get(dtype, 4)) for dtype, n in counts.items())
    return int(total * OVERHEAD)


# ----------------------------------------------------------------- on disk
_WEIGHT_SUFFIXES = (".safetensors", ".bin", ".gguf", ".pt", ".pth", ".npz", ".ckpt")


def cached_weights(cache_dir: Path | None = None) -> dict[str, int]:
    """Hub model ID -> bytes of weight files in the local Hub cache, for models with any.

    One scan of the cache (``cache_dir``, default the Hub's), no network. A
    repo holding only its config (left by a size estimate, say) is not
    counted as downloaded.
    """
    try:
        from huggingface_hub import scan_cache_dir

        repos = scan_cache_dir(cache_dir).repos
    except Exception:
        logger.debug("Could not scan the Hub cache", exc_info=True)
        return {}
    out: dict[str, int] = {}
    for repo in repos:
        if repo.repo_type != "model":
            continue
        # Revisions share blobs; count each once.
        blobs = {
            f.blob_path: f.size_on_disk
            for revision in repo.revisions for f in revision.files
            if f.file_name.endswith(_WEIGHT_SUFFIXES)
        }
        if blobs:
            out[repo.repo_id] = sum(blobs.values())
    return out


def local_weights(model_id: str) -> int:
    """Bytes of weight files when ``model_id`` is a local directory or weight file (a GGUF), else 0."""
    path = Path(model_id).expanduser()
    if path.is_file():
        return path.stat().st_size if path.name.endswith(_WEIGHT_SUFFIXES) else 0
    if not path.is_dir():
        return 0
    return sum(f.stat().st_size for f in path.iterdir() if f.is_file() and f.name.endswith(_WEIGHT_SUFFIXES))


def command_weight_files(argv: Sequence[str]) -> dict[Path, int]:
    """The weight files, and folders holding some, that the arguments of a server started with ``argv`` name
    (``--model x.gguf``, ``--mmproj=y.gguf``, an MLX model's folder), with their bytes."""
    found = {}
    for arg in argv:
        value = arg.partition("=")[2] if arg.startswith("-") else arg
        if not value:
            continue
        try:
            path = Path(value).expanduser()
            size = (path.stat().st_size if path.is_file() and path.name.endswith(_WEIGHT_SUFFIXES)
                    else local_weights(value) if path.is_dir() else 0)
        except (OSError, RuntimeError):  # RuntimeError: ~name of no user
            continue
        if size:
            found[path] = size
    return found


def command_weights(argv: Sequence[str]) -> int | None:
    """Memory a server started with ``argv`` needs, from the weight files it names (``command_weight_files``), or
    None when it names none. A GGUF or MLX server's weights are no safetensors on the Hub, so this is how such a
    server is sized."""
    return int(sum(command_weight_files(argv).values()) * OVERHEAD) or None
