"""Excel concealment: text in a cell or sheet a reader of the workbook cannot see.

The lane had no detector (gap 13, V9), so white text and a hidden sheet reached
the note unmarked. ``handlers/xlsx.py`` asks :class:`SheetWalk` about each cell
it admits; the two-stage rule is unchanged, so a hidden sheet of ordinary data
(23 of 151 real workbooks, 2026-12-22) is labelled and never blocked.

shortcut: hidden ROWS and COLUMNS are not seen, because openpyxl's read-only
mode does not expose them; reading them needs a second, full load of the file.
The lane therefore keeps attesting nothing, and its notes read ``unknown``.
"""
from __future__ import annotations

import colorsys
import re
from typing import Any

from .concealment_css import TINY_PT, WHITE, colour_marker
from .concealment_gate import enabled, note_degraded, run_record

#: Theme slots 0 and 1 are the window's white and its black text in every stock
#: theme. Any other slot is a brand colour this walk does not resolve.
_THEME = {0: (*WHITE, 1.0), 1: (0, 0, 0, 1.0)}
#: Legacy palette indexes for black (0, 8), white (1, 9) and the system
#: window text (64) and background (65).
_INDEXED = {0: _THEME[1], 8: _THEME[1], 64: _THEME[1],
            1: _THEME[0], 9: _THEME[0], 65: _THEME[0]}
#: A quoted string, an escaped character, and the ``_x`` / ``*x`` padding codes.
_COLOUR_TAG = re.compile(
    r"\[(black|blue|cyan|green|magenta|red|white|yellow|color ?\d+)\]")
_LITERAL = re.compile(r'"[^"]*"|[\\_*].', re.S)


def _colour(colour: Any) -> tuple[int, int, int, float] | None:
    """An openpyxl colour as RGB, or ``None`` when this walk cannot resolve it."""
    if colour is None:
        return None
    if colour.type == "theme":
        base = _THEME.get(colour.theme)
    elif colour.type == "indexed":
        base = _INDEXED.get(colour.indexed)
    else:
        raw = str(colour.rgb)
        # The alpha byte is ignored: Excel writes 00 for an opaque colour.
        base = (int(raw[-6:-4], 16), int(raw[-4:-2], 16), int(raw[-2:], 16), 1.0)
    tint = float(getattr(colour, "tint", 0) or 0)
    if base is None or not tint:
        return base
    # Excel scales the luminance: towards black below zero, towards white above.
    h, light, s = colorsys.rgb_to_hls(*(channel / 255 for channel in base[:3]))
    light = light * (1 + tint) if tint < 0 else light * (1 - tint) + tint
    r, g, b = colorsys.hls_to_rgb(h, min(1.0, max(0.0, light)), s)
    return (round(r * 255), round(g * 255), round(b * 255), 1.0)


def _raw(colour: Any) -> tuple[Any, ...] | None:
    return None if colour is None else (colour.type, colour.value, colour.tint)


def _text_section(number_format: str) -> str | None:
    """The part of a number format that applies to TEXT, or ``None`` if none does.

    ``positive;negative;zero;text``: with fewer than four parts Excel shows text
    as it is, unless the last part names it with ``@``. Quoted and escaped characters are dropped, so what is left shows
    the cell's own text only through ``@`` or ``General``.
    """
    sections = _LITERAL.sub("", number_format).split(";")
    if len(sections) >= 4:
        return sections[3].lower()
    return sections[-1].lower() if "@" in sections[-1] else None


def _style_marker(cell: Any) -> str | None:
    shown = _text_section(str(cell.number_format or ""))
    if shown is not None and "@" not in shown and "general" not in shown:
        return "hidden_display_none"
    font, fill = cell.font, cell.fill
    if font.sz is not None and float(font.sz) < TINY_PT:
        return "hidden_tiny_text"
    filled = fill.fill_type is not None
    if filled and font.color is not None and _raw(font.color) == _raw(fill.fgColor):
        return "hidden_white_text"  # the same slot, whatever colour it is
    tag = _COLOUR_TAG.search(shown or "")
    if tag and tag.group(1).replace(" ", "") not in ("white", "color2"):
        return "hidden_unread_style"  # a palette colour this walk does not resolve
    text = _THEME[0] if tag else _colour(font.color)
    if text is None:
        return None
    ground = _colour(fill.fgColor) if filled else _THEME[0]
    # White on a brand colour is a table header, not a hiding place.
    return colour_marker(text, ground) if ground is not None else None


class SheetWalk:
    """Collects the hidden runs of one workbook, a sheet at a time."""

    def __init__(self) -> None:
        self.runs: list[dict[str, Any]] = []
        self._on = enabled()
        self._styles: dict[Any, str | None] = {}
        self._hidden_sheet = False
        self._container = ""

    def sheet(self, sheet: Any, number: int) -> None:
        self._hidden_sheet = getattr(sheet, "sheet_state", "visible") != "visible"
        self._container = f"xlsx:s{number}"

    def cell(self, cell: Any, shown: object) -> None:
        """Record ``shown`` (the text the note receives) if a reader cannot see it."""
        text = "" if shown is None else str(shown).strip()
        if not self._on or not text:
            return
        why = "hidden_sheet" if self._hidden_sheet else self._marker(cell)
        if why:
            self.runs.append(run_record(why, self._container, "xlsx:cells", text))

    def _marker(self, cell: Any) -> str | None:
        key = getattr(cell, "_style_id", None)
        if key is None:
            return None
        if key not in self._styles:
            try:
                self._styles[key] = _style_marker(cell)
            except Exception:  # noqa: BLE001 — one unreadable style never fails the extraction; its text is marked unread
                note_degraded()
                self._styles[key] = "hidden_unread_style"
        return self._styles[key]
