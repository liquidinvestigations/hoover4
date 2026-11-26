"""URL admission control for the browser tool.

The server can reach internal services. A page can supply a URL that targets those services.
Manticore requires authentication. URL admission still refuses internal destinations.

The rules, in order:

* scheme must be http or https, no `file://`, `chrome://`, `data:`, `ftp://`
* the host must resolve, and **every** address it resolves to must be public
* no loopback, link-local, private, multicast, reserved or unspecified address
* an explicit deny-list of the service names on this network, so a name that somehow
  resolves publicly still cannot be used to reach them

Resolution happens here and the check is applied to every returned address, which closes
the common bypass of a public name with a private A record (`localtest.me`,
`*.nip.io`). It does not close a DNS-rebinding race between this check and Chromium's
own resolution; the deny-list and the network's own lack of routing to anything
interesting are what stand behind it.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
from urllib.parse import urlparse

log = logging.getLogger(__name__)

ALLOWED_SCHEMES = frozenset({"http", "https"})

#: Hostnames on the `hoover4` network that must never be fetched, whatever they resolve
#: to. Belt to the address check's braces, and the thing that makes the intent readable.
#:
#: Also the source :mod:`.netfilter` builds the sidecar's blocked-origin list from, one
#: list, so the two lines of defence cannot drift apart.
DENIED_HOSTS = frozenset(
    {
        "clickhouse", "manticore", "manticore-vectors", "temporal", "temporal-ui", "redis", "zookeeper",
        "minio-s3", "minio", "garage", "garage-init", "hoover4-vllm",
        "hoover4-ai-server", "hoover4-worker",
        "hoover4-website", "temporal-cassandra", "temporal-elasticsearch",
        "hoover4-mcp-collections", "hoover4-mcp-ddg", "hoover4-mcp-whois",
        "hoover4-mcp-wikipedia", "hoover4-mcp-metasearch", "hoover4-mcp-browser",
        "localhost", "metadata.google.internal",
    }
)


class UrlNotAllowed(ValueError):
    """The URL is refused before any network request is made."""


def _address_is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def check_url(url: str) -> str:
    """Return the URL if it may be fetched, else raise :class:`UrlNotAllowed`.

    Resolves the host and requires *every* address to be public, so a public name with a
    private A record is refused rather than followed.
    """
    try:
        parsed = urlparse((url or "").strip())
    except ValueError as exc:
        raise UrlNotAllowed(f"unparseable URL: {exc}") from exc

    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise UrlNotAllowed(
            f"scheme {parsed.scheme!r} is not allowed; only http and https are fetchable"
        )

    host = (parsed.hostname or "").lower()
    if not host:
        raise UrlNotAllowed("URL has no host")

    if host in DENIED_HOSTS or host.endswith(".internal"):
        raise UrlNotAllowed(f"{host!r} is an internal service and must not be fetched")

    # A literal address skips resolution but not the check.
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        if os.getenv("BROWSER_SKIP_DNS_CHECK") == "1":
            # Exempt for offline unit tests only. Never set in compose.
            return url
        try:
            infos = socket.getaddrinfo(host, None)
        except socket.gaierror as exc:
            raise UrlNotAllowed(f"{host!r} does not resolve: {exc}") from exc
        addresses = sorted({info[4][0] for info in infos})

    if not addresses:
        raise UrlNotAllowed(f"{host!r} resolved to no addresses")

    for address in addresses:
        if not _address_is_public(address):
            raise UrlNotAllowed(
                f"{host!r} resolves to the non-public address {address}; refusing to "
                "fetch anything on a private or loopback network"
            )

    return url


#: Tool arguments that carry a URL. Every one of them is checked before the call reaches
#: the sidecar: `browse_page` was the only navigating tool when this module was written,
#: and the Playwright surface added two dozen more. A new navigating tool with an argument
#: name that is not in this set would slip past the boundary, so keep it wide: an argument
#: that merely *looks* like a URL and is checked costs nothing.
URL_ARGUMENT_NAMES = frozenset({"url", "urls", "href", "src", "link", "target_url"})


def check_tool_arguments(tool_name: str, arguments: dict) -> None:
    """Raise :class:`UrlNotAllowed` if any argument carries a URL that must not be fetched.

    This is the boundary for the whole Playwright surface. It runs in the **router**,
    before the call reaches the sidecar, because the sidecar's own `--blocked-origins` is
    documented as not being a security boundary. It is the second line, and this is the
    first.

    `about:blank` and `about:srcdoc` pass. A value with another scheme is refused. A
    `browser_navigate` target without a scheme is refused too, because Playwright opens it
    as `https://` plus the value: a Hoover path such as `/ai_chat/boards/x` becomes a
    request to a host named `ai_chat`. In other tools a value without a scheme passes, for
    example the text of `browser_type`.
    """
    for name, value in (arguments or {}).items():
        if name.lower() not in URL_ARGUMENT_NAMES:
            continue
        for candidate in value if isinstance(value, (list, tuple)) else [value]:
            if not isinstance(candidate, str):
                continue
            stripped = candidate.strip()
            if not stripped:
                continue
            lowered = stripped.lower()
            if lowered in ("about:blank", "about:srcdoc"):
                continue
            if not lowered.startswith(("http://", "https://")):
                # Anything else with a scheme is refused outright: file:, chrome:, data:
                # and friends are exactly what this module exists to keep out.
                if "://" in stripped or lowered.startswith(("file:", "data:", "javascript:", "chrome:")):
                    raise UrlNotAllowed(
                        f"{tool_name}: {stripped[:120]!r} is not an http or https URL"
                    )
                if tool_name == "browser_navigate":
                    raise UrlNotAllowed(
                        f"{tool_name}: {stripped[:120]!r} is not an http or https URL. "
                        "Open a Hoover link with parse_link and the read tools."
                    )
                continue
            check_url(stripped)
