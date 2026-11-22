"""
The words of files: the visible text of HTML and MHTML pages and the content of
plain text. ``capture_text`` gives an evidence capture's, for its workspace's
search (evidence/store.py's ``search`` table): its artifacts' text as one, at
most MAX_TEXT characters, screenshots and other files having none to give. A
page that does not parse gives what it can, never an error.

``file_text`` gives one file's, for a workflow's File node (workflows/): a
page's, a text's, and a PDF's (pypdf) or a Word document's (DOCX, the standard
library), a paragraph a line and a PDF's pages apart by a blank line. Those two
are refused (Refused, saying why) when they do not parse, are encrypted with a
password, hold more than MAX_PAGES pages or MAX_EXTRACTED characters (their
bytes, compressed, say little of how long their text is), or, a PDF, take
longer than PDF_SECONDS to read. Nothing in a file is run: a PDF's scripts and
a document's macros are never read.

``snippet`` cuts the part of a text around the first word a search looks for.
"""

import email
import email.policy
import io
import re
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
# The longest a PDF's text takes to read: a small file can draw one form a million times, each read again.
PDF_SECONDS = 60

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
# The copy of a text box (or a drawing) Word keeps for readers that cannot show it, whose text is read once already.
FALLBACK = "http://schemas.openxmlformats.org/markup-compatibility/2006 Fallback"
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
            payload = part.get_payload(decode=True) or b""
            text = _decode(payload, part.get_content_charset())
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


def _capped(name: str, length: int) -> None:
    if length > MAX_EXTRACTED:
        raise Refused(f"{name} holds more than {MAX_EXTRACTED:,} characters of text, more than this reads")


def pdf_text(name: str, data: bytes, seconds: float = PDF_SECONDS) -> str:
    """A PDF's text, its pages apart by a blank line. One that only an owner's password locks (against copying or
    printing) is read, as a viewer reads it. Reading stops (Refused) past ``seconds``: pypdf's reading runs on a
    thread, which nothing else could stop."""
    from pypdf import PdfReader

    deadline = time.monotonic() + seconds

    def in_time(*_: object) -> None:  # before every operator, a form's too
        if time.monotonic() > deadline:
            raise Refused(f"{name} takes longer than {seconds:g} s to read")

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise Refused(f"{name} is encrypted with a password")
        pages = len(reader.pages)
        if pages > MAX_PAGES:
            raise Refused(f"{name} has {pages:,} pages, more than the {MAX_PAGES:,} this reads")
        texts, length = [], 0
        for page in reader.pages:
            text = _paragraphs(page.extract_text(visitor_operand_before=in_time) or "")
            length += len(text)
            _capped(name, length)
            texts.append(text)
    except Refused:
        raise
    except Exception as e:  # pypdf's errors, and what a broken file makes of its parser
        raise Refused(f"{name} is not a PDF this can read ({type(e).__name__}: {str(e)[:200]})") from None
    return "\n\n".join(t for t in texts if t)


def docx_text(name: str, data: bytes) -> str:
    """A Word document's text, a paragraph a line (a table's cells each one), tabs and line breaks kept. Its body is
    read as a stream, never as a tree: a body of millions of empty elements costs no memory, and one that declares
    entities (a billion laughs, in any encoding) is refused before they are read."""
    from xml.parsers import expat

    lines: list[str | None] = []
    # The paragraphs open, innermost last: each its place in ``lines`` (taken when it starts, so a text box's
    # paragraph comes after the one it is in) and its parts.
    open_: list[tuple[int, list[str]]] = []
    in_text = skipped = 0
    length = 0

    def start(tag: str, _attrs: dict) -> None:
        nonlocal in_text, skipped
        if tag == FALLBACK or skipped:
            skipped += tag == FALLBACK
        elif tag == W_P:
            lines.append(None)
            open_.append((len(lines) - 1, []))
        elif not open_:
            return
        elif tag == W_T:
            in_text += 1
        elif tag == W_TAB:
            open_[-1][1].append("\t")
        elif tag in W_BREAKS:
            open_[-1][1].append("\n")

    def end(tag: str) -> None:
        nonlocal in_text, length, skipped
        if tag == FALLBACK or skipped:
            skipped -= tag == FALLBACK
        elif tag == W_T and in_text:
            in_text -= 1
        elif tag == W_P and open_:
            at, parts = open_.pop()
            line = "".join(parts).strip()
            length += len(line) + 1
            _capped(name, length)
            lines[at] = line

    def text(data: str) -> None:
        if in_text and open_ and not skipped:
            open_[-1][1].append(data)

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
