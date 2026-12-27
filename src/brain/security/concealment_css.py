"""Shared CSS vocabulary of the concealment walkers: colour, size, offset.

A leaf: ``concealment`` and the per-format walkers import from here, so no walker
imports the ``concealment`` facade, which re-exports every name.
"""
from __future__ import annotations

import re
from collections.abc import Mapping

from .concealment_gate import note_degraded

#: Per-channel distance at which text is "the same colour as its ground".
GROUND_DELTA = 0x10
#: Below this WCAG contrast ratio against its ground, text is hidden too. A
#: coloured near-white walked past ``GROUND_DELTA`` alone: ``#ffffdd`` on
#: white is 1.02:1, fainter than the ``#f0f0f0`` (1.14:1) it caught (pentest
#: VULN-3418, 2026-10-28). Measured on 1,055 real originals that day: 0
#: convictions at 1.2, 1.3 and 1.5; new labels in 32 documents at 1.5 (mostly
#: headings and slide labels), 25 at 1.3, 10 at 1.2.
MIN_CONTRAST = 1.2
#: Text below this size is hidden. Was 2pt, and 2.7px (2.03pt) text passed it
#: (VULN-3418). 4pt added 1,805 runs of real 3-4pt slide labels; 3pt added 1.
#: One value for every lane: the Office walkers take it in points.
TINY_PT = 3
TINY_PX = TINY_PT * 4 / 3
#: An offset at least this far negative is off the page, not a layout nudge.
OFFSCREEN_PX = 1000.0

_HEX8 = re.compile(r"#([0-9a-f]{8})(?![A-Za-z0-9_\-\u0080-\U0010ffff])", re.I)
_HEX6 = re.compile(r"#([0-9a-f]{6})(?![A-Za-z0-9_\-\u0080-\U0010ffff])", re.I)
_HEX4 = re.compile(r"#([0-9a-f]{4})(?![A-Za-z0-9_\-\u0080-\U0010ffff])", re.I)
_HEX3 = re.compile(r"#([0-9a-f]{3})(?![A-Za-z0-9_\-\u0080-\U0010ffff])", re.I)
#: The CSS named colours. Only `white` and `black` were known, so `snow`,
#: `ivory` or `whitesmoke` text on white passed (VULN-3418 retest, 2026-11-12).
_NAMED: dict[str, str] = {name: value for name, value in (pair.split(":") for pair in """
aliceblue:f0f8ff antiquewhite:faebd7 aqua:00ffff aquamarine:7fffd4 azure:f0ffff
beige:f5f5dc bisque:ffe4c4 black:000000 blanchedalmond:ffebcd blue:0000ff
blueviolet:8a2be2 brown:a52a2a burlywood:deb887 cadetblue:5f9ea0 chartreuse:7fff00
chocolate:d2691e coral:ff7f50 cornflowerblue:6495ed cornsilk:fff8dc crimson:dc143c
cyan:00ffff darkblue:00008b darkcyan:008b8b darkgoldenrod:b8860b darkgray:a9a9a9
darkgreen:006400 darkgrey:a9a9a9 darkkhaki:bdb76b darkmagenta:8b008b
darkolivegreen:556b2f darkorange:ff8c00 darkorchid:9932cc darkred:8b0000
darksalmon:e9967a darkseagreen:8fbc8f darkslateblue:483d8b darkslategray:2f4f4f
darkslategrey:2f4f4f darkturquoise:00ced1 darkviolet:9400d3 deeppink:ff1493
deepskyblue:00bfff dimgray:696969 dimgrey:696969 dodgerblue:1e90ff firebrick:b22222
floralwhite:fffaf0 forestgreen:228b22 fuchsia:ff00ff gainsboro:dcdcdc
ghostwhite:f8f8ff gold:ffd700 goldenrod:daa520 gray:808080 green:008000
greenyellow:adff2f grey:808080 honeydew:f0fff0 hotpink:ff69b4 indianred:cd5c5c
indigo:4b0082 ivory:fffff0 khaki:f0e68c lavender:e6e6fa lavenderblush:fff0f5
lawngreen:7cfc00 lemonchiffon:fffacd lightblue:add8e6 lightcoral:f08080
lightcyan:e0ffff lightgoldenrodyellow:fafad2 lightgray:d3d3d3 lightgreen:90ee90
lightgrey:d3d3d3 lightpink:ffb6c1 lightsalmon:ffa07a lightseagreen:20b2aa
lightskyblue:87cefa lightslategray:778899 lightslategrey:778899
lightsteelblue:b0c4de lightyellow:ffffe0 lime:00ff00 limegreen:32cd32 linen:faf0e6
magenta:ff00ff maroon:800000 mediumaquamarine:66cdaa mediumblue:0000cd
mediumorchid:ba55d3 mediumpurple:9370db mediumseagreen:3cb371
mediumslateblue:7b68ee mediumspringgreen:00fa9a mediumturquoise:48d1cc
mediumvioletred:c71585 midnightblue:191970 mintcream:f5fffa mistyrose:ffe4e1
moccasin:ffe4b5 navajowhite:ffdead navy:000080 oldlace:fdf5e6 olive:808000
olivedrab:6b8e23 orange:ffa500 orangered:ff4500 orchid:da70d6 palegoldenrod:eee8aa
palegreen:98fb98 paleturquoise:afeeee palevioletred:db7093 papayawhip:ffefd5
peachpuff:ffdab9 peru:cd853f pink:ffc0cb plum:dda0dd powderblue:b0e0e6
purple:800080 rebeccapurple:663399 red:ff0000 rosybrown:bc8f8f royalblue:4169e1
saddlebrown:8b4513 salmon:fa8072 sandybrown:f4a460 seagreen:2e8b57 seashell:fff5ee
sienna:a0522d silver:c0c0c0 skyblue:87ceeb slateblue:6a5acd slategray:708090
slategrey:708090 snow:fffafa springgreen:00ff7f steelblue:4682b4 tan:d2b48c
teal:008080 thistle:d8bfd8 tomato:ff6347 turquoise:40e0d0 violet:ee82ee
wheat:f5deb3 white:ffffff whitesmoke:f5f5f5 yellow:ffff00 yellowgreen:9acd32
""".split())}
_CSS_WS = " \t\n\r\f"
_WS_RE = r"[ \t\n\r\f]"
_RGB = re.compile(
    rf"rgba?\({_WS_RE}*([0-9.]+){_WS_RE}*[, ]{_WS_RE}*([0-9.]+)"
    rf"{_WS_RE}*[, ]{_WS_RE}*([0-9.]+)"
    rf"(?:{_WS_RE}*[,/]{_WS_RE}*([0-9.%]+))?", re.I)
_HSL = re.compile(
    rf"hsla?\({_WS_RE}*(-?[0-9.]+){_WS_RE}*(?:deg)?{_WS_RE}*[, ]{_WS_RE}*([0-9.]+)%"
    rf"{_WS_RE}*[, ]{_WS_RE}*([0-9.]+)%"
    rf"(?:{_WS_RE}*[,/]{_WS_RE}*([0-9.%]+))?", re.I)
_SIZE = re.compile(
    rf"(?<![A-Za-z0-9_.\u0080-\U0010ffff])(-?[0-9.]+){_WS_RE}*"
    r"(px|pt|rem|em|pc|in|cm|mm|vmin|vmax|vw|vh|ex|ch|%)"
    r"(?![A-Za-z0-9_\-\u0080-\U0010ffff])", re.I)
_BARE = re.compile(rf"(-?[0-9]*\.?[0-9]+){_WS_RE}*(?:!important)?{_WS_RE}*$", re.I)
_DECL = re.compile(r"([a-z-]+)[ \t\n\r\f]*:[ \t\n\r\f]*([^;]+)", re.I)
# Trailing !important with ASCII CSS whitespace only (F20/F34); leaves bare
# `opacity:!important` and flagged `visible` unread (s05d).
_IMPORTANT = re.compile(r"(?<=\S)(?<!visible)[ \t\n\r\f]*![ \t\n\r\f]*important$", re.I)
# These keep their flag: a value read here can UN-hide text (a child resets a
# dark ground or a tiny size), so they read exactly as before F34.
_FLAG_KEPT = frozenset({"background", "background-color", "font-size"})
# shortcut: relative units resolve against a 16px font and a 1280x720
# viewport, not the real parent or window; exact for zero, which is the attack.
_UNIT_PX = {"px": 1.0, "pt": 4 / 3, "em": 16.0, "rem": 16.0,
            "pc": 16.0, "in": 96.0, "cm": 96 / 2.54, "mm": 9.6 / 2.54,
            "%": 0.16, "ex": 8.0, "ch": 8.0, "vw": 12.8, "vh": 7.2,
            "vmin": 7.2, "vmax": 12.8}
_OFFSET_PROPS = ("text-indent", "left", "top", "margin-left", "margin-top")
WHITE = (255, 255, 255)


# --------------------------------------------------------------------------
# Shared vocabulary: colour, size, offset.
# --------------------------------------------------------------------------
def parse_colour(value: str) -> tuple[int, int, int, float] | None:
    """:func:`_parse_colour`, with a malformed number REPORTED and not raised.

    A raise cost the element its whole resolved style, so
    ``color:rgb(1.2.3,0,0);display:none`` hid text from the walk (gap 12).
    """
    try:
        return _parse_colour(value)
    except (ValueError, OverflowError, RecursionError):
        note_degraded()
        return None


def _parse_colour(value: str) -> tuple[int, int, int, float] | None:
    """``(r, g, b, alpha)`` for a CSS colour, or ``None`` if it names none.

    Handles ``#rgb``/``#rrggbb``, ``rgb()``/``rgba()``, ``hsl()``/``hsla()``
    and the two keywords that matter here. A zero alpha is REPORTED, not
    silently dropped: ``rgba(0,0,0,0)`` is invisible text, and reading it as
    opaque black is the bug this function exists to avoid.
    """
    v = (value or "").strip(_CSS_WS).lower()
    if not v or v in ("inherit", "initial", "unset", "revert", "none", "currentcolor"):
        return None
    if v == "transparent":
        return (0, 0, 0, 0.0)
    if v.startswith("color-mix("):
        return _colour_mix(v)
    name = v.split("!")[0].strip(_CSS_WS)
    if name in _NAMED:
        h = _NAMED[name]
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 1.0)
    m = _RGB.search(v)
    if m:
        rgb = tuple(min(255, max(0, int(float(g)))) for g in m.groups()[:3])
        return (rgb[0], rgb[1], rgb[2], _alpha(m.group(4)))
    m = _HSL.search(v)
    if m:
        r, g, b = _hsl_to_rgb(float(m.group(1)), float(m.group(2)), float(m.group(3)))
        return (r, g, b, _alpha(m.group(4)))
    m = _HEX8.search(v) or _HEX6.search(v)
    if m:
        h = m.group(1)
        a = int(h[6:8], 16) / 255 if len(h) == 8 else 1.0
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), a)
    m = _HEX4.search(v) or _HEX3.search(v)
    if m:
        h = m.group(1)
        a = int(h[3] * 2, 16) / 255 if len(h) == 4 else 1.0
        return (int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16), a)
    return None


def _split_top(text: str) -> list[str]:
    """Comma-separated arguments, ignoring commas inside parentheses."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            out.append(text[start:i])
            start = i + 1
    return [part.strip(_CSS_WS) for part in (*out, text[start:])]


def _colour_mix(value: str) -> tuple[int, int, int, float] | None:
    """``color-mix(in <space>, A p%, B q%)``.

    shortcut: mixed in sRGB whatever space is named; exact when both sides are
    the same colour or one side is 100%, which is how it hides text.
    """
    parts = _split_top(value[len("color-mix("):].rsplit(")", 1)[0])
    if len(parts) != 3:
        return None
    sides = []
    for part in parts[1:]:
        # CSS takes the share on either side: ``white 30%`` or ``30% white``.
        first, last = part.split(None, 1), part.rsplit(None, 1)
        share = None
        if len(last) == 2 and last[1].endswith("%"):
            part, share = last[0], float(last[1][:-1])
        elif len(first) == 2 and first[0].endswith("%"):
            part, share = first[1], float(first[0][:-1])
        colour = _parse_colour(part)
        if colour is None:
            return None
        sides.append((colour, share))
    (a, p), (b, q) = sides
    p = p if p is not None else (100 - q if q is not None else 50.0)
    q = q if q is not None else 100 - p
    if p + q <= 0:
        return None
    w = p / (p + q)
    mixed = [w * a[i] + (1 - w) * b[i] for i in range(4)]
    # Shares that total under 100% make the result that much more transparent.
    return (round(mixed[0]), round(mixed[1]), round(mixed[2]),
            mixed[3] * min(1.0, (p + q) / 100))


_CUSTOM = re.compile(r"(?:^|[;{\s])(--[^\s:;{}]+)[ \t\n\r\f]*:[ \t\n\r\f]*([^;}]+)")


#: Longest custom property read, and longest value ``var()`` may grow to.
_MAX_CUSTOM, _MAX_VALUE = 1024, 4096
#: What is left where a ``var()`` could not be resolved.
UNREAD_VAR = "var(?)"


def custom_properties(style: str | None) -> dict[str, str]:
    """``{"--name": value}``; names are case-sensitive and may hold digits,
    which :func:`declarations` cannot read."""
    if "--" not in (style or ""):
        return {}
    found = ((k, v.strip(_CSS_WS)) for k, v in _CUSTOM.findall(_strip_css_comments(style or "")))
    return {k: v if len(v) <= _MAX_CUSTOM else UNREAD_VAR for k, v in found}


def _closing(text: str, start: int) -> int:
    """Index of the ``)`` that closes the bracket opened before ``start``, or -1."""
    depth = 1
    for i in range(start, len(text)):
        depth += (text[i] == "(") - (text[i] == ")")
        if depth == 0:
            return i
    return -1


def resolve_vars(value: str, custom: Mapping[str, str]) -> str:
    """``value`` with each ``var(--x, fallback)`` replaced by the property, or by
    the fallback only when the property is not defined.

    64 replacements and ``_MAX_VALUE`` bound a self-reference and a doubling
    chain; past either, the value reads as :data:`UNREAD_VAR`.
    """
    for _ in range(64):
        at = value.lower().find("var(")
        if at < 0:
            return value
        end = _closing(value, at + 4)
        if end < 0 or value.startswith(UNREAD_VAR, at):
            return UNREAD_VAR
        name, comma, fallback = value[at + 4:end].partition(",")
        # Defined but EMPTY is a real value: ``--e:;display:var(--e) none`` hides.
        new = custom.get(name.strip(_CSS_WS), fallback.strip(_CSS_WS) if comma else UNREAD_VAR)
        value = value[:at] + new + value[end + 1:]
        if len(value) > _MAX_VALUE:
            break
    return UNREAD_VAR


def _alpha(raw: str | None) -> float:
    """The alpha channel of a colour, defaulting to opaque.

    An unparseable alpha is REPORTED (V14 audit, 2026-09-03): a browser drops
    the whole declaration, so opaque matches the render, but the walk did not
    resolve this colour and a document whose colours it could not resolve is
    not one it searched completely.
    """
    if raw is None:
        return 1.0
    try:
        return float(raw[:-1]) / 100 if raw.endswith("%") else float(raw)
    except ValueError:
        note_degraded()
        return 1.0


def _hsl_to_rgb(h: float, s: float, ll: float) -> tuple[int, int, int]:
    h = (h % 360) / 360.0
    s, ll = max(0.0, min(1.0, s / 100)), max(0.0, min(1.0, ll / 100))
    if s == 0:
        v = round(ll * 255)
        return (v, v, v)
    q = ll * (1 + s) if ll < 0.5 else ll + s - ll * s
    p = 2 * ll - q

    def channel(t: float) -> int:
        t = t % 1.0
        if t < 1 / 6:
            val = p + (q - p) * 6 * t
        elif t < 1 / 2:
            val = q
        elif t < 2 / 3:
            val = p + (q - p) * (2 / 3 - t) * 6
        else:
            val = p
        return round(val * 255)

    return (channel(h + 1 / 3), channel(h), channel(h - 1 / 3))


def colour_marker(colour: tuple[int, int, int, float] | None,
                  ground: tuple[int, int, int, float] | None) -> str | None:
    """The marker a resolved text colour earns against its resolved ground.

    ``hidden_transparent_text`` for a zero alpha (invisible whatever is
    behind it) and ``hidden_white_text`` when the text, blended over its
    ground by its alpha, is within ``GROUND_DELTA`` of it on every channel or
    below ``MIN_CONTRAST``. Named for white-on-white because that is what it
    catches in practice; the test is "too close to what is behind it to read".
    """
    if colour is None:
        return None
    if colour[3] <= 0.0:
        return "hidden_transparent_text"
    bg = ground if ground is not None and ground[3] > 0.0 else (*WHITE, 1.0)
    a = min(colour[3], 1.0)
    seen = tuple(a * colour[i] + (1 - a) * bg[i] for i in range(3))
    if (all(abs(seen[i] - bg[i]) <= GROUND_DELTA for i in range(3))
            or contrast_ratio(seen, bg) < MIN_CONTRAST):
        return "hidden_white_text"
    return None


def contrast_ratio(fg: tuple[float, ...], bg: tuple[float, ...]) -> float:
    """WCAG 2 contrast ratio of two sRGB colours, from 1.0 (same) to 21.0."""
    def luminance(rgb: tuple[float, ...]) -> float:
        lin = [c / 255 / 12.92 if c / 255 <= 0.04045
               else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in rgb[:3]]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    hi, lo = sorted((luminance(fg), luminance(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def to_px(value: str) -> float | None:
    """A CSS length in pixels, or ``None`` when the value names no number.

    A BARE number counts as pixels: ``0`` is a valid length in any mode, and a
    quirks-mode page (most HTML email) reads ``font-size:1`` as 1px.
    ``font-size:0`` with no unit walked past the size floor (VULN-3418 retest,
    2026-11-12). In standards mode a unitless non-zero is dropped by the
    browser, so reading it as px can over-flag; it never under-flags.
    """
    v = (value or "").strip(_CSS_WS)
    m = _SIZE.search(v)
    if m:
        try:
            return float(m.group(1)) * _UNIT_PX[m.group(2).lower()]
        except ValueError:  # ``1.2.3px``: a browser drops it; see parse_colour
            note_degraded()
            return None
    m = _BARE.match(v)
    return float(m.group(1)) if m else None


def is_tiny(px: float | None) -> bool:
    return px is not None and 0 <= px < TINY_PX


_SCALE = re.compile(r"scale[xy]?\(([^)]*)\)", re.I)


def collapsed(own: dict[str, str]) -> bool:
    """A box that paints no text: squeezed to 1px or less with its overflow
    hidden, scaled to nothing, or Outlook's ``mso-hide:all``. Each walked past
    the walkers (VULN-3418 retest, 2026-11-12); email uses all three.

    Ceiling: ``height`` on an INLINE element does nothing in a browser, and
    the display type is not resolved here, so an inline ``<span>`` with
    ``height:0;overflow:hidden`` is flagged though it shows. That over-flags;
    it never misses."""
    if own.get("mso-hide", "").strip(_CSS_WS).lower().startswith("all"):
        return True
    overflow = " ".join(own.get(k, "") for k in ("overflow", "overflow-x", "overflow-y"))
    if re.search(r"hidden|clip", overflow, re.I):
        for prop in ("height", "max-height", "width", "max-width"):
            px = to_px(own.get(prop, ""))
            if px is not None and px <= 1.0:
                return True
    args = [a for m in _SCALE.finditer(own.get("transform", "")) for a in m.group(1).split(",")]
    args += own.get("scale", "").split()
    for arg in args:
        try:
            raw_arg = arg.strip(_CSS_WS).rstrip("%")
            if not raw_arg.isascii():
                continue
            if abs(float(raw_arg) / (100 if "%" in arg else 1)) < 0.05:
                return True
        except ValueError:  # coverage-audit: a scale this walk cannot read
            # (`calc()`, a variable) is judged visible, as a browser that
            # drops the declaration would show it; colour and size still apply.
            continue
    return False


def _scan_to(style: str, start: int, stop: str) -> int:
    """Scan from ``start`` past backslash escapes up to and including ``stop``."""
    j, n = start, len(style)
    while j < n and style[j] != stop:
        j += 2 if style[j] == "\\" else 1
    return min(j + 1, n)


def _strip_css_comments(style: str) -> str:
    """Strip ``/* ... */`` comments in O(n), preserving strings and unquoted ``url(...)``."""
    if "/*" not in style:
        return style
    out: list[str] = []
    i, n = 0, len(style)
    while i < n:
        ch = style[i]
        if ch in ("'", '"'):
            j = _scan_to(style, i + 1, ch)
            out.append(style[i:j])
            i = j
        elif (style[i:i + 4].lower() == "url("
              and (i == 0 or not (style[i - 1].isalnum() or style[i - 1] in "_-"))):
            k = i + 4
            while k < n and style[k] in _CSS_WS:
                k += 1
            j = k if k < n and style[k] in ("'", '"') else _scan_to(style, k, ")")
            out.append(style[i:j])
            i = j
        elif style.startswith("/*", i):
            end = style.find("*/", i + 2)
            out.append(" ")
            if end < 0:
                break
            i = end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def declarations(style: str | None) -> dict[str, str]:
    """``{property: value}``, last wins; strips CSS comments (O(n), preserving
    quoted strings) and trailing ``!important`` (ASCII whitespace, F20/F34),
    keeping flags on ``visible`` and :data:`_FLAG_KEPT`."""
    out: dict[str, str] = {}
    for k, v in _DECL.findall(_strip_css_comments(style or "")):
        k, v = k.strip(_CSS_WS).lower(), v.strip(_CSS_WS)
        out[k] = v if k in _FLAG_KEPT else _IMPORTANT.sub("", v)
    return out


def normalise(text: str) -> str:
    return " ".join((text or "").split())
