"""Installer download pin stamping and validation for `tools/package_clients.py` (INST-04).

Every install text fetches `install.sh` or `install.ps1` from a named release
tag into a private temporary directory and verifies its SHA-256 before running
it. This module is the single source of truth for stamping that tag and both
SHA-256 digests and for rejecting any drift, incomplete verification block, or
unpinned installer URL across the tracked tree.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from package_shared import REPO_ROOT, ValidationError  # noqa: E402

CANONICAL_INSTALL_TEXTS: tuple[str, ...] = (
    ".claude/skills/brainiac-install/SKILL.md",
    "README.md",
    "docs/install/LLM-INSTALL.md",
    "docs/install/README.md",
    "docs/install-guide.html",
)

MIRRORED_INSTALL_TEXTS: tuple[str, ...] = (
    ".agents/skills/brainiac-install/SKILL.md",
    "plugins/brainiac-manager/skills/brainiac-install/SKILL.md",
)

_SKIP_DIRS = frozenset({
    ".git", ".venv", ".plan-worktrees", "dist", "node_modules",
    "__pycache__", "_plans", "_evidence",
})

# Matches raw or blob download URLs pointing at a moving branch (main/master/HEAD)
# for install.sh or install.ps1. Uses POSIX ERE syntax so `git grep -E` and
# Python `re` both accept the exact same pattern.
MAIN_INSTALLER_URL_PATTERN = (
    r"raw\.githubusercontent\.com/Autopsias/brainiac/(refs/heads/)?(main|master|HEAD)/install\.(sh|ps1)"
    r"|github\.com/Autopsias/brainiac/(raw|blob)/(refs/heads/)?(main|master|HEAD)/install\.(sh|ps1)"
)
MAIN_INSTALLER_URL_RE = re.compile(MAIN_INSTALLER_URL_PATTERN, re.IGNORECASE)

# Unified discovery pattern: every download URL for install.sh or install.ps1
# from either raw.githubusercontent.com or github.com/(raw|blob).
ANY_INSTALLER_URL_GIT_ERE = (
    r"https?://(raw\.githubusercontent\.com/Autopsias/brainiac|github\.com/Autopsias/brainiac/(raw|blob))"
    r"/[^[:space:]\"'<>`]+/install\.(sh|ps1)"
)
ANY_INSTALLER_URL_RE = re.compile(
    r"https?://(?:raw\.githubusercontent\.com/Autopsias/brainiac|github\.com/Autopsias/brainiac/(?:raw|blob))"
    r"/([^\s\"'<>`]+)/install\.(sh|ps1)",
    re.IGNORECASE,
)

# Full-lifecycle POSIX block: private mktemp -d + EXIT cleanup + curl +
# shasum/sha256sum verification + && bash execution.
SH_PIN_RE = re.compile(
    r"(\(\n"
    r"[ \t]*d=\"\$\(mktemp -d\)\"\s+(?:&&|&amp;&amp;)\s+trap\s+'rm -rf \"\$d\"'\s+EXIT\s+(?:&&|&amp;&amp;)\n"
    r"[ \t]*curl\s+-fsSL\s+https://raw\.githubusercontent\.com/Autopsias/brainiac/)"
    r"([^\s\"'<>`]+)"
    r"(/install\.sh\s+-o\s+\"\$d/install\.sh\"\s+(?:&&|&amp;&amp;)\n"
    r"[ \t]*printf\s+'%s  %s\\n'\s+')([0-9a-fA-F]{64})('\s+\"\$d/install\.sh\"\s*\|\s*"
    r"\(if\s+command\s+-v\s+shasum\s+(?:>|&gt;)/dev/null\s+2(?:>|&gt;)(?:&|&amp;)1;\s+then\s+"
    r"shasum\s+-a\s+256\s+-c\s+-;\s+else\s+sha256sum\s+-c\s+-;\s+fi\)\s+(?:&&|&amp;&amp;)\n"
    r"[ \t]*bash\s+\"\$d/install\.sh\"\n"
    r"\))"
)

# Full-lifecycle PowerShell block: random folder under GetTempPath() + fail if
# exists + try/finally cleanup + irm + Get-FileHash + throw on mismatch +
# ExecutionPolicy Bypass + exit-code propagation.
PS1_PIN_RE = re.compile(
    r"(\$d\s*=\s*Join-Path\s+\(\[System\.IO\.Path\]::GetTempPath\(\)\)\s+"
    r"\(\"brainiac-\"\s*\+\s*\[System\.Guid\]::NewGuid\(\)\.ToString\('N'\)\)\n"
    r"New-Item\s+-ItemType\s+Directory\s+-Path\s+\$d\s+-ErrorAction\s+Stop\s*\|\s*Out-Null\n"
    r"try\s*\{\n"
    r"[ \t]*\$f\s*=\s*Join-Path\s+\$d\s+'install\.ps1'\n"
    r"[ \t]*irm\s+https://raw\.githubusercontent\.com/Autopsias/brainiac/)"
    r"([^\s\"'<>`]+)"
    r"(/install\.ps1\s+-OutFile\s+\$f\s+-ErrorAction\s+Stop\n"
    r"[ \t]*if\s+\(\(Get-FileHash\s+-Path\s+\$f\s+-Algorithm\s+SHA256\)\.Hash\.ToLower\(\)\s+-ne\s+')"
    r"([0-9a-fA-F]{64})"
    r"('\)\s*\{\s*throw\s+'Checksum mismatch'\s*\}\n"
    r"[ \t]*powershell\s+-ExecutionPolicy\s+Bypass\s+-File\s+\$f\n"
    r"[ \t]*if\s+\(\$LASTEXITCODE\s+-ne\s+0\)\s*\{\s*throw\s+\"Installer failed \(\$LASTEXITCODE\)\"\s*\}\n"
    r"\}\s*finally\s*\{\s*Remove-Item\s+-Recurse\s+-Force\s+\$d\s*\})"
)


@dataclass(frozen=True)
class InstallerPins:
    tag: str
    sh_sha256: str
    ps1_sha256: str
    source: str


def _has_git_repo(repo_root: Path) -> bool:
    """True only when ``repo_root`` itself is the top level of a git checkout.

    Checking ``--git-dir`` alone is unsafe because git walks parent directories:
    a clean-room export placed inside another checkout would inherit the
    enclosing repository's tags and git index.
    """
    probe = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        return False
    return Path(probe.stdout.strip()).resolve() == repo_root.resolve()


def _resolve_tag_commit(repo_root: Path, tag: str) -> str | None:
    """Resolve ``refs/tags/<tag>^{commit}`` once so both blobs come from the exact same commit."""
    probe = subprocess.run(
        ["git", "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        return None
    commit = probe.stdout.strip()
    return commit or None


def _read_commit_bytes(repo_root: Path, commit: str, tag: str, rel_path: str) -> bytes:
    proc = subprocess.run(
        ["git", "show", f"{commit}:{rel_path}"],
        cwd=repo_root,
        check=False,
        capture_output=True,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ValidationError(
            f"cannot read {tag} ({commit[:12]}):{rel_path} from git: {err or f'exit {proc.returncode}'}"
        )
    return proc.stdout


def _read_disk_bytes(repo_root: Path, rel_path: str) -> bytes:
    path = repo_root / rel_path
    if not path.is_file():
        raise ValidationError(f"missing installer file: {path}")
    return path.read_bytes()


def expected_installer_pins(version: str, *, repo_root: Path = REPO_ROOT) -> InstallerPins:
    """Resolve the expected release tag and SHA-256 digests for `install.sh` and `install.ps1`.

    When local tag ``v<version>`` exists, resolve ``refs/tags/v<version>^{commit}``
    once and read both blobs from that commit so unreleased working-tree edits
    never overwrite the last release's pinned digests. Before the tag exists
    (during a release cut) or in a clean-room export without ``.git``, read the
    on-disk installer bytes.
    """
    tag = f"v{version}"
    commit = _resolve_tag_commit(repo_root, tag) if _has_git_repo(repo_root) else None
    if commit is not None:
        sh_bytes = _read_commit_bytes(repo_root, commit, tag, "install.sh")
        ps1_bytes = _read_commit_bytes(repo_root, commit, tag, "install.ps1")
        source = f"git tag {tag}"
    else:
        sh_bytes = _read_disk_bytes(repo_root, "install.sh")
        ps1_bytes = _read_disk_bytes(repo_root, "install.ps1")
        source = "working tree"
    return InstallerPins(
        tag=tag,
        sh_sha256=hashlib.sha256(sh_bytes).hexdigest(),
        ps1_sha256=hashlib.sha256(ps1_bytes).hexdigest(),
        source=source,
    )


def stamp_installer_pins(version: str, *, repo_root: Path = REPO_ROOT) -> list[Path]:
    """Stamp the expected release tag and SHA-256 checksums into every canonical install text."""
    pins = expected_installer_pins(version, repo_root=repo_root)
    written: list[Path] = []
    for rel in CANONICAL_INSTALL_TEXTS:
        path = repo_root / rel
        if not path.is_file():
            raise ValidationError(f"missing canonical install text: {path}")
        original = path.read_text(encoding="utf-8")
        updated, sh_count = SH_PIN_RE.subn(
            lambda m: f"{m.group(1)}{pins.tag}{m.group(3)}{pins.sh_sha256}{m.group(5)}",
            original,
        )
        updated, ps1_count = PS1_PIN_RE.subn(
            lambda m: f"{m.group(1)}{pins.tag}{m.group(3)}{pins.ps1_sha256}{m.group(5)}",
            updated,
        )
        if sh_count == 0:
            raise ValidationError(f"{rel}: no stampable install.sh pin block found")
        if ps1_count == 0:
            raise ValidationError(f"{rel}: no stampable install.ps1 pin block found")
        if updated != original:
            path.write_text(updated, encoding="utf-8")
            written.append(path)
    return written


def _walk_text_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(repo_root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(repo_root).parts
        if any(part in _SKIP_DIRS for part in rel_parts):
            continue
        try:
            with path.open("rb") as handle:
                if b"\0" in handle.read(8192):
                    continue
        except OSError:
            continue
        files.append(path)
    return files


def _git_grep_matches(repo_root: Path, pattern: str, *, files_only: bool = False) -> list[str]:
    cmd = ["git", "grep", "-I", "-E", "-i"]
    cmd.append("-l" if files_only else "-n")
    cmd.extend([pattern, "--", ":(exclude)_plans", ":(exclude)_evidence"])
    proc = subprocess.run(cmd, cwd=repo_root, check=False, capture_output=True, text=True)
    if proc.returncode == 0:
        return [line for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode == 1:
        return []
    raise ValidationError(f"git grep failed (exit {proc.returncode}): {proc.stderr.strip()}")


def validate_no_main_installer_urls(*, repo_root: Path = REPO_ROOT) -> None:
    """Fail if any tracked text file downloads install.sh or install.ps1 from main/master/HEAD."""
    if _has_git_repo(repo_root):
        hits = _git_grep_matches(repo_root, MAIN_INSTALLER_URL_PATTERN)
        if hits:
            preview = "\n  ".join(hits[:10])
            raise ValidationError(
                f"unpinned main/master installer download URL(s) found:\n  {preview}"
            )
        return

    hits = []
    for path in _walk_text_files(repo_root):
        text = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if MAIN_INSTALLER_URL_RE.search(line):
                hits.append(f"{path.relative_to(repo_root)}:{lineno}:{line.strip()}")
    if hits:
        preview = "\n  ".join(hits[:10])
        raise ValidationError(
            f"unpinned main/master installer download URL(s) found:\n  {preview}"
        )


def _files_with_installer_urls(repo_root: Path) -> set[str]:
    if _has_git_repo(repo_root):
        return set(_git_grep_matches(repo_root, ANY_INSTALLER_URL_GIT_ERE, files_only=True))
    found: set[str] = set()
    for path in _walk_text_files(repo_root):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if ANY_INSTALLER_URL_RE.search(text):
            found.add(path.relative_to(repo_root).as_posix())
    return found


def _validate_file_pins(rel: str, text: str, pins: InstallerPins, *, required: bool) -> None:
    if "/tmp/brainiac-install.sh" in text:
        raise ValidationError(
            f"{rel}: predictable /tmp/brainiac-install.sh path still present (use mktemp -d)"
        )

    sh_urls = [m for m in ANY_INSTALLER_URL_RE.finditer(text) if m.group(2).lower() == "sh"]
    ps1_urls = [m for m in ANY_INSTALLER_URL_RE.finditer(text) if m.group(2).lower() == "ps1"]
    sh_blocks = list(SH_PIN_RE.finditer(text))
    ps1_blocks = list(PS1_PIN_RE.finditer(text))

    if len(sh_blocks) != len(sh_urls):
        raise ValidationError(
            f"{rel}: found {len(sh_urls)} install.sh download URL(s) but only "
            f"{len(sh_blocks)} verified shasum block(s)"
        )
    if len(ps1_blocks) != len(ps1_urls):
        raise ValidationError(
            f"{rel}: found {len(ps1_urls)} install.ps1 download URL(s) but only "
            f"{len(ps1_blocks)} verified Get-FileHash block(s)"
        )
    if required and not sh_blocks:
        raise ValidationError(f"{rel}: missing pinned install.sh download block")
    if required and not ps1_blocks:
        raise ValidationError(f"{rel}: missing pinned install.ps1 download block")

    for m in sh_blocks:
        tag, digest = m.group(2), m.group(4).lower()
        if tag != pins.tag:
            raise ValidationError(
                f"{rel}: install.sh release tag {tag!r} != expected {pins.tag!r} ({pins.source})"
            )
        if digest != pins.sh_sha256:
            raise ValidationError(
                f"{rel}: install.sh SHA-256 {digest!r} != expected {pins.sh_sha256!r} ({pins.source})"
            )

    for m in ps1_blocks:
        tag, digest = m.group(2), m.group(4).lower()
        if tag != pins.tag:
            raise ValidationError(
                f"{rel}: install.ps1 release tag {tag!r} != expected {pins.tag!r} ({pins.source})"
            )
        if digest != pins.ps1_sha256:
            raise ValidationError(
                f"{rel}: install.ps1 SHA-256 {digest!r} != expected {pins.ps1_sha256!r} ({pins.source})"
            )


def validate_installer_pins(version: str, *, repo_root: Path = REPO_ROOT) -> InstallerPins:
    """Validate that every install text pins the expected release tag and SHA-256 digests."""
    validate_no_main_installer_urls(repo_root=repo_root)
    pins = expected_installer_pins(version, repo_root=repo_root)

    required_files = set(CANONICAL_INSTALL_TEXTS) | set(MIRRORED_INSTALL_TEXTS)
    all_targets = required_files | _files_with_installer_urls(repo_root)

    for rel in sorted(all_targets):
        path = repo_root / rel
        if not path.is_file():
            raise ValidationError(f"missing install text: {path}")
        _validate_file_pins(
            rel,
            path.read_text(encoding="utf-8"),
            pins,
            required=rel in required_files,
        )
    return pins
