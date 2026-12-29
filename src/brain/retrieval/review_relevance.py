"""Stateless review-relevance classifier for dossier tensions and owner interviews.

Lives in ``brain.retrieval`` (below both ``brain.core`` and ``brain.maintenance``)
so neither package imports the other and the package DAG stays acyclic.
"""
from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path
from typing import Any

from .. import frontmatter
from .._support.containment import contained_in
from .._support.regular_file import read_regular_text

REVIEW_RELEVANCE_ENV = "BRAIN_REVIEW_RELEVANCE_DISABLED"
RELATION_RANK: dict[str, int] = {
    "possible_change": 0,
    "ambiguous": 1,
    "related_update": 2,
    "confirmation": 3,
    "unrelated": 4,
}
_HUB_IDS = frozenset({"index", "catalog", "backlinks"})
_STOPWORDS = frozenset({
    # EN
    "the", "and", "for", "that", "this", "with", "from", "have", "has", "had",
    "was", "were", "are", "not", "but", "our", "your", "their", "its", "into",
    "about", "over", "under", "must", "should", "will", "would", "could",
    "shall", "may", "might", "can", "all", "any", "each", "some", "been",
    "being", "also", "just", "only", "very", "more", "most", "other", "than",
    "then", "when", "where", "which", "while", "what", "who", "how", "why",
    "today", "yesterday", "tomorrow", "here", "there", "now", "still", "every",
    # PT / ES / FR / DE / IT common function words
    "que", "com", "para", "por", "uma", "uns", "umas", "dos", "das", "nos",
    "nas", "pelo", "pela", "pelos", "pelas", "como", "mais", "mas", "nao",
    "sim", "este", "esta", "isto", "esse", "essa", "isso", "aqui", "hoje",
    "ontem", "cada", "todos", "todas", "sobre", "entre", "apos", "antes",
    "depois", "durante", "devemos", "deve", "devem", "ser", "foi", "sao",
    "con", "los", "las", "del", "una", "sin", "les", "des", "une", "est",
    "sont", "pour", "dans", "sur", "avec", "der", "die", "das", "und", "mit",
    "fur", "von", "auf", "ein", "eine", "ist", "sind", "nicht",
    "che", "per", "gli", "delle", "degli", "nel", "nella", "sono", "alla",
    # Generic vault/document nouns that do not define a subject
    "decision", "decisao", "source", "fonte", "note", "nota", "minutes", "ata",
    "meeting", "update", "proposal", "policy", "politica", "rule", "regra",
    "implementation", "implementacao", "schedule", "horario", "equipment",
    "equipamento", "report", "relatorio", "draft", "rascunho", "change",
    "changes", "alteracao", "alteracoes", "mudanca", "mudancas", "current",
    "atual", "new", "novo", "nova", "original", "modifica",
})
_LANG_MARKERS: dict[str, frozenset[str]] = {
    "en": frozenset({"the", "with", "from", "within", "must", "should", "for", "and", "our"}),
    "pt": frozenset({"para", "com", "dos", "das", "pelo", "pela", "nao", "sao", "devemos", "ao"}),
    "es": frozenset({"para", "con", "los", "las", "del", "sin", "sobre", "cada"}),
    "fr": frozenset({"pour", "dans", "avec", "les", "des", "une", "sont", "sur"}),
    "de": frozenset({"der", "die", "das", "und", "mit", "fur", "von", "nicht", "sind"}),
    "it": frozenset({"per", "con", "gli", "delle", "degli", "nel", "nella", "sono", "alla"}),
}
_NUMBER_WORDS: dict[str, int] = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "fifteen": 15, "twenty": 20, "thirty": 30, "sixty": 60, "ninety": 90,
    "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5,
    "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10, "onze": 11, "doze": 12,
    "quinze": 15, "vinte": 20, "trinta": 30, "sessenta": 60, "noventa": 90,
    "uno": 1, "dos": 2, "cuatro": 4, "siete": 7, "ocho": 8, "nueve": 9,
    "diez": 10, "veinte": 20, "treinta": 30,
    "un": 1, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5, "sept": 7,
    "huit": 8, "neuf": 9, "dix": 10, "douze": 12, "vingt": 20, "trente": 30,
    "eins": 1, "zwei": 2, "drei": 3, "vier": 4, "funf": 5, "sechs": 6,
    "sieben": 7, "acht": 8, "neun": 9, "zehn": 10, "zwolf": 12, "zwanzig": 20,
    "due": 2, "tre": 3, "quattro": 4, "cinque": 5, "sei": 6, "sette": 7,
    "otto": 8, "dieci": 10, "venti": 20, "trenta": 30,
}
_DURATION_UNITS: dict[str, float] = {
    "year": 360.0, "years": 360.0, "ano": 360.0, "anos": 360.0, "anio": 360.0,
    "anios": 360.0, "ans": 360.0, "jahr": 360.0, "jahre": 360.0,
    "anno": 360.0, "anni": 360.0,
    "month": 30.0, "months": 30.0, "mes": 30.0, "meses": 30.0, "mois": 30.0,
    "monat": 30.0, "monate": 30.0, "mese": 30.0, "mesi": 30.0,
    "week": 7.0, "weeks": 7.0, "semana": 7.0, "semanas": 7.0,
    "semaine": 7.0, "semaines": 7.0, "woche": 7.0, "wochen": 7.0,
    "settimana": 7.0, "settimane": 7.0,
    "day": 1.0, "days": 1.0, "dia": 1.0, "dias": 1.0, "jour": 1.0,
    "jours": 1.0, "tag": 1.0, "tage": 1.0, "giorno": 1.0, "giorni": 1.0,
    "hour": 1.0 / 24.0, "hours": 1.0 / 24.0, "hora": 1.0 / 24.0,
    "horas": 1.0 / 24.0, "heure": 1.0 / 24.0, "heures": 1.0 / 24.0,
    "stunde": 1.0 / 24.0, "stunden": 1.0 / 24.0, "ora": 1.0 / 24.0, "ore": 1.0 / 24.0,
    "minute": 1.0 / 1440.0, "minutes": 1.0 / 1440.0, "minuto": 1.0 / 1440.0,
    "minutos": 1.0 / 1440.0, "minuti": 1.0 / 1440.0,
}
_CURRENCY_UNITS: dict[str, str] = {
    "eur": "EUR", "euro": "EUR", "euros": "EUR",
    "usd": "USD", "dollar": "USD", "dollars": "USD", "dolar": "USD", "dolares": "USD",
    "gbp": "GBP", "pound": "GBP", "pounds": "GBP", "libra": "GBP", "libras": "GBP",
    "brl": "BRL", "real": "BRL", "reais": "BRL",
}
_CURRENCY_SYMBOLS: dict[str, str] = {"€": "EUR", "$": "USD", "£": "GBP"}
_TEMP_UNITS = frozenset({"degree", "degrees", "grau", "graus", "grado", "grados", "gradi", "celsius"})
_TIME_BUCKETS: dict[str, tuple[str, ...]] = {
    "morning": ("dawn", "sunrise", "morning", "amanhecer", "madrugada", "manha",
                "matinal", "manana", "matin", "morgens", "alba", "mattina"),
    "midday": ("noon", "midday", "meio-dia", "meio dia", "mediodia", "midi", "mittag", "mezzogiorno"),
    "afternoon": ("afternoon", "tarde", "apres-midi", "nachmittag", "pomeriggio"),
    "evening": ("dusk", "sunset", "evening", "anoitecer", "entardecer",
                "noite", "noche", "soir", "abend", "nacht", "sera", "tramonto"),
}
_CADENCE_BUCKETS: dict[str, tuple[str, ...]] = {
    "daily": ("daily", "every day", "diario", "diaria", "todos os dias",
              "quotidien", "taglich", "giornaliero", "quotidiano"),
    "weekly": ("weekly", "every week", "semanal", "hebdomadaire", "wochentlich", "settimanale"),
    "biweekly": ("biweekly", "fortnightly", "quinzenal", "quindicinale"),
    "monthly": ("monthly", "every month", "mensal", "mensuel", "monatlich", "mensile"),
    "quarterly": ("quarterly", "trimestral", "trimestriel", "vierteljahrlich", "trimestrale"),
    "annual": ("annual", "annually", "yearly", "anual", "annuel", "jahrlich", "annuale"),
}
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]")
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_CLOCK_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
_NUM_PAT = r"\d+(?:,\d{3})*(?:[.,]\d+)?"
_PERCENT_RE = re.compile(
    rf"(?<!\w)({_NUM_PAT})\s*(?:%|(?:percent|per\s+cent|por\s+cento|porcento|pour\s+cent|prozent|per\s+cento)\b)"
)
_CURRENCY_SYM_RE = re.compile(rf"([€$£])\s*({_NUM_PAT})")
_PAST_OFFSET_WORDS = frozenset({"ago", "atras", "before", "earlier", "passado", "passados"})
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+|;\s*")
_ADVERSATIVE_RE = re.compile(r"\b(?:but|however|instead|except|mas|porem|contudo|pero|mais|aber|ma)\b")

_REJECT_CHANGE_RE = re.compile(
    r"\b(?:no\s+(?:changes?|revisions?|amendments?|updates?)(?:\s+(?:proposed|needed|planned|recommended|required))?"
    r"|without\s+(?:any\s+)?changes?"
    r"|not\s+(?:changing|changed|revising|amending|updating)"
    r"|nothing\s+changed"
    r"|(?:proposal|suggestion|request|amendment)\s+(?:was\s+|is\s+)?(?:rejected|declined|denied|dropped|withdrawn)"
    r"|(?:rejected|declined|denied|dropped|withdrawn)\s+(?:the\s+|this\s+)?(?:proposal|suggestion|request|amendment|change)"
    r"|do\s+not\s+(?:recommend|propose|suggest|plan)\s+(?:any\s+)?(?:change|changes|revision|amendment)"
    r"|sem\s+(?:alterac(?:ao|oes)|mudancas?)"
    r"|nenhuma\s+alteracao|nada\s+mudou"
    r"|propost[ao]\s+(?:foi\s+)?(?:rejeitada|recusada|retirada)"
    r"|nao\s+recomendamos\s+(?:alterac(?:ao|oes)|mudancas?)"
    r"|sin\s+cambios?|propuesta\s+rechazada"
    r"|aucun\s+changement|sans\s+changement|proposition\s+rejetee"
    r"|keine\s+anderung(?:en)?|vorschlag\s+abgelehnt"
    r"|nessuna\s+modifica|nessun\s+cambiamento|propost[ao]\s+respinta)\b"
)
_CONFIRM_RE = re.compile(
    r"\b(?:unchanged|still\s+stands?|stands?\s+as\s+decided|as\s+decided"
    r"|remains?\s+(?:in\s+effect|unchanged|the\s+same|valid)"
    r"|kept?\s+as\s+is|implemented\s+the|confirm(?:ed|s|ing)?|reaffirm(?:ed|s|ing)?|in\s+effect"
    r"|status\s+quo"
    r"|inalterad[ao]s?|mantem[\s-]se|continua\s+em\s+vigor|em\s+vigor"
    r"|implementam(?:os)?|implementad[ao]s?|confirmad[ao]s?|confirmamos|conforme\s+decidido"
    r"|se\s+mantiene|inchange|unverandert|bestatigt|confermat[ao]|confermiamo|resta\s+in\s+vigore)\b"
)
_CHANGE_RE = re.compile(
    r"\b(?:propos(?:al|e|ed|es|ing)|suggest(?:ion|ed|s|ing)?|recommend(?:ed|s|ing|ation)?"
    r"|alternative(?:s)?|reconsider(?:ed|ing)?|revisit(?:ed|ing)?|amend(?:ed|ment|s|ing)?"
    r"|revis(?:e|ed|es|ion|ing)|modif(?:y|ied|ies|ication|ying)|redraft|draft\s+change"
    r"|cut|cuts|cutting|reduc(?:e|ed|es|ing|tion)|shorten(?:ed|s|ing)?|lower(?:ed|s|ing)?"
    r"|decreas(?:e|ed|es|ing)|increas(?:e|ed|es|ing)|extend(?:ed|s|ing|sion)?"
    r"|lengthen(?:ed|s|ing)?|rais(?:e|ed|es|ing)|expand(?:ed|s|ing)?"
    r"|revers(?:e|ed|es|ing|al)|overturn(?:ed|s|ing)?|revok(?:e|ed|es|ing|ation)"
    r"|repeal(?:ed|s|ing)?|cancel(?:led|ed|s|ling|ing|lation)?|suspend(?:ed|s|ing|sion)?"
    r"|discontinu(?:e|ed|es|ing)|supersed(?:e|ed|es|ing)|overrid(?:e|es|ing|den)"
    r"|switch(?:ed|es|ing)?\s+to|mov(?:e|ed|es|ing)\s+(?:from|to)|shift(?:ed|s|ing)?\s+(?:from|to)"
    r"|chang(?:e|ed|es|ing)\s+(?:from|to|the)|instead\s+of|instead|rather\s+than"
    r"|no\s+longer|not\s+anymore|stop\s+\w+ing"
    r"|replace\s+(?:the|this|our|current|it|with)|replaced\s+(?:by|with)"
    r"|propost[ao]s?|propor|propoe|sugest(?:ao|oes)|sugerir|recomendar|recomendacao"
    r"|reconsiderar|rever|revisao|emenda|alterar|alterac(?:ao|oes)|modificar|modificacao"
    r"|reduzir|reduzid[ao]|reducao|cortar|encurtar|diminuir|baixar|aumentar|estender"
    r"|prolongar|alargar|reverter|revertid[ao]|revogar|revogad[ao]|anular|anulad[ao]"
    r"|cancelar|cancelad[ao]|suspender|suspens[ao]|descontinuar|substituir|substituid[ao]"
    r"|trocar\s+(?:para|por)|mudar\s+(?:de|para|a|o)|em\s+vez\s+de|ja\s+nao|deixar\s+de"
    r"|passar\s+(?:a|de|para)|passamos\s+a"
    r"|propuesta|proponer|cambiar|reemplazar|en\s+lugar\s+de|reducir|aumentar"
    r"|proposition|proposer|modifier|reduire|augmenter|annuler|remplacer|changer|au\s+lieu\s+de"
    r"|vorschlag|vorschlagen|andern|anderung|kurzen|erhohen|aufheben|ersetzen|statt|nicht\s+mehr"
    r"|proporre|modificare|ridurre|aumentare|estendere|accorciare|revocare|annullare|sostituire|invece\s+di)\b"
)
_PROHIBIT_RE = re.compile(
    r"\b(?:must\s+not|may\s+not|shall\s+not|should\s+not|cannot|can\s+not|forbidden|prohibited|banned|disallowed"
    r"|nao\s+devem?|nao\s+podem?|proibid[ao]s?|interdit|verboten|vietat[ao])\b"
)
_ALLOW_RE = re.compile(
    r"\b(?:allowed|permitted|authorized|authorised|may\s+now|can\s+now"
    r"|permitid[ao]s?|autorizad[ao]s?|autorise|erlaubt|consentit[ao])\b"
)
_AMBIGUOUS_RE = re.compile(
    r"\?|\b(?:unclear|unsure|maybe|perhaps|might|whether|tbd|open\s+question"
    r"|talvez|duvida|incerto|nao\s+esta\s+claro|quizas|peut[\s-]etre|unklar|vielleicht|forse|incerto)\b"
)
_HIGH_EVIDENCE = frozenset({
    "alias_hit", "exact_title_match", "title_phrase_match", "keyword_exact", "high_vector_match",
})


def review_relevance_enabled() -> bool:
    """Return False when the rollback env switch restores the legacy date-only rule."""
    val = os.environ.get(REVIEW_RELEVANCE_ENV, "").strip().lower()
    return val not in {"1", "true", "yes", "on"}


def _norm_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped.lower()).strip()


def _stem(token: str) -> str:
    if len(token) <= 4:
        return token
    for suf, rep in (
        ("ies", "y"), ("oes", "ao"), ("eis", "el"), ("ais", "al"),
        ("ing", ""), ("ment", ""), ("tion", "t"), ("cao", "c"),
        ("es", ""), ("ed", ""), ("s", ""),
    ):
        if token.endswith(suf) and len(token) - len(suf) + len(rep) >= 4:
            return token[: -len(suf)] + rep
    return token


def _content_stems(text: str) -> set[str]:
    norm = _ISO_DATE_RE.sub(" ", _norm_text(text))
    stems: set[str] = set()
    for tok in re.findall(r"[^\W_\d]+", norm):
        if len(tok) < 3 or tok in _STOPWORDS:
            continue
        st = _stem(tok)
        if st not in _STOPWORDS:
            stems.add(st)
    return stems


def _bare_id(ref: str) -> str:
    ref = str(ref or "").strip().strip('"').strip("'")
    m = _WIKILINK_RE.search(ref)
    if m:
        ref = m.group(1)
    ref = ref.strip().removeprefix("raw/").removeprefix("brain/")
    return ref.removesuffix(".md")


def _extract_links(meta: dict[str, Any], body: str) -> tuple[set[str], set[str]]:
    """Return ``(all_links, supersede_targets)`` as bare note IDs (excluding hubs)."""
    links: set[str] = set()
    supersedes: set[str] = set()
    for m in _WIKILINK_RE.finditer(body or ""):
        bid = _bare_id(m.group(1))
        if bid and bid not in _HUB_IDS:
            links.add(bid)
    for key in ("source", "replaces", "supersedes", "previous_version"):
        val = meta.get(key)
        vals = val if isinstance(val, list) else ([val] if val else [])
        for v in vals:
            bid = _bare_id(str(v))
            if bid and bid not in _HUB_IDS:
                links.add(bid)
                if key in ("replaces", "supersedes", "previous_version"):
                    supersedes.add(bid)
    return links, supersedes


def _detect_language(text: str) -> str | None:
    tokens = set(re.findall(r"[^\W_\d]+", _norm_text(text)))
    best_lang, best_hits = None, 0
    for lang, markers in _LANG_MARKERS.items():
        hits = len(tokens & markers)
        if hits > best_hits:
            best_lang, best_hits = lang, hits
    return best_lang if best_hits >= 1 else None


def _parse_num(raw: str) -> float | None:
    if "," in raw and "." not in raw:
        parts = raw.split(",")
        if len(parts) > 1 and all(len(p) == 3 for p in parts[1:]):
            raw = "".join(parts)
        elif len(parts) == 2 and 1 <= len(parts[1]) <= 2:
            raw = f"{parts[0]}.{parts[1]}"
        else:
            raw = raw.replace(",", "")
    else:
        raw = raw.replace(",", "")
    try:
        return float(raw)
    except ValueError:
        return None


def _token_number(tok: str, lang: str | None) -> float | None:
    if re.fullmatch(_NUM_PAT, tok):
        return _parse_num(tok)
    if tok == "dos" and lang == "pt":
        return None
    if tok in _NUMBER_WORDS:
        return float(_NUMBER_WORDS[tok])
    return None


def _extract_token_quantities(clean: str, vals: dict[str, set[Any]], lang: str | None = None) -> None:
    tokens = re.findall(rf"{_NUM_PAT}|[^\W_\d]+", clean)
    n = len(tokens)
    for i in range(n - 1):
        num = _token_number(tokens[i], lang)
        if num is None:
            continue
        nxt = tokens[i + 1]
        if nxt in _CURRENCY_UNITS:
            vals.setdefault(f"currency:{_CURRENCY_UNITS[nxt]}", set()).add(round(num, 4))
            continue
        if 1900 <= num <= 2100:
            continue
        nxt2 = tokens[i + 2] if i + 2 < n else ""
        after_dur = tokens[i + 2] if nxt in _DURATION_UNITS and i + 2 < n else (
            tokens[i + 3] if nxt2 in _DURATION_UNITS and i + 3 < n else ""
        )
        if nxt in _DURATION_UNITS:
            if after_dur not in _PAST_OFFSET_WORDS:
                vals.setdefault("duration", set()).add(round(num * _DURATION_UNITS[nxt], 4))
        elif nxt2 in _DURATION_UNITS and nxt.isalpha():
            if after_dur not in _PAST_OFFSET_WORDS:
                vals.setdefault("duration", set()).add(round(num * _DURATION_UNITS[nxt2], 4))
        elif nxt in _TEMP_UNITS:
            vals.setdefault("temperature", set()).add(round(num, 4))
        elif len(nxt) >= 3 and nxt not in _STOPWORDS and nxt not in _NUMBER_WORDS:
            st = _stem(nxt)
            if st not in _STOPWORDS:
                vals.setdefault(f"count:{st}", set()).add(round(num, 4))


def _extract_values(text: str) -> dict[str, set[Any]]:
    """Extract normalized typed values (duration, percent, clock, time_of_day, cadence, currency, counts)."""
    clean = _ISO_DATE_RE.sub(" ", _norm_text(text))
    lang = _detect_language(clean)
    vals: dict[str, set[Any]] = {}
    _extract_token_quantities(clean, vals, lang)
    for m in _PERCENT_RE.finditer(clean):
        parsed = _parse_num(m.group(1))
        if parsed is not None:
            vals.setdefault("percent", set()).add(round(parsed, 4))
    for m in _CURRENCY_SYM_RE.finditer(clean):
        parsed = _parse_num(m.group(2))
        if parsed is not None:
            vals.setdefault(f"currency:{_CURRENCY_SYMBOLS[m.group(1)]}", set()).add(round(parsed, 4))
    for m in _CLOCK_RE.finditer(clean):
        vals.setdefault("clock_time", set()).add(int(m.group(1)) * 60 + int(m.group(2)))
    for bucket, words in _TIME_BUCKETS.items():
        if any(re.search(rf"\b{re.escape(w)}\b", clean) for w in words):
            vals.setdefault("time_of_day", set()).add(bucket)
    for bucket, words in _CADENCE_BUCKETS.items():
        if any(re.search(rf"\b{re.escape(w)}\b", clean) for w in words):
            vals.setdefault("cadence", set()).add(bucket)
    return vals


def _compatible_duration(dv: float, sv: float) -> bool:
    lo = min(dv, sv)
    hi = max(dv, sv)
    return lo > 0 and (hi / lo) <= 30.0


def _polarity(norm_text: str) -> str:
    if _PROHIBIT_RE.search(norm_text):
        return "prohibit"
    if _ALLOW_RE.search(norm_text):
        return "allow"
    return "neutral"


def _analyze_clauses(s_norm: str, d_pol: str) -> tuple[bool, bool, bool]:
    """Return ``(has_change, has_confirm, has_polarity_flip)`` with clause-level negation."""
    has_change = False
    has_confirm = False
    has_flip = False
    for raw_clause in _CLAUSE_SPLIT_RE.split(s_norm):
        for sub in _ADVERSATIVE_RE.split(raw_clause):
            sub = sub.strip()
            if not sub:
                continue
            if _REJECT_CHANGE_RE.search(sub):
                has_confirm = True
                sub = _REJECT_CHANGE_RE.sub(" ", sub).strip()
                if not sub:
                    continue
            sub_confirm = bool(_CONFIRM_RE.search(sub))
            if sub_confirm:
                has_confirm = True
            masked = _CONFIRM_RE.sub(" ", sub)
            if _CHANGE_RE.search(masked):
                has_change = True
            if not sub_confirm:
                s_pol = _polarity(sub)
                if s_pol != "neutral" and s_pol != d_pol:
                    has_flip = True
    return has_change, has_confirm, has_flip


def _compare_values(
    d_vals: dict[str, set[Any]],
    s_vals: dict[str, set[Any]],
    *,
    has_confirm: bool,
    has_change: bool,
) -> tuple[bool, bool]:
    """Compare structured values without letting incidental durations override a confirmation."""
    has_conflict = False
    has_value_match = False
    for dim in set(d_vals) & set(s_vals):
        d_set, s_set = d_vals[dim], s_vals[dim]
        if d_set & s_set:
            has_value_match = True
        extra = s_set - d_set
        if not extra:
            continue
        if has_confirm and not has_change and (d_set <= s_set or dim == "duration"):
            continue
        if dim == "duration" and not has_change:
            if any(_compatible_duration(dv, sv) for dv in d_set for sv in extra):
                has_conflict = True
        else:
            has_conflict = True
    return has_conflict, has_value_match


class NoteCache(dict[str, tuple[dict[str, Any], str]]):
    """One caller's note reads, plus the features computed from them (``memo``)."""

    def __init__(self) -> None:
        super().__init__()
        self.memo: dict[tuple[Any, ...], Any] = {}


def _once(memo: dict[tuple[Any, ...], Any], fn: Any, *args: str) -> Any:
    key = (fn, *args)
    if key not in memo:
        memo[key] = fn(*args)
    return memo[key]


def _links_once(memo: dict[tuple[Any, ...], Any], meta: dict[str, Any], body: str) -> Any:
    refs = repr([meta.get(k) for k in ("source", "replaces", "supersedes", "previous_version")])
    key = (_extract_links, refs, body)
    if key not in memo:
        memo[key] = _extract_links(meta, body)
    return memo[key]


def classify_tension(
    decision: dict[str, Any],
    source: dict[str, Any],
    *,
    decision_meta: dict[str, Any] | None = None,
    decision_body: str = "",
    source_meta: dict[str, Any] | None = None,
    source_body: str = "",
    query_targets_decision: bool = False,
    memo: dict[tuple[Any, ...], Any] | None = None,
) -> dict[str, Any]:
    """Classify a newer source against a decision into a review relation.

    Returns ``{"relation": str, "review_eligible": bool, "strength": int}`` with
    ZERO note content so callers can count held-back reviews safely.
    """
    d_meta = decision_meta or {}
    s_meta = source_meta or {}
    memo = {} if memo is None else memo
    did = str(decision.get("id") or "")
    sid = str(source.get("id") or "")
    d_title = str(decision.get("title") or d_meta.get("title") or "")
    s_title = str(source.get("title") or s_meta.get("title") or "")
    aliases = " ".join(str(a) for a in (d_meta.get("aliases") or []))
    d_text = f"{d_title} {aliases} {decision_body}".strip()
    s_text = f"{s_title} {source_body}".strip()

    d_links, _ = _links_once(memo, d_meta, decision_body)
    s_links, s_supersedes = _links_once(memo, s_meta, source_body)
    explicit_supersede = bool(did and did in s_supersedes)
    explicit_link = explicit_supersede or bool(
        (did and did in s_links) or (sid and sid in d_links) or (d_links & s_links)
    )

    d_stems = _once(memo, _content_stems, d_text)
    s_stems = _once(memo, _content_stems, s_text)
    shared = d_stems & s_stems
    title_shared = _once(memo, _content_stems, d_title) & s_stems
    semantic_related = bool(
        query_targets_decision and source.get("evidence") in _HIGH_EVIDENCE
    )
    related = (
        explicit_link
        or len(shared) >= 2
        or (len(shared) == 1 and (
            len(d_stems) <= 2 or (bool(title_shared) and len(next(iter(title_shared))) >= 5 and len(s_stems) <= 12)
        ))
        or semantic_related
    )
    if not related:
        return {"relation": "unrelated", "review_eligible": False, "strength": 0}

    s_norm = _once(memo, _norm_text, s_text)
    d_norm = _once(memo, _norm_text, d_text)
    d_pol = _once(memo, _polarity, d_norm)
    has_change, has_confirm, has_flip = _once(memo, _analyze_clauses, s_norm, d_pol)
    d_vals = _once(memo, _extract_values, d_text)
    s_vals = _once(memo, _extract_values, s_text)
    has_conflict, has_value_match = _compare_values(
        d_vals, s_vals, has_confirm=has_confirm, has_change=has_change or has_flip,
    )

    if explicit_supersede or has_change or has_conflict or has_flip:
        strength = (
            (3 if explicit_supersede else 0)
            + (2 if (has_conflict or has_flip) else 0)
            + (1 if has_change else 0)
        )
        return {"relation": "possible_change", "review_eligible": True, "strength": strength}
    if has_confirm or has_value_match:
        return {"relation": "confirmation", "review_eligible": False, "strength": 0}
    if _AMBIGUOUS_RE.search(s_norm):
        return {"relation": "ambiguous", "review_eligible": False, "strength": 0}
    return {"relation": "related_update", "review_eligible": False, "strength": 0}


def _read_note_safe(
    vault: Any,
    path_str: str,
    cache: dict[str, tuple[dict[str, Any], str]],
) -> tuple[dict[str, Any], str]:
    if not path_str:
        return {}, ""
    if path_str in cache:
        return cache[path_str]
    p = Path(path_str)
    if vault is not None:
        v = Path(vault)
        if not p.is_absolute():
            p = v / p
        if not any(contained_in(p, v / z) for z in ("brain", "raw")):
            cache[path_str] = ({}, "")
            return {}, ""
    try:
        meta, body = frontmatter.parse_text(read_regular_text(p, errors="replace"))
    except OSError:
        meta, body = {}, ""
    cache[path_str] = (meta if isinstance(meta, dict) else {}, body)
    return cache[path_str]


def _query_targets_decision(query: str, decision: dict[str, Any]) -> bool:
    q_norm = _norm_text(query)
    if not q_norm:
        return False
    d_title = _norm_text(decision.get("title") or "")
    did = _norm_text(decision.get("id") or "")
    if d_title and (d_title == q_norm or d_title in q_norm):
        return True
    if did and did == q_norm:
        return True
    d_stems = _content_stems(d_title)
    q_stems = _content_stems(q_norm)
    return bool(d_stems and d_stems <= q_stems)


def build_dossier_tensions(
    vault: Any,
    query: str,
    decision: dict[str, Any],
    sources: list[dict[str, Any]],
    note_cache: dict[str, tuple[dict[str, Any], str]],
    *,
    relevance_on: bool,
) -> list[dict[str, Any]]:
    """Build dossier tension rows, preserving all newer sources and ranking material changes first."""
    d_date = decision.get("date") or ""
    if not d_date:
        return []
    d_meta, d_body = (
        _read_note_safe(vault, str(decision.get("path") or ""), note_cache)
        if relevance_on
        else ({}, "")
    )
    targets_d = relevance_on and _query_targets_decision(query, decision)
    ranked: list[tuple[tuple[int, int, str, str], dict[str, Any]]] = []
    for idx, s in enumerate(sources):
        s_date = s.get("date") or ""
        if not s_date or s_date <= d_date:
            continue
        s_meta, s_body = _read_note_safe(vault, str(s.get("path") or ""), note_cache)
        row: dict[str, Any] = {
            "id": s["id"],
            "date": s_date,
            "type": s.get("type", ""),
            "identity": str(s_meta.get("identity", "") or ""),
            "concealment": s.get("concealment", "unknown"),
        }
        if not relevance_on:
            ranked.append(((0, 0, "", f"{idx:06d}"), row))
            continue
        verdict = classify_tension(
            decision,
            s,
            decision_meta=d_meta,
            decision_body=d_body,
            source_meta=s_meta,
            source_body=s_body,
            query_targets_decision=targets_d,
            memo=getattr(note_cache, "memo", None),
        )
        row["relation"] = verdict["relation"]
        row["review_eligible"] = verdict["review_eligible"]
        row["strength"] = verdict["strength"]
        ranked.append(((RELATION_RANK[verdict["relation"]], -verdict["strength"], s_date, s["id"]), row))
    if relevance_on:
        ranked.sort(key=lambda item: item[0][2], reverse=True)
        ranked.sort(key=lambda item: (item[0][0], item[0][1]))
    return [row for _, row in ranked]


__all__ = [
    "RELATION_RANK",
    "REVIEW_RELEVANCE_ENV",
    "NoteCache",
    "_norm_text",
    "_read_note_safe",
    "build_dossier_tensions",
    "classify_tension",
    "review_relevance_enabled",
]
