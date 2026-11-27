"""
A case of a workspace as one ZIP file, to hand to someone who checks it
without this service. Each capture's files are copied as they are kept
(files.py): the exact bytes that were hashed and signed, the signature, the
time stamp token once granted, and the captured files. ``case.json`` lists the
captures in the ledger's order with their hashes, and the case's tags, notes
and to-dos, which are never part of a record; a file a capture should have
that is not on disk is named in its ``missing``. README.txt says how to check
it.
"""

import json
import zipfile
from pathlib import Path
from typing import Any

from .files import CaptureFiles
from .record import is_valid_artifact_name, now_iso

README = """Evidence: case {name} of workspace {workspace}, exported {exported}.

Each folder under captures/ is one capture, named by its place in the
workspace's ledger and its id:

  record.json   the record exactly as it was hashed and signed
  record.sig    its Ed25519 signature (64 raw bytes)
  record.tsr    an RFC 3161 time stamp of its SHA-256, once one was granted
  artifacts/    the captured files the record lists, each with its SHA-256

To check a capture without the service that made it:

  1. Its SHA-256 is the recordHash case.json gives it:
       sha256sum record.json
  2. The signature is the signing key's (public-key.pem):
       openssl pkeyutl -verify -pubin -inkey public-key.pem -rawin -in record.json -sigfile record.sig
  3. Each file in artifacts/ has the sha256 record.json lists for it.
  4. The time stamp covers the record (with the time stamp authority's certificate):
       openssl ts -verify -data record.json -in record.tsr -CAfile <the authority's CA file>

Each record names the hash of the workspace's record before it
(prevRecordHash), which may be in another case: the service's GET
/evidence/verify checks the whole chain. Tags, notes and to-dos (case.json)
were added after the captures and are not signed. A capture's "missing" in
case.json names a file it should have that was not on the service's disk.
"""


def _artifacts_of(record: Path) -> list[str]:
    """The names of the files a record lists (none when it cannot be read: its own absence is noted)."""
    try:
        listed = json.loads(record.read_bytes()).get("artifacts") or []
    except (OSError, ValueError, AttributeError):
        return []
    return [a["name"] for a in listed if isinstance(a, dict) and is_valid_artifact_name(a.get("name"))]


def write_case(path: Path, *, workspace: str, case: dict[str, Any], rows: list[dict[str, Any]], files: CaptureFiles,
               annotations: list[dict[str, Any]], todos: list[dict[str, Any]], public_pem: str) -> None:
    """Write the case's ZIP to ``path``: its captures' rows (the ledger's, in its order) with their files, and what
    case.json and README.txt say of them. Large files are read from disk as they are written."""
    exported = now_iso()
    captures = []
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for row in rows:
            folder = f"captures/{int(row['seq']):06d}-{row['capture_id']}"
            directory = files.capture_dir(row["capture_id"])
            expected = ["record.json", "record.sig"] + (["record.tsr"] if row.get("tsa_gen_time") else [])
            listed = _artifacts_of(directory / "record.json")
            missing = []
            for name in expected + [f"artifacts/{a}" for a in listed]:
                if (directory / name).is_file():
                    bundle.write(directory / name, f"{folder}/{name}")
                else:
                    missing.append(name)
            entry = {"folder": folder, "seq": int(row["seq"]), "captureId": row["capture_id"],
                     "receivedAt": row["received_at"], "url": row.get("url"), "title": row.get("title"),
                     "recordHash": row["record_hash"], "signature": row["signature"],
                     "timestampedAt": row.get("tsa_gen_time")}
            captures.append({**entry, "missing": missing} if missing else entry)
        about = {"workspace": workspace, "case": case, "exportedAt": exported, "captures": captures,
                 "annotations": annotations, "todos": todos}
        bundle.writestr("case.json", json.dumps(about, ensure_ascii=False, indent=2))
        bundle.writestr("public-key.pem", public_pem)
        bundle.writestr("README.txt", README.format(name=case["name"], workspace=workspace, exported=exported))
