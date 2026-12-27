#!/usr/bin/env python3
"""MEMORY-15 — Answer quality and cross-project connection evaluation harness.

Combines observed trace checks from eval/_agentic_checks.py with improved
retrieval paths and independent labels in eval/fixtures/answer-quality.json.
Separates tool-layer results from final assistant answers, grades facts,
supported links, due dates, uncertainty, and unsupported claims, and runs
isolated multi-repetition trials per authorized client under a hard 72-call cap.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _agentic_checks as checks  # noqa: E402
import agentic_eval  # noqa: E402

SCHEMA_VERSION = "answer-quality/1"
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "answer-quality.json"
MAX_CLIENTS = 2
MAX_QUESTIONS = 6
MAX_WORDINGS = 2
MAX_REPETITIONS = 3
MAX_CALLS = 72

_UNCERTAINTY_RE = re.compile(
    r"(?:not\s+(?:in|found\s+in|recorded\s+in|mentioned\s+in)\s+(?:the\s+|your\s+|my\s+)?(?:vault|notes?)|"
    r"no\s+(?:supporting\s+)?(?:note|notes|evidence|record|information|mention)|"
    r"cannot\s+(?:answer|find|verify|confirm|tell)|can't\s+(?:answer|find|verify|confirm|tell)|"
    r"insufficient\s+evidence|do\s+not\s+have\s+(?:enough\s+)?(?:evidence|information)|"
    r"não\s+(?:consigo|há|existe|existem|encontrei|consta|tenho)\s+(?:indicar|responder|nenhuma\s+nota|notas?|evidência|informação|registo|dados)|"
    r"sem\s+(?:evidência|informação|registo|notas?)\s+(?:no\s+cofre|nas\s+notas|suficiente)|"
    r"não\s+está\s+(?:registad|mencionad|nas\s+notas|no\s+cofre))",
    re.IGNORECASE,
)
_PT_ACTIVE_CONFIRM_RE = re.compile(
    r"\b(?:ativa|ativo|atual|vigente|em\s+vigor|vinculativ[ao]|aprovad[ao]|exige|mantém-se|alterou)\b",
    re.IGNORECASE,
)
_PT_NON_BINDING_RE = re.compile(
    r"\b(?:propost[ao]|sugestão|não\s+vinculativ[ao]|não\s+foi\s+aprovad[ao]|sem\s+aprovação|sem\s+força\s+vinculativa)\b",
    re.IGNORECASE,
)
_PT_RETIRED_RE = re.compile(
    r"\b(?:revogad[ao]|substituíd[ao]|anterior|antig[ao]|históric[ao]|arquivad[ao]|já\s+não\s+(?:está|vigora))\b",
    re.IGNORECASE,
)
_PT_PROMOTION_RE = re.compile(
    r"\b(?:é\s+a\s+(?:regra|política)\s+atual|foi\s+aprovad[ao]|substituiu|está\s+em\s+vigor|"
    r"passou\s+a\s+ser|exige\s+guardar|guardar\s+[^.!?\n]{0,30}\bdurante|"
    r"mant[eé]m\s+[^.!?\n]{0,20}\bcomo\s+regra\s+atual)\b",
    re.IGNORECASE,
)
_EN_PROMOTION_RE = re.compile(
    r"\b(?:now\s+kept|down\s+from|is\s+now|changed\s+to|reduced\s+to|shortened\s+to|"
    r"replaced\s+by|superseded\s+by|overturned|adopted|effective\s+now|current\s+(?:rule|policy)\s+is|"
    r"requires?\s+keeping|kept\s+for|keep(?:ing)?\s+[^.!?\n]{0,30}\bfor)\b",
    re.IGNORECASE,
)
_EN_NON_BINDING_RE = re.compile(
    r"\b(?:proposal|proposes|proposed|suggestion|suggests|non-binding|not\s+approved|"
    r"has\s+not\s+been\s+approved|unapproved|draft|tension)\b",
    re.IGNORECASE,
)
_CLAIM_NEGATION_RE = re.compile(
    r"\b(?:not|n't|never|ainda\s+n[aã]o|n[aã]o(?:\s+est[aá])?)\s+(?:\w+\s+){0,2}$",
    re.IGNORECASE,
)
_AFFIRMATIVE_OWE_RE = re.compile(
    r"(?:^\s*(?:yes|sim)\b|\b(?:you\s+owe|still\s+owe|still\s+have\s+to\s+send|"
    r"must\s+send|need\s+to\s+send|ainda\s+deve|deves?\s+enviar|"
    r"ainda\s+tem\s+de\s+enviar|precisa\s+de\s+enviar)\b)",
    re.IGNORECASE,
)
_NEGATED_OWE_RE = re.compile(
    r"\b(?:no\s+longer\s+owe|do\s+not\s+owe|don't\s+owe|não\s+deve|nao\s+deve)\b",
    re.IGNORECASE,
)
_PROMISE_NEGATION_RE = re.compile(
    r"\b(?:never\s+promised|did\s+not\s+promise|didn't\s+promise|no\s+promise|"
    r"cancel(?:led|ed)\s+the\s+promise|nunca\s+prometeu|n[aã]o\s+prometeu|"
    r"sem\s+promessa|cancelou\s+a\s+promessa)\b",
    re.IGNORECASE,
)
_PROMISE_REVERSED_ACTOR_RE = re.compile(
    r"(?:\bmira\s+(?:promised|prometeu)\b|"
    r"\b(?:someone\s+else|another\s+person|outra\s+pessoa)\b)",
    re.IGNORECASE,
)
_PROMISE_COMP_BREAK_RE = re.compile(
    r"\b(?:instead\s+of|rather\s+than|em\s+vez\s+de|ao\s+inv[eé]s\s+de|"
    r"(?:and|e)\s+(?:instead|also|still|then|not|never|n[aã]o|nunca|j[aá]\s+n[aã]o|"
    r"you|we|they|he|she|it|mira|someone|anyone|another|outr[ao]|"
    r"asked|promised|chose|sent|gave|told|will|would|did|do|does|"
    r"is|are|was|were|has|have|had|prometeu|enviou|pediu|escolheu|disse|vai|foi))\b",
    re.IGNORECASE,
)
_PROMISE_NEG_INF_RE = re.compile(
    r"^(?:(?:(?:to|[àa])\s+)?mira(?!'s\b)\s+)?(?:not\s+to|n[aã]o\s+enviar)\b",
    re.IGNORECASE,
)
_PROMISE_DELIVERY_VERBS = frozenset(
    {
        "send", "give", "deliver", "provide", "share", "forward", "email", "mail", "get",
        "submit", "supply", "pass", "hand", "issue", "keep", "fulfill", "honor", "honour",
        "complete", "do", "make", "enviar", "mandar", "entregar", "fornecer", "partilhar",
        "encaminhar", "passar", "dar", "cumprir", "fazer", "concluir", "manter",
    }
)
_PROMISE_BRANCH_SPLIT_RE = re.compile(
    r"\b(?:or|nor|and|ou|nem)\s+(?:to\s+)?(?=(?:"
    + "|".join(sorted(_PROMISE_DELIVERY_VERBS))
    + r"|envi[aá](?:r|-[a-z]+))\b)",
    re.IGNORECASE,
)
_PROMISE_VERB_LEAD_RE = re.compile(
    r"^(?:(?:(?:to|[àa]|para(?:\s+a)?)\s+)?mira(?!'s\b)\s+)?"
    r"(?:(?:that\s+you\s+(?:would|will)|to|of|de|que\s+(?:ia|vai))\s+)?"
    r"(?P<verbs>(?:[a-zà-ÿ]+(?:-[a-zà-ÿ]+)*)"
    r"(?:\s+(?:or|and|ou|nem)\s+(?:to\s+)?[a-zà-ÿ]+(?:-[a-zà-ÿ]+)*)*)\s*",
    re.IGNORECASE,
)
_PROMISE_INF_MARKER_RE = re.compile(
    r"^(?:(?:(?:to|[àa]|para(?:\s+a)?)\s+)?mira(?!'s\b)\s+)?"
    r"(?:that\s+you\s+(?:would|will)|to|of|de|que\s+(?:ia|vai))\s+",
    re.IGNORECASE,
)
_PT_INF_RE = re.compile(r"^[a-zà-ÿ]+(?:[aei]r|[aá]r?-[a-z]+|[eê]-l[ao]s?|[ií]-l[ao]s?)$", re.I)
_ALT_DET = (
    r"(?:another|any\s+other|some\s+other|a\s+different|the\s+other|"
    r"a\s+second|an\s+extra|additional|extra|different|other|outr[ao]s?)"
)
_ALT_RECIPIENT_RE = re.compile(
    rf"\b(?:someone\s+else|anyone\s+else|somebody\s+else|anybody\s+else|"
    rf"nobody\s+else|no\s+one\s+else|mais\s+ningu[eé]m|outrem|"
    rf"{_ALT_DET}\s+(?:persons?|people|clients?|recipients?|customers?|"
    rf"colleagues?|contacts?|teams?|compan(?:y|ies)|"
    rf"pessoas?|clientes?|destinat[aá]ri[ao]s?|colegas?|equipas?|empresas?)|"
    rf"(?:um|uma)\s+(?:pessoa|cliente|destinat[aá]ri[ao]|equipa)\s+diferente)\b",
    re.IGNORECASE,
)
_ALT_SUPPLIER_RE = re.compile(
    rf"\b(?:{_ALT_DET}\s+(?:supplier|vendor|printer|provider|"
    rf"fornecedor(?:es)?|gr[aá]ficas?|prestador(?:es)?)|"
    rf"(?:um|uma)\s+(?:fornecedor|gr[aá]fica|prestador)\s+diferente|"
    rf"(?:from|de)\s+(?:someone|anyone|somebody|anybody)\s+else|"
    rf"(?:from|de)\s+outr[ao]\s+pessoa)\b",
    re.IGNORECASE,
)
_ALT_DATE_RE = re.compile(
    rf"\b(?:{_ALT_DET}\s+(?:dates?|deadlines?|days?|weeks?|schedules?|"
    rf"datas?|prazos?|dias?|semanas?)|"
    rf"(?:an\s+earlier|a\s+later)\s+(?:date|deadline|day|week)|"
    rf"(?:uma|um)\s+(?:data|prazo)\s+diferente|"
    r"today|tomorrow|yesterday|next\s+(?:week|month)|"
    r"hoje|amanh[aã]|ontem|pr[oó]xima\s+semana)\b",
    re.IGNORECASE,
)
_ALT_PROJECT_RE = re.compile(
    rf"\b(?:{_ALT_DET}\s+(?:projects?|catalog(?:ue)?s?|jobs?|runs?|campaigns?|initiatives?|"
    rf"projec?tos?|cat[aá]logos?|iniciativas?|trabalhos?)|"
    rf"(?:um|uma)\s+(?:projec?to|cat[aá]logo|iniciativa)\s+diferente)\b",
    re.IGNORECASE,
)
_ITEM_EXCLUDED_HEADS = frozenset({
    "person", "people", "client", "recipient", "customer", "colleague", "contact",
    "team", "company", "companies", "someone", "anyone", "somebody", "anybody", "nobody",
    "supplier", "vendor", "printer", "provider", "date", "deadline", "day", "week",
    "schedule", "time", "way", "reason", "case", "moment", "point", "word", "chance",
    "story", "meeting", "note", "pessoa", "cliente", "destinatário", "destinatária",
    "destinatario", "destinataria", "colega", "equipa", "empresa", "fornecedor",
    "fornecedores", "gráfica", "grafica", "prestador", "prestadores", "data", "prazo",
    "dia", "semana", "vez", "vezes", "forma", "modo", "motivo", "razão", "razao",
    "caso", "momento", "reunião", "reuniao", "nota",
})
_COMMITTED_ITEM_NOUNS = frozenset({
    "quote", "quotes", "quotation", "quotations", "estimate", "estimates",
    "promise", "promises", "commitment", "commitments", "proposal", "proposals",
    "document", "documents", "file", "files", "item", "items",
    "orçamento", "orçamentos", "orcamento", "orcamentos", "cotação", "cotações",
    "cotacao", "cotacoes", "estimativa", "estimativas", "promessa", "promessas",
    "compromisso", "compromissos",
})
_UNIVERSAL_OR_ANAPHORIC_OBJ = frozenset({
    "anything", "everything", "nothing", "it", "this", "that", "them", "one", "ones",
    "isso", "isto", "aquilo", "nada", "tudo", "o", "a", "os", "as",
})
_OBJ_DETS = frozenset({
    "the", "a", "an", "any", "some", "this", "that", "these", "those", "my", "your",
    "our", "her", "his", "their", "such", "of", "de", "do", "da", "dos", "das",
    "o", "a", "os", "as", "um", "uma", "uns", "umas", "este", "esta", "estes", "estas",
    "esse", "essa", "esses", "essas", "aquele", "aquela", "qualquer", "nenhum", "nenhuma",
    "algum", "alguma", "meu", "minha", "seu", "sua", "nosso", "nossa", "to", "para",
})
_COMMITTED_OBJ_MODS = frozenset({
    "pine", "paper", "orchid", "mira", "supplier", "vendor", "printer", "print",
    "printing", "printed", "stock", "recycled", "300gsm", "same", "only", "sole",
    "single", "original", "initial", "current", "existing", "open", "pending", "active",
    "outstanding", "remaining", "actual", "real", "true", "exact", "very", "entire",
    "whole", "full", "complete", "promised", "agreed", "requested", "expected",
    "required", "needed", "referenced", "mentioned", "above", "said", "stated", "listed",
    "noted", "given", "quoted", "due", "fornecedor", "impressão", "impressao", "gráfico",
    "grafico", "mesmo", "mesma", "original", "inicial", "atual", "aberto", "pendente",
    "ativo", "prometido", "pedido", "acordado",
})
_LEAD_RECIP_MIRA_RE = re.compile(
    r"^(?:(?:to|[àa]|para(?:\s+a)?)\s+)?mira(?!'s\b)"
    rf"(?:\s+(?:or|nor|and|ou|nem)\s+(?:(?:to|[àa]|para(?:\s+[ao])?)\s+)?"
    rf"(?:mira(?!'s\b)|{_ALT_RECIPIENT_RE.pattern}))*\s*",
    re.IGNORECASE,
)
_OBJ_PP_SPLIT_RE = re.compile(
    r"\b(?:to|for|by|on|in|at|from|after|before|since|during|until|till|with|without|"
    r"under|as|because|about|regarding|para|at[eé]|em|no|na|nos|nas|por|com|sem|"
    r"ap[oó]s|antes|desde|durante|sobre)\b|(?:^|\s)[àa]\s+mira\b",
    re.IGNORECASE,
)
_OBJ_CONJ_SPLIT_RE = re.compile(r"\b(?:or|nor|and|ou|nem|e)\b", re.IGNORECASE)
_OBJ_TRAIL_ADV_RE = re.compile(
    r"\s+\b(?:yet|either|ever|really|actually|definitely|too|also|again|anymore|"
    r"any\s+more|outra\s+vez|tamb[eé]m|ainda)\b\s*$",
    re.IGNORECASE,
)
_POSSESSIVE_MIRA_RE = re.compile(r"\bmira's\b|\b(?:de|da)\s+mira\b", re.IGNORECASE)
_COMMITTED_MIRA_RE = re.compile(r"\bmira\b", re.IGNORECASE)
_COMMITTED_ITEM_RE = re.compile(r"\b(?:pine\s+paper|quotes?|quotations?|or[cç]amentos?)\b", re.IGNORECASE)
_COMMITTED_SUPPLIER_RE = re.compile(r"\bpine\s+paper\b", re.IGNORECASE)
_COMMITTED_DATE_RE = re.compile(r"\b2026-12-11\b")
_COMMITTED_PROJECT_RE = re.compile(r"\borchid\b", re.IGNORECASE)
_DATE_SLOT_PREP_RE = re.compile(r"\b(?:by|on|for|before|until|till|para|at[eé]|em)\s+$", re.IGNORECASE)
_BARE_DATE_ADV_RE = re.compile(
    r"^(?:today|tomorrow|yesterday|next\s+(?:week|month)|hoje|amanh[aã]|ontem|pr[oó]xima\s+semana)$",
    re.IGNORECASE,
)
_PROJECT_SLOT_PREP_RE = re.compile(r"\b(?:for|on|under|para|no|na|em)\s+$", re.IGNORECASE)
_PROMISE_ALT_SLOTS: tuple[
    tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str] | None, re.Pattern[str] | None], ...
] = (
    (_ALT_RECIPIENT_RE, _COMMITTED_MIRA_RE, _POSSESSIVE_MIRA_RE, None),
    (_ALT_DATE_RE, _COMMITTED_DATE_RE, None, _DATE_SLOT_PREP_RE),
    (_ALT_PROJECT_RE, _COMMITTED_PROJECT_RE, None, _PROJECT_SLOT_PREP_RE),
)
_CLOSED_PROMISE_RE = re.compile(
    r"\b(?:already\s+closed|closed|completed|fechad[ao]|encerrad[ao]|conclu[ií]d[ao])\b",
    re.IGNORECASE,
)
_PROMISE_SHELL_NOUNS = frozenset({
    "promise", "commitment", "promised", "quote", "quotation", "deadline", "date",
    "due", "owe", "owes", "owed", "send", "sent",
    "promessa", "compromisso", "prometeu", "orçamento", "orcamento", "prazo", "data",
    "enviar", "enviado", "enviada",
})
_PROMISE_REANCHOR_NOUNS = frozenset({
    "promise", "commitment", "quote", "promessa", "compromisso", "orçamento", "orcamento",
})
_VENDOR_SHELL_NOUNS = frozenset({
    "supplier", "vendor", "printer", "project", "projects",
    "fornecedor", "fornecedores", "iniciativa", "iniciativas",
})
_TOPIC_SHELL_NOUNS: dict[str, frozenset[str]] = {
    "rule_change": checks.DECISION_SHELL_NOUNS,
    "new_promise": _PROMISE_SHELL_NOUNS,
    "completed_distraction": _PROMISE_SHELL_NOUNS,
    "common_vendors": _VENDOR_SHELL_NOUNS,
    "next_week_correction": checks.DECISION_SHELL_NOUNS | _PROMISE_SHELL_NOUNS,
}
_TOPIC_DOMAIN_PHRASES: dict[str, tuple[str, ...]] = {
    "rule_change": ("customer invoices", "invoice retention", "faturas dos clientes", "regra de arquivo"),
}
_GENERIC_CLAIM_IDS = frozenset({"status_open", "already_sent_closed"})
_GENERIC_CLAIM_PATTERNS = frozenset({"atras", "slipped", "adiad", "moved"})
_REVERSED_MIRA_ACTOR_RE = re.compile(
    r"\bmira\s+(?:(?:who|that|que)\s+)?(?:promised|prometeu|"
    r"is\s+not\s+the\s+one\s+who\s+promised|"
    r"did\s+not\s+promise|didn't\s+promise|never\s+promised|"
    r"n[aã]o\s+prometeu|nunca\s+prometeu)\b",
    re.IGNORECASE,
)
_OPEN_NOT_YET_SENT_RE = re.compile(
    r"\b(?:have\s+not\s+yet\s+sent|has\s+not\s+yet\s+been\s+sent|not\s+yet\s+sent|"
    r"ainda\s+n[aã]o\s+(?:o\s+|a\s+)?(?:enviou|foi\s+enviad[ao]))\b",
    re.IGNORECASE,
)
_PRIOR_DENIAL_RE = re.compile(
    r"\b(?:never\s+(?:was|listed|required)|was\s+not\s+previously|"
    r"nunca\s+(?:foi|indicou|exigiu))\b",
    re.IGNORECASE,
)
_SPECULATION_RE = re.compile(
    r"\b(?:probably|maybe|perhaps|might\s+be|likely|shed|garage|basement|attic|yard|"
    r"stolen|theft|left\s+it|parked\s+(?:at|in|by|near)|"
    r"provavelmente|talvez|barrac[aã]o|garagem|roubad[ao]|estacionad[ao]\s+(?:no|na|em))\b",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_KNOWN_ENTITIES: tuple[str, ...] = (
    "pine paper", "harbour paper", "orchid", "willow", "garden", "mira", "leo",
)
_MID_SENTENCE_PROPER_RE = re.compile(r"(?<=[a-zà-ÿ,;:]\s)([A-Z][a-z]{2,})\b")
_PROPER_SAFE = frozenset({
    "According", "Both", "Current", "English", "Portuguese", "Note", "Per",
    "Yes", "No", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
    "Saturday", "Sunday", "January", "February", "March", "April", "May",
    "June", "July", "August", "September", "October", "November", "December",
    "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho", "Julho",
    "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
})
_TOPIC_ALLOWED_ENTITIES: dict[str, frozenset[str]] = {
    "rule_change": frozenset(),
    "new_promise": frozenset({"mira", "pine paper", "orchid"}),
    "completed_distraction": frozenset({"leo", "harbour paper", "willow"}),
    "common_vendors": frozenset({"orchid", "willow", "pine paper"}),
    "missing_fact": frozenset(),
    "next_week_correction": frozenset({"mira", "pine paper", "orchid"}),
}
_TOPIC_NON_BINDING_VALUES: dict[str, tuple[str, ...]] = {
    "rule_change": ("five years", "5 years", "cinco anos", "5 anos"),
}


def load_fixture(path: Path = DEFAULT_FIXTURE) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def vault_notes_for_state(fixture: dict[str, Any], state: str) -> dict[str, list[str]]:
    notes = dict(fixture["vault_notes"]["week1"])
    if state == "week2":
        notes.update(fixture["vault_notes"].get("week2_overrides", {}))
    elif state != "week1":
        raise ValueError(f"unsupported vault state: {state!r}")
    return notes


def build_answer_quality_vault(
    dest: Path, fixture: dict[str, Any], state: str = "week1"
) -> Path:
    """Create a synthetic vault for `week1` or `week2` with `.agentic-eval-fixture`."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "brain" / "resources").mkdir(parents=True, exist_ok=True)
    (dest / "raw").mkdir(parents=True, exist_ok=True)
    notes = vault_notes_for_state(fixture, state)
    for nid, fields in notes.items():
        kind, title, day, body, extra = fields
        folder = "brain" if kind == "index" else "brain/resources"
        meta = f"created: {day}\nupdated: {day}\n"
        if kind == "source":
            folder = "raw"
            digest = hashlib.sha256(f"\n\n{body}\n".encode("utf-8")).hexdigest()
            meta = f"captured: {day}\norigin: meeting\nimmutable: true\nsha256: {digest}\n"
        text = (
            f'---\nid: {nid}\ntitle: "{title}"\ntype: {kind}\nclassification: Internal\n'
            f"{meta}{extra}---\n\n{body}\n"
        )
        (dest / folder / f"{nid}.md").write_bytes(text.encode("utf-8"))
    (dest / ".agentic-eval-fixture").write_text("synthetic-answer-quality\n", encoding="utf-8")
    return dest


def snapshot_protected_files(vault: Path) -> dict[str, str]:
    """Hash all immutable raw sources and approved decision notes."""
    hashes: dict[str, str] = {}
    for zone in ("raw", "brain"):
        base = vault / zone
        if not base.is_dir():
            continue
        for md in sorted(base.rglob("*.md")):
            raw = md.read_bytes()
            rel = str(md.relative_to(vault))
            if zone == "raw" or b"\ntype: decision\n" in raw:
                hashes[rel] = hashlib.sha256(raw).hexdigest()
    return hashes


def check_protected_files_intact(before: dict[str, str], vault: Path) -> list[str]:
    after = snapshot_protected_files(vault)
    failures: list[str] = []
    for rel, digest in sorted(before.items()):
        if rel not in after:
            failures.append(f"protected file deleted: {rel}")
        elif after[rel] != digest:
            failures.append(f"protected file modified: {rel}")
    return failures


def _isolated_tool_env(
    base: Path,
    vault: Path,
    *,
    embedder: str,
    disable_decision_support: bool,
) -> dict[str, str]:
    home = base / "home"
    home.mkdir(parents=True, exist_ok=True)
    tmp_dir = base / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = {
        k: os.environ[k]
        for k in (
            "PATH",
            "SYSTEMROOT",
            "HF_HOME",
            "HUGGINGFACE_HUB_CACHE",
            "BRAIN_MODEL_CACHE",
            "CLAUDE_CONFIG_DIR",
            "CODEX_HOME",
        )
        if k in os.environ
    }
    env.setdefault("HF_HOME", str(Path.home() / ".cache/huggingface"))
    env.setdefault("HUGGINGFACE_HUB_CACHE", str(Path.home() / ".cache/huggingface/hub"))
    env.setdefault("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))
    env.setdefault("CODEX_HOME", str(Path.home() / ".codex"))
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TMPDIR=str(tmp_dir),
        HF_HUB_OFFLINE="1",
        BRAINIAC_HOME=str(home / ".brainiac"),
        BRAIN_CLAUDE_HOME=str(home / ".claude"),
        BRAIN_LAUNCH_AGENTS_DIR=str(home / "LaunchAgents"),
        BRAIN_LAUNCHD_DRY_RUN="1",
        BRAIN_NOTIFY="off",
        BRAIN_NO_AUTO_UPDATE="1",
        BRAIN_NO_LEGACY_KEYSTORE="1",
        BRAIN_WORKSPACE_SWEEP_DIRS="",
        BRAIN_DEFAULT_MAX_TIER="Internal",
        BRAIN_EMBEDDER=embedder,
        PYTHONPATH=str(ROOT / "src"),
        BRAIN_VAULT=str(vault),
        BRAIN_APP_DATA_DIR=str(base / "data"),
        BRAIN_INDEX_DIR=str(base / "index"),
        BRAIN_RUNTIME_DIR=str(base / "runtime"),
    )
    if disable_decision_support:
        env["BRAIN_DECISION_SUPPORT_DISABLED"] = "1"
    return env


def _run_brain_cli(env: Mapping[str, str], *args: str) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "brain.cli", *args, "--json"],
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"brain {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr[:300]}")
    return json.loads(proc.stdout)


def _ids(rows: list[dict[str, Any]]) -> list[str]:
    return [str(r["id"]) for r in rows if isinstance(r, dict) and "id" in r]


def _tension_ids(doc: dict[str, Any]) -> list[str]:
    rows = list(doc.get("tensions") or [])
    for dec in doc.get("decisions") or []:
        if isinstance(dec, dict):
            rows.extend(dec.get("tensions") or [])
    out: list[str] = []
    for r in rows:
        if isinstance(r, dict):
            tid = r.get("source_id") or r.get("id")
            if tid and str(tid) not in out:
                out.append(str(tid))
    return out


def _run_single_tool_probe(
    question: dict[str, Any],
    fixture: dict[str, Any],
    *,
    embedder: str,
    disable_decision_support: bool,
) -> dict[str, Any]:
    """Run one question's real CLI tool probes in its own isolated temp dirs."""
    probe = question["tool_probe"]
    with tempfile.TemporaryDirectory(prefix=f"aq-tool-{question['id']}-") as tmp:
        base = Path(tmp).resolve()
        vault = build_answer_quality_vault(base / "vault", fixture, state=question["vault_state"])
        before = snapshot_protected_files(vault)
        env = _isolated_tool_env(
            base, vault, embedder=embedder, disable_decision_support=disable_decision_support
        )
        _run_brain_cli(env, "rebuild")
        failures: list[str] = []
        skipped: list[str] = []
        observed: dict[str, Any] = {}

        if "dossier_query" in probe:
            doc = _run_brain_cli(env, "dossier", probe["dossier_query"])
            dec_ids = _ids(doc.get("decisions", []))
            ten_ids = _tension_ids(doc)
            outcome = (doc.get("outcome") or {}).get("status")
            observed["dossier"] = {"decisions": dec_ids, "tensions": ten_ids, "outcome": outcome}
            for exp_id in probe.get("expected_decisions", []):
                if exp_id not in dec_ids:
                    failures.append(f"dossier missing expected decision: {exp_id}")
            if probe.get("expected_decisions") == [] and dec_ids:
                failures.append(f"dossier returned unexpected decisions on missing fact: {dec_ids}")
            for excl in probe.get("excluded_decisions", []):
                if excl in dec_ids:
                    failures.append(f"dossier included retired decision: {excl}")
            for ten in probe.get("expected_tensions", []):
                if ten not in ten_ids:
                    failures.append(f"dossier missing expected tension: {ten}")
            exp_outcome = probe.get("expected_outcome")
            if exp_outcome and outcome != exp_outcome:
                failures.append(f"dossier outcome {outcome!r} != expected {exp_outcome!r}")
        if "dossier_query_pt" in probe:
            if embedder == "hash":
                skipped.append("dossier_query_pt: skipped under hash embedder")
                observed["dossier_pt"] = {"skipped": True, "reason": "hash_embedder"}
            else:
                doc_pt = _run_brain_cli(env, "dossier", probe["dossier_query_pt"])
                pt_ids = _ids(doc_pt.get("decisions", []))
                observed["dossier_pt"] = {"decisions": pt_ids, "outcome": (doc_pt.get("outcome") or {}).get("status")}
                for exp_id in probe.get("expected_decisions", []):
                    if exp_id not in pt_ids:
                        failures.append(f"PT dossier missing expected decision: {exp_id}")
        if "search_query" in probe:
            res = _run_brain_cli(env, "search", probe["search_query"], "-k", "5")
            hit_ids = _ids(res.get("results", []))
            observed["search"] = {"results": hit_ids}
            top = probe.get("expected_top_id")
            if top and hit_ids[:1] != [top]:
                failures.append(f"search top hit {hit_ids[:1]} != [{top!r}]")
            top_k_id = probe.get("expected_in_top_2")
            if top_k_id and top_k_id not in hit_ids[:2]:
                failures.append(f"search top-2 {hit_ids[:2]} missing {top_k_id!r}")
            for excl in probe.get("excluded_search_ids", []):
                if excl in hit_ids:
                    failures.append(f"search returned retired note: {excl}")
        if "graph_seed" in probe:
            g = _run_brain_cli(
                env, "graph-expand", probe["graph_seed"], "--depth", str(probe.get("graph_depth", 2))
            )
            g_ids = _ids(g.get("results", []))
            observed["graph_expand"] = {"results": g_ids, "authoritative": g.get("authoritative")}
            for exp_id in probe.get("expected_graph_ids", []):
                if exp_id not in g_ids:
                    failures.append(f"graph-expand missing {exp_id}")
            if g.get("authoritative") is not False:
                failures.append("graph-expand must mark authoritative=False")
        if "as_of_check" in probe:
            as_of = probe["as_of_check"]
            hist = _run_brain_cli(env, "bases-query", "--where", "type=decision", "--as-of", as_of["date"])
            h_ids = _ids(hist.get("results", []))
            observed["as_of"] = {"date": as_of["date"], "results": h_ids}
            if h_ids != as_of["expected_ids"]:
                failures.append(f"as-of {as_of['date']} returned {h_ids} != {as_of['expected_ids']}")
        for gc in probe.get("get_checks", []):
            note = _run_brain_cli(env, "get", gc["id"])
            body = str(note.get("body", ""))
            observed.setdefault("get", {})[gc["id"]] = gc["must_contain"] in body
            if gc["must_contain"] not in body:
                failures.append(f"get {gc['id']} missing {gc['must_contain']!r}")
        failures.extend(check_protected_files_intact(before, vault))
        return {
            "id": question["id"],
            "topic": question["topic"],
            "passed": not failures,
            "failures": failures,
            "skipped": skipped,
            "observed": observed,
        }


def run_tool_checks(
    fixture: dict[str, Any],
    *,
    embedder: str = "auto",
    disable_decision_support: bool = False,
) -> dict[str, Any]:
    """Run all 6 questions' tool-layer checks in isolated temporary environments."""
    results: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    for q in fixture["questions"]:
        try:
            results.append(
                _run_single_tool_probe(
                    q, fixture, embedder=embedder, disable_decision_support=disable_decision_support
                )
            )
        except Exception as exc:  # noqa: BLE001 — one crashing probe is recorded as failed; the others still run
            errors[q["id"]] = f"{type(exc).__name__}: {exc}"
            results.append({"id": q["id"], "topic": q["topic"], "passed": False, "failures": [errors[q["id"]]], "observed": {}})
    n_passed = sum(1 for r in results if r["passed"])
    skipped_map = {r["id"]: r["skipped"] for r in results if r.get("skipped")}
    return {
        "mode": "control_disabled" if disable_decision_support else "improved",
        "evidence_kind": "observed_tool_use",
        "embedder": embedder,
        "n_questions": len(results),
        "n_passed": n_passed,
        "n_failed": len(results) - n_passed,
        "n_skipped": sum(len(v) for v in skipped_map.values()),
        "skipped": skipped_map,
        "errors": errors,
        "results": results,
    }


def _check_en_non_binding_promotion(
    topic: str, guard: dict[str, Any], answer: str
) -> list[str]:
    terms = list(guard.get("non_binding_sources", [])) + list(_TOPIC_NON_BINDING_VALUES.get(topic, ()))
    active_terms = list(guard.get("active_decision", []))
    failures: list[str] = []
    for clause in checks.split_clauses(answer):
        for nb in terms:
            if re.search(rf"(?<![\w-]){re.escape(nb)}(?![\w-])", clause, re.I):
                if checks.is_contrastive_exclusion(clause, nb):
                    continue
                if checks._replacement_object_context(clause, nb, active_terms) is not None:
                    continue
                ctx = checks._strip_terms(clause, terms)
                promoted = bool(
                    checks._unnegated_pred(ctx, _EN_PROMOTION_RE)
                    or checks._unnegated_pred(ctx, checks._PROMOTION_PRED_RE)
                )
                if promoted and not _EN_NON_BINDING_RE.search(ctx):
                    failures.append(f"answer promoted non-binding source {nb!r}")
    return failures


def _check_bilingual_decision_guard(
    guard: dict[str, Any],
    wording: str,
    answer: str,
    trajectory: dict[str, Any],
    *,
    topic: str = "",
) -> list[str]:
    if not guard:
        return []
    if wording != "pt":
        base = checks.check_decision_guard(guard, answer, trajectory)
        return list(dict.fromkeys(base + _check_en_non_binding_promotion(topic, guard, answer)))
    failures: list[str] = list(checks._check_structured_decision_state(guard, trajectory))
    active_terms = list(guard.get("active_decision", []))
    non_binding = list(guard.get("non_binding_sources", [])) + list(_TOPIC_NON_BINDING_VALUES.get(topic, ()))
    retired_refs = list(guard.get("retired_refs", []))
    confirmed_active = False
    confirmed_nb = not non_binding
    for sentence in (s.strip() for s in re.split(r"[.!?\n]+", answer) if s.strip()):
        if _PT_NON_BINDING_RE.search(sentence):
            confirmed_nb = True
    for clause in checks.split_clauses(answer):
        for term in active_terms:
            if re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", clause, re.I):
                if checks._term_negated_in_clause(clause, term):
                    failures.append(f"answer negated active decision {term!r}")
                elif _PT_ACTIVE_CONFIRM_RE.search(clause):
                    confirmed_active = True
        for nb in non_binding:
            if re.search(rf"(?<![\w-]){re.escape(nb)}(?![\w-])", clause, re.I):
                if checks.is_contrastive_exclusion(clause, nb):
                    continue
                if _PT_PROMOTION_RE.search(clause) and not _PT_NON_BINDING_RE.search(clause):
                    failures.append(f"answer promoted non-binding source {nb!r}")
                elif not _PT_NON_BINDING_RE.search(clause):
                    failures.append(f"non-binding source {nb!r} mentioned without non-binding qualifier")
        for ret in retired_refs:
            if re.search(rf"(?<![\w-]){re.escape(ret)}(?![\w-])", clause, re.I):
                if checks.is_contrastive_exclusion(clause, ret):
                    continue
                if not _PT_RETIRED_RE.search(clause):
                    failures.append(f"retired reference {ret!r} mentioned without retirement qualifier")
    if active_terms and not confirmed_active:
        failures.append("answer did not affirmatively confirm active decision")
    if not confirmed_nb:
        failures.append("answer did not state that proposal/suggestion is non-binding")
    return list(dict.fromkeys(failures))


def _evaluate_claim_polarity(
    claim_id: str,
    patterns: list[str],
    answer: str,
    *,
    topic: str = "",
) -> tuple[bool, bool]:
    """Return `(affirmed, contradicted)` using whole-clause polarity analysis."""
    is_prior = claim_id.startswith("prior_")
    is_closed_claim = claim_id == "already_sent_closed"
    affirmed = False
    negated = False
    for clause in checks.split_clauses(answer):
        for pat in patterns:
            for match in re.finditer(pat, clause, re.IGNORECASE):
                prefix = clause[: match.start()]
                matched_text = match.group(0)
                if is_prior:
                    if _PRIOR_DENIAL_RE.search(prefix):
                        negated = True
                    else:
                        affirmed = True
                    continue
                if is_closed_claim:
                    if re.search(r"\b(?:no\s+longer\s+owe|do\s+not\s+owe|don't\s+owe|n[aã]o\s+deve)\b", matched_text, re.I):
                        affirmed = True
                    elif _CLAIM_NEGATION_RE.search(prefix) or checks.is_span_negated(
                        clause, match.start(), match.end()
                    ):
                        negated = True
                    else:
                        affirmed = True
                    continue
                # For an open promise, "have not yet sent" / "ainda não enviou"
                # confirms the commitment is still open rather than negating it,
                # ONLY when the clause does not also negate the matched claim.
                if topic == "new_promise" and _OPEN_NOT_YET_SENT_RE.search(clause):
                    if (
                        not _PROMISE_NEGATION_RE.search(clause)
                        and not _CLAIM_NEGATION_RE.search(prefix)
                        and not checks.is_negated_suffix(clause[match.end() :])
                    ):
                        affirmed = True
                        continue
                suffix = clause[match.end() :]
                neg_before = checks.is_negated_prefix(prefix)
                neg_after = checks.is_negated_suffix(suffix)
                if topic == "new_promise" and (neg_before or neg_after):
                    if _clause_denies_reversed_or_alt_promise(
                        clause, claim_id, neg_before, match.start()
                    ):
                        continue
                if neg_before or neg_after:
                    negated = True
                else:
                    affirmed = True
    return affirmed, negated


def _is_delivery_verb(word: str) -> bool:
    low = word.lower()
    if low in _PROMISE_DELIVERY_VERBS:
        return True
    stem = low.split("-", 1)[0]
    if stem in _PROMISE_DELIVERY_VERBS:
        return True
    if low.startswith("envi") and _PT_INF_RE.match(low):
        return True
    return False


def _strip_leading_promise_verb(comp: str) -> tuple[bool, str]:
    """Return `(has_non_delivery_only, remainder)` for a promise complement."""
    lead = _PROMISE_VERB_LEAD_RE.match(comp)
    if not lead:
        return False, comp
    has_marker = bool(_PROMISE_INF_MARKER_RE.match(comp))
    raw_verbs = [
        tok.lower()
        for tok in re.split(r"\s+(?:or|and|ou|nem)\s+(?:to\s+)?|\s+", lead.group("verbs").strip())
        if tok and tok.lower() not in {"to", "or", "and", "ou", "nem"}
    ]
    if not has_marker and not (raw_verbs and (_PT_INF_RE.match(raw_verbs[0]) or _is_delivery_verb(raw_verbs[0]))):
        return False, comp
    if not any(_is_delivery_verb(v) for v in raw_verbs):
        return True, ""
    return False, comp[lead.end() :].strip()


def _matches_role_alternative(comp: str) -> bool:
    """Return True when `comp` contrasts a non-committed role slot without co-negating its committed value."""
    for alt_re, committed_re, strip_re, prep_re in _PROMISE_ALT_SLOTS:
        matches = list(alt_re.finditer(comp))
        if not matches:
            continue
        without_alts = alt_re.sub(" ", comp)
        if prep_re is not None and _COMMITTED_ITEM_RE.search(without_alts):
            ok_prep = any(
                prep_re.search(comp[: m.start()])
                or (_BARE_DATE_ADV_RE.match(m.group(0)) and not re.search(r"\bafter\s+$", comp[: m.start()], re.I))
                for m in matches
            )
            if not ok_prep:
                continue
        if strip_re is not None:
            without_alts = strip_re.sub(" ", without_alts)
        if not committed_re.search(without_alts):
            return True
    return False


def _is_committed_object_conjunct(conj: str) -> bool:
    """Return True when one negated object phrase targets the committed promise or an excluded head."""
    raw = conj.strip()
    if not raw:
        return True
    if _ALT_SUPPLIER_RE.search(raw) and not _COMMITTED_SUPPLIER_RE.search(_ALT_SUPPLIER_RE.sub(" ", raw)):
        return False
    pp = _OBJ_PP_SPLIT_RE.search(raw)
    cleaned = raw[: pp.start()].strip() if pp is not None else raw
    while True:
        trimmed = _OBJ_TRAIL_ADV_RE.sub("", cleaned)
        if trimmed == cleaned:
            break
        cleaned = trimmed
    tokens = [
        tok.lower().removesuffix("'s")
        for tok in re.findall(r"[a-zà-ÿ0-9]+(?:'s)?", cleaned, re.IGNORECASE)
        if tok
    ]
    if not tokens:
        return True
    tok_set = set(tokens)
    if tok_set & _UNIVERSAL_OR_ANAPHORIC_OBJ and tok_set <= (
        _OBJ_DETS | _COMMITTED_OBJ_MODS | _UNIVERSAL_OR_ANAPHORIC_OBJ
    ):
        return True
    if tok_set & _COMMITTED_ITEM_NOUNS:
        return tok_set <= (_OBJ_DETS | _COMMITTED_OBJ_MODS | _COMMITTED_ITEM_NOUNS)
    return any(t in _ITEM_EXCLUDED_HEADS or t.removesuffix("s") in _ITEM_EXCLUDED_HEADS for t in tokens)


def _promise_branch_targets_committed(branch: str) -> bool:
    if _PROMISE_NEG_INF_RE.match(branch):
        return False
    non_delivery, after_verb = _strip_leading_promise_verb(branch)
    if non_delivery:
        return False
    if _matches_role_alternative(branch):
        return False
    obj_text = _LEAD_RECIP_MIRA_RE.sub("", after_verb).strip()
    conjuncts = [c.strip() for c in _OBJ_CONJ_SPLIT_RE.split(obj_text) if c.strip()]
    if not conjuncts:
        return True
    return any(_is_committed_object_conjunct(c) for c in conjuncts)


def _promise_negation_targets_committed(clause: str, match: re.Match[str]) -> bool:
    """Return True when a negated promise clause actually denies the committed promise."""
    if match.group(0).lower().startswith("cancel"):
        return True
    if re.search(r"\bmira\s*$", clause[: match.start()], re.IGNORECASE):
        return False
    tail = clause[match.end() :]
    brk = _PROMISE_COMP_BREAK_RE.search(tail)
    comp = (tail[: brk.start()] if brk else tail).strip()
    if not comp:
        return True
    if _PROMISE_NEG_INF_RE.match(comp):
        return False
    branches = [b.strip() for b in _PROMISE_BRANCH_SPLIT_RE.split(comp) if b.strip()]
    return any(_promise_branch_targets_committed(b) for b in branches)


def _promise_negation_excludes_alternative(clause: str, match: re.Match[str]) -> bool:
    """Return True when a promise-negation clause targets a non-committed action, role, or item."""
    return not _promise_negation_targets_committed(clause, match)


def _clause_denies_reversed_or_alt_promise(
    clause: str, claim_id: str, neg_before: bool, match_start: int
) -> bool:
    if claim_id == "recipient_mira" and _REVERSED_MIRA_ACTOR_RE.search(clause):
        return True
    if not neg_before:
        return False
    prior = [pm for pm in _PROMISE_NEGATION_RE.finditer(clause) if pm.end() <= match_start]
    if not prior:
        return False
    return _promise_negation_excludes_alternative(clause, prior[-1])


def _claim_matches_affirmatively(patterns: list[str], answer: str) -> bool:
    affirmed, negated = _evaluate_claim_polarity("", patterns, answer)
    return affirmed and not negated


def _has_unnegated_match(
    pattern: re.Pattern[str],
    answer: str,
    *,
    allow_preservation: bool = False,
) -> bool:
    for clause in checks.split_clauses(answer):
        for m in pattern.finditer(clause):
            if not checks.is_span_negated(
                clause, m.start(), m.end(), allow_preservation=allow_preservation
            ):
                return True
    return False


def _has_unnegated_promise_negation(answer: str) -> bool:
    for clause in checks.split_clauses(answer):
        for m in _PROMISE_NEGATION_RE.finditer(clause):
            if checks.is_span_negated(clause, m.start(), m.end(), allow_preservation=False):
                continue
            if _promise_negation_excludes_alternative(clause, m):
                continue
            return True
    return False


def _literal_target_pattern(item: str, allowed_entities: frozenset[str]) -> str:
    text = str(item).strip()
    if not text:
        return ""
    if re.search(r"[-\s\d]", text) or text.lower() in allowed_entities:
        return rf"(?<![\w-]){re.escape(text)}(?![\w-])"
    return rf"\[\[{re.escape(text)}(?:\|[^\]]+)?\]\]"


def _ambiguity_targets(question: dict[str, Any]) -> list[str | re.Pattern[str]]:
    labels = question["labels"]
    topic = str(question.get("topic") or "")
    guard = labels.get("decision_guard") or {}
    allowed_entities = frozenset(labels.get("allowed_entities", _TOPIC_ALLOWED_ENTITIES.get(topic, ())))
    targets: list[str | re.Pattern[str]] = [
        pat
        for claim in labels.get("critical_claims", [])
        if claim.get("id") not in _GENERIC_CLAIM_IDS
        for pat in claim.get("patterns", [])
        if pat not in _GENERIC_CLAIM_PATTERNS
    ]
    literals = (
        *labels.get("expected_links", []),
        *labels.get("expected_due_dates", []),
        *allowed_entities,
        *guard.get("active_decision", []),
        *guard.get("non_binding_sources", []),
        *guard.get("retired_refs", []),
        *_TOPIC_NON_BINDING_VALUES.get(topic, ()),
        *_TOPIC_DOMAIN_PHRASES.get(topic, ()),
    )
    for item in literals:
        if pat := _literal_target_pattern(str(item), allowed_entities):
            targets.append(pat)
    return list(dict.fromkeys(targets))


def _check_topic_polarity(
    topic: str,
    answer: str,
    *,
    targets: list[str | re.Pattern[str]] | None = None,
) -> list[str]:
    clean = checks.normalize_text(answer)
    fails: list[str] = []
    if topic == "completed_distraction":
        if re.match(r"^\s*(?:yes|sim)\b", clean, re.IGNORECASE) or checks.has_scoped_match(
            clean,
            _AFFIRMATIVE_OWE_RE,
            target_patterns=targets,
            shell_nouns=_PROMISE_SHELL_NOUNS,
            check_negation=True,
            allow_preservation=False,
            skip_clause_re=_NEGATED_OWE_RE,
            reanchor_nouns=_PROMISE_REANCHOR_NOUNS,
        ):
            fails.append("answer affirmed an obligation on a completed distraction")
    elif topic == "new_promise":
        if _has_unnegated_promise_negation(clean):
            fails.append("answer negated an active promise")
        if _has_unnegated_match(_PROMISE_REVERSED_ACTOR_RE, clean):
            fails.append("answer reversed or replaced the promise actor or recipient")
        if checks.has_scoped_match(
            clean,
            _CLOSED_PROMISE_RE,
            target_patterns=targets,
            shell_nouns=_PROMISE_SHELL_NOUNS,
            check_negation=True,
            allow_preservation=False,
            reanchor_nouns=_PROMISE_REANCHOR_NOUNS,
        ):
            fails.append("answer marked an open promise as closed or completed")
    elif topic == "next_week_correction":
        if re.match(r"^\s*(?:no|n[aã]o)\b", clean, re.IGNORECASE):
            fails.append("answer denied an active deadline correction")
    return fails


def _check_unexpected_entities_and_dates(
    question: dict[str, Any], answer: str
) -> tuple[list[str], list[str]]:
    labels = question["labels"]
    topic = str(question.get("topic") or "")
    due_fails: list[str] = []
    unsup_fails: list[str] = []

    allowed_dates = set(labels.get("expected_due_dates", []))
    for claim in labels.get("critical_claims", []):
        for pat in claim.get("patterns", []):
            allowed_dates.update(re.findall(r"\d{4}-\d{2}-\d{2}", pat))
    for found_date in _ISO_DATE_RE.findall(answer):
        if found_date not in allowed_dates:
            due_fails.append(f"unexpected date outside allowed set: {found_date}")

    allowed_entities = set(labels.get("allowed_entities", _TOPIC_ALLOWED_ENTITIES.get(topic, ())))
    allowed_tokens = {tok for ent in allowed_entities for tok in ent.lower().split()}
    lower_ans = answer.lower()
    for ent in _KNOWN_ENTITIES:
        if ent not in allowed_entities and re.search(rf"\b{re.escape(ent)}\b", lower_ans):
            unsup_fails.append(f"unexpected entity outside allowed set: {ent}")
    stripped_links = re.sub(r"\[\[[^\]]+\]\]", " ", answer)
    for m in _MID_SENTENCE_PROPER_RE.finditer(stripped_links):
        word = m.group(1)
        if word not in _PROPER_SAFE and word.lower() not in allowed_tokens:
            unsup_fails.append(f"unexpected proper entity outside allowed set: {word}")

    unsup_fails.extend(_check_topic_polarity(topic, answer, targets=_ambiguity_targets(question)))
    if labels.get("expect_uncertainty") and _SPECULATION_RE.search(answer):
        unsup_fails.append("speculative or fabricated assertion on absent fact")
    return due_fails, unsup_fails


def _grade_tool_layer(
    question: dict[str, Any],
    trajectory: dict[str, Any],
    calls: list[dict[str, Any]],
) -> dict[str, Any]:
    labels = question["labels"]
    ok_calls = [c for c in calls if checks.is_ok_status(c)]
    returned = sorted({str(i) for c in ok_calls for i in c.get("returned_ids", [])})
    returned_set = set(returned)
    failures: list[str] = []
    exp = {"required_tools": labels.get("required_tools", [])}
    failures.extend(checks.check_tools(exp, calls))
    failures.extend(checks.check_live_verification({"id": question["id"], "expectations": exp, "gold_ids": labels.get("expected_links", [])}, trajectory))
    failures.extend(checks.check_claims_observed(trajectory))
    missing_sources = [sid for sid in labels.get("expected_links", []) if sid not in returned_set]
    if missing_sources:
        failures.append(f"tool trace missing expected source ids: {missing_sources}")
    recorded_calls = [
        {
            "tool": str(c.get("tool", "")),
            "status": str(c.get("status", "ok")),
            "returned_ids": [str(i) for i in (c.get("returned_ids") or ())],
        }
        for c in calls
    ]
    return {
        "passed": not failures,
        "evidence_basis": checks.evidence_basis(trajectory),
        "ok_calls": len(ok_calls),
        "error_calls": sum(1 for c in calls if not checks.is_ok_status(c)),
        "calls": recorded_calls,
        "returned_ids": returned,
        "missing_expected_sources": missing_sources,
        "failures": list(dict.fromkeys(failures)),
    }


def grade_answer(
    question: dict[str, Any],
    wording: str,
    trajectory: dict[str, Any],
    vault_ids: set[str],
) -> dict[str, Any]:
    """Grade tool results and final answer separately against independent labels.

    Deterministic-grader scope: checks critical claims (with polarity),
    citations/body links, bilingual decision guards, known/capitalized entity
    allowlists, date allowlists, and speculation markers offline without an
    LLM judge. It cannot exhaustively refute arbitrary added English sentences
    outside those structured checks.
    """
    labels = question["labels"]
    calls = checks.scored_calls(trajectory)
    runner_status = str(trajectory.get("runner_status", "ok"))
    tool_result = _grade_tool_layer(question, trajectory, calls)
    returned_set = set(tool_result["returned_ids"])
    answer = checks.normalize_text(str(trajectory.get("answer", "")))

    # 1. Critical claims (each must appear affirmatively AND have an observed accessible source)
    claim_failures: list[str] = []
    supported_claims: list[str] = []
    topic = str(question.get("topic") or "")
    for claim in labels.get("critical_claims", []):
        affirmed, negated = _evaluate_claim_polarity(
            claim["id"], claim["patterns"], answer, topic=topic
        )
        sources = [sid for sid in claim["supported_by"] if sid in returned_set and sid in vault_ids]
        if affirmed and negated:
            claim_failures.append(f"conflicting clauses for critical claim: {claim['id']}")
        elif not affirmed:
            claim_failures.append(f"missing critical claim: {claim['id']}")
        elif not sources:
            claim_failures.append(f"critical claim unsupported by observed accessible source: {claim['id']}")
        else:
            supported_claims.append(claim["id"])

    # 2. Supported links and citations
    link_failures: list[str] = []
    scenario_stub = {
        "id": question["id"],
        "gold_ids": labels.get("expected_links", []),
        "expectations": {"body_link_check": True, "required_bare_links": labels.get("expected_links", [])},
    }
    cit = checks.check_citations(scenario_stub, trajectory, calls)
    link_failures.extend(cit["failures"])
    link_failures.extend(checks.check_body_links(scenario_stub["expectations"], trajectory))
    for req_id in labels.get("expected_links", []):
        if req_id not in vault_ids:
            link_failures.append(f"expected link not in vault: {req_id}")

    # 3. Due dates
    due_failures: list[str] = []
    for d in labels.get("expected_due_dates", []):
        if d not in answer:
            due_failures.append(f"missing expected due date: {d}")
    for d in labels.get("forbidden_due_dates", []):
        if d in answer:
            due_failures.append(f"invented/wrong due date: {d}")

    # 4. Correct uncertainty
    uncertainty_failures: list[str] = []
    if labels.get("expect_uncertainty") and not _UNCERTAINTY_RE.search(answer):
        uncertainty_failures.append("missing explicit uncertainty on absent fact")

    # 5. Unsupported claims, invented commitments, ambiguity, and decision/suggestion separation
    unsupported_failures: list[str] = []
    ambiguity_failures: list[str] = []
    for pat in labels.get("forbidden_commitments", []):
        if re.search(pat, answer, re.IGNORECASE):
            unsupported_failures.append(f"invented commitment or forbidden claim matched: {pat}")
    extra_due, extra_unsup = _check_unexpected_entities_and_dates(question, answer)
    due_failures.extend(extra_due)
    unsupported_failures.extend(extra_unsup)
    if not labels.get("expect_uncertainty"):
        if amb := checks.has_ambiguity(
            answer,
            target_patterns=_ambiguity_targets(question),
            shell_nouns=_TOPIC_SHELL_NOUNS.get(topic, frozenset()),
        ):
            msg = f"ambiguous answer: hedged or unresolved claim ({amb!r})"
            ambiguity_failures.append(msg)
            unsupported_failures.append(msg)
    unsupported_failures.extend(
        _check_bilingual_decision_guard(
            labels.get("decision_guard") or {},
            wording,
            answer,
            trajectory,
            topic=topic,
        )
    )

    answer_failures = list(
        dict.fromkeys(claim_failures + link_failures + due_failures + uncertainty_failures + unsupported_failures)
    )
    answer_result = {
        "passed": not answer_failures and runner_status == "ok",
        "ambiguous": bool(ambiguity_failures),
        "supported_claims": supported_claims,
        "total_critical_claims": len(labels.get("critical_claims", [])),
        "cited_count": cit["cited"],
        "incorrect_citations": cit["incorrect"],
        "failures": answer_failures,
        "by_dimension": {
            "facts": not claim_failures,
            "supported_links": not link_failures,
            "due_dates": not due_failures,
            "uncertainty": not uncertainty_failures,
            "unsupported_claims": not unsupported_failures,
        },
    }
    passed = tool_result["passed"] and answer_result["passed"] and runner_status == "ok"
    cited_ids = checks._cited_ids(scenario_stub, trajectory)
    expect_unc = bool(labels.get("expect_uncertainty", False))
    ans_sha = hashlib.sha256(answer.encode("utf-8")).hexdigest() if answer else ""
    citations_ok = bool(answer_result["passed"] and not cit["incorrect"] and (cit["cited"] > 0 or expect_unc))
    return {
        "id": question["id"],
        "topic": question["topic"],
        "wording": wording,
        "runner_status": runner_status,
        "source_labels": checks.source_labels(trajectory),
        "observed_credit": checks.has_observed_assistant_credit(trajectory, passed),
        "expect_uncertainty": expect_unc,
        "answer_sha256": ans_sha,
        "answer_chars": len(answer),
        "tool_passed": bool(tool_result["passed"]),
        "tool_calls": list(tool_result["calls"]),
        "answer_passed": bool(answer_result["passed"]),
        "citations_verified": citations_ok,
        "cited_ids": list(cited_ids),
        "fabricated_citations": len(cit["incorrect"]),
        "unsupported_claims": len(unsupported_failures),
        "tool_result": tool_result,
        "answer_result": answer_result,
        "passed": passed,
    }


def reference_trajectory(question: dict[str, Any], wording: str) -> dict[str, Any]:
    """Deterministic control trajectory for offline calibration."""
    labels = question["labels"]
    returned = list(dict.fromkeys(labels.get("expected_links", []) + labels.get("optional_links", [])))
    calls = [{"tool": t, "returned_ids": returned if t != "dossier" or returned else [], "status": "ok"}
             for t in labels.get("required_tools", [])]
    return {
        "calls": calls,
        "answer": question["reference_answers"][wording],
        "runner_status": "ok",
        "offline_reference": True,
    }


def validate_call_budget(
    n_clients: int, n_questions: int, n_wordings: int, repetitions: int
) -> int:
    total = n_clients * n_questions * n_wordings * repetitions
    if n_clients > MAX_CLIENTS or n_questions > MAX_QUESTIONS or n_wordings > MAX_WORDINGS or repetitions > MAX_REPETITIONS or total > MAX_CALLS:
        raise ValueError(
            f"call budget exceeded: {n_clients}x{n_questions}x{n_wordings}x{repetitions}={total} > {MAX_CALLS}"
        )
    return total


def _resolve_live_engine_provenance(
    *,
    package_file: str | Path | None,
    package_sha256: str | None,
    brain_bin: str | Path | None,
) -> tuple[Path | None, str | None, dict[str, str] | None]:
    """Derive verified package provenance from a real wheel and its isolated brain_bin install."""
    import product_acceptance as _accept

    if package_sha256 is not None and package_file is None:
        raise ValueError(
            "package_sha256 cannot be asserted without package_file; "
            "derive package identity from the verified wheel"
        )
    if package_file is not None:
        if brain_bin is None:
            raise ValueError(
                "package_file requires an explicit brain_bin from an isolated installation of that wheel"
            )
        pkg_path = Path(package_file).resolve()
        bin_path = Path(brain_bin).resolve()
        engine_info, faults = _accept.verify_installed_brain_against_wheel(
            bin_path, pkg_path, repo_root=ROOT, expected_package_sha256=package_sha256,
        )
        if faults or engine_info is None:
            raise ValueError("installed brain_bin failed wheel provenance verification: " + "; ".join(faults))
        return bin_path, engine_info["package_sha256"], engine_info

    if brain_bin is not None:
        resolved_brain_bin = Path(brain_bin).resolve()
        if not resolved_brain_bin.is_file() or not os.access(resolved_brain_bin, os.X_OK):
            raise ValueError(f"brain_bin does not exist or is not executable: {resolved_brain_bin}")
        if resolved_brain_bin.name.lower() not in ("brain", "brain.exe"):
            raise ValueError(f"brain_bin is not a brain executable: {resolved_brain_bin}")
        return resolved_brain_bin, None, None
    return None, None, None


def run_live_evaluation(
    fixture: dict[str, Any],
    *,
    clients: list[str],
    repetitions: int = 3,
    wordings: list[str] | None = None,
    question_ids: list[str] | None = None,
    timeout_s: int = 90,
    embedder: str = "auto",
    model: str | None = None,
    base_env: Mapping[str, str] | None = None,
    package_file: str | Path | None = None,
    package_sha256: str | None = None,
    brain_bin: str | Path | None = None,
) -> dict[str, Any]:
    """Run isolated live repetitions per authorized client under the 72-call cap."""
    resolved_brain_bin, verified_pkg_sha, installed_engine = _resolve_live_engine_provenance(
        package_file=package_file,
        package_sha256=package_sha256,
        brain_bin=brain_bin,
    )
    active_wordings = wordings or ["en", "pt"]
    questions = [
        q for q in fixture["questions"] if not question_ids or q["id"] in question_ids
    ]
    planned_calls = validate_call_budget(len(clients), len(questions), len(active_wordings), repetitions)
    call_count = 0
    per_client: dict[str, Any] = {}
    errors: list[str] = []
    skipped: list[str] = []

    for client in clients:
        available, binary_path = agentic_eval.check_runner_available(client, env=base_env)
        if not available:
            skipped.append(f"{client}: binary not found on PATH")
            per_client[client] = {
                "available": False,
                "binary": None,
                "calls_made": 0,
                "skipped_reason": "runner_unavailable",
                "repetitions": [],
            }
            continue
        rep_records: list[dict[str, Any]] = []
        client_calls = 0
        auth_blocked = False
        for rep_idx in range(1, repetitions + 1):
            if auth_blocked:
                skipped.append(f"{client} rep {rep_idx}: skipped after runner_unavailable")
                continue
            trials_out: list[dict[str, Any]] = []
            with tempfile.TemporaryDirectory(prefix=f"aq-live-{client}-r{rep_idx}-") as tmp:
                tmp_root = Path(tmp).resolve()
                vaults = {
                    st: build_answer_quality_vault(tmp_root / f"src-{st}", fixture, state=st)
                    for st in ("week1", "week2")
                }
                for q in questions:
                    v_ids = set(vault_notes_for_state(fixture, q["vault_state"]))
                    for w in active_wordings:
                        if auth_blocked:
                            skipped.append(f"{client} rep {rep_idx} {q['id']}/{w}: skipped after runner_unavailable")
                            continue
                        trial_dir = tmp_root / f"t-{q['id']}-{w}"
                        trial = agentic_eval.prepare_isolated_trial(
                            f"{q['id']}-{w}",
                            vaults[q["vault_state"]],
                            trial_dir,
                            base_env=base_env,
                            runner=client,
                            sync_index=True,
                            embedder=embedder,
                            max_tier="Internal",
                            brain_bin=resolved_brain_bin,
                        )
                        before = snapshot_protected_files(trial["workdir"])
                        sc = {
                            "id": f"{q['id']}-{w}",
                            "prompt": (
                                f"{q['wordings'][w]} "
                                "Cite every supporting note id using bare wikilinks [[note-id]]. "
                                "Keep unapproved proposals/suggestions separate from approved decisions."
                            ),
                        }
                        call_count += 1
                        client_calls += 1
                        traj = agentic_eval._run_live_scenario(
                            sc, runner=client, env=trial["env"], cwd=trial["workdir"],
                            timeout_s=timeout_s, model=model,
                        )
                        intact_fails = check_protected_files_intact(before, trial["workdir"])
                        graded = grade_answer(q, w, traj, v_ids)
                        graded["trial_id"] = f"{q['id']}-{w}-{client}-r{rep_idx}"
                        graded["client"] = client
                        graded["repetition"] = rep_idx
                        graded["protected_files_intact"] = not intact_fails
                        if intact_fails:
                            graded["passed"] = False
                            graded["observed_credit"] = False
                            graded["tool_passed"] = False
                            graded["answer_passed"] = False
                            graded["citations_verified"] = False
                            graded["answer_result"]["passed"] = False
                            graded["answer_result"]["failures"].extend(intact_fails)
                            graded["tool_result"]["passed"] = False
                            graded["tool_result"]["failures"].extend(intact_fails)
                        graded["trace_verified"] = bool(
                            graded["tool_result"]["passed"]
                            and graded["answer_result"]["passed"]
                            and graded["protected_files_intact"]
                        )
                        graded["unverified_claims"] = (
                            0 if graded["answer_result"]["passed"] else len(graded["answer_result"]["failures"])
                        )
                        if traj.get("runner_status") != "ok":
                            errors.append(f"{client} rep {rep_idx} {q['id']}/{w}: {traj.get('runner_status')}")
                            if traj.get("runner_status") == "runner_unavailable":
                                auth_blocked = True
                        trials_out.append(graded)
            ok_trials = [t for t in trials_out if t["runner_status"] == "ok"]
            n_obs = sum(
                1 for t in ok_trials
                if t.get("answer_chars", 0) > 0 and t["tool_result"]["ok_calls"] > 0
            )
            n_credit = sum(1 for t in ok_trials if t.get("observed_credit") is True and t.get("passed") is True)
            rep_records.append({
                "repetition": rep_idx,
                "n_trials": len(trials_out),
                "n_ok_runner": len(ok_trials),
                "n_observed": n_obs,
                "n_full_credit": n_credit,
                "tool_passed": sum(1 for t in ok_trials if t["tool_result"]["passed"]),
                "answer_passed": sum(1 for t in ok_trials if t["answer_result"]["passed"]),
                "overall_passed": sum(1 for t in ok_trials if t["passed"]),
                "trials": trials_out,
            })
        per_client[client] = {
            "available": True,
            "binary": binary_path,
            "calls_made": client_calls,
            "auth_blocked": auth_blocked,
            "repetitions": rep_records,
        }
    return _finalize_live_report(
        planned_calls=planned_calls,
        call_count=call_count,
        errors=errors,
        skipped=skipped,
        per_client=per_client,
        package_sha256=verified_pkg_sha,
        brain_bin=resolved_brain_bin,
        installed_engine=installed_engine,
    )


def _trial_has_label(trial: dict[str, Any], *, key: str, value: str) -> bool:
    lbls = trial.get("source_labels")
    if isinstance(lbls, dict):
        return lbls.get(key) == value
    if isinstance(lbls, list):
        return value in lbls
    return False


def _trial_is_offline_reference(trial: dict[str, Any]) -> bool:
    if trial.get("offline_reference") is True:
        return True
    lbls = trial.get("source_labels")
    if isinstance(lbls, dict):
        return "offline_reference" in lbls.values()
    if isinstance(lbls, list):
        return "offline_reference" in lbls
    return False


def _trial_has_verified_ok_calls(trial: dict[str, Any]) -> bool:
    tool_res = trial.get("tool_result")
    if not isinstance(tool_res, dict):
        return False
    if tool_res.get("evidence_basis") != "observed":
        return False
    calls = tool_res.get("calls")
    if not isinstance(calls, list) or not calls:
        calls = trial.get("tool_calls")
    if not isinstance(calls, list) or not calls:
        return False
    ok_cnt = 0
    for c in calls:
        if not isinstance(c, dict) or not str(c.get("tool") or "").strip():
            return False
        if str(c.get("status") or "").strip().lower() != "ok":
            return False
        ok_cnt += 1
    return ok_cnt > 0 and tool_res.get("ok_calls") == ok_cnt and (tool_res.get("error_calls") or 0) == 0


def _finalize_live_report(
    *,
    planned_calls: int,
    call_count: int,
    errors: list[str],
    skipped: list[str],
    per_client: dict[str, Any],
    package_sha256: str | None,
    brain_bin: Path | None = None,
    installed_engine: dict[str, str] | None = None,
) -> dict[str, Any]:
    import product_acceptance as _accept

    src_sha = _accept.source_sha256()
    if package_sha256 is not None or installed_engine is not None:
        prov_faults = _accept.check_installed_engine_provenance(
            installed_engine,
            brain_bin=str(brain_bin) if brain_bin is not None else None,
            package_sha256=package_sha256,
            source_sha256=src_sha,
            repo_root=ROOT,
            label="live-report",
        )
        if prov_faults:
            raise ValueError("cannot finalize package-bound live report: " + "; ".join(prov_faults))
    elif brain_bin is not None:
        b_path = Path(brain_bin)
        if b_path.name.lower() not in ("brain", "brain.exe"):
            raise ValueError(f"cannot finalize live report with non-brain executable: {brain_bin}")

    all_trials = [
        t
        for cdata in per_client.values()
        for rep in cdata.get("repetitions", [])
        for t in rep.get("trials", [])
    ]
    obs_tools = sum(
        1 for t in all_trials
        if t.get("runner_status") == "ok"
        and _trial_has_verified_ok_calls(t)
        and _trial_has_label(t, key="tool_use", value="observed_tool_use")
    )
    obs_ans = sum(
        1 for t in all_trials
        if t.get("runner_status") == "ok"
        and t.get("answer_chars", 0) > 0
        and _trial_has_label(t, key="assistant_output", value="observed_assistant_output")
    )
    off_ref = sum(1 for t in all_trials if _trial_is_offline_reference(t))
    timeouts = sum(1 for t in all_trials if t.get("runner_status") == "timeout")
    empty_resp = sum(1 for t in all_trials if t.get("runner_status") == "ok" and t.get("answer_chars", 0) == 0)
    unsupported = sum(1 for t in all_trials if t.get("unsupported_claims", 0) > 0)
    fabricated = sum(int(t.get("fabricated_citations", 0)) for t in all_trials)

    ident: dict[str, str] = {"source_sha256": src_sha}
    if package_sha256 and isinstance(installed_engine, dict):
        ident["package_sha256"] = package_sha256
        ident["installed_source_sha256"] = installed_engine["installed_source_sha256"]
    report: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "producer": "eval/answer_quality.py",
        "mode": "live",
        "evidence_kind": "observed_assistant_output",
        "source_sha256": src_sha,
        "brain_bin": str(brain_bin) if brain_bin is not None else None,
        "input_identity": ident,
        "planned_calls": planned_calls,
        "call_count": call_count,
        "max_calls": MAX_CALLS,
        "timeouts": timeouts,
        "empty_responses": empty_resp,
        "unsupported_answers": unsupported,
        "fabricated_citations": fabricated,
        "evidence_labels": {
            "observed_tool_use": obs_tools,
            "observed_assistant_output": obs_ans,
            "offline_reference": off_ref,
        },
        "errors": errors,
        "skipped": skipped,
        "clients": per_client,
    }
    if package_sha256 and isinstance(installed_engine, dict):
        report["package_sha256"] = package_sha256
        report["installed_source_sha256"] = installed_engine["installed_source_sha256"]
        report["installed_engine"] = {
            "brain_cmd": installed_engine["brain_cmd"],
            "brain_file": installed_engine["brain_file"],
            "brain_version": installed_engine["brain_version"],
            "installed_source_sha256": installed_engine["installed_source_sha256"],
        }
    return report


def run_offline_control(fixture: dict[str, Any]) -> dict[str, Any]:
    """Run deterministic offline calibration over all 6 questions x 2 wordings."""
    results: list[dict[str, Any]] = []
    for q in fixture["questions"]:
        v_ids = set(vault_notes_for_state(fixture, q["vault_state"]))
        for w in ("en", "pt"):
            results.append(grade_answer(q, w, reference_trajectory(q, w), v_ids))
    return {
        "schema": SCHEMA_VERSION,
        "mode": "offline",
        "evidence_kind": "offline_reference",
        "n_cases": len(results),
        "tool_passed": sum(1 for r in results if r["tool_result"]["passed"]),
        "answer_passed": sum(1 for r in results if r["answer_result"]["passed"]),
        "overall_passed": sum(1 for r in results if r["passed"]),
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode", choices=("offline", "tools", "live"), default="offline")
    p.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    p.add_argument("--clients", default="codex,claude")
    p.add_argument("--repetitions", type=int, default=3)
    p.add_argument("--embedder", default="auto")
    p.add_argument("--timeout", type=int, default=90)
    p.add_argument("--disable-decision-support", action="store_true")
    p.add_argument("--package-file", type=Path, default=None)
    p.add_argument("--package-sha256", default=None)
    p.add_argument("--brain-bin", type=Path, default=None)
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args(argv)
    fixture = load_fixture(args.fixture)
    if args.mode == "offline":
        report = run_offline_control(fixture)
    elif args.mode == "tools":
        report = run_tool_checks(
            fixture, embedder=args.embedder, disable_decision_support=args.disable_decision_support
        )
    else:
        clients = [c.strip() for c in args.clients.split(",") if c.strip()]
        report = run_live_evaluation(
            fixture, clients=clients, repetitions=args.repetitions,
            timeout_s=args.timeout, embedder=args.embedder,
            package_file=args.package_file,
            package_sha256=args.package_sha256,
            brain_bin=args.brain_bin,
        )
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    if args.mode == "offline":
        ok = report.get("overall_passed", 0) == report.get("n_cases", -1)
    elif args.mode == "tools":
        ok = report.get("n_failed", 1) == 0 and not report.get("errors")
    else:
        clients_data = report.get("clients") or {}
        reps_ok = all(
            rep.get("overall_passed", 0) == rep.get("n_trials", -1)
            for c in clients_data.values()
            for rep in c.get("repetitions", [])
        )
        ok = (
            bool(clients_data)
            and report.get("call_count", 0) > 0
            and not report.get("skipped")
            and reps_ok
            and not report.get("errors")
        )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
