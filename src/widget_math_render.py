#!/usr/bin/env python3
"""Zero-dependency terminal renderer for Gemini Web `<TemplateWidget>` charts & LaTeX math (`$...$`, `$$...$$`).

Capabilities:
1. `<TemplateWidget>` structured chart & table rendering (24-bit TrueColor ANSI + `prompt_toolkit` `FormattedText`):
   - `line_chart` / `area_chart`: high-resolution 2x4 Unicode Braille (`⠀`..`⣿`) multi-series trend canvas
     with Y-axis ticks, X-axis category alignment, and exact per-series numeric readout rows.
   - `bar_chart` / `horizontal_bar_chart` / `stacked_bar_chart`: 1/8-cell subpixel (`█▉▊▋▌▍▎▏`) grouped horizontal
     comparison bars with peak value emphasis and legend.
   - `pie_chart` / `donut_chart`: proportional 24-bit stacked distribution bar + percentage breakdown.
   - Graceful fallback table/card for arbitrary unknown widget JSON schemas, plus streaming incomplete-tag shielding.
2. LaTeX math to readable Unicode typography (`$...$`, `$$...$$`, `\\(...\\)`, `\\[...\\]`):
   - Greek alphabet, operators, relations, arrows, set/calculus symbols, blackboard bold (`\\mathbb`),
     `\\text{...}`, `\\frac{a}{b}`, `\\sqrt{x}`, superscripts (`^`) & subscripts (`_`), matrices/cases/aligned blocks.
   - Strict currency guard (`$100 and $200` is preserved verbatim; `\\$` unescapes cleanly; code spans untouched).
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import math
import os
import re
import unicodedata
from pathlib import Path
from typing import Any

# Distinct high-contrast 24-bit data visualization palette on dark terminal backgrounds
_SERIES_PALETTE_RGB: tuple[tuple[int, int, int], ...] = (
    (56, 189, 248),   # Sky Cyan (#38bdf8)
    (251, 146, 60),   # Coral Orange (#fb923c)
    (52, 211, 153),   # Emerald (#34d399)
    (192, 132, 252),  # Violet (#c084fc)
    (251, 191, 36),   # Amber (#fbbf24)
    (244, 114, 182),  # Rose Pink (#f472b6)
)

_TEMPLATE_WIDGET_CLOSED_RE = re.compile(
    r"<(?P<tag>TemplateWidget|GenerateWidget)\b(?P<attrs>(?:[^>\"']|\"[^\"]*\"|'[^']*')*)>(?P<body>[\s\S]*?)</(?P=tag)\s*>",
    re.IGNORECASE,
)
_TEMPLATE_WIDGET_SELFCLOSE_RE = re.compile(
    r"<(?P<tag>TemplateWidget|GenerateWidget)\b(?P<attrs>(?:[^>\"']|\"[^\"]*\"|'[^']*')*)/>",
    re.IGNORECASE,
)
_TEMPLATE_WIDGET_UNCLOSED_RE = re.compile(
    r"<(?P<tag>TemplateWidget|GenerateWidget)\b(?P<attrs>(?:[^>\"']|\"[^\"]*\"|'[^']*')*)(?:>(?P<body>[\s\S]*))?$",
    re.IGNORECASE,
)
_TEMPLATE_WIDGET_OPEN_START_RE = re.compile(
    r"<(?:TemplateWidget|GenerateWidget)\b",
    re.IGNORECASE,
)
_TOP_CODE_FENCE_OPEN_RE = re.compile(
    r"^[ \t]*(`{3,}|~{3,})[^\r\n]*\r?(?:\n|$)",
    re.MULTILINE,
)
_STRAY_CLOSING_WIDGET_RE = re.compile(
    r"(?m)^[ \t]*<?/(?:TemplateWidget|GenerateWidget)>?[ \t]*\r?\n?",
    re.IGNORECASE,
)
_XML_ATTR_RE = re.compile(r'([A-Za-z0-9_:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', re.DOTALL)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_FENCED_HTML_RE = re.compile(r"```(?:html)?\s*(<!DOCTYPE\b[\s\S]*?|<html\b[\s\S]*?)```", re.IGNORECASE)


def _scan_top_level_widgets_and_fences(text: str) -> list[tuple[str, int, int, re.Match[str] | None]]:
    """Scan `text` left-to-right into `(kind, start, end, match)` segments where outer Markdown code fences
    protect example `<TemplateWidget>` snippets inside them, while top-level widgets absorb any inner ```json / ```html fences.
    `kind` is one of: `'plain'`, `'fence'`, `'widget_closed'`, `'widget_unclosed'`.
    """
    segments: list[tuple[str, int, int, re.Match[str] | None]] = []
    pos = 0
    n = len(text)
    while pos < n:
        m_f = _TOP_CODE_FENCE_OPEN_RE.search(text, pos)
        m_w = _TEMPLATE_WIDGET_OPEN_START_RE.search(text, pos)
        if m_f is None and m_w is None:
            segments.append(("plain", pos, n, None))
            break
        f_idx = m_f.start() if m_f is not None else n + 1
        w_idx = m_w.start() if m_w is not None else n + 1
        if f_idx < w_idx and m_f is not None:
            if f_idx > pos:
                segments.append(("plain", pos, f_idx, None))
            marker = m_f.group(1)
            close_re = re.compile(rf"^[ \t]*{re.escape(marker[0])}{{{len(marker)},}}[ \t]*\r?(?:\n|$)", re.MULTILINE)
            m_fc = close_re.search(text, m_f.end())
            f_end = m_fc.end() if m_fc is not None else n
            segments.append(("fence", f_idx, f_end, None))
            pos = f_end
        elif m_w is not None:
            if w_idx > pos:
                segments.append(("plain", pos, w_idx, None))
            m_closed = _TEMPLATE_WIDGET_CLOSED_RE.match(text, w_idx)
            if m_closed is None:
                m_closed = _TEMPLATE_WIDGET_SELFCLOSE_RE.match(text, w_idx)
            if m_closed is not None:
                segments.append(("widget_closed", w_idx, m_closed.end(), m_closed))
                pos = m_closed.end()
            else:
                m_un = _TEMPLATE_WIDGET_UNCLOSED_RE.match(text, w_idx)
                if m_un is not None:
                    segments.append(("widget_unclosed", w_idx, n, m_un))
                    pos = n
                else:
                    segments.append(("plain", w_idx, w_idx + 1, None))
                    pos = w_idx + 1
    return segments


def iter_closed_widget_blocks(text: str) -> list[str]:
    if not text:
        return []
    return [text[s:e] for kind, s, e, _ in _scan_top_level_widgets_and_fences(text) if kind == "widget_closed"]


def strip_top_level_widgets(text: str) -> str:
    """Remove top-level `<TemplateWidget>` / `<GenerateWidget>` blocks and `agx-widget` blocks while preserving real code fences."""
    if not text:
        return text
    out: list[str] = []
    for kind, s, e, _ in _scan_top_level_widgets_and_fences(text):
        chunk = text[s:e]
        if kind in ("widget_closed", "widget_unclosed"):
            continue
        if kind == "fence":
            first_ln = chunk.splitlines()[0].strip() if chunk else ""
            if re.match(r"^(?:`{3,}|~{3,})\s*agx-widget\b", first_ln, re.IGNORECASE):
                continue
            out.append(chunk)
        else:
            out.append(_STRAY_CLOSING_WIDGET_RE.sub("", chunk))
    return "".join(out)


def _widget_cache_dir() -> Path:
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    root = Path(xdg_cache).expanduser() if xdg_cache else (Path.home() / ".cache")
    d = root / "agx" / "widgets"
    try:
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _shorten_home(path_str: str) -> str:
    home = str(Path.home())
    if path_str.startswith(home + "/"):
        return "~" + path_str[len(home) :]
    return path_str


def char_display_width(ch: str) -> int:
    if not ch:
        return 0
    cp = ord(ch)
    if cp < 32 or cp == 0x7F:
        return 0
    if unicodedata.combining(ch):
        return 0
    if unicodedata.category(ch) in ("Cf", "Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def str_display_width(text: str) -> int:
    return sum(char_display_width(ch) for ch in text)


def clip_to_width(text: str, max_w: int, ellipsis: str = "…") -> str:
    limit = max(0, int(max_w))
    if limit == 0 or not text:
        return ""
    if str_display_width(text) <= limit:
        return text
    ell_w = str_display_width(ellipsis) if ellipsis else 0
    budget = max(0, limit - ell_w)
    out: list[str] = []
    used = 0
    truncated = False
    for ch in text:
        cw = char_display_width(ch)
        if cw == 0:
            if out:
                out.append(ch)
            continue
        if truncated or used + cw > budget:
            truncated = True
            continue
        out.append(ch)
        used += cw
    return "".join(out) + (ellipsis if ell_w <= limit else "")


def pad_right_to_width(text: str, width: int) -> str:
    clipped = clip_to_width(text, width)
    pad = max(0, width - str_display_width(clipped))
    return clipped + (" " * pad)


def pad_left_to_width(text: str, width: int) -> str:
    clipped = clip_to_width(text, width)
    pad = max(0, width - str_display_width(clipped))
    return (" " * pad) + clipped


def _parse_hex_rgb(raw: str | None, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    if not raw or not isinstance(raw, str):
        return fallback
    s = raw.strip().lstrip("#")
    if len(s) == 3 and all(c in "0123456789abcdefABCDEF" for c in s):
        rgb = (int(s[0] * 2, 16), int(s[1] * 2, 16), int(s[2] * 2, 16))
    elif len(s) >= 6 and all(c in "0123456789abcdefABCDEF" for c in s[:6]):
        rgb = (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    else:
        return fallback
    # Boost overly dark colors so bars/lines stay crisp on dark terminal themes
    lum = 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
    if lum < 75.0:
        return (min(255, rgb[0] + 75), min(255, rgb[1] + 75), min(255, rgb[2] + 85))
    return rgb


def _parse_xml_attrs(attr_str: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in _XML_ATTR_RE.finditer(attr_str or ""):
        k = m.group(1).strip()
        v = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        attrs[k] = html.unescape(v).strip()
    return attrs


def _to_finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _format_num(val: float, unit: str = "") -> str:
    if not math.isfinite(val):
        return "-"
    if abs(val - round(val)) < 1e-6:
        s = f"{int(round(val))}"
    elif abs(val) >= 100:
        s = f"{val:.1f}".rstrip("0").rstrip(".")
    else:
        s = f"{val:.2f}".rstrip("0").rstrip(".")
    if unit == "%":
        return f"{s}%"
    if unit:
        return f"{s} {unit}" if unit[0].isalpha() else f"{s}{unit}"
    return s


# ---------------------------------------------------------------------------
# 1. `<TemplateWidget>` Normalization & Structured Chart Rendering
# ---------------------------------------------------------------------------


def parse_template_widget(raw_widget_xml: str) -> dict[str, Any] | None:
    """Parse a `<TemplateWidget ...>...</TemplateWidget>` block into normalized chart metadata & series."""
    m = _TEMPLATE_WIDGET_CLOSED_RE.search(raw_widget_xml or "")
    if m:
        attrs = _parse_xml_attrs(m.group("attrs") or "")
        body = (m.group("body") or "").strip()
    else:
        return None

    fm = _FENCED_JSON_RE.search(body)
    json_str = fm.group(1).strip() if fm else body
    if not json_str:
        return None
    # Locate outer JSON object/array if extra prose surrounds it
    if not json_str.startswith(("{", "[")):
        b_idx = json_str.find("{")
        e_idx = json_str.rfind("}")
        if 0 <= b_idx < e_idx:
            json_str = json_str[b_idx : e_idx + 1]
    try:
        spec = json.loads(html.unescape(json_str))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(spec, dict):
        return None

    t_name = str(attrs.get("templateName") or spec.get("type") or spec.get("chartType") or "chart").strip().lower()
    header_title = str(attrs.get("header_title") or "").strip()
    title = str(spec.get("title") or header_title or "数据图表").strip()
    unit = str(spec.get("unit") or "").strip()
    labels_meta = spec.get("labels") if isinstance(spec.get("labels"), dict) else {}
    x_axis_lbl = str(labels_meta.get("xAxis") or spec.get("xAxisLabel") or "").strip()
    y_axis_lbl = str(labels_meta.get("yAxis") or spec.get("yAxisLabel") or "").strip()
    if not unit and "(%)" in y_axis_lbl:
        unit = "%"

    raw_data = spec.get("data")
    raw_series = spec.get("series")
    categories: list[str] = []
    single_vals: list[float] = []
    if isinstance(spec.get("categories"), list):
        categories = [str(x) for x in spec["categories"]]
    elif isinstance(spec.get("xAxis"), dict) and isinstance(spec["xAxis"].get("data"), list):
        categories = [str(x) for x in spec["xAxis"]["data"]]

    if isinstance(raw_data, list):
        has_preset_cats = bool(categories)
        for idx, item in enumerate(raw_data):
            if isinstance(item, dict):
                lbl = str(
                    item.get("label")
                    or item.get("name")
                    or item.get("category")
                    or item.get("x")
                    or f"#{idx + 1}"
                ).strip()
                v_raw = item.get("value")
                if v_raw is None:
                    v_raw = item.get("y", item.get("score", item.get("count")))
                fv = _to_finite_float(v_raw)
                if fv is not None:
                    single_vals.append(fv)
                    if not has_preset_cats:
                        categories.append(lbl)
                elif not has_preset_cats and raw_series:
                    categories.append(lbl)
            else:
                fv = _to_finite_float(item)
                if fv is not None:
                    single_vals.append(fv)
                    if not has_preset_cats:
                        categories.append(f"#{len(categories) + 1}")

    series_out: list[dict[str, Any]] = []
    if isinstance(raw_series, list) and raw_series:
        for s_idx, s_item in enumerate(raw_series):
            if not isinstance(s_item, dict):
                continue
            s_name = str(s_item.get("name") or s_item.get("label") or f"系列 {s_idx + 1}").strip()
            vals_src = s_item.get("values") if isinstance(s_item.get("values"), list) else s_item.get("data")
            vals: list[float] = []
            if isinstance(vals_src, list):
                for v in vals_src:
                    fv = _to_finite_float(v)
                    if fv is not None:
                        vals.append(fv)
                    elif isinstance(v, dict):
                        fv_d = _to_finite_float(v.get("value", v.get("y")))
                        if fv_d is not None:
                            vals.append(fv_d)
            if vals:
                col = _parse_hex_rgb(
                    s_item.get("color"),
                    _SERIES_PALETTE_RGB[len(series_out) % len(_SERIES_PALETTE_RGB)],
                )
                series_out.append({"name": s_name, "values": vals, "rgb": col})

    if not series_out and single_vals:
        series_out.append(
            {
                "name": y_axis_lbl or title,
                "values": single_vals,
                "rgb": _SERIES_PALETTE_RGB[0],
            }
        )

    max_points = max((len(s["values"]) for s in series_out), default=len(categories))
    while len(categories) < max_points:
        categories.append(f"#{len(categories) + 1}")

    return {
        "template_name": t_name,
        "header_title": header_title,
        "title": title,
        "unit": unit,
        "x_axis": x_axis_lbl,
        "y_axis": y_axis_lbl,
        "categories": categories[:max_points],
        "series": series_out,
        "raw_spec": spec,
    }


def normalize_template_widgets_for_render(text: str) -> str:
    """Convert top-level `<TemplateWidget>` and `<GenerateWidget>` blocks into fenced ```agx-widget blocks
    (base64-armored so nested ```json / ```html fences and tag substrings never collide), while leaving
    literal example tags inside outer Markdown code fences completely untouched.
    """
    if not text:
        return text
    low = text.lower()
    if "templatewidget" not in low and "generatewidget" not in low:
        return text

    out_parts: list[str] = []
    for kind, s, e, match in _scan_top_level_widgets_and_fences(text):
        chunk = text[s:e]
        if kind == "fence":
            out_parts.append(chunk)
        elif kind == "widget_closed":
            raw_block = chunk.strip()
            b64 = base64.b64encode(raw_block.encode("utf-8")).decode("ascii")
            out_parts.append(f"\n```agx-widget\n{b64}\n```\n")
        elif kind == "widget_unclosed" and match is not None:
            attrs = _parse_xml_attrs(match.group("attrs") or "")
            ht = (
                attrs.get("header_title")
                or attrs.get("component_placeholder_id")
                or attrs.get("templateName")
                or attrs.get("type")
                or "交互可视化组件"
            )
            out_parts.append(f"\n> ✦ 正在接收可视化组件：{ht}…\n")
        else:
            out_parts.append(_STRAY_CLOSING_WIDGET_RE.sub("", chunk))
    return "".join(out_parts)


# Styled cell segment: `(rgb_or_role, text, bold)` where `rgb_or_role` is `(r,g,b)` or `"border"` / `"text"` / `"muted"` / `"accent"`
StyledSeg = tuple[Any, str, bool]


def _seg_list_width(segs: list[StyledSeg]) -> int:
    return sum(str_display_width(s[1]) for s in segs)


def _frame_card_rows(title: str, badge: str, body_rows: list[list[StyledSeg]], max_cols: int) -> list[list[StyledSeg]]:
    """Wrap chart rows inside a CJK-exact rounded card frame (`╭─...─╮` ... `╰─...─╯`)."""
    hard_cap = max(10, min(int(max_cols) - 2, 106))
    min_floor = min(32, hard_cap)
    content_w = max((_seg_list_width(r) for r in body_rows), default=min_floor)
    hdr_plain = f" ✦ {title} " + (f"· {badge} " if badge else "")
    inner_w = max(min_floor, min(hard_cap, max(content_w + 2, str_display_width(hdr_plain) + 4)))

    title_budget = max(4, inner_w - (str_display_width(badge) + 6 if (badge and inner_w >= 28) else 2))
    title_clipped = clip_to_width(f" ✦ {title} ", title_budget)
    used_hdr = str_display_width(title_clipped)
    top_row: list[StyledSeg] = [("border", "╭─", False), ("accent", title_clipped, True)]
    if badge and used_hdr + str_display_width(badge) + 4 <= inner_w:
        b_txt = f"{badge} "
        top_row.append(("muted", b_txt, False))
        used_hdr += str_display_width(b_txt)
    rem_dashes = max(1, inner_w - 1 - used_hdr)
    top_row.append(("border", ("─" * rem_dashes) + "╮", False))

    framed: list[list[StyledSeg]] = [top_row]
    for r in body_rows:
        rw = _seg_list_width(r)
        if rw > inner_w - 2:
            # Safely clip trailing segments so right border never shifts
            clipped_r: list[StyledSeg] = []
            budget = inner_w - 2
            for role, txt, bld in r:
                if budget <= 0:
                    break
                tw = str_display_width(txt)
                if tw <= budget:
                    clipped_r.append((role, txt, bld))
                    budget -= tw
                else:
                    part = clip_to_width(txt, budget, ellipsis="…")
                    clipped_r.append((role, part, bld))
                    budget -= str_display_width(part)
                    break
            r = clipped_r
            rw = _seg_list_width(r)
        pad = max(0, inner_w - 2 - rw)
        framed.append([("border", "│ ", False), *r, ("text", " " * pad, False), ("border", " │", False)])

    framed.append([("border", f"╰{'─' * inner_w}╯", False)])
    return framed


def _build_braille_line_chart_rows(parsed: dict[str, Any], avail_w: int) -> list[list[StyledSeg]]:
    """Render a multi-series line/area chart using a 2x4 subpixel Unicode Braille canvas + exact data matrix."""
    cats: list[str] = parsed["categories"]
    series: list[dict[str, Any]] = parsed["series"]
    unit: str = parsed["unit"]
    n_pts = len(cats)

    all_vals = [v for s in series for v in s["values"] if math.isfinite(v)]
    if not all_vals or n_pts == 0:
        return [[("muted", "(无有效图表数据)", False)]]

    v_min = min(0.0, min(all_vals))
    v_max = max(all_vals)
    if v_max <= v_min:
        v_max = v_min + 1.0
    span = v_max - v_min
    if not math.isfinite(span) or span <= 0:
        return [[("muted", "(数值超出可绘制范围)", False)]]
    # Nice upper tick (e.g. 88% -> 100%, 42 -> 50)
    if unit == "%" and 65.0 <= v_max <= 100.0 and v_min == 0.0:
        nice_max = 100.0
    else:
        mag = 10.0 ** math.floor(math.log10(max(1e-6, span)))
        step_raw = span / 4.0
        nice_step = mag * (1.0 if step_raw / mag <= 1.0 else (2.0 if step_raw / mag <= 2.0 else (2.5 if step_raw / mag <= 2.5 else (5.0 if step_raw / mag <= 5.0 else 10.0))))
        nice_max = math.ceil(v_max / nice_step) * nice_step if nice_step > 0 and math.isfinite(nice_step) else v_max
        if not math.isfinite(nice_max) or nice_max <= v_min:
            nice_max = v_max

    y_labels_sample = [_format_num(v_min + (nice_max - v_min) * f, unit) for f in (0.0, 0.5, 1.0)]
    y_col_w = max(5, max(str_display_width(s) for s in y_labels_sample) + 1)

    plot_h = 9  # 9 terminal rows = 36 vertical Braille subpixels
    max_plot_w = max(24, min(avail_w - y_col_w - 4, 76))
    if n_pts >= 2:
        col_stride = max(3, min(9, (max_plot_w - 2) // (n_pts - 1)))
        plot_w = min(max_plot_w, col_stride * (n_pts - 1) + 1)
    else:
        plot_w = min(32, max_plot_w)

    sub_w = plot_w * 2
    sub_h = plot_h * 4
    # Braille dot bit table indexed by `[dy % 4][dx % 2]`
    _BRAILLE_BITS = (
        (0x01, 0x08),
        (0x02, 0x10),
        (0x04, 0x20),
        (0x40, 0x80),
    )
    cell_masks = [[0 for _ in range(plot_w)] for _ in range(plot_h)]
    cell_colors: list[list[tuple[int, int, int] | None]] = [[None for _ in range(plot_w)] for _ in range(plot_h)]

    def _set_subpx(sx: int, sy: int, rgb: tuple[int, int, int]) -> None:
        if 0 <= sx < sub_w and 0 <= sy < sub_h:
            cx, dx = sx // 2, sx % 2
            cy, dy = sy // 4, sy % 4
            cell_masks[cy][cx] |= _BRAILLE_BITS[dy][dx]
            cell_colors[cy][cx] = rgb

    def _draw_subline(x0: int, y0: int, x1: int, y1: int, rgb: tuple[int, int, int]) -> None:
        dx = abs(x1 - x0)
        dy = -abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx + dy
        cx, cy = x0, y0
        while True:
            _set_subpx(cx, cy, rgb)
            if cx == x1 and cy == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                cx += sx
            if e2 <= dx:
                err += dx
                cy += sy

    x_cell_positions: list[int] = []
    for i in range(n_pts):
        if n_pts == 1:
            x_cell_positions.append(plot_w // 2)
        else:
            x_cell_positions.append(int(round(i * (plot_w - 1) / (n_pts - 1))))

    for s in series:
        rgb = s["rgb"]
        vals = s["values"]
        pts_sub: list[tuple[int, int]] = []
        for i, val in enumerate(vals[:n_pts]):
            sx = x_cell_positions[i] * 2
            norm = max(0.0, min(1.0, (val - v_min) / max(1e-9, nice_max - v_min)))
            sy = int(round((1.0 - norm) * (sub_h - 2)))
            pts_sub.append((sx, sy))
        for k in range(len(pts_sub) - 1):
            _draw_subline(pts_sub[k][0], pts_sub[k][1], pts_sub[k + 1][0], pts_sub[k + 1][1], rgb)
        # Emphasize actual data vertices with a 2x2 subpixel dot
        for sx, sy in pts_sub:
            for ox in (0, 1):
                for oy in (0, 1):
                    _set_subpx(sx + ox, sy + oy, rgb)

    rows: list[list[StyledSeg]] = []
    # Plot rows with Y-axis ticks on top, middle, and bottom
    tick_rows = {
        0: _format_num(nice_max, unit),
        plot_h // 2: _format_num(v_min + (nice_max - v_min) * 0.5, unit),
        plot_h - 1: _format_num(v_min, unit),
    }
    for r in range(plot_h):
        y_txt = pad_left_to_width(tick_rows.get(r, ""), y_col_w)
        axis_ch = "┤" if r in tick_rows else "│"
        line_segs: list[StyledSeg] = [("muted", y_txt + " ", False), ("border", axis_ch, False)]
        for c in range(plot_w):
            mask = cell_masks[r][c]
            if mask:
                ch = chr(0x2800 + mask)
                line_segs.append((cell_colors[r][c] or _SERIES_PALETTE_RGB[0], ch, False))
            else:
                line_segs.append(("muted", "·" if (r in tick_rows and r != plot_h - 1 and c % 4 == 0) else " ", False))
        rows.append(line_segs)

    # X-axis baseline with tick marks at category columns
    x_set = set(x_cell_positions)
    x_axis_chars = ["┴" if c in x_set else "─" for c in range(plot_w)]
    rows.append([("text", " " * (y_col_w + 1), False), ("border", "└" + "".join(x_axis_chars), False)])

    # X-axis category labels placed without overlap
    lbl_buf = [" " for _ in range(plot_w + 4)]
    occupied_until = -1
    for i, cat in enumerate(cats):
        cx = x_cell_positions[i]
        w_cat = str_display_width(cat)
        start_c = max(0, cx - w_cat // 2)
        if start_c <= occupied_until:
            continue
        if start_c + w_cat > len(lbl_buf):
            continue
        # Write label into character column slots (accounting for CJK double width)
        pos_c = start_c
        for ch in cat:
            cw = char_display_width(ch)
            if cw == 2:
                lbl_buf[pos_c] = ch
                lbl_buf[pos_c + 1] = ""
                pos_c += 2
            elif cw == 1:
                lbl_buf[pos_c] = ch
                pos_c += 1
        occupied_until = pos_c
    x_lbl_str = "".join(ch for ch in lbl_buf if ch != "").rstrip()
    rows.append([("text", " " * (y_col_w + 2), False), ("muted", x_lbl_str, False)])
    rows.append([])

    # Compact legend + exact numeric readout table so every value is 100% legible
    name_w = min(26, max((str_display_width(s["name"]) for s in series), default=8))
    if n_pts <= 10:
        col_w = max(
            4,
            max(
                max((str_display_width(c) for c in cats), default=3),
                max((str_display_width(_format_num(v, unit)) for s in series for v in s["values"]), default=3),
            )
            + 1,
        )
        if name_w + 3 + col_w * n_pts <= avail_w - 2:
            hdr_cells = "".join(pad_left_to_width(c, col_w) for c in cats)
            rows.append([("muted", "  " + pad_right_to_width(parsed["x_axis"] or "指标 \\ 节点", name_w) + " ", False), ("muted", hdr_cells, False)])
            for s in series:
                rgb = s["rgb"]
                v_cells = "".join(pad_left_to_width(_format_num(v, unit), col_w) for v in s["values"][:n_pts])
                rows.append(
                    [
                        (rgb, "● ", True),
                        ("text", pad_right_to_width(s["name"], name_w) + " ", True),
                        (rgb, v_cells, False),
                    ]
                )
            return rows

    # Fallback compact trend summary for wide point counts or narrow terminals
    for s in series:
        rgb = s["rgb"]
        vals = s["values"][:n_pts]
        v_first = _format_num(vals[0], unit)
        v_last = _format_num(vals[-1], unit)
        v_peak = _format_num(max(vals), unit)
        summary_str = f"{cats[0]} {v_first} → {cats[-1]} {v_last} (峰值 {v_peak})"
        rows.append([(rgb, "● ", True), ("text", pad_right_to_width(s["name"], name_w) + "  ", True), (rgb, summary_str, False)])
    return rows


def _build_bar_chart_rows(parsed: dict[str, Any], avail_w: int) -> list[list[StyledSeg]]:
    """Render single-series or multi-series grouped horizontal 1/8-subpixel bar chart."""
    cats: list[str] = parsed["categories"]
    series: list[dict[str, Any]] = parsed["series"]
    unit: str = parsed["unit"]
    n_cats = len(cats)
    n_ser = len(series)
    all_finite = [v for s in series for v in s["values"] if math.isfinite(v)]
    if not all_finite or n_cats == 0:
        return [[("muted", "(无有效图表数据)", False)]]
    abs_vals = [abs(v) for v in all_finite]
    max_val = max(abs_vals) if abs_vals else 1.0
    if not math.isfinite(max_val) or max_val <= 0:
        max_val = 1.0
    if unit == "%" and 70.0 <= max_val <= 100.0 and min(all_finite) >= 0:
        scale_max = 100.0
    else:
        scale_max = max(1e-6, max_val * 1.05 if math.isfinite(max_val * 1.05) else max_val)

    _EIGHTHS = ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")
    rows: list[list[StyledSeg]] = []

    def _bar_str(val: float, max_bar_cols: int) -> str:
        if not math.isfinite(val) or abs(val) < 1e-12:
            return "·"
        ratio = max(0.0, min(1.0, abs(val) / scale_max))
        eighths = int(round(ratio * max_bar_cols * 8))
        full = eighths // 8
        rem = eighths % 8
        s = ("█" * full) + (_EIGHTHS[rem] if rem and full < max_bar_cols else "")
        return s or "▏"

    if n_ser <= 1:
        vals = series[0]["values"] if series else []
        rgb = series[0]["rgb"] if series else _SERIES_PALETTE_RGB[0]
        lbl_w = min(28, max((str_display_width(c) for c in cats), default=8))
        val_strs = [_format_num(v, unit) for v in vals[:n_cats]]
        val_w = max((str_display_width(vs) for vs in val_strs), default=4)
        bar_cols = max(12, min(46, avail_w - lbl_w - val_w - 5))
        peak_v = max(vals[:n_cats]) if vals else None
        for idx, cat in enumerate(cats):
            v = vals[idx] if idx < len(vals) else 0.0
            b_txt = _bar_str(v, bar_cols)
            pad_b = " " * max(0, bar_cols - str_display_width(b_txt))
            is_best = peak_v is not None and len(vals) > 1 and abs(v - peak_v) < 1e-9
            rows.append(
                [
                    ("text", pad_right_to_width(cat, lbl_w) + "  ", is_best),
                    (rgb, b_txt + pad_b, is_best),
                    ("accent" if is_best else "text", " " + pad_left_to_width(_format_num(v, unit), val_w), is_best),
                ]
            )
        return rows

    # Multi-series grouped comparison bars: legend at top, then one compact block per category
    legend_row: list[StyledSeg] = []
    for s_idx, s in enumerate(series):
        item_w = 2 + str_display_width(s["name"]) + 3
        if legend_row and _seg_list_width(legend_row) + item_w > avail_w - 2:
            rows.append(legend_row)
            legend_row = []
        legend_row.extend([(s["rgb"], "■ ", True), ("text", s["name"] + "   ", False)])
    if legend_row:
        rows.append(legend_row)
    rows.append([])

    ser_w = min(22, max((str_display_width(s["name"]) for s in series), default=8))
    val_w = max((str_display_width(_format_num(v, unit)) for s in series for v in s["values"]), default=5)
    bar_cols = max(10, min(42, avail_w - ser_w - val_w - 6))

    for c_idx, cat in enumerate(cats):
        cat_vals = [s["values"][c_idx] if c_idx < len(s["values"]) else 0.0 for s in series]
        best_v = max(cat_vals) if cat_vals else None
        rows.append([("accent", f"▸ {cat}", True)])
        for s_idx, s in enumerate(series):
            v = cat_vals[s_idx]
            b_txt = _bar_str(v, bar_cols)
            pad_b = " " * max(0, bar_cols - str_display_width(b_txt))
            is_best = best_v is not None and abs(v - best_v) < 1e-9
            rows.append(
                [
                    ("muted" if not is_best else "text", "  " + pad_right_to_width(s["name"], ser_w) + " ", is_best),
                    (s["rgb"], b_txt + pad_b, is_best),
                    (s["rgb"] if is_best else "text", " " + pad_left_to_width(_format_num(v, unit), val_w), is_best),
                ]
            )
        if c_idx < n_cats - 1:
            rows.append([])
    return rows


def _build_pie_chart_rows(parsed: dict[str, Any], avail_w: int) -> list[list[StyledSeg]]:
    """Render pie / donut proportion chart as a 24-bit stacked bar + percentage legend."""
    cats: list[str] = parsed["categories"]
    series: list[dict[str, Any]] = parsed["series"]
    unit: str = parsed["unit"]
    vals = [v for v in (series[0]["values"] if series else []) if math.isfinite(v)]
    total = sum(max(0.0, v) for v in vals)
    if not vals or not math.isfinite(total) or total <= 0:
        return [[("muted", "(无有效占比数据)", False)]]

    bar_w = max(24, min(64, avail_w - 4))
    alloc = [max(1, int(round((max(0.0, v) / total) * bar_w))) if v > 0 else 0 for v in vals[: len(cats)]]
    while sum(alloc) > bar_w:
        mx_i = max(range(len(alloc)), key=lambda i: alloc[i])
        alloc[mx_i] -= 1
    while 0 < sum(alloc) < bar_w:
        mx_i = max(range(len(alloc)), key=lambda i: vals[i])
        alloc[mx_i] += 1

    stacked_row: list[StyledSeg] = []
    for i, cnt in enumerate(alloc):
        if cnt > 0:
            rgb = _SERIES_PALETTE_RGB[i % len(_SERIES_PALETTE_RGB)]
            stacked_row.append((rgb, "█" * cnt, False))

    rows: list[list[StyledSeg]] = [stacked_row, []]
    lbl_w = min(28, max((str_display_width(c) for c in cats), default=8))
    for i, cat in enumerate(cats[: len(vals)]):
        v = max(0.0, vals[i])
        pct = (v / total) * 100.0
        rgb = _SERIES_PALETTE_RGB[i % len(_SERIES_PALETTE_RGB)]
        val_txt = _format_num(v, unit)
        pct_txt = f"({pct:.1f}%)" if unit != "%" else ""
        rows.append(
            [
                (rgb, "■ ", True),
                ("text", pad_right_to_width(cat, lbl_w) + "  ", False),
                (rgb, f"{val_txt} {pct_txt}".strip(), True),
            ]
        )
    return rows


def _strip_html_tags(src: str) -> str:
    no_tags = re.sub(r"<[^>]+>", " ", src)
    return re.sub(r"\s+", " ", html.unescape(no_tags)).strip()


_XML_BUILTIN_ENTITIES = frozenset({"amp", "lt", "gt", "quot", "apos"})


def _find_tag_open_end(xml_src: str) -> int:
    """Find the closing `>` of the opening tag while ignoring `>` inside quoted attribute values."""
    quote: str | None = None
    for idx, ch in enumerate(xml_src):
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == ">":
            return idx
    return -1


def _prepare_html_svg_for_xml_parser(svg_frag: str, style_blocks: list[str]) -> str:
    """Convert an HTML5-embedded `<svg>` + host `<style>` blocks into strict well-formed XML for `ET.fromstring`:
    1. Decode HTML5 named entities (e.g. `&nbsp;`, `&rarr;`, `&mdash;`) into UTF-8 characters while preserving XML's 5 core entities.
    2. Escape stray bare `&` characters outside CDATA sections.
    3. Wrap injected `<style>` CSS inside `<![CDATA[ ... ]]>` so CSS `&` (e.g. font URLs) and `>` child combinators never break XML parsing.
    """
    def _unescape_html_entity(m: re.Match[str]) -> str:
        ename = m.group(1)
        if ename in _XML_BUILTIN_ENTITIES:
            return m.group(0)
        decoded = html.unescape(m.group(0))
        if decoded == m.group(0):
            return f"&amp;{ename};"
        return (
            decoded.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    cleaned_svg = re.sub(r"&([A-Za-z][A-Za-z0-9]*);", _unescape_html_entity, svg_frag)
    # Escape any remaining bare `&` not forming a valid XML entity reference
    cleaned_svg = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", cleaned_svg)

    if not style_blocks:
        return cleaned_svg
    combined_css = "\n".join(style_blocks)
    safe_cdata_css = combined_css.replace("]]>", "]]]]><![CDATA[>")
    open_end = _find_tag_open_end(cleaned_svg)
    if open_end == -1:
        return cleaned_svg
    return (
        cleaned_svg[: open_end + 1]
        + f"\n<style><![CDATA[\n{safe_cdata_css}\n]]></style>\n"
        + cleaned_svg[open_end + 1 :]
    )


def _extract_generate_widget_info(raw_xml: str) -> dict[str, Any] | None:
    """Extract HTML mini-app, embedded `<svg>` (with merged host `<style>`), view controls, or spec summary from `<GenerateWidget>`."""
    m = re.search(
        r"<GenerateWidget\b(?P<attrs>(?:[^>\"']|\"[^\"]*\"|'[^']*')*)(?:>(?P<body>[\s\S]*?)</GenerateWidget\s*>|/>)",
        raw_xml or "",
        re.IGNORECASE,
    )
    if not m:
        return None
    attrs = _parse_xml_attrs(m.group("attrs") or "")
    body = (m.group("body") or "").strip()
    pid = (attrs.get("component_placeholder_id") or attrs.get("id") or "").strip()
    w_type = (attrs.get("type") or "inline_visualization").strip()

    # Extract fenced ```html ... ``` or direct `<!DOCTYPE html>` / `<html ...>`
    fm_html = _FENCED_HTML_RE.search(body)
    html_doc = ""
    if fm_html:
        html_doc = fm_html.group(1).strip()
    elif "<html" in body.lower() or "<!doctype" in body.lower():
        start_idx = body.lower().find("<!doctype")
        if start_idx == -1:
            start_idx = body.lower().find("<html")
        end_idx = body.lower().rfind("</html>")
        html_doc = body[start_idx : (end_idx + 7 if end_idx != -1 else len(body))].strip()

    html_path_str = ""
    if html_doc:
        digest = hashlib.sha256(html_doc.encode("utf-8")).hexdigest()[:12]
        safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", pid).strip("_.")[:64] if pid else f"widget-{digest}"
        if safe_stem.lower().endswith(".html"):
            safe_stem = safe_stem[:-5]
        out_fp = _widget_cache_dir() / f"{safe_stem}-{digest}.html"
        try:
            if not out_fp.is_file():
                fd = os.open(str(out_fp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
                try:
                    os.write(fd, html_doc.encode("utf-8"))
                finally:
                    os.close(fd)
                os.chmod(out_fp, 0o600)
            html_path_str = str(out_fp)
        except OSError:
            html_path_str = ""

    # Inspect HTML document for `<style>`, `<svg>`, title, and interactive view chips
    merged_svg = ""
    title = (attrs.get("header_title") or "").strip()
    view_chips: list[str] = []
    caption_text = ""

    if html_doc:
        style_blocks = re.findall(r"<style\b[^>]*>([\s\S]*?)</style>", html_doc, re.IGNORECASE)
        no_script = re.sub(r"<script\b[\s\S]*?</script>", "", html_doc, flags=re.IGNORECASE)
        no_style = re.sub(r"<style\b[\s\S]*?</style>", "", no_script, flags=re.IGNORECASE)

        if not title:
            for tag_pat in (
                r"<title\b[^>]*>([\s\S]*?)</title>",
                r"<h[12]\b[^>]*>([\s\S]*?)</h[12]>",
            ):
                tm = re.search(tag_pat, no_style, re.IGNORECASE)
                if tm:
                    cand_t = _strip_html_tags(tm.group(1))
                    if cand_t and cand_t.lower() not in ("document", "widget", "visualization"):
                        title = cand_t
                        break

        # Extract interactive toolbar button labels (up to 6 concise chips)
        for bm in re.finditer(r"<button\b[^>]*>([\s\S]*?)</button>", no_style, re.IGNORECASE):
            b_lbl = _strip_html_tags(bm.group(1))
            if 1 <= len(b_lbl) <= 24 and b_lbl not in view_chips:
                view_chips.append(b_lbl)
                if len(view_chips) >= 6:
                    break

        cap_m = re.search(r'class=["\'][^"\']*(?:stage-caption|subtitle|hint-text)[^"\']*["\'][^>]*>([\s\S]*?)</', no_style, re.IGNORECASE)
        if cap_m:
            caption_text = _strip_html_tags(cap_m.group(1))[:120]

        # Pick the largest substantive `<svg>` (ignoring tiny 16x16 / 24x24 toolbar button icons)
        svg_candidates = re.findall(r"<svg\b[\s\S]*?</svg\s*>", no_script, re.IGNORECASE)
        best_svg = ""
        for sc in svg_candidates:
            if len(sc) <= len(best_svg) or len(sc) < 120:
                continue
            head_tag = sc[: max(80, sc.find(">") + 1)]
            vb_m = re.search(r'viewBox=["\']\s*[-\d.]+\s+[-\d.]+\s+([\d.]+)\s+([\d.]+)', head_tag, re.IGNORECASE)
            if vb_m:
                try:
                    if float(vb_m.group(1)) <= 48.0 and float(vb_m.group(2)) <= 48.0:
                        continue
                except ValueError:
                    pass
            best_svg = sc
        if best_svg:
            if not title:
                al_m = re.search(r'aria-label=["\']([^"\']+)["\']', best_svg[:500], re.IGNORECASE)
                if al_m:
                    title = html.unescape(al_m.group(1)).strip()
            merged_svg = _prepare_html_svg_for_xml_parser(best_svg, style_blocks)

    # Parse structured Markdown spec fallback (when unhydrated or pure text/HTML widget)
    spec_bullets: list[str] = []
    spec_src = body
    comment_m = re.search(r"<!--\s*agx-widget-spec:\s*([\s\S]*?)-->", body)
    if comment_m:
        spec_src = comment_m.group(1)
    if spec_src and "<!doctype" not in spec_src.lower() and "<html" not in spec_src.lower():
        vt_m = re.search(r"\*\*Visual type:\*\*\s*([^\n]+)", spec_src)
        if vt_m and not title:
            title = vt_m.group(1).strip()
        idea_m = re.search(r"\*\*Idea:\*\*\s*([^\n]+)", spec_src)
        if idea_m and not caption_text:
            caption_text = idea_m.group(1).strip()
        for nm in re.finditer(r"^\s*(?:\d+\.|-)\s+`?([^`\n（(]{2,40})`?(?:[（(]([^)\n]{2,90}))?", spec_src, re.MULTILINE):
            head_n = nm.group(1).strip().rstrip("：:")
            desc_n = (nm.group(2) or "").strip().rstrip("）)")
            if head_n and not head_n.lower().startswith(("data structure", "initial values", "mapping")):
                item_s = f"{head_n} — {desc_n}" if desc_n else head_n
                if item_s not in spec_bullets:
                    spec_bullets.append(item_s)
                if len(spec_bullets) >= 8:
                    break

    if not title:
        if pid:
            clean_pid = re.sub(r"^(?:iv|im)[-_][0-9a-f]+(?:[-_][0-9a-f]+)?[-_]?", "", pid, flags=re.I)
            clean_pid = re.sub(r"\.html?$", "", clean_pid, flags=re.I).replace("_", " ").strip()
            title = clean_pid.title() if clean_pid else pid
        else:
            title = "交互式可视化组件"

    return {
        "placeholder_id": pid,
        "widget_type": w_type,
        "title": title,
        "view_chips": view_chips,
        "caption": caption_text,
        "merged_svg": merged_svg,
        "html_path": html_path_str,
        "spec_bullets": spec_bullets,
    }


def _decode_agx_widget_payload(raw_payload_or_xml: str) -> str:
    raw = (raw_payload_or_xml or "").strip()
    if raw and not raw.startswith(("<", "{")):
        try:
            decoded = base64.b64decode(raw.encode("ascii"), validate=False).decode("utf-8", errors="replace")
            if "<templatewidget" in decoded.lower() or "<generatewidget" in decoded.lower():
                return decoded
        except Exception:  # noqa: BLE001
            pass
    elif raw.startswith("{"):
        try:
            doc = json.loads(raw)
            if isinstance(doc, dict) and isinstance(doc.get("xml"), str):
                return doc["xml"]
        except Exception:  # noqa: BLE001
            pass
    return raw


def build_widget_card_rows(raw_payload_or_xml: str, *, max_cols: int = 92) -> list[list[StyledSeg]]:
    """Parse an `agx-widget` block (`<TemplateWidget>` or non-SVG `<GenerateWidget>`) into styled card rows."""
    raw = _decode_agx_widget_payload(raw_payload_or_xml)
    if raw.lstrip().lower().startswith("<generatewidget"):
        gw = _extract_generate_widget_info(raw)
        if gw is not None:
            avail_w = max(28, min(int(max_cols) - 6, 102))
            body_rows: list[list[StyledSeg]] = []
            if gw["caption"]:
                body_rows.append([("text", clip_to_width(gw["caption"], avail_w), False)])
            if gw["view_chips"]:
                chips_txt = "  ".join(f"[{c}]" for c in gw["view_chips"])
                body_rows.append([("accent", clip_to_width(f"视角: {chips_txt}", avail_w), False)])
            if gw["spec_bullets"]:
                if body_rows:
                    body_rows.append([])
                for b_item in gw["spec_bullets"]:
                    body_rows.append([(_SERIES_PALETTE_RGB[0], "▸ ", True), ("text", clip_to_width(b_item, avail_w - 2), False)])
            if gw["html_path"]:
                if body_rows:
                    body_rows.append([])
                body_rows.append([("muted", clip_to_width(f"HTML: {_shorten_home(gw['html_path'])}", avail_w), False)])
            if not body_rows:
                body_rows.append([("muted", f"组件 ID: {gw['placeholder_id'] or gw['widget_type']}", False)])
            return _frame_card_rows(gw["title"], "交互组件", body_rows, max_cols)

    parsed = parse_template_widget(raw)
    if parsed is None:
        return _frame_card_rows("数据组件", "", [[("muted", clip_to_width(raw, max(24, max_cols - 8)), False)]], max_cols)

    t_name = parsed["template_name"]
    avail_w = max(28, min(int(max_cols) - 6, 102))
    if "line" in t_name or "area" in t_name:
        badge = "趋势折线图"
        body = _build_braille_line_chart_rows(parsed, avail_w)
    elif "pie" in t_name or "donut" in t_name:
        badge = "占比分布图"
        body = _build_pie_chart_rows(parsed, avail_w)
    elif parsed["series"]:
        badge = "对比柱状图"
        body = _build_bar_chart_rows(parsed, avail_w)
    else:
        badge = t_name
        spec = parsed["raw_spec"]
        kv_rows: list[list[StyledSeg]] = []
        for k, v in list(spec.items())[:12]:
            if k in ("title", "subtitle", "labels"):
                continue
            v_str = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
            kv_rows.append([("muted", f"{k}: ", False), ("text", clip_to_width(v_str, max(8, avail_w - str_display_width(str(k)) - 4)), False)])
        body = kv_rows or [[("muted", "(空组件)", False)]]

    card_title = parsed["header_title"] or parsed["title"]
    if parsed["title"] and parsed["header_title"] and parsed["title"] != parsed["header_title"]:
        body = [[("text", clip_to_width(parsed["title"], avail_w), True)], [], *body]
    return _frame_card_rows(card_title, badge, body, max_cols)


def render_widget_ptk_lines(raw_payload_or_xml: str, *, width: int = 96, indent: str = "  ") -> list[list[tuple[str, str]]]:
    """Render a `<TemplateWidget>` or `<GenerateWidget>` block into `prompt_toolkit` lines."""
    raw = _decode_agx_widget_payload(raw_payload_or_xml)
    max_c = max(14, min(int(width) - str_display_width(indent), 112))
    if raw.lstrip().lower().startswith("<generatewidget"):
        gw = _extract_generate_widget_info(raw)
        if gw is not None and gw["merged_svg"]:
            try:
                import svg_render as _sr

                if _sr.get_svg_render_mode() != "off":
                    ptk_frags = _sr.render_svg_ptk_fragments(gw["merged_svg"], max_cols=max_c, indent=indent)
                    if ptk_frags:
                        svg_lines: list[list[tuple[str, str]]] = []
                        # Replace generic SVG header with rich GenerateWidget title + interactive view chips
                        hdr_line: list[tuple[str, str]] = [
                            ("class:text", indent),
                            ("class:accent bold", clip_to_width(f"✦ 交互可视化 · {gw['title']}", max_c)),
                        ]
                        svg_lines.append(hdr_line)
                        if gw["view_chips"]:
                            chips_str = clip_to_width("视图: " + " · ".join(gw["view_chips"]), max_c)
                            svg_lines.append([("class:text", indent), ("class:model", chips_str)])
                        cur_row: list[tuple[str, str]] = []
                        skip_first_hdr = True
                        for st_s, tx_s in ptk_frags:
                            parts_nl = tx_s.split("\n")
                            for pidx, seg_s in enumerate(parts_nl):
                                if seg_s:
                                    cur_row.append((st_s, seg_s))
                                if pidx < len(parts_nl) - 1:
                                    if skip_first_hdr:
                                        skip_first_hdr = False
                                    else:
                                        svg_lines.append(cur_row or [("class:text", "")])
                                    cur_row = []
                        if cur_row and not skip_first_hdr:
                            svg_lines.append(cur_row)
                        if gw["html_path"]:
                            html_note = clip_to_width(f"HTML (交互式微应用): {_shorten_home(gw['html_path'])}", max_c)
                            svg_lines.append([("class:text", indent), ("class:meta", html_note)])
                        return svg_lines
            except Exception:  # noqa: BLE001
                pass

    card_rows = build_widget_card_rows(raw, max_cols=max_c)
    out: list[list[tuple[str, str]]] = []
    role_map = {
        "border": "class:border",
        "accent": "class:model",
        "muted": "class:meta",
        "text": "class:text",
    }
    for row in card_rows:
        line: list[tuple[str, str]] = [("class:text", indent)]
        for role, txt, bold in row:
            if not txt:
                continue
            if isinstance(role, tuple) and len(role) == 3:
                st = f"fg:#{role[0]:02x}{role[1]:02x}{role[2]:02x}" + (" bold" if bold else "")
            else:
                st = role_map.get(str(role), "class:text")
                if bold and "bold" not in st:
                    st = (st + " bold").strip()
            line.append((st, txt))
        out.append(line)
    return out


def render_widget_ansi(raw_payload_or_xml: str, *, max_cols: int = 92, color_enabled: bool = True, indent: str = "  ") -> str:
    """Render a `<TemplateWidget>` or `<GenerateWidget>` block into a 24-bit TrueColor (or monochrome) ANSI string."""
    raw = _decode_agx_widget_payload(raw_payload_or_xml)
    if raw.lstrip().lower().startswith("<generatewidget"):
        gw = _extract_generate_widget_info(raw)
        if gw is not None and gw["merged_svg"]:
            try:
                import svg_render as _sr

                svg_mode = _sr.get_svg_render_mode()
                if svg_mode != "off":
                    blks = _sr.extract_svg_blocks(gw["merged_svg"])
                    if blks:
                        blk = blks[0]
                        blk.title = gw["title"]
                        rendered_svg = _sr.render_svg_block_ansi(
                            blk,
                            max_cols=max(16, max_cols - str_display_width(indent)),
                            color_enabled=color_enabled,
                            mode=svg_mode,
                        )
                        out_ansi = [indent + ln if not ln.startswith(indent) else ln for ln in rendered_svg.splitlines()]
                        if gw["view_chips"]:
                            chips_txt = f"{indent}视图: " + " · ".join(gw["view_chips"])
                            out_ansi.insert(1, f"\x1b[38;5;81m{chips_txt}\x1b[0m" if color_enabled else chips_txt)
                        if gw["html_path"]:
                            h_line = f"{indent}  HTML: {gw['html_path']}"
                            out_ansi.append(f"\x1b[38;5;243m{h_line}\x1b[0m" if color_enabled else h_line)
                        return "\n".join(out_ansi)
            except Exception:  # noqa: BLE001
                pass

    card_rows = build_widget_card_rows(raw, max_cols=max(14, max_cols - str_display_width(indent)))
    lines: list[str] = []
    for row in card_rows:
        if not color_enabled:
            lines.append(indent + "".join(seg[1] for seg in row))
            continue
        parts: list[str] = [indent]
        for role, txt, bold in row:
            if not txt:
                continue
            b_code = ";1" if bold else ""
            if isinstance(role, tuple) and len(role) == 3:
                parts.append(f"\x1b[0;38;2;{role[0]};{role[1]};{role[2]}{b_code}m{txt}\x1b[0m")
            elif role == "border":
                parts.append(f"\x1b[38;5;240m{txt}\x1b[0m")
            elif role == "accent":
                parts.append(f"\x1b[38;5;81;1m{txt}\x1b[0m")
            elif role == "muted":
                parts.append(f"\x1b[38;5;245m{txt}\x1b[0m")
            else:
                parts.append(f"\x1b[1m{txt}\x1b[0m" if bold else txt)
        lines.append("".join(parts))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 2. LaTeX Math (`$...$`, `$$...$$`, `\(...\)`, `\[...\]`) -> Unicode Engine
# ---------------------------------------------------------------------------

_LATEX_SYMBOLS: dict[str, str] = {
    # Lowercase Greek
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε",
    "zeta": "ζ", "eta": "η", "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ",
    "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ", "pi": "π", "varpi": "ϖ",
    "rho": "ρ", "varrho": "ϱ", "sigma": "σ", "varsigma": "ς", "tau": "τ", "upsilon": "υ",
    "phi": "φ", "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω",
    # Uppercase Greek
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ", "Xi": "Ξ", "Pi": "Π",
    "Sigma": "Σ", "Upsilon": "Υ", "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
    # Relations & Operators
    "approx": "≈", "sim": "∼", "simeq": "≃", "cong": "≅", "equiv": "≡", "propto": "∝",
    "neq": "≠", "ne": "≠", "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥",
    "ll": "≪", "gg": "≫", "prec": "≺", "succ": "≻", "preceq": "⪯", "succeq": "⪰",
    "times": "×", "cdot": "·", "div": "÷", "pm": "±", "mp": "∓", "ast": "∗", "star": "⋆",
    "oplus": "⊕", "otimes": "⊗", "odot": "⊙", "circ": "∘", "bullet": "•",
    # Calculus, Logic & Set Theory
    "infty": "∞", "partial": "∂", "nabla": "∇", "forall": "∀", "exists": "∃", "nexists": "∄",
    "neg": "¬", "lnot": "¬", "land": "∧", "lor": "∨", "top": "⊤", "bot": "⊥",
    "vdash": "⊢", "models": "⊨", "therefore": "∴", "because": "∵",
    "in": "∈", "notin": "∉", "ni": "∋", "subset": "⊂", "supset": "⊃",
    "subseteq": "⊆", "supseteq": "⊇", "cup": "∪", "cap": "∩", "setminus": "∖",
    "emptyset": "∅", "varnothing": "∅", "aleph": "ℵ", "ell": "ℓ", "hbar": "ℏ",
    "Re": "ℜ", "Im": "ℑ", "wp": "℘", "degree": "°",
    # Big Operators
    "sum": "∑", "prod": "∏", "coprod": "∐", "int": "∫", "iint": "∬", "iiint": "∭", "oint": "∮",
    "bigcup": "⋃", "bigcap": "⋂", "bigoplus": "⨁", "bigotimes": "⨂",
    # Arrows
    "to": "→", "rightarrow": "→", "leftarrow": "←", "gets": "←", "leftrightarrow": "↔",
    "Rightarrow": "⇒", "implies": "⟹", "Leftarrow": "⇐", "impliedby": "⟸",
    "Leftrightarrow": "⇔", "iff": "⟺", "mapsto": "↦", "longmapsto": "⟼",
    "longrightarrow": "⟶", "longleftarrow": "⟵", "uparrow": "↑", "downarrow": "↓",
    "nearrow": "↗", "searrow": "↘",
    # Delimiters & Dots
    "langle": "⟨", "rangle": "⟩", "lceil": "⌈", "rceil": "⌉", "lfloor": "⌊", "rfloor": "⌋",
    "ldots": "…", "dots": "…", "cdots": "⋯", "vdots": "⋮", "ddots": "⋱",
    "mid": "∣", "parallel": "∥", "perp": "⊥", "angle": "∠",
    # Standard functions
    "sin": "sin", "cos": "cos", "tan": "tan", "cot": "cot", "sec": "sec", "csc": "csc",
    "arcsin": "arcsin", "arccos": "arccos", "arctan": "arctan",
    "sinh": "sinh", "cosh": "cosh", "tanh": "tanh",
    "ln": "ln", "log": "log", "exp": "exp", "lim": "lim", "sup": "sup", "inf": "inf",
    "max": "max", "min": "min", "argmax": "argmax", "argmin": "argmin",
    "det": "det", "dim": "dim", "ker": "ker", "rank": "rank", "tr": "tr", "Pr": "Pr",
    "mod": "mod", "bmod": "mod",
    # Spacing
    "quad": "  ", "qquad": "    ", "enspace": " ", "thinspace": " ",
}

_MATHBB_MAP: dict[str, str] = {
    "C": "ℂ", "E": "𝔼", "H": "ℍ", "N": "ℕ", "P": "ℙ", "Q": "ℚ", "R": "ℝ", "Z": "ℤ", "1": "𝟙",
}

_SUPERSCRIPT_MAP: dict[str, str] = {
    "0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴", "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹",
    "+": "⁺", "-": "⁻", "=": "⁼", "(": "⁽", ")": "⁾",
    "a": "ᵃ", "b": "ᵇ", "c": "ᶜ", "d": "ᵈ", "e": "ᵉ", "f": "ᶠ", "g": "ᵍ", "h": "ʰ", "i": "ⁱ",
    "j": "ʲ", "k": "ᵏ", "l": "ˡ", "m": "ᵐ", "n": "ⁿ", "o": "ᵒ", "p": "ᵖ", "r": "ʳ", "s": "ˢ",
    "t": "ᵗ", "u": "ᵘ", "v": "ᵛ", "w": "ʷ", "x": "ˣ", "y": "ʸ", "z": "ᶻ",
    "A": "ᴬ", "B": "ᴮ", "D": "ᴰ", "E": "ᴱ", "G": "ᴳ", "H": "ᴴ", "I": "ᴵ", "J": "Js",
    "K": "ᴷ", "L": "ᴸ", "M": "ᴹ", "N": "ᴺ", "O": "ᴼ", "P": "ᴾ", "R": "ᴿ", "T": "ᵀ", "U": "ᵁ", "V": "ⱽ", "W": "ᵂ",
}
_SUPERSCRIPT_MAP["J"] = "ᴶ"

_SUBSCRIPT_MAP: dict[str, str] = {
    "0": "₀", "1": "₁", "2": "₂", "3": "₃", "4": "₄", "5": "₅", "6": "₆", "7": "₇", "8": "₈", "9": "₉",
    "+": "₊", "-": "₋", "=": "₌", "(": "₍", ")": "₎",
    "a": "ₐ", "e": "ₑ", "h": "ₕ", "i": "ᵢ", "j": "ⱼ", "k": "ₖ", "l": "ₗ", "m": "ₘ",
    "n": "ₙ", "o": "ₒ", "p": "ₚ", "r": "ᵣ", "s": "ₛ", "t": "ₜ", "u": "ᵤ", "v": "ᵥ", "x": "ₓ",
    "β": "ᵦ", "γ": "ᵧ", "ρ": "ᵨ", "φ": "ᵩ", "χ": "ᵪ",
}

_ACCENT_COMBINING: dict[str, str] = {
    "hat": "\u0302", "widehat": "\u0302", "bar": "\u0304", "overline": "\u0304",
    "tilde": "\u0303", "widetilde": "\u0303", "vec": "\u20d7",
    "dot": "\u0307", "ddot": "\u0308",
}


def _consume_group_or_token(src: str, pos: int) -> tuple[str, int]:
    r"""Read a `{...}` balanced brace group (or a `\command` / single char) starting at `pos`."""
    n = len(src)
    while pos < n and src[pos] in (" ", "\t"):
        pos += 1
    if pos >= n:
        return "", pos
    if src[pos] == "{":
        depth = 1
        j = pos + 1
        while j < n and depth > 0:
            if src[j] == "\\" and j + 1 < n:
                j += 2
                continue
            if src[j] == "{":
                depth += 1
            elif src[j] == "}":
                depth -= 1
            j += 1
            end_idx = (j - 1) if depth == 0 else j
        return src[pos + 1 : max(pos + 1, end_idx)], j
    if src[pos] == "\\":
        j = pos + 1
        if j < n and src[j].isalpha():
            while j < n and src[j].isalpha():
                j += 1
            return src[pos:j], j
        return src[pos : min(n, pos + 2)], min(n, pos + 2)
    return src[pos], pos + 1


def _needs_frac_parens(rendered_part: str) -> bool:
    s = rendered_part.strip()
    if len(s) <= 1:
        return False
    # Simple identifier with optional superscript/subscript/parens like `T(N)`, `N^λ`, `t₀`, `2π` needs no outer parens
    if re.fullmatch(r"[A-Za-z0-9α-ωΑ-Ω₀-₉⁰-⁹₊₋⁺⁻ᵢⱼₖₙₘₜₓ]+(?:\^[A-Za-z0-9α-ωΑ-Ω]+|_\{?[A-Za-z0-9α-ωΑ-Ω]+\}?|\([A-Za-z0-9, ]+\))?", s):
        return False
    return any(op in s for op in (" + ", " - ", "+", "-", " ", "/"))


def render_latex_to_unicode(expr: str, *, display: bool = False) -> str:
    """Convert a LaTeX math expression into clean, readable Unicode mathematical notation."""
    s = (expr or "").strip()
    if not s:
        return ""

    # Normalize multi-line environments (`aligned`, `align*`, `cases`, `matrix`, `pmatrix`, `bmatrix`)
    def _env_repl(m: re.Match[str]) -> str:
        env_name = m.group(1).strip().lower().rstrip("*")
        inner = m.group(2).strip()
        raw_rows = [r.strip() for r in re.split(r"\\\\", inner) if r.strip()]
        cleaned_rows: list[str] = []
        for rr in raw_rows:
            cols = [render_latex_to_unicode(c.strip(), display=False) for c in rr.split("&")]
            if env_name == "cases":
                cleaned_rows.append("  { " + "   ".join(c for c in cols if c))
            elif "matrix" in env_name:
                cleaned_rows.append("[ " + "  ".join(cols) + " ]")
            else:
                cleaned_rows.append(" ".join(c for c in cols if c))
        sep = "\n" if display else "; "
        return sep.join(cleaned_rows)

    # Resolve innermost `\begin{...}...\end{...}` iteratively so nested environments (`aligned` > `pmatrix`) work cleanly
    _INNER_ENV_RE = re.compile(r"\\begin\{([A-Za-z*]+)\}((?:(?!\\begin\{)[\s\S])*?)\\end\{\1\}")
    for _ in range(16):
        s_next = _INNER_ENV_RE.sub(_env_repl, s)
        if s_next == s:
            break
        s = s_next

    # Protect escaped literal braces `\{`, `\}`, `\lbrace`, `\rbrace` from grouping-brace removal
    _LIT_LBRACE = "\ue000"
    _LIT_RBRACE = "\ue001"
    s = re.sub(r"\\left\s*\\\{", _LIT_LBRACE, s)
    s = re.sub(r"\\right\s*\\\}", _LIT_RBRACE, s)
    s = re.sub(r"\\left\s*([(\[|⟨⌈⌊.])", lambda m: "" if m.group(1) == "." else m.group(1), s)
    s = re.sub(r"\\right\s*([)\]|⟩⌉⌋.])", lambda m: "" if m.group(1) == "." else m.group(1), s)
    s = s.replace(r"\{", _LIT_LBRACE).replace(r"\}", _LIT_RBRACE)
    s = re.sub(r"\\lbrace\b\s*", _LIT_LBRACE, s)
    s = re.sub(r"\\rbrace\b\s*", _LIT_RBRACE, s)

    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\":
            if i + 1 >= n:
                i += 1
                continue
            nxt = s[i + 1]
            if not nxt.isalpha():
                esc_map = {
                    ",": " ", ";": " ", ":": " ", "!": "", " ": " ",
                    "%": "%", "$": "$", "_": "_", "#": "#", "&": "&",
                    "|": "‖", "\\": "\n" if display else " ",
                }
                out.append(esc_map.get(nxt, nxt))
                i += 2
                continue
            j = i + 1
            while j < n and s[j].isalpha():
                j += 1
            cmd = s[i + 1 : j]
            i = j

            if cmd in ("text", "textrm", "textbf", "textit", "textsf", "texttt", "mathrm", "mathbf", "mathsf", "mathtt", "mathit", "mathcal", "mathfrak", "operatorname"):
                arg, i = _consume_group_or_token(s, i)
                # Preserve CJK & plain text inside `\text{...}` while recursively resolving any nested `$...$` or commands
                out.append(render_latex_to_unicode(arg, display=False) if "\\" in arg else arg)
            elif cmd in ("mathbb", "Bbb"):
                arg, i = _consume_group_or_token(s, i)
                inner = arg.strip()
                out.append("".join(_MATHBB_MAP.get(c, c) for c in inner))
            elif cmd in ("frac", "dfrac", "tfrac", "cfrac"):
                num_raw, i = _consume_group_or_token(s, i)
                den_raw, i = _consume_group_or_token(s, i)
                num_u = render_latex_to_unicode(num_raw, display=False).strip()
                den_u = render_latex_to_unicode(den_raw, display=False).strip()
                if _needs_frac_parens(num_u):
                    num_u = f"({num_u})"
                if _needs_frac_parens(den_u):
                    den_u = f"({den_u})"
                out.append(f"{num_u} / {den_u}" if display else f"{num_u}/{den_u}")
            elif cmd == "binom":
                a_raw, i = _consume_group_or_token(s, i)
                b_raw, i = _consume_group_or_token(s, i)
                out.append(f"C({render_latex_to_unicode(a_raw)}, {render_latex_to_unicode(b_raw)})")
            elif cmd == "sqrt":
                root_deg = ""
                while i < n and s[i] in (" ", "\t"):
                    i += 1
                if i < n and s[i] == "[":
                    close_b = s.find("]", i + 1)
                    if close_b != -1:
                        deg_u = render_latex_to_unicode(s[i + 1 : close_b], display=False).strip()
                        if deg_u and all(c in _SUPERSCRIPT_MAP for c in deg_u):
                            root_deg = "".join(_SUPERSCRIPT_MAP[c] for c in deg_u)
                        elif deg_u:
                            root_deg = f"({deg_u})"
                        i = close_b + 1
                rad_raw, i = _consume_group_or_token(s, i)
                rad_u = render_latex_to_unicode(rad_raw, display=False).strip()
                if len(rad_u) <= 2 and not any(op in rad_u for op in ("+", "-", " ", "/")):
                    out.append(f"{root_deg}√{rad_u}")
                else:
                    out.append(f"{root_deg}√({rad_u})")
            elif cmd in _ACCENT_COMBINING:
                arg, i = _consume_group_or_token(s, i)
                base_u = render_latex_to_unicode(arg, display=False).strip()
                comb = _ACCENT_COMBINING[cmd]
                if len(base_u) == 1:
                    out.append(base_u + comb)
                else:
                    out.append(base_u + comb if base_u else "")
            elif cmd in _LATEX_SYMBOLS:
                sym = _LATEX_SYMBOLS[cmd]
                # Separate alphabetic function names like `\log x` -> `log x` when followed by a letter
                if sym.isalpha() and len(sym) > 1 and i < n and s[i] == " ":
                    out.append(sym + " ")
                    while i < n and s[i] == " ":
                        i += 1
                elif sym.isalpha() and len(sym) > 1 and i < n and s[i].isalpha():
                    out.append(sym + " ")
                else:
                    out.append(sym)
            else:
                out.append(cmd)
        elif ch in ("^", "_"):
            op = ch
            i += 1
            arg, i = _consume_group_or_token(s, i)
            sub_u = render_latex_to_unicode(arg, display=False).strip()
            if not sub_u:
                continue
            cmap = _SUPERSCRIPT_MAP if op == "^" else _SUBSCRIPT_MAP
            if all(c in cmap for c in sub_u):
                out.append("".join(cmap[c] for c in sub_u))
            elif len(sub_u) == 1 or re.fullmatch(r"[A-Za-z0-9α-ωΑ-Ω]+", sub_u):
                out.append(f"{op}{sub_u}")
            else:
                out.append(f"{op}({sub_u})")
        elif ch in ("{", "}"):
            i += 1
        elif ch in ("\r", "\n") and not display:
            out.append(" ")
            i += 1
        else:
            out.append(ch)
            i += 1

    rendered = "".join(out).replace(_LIT_LBRACE, "{").replace(_LIT_RBRACE, "}")
    # Collapse excess spaces on each line while preserving explicit `\quad` double spaces & newlines
    clean_lines = []
    for ln in rendered.split("\n"):
        ln = re.sub(r"[ \t]{5,}", "    ", ln)
        clean_lines.append(ln.strip())
    return "\n".join(clean_lines).strip()


# Inline math scanner: matches `$$...$$`, `\(...\)`, `\[...\]`, or strict non-currency `$...$`
_INLINE_MATH_TOKEN_RE = re.compile(
    r"(?:"
    r"\\\$"
    r"|\$\$(?P<disp_d>[^\n]+?)\$\$"
    r"|\\\[(?P<disp_b>[^\n]+?)\\\]"
    r"|\\\((?P<inl_p>[^\n]+?)\\\)"
    r"|(?<![A-Za-z0-9_\\$])\$(?P<inl_s>(?!\s)(?:\\.|[^$\\\n])+?(?<!\s))\$(?![0-9$]|[A-Za-z_])"
    r")"
)


def _looks_like_genuine_inline_math(inner: str) -> bool:
    """Reject currency/env-var false positives (`$100 and $200`, `$HOME/$USER/bin`) while accepting `$N$`, `$\\lambda$`, `$T(N)$`."""
    s = inner.strip()
    if not s:
        return False
    # Shell path / environment variable spans like `HOME/` or `PATH:`
    if re.search(r"^[A-Z_][A-Z0-9_]{1,}\s*[:/]", s):
        return False
    # Currency starting with digits like `$100 to $200`, `$100 + 200`, or `$9.99/mo`
    if re.match(r"^\d", s) and not any(tok in s for tok in ("\\", "^", "_", "=")):
        return False
    if any(tok in s for tok in ("\\", "^", "_", "=", "<", ">", "≈", "≤", "≥")):
        return True
    # Single variable `$N$`, `$k$`, `$W$` or function/expression `$T(N)$`, `$x + 1$`, `$O(n \log n)$`
    if re.fullmatch(r"[A-Za-z](?:\([A-Za-z0-9, +-]+\))?", s):
        return True
    if re.search(r"[A-Za-z]\s*[+\-*/=]\s*[A-Za-z0-9]", s):
        return True
    if re.fullmatch(r"[A-Za-z0-9(),.+\-*/ ]{1,32}", s) and any(c.isalpha() for c in s) and not s.isdigit():
        # Reject plain English words accidentally between two `$` signs
        words = re.findall(r"[A-Za-z]{4,}", s)
        if words and not any(ch in s for ch in ("(", ")", "+", "-", "*", "/")):
            return False
        return True
    return False


def split_inline_math_segments(segment: str) -> list[tuple[bool, str]]:
    """Split a non-code inline string into `[(is_math, text), ...]`, converting genuine math to Unicode and `\\$` to `$`."""
    if "$" not in segment and "\\(" not in segment and "\\[" not in segment:
        return [(False, segment)]

    out: list[tuple[bool, str]] = []
    pos = 0
    for m in _INLINE_MATH_TOKEN_RE.finditer(segment):
        if m.start() > pos:
            out.append((False, segment[pos : m.start()]))
        tok = m.group(0)
        if tok == r"\$":
            out.append((False, "$"))
        else:
            disp_expr = m.group("disp_d") or m.group("disp_b")
            inl_p = m.group("inl_p")
            inl_s = m.group("inl_s")
            if disp_expr is not None:
                out.append((True, render_latex_to_unicode(disp_expr, display=True)))
            elif inl_p is not None:
                out.append((True, render_latex_to_unicode(inl_p, display=False)))
            elif inl_s is not None and _looks_like_genuine_inline_math(inl_s):
                out.append((True, render_latex_to_unicode(inl_s, display=False)))
            else:
                out.append((False, tok))
        pos = m.end()
    if pos < len(segment):
        out.append((False, segment[pos:]))
    return out


def extract_display_math_block(lines: list[str], start_idx: int) -> tuple[str, int] | None:
    """Detect standalone single-line or multi-line `$$...$$` or `\\[...\\]` display math block starting at `start_idx`.
    Returns `(unicode_rendered_math, next_line_idx)` or `None`.
    """
    if start_idx >= len(lines):
        return None
    first = lines[start_idx].strip()
    if not (first.startswith("$$") or first.startswith(r"\[")):
        return None

    open_delim = "$$" if first.startswith("$$") else r"\["
    close_delim = "$$" if open_delim == "$$" else r"\]"

    # Single-line `$$ ... $$` or `\[ ... \]`
    if len(first) > len(open_delim) + len(close_delim) and first.endswith(close_delim):
        inner = first[len(open_delim) : -len(close_delim)].strip()
        if inner and (open_delim == r"\[" or "$$" not in inner):
            return render_latex_to_unicode(inner, display=True), start_idx + 1

    # Multi-line `$$\n...\n$$` — abort immediately if `first` already closed `$$` mid-line (e.g. `$$E=mc^2$$ prose`)
    first_rem = first[len(open_delim) :].strip()
    if close_delim in first_rem:
        return None
    buf: list[str] = []
    if first_rem:
        buf.append(first_rem)
    j = start_idx + 1
    while j < len(lines) and (j - start_idx) <= 40:
        cur = lines[j].strip()
        if cur.endswith(close_delim):
            tail_part = cur[: -len(close_delim)].strip()
            if tail_part:
                buf.append(tail_part)
            inner = "\n".join(buf).strip()
            return render_latex_to_unicode(inner, display=True), j + 1
        if close_delim in cur:
            return None
        buf.append(lines[j])
        j += 1
    return None
