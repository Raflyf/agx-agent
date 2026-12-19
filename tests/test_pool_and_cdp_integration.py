from __future__ import annotations

import base64
import contextlib
import io
import json
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import account_pool as ap
import agx_cli as ga
import cdp_cookie as cdp
import chrome_cookie as cc
import mcp_relay_agent as mra
import mcp_server as ms
import vertex_gateway as vg


def _make_png_bytes(rgb: tuple[int, int, int] = (20, 140, 240)) -> bytes:
    w, h = 4, 4
    raw = b"".join(bytes([0, *rgb * w]) for _ in range(h))

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


PNG_BYTES = _make_png_bytes()
PNG_B64 = base64.b64encode(PNG_BYTES).decode("ascii")
PNG_DATA_URI = f"data:image/png;base64,{PNG_B64}"


def _plus_state(email: str = "plus@example.com", gaia_id: str = "1001") -> dict[str, Any]:
    return {
        "synced_at": "2026-12-15 10:00:00",
        "logged_in": True,
        "email": email,
        "gaia_id": gaia_id,
        "bl": "boq_gemini-web-uiserver_20261201.08_p0",
        "snlm0e": f"snlm0e_{gaia_id}",
        "graphql_xsrf": f"xsrf_{gaia_id}",
        "cookie_source": {"mode": "chrome", "browser": "chrome", "profile_id": "Default"},
        "last_conversation": {"conversationId": f"c_init_{gaia_id}"},
        "available_models": [
            {
                "id": "1111111111111111",
                "title": "4 Hydrogen",
                "description": "Fast everyday help",
                "mode_category": "MODE_CATEGORY_FAST",
            },
            {
                "id": "2222222222222222",
                "title": "Auto",
                "description": "Automatic routing",
                "mode_category": "MODE_CATEGORY_AUTO",
            },
        ],
    }


def _pro_state(email: str = "pro@example.com", gaia_id: str = "2002") -> dict[str, Any]:
    return {
        "synced_at": "2026-12-15 10:00:00",
        "logged_in": True,
        "email": email,
        "gaia_id": gaia_id,
        "bl": "boq_gemini-web-uiserver_20261201.08_p0",
        "snlm0e": f"snlm0e_{gaia_id}",
        "graphql_xsrf": f"xsrf_{gaia_id}",
        "cookie_source": {"mode": "cdp", "browser": "edge"},
        "last_conversation": {"conversationId": f"c_init_{gaia_id}"},
        "available_models": [
            {
                "id": "1111111111111111",
                "title": "4 Hydrogen",
                "description": "Fast everyday help",
                "mode_category": "MODE_CATEGORY_FAST",
            },
            {
                "id": "3333333333333333",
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


def _ultra_state(email: str = "ultra@example.com", gaia_id: str = "3003") -> dict[str, Any]:
    st = _pro_state(email=email, gaia_id=gaia_id)
    st["available_models"] = [
        *st["available_models"],
        {
            "id": "4444444444444444",
            "title": "4 Carbon",
            "description": "Ultra Deep Think",
            "mode_category": "MODE_CATEGORY_ULTRA",
        },
    ]
    return st


class _IsolatedAgxHomeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base_dir = Path(self._tmp.name).resolve()
        self._patches = [
            mock.patch.dict("os.environ", {"AGX_HOME": str(self.base_dir), "GEMINI_COOKIE": ""}, clear=False),
            mock.patch.object(ga, "BASE_DIR", self.base_dir),
            mock.patch.object(ga, "COOKIE_FILE", self.base_dir / "cookie.txt"),
            mock.patch.object(ga, "STATE_FILE", self.base_dir / "session_state.json"),
            mock.patch.object(ga, "STATE_LOCK_FILE", self.base_dir / ".session_state.lock"),
            mock.patch.object(ga, "ENV_FILE", self.base_dir / "session.env"),
            mock.patch.object(ga, "REPL_HISTORY_FILE", self.base_dir / "repl_history"),
        ]
        for p in self._patches:
            p.start()
        ap.invalidate_pool_cache()
        ga.invalidate_scotty_blob_cache()

    def tearDown(self) -> None:
        ap.invalidate_pool_cache()
        ga.invalidate_scotty_blob_cache()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()


class GatewayPoolRoutingAndFailoverTests(_IsolatedAgxHomeTestCase):
    def _start_live_gateway(self) -> tuple[vg.VertexThreadingHTTPServer, int, str]:
        cfg, _, _ = vg.ensure_gateway_config(host="127.0.0.1", port=18080)
        api_key = vg.get_primary_api_key(cfg)
        store = vg._LiveRuntimeStore(cfg)
        srv = vg.VertexThreadingHTTPServer(("127.0.0.1", 0), store)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv, int(srv.server_port), api_key

    def test_mixed_pool_models_health_cors_and_neon_xhigh_routing_to_pro(self) -> None:
        ap.upsert_account_slot(
            "plus-slot",
            "__Secure-1PSID=ck_plus; SAPISID=sap_plus",
            _plus_state(),
            make_active=True,
        )
        ap.upsert_account_slot(
            "pro-slot",
            "__Secure-1PSID=ck_pro; SAPISID=sap_pro",
            _pro_state(),
            make_active=False,
        )

        _, port, api_key = self._start_live_gateway()

        # 1) OPTIONS CORS header contains x-agx-account
        opt_req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", method="OPTIONS")
        with urllib.request.urlopen(opt_req, timeout=5) as opt_resp:
            allow_hdrs = (opt_resp.headers.get("Access-Control-Allow-Headers") or "").lower()
        self.assertIn("x-agx-account", allow_hdrs)

        # 2) /health exposes sanitized accountPool summary
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as h_resp:
            health_doc = json.loads(h_resp.read().decode("utf-8"))
        self.assertTrue(health_doc["loggedIn"])
        self.assertEqual(
            health_doc["accountPool"],
            {"enabled": True, "total": 2, "ready": 2, "cooling": 0, "active": "plus-slot"},
        )
        self.assertNotIn("plus@example.com", json.dumps(health_doc))
        self.assertNotIn("pro@example.com", json.dumps(health_doc))

        # 3) /v1/models and get_model expose merged Plus+Pro catalog even though Plus is active
        models_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        with urllib.request.urlopen(models_req, timeout=5) as m_resp:
            models_doc = json.loads(m_resp.read().decode("utf-8"))
        model_ids = {item["id"] for item in models_doc["data"]}
        self.assertIn("gemini-4-hydrogen", model_ids)
        self.assertIn("gemini-4-neon", model_ids)
        self.assertIn("gemini-4-neon-xhigh", model_ids)

        get_m_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/models/gemini-4-neon-xhigh",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        with urllib.request.urlopen(get_m_req, timeout=5) as gm_resp:
            gm_doc = json.loads(gm_resp.read().decode("utf-8"))
        self.assertEqual(gm_doc["id"], "gemini-4-neon-xhigh")

        # 4) Requesting gemini-4-neon-xhigh automatically skips active Plus slot and routes to Pro slot
        observed_turns: list[dict[str, Any]] = []

        def _fake_turn(prompt: str, state: dict[str, Any], cookie_str: str, **kwargs: Any) -> dict[str, Any]:
            observed_turns.append({
                "account": state.get("_account_name"),
                "email": state.get("email"),
                "cookie": cookie_str,
                "model": kwargs.get("model"),
                "mode_id": kwargs.get("mode_id"),
                "effort": kwargs.get("effort"),
            })
            snap = {"text": "Routed to Pro Neon!", "thoughts": [], "responseId": "r_pro_1", "phases": ["COMPLETED"]}
            if callable(kwargs.get("on_frame")):
                kwargs["on_frame"](snap, {})
            return {"ok": True, "http_status": "200", "summary": snap}

        with mock.patch.object(ga, "stream_gemini_turn", side_effect=_fake_turn):
            chat_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps({
                    "model": "gemini-4-neon-xhigh",
                    "messages": [{"role": "user", "content": "Solve invariant"}],
                }).encode("utf-8"),
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(chat_req, timeout=5) as c_resp:
                c_doc = json.loads(c_resp.read().decode("utf-8"))

            self.assertEqual(c_doc["choices"][0]["message"]["content"], "Routed to Pro Neon!")
            self.assertEqual(len(observed_turns), 1)
            self.assertEqual(observed_turns[0]["account"], "pro-slot")
            self.assertEqual(observed_turns[0]["mode_id"], "3333333333333333")
            self.assertEqual(observed_turns[0]["effort"], "high")
            # Active slot pointer and last_conversation must remain untouched
            self.assertEqual(ap.load_pool_config()["active"], "plus-slot")
            self.assertEqual(
                ap.get_account_slot("pro-slot").state.get("last_conversation"),
                {"conversationId": "c_init_2002"},
            )

            # 5) x-agx-account targeted routing: valid target vs incompatible target vs missing target
            pin_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps({
                    "model": "gemini-4-hydrogen",
                    "messages": [{"role": "user", "content": "Quick check"}],
                }).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "x-agx-account": "pro-slot",
                },
            )
            with urllib.request.urlopen(pin_req, timeout=5):
                pass
            self.assertEqual(observed_turns[-1]["account"], "pro-slot")

            bad_tier_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps({
                    "model": "gemini-4-neon-xhigh",
                    "messages": [{"role": "user", "content": "Should reject Plus"}],
                }).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "x-agx-account": "plus-slot",
                },
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                urllib.request.urlopen(bad_tier_req, timeout=5)
            self.assertEqual(ctx_400.exception.code, 400)
            ctx_400.exception.close()

            missing_acct_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps({
                    "model": "gemini-4-hydrogen",
                    "messages": [{"role": "user", "content": "Missing slot"}],
                }).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "x-agx-account": "ghost-slot",
                },
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_404:
                urllib.request.urlopen(missing_acct_req, timeout=5)
            self.assertEqual(ctx_404.exception.code, 404)
            ctx_404.exception.close()

    def test_429_cooldown_and_scotty_multimodal_reupload_failover_sync_and_streaming(self) -> None:
        ap.upsert_account_slot(
            "pro-1",
            "__Secure-1PSID=ck_p1; SAPISID=sap_p1",
            _pro_state(email="pro1@example.com", gaia_id="2101"),
            make_active=True,
        )
        ap.upsert_account_slot(
            "pro-2",
            "__Secure-1PSID=ck_p2; SAPISID=sap_p2",
            _pro_state(email="pro2@example.com", gaia_id="2102"),
            make_active=False,
        )

        _, port, api_key = self._start_live_gateway()
        scotty_uploads: list[tuple[str, str]] = []
        turn_attempts: list[tuple[str, str]] = []

        def _fake_scotty_blob(
            data: bytes,
            mime_type: str,
            state: dict[str, Any],
            cookie_str: str,
            **kwargs: Any,
        ) -> str:
            acct = str(state.get("_account_name") or "unknown")
            blob_id = f"scotty_blob_for_{acct}"
            scotty_uploads.append((acct, blob_id))
            return blob_id

        def _fake_turn(prompt: str, state: dict[str, Any], cookie_str: str, **kwargs: Any) -> dict[str, Any]:
            acct = str(state.get("_account_name") or "unknown")
            atts = kwargs.get("attachments") or []
            blob_used = atts[0]["blob"]["blobId"] if atts else ""
            turn_attempts.append((acct, blob_used))
            if acct == "pro-1":
                return {
                    "ok": False,
                    "http_status": "429",
                    "summary": {
                        "errors": [{"code": 1037, "message": "Quota exceeded for this model"}],
                        "text": "",
                        "thoughts": [],
                        "phases": ["FAILED"],
                    },
                }
            snap = {
                "text": f"Image analyzed on {acct} with {blob_used}",
                "thoughts": ["Inspecting image"],
                "responseId": "resp_fo_ok",
                "phase": "COMPLETED",
                "phases": ["COMPLETED"],
            }
            if callable(kwargs.get("on_frame")):
                kwargs["on_frame"](snap, {})
            return {"ok": True, "http_status": "200", "summary": snap}

        with (
            mock.patch.object(ga, "upload_scotty_blob", side_effect=_fake_scotty_blob),
            mock.patch.object(ga, "stream_gemini_turn", side_effect=_fake_turn),
        ):
            # 1) Streaming SSE request: pro-1 hits 429 before header commit -> cools pro-1, re-uploads Scotty on pro-2, streams 200!
            sse_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps({
                    "model": "gemini-4-neon-xhigh",
                    "stream": True,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "Describe screenshot"},
                                {"type": "image_url", "image_url": {"url": PNG_DATA_URI}},
                            ],
                        }
                    ],
                }).encode("utf-8"),
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(sse_req, timeout=5) as sse_resp:
                self.assertEqual(sse_resp.status, 200)
                raw_sse = sse_resp.read().decode("utf-8")

            self.assertIn("Image analyzed on pro-2 with scotty_blob_for_pro-2", raw_sse)
            self.assertIn("data: [DONE]", raw_sse)
            self.assertEqual(
                scotty_uploads,
                [("pro-1", "scotty_blob_for_pro-1"), ("pro-2", "scotty_blob_for_pro-2")],
            )
            self.assertEqual(
                turn_attempts,
                [("pro-1", "scotty_blob_for_pro-1"), ("pro-2", "scotty_blob_for_pro-2")],
            )

            # Verify pro-1 is now cooling in accounts.json & /health reflects cooling=1, ready=1
            self.assertTrue(ap.get_account_slot("pro-1").is_cooling())
            self.assertFalse(ap.get_account_slot("pro-2").is_cooling())
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as h_resp2:
                h_doc2 = json.loads(h_resp2.read().decode("utf-8"))
            self.assertEqual(h_doc2["accountPool"]["cooling"], 1)
            self.assertEqual(h_doc2["accountPool"]["ready"], 1)

            # 2) Subsequent Anthropic /v1/messages & Vertex :generateContent requests skip cooling pro-1 immediately
            turn_attempts.clear()
            anth_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/messages",
                data=json.dumps({
                    "model": "gemini-4-neon",
                    "max_tokens": 512,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "image",
                                    "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64},
                                },
                                {"type": "text", "text": "Check Anthropic multimodal"},
                            ],
                        }
                    ],
                }).encode("utf-8"),
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(anth_req, timeout=5) as anth_resp:
                anth_doc = json.loads(anth_resp.read().decode("utf-8"))
            self.assertEqual(turn_attempts, [("pro-2", "scotty_blob_for_pro-2")])
            self.assertIn("pro-2", anth_doc["content"][-1]["text"])

            # 3) Clear cooldown -> test OpenAI /v1/responses SSE & Vertex :streamGenerateContent?alt=sse pre-commit failover
            ap.clear_all_account_cooldowns()
            turn_attempts.clear()
            resp_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/responses",
                data=json.dumps({
                    "model": "gemini-4-neon-xhigh",
                    "stream": True,
                    "input": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "Responses failover"},
                                {"type": "input_image", "image_url": PNG_DATA_URI},
                            ],
                        }
                    ],
                }).encode("utf-8"),
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(resp_req, timeout=5) as r_sse:
                raw_r_sse = r_sse.read().decode("utf-8")
            self.assertIn("response.completed", raw_r_sse)
            self.assertEqual(
                turn_attempts,
                [("pro-1", "scotty_blob_for_pro-1"), ("pro-2", "scotty_blob_for_pro-2")],
            )

            ap.clear_all_account_cooldowns()
            turn_attempts.clear()
            vtx_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1beta/models/gemini-4-neon-xhigh:streamGenerateContent?alt=sse",
                data=json.dumps({
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {"text": "Vertex stream failover"},
                                {"inlineData": {"mimeType": "image/png", "data": PNG_B64}},
                            ],
                        }
                    ]
                }).encode("utf-8"),
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(vtx_req, timeout=5) as v_sse:
                raw_v_sse = v_sse.read().decode("utf-8")
            self.assertIn("scotty_blob_for_pro-2", raw_v_sse)
            self.assertEqual(
                turn_attempts,
                [("pro-1", "scotty_blob_for_pro-1"), ("pro-2", "scotty_blob_for_pro-2")],
            )

    def test_single_account_gateway_exposes_downgrade_notice_header(self) -> None:
        state = _plus_state(email="single@example.com", gaia_id="4040")
        state["models_checked_at"] = time.time()
        ga.write_secret_file(self.base_dir / "cookie.txt", "__Secure-1PSID=root_ck; SAPISID=root_sap\n")
        ga.write_secret_file(
            self.base_dir / "session_state.json",
            json.dumps(state, ensure_ascii=False),
        )
        _, port, api_key = self._start_live_gateway()
        observed: dict[str, Any] = {}

        def _fake_turn(prompt: str, st: dict[str, Any], cookie_str: str, **kwargs: Any) -> dict[str, Any]:
            observed.update(kwargs)
            snap = {"text": "Downgraded reply", "thoughts": [], "responseId": "r_dg_1", "phases": ["COMPLETED"]}
            if callable(kwargs.get("on_frame")):
                kwargs["on_frame"](snap, {})
            return {"ok": True, "http_status": "200", "summary": snap}

        with (
            mock.patch.object(ga, "_load_user_cfg", return_value={}),
            mock.patch.object(ga, "fetch_available_models", return_value=[]),
            mock.patch.object(ga, "stream_gemini_turn", side_effect=_fake_turn),
        ):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps({
                    "model": "carbon",
                    "messages": [{"role": "user", "content": "Use unavailable premium model"}],
                }).encode("utf-8"),
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                doc = json.loads(resp.read().decode("utf-8"))
                notice_hdr = urllib.parse.unquote(resp.headers.get("X-Agx-Routing-Notices") or "")

        self.assertEqual(doc["choices"][0]["message"]["content"], "Downgraded reply")
        self.assertEqual(observed.get("mode_id"), "1111111111111111")
        self.assertIn("carbon", notice_hdr)
        self.assertIn("4 Hydrogen", notice_hdr)


class CliCdpTuiMcpIntegrationTests(_IsolatedAgxHomeTestCase):
    def test_account_cli_commands_and_root_adoption(self) -> None:
        # Pre-existing root single-account login must be losslessly adopted before adding 2nd account
        ga.write_secret_file(self.base_dir / "cookie.txt", "__Secure-1PSID=root_ck; SAPISID=root_sap\n")
        ga.write_secret_file(
            self.base_dir / "session_state.json",
            json.dumps(_plus_state(email="root.user@example.com", gaia_id="9001"), ensure_ascii=False),
        )

        new_cf = self.base_dir / "incoming_pro_cookie.txt"
        new_cf.write_text("__Secure-1PSID=pro_ck; SAPISID=pro_sap\n", encoding="utf-8")

        def _fake_perform_sync(**kwargs: Any) -> dict[str, Any]:
            st = _pro_state(email="pro.team@example.com", gaia_id="9002")
            sf = kwargs.get("state_file")
            if sf is not None:
                ga.write_secret_file(Path(sf), json.dumps(st, ensure_ascii=False))
            return st

        with mock.patch.object(ga, "perform_sync", side_effect=_fake_perform_sync):
            buf_add = io.StringIO()
            with contextlib.redirect_stdout(buf_add):
                rc_add = ga.main(["--color", "never", "account", "add", "pro-team", "--cookie-file", str(new_cf)])
            self.assertEqual(rc_add, 0)

        buf_list = io.StringIO()
        with contextlib.redirect_stdout(buf_list):
            rc_list = ga.main(["--color", "never", "account", "list", "--json"])
        self.assertEqual(rc_list, 0)
        list_doc = json.loads(buf_list.getvalue())
        self.assertTrue(list_doc["pool_enabled"])
        self.assertEqual(list_doc["total"], 2)
        names = [a["name"] for a in list_doc["accounts"]]
        self.assertIn("root.user@example.com", names)
        self.assertIn("pro-team", names)
        # Emails in --json are masked by default
        for a in list_doc["accounts"]:
            self.assertNotEqual(a["email"], "pro.team@example.com")

        # `agx account use`, `disable`, `enable`, `clear-cooldown`, `remove`
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ga.main(["account", "use", "pro-team"]), 0)
            self.assertEqual(ap.load_pool_config()["active"], "pro-team")
            ap.record_account_failure("pro-team", "429", cooldown_seconds=120)
            self.assertTrue(ap.get_account_slot("pro-team").is_cooling())
            self.assertEqual(ga.main(["accounts", "clear-cooldown", "pro-team"]), 0)
            self.assertFalse(ap.get_account_slot("pro-team").is_cooling())
            self.assertEqual(ga.main(["account", "disable", "pro-team"]), 0)
            self.assertFalse(ap.get_account_slot("pro-team").enabled)
            self.assertEqual(ga.main(["account", "enable", "pro-team"]), 0)
            self.assertTrue(ap.get_account_slot("pro-team").enabled)

        # CLI `agx chat -m neon --output-format json` routes to pro-team cleanly
        with mock.patch.object(
            ga,
            "stream_gemini_turn",
            return_value={
                "ok": True,
                "http_status": "200",
                "channel": "http",
                "elapsed": 0.2,
                "summary": {
                    "text": "CLI pooled answer",
                    "display_text": "CLI pooled answer",
                    "conversationId": "c_cli_1",
                    "requestId": "req_1",
                    "responseId": "resp_1",
                    "modelAttributionName": "4 Neon",
                },
            },
        ) as mocked_turn:
            out_chat = io.StringIO()
            with contextlib.redirect_stdout(out_chat):
                rc_chat = ga.main(["chat", "-m", "neon", "--output-format", "json", "Hello pool"])
            self.assertEqual(rc_chat, 0)
            chat_json = json.loads(out_chat.getvalue())
            self.assertTrue(chat_json["ok"])
            self.assertEqual(chat_json["text"], "CLI pooled answer")
            called_state = mocked_turn.call_args.args[1]
            self.assertEqual(called_state.get("_account_name"), "pro-team")

    def test_login_cdp_flags_windows_guidance_and_smart_auto_refresh_dispatch(self) -> None:
        parser = ga.build_parser()
        parsed_cdp = parser.parse_args(["login", "--cdp", "--browser", "browseros"])
        self.assertTrue(parsed_cdp.cdp)
        self.assertFalse(parsed_cdp.cdp_login)
        self.assertEqual(parsed_cdp.browser, "browseros")

        parsed_cdp_login = parser.parse_args(["login", "--cdp-login"])
        self.assertTrue(parsed_cdp_login.cdp_login)

        for sub_argv in (
            ["chat", "-a", "pro-1", "hi"],
            ["status", "-a", "pro-1"],
            ["models", "--account", "pro-1"],
            ["sync", "-a", "pro-1"],
            ["tui", "-a", "pro-1"],
            ["repl", "--account", "pro-1"],
        ):
            ns = parser.parse_args(sub_argv)
            self.assertEqual(ns.account, "pro-1")

        # Windows zero-arg `agx login` when has_cdp_profile() is True -> auto headless refresh_from_cdp
        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.object(cdp, "has_cdp_profile", return_value=True),
            mock.patch.object(
                cdp,
                "refresh_from_cdp",
                return_value=(True, "__Secure-1PSID=win_ck; SAPISID=win_sap", {"logged_in": True}),
            ) as m_win_ref,
        ):
            with contextlib.redirect_stdout(io.StringIO()):
                rc_win_ok = ga.main(["login"])
            self.assertEqual(rc_win_ok, 0)
            m_win_ref.assert_called_once()

        # Windows zero-arg `agx login --no-wait` when has_cdp_profile() is False -> guides `--cdp-login`
        out_win_guide = io.StringIO()
        err_win_guide = io.StringIO()
        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.object(cdp, "has_cdp_profile", return_value=False),
            mock.patch.object(ga, "read_raw_cookie_source", return_value=None),
            contextlib.redirect_stdout(out_win_guide),
            contextlib.redirect_stderr(err_win_guide),
        ):
            rc_win_no_prof = ga.main(["--color", "never", "login", "--no-wait"])
        self.assertEqual(rc_win_no_prof, 1)
        self.assertIn("--cdp-login", out_win_guide.getvalue() + err_win_guide.getvalue())

        # `_try_auto_refresh_session` smart dispatch: mode=="cdp" prioritizes CDP; mode=="chrome" tries Chrome -> CDP
        call_order: list[str] = []

        def _chrome_miss(st: dict[str, Any], **kw: Any) -> tuple[bool, str, dict[str, Any]]:
            call_order.append("chrome")
            return False, "", {}

        def _cdp_hit(st: dict[str, Any], **kw: Any) -> tuple[bool, str, dict[str, Any]]:
            call_order.append("cdp")
            return True, "__Secure-1PSID=cdp_new; SAPISID=sap_new", {"logged_in": True, "email": "u@example.com"}

        with (
            mock.patch.object(cc, "try_auto_refresh_from_chrome", side_effect=_chrome_miss),
            mock.patch.object(cdp, "try_auto_refresh_from_cdp", side_effect=_cdp_hit),
        ):
            call_order.clear()
            ok1, ck1, _ = ga._try_auto_refresh_session({"cookie_source": {"mode": "cdp"}, "email": "u@example.com"})
            self.assertTrue(ok1)
            self.assertIn("cdp_new", ck1)
            self.assertEqual(call_order, ["cdp"])

            call_order.clear()
            ok2, ck2, _ = ga._try_auto_refresh_session({"cookie_source": {"mode": "chrome"}, "email": "u@example.com"})
            self.assertTrue(ok2)
            self.assertIn("cdp_new", ck2)
            self.assertEqual(call_order, ["chrome", "cdp"])

    def test_mcp_relay_presets_mcp_auth_status_worker_and_tui_account_slash(self) -> None:
        ap.upsert_account_slot(
            "plus-main",
            "__Secure-1PSID=ck_plus; SAPISID=sap_plus",
            _plus_state(email="plus@example.com", gaia_id="5101"),
            make_active=True,
        )
        ap.upsert_account_slot(
            "ultra-backup",
            "__Secure-1PSID=ck_ultra; SAPISID=sap_ultra",
            _ultra_state(email="ultra@example.com", gaia_id="5103"),
            make_active=False,
        )

        # 1) mcp_relay_agent merges pool models so `/gemini-web-carbon` and `/gemini-web-neon` are generated!
        presets = mra.build_account_relay_presets()
        slugs = [p["slug"] for p in presets]
        self.assertIn("carbon", slugs)
        self.assertIn("neon", slugs)
        self.assertIn("hydrogen", slugs)

        # 2) mcp_server._tool_auth_status exposes account_pool summary and merged models
        status_res = ms._tool_auth_status({})
        self.assertTrue(status_res["logged_in"])
        self.assertTrue(status_res["account_pool"]["enabled"])
        self.assertEqual(status_res["account_pool"]["total"], 2)
        self.assertEqual(status_res["account_pool"]["ready"], 2)
        mcp_model_displays = {m["display"] for m in status_res["available_models"]}
        self.assertIn("4 Carbon", mcp_model_displays)
        self.assertIn("4 Neon", mcp_model_displays)

        # 3) mcp_server detached worker routes `model="carbon"` to ultra-backup slot automatically
        routed_mcp_accounts: list[str] = []

        def _fake_mcp_turn(prompt: str, state: dict[str, Any], cookie_str: str, **kw: Any) -> dict[str, Any]:
            routed_mcp_accounts.append(str(state.get("_account_name") or ""))
            return {
                "ok": True,
                "http_status": "200",
                "elapsed": 0.1,
                "summary": {
                    "text": "Ultra Deep Think reply",
                    "display_text": "Ultra Deep Think reply",
                    "conversationId": "c_mcp_ultra",
                    "requestId": "rq_u",
                    "responseId": "rs_u",
                    "modelAttributionName": "4 Carbon",
                },
            }

        task_id = "gt_1765800000_abcd1234"
        w_tok = "tok_test_pool"
        with ms._task_flock(task_id):
            ms._write_task_unlocked(
                task_id,
                {
                    "task_id": task_id,
                    "status": "running",
                    "worker_token": w_tok,
                    "conversation_id": "",
                    "parent_request_id": "",
                    "parent_response_id": "",
                    "pending_request": {"prompt": "Deep audit", "model": "carbon", "effort": "high", "timeout": 60},
                },
            )
        with mock.patch.object(ga, "stream_gemini_turn", side_effect=_fake_mcp_turn):
            rc_w = ms.run_detached_worker(task_id, w_tok)
        self.assertEqual(rc_w, 0)
        self.assertEqual(routed_mcp_accounts, ["ultra-backup"])

        # 4) TUI `/account` slash command switching (when optional prompt_toolkit is installed)
        import argparse
        import importlib.util

        if importlib.util.find_spec("prompt_toolkit") is not None:
            from prompt_toolkit.input import create_pipe_input
            from prompt_toolkit.output import DummyOutput
            import tui_app

            tui_ns = argparse.Namespace(
                model=None,
                mode_id=None,
                effort=None,
                mode=None,
                feature_mode=None,
                routing_variant_id=None,
                think="expanded",
                markdown="auto",
                timeout=60,
                allow_unauth=False,
                conversation_id=None,
                parent_request_id=None,
                parent_response_id=None,
                cont=False,
                account=None,
            )
            with create_pipe_input() as pipe_in:
                app = tui_app.GeminiTuiApp(
                    tui_ns,
                    ga._decorate_slot_state(ap.get_account_slot("plus-main")),
                    "__Secure-1PSID=ck_plus; SAPISID=sap_plus",
                    pt_input=pipe_in,
                    pt_output=DummyOutput(),
                )
                self.assertEqual(app.bound_account, "")
                self.assertTrue(app.handle_slash_command("/account list"))
                self.assertTrue(app.handle_slash_command("/account ultra-backup"))
                self.assertEqual(app.bound_account, "ultra-backup")
                self.assertTrue(app.handle_slash_command("/account auto"))
                self.assertEqual(app.bound_account, "")

    def test_refresh_installed_relay_assets_only_updates_installed_hosts(self) -> None:
        state = _pro_state(email="refresh@example.com", gaia_id="6060")
        fake_home = self.base_dir / "fakehome"
        fake_home.mkdir(parents=True, exist_ok=True)
        xdg_root = self.base_dir / "xdg"
        codex_home = self.base_dir / "codexhome"
        with (
            mock.patch.object(mra.Path, "home", return_value=fake_home),
            mock.patch.dict(
                "os.environ",
                {"XDG_CONFIG_HOME": str(xdg_root), "CODEX_HOME": str(codex_home)},
                clear=False,
            ),
        ):
            self.assertEqual(mra.refresh_installed_relay_assets(state), [])
            self.assertFalse((fake_home / ".claude").exists())
            self.assertFalse((fake_home / ".gemini").exists())
            self.assertFalse((fake_home / ".cursor").exists())

            c_cmds = fake_home / ".claude" / "commands"
            c_cmds.mkdir(parents=True, exist_ok=True)
            (c_cmds / "gemini-web.md").write_text("# old picker\n", encoding="utf-8")
            (c_cmds / "gemini-web-stale-model.md").write_text("# stale\nCall agx_mcp_model here\n", encoding="utf-8")
            (c_cmds / "gemini-web-user-handwritten.md").write_text("# my own command\n", encoding="utf-8")

            self.assertEqual(mra.refresh_installed_relay_assets(state), ["Claude Code"])
            self.assertFalse((c_cmds / "gemini-web-stale-model.md").exists())
            self.assertTrue((c_cmds / "gemini-web-user-handwritten.md").is_file())
            self.assertTrue((c_cmds / "gemini-web-neon.md").is_file())
            self.assertTrue((c_cmds / "gemini-web-neon-swarm-host-orchestrator.md").is_file())
            effort_cmd = (c_cmds / "gemini-web-effort.md").read_text(encoding="utf-8")
            self.assertIn("auto/low/medium/high", effort_cmd)
            self.assertNotIn("extra-high", effort_cmd)
            self.assertIn("routing_notices", effort_cmd)
            self.assertFalse((fake_home / ".claude" / "settings.json").exists())
            self.assertFalse((fake_home / ".claude" / "hooks" / "agx_gemini_web_hook.py").exists())
            self.assertFalse((fake_home / ".gemini").exists())
            self.assertFalse((fake_home / ".cursor").exists())
            self.assertFalse((xdg_root / "opencode").exists())
            self.assertFalse((codex_home / "prompts").exists())

    def test_refresh_installed_relay_assets_updates_opencode_plugin_and_commands(self) -> None:
        state = _pro_state(email="refresh-oc@example.com", gaia_id="6061")
        fake_home = self.base_dir / "fakehome_oc"
        fake_home.mkdir(parents=True, exist_ok=True)
        xdg_root = self.base_dir / "xdg_oc"
        oc_dir = xdg_root / "opencode"
        (oc_dir / "commands").mkdir(parents=True, exist_ok=True)
        (oc_dir / "plugins").mkdir(parents=True, exist_ok=True)
        (oc_dir / "commands" / "gemini-web-neon.md").write_text("# stale\n", encoding="utf-8")
        (oc_dir / "plugins" / "agx-relay.ts").write_text("// stale\n", encoding="utf-8")
        with (
            mock.patch.object(mra.Path, "home", return_value=fake_home),
            mock.patch.dict(
                "os.environ",
                {"XDG_CONFIG_HOME": str(xdg_root), "CODEX_HOME": str(fake_home / "codex")},
                clear=False,
            ),
        ):
            updated = mra.refresh_installed_relay_assets(state)
            self.assertEqual(updated, ["OpenCode"])
            plugin = (oc_dir / "plugins" / "agx-relay.ts").read_text(encoding="utf-8")
            cmd = (oc_dir / "commands" / "gemini-web-neon.md").read_text(encoding="utf-8")
            self.assertIn("agx_swarm_mode", plugin)
            self.assertIn("swarm mode", plugin.lower())
            self.assertIn("agx_swarm_mode", cmd)
            self.assertIn("gemini_web", cmd)

    def test_refresh_installed_relay_assets_updates_cursor_codex_gemini_and_roo(self) -> None:
        state = _pro_state(email="refresh-more@example.com", gaia_id="6062")
        fake_home = self.base_dir / "fakehome_more"
        fake_home.mkdir(parents=True, exist_ok=True)
        xdg_root = self.base_dir / "xdg_more"
        codex_home = self.base_dir / "codexhome_more"
        for d in (
            fake_home / ".cursor" / "commands",
            codex_home / "prompts",
            fake_home / ".gemini" / "commands",
            fake_home / ".roo" / "commands",
        ):
            d.mkdir(parents=True, exist_ok=True)
        (fake_home / ".cursor" / "commands" / "gemini-web-auto.md").write_text("# old\nagx_mcp_model\n", encoding="utf-8")
        (codex_home / "prompts" / "gemini-web-auto.md").write_text("# old\nagx_mcp_model\n", encoding="utf-8")
        (fake_home / ".gemini" / "settings.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        (fake_home / ".gemini" / "commands" / "gemini-web-old-swarm.toml").write_text("# agx-swarm-command\ndescription = \"old\"\nprompt = \"old\"\n", encoding="utf-8")
        (fake_home / ".roo" / "commands" / "gemini-web-old-swarm.md").write_text("# old\nagx_swarm_mode\n", encoding="utf-8")
        (fake_home / ".roo" / "mcp_settings.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        with (
            mock.patch.object(mra.Path, "home", return_value=fake_home),
            mock.patch.dict(
                "os.environ",
                {"XDG_CONFIG_HOME": str(xdg_root), "CODEX_HOME": str(codex_home)},
                clear=False,
            ),
        ):
            updated = mra.refresh_installed_relay_assets(state)
        self.assertIn("Cursor", updated)
        self.assertIn("Codex CLI", updated)
        self.assertIn("Gemini CLI", updated)
        self.assertIn("Roo Code", updated)
        self.assertTrue((fake_home / ".cursor" / "commands" / "gemini-web-neon-swarm-host-orchestrator.md").is_file())
        self.assertTrue((codex_home / "prompts" / "gemini-web-neon-swarm-gemini-web-orchestrator.md").is_file())
        self.assertIn(
            "agx_swarm_mode",
            (fake_home / ".gemini" / "commands" / "gemini-web-neon-swarm-host-orchestrator.toml").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "agx_swarm_mode",
            (fake_home / ".roo" / "commands" / "gemini-web-neon-swarm-host-orchestrator.md").read_text(encoding="utf-8"),
        )
        self.assertIn("agx", json.loads((fake_home / ".roo" / "mcp_settings.json").read_text(encoding="utf-8"))["mcpServers"])

    def test_cli_version_flag_and_posix_zombie_pid_detection(self) -> None:
        # 1) `agx --version` and `agx -V` route through `ga.main(...)` cleanly and exit 0
        for flag in ("--version", "-V"):
            ver_buf = io.StringIO()
            with contextlib.redirect_stdout(ver_buf):
                with self.assertRaises(SystemExit) as ver_exit:
                    ga.main([flag])
            self.assertEqual(ver_exit.exception.code, 0)
            self.assertIn(ga.AGX_VERSION, ver_buf.getvalue())

        # 2) Linux `/proc/<pid>/status` zombie State: Z must return False (not alive), while State: S reads cmdline without `ps`
        orig_read_text = Path.read_text
        orig_read_bytes = Path.read_bytes
        orig_is_dir = Path.is_dir

        fake_proc_state = {"status": "Name:\tpython3\nState:\tZ (zombie)\nPid:\t4242\n", "cmdline": b""}

        def _patched_is_dir(p: Path) -> bool:
            if p.as_posix() == "/proc":
                return True
            return orig_is_dir(p)

        def _patched_read_text(p: Path, *a: Any, **kw: Any) -> str:
            if p.as_posix() == "/proc/4242/status":
                return fake_proc_state["status"]
            return orig_read_text(p, *a, **kw)

        def _patched_read_bytes(p: Path) -> bytes:
            if p.as_posix() == "/proc/4242/cmdline":
                return fake_proc_state["cmdline"]
            return orig_read_bytes(p)

        with (
            mock.patch.object(sys, "platform", "linux"),
            mock.patch("os.waitpid", side_effect=ChildProcessError, create=True),
            mock.patch("os.kill", return_value=None),
            mock.patch.object(Path, "is_dir", _patched_is_dir),
            mock.patch.object(Path, "read_text", _patched_read_text),
            mock.patch.object(Path, "read_bytes", _patched_read_bytes),
            mock.patch.object(subprocess, "run", side_effect=AssertionError("Should not invoke ps on Linux /proc")),
        ):
            self.assertEqual(ga.inspect_posix_pid(4242), (False, None))
            self.assertFalse(vg._is_pid_alive(4242))

            fake_proc_state["status"] = "Name:\tpython3\nState:\tS (sleeping)\nPid:\t4242\n"
            fake_proc_state["cmdline"] = b"python3\x00/repo/bin/agx\x00gateway\x00start\x00--port\x0018080\x00"
            alive, cmd = ga.inspect_posix_pid(4242)
            self.assertTrue(alive)
            self.assertIn("gateway start", cmd or "")
            self.assertTrue(vg._is_gateway_pid(4242))

        # 3) macOS / BSD fallback filters `Z+` zombie state via `ps -o state=,command=`
        fake_ps_res = subprocess.CompletedProcess(args=["ps"], returncode=0, stdout="Z+   (python3)\n", stderr="")
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch("os.waitpid", side_effect=ChildProcessError, create=True),
            mock.patch("os.kill", return_value=None),
            mock.patch.object(subprocess, "run", return_value=fake_ps_res),
        ):
            self.assertEqual(ga.inspect_posix_pid(5353), (False, None))

    def test_win32_cp936_cp1252_utf8_stdio_reconfigure_and_binary_file_integrity(self) -> None:
        import model_bridge as mb

        for legacy_enc in ("cp936", "cp1252"):
            raw_buf = io.BytesIO()
            wrapped = io.TextIOWrapper(raw_buf, encoding=legacy_enc, errors="strict")
            with (
                mock.patch.object(sys, "platform", "win32"),
                mock.patch.object(sys, "stdout", wrapped),
            ):
                ga._configure_win32_utf8_stdio()
                print("✓ ✦ ❯ ⊘ 中文 Unicode 测试", file=sys.stdout, flush=True)
            self.assertEqual(wrapped.encoding.lower().replace("-", ""), "utf8")
            self.assertIn("✓ ✦ ❯ ⊘ 中文 Unicode 测试", raw_buf.getvalue().decode("utf-8"))

        # Verify CRLF backup & PNG header bytes are never corrupted by Windows O_TEXT
        crlf_cfg = self.base_dir / "user.toml"
        orig_raw = b"key = 'val'\r\nheader = '\x89PNG\r\n\x1a\n'\r\n"
        crlf_cfg.write_bytes(orig_raw)
        bak = mb._backup_file_0600(crlf_cfg)
        self.assertIsNotNone(bak)
        assert bak is not None
        self.assertEqual(bak.read_bytes(), orig_raw)


if __name__ == "__main__":
    unittest.main()
