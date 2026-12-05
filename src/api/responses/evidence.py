"""/evidence: cases, captures, annotations, todos and the verify report."""

from typing import Literal


from .common import Json, Out


class EvidenceCase(Out):
    id: str
    name: str
    createdAt: str


class EvidenceCases(Out):
    cases: list[EvidenceCase]


class CaseCreated(Out):
    case: EvidenceCase


class CaptureSummary(Out):
    seq: int
    captureId: str
    receivedAt: str
    url: str | None
    title: str | None
    recordHash: str
    # The TSA's genTime, once a token was granted
    timestampedAt: str | None


class CaptureSummaries(Out):
    captures: list[CaptureSummary]


class SearchHit(CaptureSummary):
    """A capture a search found, from any case of the workspace."""
    caseId: str
    tags: list[str]
    # The bit of its text (page, notes, title or address) around the first word searched for; null without words
    snippet: str | None


class EvidenceSearch(Out):
    captures: list[SearchHit]
    # How many the search finds in all
    count: int
    # The next page's cursor; null on the last
    next: str | None


class CaptureTimestamp(Out):
    genTime: str | None
    error: str | None


class TimestampRetry(Out):
    """POST /evidence/timestamp-pending: the records granted a token, and those still without one."""
    ok: int
    failed: int


class Capture(Out):
    # The signed record (evidence/record.py), as its canonical JSON says
    record: Json
    recordHash: str
    signature: str
    timestamp: CaptureTimestamp


class AnnotationNote(Out):
    id: str
    text: str
    createdAt: str
    updatedAt: str | None


class Annotation(Out):
    """A capture's tags and notes, added after it was taken: mutable, and never part of the signed record."""
    captureId: str
    tags: list[str]
    notes: list[AnnotationNote]
    updatedAt: str


class Annotations(Out):
    annotations: list[Annotation]


class Todo(Out):
    id: str
    text: str
    done: bool
    createdAt: str
    # When the text last changed
    updatedAt: str | None
    # When it was checked; null while open
    doneAt: str | None


class CaseTodos(Out):
    """A case's to-do list: mutable, and never part of a signed record."""
    caseId: str
    todos: list[Todo]
    # null for a case whose list was never saved
    updatedAt: str | None


class VerifyIssue(Out):
    severity: Literal["error", "warning"]
    seq: int
    captureId: str
    message: str


class VerifyReport(Out):
    # The workspace whose ledger was checked
    workspace: str
    ok: bool
    records: int
    timestamped: int
    headHash: str | None
    signingKeySha256: str
    # The issues found, of each severity
    errors: int
    warnings: int
    # The first 100 errors and the first 100 warnings, by seq
    issues: list[VerifyIssue]
