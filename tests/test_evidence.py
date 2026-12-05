import asyncio
import hashlib
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from api import app as app_module  # noqa: E402
from api import evidence_routes  # noqa: E402
from core.config import Config  # noqa: E402
from evidence.enrich import hosts_of  # noqa: E402
from evidence import GENESIS_HASH, verify_uploads  # noqa: E402
from core.errors import Refused  # noqa: E402
from evidence.record import is_valid_artifact_name  # noqa: E402
from evidence.store import OWNER, TABLES  # noqa: E402
from evidence.tsa import SHA256_OID, TsaError, build_request, inspect  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"fake image bytes " * 100
HTML = b"<html><body>hello</body></html>"
FIXED_KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
FIXED_FINGERPRINT = hashlib.sha256(
    FIXED_KEY.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
).hexdigest()


class FakeEnrich:
    """Stands in for the enrichers runner: answers at once, except for one host that never does."""

    def __init__(self):
        self.calls = []

    async def enrich(self, value, type_=None, names=None, refresh=False):
        self.calls.append(value)
        if value == "slow.example":
            await asyncio.sleep(3600)
        kind = "ipv4" if value[0].isdigit() else "domain"
        return {"value": value, "type": kind, "results": [{"enricher": "fake", "status": "ok", "outputs": {"seen": True}}],
                "merged": {"seen": True}, "sources": {"seen": "fake"}}


@pytest.fixture(scope="module")
def client():
    key_file = Path(Config.EVIDENCE_KEY_FILE)
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_bytes(FIXED_KEY.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ))
    real_enrichers = app_module.app.state.enrichers
    app_module.app.state.enrichers = FakeEnrich()
    try:
        with TestClient(app_module.app) as c:
            yield c
    finally:
        app_module.app.state.enrichers = real_enrichers


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def metadata(case_id="inbox", artifacts=None, **extra):
    base = {
        "caseId": case_id,
        "artifacts": artifacts if artifacts is not None else [{"name": "screenshot.png", "sha256": sha(PNG), "size": len(PNG), "mediaType": "image/png"}],
        "page": {"documentUrl": "https://example.com/page?x=1", "tabUrl": "https://example.com/page?x=1", "title": "Example"},
        "network": {"mainFrame": {"ip": "93.184.216.34", "status": 200,
                                  "redirects": [{"from": "http://example.com/", "to": "https://example.com/page?x=1"}]}},
        "note": "a note",
    }
    base.update(extra)
    return base


def upload(client, meta, files=None, headers=None, workspace=None):
    files = files if files is not None else {"screenshot.png": (PNG, "image/png")}
    parts = [("file", (name, data, ctype)) for name, (data, ctype) in files.items()]
    path = f"/evidence/captures?workspace={workspace}" if workspace else "/evidence/captures"
    return client.post(path, data={"metadata": json.dumps(meta)}, files=parts, headers=headers or {})


# ------------------------------------------------------------ pure parts
def test_artifact_names():
    assert is_valid_artifact_name("screenshot.png")
    assert is_valid_artifact_name("page.mhtml") and is_valid_artifact_name("dom-1_2.html")
    for bad in ("", ".hidden", "Upper.png", "a/b", "a b", "ä", "x" * 101, None, 3):
        assert not is_valid_artifact_name(bad)


def test_verify_uploads_checks_sizes_and_order():
    meta = {"artifacts": [{"name": "b.txt", "sha256": sha(b"b")}, {"name": "a.txt", "sha256": sha(b"a"), "size": 1}]}
    verified = verify_uploads(meta, {"a.txt": b"a", "b.txt": b"b"})
    assert [a.name for a in verified] == ["b.txt", "a.txt"]
    assert verified[0].media_type == "application/octet-stream"
    with pytest.raises(Refused) as e:
        verify_uploads({"artifacts": [{"name": "a.txt", "sha256": sha(b"a"), "size": 2}]}, {"a.txt": b"a"})
    assert e.value.status == 400 and "size mismatch" in str(e.value)
    with pytest.raises(Refused):
        verify_uploads({"artifacts": []}, {})


def test_hosts_to_enrich_are_deduplicated_in_order():
    meta = metadata()
    meta["page"]["tabUrl"] = "https://other.example/"
    assert hosts_of(meta) == [("ip", "93.184.216.34"), ("host", "example.com"), ("host", "other.example")]
    assert hosts_of({"page": {"documentUrl": "about:blank"}}) == []
    assert hosts_of("junk") == []


def test_tsa_request_imprint_is_the_record_hash():
    req = build_request(PNG)
    assert req.message_imprint.hash_algorithm == SHA256_OID
    assert req.message_imprint.message == hashlib.sha256(PNG).digest()
    assert req.nonce is not None and req.cert_req


def test_tsa_inspect_rejects_garbage():
    with pytest.raises(TsaError):
        inspect(b"\x30\x03\x02\x01\x00", b"\x00" * 32)


# ----------------------------------------------------------------- routes
def test_cases(client):
    cases = client.get("/evidence/cases").json()["cases"]
    assert any(c["id"] == "inbox" and c["name"] == "Inbox" for c in cases)
    made = client.post("/evidence/cases", json={"name": "  Case one  "})
    assert made.status_code == 200
    case = made.json()["case"]
    assert case["name"] == "Case one" and case["id"] and case["createdAt"].endswith("Z")
    assert case["id"] in [c["id"] for c in client.get("/evidence/cases").json()["cases"]]
    bad = client.post("/evidence/cases", json={"name": "   "})
    assert bad.status_code == 422 and "case name" in bad.json()["detail"][0]["msg"]
    assert client.post("/evidence/cases", json={"name": "x" * 201}).status_code == 422
    assert client.get("/evidence/cases/nope/captures").status_code == 404


def test_upload_chains_signs_and_enriches(client):
    first = upload(client, metadata())
    assert first.status_code == 200, first.text
    a = first.json()
    assert a["seq"] >= 1 and a["captureId"] and a["receivedAt"].endswith("Z")
    assert len(a["signature"]) == 128 and len(a["recordHash"]) == 64
    assert a["timestamp"] == {"status": "disabled"}

    second = upload(client, metadata(), files={"screenshot.png": (PNG, "image/png")})
    assert second.status_code == 200
    b = second.json()
    assert b["seq"] == a["seq"] + 1

    detail = client.get(f"/evidence/captures/{b['captureId']}").json()
    record = detail["record"]
    assert record["schema"] == "evidence-capture/record/v3" and record["workspaceId"] == "default"
    assert record["prevRecordHash"] == a["recordHash"]
    assert record["seq"] == b["seq"] and record["captureId"] == b["captureId"] and record["caseId"] == "inbox"
    assert record["service"] == {"name": "ai-toolkit-evidence", "version": app_module.APP_VERSION, "signingKeySha256": FIXED_FINGERPRINT}
    assert record["artifacts"] == [{"name": "screenshot.png", "mediaType": "image/png", "size": len(PNG), "sha256": sha(PNG)}]
    assert record["client"]["note"] == "a note" and record["client"]["caseId"] == "inbox"
    assert detail["recordHash"] == b["recordHash"] and detail["signature"] == b["signature"]
    assert detail["timestamp"] == {"genTime": None, "error": None}

    items = record["enrichment"]["items"]
    assert [i["value"] for i in items] == ["93.184.216.34", "example.com"]
    assert items[0]["type"] == "ipv4" and items[0]["results"]["merged"] == {"seen": True}
    assert items[1]["type"] == "domain"
    assert record["enrichment"]["startedAt"] <= record["enrichment"]["finishedAt"]

    # The first record of the ledger starts the chain from the genesis hash.
    chain = client.get("/evidence/verify").json()
    assert chain["ok"] and chain["records"] >= 2 and chain["headHash"] == b["recordHash"]
    first_record = next(r for r in [client.get(f"/evidence/captures/{a['captureId']}").json()["record"]] if r["seq"] == 1)
    assert first_record["prevRecordHash"] == GENESIS_HASH

    # The files on disk: the exact signed bytes, the raw signature and the read-only artifact.
    directory = Path(Config.EVIDENCE_DIR) / "captures" / b["captureId"]
    canonical = (directory / "record.json").read_bytes()
    assert sha(canonical) == b["recordHash"]
    assert json.loads(canonical) == record
    assert (directory / "record.sig").read_bytes().hex() == b["signature"]
    FIXED_KEY.public_key().verify(bytes.fromhex(b["signature"]), canonical)
    assert (directory / "artifacts" / "screenshot.png").read_bytes() == PNG
    assert oct(os.stat(directory / "artifacts" / "screenshot.png").st_mode)[-3:] == "444"
    assert not (directory / "record.tsr").exists()


def test_listing_and_artifacts(client):
    case = client.post("/evidence/cases", json={"name": "Listing"}).json()["case"]
    one = upload(client, metadata(case_id=case["id"])).json()
    two_meta = metadata(case_id=case["id"], artifacts=[
        {"name": "screenshot.png", "sha256": sha(PNG), "mediaType": "image/png"},
        {"name": "dom.html", "sha256": sha(HTML), "mediaType": "text/html"},
    ])
    two = upload(client, two_meta, files={"screenshot.png": (PNG, "image/png"), "dom.html": (HTML, "text/html")}).json()
    listed = client.get(f"/evidence/cases/{case['id']}/captures").json()["captures"]
    assert [c["captureId"] for c in listed] == [two["captureId"], one["captureId"]]
    assert listed[0] == {
        "seq": two["seq"], "captureId": two["captureId"], "receivedAt": two["receivedAt"],
        "url": "https://example.com/page?x=1", "title": "Example", "recordHash": two["recordHash"], "timestampedAt": None,
    }
    assert client.get("/evidence/cases/inbox/captures").json()["captures"][0]["captureId"] != two["captureId"]

    got = client.get(f"/evidence/captures/{two['captureId']}/artifacts/dom.html")
    assert got.status_code == 200 and got.content == HTML and got.headers["content-type"].startswith("text/html")
    assert client.get(f"/evidence/captures/{two['captureId']}/artifacts/other.html").status_code == 404
    assert client.get(f"/evidence/captures/{two['captureId']}/artifacts/%2e%2e").status_code == 404
    assert client.get(f"/evidence/captures/{two['captureId']}/artifacts/Screenshot.png").status_code == 404
    assert client.get("/evidence/captures/nope").status_code == 404
    assert client.get("/evidence/captures/nope").json() == {"error": "unknown capture", "detail": "unknown capture"}


def test_upload_rejections(client):
    before = client.get("/evidence/verify").json()["records"]
    meta = metadata(artifacts=[{"name": "screenshot.png", "sha256": "ab" * 32, "mediaType": "image/png"}])
    r = upload(client, meta)
    assert r.status_code == 400
    assert r.json()["error"] == f"hash mismatch for screenshot.png: client said {'ab' * 32}, received {sha(PNG)}"

    r = upload(client, metadata(), files={"screenshot.png": (PNG, "image/png"), "extra.bin": (b"x", "application/octet-stream")})
    assert r.status_code == 400 and r.json()["error"] == "uploaded file extra.bin was not declared"

    r = upload(client, metadata(), files={"dom.html": (HTML, "text/html")})
    assert r.status_code == 400 and "declared but not uploaded" in r.json()["error"]

    r = upload(client, metadata(case_id="no-such-case"))
    assert r.status_code == 404 and r.json()["error"] == "unknown case"

    r = upload(client, metadata(artifacts=[{"name": "../x", "sha256": sha(PNG)}]))
    assert r.status_code == 400 and "invalid artifact name" in r.json()["error"]

    r = client.post("/evidence/captures", data={"metadata": json.dumps(metadata()), "other": "1"},
                    files=[("file", ("screenshot.png", PNG, "image/png"))])
    assert r.status_code == 400 and "unexpected field" in r.json()["error"]

    r = client.post("/evidence/captures", files=[("file", ("screenshot.png", PNG, "image/png"))])
    assert r.status_code == 400 and r.json()["error"] == "missing metadata field"

    r = client.post("/evidence/captures", data={"metadata": "{not json"}, files=[("file", ("screenshot.png", PNG, "image/png"))])
    assert r.status_code == 400 and r.json()["error"].startswith("metadata is not JSON")

    r = client.post("/evidence/captures", data={"metadata": json.dumps({"artifacts": [{"name": "a", "sha256": "0"}]})})
    assert r.status_code == 400 and r.json()["error"] == "metadata.caseId is required"
    # Nothing was appended.
    assert client.get("/evidence/verify").json()["records"] == before


def test_a_capture_is_capped_whatever_form_its_parts_take(client, monkeypatch):
    before = client.get("/evidence/verify").json()["records"]
    monkeypatch.setattr(evidence_routes, "MAX_METADATA_BYTES", 2000)
    big = json.dumps(metadata(padding="x" * 3000))
    png = [("file", ("screenshot.png", PNG, "image/png"))]
    r = client.post("/evidence/captures", data={"metadata": big}, files=png)
    assert r.status_code == 413 and "metadata" in r.json()["error"]
    # Sent as a file part, the metadata is held to the same cap.
    r = client.post("/evidence/captures", files=[("metadata", ("m.json", big, "application/json")), *png])
    assert r.status_code == 413 and "metadata" in r.json()["error"]

    # The whole body is capped, so each file is too, and it is refused before it is read into memory.
    monkeypatch.setattr(Config, "EVIDENCE_MAX_BYTES", 10_000)
    large = b"x" * 20_000
    r = upload(client, metadata(artifacts=[{"name": "big.bin", "sha256": sha(large)}]),
               files={"big.bin": (large, "application/octet-stream")})
    assert r.status_code == 413 and "EVIDENCE_MAX_BYTES" in r.json()["error"]
    assert upload(client, metadata()).status_code == 200
    assert client.get("/evidence/verify").json()["records"] == before + 1


def test_origin_guard(client, monkeypatch):
    assert client.get("/evidence/cases", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/evidence/cases", headers={"Origin": "https://evil.example"}).json()["error"] == "origin not allowed"
    assert client.get("/evidence/cases", headers={"Origin": "chrome-extension://abcdefghijklmnop"}).status_code == 200
    assert client.get("/evidence/cases", headers={"Origin": "moz-extension://1234-5678/"}).status_code == 200
    assert client.get("/evidence/cases", headers={"Origin": "null"}).status_code == 403
    monkeypatch.setattr(Config, "EVIDENCE_ALLOWED_ORIGINS", ["chrome-extension://pinned"])
    assert client.get("/evidence/cases", headers={"Origin": "chrome-extension://pinned/"}).status_code == 200
    assert client.get("/evidence/cases", headers={"Origin": "chrome-extension://other"}).status_code == 403
    r = upload(client, metadata(), headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_api_key_is_required(client, monkeypatch):
    monkeypatch.setattr(Config, "API_KEY", "client-key")
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    r = client.get("/evidence/cases")
    assert r.status_code == 401 and r.json()["error"] and r.headers["www-authenticate"] == "Bearer"
    assert client.get("/evidence/cases", headers={"X-API-Key": "client-key"}).status_code == 200
    assert client.get("/evidence/cases", headers={"Authorization": "Bearer admin-key"}).status_code == 200
    assert client.post("/evidence/timestamp-pending", headers={"X-API-Key": "client-key"}).status_code == 401
    # The admin key, but no TSA configured.
    r = client.post("/evidence/timestamp-pending", headers={"X-API-Key": "admin-key"})
    assert r.status_code == 400 and "disabled" in r.json()["error"]


def test_public_key(client):
    r = client.get("/evidence/public-key")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-pem-file")
    assert r.text.startswith("-----BEGIN PUBLIC KEY-----")
    key = serialization.load_pem_public_key(r.content)
    raw = key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    assert hashlib.sha256(raw).hexdigest() == FIXED_FINGERPRINT
    assert client.get("/evidence/verify").json()["signingKeySha256"] == FIXED_FINGERPRINT
    assert Path(Config.EVIDENCE_KEY_FILE).with_name("ed25519.pub.pem").read_text() == r.text


def test_enrichment_timeout_and_skip(client, monkeypatch):
    monkeypatch.setattr(Config, "EVIDENCE_ENRICH_TIMEOUT", 0.2)
    meta = metadata()
    meta["page"]["tabUrl"] = "https://slow.example/"
    r = upload(client, meta)
    assert r.status_code == 200
    items = client.get(f"/evidence/captures/{r.json()['captureId']}").json()["record"]["enrichment"]["items"]
    assert items[-1] == {"value": "slow.example", "type": "host", "error": "timeout"}
    assert "results" in items[0]

    monkeypatch.setattr(Config, "EVIDENCE_ENRICH", False)
    r = upload(client, metadata())
    assert client.get(f"/evidence/captures/{r.json()['captureId']}").json()["record"]["enrichment"] == {"skipped": True}


def test_verify_detects_tampering(client):
    report = client.get("/evidence/verify").json()
    assert report["ok"] and report["records"] > 0 and report["timestamped"] == 0
    assert report["issues"] and all(i["severity"] == "warning" and i["message"] == "no trusted timestamp" for i in report["issues"])

    store = client.portal.call(client.app.state.evidence.ledger, "default")
    db, captures = store._db(), store._captures
    row = store._rows(db, f"SELECT record_json FROM {captures} WHERE seq = 1")[0]
    original = row["record_json"]
    tampered = original.replace('"note":"a note"', '"note":"a different note"')
    assert tampered != original
    store._commit(db, lambda: db.execute(f"UPDATE {captures} SET record_json = $j WHERE seq = 1", {"j": tampered}))
    try:
        report = client.get("/evidence/verify").json()
        assert not report["ok"]
        errors = [i["message"] for i in report["issues"] if i["severity"] == "error" and i["seq"] == 1]
        assert "record bytes do not match stored record hash" in errors
        assert "signature does not verify" in errors
        assert "record.json on disk differs from the log" in errors
        # One broken record gives one set of errors, not a cascade: record 2 still chains to the claimed hash.
        assert not [i for i in report["issues"] if i["severity"] == "error" and i["seq"] != 1]
    finally:
        store._commit(db, lambda: db.execute(f"UPDATE {captures} SET record_json = $j WHERE seq = 1", {"j": original}))
    assert client.get("/evidence/verify").json()["ok"]

    # A modified artifact on disk is found too.
    capture_id = store._rows(db, f"SELECT capture_id FROM {captures} WHERE seq = 1")[0]["capture_id"]
    path = Path(Config.EVIDENCE_DIR) / "captures" / capture_id / "artifacts" / "screenshot.png"
    os.chmod(path, 0o644)
    path.write_bytes(PNG + b"!")
    try:
        report = client.get("/evidence/verify").json()
        assert [i["message"] for i in report["issues"] if i["severity"] == "error"] == ["artifact screenshot.png has been modified"]
    finally:
        path.write_bytes(PNG)
        os.chmod(path, 0o444)
    assert client.get("/evidence/verify").json()["ok"]


def test_verify_lists_the_first_issues_of_each_severity_and_counts_the_rest(client, monkeypatch):
    import importlib

    for _ in range(3):
        upload(client, metadata())
    # The module, which evidence's verify (the function) hides.
    monkeypatch.setattr(importlib.import_module("evidence.verify"), "MAX_ISSUES", 2)
    report = client.get("/evidence/verify").json()
    assert report["warnings"] == report["records"] - report["timestamped"] >= 3 and report["errors"] == 0
    assert [i["severity"] for i in report["issues"]] == ["warning", "warning"]
    assert report["issues"] == sorted(report["issues"], key=lambda i: i["seq"])
    # The errors are listed whatever the warnings before them.
    store = client.portal.call(client.app.state.evidence.ledger, "default")
    db, captures = store._db(), store._captures
    last = store._rows(db, f"SELECT seq, signature FROM {captures} ORDER BY seq DESC LIMIT 1")[0]
    store._commit(db, lambda: db.execute(f"UPDATE {captures} SET signature = $s WHERE seq = $q",
                                         {"s": "00" * 64, "q": last["seq"]}))
    try:
        report = client.get("/evidence/verify").json()
        assert [(i["severity"], i["seq"]) for i in report["issues"] if i["severity"] == "error"] == [("error", last["seq"])]
        assert report["errors"] == 1 and not report["ok"]
    finally:
        store._commit(db, lambda: db.execute(f"UPDATE {captures} SET signature = $s WHERE seq = $q",
                                             {"s": last["signature"], "q": last["seq"]}))


def test_annotations_stay_apart_from_the_record(client):
    a = upload(client, metadata()).json()
    cid = a["captureId"]
    before = client.get("/evidence/verify").json()
    assert before["ok"]
    assert cid not in [x["captureId"] for x in client.get("/evidence/cases/inbox/annotations").json()["annotations"]]

    # Tags: trimmed, inner whitespace collapsed, de-duplicated case-insensitively (first spelling wins).
    r = client.put(f"/evidence/captures/{cid}/annotations", json={"tags": [" Phishing ", "phishing", "a  b", "A B", "x"]})
    assert r.status_code == 200, r.text
    first = r.json()
    assert first == {"captureId": cid, "tags": ["Phishing", "a b", "x"], "notes": [], "updatedAt": first["updatedAt"]}
    assert first["updatedAt"].endswith("Z")

    # Notes get ids and createdAt; a missing key keeps the other list.
    r = client.put(f"/evidence/captures/{cid}/annotations", json={"notes": [{"text": "  first  "}, {"text": "second"}]})
    assert r.status_code == 200, r.text
    second = r.json()
    assert second["tags"] == ["Phishing", "a b", "x"]
    n1, n2 = second["notes"]
    assert n1["text"] == "first" and n1["id"] and n1["createdAt"].endswith("Z") and n1["updatedAt"] is None
    assert n2["text"] == "second" and n2["id"] != n1["id"]

    # Known ids keep createdAt; a changed text sets updatedAt; unknown ids are new; left-out notes go.
    r = client.put(f"/evidence/captures/{cid}/annotations", json={
        "tags": [], "notes": [{"id": n1["id"], "text": "first, edited"}, {"id": "nope", "text": "third"}]})
    third = r.json()
    assert third["tags"] == []
    e1, e3 = third["notes"]
    assert e1["id"] == n1["id"] and e1["createdAt"] == n1["createdAt"] and e1["updatedAt"] is not None
    assert e3["id"] not in ("nope", n1["id"], n2["id"]) and e3["updatedAt"] is None
    # Same text again: updatedAt unchanged.
    again = client.put(f"/evidence/captures/{cid}/annotations", json={"notes": third["notes"]}).json()
    assert again["notes"][0]["updatedAt"] == e1["updatedAt"]

    # Listed by case, only captures that have annotations; unknown case or capture is 404.
    listed = client.get("/evidence/cases/inbox/annotations").json()["annotations"]
    mine = [x for x in listed if x["captureId"] == cid]
    assert mine == [again]
    assert all(x["tags"] or x["notes"] or x["updatedAt"] for x in listed)
    assert client.get("/evidence/cases/nope/annotations").status_code == 404
    assert client.put("/evidence/captures/nope/annotations", json={"tags": ["x"]}).status_code == 404

    # Validation: FastAPI's 422, as on every route.
    for body in ({"tags": "x"}, {"tags": [""]}, {"tags": ["x" * 65]}, {"tags": [str(i) for i in range(65)]},
                 {"notes": [{"text": "   "}]}, {"notes": [{"text": "x" * 20001}]}, {"notes": [{"text": "x"}] * 201},
                 {"notes": ["x"]}, {"notes": [{"id": 3, "text": "x"}]}, {"other": 1}, []):
        r = client.put(f"/evidence/captures/{cid}/annotations", json=body)
        assert r.status_code == 422 and r.json()["detail"], body

    # None of it touched the record, its hash, the files or the chain.
    detail = client.get(f"/evidence/captures/{cid}").json()
    assert detail["recordHash"] == a["recordHash"] and detail["signature"] == a["signature"]
    assert "tags" not in detail["record"] and "annotations" not in detail["record"]
    canonical = (Path(Config.EVIDENCE_DIR) / "captures" / cid / "record.json").read_bytes()
    assert sha(canonical) == a["recordHash"]
    after = client.get("/evidence/verify").json()
    assert after["ok"] and after["records"] == before["records"] and after["headHash"] == before["headHash"]


def test_two_changes_to_one_annotation_at_once_keep_both(client, monkeypatch):
    """A call that changes the tags and one that changes the notes, at once, on a capture with no annotation yet:
    the one that commits second runs again on what the first wrote, so neither change is lost."""
    import threading

    cid = upload(client, metadata()).json()["captureId"]
    ledger = client.portal.call(client.app.state.evidence.ledger, "default")
    inside, go, calls = threading.Event(), threading.Event(), []
    write_row = ledger._t.write_row

    def paused(db, workspace, table, row):
        calls.append(table)
        if len(calls) == 1:  # the tags' change, after it read the annotation: it waits for the notes' to commit
            inside.set()
            go.wait(5)
        return write_row(db, workspace, table, row)

    monkeypatch.setattr(ledger._t, "write_row", paused)
    tagged = []
    tagging = threading.Thread(target=lambda: tagged.append(client.portal.call(ledger.annotate, cid, ["urgent"], None)))
    tagging.start()
    assert inside.wait(5)
    client.portal.call(ledger.annotate, cid, None, [{"text": "seen twice"}])
    go.set()
    tagging.join(10)
    assert tagged and tagged[0]["tags"] == ["urgent"] and [n["text"] for n in tagged[0]["notes"]] == ["seen twice"]
    annotations = {a["captureId"]: a for a in client.get("/evidence/cases/inbox/annotations").json()["annotations"]}
    assert annotations[cid]["tags"] == ["urgent"] and [n["text"] for n in annotations[cid]["notes"]] == ["seen twice"]


def test_a_case_exports_as_a_zip_that_checks_without_the_service(client):
    import io
    import zipfile

    case_id = client.post("/evidence/cases", json={"name": "Export case"}).json()["case"]["id"]
    capture = upload(client, metadata(case_id)).json()["captureId"]
    client.put(f"/evidence/captures/{capture}/annotations", json={"tags": ["phishing"], "notes": [{"text": "seen twice"}]})
    client.put(f"/evidence/cases/{case_id}/todos", json={"todos": [{"text": "ask for logs"}]})
    r = client.get(f"/evidence/cases/{case_id}/export")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    bundle = zipfile.ZipFile(io.BytesIO(r.content))
    about = json.loads(bundle.read("case.json"))
    assert about["case"]["name"] == "Export case" and about["todos"][0]["text"] == "ask for logs"
    assert about["annotations"][0]["tags"] == ["phishing"]
    [entry] = about["captures"]
    record = bundle.read(f"{entry['folder']}/record.json")
    assert sha(record) == entry["recordHash"]
    public = serialization.load_pem_public_key(bundle.read("public-key.pem"))
    public.verify(bundle.read(f"{entry['folder']}/record.sig"), record)  # raises if the signature is not the key's
    for artifact in json.loads(record)["artifacts"]:
        assert sha(bundle.read(f"{entry['folder']}/artifacts/{artifact['name']}")) == artifact["sha256"]
    assert "README.txt" in bundle.namelist()

    assert client.get("/evidence/cases/nope/export").status_code == 404
    # A workspace whose ledger is not made yet exports its inbox, empty.
    assert client.post("/db", json={"name": "export_empty"}).status_code == 201
    empty = zipfile.ZipFile(io.BytesIO(client.get("/evidence/cases/inbox/export?workspace=export_empty").content))
    assert json.loads(empty.read("case.json"))["captures"] == []
    client.delete("/db/export_empty?confirm=export_empty")


def test_an_export_names_the_files_a_capture_lacks_on_disk(tmp_path):
    import zipfile

    from evidence.export import write_case
    from evidence.files import CaptureFiles

    files = CaptureFiles(tmp_path / "evidence")
    folder = files.capture_dir("c1")
    folder.mkdir(parents=True)
    (folder / "record.json").write_text(json.dumps({"artifacts": [{"name": "page.html", "sha256": "x"}]}))
    row = {"seq": 1, "capture_id": "c1", "received_at": "t", "record_hash": "h", "signature": "s", "tsa_gen_time": "t"}
    write_case(tmp_path / "case.zip", workspace="default", case={"id": "inbox", "name": "Inbox", "createdAt": None},
               rows=[row], files=files, annotations=[], todos=[], public_pem="")
    about = json.loads(zipfile.ZipFile(tmp_path / "case.zip").read("case.json"))
    assert about["captures"][0]["missing"] == ["record.sig", "record.tsr", "artifacts/page.html"]


def own_store(database, root: Path):
    """An evidence store of its own over ``database``, its files and key under ``root``."""
    from db.tables import TableStore
    from evidence import CaptureFiles, EvidenceStore, Signer

    return EvidenceStore(database, TableStore(database), CaptureFiles(root / "evidence"), Signer(root / "key.pem"), "t")


def artifact(name: str, data: bytes):
    from evidence import VerifiedArtifact

    return VerifiedArtifact(name, "text/html", sha(data), data)


def test_a_lost_signing_key_is_not_replaced_while_records_hold_its_signatures(own_db, tmp_path):
    from core.errors import Unavailable
    from evidence.verify import verify_all

    store = own_store(own_db, tmp_path)
    ledger = store._ledger_of("default")
    # A ledger without records makes its key on first use.
    ledger._append("inbox", {}, [artifact("a.html", b"a")], {})
    (tmp_path / "key.pem").unlink()
    again = own_store(own_db, tmp_path)._ledger_of("default")
    # A new key would make every earlier record read as one whose signature does not verify: refused, naming the file.
    with pytest.raises(Unavailable, match="key.pem"):
        again._append("inbox", {}, [artifact("b.html", b"b")], {})
    assert not (tmp_path / "key.pem").exists()
    assert own_db.open().rows('SELECT count(*) AS n FROM "default"."evidence_captures"')[0]["n"] == 1
    # What needs the public half alone reads it from the file beside the key: the records still verify and export.
    assert again.signer.public_pem == store.signer.public_pem
    assert verify_all(again)["errors"] == 0
    asyncio.run(again.export_case("inbox", tmp_path / "case.zip"))


def test_a_new_signing_key_and_its_folder_are_on_disk_before_its_first_record(own_db, tmp_path, monkeypatch):
    synced, real_fsync = set(), os.fsync

    def fsync(fd):
        st = os.fstat(fd)
        synced.add((st.st_dev, st.st_ino))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    own_store(own_db, tmp_path)._ledger_of("default")._append("inbox", {}, [artifact("a.html", b"a")], {})
    for path in (tmp_path / "key.pem", tmp_path / "key.pub.pem", tmp_path):
        assert (path.stat().st_dev, path.stat().st_ino) in synced, path


def test_a_capture_whose_files_fail_part_way_leaves_nothing(own_db, tmp_path, monkeypatch):
    import evidence.files

    ledger = own_store(own_db, tmp_path)._ledger_of("default")
    ledger._append("inbox", {}, [artifact("a.html", b"a")], {})
    captures = tmp_path / "evidence" / "captures"
    before = set(captures.iterdir())
    real, written = evidence.files._write_readonly, []

    def disk_full_at_the_second(path, data):
        written.append(path)
        if len(written) == 2:
            raise OSError(28, "No space left on device")
        real(path, data)

    monkeypatch.setattr(evidence.files, "_write_readonly", disk_full_at_the_second)
    with pytest.raises(OSError, match="No space"):
        ledger._append("inbox", {}, [artifact("a.html", b"a"), artifact("b.html", b"b")], {})
    assert set(captures.iterdir()) == before
    assert own_db.open().rows('SELECT count(*) AS n FROM "default"."evidence_captures"')[0]["n"] == 1


def test_a_captures_files_are_on_disk_before_its_record(own_db, tmp_path, monkeypatch):
    import stat

    ledger = own_store(own_db, tmp_path)._ledger_of("default")
    synced, real_fsync = set(), os.fsync

    def fsync(fd):
        st = os.fstat(fd)
        synced.add((st.st_dev, st.st_ino))
        return real_fsync(fd)

    at_commit, commit = [], ledger._commit

    def committing(db, write):
        at_commit.append(set(synced))
        return commit(db, write)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(ledger, "_commit", committing)
    capture = ledger._append("inbox", {}, [artifact("a.html", b"a"), artifact("b.html", b"b")], {})["captureId"]
    folder = tmp_path / "evidence" / "captures" / capture
    on_disk = {folder.parent, folder, *folder.rglob("*")}
    assert any(stat.S_ISREG(p.stat().st_mode) for p in on_disk)
    assert {(p.stat().st_dev, p.stat().st_ino) for p in on_disk} <= at_commit[-1]


def test_todos_belong_to_the_case(client):
    case_id = client.post("/evidence/cases", json={"name": "Todo case"}).json()["case"]["id"]
    a = upload(client, metadata(case_id)).json()
    before = client.get("/evidence/verify").json()
    assert client.get(f"/evidence/cases/{case_id}/todos").json() == {"caseId": case_id, "todos": [], "updatedAt": None}

    # New todos get ids and createdAt; texts are trimmed; done defaults to false, and a done one gets doneAt.
    r = client.put(f"/evidence/cases/{case_id}/todos", json={"todos": [
        {"text": "  check the registrar  "}, {"text": "ask for logs", "done": True}]})
    assert r.status_code == 200, r.text
    first = r.json()
    assert first["caseId"] == case_id and first["updatedAt"].endswith("Z")
    t1, t2 = first["todos"]
    assert t1["text"] == "check the registrar" and t1["id"] and not t1["done"] and t1["doneAt"] is None
    assert t1["createdAt"].endswith("Z") and t1["updatedAt"] is None
    assert t2["done"] and t2["doneAt"].endswith("Z") and t2["id"] != t1["id"]

    # Known ids keep createdAt; a changed text sets updatedAt, checking sets doneAt and unchecking clears it;
    # the order is the one given; unknown ids and repeats are new; left-out todos go.
    r = client.put(f"/evidence/cases/{case_id}/todos", json={"todos": [
        {"id": t2["id"], "text": "ask for logs", "done": False},
        {"id": t1["id"], "text": "check the registrar again", "done": True},
        {"id": t1["id"], "text": "a repeat"},
        {"id": "nope", "text": "third"}]})
    second = r.json()
    e2, e1, repeat, e3 = second["todos"]
    assert e2["id"] == t2["id"] and not e2["done"] and e2["doneAt"] is None and e2["updatedAt"] is None
    assert e1["id"] == t1["id"] and e1["createdAt"] == t1["createdAt"] and e1["updatedAt"] and e1["done"] and e1["doneAt"]
    assert repeat["id"] not in (t1["id"], t2["id"]) and e3["id"] not in ("nope", t1["id"], t2["id"])
    # Same again: nothing changes but the list's updatedAt.
    again = client.put(f"/evidence/cases/{case_id}/todos", json={"todos": second["todos"]}).json()
    assert again["todos"] == second["todos"]
    assert client.get(f"/evidence/cases/{case_id}/todos").json() == again

    # Another case's list is its own; an unknown case is 404.
    assert client.get("/evidence/cases/inbox/todos").json()["caseId"] == "inbox"
    assert e1["id"] not in [t["id"] for t in client.get("/evidence/cases/inbox/todos").json()["todos"]]
    assert client.get("/evidence/cases/nope/todos").status_code == 404
    assert client.put("/evidence/cases/nope/todos", json={"todos": []}).status_code == 404

    # Validation: FastAPI's 422, as on every route.
    for body in ({}, {"todos": "x"}, {"todos": ["x"]}, {"todos": [{"text": "  "}]}, {"todos": [{"text": "x" * 2001}]},
                 {"todos": [{"text": "x"}] * 501}, {"todos": [{"id": 3, "text": "x"}]},
                 {"todos": [{"text": "x", "done": "yes"}]}, {"todos": [], "other": 1}, []):
        r = client.put(f"/evidence/cases/{case_id}/todos", json=body)
        assert r.status_code == 422 and r.json()["detail"], body

    # An empty list clears it.
    assert client.put(f"/evidence/cases/{case_id}/todos", json={"todos": []}).json()["todos"] == []

    # None of it touched the records or the chain.
    detail = client.get(f"/evidence/captures/{a['captureId']}").json()
    assert detail["recordHash"] == a["recordHash"] and "todos" not in detail["record"]
    after = client.get("/evidence/verify").json()
    assert after["ok"] and after["records"] == before["records"] and after["headHash"] == before["headHash"]


# ------------------------------------------------------------- workspaces
def workspace(client, name, label=None):
    """A workspace made as an admin makes one (POST /db); its first evidence write makes its ledger."""
    r = client.post("/db", json={"name": name, "label": label})
    assert r.status_code == 201, r.text
    return name


def test_a_workspace_has_its_own_ledger(client):
    ws = workspace(client, "fraud_ring", "Fraud ring")
    # Its own inbox, its own chain from the genesis hash, its own files, all by its name.
    assert [c["id"] for c in client.get(f"/evidence/cases?workspace={ws}").json()["cases"]] == ["inbox"]
    r = upload(client, metadata(), workspace=ws)
    assert r.status_code == 200, r.text
    a = r.json()
    assert a["seq"] == 1
    assert {t["name"] for t in client.get(f"/db/{ws}").json()["tables"]} == set(TABLES)
    record = client.get(f"/evidence/captures/{a['captureId']}?workspace={ws}").json()["record"]
    assert record["schema"] == "evidence-capture/record/v3" and record["workspaceId"] == ws
    assert record["prevRecordHash"] == GENESIS_HASH
    directory = Path(Config.EVIDENCE_DIR) / "workspaces" / ws / "captures" / a["captureId"]
    assert sha((directory / "record.json").read_bytes()) == a["recordHash"]
    artifact = client.get(f"/evidence/captures/{a['captureId']}/artifacts/screenshot.png?workspace={ws}")
    assert artifact.status_code == 200 and artifact.content == PNG

    # A capture is found in its own workspace only.
    assert client.get(f"/evidence/captures/{a['captureId']}").status_code == 404
    listed = client.get(f"/evidence/cases/inbox/captures?workspace={ws}").json()["captures"]
    assert [c["captureId"] for c in listed] == [a["captureId"]]
    assert a["captureId"] not in [c["captureId"] for c in client.get("/evidence/cases/inbox/captures").json()["captures"]]
    report = client.get(f"/evidence/verify?workspace={ws}").json()
    assert report["workspace"] == ws and report["ok"] and report["records"] == 1
    assert report["headHash"] == a["recordHash"]
    assert client.get("/evidence/verify").json()["workspace"] == "default"

    # It is a workspace of /db, its ledger in kept tables there: read-only, and the workspace cannot be dropped
    # while it holds them.
    listing = {n["name"]: n for n in client.get("/db").json()["workspaces"]}
    assert listing[ws]["label"] == "Fraud ring" and listing[ws]["managed"] is None
    kept = {t["name"]: t["kept"] for t in listing[ws]["tables"]}
    assert kept == dict.fromkeys(TABLES, OWNER)
    assert client.put(f"/db/{ws}/evidence_cases/x", json={"name": "sneaky"}).status_code == 403
    assert client.delete(f"/db/{ws}").status_code == 403


def test_a_workspace_is_named_by_its_name_alone(client):
    # None of that name, what is no name, a name in another case than its own, one of the service's own.
    for name in ("nope", "bad--id", "Fraud_Ring", "evals"):
        assert client.get("/evidence/cases", params={"workspace": name}).status_code == 404, name
    assert upload(client, metadata(), workspace="nope").status_code == 404


def test_a_client_key_writes_evidence_only_where_the_admin_opened_it(client, monkeypatch):
    """A first evidence write makes a workspace one that cannot be dropped: in an admin's workspace a client key
    makes none, and the workspace stays as it was; once the admin key wrote evidence in it, the client key writes
    there too. The default workspace is anyone's."""
    monkeypatch.setattr(Config, "API_KEY", "client-key")
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    admin, user = {"X-API-Key": "admin-key"}, {"X-API-Key": "client-key"}
    assert client.post("/db", json={"name": "admins_data"}, headers=admin).status_code == 201
    assert client.put("/db/admins_data/notes/n1", json={"text": "mine"}, headers=admin).status_code == 201
    ws = {"workspace": "admins_data"}
    refused = [
        client.post("/evidence/cases", params=ws, json={"name": "x"}, headers=user),
        upload(client, metadata(), headers=user, workspace="admins_data"),
        client.put("/evidence/cases/inbox/todos", params=ws, json={"todos": [{"text": "x"}]}, headers=user),
    ]
    for r in refused:
        assert r.status_code == 403 and "admin key" in r.json()["error"], r.text
    # Reads answer as an empty ledger; nothing was made, and the admin drops the workspace as before.
    assert [c["id"] for c in client.get("/evidence/cases", params=ws, headers=user).json()["cases"]] == ["inbox"]
    assert [t["name"] for t in client.get("/db/admins_data", headers=admin).json()["tables"]] == ["notes"]
    assert client.delete("/db/admins_data", headers=admin).status_code == 204

    # The default workspace takes a client key's evidence, as the browser extension's.
    assert client.post("/evidence/cases", json={"name": "from the extension"}, headers=user).status_code == 200

    # Opened by the admin key: the client key writes there from then on.
    assert client.post("/db", json={"name": "opened_by_admin"}, headers=admin).status_code == 201
    ws = {"workspace": "opened_by_admin"}
    case = client.post("/evidence/cases", params=ws, json={"name": "Case 1"}, headers=admin).json()["case"]
    assert upload(client, metadata(case["id"]), headers=user, workspace="opened_by_admin").status_code == 200
    r = client.put(f"/evidence/cases/{case['id']}/todos", params=ws, json={"todos": [{"text": "x"}]}, headers=user)
    assert r.status_code == 200, r.text
    assert client.post("/evidence/cases", params=ws, json={"name": "Case 2"}, headers=user).status_code == 200


def test_any_workspace_holds_evidence_made_on_its_first_write(client):
    """A workspace made through /db is named by its name; looking at its evidence makes nothing in it, so it can
    still be dropped; its first write makes its ledger, after which it cannot be, and two first writes at once
    make it once."""
    import asyncio

    assert client.post("/db", json={"name": "Looked_at", "label": "Looked at"}).status_code == 201
    ws = {"workspace": "Looked_at"}
    assert [c["id"] for c in client.get("/evidence/cases", params=ws).json()["cases"]] == ["inbox"]
    assert client.get("/evidence/cases/inbox/captures", params=ws).json() == {"captures": []}
    assert client.get("/evidence/cases/inbox/annotations", params=ws).json() == {"annotations": []}
    assert client.get("/evidence/cases/inbox/todos", params=ws).json() == {"caseId": "inbox", "todos": [], "updatedAt": None}
    assert client.get("/evidence/cases/nope/todos", params=ws).status_code == 404
    assert client.get("/evidence/search", params={**ws, "q": "words"}).json() == {"captures": [], "count": 0, "next": None}
    assert client.get("/evidence/search", params={**ws, "q": "-only"}).status_code == 400
    assert client.get("/evidence/captures/nope", params=ws).status_code == 404
    assert client.put("/evidence/captures/nope/annotations", params=ws, json={"tags": ["x"]}).status_code == 404
    report = client.get("/evidence/verify", params=ws).json()
    assert report["ok"] and report["records"] == 0 and report["workspace"] == "Looked_at"
    assert client.get("/db/Looked_at").json()["tables"] == []
    assert client.delete("/db/Looked_at").status_code == 204

    assert client.post("/db", json={"name": "written"}).status_code == 201
    ledger = client.portal.call(client.app.state.evidence.ledger, "written")

    async def two_first_writes():
        return await asyncio.gather(ledger.create_case("one"), ledger.set_todos("inbox", [{"text": "x", "done": False}]))

    case, todos = client.portal.call(two_first_writes)
    cases = client.get("/evidence/cases", params={"workspace": "written"}).json()["cases"]
    assert sorted(c["id"] for c in cases) == sorted(["inbox", case["id"]]) and todos["todos"][0]["text"] == "x"
    assert {t["name"] for t in client.get("/db/written").json()["tables"]} == set(TABLES)
    assert client.delete("/db/written").status_code == 403


def test_a_record_moved_to_another_workspace_is_found(client):
    """A record signed for one workspace, copied into another's ledger, still verifies by its signature: the
    workspace it names gives it away."""
    source, target = (workspace(client, n) for n in ("moved_from", "moved_to"))
    a = upload(client, metadata(), workspace=source).json()
    from_ledger = client.portal.call(client.app.state.evidence.ledger, source)
    to_ledger = client.portal.call(client.app.state.evidence.ledger, target)
    row = from_ledger._get(a["captureId"])
    db = to_ledger._db()
    to_ledger._make(db)  # its tables, made on its first write
    to_ledger._commit(db, lambda: to_ledger._t.write_row(db, to_ledger.workspace, "evidence_captures",
                                                         {"id": row["capture_id"], **row}))
    report = client.get(f"/evidence/verify?workspace={target}").json()
    errors = [i["message"] for i in report["issues"] if i["severity"] == "error"]
    assert "workspaceId inside record does not match its workspace" in errors
    assert "signature does not verify" not in errors
    assert client.get(f"/evidence/verify?workspace={source}").json()["ok"]


# ------------------------------------------------------------------ search
def test_the_words_of_a_page_are_its_visible_text():
    from core.text import capture_text, html_text, mhtml_text, snippet

    html = ("<html><head><title>Not this</title><style>p {color: red}</style></head><body><h1>Login&nbsp;page</h1>"
            "<p>Enter your <b>pass</b>word</p><script>var hidden = 1;</script><div>site.example.com</div></body></html>")
    assert html_text(html) == "Login page\nEnter your password\nsite.example.com"
    assert html_text("<head><title>x</title><body><p>unclosed head") == "unclosed head"
    mhtml = (b"From: <Saved by Blink>\r\nSubject: x\r\nMIME-Version: 1.0\r\n"
             b'Content-Type: multipart/related; type="text/html"; boundary="B"\r\n\r\n'
             b"--B\r\nContent-Type: text/html; charset=utf-8\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n"
             b"<html><body><p>Caf=C3=A9 wire tr=\r\nansfer</p></body></html>\r\n"
             b"--B\r\nContent-Type: image/png\r\nContent-Transfer-Encoding: base64\r\n\r\niVBORw0KGgo=\r\n--B--\r\n")
    assert mhtml_text(mhtml) == "Café wire transfer"
    text = capture_text([("shot.png", "image/png", PNG), ("dom.html", "text/html", html.encode()),
                         ("page.mhtml", "multipart/related", mhtml), ("notes.txt", "", b"  plain  words "), ("x.json", "", b"{}")])
    assert text.splitlines() == ["Login page", "Enter your password", "site.example.com", "Café wire transfer", "plain words"]
    # What does not parse gives what it can, never an error.
    assert mhtml_text(b"not mime at all") == "not mime at all"
    assert capture_text([("bad.html", "text/html", b"\xff<p>ok")]) == "�\nok"
    long = "start " + "word " * 100 + "needle in the hay " + "word " * 100
    cut = snippet(long, ["needle"], width=40)
    assert cut.startswith("…") and cut.endswith("…") and "needle in the hay" in cut and len(cut) <= 42
    assert snippet("Needle first", ["needle"]) == "Needle first" and snippet("nothing", ["needle"]) is None


SEARCH_WS = "search_ws"


def search(client, **params):
    r = client.get("/evidence/search", params={"workspace": SEARCH_WS, **params})
    assert r.status_code == 200, r.text
    return r.json()


def found(client, **params):
    return [c["title"] for c in search(client, **params)["captures"]]


@pytest.fixture(scope="module")
def searchable(client):
    workspace(client, SEARCH_WS, "Search")
    case = client.post(f"/evidence/cases?workspace={SEARCH_WS}", json={"name": "Fraud"}).json()["case"]["id"]
    pages = [
        ("inbox", "Bank login", "https://phishing-site.example.com/login",
         "<body><h1>Secure bank login</h1><p>Enter your password to verify the wire transfer</p></body>"),
        (case, "Shop", "https://shop.example.org/", "<body><p>Cheap watches, wire transfer only</p></body>"),
        (case, "Forum", "https://forum.example.net/t/1", "<body><p>Someone posted the phishing kit here</p></body>"),
    ]
    ids = []
    for case_id, title, url, html in pages:
        data = html.encode()
        meta = metadata(case_id, [{"name": "dom.html", "sha256": sha(data), "mediaType": "text/html"}],
                        page={"documentUrl": url, "title": title})
        r = upload(client, meta, files={"dom.html": (data, "text/html")}, workspace=SEARCH_WS)
        assert r.status_code == 200, r.text
        ids.append(r.json()["captureId"])
    return {"case": case, "ids": ids}


def test_captures_are_found_by_their_pages_words_across_cases(client, searchable):
    assert sorted(found(client, q="wire transfer")) == ["Bank login", "Shop"]
    assert found(client, q='"wire transfer" password') == ["Bank login"]
    assert sorted(found(client, q="phishing")) == ["Bank login", "Forum"]
    assert found(client, q="site.example.com") == ["Bank login"], "the address is searched too"
    assert found(client, q="watch*") == ["Shop"] and found(client, q="wire -watches", sort="oldest") == ["Bank login"]
    hit = search(client, q="kit")["captures"][0]
    assert hit["title"] == "Forum" and hit["caseId"] == searchable["case"] and hit["tags"] == []
    assert hit["snippet"] == "Someone posted the phishing kit here" and hit["recordHash"] and hit["seq"] == 3
    assert search(client, q="nowhere") == {"captures": [], "count": 0, "next": None}


def test_without_words_the_captures_are_listed_by_case_tag_and_time(client, searchable):
    assert found(client) == ["Forum", "Shop", "Bank login"], "newest first"
    assert found(client, sort="oldest") == ["Bank login", "Shop", "Forum"]
    assert found(client, case=searchable["case"]) == ["Forum", "Shop"]
    assert found(client, q="wire", case="inbox") == ["Bank login"]
    received = search(client, sort="oldest")["captures"][1]["receivedAt"]
    assert found(client, since=received, sort="oldest") == ["Shop", "Forum"]
    assert found(client, until=received[:4]) == ["Forum", "Shop", "Bank login"], "a year takes all of it"
    assert found(client, until="2001-01-01") == [] and found(client, since="2999") == []
    page = search(client, limit=2)
    rest = search(client, limit=2, cursor=page["next"])
    assert [c["title"] for c in page["captures"] + rest["captures"]] == ["Forum", "Shop", "Bank login"]
    assert page["count"] == 3 and rest["next"] is None


def test_pages_go_on_where_the_last_ended_though_captures_come_in_between(client):
    ws = workspace(client, "paging_ws")

    def capture(title):
        data = f"<body><p>{title} wire page</p></body>".encode()
        meta = metadata("inbox", [{"name": "dom.html", "sha256": sha(data), "mediaType": "text/html"}], page={"title": title})
        assert upload(client, meta, files={"dom.html": (data, "text/html")}, workspace=ws).status_code == 200

    def page(**params):
        r = client.get("/evidence/search", params={"workspace": ws, "limit": 2, **params})
        assert r.status_code == 200, r.text
        return [c["title"] for c in r.json()["captures"]], r.json()["next"]

    for title in ("one", "two", "three"):
        capture(title)
    first, cursor = page()
    capture("four")
    assert first + page(cursor=cursor)[0] == ["three", "two", "one"], "newest first goes on after the last seq"
    first, cursor = page(sort="oldest")
    capture("five")
    rest, cursor = page(sort="oldest", cursor=cursor)
    assert first + rest == ["one", "two", "three", "four"] and page(sort="oldest", cursor=cursor)[0] == ["five"]
    best, cursor = page(q="wire")
    assert len(best + page(q="wire", cursor=cursor)[0]) == 4 and cursor is not None
    # A cursor is for the order it came from.
    assert client.get("/evidence/search", params={"workspace": ws, "cursor": cursor}).status_code == 400
    # A Z after a shorter time than the stored ones' (2026-10-31T12:00:00.123Z) takes the whole of it.
    received = search(client, workspace=ws, sort="oldest")["captures"][0]["receivedAt"]
    assert len(search(client, workspace=ws, since=received[:10] + "Z")["captures"]) == 5
    assert len(search(client, workspace=ws, since=received[:19] + "Z")["captures"]) == 5


def test_annotations_are_searched_as_soon_as_they_change(client, searchable):
    shop = searchable["ids"][1]
    r = client.put(f"/evidence/captures/{shop}/annotations?workspace={SEARCH_WS}",
                   json={"tags": ["Suspect", "fake shop"], "notes": [{"text": "Same seller as the forum post"}]})
    assert r.status_code == 200, r.text
    assert found(client, q="seller") == ["Shop"] and found(client, q="suspect") == ["Shop"]
    assert found(client, tag="Suspect") == ["Shop"] and found(client, tag="fake shop", q="watches") == ["Shop"]
    assert search(client, q="seller")["captures"][0]["tags"] == ["Suspect", "fake shop"]
    assert search(client, q="seller")["captures"][0]["snippet"] == "Same seller as the forum post Suspect fake shop"
    client.put(f"/evidence/captures/{shop}/annotations?workspace={SEARCH_WS}", json={"tags": [], "notes": []})
    assert found(client, q="seller") == [] and found(client, tag="Suspect") == []
    # A search is the workspace's own.
    assert client.get("/evidence/search", params={"q": "watches"}).json()["captures"] == []


@pytest.mark.parametrize("params", [{"q": "-only"}, {"since": "yesterday"}, {"until": "2026-1"}, {"sort": "best"},
                                    {"limit": 0}, {"cursor": "nope"}])
def test_bad_searches_are_refused(client, searchable, params):
    r = client.get("/evidence/search", params={"workspace": SEARCH_WS, **params})
    assert r.status_code in (400, 422), r.text
