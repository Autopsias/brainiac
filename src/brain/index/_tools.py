"""Index tool-query methods."""
from __future__ import annotations

import sqlite3
import time
from bisect import bisect_right
from collections.abc import Collection
from itertools import accumulate
from typing import Any, Callable

from .. import classification as cls_mod
from ..index_stages.retirement import RETIRED_PREDICATE
from ..provenance import (
    CONVERSATION_KEY,
    SENDER_KEY,
    header_row_fields,
    parse_index_frontmatter,
)
from ..retrieval import reader_scope
from ._settings import (
    GREP_REGEX_TIMEOUT_S,
    MAX_GREP_PATTERN_LEN,
    GrepPatternError,
    _boilerplate_patterns,
    _matches_boilerplate_pattern,
)
from ._shared import stored_verdict
from .protocols import HostBound

#: PV-02: frontmatter keys ``bases_query`` may filter on beyond the fixed
#: columns. Each maps to a ``json_extract`` over ``notes.frontmatter`` whose
#: JSON PATH is a BOUND parameter, so the key never reaches the SQL text.
_FRONTMATTER_FILTERS = {
    CONVERSATION_KEY: f'$."{CONVERSATION_KEY}"',
    SENDER_KEY: f'$."{SENDER_KEY}"',
    "provenance.produced_by": '$."provenance.produced_by"',
}


def _grep_whole_word(escaped: str) -> str:
    """SF-01: wrap an escaped grep term so it matches a WHOLE word — 'gama'
    must not hit 'argamassas' or the 'Gama' inside 'Vasco da Gama'.
    `(?<!\\w)`/`(?!\\w)` works on stdlib `re` and the `regex` engine alike,
    and on accented words (`\\w` is Unicode-aware under both). Only used for
    non-regex patterns — `regex=True` compiles the caller's pattern
    untouched, so substring matching stays available behind that switch."""
    return f"(?<!\\w){escaped}(?!\\w)"


def _grep_fts_query(pattern: str, terms: list[str], multi: bool, regex: bool) -> str | None:
    """An FTS5 query matching a SUPERSET of a literal grep's notes, else None.

    Measured 2026-09-18, reference vault: regex-scanning all 5,846 bodies cost
    ``grep gama`` 5.6 s; FTS5 names the candidate bodies first and it is 1.5 s,
    output byte-identical — the regex still decides every match. Superset
    because a whole-word literal hit is its tokens adjacent and in order (an
    FTS5 phrase), split by the SAME tokenizer as the body; FTS5 is only ever
    broader (folds diacritics, spans line breaks).

    ponytail: no ASCII letter/digit in a part -> None (full scan), since the
    phrase could tokenize to nothing. Ceiling: IGNORECASE equates İ ı ſ K with
    i/s/k and FTS5 may not; full-scan non-ASCII patterns if that ever matters.
    """
    parts = terms if multi else [pattern]
    if regex or not all(any(c.isascii() and c.isalnum() for c in p) for p in parts):
        return None
    return "body : (" + " OR ".join('"' + p.replace('"', '""') + '"' for p in parts) + ")"


#: Total wall-clock budget for ONE grep call. GREP_REGEX_TIMEOUT_S bounds a
#: single line; this bounds the whole scan, so a backtracking pattern times
#: out per call instead of per line across every line of the vault.
GREP_TOTAL_BUDGET_S = 20.0


def _grep_whole_text(
    text: str, rxs: list[Any], over_budget: Callable[[], None],
) -> tuple[list[str], int] | None:
    """(matched lines, patterns that matched) from one pass per pattern over the
    whole text; None when a pass runs out of time, so the caller reads line by
    line — a timeout is never "no match". Only for literal patterns without a
    line break: no match of theirs can cross a line."""
    found = []
    for x in rxs:
        try:
            found.append([m.start() for m in x.finditer(text, timeout=GREP_REGEX_TIMEOUT_S)])
        except TimeoutError:
            return None
        over_budget()
    if not any(found):
        return [], 0
    starts = list(accumulate(map(len, text.splitlines(keepends=True)), initial=0))
    lines = text.splitlines()
    hit = sorted({bisect_right(starts, at) - 1 for ats in found for at in ats})
    return [lines[i] for i in hit], sum(1 for ats in found if ats)


class ToolService(HostBound):
    """Index tool-query methods."""

    def _grep_rows(self, include_retired: bool = False, fts_q: str | None = None) -> list[Any]:
        """Every LIVE note as
        ``(id,title,classification,zone,path,body,concealment,frontmatter,is_latest_version)``.

        Its own method only so :meth:`grep` stays inside the function-length
        ratchet; nothing else calls it.

        Retired versions are dropped here, in SQL and so before matching,
        unless ``include_retired`` — the same ``RETIRED_PREDICATE`` ``search``
        and ``recent`` use, never a second definition. grep used to scan every
        note: measured 2026-09-11 on the reference vault, ``grep gama`` returned
        12 cosbridge rows and 11 of them were retired copies of one email, with
        no field on the row to say so. The row now carries
        ``is_latest_version`` for a caller who asks for the retired ones.

        FALSE POSITIVE (scanner: string-built SQL): the interpolations are
        ``_concealment_sql()``, which returns one of two module literals — the
        column name, or ``''`` on an index that predates it — and
        ``RETIRED_PREDICATE``, a module constant. No caller input reaches the
        SQL text. See ``_schema._concealment_sql``.
        """
        live = "1" if include_retired else f"NOT {RETIRED_PREDICATE}"
        sql = ("SELECT n.id,n.title,n.classification,n.zone,n.path,n.body,"
               f"{self._host._concealment_sql()},{self._host._frontmatter_sql()},"
               f"n.is_latest_version FROM notes AS n WHERE {live}")
        if fts_q is not None:  # BOUND, never interpolated
            try:
                return self._host.conn.execute(  # nosec B608
                    sql + " AND n.rowid IN (SELECT rowid FROM notes_fts"
                    " WHERE notes_fts MATCH ?)", (fts_q,)).fetchall()
            except sqlite3.OperationalError:
                pass  # no FTS table / unparseable phrase: the full scan is always correct
        return self._host.conn.execute(sql).fetchall()  # nosec B608

    def _grep_snippet(self, line: str, rxs: list[Any], n: int = 160) -> str:
        """The matched line, windowed AROUND the actual match — not just the
        first ``n`` chars from the start. A plain-truncated snippet used to
        silently drop the match itself off a long line, which made the
        whole-word grep fix (SF-01) look like it had missed rows it had
        actually matched correctly."""
        s = " ".join(line.split())
        m = None
        for rx in rxs:
            m = self._host._grep_bounded_search(rx, s)
            if m:
                break
        if m is None:
            return s[:n] + ("…" if len(s) > n else "")
        start = max(0, min(m.start() - n // 2, max(0, len(s) - n)))
        end = min(len(s), start + n)
        return (("…" if start > 0 else "") + s[start:end]
                + ("…" if end < len(s) else ""))

    def _grep_line_by_line(
        self, text: str, rxs: list[Any], over_budget: Callable[[], None],
    ) -> tuple[list[str], int]:
        """(matched lines, patterns that matched), one bounded search per line."""
        matches = []
        for ln in text.splitlines():
            over_budget()
            if any(self._host._grep_bounded_search(x, ln) for x in rxs):
                matches.append(ln)
        return matches, sum(
            1 for x in rxs if any(self._host._grep_bounded_search(x, ln) for ln in matches))

    def _grep_row_hit(
        self, r: Any, rxs: list[Any], multi: bool, over_budget: Callable[[], None],
        whole: bool = False,
    ) -> dict[str, Any] | None:
        """Match one note row's body; the result dict, or None. ``whole`` reads
        the body once; without it, and after a timeout, line by line."""
        over_budget()
        text = r[5] or ""
        found = _grep_whole_text(text, rxs, over_budget) if whole else None
        matches, distinct = found or self._grep_line_by_line(text, rxs, over_budget)
        if not matches:
            return None
        return {
            "id": r[0], "title": r[1], "classification": r[2],
            "zone": r[3], "path": r[4], "vault_path": self._host._vault_path(r[4]),
            "match_count": len(matches), "terms_matched": distinct if multi else 1,
            "snippet": self._host._grep_snippet(matches[0], rxs),
            "source": "grep",
            "concealment": stored_verdict(r[6]),
            **header_row_fields(r[7]),
            "is_latest_version": str(r[8] or ""),
        }

    @reader_scope.fresh
    def grep(
        self, pattern: str, *, k: int = 20, ignore_case: bool = True,
        regex: bool = False, max_tier: str | None = None, include_retired: bool = False,
        exclude_ids: Collection[str] = (),
    ) -> list[dict[str, Any]]:
        """Lexical-first exact/regex scan over note bodies — NO embedding.

        The agent's lexical-first entry point: it never embeds the query, so it
        is the cheap first probe before escalating to :meth:`hybrid_search`.
        Returns note-shaped dicts (filterable by the CLI egress gate) with the
        first matching line as the snippet and a match count.

        ``max_tier`` drops above-ceiling notes BEFORE matching, which is a
        different guarantee from the egress gate that runs afterwards. grep is
        the one read verb where the CALLER chooses the pattern, so a
        post-match filter turns the result into an oracle: the caller cannot
        read a withheld body, but it can still binary-search that body's
        contents from how many rows the gate removed and which survivors moved
        rank. Dropping the note pre-match means an above-ceiling note is
        indistinguishable from a note that does not exist. ``None`` keeps the
        historical post-match-only behaviour (the CLI path, whose
        ``egress.withheld`` footer is asserted by
        tests/test_egress_per_subcommand.py::test_grep_gates); the MCP broker
        passes its resolved ceiling. Added by closed-stacks S02.
        ``exclude_ids`` drops, in the same step, the notes that a level conflict
        hides before the index shows it.

        Bounded against ReDoS / resource exhaustion (RET-04 hardening):
        ``pattern`` is length-capped (:data:`MAX_GREP_PATTERN_LEN`) before
        compilation, and every match is wall-clock-bounded
        (:data:`GREP_REGEX_TIMEOUT_S`) when the optional `regex` engine is
        installed — see :func:`_grep_bounded_search`.
        """
        if len(pattern) > MAX_GREP_PATTERN_LEN:
            raise GrepPatternError(
                f"grep pattern too long ({len(pattern)} chars; max "
                f"{MAX_GREP_PATTERN_LEN}) — refusing to compile "
                "(ReDoS / resource-exhaustion guard)"
            )
        # M-1: without the `regex` engine, a user-supplied --regex pattern has
        # NO wall-clock bound (stdlib `re` can hang on catastrophic backtracking
        # even under MAX_GREP_PATTERN_LEN, e.g. `(a+)+$`). Refuse explicit regex
        # mode outright on the minimal build rather than silently degrading to
        # an unbounded engine (VM-reachable surface).
        if regex and not self._host._grep_has_timeout():
            raise GrepPatternError(
                "grep --regex requires the 'regex' engine (pip install "
                "'brainiac-cli[index]') for a bounded match timeout; "
                "the minimal build has no ReDoS-safe regex path"
            )
        _re = self._host._grep_engine()  # the timeout-capable `regex` engine when available, else stdlib re

        flags = _re.IGNORECASE if ignore_case else 0
        # Multi-word NATURAL-LANGUAGE handling: a literal full-question pattern
        # never matches a line verbatim, so a non-regex multi-token query is
        # treated as OR-of-terms (significant tokens only) and ranked by how many
        # DISTINCT terms a note hits, then total matches. Single-token and
        # explicit --regex patterns keep exact literal/regex behaviour (so the
        # tool's precise-pattern contract — and its tests — are unchanged).
        _STOP = {"the", "a", "an", "of", "to", "is", "are", "was", "were", "what",
                 "which", "who", "and", "or", "for", "on", "in", "about", "que",
                 "qual", "quais", "foi", "sobre", "ele", "ela", "com", "para",
                 "uma", "dos", "das", "no", "na", "em", "se", "de", "do", "da"}
        terms: list[str] = []
        if not regex:
            terms = [t for t in _re.split(r"\W+", pattern, flags=_re.UNICODE)
                     if len(t) > 2 and t.lower() not in _STOP]
        multi = (not regex) and len(terms) > 1
        if multi:
            rxs = [_re.compile(_grep_whole_word(_re.escape(t)), flags) for t in terms]
        else:
            try:
                rx = _re.compile(pattern if regex else _grep_whole_word(_re.escape(pattern)), flags)
            except _re.error:
                rx = _re.compile(_re.escape(pattern), flags)
            rxs = [rx]
        rows = self._host._grep_rows(include_retired, _grep_fts_query(pattern, terms, multi, regex))
        if max_tier is not None:
            allows = cls_mod.ClassificationFilter(max_tier=max_tier).allows
            rows = [r for r in rows if r[0] not in exclude_ids and allows(r[2])]
        whole = (not regex and pattern.splitlines() == [pattern]  # no "" and no line break
                 and self._host._grep_has_timeout())
        out: list[dict[str, Any]] = []
        deadline = time.monotonic() + GREP_TOTAL_BUDGET_S

        def _over_budget() -> None:
            if time.monotonic() > deadline:
                raise GrepPatternError(
                    f"grep exceeded its {GREP_TOTAL_BUDGET_S:g}s total budget "
                    "— use a simpler pattern")

        for r in rows:
            hit = self._host._grep_row_hit(r, rxs, multi, _over_budget, whole)
            if hit is not None:
                out.append(hit)
        out.sort(key=lambda d: (-d.get("terms_matched", 1), -d["match_count"], d["id"]))
        _over_budget()  # the line step, the snippet and the sort are work too
        return out[:k]

    @reader_scope.fresh
    def bases_query(
        self,
        filters: dict[str, str] | None = None,
        *,
        k: int = 50,
        order_by: str = "updated",
        latest_only: bool = False,
        as_of: str | None = None,
    ) -> list[dict[str, Any]]:
        """Structured frontmatter query (an Obsidian-Bases-style view) over the
        indexed columns — NO embedding. Filters are exact-match on
        id/title/type/classification/zone/path. Returns
        note-shaped dicts for the CLI egress gate. An unknown filter key is
        REFUSED with ``ValueError``, never silently dropped.

        TMP-02 temporal views (ADR-0003 Ruling 2/8 — the Latest Only / As Of
        Bases):

        - ``latest_only``: excludes any retired note — one explicitly stamped
          ``is_latest_version: false``, and one deliverable marker whose
          payload is stamped so (``index._retirement``, the SAME predicate
          ``search`` applies). A note that never entered a supersession chain
          has no opinion here and is included (it IS the current — only —
          version of itself).
        - ``as_of``: an ISO date; returns notes valid AT that date under
          valid-time semantics — ``effective_date`` if present, else
          ``document_date``, else ``created`` (fallback chain, per the ADR) —
          excluding anything not yet effective by that date or already
          superseded by then. Composable with ``latest_only`` (as-of naturally
          admits a since-superseded note back in, latest_only would then
          exclude it again — apply them together only if that's the intent;
          the CLI keeps them as independent flags).
        """
        cols = {"id", "title", "type", "classification", "zone", "path",
                "created", "updated"}
        filters = filters or {}
        where, params = [], []
        # FALSE POSITIVE (scanner: string-built SQL / hardcoded_sql_expressions):
        # `key` / `order_col` are only ever interpolated after an explicit
        # `in cols` allowlist check against the fixed column set above -- an
        # unrecognised key is REFUSED before the loop and an unrecognised
        # order_by is defaulted, so neither reaches the SQL text. Every VALUE
        # (`val`, `k`) is a bound param, never interpolated.
        # See docs/SECURITY_NOTES.md.
        unknown = sorted(k for k in filters
                         if k not in cols and k not in _FRONTMATTER_FILTERS)
        if unknown:
            # REFUSE rather than drop. A dropped filter returns an UNFILTERED
            # result set that looks exactly like an answer: asking for
            # `is_latest_version=false` used to return the whole vault, and it
            # cost a reviewer an hour of believing the data was inconsistent
            # (2026-08-25). Same shape as a gate passing an input it never
            # read — the exit code is clean either way, so the caller cannot
            # tell. These columns are the indexed ones; anything else belongs
            # to `search` or `grep`.
            raise ValueError(
                f"bases_query: unknown filter key(s) {unknown} — "
                f"filterable keys are {sorted(cols | set(_FRONTMATTER_FILTERS))}. "
                "Nothing was queried; "
                "an unrecognised key is refused rather than dropped, because a "
                "dropped filter returns everything and reads as an answer."
            )
        fm_col = self._host._frontmatter_sql()
        for key, val in filters.items():
            if key in _FRONTMATTER_FILTERS:
                # `fm_col` is one of two module literals; the JSON path and the
                # value are both bound. `json_valid` first because
                # `json_extract('')` raises `malformed JSON` (probed 2026-09-11).
                where.append(
                    f"json_extract(CASE WHEN json_valid({fm_col}) THEN {fm_col} END, ?) = ?")  # nosec B608
                params.extend([_FRONTMATTER_FILTERS[key], val])
                continue
            where.append(f"{key} = ?")  # nosec B608 - key is allowlisted above
            params.append(val)
        if latest_only:
            where.append(f"NOT {RETIRED_PREDICATE}")
        if as_of:
            where.append(
                "COALESCE(NULLIF(effective_date,''), NULLIF(document_date,''), created) <= ?"
            )
            params.append(as_of)
            where.append("(superseded_date IS NULL OR superseded_date = '' OR superseded_date > ?)")
            params.append(as_of)
        order_col = order_by if order_by in cols else "updated"
        sql = (
            # `concealment` is deliberately NOT in `cols`: it is emitted, never
            # filtered or ordered on. `brain integrity --injection` is the
            # surface that reports OVER the verdict; this one carries it.
            "SELECT id,title,classification,zone,path,type,updated,is_latest_version,"
            f"{self._host._concealment_sql()}"  # nosec B608 - two module literals only
            " FROM notes AS n"
            + (" WHERE " + " AND ".join(where) if where else "")
            + f" ORDER BY {order_col} DESC, id ASC LIMIT ?"  # nosec B608 - order_col is allowlisted above
        )
        params.append(k)
        rows = self._host.conn.execute(sql, params).fetchall()
        keys = ["id", "title", "classification", "zone", "path", "type", "updated",
                "is_latest_version", "concealment"]
        return [dict(zip(keys, r)) | {"concealment": stored_verdict(r[8]), "vault_path": self._host._vault_path(r[4])}
                for r in rows]

    @reader_scope.fresh
    def graph_expand(
        self, seeds: list[str], *, depth: int = 2, k: int = 10, use_ppr: bool = True,
        extra_edges: list[tuple[str, str]] | None = None,
        max_tier: str | None = None, exclude_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """On-demand wikilink-BFS + PPR expansion (RET-03). DISCOVERY-ONLY — the
        derived graph is never authoritative; results carry that flag.
        ``extra_edges`` (GRF-01, optional) folds graphify's INFERRED edges in.
        ``max_tier`` drops above-ceiling notes BEFORE seeds resolve and before
        traversal — see :func:`brain.graph.graph_expand` for why after is not
        good enough."""
        from ..graph import graph_expand as _expand

        return _expand(self._host.conn, seeds, depth=depth, k=k, use_ppr=use_ppr,
                        extra_edges=extra_edges, max_tier=max_tier, exclude_ids=exclude_ids or ())

    @reader_scope.fresh
    def get(self, note_id: str) -> dict[str, Any] | None:
        r = self._host.conn.execute(  # nosec B608 - two module literals only
            "SELECT id,title,type,classification,zone,path,created,updated,sha256,body,"
            "is_latest_version,superseded_by,previous_version,superseded_date,"
            f"{self._host._concealment_sql()},{self._host._frontmatter_sql()}"
            " FROM notes WHERE id=?",
            (note_id,),
        ).fetchone()
        if not r:
            return None
        keys = ["id", "title", "type", "classification", "zone", "path",
                "created", "updated", "sha256", "body",
                "is_latest_version", "superseded_by", "previous_version",
                "superseded_date", "concealment"]
        # `get` is the one verb that returns the WHOLE body, so it is the one a
        # reader most needs the verdict beside (M-3b).
        # PV-01: the parsed frontmatter, so the email header line (and every
        # other key the note carries) reaches a reader of the index alone.
        return dict(zip(keys, r)) | {"concealment": stored_verdict(r[14]),
                                     "frontmatter": parse_index_frontmatter(r[15]),
                                     "vault_path": self._host._vault_path(r[5])}

    @reader_scope.fresh
    def recent(
        self, limit: int = 10, *, include_retired: bool = False
    ) -> list[dict[str, Any]]:
        """Recently updated notes, retired versions hidden by default.

        Superseding a note UPDATES it, so an unfiltered ``recent`` is worst
        at exactly the moment a chain is written: the whole retired tail
        sorts to the top. Measured 2026-08-26 on the reference vault — 5 of
        the last 30 entries were retired v42-v46 of one deck. Same predicate
        as ``search`` and ``bases-query --latest-only``, never a second
        definition.

        ``updated`` is TEXT, so a plain ``DESC`` sorts any non-date value
        ABOVE every real date -- ``'unknown' > '2026-08-30'`` in ASCII. On
        the reference vault (measured 2026-08-30) three raw sources carrying
        ``captured: unknown`` therefore held slots 1-3 of every ``recent``
        call, permanently crowding out notes updated that same day. Rank
        date-shaped values first so an unparseable stamp sinks to the bottom
        instead of floating to the top; the row is still returned, never
        dropped."""
        where = "" if include_retired else f"WHERE NOT {RETIRED_PREDICATE} "
        dated = "(n.updated GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*')"
        rows = self._host.conn.execute(
            "SELECT n.id,n.title,n.classification,n.zone,n.path,n.updated,"
            f"{self._host._concealment_sql()},{self._host._frontmatter_sql()} "
            f"FROM notes AS n {where}"
            f"ORDER BY COALESCE({dated}, 0) DESC, n.updated DESC, n.id ASC LIMIT ?",
            (limit,),
        ).fetchall()
        keys = ["id", "title", "classification", "zone", "path", "updated",
                "concealment"]
        return [dict(zip(keys, r)) | {"concealment": stored_verdict(r[6]),
                                      "vault_path": self._host._vault_path(r[4])}
                | header_row_fields(r[7])
                for r in rows]

    def near_dup(self, *, min_score: float = 0.95, k: int = 5) -> list[dict[str, Any]]:
        """Detect backend-independent near-duplicate note pairs."""
        from ..index_stages.near_duplicates import near_duplicates

        return near_duplicates(
            self._host,
            min_score=min_score,
            neighbours=k,
            patterns=_boilerplate_patterns(),
            match_pattern=_matches_boilerplate_pattern,
        )

    def stale_wikilink_targets(self) -> list[dict[str, Any]]:
        """Wikilinks whose target vanished or moved to ``archive/`` (AUT-02,
        curation Sunday fold). Reuses the ``graph`` module's derived graph —
        DISCOVERY-ONLY, UNFILTERED (the CLI egress-gates before surfacing)."""
        from ..graph import stale_wikilink_targets as _stale

        return _stale(self._host.conn)

    def revisit_sample(self, *, today: Any = None, k: int = 10) -> list[dict[str, Any]]:
        """Staleness revisit sample ranked by age x whole-corpus PageRank
        centrality (AUT-02, curation Sunday fold). UNFILTERED — the CLI
        egress-gates before surfacing."""
        import datetime as _dt

        from ..graph import revisit_sample as _revisit

        return _revisit(self._host.conn, today or _dt.date.today(), k=k)

    def unclassified_notes(self, *, k: int = 100) -> list[dict[str, Any]]:
        """Notes whose ``classification`` is missing/empty or not a recognised
        tier — the curation-lint default-deny finding (no wikilink-graph orphan
        detection here; that stays vault-overlay tooling, see G4 / task-disposition
        row 4). UNFILTERED — note-shaped for the CLI egress gate."""
        from .. import classification as cls

        rows = self._host.conn.execute(
            "SELECT id,title,classification,zone,path FROM notes ORDER BY id"
        ).fetchall()
        out = []
        for r in rows:
            if cls.is_default_denied(r[2]):
                out.append({"id": r[0], "title": r[1], "classification": r[2],
                            "zone": r[3], "path": r[4]})
        return out[:k]

    def stats(self) -> dict[str, Any]:
        c = self._host.conn
        notes = int(c.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
        chunks = int(c.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        return {
            "notes": notes,
            "chunks": chunks,
            "languages": self._host.language_census(),
            "schema_version": self._host.get_meta("schema_version"),
            "vector_backend": self._host.get_meta("vector_backend"),
            "embed_model": self._host.get_meta("embed_model"),
            "embed_dim": self._host.get_meta("embed_dim"),
            "vault_fingerprint": self._host.get_meta("vault_fingerprint"),
            "db": str(self._host.db_path),
        }

