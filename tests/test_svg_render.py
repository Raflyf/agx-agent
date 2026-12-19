#!/usr/bin/env python3
"""Comprehensive regression tests for SVG CSS resolution, rasterization, and terminal diagram rendering."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import agx_cli  # noqa: E402
import svg_render as sr  # noqa: E402
import tui_app  # noqa: E402


LUMI_BRANCH_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 680 256" width="680" height="256">
  <style>
    text { font-family: 'Google Sans Flex', var(--font-family, 'Google Sans', sans-serif); font-weight: 400; stroke: none; }
    .t-l1, .t-l2 { fill: var(--text-primary, #000000); fill: light-dark(#000000, #e0e0e0); }
    .t-l1 { font-size: 15px; }
    .t-l2 { font-family: 'Google Sans Code', ui-monospace, monospace; font-size: 13px; font-style: italic; }
    .t-l4 { font-size: 13px; fill: var(--text-secondary, #5f6368); fill: light-dark(#5f6368, #9aa0a6); }
    .node-step { fill: var(--bg-card, #f2f0f0); fill: light-dark(#f2f0f0, #242528); stroke: none; }
    .node-focal { fill: var(--accent-container, #dcf1ff); fill: light-dark(#dcf1ff, #192967); stroke: var(--accent, #3186ff); stroke: light-dark(#3186ff, #9dd2ff); stroke-width: 1.25; }
    .node-store { fill: var(--bg-card, #e8e6e6); fill: light-dark(#e8e6e6, #2d2f33); stroke: var(--border, #727676); stroke: light-dark(#727676, #9a9b9c); stroke-width: 1; }
    .edge-arrow, .caret { fill: none; stroke: var(--text-primary, #000000); stroke: light-dark(#000000, #e0e0e0); stroke-width: 1.3; stroke-linecap: round; }
    .edge-arrow { stroke-dasharray: 0 4; marker-end: url(#lumi-caret); }
    .edge-focal, .caret-focal { fill: none; stroke: var(--accent, #3186ff); stroke: light-dark(#3186ff, #9dd2ff); stroke-width: 1.5; stroke-linecap: round; }
    .edge-focal { marker-end: url(#lumi-caret-focal); }
  </style>
  <defs>
    <marker id="lumi-caret" viewBox="0 0 10 10" refX="7.5" refY="5" markerUnits="userSpaceOnUse" markerWidth="10" markerHeight="10" orient="auto">
      <path class="caret" d="M 3 1.2 L 7.5 5 L 3 8.8" fill="none" stroke-linejoin="round" />
    </marker>
    <marker id="lumi-caret-focal" viewBox="0 0 10 10" refX="7.5" refY="5" markerUnits="userSpaceOnUse" markerWidth="10" markerHeight="10" orient="auto">
      <path class="caret-focal" d="M 3 1.2 L 7.5 5 L 3 8.8" fill="none" stroke-linejoin="round" />
    </marker>
  </defs>
  <rect class="node-step" x="20" y="88" width="152" height="80" rx="40" />
  <text class="t-l1" x="96" y="119" text-anchor="middle" dominant-baseline="central">入口节点</text>
  <text class="t-l2" x="96" y="141" text-anchor="middle" dominant-baseline="central">AS4837</text>
  <rect class="node-focal" x="244" y="22" width="192" height="80" rx="40" />
  <text class="t-l1" x="340" y="53" text-anchor="middle" dominant-baseline="central">核心主路径</text>
  <text class="t-l2" x="340" y="75" text-anchor="middle" dominant-baseline="central">AS9929 ↔ AS10099</text>
  <rect class="node-store" x="244" y="154" width="192" height="80" rx="40" />
  <text class="t-l1" x="340" y="185" text-anchor="middle" dominant-baseline="central">普通回退路</text>
  <text class="t-l4" x="340" y="207" text-anchor="middle" dominant-baseline="central">标准公网链路</text>
  <rect class="node-step" x="508" y="88" width="152" height="80" rx="40" />
  <text class="t-l1" x="584" y="119" text-anchor="middle" dominant-baseline="central">出口大带宽</text>
  <text class="t-l2" x="584" y="141" text-anchor="middle" dominant-baseline="central">500M–2Gbps</text>
  <path class="edge-focal" d="M 180 112 L 188 112 Q 204 112 204 96 L 204 78 Q 204 62 220 62 L 236 62" />
  <path class="edge-focal" d="M 444 62 L 452 62 Q 468 62 468 78 L 468 96 Q 468 112 484 112 L 500 112" />
  <path class="edge-arrow" d="M 180 144 L 188 144 Q 204 144 204 160 L 204 178 Q 204 194 220 194 L 236 194" />
  <path class="edge-arrow" d="M 444 194 L 452 194 Q 468 194 468 178 L 468 160 Q 468 144 484 144 L 500 144" />
</svg>"""


MEMORY_LAYOUT_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 680 246" width="680" height="246">
<style>
text{font-family:'Google Sans Flex',sans-serif;stroke:none}
.lbl{font-size:14px;fill:light-dark(#000000,#e6e6e6)}
.sub{font-size:12.5px;fill:light-dark(#6b6b6b,#969696)}
.code{font-family:monospace;font-size:13px;fill:light-dark(#000000,#e6e6e6)}
.box-r{fill:light-dark(#dceaf7,#1f3448);stroke:light-dark(#4a5058,#b8bcc2);stroke-width:1.1}
.box-w{fill:light-dark(#fbe6b2,#4a3714);stroke:light-dark(#b57618,#f5d77f);stroke-width:1.2}
.fl{fill:none;stroke:light-dark(#3186ff,#9dd2ff);stroke-width:1.65;marker-end:url(#mi)}
</style>
<text class="lbl" x="164" y="38" text-anchor="end">64 字节缓冲区</text>
<text class="sub" x="164" y="57" text-anchor="end">低 24 字节未填零</text>
<rect class="box-r" x="180" y="26" width="276" height="42" rx="7" />
<text class="lbl" x="318" y="47" text-anchor="middle">40 字节真随机数 (320 bits TRNG)</text>
<rect class="box-w" x="462" y="26" width="190" height="42" rx="7" />
<text class="code" x="557" y="47" text-anchor="middle">24B 全 0 (192 bits)</text>
<line class="fl" x1="557" y1="73" x2="557" y2="97" />
<text class="lbl" x="164" y="115" text-anchor="end">模约减结果</text>
<text class="sub" x="164" y="134" text-anchor="end">保留低位零</text>
<rect class="box-r" x="180" y="103" width="322" height="42" rx="7" />
<text class="lbl" x="341" y="124" text-anchor="middle">高 250 bits 均匀分布余数</text>
<rect class="box-w" x="508" y="103" width="144" height="42" rx="7" />
<text class="code" x="580" y="124" text-anchor="middle">末 6 位 000000</text>
</svg>"""


DIVIDER_AND_BIDIR_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 680 280" width="680" height="280">
  <style>
    .t-l1 { font-size: 15px; fill: light-dark(#000000, #e0e0e0); }
    .node-focal { fill: light-dark(#dcf1ff, #192967); stroke: light-dark(#3186ff, #9dd2ff); }
    .node-store { fill: light-dark(#e8e6e6, #2d2f33); stroke: light-dark(#727676, #9a9b9c); }
    .edge-arrow { fill: none; stroke: light-dark(#000000, #e0e0e0); stroke-dasharray: 0 4; marker-end: url(#c); }
    .zone-div { fill: none; stroke: light-dark(#727676, #9a9b9c); stroke-dasharray: 4 6; }
  </style>
  <rect class="node-store" x="24" y="24" width="172" height="80" rx="40" />
  <text class="t-l1" x="110" y="64" text-anchor="middle">阶段一</text>
  <rect class="node-focal" x="484" y="24" width="172" height="80" rx="40" />
  <text class="t-l1" x="570" y="64" text-anchor="middle">阶段二</text>
  <line class="edge-arrow" x1="204" y1="64" x2="476" y2="64" />
  <line class="zone-div" x1="20" y1="140" x2="660" y2="140" />
  <rect class="node-store" x="24" y="176" width="172" height="80" rx="40" />
  <text class="t-l1" x="110" y="216" text-anchor="middle">阶段四</text>
  <rect class="node-store" x="484" y="176" width="172" height="80" rx="40" />
  <text class="t-l1" x="570" y="216" text-anchor="middle">阶段三</text>
  <line class="edge-arrow" x1="584" y1="112" x2="584" y2="168" />
  <line class="edge-arrow" x1="556" y1="168" x2="556" y2="112" />
  <line class="edge-arrow" x1="476" y1="216" x2="204" y2="216" />
</svg>"""


LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="360" height="162" viewBox="0 0 200 90">
  <rect width="200" height="90" rx="12" fill="#0F172A" />
  <circle cx="48" cy="45" r="20" fill="#38BDF8" />
  <text x="84" y="53" fill="#FFFFFF" font-family="system-ui, sans-serif" font-size="24" font-weight="700">AGX</text>
</svg>"""


class TestSvgRenderPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agx_svg_test_")
        self._prev_xdg = os.environ.get("XDG_CACHE_HOME")
        os.environ["XDG_CACHE_HOME"] = self._tmp.name
        sr._RASTER_MEM_CACHE.clear()
        sr._PTK_RENDER_CACHE.clear()

    def tearDown(self) -> None:
        if self._prev_xdg is None:
            os.environ.pop("XDG_CACHE_HOME", None)
        else:
            os.environ["XDG_CACHE_HOME"] = self._prev_xdg
        sr._RASTER_MEM_CACHE.clear()
        sr._PTK_RENDER_CACHE.clear()
        self._tmp.cleanup()

    def test_css_var_and_light_dark_expansion(self) -> None:
        vars_map = {"--accent": "#3186ff"}
        self.assertEqual(sr._expand_css_value("var(--accent, #000)", vars_map, theme="dark"), "#3186ff")
        self.assertEqual(sr._expand_css_value("var(--missing, var(--accent, #111))", vars_map, theme="dark"), "#3186ff")
        self.assertEqual(sr._expand_css_value("light-dark(#f2f0f0, #242528)", vars_map, theme="dark"), "#242528")
        self.assertEqual(sr._expand_css_value("light-dark(#f2f0f0, #242528)", vars_map, theme="light"), "#f2f0f0")

        clean, *_ = sr.sanitize_svg_xml(LUMI_BRANCH_SVG)
        prepared, vw, vh = sr._prepare_svg_for_raster(clean, theme="dark", remove_root_wh=True)
        self.assertEqual((vw, vh), (680.0, 256.0))
        self.assertTrue(prepared.startswith('<?xml version="1.0" encoding="UTF-8"?>'))
        self.assertNotIn("light-dark(", prepared)
        self.assertNotIn("var(--", prepared)
        self.assertIn("#192967", prepared)
        self.assertIn("#9dd2ff", prepared)
        self.assertIn("PingFang SC", prepared)
        self.assertIn('fill="#0f172a"', prepared)
        # remove_root_wh removes explicit width/height from root <svg>
        open_tag = prepared.split(">", 2)[1]
        self.assertNotIn('width="', open_tag)
        self.assertNotIn('height="', open_tag)

    def test_rounded_full_bleed_logo_gets_flat_backdrop(self) -> None:
        clean, *_ = sr.sanitize_svg_xml(LOGO_SVG)
        prepared, vw, vh = sr._prepare_svg_for_raster(clean, theme="dark", remove_root_wh=True)
        self.assertEqual((vw, vh), (200.0, 90.0))
        # Rounded card must still have a flat `#0f172a` backdrop behind it to avoid white outer corners
        self.assertIn('fill="#0f172a"', prepared)

    def test_crop_qlmanage_square_png_wide_and_tall(self) -> None:
        # Build a 200x200 synthetic square RGBA PNG (white letterbox around centered dark content)
        w = h = 200
        rgba = bytearray(w * h * 4)
        for y in range(h):
            for x in range(w):
                idx = (y * w + x) * 4
                rgba[idx : idx + 4] = bytes((255, 255, 255, 255))
        sq_png = sr.encode_rgba_to_png(w, h, rgba)

        wide_cropped = sr._crop_qlmanage_square_png(sq_png, 680.0, 256.0)
        cw, ch, _ = sr.decode_png_to_rgba(wide_cropped)
        self.assertEqual(cw, 200)
        self.assertEqual(ch, 75)

        tall_cropped = sr._crop_qlmanage_square_png(sq_png, 256.0, 680.0)
        tw, th, _ = sr.decode_png_to_rgba(tall_cropped)
        self.assertEqual(tw, 75)
        self.assertEqual(th, 200)

    def test_lumi_branching_diagram_rendering_alignment_and_colors(self) -> None:
        blk = sr.extract_svg_blocks(LUMI_BRANCH_SVG)[0]
        plain = sr.render_svg_block_ansi(blk, max_cols=90, color_enabled=False, mode="ansi")
        for expected in ("入口节点", "AS4837", "核心主路径", "AS9929 ↔ AS10099", "普通回退路", "标准公网链路", "出口大带宽", "500M–2Gbps"):
            self.assertIn(expected, plain)
        self.assertIn("▸", plain)
        self.assertIn("╭", plain)
        frame_lines = [ln for ln in plain.splitlines() if ln.startswith(("╭", "│", "╰"))]
        self.assertGreaterEqual(len(frame_lines), 10)
        widths = {sr._str_display_width(ln) for ln in frame_lines}
        self.assertEqual(len(widths), 1, f"Misaligned frame widths: {widths}")
        self.assertLessEqual(next(iter(widths)), 90)

        colored = sr.render_svg_block_ansi(blk, max_cols=90, color_enabled=True, mode="ansi")
        # 24-bit TrueColor ANSI must carry `.node-focal` dark blue bg (25,41,103) and light blue stroke (157,210,255)
        self.assertIn("48;2;25;41;103", colored)
        self.assertIn("38;2;157;210;255", colored)

    def test_floating_labels_vertical_arrows_and_narrow_wrap(self) -> None:
        blk = sr.extract_svg_blocks(MEMORY_LAYOUT_SVG)[0]
        wide = sr.render_svg_block_ansi(blk, max_cols=96, color_enabled=False, mode="ansi")
        for txt in ("64 字节缓冲区", "低 24 字节未填零", "40 字节真随机数 (320 bits TRNG)", "24B 全 0 (192 bits)", "末 6 位 000000"):
            self.assertIn(txt, wide)
        self.assertIn("▾", wide)

        narrow = sr.render_svg_block_ansi(blk, max_cols=64, color_enabled=False, mode="ansi")
        frame_lines = [ln for ln in narrow.splitlines() if ln.startswith(("╭", "│", "╰"))]
        widths = {sr._str_display_width(ln) for ln in frame_lines}
        self.assertEqual(len(widths), 1)
        self.assertLessEqual(next(iter(widths)), 64)
        self.assertIn("TRNG", narrow)
        self.assertIn("64 字节缓冲区", narrow)

    def test_divider_and_bidirectional_arrows(self) -> None:
        blk = sr.extract_svg_blocks(DIVIDER_AND_BIDIR_SVG)[0]
        plain = sr.render_svg_block_ansi(blk, max_cols=88, color_enabled=False, mode="ansi")
        self.assertIn("┄┄┄", plain)
        self.assertIn("▸", plain)
        self.assertIn("◂", plain)
        self.assertIn("▾", plain)
        self.assertIn("▴", plain)

    def test_group_transform_and_multiline_tspan(self) -> None:
        svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 420 120" width="420" height="120">
          <g transform="translate(20, 20)">
            <rect x="0" y="0" width="140" height="70" rx="8" fill="#1f3448" stroke="#9dd2ff" />
            <text x="70" y="28" text-anchor="middle" fill="#e6e6e6">
              <tspan x="70" y="28">第一行标题</tspan>
              <tspan x="70" dy="20">第二行说明</tspan>
            </text>
          </g>
          <g transform="translate(230, 20)">
            <rect x="0" y="0" width="140" height="70" rx="8" fill="#242528" stroke="#9a9b9c" />
            <text x="70" y="42" text-anchor="middle" fill="#e6e6e6">目标服务</text>
          </g>
          <line x1="166" y1="55" x2="224" y2="55" stroke="#9dd2ff" marker-end="url(#a)" />
        </svg>"""
        blk = sr.extract_svg_blocks(svg)[0]
        plain = sr.render_svg_block_ansi(blk, max_cols=80, color_enabled=False, mode="ansi")
        self.assertIn("第一行标题", plain)
        self.assertIn("第二行说明", plain)
        self.assertIn("目标服务", plain)
        self.assertIn("▸", plain)

    def test_non_diagram_logo_uses_halfblock_canvas(self) -> None:
        blk = sr.extract_svg_blocks(LOGO_SVG)[0]
        self.assertIsNone(sr._extract_svg_diagram(blk.clean_svg, theme="dark"))
        colored = sr.render_svg_block_ansi(blk, max_cols=60, color_enabled=True, mode="ansi")
        self.assertIn("▀", colored)
        self.assertIn("Aa: AGX", colored)

    def test_pure_python_fallback_applies_css_rules_and_not_all_black(self) -> None:
        clean, *_ = sr.sanitize_svg_xml(LUMI_BRANCH_SVG)
        w, h, rgba = sr._pure_python_rasterize_svg(clean, out_w=240)
        self.assertEqual(w, 240)
        self.assertGreater(h, 40)
        # Ensure focal blue card pixels (#192967 / #9dd2ff) actually got painted (not black fallback)
        has_blue_card = False
        for i in range(0, len(rgba), 4):
            r, g, b, a = rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3]
            if a > 200 and b > r + 40 and b > 80:
                has_blue_card = True
                break
        self.assertTrue(has_blue_card, "Fallback rasterizer failed to apply CSS .node-focal blue styling")

    def test_tui_and_cli_integration_widths_and_cache(self) -> None:
        md = f"架构图如下：\n\n```svg\n{LUMI_BRANCH_SVG}\n```\n\n结束。"
        for term_w in (76, 104):
            lines = tui_app._render_answer_text_lines(md, term_w, markdown_mode="clean", prompt="")
            joined = "\n".join("".join(t for _, t in row) for row in lines)
            self.assertIn("核心主路径", joined)
            self.assertIn("AS9929 ↔ AS10099", joined)
            frame_w = {
                tui_app._fragments_width(row)
                for row in lines
                if "".join(t for _, t in row).lstrip().startswith(("╭", "│", "╰"))
            }
            self.assertEqual(len(frame_w), 1)
            self.assertLessEqual(next(iter(frame_w)), term_w)

        # CLI path also renders diagram and v2 cache files with 0600 permissions
        cli_out = agx_cli.render_clean_text(md, agx_cli.AnsiPalette("never"))
        self.assertIn("核心主路径", cli_out)
        self.assertIn(f"svg-{sr._SVG_RASTER_CACHE_VERSION}-", cli_out)
        cache_dir = Path(self._tmp.name) / "agx" / "svg"
        pngs = list(cache_dir.glob(f"svg-{sr._SVG_RASTER_CACHE_VERSION}-*.png"))
        self.assertTrue(pngs)
        if os.name != "nt":  # Windows does not expose POSIX permission bits via stat()
            self.assertEqual(stat.S_IMODE(pngs[0].stat().st_mode), 0o600)

    def test_security_xxe_ssrf_sanitization_preserved(self) -> None:
        with self.assertRaises(ValueError):
            sr.sanitize_svg_xml('<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]><svg>&x;</svg>')
        evil = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" onload="alert(1)">'
            '<style>@import url("https://evil.example/a.css"); .x { fill: url(https://evil.example/b); }</style>'
            '<script>alert(1)</script><rect width="80" height="80" href="http://evil.example/c" />'
            "</svg>"
        )
        clean, *_ = sr.sanitize_svg_xml(evil)
        self.assertNotIn("script", clean.lower())
        self.assertNotIn("onload", clean.lower())
        self.assertNotIn("evil.example", clean.lower())
        self.assertNotIn("@import", clean.lower())


if __name__ == "__main__":
    unittest.main()
