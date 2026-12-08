"""Unit tests for FetchRequest URL canonicalization in acquisition handlers."""
from __future__ import annotations

from miaoqia.acquisition.api.handlers import FetchRequest, canonicalize_url


def test_canonicalize_url_normalizes_host_ports_fragments_and_tracking_params():
    assert canonicalize_url("HTTPS://Example.COM:443/path/notice.html?t=123&b=2&a=1#top") == (
        "https://example.com/path/notice.html?a=1&b=2"
    )
    assert canonicalize_url("HTTP://Example.COM:80/list?utm_source=x&page=3&_=99") == (
        "http://example.com/list?page=3"
    )
    assert canonicalize_url("https://example.com:8443/list?id=42") == "https://example.com:8443/list?id=42"
    assert canonicalize_url("http://[::1]:8080/notice?b=2&a=1") == "http://[::1]:8080/notice?a=1&b=2"
    assert canonicalize_url("https://[::1]:443/notice") == "https://[::1]/notice"


def test_fetch_request_fingerprint_is_invariant_to_volatile_query_params_and_order():
    r1 = FetchRequest("GET", "https://example.com/notice?b=2&a=1&t=1001#sec")
    r2 = FetchRequest("GET", "https://EXAMPLE.COM:443/notice?a=1&b=2&spm=foo")
    r3 = FetchRequest("GET", "https://example.com/notice?a=1&b=3")
    assert r1.fingerprint() == r2.fingerprint()
    assert r1.fingerprint() != r3.fingerprint()
