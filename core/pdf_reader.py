"""
Reads one PDF's text for core/text.py's pdf_text, in a process of its own, which pdf_text kills past its time: the
PDF on stdin; its name, MAX_PAGES, MAX_EXTRACTED and the seconds it has as arguments; on stdout, JSON: {"text"}, or
{"refused": why}. It ends itself a little after its time too (an alarm), should the service that started it be gone,
and is held to PDF_MEMORY where the system holds a process to a size (Linux).
"""

import contextlib
import json
import math
import resource
import signal
import sys

from core.errors import Refused
from core.text import PDF_MEMORY, read_pdf


def main() -> None:
    name, max_pages, max_chars, seconds = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4])
    signal.alarm(math.ceil(seconds) + 5)
    with contextlib.suppress(ValueError, OSError):  # macOS does not hold a process to it
        resource.setrlimit(resource.RLIMIT_AS, (PDF_MEMORY, PDF_MEMORY))
    try:
        answer = {"text": read_pdf(name, sys.stdin.buffer.read(), max_pages, max_chars)}
    except Refused as e:
        answer = {"refused": str(e)}
    sys.stdout.write(json.dumps(answer))


if __name__ == "__main__":
    main()
