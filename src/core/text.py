"""
The words of files: the visible text of HTML and MHTML pages and the content of
plain text. ``capture_text`` gives an evidence capture's, for its workspace's
search (evidence/store.py's ``evidence_search`` table): its artifacts' text as one, at
most MAX_TEXT characters, screenshots and other files having none to give. A
page that does not parse gives what it can, never an error.

``file_text`` gives one file's, for a workflow's File node (workflows/): a
page's, a text's, and a PDF's (pypdf) or a Word document's (DOCX, the standard
library), a paragraph a line and a PDF's pages apart by a blank line. Those two
are refused (Refused, saying why) when they do not parse, are encrypted with a
password, hold more than MAX_PAGES pages or MAX_EXTRACTED characters (their
bytes, compressed, say little of how long their text is), or, a PDF, take
longer than PDF_SECONDS to read (in a process of its own, core/pdf_reader.py). Nothing in a file is run: a PDF's scripts and
a document's macros are never read.

``snippet`` cuts the part of a text around the first word a search looks for.
"""

import email
import email.policy
import io
import re
import threading
import time
import zipfile
from html import unescape
from html.parser import HTMLParser
from collections.abc import Iterable, Sequence

from .errors import Refused

# Characters of a capture's text kept for the search: a long page's first ones.
MAX_TEXT = 500_000
# Characters around a search's first word in a snippet.
SNIPPET = 160

# What file_text reads of a PDF or a Word document at most: its pages, and its text's characters.
MAX_PAGES = 2000
MAX_EXTRACTED = 10_000_000
# The longest a PDF's text takes to read, and the most memory its reader may take (where the system holds a process
# to it: Linux): a small file can draw one form a million times, each read again.
PDF_SECONDS = 60
PDF_MEMORY = 2 * 1024 ** 3
# Seconds the reader started ahead for the next PDF waits for one before it ends.
READER_IDLE_S = 600

HTML_TYPES = ("text/html", "application/xhtml+xml")
PDF_TYPES = ("application/pdf",)
DOCX_TYPES = ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",)
# A Word document's body, and the most of it read (its XML is many times its text).
DOCX_BODY = "word/document.xml"
DOCX_XML_BYTES = 200 * 1024 ** 2
# How much of it is parsed at a time (between them, other threads run).
DOCX_CHUNK = 1024 ** 2
# Its elements as the parser names them (namespace, a space, the local name): a paragraph, a run's text, a tab, breaks.
WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main "
W_P, W_T, W_TAB, W_BREAKS = WORD + "p", WORD + "t", WORD + "tab", (WORD + "br", WORD + "cr")
# What Word keeps twice: a text box or a symbol (mc:AlternateContent), as it shows it (Choice) and for readers that
# cannot (Fallback).
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006 "
ALTERNATE, CHOICE, FALLBACK = MC + "AlternateContent", MC + "Choice", MC + "Fallback"
MHTML_TYPES = ("multipart/related", "message/rfc822", "application/x-mimearchive")
# Elements whose content is not text a reader sees.
HIDDEN = {"script", "style", "noscript", "template", "svg", "head"}
# Elements that end a line of text, so words on either side stay apart.
BLOCKS = {"p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article",
          "header", "footer", "nav", "aside", "main", "blockquote", "pre", "table", "ul", "ol", "dd", "dt", "form",
          "option", "hr"}


class _Text(HTMLParser):
    """The text a reader of the page sees, a line per block."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.hidden = 0  # a head never closed hides nothing past here
        elif tag in HIDDEN:
            self.hidden += 1
        elif tag in BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag in BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _tidy(text: str) -> str:
    """Spaces collapsed within lines, empty lines dropped."""
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def html_text(html: str) -> str:
    parser = _Text()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # HTMLParser is lenient; anything left is a page this cannot read
        pass
    return _tidy(unescape("".join(parser.parts)))


def _decode(data: bytes, charset: str | None = None) -> str:
    for encoding in (charset, "utf-8"):
        if encoding:
            try:
                return data.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                continue
    return data.decode("utf-8", errors="replace")


def mhtml_text(data: bytes) -> str:
    """The text of an MHTML snapshot's HTML and plain text parts (its frames' too)."""
    try:
        message = email.message_from_bytes(data, policy=email.policy.default)
        texts = []
        for part in message.walk():
            kind = part.get_content_type()
            if kind not in ("text/html", "text/plain"):
                continue
            payload = part.get_payload(decode=True)
            text = _decode(payload if isinstance(payload, bytes) else b"", part.get_content_charset())
            texts.append(html_text(text) if kind == "text/html" else _tidy(text))
        return "\n".join(t for t in texts if t)
    except Exception:
        return ""


def _kind(name: str, media_type: str) -> str | None:
    media_type = (media_type or "").split(";")[0].strip().lower()
    name = name.lower()
    if media_type in HTML_TYPES or name.endswith((".html", ".htm", ".xhtml")):
        return "html"
    if media_type in MHTML_TYPES or name.endswith((".mhtml", ".mht")):
        return "mhtml"
    if media_type == "text/plain" or name.endswith(".txt"):
        return "text"
    if media_type in PDF_TYPES or name.endswith(".pdf"):
        return "pdf"
    if media_type in DOCX_TYPES or name.endswith(".docx"):
        return "docx"
    return None


def capture_text(artifacts: Iterable[tuple[str, str, bytes]]) -> str:
    """The words of a capture's artifacts, given as (name, media type, bytes): its pages' text, in their order."""
    texts = []
    for name, media_type, data in artifacts:
        kind = _kind(name, media_type)
        if kind == "html":
            texts.append(html_text(_decode(data)))
        elif kind == "mhtml":
            texts.append(mhtml_text(data))
        elif kind == "text":
            texts.append(_tidy(_decode(data)))
    return "\n".join(t for t in texts if t)[:MAX_TEXT]


def _paragraphs(text: str) -> str:
    """Spaces collapsed within lines, and the empty lines between paragraphs one blank line."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _capped(name: str, length: int, most: int | None = None) -> None:
    most = MAX_EXTRACTED if most is None else most
    if length > most:
        raise Refused(f"{name} holds more than {most:,} characters of text, more than this reads")


_spare: tuple | None = None  # the reader started ahead (subprocess.Popen), its imports done, and when (time.monotonic())
_spare_lock = threading.Lock()


def _start_reader():
    import subprocess
    import sys

    from . import PROJECT_ROOT, procs

    return subprocess.Popen([sys.executable, "-m", "core.pdf_reader", str(READER_IDLE_S)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=PROJECT_ROOT,
                            env=procs.python_env(cpu_only=True), start_new_session=True)


def _reader():
    """A reader for one PDF: the one started ahead, and another started ahead for the next. One that has waited half
    of READER_IDLE_S is ended instead, so none is taken as its own alarm ends it."""
    global _spare
    with _spare_lock:
        taken = None
        if _spare is not None:
            ahead, started = _spare
            if ahead.poll() is None and time.monotonic() - started < READER_IDLE_S / 2:
                taken = ahead
            else:
                ahead.kill()
                ahead.wait()
        _spare = (_start_reader(), time.monotonic())
    return taken or _start_reader()


def pdf_text(name: str, data: bytes, seconds: float = PDF_SECONDS) -> str:
    """A PDF's text, its pages apart by a blank line. One that only an owner's password locks (against copying or
    printing) is read, as a viewer reads it. It is read in a process of its own (core/pdf_reader.py), killed past
    ``seconds`` (Refused): pypdf can spend hours on a small file (a form drawn a million times, a font named ten
    thousand times), which on a thread of this one nothing could stop. Each process reads one PDF; the next is
    started as one is taken, so its start (a tenth of a second, most of it pypdf's import) is not the read's."""
    import json
    import subprocess

    reader = _reader()
    ask = json.dumps({"name": name, "max_pages": MAX_PAGES, "max_chars": MAX_EXTRACTED, "seconds": seconds})
    try:
        out, err = reader.communicate(ask.encode() + b"\n" + data, timeout=seconds)
    except subprocess.TimeoutExpired:
        reader.kill()
        reader.communicate()
        raise Refused(f"{name} takes longer than {seconds:g} s to read") from None
    try:
        answer = json.loads(out)
    except ValueError:  # killed (out of memory: PDF_MEMORY), or it crashed
        reason = err.decode(errors="replace").strip().splitlines()[-1:] or [f"exit {reader.returncode}"]
        raise Refused(f"{name} is not a PDF this can read (its reader stopped: {reason[0][:200]})") from None
    if "refused" in answer:
        raise Refused(answer["refused"])
    return answer["text"]


def read_pdf(name: str, data: bytes, max_pages: int, max_chars: int) -> str:
    """pdf_text's reading, in the reader's process."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise Refused(f"{name} is encrypted with a password")
        pages = len(reader.pages)
        if pages > max_pages:
            raise Refused(f"{name} has {pages:,} pages, more than the {max_pages:,} this reads")
        texts, length = [], 0
        for page in reader.pages:
            text = _paragraphs(page.extract_text() or "")
            length += len(text)
            _capped(name, length, max_chars)
            texts.append(text)
    except Refused:
        raise
    except Exception as e:  # pypdf's errors, and what a broken file makes of its parser
        raise Refused(f"{name} is not a PDF this can read ({type(e).__name__}: {str(e)[:200]})") from None
    return "\n\n".join(t for t in texts if t)


def docx_text(name: str, data: bytes) -> str:
    """A Word document's text, a paragraph a line (a table's cells each one), tabs and line breaks kept. Its body is
    read as a stream, never as a tree, and its text counted as it comes: a body of millions of empty elements, or of
    one text of millions of line breaks, costs no memory, and one that declares entities (a billion laughs, in any
    encoding) is refused before they are read. Of what Word keeps twice (mc:AlternateContent: a text box, a symbol),
    the Choice is read, and the Fallback only when the Choice gave no text."""
    from xml.parsers import expat

    lines: list[str | None] = []
    # The paragraphs open, innermost last: each its place in ``lines`` (taken when it starts, so a text box's
    # paragraph comes after the one it is in) and its parts.
    open_: list[tuple[int, list[str]]] = []
    # The mc:AlternateContent open, innermost last: whether its Choice is being read, and whether it gave text.
    alternates: list[dict[str, bool]] = []
    in_text = skipped = 0
    length = 0

    def add(piece: str) -> None:
        nonlocal length
        length += len(piece)
        _capped(name, length)
        open_[-1][1].append(piece)
        for alternate in alternates:
            alternate["gave"] = alternate["gave"] or alternate["choice"]

    def start(tag: str, _attrs: dict) -> None:
        nonlocal in_text, skipped
        if skipped or (tag == FALLBACK and alternates and alternates[-1]["gave"]):
            skipped += tag == FALLBACK
        elif tag == ALTERNATE:
            alternates.append({"choice": False, "gave": False})
        elif tag == CHOICE and alternates:
            alternates[-1]["choice"] = True
        elif tag == W_P:
            lines.append(None)
            open_.append((len(lines) - 1, []))
        elif not open_:
            return
        elif tag == W_T:
            in_text += 1
        elif tag == W_TAB:
            add("\t")
        elif tag in W_BREAKS:
            add("\n")

    def end(tag: str) -> None:
        nonlocal in_text, length, skipped
        if skipped:
            skipped -= tag == FALLBACK
        elif tag == ALTERNATE and alternates:
            alternates.pop()
        elif tag == CHOICE and alternates:
            alternates[-1]["choice"] = False
        elif tag == W_T and in_text:
            in_text -= 1
        elif tag == W_P and open_:
            at, parts = open_.pop()
            lines[at] = line = "".join(parts).strip()
            length += 1 if line else 0

    def text(data: str) -> None:
        if in_text and open_ and not skipped:
            add(data)

    def entities(*_: object) -> None:  # a Word document declares none: one that does is a trap
        raise Refused(f"{name} declares XML entities, which a Word document does not")

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartElementHandler, parser.EndElementHandler, parser.CharacterDataHandler = start, end, text
    parser.StartDoctypeDeclHandler = parser.EntityDeclHandler = entities
    read = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive, archive.open(DOCX_BODY) as body:
            while chunk := body.read(DOCX_CHUNK):
                read += len(chunk)
                if read > DOCX_XML_BYTES:
                    raise Refused(f"{name}'s body is larger than the {DOCX_XML_BYTES // 1024 ** 2} MiB this reads")
                parser.Parse(chunk, False)
            parser.Parse(b"", True)
    except (zipfile.BadZipFile, KeyError, OSError, RuntimeError) as e:  # RuntimeError: an encrypted member
        raise Refused(f"{name} is not a Word document this can read ({type(e).__name__}: {str(e)[:200]})") from None
    except expat.ExpatError as e:
        raise Refused(f"{name} is not a Word document this can read (its body: {e})") from None
    return "\n".join(line for line in lines if line)


def file_text(name: str, media_type: str, data: bytes) -> str:
    """The words of one file: an HTML or MHTML page's visible text, a PDF's or a Word document's text (Refused when
    it cannot be read), else its bytes as UTF-8 text (UnicodeDecodeError when they are not)."""
    kind = _kind(name, media_type)
    if kind == "html":
        return html_text(_decode(data))
    if kind == "mhtml":
        return mhtml_text(data)
    if kind == "pdf":
        return pdf_text(name, data)
    if kind == "docx":
        return docx_text(name, data)
    return data.decode("utf-8")


def snippet(text: str | None, terms: Sequence[str], width: int = SNIPPET) -> str | None:
    """The ``width`` characters of ``text`` around the first of ``terms`` (lowercase words or phrases) it holds,
    with "…" where it was cut; None when it holds none."""
    if not text or not terms:
        return None
    lowered = text.lower()
    found = [(i, term) for term in terms if term and (i := lowered.find(term)) >= 0]
    if not found:
        return None
    at, term = min(found)
    start = max(0, at - (width - len(term)) // 2)
    end = min(len(text), start + width)
    start = max(0, end - width)
    cut = re.sub(r"\s+", " ", text[start:end]).strip()
    return ("…" if start else "") + cut + ("…" if end < len(text) else "")
