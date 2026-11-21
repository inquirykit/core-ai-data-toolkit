"""
Where a request an admin wrote may go: an enricher's source, a webhook endpoint
saved from /admin. Only to a public address, unless the operator lets it reach
the local network, because the admin key must not reach the host's network
through the service. The host is resolved first, and a private, loopback or
link-local address is refused. A name that resolves elsewhere by the time the
request connects is not caught here; a redirect is the caller's to refuse.
"""

import asyncio
import ipaddress
from urllib.parse import urlsplit

from .errors import Refused


async def check_public(url: str, allow_private: bool = False) -> None:
    """Refuse (Refused, a ValueError) a URL that is not http or https, has no host, or, unless ``allow_private``,
    whose host resolves to an address that is not public."""
    parts = urlsplit(url)
    host = parts.hostname
    if not host:
        raise Refused("the URL has no host")
    if parts.scheme not in ("http", "https"):
        raise Refused(f"unsupported URL scheme {parts.scheme!r}")
    if allow_private:
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
    except OSError as e:
        raise Refused(f"{host} does not resolve: {e}") from None
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise Refused(f"{host} resolves to {address}, which is not a public address")
