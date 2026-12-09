"""Reject unexpected download hosts and non-public DNS addresses."""

import ipaddress
import socket
from urllib.parse import urlsplit

from aiohttp.resolver import ThreadedResolver

from misumi_mcp.api.errors import UpstreamError

DOWNLOAD_HOSTS = frozenset(
    {
        "rd-jp-caddata.misumi-ec.com",
        "misumi-configurator-jp.partcommunity.com",
        "webassistants.partcommunity.com",
    }
)


def validate_download_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.hostname not in DOWNLOAD_HOSTS
            or parts.port not in (None, 443)
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
            or any(ord(c) < 33 or c == "\\" for c in url)
        ):
            raise ValueError("untrusted download URL")
    except ValueError:
        # Do not echo a potentially credential-bearing URL.
        raise UpstreamError("download", None, "download destination is not approved") from None


class PublicResolver(ThreadedResolver):
    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        addresses = await super().resolve(host, port, family)
        if not addresses or any(not _public_address(a["host"]) for a in addresses):
            raise OSError("DNS returned a non-public destination")
        # The connector uses these checked addresses; no separate DNS check/use lookup.
        return addresses


def _public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return ip.is_global and not ip.is_multicast and not ip.is_reserved
