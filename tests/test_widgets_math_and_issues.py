#!/usr/bin/env python3
"""Comprehensive regression tests for `<TemplateWidget>`, LaTeX math, PR #9/#14, and Issues #10/#11/#13/#15/#16/#17."""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import agx_cli as ga  # noqa: E402
import interactive_support as isup  # noqa: E402
import mcp_http  # noqa: E402
import model_bridge as mb  # noqa: E402
import svg_render as sr  # noqa: E402
import vertex_gateway as vg  # noqa: E402
import widget_math_render as wmr  # noqa: E402

try:
    import tui_app  # noqa: E402
except ModuleNotFoundError:
    tui_app = None  # type: ignore[assignment]


SAMPLE_LINE_WIDGET = """<TemplateWidget templateName="line_chart" header_title="Agent 长程任务与集群协作演进">
```json
{
  "title": "长周期任务与集群占比变化",
  "unit": "%",
  "data": [
    {"label": "3月", "value": 4},
    {"label": "6月", "value": 23},
    {"label": "10月", "value": 69}
  ],
  "series": [
    {"name": "长任务占比", "values": [4, 23, 69]},
    {"name": "公开消息占比", "values": [3, 10, 88]}
  ],
  "labels": {"xAxis": "2026年月份", "yAxis": "占比 (%)"}
}
```
</TemplateWidget>"""

SAMPLE_BAR_WIDGET = """<TemplateWidget templateName="bar_chart" header_title="Terminal-Bench 2.1 评测对比">
```json
{
  "title": "基座 vs Adapter 解决率",
  "unit": "%",
  "data": [
    {"label": "Qwen3.8-27B", "value": 39.0},
    {"label": "Inkling 2 Mini", "value": 56.2}
  ],
  "series": [
    {"name": "Base", "values": [39.0, 56.2], "color": "#94a3b8"},
    {"name": "Adapter", "values": [55.0, 70.8], "color": "#2563eb"}
  ]
}
```
</TemplateWidget>"""

SAMPLE_PIE_WIDGET = """<TemplateWidget templateName="pie_chart" header_title="Token 分布">
{"title": "工作负载占比", "data": [{"label": "重构", "value": 60}, {"label": "测试", "value": 25}, {"label": "文档", "value": 15}]}
</TemplateWidget>"""


class TestTemplateWidgetAndLatexMath(unittest.TestCase):
    def test_line_bar_pie_widgets_and_streaming_shield(self) -> None:
        if tui_app is None:
            self.skipTest("prompt_toolkit not installed")
        md = (
            "/TemplateWidget>\n\n"
            f"{SAMPLE_LINE_WIDGET}\n\n"
            "从上图可以看到趋势显著。\n\n"
            f"{SAMPLE_BAR_WIDGET}\n\n"
            f"{SAMPLE_PIE_WIDGET}\n\n"
            "```python\nprint(1)\n```\n"
        )
        rows = tui_app._render_answer_text_lines(md, 92, markdown_mode="clean", prompt="")
        lines = ["".join(t for _, t in r) for r in rows]
        joined = "\n".join(lines)
        self.assertNotIn("TemplateWidget", joined)
        self.assertIn("趋势折线图", joined)
        self.assertIn("对比柱状图", joined)
        self.assertIn("占比分布图", joined)
        self.assertIn("69%", joined)
        self.assertIn("70.8%", joined)
        # Ensure genuine code block index remained #1 (not shifted by widgets)
        self.assertIn("#1 python", joined)

        # Unclosed mid-stream widget must be shielded cleanly without leaking raw tags or JSON
        unclosed = '前缀说明\n<TemplateWidget templateName="bar_chart" header_title="实时加载图">\n```json\n{"title": "half'
        norm_u = wmr.normalize_template_widgets_for_render(unclosed)
        self.assertNotIn("<TemplateWidget", norm_u)
        self.assertIn("正在接收可视化组件：实时加载图", norm_u)

    def test_generate_widget_inline_html_svg_cdata_and_cand41_hydration(self) -> None:
        html_widget = '''/GenerateWidget
<GenerateWidget type="inline_visualization" component_placeholder_id="iv-0c64738d-e36170dd-managed_brain_architecture.html">
```html
<!DOCTYPE html>
<html>
<head>
<title>Brain vs Hands 解耦架构</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;600&family=JetBrains+Mono&display=swap');
:root { --bg: #ffffff; --node-fill: #e2e8f0; --txt: #0f172a; }
:root[data-theme="dark"] { --bg: #0f172a; --node-fill: #1e3a8a; --txt: #f8fafc; }
[data-theme="dark"] .arch-box > rect { fill: var(--node-fill); stroke: #38bdf8; stroke-width: 2; }
.arch-label { fill: var(--txt); font-size: 16px; }
</style>
</head>
<body>
<div class="toolbar"><button>传统耦合循环</button><button>Managed Agents 解耦架构</button></div>
<svg viewBox="0 0 520 180" width="520" height="180" aria-label="Managed Agents Architecture">
  <rect width="100%" height="100%" fill="var(--bg)"/>
  <g id="layer-decoupled" class="arch-box">
    <rect x="24" y="36" width="200" height="96" rx="10"/>
    <text x="124" y="88" text-anchor="middle" class="arch-label">Brain &rarr; Session</text>
  </g>
  <g id="layer-coupled" style="display: none;">
    <rect x="260" y="36" width="200" height="96" rx="10" fill="#ef4444"/>
    <text x="360" y="88" text-anchor="middle">HIDDEN COUPLED LAYER</text>
  </g>
</svg>
</body>
</html>
```
</GenerateWidget>'''
        gw = wmr._extract_generate_widget_info(html_widget)
        self.assertIsNotNone(gw)
        assert gw is not None
        self.assertEqual(gw["title"], "Brain vs Hands 解耦架构")
        self.assertEqual(gw["view_chips"], ["传统耦合循环", "Managed Agents 解耦架构"])
        self.assertIn("<![CDATA[", gw["merged_svg"])
        self.assertTrue(os.path.isfile(gw["html_path"]))

        # Verify merged_svg parses cleanly without XML ParseError on `&family=` or `&rarr;` and prunes `display: none`
        blks = sr.extract_svg_blocks(gw["merged_svg"])
        self.assertEqual(len(blks), 1)
        if tui_app is not None:
            rows = tui_app._render_answer_text_lines(html_widget, 92, markdown_mode="clean", prompt="")
            joined = "\n".join("".join(t for _, t in r) for r in rows)
            self.assertNotIn("GenerateWidget", joined)
            self.assertIn("Brain vs Hands 解耦架构", joined)
            self.assertIn("传统耦合循环", joined)
            self.assertNotIn("HIDDEN COUPLED LAYER", joined)

        # Verify cand[41] hydration injects external HTML mini-app (with unfenced <svg>) without ```svg DOM pollution or duplicate SVG render
        spec_md = (
            '<GenerateWidget type="inline_visualization" header_title="A > B" component_placeholder_id="im_e03f2a8ccb3d340a">\n'
            "**Visual type:** 双模架构切换图\n1. `Harness`（无状态大脑）\n</GenerateWidget>"
        )
        hydrated = isup.inject_miniapp_artifacts_into_widgets(
            spec_md,
            {
                "im_e03f2a8ccb3d340a": (
                    "<!DOCTYPE html><html><head><title>Hydrated MiniApp</title></head>"
                    '<body><svg viewBox="0 0 240 100" width="240" height="100">'
                    '<rect x="10" y="10" width="200" height="60"/><text x="50" y="45">NodeA</text></svg></body></html>'
                )
            },
        )
        self.assertIn("Hydrated MiniApp", hydrated)
        self.assertIn("agx-widget-spec:", hydrated)
        cli_hyd = ga.render_clean_text(hydrated, ga.AnsiPalette("never"))
        self.assertEqual(cli_hyd.count("PNG:"), 1)
        gw_hyd = wmr._extract_generate_widget_info(hydrated)
        assert gw_hyd is not None and gw_hyd["html_path"]
        saved_html = Path(gw_hyd["html_path"]).read_text(encoding="utf-8")
        self.assertNotIn("```svg", saved_html)

    def test_widget_nan_inf_negative_bars_fenced_example_and_copy_index(self) -> None:
        # 1. NaN / Infinity / bool / null values (both with and without preset `categories`) must never crash chart builders
        noisy_no_cats = """<TemplateWidget templateName="bar_chart" header_title="无预设分类含空值">
{"title": "空值容错", "data": [{"label": "Q1", "value": null}, {"label": "Q2", "value": 18.5}, {"label": "Q3", "value": false}]}
</TemplateWidget>"""
        parsed_nc = wmr.parse_template_widget(noisy_no_cats)
        self.assertIsNotNone(parsed_nc)
        assert parsed_nc is not None
        self.assertEqual(parsed_nc["categories"], ["Q2"])

        noisy_widget = """<TemplateWidget templateName="line_chart" header_title="A > B 边界测试">
{"title": "异常值过滤", "categories": ["Q1", "Q2", "Q3"], "series": [{"name": "S1", "values": [10, NaN, Infinity, true, 25]}]}
</TemplateWidget>"""
        rows_line = wmr.build_widget_card_rows(noisy_widget, max_cols=80)
        self.assertTrue(len(rows_line) >= 4)

        neg_bar = """<TemplateWidget templateName="bar_chart" header_title="损益对比">
{"title": "负值比例测试", "data": [{"label": "A", "value": -40}, {"label": "B", "value": -10}, {"label": "C", "value": 0}]}
</TemplateWidget>"""
        bar_ansi = wmr.render_widget_ansi(neg_bar, max_cols=72, color_enabled=False)
        self.assertIn("-40", bar_ansi)
        self.assertIn("-10", bar_ansi)

        # Narrow width=20 must not exceed max_cols
        narrow_rows = wmr.render_widget_ptk_lines(SAMPLE_PIE_WIDGET, width=20, indent="  ")
        for r in narrow_rows:
            w = sum(wmr.str_display_width(t) for _, t in r)
            self.assertLessEqual(w, 20)

        # 2. Outer fenced code block containing literal `<TemplateWidget>` example must stay untouched & be `/copy 1`
        doc_with_example = (
            f"{SAMPLE_PIE_WIDGET}\n\n"
            "示例代码如下：\n"
            "```xml\n"
            '<TemplateWidget templateName="bar_chart">{"data": []}</TemplateWidget>\n'
            "```\n"
        )
        norm_doc = wmr.normalize_template_widgets_for_render(doc_with_example)
        self.assertIn("```agx-widget", norm_doc)
        self.assertIn('```xml\n<TemplateWidget templateName="bar_chart">{"data": []}</TemplateWidget>\n```', norm_doc)
        extracted_blocks = ga.extract_code_blocks(doc_with_example)
        self.assertEqual(len(extracted_blocks), 1)
        self.assertEqual(extracted_blocks[0]["lang"], "xml")
        self.assertIn("<TemplateWidget", extracted_blocks[0]["code"])

    def test_latex_braces_markdown_star_shield_env_vars_and_table_narrow_wrap(self) -> None:
        md = (
            "集合 $A = \\{x \\in \\mathbb{R} \\mid x > 0\\}$，共轭算子 $A^* + B^*$ 与 $A^{**} + B^{**}$，**加粗 $\\lambda = 1$**。\n"
            "同行公式 $$E=mc^2$$ 是质能方程，不能吞掉下一行。\n"
            "下一行正常文本：路径 $HOME/$USER/bin 与预算 $100 + ($total) 保持原样，未闭合 $x^{10$ 不丢字。\n\n"
            "$$\\begin{aligned} M &= \\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix} \\end{aligned}$$\n"
        )
        plain = ga.render_clean_text(md, ga.AnsiPalette("never"))
        self.assertIn("A = {x ∈ ℝ ∣ x > 0}", plain)
        self.assertIn("A^* + B^*", plain)
        self.assertIn("A^(**) + B^(**)", plain)
        self.assertIn("加粗 λ = 1", plain)
        self.assertIn("E=mc² 是质能方程", plain)
        self.assertIn("$HOME/$USER/bin", plain)
        self.assertIn("$100 + ($total)", plain)
        self.assertIn("x¹⁰", plain)
        self.assertIn("[ 1  2 ]", plain)

        # Narrow 4-column CJK Markdown table at width=60 must never exceed 60 columns
        if tui_app is not None:
            tbl_md = (
                "| 架构维度 | 传统耦合模式 | 解耦双层架构 | 生产收益评估 |\n"
                "|---|---|---|---|\n"
                "| 状态持久化 | 进程崩溃即丢失全部上下文 | 事件日志独立落盘可秒级恢复 | 容灾切换零数据丢失 |\n"
            )
            tbl_rows = tui_app._render_answer_text_lines(tbl_md, 60, markdown_mode="clean", prompt="")
            for r in tbl_rows:
                line_str = "".join(t for _, t in r)
                self.assertLessEqual(wmr.str_display_width(line_str), 60, f"Table row overflowed 60 cols: {line_str!r}")

    def test_latex_display_and_inline_math_with_currency_guard(self) -> None:
        md = (
            "团队扩展因子（Team Scaling Factor, $\\lambda$）：\n\n"
            "$$T(N) = \\frac{W}{N^\\lambda} \\quad \\text{（计入前期固定启动开销则为 } T(N) = t_0 + \\frac{W}{N^\\lambda} \\text{）}$$\n\n"
            "其中 $T(N)$ 为 $N$ 个 Agent 耗时，$k^\\lambda$ 倍：$\\lambda \\approx 0.5$，$x^2 + y^2 \\leq R^2$，$x \\in \\mathbb{R}$。\n"
            "货币与代码保护：套餐价格为 $100 and $200（转义 \\$50），环境变量 `$HOME/bin` 与 `$PATH` 原样保留。\n"
        )
        cli_plain = ga.render_clean_text(md, ga.AnsiPalette("never"))
        self.assertNotIn("$$", cli_plain)
        self.assertNotIn("\\lambda", cli_plain)
        self.assertNotIn("\\frac", cli_plain)
        self.assertIn("Team Scaling Factor, λ", cli_plain)
        self.assertIn("T(N) = W / N^λ", cli_plain)
        self.assertIn("T(N) = t₀ + W / N^λ", cli_plain)
        self.assertIn("k^λ", cli_plain)
        self.assertIn("λ ≈ 0.5", cli_plain)
        self.assertIn("x² + y² ≤ R²", cli_plain)
        self.assertIn("x ∈ ℝ", cli_plain)
        # Currency & inline code must remain untouched
        self.assertIn("$100 and $200", cli_plain)
        self.assertIn("（转义 $50）", cli_plain)
        self.assertIn("$HOME/bin", cli_plain)
        self.assertIn("$PATH", cli_plain)


class TestGitHubPrsAndIssuesFixes(unittest.TestCase):
    def test_pr9_win32_acl_qualifies_userdomain_when_matching_username(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d_path = Path(td)
            f_path = d_path / "secret.txt"
            f_path.write_text("x", encoding="utf-8")
            with (
                mock.patch.object(ga.sys, "platform", "win32"),
                mock.patch.dict(os.environ, {"USERDOMAIN": "MONET", "USERNAME": "monet"}, clear=False),
                mock.patch.object(ga.subprocess, "run") as m_run,
            ):
                ga._tighten_win32_user_acl(d_path)
                ga._tighten_win32_user_acl(f_path)
                self.assertEqual(m_run.call_count, 2)
                self.assertIn("MONET\\monet:(OI)(CI)F", m_run.call_args_list[0].args[0])
                self.assertIn("MONET\\monet:F", m_run.call_args_list[1].args[0])

    def test_pr14_issue15_strips_markdown_autolinks_in_tool_arguments(self) -> None:
        raw_payload = json.dumps({
            "name": "bash",
            "arguments": {
                "command": (
                    "git remote add upstream [https://github.com/xsser/agx.git](https://github.com/xsser/agx.git) && "
                    "cat [README.md](https://README.md) [src/model_bridge.py](http://src/model_bridge.py)"
                ),
                "wiki": "[https://en.wikipedia.org/wiki/Python_(programming_language)](https://en.wikipedia.org/wiki/Python_(programming_language))",
                "email": "Mail [dev@example.com](mailto:dev@example.com)",
                "keep": "See [Docs](https://example.com) and ![https://example.com/a.png](https://example.com/a.png)",
            },
        })
        parsed = mb._parse_single_tool_call_json(raw_payload, {"bash"})
        self.assertIsNotNone(parsed)
        assert parsed is not None
        args = parsed["arguments"]
        self.assertEqual(
            args["command"],
            "git remote add upstream https://github.com/xsser/agx.git && cat README.md src/model_bridge.py",
        )
        self.assertEqual(args["wiki"], "https://en.wikipedia.org/wiki/Python_(programming_language)")
        self.assertEqual(args["email"], "Mail dev@example.com")
        self.assertEqual(args["keep"], "See [Docs](https://example.com) and ![https://example.com/a.png](https://example.com/a.png)")
        # Percent-encoded UTF-8 URL autolink must also be restored cleanly
        cn_link = "[https://example.com/文档/指南.md](https://example.com/%E6%96%87%E6%A1%A3/%E6%8C%87%E5%8D%97.md)"
        self.assertEqual(mb._strip_markdown_autolinks(cn_link), "https://example.com/文档/指南.md")

    def test_issue17_mcp_session_store_evicts_same_token_lru_and_isolates_other_tokens(self) -> None:
        store = mcp_http.McpSessionStore(max_sessions=4, ttl_sec=7200)
        s0 = store.create(token_fp="tok_A", scope="full", transport="http")
        s1 = store.create(token_fp="tok_A", scope="full", transport="http")
        s2 = store.create(token_fp="tok_A", scope="full", transport="http")
        s3 = store.create(token_fp="tok_A", scope="full", transport="http")
        # Touch s0 so s1 becomes the oldest LRU for tok_A
        self.assertIsNotNone(store.get_verified(s0["session_id"], token_fp="tok_A"))

        # Another token cannot evict tok_A's sessions when full
        with self.assertRaises(OverflowError):
            store.create(token_fp="tok_B", scope="full", transport="http")

        # Same token polling a 5th time evicts its oldest session (s1) cleanly without locking itself out
        s4 = store.create(token_fp="tok_A", scope="full", transport="http")
        self.assertIsNotNone(s4["session_id"])
        self.assertIsNone(store.get_verified(s1["session_id"], token_fp="tok_A"))
        self.assertIsNone(s1["sse_queue"].get_nowait())
        for kept in (s0, s2, s3, s4):
            self.assertIsNotNone(store.get_verified(kept["session_id"], token_fp="tok_A"))

        # Active SSE stream session is spared in favor of idle session, and full queue still receives None sentinel
        s0["active_sse"] = 1
        while not s2["sse_queue"].full():
            s2["sse_queue"].put_nowait({"msg": 1})
        s5 = store.create(token_fp="tok_A", scope="full", transport="http")
        self.assertIsNotNone(s5)
        self.assertIsNotNone(store.get_verified(s0["session_id"], token_fp="tok_A"))
        self.assertIsNone(store.get_verified(s2["session_id"], token_fp="tok_A"))
        drained = []
        while not s2["sse_queue"].empty():
            drained.append(s2["sse_queue"].get_nowait())
        self.assertIsNone(drained[-1])

    def test_issue10_canned_boilerplate_stripping_and_code_execution_detection(self) -> None:
        # Interim frame with ONLY canned error while thinking continues -> text suppressed to ""
        interim_item = {
            "data": {
                "generate": {
                    "phase": "THINKING",
                    "turn": {
                        "response": {
                            "finalResponse": False,
                            "selectedParsedResponse": {
                                "constrainedChildren": [
                                    {"text": "I'm having a hard time fulfilling your request. Can I help you with something else instead?"}
                                ]
                            },
                        }
                    },
                }
            }
        }
        snap_i = ga.extract_frame_snapshot(interim_item)
        self.assertEqual(snap_i["text"], "")
        self.assertTrue(snap_i["saw_canned_error"])

        # Final frame with canned node 0 followed by genuine report -> canned prefix stripped
        final_item = {
            "data": {
                "generate": {
                    "phase": "COMPLETED",
                    "turn": {
                        "response": {
                            "finalResponse": True,
                            "selectedParsedResponse": {
                                "constrainedChildren": [
                                    {"text": "I'm having a hard time fulfilling your request. Can I help you with something else instead?### Done / Found"},
                                    {"text": "Real analysis body."},
                                ]
                            },
                            "modelResponses": [
                                {
                                    "responseId": "rc_1",
                                    "structuredThought": {
                                        "steps": [{"codeExecution": {"executedCode": "git status", "language": "python"}}]
                                    },
                                }
                            ],
                        }
                    },
                }
            }
        }
        snap_f = ga.extract_frame_snapshot(final_item)
        self.assertTrue(snap_f["text"].startswith("### Done / Found"))
        self.assertNotIn("hard time fulfilling", snap_f["text"])
        self.assertTrue(snap_f["saw_code_execution"])

    def test_issue11_unattached_tools_hallucination_detected_as_drift(self) -> None:
        refusal = (
            "I cannot execute file edits, run shell commands, or open a browser directly from this interface "
            "because the local filesystem and bash tools are not attached in this turn."
        )
        reason = mb.detect_tool_drift_reason(refusal, has_valid_tool_calls=False)
        self.assertEqual(reason, "unattached_tool_hallucination")
        retry_p = mb.build_tool_drift_retry_prompt("Base", nonce="n123", drift_reason=reason, attempt=1)
        self.assertIn("Client tools ARE attached and active", retry_p)

    def test_issue16_incomplete_empty_stream_fails_and_chat_falls_back_to_remy(self) -> None:
        # Empty non-terminal summary (even without phases) must be flagged as failure
        self.assertTrue(ga.summary_is_failure({}))
        self.assertTrue(ga.summary_is_failure({"phases": [], "text": ""}))
        self.assertTrue(ga.summary_is_failure({"phases": ["ROUTED"], "text": "", "incomplete_stream": True}))

        # Gateway auto-selected `chat` mode falls back to `remy` (feature_mode=None) after stall/code_exec
        seen_feature_modes: list[str | None] = []
        nonce_holder: list[str] = []

        def _fake_stream(prompt: str, state: dict, cookie_str: str, **kwargs: object) -> dict:
            fm = kwargs.get("feature_mode")
            seen_feature_modes.append(fm)  # type: ignore[arg-type]
            if len(seen_feature_modes) == 1:
                return {
                    "ok": False,
                    "http_status": "200",
                    "timed_out": True,
                    "stall_timed_out": True,
                    "channel": "webchannel",
                    "summary": {"phases": ["ROUTED"], "text": "", "incomplete_stream": True},
                }
            open_t, close_t = mb.make_tool_tags(nonce_holder[0])
            ans = f'{open_t}{{"name":"read_file","arguments":{{"path":"a.py"}}}}{close_t}'
            on_f = kwargs.get("on_frame")
            snap = {
                "phase": "COMPLETED",
                "text": ans,
                "thoughts": [],
                "responseId": "rc_ok",
                "modelAttributionName": "4 Neon High",
                "resolvedModeCategory": "MODE_CATEGORY_PRO",
            }
            if callable(on_f):
                on_f(snap, {})
            return {
                "ok": True,
                "http_status": "200",
                "timed_out": False,
                "stall_timed_out": False,
                "channel": "webchannel",
                "summary": {
                    "phases": ["ROUTED", "COMPLETED"],
                    "text": ans,
                    "thoughts": [],
                    "responseId": "rc_ok",
                    "modelAttributionName": "4 Neon High",
                    "resolvedModeCategory": "MODE_CATEGORY_PRO",
                },
            }

        # Intercept new_tool_call_nonce so fake_stream knows the exact nonce
        orig_nonce = mb.new_tool_call_nonce

        def _capture_nonce() -> str:
            n = orig_nonce()
            nonce_holder.append(n)
            return n

        cfg = {
            "host": "127.0.0.1",
            "port": 0,
            "project": "agx-local",
            "location": "global",
            "keys": [{"id": "k1", "key": "agx_test_secret_key_123456"}],
        }
        state = {
            "logged_in": True,
            "agent_supported": True,
            "available_models": [
                {"id": "e6fa609c3fa255c0", "display_name": "4 Neon", "category": "MODE_CATEGORY_PRO"},
            ],
        }
        class _Store:
            def get_config(self) -> dict[str, object]:
                return cfg

            def get_auth_and_state(self) -> tuple[str, dict[str, object]]:
                return "SID=1; SAPISID=abc", dict(state)

        logs: list[dict] = []
        srv = vg.VertexThreadingHTTPServer(("127.0.0.1", 0), runtime_store=_Store(), on_log=logs.append, upstream_timeout=15)  # type: ignore[arg-type]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        try:
            with (
                mock.patch.object(ga, "stream_gemini_turn", side_effect=_fake_stream),
                mock.patch.object(mb, "new_tool_call_nonce", side_effect=_capture_nonce),
            ):
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                body = json.dumps({
                    "model": "gemini-4-neon",
                    "stream": False,
                    "messages": [{"role": "user", "content": "Read a.py"}],
                    "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
                })
                conn.request(
                    "POST",
                    "/v1/chat/completions",
                    body=body.encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": "Bearer agx_test_secret_key_123456"},
                )
                resp = conn.getresponse()
                resp_data = json.loads(resp.read().decode("utf-8"))
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                conn.close()

                # Also verify SSE streaming (`stream: true`) carries attribution headers on the initial HTTP response!
                seen_feature_modes_sse: list[str | None] = []
                conn_s = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                body_s = json.dumps({
                    "model": "gemini-4-neon",
                    "stream": True,
                    "messages": [{"role": "user", "content": "Read a.py"}],
                    "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
                })
                conn_s.request(
                    "POST",
                    "/v1/chat/completions",
                    body=body_s.encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": "Bearer agx_test_secret_key_123456"},
                )
                resp_s = conn_s.getresponse()
                _ = resp_s.read()
                hdrs_s = {k.lower(): v for k, v in resp_s.getheaders()}
                conn_s.close()

            self.assertEqual(resp.status, 200)
            self.assertEqual(resp_s.status, 200)
            self.assertEqual(hdrs_s.get("x-agx-actual-model"), "4 Neon High")
            self.assertEqual(hdrs_s.get("x-agx-resolved-category"), "MODE_CATEGORY_PRO")
            # First attempt used auto-selected 'chat', second fell back to None ('remy')!
            self.assertEqual(seen_feature_modes[:2], ["chat", None])
            tcalls = resp_data["choices"][0]["message"]["tool_calls"]
            self.assertEqual(tcalls[0]["function"]["name"], "read_file")
            # Issue #13 headers & log attribution verified on the same live HTTP response!
            self.assertEqual(hdrs.get("x-agx-actual-model"), "4 Neon High")
            self.assertEqual(hdrs.get("x-agx-resolved-category"), "MODE_CATEGORY_PRO")
            self.assertEqual(hdrs.get("x-agx-transport"), "webchannel")
            self.assertIn("X-Agx-Actual-Model", hdrs.get("access-control-expose-headers", ""))
            self.assertTrue(any(e.get("actual_model") == "4 Neon High" for e in logs))

            # Verify `/health` exposes integer `pid`, `OPTIONS` never leaks prior attribution headers,
            # and non-Latin-1 attribution names never raise UnicodeEncodeError!
            conn_h = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
            conn_h.request("GET", "/health")
            h_resp = conn_h.getresponse()
            h_json = json.loads(h_resp.read().decode("utf-8"))
            self.assertEqual(h_json.get("pid"), os.getpid())
            conn_h.request("OPTIONS", "/v1/chat/completions")
            opt_resp = conn_h.getresponse()
            _ = opt_resp.read()
            opt_hdrs = {k.lower(): v for k, v in opt_resp.getheaders()}
            self.assertNotIn("x-agx-actual-model", opt_hdrs)
            conn_h.close()

            def _fake_cjk_attr_stream(prompt: str, state: dict, cookie_str: str, **kwargs: object) -> dict:
                return {
                    "ok": True,
                    "http_status": "200",
                    "timed_out": False,
                    "channel": "webchannel",
                    "summary": {
                        "phases": ["COMPLETED"],
                        "text": "你好",
                        "thoughts": [],
                        "responseId": "rc_cjk",
                        "modelAttributionName": "4 Carbon 深度思考 · 高",
                        "resolvedModeCategory": "MODE_CATEGORY_PRO",
                    },
                }

            with mock.patch.object(ga, "stream_gemini_turn", side_effect=_fake_cjk_attr_stream):
                conn_c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                conn_c.request(
                    "POST",
                    "/v1/chat/completions",
                    body=json.dumps({"model": "gemini-4-carbon", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": "Bearer agx_test_secret_key_123456"},
                )
                c_resp = conn_c.getresponse()
                _ = c_resp.read()
                c_hdrs = {k.lower(): v for k, v in c_resp.getheaders()}
                conn_c.close()
                self.assertEqual(c_resp.status, 200)
                self.assertIn("4 Carbon", c_hdrs.get("x-agx-actual-model", ""))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
