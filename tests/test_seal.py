"""age sealing and opening (backup/seal.py, core/agekeys.py): held to C2SP's test vectors for opening, and to pyrage
both ways, since the vectors cannot test sealing; strict about every way a file can be cut, changed or mistyped.

tests/data/age/ holds the vectors of https://github.com/C2SP/CCTV, age/testdata, at b88c4b2 (2026-11-01), that apply
here: every one but the armored, the scrypt (passphrase) and the post-quantum (AGE-SECRET-KEY-PQ) ones, and
scrypt_and_x25519, which opens with an identity. To refresh them, copy those again from a newer commit and say which
here."""

import hashlib
import io
import random
import zlib
from pathlib import Path

import pyrage
import pytest
from pyrage import x25519

from backup.seal import CHUNK, Opening, SealError, Sealing, identities
from core import agekeys
from core.agekeys import recipient, recipients

VECTORS = Path(__file__).parent / "data" / "age"
SIZES = [0, 1, CHUNK - 1, CHUNK, CHUNK + 1, 2 * CHUNK]


def _vector(path: Path) -> tuple[dict[str, list[str]], bytes]:
    """A vector's header (each key's values) and its age file."""
    text, _, body = path.read_bytes().partition(b"\n\n")
    header: dict[str, list[str]] = {}
    for line in text.decode().splitlines():
        key, _, value = line.partition(": ")
        header.setdefault(key, []).append(value)
    return header, zlib.decompress(body) if header.get("compressed") == ["zlib"] else body


@pytest.mark.parametrize("path", sorted(VECTORS.iterdir()), ids=lambda p: p.name)
def test_c2sp_vectors_open_or_are_refused_as_they_say(path):
    header, body = _vector(path)
    expect = header["expect"][0]
    keys = identities("\n".join(header["identity"])) if "identity" in header else []
    file_key = bytes.fromhex(header["file key"][0])
    openings = [lambda: Opening(io.BytesIO(body), keys)]
    if expect in ("success", "HMAC failure", "payload failure"):
        # The file key, as the runner reads its own archive back, passes the stanzas by: held to the rest.
        openings.append(lambda: Opening(io.BytesIO(body), file_key=file_key))
    for opening in openings:
        if expect == "success":
            assert hashlib.sha256(opening().read()).hexdigest() == header["payload"][0]
        else:
            with pytest.raises(SealError, match="not sealed to" if expect == "no match" else None):
                opening().read()


def _key() -> tuple[str, str]:
    """A new identity, and its recipient."""
    identity = x25519.Identity.generate()
    return str(identity), str(identity.to_public())


def _sealed(data: bytes, to: list[str], writes: str) -> bytes:
    """``data`` sealed to ``to``, written in pieces of one byte, 65535, 65537 or of random sizes."""
    out = io.BytesIO()
    sizes = {"1": lambda: 1, "65535": lambda: 65535, "65537": lambda: 65537,
             "random": lambda: random.randint(1, 3 * CHUNK)}[writes]
    with Sealing(out, to) as sealing:
        at = 0
        while at < len(data):
            n = sizes()
            sealing.write(data[at:at + n])
            at += n
    return out.getvalue()


@pytest.mark.parametrize("writes", ["1", "65535", "65537", "random"])
@pytest.mark.parametrize("size", SIZES)
def test_what_is_sealed_opens_with_ours_and_with_pyrage(size, writes):
    (identity, to), (other, also) = _key(), _key()
    data = random.randbytes(size)
    sealed = _sealed(data, [to, also], writes)
    assert Opening(io.BytesIO(sealed), identities(identity)).read() == data
    assert Opening(io.BytesIO(sealed), identities(other)).read() == data
    assert pyrage.decrypt(sealed, [x25519.Identity.from_str(identity)]) == data
    assert pyrage.decrypt(sealed, [x25519.Identity.from_str(other)]) == data


@pytest.mark.parametrize("size", SIZES)
def test_what_pyrage_seals_opens_with_ours_read_in_any_pieces(size):
    (identity, to), (other, also) = _key(), _key()
    data = random.randbytes(size)
    sealed = pyrage.encrypt(data, [x25519.Recipient.from_str(to), x25519.Recipient.from_str(also)])
    assert Opening(io.BytesIO(sealed), identities(other)).read() == data
    opening, got = Opening(io.BytesIO(sealed), identities(identity)), b""
    while piece := opening.read(random.randint(1, 3 * CHUNK)):
        got += piece
    assert got == data


def test_the_file_key_opens_what_was_sealed_without_an_identity():
    _, to = _key()
    out = io.BytesIO()
    with Sealing(out, [to]) as sealing:
        sealing.write(b"payload")
    assert Opening(io.BytesIO(out.getvalue()), file_key=sealing.file_key).read() == b"payload"
    with pytest.raises(SealError, match="MAC"):
        Opening(io.BytesIO(out.getvalue()), file_key=bytes(16))


def _chunks(sealed: bytes) -> tuple[bytes, list[bytes]]:
    """A sealed file's header with its nonce, and its sealed chunks."""
    end = sealed.index(b"\n---") + 1
    end = sealed.index(b"\n", end) + 1 + 16
    body = sealed[end:]
    return sealed[:end], [body[i:i + CHUNK + 16] for i in range(0, len(body), CHUNK + 16)]


def test_a_wrong_identity_a_changed_header_and_a_changed_payload_are_refused():
    (identity, to), (stranger, _) = _key(), _key()
    data = random.randbytes(3 * CHUNK + 10)
    sealed = _sealed(data, [to], "random")
    head, chunks = _chunks(sealed)
    keys = identities(identity)
    with pytest.raises(SealError, match="not sealed to"):
        Opening(io.BytesIO(sealed), identities(stranger))
    # A stanza added, of a kind that is skipped: only the MAC tells
    changed = head.replace(b"\n---", b"\n-> grease\n\n---", 1) + b"".join(chunks)
    with pytest.raises(SealError, match="MAC"):
        Opening(io.BytesIO(changed), keys)
    for damaged in (head + b"".join(chunks[:-1]),                            # the last chunk dropped
                    head + chunks[1] + chunks[0] + b"".join(chunks[2:]),      # two chunks swapped
                    sealed + b"\x00",                                         # a byte after the end
                    sealed[:-1]):                                             # a byte short
        with pytest.raises(SealError, match="payload"):
            Opening(io.BytesIO(damaged), keys).read()


def _bech32(hrp: str, data: bytes) -> str:
    """``data`` in Bech32 under ``hrp``: keys that are well formed, to be refused for what they hold."""
    acc = bits = 0
    words = []
    for byte in data:
        acc, bits = acc << 8 | byte, bits + 8
        while bits >= 5:
            bits -= 5
            words.append(acc >> bits & 31)
    if bits:
        words.append(acc << (5 - bits) & 31)
    check = agekeys._polymod(agekeys._expanded(hrp) + words + [0] * 6) ^ 1
    return hrp + "1" + "".join(agekeys.CHARSET[w] for w in words + [check >> 5 * (5 - i) & 31 for i in range(6)])


KEY = bytes(range(1, 33))
GOOD = _bech32("age", KEY)


@pytest.mark.parametrize("text, said", [
    (GOOD[:-1] + ("q" if GOOD[-1] != "q" else "p"), "checksum"),
    (_bech32("agf", KEY), "not an age key"),
    (_bech32("age", KEY + b"x"), "32 bytes"),
    (_bech32("age", KEY[:-1]), "32 bytes"),
    (_bech32("age", bytes(32)), "low-order"),
    (GOOD[:5].upper() + GOOD[5:], "mixes"),
    ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGxvbmdlcg user@host", "SSH"),
    (_bech32("age1pq", KEY), "post-quantum"),
    (_bech32("age1yubikey", KEY), "plugin"),
])
def test_a_recipient_that_would_not_seal_is_refused(text, said):
    with pytest.raises(ValueError, match=said):
        recipient(text)
    with pytest.raises(ValueError, match=said):
        recipients(f"{_key()[1]}, {text}")


def test_recipients_are_a_list_in_lower_case():
    first, second = _key()[1], _key()[1]
    assert recipients(f" {first.upper()} ,{second},") == [first, second]
    assert recipients("") == []


def test_an_identity_file_takes_comments_and_refuses_other_kinds():
    identity, to = _key()
    assert len(identities(f"# created: today\n# public key: {to}\n{identity}\n\n")) == 1
    for text in ("", "# only a comment", "AGE-PLUGIN-YUBIKEY-1QQQQ", to):
        with pytest.raises(ValueError):
            identities(text)


def test_a_mistyped_identity_is_told_without_its_text():
    identity, _ = _key()
    for typo in (identity[:-1] + ("Q" if identity[-1] != "Q" else "P"), identity[:20] + identity[20:].lower()):
        with pytest.raises(ValueError) as refused:
            identities(f"# a comment\n{typo}")
        assert str(refused.value).startswith("line 2: ") and identity[16:40] not in str(refused.value).upper()


def test_a_header_of_too_many_stanzas_is_refused_early():
    identity, to = _key()
    sealed = _sealed(b"payload", [to], "1")
    many = sealed.replace(b"\n---", b"\n" + b"-> grease\n\n" * 1001 + b"---", 1)
    with pytest.raises(SealError, match="more than 1000 stanzas"):
        Opening(io.BytesIO(many), identities(identity))
