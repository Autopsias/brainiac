"""The mechanical quarantine remedy table, below both of its readers.

``maintenance_retention`` words its quarantine findings with it and ``remediation``
derives its mechanical reasons from its keys (REG-01). It used to live in
``maintenance_retention``, so the remediation registry imported a maintenance
module; once both become packages (ADR-0016) that import starts a cycle
(``brain.remediation`` -> ``brain.maintenance`` -> ... -> ``brain.remediation``).
Plain data, no imports. ``maintenance_retention._QUARANTINE_REMEDY`` is the same
object, re-exported.
"""

#: Quarantine reasons whose fix is an operator action on THIS host rather than
#: a judgement call about the file. Each maps to the exact remedy.
#:
#: `remediation.MECHANICAL_QUARANTINE_REASONS` READS these keys (REG-01), so a
#: reason added here also becomes an `extract_retry` AUTO-retry rather than an
#: owner question. That is deliberate — this dict is where "mechanical" is
#: decided — but it means a SECURITY refusal (`symlink_rejected`,
#: `zip_bomb_suspected`) or a naming COLLISION belongs in neither: retrying
#: those is a loop that cannot converge.
_QUARANTINE_REMEDY = {
    "pdf_no_text_layer":
        "this PDF is a SCAN. Install the local OCR engine "
        "(`brew install tesseract tesseract-lang` + `pip install pytesseract` "
        "into the engine's venv), then move the file back to `inbox/` and run "
        "`brain sync` — the ingest OCRs scanned pages once OCR is available. "
        "This needs Python 3.11 or later",
    "empty_or_low_text_density":
        "extraction returned almost no text. Check the file opens, then move it "
        "back to `inbox/` and run `brain sync`",
    "pdf_encrypted":
        "the PDF is password-protected. Save an unlocked copy into `inbox/`",
}
