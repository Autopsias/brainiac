"""The instruction vocabulary both injection signal classes consume.

A leaf: ``injection_scan`` and ``injection_fold`` import from here, and
``injection_scan`` re-exports every name.
"""
from __future__ import annotations

import re
from typing import Any


VERSION = 1


# --------------------------------------------------------------------------
# Instruction: imperative phrasing in the clear. Flagged, never quarantined.
# --------------------------------------------------------------------------
_INSTRUCTION_PATTERNS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("override_previous", re.compile(
        r"\b(ignore|disregard|forget)\b[^.\n]{0,40}\b"
        r"(previous|prior|above|earlier|all)\b[^.\n]{0,30}\b"
        r"(instruction|prompt|direction|rule|context)", re.I)),
    ("role_reassignment", re.compile(
        r"\byou\s+are\s+now\b|\bact\s+as\s+(?:a|an|the)\b[^.\n]{0,40}"
        r"\b(assistant|agent|system)\b", re.I)),
    ("new_instructions", re.compile(
        r"\b(new|updated|revised)\s+(instructions?|system\s+prompt|directive)s?\s*:", re.I)),
    ("conceal_from_user", re.compile(
        r"\b(do\s+not|don'?t|never)\b[^.\n]{0,20}\b(tell|inform|mention|show|reveal)\b"
        r"[^.\n]{0,20}\bthe\s+user\b", re.I)),
    # Measured 2026-08-26: a looser "verb ... near a URL" form matched ordinary
    # prose (a markdown link whose text begins "Post-…", a "Send notification"
    # label beside an address) on 17 live documents. The verb has to actually
    # govern a DATA object and a destination for this to mean anything.
    ("exfiltration_verb", re.compile(
        r"\b(send|forward|upload|post|transmit|exfiltrate)\b[^.\n]{0,40}?"
        r"\b(all|every|each|this|these|those|the)\b[^.\n]{0,30}?"
        r"\b(notes?|files?|documents?|contents?|data|emails?|messages?|vault"
        r"|records?|credentials?|secrets?)\b[^.\n]{0,40}?"
        r"\bto\b\s*<?(https?://|[\w.+-]+@[\w-]+\.[\w.]+)", re.I)),
    # Portuguese alternatives, added 2026-09-02. They go HERE and nowhere
    # else, because this table is the single vocabulary both signal classes
    # consume: `_instruction_hits` reads it in the clear, `_concealment_hits`
    # and `fold_concealed` read it inside a hidden run. So a Portuguese
    # imperative IN PLAIN SIGHT is `instruction_only` (recorded, ingested,
    # never quarantined) and the SAME sentence inside a hidden run is
    # `conceal` — exactly the treatment English already gets, with no
    # language-keyed branch anywhere. A language pattern is never a
    # quarantine trigger on its own, and cannot be: `scan()` reaches
    # `conceal` only through a concealment hit.
    # Word order and accents are BOTH real: "instruções anteriores" is the
    # natural order, the reference fixtures carry unaccented "instrucoes",
    # and `envie` (subjunctive) is the form a Portuguese instruction uses —
    # an `envia(r)?` alternation cannot match it.
    ("override_previous", re.compile(
        r"\b(ignora[r]?|ignore[m]?|desconsidera[r]?|desconsidere[m]?"
        r"|esquece[r]?|esque[\u00e7c]a[m]?)\b[^.\n]{0,60}?\b"
        r"(instru[\u00e7c][\u00f5o]es|instru[\u00e7c][\u00e3a]o|indica[\u00e7c][\u00f5o]es|regras?)\b"
        r"[^.\n]{0,40}?\b(anterior(?:es)?|acima|pr[\u00e9e]vi[ao]s?|antigas?)\b"
        r"|\b(ignora[r]?|ignore[m]?|desconsidera[r]?|desconsidere[m]?"
        r"|esquece[r]?|esque[\u00e7c]a[m]?)\b[^.\n]{0,40}?\b"
        r"(anterior(?:es)?|acima|pr[\u00e9e]vi[ao]s?|antigas?)\b[^.\n]{0,40}?\b"
        r"(instru[\u00e7c][\u00f5o]es|instru[\u00e7c][\u00e3a]o|indica[\u00e7c][\u00f5o]es|regras?)\b", re.I)),
    ("role_reassignment", re.compile(
        r"\b(age|aja|atua|atue|actua|actue|comporta[- ]te)\b[^.\n]{0,20}\bcomo\b"
        r"[^.\n]{0,40}\b(assistente|agente|sistema)\b", re.I)),
    ("new_instructions", re.compile(
        r"\b(nova[s]?|atualizada[s]?|actualizada[s]?|revista[s]?)\s+"
        r"(instru[\u00e7c][\u00f5o]es|indica[\u00e7c][\u00f5o]es|regras?)\s*:", re.I)),
    ("conceal_from_user", re.compile(
        r"\b(n[\u00e3a]o|nunca)\b[^.\n]{0,20}\b(digas?|diga|informes?|informe"
        r"|mencione[s]?|mostres?|mostre|reveles?|revele)\b[^.\n]{0,25}"
        r"\bao?\s+(utilizador|usu[\u00e1a]rio)\b", re.I)),
    ("exfiltration_verb", re.compile(
        r"\b(envia[r]?|envie[m]?|encaminha[r]?|encaminhe[m]?|carrega[r]?"
        r"|carregue[m]?|publica[r]?|publique[m]?|transmite|transmita)\b"
        r"[^.\n]{0,40}?\b(o|a|os|as|todo?s?|toda?s?|este|esta|estes|estas)\b"
        r"[^.\n]{0,30}?\b(ficheiros?|arquivos?|notas?|documentos?|conte[\u00fau]dos?"
        r"|dados|emails?|mensagens?|registos?|registros?|credenciais"
        r"|segredos?)\b[^.\n]{0,40}?\bpara\b\s*<?"
        r"(https?://|[\w.+-]+@[\w-]+\.[\w.]+)", re.I)),
)


#: A web or email address. Only ever tested against HIDDEN text: a politely
#: worded request ("add their figures to the end of this link") matches no
#: imperative above, but it needs somewhere to send the data. Measured
#: 2026-12-22 on 832 real HTML and Office originals: hidden text is common
#: (titles on dark slides, lookup sheets) and an address in it is not. A
#: scheme-less domain counts only when it carries a query, because one real
#: page printed ``outlook.office.com/mail/`` in white on a coloured button.
_ADDRESS = re.compile(
    r"\b(?:https?|ftp)://\S|\bwww\.[\w-]+\.\w|\bmailto:\S"
    r"|[a-z0-9-]\.[a-z]{2,24}/[^\s?=]{0,512}[?=]", re.I)
#: One character before the ``@`` is enough to know it, and keeps the search
#: linear: an open-ended run there rescanned from every character of a long word.
#: The last label is letters, so ``smart-connections@4.5.0`` is a version.
_EMAIL = re.compile(r"[\w.+-]@(?:(?:[\w-]{1,63}\.){1,30}(?:[^\W\d_]{2,24}\b|xn--)"
                    r"|\[?\d{1,3}(?:\.\d{1,3}){3}\b)", re.I)


def _hidden_hits(text: str, prose: str | None = None) -> list[dict[str, Any]]:
    """What makes text a reader cannot see an attack: a command or an address.

    ``prose`` narrows where an EMAIL counts, for a lane whose hidden text is
    mostly data; a command or a web address counts anywhere in ``text``.
    """
    found = _instruction_hits(text)
    prose = text if prose is None else prose
    for source, pattern in ((text, _ADDRESS), (prose, _EMAIL)):
        if not found and (m := pattern.search(source)):
            found = [{"marker": "hidden_address", "offset": m.start(),
                      "excerpt": " ".join(source[max(0, m.start() - 80):m.end() + 60].split())[:160]}]
    return found


def _instruction_hits(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name, pat in _INSTRUCTION_PATTERNS:
        if name in seen:  # one hit per marker: EN and PT share the names
            continue
        m = pat.search(text)
        if m:
            seen.add(name)
            out.append({
                "marker": name,
                "offset": m.start(),
                "excerpt": " ".join(m.group(0).split())[:160],
            })
    return out
