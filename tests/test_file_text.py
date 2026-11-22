"""A file's text (core/text.py's file_text): PDFs and Word documents read, refused plainly when they cannot be."""

import contextlib
import io
import time
import zipfile

import pytest

from core import text
from core.errors import Refused
from core.text import file_text


def pdf(*pages: str) -> bytes:
    """A PDF of one line of Helvetica text a page, written by hand (pypdf writes PDFs but draws no text)."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(len(pages))),
                                                             len(pages)),
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, page in enumerate(pages):
        stream = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % page.encode("latin-1")
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R "
                       b"/Resources << /Font << /F1 3 0 R >> >> >>" % (5 + 2 * i))
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    return written(objects)


def written(objects: list[bytes]) -> bytes:
    """A PDF of ``objects``, numbered from 1, the first its catalog."""
    out, offsets = io.BytesIO(b"%PDF-1.4\n"), []
    out.seek(0, io.SEEK_END)
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n%s\nendobj\n" % (number, body))
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    out.write(b"".join(b"%010d 00000 n \n" % at for at in offsets))
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return out.getvalue()


def encrypted(data: bytes, user: str, owner: str) -> bytes:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
    writer.encrypt(user, owner_password=owner, algorithm="AES-256")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def docx(body: str, *, prolog: str = "") -> bytes:
    """A Word document whose body is ``body`` (paragraphs of w: elements)."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", f'<?xml version="1.0"?>{prolog}<w:document {W}><w:body>{body}'
                                              "</w:body></w:document>")
    return out.getvalue()


def test_a_pdfs_text_is_read_its_pages_apart_by_a_blank_line():
    data = pdf("The first page", "The second   page")
    assert file_text("report.pdf", "application/pdf", data) == "The first page\n\nThe second page"
    # By its name too, when its type is not said.
    assert file_text("report.pdf", "application/octet-stream", data) == "The first page\n\nThe second page"


def test_a_pdf_locked_by_a_password_is_refused_and_one_locked_only_against_copying_is_read():
    data = pdf("Secret plans")
    with pytest.raises(Refused, match="locked.pdf is encrypted with a password"):
        file_text("locked.pdf", "application/pdf", encrypted(data, "user", "owner"))
    assert file_text("open.pdf", "application/pdf", encrypted(data, "", "owner")) == "Secret plans"


def test_a_pdf_that_does_not_parse_or_is_too_long_is_refused(monkeypatch):
    with pytest.raises(Refused, match="broken.pdf is not a PDF this can read"):
        file_text("broken.pdf", "application/pdf", b"%PDF-1.4 and then nothing")
    data = pdf("one", "two", "three")
    monkeypatch.setattr(text, "MAX_PAGES", 2)
    with pytest.raises(Refused, match="has 3 pages, more than the 2"):
        file_text("long.pdf", "application/pdf", data)
    monkeypatch.setattr(text, "MAX_PAGES", 10)
    monkeypatch.setattr(text, "MAX_EXTRACTED", 5)
    with pytest.raises(Refused, match="more than 5 characters"):
        file_text("long.pdf", "application/pdf", data)


def stream(data: bytes, extra: bytes = b"") -> bytes:
    return b"<< /Length %d %s>>\nstream\n%s\nendstream" % (len(data), extra, data)


def test_a_pdf_that_draws_one_form_over_and_over_is_refused_in_time():
    # A form of many operators (and a text, so it is read), drawn again and again: each draw parses it again.
    form = b"BT /F1 12 Tf (a) Tj ET " + b"0 0 m " * 100_000
    data = written([b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
                    b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
                    b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R "
                    b"/Resources << /Font << /F1 3 0 R >> /XObject << /X0 6 0 R >> >> >>",
                    stream(b"/X0 Do " * 1000),
                    stream(form, b"/Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> ")])
    started = time.monotonic()
    with pytest.raises(Refused, match="takes longer than 0.5 s to read"):
        text.pdf_text("drawn.pdf", data, seconds=0.5)
    assert time.monotonic() - started < 5


def test_a_pdf_whose_fonts_take_long_to_read_is_refused_in_time():
    # Pages without an operator, each naming a font with a long ToUnicode map, which pypdf reads again for each.
    import zlib

    def packed(data: bytes) -> bytes:
        z = zlib.compress(data)
        return b"<< /Length %d /Filter /FlateDecode >>\nstream\n%s\nendstream" % (len(z), z)

    pages = 40
    codes = b"\n".join(b"<%04X> <0041>" % i for i in range(30_000))
    cmap = b"begincmap 1 begincodespacerange <0000> <FFFF> endcodespacerange 30000 beginbfchar\n%s\nendbfchar endcmap" % codes
    page = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R "
            b"/Resources << /Font << /F1 3 0 R >> >> >>")
    data = written([b"<< /Type /Catalog /Pages 2 0 R >>",
                    b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % (6 + i) for i in range(pages)), pages),
                    b"<< /Type /Font /Subtype /Type0 /BaseFont /F /Encoding /Identity-H /ToUnicode 4 0 R >>",
                    packed(cmap), packed(b""), *[page] * pages])
    started = time.monotonic()
    with pytest.raises(Refused, match="takes longer than 0.5 s to read"):
        text.pdf_text("fonts.pdf", data, seconds=0.5)
    assert time.monotonic() - started < 5


def test_each_pdf_is_read_by_a_reader_started_ahead_and_one_that_waited_long_is_passed_over(monkeypatch):
    data = pdf("Hello there")
    assert text.pdf_text("a.pdf", data) == "Hello there"
    ahead, _ = text._spare
    assert ahead.poll() is None  # waiting, its imports done, for the next PDF
    assert text.pdf_text("b.pdf", data) == "Hello there"
    assert ahead.wait(5) == 0 and text._spare[0] is not ahead  # it read that one and ended; another waits
    # One that has waited half its time is ended, and the PDF read by a reader of its own.
    waited, _ = text._spare
    monkeypatch.setattr(text, "READER_IDLE_S", 0)
    assert text.pdf_text("c.pdf", data) == "Hello there"
    assert waited.returncode is not None and waited.returncode != 0
    # One that ended by itself as it waited is passed over too.
    monkeypatch.setattr(text, "READER_IDLE_S", 600)
    assert text.pdf_text("d.pdf", data) == "Hello there"
    gone, _ = text._spare
    gone.kill()
    gone.wait()
    assert text.pdf_text("e.pdf", data) == "Hello there"


def test_a_word_documents_paragraphs_are_its_lines():
    body = ("<w:p><w:r><w:t>Title</w:t></w:r></w:p>"
            "<w:p><w:r><w:t xml:space=\"preserve\">Split </w:t></w:r><w:r><w:t>runs</w:t><w:tab/><w:t>tab</w:t></w:r></w:p>"
            "<w:p/>"
            "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>cell one</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>cell two</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
            # A text box's paragraph within one: a line of its own, not twice.
            "<w:p><w:r><w:t>Outer</w:t><w:txbxContent><w:p><w:r><w:t>Boxed</w:t></w:r></w:p></w:txbxContent></w:r></w:p>")
    kind = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert file_text("memo.docx", kind, docx(body)) == "Title\nSplit runs\ttab\ncell one\ncell two\nOuter\nBoxed"
    assert file_text("memo.docx", "", docx(body)).startswith("Title")


def test_a_word_document_that_is_not_one_or_declares_entities_is_refused():
    with pytest.raises(Refused, match="not a Word document"):
        file_text("memo.docx", "", b"PK not really")
    with pytest.raises(Refused, match="not a Word document"):  # a zip without a body
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("other.xml", "<x/>")
        file_text("memo.docx", "", out.getvalue())
    laughs = '<!DOCTYPE lol [<!ENTITY lol "lol">]>'
    with pytest.raises(Refused, match="declares XML entities"):
        file_text("memo.docx", "", docx("<w:p><w:r><w:t>&lol;</w:t></w:r></w:p>", prolog=laughs))


def test_a_text_box_word_keeps_twice_is_read_once():
    mc = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    box = "<w:txbxContent><w:p><w:r><w:t>Boxed</w:t></w:r></w:p></w:txbxContent>"
    body = (f"<w:p><w:r><w:t>Outer</w:t></w:r><w:r><mc:AlternateContent {mc}><mc:Choice Requires=\"wps\">{box}"
            f"</mc:Choice><mc:Fallback>{box}</mc:Fallback></mc:AlternateContent></w:r></w:p>")
    assert file_text("memo.docx", "", docx(body)) == "Outer\nBoxed"
    # A Fallback is read when its Choice gave no text: a symbol Word draws from a font, written as text for others.
    smile = (f"<w:p><w:r><w:t xml:space=\"preserve\">Thanks </w:t></w:r><mc:AlternateContent {mc}><mc:Choice "
             f"Requires=\"w14\"><w:r><w:sym w:char=\"1F60A\"/></w:r></mc:Choice><mc:Fallback><w:r><w:t>😊</w:t>"
             f"</w:r></mc:Fallback></mc:AlternateContent><w:r><w:t xml:space=\"preserve\"> all</w:t></w:r></w:p>")
    assert file_text("memo.docx", "", docx(smile)) == "Thanks 😊 all"


def peak_bytes(read) -> int:
    """The most memory Python held while ``read()`` ran."""
    import tracemalloc

    tracemalloc.start()
    with contextlib.suppress(Refused):
        read()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return peak


def test_a_word_documents_body_is_read_as_a_stream(monkeypatch):
    # Millions of empty runs: no text, and no tree of them in memory (a tree of them is hundreds of megabytes).
    empty = docx("<w:p>" + "<w:r/>" * 2_000_000 + "</w:p>")
    assert file_text("empty.docx", "", empty) == ""
    assert peak_bytes(lambda: file_text("empty.docx", "", empty)) < 20 * 1024 ** 2
    # One text of millions of characters is refused as they come, not once its paragraph ends.
    monkeypatch.setattr(text, "MAX_EXTRACTED", 1000)
    long = docx("<w:p><w:r><w:t>" + "a" * 20_000_000 + "</w:t></w:r></w:p>")
    with pytest.raises(Refused, match="more than 1,000 characters"):
        file_text("long.docx", "", long)
    assert peak_bytes(lambda: file_text("long.docx", "", long)) < 10 * 1024 ** 2
    monkeypatch.undo()
    # Entities declared in a body that is not UTF-8 are refused as well.
    laughs = '<!DOCTYPE d [<!ENTITY lol "lol">]>'
    body = f'<?xml version="1.0" encoding="UTF-16"?>{laughs}<w:document {W}><w:body><w:p><w:r><w:t>&lol;</w:t>' \
           "</w:r></w:p></w:body></w:document>"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("word/document.xml", body.encode("utf-16"))
    with pytest.raises(Refused, match="declares XML entities"):
        file_text("memo.docx", "", out.getvalue())


def test_other_files_are_read_as_before():
    assert file_text("page.html", "text/html", b"<p>Hello</p><script>x()</script>") == "Hello"
    assert file_text("notes.txt", "text/plain", "café".encode()) == "café"
    with pytest.raises(UnicodeDecodeError):
        file_text("cat.png", "image/png", b"\x89PNG\xff")
