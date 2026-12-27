"""Small bounded public HTTPS reader for external evidence."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import http.client
import io
import ipaddress
import socket
import ssl
from threading import BoundedSemaphore
from time import monotonic
from typing import Callable
from urllib.parse import urljoin

import httpx

_DNS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="public-web-dns")
_DNS_SLOTS = BoundedSemaphore(4)


class EvidenceUnavailable(Exception):
    """The configured read could not verify a bounded public page."""


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise EvidenceUnavailable("Evidence deadline elapsed")
    return min(seconds, 4.0)


def _public_address(host: str, deadline: float) -> tuple[int, tuple]:
    if not _DNS_SLOTS.acquire(blocking=False):
        raise EvidenceUnavailable("Public resolver busy")
    try:
        job = _DNS.submit(socket.getaddrinfo, host, 443, 0, socket.SOCK_STREAM)
    except BaseException:
        _DNS_SLOTS.release()
        raise
    job.add_done_callback(lambda _: _DNS_SLOTS.release())
    try:
        addresses = job.result(timeout=_remaining(deadline))
    except (OSError, TimeoutError, EvidenceUnavailable):
        job.cancel()
        raise EvidenceUnavailable("Public host resolution unavailable") from None
    if not 1 <= len(addresses) <= 16:
        raise EvidenceUnavailable("No bounded public address set")
    for family, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if (family not in (socket.AF_INET, socket.AF_INET6) or not ip.is_global or ip.is_multicast
                or getattr(ip, "ipv4_mapped", None) or getattr(ip, "sixtofour", None)
                or getattr(ip, "teredo", None)):
            raise EvidenceUnavailable("Address is not public")
    return addresses[0][0], addresses[0][4]


class _DeadlineReader(io.RawIOBase):
    def __init__(self, sock: ssl.SSLSocket, deadline: float):
        super().__init__()
        self.sock, self.deadline = sock, deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(_remaining(self.deadline))
        return self.sock.recv_into(buffer)


class _DeadlineSocket:
    def __init__(self, sock: ssl.SSLSocket, deadline: float):
        self.sock, self.deadline = sock, deadline

    def makefile(self, mode):
        if mode != "rb":
            raise ValueError("Public evidence socket is read-only")
        return io.BufferedReader(_DeadlineReader(self.sock, self.deadline))

    def sendall(self, payload):
        self.sock.settimeout(_remaining(self.deadline))
        self.sock.sendall(payload)

    def close(self):
        # HTTPConnection may close a Connection: close descriptor before the
        # response body has been consumed. The request owner closes it below.
        pass


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host: str, family: int, address: tuple, *, deadline: float):
        super().__init__(host, timeout=_remaining(deadline), context=ssl.create_default_context())
        self.family, self.address, self.deadline = family, address, deadline
        self.tls = None

    def connect(self):
        raw = socket.socket(self.family, socket.SOCK_STREAM)
        try:
            raw.settimeout(_remaining(self.deadline))
            raw.connect(self.address)
            raw.settimeout(_remaining(self.deadline))
            self.tls = self._context.wrap_socket(raw, server_hostname=self.host)
            self.sock = _DeadlineSocket(self.tls, self.deadline)
        except BaseException:
            raw.close()
            raise


@dataclass(frozen=True)
class PublicPage:
    url: str
    encoding: str
    body: bytes


def _request(url: httpx.URL, *, deadline: float, max_bytes: int):
    host = url.raw_host.decode("ascii")
    family, address = _public_address(host, deadline)
    connection = _PinnedHTTPS(host, family, address, deadline=deadline)
    try:
        connection.request("GET", url.raw_path.decode("ascii"), headers={
            "User-Agent": "Postbridge-Research/1",
            "Accept": "text/html, application/xhtml+xml, text/plain",
            "Accept-Encoding": "identity", "Connection": "close",
        })
        response = connection.getresponse()
        try:
            if response.status in (301, 302, 303, 307, 308):
                return response.getheader("Location"), None
            if (response.status != 200 or response.getheader("Content-Encoding", "identity").lower() != "identity"
                    or response.headers.get_content_type() not in ("text/html", "application/xhtml+xml", "text/plain")):
                raise EvidenceUnavailable("Unsupported evidence response")
            data = bytearray()
            while True:
                _remaining(deadline)
                chunk = response.read1(min(65536, max_bytes + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise EvidenceUnavailable("Evidence page exceeds read limit")
            return None, PublicPage(str(url), response.headers.get_content_charset() or "utf-8", bytes(data))
        finally:
            response.close()
    except (OSError, http.client.HTTPException, UnicodeError):
        raise EvidenceUnavailable("Evidence request unavailable") from None
    finally:
        if connection.tls is not None:
            connection.tls.close()
        connection.close()


def read_page(
    value: str, *, deadline: float, allowed: Callable[[str], bool], max_bytes: int = 384 * 1024,
) -> PublicPage:
    for _ in range(4):
        _remaining(deadline)
        if (not isinstance(value, str) or not 1 <= len(value) <= 2048
                or any(c.isspace() or ord(c) < 33 or ord(c) == 127 for c in value) or "\\" in value):
            raise EvidenceUnavailable("Invalid evidence URL")
        try:
            url = httpx.URL(value)
        except (httpx.InvalidURL, ValueError):
            raise EvidenceUnavailable("Invalid evidence URL") from None
        if (url.scheme != "https" or not url.host or url.userinfo or url.port not in (443, None)
                or url.fragment or not allowed(str(url))):
            raise EvidenceUnavailable("Evidence URL outside scope")
        redirect, page = _request(url, deadline=deadline, max_bytes=max_bytes)
        if page is not None:
            return page
        if not redirect:
            break
        value = urljoin(str(url), redirect)
    raise EvidenceUnavailable("No approved final evidence page")
