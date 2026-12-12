"""
The Hugging Face Hub cache, as a model's load reads it: which commit of a repo
its weights are (``commit_of``), so a loaded model can say what answered
(models/base.py); ``delete_repo`` frees the disk of one. Weights are
downloaded by the load itself, on first use.
"""

import os
import re
import shutil
from pathlib import Path

from core.errors import Refused


def cache_dir() -> Path:
    from huggingface_hub import constants

    return Path(constants.HF_HUB_CACHE)


def repo_dir(repo_id: str) -> Path:
    from huggingface_hub.file_download import repo_folder_name

    return cache_dir() / repo_folder_name(repo_id=repo_id, repo_type="model")


def repo_of(path: Path) -> tuple[str, str] | None:
    """The repo and commit whose snapshot in the Hub cache ``path`` is, or is in (``<cache>/models--org--name/
    snapshots/<commit>[/...]``, as ``hf download`` leaves it); None for a path outside the cache."""
    try:
        parts = Path(os.path.abspath(Path(path).expanduser())).relative_to(os.path.abspath(cache_dir())).parts
    except (ValueError, OSError, RuntimeError):
        return None
    if len(parts) < 3 or not parts[0].startswith("models--") or parts[1] != "snapshots":
        return None
    return parts[0].removeprefix("models--").replace("--", "/"), parts[2]


def commit_of(repo_id: str, revision: str | None = None) -> str | None:
    """The commit of ``repo_id`` that ``revision`` (a branch or tag, the default branch when None) names in the Hub
    cache: the one a load from the cache reads. A commit given is itself; None for a local path, a repo not in the
    cache, or anything that cannot be read."""
    if revision and re.fullmatch(r"[0-9a-f]{40}", revision):
        return revision
    try:
        if Path(repo_id).exists():
            return None
        ref = repo_dir(repo_id) / "refs" / (revision or "main")
        commit = ref.read_text().strip() if ref.is_file() else ""
    except Exception:  # a name that is no repo's, a cache that cannot be read
        return None
    return commit if re.fullmatch(r"[0-9a-f]{40}", commit) else None


def delete_repo(repo_id: str) -> int | None:
    """Delete ``repo_id``'s folder in the Hub cache, every revision of it: the bytes it freed, or None when the cache
    holds no copy of it. Nothing outside the cache is touched; the next load downloads it again."""
    from huggingface_hub import scan_cache_dir

    if not cache_dir().is_dir():
        return None
    for repo in scan_cache_dir(cache_dir()).repos:
        if repo.repo_type == "model" and repo.repo_id == repo_id:
            if repo.repo_path.is_symlink():
                raise Refused(f"{repo_id}'s folder in the Hub cache is a link to {repo.repo_path.resolve()}: "
                              f"delete it there")
            shutil.rmtree(repo.repo_path)
            return repo.size_on_disk
    return None
