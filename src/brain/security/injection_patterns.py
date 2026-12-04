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
