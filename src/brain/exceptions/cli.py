"""``brain exceptions`` — find and open the page that says what needs you.

The page itself is written by ``exceptions_page.generate()`` at the end of
every ``brain maintain`` run. Until this command existed there was no way to
reach it except knowing the path by heart, which meant three harnesses
(Claude Code, Codex, Cowork) each needed the owner to remember a different
one. This is the one command all three call.

**One user has many vaults.** On the host it sweeps the workspace registry
and reports EVERY registered vault, the same way ``alerts`` does — a vault
whose page is missing is a reported row, never an omitted one. On the VM leg
there is one vault and no registry, so it reports that vault alone.

**Three ways out, because the harnesses differ.** ``--open`` hands the page
to the desktop (Claude Code on a Mac); ``--text`` prints it as plain text
(Codex in a terminal, Cowork in a Linux sandbox with no browser); the default
prints one line per vault with the count and the path.
"""

from __future__ import annotations

import datetime
import html.parser
import json
import platform
import re
import subprocess
from pathlib import Path
from typing import Any

from .. import config as _config
from .._support.needs_you import needs_you
from .._support.regular_file import read_regular_text
from . import page as _page

#: Where the two pages live, relative to what ``generate()`` writes. The FULL
#: page is deliberately off the shared mount (it carries real note ids and
#: question text); the mount page is the tier-gated copy a VM may read.
_FULL = _page.FULL_FILENAME
_MOUNT = _page.MOUNT_FILENAME
_JSON = _page.JSON_FILENAME


class _TextPage(html.parser.HTMLParser):
    """The page as plain text.

    Deliberately a parser over the page's OWN markup rather than a general
    HTML-to-text converter: this module and ``exceptions_render`` ship
    together, so the tag vocabulary is known and small. It exists for the two
    harnesses that have no browser at all."""

    _BREAK_BEFORE = {"h1", "h2", "p", "li", "ul", "section", "header"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("style", "script"):
            self._skip += 1
        elif tag in self._BREAK_BEFORE:
            self._out.append("\n")
        elif tag in ("br",):
            self._out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("style", "script") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._out.append(data)

    def text(self) -> str:
        raw = "".join(self._out)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        kept: list[str] = []
        for line in lines:
            if line or (kept and kept[-1]):
                kept.append(line)
        return "\n".join(kept).strip()


def page_to_text(html_text: str) -> str:
    """Render one exceptions page as plain text."""
    parser = _TextPage()
    parser.feed(html_text)
    return parser.text()


def _read_summary(vault: Path) -> dict[str, Any] | None:
    try:
        raw = read_regular_text(_config.brain_runtime_dir(vault) / _JSON)
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _full_page_path(vault: Path) -> Path:
    return _config.proven_off_mount(
        _config.index_dir(vault), vault, what="exceptions full page") / _FULL


def vault_row(vault: Path, *, role: str,
              today: datetime.date | None = None) -> dict[str, Any]:
    """One vault's row: which page to read, how many things need the owner,
    and — when the answer is not knowable — WHY, never a cheerful zero.

    A missing summary is the same finding ``alerts`` reports: the engine that
    ran this vault's ``maintain`` predates the page, so the count is UNKNOWN.
    Reporting 0 there would be a fabricated all-clear.

    **VM role VERIFIES, never reads the mount file raw** (S03, DESK-03 fix).
    This read ``.brain/exceptions.json`` directly until 2026-08-28 —
    unsigned, unpinned, exactly the raw-mount read
    ``exceptions_alerts``/``exceptions_verify`` exist to replace. A forged or
    stale mount file returned its fabricated count to ``brain exceptions
    --json`` on the VM leg, and to any broker tool built on this function.
    Now VM role runs the SAME ``exceptions_verify.verify`` gate — signature,
    pinned vault_id, schema, freshness — as ``alerts``, so an unverifiable
    summary reports ``unreachable``, never a fabricated count."""
    name = vault.parent.name or str(vault)
    mount = _config.brain_runtime_dir(vault) / _MOUNT
    summary: Any
    page = mount if role == "vm" else _full_page_path(vault)
    if role == "vm":
        from ..security import exceptions_verify as _verify

        ok, summary, reason = _verify.verify(vault, today or datetime.date.today())
        if not ok or summary is None:
            return {"vault": str(vault), "name": name, "page": str(page),
                    "count": None, "exists": page.is_file(),
                    "reason": f"exceptions summary unreachable — {reason}"}
    else:
        summary = _read_summary(vault)
        if summary is None:
            return {"vault": str(vault), "name": name, "page": str(page),
                    "count": None, "exists": page.is_file(),
                    "reason": "this vault's nightly run has not written a "
                              "summary yet"}
        from ..security import exceptions_verify as _verify

        bad = _verify.verify_host_summary(vault, summary, kind="exceptions")
        if bad is not None:
            return {"vault": str(vault), "name": name, "page": str(page),
                    "count": None, "exists": page.is_file(),
                    "reason": f"exceptions summary unreachable — {bad}"}
    count = summary.get("count")
    return {"vault": str(vault), "name": name, "page": str(page),
            "count": int(count) if isinstance(count, int) else None,
            "decisions": summary.get("decisions"),
            "exists": page.is_file(),
            "reason": None if isinstance(count, int) else
            "the summary carries no count"}


def collect(*, role: str = "host", vault: Path | None = None,
            home: Path | None = None,
            today: datetime.date | None = None) -> dict[str, Any]:
    """Every vault this role can see, with its page. Mirrors
    ``alerts.collect``'s host-sweeps-the-registry / vm-sees-one shape so the
    two surfaces can never disagree about which vaults exist."""
    from .. import alerts as _alerts

    if role == "vm":
        vaults = [vault] if vault else []
    else:
        vaults = list(_alerts.host_vaults(home or Path.home()))
        if not vaults and vault:
            vaults = [vault]
    return {"role": role,
            "vaults": [_with_care_warning(vault_row(Path(v), role=role, today=today), role)
                       for v in vaults]}


def _with_care_warning(row: dict[str, Any], role: str) -> dict[str, Any]:
    """Add ``care_warning`` only when the background job is KNOWN to have
    stopped. ``brain maintain`` writes the page, so a stopped job leaves a
    page that still reads healthy; this check is made when someone looks."""
    from ..alerts.care import stopped_warning

    warning = stopped_warning(row["vault"], role=role)
    if warning:
        row["care_warning"] = warning
    return row


def open_in_desktop(path: Path) -> str:
    """Hand one page to the desktop. Returns a plain sentence saying what
    happened — a sandbox with no browser is an ordinary outcome here, not an
    error, so it is reported rather than raised."""
    if not path.is_file():
        return f"nothing to open — {path} does not exist yet"
    system = platform.system()
    if system == "Darwin":
        cmd = ["open", str(path)]
    elif system == "Windows":  # pragma: no cover - not exercised on CI
        cmd = ["cmd", "/c", "start", "", str(path)]
    else:
        cmd = ["xdg-open", str(path)]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        return (f"could not open a browser here ({exc.__class__.__name__}). "
                f"The page is at {path}")
    return f"opened {path}"


def render_human(report: dict[str, Any]) -> str:
    """The default output: one line per vault, and the path on the next."""
    rows = report["vaults"]
    if not rows:
        return ("No vault found. Run `brain exceptions --vault <path>`, or "
                "install a vault with `brain init --full`.")
    out: list[str] = []
    for row in rows:
        if row["count"] is None:
            head = f"{row['name']}: unknown, because {row['reason']}"
        elif row["count"] == 0:
            head = f"{row['name']}: " + ("no decision is waiting"
                                         if row.get("care_warning") else "nothing needs you")
        else:
            n = row["count"]
            base = f"{n} thing{'s' if n != 1 else ''} need{'' if n != 1 else 's'} you"
            head = f"{row['name']}: {needs_you(base, n, row.get('decisions'))}"
        out.append(head)
        if row.get("care_warning"):
            out.append(f"    Warning: {row['care_warning']}")
        if row["exists"]:
            out.append(f"    {row['page']}")
        else:
            out.append("    (no page yet — it appears after the next "
                       "`brain maintain` run)")
    out.append("")
    out.append("Open it with `brain exceptions --open`, or read it here with "
               "`brain exceptions --text`.")
    return "\n".join(out)


def render_text(report: dict[str, Any]) -> str:
    """Every vault's page, as plain text. For a harness with no browser."""
    chunks: list[str] = []
    for row in report["vaults"]:
        path = Path(row["page"])
        chunks.append(f"===== {row['name']} =====")
        if not path.is_file():
            # No nested quoting inside the f-string: the VM leg is Python 3.10,
            # where same-quote nesting is a SyntaxError, not a style choice.
            why = row["reason"] or ("It appears after the next "
                                    "`brain maintain` run.")
            chunks.append(f"No page yet. {why}")
            if row.get("care_warning"):
                chunks.append(f"Warning: {row['care_warning']}")
            continue
        try:
            page = read_regular_text(path)
            if row.get("care_warning"):
                page = page_with_warning(page, row["care_warning"])
            chunks.append(page_to_text(page))
        except OSError as exc:
            chunks.append(f"Could not read {path}: {exc}")
            if row.get("care_warning"):
                chunks.append(f"Warning: {row['care_warning']}")
    return "\n\n".join(chunks)


def page_with_warning(page: str, warning: str) -> str:
    """The saved page plus the warning card (used by ``--text``). Nothing saved
    is dropped: only the three places that claim "Nothing needs you" change,
    because that claim is the last run's and the job has stopped since. The card
    goes after the header, else after ``<body>``, else first."""
    from ..reports.brief_render import _esc, _section

    for old, new in (
            ("&mdash; Nothing needs you</h1>", "&mdash; Background care has stopped</h1>"),
            ("<title>Brain — nothing needs you</title>",
             "<title>Brain — background care has stopped</title>"),
            ("<h2>Nothing needs you</h2>", "<h2>At the last check</h2>")):
        page = page.replace(old, new, 1)
    spot = (re.search(r"</header\s*>", page, re.I)
            or re.search(r"<body\b[^>]*>", page, re.I))
    at = spot.end() if spot else 0
    card = _section("Background care has stopped",
                    f'<p class="warn">&#9888; {_esc(warning)}</p>')
    return page[:at] + card + page[at:]


def _open_row(row: dict[str, Any]) -> str:
    """Open one vault's saved page; print any care warning in command output."""
    path, warning = Path(row["page"]), row.get("care_warning")
    opened = open_in_desktop(path)
    return f"Warning: {warning}\n{opened}" if warning else opened


def open_all(report: dict[str, Any]) -> str:
    return "\n".join(_open_row(r) for r in report["vaults"]) or "no vault to open"
