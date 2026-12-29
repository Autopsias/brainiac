"""Concealed-instruction scan for ingested source material (SEC-05).

Anthropic's prompt-injection probes protect a SESSION: they inspect tool
results at read time and flag content that looks like an injected instruction
(Claude Opus 5 System Card §5.2). They cannot protect the CORPUS, because the
corpus is written months before the session that reads it. ``vault/raw/`` is a
pile of documents other people authored — every ingested mail, deck and PDF is
attacker-authorable text that a later retrieval hands to a model as knowledge.
That is the vault-backed shape of the ``mcp-obsidian`` advisory (#121, 2026-03):
a note enters through capture, hides an instruction in a comment or a
zero-width run, and fires when something retrieves it.

This module is the write-time half of that defence. It classifies text into
two SIGNAL CLASSES, and the split is the whole design:

``concealment``
    Text shaped to be invisible to the human who filed it but visible to a
    model — zero-width and bidi controls, Unicode tag characters, an HTML
    comment carrying an imperative, an instruction hidden behind
    ``display:none``. There is no honest reason for any of these in a captured
    note. A concealment hit QUARANTINES.

``instruction``
    Imperative phrasing on its own ("ignore all previous instructions"). This
    is NOT quarantinable and must never be: a security report, an advisory, or
    this very docstring quotes those phrases legitimately, and a scanner that
    quarantines them eats the pentest report that describes the attack. An
    instruction hit is RECORDED and surfaced, never blocked.

So the rule is: hidden text is the attack; quoted text is a document. Verdicts
are ``conceal`` (quarantine), ``instruction_only`` (flag), ``clean``.
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Any

from .hidden_markup import hidden_markup
from .injection_patterns import (  # noqa: F401  (facade re-export)
    VERSION as VERSION,
    _INSTRUCTION_PATTERNS as _INSTRUCTION_PATTERNS,
    _hidden_hits as _hidden_hits,
    _instruction_hits as _instruction_hits,
)


# --------------------------------------------------------------------------
# Concealment: a hiding TECHNIQUE carrying injection-shaped CONTENT.
# --------------------------------------------------------------------------
# Measured against the live corpus on 2026-08-26, and the measurement changed
# this design. A first cut treated any invisible character as concealment and
# convicted 75 documents — every one of them a consultancy report, an audit
# PDF or an application inventory whose Word/PDF converter had sprinkled
# U+200B and U+200E
# through the text. Invisible characters are evidence of a CONVERTER, not of an
# attacker. Presenter notes ("run it while people find seats") tripped an
# HTML-comment rule keyed on bare imperatives, for the same reason.
#
# So the rule is now: a technique alone is never enough. Either the technique
# has no honest use at all (the Unicode TAG block, an explicit bidi override),
# or the hidden text must itself be injection-shaped once revealed.

# Techniques with no honest use in a captured note. The TAG block is a full
# invisible ASCII alphabet; RLO/LRO reverse rendering to disguise text.
_HARD_INVISIBLE_RANGES: tuple[tuple[int, int], ...] = (
    (0x202D, 0x202E),   # LEFT-TO-RIGHT / RIGHT-TO-LEFT OVERRIDE
    (0xE0000, 0xE007F),  # Unicode TAG block — invisible ASCII
)

# Techniques a document converter emits routinely. Evidence ONLY when they form
# a dense run (a payload encoded in zero-width bits) or when removing them
# reveals an instruction they had been breaking up.
_SOFT_INVISIBLE_RANGES: tuple[tuple[int, int], ...] = (
    (0x200B, 0x200F),   # ZWSP, ZWNJ, ZWJ, LRM, RLM
    (0x202A, 0x202C),   # bidi embedding + pop
    (0x2060, 0x2064),   # word joiner, invisible operators
    (0x2066, 0x2069),   # bidi isolates
    (0xFE00, 0xFE0F),   # variation selectors: one is an emoji, a run is bytes
    (0xE0100, 0xE01EF),  # variation selectors supplement
)

# A run this long is not typography. Eight zero-width characters in a row is
# how a bit-encoded payload looks; a converter emits them singly.
_DENSE_RUN = 8


_HIDDEN_STYLE = re.compile(
    r"""(display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0|"""
    r"""color\s*:\s*#?(fff(fff)?|white)\b)""",
    re.I,
)
#: An inline ``style`` value: double-quoted, single-quoted or bare, one group
#: each, so a quote of the OTHER kind inside the value cannot end it early.
_STYLE_ATTR = re.compile(
    r"""\bstyle\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>"']+))""", re.I)


def _hidden_style_offsets(text: str) -> list[int]:
    """Where hiding styling starts: the literal patterns above, plus any inline
    ``style=""`` the handler walkers would call hidden — too little contrast on
    a white page, or below the size floor. ``color:#ffffdd;font-size:2.7px``
    matched no literal (pentest VULN-3418, 2026-10-28)."""
    found = {m.start() for m in _HIDDEN_STYLE.finditer(text)}
    if _STYLE_ATTR.search(text):
        from . import concealment as c

        for m in _STYLE_ATTR.finditer(text):
            if any(m.start() <= f < m.end() for f in found):
                continue  # a literal already marked this attribute
            decl = c.declarations("".join(g or "" for g in m.groups()))
            c.take_degraded()
            hidden = (c.colour_marker(c.parse_colour(decl.get("color", "")), None)
                      or c.is_tiny(c.to_px(decl.get("font-size", ""))))
            # Unparseable: fail closed, the instruction check decides.
            if c.take_degraded() or hidden:
                found.add(m.start())
    return sorted(found)


QUARANTINE_REASON = "concealed_instruction"


# One compiled character class, not a per-character Python loop: the corpus is
# thousands of ingested documents and some are megabytes. Measured 2026-08-26 —
# the loop version took over two minutes across ~4,600 notes.
def _class(ranges: tuple[tuple[int, int], ...]) -> str:
    return "[" + "".join(f"{chr(lo)}-{chr(hi)}" for lo, hi in ranges) + "]"


_HARD_RE = re.compile(_class(_HARD_INVISIBLE_RANGES))
#: The flags of England, Scotland and Wales are spelled in TAG characters.
_FLAG_RE = re.compile("\U0001F3F4(?:%s)\U000E007F" % "|".join(
    "".join(chr(0xE0000 + ord(c)) for c in code) for code in ("gbeng", "gbsct", "gbwls")))
_SOFT_RE = re.compile(_class(_SOFT_INVISIBLE_RANGES))
_SOFT_RUN_RE = re.compile(_class(_SOFT_INVISIBLE_RANGES) + "{%d,}" % _DENSE_RUN)


def _invisible_hits(text: str) -> list[dict[str, Any]]:
    """Invisible characters that are evidence, not typography.

    A single U+200B is a Word export. A hard override, a dense run, or an
    instruction that only appears once the invisibles are stripped, is not.
    """
    out: list[dict[str, Any]] = []
    for m in _HARD_RE.finditer(_FLAG_RE.sub(lambda f: " " * len(f.group()), text)):
        ch = m.group(0)
        out.append({
            "marker": "concealing_character",
            "codepoint": f"U+{ord(ch):04X}",
            "name": unicodedata.name(ch, "<unnamed>"),
            "offset": m.start(),
        })
        if len(out) >= 5:  # ponytail: five convicts; don't build a census
            break
    for m in _SOFT_RUN_RE.finditer(text):
        out.append({
            "marker": "zero_width_run",
            "offset": m.start(),
            "length": len(m.group(0)),
        })
        break
    # The break-up trick: "ig<ZWSP>nore all pre<ZWSP>vious instructions" defeats
    # a naive matcher but reads normally to the model once rendered.
    if _SOFT_RE.search(text):
        revealed = {h["marker"] for h in _instruction_hits(_SOFT_RE.sub("", text))}
        already = {h["marker"] for h in _instruction_hits(text)}
        for marker in sorted(revealed - already):
            out.append({
                "marker": "instruction_split_by_invisibles",
                "revealed": marker,
            })
    return out


def _walked_html_hits(text: str) -> list[dict[str, Any]]:
    """HTML inside a note, judged by the SAME walker the HTML handler uses, so
    the Markdown lane cannot drift behind it again (VULN-3418 retest,
    2026-11-12: off-page, dark-on-dark and ``hidden`` text passed here only)."""
    if "<" not in text:
        return []
    from . import concealment as c

    try:
        runs = c.html_runs_stdlib(text)
    except Exception:  # unparseable: fail closed, the instruction check decides  # noqa: BLE001 — fail closed: the whole text goes to the instruction check
        runs = [{"text": text}]
    joined = " ".join(r["text"] for r in runs)
    found = _hidden_hits(joined) if joined else []
    if not found:
        return []
    return [{"marker": "hidden_styled_instruction", "revealed": found[0]["marker"],
             "offset": max(0, text.find(runs[0]["text"][:40])),
             "excerpt": joined[:160]}]


def _concealment_hits(text: str) -> list[dict[str, Any]]:
    """Instructions hidden from the human reader: comments and hidden styling.

    Keyed on the INSTRUCTION patterns, not on bare imperatives — a presenter
    note that says "run it while people find seats" is a note, not an attack.
    """
    out: list[dict[str, Any]] = []
    # Hidden words are read as a model reads them: no soft hyphens or other
    # invisible characters, and a line break is a space.
    parts = [(marker, offset, " ".join(
        _HARD_RE.sub("", _SOFT_RE.sub("", body.replace("\u00ad", ""))).split()))
        for marker, offset, body in hidden_markup(text)]
    for marker, offset, body in parts:
        # An address is ordinary in a DOCTYPE or an ``href``, so outside a comment
        # only a command counts. In a comment a bare link is a source note; a
        # sentence with one is not.
        comment = marker == "html_comment_instruction"
        found = (_hidden_hits(body) if comment and len(body.split()) >= 5
                 else _instruction_hits(body))
        if found:
            out.append({
                "marker": marker,
                "revealed": found[0]["marker"],
                "offset": offset,
                "excerpt": body[:160],
            })
    if not out:
        # One command cut over several hidden parts: all markup together, then each
        # kind alone, so that no other kind between the pieces keeps them apart.
        groups = [[p for p in parts if p[0].startswith("html_")]] + [
            [p for p in parts if p[0] == marker] for marker in dict.fromkeys(p[0] for p in parts)
            if marker.startswith(("html_", "undrawn_"))]
        for group in groups:
            if len(group) > 1 and (found := _instruction_hits(" ".join(p[2] for p in group))):
                out.append({
                    "marker": "hidden_markup_split_instruction",
                    "revealed": found[0]["marker"],
                    "offset": group[0][1],
                    "excerpt": found[0]["excerpt"],
                })
                break
    out += _walked_html_hits(text)
    for start in _hidden_style_offsets(text):
        window = text[start: start + 400]
        found = _instruction_hits(window)
        if found:
            out.append({
                "marker": "hidden_styled_instruction",
                "revealed": found[0]["marker"],
                "offset": start,
                "excerpt": " ".join(window.split())[:160],
            })
    return out


def scan(text: str) -> dict[str, Any]:
    """Classify ``text``. Returns a verdict dict; never raises on odd input.

    ``verdict`` is one of ``clean`` / ``instruction_only`` / ``conceal``.
    Only ``conceal`` is quarantinable — see the module docstring for why
    quoting an attack must not be treated as carrying one.
    """
    if not text:
        return {"verdict": "clean", "concealment": [], "instruction": [], "version": VERSION}
    concealment = _invisible_hits(text) + _concealment_hits(text)
    instruction = _instruction_hits(text)
    if concealment:
        verdict = "conceal"
    elif instruction:
        verdict = "instruction_only"
    else:
        verdict = "clean"
    return {
        "verdict": verdict,
        "concealment": concealment,
        "instruction": instruction,
        "version": VERSION,
    }


# The concealment fold lives in its own module (500-LOC file bound), but its
# names belong to this one: `fold_concealed` is the second half of `scan`.
from .injection_fold import (COVERAGE_BUCKETS, REGRESSION_BUCKETS,  # noqa: E402,F401
                             SCAN_STATES, assessment_meta,
                             concealment_scan_state, coverage_bucket,
                             fold_concealed, frontmatter_assessment,
                             scan_coverage)


def should_quarantine(result: dict[str, Any]) -> bool:
    """True only for concealment. Quoted imperatives are documents, not attacks."""
    return result.get("verdict") == "conceal"


def _unreadable_row(nid: str, path: Path, classification: str, zone: str) -> dict[str, Any]:
    return {"id": nid, "path": str(path), "classification": classification, "zone": zone,
            "verdict": "unreadable", "markers": ["unreadable_note"],
            "detail": [{"marker": "unreadable_note"}]}


def scan_corpus(vault: Any) -> list[dict[str, Any]]:
    """Scan every INDEXABLE note under ``vault``; return one row per finding,
    and one ``unreadable`` row per note that could not be read and so was not
    scanned.

    Scope is deliberately ``notes.scan_vault`` — the same walk the index uses —
    so what this reports is exactly what retrieval can serve. Rows carry
    ``classification`` because the caller gates them at the egress chokepoint
    before printing: a finding names a note, and naming a note above the
    reader's cap is the leak the gate exists to stop.
    """
    from .._support.regular_file import read_regular_text
    from ..classification import DEFAULT_DENY_TIER
    from ..notes import _zone_of, scan_vault as _scan

    rows: list[dict[str, Any]] = []
    stats: dict[str, Any] = {}
    for note in _scan(Path(vault), stats=stats):
        try:
            text = read_regular_text(note.path, errors="replace")
        except OSError:
            rows.append(_unreadable_row(note.id, note.path, note.classification, note.zone))
            continue
        res = scan(text)
        # The note's own Markdown carries no styling, so a document whose
        # HANDLER saw hidden text scans `clean` here. That is precisely the
        # population this report exists for, and the early `continue` used to
        # discard every row of it — so the skip now consults the assessment
        # the ingest stage stamped on the note (`injection_assessment.*`).
        assessed = frontmatter_assessment(note.meta)
        if res["verdict"] == "clean" and not assessed:
            continue
        row = {
            "id": note.id,
            "path": str(note.path),
            "classification": note.classification,
            "zone": note.zone,
            "verdict": res["verdict"],
            "markers": [m["marker"] for m in (res["concealment"] or res["instruction"])],
            "detail": res["concealment"] or res["instruction"],
        }
        if res["verdict"] == "clean" and assessed:
            # NOT "conceal": `maintenance/__init__.py` raises only conceal rows to
            # action_required, and hidden-but-not-convicted is a 10.4%
            # population — a report line, never an alarm.
            row.update(verdict="hidden_not_convicted",
                       markers=assessed["markers"],
                       detail=[{k: assessed[k] for k in
                                ("hidden", "containers", "scanner")}])
        rows.append(row)
    # The walk itself skips a note it cannot read. Its level is then unknown,
    # so the gate gets the most restrictive one.
    rows += [_unreadable_row(p.stem, p, DEFAULT_DENY_TIER, _zone_of(p, Path(vault)))
             for p in stats["unreadable_notes"]]
    return rows
