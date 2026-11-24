"""HTTP transport probes use only a loopback synthetic publisher."""
from __future__ import annotations

import ssl
import time
from urllib.error import URLError
from urllib.request import Request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from miaoqia.acquisition.api.handlers import FetchRequest
from miaoqia.acquisition.infrastructure.archive_spool import ArchiveSpool
from miaoqia.acquisition.infrastructure.transport import TransportError, UrllibTransport, redirect_request, site_identity
from miaoqia.acquisition.infrastructure.transport import _RequestTimeout


@pytest.mark.parametrize("reason", ["BAD_ECPOINT", "CERTIFICATE_VERIFY_FAILED", "UNSAFE_LEGACY_RENEGOTIATION_DISABLED"])
def test_tls_curve_retry_only_handles_bad_ecpoint_with_default_certificate_checks(monkeypatch, reason):
    original = ssl.create_default_context()
    handler = _RequestTimeout(time.monotonic() + 3, original)
    contexts = []
    failure = ssl.SSLError(1, reason)
    failure.reason = reason

    def open_probe(connection, request, *, context):
        contexts.append(context)
        if len(contexts) == 1:
            raise URLError(failure)
        assert context is not original and context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        assert 0 < request.timeout <= 3
        return context

    monkeypatch.setattr(handler, "do_open", open_probe)
    request = Request("https://example.invalid")
    if reason == "BAD_ECPOINT":
        assert handler.https_open(request) is contexts[-1]
        assert len(contexts) == 2
    else:
        with pytest.raises(URLError):
            handler.https_open(request)
        assert len(contexts) == 1


@pytest.fixture
def publisher(running_server):
    received = []

    class Publisher(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            received.append(self.path)
            if self.path in ("/local", "/other"):
                self.send_response(302)
                target = "/body" if self.path == "/local" else f"http://localhost:{self.server.server_port}/body"
                self.send_header("Location", target)
                self.end_headers()
                return
            if self.path == "/throttle":
                self.send_response(429)
                self.send_header("Retry-After", "120")
                self.end_headers()
                return
            if self.path == "/slow-headers":
                try:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                    for _ in range(8):
                        time.sleep(0.05)
                        self.wfile.write(b"X-Slow: 1\r\n")
                    self.wfile.write(b"\r\n")
                except OSError:
                    pass
                return
            self.send_response(200)
            self.send_header("Content-Length", "8")
            self.end_headers()
            if self.path == "/body":
                self.wfile.write(b"original")
            elif self.path == "/truncated":
                self.wfile.write(b"short")
            else:
                try:
                    for _ in range(8):
                        self.wfile.write(b"Z")
                        time.sleep(0.05)
                except OSError:
                    pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Publisher)
    running_server(server)
    return f"http://127.0.0.1:{server.server_port}", received


def test_redirect_hops_are_explicit_and_restricted_to_origin(publisher):
    url, received = publisher
    transport = UrllibTransport()
    request = FetchRequest("GET", f"{url}/local")
    response = transport.send(request, 2)
    assert (response.status, response.redirect_to, received) == (302, "/body", ["/local"])
    assert transport.send(redirect_request(request, response), 2).body == b"original"
    request = FetchRequest("GET", f"{url}/other", headers=(("Authorization", "synthetic"),))
    response = transport.send(request, 2)
    with pytest.raises(TransportError, match="outside request origin"):
        redirect_request(request, response)
    assert received == ["/local", "/body", "/other"]


def test_site_identity_canonicalizes_hostname_without_scheme_or_port():
    assert site_identity("http://ExAmPlE.test.:8080/list") == site_identity("https://example.test/body") == "example.test"
    with pytest.raises(TransportError, match="invalid HTTP target"):
        site_identity("https://user@example.test/")


@pytest.mark.parametrize("path", ["/slow", "/slow-headers"])
def test_absolute_transport_timeout_for_trickling_response(publisher, path):
    url, _ = publisher
    start = time.monotonic()
    with pytest.raises(TransportError):
        UrllibTransport().send(FetchRequest("GET", url + path), 0.13)
    assert time.monotonic() - start < 0.35


def test_bounded_body_and_truncated_response(publisher):
    url, _ = publisher
    with pytest.raises(TransportError, match="size cap") as caught:
        UrllibTransport(max_body=7).send(FetchRequest("GET", f"{url}/body"), 2)
    assert not caught.value.retryable
    with pytest.raises(TransportError, match="truncated response"):
        UrllibTransport().send(FetchRequest("GET", f"{url}/truncated"), 2)
    response = UrllibTransport().send(FetchRequest("GET", f"{url}/throttle"), 2)
    assert (response.status, response.retry_after) == (429, "120")


def test_http_streams_to_spool_as_bytes_arrive_and_discards_a_timed_out_download(publisher, tmp_path):
    url, _ = publisher
    transport = UrllibTransport()
    spool = ArchiveSpool(tmp_path / "private")
    with spool.receive() as incoming:
        with pytest.raises(TransportError):
            transport.send_capture(FetchRequest("GET", f"{url}/slow"), 0.18, incoming.write)
        assert 0 < incoming.size < 8
        assert incoming.body() == b"Z" * incoming.size
    assert not list(spool.root.glob(".download-*"))

    with spool.receive() as incoming:
        response = transport.send_capture(FetchRequest("GET", f"{url}/body"), 2, incoming.write)
        assert response.body == b""
        assert incoming.body() == b"original"


@pytest.mark.parametrize("reason", ["UNSAFE_LEGACY_RENEGOTIATION_DISABLED", "CERTIFICATE_VERIFY_FAILED"])
def test_tls_legacy_renegotiation_opt_in_preserves_certificate_checks(monkeypatch, reason):
    original = ssl.create_default_context()
    handler = _RequestTimeout(time.monotonic() + 3, original, allow_legacy_renegotiation=True)
    contexts = []
    failure = ssl.SSLError(1, reason)
    failure.reason = reason

    def open_probe(connection, request, *, context):
        contexts.append(context)
        if len(contexts) == 1:
            raise URLError(failure)
        assert context is not original and context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        assert context.options & getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
        return context

    monkeypatch.setattr(handler, "do_open", open_probe)
    request = Request("https://example.invalid")
    if reason == "UNSAFE_LEGACY_RENEGOTIATION_DISABLED":
        assert handler.https_open(request) is contexts[-1]
        assert len(contexts) == 2
    else:
        with pytest.raises(URLError):
            handler.https_open(request)
        assert len(contexts) == 1


def test_transport_error_preserves_urlerror_reason_and_bounds_length():
    from miaoqia.acquisition.infrastructure.transport import _format_transport_error

    err = URLError(ssl.SSLError(1, "UNSAFE_LEGACY_RENEGOTIATION_DISABLED\n" + "x" * 400))
    formatted = _format_transport_error(err)
    assert formatted.startswith("URLError: SSLError:")
    assert "\n" not in formatted
    assert len(formatted) <= 256


def test_prefer_ipv4_connects_to_loopback_publisher(publisher):
    url, _ = publisher
    response = UrllibTransport(prefer_ipv4=True).send(FetchRequest("GET", f"{url}/body"), 2)
    assert response.status == 200 and response.body == b"original"


def test_ipv4_first_connection_prefers_v4_falls_back_to_v6_shares_deadline_and_closes_sockets(monkeypatch):
    import socket
    from miaoqia.acquisition.infrastructure.transport import _create_ipv4_first_connection

    attempts = []
    closed = []

    class FakeSocket:
        def __init__(self, family, socktype, proto):
            self.family = family
            self.timeouts = []

        def settimeout(self, t):
            self.timeouts.append(t)

        def connect(self, addr):
            attempts.append((self.family, addr, self.timeouts[-1] if self.timeouts else None))
            if addr[0] == "dead":
                time.sleep(0.03)
                raise TimeoutError("dead")
            if addr[0] == "abort":
                raise KeyboardInterrupt("stop")

        def close(self):
            closed.append(self.family)

    monkeypatch.setattr(socket, "socket", FakeSocket)

    # 1. Prefers IPv4 over IPv6 and shares a single connect deadline across dead IPv4 A records
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *_a: [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("dead", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("dead", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("dead", port)),
        ],
    )
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        _create_ipv4_first_connection(("multi.invalid", 443), 0.05)
    assert time.monotonic() - start < 0.10
    assert all(fam == socket.AF_INET for fam, _, _ in attempts)
    assert len(closed) == len(attempts)

    # 2. Falls back to IPv6 when no IPv4 record exists
    attempts.clear()
    closed.clear()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *_a: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0))],
    )
    sock = _create_ipv4_first_connection(("v6only.invalid", 443), 1.0)
    assert sock.family == socket.AF_INET6 and not closed

    # 3. Closes socket even on BaseException
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *_a: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("abort", port))],
    )
    with pytest.raises(KeyboardInterrupt):
        _create_ipv4_first_connection(("abort.invalid", 443), 1.0)
    assert closed == [socket.AF_INET]

    # 4. Empty getaddrinfo raises OSError
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a: [])
    with pytest.raises(OSError, match="empty"):
        _create_ipv4_first_connection(("empty.invalid", 443), 1.0)


def test_access_contract_slots_and_dispatch_validate_bounds():
    from miaoqia.acquisition.api.handlers import AccessContract
    from miaoqia.acquisition.application import dispatch
    from miaoqia.acquisition.infrastructure.download_slots import DownloadSlots

    for bad in (1, "true", None):
        with pytest.raises(ValueError, match="tls_legacy_renegotiation"):
            AccessContract(min_interval_seconds=2, throttle_backoff_seconds=60, tls_legacy_renegotiation=bad)
    for kw in ({"online_slots": 0}, {"online_slots": 33}, {"online_slots": True},
               {"backfill_slots": 0}, {"backfill_slots": 9}, {"backfill_slots": True}):
        with pytest.raises(ValueError):
            DownloadSlots(None, **kw)
    for kw in ({"online_workers": 0}, {"online_workers": True}, {"online_workers": 1.5},
               {"backfill_workers": 0}, {"backfill_workers": True}):
        with pytest.raises(ValueError):
            dispatch.workers(None, {}, **kw)
