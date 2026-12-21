import pytest
from nebo.core.uri import resolve_uri, Mode


@pytest.mark.parametrize(
    "uri,expected_mode,expected_dest",
    [
        (None, Mode.FILE, ".nebo/"),
        ("", Mode.FILE, ".nebo/"),
        (".nebo/", Mode.FILE, ".nebo/"),
        ("runs/today/", Mode.FILE, "runs/today/"),
        ("/var/log/nebo/", Mode.FILE, "/var/log/nebo/"),
        ("./runs", Mode.FILE, "./runs"),
        ("http://localhost:7861", Mode.NETWORK, "http://localhost:7861"),
        ("https://me.hf.space", Mode.NETWORK, "https://me.hf.space"),
        ("localhost:7861", Mode.NETWORK, "http://localhost:7861"),
        ("my-host:9000/api", Mode.NETWORK, "http://my-host:9000/api"),
        ("1.2.3.4:80", Mode.NETWORK, "http://1.2.3.4:80"),
    ],
)
def test_resolve_uri_happy_paths(uri, expected_mode, expected_dest):
    mode, dest = resolve_uri(uri)
    assert mode is expected_mode
    assert dest == expected_dest


def test_resolve_uri_rejects_ws():
    with pytest.raises(ValueError, match="ws not supported"):
        resolve_uri("ws://localhost:7861")
    with pytest.raises(ValueError, match="ws not supported"):
        resolve_uri("wss://example.com")


def test_resolve_uri_ipv6_must_use_full_url():
    mode, dest = resolve_uri("http://[::1]:7861/")
    assert mode is Mode.NETWORK
    assert dest == "http://[::1]:7861/"


def test_a_daemons_socket_address_is_rejected_not_made_a_directory():
    """`nebo status --json` shows a socket daemon's address as unix://….
    The SDK doesn't log over that socket, and "anything else is a path"
    would quietly create a directory named `unix:` instead."""
    with pytest.raises(ValueError) as exc:
        resolve_uri("unix://%2Fhome%2Fme%2F.nebo%2Fdaemons%2Fabc.sock")
    message = str(exc.value)
    assert "Unix socket" in message
    assert "nebo serve --port" in message and "file" in message
