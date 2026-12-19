#!/usr/bin/env python3
"""Unit tests for default WebChannel transport, AID reconnect, Carbon gateway tools, and multi-account selection."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import agx_cli as ga  # noqa: E402
import chrome_cookie as cc  # noqa: E402
import mcp_server as ms  # noqa: E402
import user_config as uc  # noqa: E402
import vertex_gateway as vg  # noqa: E402


class _FakePipeProc:
    """Minimal Popen double backed by a real OS pipe so selectors.DefaultSelector works authentically."""

    def __init__(self, payload: bytes, returncode: int = 0, stderr_bytes: bytes = b"") -> None:
        r_fd, w_fd = os.pipe()
        os.write(w_fd, payload)
        os.close(w_fd)
        self.stdout = os.fdopen(r_fd, "rb", buffering=0)
        self.stderr = io.BytesIO(stderr_bytes)
        self._rc = returncode
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        if self.returncode is None:
            self.returncode = self._rc

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = self._rc

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = self._rc
        try:
            self.stdout.close()
        except OSError:
            pass
        return self.returncode


def _wc_frame(aid: int, payload_obj: object) -> bytes:
    body = json.dumps([[aid, payload_obj]], ensure_ascii=False)
    return f"{len(body)}\n{body}".encode("utf-8")


class WebChannelDefaultAndReconnectTests(unittest.TestCase):
    def test_default_transport_is_webchannel_with_missing_signing_fallback(self) -> None:
        self.assertEqual(uc.DEFAULT_USER_CONFIG["defaults"]["mode"], "webchannel")
        self.assertEqual(ga.BUILTIN_DEFAULTS["mode"], "webchannel")
        with mock.patch.object(uc, "load_raw_disk_config", return_value={}):
            defs = ga.get_effective_defaults({})
        self.assertEqual(defs["mode"], "webchannel")

        # Complete Google cookie with SAPISID + 1PAPISID -> stays webchannel
        full_ck = "__Secure-1PSID=abc; SAPISID=s1; __Secure-1PAPISID=p1"
        self.assertEqual(ga.resolve_effective_transport(None, defs, full_ck), "webchannel")

        # Incomplete or empty cookie without SAPISID/3PAPISID -> falls back cleanly to http unless explicitly forced
        no_sig_ck = "__Secure-1PSID=abc; SID=xyz"
        self.assertEqual(ga.resolve_effective_transport(None, defs, ""), "http")
        self.assertEqual(ga.resolve_effective_transport(None, defs, no_sig_ck), "http")
        self.assertEqual(ga.resolve_effective_transport("webchannel", defs, no_sig_ck), "webchannel")
        self.assertEqual(ga.resolve_effective_transport("http", defs, full_ck), "http")

    def test_default_effort_is_high_and_highest_tier_is_extended(self) -> None:
        self.assertEqual(uc.DEFAULT_USER_CONFIG["defaults"]["effort"], "high")
        self.assertEqual(ga.BUILTIN_DEFAULTS["effort"], "high")
        with mock.patch.object(uc, "load_raw_disk_config", return_value={}):
            defs = ga.get_effective_defaults({})
        self.assertEqual(defs["effort"], "high")

        # All tiers pick high by default
        for cat in ("MODE_CATEGORY_ULTRA", "MODE_CATEGORY_PRO", "MODE_CATEGORY_FAST", "MODE_CATEGORY_FLASH_LITE"):
            _, rec_eff = ga.pick_best_account_model(
                {"available_models": [{"id": "1234567890abcdef", "title": "M", "mode_category": cat}]}
            )
            self.assertEqual(rec_eff, "high")

        # Only auto/low/medium/high are exposed; high/extended map to THINKING_LEVEL_EXTENDED(2).
        for alias in ("high", "extended"):
            self.assertEqual(ga.resolve_effort_spec(alias), ("THINKING_LEVEL_EXTENDED", 2))
        self.assertEqual(ga.resolve_effort_spec("auto"), ("THINKING_LEVEL_UNSPECIFIED", 0))
        self.assertEqual(ga.resolve_effort_spec("low"), ("THINKING_LEVEL_STANDARD", 1))
        self.assertEqual(ga.resolve_effort_spec("medium"), ("THINKING_LEVEL_MEDIUM", 4))
        for removed in ("max", "xhigh", "extra-high", "x-high", "deep", "deep-think"):
            with self.assertRaises(ValueError):
                ga.resolve_effort_spec(removed)

    def test_summary_is_failure_flags_routed_empty_cutoff(self) -> None:
        self.assertTrue(
            ga.summary_is_failure(
                {"phases": ["ROUTED"], "text": "", "errors": [], "interactive_prompts": []},
                http_status="200",
            )
        )
        self.assertFalse(
            ga.summary_is_failure(
                {"phases": ["ROUTED", "STREAMING", "COMPLETED"], "text": "ok", "errors": [], "interactive_prompts": []},
                http_status="200",
            )
        )

    def test_webchannel_reconnects_after_60s_eof_with_latest_aid(self) -> None:
        """Simulates Google WebChannel 60s backchannel EOF after ROUTED (AID=3) and verifies AID=3 resume."""
        routed_ev = {
            "data": {
                "generate": {
                    "phase": "ROUTED",
                    "conversationId": "c_test123",
                    "requestId": "r_test123",
                }
            }
        }
        completed_ev = {
            "data": {
                "generate": {
                    "phase": "COMPLETED",
                    "conversationId": "c_test123",
                    "requestId": "r_test123",
                    "turn": {
                        "response": {
                            "modelAttributionName": "4 Carbon",
                            "resolvedModeCategory": "MODE_CATEGORY_ULTRA",
                            "modelResponses": [
                                {"responseId": "rc_test123", "markdownResponse": "42"}
                            ],
                        }
                    },
                }
            }
        }

        attempt0_bytes = (
            _wc_frame(1, ["noop"])
            + _wc_frame(2, [{"sessionResponse": {"initialResponse": {}}}])
            + _wc_frame(3, [{"subscriptionId": "1", "event": {"payloadJson": json.dumps(routed_ev)}}])
            + _wc_frame(4, ["noop"])
        )
        attempt1_bytes = (
            _wc_frame(5, [{"subscriptionId": "1", "event": {"payloadJson": json.dumps(completed_ev)}}])
            + _wc_frame(6, [{"complete": {}}])
        )

        observed_back_urls: list[str] = []
        observed_curl_calls: list[str] = []
        popen_idx = 0

        def _fake_popen(cmd: list[str], **kwargs: object) -> _FakePipeProc:
            nonlocal popen_idx
            cfg_path = Path(cmd[-1])
            cfg_txt = cfg_path.read_text(encoding="utf-8")
            url_line = next(line for line in cfg_txt.splitlines() if line.startswith("url = "))
            observed_back_urls.append(url_line)
            proc = _FakePipeProc(attempt0_bytes if popen_idx == 0 else attempt1_bytes, returncode=0)
            popen_idx += 1
            return proc

        def _fake_curl(url: str, **kwargs: object) -> tuple[str, str, str]:
            observed_curl_calls.append(url)
            if kwargs.get("body") == "count=0":
                return "200", url, 'HTTP/2 200\r\nx-http-session-id: gsid_abc\r\n\r\n[[0,["c","sid_xyz","",8]]]'
            if "TYPE=terminate" in url:
                return "200", url, ""
            return "200", url, "8\n[1,1,7]\n"

        state = {
            "logged_in": True,
            "authuser": "0",
            "api_key": "k_test",
            "server_token": "tok_test",
            "pa_host": "https://geminiweb-pa.clients6.google.com",
            "available_models": [
                {"id": "95a4c0abcba24364", "title": "4 Carbon", "mode_category": "MODE_CATEGORY_ULTRA"}
            ],
        }
        cookie = "__Secure-1PSID=p1; SAPISID=s1; __Secure-1PAPISID=ap1"

        with (
            mock.patch.object(ga, "run_curl_request", side_effect=_fake_curl),
            mock.patch.object(ga.subprocess, "Popen", side_effect=_fake_popen),
            mock.patch.object(ga.time, "sleep", return_value=None),
        ):
            res = ga.stream_gemini_turn(
                "6*7=?",
                state,
                cookie,
                model="carbon",
                effort="high",
                transport="webchannel",
                timeout=30,
                persist_conversation=False,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["channel"], "webchannel")
        self.assertEqual(res["summary"]["modelAttributionName"], "4 Carbon")
        self.assertEqual(res["summary"]["text"], "42")
        self.assertEqual(len(observed_back_urls), 2)
        self.assertIn("AID=0", observed_back_urls[0])
        self.assertIn("AID=4", observed_back_urls[1])
        # Forward must be sent only once, and terminate only once at the very end
        fwd_calls = [u for u in observed_curl_calls if "RID=" in u and "TYPE=terminate" not in u and "CVER=22" not in u]
        term_calls = [u for u in observed_curl_calls if "TYPE=terminate" in u]
        self.assertEqual(len(fwd_calls), 1)
        self.assertEqual(len(term_calls), 1)
        self.assertIn("AID=6", term_calls[0])

    def test_webchannel_401_handshake_triggers_auto_refresh_retry(self) -> None:
        calls = {"hs": 0}
        completed_ev = {
            "data": {
                "generate": {
                    "phase": "COMPLETED",
                    "conversationId": "c_ref",
                    "requestId": "r_ref",
                    "turn": {
                        "response": {
                            "modelAttributionName": "4 Carbon",
                            "modelResponses": [{"responseId": "rc_ref", "markdownResponse": "recovered"}],
                        }
                    },
                }
            }
        }

        def _fake_curl(url: str, **kwargs: object) -> tuple[str, str, str]:
            if kwargs.get("body") == "count=0":
                calls["hs"] += 1
                if calls["hs"] == 1:
                    return "401", url, "HTTP/2 401\r\n\r\nUnauthorized"
                return "200", url, 'HTTP/2 200\r\nx-http-session-id: gsid_2\r\n\r\n[[0,["c","sid_2","",8]]]'
            return "200", url, "8\n[1,1,7]\n"

        def _fake_popen(cmd: list[str], **kwargs: object) -> _FakePipeProc:
            return _FakePipeProc(
                _wc_frame(1, [{"subscriptionId": "1", "event": {"payloadJson": json.dumps(completed_ev)}}]),
                returncode=0,
            )

        state = {
            "logged_in": True,
            "authuser": "0",
            "available_models": [
                {"id": "95a4c0abcba24364", "title": "4 Carbon", "mode_category": "MODE_CATEGORY_ULTRA"}
            ],
        }
        old_ck = "__Secure-1PSID=old; SAPISID=s1; __Secure-1PAPISID=ap1"
        new_ck = "__Secure-1PSID=new; SAPISID=s2; __Secure-1PAPISID=ap2"

        with (
            mock.patch.object(ga, "run_curl_request", side_effect=_fake_curl),
            mock.patch.object(ga.subprocess, "Popen", side_effect=_fake_popen),
            mock.patch.object(ga, "_try_auto_refresh_session", return_value=(True, new_ck, dict(state))) as m_ref,
            mock.patch.object(ga.time, "sleep", return_value=None),
        ):
            res = ga.stream_gemini_turn(
                "hi",
                state,
                old_ck,
                model="carbon",
                transport="webchannel",
                persist_conversation=False,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["summary"]["text"], "recovered")
        self.assertEqual(calls["hs"], 2)
        m_ref.assert_called_once()

    def test_gateway_preserves_remy_for_carbon_with_tools_but_uses_chat_for_neon(self) -> None:
        cfg = {
            "host": "127.0.0.1",
            "port": 0,
            "project": "agx-test",
            "location": "global",
            "feature_mode": "",
            "keys": [{"id": "k1", "key": "test-key", "enabled": True}],
        }
        fake_state = {
            "logged_in": True,
            "agent_supported": True,
            "available_models": [
                {"id": "797f3d0293f288ad", "title": "4 Neon", "mode_category": "MODE_CATEGORY_PRO"},
                {"id": "95a4c0abcba24364", "title": "4 Carbon", "mode_category": "MODE_CATEGORY_ULTRA"},
            ],
        }
        observed: list[dict[str, object]] = []

        class _Store:
            def get_config(self) -> dict[str, object]:
                return cfg

            def get_auth_and_state(self) -> tuple[str, dict[str, object]]:
                return "SID=ck; SAPISID=s1; __Secure-1PAPISID=p1", dict(fake_state)

        def _fake_turn(prompt: str, state: dict[str, object], cookie_str: str, **kwargs: object) -> dict[str, object]:
            observed.append({"model": kwargs.get("model"), "feature_mode": kwargs.get("feature_mode")})
            snap = {"text": "done", "thoughts": [], "responseId": "r1", "phase": "COMPLETED"}
            return {"ok": True, "http_status": "200", "summary": snap}

        srv = vg.VertexThreadingHTTPServer(("127.0.0.1", 0), _Store())  # type: ignore[arg-type]
        port = srv.server_port
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with mock.patch.object(ga, "stream_gemini_turn", side_effect=_fake_turn):
                for mdl in ("gemini-4-neon", "gemini-4-carbon"):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/v1beta/models/{mdl}:generateContent",
                        data=json.dumps({
                            "contents": [{"role": "user", "parts": [{"text": "check"}]}],
                            "tools": [{"functionDeclarations": [{"name": "ping", "parameters": {"type": "object"}}]}],
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json", "x-goog-api-key": "test-key"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=10) as r:
                        self.assertEqual(r.status, 200)
            self.assertEqual(observed[0]["feature_mode"], "chat")
            self.assertIsNone(observed[1]["feature_mode"])
        finally:
            srv.shutdown()
            srv.server_close()


class MultiAccountDiscoveryAndSelectionTests(unittest.TestCase):
    def test_probe_cookie_authusers_stops_at_signin_redirect_and_deduplicates(self) -> None:
        pages = {
            "https://gemini.google.com/app": ("200", {"QrtxK": "0", "oPEP7c": "primary@example.com", "S06Grb": "g0"}),
            "https://gemini.google.com/u/1/app": ("200", {"QrtxK": "1", "oPEP7c": "work@example.com", "S06Grb": "g1"}),
            "https://gemini.google.com/u/2/app": ("200", {"QrtxK": "2", "oPEP7c": "backup@example.com", "S06Grb": "g2"}),
        }

        def _fake_curl(url: str, **kwargs: object) -> tuple[str, str, str]:
            if url in pages:
                st, wiz = pages[url]
                html = f"<script>window.WIZ_global_data = {json.dumps(wiz)};</script>"
                return st, url, f"HTTP/2 200\r\n\r\n{html}"
            return (
                "302",
                url,
                "HTTP/2 302\r\nlocation: https://accounts.google.com/v3/signin/identifier?authuser=3\r\n\r\n",
            )

        with mock.patch.object(ga, "run_curl_request", side_effect=_fake_curl):
            slots = cc.probe_cookie_authusers("SID=a; SAPISID=b", max_slots=8)

        self.assertEqual([s["authuser"] for s in slots], ["0", "1", "2"])
        self.assertEqual([s["email"] for s in slots], ["primary@example.com", "work@example.com", "backup@example.com"])

    def test_discover_chrome_google_accounts_orders_primary_profile_u0_first(self) -> None:
        fake_sessions = [
            {
                "browser": "chrome",
                "profile_id": "Default",
                "display_name": "Personal",
                "user_name": "p0@example.com",
                "cookies": {},
                "cookie_str": "CK_DEFAULT",
                "key_count": 21,
                "has_ts": 1,
                "latest_access_utc": 200,
            },
            {
                "browser": "chrome",
                "profile_id": "Profile 1",
                "display_name": "Work",
                "user_name": "w0@example.com",
                "cookies": {},
                "cookie_str": "CK_WORK",
                "key_count": 21,
                "has_ts": 1,
                "latest_access_utc": 100,
            },
        ]

        def _fake_probe(ck: str, **kwargs: object) -> list[dict[str, str]]:
            if ck == "CK_DEFAULT":
                return [
                    {"authuser": "0", "email": "p0@example.com", "gaia_id": "g0"},
                    {"authuser": "1", "email": "p1@example.com", "gaia_id": "g1"},
                ]
            return [{"authuser": "0", "email": "w0@example.com", "gaia_id": "gw0"}]

        with (
            mock.patch.object(cc, "scan_chrome_google_sessions", return_value=fake_sessions),
            mock.patch.object(cc, "probe_cookie_authusers", side_effect=_fake_probe),
        ):
            accts = cc.discover_chrome_google_accounts(browser="auto")

        self.assertEqual(len(accts), 3)
        self.assertEqual(
            [(a["profile_id"], a["authuser"], a["email"]) for a in accts],
            [
                ("Default", "0", "p0@example.com"),
                ("Default", "1", "p1@example.com"),
                ("Profile 1", "0", "w0@example.com"),
            ],
        )

    def test_prompt_select_chrome_accounts_modes(self) -> None:
        pal = ga.AnsiPalette("never")
        accounts = [
            {"browser": "chrome", "profile_id": "Default", "display_name": "P", "authuser": "0", "email": "a@example.com"},
            {"browser": "chrome", "profile_id": "Default", "display_name": "P", "authuser": "1", "email": "b@example.com"},
            {"browser": "chrome", "profile_id": "Profile 1", "display_name": "W", "authuser": "0", "email": "c@example.com"},
        ]

        # Non-interactive -> picks default_index without calling input()
        with mock.patch("builtins.input", side_effect=AssertionError("must not prompt")):
            picked = ga._prompt_select_chrome_accounts(accounts, pal, default_index=0, non_interactive=True)
        self.assertEqual([p["email"] for p in picked or []], ["a@example.com"])

        # Interactive empty Enter -> default first
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch("builtins.input", return_value=""),
        ):
            picked = ga._prompt_select_chrome_accounts(accounts, pal, default_index=0, non_interactive=False)
        self.assertEqual([p["email"] for p in picked or []], ["a@example.com"])

        # Interactive single pick "2"
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch("builtins.input", return_value="2"),
        ):
            picked = ga._prompt_select_chrome_accounts(accounts, pal, default_index=0, non_interactive=False)
        self.assertEqual([p["email"] for p in picked or []], ["b@example.com"])

        # Interactive multi pick "1,3"
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch("builtins.input", return_value="1,3"),
        ):
            picked = ga._prompt_select_chrome_accounts(accounts, pal, default_index=0, non_interactive=False)
        self.assertEqual([p["email"] for p in picked or []], ["a@example.com", "c@example.com"])

        # Interactive "a" skips already-in-pool emails
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch("builtins.input", return_value="a"),
        ):
            picked = ga._prompt_select_chrome_accounts(
                accounts,
                pal,
                existing_emails={"a@example.com"},
                default_index=1,
                non_interactive=False,
            )
        self.assertEqual([p["email"] for p in picked or []], ["b@example.com", "c@example.com"])

        # Interactive "q" cancels
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch("builtins.input", return_value="q"),
        ):
            picked = ga._prompt_select_chrome_accounts(accounts, pal, default_index=0, non_interactive=False)
        self.assertIsNone(picked)


class ModelCatalogRefreshAndNoticeTests(unittest.TestCase):
    def _pro_only_state(self) -> dict[str, object]:
        return {
            "logged_in": True,
            "available_models": [
                {
                    "id": "1111111111111111",
                    "title": "4 Neon",
                    "description": "Pro coding & reasoning",
                    "mode_category": "MODE_CATEGORY_PRO",
                },
                {
                    "id": "2222222222222222",
                    "title": "Auto",
                    "description": "Automatic routing",
                    "mode_category": "MODE_CATEGORY_AUTO",
                },
            ],
        }

    def test_resolve_model_spec_auto_downgrade_emits_requested_and_substituted(self) -> None:
        notices: list[str] = []
        with mock.patch.object(ga, "_load_user_cfg", return_value={}):
            cat, _, mid = ga.resolve_model_spec("carbon", "", self._pro_only_state(), notices=notices)
        self.assertEqual(cat, "MODE_CATEGORY_PRO")
        self.assertEqual(mid, "1111111111111111")
        self.assertEqual(len(notices), 1)
        self.assertIn("carbon", notices[0])
        self.assertIn("4 Neon", notices[0])
        self.assertIn("MODE_CATEGORY_PRO", notices[0])

        gw_notices: list[str] = []
        with mock.patch.object(ga, "_load_user_cfg", return_value={}):
            _, resolved_id, _ = vg.resolve_vertex_model("carbon", self._pro_only_state(), notices=gw_notices)
        self.assertEqual(resolved_id, "1111111111111111")
        self.assertEqual(len(gw_notices), 1)
        self.assertIn("carbon", gw_notices[0])
        self.assertIn("4 Neon", gw_notices[0])

    def test_mcp_effort_and_task_view_surface_routing_notices(self) -> None:
        notices: list[str] = []
        with mock.patch.object(ga, "_load_user_cfg", return_value={}):
            m_val, e_val = ms._parse_mcp_model_and_effort(
                "carbon", "high", self._pro_only_state(), notices=notices
            )
        self.assertEqual((m_val, e_val), ("carbon", "high"))
        self.assertEqual(ga.resolve_effort_spec(e_val), ("THINKING_LEVEL_EXTENDED", 2))
        self.assertEqual(len(notices), 1)
        self.assertIn("carbon", notices[0])
        self.assertIn("4 Neon", notices[0])

        self.assertEqual(ms._parse_mcp_model_and_effort(None, "extended", self._pro_only_state())[1], "high")
        self.assertEqual(
            ms._parse_mcp_model_and_effort("neon-xhigh", None, self._pro_only_state()),
            ("neon", "high"),
        )
        with mock.patch.object(ga, "_load_user_cfg", return_value={}):
            for removed in ("max", "xhigh", "extra-high"):
                with self.assertRaises(ValueError):
                    ms._parse_mcp_model_and_effort(None, removed, self._pro_only_state())
        view = ms._public_task_view({
            "task_id": "gt_test",
            "status": "completed",
            "display_text": "done",
            "routing_notices": notices,
        })
        self.assertEqual(view["routing_notices"], notices)

    def test_maybe_auto_refresh_models_ttl_and_installed_asset_refresh(self) -> None:
        old_models = [
            {
                "id": "1111111111111111",
                "title": "4 Hydrogen",
                "description": "Fast",
                "mode_category": "MODE_CATEGORY_FAST",
            },
            {
                "id": "2222222222222222",
                "title": "Auto",
                "description": "Automatic routing",
                "mode_category": "MODE_CATEGORY_AUTO",
            },
        ]
        new_models = [
            *old_models,
            {
                "id": "3333333333333333",
                "title": "4 Helium",
                "description": "Fast",
                "mode_category": "MODE_CATEGORY_FAST",
            },
        ]
        state = {
            "logged_in": True,
            "available_models": old_models,
            "models_checked_at": 0.0,
            "bl": "bl_test",
        }
        saved_holder = {"state": dict(state)}

        def _fake_load() -> dict[str, object]:
            return dict(saved_holder["state"])

        def _fake_save(st: dict[str, object]) -> None:
            saved_holder["state"] = dict(st)

        with (
            mock.patch.object(ga, "_state_flock", return_value=contextlib.nullcontext()),
            mock.patch.object(ga, "load_state", side_effect=_fake_load),
            mock.patch.object(ga, "save_state", side_effect=_fake_save),
            mock.patch.object(ga, "fetch_available_models", return_value=new_models) as m_fetch,
            mock.patch("mcp_relay_agent.refresh_installed_relay_assets", return_value=["OpenCode"]) as m_refresh,
        ):
            st, changed = ga.maybe_auto_refresh_models(state, "cookie=1", ttl_sec=1800)
            self.assertTrue(changed)
            self.assertTrue(st.get("_models_changed"))
            self.assertEqual(st.get("_relay_assets_refreshed"), ["OpenCode"])
            self.assertEqual([m["title"] for m in saved_holder["state"]["available_models"]], ["4 Hydrogen", "Auto", "4 Helium"])
            self.assertGreater(float(saved_holder["state"]["models_checked_at"]), 0.0)
            self.assertEqual(m_fetch.call_count, 1)
            self.assertEqual(m_refresh.call_count, 1)

            st2, changed2 = ga.maybe_auto_refresh_models(st, "cookie=1", ttl_sec=1800)
            self.assertFalse(changed2)
            self.assertEqual(m_fetch.call_count, 1)
            self.assertEqual(m_refresh.call_count, 1)

        # Order-insensitive fingerprint changes only when model metadata changes
        self.assertEqual(ga.models_fingerprint(old_models), ga.models_fingerprint(list(reversed(old_models))))
        self.assertNotEqual(ga.models_fingerprint(old_models), ga.models_fingerprint(new_models))

    def test_missing_model_forces_refresh_before_downgrade_with_cooldown(self) -> None:
        stale_models = [
            {
                "id": "2222222222222222",
                "title": "Auto",
                "description": "Adapts to your needs",
                "mode_category": "MODE_CATEGORY_FLASH_LITE",
            },
        ]
        fresh_models = [
            *stale_models,
            {
                "id": "5555555555555555",
                "title": "Helium",
                "description": "Helium",
                "mode_category": "MODE_CATEGORY_FAST",
            },
            {
                "id": "6666666666666666",
                "title": "Neon",
                "description": "Neon",
                "mode_category": "MODE_CATEGORY_PRO",
            },
        ]
        state = {
            "logged_in": True,
            "_model_refresh_live": True,
            "available_models": stale_models,
            "models_checked_at": time.time(),
            "bl": "bl_test",
        }
        saved_holder: dict[str, dict[str, object]] = {"state": ga._strip_transient_state_keys(state)}

        def _fake_load() -> dict[str, object]:
            d = dict(saved_holder["state"])
            d["_model_refresh_live"] = True
            return d

        def _fake_save(st: dict[str, object]) -> None:
            saved_holder["state"] = ga._strip_transient_state_keys(st)

        with (
            mock.patch.dict(os.environ, {"AGX_MODEL_MISS_REFRESH_COOLDOWN_SEC": "60"}, clear=False),
            mock.patch.object(ga, "_load_user_cfg", return_value={}),
            mock.patch.object(ga, "_state_flock", return_value=contextlib.nullcontext()),
            mock.patch.object(ga, "load_state", side_effect=_fake_load),
            mock.patch.object(ga, "save_state", side_effect=_fake_save),
            mock.patch.object(ga, "load_cookie", return_value="cookie=1"),
            mock.patch.object(ga, "fetch_available_models", return_value=fresh_models) as m_fetch,
            mock.patch("mcp_relay_agent.refresh_installed_relay_assets", return_value=["OpenCode"]),
        ):
            notices: list[str] = []
            cat, num, mid = ga.resolve_model_spec("helium", "", state, notices=notices)
            self.assertEqual((cat, num, mid), ("MODE_CATEGORY_FAST", 1, "5555555555555555"))
            self.assertEqual(notices, [])
            self.assertEqual(m_fetch.call_count, 1)
            self.assertEqual(
                [m["title"] for m in saved_holder["state"]["available_models"]],
                ["Auto", "Helium", "Neon"],
            )
            self.assertGreater(float(saved_holder["state"]["models_miss_refresh_at"]["helium"]), 0.0)
            self.assertNotIn("_model_refresh_live", saved_holder["state"])

            # The caller's state now carries the refreshed catalog; another model resolves without another fetch.
            cat2, _, mid2 = ga.resolve_model_spec("neon", "", state, notices=[])
            self.assertEqual((cat2, mid2), ("MODE_CATEGORY_PRO", "6666666666666666"))
            self.assertEqual(m_fetch.call_count, 1)

    def test_missing_model_refresh_respects_cooldown_when_still_unavailable(self) -> None:
        stale_models = [
            {
                "id": "2222222222222222",
                "title": "Auto",
                "description": "Adapts to your needs",
                "mode_category": "MODE_CATEGORY_FLASH_LITE",
            },
        ]
        state = {
            "logged_in": True,
            "_model_refresh_live": True,
            "available_models": stale_models,
            "models_checked_at": time.time(),
            "bl": "bl_test",
        }
        saved_holder: dict[str, dict[str, object]] = {"state": ga._strip_transient_state_keys(state)}

        def _fake_load() -> dict[str, object]:
            d = dict(saved_holder["state"])
            d["_model_refresh_live"] = True
            return d

        def _fake_save(st: dict[str, object]) -> None:
            saved_holder["state"] = ga._strip_transient_state_keys(st)

        with (
            mock.patch.dict(os.environ, {"AGX_MODEL_MISS_REFRESH_COOLDOWN_SEC": "60"}, clear=False),
            mock.patch.object(ga, "_load_user_cfg", return_value={}),
            mock.patch.object(ga, "_state_flock", return_value=contextlib.nullcontext()),
            mock.patch.object(ga, "load_state", side_effect=_fake_load),
            mock.patch.object(ga, "save_state", side_effect=_fake_save),
            mock.patch.object(ga, "load_cookie", return_value="cookie=1"),
            mock.patch.object(ga, "fetch_available_models", return_value=stale_models) as m_fetch,
        ):
            notices: list[str] = []
            cat, _, mid = ga.resolve_model_spec("helium", "", state, notices=notices)
            self.assertEqual((cat, mid), ("MODE_CATEGORY_FLASH_LITE", "2222222222222222"))
            self.assertEqual(m_fetch.call_count, 1)
            self.assertEqual(len(notices), 1)
            self.assertIn("helium", notices[0])
            self.assertIn("Auto", notices[0])

            notices2: list[str] = []
            cat2, _, mid2 = ga.resolve_model_spec("helium", "", state, notices=notices2)
            self.assertEqual((cat2, mid2), ("MODE_CATEGORY_FLASH_LITE", "2222222222222222"))
            self.assertEqual(m_fetch.call_count, 1)
            self.assertEqual(len(notices2), 1)

    def test_incomplete_auto_only_catalog_retries_before_full_ttl(self) -> None:
        auto_only = [
            {
                "id": "2222222222222222",
                "title": "Auto",
                "description": "Adapts to your needs",
                "mode_category": "MODE_CATEGORY_FLASH_LITE",
            },
        ]
        fresh = [
            *auto_only,
            {
                "id": "5555555555555555",
                "title": "Helium",
                "description": "Helium",
                "mode_category": "MODE_CATEGORY_FAST",
            },
        ]
        state = {
            "logged_in": True,
            "available_models": auto_only,
            "models_checked_at": time.time() - 120.0,
            "bl": "bl_test",
        }
        saved_holder: dict[str, dict[str, object]] = {"state": dict(state)}

        def _fake_load() -> dict[str, object]:
            return dict(saved_holder["state"])

        def _fake_save(st: dict[str, object]) -> None:
            saved_holder["state"] = dict(st)

        with (
            mock.patch.dict(
                os.environ,
                {"AGX_MODEL_REFRESH_TTL_SEC": "1800", "AGX_MODEL_INCOMPLETE_RETRY_SEC": "60"},
                clear=False,
            ),
            mock.patch.object(ga, "_state_flock", return_value=contextlib.nullcontext()),
            mock.patch.object(ga, "load_state", side_effect=_fake_load),
            mock.patch.object(ga, "save_state", side_effect=_fake_save),
            mock.patch.object(ga, "fetch_available_models", return_value=fresh) as m_fetch,
            mock.patch("mcp_relay_agent.refresh_installed_relay_assets", return_value=[]),
        ):
            st, changed = ga.maybe_auto_refresh_models(state, "cookie=1", ttl_sec=1800)
            self.assertTrue(changed)
            self.assertEqual([m["title"] for m in st["available_models"]], ["Auto", "Helium"])
            self.assertEqual(m_fetch.call_count, 1)

        fresh_state = {
            "logged_in": True,
            "available_models": auto_only,
            "models_checked_at": time.time() - 10.0,
            "bl": "bl_test",
        }
        # Complete catalog remains valid; Auto/Flash-Lite-only responses must not clobber richer cache.
        # (See separate incomplete-retry test for short retry behavior on rich vs sparse transitions.)
        with (
            mock.patch.dict(os.environ, {"AGX_MODEL_INCOMPLETE_RETRY_SEC": "60"}, clear=False),
            mock.patch.object(ga, "fetch_available_models", return_value=fresh) as m_fetch2,
        ):
            st2, changed2 = ga.maybe_auto_refresh_models(fresh_state, "cookie=1", ttl_sec=1800)
            self.assertFalse(changed2)
            self.assertEqual(m_fetch2.call_count, 0)
            self.assertEqual(st2["available_models"], auto_only)

    def test_incomplete_refresh_response_does_not_overwrite_richer_catalog(self) -> None:
        rich_models = [
            {
                "id": "1111111111111111",
                "title": "4 Hydrogen",
                "description": "Fast",
                "mode_category": "MODE_CATEGORY_FAST",
            },
            {
                "id": "3333333333333333",
                "title": "4 Neon",
                "description": "Pro",
                "mode_category": "MODE_CATEGORY_PRO",
            },
            {
                "id": "2222222222222222",
                "title": "Auto",
                "description": "Adaptive",
                "mode_category": "MODE_CATEGORY_AUTO",
            },
        ]
        auto_only = [
            {
                "id": "9999999999999999",
                "title": "Auto",
                "description": "Adapts to your needs",
                "mode_category": "MODE_CATEGORY_FLASH_LITE",
            },
        ]
        state = {
            "logged_in": True,
            "_model_refresh_live": True,
            "available_models": rich_models,
            "models_checked_at": time.time(),
            "bl": "bl_test",
        }
        saved_holder: dict[str, dict[str, object]] = {"state": ga._strip_transient_state_keys(state)}

        def _fake_load() -> dict[str, object]:
            d = dict(saved_holder["state"])
            d["_model_refresh_live"] = True
            return d

        def _fake_save(st: dict[str, object]) -> None:
            saved_holder["state"] = ga._strip_transient_state_keys(st)

        with (
            mock.patch.object(ga, "_state_flock", return_value=contextlib.nullcontext()),
            mock.patch.object(ga, "load_state", side_effect=_fake_load),
            mock.patch.object(ga, "save_state", side_effect=_fake_save),
            mock.patch.object(ga, "load_cookie", return_value="cookie=1"),
            mock.patch.object(ga, "fetch_available_models", return_value=auto_only) as m_fetch,
            mock.patch("mcp_relay_agent.refresh_installed_relay_assets") as m_refresh,
        ):
            st, changed = ga.maybe_auto_refresh_models(state, "cookie=1", force=True)
            self.assertFalse(changed)
            self.assertEqual(m_fetch.call_count, 1)
            self.assertEqual(m_refresh.call_count, 0)
            self.assertEqual(
                [m["title"] for m in saved_holder["state"]["available_models"]],
                ["4 Hydrogen", "4 Neon", "Auto"],
            )
            self.assertEqual(st["available_models"], rich_models)


if __name__ == "__main__":
    unittest.main()
