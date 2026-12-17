from __future__ import annotations

import argparse
import base64
import json
import struct
import sys
import tempfile
import threading
import unittest
import urllib.request
import zlib
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import agx_cli as ga
import interactive_support as isup
import model_bridge as mb
import vertex_gateway as vg


def _make_png_bytes(w: int = 8, h: int = 8, rgb: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    rows = [bytes([0, *rgb * w]) for _ in range(h)]
    raw = b"".join(rows)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


PNG_BYTES = _make_png_bytes()
PNG_B64 = base64.b64encode(PNG_BYTES).decode("ascii")
PNG_DATA_URI = f"data:image/png;base64,{PNG_B64}"
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
PDF_B64 = base64.b64encode(PDF_BYTES).decode("ascii")
PDF_DATA_URI = f"data:application/pdf;base64,{PDF_B64}"


class MultimodalProtocolCompileTests(unittest.TestCase):
    def test_issue7_omp_openai_chat_image_url_dict_and_str(self) -> None:
        body = {
            "model": "gemini-4-neon",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Inspect this screenshot:"},
                        {"type": "image_url", "image_url": {"url": PNG_DATA_URI, "detail": "high"}},
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "content": [
                        {"type": "text", "text": "Captured second view"},
                        {"type": "image_url", "image_url": PNG_DATA_URI},
                    ],
                },
            ],
        }
        plan = mb.compile_openai_chat_to_prompt(body)
        self.assertEqual(len(plan["media_items"]), 2)
        self.assertEqual(plan["media_items"][0]["mime_type"], "image/png")
        self.assertEqual(plan["media_items"][0]["data"], PNG_BYTES)
        self.assertIn("[Attached Image #1: image_1.png]", plan["prompt"])
        self.assertIn("[Attached Image #2: image_2.png]", plan["prompt"])

    def test_openai_responses_input_image_and_multimodal_function_call_output(self) -> None:
        body = {
            "model": "gemini-4-carbon",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Compare with tool output"},
                        {"type": "input_image", "image_url": PNG_DATA_URI},
                    ],
                },
                {
                    "type": "function_call",
                    "call_id": "call_view",
                    "name": "view_image",
                    "arguments": '{"path":"a.png"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_view",
                    "output": [
                        {"type": "input_text", "text": "Loaded image"},
                        {"type": "input_image", "image_url": PNG_DATA_URI},
                    ],
                },
            ],
        }
        plan = mb.compile_openai_responses_to_prompt(body)
        self.assertEqual(len(plan["media_items"]), 2)
        self.assertNotIn(PNG_B64[:32], plan["prompt"])
        self.assertIn("[Attached Image #1: image_1.png]", plan["prompt"])
        self.assertIn("[Attached Image #2: image_2.png]", plan["prompt"])

    def test_openai_file_pdf_and_text_and_unpadded_urlsafe_b64(self) -> None:
        urlsafe_unpadded = base64.urlsafe_b64encode(PNG_BYTES).decode("ascii").rstrip("=")
        txt_uri = "data:text/plain;base64," + base64.b64encode(b"hello world").decode("ascii")
        body = {
            "model": "gemini-auto",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": urlsafe_unpadded}},
                        {"type": "file", "file": {"filename": "spec.pdf", "file_data": PDF_DATA_URI}},
                        {"type": "file", "file": {"filename": "note.txt", "file_data": txt_uri}},
                    ],
                }
            ],
        }
        plan = mb.compile_openai_chat_to_prompt(body)
        self.assertEqual(len(plan["media_items"]), 2)
        self.assertEqual(plan["media_items"][0]["mime_type"], "image/png")
        self.assertEqual(plan["media_items"][1]["mime_type"], "application/pdf")
        self.assertEqual(plan["media_items"][1]["filename"], "spec.pdf")
        self.assertIn("[Attached Document #2: spec.pdf]", plan["prompt"])
        self.assertIn("[Attached File: note.txt]\nhello world", plan["prompt"])

    def test_anthropic_image_pdf_and_tool_result_nested_image(self) -> None:
        body = {
            "model": "claude-sonnet-4-5",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64}},
                        {"type": "document", "title": "manual.pdf", "source": {"type": "base64", "media_type": "application/pdf", "data": PDF_B64}},
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_1",
                            "content": [
                                {"type": "text", "text": "Screenshot taken"},
                                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64}},
                            ],
                        },
                    ],
                }
            ],
        }
        plan = mb.compile_anthropic_messages_to_prompt(body)
        self.assertEqual(len(plan["media_items"]), 3)
        self.assertEqual([m["mime_type"] for m in plan["media_items"]], ["image/png", "application/pdf", "image/png"])
        self.assertIn("[Attached Document #2: manual.pdf]", plan["prompt"])
        self.assertIn("[Attached Image #3: image_3.png]", plan["prompt"])

    def test_vertex_inline_data_file_data_and_function_response_parts(self) -> None:
        body = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": "Read image and doc"},
                        {"inlineData": {"mimeType": "image/png", "data": PNG_B64}},
                        {"fileData": {"mimeType": "application/pdf", "fileUri": PDF_DATA_URI}},
                        {
                            "functionResponse": {
                                "name": "capture",
                                "response": {"ok": True},
                                "parts": [{"inlineData": {"data": PNG_B64}}],
                            }
                        },
                    ],
                }
            ]
        }
        prompt, media = vg.vertex_contents_to_prompt_and_media(body)
        self.assertEqual(len(media), 3)
        self.assertEqual([m["mime_type"] for m in media], ["image/png", "application/pdf", "image/png"])
        self.assertIn("[Attached Image #3: image_3.png]", prompt)

    def test_defer_remote_fetch_for_count_tokens_and_ssrf_guard(self) -> None:
        body = {
            "model": "claude-opus-4-6",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Count tokens without fetching"},
                        {"type": "image", "source": {"type": "url", "url": "https://example.com/demo.png"}},
                    ],
                }
            ],
        }
        with mock.patch.object(ga, "fetch_https_media", side_effect=AssertionError("Should not fetch during count_tokens")):
            plan = mb.compile_anthropic_messages_to_prompt(body, defer_remote_fetch=True)
        self.assertEqual(len(plan["media_items"]), 1)
        self.assertEqual(plan["media_items"][0]["deferred_url"], "https://example.com/demo.png")
        toks = vg.estimate_prompt_and_media_tokens(plan["prompt"], plan["media_items"])
        self.assertGreaterEqual(toks, vg.TOKENS_PER_MEDIA_ATTACHMENT)

        # SSRF 防护：拒绝回环/私网 IP
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
            with self.assertRaisesRegex(ValueError, "Refusing non-public"):
                ga._resolve_public_https_ip("evil.local", 443)

    def test_scotty_blob_cache_account_isolation_and_graphql_attachments(self) -> None:
        ga.invalidate_scotty_blob_cache()
        calls: list[str] = []

        def _fake_curl(url: str, **kwargs: object) -> tuple[str, str, str]:
            calls.append(url)
            if url.endswith("/upload/"):
                return "200", url, "HTTP/2 200\r\nx-goog-upload-url: https://push.clients6.google.com/upload/sess_1\r\n\r\n"
            return "200", url, "HTTP/2 200\r\nx-goog-upload-status: final\r\n\r\n/contrib_service/ttl_1d/blob_abc"

        st_a = {"gaia_id": "acct_A", "logged_in": True}
        st_b = {"gaia_id": "acct_B", "logged_in": True}
        with mock.patch.object(ga, "run_curl_request", side_effect=_fake_curl):
            b1 = ga.upload_scotty_blob(PNG_BYTES, "image/png", st_a, "SID=1")
            b2 = ga.upload_scotty_blob(PNG_BYTES, "image/png", st_a, "SID=1")
            self.assertEqual(b1, "/contrib_service/ttl_1d/blob_abc")
            self.assertEqual(b1, b2)
            self.assertEqual(len(calls), 2)  # 第二次同账号同图命中 SHA-256 缓存，0 网络请求

            # 切换账号必须隔离缓存，重新上传
            _ = ga.upload_scotty_blob(PNG_BYTES, "image/png", st_b, "SID=2")
            self.assertEqual(len(calls), 4)

        args = argparse.Namespace(
            model="hydrogen",
            mode_id=None,
            effort="low",
            feature_mode="chat",
            routing_variant_id=None,
            dm=False,
            cont=False,
            conversation_id=None,
            parent_request_id=None,
            parent_response_id=None,
        )
        atts = [{"name": "test.png", "blob": {"fileType": "FILE_TYPE_IMAGE", "mimeType": "image/png", "blobId": b1}}]
        req_obj, variables, _ = ga.build_graphql_payloads("Describe", "turn-1", args, st_a, attachments=atts)
        self.assertEqual(req_obj["query"]["attachments"], atts)
        self.assertEqual(variables["input"]["request"]["query"]["attachments"], atts)

    def test_at_file_image_and_pdf_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            img_p = Path(td) / "ui.png"
            pdf_p = Path(td) / "report.pdf"
            img_p.write_bytes(PNG_BYTES)
            pdf_p.write_bytes(PDF_BYTES)
            expanded, attached = isup.expand_at_file_references("Check @ui.png and @report.pdf", cwd=td)
            self.assertEqual(len(attached), 2)
            self.assertEqual(attached[0]["kind"], "media")
            self.assertEqual(attached[0]["mime_type"], "image/png")
            self.assertEqual(attached[1]["mime_type"], "application/pdf")
            self.assertIn("[Attached Image: ui.png]", expanded)
            self.assertIn("[Attached Document: report.pdf]", expanded)


class GatewayEndToEndMockUpstreamTests(unittest.TestCase):
    def test_gateway_http_endpoints_forward_attachments_to_stream_turn(self) -> None:
        cfg = {
            "host": "127.0.0.1",
            "port": 0,
            "project": "agx-test",
            "location": "global",
            "keys": [{"id": "k1", "key": "test-secret-key", "enabled": True}],
        }
        fake_state = {"logged_in": True, "gaia_id": "u_test", "available_models": []}
        captured_turns: list[dict[str, object]] = []

        class _FakeStore:
            def get_config(self) -> dict[str, object]:
                return cfg

            def get_auth_and_state(self) -> tuple[str, dict[str, object]]:
                return "SID=fake_cookie", dict(fake_state)

        def _fake_upload(media_items: list[dict[str, object]], state: dict[str, object], cookie_str: str, **kw: object) -> list[dict[str, object]]:
            return [
                {
                    "name": m["filename"],
                    "blob": {
                        "fileType": ga.infer_bg3_file_type(str(m["mime_type"]), str(m["filename"])),
                        "mimeType": m["mime_type"],
                        "blobId": f"/contrib_service/ttl_1d/mock_{i}",
                    },
                }
                for i, m in enumerate(media_items, 1)
            ]

        def _fake_turn(prompt: str, state: dict[str, object], cookie_str: str, **kwargs: object) -> dict[str, object]:
            captured_turns.append({"prompt": prompt, "attachments": kwargs.get("attachments")})
            on_frame = kwargs.get("on_frame")
            snap = {"text": "Red and blue split image.", "thoughts": [], "responseId": "r_123", "phase": "COMPLETED"}
            if callable(on_frame):
                on_frame(snap, {})
            return {"ok": True, "http_status": "200", "summary": snap}

        srv = vg.VertexThreadingHTTPServer(("127.0.0.1", 0), _FakeStore())  # type: ignore[arg-type]
        port = srv.server_port
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with (
                mock.patch.object(ga, "upload_media_attachments", side_effect=_fake_upload),
                mock.patch.object(ga, "stream_gemini_turn", side_effect=_fake_turn),
                mock.patch.object(ga, "load_cookie", return_value="SID=fake_cookie"),
            ):
                # 1) OpenAI /v1/chat/completions (Issue #7 OMP request shape, streaming + non-streaming)
                for stream_flag in (False, True):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/v1/chat/completions",
                        data=json.dumps({
                            "model": "gemini-4-neon",
                            "stream": stream_flag,
                            "messages": [
                                {
                                    "role": "user",
                                    "content": [
                                        {"type": "text", "text": "What is in this OMP screenshot?"},
                                        {"type": "image_url", "image_url": {"url": PNG_DATA_URI}},
                                    ],
                                }
                            ],
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json", "Authorization": "Bearer test-secret-key"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        self.assertEqual(resp.status, 200)
                        raw_resp = resp.read().decode("utf-8")
                        self.assertIn("Red and blue split image.", raw_resp)

                # 2) OpenAI /v1/responses
                req_r = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/responses",
                    data=json.dumps({
                        "model": "gemini-4-neon",
                        "stream": False,
                        "input": [{"role": "user", "content": [{"type": "input_image", "image_url": PNG_DATA_URI}]}],
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": "Bearer test-secret-key"},
                    method="POST",
                )
                with urllib.request.urlopen(req_r, timeout=10) as resp:
                    self.assertEqual(resp.status, 200)

                # 3) Anthropic /v1/messages
                req_a = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/messages",
                    data=json.dumps({
                        "model": "claude-sonnet-4-5",
                        "max_tokens": 256,
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64}},
                                    {"type": "text", "text": "Describe"},
                                ],
                            }
                        ],
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json", "x-api-key": "test-secret-key"},
                    method="POST",
                )
                with urllib.request.urlopen(req_a, timeout=10) as resp:
                    self.assertEqual(resp.status, 200)

                # 4) Vertex :generateContent
                req_v = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1beta/models/gemini-4-neon:generateContent",
                    data=json.dumps({
                        "contents": [{"role": "user", "parts": [{"inlineData": {"mimeType": "image/png", "data": PNG_B64}}]}]
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json", "x-goog-api-key": "test-secret-key"},
                    method="POST",
                )
                with urllib.request.urlopen(req_v, timeout=10) as resp:
                    self.assertEqual(resp.status, 200)

            self.assertEqual(len(captured_turns), 5)
            for turn in captured_turns:
                atts = turn["attachments"]
                self.assertIsInstance(atts, list)
                self.assertEqual(len(atts), 1)  # type: ignore[arg-type]
                self.assertEqual(atts[0]["blob"]["blobId"], "/contrib_service/ttl_1d/mock_1")  # type: ignore[index]
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
