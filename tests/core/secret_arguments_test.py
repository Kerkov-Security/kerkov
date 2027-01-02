"""Finding credential-like tool arguments by name."""

import pytest

from kerkov.core.secret_arguments import secret_arguments


@pytest.mark.parametrize(
    "params, secret",
    [
        ({"api_key": "a", "host": "h"}, ["api_key"]),
        ({"key": "a", "keyword": "k"}, ["key"]),
        ({"headers": {"Authorization": "Bearer a"}}, ["headers"]),
        ({"items": [{"name": "n"}, {"client_secret": "s"}]}, ["items"]),
        ({"query": "token rotation policy"}, []),
    ],
)
def test_secret_arguments_find_credential_names_at_any_depth(params, secret) -> None:
    assert secret_arguments(params) == secret
