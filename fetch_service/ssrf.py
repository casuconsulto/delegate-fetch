"""ssrf guard, carried over from casu-dl (mu /dl) and tightened.

http/https only, no url credentials, host must resolve only to
public addresses — for every host, platforms included (casu-dl
skipped the dns check for known platforms; here the check is
uniform). redirects are re-validated per hop by httpfetch.

known residual: dns is checked, then the http client resolves
again, so a rebinding host could in theory answer differently the
second time. pinning the checked address would need a custom tls
stack; the guard as-is matches casu-dl's boundary and is named
honestly in the readme.
"""

from __future__ import annotations

import ipaddress
import socket
import urllib.parse

from .errors import permanent, transient, wall


def _resolve(host):
    infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    return [info[4][0] for info in infos]


# injectable for tests
resolver = _resolve

# operator-allowed resolved ranges, e.g. a fake-ip egress proxy
# dns that answers public names from 198.18.0.0/15 (this vm does).
# empty by default; set from config ssrf_allow_cidrs.
allow_cidrs = []


def check_url(url: str, resolve: bool = True) -> urllib.parse.ParseResult:
    """validate one url hop. raises permanent FetchError on refusal."""
    url = (url or "").strip().strip("<>")
    if not url or any(c.isspace() for c in url):
        raise permanent("give me one url, no spaces")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise permanent("http/https urls only")
    if parsed.username or parsed.password:
        raise permanent("urls with credentials in them are refused")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise permanent("that url has no host")
    if host == "localhost" or host.endswith((".local", ".internal")):
        raise permanent("local/internal hosts are refused")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if not ip.is_global:
            raise permanent("private/loopback addresses are refused")
        return parsed
    if not resolve:
        return parsed
    try:
        addresses = resolver(host)
    except OSError:
        raise transient(f"can't resolve {host}")
    if not addresses:
        raise transient(f"can't resolve {host}")
    for addr in addresses:
        ip = ipaddress.ip_address(addr)
        if ip.is_global:
            continue
        if any(ip in ipaddress.ip_network(cidr, strict=False)
               for cidr in allow_cidrs):
            continue
        # wall, not permanent: this instance's dns may be a
        # fake-ip proxy (public names answered from a private
        # range), and another instance may resolve honestly.
        # a rebinding host walls everywhere and fails as wall.
        raise wall(
            f"{host} resolves to a non-public address here — refused")
    return parsed


def host_of(url: str) -> str:
    return (urllib.parse.urlparse(url).hostname or "").lower()
