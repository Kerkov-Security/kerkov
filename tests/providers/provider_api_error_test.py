"""Provider failure messages: redaction and operator hints."""

import httpx
import pytest

from kerkov.providers.base_provider import (
    ContextOverflowError,
    ProviderAPIError,
    credential_values,
    describe_provider_failure,
    request_credentials,
)


def test_secrets_echoed_in_the_message_are_redacted() -> None:
    error = ProviderAPIError(
        "Incorrect API key provided: sk-live-0123456789", secrets=["sk-live-0123456789"]
    )

    assert str(error) == "Incorrect API key provided: <redacted>"


def test_short_placeholder_secrets_leave_the_message_alone() -> None:
    error = ProviderAPIError("ollama model not found", secrets=["ollama"])

    assert str(error) == "ollama model not found"


def test_url_userinfo_is_removed_but_the_rest_of_the_url_is_kept() -> None:
    error = ProviderAPIError(
        "API error 402 at https://user:password@host.example/v1/chat; "
        "add credit at https://billing.example/orgs/1?credits=add"
    )

    assert str(error) == (
        "API error 402 at https://host.example/v1/chat; "
        "add credit at https://billing.example/orgs/1?credits=add"
    )


@pytest.mark.parametrize(
    "status, hint",
    [
        (401, "API key"),
        (403, "API key"),
        (429, "rate limiting"),
        (500, "server error"),
        (503, "server error"),
    ],
)
def test_statuses_with_an_operator_action_carry_a_hint(status: int, hint: str) -> None:
    error = ProviderAPIError("failed", status_code=status)

    assert error.hint is not None and hint in error.hint
    assert describe_provider_failure(error) == f"failed {error.hint}"


@pytest.mark.parametrize("status", [None, 400, 402, 404])
def test_statuses_whose_message_says_enough_have_no_hint(status) -> None:
    error = ProviderAPIError("failed", status_code=status)

    assert error.hint is None
    assert describe_provider_failure(error) == "failed"


@pytest.mark.parametrize(
    "status, summary",
    [
        (401, "The provider returned HTTP 401 Unauthorized."),
        (599, "The provider returned HTTP 599."),
        (None, "The provider reported an error during the response."),
    ],
)
def test_summary_leaves_out_the_providers_text(status, summary) -> None:
    error = ProviderAPIError("echoed sentinel-request-text", status_code=status)

    assert error.summary == summary
    assert "sentinel" not in describe_provider_failure(error, quote_provider=False)


def test_a_message_kerkov_worded_is_its_own_summary() -> None:
    error = ProviderAPIError(
        "DeepSeek API error 402: Insufficient balance.",
        status_code=402,
        quotes_provider=False,
    )

    assert describe_provider_failure(error, quote_provider=False) == (
        "DeepSeek API error 402: Insufficient balance."
    )


def test_other_failures_are_described_by_their_message() -> None:
    error = ContextOverflowError("too long")

    assert describe_provider_failure(error) == "too long"
    assert describe_provider_failure(error, quote_provider=False) == "too long"


def test_request_credentials_reads_bearer_and_key_headers() -> None:
    request = httpx.Request(
        "POST",
        "https://api.example/v1",
        headers={"Authorization": "Bearer sk-bearer-token", "x-api-key": "sk-header"},
    )
    response = httpx.Response(401, request=request)

    assert request_credentials(response) == ("sk-bearer-token", "sk-header")


def test_request_credentials_without_a_request_is_empty() -> None:
    assert request_credentials(httpx.Response(401)) == ()


def test_credential_values_match_names_and_schemes_in_any_case() -> None:
    headers = {
        "authorization": "bearer sk-lower-scheme",
        "API-Key": "sk-azure-style",
        "Content-Type": "application/json",
    }

    assert credential_values(headers) == ("sk-lower-scheme", "sk-azure-style")
