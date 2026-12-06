"""
age's keys as text: Bech32 (BIP 173, without its length limit) and the
checks a recipient must pass to be sealed to. An X25519 recipient is
``age1...`` (a public key: whoever holds it can seal, not open), an identity
``AGE-SECRET-KEY-1...`` (the private key that opens). Read by the
BACKUP_RECIPIENTS setting (core/config.py) and by backup/seal.py, so
recipients are checked by one piece of code.
"""

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
GENERATOR = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)


def _polymod(values: list[int]) -> int:
    check = 1
    for v in values:
        top = check >> 25
        check = (check & 0x1FFFFFF) << 5 ^ v
        for i, g in enumerate(GENERATOR):
            check ^= g if (top >> i) & 1 else 0
    return check


def _expanded(hrp: str) -> list[int]:
    return [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]


def decode(hrp: str, text: str) -> bytes:
    """The 32-byte key ``text`` holds under the prefix ``hrp`` ("age", "age-secret-key-"). ValueError, saying what is
    wrong, for another prefix, mixed case, a bad checksum, padding left over or another length; never with the text,
    which may be a secret key."""
    if text not in (text.lower(), text.upper()):
        raise ValueError("the key mixes upper and lower case")
    lowered = text.lower()
    found, _, rest = lowered.rpartition("1")
    if found != hrp:
        raise ValueError(f"the key is not an age key of the kind {hrp}1...")
    data = [CHARSET.find(c) for c in rest]
    if -1 in data or len(data) < 6 or _polymod(_expanded(hrp) + data) != 1:
        raise ValueError("the key is mistyped: its checksum does not match")
    acc = bits = 0
    out = bytearray()
    for v in data[:-6]:
        acc, bits = acc << 5 | v, bits + 5
        if bits >= 8:
            bits -= 8
            out.append(acc >> bits & 0xFF)
    if bits >= 5 or acc & ((1 << bits) - 1) or len(out) != 32:
        raise ValueError("the key does not hold 32 bytes")
    return bytes(out)


def recipient(text: str) -> bytes:
    """The X25519 public key of the age recipient ``text`` (``age1...``). ValueError for one that would not seal: not an
    age X25519 recipient (an SSH key, a post-quantum or a plugin's recipient), mistyped, or a key every share with
    which is zero (a low-order point)."""
    if text.startswith(("ssh-", "sk-ssh-", "ecdsa-")):
        raise ValueError(f"{text[:20]!r}... is an SSH key: only age X25519 recipients (age1...) are taken")
    if text.lower().startswith("age1pq1"):
        raise ValueError(f"{text[:20]!r}... is a post-quantum recipient: only age X25519 recipients (age1...) are taken")
    if text.lower().startswith("age1") and text.lower().rpartition("1")[0] != "age":
        raise ValueError(f"{text[:20]!r}... is a plugin's recipient: only age X25519 recipients (age1...) are taken")
    key = decode("age", text)
    try:
        X25519PrivateKey.generate().exchange(X25519PublicKey.from_public_bytes(key))
    except ValueError:
        raise ValueError(f"{text!r} is not a usable key (a low-order point)") from None
    return key


class IdentityGiven(ValueError):
    """An identity where a recipient goes: the setting that holds it is not shown (core/config.py)."""


def recipients(text: str) -> list[str]:
    """BACKUP_RECIPIENTS: comma-separated age recipients, each checked, in lower case; empty is none. IdentityGiven
    for an identity among them, the likeliest mistake: in the file age-keygen writes, the public key is a comment and
    the identity the one line that is not."""
    if "age-secret-key-" in text.lower():
        raise IdentityGiven("it holds an identity (AGE-SECRET-KEY-1..., the key that opens the backups), where the "
                            "public key (age1..., the identity file's comment) goes")
    found = [v.strip() for v in text.split(",") if v.strip()]
    for value in found:
        recipient(value)
    return [value.lower() for value in found]
