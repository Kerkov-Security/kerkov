"""URL and credential rules for the custom OpenAI-compatible endpoint."""

import pytest

from kerkov.core.credentials import sanitized_subprocess_environment
from kerkov.core.custom_endpoint import (
    custom_credential_spec,
    endpoint_host,
    endpoint_origin,
    normalize_custom_base_url,
)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("https://api.example.com/v1/", "https://api.example.com/v1"),
        ("  HTTPS://api.example.com/v1 ", "https://api.example.com/v1"),
        ("http://localhost:8000/v1", "http://localhost:8000/v1"),
        ("http://127.0.0.1:1234", "http://127.0.0.1:1234"),
        ("http://[::1]:8000/v1", "http://[::1]:8000/v1"),
    ],
)
def test_usable_urls_are_normalized(value: str, expected: str) -> None:
    assert normalize_custom_base_url(value) == expected


@pytest.mark.parametrize(
    "value, message",
    [
        ("http://api.example.com/v1", "must use https://"),
        ("http://192.168.1.20:8000/v1", "must use https://"),
        ("http://localhost.example.com/v1", "must use https://"),
        ("http://127.0.0.1.example.com/v1", "must use https://"),
        ("https://user:secret@api.example.com/v1", "must not contain credentials"),
        ("https://api.example.com/v1?key=secret", "query or fragment"),
        ("https://api.example.com/v1#x", "query or fragment"),
        ("api.example.com/v1", "must start with"),
        ("file:///etc/passwd", "must start with"),
        ("https://api.example.com:port/v1", "valid endpoint URL"),
        ("https://api.exa mple.com/v1", "valid endpoint URL"),
        ("", "must start with"),
    ],
)
def test_unsafe_or_malformed_urls_are_refused(value: str, message: str) -> None:
    with pytest.raises(ValueError, match=message) as caught:
        normalize_custom_base_url(value)

    assert "secret" not in str(caught.value)


def test_origin_makes_the_port_explicit_and_drops_the_path() -> None:
    assert endpoint_origin("https://API.example.com/v1") == (
        "https://api.example.com:443"
    )
    assert endpoint_origin("http://localhost:8000/v1") == "http://localhost:8000"


def test_each_origin_has_its_own_stored_key() -> None:
    first = custom_credential_spec("https://api.example.com/v1")

    assert custom_credential_spec("https://api.example.com:443/v2").key == first.key
    for other in (
        "https://other.example.com/v1",
        "https://api.example.com:8443/v1",
        "http://localhost:443/v1",
    ):
        assert custom_credential_spec(other).key != first.key


def test_host_is_shown_without_secrets_or_path() -> None:
    assert endpoint_host("http://localhost:8000/v1") == "localhost:8000"
    assert endpoint_host("https://user:secret@api.example.com/v1") == "api.example.com"
    assert endpoint_host("not a url") is None


def test_custom_key_is_kept_from_child_processes() -> None:
    assert sanitized_subprocess_environment({"CUSTOM_API_KEY": "k", "A": "1"}) == {
        "A": "1"
    }
