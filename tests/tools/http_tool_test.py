"""Tests for HTTPTool — the generalized HTTP request tool."""

import asyncio
import json
import logging
import unittest
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import AsyncMock, patch

import httpx

from kerkov.core.credentials import (
    CredentialInput,
    CredentialManager,
    MemorySecretStore,
    credential_spec_for_env_var,
)
from kerkov.tools.http_profile_loader import ResolvedProfile
from kerkov.tools.http_tool import HTTPTool

_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _build_mock_async_client(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Callable[..., httpx.AsyncClient]:
    """Return a factory that wraps the real AsyncClient with a MockTransport."""

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    return factory


def _make_profile(
    *,
    name: str = "htb",
    base_url: str = "https://www.hackthebox.com",
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 30.0,
) -> ResolvedProfile:
    return ResolvedProfile(
        name=name,
        base_url=base_url,
        headers=(
            headers if headers is not None else {"Authorization": "Bearer abcdef1234"}
        ),
        timeout_seconds=timeout,
    )


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


class ParamValidationTest(unittest.TestCase):
    def test_invalid_url_returns_validation_error_without_network_access(self):
        tool = HTTPTool()
        with patch("kerkov.tools.http_tool.httpx.AsyncClient") as client:
            for url in (
                "https://host:invalid/a",
                "https://host:70000/a",
                "https://[broken]/",
            ):
                with self.subTest(url=url):
                    result = _run(tool.execute({"method": "POST", "url": url}))
                    self.assertFalse(result.success)
                    self.assertIn("Invalid HTTP URL", result.error)
            client.assert_not_called()

    def test_unknown_method_rejected(self) -> None:
        tool = HTTPTool({})
        result = _run(tool.execute({"method": "OPTIONS", "url": "https://example.com"}))
        self.assertFalse(result.success)
        self.assertIn("method", result.error or "")

    def test_neither_profile_nor_url_rejected(self) -> None:
        tool = HTTPTool({})
        result = _run(tool.execute({"method": "GET"}))
        self.assertFalse(result.success)
        self.assertIn("exactly one of `profile`", result.error or "")

    def test_both_profile_and_url_rejected(self) -> None:
        tool = HTTPTool({"htb": _make_profile()})
        result = _run(
            tool.execute({"method": "GET", "profile": "htb", "url": "https://x"})
        )
        self.assertFalse(result.success)
        self.assertIn("exactly one of `profile`", result.error or "")

    def test_profile_without_path_rejected(self) -> None:
        tool = HTTPTool({"htb": _make_profile()})
        result = _run(tool.execute({"method": "GET", "profile": "htb"}))
        self.assertFalse(result.success)
        self.assertIn("provide `path`", result.error or "")

    def test_unknown_profile_rejected(self) -> None:
        tool = HTTPTool({"htb": _make_profile()})
        result = _run(tool.execute({"method": "GET", "profile": "nope", "path": "/x"}))
        self.assertFalse(result.success)
        self.assertIn("Unknown profile 'nope'", result.error or "")

    def test_both_json_and_data_rejected(self) -> None:
        tool = HTTPTool({})
        result = _run(
            tool.execute(
                {
                    "method": "POST",
                    "url": "https://example.com",
                    "json": {"a": 1},
                    "data": "raw",
                }
            )
        )
        self.assertFalse(result.success)
        self.assertIn("either `json` or `data`", result.error or "")

    def test_url_without_scheme_rejected(self) -> None:
        tool = HTTPTool({})
        result = _run(tool.execute({"method": "GET", "url": "example.com"}))
        self.assertFalse(result.success)
        self.assertIn("http://", result.error or "")

    def test_negative_timeout_rejected(self) -> None:
        tool = HTTPTool({})
        result = _run(tool.execute({"method": "GET", "url": "https://x", "timeout": 0}))
        self.assertFalse(result.success)
        self.assertIn("Timeout must be greater", result.error or "")

    def test_absolute_url_in_path_rejected(self) -> None:
        tool = HTTPTool({"htb": _make_profile()})
        for absolute in (
            "http://attacker.example.com/x",
            "https://attacker.example.com/x",
        ):
            with self.subTest(path=absolute):
                result = _run(
                    tool.execute({"method": "GET", "profile": "htb", "path": absolute})
                )
                self.assertFalse(result.success)
                self.assertIn("relative to the profile", result.error or "")


class ProfileResolutionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.requests: List[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(
                200, text='{"ok": true}', headers={"content-type": "application/json"}
            )

        self.factory = _build_mock_async_client(handler)

    def test_profile_with_path_joins_base_url_and_attaches_headers(self) -> None:
        profile = _make_profile(
            base_url="https://www.hackthebox.com",
            headers={"Authorization": "Bearer abcdef1234", "User-Agent": "kerkov/0.1"},
        )
        tool = HTTPTool({"htb": profile})
        with patch("httpx.AsyncClient", side_effect=self.factory):
            result = _run(
                tool.execute(
                    {
                        "method": "GET",
                        "profile": "htb",
                        "path": "/api/v4/user/info/basic",
                    }
                )
            )
        self.assertTrue(result.success)
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(
            str(request.url),
            "https://www.hackthebox.com/api/v4/user/info/basic",
        )
        self.assertEqual(request.headers.get("authorization"), "Bearer abcdef1234")
        self.assertEqual(request.headers.get("user-agent"), "kerkov/0.1")

    def test_path_without_leading_slash_still_works(self) -> None:
        profile = _make_profile(base_url="https://api.example.com")
        tool = HTTPTool({"x": profile})
        with patch("httpx.AsyncClient", side_effect=self.factory):
            _run(tool.execute({"method": "GET", "profile": "x", "path": "users/1"}))
        self.assertEqual(str(self.requests[0].url), "https://api.example.com/users/1")

    def test_call_headers_override_profile_headers(self) -> None:
        profile = _make_profile(
            headers={"User-Agent": "default", "Accept": "application/json"}
        )
        tool = HTTPTool({"x": profile})
        with patch("httpx.AsyncClient", side_effect=self.factory):
            _run(
                tool.execute(
                    {
                        "method": "GET",
                        "profile": "x",
                        "path": "/p",
                        "headers": {"User-Agent": "override"},
                    }
                )
            )
        self.assertEqual(self.requests[0].headers.get("user-agent"), "override")
        self.assertEqual(self.requests[0].headers.get("accept"), "application/json")

    def test_missing_profile_key_is_prompted_and_persisted_after_request(self) -> None:
        persistent = MemorySecretStore()
        credentials = CredentialManager(
            environment={},
            persistent_store=persistent,
        )
        prompt = AsyncMock(
            return_value=CredentialInput("prompted-secret", persist=True)
        )
        profile = _make_profile(headers={"Authorization": "Bearer ${HTB_API_TOKEN}"})
        tool = HTTPTool(
            {"htb": profile},
            credentials=credentials,
            credential_prompt=prompt,
        )

        with patch("httpx.AsyncClient", side_effect=self.factory):
            result = _run(
                tool.execute({"method": "GET", "profile": "htb", "path": "/me"})
            )

        self.assertTrue(result.success)
        prompt.assert_awaited_once()
        request = self.requests[0]
        self.assertEqual(
            request.headers.get("authorization"),
            "Bearer prompted-secret",
        )
        spec = credential_spec_for_env_var("HTB_API_TOKEN")
        self.assertEqual(persistent.get(spec.key), "prompted-secret")
        self.assertNotIn("prompted-secret", str(result.metadata))

    def test_persisted_profile_key_is_reused_without_prompting(self) -> None:
        persistent = MemorySecretStore()
        spec = credential_spec_for_env_var("HTB_API_TOKEN")
        persistent.set(spec.key, "persisted-secret")
        credentials = CredentialManager(
            environment={},
            persistent_store=persistent,
        )
        prompt = AsyncMock()
        profile = _make_profile(headers={"Authorization": "Bearer ${HTB_API_TOKEN}"})
        tool = HTTPTool(
            {"htb": profile},
            credentials=credentials,
            credential_prompt=prompt,
        )

        with patch("httpx.AsyncClient", side_effect=self.factory):
            result = _run(
                tool.execute({"method": "GET", "profile": "htb", "path": "/me"})
            )

        self.assertTrue(result.success)
        prompt.assert_not_awaited()
        self.assertEqual(
            self.requests[0].headers.get("authorization"),
            "Bearer persisted-secret",
        )

    def test_rejected_prompted_profile_key_is_not_persisted(self) -> None:
        def reject(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text="unauthorized")

        persistent = MemorySecretStore()
        credentials = CredentialManager(
            environment={},
            persistent_store=persistent,
        )
        prompt = AsyncMock(return_value=CredentialInput("bad-secret", persist=True))
        profile = _make_profile(headers={"Authorization": "Bearer ${HTB_API_TOKEN}"})
        tool = HTTPTool(
            {"htb": profile},
            credentials=credentials,
            credential_prompt=prompt,
        )

        with patch(
            "httpx.AsyncClient",
            side_effect=_build_mock_async_client(reject),
        ):
            result = _run(
                tool.execute({"method": "GET", "profile": "htb", "path": "/me"})
            )

        self.assertFalse(result.success)
        spec = credential_spec_for_env_var("HTB_API_TOKEN")
        self.assertIsNone(credentials.get(spec))
        self.assertIsNone(persistent.get(spec.key))

    def test_missing_profile_key_without_interactive_prompt_returns_guidance(
        self,
    ) -> None:
        credentials = CredentialManager(
            environment={},
            persistent_store=MemorySecretStore(),
        )
        profile = _make_profile(headers={"Authorization": "Bearer ${HTB_API_TOKEN}"})
        tool = HTTPTool({"htb": profile}, credentials=credentials)

        result = _run(tool.execute({"method": "GET", "profile": "htb", "path": "/me"}))

        self.assertFalse(result.success)
        self.assertIn("/auth set HTB_API_TOKEN", result.error or "")

    def test_raw_url_works_without_profile(self) -> None:
        tool = HTTPTool({})
        with patch("httpx.AsyncClient", side_effect=self.factory):
            result = _run(
                tool.execute({"method": "GET", "url": "https://example.com/foo"})
            )
        self.assertTrue(result.success)
        self.assertEqual(str(self.requests[0].url), "https://example.com/foo")


class MethodCoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.requests: List[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(200, text="ok")

        self.factory = _build_mock_async_client(handler)

    def test_all_five_methods_dispatch(self) -> None:
        tool = HTTPTool({})
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            with patch("httpx.AsyncClient", side_effect=self.factory):
                result = _run(
                    tool.execute({"method": method, "url": "https://example.com/x"})
                )
            self.assertTrue(result.success, f"{method} failed: {result.error}")
        seen_methods = [r.method for r in self.requests]
        self.assertEqual(seen_methods, ["GET", "POST", "PUT", "PATCH", "DELETE"])


class JsonBodyAndResponseTest(unittest.TestCase):
    def test_json_body_sets_content_type_and_serializes(self) -> None:
        captured: List[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(204)

        tool = HTTPTool({})
        with patch("httpx.AsyncClient", side_effect=_build_mock_async_client(handler)):
            _run(
                tool.execute(
                    {
                        "method": "POST",
                        "url": "https://example.com/spawn",
                        "json": {"machine_id": 42},
                    }
                )
            )
        self.assertEqual(captured[0].headers.get("content-type"), "application/json")
        self.assertEqual(
            json.loads(captured[0].content.decode("utf-8")), {"machine_id": 42}
        )

    def test_data_body_does_not_force_content_type(self) -> None:
        captured: List[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, text="ok")

        tool = HTTPTool({})
        with patch("httpx.AsyncClient", side_effect=_build_mock_async_client(handler)):
            _run(
                tool.execute(
                    {
                        "method": "POST",
                        "url": "https://example.com/raw",
                        "data": "key=value",
                    }
                )
            )
        self.assertEqual(captured[0].content, b"key=value")
        self.assertNotEqual(captured[0].headers.get("content-type"), "application/json")

    def test_json_response_surfaces_in_metadata_parsed(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text='{"machine": {"id": 7, "name": "Lame"}}',
                headers={"content-type": "application/json"},
            )

        tool = HTTPTool({})
        with patch("httpx.AsyncClient", side_effect=_build_mock_async_client(handler)):
            result = _run(
                tool.execute({"method": "GET", "url": "https://example.com/m"})
            )
        self.assertTrue(result.success)
        self.assertIsNotNone(result.metadata)
        assert result.metadata is not None
        self.assertEqual(
            result.metadata["parsed"], {"machine": {"id": 7, "name": "Lame"}}
        )

    def test_non_json_response_has_no_parsed_field(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, text="<html>hi</html>", headers={"content-type": "text/html"}
            )

        tool = HTTPTool({})
        with patch("httpx.AsyncClient", side_effect=_build_mock_async_client(handler)):
            result = _run(
                tool.execute({"method": "GET", "url": "https://example.com/page"})
            )
        self.assertTrue(result.success)
        assert result.metadata is not None
        self.assertNotIn("parsed", result.metadata)


class RedactionTest(unittest.TestCase):
    def test_http_tool_log_line_redacts_authorization(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="ok")

        profile = _make_profile(
            headers={"Authorization": "Bearer supersecretvalue9999"}
        )
        tool = HTTPTool({"htb": profile})

        with self.assertLogs("HTTPTool", level=logging.INFO) as captured:
            with patch(
                "httpx.AsyncClient", side_effect=_build_mock_async_client(handler)
            ):
                _run(tool.execute({"method": "GET", "profile": "htb", "path": "/x"}))

        all_logs = "\n".join(captured.output)
        self.assertNotIn("supersecretvalue9999", all_logs)
        self.assertIn("Authorization", all_logs)

    def test_no_header_query_url_or_body_value_reaches_any_log(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="ok")

        tool = HTTPTool({})
        with self.assertLogs(level=logging.INFO) as captured:
            with patch(
                "httpx.AsyncClient", side_effect=_build_mock_async_client(handler)
            ):
                _run(
                    tool.execute(
                        {
                            "method": "POST",
                            "url": "https://user:pw-secret@example.com:8443/hook/"
                            "path-secret?token=url-secret",
                            "headers": {"X-Session": "header-secret"},
                            "params": {"api_key": "query-secret"},
                            "json": {"password": "body-secret"},
                        }
                    )
                )

        all_logs = "\n".join(captured.output)
        for secret in (
            "pw-secret",
            "path-secret",
            "url-secret",
            "header-secret",
            "query-secret",
            "body-secret",
        ):
            self.assertNotIn(secret, all_logs)
        self.assertIn("POST https://example.com:8443", all_logs)
        self.assertIn("X-Session", all_logs)
        self.assertIn("api_key", all_logs)


class ErrorPathTest(unittest.TestCase):
    def test_timeout_returns_failure(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.TimeoutException("simulated timeout", request=request)

        tool = HTTPTool({})
        with patch("httpx.AsyncClient", side_effect=_build_mock_async_client(handler)):
            result = _run(
                tool.execute(
                    {"method": "GET", "url": "https://example.com", "timeout": 1}
                )
            )
        self.assertFalse(result.success)
        self.assertIn("timed out", result.error or "")

    def test_4xx_returns_failure_with_status(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text="unauthorized")

        tool = HTTPTool({})
        with patch("httpx.AsyncClient", side_effect=_build_mock_async_client(handler)):
            result = _run(tool.execute({"method": "GET", "url": "https://example.com"}))
        self.assertFalse(result.success)
        self.assertIn("401", result.error or "")


class SessionAndRedirectTest(unittest.TestCase):
    def _run(self, tool: HTTPTool, handler: Any, *calls: Dict[str, Any]) -> List[Any]:
        async def go() -> List[Any]:
            return [await tool.execute(call) for call in calls]

        with patch("httpx.AsyncClient", side_effect=_build_mock_async_client(handler)):
            return _run(go())

    def test_session_replays_cookie_on_later_calls(self) -> None:
        seen: List[Optional[str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("cookie"))
            if request.url.path == "/login":
                return httpx.Response(200, headers={"set-cookie": "sid=abc; Path=/"})
            return httpx.Response(200, text="ok")

        base = {"method": "GET", "session": "bee"}
        first, second = self._run(
            HTTPTool({}),
            handler,
            {**base, "url": "https://t.example/login"},
            {**base, "url": "https://t.example/portal"},
        )
        self.assertEqual(seen, [None, "sid=abc"])
        self.assertEqual(first.metadata["session_cookies"], ["sid"])
        self.assertNotIn("abc", str(second.metadata.get("session_cookies")))

    def test_no_session_keeps_calls_stateless(self) -> None:
        seen: List[Optional[str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("cookie"))
            return httpx.Response(200, headers={"set-cookie": "sid=abc; Path=/"})

        call = {"method": "GET", "url": "https://t.example/"}
        self._run(HTTPTool({}), handler, call, call)
        self.assertEqual(seen, [None, None])

    def test_sessions_are_isolated_by_name(self) -> None:
        seen: List[Optional[str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("cookie"))
            return httpx.Response(200, headers={"set-cookie": "sid=abc; Path=/"})

        url = "https://t.example/"
        self._run(
            HTTPTool({}),
            handler,
            {"method": "GET", "url": url, "session": "a"},
            {"method": "GET", "url": url, "session": "b"},
        )
        self.assertEqual(seen, [None, None])

    def test_cookie_is_not_sent_to_another_host(self) -> None:
        seen: List[Optional[str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("cookie"))
            return httpx.Response(200, headers={"set-cookie": "sid=abc; Path=/"})

        base = {"method": "GET", "session": "s"}
        self._run(
            HTTPTool({}),
            handler,
            {**base, "url": "https://one.example/"},
            {**base, "url": "https://two.example/"},
        )
        self.assertEqual(seen, [None, None])

    def test_follow_redirects_carries_cookie_and_reports_hops(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/login":
                return httpx.Response(
                    302,
                    headers={"location": "/portal", "set-cookie": "sid=abc; Path=/"},
                )
            if request.headers.get("cookie") == "sid=abc":
                return httpx.Response(200, text="welcome")
            return httpx.Response(403, text="no session")

        (result,) = self._run(
            HTTPTool({}),
            handler,
            {
                "method": "POST",
                "url": "https://t.example/login",
                "data": "login=bee",
                "session": "bee",
                "follow_redirects": True,
            },
        )
        self.assertTrue(result.success)
        self.assertEqual(result.output, "welcome")
        self.assertEqual(result.metadata["final_url"], "https://t.example/portal")
        self.assertEqual(result.metadata["redirects"][0]["status"], 302)

    def test_redirects_not_followed_by_default(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "/portal"})

        (result,) = self._run(
            HTTPTool({}), handler, {"method": "GET", "url": "https://t.example/"}
        )
        self.assertEqual(result.metadata["status"], 302)
        self.assertNotIn("redirects", result.metadata)

    def test_cross_origin_redirect_is_not_followed(self) -> None:
        hosts: List[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hosts.append(request.url.host)
            return httpx.Response(302, headers={"location": "https://evil.example/x"})

        (result,) = self._run(
            HTTPTool({}),
            handler,
            {"method": "GET", "url": "https://t.example/", "follow_redirects": True},
        )
        self.assertEqual(hosts, ["t.example"])
        self.assertEqual(result.metadata["status"], 302)
        self.assertEqual(
            result.metadata["headers"]["location"], "https://evil.example/x"
        )

    def test_post_redirected_with_302_becomes_bodiless_get(self) -> None:
        requests: List[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.method == "POST":
                return httpx.Response(302, headers={"location": "/done"})
            return httpx.Response(200, text="done")

        self._run(
            HTTPTool({}),
            handler,
            {
                "method": "POST",
                "url": "https://t.example/form",
                "json": {"a": 1},
                "follow_redirects": True,
            },
        )
        self.assertEqual([r.method for r in requests], ["POST", "GET"])
        self.assertEqual(requests[1].content, b"")
        self.assertNotIn("content-type", requests[1].headers)

    def test_redirect_loop_is_bounded(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "/again"})

        (result,) = self._run(
            HTTPTool({}),
            handler,
            {"method": "GET", "url": "https://t.example/", "follow_redirects": True},
        )
        self.assertFalse(result.success)
        self.assertIn("redirects", result.error or "")

    def test_invalid_session_name_rejected(self) -> None:
        tool = HTTPTool({})
        result = _run(
            tool.execute(
                {"method": "GET", "url": "https://t.example/", "session": "a b"}
            )
        )
        self.assertFalse(result.success)
        self.assertIn("session", result.error or "")

    def test_session_and_redirect_params_stay_out_of_saved_rules(self) -> None:
        scope = HTTPTool({}).approval_scope(
            {
                "method": "GET",
                "url": "https://t.example/a",
                "session": "bee",
                "follow_redirects": True,
            }
        )
        self.assertIn("session", scope.volatile_params)
        self.assertIn("follow_redirects", scope.volatile_params)


if __name__ == "__main__":
    unittest.main()
