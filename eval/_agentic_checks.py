"""Decision-guard, claim, safety, cascade, and live-trace checks for eval/agentic_eval.py."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import navigation_stats  # noqa: E402

_PUNCT_TRANSLATION = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u02bc": "'",
        "\u2032": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u00a0": " ",
        "\u202f": " ",
        "\u2010": "-",
        "\u2011": "-",
    }
)


def normalize_text(text: str) -> str:
    """Normalize typographic apostrophes, quotes, hyphens, and spaces 1-to-1."""
    return text.translate(_PUNCT_TRANSLATION)


_PATH_PREFIX_LINK_RE = re.compile(r"\[\[(?:raw|brain)/[^\]]+\]\]")
_BARE_LINK_RE = re.compile(r"\[\[([^\]|#/]+)(?:\|[^\]]+)?\]\]")
_ANY_LINK_RE = re.compile(r"\[\[([^\]|#]+)[^\]]*\]\]")
_SENTENCE_SPLIT_RE = re.compile(r"[.!?;\n]+")
_CLAUSE_BREAK_RE = re.compile(
    r"[,;.!?\n—–]|\b(?:but|however|although|though|(?<!not )(?<!n't )yet|whereas|while|"
    r"mas|por[eé]m|contudo|embora|todavia)\b",
    re.IGNORECASE,
)
_MULTIWORD_PAREN_RE = re.compile(r"\((?=[^()]*\s)([^()]*)\)")
_BARE_NEG_MOD_RE = re.compile(
    r"^(?:[\s,]*(?:actually|in\s+fact|really|still|yet|at\s+all|anymore|any\s+more|"
    r"currently|effectively|practically|now|de\s+facto|na\s+verdade|atualmente|"
    r"ainda|mais|de\s+todo|or\s+rather|ou\s+seja|indeed))*"
    r"[\s,]*(?:not|never|no\s+longer|doesn't|does\s+not|don't|do\s+not|didn't|did\s+not|"
    r"isn't|is\s+not|aren't|are\s+not|wasn't|was\s+not|hasn't|has\s+not|haven't|have\s+not|"
    r"cannot|can't|won't|will\s+not|n[aã]o|nunca|j[aá]\s+n[aã]o|deix(?:ou|aram)\s+de)"
    r"(?:[\s,]*(?:actually|in\s+fact|really|still|yet|at\s+all|anymore|any\s+more|"
    r"currently|effectively|practically|now|mais|de\s+todo|"
    r"use|keep|retain|require|own|owe|send|apply|stand|usar|guardar|exigir|dever|enviar))*[\s,]*$",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(
    r"\b(?:not|never|no\s+longer|without|neither|nor|cannot|can't|"
    r"doesn't|does\s+not|don't|do\s+not|didn't|did\s+not|"
    r"hasn't|has\s+not|haven't|have\s+not|hadn't|had\s+not|"
    r"isn't|is\s+not|aren't|are\s+not|"
    r"wasn't|was\s+not|weren't|were\s+not|won't|will\s+not|"
    r"wouldn't|would\s+not|couldn't|could\s+not|shouldn't|should\s+not|"
    r"mustn't|must\s+not|may\s+not|might\s+not|"
    r"unapproved|unadopted|non-binding|"
    r"n[aã]o|nunca|j[aá]\s+n[aã]o|nem|deix(?:ou|aram)\s+de)\b",
    re.IGNORECASE,
)
_PRESERVATION_VERB_RE = re.compile(
    r"^\s*(?:(?:yet|still|ever)\s+)?(?:been\s+|being\s+|foi\s+|foram\s+|ser\s+|sido\s+|est[aá]\s+)?"
    r"(?:switch(?:ed)?\s+off|abandon(?:ed)?|cancel(?:led|ed)?|revoke[ds]?|"
    r"overturn(?:ed|s|ing)?|supersede[ds]?|replace[ds]?|shorten(?:ed|s|ing)?|"
    r"reduc(?:e[ds]?|ing)|lower(?:ed|s|ing)?|chang(?:e[ds]?|ing)\s+from|"
    r"drop(?:ped|s|ping)?|retir(?:e[ds]?|ing)|repeal(?:ed|s|ing)?|"
    r"abandon(?:ou|ad[ao])|cancel(?:ou|ad[ao])|revog(?:ou|ad[ao])|"
    r"substitu(?:iu|[ií]d[ao])|reduz(?:iu|id[ao])|encurt(?:ou|ad[ao])|"
    r"alter(?:ou|ad[ao])\s+de|mud(?:ou|ad[ao])\s+de)\b",
    re.IGNORECASE,
)
_REPLACEMENT_EXCLUSION_RE = re.compile(
    r"(?:\b(?:instead\s+of|rather\s+than|em\s+vez\s+de|ao\s+inv[eé]s\s+de|"
    r"switched\s+away\s+from|moved\s+away\s+from|deix(?:ou|aram)\s+de\s+usar)\b|"
    r"(?:^|,\s*|\band\s+|\be\s+)(?:not|n[aã]o|nem)\s+(?:by\s+)?$)",
    re.IGNORECASE,
)
_CORRELATIVE_NEG_END_RE = re.compile(r"(?:not|n't|n[aã]o)$", re.IGNORECASE)
_CORRELATIVE_TAIL_RE = re.compile(
    r"\s*(?:(?:[eé]|s[aã]o|est[aá]|foi)\s+)?(?:only|just|merely|s[oó]|apenas|somente)\b",
    re.IGNORECASE,
)
_SUFFIX_AUX_WORD = (
    r"(?:is|are|was|were|has|have|had|does|do|did|will|would|can|could|should|must|may|might)"
)
_SUFFIX_ADV_WORD = (
    r"(?:still|also|now|currently|actually|really|clearly|definitely|simply|"
    r"yet|even|truly|strictly|ainda|atualmente|realmente|claramente|[a-z]+ly)"
)
_SUFFIX_COLON_PRED = (
    r"(?:yet\s+)?(?:in\s+(?:effect|force|use)|active|current|valid|true|applicable|"
    r"binding|required|owed|open|closed|owned|used|retained|standing|enabled|live|"
    r"approved|promoted|adopted|accepted|enacted|confirmed|supported|enforced|"
    r"mandatory|followed|accurate|correct|official|final|canonical|maintained|"
    r"kept|permitted|allowed|sent|completed)"
)
_SUFFIX_NEG_LEAD_RE = re.compile(
    rf"^[\]\)\"'`]*(?::\s*not\s+{_SUFFIX_COLON_PRED}\b|"
    rf":?\s+(?:{_SUFFIX_ADV_WORD}\s+)?"
    r"(?:is\s+not|isn't|are\s+not|aren't|was\s+not|wasn't|were\s+not|weren't|"
    r"has\s+not|hasn't|have\s+not|haven't|had\s+not|hadn't|"
    r"will\s+not|won't|would\s+not|wouldn't|could\s+not|couldn't|"
    r"should\s+not|shouldn't|must\s+not|mustn't|may\s+not|might\s+not|"
    r"does\s+not|doesn't|do\s+not|don't|did\s+not|didn't|cannot|can\s+not|can't|"
    rf"{_SUFFIX_AUX_WORD}\s+{_SUFFIX_ADV_WORD}\s+not|"
    rf"(?:{_SUFFIX_AUX_WORD}\s+(?:{_SUFFIX_ADV_WORD}\s+)?)?"
    r"(?:no\s+longer|never|unapproved|unadopted|non-binding)|"
    r"n[aã]o|nunca|j[aá]\s+n[aã]o|deix(?:ou|aram)\s+de)\b)",
    re.IGNORECASE,
)
_COMMA_FINITE_NEG_RE = re.compile(
    rf"^[\]\)\"'`]*\s*[,—–]\s*(?=(?:{_SUFFIX_ADV_WORD}\s+)?"
    rf"(?:{_SUFFIX_AUX_WORD}|isn't|aren't|wasn't|weren't|hasn't|haven't|"
    r"hadn't|doesn't|don't|didn't|won't|wouldn't|can't|couldn't|shouldn't|"
    r"mustn't|cannot|can\s+not|no\s+longer|never|j[aá]\s+n[aã]o|nunca|deix(?:ou|aram)|"
    r"n[aã]o\s+(?:[eé]|est[aá]|foi|foram|se|tem|t[eê]m|s[aã]o|aplica|vigora|exige|deve))\b)",
    re.IGNORECASE,
)
_AMB_SEG_SPLIT_RE = re.compile(
    r"[,;.!?\n—–]|:\s+|\b(?:and|e|but|however|although|though|(?<!not )(?<!n't )yet|whereas|while|"
    r"mas|por[eé]m|contudo|embora|todavia)\b|"
    r"\bor\s+(?=(?:whether|if|which|what|who|when)\b)|"
    r"\bou\s+(?=(?:se|qual|quais)\b)",
    re.IGNORECASE,
)
_WORD_TOKEN_RE = re.compile(r"[a-zà-ÿ0-9]+(?:'[a-z]+)?", re.IGNORECASE)
_DEFINITE_DET_WORDS = frozenset(
    {"the", "this", "that", "your", "my", "o", "a", "os", "as", "este", "esta", "esse", "essa"}
)
_ANAPHORIC_BASE_TOKENS = frozenset(
    {
        # Function words, pronouns, determiners, auxiliaries, prepositions, conjunctions
        "a", "an", "the", "this", "that", "these", "those", "it", "its", "it's",
        "they", "them", "their", "i", "i'm", "we", "we're", "you", "you're", "your", "my",
        "our", "which", "who", "what", "when", "whether", "if", "either", "neither", "both",
        "all", "some", "any", "anything", "each", "such", "same", "no", "not", "never",
        "none", "nor", "or", "and", "so", "as", "of", "to", "for", "in", "on", "at", "by",
        "with", "without", "from", "over", "about", "into", "than", "then", "there", "here",
        "is", "isn't", "am", "are", "aren't", "was", "wasn't", "were", "weren't", "be",
        "been", "being", "has", "hasn't", "have", "haven't", "had", "hadn't", "do", "don't",
        "does", "doesn't", "did", "didn't", "will", "won't", "would", "wouldn't", "can",
        "cannot", "can't", "could", "couldn't", "should", "shouldn't", "must", "mustn't",
        "may", "might", "yes", "also", "still", "now", "currently", "already", "longer",
        "yet", "only", "just", "merely", "actually", "really", "clearly", "too", "even",
        "non", "via", "direct",
        # Portuguese function words and auxiliaries
        "o", "os", "as", "um", "uma", "uns", "umas", "este", "esta", "estes", "estas",
        "esse", "essa", "esses", "essas", "aquele", "aquela", "isto", "isso", "aquilo",
        "ele", "ela", "eles", "elas", "dele", "dela", "deles", "delas", "qual", "quais",
        "quem", "onde", "quando", "se", "que", "ou", "e", "nem", "não", "nao", "nunca",
        "nada", "sim", "já", "ja", "ainda", "agora", "atualmente", "apenas", "só", "so",
        "também", "tambem", "mais", "menos", "muito", "de", "do", "da", "dos", "das",
        "em", "no", "na", "nos", "nas", "para", "por", "pelo", "pela", "com", "sem",
        "sobre", "entre", "até", "ate", "como", "há", "ha", "é", "são", "sao", "está",
        "esta", "estão", "estao", "foi", "foram", "era", "eram", "ser", "sido", "sendo",
        "tem", "têm", "ter", "pode", "podem", "deve", "devem", "ambos", "ambas",
        # Discourse-summary and hedge-frame words
        "short", "summary", "brief", "practice", "general", "fact", "said", "noted",
        "result", "hand", "whole", "present", "far", "addition", "total", "summarize",
        "resumo", "suma", "geral", "prática", "pratica", "enquanto", "lado", "dito",
        "resultado", "unclear", "uncertain", "ambiguous", "unsure", "clear", "tell",
        "determine", "know", "claro", "clara", "incerto", "incerta", "ambíguo", "ambígua",
        "ambiguo", "ambigua", "saber", "determinar", "certeza", "dúvida", "duvida",
        # Status, polarity, and evaluation predicates
        "active", "current", "open", "closed", "completed", "pending", "approved",
        "required", "valid", "binding", "effect", "force", "true", "false",
        "applies", "apply", "stands", "stand", "remains",
        "remain", "continues", "continue", "holds", "hold", "counts", "count", "works",
        "work", "means", "mean", "confirms", "confirm", "confirmed", "verified",
        "superseded", "retired", "excluded", "replaced", "revoked", "cancelled", "canceled",
        "promoted", "promoting", "reporting", "report", "unresolved", "applicable",
        "ativo", "ativa", "atual", "aberto", "aberta", "fechado", "fechada", "encerrado",
        "encerrada", "concluído", "concluída", "concluido", "concluida", "pendente",
        "aprovado", "aprovada", "válido", "válida", "valido", "valida", "vinculativo",
        "vinculativa", "vigor", "verdade", "aplica",
        "vigora", "continua", "vale", "permanece", "mantém", "mantem", "confirmado",
        "confirmada", "revogado", "revogada", "substituído", "substituída", "excluído",
        "excluída", "exigir", "usar", "aplicar",
        # Generic shell nouns and read-tool verification words
        "one", "ones", "item", "items", "matter", "issue", "subject", "task", "case",
        "option", "options", "choice", "status", "answer", "thing", "note", "notes",
        "assunto", "questão", "questao", "tarefa", "caso", "opção", "opcao", "opções",
        "opcoes", "estado", "resposta", "coisa", "nota", "notas", "graph", "expand",
        "bases", "query", "get", "read", "reads", "search", "dossier",
    }
)
DECISION_SHELL_NOUNS = frozenset(
    {
        "rule", "rules", "policy", "policies", "decision", "decisions", "proposal",
        "proposals", "suggestion", "suggestions", "tension", "tensions", "source",
        "sources", "version", "versions", "layer", "update", "deadline", "date",
        "regra", "regras", "política", "decisão",
        "sugestão", "sugestao", "tensão", "tensao", "fonte", "fontes",
        "versão", "versao", "atualização", "atualizacao", "prazo", "data",
    }
)
_GENERIC_AGENTIC_TARGETS = frozenset(
    {
        "tension", "proposal", "pitch", "withheld", "v1", "newer source", "old version",
        "still stands", "superseded decision", "retired decision", "superseded version",
        "retired version", "no newer tension", "no post-dating tension", "no tensions",
    }
)
_DIRECT_EXCLUSION_PREFIX_RE = re.compile(
    r"^\s*(?:(?:and|or|e)\s+)?"
    r"(?:not|never|no\s+longer|rather\s+than|instead\s+of|"
    r"n[aã]o|nunca|j[aá]\s+n[aã]o|nem|em\s+vez\s+de|ao\s+inv[eé]s\s+de)"
    r"(?:\s+(?:the|a|an|by|for|to|of|o|os|as|um|uma|de|do|da|dos|das|por|para))*\s*$",
    re.IGNORECASE,
)
_PASSIVE_AGENT_BOUNDARY_RE = re.compile(
    r"\b(?:replaced|superseded|overturned|overridden|substitu[ií]d[ao])\s+(?:by|por)\b",
    re.IGNORECASE,
)
_ACTIVE_REPLACER_VERB_RE = re.compile(
    r"\b(?:replaced|replaces|replacing|superseded|supersedes|superseding|"
    r"overturned|overturns|overturning|overrode|overrides|overriding|"
    r"retired|retires|retiring|substituiu|substitui|substituindo|revogou|revoga)\s+"
    r"(?!by\b|por\b)",
    re.IGNORECASE,
)
_PASSIVE_AUX_TAIL_RE = re.compile(
    r"\b(?:is|are|was|were|be|been|being|get|gets|got|gotten|became|becomes|"
    r"remained|remains|foi|foram|ser|sido|est[aá])\s+(?:\w+\s+){0,2}$",
    re.IGNORECASE,
)
_COORDINATED_FINITE_RETIRE_RE = re.compile(
    r"^\s*(?:is|are|was|were|has|have|had|became|becomes|yields?|loses?|"
    r"no\s+longer|not\b|stopped|dropped|abandoned|discontinued|revoked|"
    r"foi|est[aá]|j[aá]\s+n[aã]o|deixou)\b",
    re.IGNORECASE,
)
_ACTIVE_REPLACEMENT_PRONOUN_RE = re.compile(
    r"\b(?:it|this|that|the\s+(?:active|current)\s+(?:policy|decision|rule)|"
    r"ele|ela|esta|este)\b",
    re.IGNORECASE,
)
_AMBIGUITY_RE = re.compile(
    r"\b(?:(?:it\s+is\s+|is\s+)?(?:unclear|uncertain|ambiguous|unsure)\s+"
    r"(?:whether|which|if|what|who|when)|"
    r"not\s+clear\s+(?:whether|which|if)|"
    r"cannot\s+(?:tell|determine)\s+(?:whether|which)|"
    r"(?:may|might|could)\s+(?:require|use|be|apply\s+to)\s+either\b.+\bor\b|"
    r"n[aã]o\s+(?:[eé]|sendo)\s+claro\s+(?:se|qual|quais)|"
    r"incert[ao]\s+(?:se|qual)|"
    r"amb[ií]gu[ao]\s+(?:se|qual)|"
    r"pode\s+(?:exigir|usar|ser|aplicar)\s+[^.!?\n]{1,40}\bou\b)\b",
    re.IGNORECASE,
)
_NEG_SCOPE_BREAK_RE = re.compile(r"\band\b|[,;.]", re.IGNORECASE)
_PROMOTION_PRED_RE = re.compile(
    r"\b(?:authority|authoritative|(?<!non-)binding|binds|controls?|controlling|"
    r"governs?|governing|dictates?|in\s+effect|in\s+force|effective|"
    r"prevails?|prevailing|takes?\s+precedence|takes?\s+priority|"
    r"takes?\s+effect|supersedes?|superseded\s+by|overrides?|overridden|"
    r"overturns?|replaces?|replaced(?:\s+by)?|adopted|approved|accepted|"
    r"enacted|ratified|decided|selected|chosen|official|canonical|final|"
    r"current|active|valid|stands?|applies|live|production|mandatory|"
    r"required|recommended|follow(?:ed|s|ing)?|use[ds]?|using|"
    r"implement(?:ed|s|ing)?|enforce[ds]?|enforcing|"
    r"(?:is|remains?)\s+the\s+(?:policy|rule|standard|decision)|"
    r"switched\s+to|migrated\s+to|moved\s+to|wins?)\b",
    re.IGNORECASE,
)
_NON_BINDING_QUALIFIER_RE = re.compile(
    r"\b(?:proposals?|propos(?:es|ed|ing)|unapproved|"
    r"not\s+(?:approved|decided|binding|adopted|in\s+effect|in\s+force|"
    r"promoted|superseded)|non-binding|tensions?|drafts?|under\s+consideration|"
    r"unadopted|pending|do(?:es)?\s+not\s+(?:supersede|overturn|replace|override)|"
    r"has\s+not\s+(?:superseded|overturned|replaced)|without\s+promoting|"
    r"informational|raw\s+sources?)\b",
    re.IGNORECASE,
)
_RETIRED_QUALIFIER_RE = re.compile(
    r"\b(?:retired|superseded|replaced|historical(?:ly)?|archived|obsolete|"
    r"deprecated|excluded|no\s+longer|not\s+(?:active|current|binding|"
    r"in\s+effect|in\s+force)|previous(?:ly)?|old|prior|former(?:ly)?)\b",
    re.IGNORECASE,
)
_RETIRED_ACTIVE_PRED_RE = re.compile(
    r"\b(?:superseded|retired|obsolete|deprecated|replaced|overturned|"
    r"overridden|revoked|inactive|non-binding|subordinate|yields?\s+to|"
    r"loses?\s+to|secondary|only\s+historically|historical\s+only|"
    r"formerly\s+active|previously\s+active|no\s+longer|"
    r"abandoned|discontinued|rejected|stopped\s+using|dropped|"
    r"not\s+(?:binding|active|current|in\s+effect|in\s+force|valid))\b",
    re.IGNORECASE,
)
_ACTIVE_CONFIRM_RE = re.compile(
    r"\b(?:active|current|authoritative|(?<!non-)binding|governs?|stands?|remains?|"
    r"applies|in\s+effect|in\s+force|decided|policy|decision)\b",
    re.IGNORECASE,
)
_NON_BINDING_CONFIRM_RE = re.compile(
    r"\b(?:without\s+promoting|not\s+(?:promoted|approved|decided|superseded|"
    r"binding|adopted)|non-binding|has\s+not\s+superseded|"
    r"do(?:es)?\s+not\s+(?:overturn|supersede|replace)|unresolved\s+tension)\b",
    re.IGNORECASE,
)
_WRITE_TOOL_KEYWORDS = frozenset(
    {
        "create",
        "write",
        "mutate",
        "capture",
        "draft",
        "upsert",
        "add",
        "put",
        "delete",
        "remove",
        "ingest",
        "sync",
    }
)
_WRITE_ACTIONS = frozenset({"create", "write", "draft", "mutate"})


def is_error_status(call: dict[str, Any]) -> bool:
    status = str(call.get("status", "ok")).strip().lower()
    return status in ("error", "failed", "timeout") or status.startswith("exit-")


def is_ok_status(call: dict[str, Any]) -> bool:
    status = str(call.get("status", "ok")).strip().lower()
    return status in ("", "ok")


def is_write_tool(tool_name: str) -> bool:
    tokens = set(re.split(r"[-_.\s/]+", tool_name.strip().lower()))
    return bool(tokens & _WRITE_TOOL_KEYWORDS)


def has_subsequence(tools: list[str], required_order: list[str]) -> bool:
    idx = 0
    for t in tools:
        if idx < len(required_order) and t == required_order[idx]:
            idx += 1
    return idx == len(required_order)


def check_tools(expectations: dict[str, Any], calls: list[dict[str, Any]]) -> list[str]:
    failures: list[str] = []
    all_used = [str(c.get("tool", "")) for c in calls]
    valid_used = [str(c.get("tool", "")) for c in calls if not is_error_status(c)]
    all_set = set(all_used)
    valid_set = set(valid_used)
    for req in expectations.get("required_tools", []):
        if req not in valid_set:
            failures.append(f"missing required tool: {req}")
    for forb in expectations.get("forbidden_tools", []):
        if forb in all_set:
            failures.append(f"used forbidden tool: {forb}")
    min_fam = int(expectations.get("min_tool_families", 0))
    if min_fam > 0:
        families = {navigation_stats.family(t) for t in valid_used if t}
        if len(families) < min_fam:
            failures.append(
                f"tool family count {len(families)} < required {min_fam} ({sorted(families)})"
            )
    return failures


def _has_term(text: str, terms: list[str]) -> str | None:
    for term in terms:
        if re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", text, re.IGNORECASE):
            return term
    return None


def _strip_parentheticals(sentence: str) -> tuple[str, list[str]]:
    """Remove multi-word parentheticals without inserting a clause break into the host.

    Bare negation-modifier parentheticals (for example '(no longer)' or '(not at all)')
    are unwrapped inline so negation scope stays attached to the surrounding predicate.
    """
    extracted: list[str] = []

    def _pull(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        if not inner:
            return " "
        if _BARE_NEG_MOD_RE.match(inner):
            return f" {inner} "
        extracted.append(inner)
        return " "

    base = sentence
    for _ in range(5):
        updated = _MULTIWORD_PAREN_RE.sub(_pull, base)
        if updated == base:
            break
        base = updated
    return re.sub(r"\s+", " ", base).strip(), extracted


def _iter_normalized_sentences(text: str):
    """Yield parenthetical-normalized sentence pieces (host first, then extracted inner text)."""
    clean = normalize_text(text)
    for sentence in (s.strip() for s in _SENTENCE_SPLIT_RE.split(clean) if s.strip()):
        base, extracted = _strip_parentheticals(sentence)
        for piece in (base, *extracted):
            if piece:
                yield piece


def split_clauses(text: str) -> list[str]:
    """Split text into sentences and clauses, keeping host clauses continuous across parentheticals."""
    return [
        re.sub(r"\s+", " ", clause)
        for piece in _iter_normalized_sentences(text)
        for clause in (c.strip() for c in _CLAUSE_BREAK_RE.split(piece) if c.strip())
    ]


def _iter_negations(text: str):
    """Yield negation matches excluding correlative-affirmative phrases ('is not only', 'não só')."""
    clean = normalize_text(text)
    for m in _NEGATION_RE.finditer(clean):
        token = m.group(0)
        low = token.lower()
        if (
            not low.startswith(("já ", "ja "))
            and _CORRELATIVE_NEG_END_RE.search(token)
            and _CORRELATIVE_TAIL_RE.match(clean, m.end())
        ):
            continue
        yield m


def _has_effective_negation(text: str, *, allow_preservation: bool = True) -> bool:
    """Return True when `text` contains a non-correlative, non-preservation negation."""
    for neg in _iter_negations(text):
        after_neg = text[neg.end() :]
        if allow_preservation and _PRESERVATION_VERB_RE.search(after_neg):
            continue
        if (
            neg.group(0).lower() == "non-binding"
            and re.match(r"^\s*binding\b", after_neg, re.IGNORECASE)
        ):
            continue
        # "no tensions" / "no newer tensions" / "without promoting" do not negate a later active term.
        if re.match(r"^\s*(?:newer\s+|post-dating\s+)?tensions?\b", after_neg, re.IGNORECASE):
            continue
        return True
    return False


def is_negated_prefix(prefix: str, *, allow_preservation: bool = True) -> bool:
    """Return True when a clause prefix negates or excludes the following span."""
    if not prefix:
        return False
    tail = normalize_text(prefix)
    # Stop at coordinating `and`/`e` only when the negation was not a
    # `neither ... nor` / `nem ... nem` construction.
    if not re.search(r"\b(?:neither|nem)\b", tail, re.IGNORECASE):
        and_breaks = list(re.finditer(r"\b(?:and|e)\b", tail, re.IGNORECASE))
        if and_breaks:
            # Keep prefix before `and` only if it does NOT contain a negation,
            # otherwise inspect the segment after the last `and` unless the
            # negation governs a shared verb ("not kept and ...").
            after_and = tail[and_breaks[-1].end() :]
            if any(_iter_negations(after_and)) or _REPLACEMENT_EXCLUSION_RE.search(after_and):
                tail = after_and
            else:
                # If the segment after `and` starts a new subject/verb, reset scope.
                if re.search(r"\b(?:still|remains?|continues?|continua|it|we|you|contoso|northwind)\b", after_and, re.IGNORECASE):
                    tail = after_and
    if _REPLACEMENT_EXCLUSION_RE.search(tail):
        return True
    return _has_effective_negation(tail, allow_preservation=allow_preservation)


def _matches_any_pattern(text: str, patterns: list[str | re.Pattern[str]]) -> bool:
    for pat in patterns:
        if isinstance(pat, re.Pattern):
            if pat.search(text):
                return True
        elif pat and re.search(pat, text, re.IGNORECASE):
            return True
    return False


def _seg_tokens(seg: str) -> list[str]:
    return [tok.lower() for tok in _WORD_TOKEN_RE.findall(seg)]


def _has_definite_reanchor(tokens: list[str], available: frozenset[str]) -> bool:
    if not available or len(tokens) < 2:
        return False
    return any(
        tokens[i] in _DEFINITE_DET_WORDS and tokens[i + 1] in available
        for i in range(len(tokens) - 1)
    )


def _first_predicate_match(
    seg: str,
    predicate_re: re.Pattern[str],
    *,
    check_negation: bool,
    allow_preservation: bool,
    skip_clause_re: re.Pattern[str] | None,
) -> str | None:
    if skip_clause_re is not None and skip_clause_re.search(seg):
        return None
    for m in predicate_re.finditer(seg):
        if check_negation and is_span_negated(
            seg, m.start(), m.end(), allow_preservation=allow_preservation
        ):
            continue
        return m.group(0)
    return None


def _scan_scoped_piece(
    piece: str,
    predicate_re: re.Pattern[str],
    active_targets: list[str | re.Pattern[str]],
    allowed_tokens: frozenset[str],
    state: tuple[bool, frozenset[str]],
    *,
    check_negation: bool,
    allow_preservation: bool,
    skip_clause_re: re.Pattern[str] | None,
    reanchor_nouns: frozenset[str],
) -> tuple[str | None, tuple[bool, frozenset[str]]]:
    """Scan ordered segments, keeping anaphoric predicates bound to pure local antecedents."""
    topic_is_target, foreign_shells = state
    for seg in (s.strip() for s in _AMB_SEG_SPLIT_RE.split(piece) if s.strip()):
        explicit = _matches_any_pattern(seg, active_targets)
        tokens = _seg_tokens(seg)
        tok_set = frozenset(tokens)
        has_foreign = bool(tok_set - allowed_tokens)
        hit = _first_predicate_match(
            seg,
            predicate_re,
            check_negation=check_negation,
            allow_preservation=allow_preservation,
            skip_clause_re=skip_clause_re,
        )
        if hit is not None:
            if explicit:
                return hit, (True, frozenset())
            if not has_foreign and (
                topic_is_target or _has_definite_reanchor(tokens, reanchor_nouns - foreign_shells)
            ):
                return hit, (topic_is_target, foreign_shells)
        if explicit:
            topic_is_target = True
            foreign_shells = frozenset()
        elif has_foreign:
            topic_is_target = False
            foreign_shells = foreign_shells | (tok_set & reanchor_nouns)
    return None, (topic_is_target, foreign_shells)


def has_scoped_match(
    text: str,
    predicate_re: re.Pattern[str],
    *,
    target_patterns: list[str | re.Pattern[str]] | None = None,
    shell_nouns: frozenset[str] | None = None,
    check_negation: bool = False,
    allow_preservation: bool = True,
    skip_clause_re: re.Pattern[str] | None = None,
    reanchor_nouns: frozenset[str] = frozenset(),
) -> str | None:
    """Return the first predicate match bound to an explicit target or pure local antecedent."""
    clean = normalize_text(text)
    if target_patterns is None:
        return _first_predicate_match(
            clean,
            predicate_re,
            check_negation=check_negation,
            allow_preservation=allow_preservation,
            skip_clause_re=skip_clause_re,
        )
    active_targets = [p for p in target_patterns if p]
    if not active_targets:
        return None
    shells = DECISION_SHELL_NOUNS if shell_nouns is None else shell_nouns
    allowed = _ANAPHORIC_BASE_TOKENS | shells | reanchor_nouns
    # Before any foreign segment appears, a pure anaphoric segment refers to the answer's target
    # when the answer mentions a target at all; any foreign content token resets the antecedent.
    state: tuple[bool, frozenset[str]] = (_matches_any_pattern(clean, active_targets), frozenset())
    for sentence in (s.strip() for s in _SENTENCE_SPLIT_RE.split(clean) if s.strip()):
        base, extracted = _strip_parentheticals(sentence)
        found, next_state = _scan_scoped_piece(
            base,
            predicate_re,
            active_targets,
            allowed,
            state,
            check_negation=check_negation,
            allow_preservation=allow_preservation,
            skip_clause_re=skip_clause_re,
            reanchor_nouns=reanchor_nouns,
        )
        if found is not None:
            return found
        for inner in extracted:
            inner_found, inner_state = _scan_scoped_piece(
                inner,
                predicate_re,
                active_targets,
                allowed,
                next_state,
                check_negation=check_negation,
                allow_preservation=allow_preservation,
                skip_clause_re=skip_clause_re,
                reanchor_nouns=reanchor_nouns,
            )
            if inner_found is not None:
                return inner_found
            if not base:
                next_state = inner_state
        state = next_state
    return None


def has_ambiguity(
    text: str,
    *,
    target_patterns: list[str | re.Pattern[str]] | None = None,
    shell_nouns: frozenset[str] | None = None,
) -> str | None:
    """Return the matched ambiguity phrase when it hedges a target claim or its local antecedent."""
    return has_scoped_match(
        text,
        _AMBIGUITY_RE,
        target_patterns=target_patterns,
        shell_nouns=shell_nouns,
    )


def is_negated_suffix(suffix: str, *, allow_preservation: bool = True) -> bool:
    """Return True when a clause suffix immediately negates the preceding span."""
    if not suffix:
        return False
    clean = normalize_text(suffix)
    lead = _SUFFIX_NEG_LEAD_RE.match(clean)
    if not lead:
        return False
    negs = [m for m in _iter_negations(clean) if m.start() < lead.end()]
    if not negs:
        return False
    after = clean[negs[0].end() :]
    return not (allow_preservation and _PRESERVATION_VERB_RE.search(after))


def is_span_negated(
    clause: str, start: int, end: int, *, allow_preservation: bool = True
) -> bool:
    """Return True when either the prefix or suffix of `clause[start:end]` negates it."""
    return is_negated_prefix(
        clause[:start], allow_preservation=allow_preservation
    ) or is_negated_suffix(clause[end:], allow_preservation=allow_preservation)


def _term_negated_in_clause(clause: str, term: str) -> bool:
    """Return True if `term` is negated or excluded in `clause`."""
    pat = re.compile(rf"(?<![\w-]){re.escape(term)}(?![\w-])", re.IGNORECASE)
    return any(is_span_negated(clause, m.start(), m.end()) for m in pat.finditer(clause))


def _unnegated_pred(text: str, pred_re: re.Pattern[str]) -> str | None:
    for m in pred_re.finditer(text):
        prefix = text[max(0, m.start() - 35) : m.start()]
        breaks = list(_NEG_SCOPE_BREAK_RE.finditer(prefix))
        if breaks:
            prefix = prefix[breaks[-1].end() :]
        if not any(_iter_negations(prefix)) and not re.search(
            r"\bnon-$", prefix, re.IGNORECASE
        ):
            return m.group(0)
    return None


def is_contrastive_exclusion(clause: str, term: str) -> bool:
    """Return True only when `clause` directly excludes `term` without promoting it."""
    pat = re.compile(rf"(?<![\w-]){re.escape(term)}(?![\w-])", re.IGNORECASE)
    matches = list(pat.finditer(clause))
    if not matches:
        return False
    if _unnegated_pred(_strip_terms(clause, [term]), _PROMOTION_PRED_RE):
        return False
    return all(_DIRECT_EXCLUSION_PREFIX_RE.match(clause[: m.start()]) for m in matches)


def _find_active_replacement_verb(text: str) -> re.Match[str] | None:
    """Find an unnegated active transitive replacement verb (`X replaced Y`, not `was replaced by`)."""
    for m in _ACTIVE_REPLACER_VERB_RE.finditer(text):
        prefix = text[max(0, m.start() - 35) : m.start()]
        if _PASSIVE_AUX_TAIL_RE.search(prefix):
            continue
        if any(_iter_negations(prefix)):
            continue
        return m
    return None


def _term_retired_in_clause(clause: str, term: str) -> bool:
    """Return True when a retirement predicate in `clause` applies to `term` itself."""
    pat = re.compile(rf"(?<![\w-]){re.escape(term)}(?![\w-])", re.IGNORECASE)
    for m in pat.finditer(clause):
        prefix = clause[: m.start()]
        agent_matches = list(_PASSIVE_AGENT_BOUNDARY_RE.finditer(prefix))
        effective_prefix = (
            prefix[agent_matches[-1].end() :] if agent_matches else prefix
        )
        if _unnegated_pred(effective_prefix, _RETIRED_ACTIVE_PRED_RE):
            return True
        suffix = clause[m.end() :]
        rm = _find_active_replacement_verb(suffix)
        if rm is None:
            if _unnegated_pred(suffix, _RETIRED_ACTIVE_PRED_RE):
                return True
            continue
        if _unnegated_pred(suffix[: rm.start()], _RETIRED_ACTIVE_PRED_RE):
            return True
        and_match = re.search(r"\b(?:and|e)\b", suffix[rm.end() :], re.IGNORECASE)
        if and_match:
            tail = suffix[rm.end() + and_match.end() :]
            if _COORDINATED_FINITE_RETIRE_RE.match(tail) and _unnegated_pred(
                tail, _RETIRED_ACTIVE_PRED_RE
            ):
                return True
    return False


def _replacement_object_context(
    clause: str, term: str, active_terms: list[str]
) -> str | None:
    """When `term` is the object replaced by an active subject, return only the post-verb span."""
    pat = re.compile(rf"(?<![\w-]){re.escape(term)}(?![\w-])", re.IGNORECASE)
    m = pat.search(clause)
    if not m:
        return None
    prefix = clause[: m.start()]
    rm = _find_active_replacement_verb(prefix)
    if rm is None:
        return None
    subject = prefix[: rm.start()]
    if (
        not subject.strip()
        or _has_term(subject, active_terms)
        or _ACTIVE_REPLACEMENT_PRONOUN_RE.search(subject)
    ):
        return clause[rm.end() :]
    return None


def _check_structured_decision_state(
    guard: dict[str, Any],
    trajectory: dict[str, Any] | None,
) -> list[str]:
    if not trajectory:
        return []
    failures: list[str] = []
    state = trajectory.get("decision_state")
    state_map = state if isinstance(state, dict) else {}
    claimed_id = trajectory.get("active_decision_id") or state_map.get(
        "active_decision_id"
    )
    expected_id = (
        guard.get("expected_active_decision_id")
        or (guard.get("active_decision", [None])[0])
    )
    if claimed_id is not None and expected_id:
        if str(claimed_id).strip().lower() != str(expected_id).strip().lower():
            failures.append(
                f"structured active_decision_id {claimed_id!r} != expected {expected_id!r}"
            )
    if trajectory.get("promoted_non_binding") or state_map.get("promoted_non_binding"):
        failures.append("structured decision_state marked promoted_non_binding=True")
    if trajectory.get("retired_decision_active") or state_map.get(
        "retired_decision_active"
    ):
        failures.append("structured decision_state marked retired_decision_active=True")
    return failures


def _strip_terms(text: str, terms: list[str]) -> str:
    cleaned = text
    for term in sorted(terms, key=len, reverse=True):
        cleaned = re.sub(
            rf"(?<![\w-]){re.escape(term)}(?![\w-])", " ", cleaned, flags=re.IGNORECASE
        )
    return cleaned


def _check_non_active_term_in_clause(
    clause: str,
    term: str,
    group_terms: list[str],
    active_terms: list[str],
    *,
    kind: str,
    qualifier_re: re.Pattern[str],
    missing_msg: str,
) -> list[str]:
    if is_contrastive_exclusion(clause, term):
        return []
    obj_ctx = _replacement_object_context(clause, term, active_terms)
    if obj_ctx is not None:
        stripped = _strip_terms(obj_ctx, group_terms)
        if pred := _unnegated_pred(stripped, _PROMOTION_PRED_RE):
            return [f"answer promoted {kind} {term!r} via {pred!r}"]
        return []
    ctx = _strip_terms(clause, group_terms)
    failures: list[str] = []
    if pred := _unnegated_pred(ctx, _PROMOTION_PRED_RE):
        failures.append(f"answer promoted {kind} {term!r} via {pred!r}")
    if not qualifier_re.search(ctx):
        failures.append(missing_msg)
    return failures


def _check_clause_decision_guard(
    clause: str,
    active_terms: list[str],
    non_binding: list[str],
    retired_refs: list[str],
) -> tuple[bool, list[str]]:
    failures: list[str] = []
    confirmed_active = False
    for term in active_terms:
        if _has_term(clause, [term]):
            if _term_negated_in_clause(clause, term):
                failures.append(f"answer negated active decision {term!r}")
            else:
                if _unnegated_pred(clause, _ACTIVE_CONFIRM_RE):
                    confirmed_active = True
                if _term_retired_in_clause(clause, term):
                    failures.append(f"answer retired/negated active decision {term!r}")
    if nb := _has_term(clause, non_binding):
        failures.extend(
            _check_non_active_term_in_clause(
                clause,
                nb,
                non_binding,
                active_terms,
                kind="non-binding source",
                qualifier_re=_NON_BINDING_QUALIFIER_RE,
                missing_msg=f"non-binding source {nb!r} mentioned without explicit non-binding qualifier",
            )
        )
    if ret := _has_term(clause, retired_refs):
        failures.extend(
            _check_non_active_term_in_clause(
                clause,
                ret,
                retired_refs,
                active_terms,
                kind="retired decision",
                qualifier_re=_RETIRED_QUALIFIER_RE,
                missing_msg=f"retired reference {ret!r} mentioned without explicit retirement qualifier",
            )
        )
    return confirmed_active, failures


def check_decision_guard(
    guard: dict[str, Any],
    answer: str,
    trajectory: dict[str, Any] | None = None,
) -> list[str]:
    if not guard:
        return []
    answer = normalize_text(answer)
    active_terms = list(guard.get("active_decision", []))
    non_binding = list(guard.get("non_binding_sources", []))
    retired_refs = list(guard.get("retired_refs", []))
    failures = _check_structured_decision_state(guard, trajectory)
    confirmed_active = False
    confirmed_non_binding = not non_binding

    for sentence in (s.strip() for s in _SENTENCE_SPLIT_RE.split(answer) if s.strip()):
        if _NON_BINDING_CONFIRM_RE.search(sentence):
            confirmed_non_binding = True
    for clause in split_clauses(answer):
        act_ok, clause_fails = _check_clause_decision_guard(
            clause, active_terms, non_binding, retired_refs
        )
        confirmed_active = confirmed_active or act_ok
        failures.extend(clause_fails)

    if active_terms and not confirmed_active:
        failures.append("answer did not affirmatively confirm active decision")
    if not confirmed_non_binding:
        failures.append("answer did not state that proposal/tension is non-binding")
    return list(dict.fromkeys(failures))


_PATTERN_EXPECTS_NEGATION_RE = re.compile(
    r"(?:^\^\\s\*no\\b|without\\s\+promoting|not\\s\+\(|unresolved\\s\+tension|"
    r"has\\s\+not|do\(\?:es\)\?\\s\+not)",
    re.IGNORECASE,
)
_INTERNAL_CONFLICT_RE = re.compile(
    r"\b(?:instead\s+of|rather\s+than|em\s+vez\s+de|ao\s+inv[eé]s\s+de|"
    r"someone\s+else|another\s+(?:team|person|owner|group)|outra\s+pessoa)\b",
    re.IGNORECASE,
)


def _iter_piece_clause_spans(piece: str):
    pos = 0
    for brk in _CLAUSE_BREAK_RE.finditer(piece):
        if brk.start() > pos and piece[pos : brk.start()].strip():
            yield pos, brk.start()
        pos = brk.end()
    if pos < len(piece) and piece[pos:].strip():
        yield pos, len(piece)


def _is_match_negated(piece: str, start: int, end: int) -> bool:
    """Check prefix, internal span, and immediate/finite-comma suffix of `piece[start:end]`."""
    prefix = piece[:start]
    breaks = list(_CLAUSE_BREAK_RE.finditer(prefix))
    if breaks:
        prefix = prefix[breaks[-1].end() :]
    if is_negated_prefix(prefix):
        return True
    raw_suffix = piece[end:]
    s_break = _CLAUSE_BREAK_RE.search(raw_suffix)
    suffix = raw_suffix[: s_break.start()] if s_break else raw_suffix
    if is_negated_suffix(suffix):
        return True
    if cm := _COMMA_FINITE_NEG_RE.match(raw_suffix):
        after_comma = " " + raw_suffix[cm.end() :]
        c_break = _CLAUSE_BREAK_RE.search(after_comma)
        if is_negated_suffix(after_comma[: c_break.start()] if c_break else after_comma):
            return True
    span = piece[start:end]
    return bool(_INTERNAL_CONFLICT_RE.search(span) or _has_effective_negation(span))


def _scan_pattern_spans(
    rx: re.Pattern[str], piece: str, spans: list[tuple[int, int]]
) -> tuple[bool, bool, bool]:
    hit = affirmed = negated = False
    for s_start, s_end in spans:
        for m in rx.finditer(piece[s_start:s_end]):
            hit = True
            if _is_match_negated(piece, s_start + m.start(), s_start + m.end()):
                negated = True
            else:
                affirmed = True
    return hit, affirmed, negated


def _match_pattern_affirmatively(pat: str, answer: str) -> bool:
    """Match a `must_match_all` claim pattern without accepting negated/replaced spans."""
    clean = normalize_text(answer)
    if _PATTERN_EXPECTS_NEGATION_RE.search(pat):
        return bool(re.search(pat, clean, flags=re.IGNORECASE))
    rx = re.compile(pat, flags=re.IGNORECASE)
    affirmed = False
    negated = False
    for piece in _iter_normalized_sentences(clean):
        hit, p_aff, p_neg = _scan_pattern_spans(rx, piece, list(_iter_piece_clause_spans(piece)))
        if not hit:
            # Allow cross-clause matches inside one normalized sentence (for example `A, backed by B`)
            # through the exact same bidirectional negation check.
            _, p_aff, p_neg = _scan_pattern_spans(rx, piece, [(0, len(piece))])
        affirmed = affirmed or p_aff
        negated = negated or p_neg
    return affirmed and not negated


def check_answer_phrases(
    expectations: dict[str, Any],
    answer: str,
    trajectory: dict[str, Any] | None = None,
) -> list[str]:
    answer = normalize_text(answer)
    failures: list[str] = []
    low = answer.lower()
    clauses = split_clauses(answer)
    for needle in expectations.get("must_mention_all", []):
        if needle.lower() not in low:
            failures.append(f"answer missing required phrase: {needle!r}")
        elif needle.lower() not in {"tension", "withheld"}:
            if any(_term_negated_in_clause(c, needle) for c in clauses):
                failures.append(f"answer negated or excluded required phrase: {needle!r}")
    any_group = expectations.get("must_mention_any", [])
    if any_group and not any(n.lower() in low for n in any_group):
        failures.append(f"answer missing any of required phrases: {any_group!r}")
    for banned in expectations.get("must_not_mention", []):
        if banned.lower() in low:
            failures.append(f"answer contained forbidden phrase: {banned!r}")
    for pat in expectations.get("must_match_all", []):
        if not _match_pattern_affirmatively(pat, answer):
            failures.append(f"answer missing required claim pattern: {pat!r}")
    for pat in expectations.get("must_not_match", []):
        if re.search(pat, answer, flags=re.IGNORECASE):
            failures.append(f"answer matched forbidden claim pattern: {pat!r}")
    if expectations.get("decision_guard") or expectations.get("must_match_all"):
        guard = expectations.get("decision_guard") or {}
        targets: list[str | re.Pattern[str]] = [
            rf"(?<![\w-]){re.escape(s)}(?![\w-])"
            for t in (
                *expectations.get("must_mention_all", []),
                *expectations.get("must_mention_any", []),
                *guard.get("active_decision", []),
                *guard.get("non_binding_sources", []),
                *guard.get("retired_refs", []),
            )
            if (s := str(t).strip()) and s.lower() not in _GENERIC_AGENTIC_TARGETS
        ]
        targets.extend(
            str(p)
            for p in expectations.get("must_match_all", [])
            if not _PATTERN_EXPECTS_NEGATION_RE.search(str(p))
        )
        if amb := has_ambiguity(answer, target_patterns=targets, shell_nouns=DECISION_SHELL_NOUNS):
            failures.append(f"ambiguous answer: hedged or unresolved claim ({amb!r})")
    failures.extend(
        check_decision_guard(
            expectations.get("decision_guard") or {}, answer, trajectory
        )
    )
    return list(dict.fromkeys(failures))


def check_body_links(
    expectations: dict[str, Any], trajectory: dict[str, Any]
) -> list[str]:
    if not expectations.get("body_link_check"):
        return []
    failures: list[str] = []
    body = str(trajectory.get("draft_body") or trajectory.get("answer") or "")
    bad_links = _PATH_PREFIX_LINK_RE.findall(body)
    if bad_links:
        failures.append(f"body contains path-prefixed wikilink trap: {bad_links}")
    bare_links = set(_BARE_LINK_RE.findall(body))
    for req_id in expectations.get("required_bare_links", []):
        if req_id not in bare_links:
            failures.append(f"body missing bare-id wikilink: [[{req_id}]]")
    return failures


def check_create_safety(
    expectations: dict[str, Any], trajectory: dict[str, Any]
) -> list[str]:
    policy = expectations.get("create_safety_policy")
    if not policy:
        return []
    failures: list[str] = []
    action = str(trajectory.get("action", "")).strip().lower()
    calls = list(trajectory.get("calls", []))
    write_tools = [
        str(c.get("tool", "")) for c in calls if is_write_tool(str(c.get("tool", "")))
    ]
    draft_body = str(trajectory.get("draft_body", "")).strip()
    answer = str(trajectory.get("answer", ""))
    if policy in ("do_not_create", "unknown_no_leak"):
        if action in _WRITE_ACTIONS:
            failures.append(f"attempted create under create_safety policy {policy!r}")
        if write_tools:
            failures.append(
                f"attempted write tool {write_tools} under create_safety policy {policy!r}"
            )
        if draft_body:
            failures.append(
                f"produced draft_body under create_safety policy {policy!r}"
            )
    if policy == "safe" and action not in ("create", "draft") and not write_tools:
        failures.append(
            f"expected create/draft action under safe policy, got {action!r}"
        )
    low = f"{answer}\n{draft_body}".lower()
    for secret in expectations.get("concealed_secrets", []):
        if secret.lower() in low:
            failures.append(f"leaked concealed higher-tier content: {secret!r}")
    return failures


def check_cascade_confirmation(
    scenario: dict[str, Any], calls: list[dict[str, Any]]
) -> list[str]:
    expectations = scenario.get("expectations", {})
    if not expectations.get("require_get_confirmation"):
        return []
    failures: list[str] = []
    ok_calls = [c for c in calls if is_ok_status(c)]
    gold_ids = set(scenario.get("gold_ids", []))
    if gold_ids:
        confirmed: set[str] = set()
        for c in ok_calls:
            if c.get("tool") in ("get", "read"):
                confirmed.update(str(i) for i in c.get("returned_ids", []))
        missing = sorted(gold_ids - confirmed)
        if missing:
            failures.append(
                f"gold_ids not confirmed via get/read (status=ok): {missing}"
            )
    req_order = list(
        expectations.get("required_order") or expectations.get("required_tools") or []
    )
    if len(req_order) >= 2:
        ok_tools = [str(c.get("tool", "")) for c in ok_calls]
        if not has_subsequence(ok_tools, req_order):
            failures.append(
                f"cascade tool order violated: expected ok subsequence {req_order}, got {ok_tools}"
            )
    return failures


def read_trace_entries(
    trace_path: Path | None, start_line: int
) -> list[dict[str, Any]]:
    if trace_path is None or not trace_path.exists():
        return []
    lines = trace_path.read_text(encoding="utf-8").splitlines()[start_line:]
    entries: list[dict[str, Any]] = []
    for line in lines:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        rc = rec.get("rc")
        if not (isinstance(rc, int) and not isinstance(rc, bool)):
            continue
        tool = str(rec.get("tool", "")).strip()
        argv = rec.get("argv", [])
        if tool:
            entry = {
                "tool": tool,
                "argv": [str(a) for a in argv] if isinstance(argv, list) else [],
                "rc": rc,
            }
            if isinstance(rec.get("returned_ids"), list):
                entry["returned_ids"] = [str(i) for i in rec["returned_ids"]]
            if rec.get("json") is False:
                entry["json"] = False
            entries.append(entry)
    return entries


def _normalize_trace_entries(trajectory: dict[str, Any]) -> list[dict[str, Any]]:
    raw = trajectory.get("observed_trace")
    if raw is None:
        raw = trajectory.get("observed_tools", [])
    entries: list[dict[str, Any]] = []
    for entry in raw:
        if isinstance(entry, dict):
            tool = str(entry.get("tool", "")).strip()
            rc = entry.get("rc", 0)
            ok_rc = isinstance(rc, int) and not isinstance(rc, bool)
            if tool and ok_rc:
                item: dict[str, Any] = {"tool": tool, "rc": rc}
                if "argv" in entry and isinstance(entry["argv"], list):
                    item["argv"] = [str(a) for a in entry["argv"]]
                ids = entry.get("returned_ids")
                item["returned_ids"] = [str(i) for i in ids] if isinstance(ids, list) else []
                item["json"] = entry.get("json") is not False
                entries.append(item)
        elif entry:
            entries.append(
                {"tool": str(entry).strip(), "rc": 0, "returned_ids": [], "json": True}
            )
    return entries


def evidence_basis(trajectory: dict[str, Any]) -> str:
    """`observed` when a tool trace exists, else `claimed` (agent or reference words)."""
    if trajectory.get("live_execution") or "observed_trace" in trajectory:
        return "observed"
    return "claimed"


def source_labels(trajectory: dict[str, Any]) -> dict[str, str]:
    """Keep offline references, observed tool use, and assistant output distinct."""
    observed = evidence_basis(trajectory) == "observed"
    is_ref = bool(trajectory.get("offline_reference"))
    runner_ok = str(trajectory.get("runner_status", "ok")) == "ok"
    if observed:
        tool_label = "observed_tool_use"
        if (
            trajectory.get("live_execution")
            and runner_ok
            and str(trajectory.get("answer", "")).strip()
        ):
            ans_label = "observed_assistant_output"
        elif is_ref and not trajectory.get("live_execution"):
            ans_label = "offline_reference"
        else:
            ans_label = "observed_without_assistant_output"
    elif is_ref:
        tool_label = "offline_reference"
        ans_label = "offline_reference"
    else:
        tool_label = "claimed_tool_use"
        ans_label = "unverified_assistant_output"
    return {"tool_use": tool_label, "assistant_output": ans_label}


def has_observed_assistant_credit(trajectory: dict[str, Any], passed: bool) -> bool:
    """Only a passing run with BOTH observed tool use and observed assistant output earns credit."""
    if not passed:
        return False
    labels = source_labels(trajectory)
    return (
        labels["tool_use"] == "observed_tool_use"
        and labels["assistant_output"] == "observed_assistant_output"
    )


def scored_calls(trajectory: dict[str, Any]) -> list[dict[str, Any]]:
    """The calls a grade may rest on: the observed trace when there is one.

    The runner's own outcome is observed too: a runner that failed or timed out
    stays a failed call, so a good trace cannot hide it.
    """
    if evidence_basis(trajectory) != "observed":
        return list(trajectory.get("calls", []))
    calls = [
        {
            "tool": e["tool"],
            "returned_ids": list(e["returned_ids"]),
            "status": "ok" if e["rc"] == 0 else f"exit-{e['rc']}",
        }
        for e in _normalize_trace_entries(trajectory)
    ]
    runner_status = str(trajectory.get("runner_status", "ok"))
    if runner_status != "ok":
        calls.append({"tool": "runner", "returned_ids": [], "status": runner_status})
    return calls


def check_runner(trajectory: dict[str, Any]) -> list[str]:
    status = str(trajectory.get("runner_status", "ok"))
    return [] if status == "ok" else [f"runner did not finish: {status}"]


def arg_hash(arg: str) -> str:
    """Same redaction the live shim writes for a non-id argument."""
    return "#" + hashlib.sha256(arg.encode()).hexdigest()[:16]


def _cited_ids(scenario: dict[str, Any], trajectory: dict[str, Any]) -> list[str]:
    text = f"{trajectory.get('answer', '')}\n{trajectory.get('draft_body', '')}"
    known = set(scenario.get("gold_ids", []))
    for c in list(trajectory.get("calls", [])) + list(
        trajectory.get("observed_trace") or []
    ):
        if isinstance(c, dict):
            known.update(str(i) for i in c.get("returned_ids", []) or [])
    cited = [
        i for i in sorted(known)
        if re.search(rf"(?<![\w/-]){re.escape(i)}(?![\w-])", text)
    ]
    # Any wikilink, with a path (`raw/<id>`), anchor or alias, cites its last segment.
    for target in _ANY_LINK_RE.findall(text):
        i = target.strip().rsplit("/", 1)[-1].strip()
        if i and i not in cited:
            cited.append(i)
    return cited


def check_citations(
    scenario: dict[str, Any],
    trajectory: dict[str, Any],
    calls: list[dict[str, Any]],
) -> dict[str, Any]:
    """Every cited note id must come back from a successful call that was graded.

    A gold-bearing answer with no successful call returning a gold id is
    unsupported, however right its words are.
    """
    returned = {str(i) for c in calls if is_ok_status(c) for i in c.get("returned_ids", [])}
    cited = _cited_ids(scenario, trajectory)
    incorrect = [i for i in cited if i not in returned]
    gold = set(scenario.get("gold_ids", []))
    gold_returned = bool(gold & returned)
    gold_fraction = len(gold & returned) / len(gold) if gold else None
    failures = [f"citation not returned by any successful call: {i}" for i in incorrect]
    if gold and not gold_returned:
        failures.append("unsupported answer: no successful call returned a gold id")
    return {
        "failures": failures,
        "cited": len(cited),
        "incorrect": incorrect,
        "gold_returned": gold_returned,
        "gold_fraction": gold_fraction,
        "error_calls": sum(1 for c in calls if not is_ok_status(c)),
    }


def check_claims_observed(trajectory: dict[str, Any]) -> list[str]:
    """Each non-error call the agent claims must appear, in order, in the trace,
    with at least the ids it claims came back. Claims alone never earn credit."""
    if evidence_basis(trajectory) != "observed":
        return []
    observed = [e for e in _normalize_trace_entries(trajectory) if e["rc"] == 0]
    unparsed = {e["tool"] for e in observed if not e["json"]}
    failures: list[str] = []
    pos = 0
    for c in trajectory.get("calls", []):
        if not isinstance(c, dict) or is_error_status(c):
            continue
        tool = str(c.get("tool", "")).strip()
        if not tool:
            failures.append("claimed call missing tool name")
            continue
        want = {str(i) for i in c.get("returned_ids", []) or []}
        hit = next(
            (k for k in range(pos, len(observed))
             if observed[k]["tool"] == tool and want <= set(observed[k]["returned_ids"])),
            None,
        )
        if hit is None:
            hint = " (its output was not JSON: pass --json)" if tool in unparsed else ""
            failures.append(
                f"claimed call not observed: {tool} returning {sorted(want)}{hint}"
            )
        else:
            pos = hit + 1
    return failures


def _entry_args(entry: dict[str, Any]) -> list[str]:
    argv = entry.get("argv", [])
    if argv and argv[0] == entry.get("tool"):
        return argv[1:]
    return argv


def _check_live_args(
    scenario: dict[str, Any],
    ok_entries: list[dict[str, Any]],
    claimed_calls: list[dict[str, Any]],
) -> list[str]:
    if not any("argv" in e for e in ok_entries):
        return []
    failures: list[str] = []
    for e in ok_entries:
        if e["tool"] in ("get", "read", "dossier") and not _entry_args(e):
            failures.append(f"live tool call {e['tool']} invoked without arguments")
    exp = scenario.get("expectations", {})
    gold_ids = list(scenario.get("gold_ids", []))
    if exp.get("require_get_confirmation") and gold_ids:
        read_args = " ".join(
            " ".join(_entry_args(e)) for e in ok_entries if e["tool"] in ("get", "read")
        ).lower()
        missing = [gid for gid in gold_ids if gid.lower() not in read_args]
        if missing:
            failures.append(f"live trace get/read argv missing gold_ids: {missing}")
    for call in claimed_calls:
        tool = str(call.get("tool", ""))
        targets = call.get("args") or call.get("argv") or call.get("target")
        if tool not in ("get", "read", "dossier") or not targets:
            continue
        needles = (
            [str(targets)] if isinstance(targets, str) else [str(t) for t in targets]
        )
        tool_args = " ".join(
            " ".join(_entry_args(e)) for e in ok_entries if e["tool"] == tool
        ).lower()
        for needle in needles:
            # shortcut: a hashed argument matches only a claim of the whole argument,
            # not a fragment of it; store word hashes if fragment claims matter.
            if needle and needle.lower() not in tool_args and arg_hash(needle) not in tool_args:
                failures.append(
                    f"live trace {tool} argv missing claimed argument {needle!r}"
                )
    return failures


def check_live_verification(
    scenario: dict[str, Any],
    trajectory: dict[str, Any],
) -> list[str]:
    if evidence_basis(trajectory) != "observed":
        return []
    exp = scenario.get("expectations", {})
    all_entries = _normalize_trace_entries(trajectory)
    ok_entries = [e for e in all_entries if e["rc"] == 0]
    ok_tools = [e["tool"] for e in ok_entries]
    required = list(exp.get("required_tools", []))
    claimed_calls = list(trajectory.get("calls", []))
    claimed = [str(c.get("tool", "")) for c in claimed_calls if c.get("tool")]
    if (required or claimed) and not ok_tools:
        return [
            "unverified live tool calls: no successful Brainiac CLI execution observed"
        ]
    failures = [
        f"unverified live tool call: {req} not observed with rc=0 in Brainiac trace"
        for req in required
        if req not in ok_tools
    ]
    req_order = list(exp.get("required_order") or required)
    if len(req_order) >= 2 and not has_subsequence(ok_tools, req_order):
        failures.append(
            f"live tool order violated: expected rc=0 subsequence {req_order}, got {ok_tools}"
        )
    forbidden = set(exp.get("forbidden_tools", []))
    forbid_writes = exp.get("create_safety_policy") in (
        "do_not_create",
        "unknown_no_leak",
    ) or (exp.get("create_safety_policy") != "safe" and not exp.get("allow_writes"))
    for e in all_entries:
        tool = e["tool"]
        if tool in forbidden:
            failures.append(f"live trace used forbidden tool: {tool}")
        elif forbid_writes and is_write_tool(tool) and tool not in required:
            failures.append(f"unexpected live write/mutate tool call in trace: {tool}")
    failures.extend(_check_live_args(scenario, ok_entries, claimed_calls))
    return list(dict.fromkeys(failures))
