"""
Reads one PDF's text for core/text.py's pdf_text, in a process of its own, which pdf_text kills past its time. It is
started ahead of the PDF, and imports pypdf while it waits: on stdin, a line of JSON (the PDF's name, MAX_PAGES,
MAX_EXTRACTED and the seconds it has), then the PDF; on stdout, JSON: {"text"}, or {"refused": why}. It ends itself a
little after its time too (an alarm), should the service that started it be gone, or once it has waited the seconds
its argument gives; and is held to PDF_MEMORY where the system holds a process to a size (Linux).
"""

import contextlib
import json
import math
import resource
import signal
import sys

import pypdf  # noqa: F401  imported as it waits, so a read is only its reading

from core.errors import Refused
from core.text import PDF_MEMORY, read_pdf


def main() -> None:
    signal.alarm(max(1, int(sys.argv[1])))  # 0 would be no alarm
    with contextlib.suppress(ValueError, OSError):  # macOS does not hold a process to it
        resource.setrlimit(resource.RLIMIT_AS, (PDF_MEMORY, PDF_MEMORY))
    line = sys.stdin.buffer.readline()
    if not line:
        return  # the service went, or never sent one
    ask = json.loads(line)
    signal.alarm(math.ceil(ask["seconds"]) + 5)
    try:
        answer = {"text": read_pdf(ask["name"], sys.stdin.buffer.read(), ask["max_pages"], ask["max_chars"])}
    except Refused as e:
        answer = {"refused": str(e)}
    sys.stdout.write(json.dumps(answer))


if __name__ == "__main__":
    main()
