"""Unit tests for rate-limit client identification in the API middleware."""

from __future__ import annotations

import pytest
from starlette.requests import Request

from planweaver.api.middleware import get_identifier


def _request(client, forwarded_for: str | None = None) -> Request:
    headers = []
    if forwarded_for is not None:
        headers.append((b"x-forwarded-for", forwarded_for.encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": headers,
            "client": client,
            "server": ("testserver", 80),
            "scheme": "http",
            "query_string": b"",
            "root_path": "",
            "http_version": "1.1",
        }
    )


@pytest.mark.parametrize(
    ("client", "forwarded_for", "expected_key"),
    [
        pytest.param(("127.0.0.1", 1234), None, "localhost", id="loopback-ipv4"),
        pytest.param(("localhost", 1), None, "localhost", id="loopback-hostname"),
        pytest.param(("::1", 1), None, "localhost", id="loopback-ipv6"),
        pytest.param(("10.1.2.3", 1234), None, "localhost", id="private-10"),
        pytest.param(("192.168.1.5", 1234), None, "localhost", id="private-192-168"),
        pytest.param(("172.16.0.9", 1234), None, "localhost", id="private-172-16"),
        pytest.param(("8.8.8.8", 1234), None, "8.8.8.8", id="public-ip"),
        pytest.param(
            ("10.0.0.1", 5555),
            "203.0.113.9, 10.0.0.1",
            "203.0.113.9",
            id="forwarded-first-hop-wins",
        ),
        pytest.param(("10.0.0.1", 5555), "127.0.0.1", "localhost", id="forwarded-loopback"),
        pytest.param(None, None, "localhost", id="missing-client"),
    ],
)
def test_get_identifier_returns_expected_rate_limit_key(client, forwarded_for, expected_key):
    request = _request(client, forwarded_for)

    assert get_identifier(request) == expected_key
