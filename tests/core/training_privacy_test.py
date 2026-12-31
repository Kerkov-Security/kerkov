"""Privacy checks for visible text before feedback export."""

import pytest

from kerkov.core.training.privacy import shareable


@pytest.mark.parametrize(
    "text",
    [
        "-----BEGIN PGP PRIVATE KEY BLOCK-----\nsample\n"
        "-----END PGP PRIVATE KEY BLOCK-----",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "Example eyJhbGciOiJub25lIn0.e30.signature",
        '{"access_key": "sample"}',
        "Access key is sample",
        "passphrase = sample",
        '{"private_key": "sample"}',
        "private-key: sample",
        "address:2001:db8::f",
        "2001:db8::f: acceptable",
        "::1",
        "2001:db8::",
    ],
)
def test_shareable_rejects_private_text(text: str) -> None:
    assert not shareable(text)


@pytest.mark.parametrize(
    "text",
    [
        "-----BEGIN PGP PUBLIC KEY BLOCK-----",
        "private_key_file = identity.pem",
        "app --private-key identity.pem",
        "Please rotate the passphrase.",
        "The access key policy changed at 12:40:10.",
        "Read notes.v1.txt.",
    ],
)
def test_shareable_preserves_ordinary_text(text: str) -> None:
    assert shareable(text)
