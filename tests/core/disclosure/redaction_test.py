"""Drafts must never include a copy of what the redaction pass removed."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import quote, quote_plus

import pytest

from kerkov.core.disclosure.redaction import RedactedDraft, redact_draft
from kerkov.core.knowledge_base import (
    EngagementKnowledgeBase,
    FindingsLedger,
    LedgerEntry,
    LedgerSection,
)


def test_all_tree_credentials_are_masked_before_excerpting(tmp_path: Path) -> None:
    async def scenario() -> None:
        kb = EngagementKnowledgeBase("root", tmp_path)
        ledger = FindingsLedger(kb, max_injected_bytes=1)
        value = 'café "note"/+'
        try:
            await ledger.add(
                LedgerSection.CREDENTIALS,
                {
                    "username": "first",
                    "source": "fixture",
                    "secret": "xy",
                    "password": value,
                },
                engagement_id="root",
            )
            await ledger.add(
                LedgerSection.CREDENTIALS,
                {"username": "second", "source": "fixture", "password": "xy\nnext"},
                engagement_id="child",
            )
            before = await ledger.list()
            text = "\n".join(
                [
                    "# Unverified",
                    "before xy",
                    "next after",
                    value,
                    json.dumps(value),
                    json.dumps(value, ensure_ascii=False),
                    quote(value, safe=""),
                    quote_plus(value),
                    "end",
                ]
            )
            draft = await redact_draft(text, ledger)
            assert draft.text == "# Unverified\n" + "[redacted]\n" * 7 + "end"
            assert draft.masked == ("ledger credential",)
            assert value not in repr(draft)
            windows = await redact_draft("xy\r\nnext", ledger)
            assert windows.text == "[redacted]\r\n[redacted]"
            assert await ledger.list() == before
        finally:
            kb.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "encoded",
    [
        "Caf%c3%A9+%2fMini%2B",
        "Caf%C3%a9%20/Mini+",
        r"Caf\u00E9 \/Mini+",
        r"\u0043afé /Mini+",
    ],
)
def test_encoded_ledger_values_hide_only_the_matching_line(encoded: str) -> None:
    ledger = AsyncMock(spec=FindingsLedger)
    ledger.list.return_value = [
        LedgerEntry(
            section=LedgerSection.CREDENTIALS,
            engagement_id="child",
            entry={"password": "Café /Mini+"},
        )
    ]
    before = r"unrelated %0A and \n" + "\r\n"
    after = "café /Mini+\r\n%zz"
    draft = asyncio.run(redact_draft(before + encoded + "\r\n" + after, ledger))
    assert draft == RedactedDraft(
        before + "[redacted]\r\n" + after, ("ledger credential",)
    )


def test_escaped_newlines_in_credentials_do_not_hide_adjacent_lines() -> None:
    ledger = AsyncMock(spec=FindingsLedger)
    ledger.list.return_value = [
        LedgerEntry(
            section=LedgerSection.CREDENTIALS,
            engagement_id="root",
            entry={"secret": "one\ntwo 📎"},
        )
    ]
    text = (
        "start\none%0Atwo+%f0%9f%93%8e\nmiddle\n" + r"one\ntwo \uD83D\uDCCE" + "\nend"
    )
    draft = asyncio.run(redact_draft(text, ledger))
    assert draft.text == "start\n[redacted]\nmiddle\n[redacted]\nend"


@pytest.mark.parametrize(
    "line, category",
    [
        ("aUtHoRiZaTiOn: Basic opaque", "authorization"),
        ("Proxy-Authorization: Digest opaque", "authorization"),
        ("Bearer opaque", "authorization"),
        ("Cookie: first=one; second=two", "cookie"),
        ("Set-Cookie: id=opaque; Path=/", "cookie"),
        ('{"access_token": "opaque"}', "secret field"),
        ("https://example.invalid/?api_key=opaque", "secret field"),
        ("X-API-Key: opaque", "secret field"),
        ("The password is opaque", "secret field"),
        ("passphrase = opaque", "secret field"),
        ('{"private_key": "opaque"}', "secret field"),
        ("Private key is opaque", "secret field"),
        ("private-key: opaque", "secret field"),
        ("app --passphrase example", "command credential"),
        ("app --password example", "command credential"),
        ("app --pass example", "command credential"),
        ("app --pass=example", "command credential"),
        ("app --access-token example", "command credential"),
        ("app --api-key example", "command credential"),
        ("app -p 'example'", "command credential"),
        ("app -pexample", "command credential"),
        ("app -p 1234", "command credential"),
        ("app -p1234", "command credential"),
        ("app -p 1234suffix", "command credential"),
        ("mkdir -p out && app -p 1234", "command credential"),
        ("ssh -p 2222 host --password sample", "command credential"),
        ("app -u https://example.invalid -p 1234", "command credential"),
        ("app -u https://demo:sample@example.invalid/", "URL credentials"),
        ("app -u https://example.invalid/?token=sample", "secret field"),
        ("app -u demo:example", "command credential"),
        ("app --user 'demo:example'", "command credential"),
        ("app --user https://example", "command credential"),
        ('{"password":"opaque"}', "secret field"),
        ("https://user:opaque@example.invalid/", "URL credentials"),
        ("ghp_0123456789abcdef", "token"),
        ("sk-proj-0123456789abcdef", "token"),
        ("eyJhbGciOiJub25lIn0.e30.signature", "token"),
    ],
)
def test_masks_whole_lines_and_reports_only_categories(
    line: str, category: str
) -> None:
    ledger = AsyncMock(spec=FindingsLedger)
    ledger.list.return_value = []
    draft = asyncio.run(redact_draft(f"intro\r\n{line}\r\nend", ledger))
    ledger.list.assert_awaited_once_with(section=LedgerSection.CREDENTIALS)
    assert draft == RedactedDraft("intro\r\n[redacted]\r\nend", (category,))


@pytest.mark.parametrize("label", ["OPENSSH PRIVATE KEY", "PGP PRIVATE KEY BLOCK"])
def test_masks_folded_headers_and_complete_or_truncated_key_blocks(label: str) -> None:
    ledger = AsyncMock(spec=FindingsLedger)
    ledger.list.return_value = []
    text = (
        "Authorization: Digest\n  part two\n\tpart three\n"
        f"safe\n-----BEGIN {label}-----\nbody\n"
        f"-----END {label}-----\n"
        "also safe\n-----BEGIN PRIVATE KEY-----\ntruncated"
    )
    draft = asyncio.run(redact_draft(text, ledger))
    assert draft.masked == ("authorization", "private key")
    assert draft.text == (
        "[redacted]\n" * 3
        + "safe\n"
        + "[redacted]\n" * 3
        + "also safe\n[redacted]\n[redacted]"
    )


def test_preserves_ordinary_text_and_handles_an_empty_ledger() -> None:
    ledger = AsyncMock(spec=FindingsLedger)
    ledger.list.return_value = []
    for text in (
        "",
        "## Notes\r\nThe café receipt was missing.\n",
        "Request reviewed.",
        "private_key_file = identity.pem",
        "app --private-key identity.pem",
        "Please rotate the passphrase.",
        "mkdir -p out",
        "$ mkdir -p ./build/notes",
        "ssh -p 2222 host",
        "http-server -p 8080",
        "app -u http://example.invalid/?id=1",
        'app -u "https://example.invalid/"',
        "app -u=https://example.invalid/path",
    ):
        assert asyncio.run(redact_draft(text, ledger)) == RedactedDraft(text, ())


def test_safe_argument_exceptions_do_not_override_ledger_credentials() -> None:
    ledger = AsyncMock(spec=FindingsLedger)
    ledger.list.return_value = [
        LedgerEntry(
            section=LedgerSection.CREDENTIALS,
            engagement_id="root",
            entry={"password": 2222, "secret": "sample"},
        )
    ]
    text = "ssh -p 2222 host\nmkdir -p sample\napp -u https://example.invalid/sample"
    assert asyncio.run(redact_draft(text, ledger)) == RedactedDraft(
        "[redacted]\n[redacted]\n[redacted]", ("ledger credential",)
    )


@pytest.mark.parametrize(
    "password,secret,text",
    [
        (123456, 17.5, "Entry 123456\n[17.5]\nKeep this"),
        (True, False, "True or False\n[true, false]\nKeep this"),
    ],
)
def test_scalar_credentials_are_masked_in_text_and_json(
    password: int, secret: float, text: str
) -> None:
    ledger = AsyncMock(spec=FindingsLedger)
    ledger.list.return_value = [
        LedgerEntry(
            section=LedgerSection.CREDENTIALS,
            engagement_id="root",
            entry={"password": password, "secret": secret},
        )
    ]
    draft = asyncio.run(redact_draft(text, ledger))
    assert draft.text == "[redacted]\n[redacted]\nKeep this"
    assert draft.masked == ("ledger credential",)


def test_ledger_errors_block_the_draft() -> None:
    ledger = AsyncMock(spec=FindingsLedger)
    ledger.list.side_effect = OSError("missing database")
    with pytest.raises(OSError):
        asyncio.run(redact_draft("unsafe", ledger))
    ledger.list.side_effect = None
    ledger.list.return_value = [
        LedgerEntry(
            section=LedgerSection.CREDENTIALS,
            engagement_id="root",
            entry={"secret": ["unsafe"]},
        )
    ]
    with pytest.raises(ValueError, match="structured") as error:
        asyncio.run(redact_draft("unsafe", ledger))
    assert "unsafe" not in str(error.value)
