"""Local browser tools: narrowed arguments and how far an approval reaches."""

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.approval_rules import (
    ApprovalRule,
    ApprovalRulesEngine,
    allow_rule_choices,
    parse_rules,
    permitted_without_prompt,
)
from kerkov.tools.browser.local_browser_tool import (
    LocalBrowserTool,
    build_local_browser_tools,
)


def _schema(required: List[str], **properties: str) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {name: {"type": kind} for name, kind in properties.items()},
        "required": required,
    }


# The arguments `@playwright/mcp` 0.0.88 advertises for the tools Kerkov offers.
_SCHEMAS = {
    "browser_navigate": _schema(["url"], url="string"),
    "browser_snapshot": _schema([], target="string", filename="string"),
    "browser_find": _schema([], text="string", regex="string", filename="string"),
    "browser_wait_for": _schema([], text="string", textGone="string", time="number"),
    "browser_click": _schema(["target"], element="string", target="string"),
    "browser_type": _schema(
        ["target", "text"],
        element="string",
        target="string",
        text="string",
        submit="boolean",
        slowly="boolean",
    ),
    "browser_press_key": _schema(["key"], key="string"),
    "browser_tabs": _schema(
        ["action"],
        action="string",
        index="number",
        url="string",
        isolatedContext="string",
    ),
    "browser_evaluate": _schema(["function"], function="string"),
    "browser_run_code_unsafe": _schema([], code="string"),
}


def _tools(
    calls: Optional[List[Any]] = None, answer: str = "ok"
) -> Dict[str, LocalBrowserTool]:
    async def caller(server, tool, arguments, timeout):
        if calls is not None:
            calls.append((tool, arguments))
        content = [SimpleNamespace(type="text", text=answer)]
        return SimpleNamespace(content=content, structured_content=None, is_error=False)

    discovered = [
        SimpleNamespace(name=name, description=f"{name}.", input_schema=schema)
        for name, schema in _SCHEMAS.items()
    ]
    built = build_local_browser_tools(discovered, caller=caller, timeout_seconds=5)
    return {tool.name.removeprefix("local_browser_"): tool for tool in built}


def _saved(tool: LocalBrowserTool, params: Dict[str, Any]) -> List[ApprovalRulesEngine]:
    """One engine per rule the prompt would offer for this call."""
    engines = []
    for choice in allow_rule_choices(tool, params):
        engine = ApprovalRulesEngine()
        engine.add_session_rule(choice.rule)
        engines.append(engine)
    return engines


def test_script_tools_are_never_offered() -> None:
    assert sorted(_tools()) == [
        "click",
        "find",
        "navigate",
        "press_key",
        "snapshot",
        "tabs",
        "type",
        "wait_for",
    ]


@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("snapshot", {"filename": "page.md"}),
        ("find", {"text": "x", "filename": "page.md"}),
        ("type", {"element": "Flag", "target": "e1", "text": "x", "submit": True}),
        ("type", {"element": "Flag", "target": "e1", "text": "x\n", "slowly": True}),
        ("tabs", {"action": "new", "url": "https://elsewhere.example/"}),
        ("click", {"target": "e1"}),
        ("navigate", {"url": "chrome://settings"}),
        ("navigate", {"url": "file:///etc/passwd"}),
        ("navigate", {"url": "javascript:alert(1)"}),
        ("navigate", {}),
        # Kerkov's own console may be open in the operator's browser.
        ("navigate", {"url": "http://localhost:8000/"}),
        ("navigate", {"url": "http://console.localhost./"}),
        ("navigate", {"url": "http://127.1:8000/"}),
        ("navigate", {"url": "http://2130706433/"}),
        ("navigate", {"url": "http://0.0.0.0/"}),
        ("navigate", {"url": "http://[::1]/"}),
        ("navigate", {"url": "http://[::ffff:127.0.0.1]/"}),
        # A browser reads these as this computer; `urlsplit` does not.
        ("navigate", {"url": "http://127.0.0.1:8000\\@ctf.example/"}),
        ("navigate", {"url": "http://127%2e0.0.1:8000/"}),
        ("navigate", {"url": "http://loc%61lhost/"}),
        ("navigate", {"url": "http://\uff11\uff12\uff17.0.0.1/"}),
        ("navigate", {"url": "http://127\u30020.0.1/"}),
        ("navigate", {"url": "http://local\u00adhost/"}),
    ],
)
def test_calls_outside_the_narrowed_tools_never_reach_the_browser(name, params) -> None:
    calls: List[Any] = []

    result = asyncio.run(_tools(calls)[name].execute(params))

    assert not result.success and calls == []


@pytest.mark.parametrize(
    "host", ["ctf.example", "10.10.10.5", "localhost.example", "b\u00fccher.example"]
)
def test_other_hosts_can_be_opened(host: str) -> None:
    result = asyncio.run(_tools()["navigate"].execute({"url": f"http://{host}/"}))

    assert result.success


def test_a_silent_success_tells_the_model_to_look() -> None:
    click = _tools(answer="")["click"]

    result = asyncio.run(click.execute({"element": "Launch", "target": "e1"}))

    assert result.success and "look before" in result.output


_NOTICE = "- New console entries: .playwright-mcp\\console-x.log#L1-L11"
_DOWNLOAD = '- Downloaded file a.zip to ".playwright-mcp\\a.zip"'


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (f"### Result\nok\n### Events\n{_NOTICE}", "### Result\nok"),
        (
            f"### Events\n{_NOTICE}\n{_DOWNLOAD}",
            f"### Events\n{_DOWNLOAD}",
        ),
        (
            f"### Events\n- Current tab was closed: https://a/\n{_NOTICE}",
            "### Events\n- Current tab was closed: https://a/",
        ),
        (f"### Events\n{_NOTICE}\n### Paused\n- x", "### Paused\n- x"),
        ("### Events\n### Result\nok\n", "### Events\n### Result\nok\n"),
    ],
)
def test_the_model_is_not_pointed_to_a_deleted_console_log(
    answer: str, expected: str
) -> None:
    result = asyncio.run(_tools(answer=answer)["find"].execute({"text": "a"}))

    assert result.success and result.output == expected


def test_a_console_notice_alone_counts_as_a_silent_success() -> None:
    click = _tools(answer=f"### Events\n{_NOTICE}")["click"]

    result = asyncio.run(click.execute({"element": "Launch", "target": "e1"}))

    assert result.success and "look before" in result.output


@pytest.mark.parametrize("name", sorted(_tools()))
def test_every_action_prompts_until_a_rule_is_saved(name: str) -> None:
    engine = ApprovalRulesEngine()

    assert not permitted_without_prompt(engine, ApprovalMode.NORMAL, _tools()[name], {})


def test_a_saved_click_or_typing_rule_covers_the_tool_and_stores_no_text() -> None:
    tools = _tools()
    typed = {"element": "Password", "target": "e4", "text": "hunter2"}

    for name, params in (
        ("click", {"element": "Launch", "target": "e4"}),
        ("type", typed),
    ):
        # An element reference means something else on the next page, so no
        # "exact" rule may pretend to pin one.
        (choice,) = allow_rule_choices(tools[name], params)
        assert choice.label == f"any local_browser_{name} call"
        assert choice.rule.params == {}


def test_saved_search_treats_a_regex_prefix_as_literal_text() -> None:
    find = _tools()["find"]
    call = {"text": "re:"}
    exact = allow_rule_choices(find, call)[-1]
    (rule,) = parse_rules([{"allow": exact.rule_string}])
    engine = ApprovalRulesEngine(file_rules=[rule])
    assert engine.evaluate_call(find, call) == "allow"
    assert engine.evaluate_call(find, {"text": "different"}) is None


@pytest.mark.parametrize(
    "suffix",
    [
        "?code=private",
        "?a=1&api%5Fkey=private",
        "#access_token=private",
        "?SIG=private",
    ],
)
def test_sign_in_parameters_never_reach_saved_rules(suffix: str) -> None:
    call = {"url": f"https://example.test/callback{suffix}"}
    assert allow_rule_choices(_tools()["navigate"], call) == []


def test_a_saved_navigation_rule_stays_on_its_site() -> None:
    navigate = _tools()["navigate"]
    broad, exact = _saved(navigate, {"url": "https://ctf.example/library?page=1"})

    assert broad.evaluate_call(navigate, {"url": "https://ctf.example/x"}) == "allow"
    for url in (
        "https://ctf.example.attacker.test/",
        "https://ctf.example@attacker.test/",
        "http://ctf.example/x",
    ):
        assert broad.evaluate_call(navigate, {"url": url}) is None
    assert exact.evaluate_call(navigate, {"url": "https://ctf.example/x"}) is None


def test_saved_navigation_rules_match_an_uppercase_host() -> None:
    navigate = _tools()["navigate"]
    call = {"url": "HTTPS://CTF.example/Library"}
    broad, exact = _saved(navigate, call)

    for engine in (broad, exact):
        assert engine.evaluate_call(navigate, call) == "allow"
        lowercase = {"url": "https://ctf.example/Library"}
        assert engine.evaluate_call(navigate, lowercase) == "allow"
        assert engine.evaluate_call(navigate, {"url": "https://CTF.test/"}) is None
    # Only the host ignores case; a path is a different page.
    other_path = {"url": "https://CTF.example/library"}
    assert exact.evaluate_call(navigate, other_path) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pw@ctf.example/x",
        # Python reads ctf.example here; a browser opens attacker.test.
        "https://attacker.test\\@ctf.example/x",
    ],
)
def test_a_url_with_more_than_a_host_is_outside_saved_navigation_rules(
    url: str,
) -> None:
    navigate = _tools()["navigate"]

    for engine in _saved(navigate, {"url": "https://ctf.example/x"}):
        assert engine.evaluate_call(navigate, {"url": url}) is None
    assert allow_rule_choices(navigate, {"url": url}) == []


@pytest.mark.parametrize(
    ("pattern", "url"),
    [
        ("https://ctf.example/*", "https://CTF.example/x"),
        ("https://ctf.example/*", "https://user:pw@ctf.example/x"),
        ("https://CTF.example/*", "https://CTF.example/x"),
        ("https://user:*", "https://user:pw@ctf.example/x"),
        ("chrome:*", "chrome://settings"),
    ],
)
def test_a_navigation_deny_matches_the_url_as_sent_and_normalized(
    pattern: str, url: str
) -> None:
    navigate = _tools()["navigate"]
    rule = ApprovalRule(action="deny", tool=navigate.name, params={"url": pattern})
    engine = ApprovalRulesEngine(file_rules=[rule])

    assert engine.evaluate_call(navigate, {"url": url}) == "deny"


@pytest.mark.parametrize("sent", ["https://ctf.example", "https://ctf.example/"])
def test_saved_navigation_rules_match_a_bare_origin(sent: str) -> None:
    navigate = _tools()["navigate"]

    for engine in _saved(navigate, {"url": sent}):
        for url in ("https://ctf.example", "https://ctf.example/"):
            assert engine.evaluate_call(navigate, {"url": url}) == "allow"
        for url in ("https://ctf.example.attacker.test", "https://other.example"):
            assert engine.evaluate_call(navigate, {"url": url}) is None


@pytest.mark.parametrize("action", ["allow", "deny"])
def test_a_hand_written_navigation_rule_may_omit_the_slash(action: str) -> None:
    navigate = _tools()["navigate"]
    rule = ApprovalRule(
        action=action, tool=navigate.name, params={"url": "https://ctf.example"}
    )
    engine = ApprovalRulesEngine(file_rules=[rule])

    assert engine.evaluate_call(navigate, {"url": "https://CTF.example"}) == action


@pytest.mark.parametrize(
    ("name", "sent", "option"),
    [
        ("tabs", {"action": "close"}, {"index": 0}),
        ("snapshot", {}, {"target": "e4"}),
        ("wait_for", {"time": 1}, {"text": "Done"}),
    ],
)
def test_this_exact_call_excludes_options_that_were_not_sent(
    name: str, sent: Dict[str, Any], option: Dict[str, Any]
) -> None:
    tool = _tools()[name]
    exact = allow_rule_choices(tool, sent)[-1]
    # As the rules file would load it.
    (rule,) = parse_rules([{"allow": exact.rule_string}])
    engine = ApprovalRulesEngine(file_rules=[rule])

    assert exact.label == "this exact call"
    assert engine.evaluate_call(tool, sent) == "allow"
    assert engine.evaluate_call(tool, {**sent, **option}) is None


def test_an_empty_snapshot_request_still_offers_the_whole_tool() -> None:
    snapshot = _tools()["snapshot"]
    broad, _exact = allow_rule_choices(snapshot, {})
    engine = ApprovalRulesEngine()
    engine.add_session_rule(broad.rule)

    assert broad.label == "any local_browser_snapshot call"
    assert engine.evaluate_call(snapshot, {"target": "e4"}) == "allow"


def test_a_saved_tab_rule_keeps_its_action() -> None:
    tabs = _tools()["tabs"]
    (listing,) = _saved(tabs, {"action": "list"})

    assert listing.evaluate_call(tabs, {"action": "list"}) == "allow"
    assert listing.evaluate_call(tabs, {"action": "close", "index": 0}) is None


def test_a_saved_key_rule_can_be_limited_to_that_key() -> None:
    press = _tools()["press_key"]
    _broad, exact = _saved(press, {"key": "Tab"})

    assert exact.evaluate_call(press, {"key": "Tab"}) == "allow"
    assert exact.evaluate_call(press, {"key": "Enter"}) is None
