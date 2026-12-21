"""HTTP over Unix sockets (nebo/core/unixhttp.py)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from nebo.core import unixhttp
from nebo.core.unixhttp import UnixHTTPConnection, parse_unix_url, unix_url
from tests.unixserver import unix_http_server


def test_url_roundtrip_preserves_case():
    url = unix_url("/tmp/MixedCase Dir/a.sock")
    assert url == "unix://%2Ftmp%2FMixedCase%20Dir%2Fa.sock"
    assert parse_unix_url(url) == ("/tmp/MixedCase Dir/a.sock", "")


def test_parse_keeps_a_path_prefix():
    url = unix_url("/tmp/a.sock") + "/p/x/"
    assert parse_unix_url(url) == ("/tmp/a.sock", "/p/x")


def test_parse_rejects_other_schemes():
    with pytest.raises(ValueError):
        parse_unix_url("http://localhost:7861")


def test_is_unix_url():
    assert unixhttp.is_unix_url("unix://%2Ftmp%2Fa.sock")
    assert not unixhttp.is_unix_url("http://localhost:7861")


def test_get_over_socket():
    with unix_http_server() as (sock, seen):
        with unixhttp.urlopen(unix_url(sock) + "/runs?limit=3", timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read()) == {"ok": True}
    assert seen.requests[0]["method"] == "GET"
    assert seen.requests[0]["path"] == "/runs?limit=3"
    # The socket path must not leak into the Host header.
    assert seen.requests[0]["headers"]["host"] == "localhost"


def test_post_body_and_headers_arrive():
    with unix_http_server() as (sock, seen):
        req = urllib.request.Request(
            unix_url(sock) + "/events", data=b'{"a": 1}', method="POST",
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Nebo-Token", "s3cret")
        with unixhttp.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
    got = seen.requests[0]
    assert got["method"] == "POST"
    assert got["body"] == b'{"a": 1}'
    assert got["headers"]["content-type"] == "application/json"
    assert got["headers"]["x-nebo-token"] == "s3cret"


def test_http_error_status_raises_httperror():
    def respond(seen):
        return 409, {"Content-Type": "application/json"}, b'{"error": "nope"}'

    with unix_http_server(respond) as (sock, _):
        with pytest.raises(urllib.error.HTTPError) as exc:
            unixhttp.urlopen(unix_url(sock) + "/events", timeout=5)
        assert exc.value.code == 409
        assert json.loads(exc.value.read()) == {"error": "nope"}


def test_missing_socket_raises_urlerror(tmp_path):
    with pytest.raises(urllib.error.URLError):
        unixhttp.urlopen(unix_url(tmp_path / "gone.sock") + "/health", timeout=2)


def test_non_unix_scheme_delegates(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append((req, timeout))
        return "sentinel"

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert unixhttp.urlopen("http://example.test/health", timeout=3) == "sentinel"
    assert calls == [("http://example.test/health", 3)]


def test_connection_class_speaks_http_directly():
    """Usable without urllib, by a caller that manages keep-alive itself."""
    with unix_http_server() as (sock, seen):
        conn = UnixHTTPConnection(sock, timeout=5)
        for i in range(2):
            conn.request("POST", f"/events?i={i}", body=b"xy")
            resp = conn.getresponse()
            assert resp.status == 200
            resp.read()
        conn.close()
    assert [r["path"] for r in seen.requests] == ["/events?i=0", "/events?i=1"]
