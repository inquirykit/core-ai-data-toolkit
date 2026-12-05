"""
age v1 (age-encryption.org/v1), to X25519 recipients, on ``cryptography``:
what seals a backup's archive to the operator's public keys, and what opens
one with their identity. Both stream, so an archive of any size passes
through in 64 KiB chunks.

A sealed file is a header (one stanza per recipient, each wrapping the file
key, then a MAC of the header under the file key) and the payload, a nonce
then ChaCha20-Poly1305 chunks of 64 KiB, the last flagged as such. Every
chunk but the last is full, and the last is empty only when the whole
payload is: ``Sealing`` holds back a full chunk until it knows whether more
follows. ``Opening`` reads strictly, as the C2SP test vectors ask
(tests/data/age/): canonical base64, lines of 64 columns, the right
arguments, a 16-byte file key, nothing after the last chunk. Stanzas of
other kinds are skipped, as the spec says. pyrage opens what ``Sealing``
writes and writes what ``Opening`` opens (tests/test_seal.py).
"""

import base64
import hashlib
import hmac
import os
import re
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from core import agekeys

VERSION = b"age-encryption.org/v1"
X25519_LABEL = b"age-encryption.org/v1/X25519"
# Plaintext per chunk, and what a sealed chunk adds (its tag).
CHUNK = 64 * 1024
TAG = 16
# A stanza's argument: printable ASCII but space; its body's lines are this wide but the last, which is shorter.
ARGUMENT = re.compile(rb"[\x21-\x7e]+")
COLUMNS = 64
BASE64 = re.compile(rb"[A-Za-z0-9+/]*")
# No header line is longer than this, nor has a header more stanzas: a file that is not age stops being read early.
LONGEST_LINE = 4096
MOST_STANZAS = 1000


class SealError(Exception):
    """A sealed file that cannot be opened: not age, damaged, changed, or not sealed to the identity given."""


def _hkdf(key: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(hashes.SHA256(), 32, salt, info).derive(key)


def _b64(data: bytes) -> bytes:
    return base64.b64encode(data).rstrip(b"=")


def _unb64(text: bytes) -> bytes:
    """Canonical base64 without padding, refused otherwise."""
    if not BASE64.fullmatch(text) or len(text) % 4 == 1:
        raise SealError("The header is damaged: bad base64")
    data = base64.b64decode(text + b"=" * (-len(text) % 4))
    if _b64(data) != text:
        raise SealError("The header is damaged: base64 that is not canonical")
    return data


def _raw(key: X25519PublicKey) -> bytes:
    return key.public_bytes(Encoding.Raw, PublicFormat.Raw)


def _nonce(counter: int, last: bool) -> bytes:
    return counter.to_bytes(11, "big") + (b"\x01" if last else b"\x00")


def _header_mac(file_key: bytes, header: bytes) -> bytes:
    return hmac.new(_hkdf(file_key, b"", b"header"), header, hashlib.sha256).digest()


def identities(text: str) -> list[X25519PrivateKey]:
    """The X25519 identities of an identity file, as age-keygen writes one: an ``AGE-SECRET-KEY-1...`` per line, with
    blank lines and ``#`` comments. ValueError for a line of another kind (a plugin's or post-quantum identity), or
    a file of none."""
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not line.startswith("AGE-SECRET-KEY-1"):
            raise ValueError(f"line {n}: only age X25519 identities (AGE-SECRET-KEY-1...) are taken, one per line")
        try:
            found.append(X25519PrivateKey.from_private_bytes(agekeys.decode("age-secret-key-", line)))
        except ValueError as e:
            raise ValueError(f"line {n}: {e}") from None
    if not found:
        raise ValueError("The identity file holds no identity (AGE-SECRET-KEY-1...)")
    return found


class Sealing:
    """A writable stream that seals what is written to ``out`` for ``recipients`` (age1... each). ``close`` seals the
    last chunk and leaves ``out`` open. ``file_key`` opens what it wrote (``Opening``) until the caller drops it."""

    def __init__(self, out: BinaryIO, recipients: list[str]):
        if not recipients:
            raise ValueError("Sealing needs at least one recipient")
        self.out, self.file_key = out, os.urandom(16)
        header = VERSION + b"\n"
        for recipient in recipients:
            key = agekeys.recipient(recipient)
            ephemeral = X25519PrivateKey.generate()
            share = _raw(ephemeral.public_key())
            shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(key))
            body = ChaCha20Poly1305(_hkdf(shared, share + key, X25519_LABEL)).encrypt(bytes(12), self.file_key, None)
            # 32 bytes are one line of base64, shorter than a full one: the stanza's last.
            header += b"-> X25519 " + _b64(share) + b"\n" + _b64(body) + b"\n"
        header += b"---"
        nonce = os.urandom(16)
        out.write(header + b" " + _b64(_header_mac(self.file_key, header)) + b"\n" + nonce)
        self._aead = ChaCha20Poly1305(_hkdf(self.file_key, nonce, b"payload"))
        self._counter = 0
        self._held = bytearray()
        self.closed = False

    def write(self, data: bytes) -> int:
        self._held += data
        start = 0
        with memoryview(self._held) as view:
            # A full chunk is sealed only once a byte after it is here: the last chunk may be full, never empty.
            while len(view) - start > CHUNK:
                self._seal(view[start:start + CHUNK], last=False)
                start += CHUNK
        del self._held[:start]
        return len(data)

    def _seal(self, chunk: memoryview | bytearray, last: bool) -> None:
        self.out.write(self._aead.encrypt(_nonce(self._counter, last), bytes(chunk), None))
        self._counter += 1

    def flush(self) -> None:
        pass

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._seal(self._held, last=True)
            self._held.clear()

    def __enter__(self) -> Sealing:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class Opening:
    """A readable stream of what ``source`` holds sealed, opened with one of ``identities`` or with its ``file_key``
    (the one ``Sealing`` made: it checks the header's MAC, not the stanzas). SealError as soon as the header does not
    open, and on reading a chunk that does not: what was read before it is not to be trusted. Read to its end, it has
    checked that the payload ended where its last chunk says."""

    def __init__(self, source: BinaryIO, identities: list[X25519PrivateKey] = (), file_key: bytes | None = None):
        self.source = source
        stanzas, header, mac = self._header()
        if file_key is None:
            file_key = self._unwrap(stanzas, identities)
        if not hmac.compare_digest(_header_mac(file_key, header), mac):
            raise SealError("The header was changed: its MAC does not match")
        nonce = self._exactly(16)
        if len(nonce) != 16:
            raise SealError("The file ends before its payload")
        self._aead = ChaCha20Poly1305(_hkdf(file_key, nonce, b"payload"))
        self._counter = 0
        self._next = self._exactly(CHUNK + TAG)
        # The chunk opened last, and how much of it has been read.
        self._plain, self._at = b"", 0
        self._done = False

    # -------------------------------------------------------------- header
    def _line(self) -> bytes:
        """The next line of the header, without its newline."""
        line = bytearray()
        while (byte := self.source.read(1)) != b"\n":
            if not byte or len(line) >= LONGEST_LINE:
                raise SealError("This is not an age file, or its header is cut short")
            line += byte
        return bytes(line)

    def _header(self) -> tuple[list[tuple[list[bytes], bytes]], bytes, bytes]:
        """The stanzas (arguments, body), the header as its MAC covers it, and the MAC."""
        if self._line() != VERSION:
            raise SealError("This is not an age file of version 1")
        header = VERSION + b"\n"
        stanzas = []
        line = self._line()
        while line.startswith(b"-> "):
            header += line + b"\n"
            arguments = line[3:].split(b" ")
            if not all(ARGUMENT.fullmatch(a) for a in arguments):
                raise SealError("The header is damaged: a stanza's arguments")
            body = b""
            while True:
                row = self._line()
                header += row + b"\n"
                if len(row) > COLUMNS:
                    raise SealError("The header is damaged: a line too long")
                body += _unb64(row)
                if len(row) < COLUMNS:
                    break
            stanzas.append((arguments, body))
            if len(stanzas) > MOST_STANZAS:
                raise SealError(f"The header is damaged: more than {MOST_STANZAS} stanzas")
            line = self._line()
        if not stanzas or not line.startswith(b"--- "):
            raise SealError("The header is damaged: no stanza, or no MAC")
        if len(stanzas) > 1 and any(arguments[0] == b"scrypt" for arguments, _ in stanzas):
            raise SealError("The header is damaged: an scrypt stanza must be alone")
        mac = _unb64(line[4:])
        if len(mac) != 32:
            raise SealError("The header is damaged: its MAC")
        return stanzas, header + b"---", mac

    @staticmethod
    def _unwrap(stanzas: list[tuple[list[bytes], bytes]], identities: list[X25519PrivateKey]) -> bytes:
        """The file key, from the first X25519 stanza one of ``identities`` opens."""
        for arguments, body in stanzas:
            if arguments[0] != b"X25519":
                continue  # another kind, or a grease stanza
            if len(arguments) != 2:
                raise SealError("The header is damaged: an X25519 stanza's arguments")
            share = _unb64(arguments[1])
            if len(share) != 32 or len(body) != 16 + TAG:
                raise SealError("The header is damaged: an X25519 stanza's share or file key")
            for identity in identities:
                try:
                    shared = identity.exchange(X25519PublicKey.from_public_bytes(share))
                except ValueError:
                    raise SealError("The header is damaged: an X25519 share of low order") from None
                key = _hkdf(shared, share + _raw(identity.public_key()), X25519_LABEL)
                try:
                    return ChaCha20Poly1305(key).decrypt(bytes(12), body, None)
                except InvalidTag:
                    continue
        raise SealError("This file is not sealed to the identity given")

    # ------------------------------------------------------------- payload
    def _exactly(self, n: int) -> bytes:
        """``n`` bytes of the source, fewer only at its end."""
        data = self.source.read(n)
        while data and len(data) < n and (more := self.source.read(n - len(data))):
            data += more
        return data

    def _open_next(self) -> None:
        """Open the next chunk into ``_plain``; the last is the one the source ends after."""
        chunk = self._next
        if len(chunk) < TAG:
            raise SealError("The payload is cut short")
        self._next = self._exactly(CHUNK + TAG) if len(chunk) == CHUNK + TAG else b""
        last = not self._next
        try:
            plain = self._aead.decrypt(_nonce(self._counter, last), chunk, None)
        except InvalidTag:
            raise SealError("The payload is damaged, cut short or changed") from None
        if last and not plain and self._counter:
            raise SealError("The payload ends with an empty chunk")
        self._counter += 1
        self._plain, self._at, self._done = plain, 0, last

    def read(self, n: int = -1) -> bytes:
        out = bytearray()
        while n < 0 or len(out) < n:
            if self._at == len(self._plain):
                if self._done:
                    break
                self._open_next()
                continue
            end = len(self._plain) if n < 0 else min(len(self._plain), self._at + n - len(out))
            out += self._plain[self._at:end]
            self._at = end
        return bytes(out)
