#!/usr/bin/env python3
"""Zero-dependency SVG sanitizer, rasterizer, terminal canvas & MCP image renderer for agx.

Capabilities:
1. Detects SVG content returned in Gemini chats:
   - Fenced blocks: ```svg ... ```, or ```xml / ```html blocks whose root is `<svg>`
   - Raw inline `<svg ...>...</svg>` elements in Markdown prose
   - Inline `![alt](data:image/svg+xml;base64,...)` / utf8 data URIs
2. Sanitizes untrusted model-generated SVG XML before rasterization or saving:
   - Rejects `<!DOCTYPE` / `<!ENTITY` XXE bombs
   - Strips `<script>`, `<foreignObject>`, `on*` event attributes, and external
     `http://` / `https://` / `file://` hrefs & CSS `@import` / `url(...)` (SSRF/LFI safe)
   - Auto-injects `xmlns="http://www.w3.org/2000/svg"` when omitted by the model
3. Multi-tier rasterization to RGBA & PNG (zero third-party Python packages):
   - Tier 1: Native OS / CLI rasterizers (`resvg`, `rsvg-convert`, macOS `/usr/bin/sips`,
     `/usr/bin/qlmanage`, `magick`) + pure-Python stdlib PNG decoder (all 5 PNG filters)
   - Tier 2: Pure-Python stdlib anti-aliased 2D vector rasterizer (`<rect>`, `<circle>`,
     `<ellipse>`, `<line>`, `<polyline>`, `<polygon>`, `<path>` M/L/H/V/C/S/Q/T/A/Z,
     `<g transform>`, `<linearGradient>` / `<radialGradient>`, `<text>` bitmap glyphs)
     + pure-Python `zlib` PNG encoder
4. Auto-contrast background compositing (dark `#0F172A` vs light `#F8FAFC` card when
   transparent SVG contains dark strokes/text) + rendering across:
   - CLI Terminal: Kitty/Ghostty graphics protocol, iTerm2/WezTerm OSC 1337 inline PNG,
     24-bit TrueColor `▀` half-block pixel canvas, or monochrome ASCII/Unicode fallback
   - Full-screen TUI (`prompt_toolkit` `FormattedText` TrueColor half-block fragments)
   - MCP responses (`type: "image"`, `mimeType: "image/png"` + saved `.svg`/`.png` paths)
"""

from __future__ import annotations

import base64
import hashlib
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
_SVG_RASTER_CACHE_VERSION = "v3"
_SVG_DARK_BG_HEX = "#0f172a"
_SVG_DARK_BG_RGB = (15, 23, 42)
_SVG_LIGHT_BG_HEX = "#f8fafc"
_SVG_LIGHT_BG_RGB = (248, 250, 252)
_CJK_SANS_STACK = "'PingFang SC', 'Hiragino Sans GB', 'Noto Sans CJK SC', 'Microsoft YaHei', sans-serif"
_CJK_MONO_STACK = "'Menlo', 'PingFang SC', 'Noto Sans Mono CJK SC', 'Microsoft YaHei', ui-monospace, monospace"
_PTK_RENDER_CACHE: OrderedDict[tuple[str, int, str, str], list[tuple[str, str]]] = OrderedDict()
_RASTER_MEM_CACHE: OrderedDict[tuple[str, int], dict[str, Any]] = OrderedDict()
_MEM_CACHE_MAX = 64

_FENCED_BLOCK_RE = re.compile(
    r"^[ \t]*(?P<fence>`{3,}|~{3,})[ \t]*(?P<info>[^\r\n]*)\r?\n(?P<body>[\s\S]*?)\r?\n[ \t]*(?P=fence)[ \t]*$",
    re.MULTILINE,
)
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)")
_RAW_SVG_RE = re.compile(r"<svg\b[\s\S]*?</svg\s*>", re.IGNORECASE)
_DATA_URI_SVG_RE = re.compile(
    r"!\[(?P<alt>[^\]]*)\]\(\s*data:image/svg\+xml(?P<meta>;[^,)]*)?,(?P<payload>[^)]+)\)",
    re.IGNORECASE,
)
_XXE_PRECHECK_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_CSS_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
_CSS_HEX_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})(?:\r\n|[ \t\r\n\f])?|\\([^\r\n\f0-9a-fA-F])")
_AT_IMPORT_RE = re.compile(r"@\s*import\b[^;{}]*(?:;|$)", re.IGNORECASE)
_ANY_CSS_URL_RE = re.compile(r"url\(\s*(?P<q>['\"]?)\s*(?P<target>.*?)\s*(?P=q)\s*\)", re.IGNORECASE | re.DOTALL)
_SAFE_FRAGMENT_RE = re.compile(r"^#[A-Za-z0-9_.:-]+$")


def _decode_css_escapes(css_text: str) -> str:
    """Decode W3C CSS Syntax Level 3 §4.3.7 hex codepoint and single-char backslash escapes."""
    if "\\" not in css_text:
        return css_text

    def _sub_esc(m: re.Match[str]) -> str:
        hex_part = m.group(1)
        if hex_part is not None:
            cp = int(hex_part, 16)
            if cp == 0 or 0xD800 <= cp <= 0xDFFF or cp > 0x10FFFF:
                return "\ufffd"
            return chr(cp)
        return m.group(2) or ""

    return _CSS_HEX_ESCAPE_RE.sub(_sub_esc, css_text)


def _sanitize_css_urls_and_imports(css_text: str) -> str:
    """Canonicalize CSS comments & escapes, strip `@import`, and whitelist `url(#fragment)` only (CWE-918/CWE-22)."""
    canonical = _CSS_COMMENT_RE.sub("", _decode_css_escapes(_CSS_COMMENT_RE.sub("", css_text)))
    no_imports = _AT_IMPORT_RE.sub("", canonical)

    def _replace_url(m: re.Match[str]) -> str:
        target = (m.group("target") or "").strip()
        if _SAFE_FRAGMENT_RE.fullmatch(target):
            return f"url({target})"
        return "none"

    return _ANY_CSS_URL_RE.sub(_replace_url, no_imports)


# ---------------------------------------------------------------------------
# Modern CSS Resolution (`var()`, `light-dark()`, CJK font fallback, Cascade)
# ---------------------------------------------------------------------------

_INHERITED_SVG_PROPS = frozenset(
    {
        "fill",
        "fill-opacity",
        "fill-rule",
        "stroke",
        "stroke-opacity",
        "stroke-width",
        "stroke-dasharray",
        "stroke-linecap",
        "stroke-linejoin",
        "font-family",
        "font-size",
        "font-style",
        "font-weight",
        "text-anchor",
        "dominant-baseline",
        "color",
        "visibility",
    }
)


def _split_top_level_args(expr: str) -> list[str]:
    """Split a CSS function argument list by top-level commas while respecting nested parens & quotes."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    for ch in expr:
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf).strip())
    return parts


def _replace_css_func(value: str, func_name: str, resolver: Any) -> str:
    """Replace all calls to `func_name(...)` (handling nested parentheses) using `resolver(inner)`."""
    low_fn = func_name.lower()
    needle = low_fn + "("
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        low_slice = value.lower()
        idx = low_slice.find(needle, i)
        if idx == -1:
            out.append(value[i:])
            break
        # Ensure function name is not a suffix of an identifier (e.g. `my-var(`)
        if idx > 0 and (value[idx - 1].isalnum() or value[idx - 1] in ("-", "_")):
            out.append(value[i : idx + len(needle)])
            i = idx + len(needle)
            continue
        out.append(value[i:idx])
        j = idx + len(needle)
        depth = 1
        quote: str | None = None
        while j < n and depth > 0:
            ch = value[j]
            if quote is not None:
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            j += 1
        if depth != 0:
            out.append(value[idx:])
            break
        inner = value[idx + len(needle) : j - 1]
        out.append(resolver(inner))
        i = j
    return "".join(out)


def _expand_css_value(raw_val: str, css_vars: dict[str, str], *, theme: str = "dark") -> str:
    """Resolve CSS `light-dark(a, b)` and `var(--name, fallback)` iteratively (up to 12 passes)."""
    val = raw_val.strip()
    if not val:
        return val
    for _ in range(12):
        prev = val
        if "light-dark(" in val.lower():

            def _resolve_ld(inner: str) -> str:
                args = _split_top_level_args(inner)
                if len(args) >= 2:
                    return args[1] if theme == "dark" else args[0]
                return args[0] if args else ""

            val = _replace_css_func(val, "light-dark", _resolve_ld)
        if "var(" in val.lower():

            def _resolve_var(inner: str) -> str:
                args = _split_top_level_args(inner)
                if not args:
                    return ""
                vname = args[0].strip()
                if vname in css_vars and css_vars[vname]:
                    return css_vars[vname]
                if len(args) >= 2:
                    return ", ".join(args[1:]).strip()
                return ""

            val = _replace_css_func(val, "var", _resolve_var)
        if val == prev:
            break
    return val.strip()


def _augment_cjk_font_family(font_val: str) -> str:
    """Append cross-platform CJK sans/mono font fallbacks so macOS/Linux rasterizers never show tofu or mojibake."""
    low = font_val.lower()
    if any(k in low for k in ("pingfang", "hiragino", "noto sans cjk", "microsoft yahei", "heiti")):
        return font_val
    if "monospace" in low:
        return re.sub(r"\b(?:ui-monospace\s*,\s*)?monospace\b", _CJK_MONO_STACK, font_val, count=1, flags=re.I)
    if "sans-serif" in low:
        return re.sub(r"\bsans-serif\b", _CJK_SANS_STACK, font_val, count=1, flags=re.I)
    return f"{font_val}, {_CJK_SANS_STACK}"


def _parse_css_declarations(decl_block: str, css_vars: dict[str, str], *, theme: str = "dark") -> dict[str, str]:
    """Parse semicolon-separated CSS declarations with cascade override and `var()`/`light-dark()` expansion."""
    decls: dict[str, str] = {}
    # Split by `;` outside quotes/parens
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    for ch in decl_block:
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == ";" and depth == 0:
            items.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        items.append("".join(buf))

    for item in items:
        if ":" not in item:
            continue
        k_raw, v_raw = item.split(":", 1)
        prop = k_raw.strip().lower()
        val_raw = v_raw.strip()
        if not prop or not val_raw:
            continue
        if prop.startswith("--"):
            css_vars[prop] = _expand_css_value(val_raw, css_vars, theme=theme)
            continue
        expanded = _expand_css_value(val_raw, css_vars, theme=theme)
        if not expanded:
            continue
        if prop == "font-family":
            expanded = _augment_cjk_font_family(expanded)
        # CSS cascade: later valid declaration overrides earlier fallback (e.g. `fill: var(...); fill: light-dark(...)`)
        decls[prop] = expanded
    return decls


def _iter_css_rule_blocks(css_txt: str, media_ctx: str = "") -> list[tuple[str, str, str]]:
    """Scan CSS text with balanced braces (ReDoS-free) into `(selector_group, declarations, media_context)`."""
    out: list[tuple[str, str, str]] = []
    i = 0
    n = len(css_txt)
    while i < n:
        while i < n and css_txt[i] in " \t\r\n;":
            i += 1
        if i >= n:
            break
        open_b = css_txt.find("{", i)
        if open_b == -1:
            break
        header = css_txt[i:open_b].strip()
        depth = 1
        j = open_b + 1
        quote: str | None = None
        while j < n and depth > 0:
            ch = css_txt[j]
            if quote is not None:
                if ch == "\\" and j + 1 < n:
                    j += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            j += 1
        end_b = (j - 1) if depth == 0 else j
        inner = css_txt[open_b + 1 : max(open_b + 1, end_b)].strip()
        i = j
        if not header or not inner:
            continue
        low_h = header.lower()
        if low_h.startswith("@media"):
            out.extend(_iter_css_rule_blocks(inner, media_ctx=low_h))
        elif low_h.startswith(("@keyframes", "@-webkit-keyframes", "@font-face", "@supports", "@layer")):
            if low_h.startswith(("@supports", "@layer")):
                out.extend(_iter_css_rule_blocks(inner, media_ctx=media_ctx))
            continue
        else:
            out.append((header, inner, media_ctx))
    return out


def _classify_theme_scope(sel_or_media: str) -> str:
    """Return `'dark'`, `'light'`, or `'neutral'` for a CSS selector or `@media` header."""
    low = sel_or_media.lower()
    if "prefers-color-scheme" in low:
        if "dark" in low:
            return "dark"
        if "light" in low:
            return "light"
    if 'data-theme="dark"' in low or "data-theme='dark'" in low or re.search(r"(?:^|[\s:])\.dark(?:\b|$)", low):
        return "dark"
    if 'data-theme="light"' in low or "data-theme='light'" in low or re.search(r"(?:^|[\s:])\.light(?:\b|$)", low):
        return "light"
    if "forced-colors" in low:
        return "skip"
    return "neutral"


def _parse_svg_stylesheet(
    root: ET.Element,
    *,
    theme: str = "dark",
) -> tuple[dict[str, str], list[tuple[str, dict[str, str]]]]:
    """Extract `:root` CSS variables (respecting `@media (prefers-color-scheme)` & `[data-theme]`)
    and resolved `(selector, declarations)` rules from all `<style>` elements.
    """
    opposite_theme = "light" if theme == "dark" else "dark"
    base_vars: dict[str, str] = {}
    themed_vars: dict[str, str] = {}
    raw_rules: list[tuple[list[str], str]] = []

    for el in root.iter():
        if _local_tag(el.tag) == "style" and (el.text or "").strip():
            css_txt = _CSS_COMMENT_RE.sub("", el.text or "")
            for sel_group, body, media_ctx in _iter_css_rule_blocks(css_txt):
                m_scope = _classify_theme_scope(media_ctx) if media_ctx else "neutral"
                if m_scope in (opposite_theme, "skip"):
                    continue
                kept_sels: list[str] = []
                for raw_sel in sel_group.split(","):
                    s = raw_sel.strip()
                    if not s:
                        continue
                    s_scope = _classify_theme_scope(s)
                    if s_scope in (opposite_theme, "skip"):
                        continue
                    eff_scope = theme if (m_scope == theme or s_scope == theme) else "neutral"
                    target_vars = themed_vars if eff_scope == theme else base_vars
                    for vm in re.finditer(r"(--[a-zA-Z0-9_-]+)\s*:\s*([^;]+)", body):
                        target_vars[vm.group(1).strip().lower()] = vm.group(2).strip()
                    # Strip leading `:root` / `html` / `body` / `[data-theme="dark"]` / `.dark` scope prefixes before descendant SVG selectors
                    clean_s = re.sub(
                        r'^(?:(?::root|html|body)(?:\[data-theme=["\'][^"\']+["\']\]|\.(?:dark|light))?|\[data-theme=["\'][^"\']+["\']\]|\.(?:dark|light))(?=\s|$)\s*',
                        "",
                        s,
                        flags=re.I,
                    ).strip()
                    if clean_s and not clean_s.startswith("[data-theme"):
                        kept_sels.append(clean_s)
                if kept_sels:
                    raw_rules.append((kept_sels, body))

    css_vars = {**base_vars, **themed_vars}
    for _ in range(4):
        changed = False
        for vk in list(css_vars.keys()):
            exp = _expand_css_value(css_vars[vk], css_vars, theme=theme)
            if exp != css_vars[vk]:
                css_vars[vk] = exp
                changed = True
        if not changed:
            break

    resolved_rules: list[tuple[str, dict[str, str]]] = []
    for sels, body in raw_rules:
        decls = _parse_css_declarations(body, css_vars, theme=theme)
        if not decls:
            continue
        for sel in sels:
            if sel.lower() in (":root", "html", "body"):
                continue
            resolved_rules.append((sel, decls))
    return css_vars, resolved_rules


def _match_compound_selector(comp: str, tag: str, classes: set[str], el_id: str) -> int:
    if comp == "*":
        return 1
    if "[" in comp or ":" in comp:
        return 0
    m = re.match(r"^([a-zA-Z0-9_-]*)(#[a-zA-Z0-9_-]+)?((?:\.[a-zA-Z0-9_-]+)*)$", comp)
    if not m:
        return 0
    s_tag, s_id, s_cls = m.group(1).lower(), (m.group(2) or "")[1:], m.group(3) or ""
    if s_tag and s_tag != tag:
        return 0
    if s_id and s_id != el_id:
        return 0
    req_classes = [c for c in s_cls.split(".") if c]
    if any(rc not in classes for rc in req_classes):
        return 0
    if not s_tag and not s_id and not req_classes:
        return 0
    return (100 if s_id else 0) + 10 * len(req_classes) + (1 if s_tag else 0)


def _selector_specificity(
    sel: str,
    tag: str,
    classes: set[str],
    el_id: str,
    ancestors: tuple[tuple[str, set[str], str], ...] = (),
) -> int:
    """Return CSS specificity rank (`0` if not matched) supporting descendant (`A B`) & child (`A > B`) selectors."""
    s = sel.strip()
    if not s or "+" in s or "~" in s or ":" in s or "[" in s:
        return 0
    tokens = [t for t in re.split(r"\s*(>)\s*|\s+", s) if t]
    if not tokens:
        return 0
    # Parse alternating `[compound, op_or_None, compound, ...]`
    chain: list[tuple[str, bool]] = []  # (compound, must_be_direct_parent_of_next)
    idx = 0
    while idx < len(tokens):
        comp = tokens[idx]
        if comp == ">":
            return 0
        direct_next = False
        if idx + 1 < len(tokens) and tokens[idx + 1] == ">":
            direct_next = True
            idx += 2
        else:
            idx += 1
        chain.append((comp, direct_next))

    leaf_spec = _match_compound_selector(chain[-1][0], tag, classes, el_id)
    if leaf_spec <= 0:
        return 0
    if len(chain) == 1:
        return leaf_spec

    def _match_ancestors(step_i: int, anc_i: int) -> int:
        if step_i < 0:
            return 0
        if anc_i < 0:
            return -1
        comp, must_direct = chain[step_i]
        if must_direct:
            a_tag, a_cls, a_id = ancestors[anc_i]
            sp = _match_compound_selector(comp, a_tag, a_cls, a_id)
            if sp <= 0:
                return -1
            rest = _match_ancestors(step_i - 1, anc_i - 1)
            return (sp + rest) if rest >= 0 else -1
        for k in range(anc_i, -1, -1):
            a_tag, a_cls, a_id = ancestors[k]
            sp = _match_compound_selector(comp, a_tag, a_cls, a_id)
            if sp > 0:
                rest = _match_ancestors(step_i - 1, k - 1)
                if rest >= 0:
                    return sp + rest
        return -1

    anc_spec = _match_ancestors(len(chain) - 2, len(ancestors) - 1)
    return (leaf_spec + anc_spec) if anc_spec >= 0 else 0


def _resolve_element_style(
    el: ET.Element,
    inherited: dict[str, str],
    css_rules: list[tuple[str, dict[str, str]]],
    css_vars: dict[str, str],
    *,
    theme: str = "dark",
    ancestors: tuple[tuple[str, set[str], str], ...] = (),
) -> dict[str, str]:
    """Compute effective SVG presentation style for `el` combining inheritance, attributes, `<style>`, and inline `style`."""
    st = {k: v for k, v in inherited.items() if k in _INHERITED_SVG_PROPS}
    present_keys = (
        "fill",
        "fill-opacity",
        "stroke",
        "stroke-opacity",
        "stroke-width",
        "stroke-dasharray",
        "stroke-linecap",
        "stroke-linejoin",
        "opacity",
        "font-family",
        "font-size",
        "font-style",
        "font-weight",
        "text-anchor",
        "dominant-baseline",
        "marker-start",
        "marker-end",
        "color",
    )
    for k in present_keys:
        if k in el.attrib and str(el.attrib[k]).strip():
            val = _expand_css_value(str(el.attrib[k]), css_vars, theme=theme)
            if val:
                st[k] = _augment_cjk_font_family(val) if k == "font-family" else val

    tag = _local_tag(el.tag)
    classes = {c for c in (el.attrib.get("class") or "").split() if c}
    el_id = (el.attrib.get("id") or "").strip()

    matched: list[tuple[int, int, dict[str, str]]] = []
    for order_idx, (sel, decls) in enumerate(css_rules):
        spec = _selector_specificity(sel, tag, classes, el_id, ancestors=ancestors)
        if spec > 0:
            matched.append((spec, order_idx, decls))
    matched.sort(key=lambda item: (item[0], item[1]))
    for _, _, decls in matched:
        st.update(decls)

    if "style" in el.attrib and el.attrib["style"].strip():
        inline_decls = _parse_css_declarations(el.attrib["style"], css_vars, theme=theme)
        st.update(inline_decls)

    return st


def _parse_viewbox(root: ET.Element) -> tuple[float, float, float, float]:
    vb_raw = root.attrib.get("viewBox") or root.attrib.get("viewbox") or ""
    parts = [p for p in re.split(r"[\s,]+", vb_raw.strip()) if p]
    if len(parts) == 4:
        try:
            vx, vy, vw, vh = (float(parts[0]), float(parts[1]), float(parts[2]), float(parts[3]))
            if vw > 0 and vh > 0:
                return vx, vy, vw, vh
        except ValueError:
            pass
    w = _parse_svg_length(root.attrib.get("width"), 480.0) or 480.0
    h = _parse_svg_length(root.attrib.get("height"), 280.0) or 280.0
    return 0.0, 0.0, max(16.0, w), max(16.0, h)


def _svg_has_opaque_backdrop(
    root: ET.Element,
    vb_w: float,
    vb_h: float,
    css_rules: list[tuple[str, dict[str, str]]],
    css_vars: dict[str, str],
    *,
    theme: str = "dark",
) -> bool:
    """Detect whether the SVG already draws an opaque full-canvas background rectangle."""
    vb_area = max(1.0, vb_w * vb_h)
    for child in root:
        if _local_tag(child.tag) != "rect":
            continue
        rw_raw = (child.attrib.get("width") or "").strip()
        rh_raw = (child.attrib.get("height") or "").strip()
        rw = vb_w if rw_raw == "100%" else _parse_svg_length(rw_raw, 0.0)
        rh = vb_h if rh_raw == "100%" else _parse_svg_length(rh_raw, 0.0)
        if (rw * rh) / vb_area < 0.78:
            continue
        st = _resolve_element_style(child, {}, css_rules, css_vars, theme=theme)
        fill_v = (st.get("fill") or "#000000").strip().lower()
        if fill_v in ("none", "transparent"):
            continue
        try:
            op = float(st.get("opacity") or 1.0) * float(st.get("fill-opacity") or 1.0)
        except ValueError:
            op = 1.0
        rx = _parse_svg_length(child.attrib.get("rx"), 0.0)
        ry = _parse_svg_length(child.attrib.get("ry"), rx)
        # Rounded full-bleed cards still expose white outer corners under macOS `qlmanage` unless a flat backdrop sits behind them
        if rx > 0.5 or ry > 0.5:
            continue
        if op >= 0.5:
            return True
    return False


def _prepare_svg_for_raster(
    clean_svg: str,
    *,
    theme: str = "dark",
    remove_root_wh: bool = False,
    target_max_px: int = 960,
    inject_backdrop: bool = True,
) -> tuple[str, float, float]:
    """Expand CSS `var()`/`light-dark()`, add UTF-8 XML header, CJK font fallback, and dark card backdrop.
    Returns `(prepared_svg_xml, viewbox_w, viewbox_h)`.
    """
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    root = ET.fromstring(clean_svg)
    vx, vy, vw, vh = _parse_viewbox(root)
    css_vars, css_rules = _parse_svg_stylesheet(root, theme=theme)

    # Rewrite `<style>` blocks with fully expanded, compatible CSS declarations
    has_style_tag = False
    for el in root.iter():
        lt = _local_tag(el.tag)
        if lt == "style":
            has_style_tag = True
            if css_rules:
                lines_css = []
                for sel, decls in css_rules:
                    d_str = "; ".join(f"{k}: {v}" for k, v in decls.items())
                    lines_css.append(f"{sel} {{ {d_str}; }}")
                el.text = "\n" + "\n".join(lines_css) + "\n"
        else:
            # Expand any inline `style="..."` or direct attributes containing `var(` / `light-dark(`
            if "style" in el.attrib and ("var(" in el.attrib["style"].lower() or "light-dark(" in el.attrib["style"].lower() or "font-family" in el.attrib["style"].lower()):
                in_decls = _parse_css_declarations(el.attrib["style"], css_vars, theme=theme)
                if in_decls:
                    el.attrib["style"] = "; ".join(f"{k}: {v}" for k, v in in_decls.items())
            for ak in ("fill", "stroke", "color", "font-family"):
                if ak in el.attrib:
                    av = str(el.attrib[ak])
                    if "var(" in av.lower() or "light-dark(" in av.lower():
                        el.attrib[ak] = _expand_css_value(av, css_vars, theme=theme)
                    if ak == "font-family":
                        el.attrib[ak] = _augment_cjk_font_family(el.attrib[ak])

    # Ensure root text elements inherit a valid CJK font stack even if no `<style>` existed
    if not has_style_tag:
        style_el = ET.Element(f"{{{SVG_NS}}}style")
        style_el.text = f"text {{ font-family: {_CJK_SANS_STACK}; }}"
        root.insert(0, style_el)

    # Inject solid backdrop when SVG is transparent so dark-theme colors never sit on blinding white
    if inject_backdrop and not _svg_has_opaque_backdrop(root, vw, vh, css_rules, css_vars, theme=theme):
        bg_hex = _SVG_DARK_BG_HEX if theme == "dark" else _SVG_LIGHT_BG_HEX
        bg_rect = ET.Element(
            f"{{{SVG_NS}}}rect",
            {
                "x": f"{vx:g}",
                "y": f"{vy:g}",
                "width": f"{vw:g}",
                "height": f"{vh:g}",
                "fill": bg_hex,
                "stroke": "none",
            },
        )
        insert_idx = 0
        for idx, ch in enumerate(list(root)):
            if _local_tag(ch.tag) in ("style", "defs", "title", "desc", "metadata"):
                insert_idx = idx + 1
            else:
                break
        root.insert(insert_idx, bg_rect)

    root.attrib["viewBox"] = f"{vx:g} {vy:g} {vw:g} {vh:g}"
    if remove_root_wh:
        root.attrib.pop("width", None)
        root.attrib.pop("height", None)
        existing_st = (root.attrib.get("style") or "").strip().rstrip(";")
        wh_override = "width: 100% !important; height: 100% !important; max-width: none !important; max-height: none !important; margin: 0 !important"
        root.attrib["style"] = f"{existing_st}; {wh_override}" if existing_st else wh_override
    else:
        scale = target_max_px / max(1.0, max(vw, vh))
        scale = max(1.0, min(scale, 4.0))
        root.attrib["width"] = str(max(64, int(round(vw * scale))))
        root.attrib["height"] = str(max(64, int(round(vh * scale))))

    xml_body = ET.tostring(root, encoding="unicode")
    if 'xmlns="' not in xml_body[:200]:
        xml_body = xml_body.replace("<svg", f'<svg xmlns="{SVG_NS}"', 1)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + xml_body, vw, vh

# Standard CSS/SVG named colors subset (covers common diagram colors)
_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "red": (239, 68, 68),
    "crimson": (220, 20, 60),
    "coral": (255, 127, 80),
    "tomato": (255, 99, 71),
    "orange": (249, 115, 22),
    "darkorange": (255, 140, 0),
    "gold": (234, 179, 8),
    "yellow": (250, 204, 21),
    "lime": (132, 204, 22),
    "limegreen": (50, 205, 50),
    "green": (34, 197, 94),
    "darkgreen": (22, 101, 52),
    "forestgreen": (34, 139, 34),
    "seagreen": (46, 139, 87),
    "teal": (20, 184, 166),
    "cyan": (6, 182, 212),
    "aqua": (6, 182, 212),
    "turquoise": (64, 224, 208),
    "skyblue": (56, 189, 248),
    "deepskyblue": (0, 191, 255),
    "dodgerblue": (30, 144, 255),
    "royalblue": (65, 105, 225),
    "steelblue": (70, 130, 180),
    "blue": (59, 130, 246),
    "darkblue": (30, 58, 138),
    "navy": (15, 23, 42),
    "midnightblue": (25, 25, 112),
    "indigo": (99, 102, 241),
    "slateblue": (106, 90, 205),
    "purple": (168, 85, 247),
    "violet": (139, 92, 246),
    "blueviolet": (138, 43, 226),
    "magenta": (217, 70, 239),
    "fuchsia": (217, 70, 239),
    "hotpink": (255, 105, 180),
    "pink": (244, 114, 182),
    "brown": (180, 83, 9),
    "saddlebrown": (139, 69, 19),
    "tan": (210, 180, 140),
    "wheat": (245, 222, 179),
    "beige": (245, 245, 220),
    "ivory": (255, 255, 240),
    "snow": (255, 250, 250),
    "whitesmoke": (245, 245, 245),
    "lightgray": (209, 213, 219),
    "lightgrey": (209, 213, 219),
    "silver": (192, 192, 192),
    "darkgray": (156, 163, 175),
    "darkgrey": (156, 163, 175),
    "gray": (107, 114, 128),
    "grey": (107, 114, 128),
    "dimgray": (75, 85, 99),
    "dimgrey": (75, 85, 99),
    "slategray": (100, 116, 139),
    "slategrey": (100, 116, 139),
    "darkslategray": (30, 41, 59),
    "darkslategrey": (30, 41, 59),
}

# Compact 5x7 ASCII bitmap font (packed 7 rows of 5-bit ints) for pure-Python fallback `<text>`
_FONT_5X7: dict[str, tuple[int, ...]] = {
    " ": (0, 0, 0, 0, 0, 0, 0),
    "!": (4, 4, 4, 4, 4, 0, 4),
    '"': (10, 10, 0, 0, 0, 0, 0),
    "#": (10, 31, 10, 10, 31, 10, 0),
    "$": (4, 15, 20, 14, 5, 30, 4),
    "%": (25, 26, 4, 8, 11, 19, 0),
    "&": (12, 18, 20, 8, 21, 18, 13),
    "'": (4, 4, 0, 0, 0, 0, 0),
    "(": (2, 4, 8, 8, 8, 4, 2),
    ")": (8, 4, 2, 2, 2, 4, 8),
    "*": (0, 4, 21, 14, 21, 4, 0),
    "+": (0, 4, 4, 31, 4, 4, 0),
    ",": (0, 0, 0, 0, 4, 4, 8),
    "-": (0, 0, 0, 31, 0, 0, 0),
    ".": (0, 0, 0, 0, 0, 4, 4),
    "/": (1, 2, 2, 4, 8, 8, 16),
    "0": (14, 17, 19, 21, 25, 17, 14),
    "1": (4, 12, 4, 4, 4, 4, 14),
    "2": (14, 17, 1, 6, 8, 16, 31),
    "3": (31, 2, 4, 6, 1, 17, 14),
    "4": (2, 6, 10, 18, 31, 2, 2),
    "5": (31, 16, 30, 1, 1, 17, 14),
    "6": (6, 8, 16, 30, 17, 17, 14),
    "7": (31, 1, 2, 4, 8, 8, 8),
    "8": (14, 17, 17, 14, 17, 17, 14),
    "9": (14, 17, 17, 15, 1, 2, 12),
    ":": (0, 4, 4, 0, 4, 4, 0),
    ";": (0, 4, 0, 0, 4, 4, 8),
    "<": (2, 4, 8, 16, 8, 4, 2),
    "=": (0, 0, 31, 0, 31, 0, 0),
    ">": (8, 4, 2, 1, 2, 4, 8),
    "?": (14, 17, 1, 2, 4, 0, 4),
    "@": (14, 17, 23, 21, 23, 16, 14),
    "A": (14, 17, 17, 31, 17, 17, 17),
    "B": (30, 17, 17, 30, 17, 17, 30),
    "C": (14, 17, 16, 16, 16, 17, 14),
    "D": (28, 18, 17, 17, 17, 18, 28),
    "E": (31, 16, 16, 30, 16, 16, 31),
    "F": (31, 16, 16, 30, 16, 16, 16),
    "G": (14, 17, 16, 23, 17, 17, 15),
    "H": (17, 17, 17, 31, 17, 17, 17),
    "I": (14, 4, 4, 4, 4, 4, 14),
    "J": (7, 2, 2, 2, 2, 18, 12),
    "K": (17, 18, 20, 24, 20, 18, 17),
    "L": (16, 16, 16, 16, 16, 16, 31),
    "M": (17, 27, 21, 21, 17, 17, 17),
    "N": (17, 25, 21, 19, 17, 17, 17),
    "O": (14, 17, 17, 17, 17, 17, 14),
    "P": (30, 17, 17, 30, 16, 16, 16),
    "Q": (14, 17, 17, 17, 21, 18, 13),
    "R": (30, 17, 17, 30, 20, 18, 17),
    "S": (15, 16, 16, 14, 1, 1, 30),
    "T": (31, 4, 4, 4, 4, 4, 4),
    "U": (17, 17, 17, 17, 17, 17, 14),
    "V": (17, 17, 17, 17, 17, 10, 4),
    "W": (17, 17, 17, 21, 21, 21, 10),
    "X": (17, 17, 10, 4, 10, 17, 17),
    "Y": (17, 17, 10, 4, 4, 4, 4),
    "Z": (31, 1, 2, 4, 8, 16, 31),
    "[": (14, 8, 8, 8, 8, 8, 14),
    "\\": (16, 8, 8, 4, 2, 2, 1),
    "]": (14, 2, 2, 2, 2, 2, 14),
    "^": (4, 10, 17, 0, 0, 0, 0),
    "_": (0, 0, 0, 0, 0, 0, 31),
    "|": (4, 4, 4, 4, 4, 4, 4),
}


@dataclass
class SvgBlock:
    index: int
    start: int
    end: int
    raw_svg: str
    clean_svg: str
    width: int
    height: int
    title: str
    texts: list[str]
    is_fenced: bool


def get_svg_render_mode() -> str:
    """Resolve effective SVG terminal rendering mode (`auto` | `ansi` | `kitty` | `iterm2` | `off`)."""
    env_m = os.environ.get("AGX_SVG_RENDER", "").strip().lower()
    if env_m in ("auto", "ansi", "kitty", "iterm2", "off", "false", "0", "none"):
        return "off" if env_m in ("off", "false", "0", "none") else env_m
    try:
        import user_config as _uc

        cfg = _uc.load_effective_config(include_env=True)
        val = str(((cfg.get("ui") or {}).get("svg_render")) or "auto").strip().lower()
        if val in ("auto", "ansi", "kitty", "iterm2", "off"):
            return val
    except Exception:  # noqa: BLE001
        pass
    return "auto"


def _svg_cache_dir() -> Path:
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    root = Path(xdg_cache).expanduser() if xdg_cache else (Path.home() / ".cache")
    d = root / "agx" / "svg"
    try:
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


def _parse_svg_length(raw: str | None, default: float = 0.0) -> float:
    if not raw:
        return default
    s = str(raw).strip().lower()
    if s.endswith("%"):
        return default
    m = re.match(r"^([+-]?(?:\d+\.?\d*|\.\d+))([a-z]*)$", s)
    if not m:
        return default
    val = float(m.group(1))
    unit = m.group(2)
    scale = {"": 1.0, "px": 1.0, "pt": 1.333333, "pc": 16.0, "mm": 3.779528, "cm": 37.79528, "in": 96.0}.get(unit, 1.0)
    return val * scale


def sanitize_svg_xml(raw_svg: str) -> tuple[str, int, int, str, list[str]]:
    """Validate and sanitize untrusted SVG XML.
    Returns `(clean_svg_xml, width_px, height_px, title, extracted_texts)`.
    Raises `ValueError` if not a valid or safe `<svg>`.
    """
    if not raw_svg or len(raw_svg) > 2_000_000:
        raise ValueError("SVG size out of bounds")
    if _XXE_PRECHECK_RE.search(raw_svg):
        raise ValueError("Rejected SVG with DOCTYPE/ENTITY declaration")

    m_svg = _RAW_SVG_RE.search(raw_svg)
    if not m_svg:
        raise ValueError("No <svg> element found")
    svg_src = m_svg.group(0).strip()

    # Inject default SVG xmlns if the model omitted it (required by macOS sips & strict renderers)
    open_tag_m = re.match(r"^<svg\b([^>]*)>", svg_src, re.IGNORECASE)
    if open_tag_m and "xmlns=" not in open_tag_m.group(1).lower():
        svg_src = svg_src[:4] + f' xmlns="{SVG_NS}"' + svg_src[4:]

    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    root = ET.fromstring(svg_src)
    if _local_tag(root.tag) != "svg":
        raise ValueError("Root element is not <svg>")

    forbidden_tags = {
        "script",
        "foreignobject",
        "iframe",
        "embed",
        "object",
        "audio",
        "video",
        "set",
        "animate",
        "animatecolor",
        "animatemotion",
        "animatetransform",
        "mpath",
        "feimage",
        "a",
    }
    title_text = ""
    texts: list[str] = []

    def _is_inline_hidden(elem: ET.Element) -> bool:
        if (elem.attrib.get("display") or "").strip().lower() == "none":
            return True
        if (elem.attrib.get("visibility") or "").strip().lower() in ("hidden", "collapse"):
            return True
        st_raw = (elem.attrib.get("style") or "").lower()
        if st_raw and re.search(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\b", st_raw):
            return True
        return False

    def _clean_elem(el: ET.Element, *, ancestor_hidden: bool = False) -> None:
        nonlocal title_text
        cur_hidden = ancestor_hidden or _is_inline_hidden(el)
        to_remove: list[ET.Element] = []
        for child in list(el):
            ctag = _local_tag(child.tag)
            if ctag in forbidden_tags:
                to_remove.append(child)
                continue
            child_hidden = cur_hidden or _is_inline_hidden(child)
            if ctag == "title" and not title_text and (child.text or "").strip():
                title_text = (child.text or "").strip()[:80]
            elif ctag in ("text", "tspan") and not child_hidden:
                t_val = "".join(child.itertext()).strip()
                if t_val and ctag == "text" and len(texts) < 24:
                    texts.append(re.sub(r"\s+", " ", t_val)[:80])
            if ctag == "style" and child.text:
                child.text = _sanitize_css_urls_and_imports(child.text)
            _clean_elem(child, ancestor_hidden=child_hidden)
        for bad in to_remove:
            el.remove(bad)

        bad_attrs: list[str] = []
        for ak, av in list(el.attrib.items()):
            ak_low = _local_tag(ak)
            av_s = str(av).strip()
            if ak_low.startswith("on") or ak_low == "base":
                bad_attrs.append(ak)
            elif ak_low in ("href", "src"):
                low_v = av_s.lower()
                if not (_SAFE_FRAGMENT_RE.fullmatch(av_s) or low_v.startswith("data:image/png;base64,") or low_v.startswith("data:image/jpeg;base64,")):
                    bad_attrs.append(ak)
            elif ak_low == "style":
                el.attrib[ak] = _sanitize_css_urls_and_imports(av_s)
            elif "url(" in _decode_css_escapes(_CSS_COMMENT_RE.sub("", av_s)).lower():
                sanitized_attr = _sanitize_css_urls_and_imports(av_s)
                if sanitized_attr == "none" or "none" in sanitized_attr:
                    bad_attrs.append(ak)
                else:
                    el.attrib[ak] = sanitized_attr
        for ba in bad_attrs:
            el.attrib.pop(ba, None)

    _clean_elem(root)

    vb_raw = root.attrib.get("viewBox") or root.attrib.get("viewbox") or ""
    vb_w, vb_h = 0.0, 0.0
    vb_parts = [p for p in re.split(r"[\s,]+", vb_raw.strip()) if p]
    if len(vb_parts) == 4:
        try:
            vb_w = max(0.0, float(vb_parts[2]))
            vb_h = max(0.0, float(vb_parts[3]))
        except ValueError:
            vb_w, vb_h = 0.0, 0.0

    attr_w = _parse_svg_length(root.attrib.get("width"), 0.0)
    attr_h = _parse_svg_length(root.attrib.get("height"), 0.0)
    eff_w = int(round(attr_w or vb_w or 480))
    eff_h = int(round(attr_h or vb_h or 280))
    eff_w = max(16, min(eff_w, 4096))
    eff_h = max(16, min(eff_h, 4096))

    if not vb_parts:
        root.attrib["viewBox"] = f"0 0 {eff_w} {eff_h}"
    # Ensure explicit pixel width/height on root so `sips` / `qlmanage` rasterize at crisp resolution
    scale_up = 1.0
    if max(eff_w, eff_h) < 360:
        scale_up = 360.0 / max(eff_w, eff_h)
    elif max(eff_w, eff_h) > 1024:
        scale_up = 1024.0 / max(eff_w, eff_h)
    rast_w = max(64, int(round(eff_w * scale_up)))
    rast_h = max(64, int(round(eff_h * scale_up)))
    root.attrib["width"] = str(rast_w)
    root.attrib["height"] = str(rast_h)

    xml_out = ET.tostring(root, encoding="unicode")
    if 'xmlns="' not in xml_out[:200]:
        xml_out = xml_out.replace("<svg", f'<svg xmlns="{SVG_NS}"', 1)
    return xml_out, eff_w, eff_h, title_text, texts


def extract_svg_blocks(markdown_text: str) -> list[SvgBlock]:
    """Locate all renderable SVG blocks (fenced, data-URI, or standalone inline `<svg>`) in a chat response."""
    if not markdown_text or ("<svg" not in markdown_text.lower() and "image/svg+xml" not in markdown_text.lower()):
        return []

    spans: list[tuple[int, int, str, bool, str]] = []
    occupied: list[tuple[int, int]] = []

    for fm in _FENCED_BLOCK_RE.finditer(markdown_text):
        f_start, f_end = fm.start(), fm.end()
        occupied.append((f_start, f_end))
        info = (fm.group("info") or "").strip()
        lang = info.split()[0].lower() if info else ""
        body = (fm.group("body") or "").strip()
        if lang in ("svg", "xml", "html", "") and info.lower() in ("svg", "xml", "html", ""):
            stripped_body = re.sub(r"^(?:<\?xml[^>]*\?>\s*|<!--[\s\S]*?-->\s*)*", "", body, flags=re.IGNORECASE)
            if stripped_body.lower().startswith("<svg") and "</svg>" in stripped_body.lower():
                spans.append((f_start, f_end, stripped_body, True, ""))

    def _overlaps_occupied(s: int, e: int) -> bool:
        return any(not (e <= os_s or s >= os_e) for os_s, os_e in occupied)

    for ic in _INLINE_CODE_RE.finditer(markdown_text):
        if not _overlaps_occupied(ic.start(), ic.end()):
            occupied.append((ic.start(), ic.end()))

    for dm in _DATA_URI_SVG_RE.finditer(markdown_text):
        if _overlaps_occupied(dm.start(), dm.end()):
            continue
        meta = (dm.group("meta") or "").lower()
        payload = dm.group("payload") or ""
        try:
            if ";base64" in meta:
                decoded = base64.b64decode(payload).decode("utf-8", errors="replace")
            else:
                decoded = urllib.parse.unquote(payload)
        except Exception:  # noqa: BLE001
            continue
        if "<svg" in decoded.lower():
            occupied.append((dm.start(), dm.end()))
            spans.append((dm.start(), dm.end(), decoded, True, (dm.group("alt") or "").strip()))

    for rm in _RAW_SVG_RE.finditer(markdown_text):
        if _overlaps_occupied(rm.start(), rm.end()):
            continue
        spans.append((rm.start(), rm.end(), rm.group(0), False, ""))

    spans.sort(key=lambda x: x[0])
    blocks: list[SvgBlock] = []
    for idx, (s_pos, e_pos, raw_s, is_f, alt_title) in enumerate(spans, start=1):
        try:
            clean_s, w, h, t_title, txts = sanitize_svg_xml(raw_s)
        except Exception:  # noqa: BLE001
            continue
        blocks.append(
            SvgBlock(
                index=len(blocks) + 1,
                start=s_pos,
                end=e_pos,
                raw_svg=raw_s,
                clean_svg=clean_s,
                width=w,
                height=h,
                title=t_title or alt_title,
                texts=txts,
                is_fenced=is_f,
            )
        )
    return blocks


# ---------------------------------------------------------------------------
# Pure-Python Stdlib PNG Encoder & Decoder (supports all 5 PNG scanline filters)
# ---------------------------------------------------------------------------


def encode_rgba_to_png(width: int, height: int, rgba: bytes | bytearray) -> bytes:
    """Encode a `width * height * 4` RGBA buffer into a valid PNG byte stream using stdlib `zlib`."""
    stride = width * 4
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        row_off = y * stride
        raw_rows.extend(rgba[row_off : row_off + stride])

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype)
        crc = zlib.crc32(data, crc) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png_to_rgba(png_bytes: bytes) -> tuple[int, int, bytearray]:
    """Decode non-interlaced 8-bit/16-bit PNG (`color_type` 0, 2, 3, 4, 6) into 8-bit RGBA."""
    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid PNG signature")
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    plte = b""
    trns = b""
    idat_parts: list[bytes] = []

    while pos + 8 <= len(png_bytes):
        ln, ctype = struct.unpack(">I4s", png_bytes[pos : pos + 8])
        cdata = png_bytes[pos + 8 : pos + 8 + ln]
        pos += 12 + ln
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", cdata)
        elif ctype == b"PLTE":
            plte = cdata
        elif ctype == b"tRNS":
            trns = cdata
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break

    if width <= 0 or height <= 0 or interlace != 0 or bit_depth not in (8, 16):
        raise ValueError(f"Unsupported PNG format ({width}x{height}, depth={bit_depth}, interlace={interlace})")

    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type, 0)
    if channels == 0:
        raise ValueError(f"Unsupported PNG color_type={color_type}")

    bytes_per_sample = 2 if bit_depth == 16 else 1
    bpp = channels * bytes_per_sample
    row_bytes = width * bpp
    raw = zlib.decompress(b"".join(idat_parts))
    expected_min = height * (1 + row_bytes)
    if len(raw) < expected_min:
        raise ValueError("Truncated PNG IDAT stream")

    prev_row = bytearray(row_bytes)
    cur_row = bytearray(row_bytes)
    out_rgba = bytearray(width * height * 4)
    src_off = 0

    for y in range(height):
        ftype = raw[src_off]
        src_off += 1
        row_slice = raw[src_off : src_off + row_bytes]
        src_off += row_bytes

        if ftype == 0:
            cur_row[:] = row_slice
        elif ftype == 1:  # Sub
            for i in range(row_bytes):
                left = cur_row[i - bpp] if i >= bpp else 0
                cur_row[i] = (row_slice[i] + left) & 0xFF
        elif ftype == 2:  # Up
            for i in range(row_bytes):
                cur_row[i] = (row_slice[i] + prev_row[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(row_bytes):
                left = cur_row[i - bpp] if i >= bpp else 0
                cur_row[i] = (row_slice[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(row_bytes):
                left = cur_row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                cur_row[i] = (row_slice[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Invalid PNG scanline filter {ftype}")

        dst_base = y * width * 4
        step = bytes_per_sample
        if color_type == 6:  # RGBA
            if step == 1:
                out_rgba[dst_base : dst_base + width * 4] = cur_row
            else:
                for x in range(width):
                    si = x * 8
                    di = dst_base + x * 4
                    out_rgba[di] = cur_row[si]
                    out_rgba[di + 1] = cur_row[si + 2]
                    out_rgba[di + 2] = cur_row[si + 4]
                    out_rgba[di + 3] = cur_row[si + 6]
        elif color_type == 2:  # RGB
            for x in range(width):
                si = x * 3 * step
                di = dst_base + x * 4
                out_rgba[di] = cur_row[si]
                out_rgba[di + 1] = cur_row[si + step]
                out_rgba[di + 2] = cur_row[si + 2 * step]
                out_rgba[di + 3] = 255
        elif color_type == 0:  # Grayscale
            for x in range(width):
                g = cur_row[x * step]
                di = dst_base + x * 4
                out_rgba[di] = g
                out_rgba[di + 1] = g
                out_rgba[di + 2] = g
                out_rgba[di + 3] = 255
        elif color_type == 4:  # Gray + Alpha
            for x in range(width):
                si = x * 2 * step
                di = dst_base + x * 4
                g = cur_row[si]
                out_rgba[di] = g
                out_rgba[di + 1] = g
                out_rgba[di + 2] = g
                out_rgba[di + 3] = cur_row[si + step]
        elif color_type == 3:  # Indexed Palette
            for x in range(width):
                pidx = cur_row[x]
                di = dst_base + x * 4
                if pidx * 3 + 2 < len(plte):
                    out_rgba[di] = plte[pidx * 3]
                    out_rgba[di + 1] = plte[pidx * 3 + 1]
                    out_rgba[di + 2] = plte[pidx * 3 + 2]
                out_rgba[di + 3] = trns[pidx] if pidx < len(trns) else 255

        prev_row[:] = cur_row

    return width, height, out_rgba


# ---------------------------------------------------------------------------
# Tier 2: Pure-Python Stdlib 2D Vector SVG Fallback Rasterizer
# ---------------------------------------------------------------------------


def _parse_color(raw: str | None, defs_grads: dict[str, tuple[int, int, int, int]]) -> tuple[int, int, int, int] | None:
    if not raw:
        return None
    s = raw.strip().lower()
    if s in ("none", "transparent"):
        return (0, 0, 0, 0) if s == "transparent" else None
    if s.startswith("url("):
        m = re.search(r"#([a-zA-Z0-9_.:-]+)", raw)
        if m and m.group(1) in defs_grads:
            return defs_grads[m.group(1)]
        return (56, 189, 248, 255)
    if s.startswith("#"):
        h = s[1:]
        if len(h) == 3 and all(c in "0123456789abcdef" for c in h):
            return (int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16), 255)
        if len(h) == 6 and all(c in "0123456789abcdef" for c in h):
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 255)
        if len(h) == 8 and all(c in "0123456789abcdef" for c in h):
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), int(h[6:8], 16))
    m_rgb = re.match(r"^rgba?\(\s*([^)]+)\)$", s)
    if m_rgb:
        parts = [p.strip() for p in re.split(r"[\s,/]+", m_rgb.group(1)) if p.strip()]
        if len(parts) >= 3:
            try:
                vals = []
                for p in parts[:3]:
                    vals.append(int(round(float(p[:-1]) * 2.55)) if p.endswith("%") else int(round(float(p))))
                alpha = 255
                if len(parts) >= 4:
                    ap = parts[3]
                    alpha = int(round(float(ap[:-1]) * 2.55)) if ap.endswith("%") else int(round(float(ap) * (255.0 if float(ap) <= 1.0 else 1.0)))
                return (max(0, min(vals[0], 255)), max(0, min(vals[1], 255)), max(0, min(vals[2], 255)), max(0, min(alpha, 255)))
            except ValueError:
                pass
    if s in _NAMED_COLORS:
        r, g, b = _NAMED_COLORS[s]
        return (r, g, b, 255)
    return (226, 232, 240, 255)


def _mul_mat(m1: tuple[float, ...], m2: tuple[float, ...]) -> tuple[float, ...]:
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def _parse_transform(raw: str | None) -> tuple[float, ...]:
    mat = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    if not raw:
        return mat
    for fn, arg_s in re.findall(r"([a-zA-Z]+)\s*\(([^)]*)\)", raw):
        nums = [float(x) for x in re.findall(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?", arg_s, re.I)]
        fl = fn.lower()
        cur = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        if fl == "translate" and nums:
            tx = nums[0]
            ty = nums[1] if len(nums) > 1 else 0.0
            cur = (1.0, 0.0, 0.0, 1.0, tx, ty)
        elif fl == "scale" and nums:
            sx = nums[0]
            sy = nums[1] if len(nums) > 1 else sx
            cur = (sx, 0.0, 0.0, sy, 0.0, 0.0)
        elif fl == "rotate" and nums:
            ang = math.radians(nums[0])
            ca, sa = math.cos(ang), math.sin(ang)
            if len(nums) >= 3:
                cx, cy = nums[1], nums[2]
                cur = _mul_mat(_mul_mat((1, 0, 0, 1, cx, cy), (ca, sa, -sa, ca, 0, 0)), (1, 0, 0, 1, -cx, -cy))
            else:
                cur = (ca, sa, -sa, ca, 0.0, 0.0)
        elif fl == "matrix" and len(nums) >= 6:
            cur = tuple(nums[:6])
        mat = _mul_mat(mat, cur)
    return mat


def _apply_mat(mat: tuple[float, ...], x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = mat
    return (a * x + c * y + e, b * x + d * y + f)


def _flatten_svg_path(d_str: str) -> list[tuple[list[tuple[float, float]], bool]]:
    """Flatten SVG `<path d='...'>` commands (M/L/H/V/C/S/Q/T/A/Z) into polylines `(points, closed)`."""
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?", d_str)
    subpaths: list[tuple[list[tuple[float, float]], bool]] = []
    cur_pts: list[tuple[float, float]] = []
    cx = cy = sx = sy = 0.0
    prev_ctrl: tuple[float, float] | None = None
    prev_cmd = ""
    i = 0

    def _next_num() -> float:
        nonlocal i
        val = float(tokens[i])
        i += 1
        return val

    def _has_num() -> bool:
        return i < len(tokens) and not tokens[i].isalpha()

    cmd = ""
    while i < len(tokens):
        if tokens[i].isalpha():
            cmd = tokens[i]
            i += 1
        elif not cmd:
            i += 1
            continue

        is_rel = cmd.islower()
        cu = cmd.upper()

        if cu == "M":
            if cur_pts:
                subpaths.append((cur_pts, False))
            nx, ny = _next_num(), _next_num()
            if is_rel:
                nx += cx
                ny += cy
            cx, cy = nx, ny
            sx, sy = cx, cy
            cur_pts = [(cx, cy)]
            cmd = "l" if is_rel else "L"
            prev_ctrl = None
        elif cu == "Z":
            if cur_pts:
                cur_pts.append((sx, sy))
                subpaths.append((cur_pts, True))
                cur_pts = []
            cx, cy = sx, sy
            prev_ctrl = None
        elif cu == "L":
            while _has_num():
                nx, ny = _next_num(), _next_num()
                if is_rel:
                    nx += cx
                    ny += cy
                cx, cy = nx, ny
                cur_pts.append((cx, cy))
            prev_ctrl = None
        elif cu == "H":
            while _has_num():
                nx = _next_num()
                cx = cx + nx if is_rel else nx
                cur_pts.append((cx, cy))
            prev_ctrl = None
        elif cu == "V":
            while _has_num():
                ny = _next_num()
                cy = cy + ny if is_rel else ny
                cur_pts.append((cx, cy))
            prev_ctrl = None
        elif cu in ("C", "S"):
            while _has_num():
                if cu == "C":
                    x1, y1 = _next_num(), _next_num()
                    if is_rel:
                        x1 += cx
                        y1 += cy
                else:
                    if prev_cmd.upper() in ("C", "S") and prev_ctrl is not None:
                        x1, y1 = 2 * cx - prev_ctrl[0], 2 * cy - prev_ctrl[1]
                    else:
                        x1, y1 = cx, cy
                x2, y2, nx, ny = _next_num(), _next_num(), _next_num(), _next_num()
                if is_rel:
                    x2 += cx
                    y2 += cy
                    nx += cx
                    ny += cy
                steps = 14
                for st in range(1, steps + 1):
                    t = st / steps
                    mt = 1.0 - t
                    px = mt**3 * cx + 3 * mt**2 * t * x1 + 3 * mt * t**2 * x2 + t**3 * nx
                    py = mt**3 * cy + 3 * mt**2 * t * y1 + 3 * mt * t**2 * y2 + t**3 * ny
                    cur_pts.append((px, py))
                prev_ctrl = (x2, y2)
                cx, cy = nx, ny
                prev_cmd = cmd
            continue
        elif cu in ("Q", "T"):
            while _has_num():
                if cu == "Q":
                    x1, y1 = _next_num(), _next_num()
                    if is_rel:
                        x1 += cx
                        y1 += cy
                else:
                    if prev_cmd.upper() in ("Q", "T") and prev_ctrl is not None:
                        x1, y1 = 2 * cx - prev_ctrl[0], 2 * cy - prev_ctrl[1]
                    else:
                        x1, y1 = cx, cy
                nx, ny = _next_num(), _next_num()
                if is_rel:
                    nx += cx
                    ny += cy
                steps = 10
                for st in range(1, steps + 1):
                    t = st / steps
                    mt = 1.0 - t
                    px = mt * mt * cx + 2 * mt * t * x1 + t * t * nx
                    py = mt * mt * cy + 2 * mt * t * y1 + t * t * ny
                    cur_pts.append((px, py))
                prev_ctrl = (x1, y1)
                cx, cy = nx, ny
                prev_cmd = cmd
            continue
        elif cu == "A":
            while _has_num():
                rx = abs(_next_num())
                ry = abs(_next_num())
                phi = math.radians(_next_num())
                fa = 1 if _next_num() != 0.0 else 0
                fs = 1 if _next_num() != 0.0 else 0
                nx, ny = _next_num(), _next_num()
                if is_rel:
                    nx += cx
                    ny += cy
                if rx < 1e-6 or ry < 1e-6 or (abs(nx - cx) < 1e-6 and abs(ny - cy) < 1e-6):
                    cur_pts.append((nx, ny))
                else:
                    # SVG F.6.5 endpoint-to-center parameterization
                    c_phi, s_phi = math.cos(phi), math.sin(phi)
                    dx2, dy2 = (cx - nx) / 2.0, (cy - ny) / 2.0
                    x1p = c_phi * dx2 + s_phi * dy2
                    y1p = -s_phi * dx2 + c_phi * dy2
                    lam = (x1p * x1p) / (rx * rx) + (y1p * y1p) / (ry * ry)
                    if lam > 1.0:
                        sl = math.sqrt(lam)
                        rx *= sl
                        ry *= sl
                    num = max(0.0, rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p)
                    den = max(1e-9, rx * rx * y1p * y1p + ry * ry * x1p * x1p)
                    coef = math.sqrt(num / den) * (-1.0 if fa == fs else 1.0)
                    cxp = coef * (rx * y1p / ry)
                    cyp = coef * (-ry * x1p / rx)
                    ccx = c_phi * cxp - s_phi * cyp + (cx + nx) / 2.0
                    ccy = s_phi * cxp + c_phi * cyp + (cy + ny) / 2.0

                    def _ang(ux: float, uy: float, vx: float, vy: float) -> float:
                        dot = ux * vx + uy * vy
                        ln = max(1e-9, math.hypot(ux, uy) * math.hypot(vx, vy))
                        a = math.acos(max(-1.0, min(1.0, dot / ln)))
                        return -a if (ux * vy - uy * vx) < 0 else a

                    th1 = _ang(1.0, 0.0, (x1p - cxp) / rx, (y1p - cyp) / ry)
                    dth = _ang((x1p - cxp) / rx, (y1p - cyp) / ry, (-x1p - cxp) / rx, (-y1p - cyp) / ry)
                    if fs == 0 and dth > 0:
                        dth -= 2 * math.pi
                    elif fs == 1 and dth < 0:
                        dth += 2 * math.pi
                    steps = max(8, int(abs(dth) * 12))
                    for st in range(1, steps + 1):
                        th = th1 + dth * (st / steps)
                        ct, st_sin = math.cos(th), math.sin(th)
                        px = c_phi * rx * ct - s_phi * ry * st_sin + ccx
                        py = s_phi * rx * ct + c_phi * ry * st_sin + ccy
                        cur_pts.append((px, py))
                cx, cy = nx, ny
            prev_ctrl = None
        else:
            break
        prev_cmd = cmd

    if cur_pts:
        subpaths.append((cur_pts, False))
    return subpaths


def _pure_python_rasterize_svg(clean_svg: str, out_w: int = 320) -> tuple[int, int, bytearray]:
    """Pure-stdlib 2x-supersampled vector SVG rasterizer (fallback when OS CLI rasterizers are absent)."""
    root = ET.fromstring(clean_svg)
    vb_parts = [float(p) for p in re.split(r"[\s,]+", (root.attrib.get("viewBox") or "0 0 320 200").strip()) if p]
    if len(vb_parts) == 4 and vb_parts[2] > 0 and vb_parts[3] > 0:
        min_x, min_y, vb_w, vb_h = vb_parts
    else:
        min_x, min_y, vb_w, vb_h = 0.0, 0.0, 320.0, 200.0

    aspect = max(0.15, min(vb_h / vb_w, 4.0))
    w = max(48, min(out_w, 420))
    h = max(24, int(round(w * aspect)))
    # 2x supersampling for crisp anti-aliased edges
    sw, sh = w * 2, h * 2
    buf = bytearray(sw * sh * 4)

    sx_scale = sw / vb_w
    sy_scale = sh / vb_h
    root_mat = (sx_scale, 0.0, 0.0, sy_scale, -min_x * sx_scale, -min_y * sy_scale)
    css_vars, css_rules = _parse_svg_stylesheet(root, theme="dark")

    defs_grads: dict[str, tuple[int, int, int, int]] = {}
    for el in root.iter():
        lt = _local_tag(el.tag)
        if lt in ("lineargradient", "radialgradient") and el.attrib.get("id"):
            stops = []
            for st in el:
                if _local_tag(st.tag) == "stop":
                    sc = st.attrib.get("stop-color") or ""
                    if not sc and "style" in st.attrib:
                        m = re.search(r"stop-color\s*:\s*([^;]+)", st.attrib["style"], re.I)
                        if m:
                            sc = m.group(1)
                    c_parsed = _parse_color(sc, {})
                    if c_parsed:
                        stops.append(c_parsed)
            if stops:
                r = sum(c[0] for c in stops) // len(stops)
                g = sum(c[1] for c in stops) // len(stops)
                b = sum(c[2] for c in stops) // len(stops)
                defs_grads[el.attrib["id"]] = (r, g, b, 255)

    def _blend_px(px: int, py: int, r: int, g: int, b: int, a: int) -> None:
        if px < 0 or py < 0 or px >= sw or py >= sh or a <= 0:
            return
        idx = (py * sw + px) * 4
        da = buf[idx + 3]
        if a >= 255 or da == 0:
            buf[idx] = r
            buf[idx + 1] = g
            buf[idx + 2] = b
            buf[idx + 3] = max(a, da)
            return
        sa = a / 255.0
        inv = 1.0 - sa
        out_a = sa + (da / 255.0) * inv
        if out_a <= 1e-6:
            return
        buf[idx] = int(min(255, (r * sa + buf[idx] * (da / 255.0) * inv) / out_a))
        buf[idx + 1] = int(min(255, (g * sa + buf[idx + 1] * (da / 255.0) * inv) / out_a))
        buf[idx + 2] = int(min(255, (b * sa + buf[idx + 2] * (da / 255.0) * inv) / out_a))
        buf[idx + 3] = int(min(255, out_a * 255.0))

    def _fill_poly(pts: list[tuple[float, float]], col: tuple[int, int, int, int]) -> None:
        if len(pts) < 3 or col[3] <= 0:
            return
        ys = [p[1] for p in pts]
        y_min = max(0, int(math.floor(min(ys))))
        y_max = min(sh - 1, int(math.ceil(max(ys))))
        r, g, b, a = col
        n = len(pts)
        for py in range(y_min, y_max + 1):
            scan_y = py + 0.5
            xs: list[float] = []
            for k in range(n):
                x1, y1 = pts[k]
                x2, y2 = pts[(k + 1) % n]
                if (y1 <= scan_y < y2) or (y2 <= scan_y < y1):
                    xs.append(x1 + (scan_y - y1) * (x2 - x1) / (y2 - y1))
            xs.sort()
            for k in range(0, len(xs) - 1, 2):
                xa = max(0, int(math.ceil(xs[k] - 0.5)))
                xb = min(sw - 1, int(math.floor(xs[k + 1] + 0.5)))
                for px in range(xa, xb + 1):
                    _blend_px(px, py, r, g, b, a)

    def _stroke_poly(pts: list[tuple[float, float]], col: tuple[int, int, int, int], width_px: float, closed: bool) -> None:
        if len(pts) < 2 or col[3] <= 0 or width_px <= 0:
            return
        r, g, b, a = col
        rad = max(0.6, width_px * 0.5)
        irad = int(math.ceil(rad))
        rad_sq = rad * rad
        count = len(pts) if closed else len(pts) - 1
        for k in range(count):
            x1, y1 = pts[k]
            x2, y2 = pts[(k + 1) % len(pts)]
            dist = max(1.0, math.hypot(x2 - x1, y2 - y1))
            steps = int(math.ceil(dist * 1.5))
            for s in range(steps + 1):
                t = s / steps
                cx_p = x1 + (x2 - x1) * t
                cy_p = y1 + (y2 - y1) * t
                ix, iy = int(round(cx_p)), int(round(cy_p))
                for dy in range(-irad, irad + 1):
                    for dx in range(-irad, irad + 1):
                        if dx * dx + dy * dy <= rad_sq:
                            _blend_px(ix + dx, iy + dy, r, g, b, a)

    def _style_map(el: ET.Element, inherited: dict[str, str], anc: tuple[tuple[str, set[str], str], ...]) -> dict[str, str]:
        return _resolve_element_style(el, inherited, css_rules, css_vars, theme="dark", ancestors=anc)

    def _draw_arrow_tip(p_prev: tuple[float, float], p_end: tuple[float, float], col: tuple[int, int, int, int], width_px: float) -> None:
        dx = p_end[0] - p_prev[0]
        dy = p_end[1] - p_prev[1]
        dist = math.hypot(dx, dy)
        if dist < 1e-3:
            return
        ux, uy = dx / dist, dy / dist
        alen = max(6.0, width_px * 3.2)
        awid = alen * 0.55
        bx, by = p_end[0] - ux * alen, p_end[1] - uy * alen
        p1 = (bx - uy * awid, by + ux * awid)
        p2 = (bx + uy * awid, by - ux * awid)
        _stroke_poly([p1, p_end, p2], col, max(1.2, width_px), False)

    def _walk(el: ET.Element, mat: tuple[float, ...], inh: dict[str, str], anc: tuple[tuple[str, set[str], str], ...] = ()) -> None:
        lt = _local_tag(el.tag)
        if lt in ("defs", "style", "title", "desc", "metadata", "marker"):
            return
        cur_mat = _mul_mat(mat, _parse_transform(el.attrib.get("transform")))
        st = _style_map(el, inh, anc)
        if (st.get("display") or "").lower() == "none" or (st.get("visibility") or "").lower() == "hidden":
            return
        try:
            op = max(0.0, min(1.0, float(st.get("opacity") or 1.0)))
        except ValueError:
            op = 1.0
        try:
            f_op = op * max(0.0, min(1.0, float(st.get("fill-opacity") or 1.0)))
        except ValueError:
            f_op = op
        try:
            s_op = op * max(0.0, min(1.0, float(st.get("stroke-opacity") or 1.0)))
        except ValueError:
            s_op = op

        raw_fill = st.get("fill", "#E2E8F0")
        fill_c = _parse_color(raw_fill, defs_grads)
        if fill_c:
            fill_c = (fill_c[0], fill_c[1], fill_c[2], int(round(fill_c[3] * f_op)))
        stroke_c = _parse_color(st.get("stroke", "none"), defs_grads)
        if stroke_c:
            stroke_c = (stroke_c[0], stroke_c[1], stroke_c[2], int(round(stroke_c[3] * s_op)))
        sw_val = _parse_svg_length(st.get("stroke-width"), 1.0) * math.hypot(cur_mat[0], cur_mat[1])

        polys: list[tuple[list[tuple[float, float]], bool]] = []
        if lt == "rect":
            x = _parse_svg_length(el.attrib.get("x"), 0.0)
            y = _parse_svg_length(el.attrib.get("y"), 0.0)
            rw = _parse_svg_length(el.attrib.get("width"), 0.0)
            rh = _parse_svg_length(el.attrib.get("height"), 0.0)
            rx = min(_parse_svg_length(el.attrib.get("rx"), 0.0), rw * 0.5)
            ry = min(_parse_svg_length(el.attrib.get("ry"), rx), rh * 0.5)
            if rw > 0 and rh > 0:
                if rx > 0.5 and ry > 0.5:
                    pts_r: list[tuple[float, float]] = []
                    corners = [
                        (x + rw - rx, y + ry, -math.pi / 2, 0.0),
                        (x + rw - rx, y + rh - ry, 0.0, math.pi / 2),
                        (x + rx, y + rh - ry, math.pi / 2, math.pi),
                        (x + rx, y + ry, math.pi, 1.5 * math.pi),
                    ]
                    for ccx, ccy, a0, a1 in corners:
                        for step in range(7):
                            ang = a0 + (a1 - a0) * (step / 6.0)
                            pts_r.append(_apply_mat(cur_mat, ccx + rx * math.cos(ang), ccy + ry * math.sin(ang)))
                    polys.append((pts_r, True))
                else:
                    raw_pts = [(x, y), (x + rw, y), (x + rw, y + rh), (x, y + rh)]
                    polys.append(([_apply_mat(cur_mat, px, py) for px, py in raw_pts], True))
        elif lt in ("circle", "ellipse"):
            cx = _parse_svg_length(el.attrib.get("cx"), 0.0)
            cy = _parse_svg_length(el.attrib.get("cy"), 0.0)
            rx = _parse_svg_length(el.attrib.get("r" if lt == "circle" else "rx"), 0.0)
            ry = rx if lt == "circle" else _parse_svg_length(el.attrib.get("ry"), 0.0)
            if rx > 0 and ry > 0:
                c_pts = [
                    _apply_mat(cur_mat, cx + rx * math.cos(2 * math.pi * k / 36.0), cy + ry * math.sin(2 * math.pi * k / 36.0))
                    for k in range(36)
                ]
                polys.append((c_pts, True))
        elif lt == "line":
            x1 = _parse_svg_length(el.attrib.get("x1"), 0.0)
            y1 = _parse_svg_length(el.attrib.get("y1"), 0.0)
            x2 = _parse_svg_length(el.attrib.get("x2"), 0.0)
            y2 = _parse_svg_length(el.attrib.get("y2"), 0.0)
            polys.append(([_apply_mat(cur_mat, x1, y1), _apply_mat(cur_mat, x2, y2)], False))
            fill_c = None
        elif lt in ("polyline", "polygon"):
            nums = [float(v) for v in re.findall(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?", el.attrib.get("points") or "")]
            p_pts = [_apply_mat(cur_mat, nums[k], nums[k + 1]) for k in range(0, len(nums) - 1, 2)]
            polys.append((p_pts, lt == "polygon"))
            if lt == "polyline" and "fill" not in el.attrib and "fill" not in (el.attrib.get("style") or ""):
                fill_c = None
        elif lt == "path":
            for sp_pts, closed in _flatten_svg_path(el.attrib.get("d") or ""):
                polys.append(([_apply_mat(cur_mat, px, py) for px, py in sp_pts], closed))
        elif lt == "text":
            txt_s = re.sub(r"\s+", " ", "".join(el.itertext()).strip())
            if txt_s and fill_c:
                tx = _parse_svg_length(el.attrib.get("x"), 0.0)
                ty = _parse_svg_length(el.attrib.get("y"), 16.0)
                fsize = max(8.0, _parse_svg_length(st.get("font-size"), 14.0))
                px0, py0 = _apply_mat(cur_mat, tx, ty)
                scale_g = max(1, int(round((fsize * math.hypot(cur_mat[0], cur_mat[1])) / 9.0)))
                cur_x = int(round(px0))
                base_y = int(round(py0)) - 7 * scale_g
                r, g, b, a = fill_c
                for ch in txt_s[:64]:
                    glyph = _FONT_5X7.get(ch.upper())
                    if glyph is not None:
                        for gy, mask in enumerate(glyph):
                            for gx in range(5):
                                if mask & (1 << (4 - gx)):
                                    for sy_i in range(scale_g):
                                        for sx_i in range(scale_g):
                                            _blend_px(cur_x + gx * scale_g + sx_i, base_y + gy * scale_g + sy_i, r, g, b, a)
                        cur_x += 6 * scale_g
                    elif ord(ch) > 127:
                        # Compact CJK glyph box indicator in fallback rasterizer (exact text is also shown below canvas)
                        for gy in range(1, 6):
                            for gx in range(1, 7):
                                if gy in (1, 3, 5) or gx in (1, 4, 6):
                                    for sy_i in range(scale_g):
                                        for sx_i in range(scale_g):
                                            _blend_px(cur_x + gx * scale_g + sx_i, base_y + gy * scale_g + sy_i, r, g, b, a)
                        cur_x += 8 * scale_g

        has_marker_end = bool((st.get("marker-end") or "").strip() and (st.get("marker-end") or "").strip().lower() != "none")
        for pts, closed in polys:
            if fill_c and len(pts) >= 3:
                _fill_poly(pts, fill_c)
            if stroke_c:
                _stroke_poly(pts, stroke_c, sw_val, closed)
                if has_marker_end and not closed and len(pts) >= 2:
                    _draw_arrow_tip(pts[-2], pts[-1], stroke_c, sw_val)

        if lt != "text":
            next_anc = (*anc, (lt, {c for c in (el.attrib.get("class") or "").split() if c}, (el.attrib.get("id") or "").strip()))
            for child in el:
                _walk(child, cur_mat, st, next_anc)

    _walk(root, root_mat, {})
    # Downsample 2x supersampled buffer to `(w, h)`
    down = downsample_rgba_box(sw, sh, buf, w, h, bg_rgb=None)
    return w, h, down


# ---------------------------------------------------------------------------
# Multi-Tier Rasterization + Auto-Contrast Compositing + Terminal/TUI/MCP Output
# ---------------------------------------------------------------------------


def _crop_qlmanage_square_png(png_bytes: bytes, vb_w: float, vb_h: float) -> bytes:
    """Crop white padding around macOS `qlmanage` square thumbnail output according to exact SVG `viewBox` aspect."""
    if vb_w <= 0 or vb_h <= 0:
        return png_bytes
    pw, ph, rgba = decode_png_to_rgba(png_bytes)
    if abs(pw - ph) > 2:
        return png_bytes
    ratio = vb_w / vb_h
    if abs(ratio - 1.0) <= 0.015:
        return png_bytes
    def _row_has_ink(y_idx: int) -> bool:
        step_x = max(1, pw // 24)
        base = y_idx * pw * 4
        for x_idx in range(0, pw, step_x):
            off = base + x_idx * 4
            if rgba[off] < 252 or rgba[off + 1] < 252 or rgba[off + 2] < 252 or rgba[off + 3] < 252:
                return True
        return False

    def _col_has_ink(x_idx: int) -> bool:
        step_y = max(1, ph // 24)
        for y_idx in range(0, ph, step_y):
            off = (y_idx * pw + x_idx) * 4
            if rgba[off] < 252 or rgba[off + 1] < 252 or rgba[off + 2] < 252 or rgba[off + 3] < 252:
                return True
        return False

    if vb_w >= vb_h:
        cw = pw
        ch = max(1, min(ph, int(round(pw * vb_h / vb_w))))
        x0 = 0
        top_ink = next((y for y in range(ph) if _row_has_ink(y)), None)
        bot_ink = next((y for y in range(ph - 1, -1, -1) if _row_has_ink(y)), None)
        if top_ink is not None and bot_ink is not None and bot_ink >= top_ink:
            center_y = (top_ink + bot_ink + 1) // 2
            y0 = max(0, min(ph - ch, center_y - ch // 2))
        else:
            y0 = max(0, (ph - ch) // 2)
    else:
        ch = ph
        cw = max(1, min(pw, int(round(ph * vb_w / vb_h))))
        left_ink = next((x for x in range(pw) if _col_has_ink(x)), None)
        right_ink = next((x for x in range(pw - 1, -1, -1) if _col_has_ink(x)), None)
        if left_ink is not None and right_ink is not None and right_ink >= left_ink:
            center_x = (left_ink + right_ink + 1) // 2
            x0 = max(0, min(pw - cw, center_x - cw // 2))
        else:
            x0 = max(0, (pw - cw) // 2)
        y0 = 0
    if cw == pw and ch == ph:
        return png_bytes
    cropped = bytearray(cw * ch * 4)
    row_bytes = cw * 4
    for dy in range(ch):
        src_off = ((y0 + dy) * pw + x0) * 4
        dst_off = dy * row_bytes
        cropped[dst_off : dst_off + row_bytes] = rgba[src_off : src_off + row_bytes]
    return encode_rgba_to_png(cw, ch, cropped)


def _try_native_cli_rasterize(clean_svg: str, max_px: int = 960) -> bytes | None:
    try:
        svg_std, vb_w, vb_h = _prepare_svg_for_raster(clean_svg, theme="dark", remove_root_wh=False, target_max_px=max_px)
        svg_ql, _, _ = _prepare_svg_for_raster(clean_svg, theme="dark", remove_root_wh=True, target_max_px=max_px)
    except Exception:  # noqa: BLE001
        svg_std = '<?xml version="1.0" encoding="UTF-8"?>\n' + clean_svg
        svg_ql = svg_std
        vb_w, vb_h = 0.0, 0.0

    with tempfile.TemporaryDirectory(prefix="agx_svg_") as td:
        os.chmod(td, 0o700)
        svg_p = Path(td) / "in.svg"
        svg_ql_p = Path(td) / "in_ql.svg"
        png_p = Path(td) / "out.png"
        svg_p.write_text(svg_std, encoding="utf-8")
        svg_ql_p.write_text(svg_ql, encoding="utf-8")

        candidates: list[tuple[str, list[str], Path]] = []
        resvg_bin = shutil.which("resvg")
        if resvg_bin:
            candidates.append(("resvg", [resvg_bin, "-w", str(max_px), str(svg_p), str(png_p)], png_p))
        rsvg_bin = shutil.which("rsvg-convert")
        if rsvg_bin:
            candidates.append(("rsvg", [rsvg_bin, "-w", str(max_px), "-o", str(png_p), str(svg_p)], png_p))
        # On macOS, prefer WebKit-backed `qlmanage` over CoreSVG `sips` because `qlmanage` renders `<marker>` arrows,
        # dashed paths, italic/mono styles, and CJK fonts faithfully; we crop its square canvas by exact viewBox ratio.
        if sys.platform == "darwin" and Path("/usr/bin/qlmanage").is_file():
            candidates.append(
                (
                    "qlmanage",
                    ["/usr/bin/qlmanage", "-t", "-s", str(max_px), "-o", td, str(svg_ql_p)],
                    Path(td) / f"{svg_ql_p.name}.png",
                )
            )
        if sys.platform == "darwin" and Path("/usr/bin/sips").is_file():
            candidates.append(
                (
                    "sips",
                    ["/usr/bin/sips", "-Z", str(max_px), "-s", "format", "png", str(svg_p), "--out", str(png_p)],
                    png_p,
                )
            )
        magick_bin = shutil.which("magick")
        if magick_bin:
            candidates.append(("magick", [magick_bin, "-background", "none", str(svg_p), "-resize", f"{max_px}x{max_px}>", str(png_p)], png_p))

        for kind, cmd, cand_png in candidates:
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=8, check=False)
                if proc.returncode == 0 and cand_png.is_file() and cand_png.stat().st_size > 32:
                    data = cand_png.read_bytes()
                    if data.startswith(b"\x89PNG\r\n\x1a\n"):
                        if kind == "qlmanage":
                            try:
                                data = _crop_qlmanage_square_png(data, vb_w, vb_h)
                            except Exception:  # noqa: BLE001
                                pass
                        return data
            except Exception:  # noqa: BLE001
                continue
    return None


def _pick_auto_contrast_bg(width: int, height: int, rgba: bytes | bytearray) -> tuple[int, int, int]:
    """Choose dark slate `(15, 23, 42)` vs soft light `(248, 250, 252)` card background
    so dark-ink-on-transparent SVGs remain 100% legible in dark terminals.
    """
    total = width * height
    if total <= 0:
        return (15, 23, 42)
    step = max(1, total // 2000)
    transparent_cnt = 0
    fg_cnt = 0
    lum_sum = 0.0
    sampled = 0
    for idx_px in range(0, total, step):
        sampled += 1
        off = idx_px * 4
        a = rgba[off + 3]
        if a < 40:
            transparent_cnt += 1
        elif a >= 128:
            fg_cnt += 1
            lum_sum += (0.2126 * rgba[off] + 0.7152 * rgba[off + 1] + 0.0722 * rgba[off + 2]) / 255.0
    if sampled > 0 and (transparent_cnt / sampled) > 0.25 and fg_cnt > 0:
        avg_lum = lum_sum / fg_cnt
        if avg_lum < 0.34:
            return (248, 250, 252)
    return (15, 23, 42)


def downsample_rgba_box(
    src_w: int,
    src_h: int,
    rgba: bytes | bytearray,
    dst_w: int,
    dst_h: int,
    *,
    bg_rgb: tuple[int, int, int] | None = (15, 23, 42),
) -> bytearray:
    """Area-averaging box filter downsampler with optional background alpha compositing."""
    out = bytearray(dst_w * dst_h * 4)
    for dy in range(dst_h):
        sy0 = int(dy * src_h / dst_h)
        sy1 = max(sy0 + 1, int((dy + 1) * src_h / dst_h))
        sy1 = min(src_h, sy1)
        for dx in range(dst_w):
            sx0 = int(dx * src_w / dst_w)
            sx1 = max(sx0 + 1, int((dx + 1) * src_w / dst_w))
            sx1 = min(src_w, sx1)

            r_acc = g_acc = b_acc = a_acc = 0.0
            cnt = 0
            for sy in range(sy0, sy1):
                row_base = sy * src_w * 4
                for sx in range(sx0, sx1):
                    off = row_base + sx * 4
                    a = rgba[off + 3] / 255.0
                    if bg_rgb is not None:
                        inv = 1.0 - a
                        r_acc += rgba[off] * a + bg_rgb[0] * inv
                        g_acc += rgba[off + 1] * a + bg_rgb[1] * inv
                        b_acc += rgba[off + 2] * a + bg_rgb[2] * inv
                        a_acc += 255.0
                    else:
                        r_acc += rgba[off] * a
                        g_acc += rgba[off + 1] * a
                        b_acc += rgba[off + 2] * a
                        a_acc += rgba[off + 3]
                    cnt += 1
            di = (dy * dst_w + dx) * 4
            if cnt > 0:
                if bg_rgb is not None:
                    out[di] = int(min(255, round(r_acc / cnt)))
                    out[di + 1] = int(min(255, round(g_acc / cnt)))
                    out[di + 2] = int(min(255, round(b_acc / cnt)))
                    out[di + 3] = 255
                else:
                    avg_a = a_acc / cnt
                    if avg_a > 1.0:
                        scale_a = 255.0 / avg_a
                        out[di] = int(min(255, round((r_acc / cnt) * scale_a)))
                        out[di + 1] = int(min(255, round((g_acc / cnt) * scale_a)))
                        out[di + 2] = int(min(255, round((b_acc / cnt) * scale_a)))
                        out[di + 3] = int(min(255, round(avg_a)))
    return out


def rasterize_and_persist_svg(block: SvgBlock, *, max_px: int = 960) -> dict[str, Any]:
    """Rasterize sanitized SVG to RGBA + PNG and persist deterministic `.svg` and `.png` cache files (0600)."""
    digest = hashlib.sha256(block.clean_svg.encode("utf-8")).hexdigest()[:16]
    mem_key = (f"{_SVG_RASTER_CACHE_VERSION}-{digest}", max_px)
    cached_mem = _RASTER_MEM_CACHE.get(mem_key)
    if cached_mem is not None:
        _RASTER_MEM_CACHE.move_to_end(mem_key)
        return {
            **cached_mem,
            "index": block.index,
            "title": block.title,
            "texts": block.texts,
        }

    c_dir = _svg_cache_dir()
    svg_path = c_dir / f"svg-{_SVG_RASTER_CACHE_VERSION}-{digest}.svg"
    png_path = c_dir / f"svg-{_SVG_RASTER_CACHE_VERSION}-{digest}.png"

    png_bytes: bytes | None = None
    w = h = 0
    rgba: bytearray | None = None

    if png_path.is_file() and png_path.stat().st_size > 32:
        try:
            cached_png = png_path.read_bytes()
            w, h, rgba = decode_png_to_rgba(cached_png)
            png_bytes = cached_png
        except Exception:  # noqa: BLE001
            png_bytes = None
            rgba = None

    if png_bytes is None or rgba is None:
        native_png = _try_native_cli_rasterize(block.clean_svg, max_px=max_px)
        if native_png is not None:
            try:
                w, h, rgba = decode_png_to_rgba(native_png)
                png_bytes = native_png
            except Exception:  # noqa: BLE001
                png_bytes = None
                rgba = None

    if png_bytes is None or rgba is None:
        w, h, rgba = _pure_python_rasterize_svg(block.clean_svg, out_w=min(max_px, 420))
        bg = _pick_auto_contrast_bg(w, h, rgba)
        composited = downsample_rgba_box(w, h, rgba, w, h, bg_rgb=bg)
        png_bytes = encode_rgba_to_png(w, h, composited)
        rgba = composited

    svg_disk_bytes = ('<?xml version="1.0" encoding="UTF-8"?>\n' + block.clean_svg).encode("utf-8")
    for fp, data in ((svg_path, svg_disk_bytes), (png_path, png_bytes)):
        try:
            if not fp.is_file():
                fd = os.open(str(fp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
                try:
                    os.write(fd, data)
                finally:
                    os.close(fd)
                os.chmod(fp, 0o600)
        except OSError:
            pass

    res = {
        "index": block.index,
        "title": block.title,
        "texts": block.texts,
        "width": block.width,
        "height": block.height,
        "raster_width": w,
        "raster_height": h,
        "rgba": rgba,
        "png_bytes": png_bytes,
        "svg_path": str(svg_path),
        "png_path": str(png_path),
    }
    _RASTER_MEM_CACHE[mem_key] = res
    while len(_RASTER_MEM_CACHE) > _MEM_CACHE_MAX:
        _RASTER_MEM_CACHE.popitem(last=False)
    return res


# ---------------------------------------------------------------------------
# Smart 24-bit TrueColor Unicode Diagram Renderer (CJK-Safe, Zero-Truncation)
# ---------------------------------------------------------------------------


def _char_display_width(ch: str) -> int:
    if not ch:
        return 0
    cp = ord(ch)
    if cp < 32 or cp == 0x7F:
        return 0
    if unicodedata.combining(ch):
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Cf", "Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _str_display_width(text: str) -> int:
    return sum(_char_display_width(ch) for ch in text)


def _clip_to_width(text: str, max_w: int, ellipsis: str = "…") -> str:
    limit = max(0, int(max_w))
    if limit == 0 or not text:
        return ""
    if _str_display_width(text) <= limit:
        return text
    ell_w = _str_display_width(ellipsis) if ellipsis else 0
    budget = max(0, limit - ell_w)
    out: list[str] = []
    used = 0
    for ch in text:
        cw = _char_display_width(ch)
        if used + cw > budget:
            break
        out.append(ch)
        used += cw
    return "".join(out) + (ellipsis if ell_w <= limit else "")


def _wrap_to_width(text: str, max_w: int, *, max_lines: int = 3) -> list[str]:
    """Wrap CJK/Latin text cleanly into at most `max_lines` lines within `max_w` terminal columns."""
    limit = max(2, int(max_w))
    s = re.sub(r"\s+", " ", (text or "").strip())
    if not s:
        return []
    if _str_display_width(s) <= limit:
        return [s]

    lines: list[str] = []
    rem = s
    while rem and len(lines) < max_lines:
        if _str_display_width(rem) <= limit:
            lines.append(rem)
            rem = ""
            break
        if len(lines) == max_lines - 1:
            lines.append(_clip_to_width(rem, limit))
            rem = ""
            break
        # Walk characters to find break point <= limit, preferring whitespace or punctuation
        used = 0
        best_space = -1
        cut = 0
        for idx, ch in enumerate(rem):
            cw = _char_display_width(ch)
            if used + cw > limit:
                break
            used += cw
            cut = idx + 1
            if ch in (" ", "/", "·", "-", "–", "—", "、", "，", ")"):
                best_space = cut
        if cut <= 0:
            cut = 1
        if best_space > 0 and best_space >= max(1, cut // 2):
            line = rem[:best_space].rstrip()
            rem = rem[best_space:].lstrip()
        else:
            line = rem[:cut].rstrip()
            rem = rem[cut:].lstrip()
        if line:
            lines.append(line)
    return lines or [_clip_to_width(s, limit)]


def _rgb_luminance(rgb: tuple[int, int, int]) -> float:
    return (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) / 255.0


def _rgb_saturation(rgb: tuple[int, int, int]) -> float:
    hi = max(rgb)
    lo = min(rgb)
    return 0.0 if hi == 0 else (hi - lo) / float(hi)


def _ensure_readable_fg(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> tuple[int, int, int]:
    """Preserve original SVG ink color unless contrast against its card background is critically unreadable."""
    if abs(_rgb_luminance(fg) - _rgb_luminance(bg)) >= 0.20:
        return fg
    return (241, 245, 249) if _rgb_luminance(bg) < 0.5 else (15, 23, 42)


def _derive_soft_border(fill_rgb: tuple[int, int, int], canvas_bg: tuple[int, int, int]) -> tuple[int, int, int]:
    """Synthesize a crisp subtle border for stroke-less cards (e.g. `.node-step`) so shapes pop against `#0f172a`."""
    if _rgb_luminance(fill_rgb) < 0.45:
        return (min(255, fill_rgb[0] + 54), min(255, fill_rgb[1] + 58), min(255, fill_rgb[2] + 66))
    return (max(0, fill_rgb[0] - 58), max(0, fill_rgb[1] - 58), max(0, fill_rgb[2] - 58))


@dataclass
class _DiagText:
    text: str
    x: float
    y: float
    anchor: str
    fg_rgb: tuple[int, int, int]
    font_size: float
    bold: bool = False
    italic: bool = False


@dataclass
class _DiagBox:
    x: float
    y: float
    w: float
    h: float
    rounded: bool
    fill_rgb: tuple[int, int, int]
    stroke_rgb: tuple[int, int, int] | None
    lines: list[_DiagText] = field(default_factory=list)
    wrapped: list[tuple[str, _DiagText]] = field(default_factory=list)
    col0: int = 0
    col1: int = 0
    row0: int = 0
    row1: int = 0


@dataclass
class _DiagFloatGroup:
    x: float
    y: float
    w: float
    h: float
    anchor: str
    lines: list[_DiagText] = field(default_factory=list)
    wrapped: list[tuple[str, _DiagText]] = field(default_factory=list)
    col0: int = 0
    col1: int = 0
    row0: int = 0
    row1: int = 0


@dataclass
class _DiagEdge:
    points: list[tuple[float, float]]
    stroke_rgb: tuple[int, int, int]
    dashed: bool
    has_end_arrow: bool
    has_start_arrow: bool
    is_divider: bool = False


@dataclass
class _SvgDiagram:
    vb_x: float
    vb_y: float
    vb_w: float
    vb_h: float
    boxes: list[_DiagBox]
    floats: list[_DiagFloatGroup]
    edges: list[_DiagEdge]
    canvas_bg: tuple[int, int, int]


@dataclass
class _RenderedDiagramGrid:
    cols: int
    rows: int
    # Each row is a list of cells: [ch, fg_rgb, bg_rgb, bold, italic]; ch == "" marks right half of double-width glyph
    cells: list[list[tuple[str, tuple[int, int, int] | None, tuple[int, int, int] | None, bool, bool]]]
    truncated: bool = False


def _extract_svg_diagram(clean_svg: str, *, theme: str = "dark") -> _SvgDiagram | None:
    """Parse structured flowchart / architecture / memory-layout SVG into semantic boxes, floating labels & edges.
    Returns `None` for non-diagram graphics (logos, icons, abstract illustrations) so they use pixel canvas.
    """
    try:
        root = ET.fromstring(clean_svg)
    except Exception:  # noqa: BLE001
        return None

    vx, vy, vw, vh = _parse_viewbox(root)
    vb_area = max(1.0, vw * vh)
    css_vars, css_rules = _parse_svg_stylesheet(root, theme=theme)
    canvas_bg = _SVG_DARK_BG_RGB if theme == "dark" else _SVG_LIGHT_BG_RGB
    default_fg = (226, 232, 240) if theme == "dark" else (15, 23, 42)
    default_card_bg = (36, 37, 40) if theme == "dark" else (242, 240, 240)

    defs_grads: dict[str, tuple[int, int, int, int]] = {}
    for el in root.iter():
        lt = _local_tag(el.tag)
        if lt in ("lineargradient", "radialgradient") and el.attrib.get("id"):
            stops = []
            for st in el:
                if _local_tag(st.tag) == "stop":
                    sc = st.attrib.get("stop-color") or ""
                    if not sc and "style" in st.attrib:
                        m = re.search(r"stop-color\s*:\s*([^;]+)", st.attrib["style"], re.I)
                        if m:
                            sc = m.group(1)
                    cp = _parse_color(_expand_css_value(sc, css_vars, theme=theme), {})
                    if cp:
                        stops.append(cp)
            if stops:
                defs_grads[el.attrib["id"]] = (
                    sum(c[0] for c in stops) // len(stops),
                    sum(c[1] for c in stops) // len(stops),
                    sum(c[2] for c in stops) // len(stops),
                    255,
                )

    boxes: list[_DiagBox] = []
    texts: list[_DiagText] = []
    edges: list[_DiagEdge] = []
    id_mat = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    def _to_rgb(raw: str | None) -> tuple[int, int, int] | None:
        c = _parse_color(raw, defs_grads)
        if c is None or c[3] < 24:
            return None
        return (c[0], c[1], c[2])

    def _walk(el: ET.Element, mat: tuple[float, ...], inh: dict[str, str], anc: tuple[tuple[str, set[str], str], ...] = ()) -> None:
        lt = _local_tag(el.tag)
        if lt in ("defs", "style", "title", "desc", "metadata", "marker", "clippath", "mask"):
            return
        cur_mat = _mul_mat(mat, _parse_transform(el.attrib.get("transform")))
        st = _resolve_element_style(el, inh, css_rules, css_vars, theme=theme, ancestors=anc)
        if (st.get("visibility") or "").lower() == "hidden" or (st.get("display") or "").lower() == "none":
            return

        if lt == "rect":
            x = _parse_svg_length(el.attrib.get("x"), 0.0)
            y = _parse_svg_length(el.attrib.get("y"), 0.0)
            rw_raw = (el.attrib.get("width") or "").strip()
            rh_raw = (el.attrib.get("height") or "").strip()
            rw = vw if rw_raw == "100%" else _parse_svg_length(rw_raw, 0.0)
            rh = vh if rh_raw == "100%" else _parse_svg_length(rh_raw, 0.0)
            if rw >= 22.0 and rh >= 14.0:
                corners = [
                    _apply_mat(cur_mat, x, y),
                    _apply_mat(cur_mat, x + rw, y),
                    _apply_mat(cur_mat, x + rw, y + rh),
                    _apply_mat(cur_mat, x, y + rh),
                ]
                bx0 = min(p[0] for p in corners)
                by0 = min(p[1] for p in corners)
                bx1 = max(p[0] for p in corners)
                by1 = max(p[1] for p in corners)
                bw, bh = bx1 - bx0, by1 - by0
                # Exclude full-canvas backdrop rectangles
                if (bw * bh) / vb_area < 0.72:
                    fill_rgb = _to_rgb(st.get("fill")) if "fill" in st else default_card_bg
                    stroke_rgb = _to_rgb(st.get("stroke"))
                    if fill_rgb is not None or stroke_rgb is not None:
                        rx = _parse_svg_length(el.attrib.get("rx"), 0.0)
                        ry = _parse_svg_length(el.attrib.get("ry"), rx)
                        boxes.append(
                            _DiagBox(
                                x=bx0,
                                y=by0,
                                w=bw,
                                h=bh,
                                rounded=(rx > 1.0 or ry > 1.0),
                                fill_rgb=fill_rgb if fill_rgb is not None else canvas_bg,
                                stroke_rgb=stroke_rgb,
                            )
                        )
        elif lt in ("circle", "ellipse"):
            cx = _parse_svg_length(el.attrib.get("cx"), 0.0)
            cy = _parse_svg_length(el.attrib.get("cy"), 0.0)
            rx = _parse_svg_length(el.attrib.get("r" if lt == "circle" else "rx"), 0.0)
            ry = rx if lt == "circle" else _parse_svg_length(el.attrib.get("ry"), 0.0)
            if rx >= 14.0 and ry >= 10.0:
                pts = [
                    _apply_mat(cur_mat, cx - rx, cy - ry),
                    _apply_mat(cur_mat, cx + rx, cy + ry),
                ]
                bx0, bx1 = min(pts[0][0], pts[1][0]), max(pts[0][0], pts[1][0])
                by0, by1 = min(pts[0][1], pts[1][1]), max(pts[0][1], pts[1][1])
                bw, bh = bx1 - bx0, by1 - by0
                if (bw * bh) / vb_area < 0.72:
                    fill_rgb = _to_rgb(st.get("fill")) if "fill" in st else default_card_bg
                    stroke_rgb = _to_rgb(st.get("stroke"))
                    if fill_rgb is not None or stroke_rgb is not None:
                        boxes.append(
                            _DiagBox(
                                x=bx0,
                                y=by0,
                                w=bw,
                                h=bh,
                                rounded=True,
                                fill_rgb=fill_rgb if fill_rgb is not None else canvas_bg,
                                stroke_rgb=stroke_rgb,
                            )
                        )
        elif lt == "polygon":
            nums = [float(v) for v in re.findall(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?", el.attrib.get("points") or "")]
            pts = [_apply_mat(cur_mat, nums[k], nums[k + 1]) for k in range(0, len(nums) - 1, 2)]
            if 3 <= len(pts) <= 10:
                bx0 = min(p[0] for p in pts)
                by0 = min(p[1] for p in pts)
                bx1 = max(p[0] for p in pts)
                by1 = max(p[1] for p in pts)
                bw, bh = bx1 - bx0, by1 - by0
                if bw >= 28.0 and bh >= 18.0 and (bw * bh) / vb_area < 0.72:
                    fill_rgb = _to_rgb(st.get("fill")) if "fill" in st else default_card_bg
                    stroke_rgb = _to_rgb(st.get("stroke"))
                    if fill_rgb is not None or stroke_rgb is not None:
                        boxes.append(
                            _DiagBox(
                                x=bx0,
                                y=by0,
                                w=bw,
                                h=bh,
                                rounded=False,
                                fill_rgb=fill_rgb if fill_rgb is not None else canvas_bg,
                                stroke_rgb=stroke_rgb,
                            )
                        )
        elif lt in ("line", "polyline", "path"):
            stroke_rgb = _to_rgb(st.get("stroke"))
            marker_end = (st.get("marker-end") or "").strip().lower()
            marker_start = (st.get("marker-start") or "").strip().lower()
            has_end = bool(marker_end and marker_end != "none")
            has_start = bool(marker_start and marker_start != "none")
            dash_v = (st.get("stroke-dasharray") or "").strip().lower()
            is_dashed = bool(dash_v and dash_v != "none")

            poly_list: list[tuple[list[tuple[float, float]], bool]] = []
            if lt == "line":
                x1 = _parse_svg_length(el.attrib.get("x1"), 0.0)
                y1 = _parse_svg_length(el.attrib.get("y1"), 0.0)
                x2 = _parse_svg_length(el.attrib.get("x2"), 0.0)
                y2 = _parse_svg_length(el.attrib.get("y2"), 0.0)
                poly_list.append(([_apply_mat(cur_mat, x1, y1), _apply_mat(cur_mat, x2, y2)], False))
            elif lt == "polyline":
                nums = [float(v) for v in re.findall(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?", el.attrib.get("points") or "")]
                pts = [_apply_mat(cur_mat, nums[k], nums[k + 1]) for k in range(0, len(nums) - 1, 2)]
                if len(pts) >= 2:
                    poly_list.append((pts, False))
            else:
                for sp_pts, closed in _flatten_svg_path(el.attrib.get("d") or ""):
                    tpts = [_apply_mat(cur_mat, px, py) for px, py in sp_pts]
                    if len(tpts) >= 2:
                        poly_list.append((tpts, closed))

            for pts, closed in poly_list:
                if closed and not has_end and not has_start:
                    fill_rgb = _to_rgb(st.get("fill"))
                    bx0 = min(p[0] for p in pts)
                    by0 = min(p[1] for p in pts)
                    bx1 = max(p[0] for p in pts)
                    by1 = max(p[1] for p in pts)
                    bw, bh = bx1 - bx0, by1 - by0
                    if fill_rgb is not None and bw >= 28.0 and bh >= 18.0 and (bw * bh) / vb_area < 0.72:
                        boxes.append(
                            _DiagBox(
                                x=bx0,
                                y=by0,
                                w=bw,
                                h=bh,
                                rounded=True,
                                fill_rgb=fill_rgb,
                                stroke_rgb=stroke_rgb,
                            )
                        )
                        continue
                if stroke_rgb is None and not has_end and not has_start:
                    continue
                edge_col = stroke_rgb if stroke_rgb is not None else default_fg
                p0, p1 = pts[0], pts[-1]
                span_x = abs(max(p[0] for p in pts) - min(p[0] for p in pts))
                span_y = abs(max(p[1] for p in pts) - min(p[1] for p in pts))
                if span_x < 4.0 and span_y < 4.0:
                    continue
                is_div = (not has_end and not has_start and span_y <= 6.0 and span_x >= 0.55 * vw)
                edges.append(
                    _DiagEdge(
                        points=pts,
                        stroke_rgb=edge_col,
                        dashed=is_dashed,
                        has_end_arrow=has_end,
                        has_start_arrow=has_start,
                        is_divider=is_div,
                    )
                )
        elif lt == "text":
            base_x = _parse_svg_length(el.attrib.get("x"), 0.0)
            base_y = _parse_svg_length(el.attrib.get("y"), 0.0)
            fsize = max(8.0, _parse_svg_length(st.get("font-size"), 14.0))
            anchor = (st.get("text-anchor") or "start").strip().lower()
            fg_rgb = _to_rgb(st.get("fill")) or default_fg
            is_italic = (st.get("font-style") or "").strip().lower() == "italic"
            fw_str = (st.get("font-weight") or "").strip().lower()
            is_bold = fw_str in ("bold", "bolder", "600", "700", "800", "900")

            tspans = [ch for ch in el if _local_tag(ch.tag) == "tspan"]
            multi_line_tspans = [ts for ts in tspans if ("y" in ts.attrib or "dy" in ts.attrib) and ("".join(ts.itertext())).strip()]
            if len(multi_line_tspans) >= 2:
                cur_x, cur_y = base_x, base_y
                for ts in tspans:
                    t_txt = re.sub(r"\s+", " ", "".join(ts.itertext()).strip())
                    if "x" in ts.attrib:
                        cur_x = _parse_svg_length(ts.attrib.get("x"), cur_x)
                    if "y" in ts.attrib:
                        cur_y = _parse_svg_length(ts.attrib.get("y"), cur_y)
                    elif "dy" in ts.attrib:
                        dy_raw = ts.attrib.get("dy") or ""
                        if dy_raw.strip().lower().endswith("em"):
                            try:
                                cur_y += float(dy_raw.strip()[:-2]) * fsize
                            except ValueError:
                                cur_y += fsize * 1.2
                        else:
                            cur_y += _parse_svg_length(dy_raw, fsize * 1.2)
                    if not t_txt:
                        continue
                    ts_st = _resolve_element_style(ts, st, css_rules, css_vars, theme=theme, ancestors=(*anc, (lt, {c for c in (el.attrib.get("class") or "").split() if c}, (el.attrib.get("id") or "").strip())))
                    tx, ty = _apply_mat(cur_mat, cur_x, cur_y)
                    texts.append(
                        _DiagText(
                            text=t_txt,
                            x=tx,
                            y=ty,
                            anchor=(ts_st.get("text-anchor") or anchor).strip().lower(),
                            fg_rgb=_to_rgb(ts_st.get("fill")) or fg_rgb,
                            font_size=max(8.0, _parse_svg_length(ts_st.get("font-size"), fsize)),
                            bold=((ts_st.get("font-weight") or fw_str).strip().lower() in ("bold", "bolder", "600", "700", "800", "900")),
                            italic=((ts_st.get("font-style") or "").strip().lower() == "italic") or is_italic,
                        )
                    )
            else:
                t_txt = re.sub(r"\s+", " ", "".join(el.itertext()).strip())
                if t_txt:
                    tx, ty = _apply_mat(cur_mat, base_x, base_y)
                    texts.append(
                        _DiagText(
                            text=t_txt,
                            x=tx,
                            y=ty,
                            anchor=anchor,
                            fg_rgb=fg_rgb,
                            font_size=fsize,
                            bold=is_bold,
                            italic=is_italic,
                        )
                    )
            return

        next_anc = (*anc, (lt, {c for c in (el.attrib.get("class") or "").split() if c}, (el.attrib.get("id") or "").strip()))
        for child in el:
            _walk(child, cur_mat, st, next_anc)

    _walk(root, id_mat, {})

    if len(boxes) < 2 or len(boxes) > 24 or len(texts) < 2:
        return None

    # Deduplicate near-identical stacked boxes (keep topmost visible style)
    dedup_boxes: list[_DiagBox] = []
    for bx in boxes:
        replaced = False
        for i, prev in enumerate(dedup_boxes):
            if abs(bx.x - prev.x) < 4 and abs(bx.y - prev.y) < 4 and abs(bx.w - prev.w) < 4 and abs(bx.h - prev.h) < 4:
                dedup_boxes[i] = bx
                replaced = True
                break
        if not replaced:
            dedup_boxes.append(bx)
    boxes = dedup_boxes
    if len(boxes) < 2:
        return None

    # Assign texts to enclosing boxes (prefer smallest enclosing box)
    unassigned: list[_DiagText] = []
    for dt in texts:
        candidates: list[tuple[float, _DiagBox]] = []
        for bx in boxes:
            pad = 6.0
            if (bx.x - pad) <= dt.x <= (bx.x + bx.w + pad) and (bx.y - pad) <= dt.y <= (bx.y + bx.h + pad):
                candidates.append((bx.w * bx.h, bx))
        if candidates:
            candidates.sort(key=lambda item: item[0])
            candidates[0][1].lines.append(dt)
        else:
            unassigned.append(dt)

    # Sort text lines inside each box top-to-bottom; emphasize primary title line
    labeled_boxes = 0
    for bx in boxes:
        if bx.lines:
            labeled_boxes += 1
            bx.lines.sort(key=lambda t: (round(t.y, 1), round(t.x, 1)))
            max_fs = max(t.font_size for t in bx.lines)
            if len(bx.lines) >= 2:
                for idx_l, ln in enumerate(bx.lines):
                    if idx_l == 0 and ln.font_size >= max_fs - 0.5 and not ln.italic:
                        ln.bold = True

    if labeled_boxes * 2 < len(boxes):
        return None

    # Group nearby outside texts into aligned floating label blocks (e.g. left row annotations)
    unassigned.sort(key=lambda t: (round(t.x, 1), round(t.y, 1)))
    float_groups: list[_DiagFloatGroup] = []
    for dt in unassigned:
        attached = False
        for fg in float_groups:
            last = fg.lines[-1]
            if fg.anchor == dt.anchor and abs(last.x - dt.x) <= 18.0 and 0.0 <= (dt.y - last.y) <= 30.0:
                fg.lines.append(dt)
                attached = True
                break
        if not attached:
            float_groups.append(_DiagFloatGroup(x=dt.x, y=dt.y, w=0.0, h=0.0, anchor=dt.anchor, lines=[dt]))

    for fg in float_groups:
        fg.lines.sort(key=lambda t: t.y)
        max_px_w = max(_str_display_width(t.text) * max(10.0, t.font_size) * 0.56 for t in fg.lines)
        ax = fg.lines[0].x
        if fg.anchor == "end":
            fg.x = max(vx, ax - max_px_w)
            fg.w = max(20.0, ax - fg.x)
        elif fg.anchor == "middle":
            fg.x = max(vx, ax - max_px_w * 0.5)
            fg.w = max(20.0, max_px_w)
        else:
            fg.x = ax
            fg.w = max(20.0, max_px_w)
        top_y = fg.lines[0].y - fg.lines[0].font_size * 0.7
        bot_y = fg.lines[-1].y + fg.lines[-1].font_size * 0.7
        fg.y = max(vy, top_y)
        fg.h = max(16.0, bot_y - fg.y)
        if len(fg.lines) >= 2:
            fg.lines[0].bold = True

    return _SvgDiagram(
        vb_x=vx,
        vb_y=vy,
        vb_w=vw,
        vb_h=vh,
        boxes=boxes,
        floats=float_groups,
        edges=edges,
        canvas_bg=canvas_bg,
    )


def _merge_sorted_coords(raw_coords: list[float], tol: float = 2.5) -> list[float]:
    if not raw_coords:
        return []
    ordered = sorted(raw_coords)
    merged = [ordered[0]]
    for val in ordered[1:]:
        if val - merged[-1] > tol:
            merged.append(val)
    return merged


def _nearest_coord_idx(coords: list[float], val: float) -> int:
    best_i = 0
    best_d = abs(coords[0] - val)
    for i, c in enumerate(coords):
        d = abs(c - val)
        if d < best_d:
            best_d = d
            best_i = i
    return best_i


def _map_piecewise(val: float, coords: list[float], grid_pos: list[int]) -> float:
    """Map an SVG coordinate into cell-center grid coordinates (`-0.5` adjusts for exclusive upper bounds)."""
    if not coords:
        return 0.0
    if val <= coords[0]:
        return float(grid_pos[0])
    if val >= coords[-1]:
        return float(max(grid_pos[0], grid_pos[-1] - 1))
    for i in range(len(coords) - 1):
        c0, c1 = coords[i], coords[i + 1]
        if c0 <= val <= c1:
            t = 0.0 if c1 <= c0 else (val - c0) / (c1 - c0)
            span = grid_pos[i + 1] - grid_pos[i]
            if span <= 1:
                return float(grid_pos[i])
            return grid_pos[i] + t * span - 0.5
    return float(max(grid_pos[0], grid_pos[-1] - 1))


def _render_diagram_to_grid(diag: _SvgDiagram, *, max_cols: int = 88) -> _RenderedDiagramGrid | None:
    """Solve collision-free CJK-safe grid coordinates and paint a 24-bit TrueColor Unicode diagram canvas."""
    # Inner canvas columns available inside the outer frame (`│...│`)
    avail_cols = max(30, int(max_cols) - 2)
    # 1 column horizontal padding on left & right inside outer frame
    usable_cols = max(26, avail_cols - 2)

    all_items: list[tuple[str, Any]] = [("box", b) for b in diag.boxes] + [("float", f) for f in diag.floats]

    # --- 1. Build X piecewise anchor segments ---
    raw_xs: list[float] = []
    for _, item in all_items:
        raw_xs.extend([item.x, item.x + item.w])
    xs = _merge_sorted_coords(raw_xs, tol=2.5)
    if len(xs) < 2:
        return None
    n_xseg = len(xs) - 1

    item_xspan: list[tuple[str, Any, int, int]] = []
    for kind, item in all_items:
        s_i = _nearest_coord_idx(xs, item.x)
        e_i = _nearest_coord_idx(xs, item.x + item.w)
        if e_i <= s_i:
            e_i = min(n_xseg, s_i + 1)
        item_xspan.append((kind, item, s_i, e_i))

    # Classify each X segment: covered by at least one item vs pure gap
    xseg_covered = [False] * n_xseg
    for _, _, s_i, e_i in item_xspan:
        for k in range(s_i, e_i):
            xseg_covered[k] = True

    def _gap_x_min_cols(seg_idx: int, tight: bool = False) -> int:
        x_a, x_b = xs[seg_idx], xs[seg_idx + 1]
        span_px = x_b - x_a
        has_bent_edge = False
        has_straight_h_edge = False
        for ed in diag.edges:
            if ed.is_divider or len(ed.points) < 2:
                continue
            ex0 = min(p[0] for p in ed.points)
            ex1 = max(p[0] for p in ed.points)
            ey0 = min(p[1] for p in ed.points)
            ey1 = max(p[1] for p in ed.points)
            # Edge spans across (or well into) this gap
            if ex0 <= x_b + 8.0 and ex1 >= x_a - 8.0 and (ex1 - ex0) >= 12.0:
                if (ey1 - ey0) > 12.0:
                    has_bent_edge = True
                else:
                    has_straight_h_edge = True
        if has_bent_edge:
            return 4 if tight else 5
        if has_straight_h_edge:
            return 3 if tight else 4
        if span_px >= 12.0 and not tight:
            return 2
        return 1

    def _solve_x_widths(pad_per_side: int, tight_gaps: bool, width_caps: dict[int, int] | None = None) -> list[int]:
        seg_w = [0] * n_xseg
        for k in range(n_xseg):
            if not xseg_covered[k]:
                seg_w[k] = _gap_x_min_cols(k, tight=tight_gaps)
            else:
                seg_w[k] = max(1, int(round((xs[k + 1] - xs[k]) * 0.08)))

        # Satisfy item minimum widths from narrowest span to widest span
        ordered_items = sorted(enumerate(item_xspan), key=lambda kv: (kv[1][3] - kv[1][2], kv[1][1].w))
        for idx_it, (kind, item, s_i, e_i) in ordered_items:
            max_lw = max((_str_display_width(ln.text) for ln in item.lines), default=4)
            if kind == "box":
                req = max(6, max_lw + 2 + pad_per_side * 2)
            else:
                req = max(4, max_lw)
            if width_caps and idx_it in width_caps:
                req = min(req, width_caps[idx_it])
            cur = sum(seg_w[s_i:e_i])
            if cur < req:
                deficit = req - cur
                span_weights = [max(1.0, xs[k + 1] - xs[k]) for k in range(s_i, e_i)]
                w_sum = sum(span_weights)
                added = 0
                for offset, k in enumerate(range(s_i, e_i)):
                    if offset == (e_i - s_i - 1):
                        inc = deficit - added
                    else:
                        inc = int(round(deficit * (span_weights[offset] / w_sum)))
                    seg_w[k] += max(0, inc)
                    added += max(0, inc)
        return seg_w

    # Tier 1: Comfortable padding (1 space each side inside box)
    seg_w = _solve_x_widths(pad_per_side=1, tight_gaps=False)
    # Tier 2: Compact padding (0 space inside box, tighter gaps)
    if sum(seg_w) > usable_cols:
        seg_w = _solve_x_widths(pad_per_side=0, tight_gaps=True)
    # Tier 3: Progressive wrapping on widest boxes until total fits `usable_cols`
    width_caps: dict[int, int] = {}
    if sum(seg_w) > usable_cols:
        for idx_it, (kind, item, _, _) in enumerate(item_xspan):
            max_lw = max((_str_display_width(ln.text) for ln in item.lines), default=4)
            width_caps[idx_it] = max(6, max_lw + (2 if kind == "box" else 0))
        for _ in range(120):
            if sum(seg_w) <= usable_cols:
                break
            # Find widest compressible item
            best_idx = -1
            best_w = 0
            for idx_it, (kind, _, _, _) in enumerate(item_xspan):
                min_floor = 10 if kind == "box" else 8
                cw = width_caps[idx_it]
                if cw > min_floor and cw > best_w:
                    best_w = cw
                    best_idx = idx_it
            if best_idx < 0:
                break
            width_caps[best_idx] -= 1
            seg_w = _solve_x_widths(pad_per_side=0, tight_gaps=True, width_caps=width_caps)

    if sum(seg_w) > usable_cols:
        return None

    x_grid_pos = [1]  # 1-column left margin inside outer frame
    for w_s in seg_w:
        x_grid_pos.append(x_grid_pos[-1] + w_s)
    canvas_cols = x_grid_pos[-1] + 1  # 1-column right margin inside outer frame

    # Assign final column spans and wrap text inside each item
    any_truncated = False
    for kind, item, s_i, e_i in item_xspan:
        item.col0 = x_grid_pos[s_i]
        item.col1 = x_grid_pos[e_i] - 1
        inner_w = max(2, (item.col1 - item.col0 - 1) if kind == "box" else (item.col1 - item.col0 + 1))
        wrapped_list: list[tuple[str, _DiagText]] = []
        for ln in item.lines:
            w_lines = _wrap_to_width(ln.text, inner_w, max_lines=2 if len(item.lines) >= 2 else 3)
            if any(wl.endswith("…") and not ln.text.endswith("…") for wl in w_lines):
                any_truncated = True
            for wl in w_lines:
                wrapped_list.append((wl, ln))
        item.wrapped = wrapped_list

    # --- 2. Build Y piecewise anchor segments ---
    raw_ys: list[float] = []
    for _, item in all_items:
        raw_ys.extend([item.y, item.y + item.h])
    divider_ys = [ed.points[0][1] for ed in diag.edges if ed.is_divider and ed.points]
    ys = _merge_sorted_coords(raw_ys, tol=2.5)
    if len(ys) < 2:
        return None
    n_yseg = len(ys) - 1

    item_yspan: list[tuple[str, Any, int, int]] = []
    for kind, item in all_items:
        s_i = _nearest_coord_idx(ys, item.y)
        e_i = _nearest_coord_idx(ys, item.y + item.h)
        if e_i <= s_i:
            e_i = min(n_yseg, s_i + 1)
        item_yspan.append((kind, item, s_i, e_i))

    yseg_covered = [False] * n_yseg
    for _, _, s_i, e_i in item_yspan:
        for k in range(s_i, e_i):
            yseg_covered[k] = True

    seg_h = [0] * n_yseg
    for k in range(n_yseg):
        y_a, y_b = ys[k], ys[k + 1]
        if not yseg_covered[k]:
            has_div = any(y_a <= dy <= y_b for dy in divider_ys)
            has_v_edge = any(
                (not ed.is_divider)
                and min(p[1] for p in ed.points) <= y_b + 8.0
                and max(p[1] for p in ed.points) >= y_a - 8.0
                and abs(max(p[1] for p in ed.points) - min(p[1] for p in ed.points)) >= 10.0
                for ed in diag.edges
            )
            if has_div:
                seg_h[k] = 3
            elif has_v_edge:
                seg_h[k] = 3
            else:
                seg_h[k] = 1
        else:
            seg_h[k] = 1

    ordered_y_items = sorted(item_yspan, key=lambda it: (it[3] - it[2], it[1].h))
    for kind, item, s_i, e_i in ordered_y_items:
        n_lines = max(1, len(item.wrapped))
        req_h = (n_lines + 2) if kind == "box" else n_lines
        cur_h = sum(seg_h[s_i:e_i])
        if cur_h < req_h:
            deficit = req_h - cur_h
            # Distribute extra rows to the tallest pixel segment(s) inside this item
            seg_px = [(ys[k + 1] - ys[k], k) for k in range(s_i, e_i)]
            seg_px.sort(reverse=True)
            for step in range(deficit):
                target_k = seg_px[step % len(seg_px)][1]
                seg_h[target_k] += 1

    # Add 1 top & 1 bottom breathing row inside outer frame
    y_grid_pos = [1]
    for h_s in seg_h:
        y_grid_pos.append(y_grid_pos[-1] + h_s)
    canvas_rows = y_grid_pos[-1] + 1
    if canvas_rows > 60:
        return None

    for kind, item, s_i, e_i in item_yspan:
        item.row0 = y_grid_pos[s_i]
        item.row1 = y_grid_pos[e_i] - 1
        # Keep floating label vertically aligned cleanly inside its row band
        if kind == "float" and (item.row1 - item.row0 + 1) < len(item.wrapped):
            item.row1 = min(canvas_rows - 2, item.row0 + len(item.wrapped) - 1)

    # --- 3. Allocate 2D Cell Canvas ---
    bg_def = diag.canvas_bg
    grid: list[list[tuple[str, tuple[int, int, int] | None, tuple[int, int, int] | None, bool, bool]]] = [
        [(" ", None, bg_def, False, False) for _ in range(canvas_cols)] for _ in range(canvas_rows)
    ]

    def _put_cell(r: int, c: int, ch: str, fg: tuple[int, int, int] | None, bg: tuple[int, int, int] | None, bold: bool = False, italic: bool = False) -> None:
        if r < 0 or r >= canvas_rows or c < 0 or c >= canvas_cols:
            return
        # Clean broken half of any previously written wide glyph
        if grid[r][c][0] == "" and c - 1 >= 0:
            old = grid[r][c - 1]
            grid[r][c - 1] = (" ", old[1], old[2], False, False)
        if c + 1 < canvas_cols and grid[r][c + 1][0] == "":
            old = grid[r][c + 1]
            grid[r][c + 1] = (" ", old[1], old[2], False, False)
        cw = _char_display_width(ch)
        if cw == 2:
            if c + 1 >= canvas_cols:
                return
            if c + 2 < canvas_cols and grid[r][c + 2][0] == "":
                old = grid[r][c + 2]
                grid[r][c + 2] = (" ", old[1], old[2], False, False)
            grid[r][c] = (ch, fg, bg, bold, italic)
            grid[r][c + 1] = ("", fg, bg, bold, italic)
        else:
            grid[r][c] = (ch, fg, bg, bold, italic)

    def _draw_text_run(r: int, start_c: int, text: str, fg: tuple[int, int, int], bg: tuple[int, int, int], *, bold: bool = False, italic: bool = False, max_c: int | None = None) -> None:
        c = start_c
        limit_c = canvas_cols if max_c is None else min(canvas_cols, max_c)
        for ch in text:
            cw = _char_display_width(ch)
            if cw == 0:
                continue
            if c + cw > limit_c:
                break
            _put_cell(r, c, ch, fg, bg, bold=bold, italic=italic)
            c += cw

    # Occupancy map for boxes so edges never overwrite box interiors
    box_occ: list[list[int]] = [[-1 for _ in range(canvas_cols)] for _ in range(canvas_rows)]
    for b_idx, bx in enumerate(diag.boxes):
        for r in range(max(0, bx.row0), min(canvas_rows, bx.row1 + 1)):
            for c in range(max(0, bx.col0), min(canvas_cols, bx.col1 + 1)):
                box_occ[r][c] = b_idx

    # --- 4. Layer 1: Horizontal Dividers ---
    for ed in diag.edges:
        if not ed.is_divider or len(ed.points) < 2:
            continue
        dy_val = ed.points[0][1]
        r_div = int(round(_map_piecewise(dy_val, ys, y_grid_pos)))
        # Keep divider strictly inside the empty gap row if rounded onto a box border
        r_div = max(1, min(canvas_rows - 2, r_div))
        if any(box_occ[r_div][c] != -1 for c in range(1, canvas_cols - 1)):
            for cand in (r_div - 1, r_div + 1):
                if 1 <= cand <= canvas_rows - 2 and all(box_occ[cand][c] == -1 for c in range(1, canvas_cols - 1)):
                    r_div = cand
                    break
        c_start = max(1, int(round(_map_piecewise(min(p[0] for p in ed.points), xs, x_grid_pos))))
        c_end = min(canvas_cols - 2, int(round(_map_piecewise(max(p[0] for p in ed.points), xs, x_grid_pos))))
        d_ch = "┄" if ed.dashed else "─"
        for c in range(c_start, c_end + 1):
            if box_occ[r_div][c] == -1:
                _put_cell(r_div, c, d_ch, ed.stroke_rgb, bg_def)

    # --- 5. Layer 2: Orthogonal Smart Edges & Directional Arrows ---
    # Bitmask: UP=1, RIGHT=2, DOWN=4, LEFT=8
    UP, RIGHT, DOWN, LEFT = 1, 2, 4, 8
    edge_mask: list[list[int]] = [[0 for _ in range(canvas_cols)] for _ in range(canvas_rows)]
    edge_col_map: list[list[tuple[int, int, int] | None]] = [[None for _ in range(canvas_cols)] for _ in range(canvas_rows)]
    edge_dash_map: list[list[bool]] = [[True for _ in range(canvas_cols)] for _ in range(canvas_rows)]
    arrow_cells: dict[tuple[int, int], tuple[str, tuple[int, int, int]]] = {}

    def _edge_color_priority(col: tuple[int, int, int] | None) -> float:
        if col is None:
            return -1.0
        return _rgb_saturation(col) * 2.0 + _rgb_luminance(col) * 0.25

    def _mark_edge_cell(r: int, c: int, bits: int, col: tuple[int, int, int], dashed: bool) -> None:
        if r < 0 or r >= canvas_rows or c < 0 or c >= canvas_cols:
            return
        if box_occ[r][c] != -1:
            return
        edge_mask[r][c] |= bits
        cur_c = edge_col_map[r][c]
        if cur_c is None or _edge_color_priority(col) > _edge_color_priority(cur_c):
            edge_col_map[r][c] = col
        if not dashed:
            edge_dash_map[r][c] = False

    def _draw_ortho_segment(r0: int, c0: int, r1: int, c1: int, col: tuple[int, int, int], dashed: bool) -> None:
        if r0 == r1 and c0 == c1:
            return
        if r0 == r1:
            step = 1 if c1 > c0 else -1
            for c in range(c0, c1, step):
                nxt = c + step
                if step > 0:
                    _mark_edge_cell(r0, c, RIGHT, col, dashed)
                    _mark_edge_cell(r0, nxt, LEFT, col, dashed)
                else:
                    _mark_edge_cell(r0, c, LEFT, col, dashed)
                    _mark_edge_cell(r0, nxt, RIGHT, col, dashed)
        elif c0 == c1:
            step = 1 if r1 > r0 else -1
            for r in range(r0, r1, step):
                nxt = r + step
                if step > 0:
                    _mark_edge_cell(r, c0, DOWN, col, dashed)
                    _mark_edge_cell(nxt, c0, UP, col, dashed)
                else:
                    _mark_edge_cell(r, c0, UP, col, dashed)
                    _mark_edge_cell(nxt, c0, DOWN, col, dashed)

    def _push_outside_box(r: int, c: int, dr_hint: int, dc_hint: int) -> tuple[int, int]:
        """If an endpoint landed inside a box border due to rounding, step outward into the adjacent free cell."""
        if 0 <= r < canvas_rows and 0 <= c < canvas_cols and box_occ[r][c] == -1:
            return r, c
        for dist in (1, 2, 3):
            nr, nc = r + dr_hint * dist, c + dc_hint * dist
            if 0 <= nr < canvas_rows and 0 <= nc < canvas_cols and box_occ[nr][nc] == -1:
                return nr, nc
        return max(0, min(canvas_rows - 1, r)), max(0, min(canvas_cols - 1, c))

    def _nudge_adjacent_to_box(r: int, c: int, dr_step: int, dc_step: int) -> tuple[int, int]:
        """Extend an edge endpoint up to 1 free cell so it touches its neighboring box border crisply."""
        nr, nc = r + dr_step, c + dc_step
        nnr, nnc = r + dr_step * 2, c + dc_step * 2
        if (
            0 <= nr < canvas_rows
            and 0 <= nc < canvas_cols
            and box_occ[nr][nc] == -1
            and 0 <= nnr < canvas_rows
            and 0 <= nnc < canvas_cols
            and box_occ[nnr][nnc] != -1
        ):
            return nr, nc
        return r, c

    def _snap_port_to_box_face(r: int, c: int, dr_toward_box: int, dc_toward_box: int) -> tuple[int, int]:
        """Clamp an endpoint touching a box corner/border so horizontal arrows hit vertical box sides (`│`)
        and vertical arrows hit horizontal box top/bottom edges (`─`).
        """
        nr, nc = r + dr_toward_box, c + dc_toward_box
        if 0 <= nr < canvas_rows and 0 <= nc < canvas_cols:
            b_idx = box_occ[nr][nc]
            if b_idx != -1:
                bx = diag.boxes[b_idx]
                if dc_toward_box != 0 and (bx.row1 - bx.row0) >= 2:
                    clamped_r = max(bx.row0 + 1, min(bx.row1 - 1, r))
                    if box_occ[clamped_r][c] == -1:
                        return clamped_r, c
                elif dr_toward_box != 0 and (bx.col1 - bx.col0) >= 2:
                    clamped_c = max(bx.col0 + 1, min(bx.col1 - 1, c))
                    if box_occ[r][clamped_c] == -1:
                        return r, clamped_c
        return r, c

    for ed in diag.edges:
        if ed.is_divider or len(ed.points) < 2:
            continue
        p_start, p_end = ed.points[0], ed.points[-1]
        dx_raw = p_end[0] - p_start[0]
        dy_raw = p_end[1] - p_start[1]

        c0 = max(1, min(canvas_cols - 2, int(round(_map_piecewise(p_start[0], xs, x_grid_pos)))))
        r0 = max(1, min(canvas_rows - 2, int(round(_map_piecewise(p_start[1], ys, y_grid_pos)))))
        c1 = max(1, min(canvas_cols - 2, int(round(_map_piecewise(p_end[0], xs, x_grid_pos)))))
        r1 = max(1, min(canvas_rows - 2, int(round(_map_piecewise(p_end[1], ys, y_grid_pos)))))

        # Determine initial/terminal raw tangent directions
        p_s1 = ed.points[1]
        p_e0 = ed.points[-2]
        sdx, sdy = p_s1[0] - p_start[0], p_s1[1] - p_start[1]
        edx, edy = p_end[0] - p_e0[0], p_end[1] - p_e0[1]

        # Push endpoints out of any box if rounding placed them on a border, then snap cleanly to box face
        if abs(sdx) >= abs(sdy):
            step_sc = 1 if sdx >= 0 else -1
            r0, c0 = _push_outside_box(r0, c0, 0, step_sc)
            r0, c0 = _nudge_adjacent_to_box(r0, c0, 0, -step_sc)
            r0, c0 = _snap_port_to_box_face(r0, c0, 0, -step_sc)
        else:
            step_sr = 1 if sdy >= 0 else -1
            r0, c0 = _push_outside_box(r0, c0, step_sr, 0)
            r0, c0 = _nudge_adjacent_to_box(r0, c0, -step_sr, 0)
            r0, c0 = _snap_port_to_box_face(r0, c0, -step_sr, 0)

        if abs(edx) >= abs(edy):
            step_ec = 1 if edx >= 0 else -1
            r1, c1 = _push_outside_box(r1, c1, 0, -step_ec)
            r1, c1 = _nudge_adjacent_to_box(r1, c1, 0, step_ec)
            r1, c1 = _snap_port_to_box_face(r1, c1, 0, step_ec)
        else:
            step_er = 1 if edy >= 0 else -1
            r1, c1 = _push_outside_box(r1, c1, -step_er, 0)
            r1, c1 = _nudge_adjacent_to_box(r1, c1, step_er, 0)
            r1, c1 = _snap_port_to_box_face(r1, c1, step_er, 0)

        # Route orthogonally between (r0, c0) and (r1, c1)
        if r0 == r1:
            _draw_ortho_segment(r0, c0, r1, c1, ed.stroke_rgb, ed.dashed)
            if c0 == c1:
                _mark_edge_cell(r0, c0, LEFT | RIGHT, ed.stroke_rgb, ed.dashed)
            end_dir = "R" if dx_raw >= 0 else "L"
            start_dir = "L" if dx_raw >= 0 else "R"
        elif c0 == c1:
            _draw_ortho_segment(r0, c0, r1, c1, ed.stroke_rgb, ed.dashed)
            end_dir = "D" if dy_raw >= 0 else "U"
            start_dir = "U" if dy_raw >= 0 else "D"
        else:
            # Decide H-V-H vs V-H-V routing from original start/end path tangents
            prefer_hvh = abs(sdx) >= abs(sdy) and abs(edx) >= abs(edy)
            if not prefer_hvh and abs(sdx) < abs(sdy) and abs(edx) < abs(edy):
                prefer_hvh = False
            elif not prefer_hvh:
                prefer_hvh = abs(dx_raw) >= abs(dy_raw)

            if prefer_hvh:
                mid_pt = ed.points[len(ed.points) // 2]
                c_mid = int(round(_map_piecewise(mid_pt[0], xs, x_grid_pos)))
                lo_c, hi_c = min(c0, c1), max(c0, c1)
                if hi_c - lo_c >= 2:
                    c_mid = max(lo_c + 1, min(hi_c - 1, c_mid))
                else:
                    c_mid = (c0 + c1) // 2
                # Pick a clear vertical channel column if `c_mid` hits a box
                if any(box_occ[rr][c_mid] != -1 for rr in range(min(r0, r1), max(r0, r1) + 1)):
                    for cand in range(lo_c + 1, hi_c):
                        if all(box_occ[rr][cand] == -1 for rr in range(min(r0, r1), max(r0, r1) + 1)):
                            c_mid = cand
                            break
                _draw_ortho_segment(r0, c0, r0, c_mid, ed.stroke_rgb, ed.dashed)
                _draw_ortho_segment(r0, c_mid, r1, c_mid, ed.stroke_rgb, ed.dashed)
                _draw_ortho_segment(r1, c_mid, r1, c1, ed.stroke_rgb, ed.dashed)
                end_dir = "R" if c1 > c_mid else ("L" if c1 < c_mid else ("D" if r1 > r0 else "U"))
                start_dir = "L" if c_mid > c0 else "R"
            else:
                mid_pt = ed.points[len(ed.points) // 2]
                r_mid = int(round(_map_piecewise(mid_pt[1], ys, y_grid_pos)))
                lo_r, hi_r = min(r0, r1), max(r0, r1)
                if hi_r - lo_r >= 2:
                    r_mid = max(lo_r + 1, min(hi_r - 1, r_mid))
                else:
                    r_mid = (r0 + r1) // 2
                _draw_ortho_segment(r0, c0, r_mid, c0, ed.stroke_rgb, ed.dashed)
                _draw_ortho_segment(r_mid, c0, r_mid, c1, ed.stroke_rgb, ed.dashed)
                _draw_ortho_segment(r_mid, c1, r1, c1, ed.stroke_rgb, ed.dashed)
                end_dir = "D" if r1 > r_mid else ("U" if r1 < r_mid else ("R" if c1 > c0 else "L"))
                start_dir = "U" if r_mid > r0 else "D"

        arrow_glyphs = {"R": "▸", "L": "◂", "D": "▾", "U": "▴"}
        if ed.has_end_arrow and box_occ[r1][c1] == -1:
            arrow_cells[(r1, c1)] = (arrow_glyphs[end_dir], ed.stroke_rgb)
        if ed.has_start_arrow and box_occ[r0][c0] == -1:
            arrow_cells[(r0, c0)] = (arrow_glyphs[start_dir], ed.stroke_rgb)

    # Flush edge glyphs from accumulated bitmasks
    _CORNER_MAP = {
        UP | RIGHT: "╰",
        UP | LEFT: "╯",
        DOWN | RIGHT: "╭",
        DOWN | LEFT: "╮",
        UP | DOWN | RIGHT: "├",
        UP | DOWN | LEFT: "┤",
        LEFT | RIGHT | DOWN: "┬",
        LEFT | RIGHT | UP: "┴",
        UP | RIGHT | DOWN | LEFT: "┼",
    }
    for r in range(canvas_rows):
        for c in range(canvas_cols):
            m = edge_mask[r][c]
            if m == 0 or box_occ[r][c] != -1:
                continue
            col = edge_col_map[r][c] or (224, 224, 224)
            is_d = edge_dash_map[r][c]
            if m in _CORNER_MAP:
                ch = _CORNER_MAP[m]
            elif m & (LEFT | RIGHT):
                ch = "╌" if is_d else "─"
            else:
                ch = "┆" if is_d else "│"
            _put_cell(r, c, ch, col, bg_def)

    for (ar, ac), (ach, acol) in arrow_cells.items():
        if box_occ[ar][ac] == -1:
            _put_cell(ar, ac, ach, acol, bg_def, bold=True)

    # --- 6. Layer 3: Styled Node Cards ---
    for bx in diag.boxes:
        r0, r1, c0, c1 = bx.row0, bx.row1, bx.col0, bx.col1
        if r1 <= r0 + 1 or c1 <= c0 + 1:
            continue
        card_bg = bx.fill_rgb
        bdr_col = bx.stroke_rgb if bx.stroke_rgb is not None else _derive_soft_border(card_bg, bg_def)
        tl, tr, bl, br = ("╭", "╮", "╰", "╯") if bx.rounded else ("┌", "┐", "└", "┘")

        # Fill interior background cleanly
        for r in range(r0 + 1, r1):
            for c in range(c0 + 1, c1):
                _put_cell(r, c, " ", None, card_bg)

        # Draw box border on canvas background (outer corners sit seamlessly on canvas_bg)
        _put_cell(r0, c0, tl, bdr_col, bg_def)
        _put_cell(r0, c1, tr, bdr_col, bg_def)
        _put_cell(r1, c0, bl, bdr_col, bg_def)
        _put_cell(r1, c1, br, bdr_col, bg_def)
        for c in range(c0 + 1, c1):
            _put_cell(r0, c, "─", bdr_col, bg_def)
            _put_cell(r1, c, "─", bdr_col, bg_def)
        for r in range(r0 + 1, r1):
            _put_cell(r, c0, "│", bdr_col, bg_def)
            _put_cell(r, c1, "│", bdr_col, bg_def)

        # Draw centered/anchored text lines inside the card
        inner_h = r1 - r0 - 1
        inner_w = c1 - c0 - 1
        visible_lines = bx.wrapped[:inner_h]
        top_pad = max(0, (inner_h - len(visible_lines)) // 2)
        for idx_l, (txt_str, meta) in enumerate(visible_lines):
            tr_row = r0 + 1 + top_pad + idx_l
            tw = _str_display_width(txt_str)
            if meta.anchor == "start":
                tc = c0 + 1 + (1 if inner_w - tw >= 2 else 0)
            elif meta.anchor == "end":
                tc = c1 - tw - (1 if inner_w - tw >= 2 else 0)
            else:
                tc = c0 + 1 + max(0, (inner_w - tw) // 2)
            ink = _ensure_readable_fg(meta.fg_rgb, card_bg)
            _draw_text_run(tr_row, tc, txt_str, ink, card_bg, bold=meta.bold, italic=meta.italic, max_c=c1)

    # --- 7. Layer 4: Floating Outside Labels ---
    for fg in diag.floats:
        r0, r1, c0, c1 = fg.row0, fg.row1, fg.col0, fg.col1
        band_h = max(1, r1 - r0 + 1)
        band_w = max(1, c1 - c0 + 1)
        visible_lines = fg.wrapped[:band_h]
        top_pad = max(0, (band_h - len(visible_lines)) // 2)
        for idx_l, (txt_str, meta) in enumerate(visible_lines):
            tr_row = min(canvas_rows - 2, r0 + top_pad + idx_l)
            tw = _str_display_width(txt_str)
            if fg.anchor == "end":
                tc = max(c0, c1 - tw + 1)
            elif fg.anchor == "middle":
                tc = c0 + max(0, (band_w - tw) // 2)
            else:
                tc = c0
            ink = _ensure_readable_fg(meta.fg_rgb, bg_def)
            _draw_text_run(tr_row, tc, txt_str, ink, bg_def, bold=meta.bold, italic=meta.italic, max_c=c1 + 1)

    return _RenderedDiagramGrid(cols=canvas_cols, rows=canvas_rows, cells=grid, truncated=any_truncated)


def _format_diagram_ansi_lines(dgrid: _RenderedDiagramGrid, *, color_enabled: bool = True) -> list[str]:
    """Serialize a `_RenderedDiagramGrid` into compact 24-bit ANSI (or plain monochrome Unicode) lines."""
    border_c = "\x1b[38;5;240m" if color_enabled else ""
    rst = "\x1b[0m" if color_enabled else ""
    lines = [f"{border_c}╭{'─' * dgrid.cols}╮{rst}"]
    for row in dgrid.cells:
        if not color_enabled:
            plain = "".join(cell[0] for cell in row if cell[0] != "")
            lines.append(f"│{plain}│")
            continue
        parts: list[str] = [f"{border_c}│{rst}"]
        cur_key: tuple[Any, ...] | None = None
        run_chars: list[str] = []
        for ch, fg, bg, bold, italic in row:
            if ch == "":
                continue
            key = (fg, bg, bold, italic)
            if key != cur_key:
                if run_chars and cur_key is not None:
                    parts.append("".join(run_chars))
                    run_chars = []
                codes: list[str] = ["0"]
                if bold:
                    codes.append("1")
                if italic:
                    codes.append("3")
                if fg is not None:
                    codes.append(f"38;2;{fg[0]};{fg[1]};{fg[2]}")
                if bg is not None:
                    codes.append(f"48;2;{bg[0]};{bg[1]};{bg[2]}")
                parts.append(f"\x1b[{';'.join(codes)}m")
                cur_key = key
            run_chars.append(ch)
        if run_chars:
            parts.append("".join(run_chars))
        parts.append(f"{rst}{border_c}│{rst}")
        lines.append("".join(parts))
    lines.append(f"{border_c}╰{'─' * dgrid.cols}╯{rst}")
    return lines


def _format_diagram_ptk_fragments(dgrid: _RenderedDiagramGrid, *, indent: str = "  ") -> list[tuple[str, str]]:
    """Serialize a `_RenderedDiagramGrid` into coalesced `prompt_toolkit` `FormattedText` fragments."""
    frags: list[tuple[str, str]] = [("class:border", f"{indent}╭{'─' * dgrid.cols}╮\n")]
    for row in dgrid.cells:
        frags.append(("class:border", f"{indent}│"))
        run_style = ""
        run_buf: list[str] = []
        for ch, fg, bg, bold, italic in row:
            if ch == "":
                continue
            sparts: list[str] = []
            if fg is not None:
                sparts.append(f"fg:#{fg[0]:02x}{fg[1]:02x}{fg[2]:02x}")
            if bg is not None:
                sparts.append(f"bg:#{bg[0]:02x}{bg[1]:02x}{bg[2]:02x}")
            if bold:
                sparts.append("bold")
            if italic:
                sparts.append("italic")
            st = " ".join(sparts)
            if st == run_style:
                run_buf.append(ch)
            else:
                if run_buf:
                    frags.append((run_style, "".join(run_buf)))
                run_style = st
                run_buf = [ch]
        if run_buf:
            frags.append((run_style, "".join(run_buf)))
        frags.append(("class:border", "│\n"))
    frags.append(("class:border", f"{indent}╰{'─' * dgrid.cols}╯\n"))
    return frags


def _shorten_home_path(path_str: str) -> str:
    home = str(Path.home())
    if path_str.startswith(home + "/"):
        return "~" + path_str[len(home) :]
    return path_str


def _detect_inline_pixel_protocol(mode: str) -> str:
    if mode in ("kitty", "iterm2", "ansi"):
        return mode
    if not sys.stdout.isatty() or os.environ.get("TMUX"):
        return "ansi"
    if os.environ.get("KITTY_WINDOW_ID") or os.environ.get("GHOSTTY_RESOURCES_DIR") or os.environ.get("TERM") in ("xterm-kitty", "xterm-ghostty"):
        return "kitty"
    if os.environ.get("TERM_PROGRAM") in ("iTerm.app", "WezTerm"):
        return "iterm2"
    return "ansi"


def _compute_canvas_cells(w: int, h: int, max_cols: int, max_rows: int = 26) -> tuple[int, int]:
    # Terminal character cells are ~1:2 aspect ratio; each cell holds 2 vertical half-block subpixels (`▀`)
    cols = max(20, min(max_cols, 96))
    aspect = max(0.15, min(h / max(1, w), 3.0))
    sub_h = max(8, int(round(cols * aspect)))
    if sub_h > max_rows * 2:
        scale = (max_rows * 2) / sub_h
        sub_h = max_rows * 2
        cols = max(16, int(round(cols * scale)))
    if sub_h % 2 == 1:
        sub_h += 1
    return cols, sub_h


def _format_kitty_png(png_bytes: bytes, cols: int) -> str:
    b64 = base64.b64encode(png_bytes).decode("ascii")
    chunks: list[str] = []
    step = 4096
    for i in range(0, len(b64), step):
        part = b64[i : i + step]
        more = 1 if (i + step) < len(b64) else 0
        if i == 0:
            chunks.append(f"\x1b_Ga=T,f=100,c={cols},q=2,m={more};{part}\x1b\\")
        else:
            chunks.append(f"\x1b_Gm={more};{part}\x1b\\")
    return "".join(chunks)


def _format_iterm2_png(png_bytes: bytes, cols: int) -> str:
    b64 = base64.b64encode(png_bytes).decode("ascii")
    return f"\x1b]1337;File=inline=1;size={len(png_bytes)};width={cols};preserveAspectRatio=1:{b64}\x07"


def render_svg_block_ansi(
    block: SvgBlock,
    *,
    max_cols: int = 88,
    color_enabled: bool = True,
    mode: str = "auto",
) -> str:
    """Render a sanitized `SvgBlock` into a terminal-ready string:
    - Kitty/Ghostty or iTerm2/WezTerm inline PNG when native pixel protocol is active
    - Smart 24-bit TrueColor Unicode diagram canvas for structured flowcharts / architecture diagrams
    - Crisp 24-bit TrueColor `▀` half-block pixel canvas (or monochrome shade fallback) for artwork / logos
    """
    info = rasterize_and_persist_svg(block)
    rw, rh, rgba = info["raster_width"], info["raster_height"], info["rgba"]
    bg = _pick_auto_contrast_bg(rw, rh, rgba)
    cols, sub_h = _compute_canvas_cells(info["width"], info["height"], max_cols)

    try:
        import i18n as _i18n

        lbl_svg = _i18n.tr("SVG 矢量图渲染")
    except Exception:  # noqa: BLE001
        lbl_svg = "SVG Preview"

    title_part = f" · {block.title}" if block.title else ""
    hdr_plain = f"✦ {lbl_svg}{title_part} ({block.width}×{block.height})"
    foot_plain = f"  PNG: {info['png_path']}  |  SVG: {info['svg_path']}"

    proto = _detect_inline_pixel_protocol(mode) if color_enabled else "mono"
    lines: list[str] = []
    if color_enabled:
        lines.append(f"\x1b[38;5;75;1m{hdr_plain}\x1b[0m")
    else:
        lines.append(hdr_plain)

    used_diagram = False
    diagram_truncated = False
    disp_cols = cols

    if proto == "kitty":
        lines.append(_format_kitty_png(info["png_bytes"], cols))
    elif proto == "iterm2":
        lines.append(_format_iterm2_png(info["png_bytes"], cols))
    else:
        diag = _extract_svg_diagram(block.clean_svg, theme="dark")
        dgrid = _render_diagram_to_grid(diag, max_cols=max_cols) if diag is not None else None
        if dgrid is not None:
            lines.extend(_format_diagram_ansi_lines(dgrid, color_enabled=color_enabled))
            used_diagram = True
            diagram_truncated = dgrid.truncated
            disp_cols = dgrid.cols
        else:
            grid = downsample_rgba_box(rw, rh, rgba, cols, sub_h, bg_rgb=bg)
            shades = " ░▒▓█"
            border_c = "\x1b[38;5;240m" if color_enabled else ""
            rst = "\x1b[0m" if color_enabled else ""
            lines.append(f"{border_c}╭{'─' * cols}╮{rst}")
            for row_pair in range(0, sub_h, 2):
                row_chars: list[str] = [f"{border_c}│{rst}"]
                y_top = row_pair
                y_bot = row_pair + 1
                for x in range(cols):
                    ti = (y_top * cols + x) * 4
                    bi = (y_bot * cols + x) * 4
                    r1, g1, b1 = grid[ti], grid[ti + 1], grid[ti + 2]
                    r2, g2, b2 = grid[bi], grid[bi + 1], grid[bi + 2]
                    if color_enabled:
                        row_chars.append(f"\x1b[38;2;{r1};{g1};{b1};48;2;{r2};{g2};{b2}m▀")
                    else:
                        lum = ((r1 + r2) * 0.1063 + (g1 + g2) * 0.3576 + (b1 + b2) * 0.0361) / 255.0
                        s_idx = max(0, min(len(shades) - 1, int(round(lum * (len(shades) - 1)))))
                        row_chars.append(shades[s_idx])
                row_chars.append(f"{rst}{border_c}│{rst}")
                lines.append("".join(row_chars))
            lines.append(f"{border_c}╰{'─' * cols}╯{rst}")

    if block.texts and (not used_diagram or diagram_truncated):
        cap_lines = _wrap_to_width(" · ".join(block.texts[:16]), max(24, disp_cols), max_lines=2)
        for idx_c, cl in enumerate(cap_lines):
            prefix = "  Aa: " if idx_c == 0 else "      "
            lines.append(f"\x1b[38;5;246m{prefix}{cl}\x1b[0m" if color_enabled else f"{prefix}{cl}")
    lines.append(f"\x1b[38;5;243m{foot_plain}\x1b[0m" if color_enabled else foot_plain)
    return "\n".join(lines)


def render_inline_svgs_in_text(
    text: str,
    *,
    color_enabled: bool = True,
    max_cols: int | None = None,
) -> str:
    """Replace all SVG blocks in a Markdown response with rendered terminal graphics cards."""
    mode = get_svg_render_mode()
    if mode == "off" or not text:
        return text
    blocks = extract_svg_blocks(text)
    if not blocks:
        return text
    if max_cols is None:
        try:
            max_cols = max(36, min(shutil.get_terminal_size((100, 24)).columns - 4, 112))
        except Exception:  # noqa: BLE001
            max_cols = 88

    out_parts: list[str] = []
    cursor = 0
    for blk in blocks:
        out_parts.append(text[cursor : blk.start])
        try:
            rendered = render_svg_block_ansi(blk, max_cols=max_cols, color_enabled=color_enabled, mode=mode)
            out_parts.append("\n" + rendered + "\n")
        except Exception:  # noqa: BLE001
            out_parts.append(text[blk.start : blk.end])
        cursor = blk.end
    out_parts.append(text[cursor:])
    return "".join(out_parts)


def render_svg_ptk_fragments(
    raw_svg: str,
    *,
    max_cols: int = 88,
    indent: str = "  ",
) -> list[tuple[str, str]]:
    """Render an SVG block into `prompt_toolkit` `FormattedText` `(style, text)` fragments.
    Uses the 24-bit TrueColor Smart Unicode Diagram Renderer for structured diagrams (crisp, legible CJK & arrows)
    and falls back to 24-bit `#rrggbb` half-block cells for logos/illustrations.
    """
    mode = get_svg_render_mode()
    if mode == "off":
        return []
    eff_max_cols = max(28, min(int(max_cols), 116))
    cache_key = (hashlib.sha256(raw_svg.encode("utf-8")).hexdigest()[:20], eff_max_cols, indent, mode)
    cached_ptk = _PTK_RENDER_CACHE.get(cache_key)
    if cached_ptk is not None:
        _PTK_RENDER_CACHE.move_to_end(cache_key)
        return list(cached_ptk)

    clean_s, w, h, title, texts = sanitize_svg_xml(raw_svg)
    blk = SvgBlock(1, 0, len(raw_svg), raw_svg, clean_s, w, h, title, texts, True)
    info = rasterize_and_persist_svg(blk)

    try:
        import i18n as _i18n

        lbl_svg = _i18n.tr("SVG 矢量图渲染")
    except Exception:  # noqa: BLE001
        lbl_svg = "SVG Preview"

    title_part = f" · {title}" if title else ""
    hdr_txt = _clip_to_width(f"✦ {lbl_svg}{title_part} ({w}×{h})", max(24, eff_max_cols))
    frags: list[tuple[str, str]] = [("class:accent bold", f"{indent}{hdr_txt}\n")]

    diag = _extract_svg_diagram(clean_s, theme="dark")
    dgrid = _render_diagram_to_grid(diag, max_cols=eff_max_cols) if diag is not None else None
    used_diagram = False
    diagram_truncated = False

    if dgrid is not None:
        frags.extend(_format_diagram_ptk_fragments(dgrid, indent=indent))
        used_diagram = True
        diagram_truncated = dgrid.truncated
        disp_cols = dgrid.cols
    else:
        rw, rh, rgba = info["raster_width"], info["raster_height"], info["rgba"]
        bg = _pick_auto_contrast_bg(rw, rh, rgba)
        cols, sub_h = _compute_canvas_cells(w, h, max(24, min(eff_max_cols - 2, 84)), max_rows=22)
        grid = downsample_rgba_box(rw, rh, rgba, cols, sub_h, bg_rgb=bg)
        disp_cols = cols
        frags.append(("class:border", f"{indent}╭{'─' * cols}╮\n"))
        for row_pair in range(0, sub_h, 2):
            frags.append(("class:border", f"{indent}│"))
            y_top = row_pair
            y_bot = row_pair + 1
            run_style = ""
            run_len = 0
            for x in range(cols):
                ti = (y_top * cols + x) * 4
                bi = (y_bot * cols + x) * 4
                st = f"fg:#{grid[ti]:02x}{grid[ti+1]:02x}{grid[ti+2]:02x} bg:#{grid[bi]:02x}{grid[bi+1]:02x}{grid[bi+2]:02x}"
                if st == run_style:
                    run_len += 1
                else:
                    if run_len > 0:
                        frags.append((run_style, "▀" * run_len))
                    run_style = st
                    run_len = 1
            if run_len > 0:
                frags.append((run_style, "▀" * run_len))
            frags.append(("class:border", "│\n"))
        frags.append(("class:border", f"{indent}╰{'─' * cols}╯\n"))

    if texts and (not used_diagram or diagram_truncated):
        cap_lines = _wrap_to_width(" · ".join(texts[:16]), max(24, disp_cols - 4), max_lines=2)
        for idx_c, cl in enumerate(cap_lines):
            prefix = "Aa: " if idx_c == 0 else "    "
            frags.append(("class:meta", f"{indent}{prefix}{cl}\n"))

    png_short = _shorten_home_path(info["png_path"])
    svg_short = _shorten_home_path(info["svg_path"])
    foot_one = f"PNG: {png_short}  |  SVG: {svg_short}"
    if _str_display_width(foot_one) <= eff_max_cols:
        frags.append(("class:meta", f"{indent}{foot_one}\n"))
    else:
        frags.append(("class:meta", f"{indent}{_clip_to_width(f'PNG: {png_short}', eff_max_cols)}\n"))
        frags.append(("class:meta", f"{indent}{_clip_to_width(f'SVG: {svg_short}', eff_max_cols)}\n"))

    _PTK_RENDER_CACHE[cache_key] = list(frags)
    while len(_PTK_RENDER_CACHE) > _MEM_CACHE_MAX:
        _PTK_RENDER_CACHE.popitem(last=False)
    return frags


def render_svgs_for_return(text: str) -> list[dict[str, Any]]:
    """Extract, sanitize, rasterize, and persist all SVGs in `text` for MCP / JSON return payloads."""
    if not text or get_svg_render_mode() == "off":
        return []
    blocks = extract_svg_blocks(text)
    if not blocks:
        return []
    rendered: list[dict[str, Any]] = []
    for blk in blocks[:8]:
        try:
            info = rasterize_and_persist_svg(blk)
            rendered.append(
                {
                    "index": info["index"],
                    "title": info["title"],
                    "width": info["width"],
                    "height": info["height"],
                    "svg_path": info["svg_path"],
                    "png_path": info["png_path"],
                    "mime_type": "image/png",
                    "png_base64": base64.b64encode(info["png_bytes"]).decode("ascii"),
                }
            )
        except Exception:  # noqa: BLE001
            continue
    return rendered
