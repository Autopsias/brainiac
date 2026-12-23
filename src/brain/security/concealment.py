"""Concealment detection AT THE HANDLER BOUNDARY (M-3, 2026-09-02).

``brain.security.injection_scan`` classifies the Markdown a handler has already
produced. By that point the styling is gone: ``handlers/html.py`` calls
``doc.text_content()``, ``handlers/pptx.py`` reads ``shape.text_frame.text``,
``handlers/docx.py`` reads ``paragraph.text``, ``handlers/pdf.py`` reads
``page.extract_text()``. White-on-white text, one-pixel text, text parked
10,000 px off the page and a Word run carrying ``w:vanish`` all arrive as
ordinary sentences. Measured 2026-09-01: every one of those fixtures ingested
clean.

So the detection lives HERE, in the handlers, where colour, size and position
still exist, and travels forward as a structured signal in
``ExtractResult.metadata["concealed"]`` — a list of RUN records. The scanner
(``injection_scan.fold_concealed``) does the deciding; a handler only ever
reports *"this text was hidden"*.

**A handler never quarantines on technique alone.** Measured over 538 real
archived originals, re-measured 2026-09-02 after the round-2 detectors landed:
technique fires on 26.6% of documents (up from 10.4%, because the render-state
rules below now see hiding that was invisible — a print-only ``display:none``
block, a theme-white run on a white master), and the two-stage rule (hidden AND
injection-shaped once revealed) still convicts 0.00%. That gap is the whole
safety margin, it WIDENED rather than narrowed, and it lives in
``injection_scan``, not here.

THE COVERAGE RULE, and why this gap list is not decoration (round 5,
2026-09-03). ``injection_assessment.concealment_scan: full`` means *every text
admitted into the note was searched*, and it is now unreachable unless that is
positively established: each handler tags every chunk of text it admits with a
SOURCE, ``concealment_gate.COVERED_SOURCES`` says which sources a walker
covers, and the ledger must account for the finished body exactly. A source
with no walker, or text that never reached the ledger, gives ``unknown``
without anyone having to notice. The mechanism and its ceiling are in
``concealment_gate``'s module docstring; the list below is what the covered
walkers still cannot see WITHIN the text they do search.

ADMITTED TEXT SOURCES WITH NO WALKER — text that really does reach the note
body and that nothing here examines. Each is declared in
``concealment_gate.UNCOVERED_SOURCES``, and its presence alone stops the note
reading ``full``:

* **``pptx:picture_ocr``** — OCR of a slide picture (``pptx._ocr_pictures``).
  The walkers read python-pptx shape runs; nothing reads a raster. A
  picture-only deck is the ordinary shape of an exported or scanned deck, and
  until 2026-09-03 such a deck carried its whole OCR'd payload under a stamped
  ``full`` (review finding V13).
* **``pdf:page_ocr``** — OCR of a page raster on a page with no text layer
  (``pdf._ocr_page``). The operand visitor watches content-stream operators; a
  scan has none. Same finding, same date.
* **``email:body_plain``** — a ``text/plain`` part. It is the rendered
  alternative to a ``text/html`` sibling this lane does not walk.
* **``xlsx``, ``text``, ``image``, ``zip``, ``tables``** — whole lanes that
  pass no ledger at all, so they stamp nothing and read ``unknown`` (V9,
  2026-09-02). Building detectors for them is NOT this session's work.

WHAT THIS DOES NOT DETECT — the list ships HERE, in the module, because the
design note it used to cite lives under ``_plans/``, which ``.gitignore``
excludes, so a reader of the merged code had a dangling reference to the one
document naming the gaps (review finding V3, 2026-09-02):

1. **Encoded payloads.** A base64 or hex blob in plain sight defeats every
   pattern. Deliberately not attempted: the false-positive surface is every
   certificate and signature block in the corpus.
2. **Separator-split and homoglyph verbs.** ``I.g.n.o.r.e`` is not rejoined.
   (Splitting across hidden RUNS *is* covered — the fold joins them.)
3. **Compound CSS selectors.** ``<style>`` rules are resolved only for a bare
   tag, ``.class`` or ``#id``; ``.a .b{display:none}`` is missed.
4. **PDF text inside a form XObject.** pypdf's operand visitor does not
   descend into one.
5. **PDF fonts with no ToUnicode CMap.** A ``/Encoding /Differences`` or CID
   font makes a show operator's operand glyph CODES. Since round 7 the
   visitor decodes it through the page's own font resources — the same route
   ``extract_text()`` takes — so this is no longer the wide gap round 6
   measured (131 of 144 reference-corpus PDFs had a page whose report did not
   cover what the reader saw; three of those measured 2, 8 and 10 short pages
   before the decode and 0 after). What is LEFT is a font offering no
   ToUnicode map at all, or one that does not cover the code: those runs stay
   ``hidden_undecoded_text``, and the page they sit on still reads short
   rather than claiming a scan it did not perform. The three ceilings on the
   decode are in ``concealment_pdf``'s module docstring; each fails CLOSED.
   Detection of ``hidden_render_mode`` is unaffected either way: the render
   state is visible whether or not the operand decodes.
6. **Any concealed language but English and Portuguese.**
7. **Style-chain depth in Word.** A run's own font, its character style and
   its paragraph style are read; a ``basedOn`` ancestor style is not.
8. **PPTX theme resolution.** ``BACKGROUND_1``/``LIGHT_1`` are treated as
   white by NAME (they are white in every stock theme); a custom theme that
   redefines them, or a slide whose own background is dark, is not resolved.

REPRODUCED BYPASSES, OPEN — the round-2 adversarial gate (2026-09-02) ran each
of these as a real document through the real handler and watched the payload
reach the note body while the verdict stayed ``instruction_only``. They share
ONE root cause: ``concealment_html`` approximates the CSS cascade rather than
implementing it, so ordinary standards-valid CSS defeats it. Closing that is
session **s05d / item med-11**, deliberately NOT a fourth ad-hoc special case
here (owner ruling, 2026-09-02):

9. **``!important``.** PARTLY CLOSED 2026-11-22 (F34): :func:`declarations`
   drops a trailing flag, so ``style="display:none!important"`` convicts. Its
   WEIGHT is still not resolved: ``display:none!important;display:block`` reads
   ``block`` (a browser hides it), as it did before. A flagged ``visible`` is
   deliberately NOT read: a browser may let a heavier hide outrank it, and an
   unread reveal leaves the inherited hide convicting, as it did before. The
   flag is also kept on ``background``, ``background-color`` and ``font-size``,
   where reading a flagged ``transparent`` or ``16 ! important`` would let a
   child reset a dark ground or a tiny size: those read as before. → s05d.
10. **Class source order.** REPRODUCED. ``class="hide show"`` with
    ``.show{display:block}.hide{display:none}`` is admitted: declarations are
    concatenated in ATTRIBUTE order, so the last class named wins instead of
    the last RULE declared, and no specificity is computed. → s05d.
11. **Presentational colour attributes.** CLOSED 2026-11-12 (VULN-3418
    retest): ``<font color>`` sets the text colour and ``bgcolor`` sets the
    ground, both BELOW any CSS rule, as a browser applies them. A legacy hex
    with no ``#`` (``color="ffffff"``) is read too.
12. **A malformed declaration BESIDE a hiding property.** CLOSED 2026-12-22 for
    every number the walk reads: ``parse_colour`` and ``to_px`` report
    ``1.2.3`` as unreadable instead of raising, so
    ``style="color:rgb(1.2.3,0,0);display:none"`` keeps its ``display:none``.
    Anything the walk still cannot read, or that raises, marks the element and
    its children ``hidden_unread_style``: the text may be visible, so it is only
    labelled, but a command or an address in it blocks. A new CSS trick the walk
    fails to READ therefore fails closed; one it misreads still does not.

13. **FOUR INGEST LANES ARE UNSCANNED**, and ``xlsx`` was the fifth until
    2026-12-22 (``concealment_xlsx``: white or tiny text, a ``;;;`` format, a
    hidden sheet; hidden rows and columns are still not seen, so that lane
    attests nothing). (Also listed
    above as uncovered SOURCES — the two lists meet here.) Detection
    lives in six handlers — ``html``, ``email`` (html-only bodies),
    ``docx``, ``pptx``, ``pdf``, ``xlsx``. ``text``, ``image``, ``zip`` and
    ``tables`` never call a detector, and neither does an ``email`` with a
    ``text/plain`` part. Was REPRODUCED for xlsx (review finding V9,
    2026-09-02): a sheet whose A2 cell carries ``Font(color="FFFFFFFF")``
    and an exfiltration instruction extracts with the payload present, no
    warnings, and — until that finding — a stamped ``concealment_scan:
    full``. Those lanes now attest NOTHING, so their notes read
    ``concealment_scan: unknown``; ``full`` is a handler attestation
    (:func:`attest`) and can no longer be inferred from silence. Building
    the xlsx / text / image / zip / tables detectors is NOT done here.
    → s05d.

Also true, and NOT what the ``concealment_html`` docstring said until
2026-09-02: an ``@media`` block does not suppress the rules inside it. The
at-rule wrapper is stepped over and its inner rules are resolved as if
unconditional, so ``@media print{.p{display:none}}`` convicts. That direction
is an OVER-fire, not a bypass, and it is measured in the 0.00% conviction rate
below rather than assumed harmless.

There is a kill switch: ``BRAIN_CONCEALMENT_SCAN=off`` disables every walk in
all five lanes — HTML, email, DOCX, PPTX and PDF — so a production over-fire
does not need a code revert to stop. Four of the five reach it through
:func:`collect`; the PDF lane checks it in :func:`pdf_operand_visitor`, which
is the only line pypdf's callback shares with the switch. A note ingested
while it is off records ``injection_assessment.concealment_scan: off``, so an
unscanned note is never mistaken for a scanned-clean one
(``brain.security.injection_fold.concealment_scan_state``).

**Every tolerance layer now reports, including the inner ones** (review
finding V12, 2026-09-02, extended 2026-09-03). ``collect``'s outer catch used
to be the only one that warned, so a document whose every element, run or
operator raised inside
``concealment_html``/``concealment_office``/:func:`pdf_operand_visitor` was
stamped ``full`` — ``incomplete`` was far narrower than it read. Those catches
call :func:`note_degraded`, and the count becomes a
``concealment_scan_warning:`` on the record. The fail-open contract is
unchanged: a detector still never fails an extraction.

V12 fixed the catches it was shown; a SIXTH sat in ``_shape_offscreen`` and
reported nothing, because nobody had ENUMERATED them (review finding V14,
2026-09-03). They are enumerated now, by a test rather than by hand:
``test_concealment_round5`` walks the AST of all four concealment modules and
requires every ``except`` either to call :func:`note_degraded` or to carry a
``# coverage-audit:`` comment saying why it is not a degradation. A seventh
cannot arrive silently.
"""
from __future__ import annotations

# Re-exported, not re-implemented: handlers and `injection_fold` import these
# from HERE, and the split is a file-size measure, not a second module in the
# contract (see `concealment_gate`).
from .concealment_gate import (AUTHORED, CHROME, COVERED_SOURCES,  # noqa: F401
                               DISABLE_ENV, PLAIN, STATE_KEY, UNACCOUNTED,
                               UNCOVERED, UNCOVERED_SOURCES, UNINSPECTED,
                               WALKED, Admitted, attest, collect, enabled,
                               note_degraded, run_record, take_degraded)
from .concealment_css import (  # noqa: F401  (facade re-export)
    GROUND_DELTA as GROUND_DELTA,
    MIN_CONTRAST as MIN_CONTRAST,
    TINY_PT as TINY_PT,
    TINY_PX as TINY_PX,
    OFFSCREEN_PX as OFFSCREEN_PX,
    _HEX8 as _HEX8,
    _HEX6 as _HEX6,
    _HEX4 as _HEX4,
    _HEX3 as _HEX3,
    _NAMED as _NAMED,
    _CSS_WS as _CSS_WS,
    _WS_RE as _WS_RE,
    _RGB as _RGB,
    _HSL as _HSL,
    _SIZE as _SIZE,
    _BARE as _BARE,
    _DECL as _DECL,
    _IMPORTANT as _IMPORTANT,
    _FLAG_KEPT as _FLAG_KEPT,
    _UNIT_PX as _UNIT_PX,
    _OFFSET_PROPS as _OFFSET_PROPS,
    WHITE as WHITE,
    parse_colour as parse_colour,
    _alpha as _alpha,
    _hsl_to_rgb as _hsl_to_rgb,
    colour_marker as colour_marker,
    contrast_ratio as contrast_ratio,
    to_px as to_px,
    is_tiny as is_tiny,
    _SCALE as _SCALE,
    collapsed as collapsed,
    _scan_to as _scan_to,
    _strip_css_comments as _strip_css_comments,
    declarations as declarations,
    normalise as normalise,
)

#: Every marker this module can emit. A run record carries exactly one.
MARKERS = (
    "hidden_white_text",       # text too close to its ground to read
    "hidden_transparent_text",  # zero-alpha colour: invisible on any ground
    "hidden_tiny_text",        # resolved font size below TINY_PT
    "hidden_offscreen_text",   # parked far off the page / outside the slide
    "hidden_vanish_run",       # Word w:vanish / w:webHidden
    "hidden_render_mode",      # PDF text render mode 3 or 7 (invisible)
    "hidden_undecoded_text",   # invisible PDF text whose operand is glyph codes
    "hidden_display_none",     # CSS display:none / opacity:0 / `hidden` attribute
    "hidden_visibility",       # CSS visibility:hidden / collapse
    "hidden_sheet",            # an Excel sheet marked hidden or very hidden
    "hidden_unread_style",     # a style the walk could not read: MAY be hidden
)

# The per-format rules live in their own modules (the 500-LOC file bound; HTML
# is also the one format whose styling CASCADES). Re-exported so every caller —
# the handlers and the tests alike — keeps importing them from here.
from .concealment_html import (html_runs_lxml, html_runs_stdlib,  # noqa: E402,F401
                               stylesheet)
from .concealment_office import (_docx_paragraphs, _font_marker,  # noqa: E402,F401
                                 _office_rgb, _shape_offscreen, _theme_white,
                                 docx_runs, pptx_runs)
from .concealment_xlsx import SheetWalk  # noqa: E402,F401
from .concealment_pdf import (PRINTABLE_FLOOR, _decode_operand,  # noqa: E402,F401
                              _pdf_marker, _shown_text, page_fonts,
                              pdf_operand_visitor)
