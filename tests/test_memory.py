from models import memory


def write_repo(cache, repo_id, files):
    """A Hub cache entry as huggingface_hub lays it out: blobs, a snapshot of links, a ref."""
    repo = cache / f"models--{repo_id.replace('/', '--')}"
    snapshot = repo / "snapshots" / "abc123"
    snapshot.mkdir(parents=True)
    (repo / "blobs").mkdir()
    (repo / "refs").mkdir()
    (repo / "refs" / "main").write_text("abc123")
    for i, (name, size) in enumerate(files.items()):
        blob = repo / "blobs" / f"blob{i}"
        blob.write_bytes(b"x" * size)
        (snapshot / name).symlink_to(blob)


def test_cached_weights_counts_weight_files_only(tmp_path):
    write_repo(tmp_path, "org/model", {"config.json": 10, "model.safetensors": 1000})
    write_repo(tmp_path, "org/config-only", {"config.json": 10})
    weights = memory.cached_weights(tmp_path)
    assert set(weights) == {"org/model"}
    assert weights["org/model"] >= 1000
    assert memory.cached_weights(tmp_path / "missing") == {}


def test_local_weights_of_a_model_directory(tmp_path):
    (tmp_path / "model.safetensors").write_bytes(b"x" * 300)
    (tmp_path / "tokenizer.json").write_bytes(b"x" * 50)
    assert memory.local_weights(str(tmp_path)) == 300
    assert memory.local_weights("org/not-a-dir") == 0


def test_a_gpu_holds_nothing_before_torch_is_imported(monkeypatch):
    """DEFAULT_DEVICE=cuda or mps names the device without importing torch: a model loaded with no estimate is
    measured from 0 on the device, not from this process's RAM."""
    import sys

    monkeypatch.delitem(sys.modules, "torch", raising=False)
    assert memory.device_bytes("cuda") == memory.device_bytes("mps") == 0
    assert memory.free_bytes("cuda") is None


def test_torch_still_being_imported_is_not_looked_at(monkeypatch):
    """While a model loading beside another imports torch in its thread, the module is half made (no cuda yet): the
    memory figures and the dashboard's GPUs go without it, rather than fail."""
    import importlib.machinery
    import sys
    import types

    from monitoring import system

    half = types.ModuleType("torch")
    half.__spec__ = importlib.machinery.ModuleSpec("torch", None)
    half.__spec__._initializing = True
    monkeypatch.setitem(sys.modules, "torch", half)
    assert memory._torch() is None
    assert system._gpus() == []
