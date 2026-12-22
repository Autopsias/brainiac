#!/usr/bin/env python3
"""S08 (SKL-02/03/04) — package the kernel skills for three clients.

Canonical skill content lives at ``.claude/skills/<name>/SKILL.md`` (Claude
Code auto-load). This script is the single source of truth for turning that
canonical copy into the other two client layouts, plus building the Cowork
upload ZIPs, so future skill edits stay in sync by re-running this script
instead of hand-editing three places:

1. **Codex** — mirrors every kernel+extras skill into ``.agents/skills/<name>/``
   (Codex's native repo-root skill scan location; no config.toml entry needed
   for auto-load — see ``docs/harness-wiring.md`` / Codex Agent Skills docs).
2. **Claude Code marketplace** — writes pointers for the KERNEL split into
   ``plugins/brainiac-kernel/skills/`` and the EXTRAS split into
   ``plugins/brainiac-extras/skills/`` (the two plugins listed in
   ``.claude-plugin/marketplace.json``).
3. **Cowork** — zips each kernel+extras pointer (ALL_SKILLS) individually into
   ``dist/cowork-skills/<name>.skill`` (a zip with ``<name>/SKILL.md`` at its
   root, ready for the Cowork "Save skill" upload flow). brainiac-manager's
   lifecycle skills (host Claude Code/Codex only) are never zipped for Cowork.
4. **Version marker** — writes ``dist/COMPAT`` (the pyproject.toml version)
   and stamps a generated ``SKILL_VERSION`` line into every DISTRIBUTED copy
   of a brainiac-manager skill (never the canonical source). ``/brainiac-update``
   compares this against the code's own version to detect skill<->code skew.
5. **Plugin version propagation (ADR-0004 Ruling 1/5, s06)** — writes the
   SAME pyproject.toml version into every ``plugins/*/.claude-plugin/plugin.json``.
   Per Ruling 5 (single version line, human-confirmed reconciliation), there is
   no independent plugin version line to preserve; ``--validate-only`` treats
   ANY plugin.json version that differs from pyproject.toml (or from
   dist/COMPAT, or from a distributed SKILL_VERSION stamp) as a hard error —
   skew-is-error, not skew-is-expected.

It also validates every artifact it produces or touches:
- every ``SKILL.md`` frontmatter parses and carries ``name`` + ``description``
- ``.claude-plugin/marketplace.json`` and every ``plugin.json`` parse as JSON
  and carry ``name`` (+ ``version`` for every plugin.json)
- every ``plugin.json`` ``version`` equals the pyproject.toml SSOT version
  (ADR-0004 Ruling 5 — hard error on skew)
- ``.codex/config.toml`` parses as TOML
- ``.claude/settings.json`` parses as JSON
- every produced ``dist/cowork-skills/*.skill`` zip re-opens and its inner
  SKILL.md re-parses

Usage:
    python3 tools/package_clients.py                 # sync + build + validate
    python3 tools/package_clients.py --validate-only  # validate what's on disk
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# batch-2 drain: shared primitives and the version-propagation lane moved to
# siblings and re-imported here, so every one of these names keeps its
# `package_clients` module path (tests import them there).
from package_shared import (  # noqa: E402,F401
    DIST_DIR, FRONTMATTER_RE, PLUGINS_DIR, PYPROJECT_PATH, REPO_ROOT,
    ValidationError, _log, _mini_yaml_parse, parse_skill_frontmatter,
    validate_json_file, validate_skill_md)
from package_clients_config import (  # noqa: E402,F401
    validate_claude_settings, validate_codex_config, validate_marketplace)
from package_installer_pins import (  # noqa: E402,F401
    CANONICAL_INSTALL_TEXTS, MIRRORED_INSTALL_TEXTS, expected_installer_pins,
    stamp_installer_pins, validate_installer_pins,
    validate_no_main_installer_urls)
from package_versions import (  # noqa: E402,F401
    CLAUDE_SETTINGS_JSON, NPM_PACKAGE_JSON, PLUGIN_NAMES, VERSION_STAMP_PATH,
    VERSION_STAMP_RE, read_source_version, stamp_skill_version,
    validate_claude_marketplace_ref, validate_monotonic_version,
    validate_npm_version_lockstep, validate_plugin_version_lockstep,
    validate_version_stamp, write_claude_marketplace_ref, write_compat_marker,
    write_npm_version, write_plugin_versions, write_version_stamp)

sys.path.insert(0, str(REPO_ROOT / "src"))
from brain._support.skill_pointers import ALL_SKILLS, EXTRAS_SKILLS, KERNEL_SKILLS, pointer_body  # noqa: E402

# brainiac-manager: host lifecycle skills (own plugin, own sync target, never zipped for Cowork).
BRAINIAC_SKILLS = [
    "brainiac-install", "brainiac-update", "brainiac-uninstall",
    "brainiac-cowork-setup", "brainiac-health",
]

CLAUDE_SKILLS_DIR = REPO_ROOT / ".claude" / "skills"
AGENTS_SKILLS_DIR = REPO_ROOT / ".agents" / "skills"
COWORK_DIST_DIR = REPO_ROOT / "dist" / "cowork-skills"

# ---------------------------------------------------------------------------
# 1. Codex — mirror .claude/skills/<name>/ -> .agents/skills/<name>/
# ---------------------------------------------------------------------------


def _mirror_skill_tree(dst_root: Path, skill_names: list[str], extra_dirs: list[str] | tuple[str, ...] = ()) -> list[Path]:
    dst_root.mkdir(parents=True, exist_ok=True)
    expected = set(skill_names) | set(extra_dirs)
    for stale in sorted(dst_root.iterdir()):
        if stale.is_dir() and stale.name not in expected:
            shutil.rmtree(stale)
    written: list[Path] = []
    for name in (*skill_names, *extra_dirs):
        src_dir, dst_dir = CLAUDE_SKILLS_DIR / name, dst_root / name
        if not src_dir.is_dir():
            raise ValidationError(f"canonical skill dir missing: {src_dir}")
        if dst_dir.exists():
            shutil.rmtree(dst_dir)
        shutil.copytree(src_dir, dst_dir, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
        written.extend([dst_dir / "SKILL.md"] if name in skill_names else [f for f in sorted(dst_dir.rglob("*")) if f.is_file()])
    return written


def sync_agents_skills() -> list[Path]:
    return _mirror_skill_tree(AGENTS_SKILLS_DIR, ALL_SKILLS + BRAINIAC_SKILLS)


# ---------------------------------------------------------------------------
# 1b. Engine wheel assets — mirror repo-root scaffold/registration assets
#     into src/brain/_assets/ (PYP-02). The _assets tree mirrors the repo-root
#     LAYOUT so every REPO_ROOT-relative resolution in brain.setup.init and
#     scripts/register_tasks.py works unchanged when loaded from the wheel.
# ---------------------------------------------------------------------------

ENGINE_ASSETS_DIR = REPO_ROOT / "src" / "brain" / "_assets"

# Repo-relative files shipped in the wheel. Directories are copied whole.
ENGINE_ASSET_FILES = [
    "AGENTS.md", "docs/retrieval-knobs.md", "routines/manifest.json",
    # task registration (registrar + host tasks' installer surface — host budget = 3, with opt-in care monitor):
    "scripts/register_tasks.py", "scripts/install-brief-mac.sh", "scripts/install-brief-windows.ps1",
    "scripts/install-brief-linux.sh",
    "scripts/brain-brief-mac.plist", "scripts/brain-brief.sh",
    "scripts/brain-care-mac.plist", "scripts/brainiac-care-check.py", "scripts/brainiac_care_handoff.py",
    "scripts/brain-synthesis.sh", "scripts/brain_synthesis_codex.py",
    "scripts/brain-synthesis-mac.plist", "scripts/shorten_long_note_ids.py",
    # session-start alert hook + BOTH Cowork VM probes (retrieval self-test + negative boundary probe):
    "scripts/brainiac-alerts.sh", "scripts/brainiac-egress-guard.sh",
    "scripts/vm-selftest.sh", "scripts/vm-boundary-probe.sh",
    # `brain graph-report` HTML shell — the payload <script type="application/
    # json"> block is spliced in at render time by src/brain/reports/graphreport.py;
    # everything else here is static (CSS/JS/WebGL viewer).
    "assets/graph-explorer-template.html",
]
ENGINE_ASSET_DIRS = [
    "templates",
    "overlay/template",
]
ENGINE_NATIVE_ASSET_FILES: list[str] = [
    "mcp/evidence-view.v1.html",
]


def _require_native_assets() -> set[Path]:
    """Every package-native asset, hard-failing on the first one missing."""
    paths = {ENGINE_ASSETS_DIR / rel for rel in ENGINE_NATIVE_ASSET_FILES}
    for path in sorted(paths):
        if not path.is_file():
            raise ValidationError(f"native engine asset missing: {path}")
    return paths


def _engine_asset_pairs() -> list[tuple[Path, Path]]:
    """(source, dest) file pairs for the engine asset mirror."""
    pairs = [(REPO_ROOT / rel, ENGINE_ASSETS_DIR / rel) for rel in ENGINE_ASSET_FILES]
    for name in ALL_SKILLS:
        skill_dir = CLAUDE_SKILLS_DIR / name
        if not skill_dir.is_dir():
            raise ValidationError(f"engine asset skill dir missing: {skill_dir}")
        for f in sorted(skill_dir.rglob("*")):
            if f.is_file():
                pairs.append((f, ENGINE_ASSETS_DIR / "skills" / name / f.relative_to(skill_dir)))
    for rel in ENGINE_ASSET_DIRS:
        src_dir = REPO_ROOT / rel
        if not src_dir.is_dir():
            raise ValidationError(f"engine asset dir missing: {src_dir}")
        for f in sorted(src_dir.rglob("*")):
            if f.is_file():
                pairs.append((f, ENGINE_ASSETS_DIR / f.relative_to(REPO_ROOT)))
    return pairs


def _assets_target_version() -> str:
    """Read the version from the target project's pyproject.toml when mirroring assets."""
    candidate = ENGINE_ASSETS_DIR.parents[2] / "pyproject.toml"
    if candidate.is_file():
        m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', candidate.read_text(encoding="utf-8"))
        if m:
            return m.group(1)
    return read_source_version()


def _skills_manifest_bytes(version: str) -> bytes:
    from brain.mcp_tools._skill_guide import build_skills_manifest

    manifest = build_skills_manifest(ENGINE_ASSETS_DIR / "skills", version, allowed_names=ALL_SKILLS)
    return (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")


def sync_engine_assets() -> list[Path]:
    written: list[Path] = []
    expected: set[Path] = _require_native_assets()
    for src, dst in _engine_asset_pairs():
        if not src.is_file():
            raise ValidationError(f"engine asset source missing: {src}")
        expected.add(dst)
        if dst.exists() and dst.read_bytes() == src.read_bytes():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        written.append(dst)
    manifest_dst = ENGINE_ASSETS_DIR / "skills-manifest.json"
    expected.add(manifest_dst)
    # The release publisher adds these files only to the clean export. Never
    # prune them when rebuilding client bundles there.
    expected.add(ENGINE_ASSETS_DIR / "workspace-release.json")
    expected.add(ENGINE_ASSETS_DIR / "dependency-manifest.json")
    # Prune stale mirrored files BEFORE building the manifest so obsolete
    # supporting files are never hashed into skills-manifest.json.
    if ENGINE_ASSETS_DIR.is_dir():
        for f in sorted(ENGINE_ASSETS_DIR.rglob("*")):
            if f.is_file() and f not in expected:
                f.unlink()
                written.append(f)
    manifest_raw = _skills_manifest_bytes(_assets_target_version())
    if not manifest_dst.exists() or manifest_dst.read_bytes() != manifest_raw:
        manifest_dst.parent.mkdir(parents=True, exist_ok=True)
        manifest_dst.write_bytes(manifest_raw)
        written.append(manifest_dst)
    return written


def validate_engine_assets() -> None:
    """Hard error if src/brain/_assets/ drifts from the repo-root originals."""
    _require_native_assets()
    for src, dst in _engine_asset_pairs():
        if not src.is_file():
            raise ValidationError(f"engine asset source missing: {src}")
        if not dst.is_file():
            raise ValidationError(
                f"engine asset mirror missing: {dst} — run tools/package_clients.py")
        if dst.read_bytes() != src.read_bytes():
            raise ValidationError(
                f"engine asset mirror stale: {dst} != {src} — run tools/package_clients.py")
    manifest_dst = ENGINE_ASSETS_DIR / "skills-manifest.json"
    if not manifest_dst.is_file():
        raise ValidationError(
            f"engine asset mirror missing: {manifest_dst} — run tools/package_clients.py")
    if manifest_dst.read_bytes() != _skills_manifest_bytes(_assets_target_version()):
        raise ValidationError(
            f"engine asset mirror stale: {manifest_dst} — run tools/package_clients.py")


# ---------------------------------------------------------------------------
# 2. Claude Code marketplace plugins
# ---------------------------------------------------------------------------


def _plugin_skill_map() -> dict[str, tuple[list[str], list[str] | tuple[str, ...]]]:
    return {
        "brainiac-kernel": (KERNEL_SKILLS, ()),
        "brainiac-extras": (EXTRAS_SKILLS, ()),
        "brainiac-manager": (BRAINIAC_SKILLS, ()),
    }


def sync_plugin_skills() -> list[Path]:
    written: list[Path] = []
    for plugin_name, (skills, extra_dirs) in _plugin_skill_map().items():
        root = PLUGINS_DIR / plugin_name / "skills"
        written.extend(_mirror_skill_tree(root, skills, extra_dirs))
        if plugin_name != "brainiac-manager":
            for name in skills:
                (root / name / "SKILL.md").write_text(_pointer(name), encoding="utf-8")
    return written


# ---------------------------------------------------------------------------
# 3. Cowork — one ZIP per skill
# ---------------------------------------------------------------------------


def skill_pointer(name: str, source: str, *, pilot: bool = False) -> str:
    """Preserve the trigger exactly. Never put the full guide in an upload."""
    header = FRONTMATTER_RE.match(source)
    if not header or f"name: {name}" not in header[1].splitlines():
        raise ValidationError(f"invalid skill source: {name}")
    if pilot:
        return header[0].replace(f"name: {name}", f"name: {name}-pilot", 1) + pointer_body(name, "brainiac-pilot")
    return header[0] + pointer_body(name)


def _pointer(name: str) -> str:
    return skill_pointer(name, (CLAUDE_SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8"))


def build_curator_pilot(version: str) -> Path:
    """Build the opt-in upload separately so normal staging cannot install it."""
    name = "kb-curator"
    pilot = f"{name}-pilot"
    source = (CLAUDE_SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")
    pointer = skill_pointer(name, source, pilot=True)
    path = DIST_DIR / "pilot" / f"{pilot}.skill"
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{pilot}/SKILL.md", pointer)
        archive.writestr(f"{pilot}/VERSION", version + "\n")
    validate_cowork_zip(path, version)
    return path


def build_cowork_zips(version: str) -> list[Path]:
    """Zip each kernel+extras skill, plus a top-level ``VERSION`` file stamped
    with the pyproject SSOT (cw-02) — the ONE marker `cowork_workspace_install.sh`
    and `brain doctor` read to tell a current skill bundle from a stale one,
    without polluting the canonical SKILL.md content (unlike the
    brainiac-manager SKILL_VERSION marker, these skills are re-zipped fresh on
    every run — a version file inside is cheaper than parsing frontmatter)."""
    COWORK_DIST_DIR.mkdir(parents=True, exist_ok=True)
    expected = {f"{name}.skill" for name in ALL_SKILLS}
    for stale in sorted(COWORK_DIST_DIR.glob("*.skill")):
        if stale.name not in expected:
            stale.unlink()
    written: list[Path] = []
    for name in ALL_SKILLS:
        src_dir = CLAUDE_SKILLS_DIR / name
        zip_path = COWORK_DIST_DIR / f"{name}.skill"
        if zip_path.exists():
            zip_path.unlink()
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in sorted(src_dir.rglob("*")):
                if f.is_file():
                    arcname = f"{name}/{f.relative_to(src_dir).as_posix()}"
                    if f == src_dir / "SKILL.md":
                        zf.writestr(arcname, _pointer(name))
                    else:
                        zf.write(f, arcname)
            zf.writestr(f"{name}/VERSION", version + "\n")
        written.append(zip_path)
    return written


def validate_cowork_zip(zip_path: Path, version: str) -> None:
    name = zip_path.stem
    if not zip_path.exists():
        raise ValidationError(f"missing {zip_path} — run tools/package_clients.py to build it")
    with zipfile.ZipFile(zip_path) as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValidationError(f"{zip_path}: corrupt member {bad}")
        inner = f"{name}/SKILL.md"
        if inner not in zf.namelist():
            raise ValidationError(f"{zip_path}: missing {inner}")
        fm_text = zf.read(inner).decode("utf-8")
        version_inner = f"{name}/VERSION"
        if version_inner not in zf.namelist():
            raise ValidationError(f"{zip_path}: missing {version_inner} (cw-02 version marker)")
        zipped_version = zf.read(version_inner).decode("utf-8").strip()
        if zipped_version != version:
            raise ValidationError(
                f"{zip_path}: {version_inner} {zipped_version!r} != pyproject.toml SSOT version {version!r}"
            )
    if name in ALL_SKILLS and fm_text != _pointer(name):
        raise ValidationError(f"{zip_path}: unexpected skill pointer")
    m = FRONTMATTER_RE.match(fm_text)
    if not m:
        raise ValidationError(f"{zip_path}: inner SKILL.md has no frontmatter")
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(m.group(1))
    except ImportError:
        data = _mini_yaml_parse(m.group(1))
    if not data.get("name") or not data.get("description"):
        raise ValidationError(f"{zip_path}: inner SKILL.md missing name/description")


# ---------------------------------------------------------------------------
# Validation of the static marketplace/plugin/config artifacts
# ---------------------------------------------------------------------------


_SKILL_VERSION_LINE_RE = re.compile(r"\n?^<!-- SKILL_VERSION:.*?-->\n?", re.MULTILINE)


def _mirror_rel_files(root: Path) -> set[str]:
    return {
        f.relative_to(root).as_posix()
        for f in root.rglob("*")
        if f.is_file()
        and "__pycache__" not in f.relative_to(root).parts
        and not f.name.endswith((".pyc", ".pyo"))
    }


def _strip_skill_version_stamp(text: str) -> str:
    return _SKILL_VERSION_LINE_RE.sub("", text).rstrip("\n") + "\n"


def _validate_mirror_file(
    src_file: Path,
    dst_file: Path,
    rel: str,
    name: str,
    pointer_skills: set[str] | frozenset[str],
    stamped_skills: set[str] | frozenset[str],
) -> None:
    if rel == "SKILL.md" and name in pointer_skills:
        return
    if rel == "SKILL.md" and name in stamped_skills:
        if _strip_skill_version_stamp(dst_file.read_text(encoding="utf-8")) != (
            src_file.read_text(encoding="utf-8").rstrip("\n") + "\n"
        ):
            raise ValidationError(
                f"mirrored SKILL.md stale: {dst_file} != {src_file} — run tools/package_clients.py"
            )
        return
    if dst_file.read_bytes() != src_file.read_bytes():
        raise ValidationError(
            f"mirrored file stale: {dst_file} != {src_file} — run tools/package_clients.py"
        )


def _validate_mirror_tree(
    dst_root: Path,
    skill_names: list[str],
    extra_dirs: list[str] | tuple[str, ...] = (),
    *,
    pointer_skills: set[str] | frozenset[str] = frozenset(),
    stamped_skills: set[str] | frozenset[str] = frozenset(),
) -> None:
    expected = set(skill_names) | set(extra_dirs)
    if not dst_root.is_dir():
        raise ValidationError(f"missing skill mirror dir: {dst_root}")
    extra = sorted(p.name for p in dst_root.iterdir() if p.is_dir() and p.name not in expected)
    if extra:
        raise ValidationError(f"unexpected skill dir(s) in {dst_root}: {', '.join(extra)}")
    for name in sorted(expected):
        src_dir, dst_dir = CLAUDE_SKILLS_DIR / name, dst_root / name
        if not src_dir.is_dir():
            raise ValidationError(f"canonical skill dir missing: {src_dir}")
        if not dst_dir.is_dir():
            raise ValidationError(f"missing mirrored dir: {dst_dir}")
        src_files = _mirror_rel_files(src_dir)
        dst_files = _mirror_rel_files(dst_dir)
        stray = sorted(dst_files - src_files)
        if stray:
            raise ValidationError(f"unexpected file(s) in {dst_dir}: {', '.join(stray)}")
        missing = sorted(src_files - dst_files)
        if missing:
            raise ValidationError(f"missing mirrored file(s) in {dst_dir}: {', '.join(missing)}")
        for rel in sorted(src_files):
            _validate_mirror_file(
                src_dir / rel, dst_dir / rel, rel, name, pointer_skills, stamped_skills,
            )


def validate_all_skill_sources() -> None:
    for name in ALL_SKILLS + BRAINIAC_SKILLS:
        validate_skill_md(CLAUDE_SKILLS_DIR / name / "SKILL.md")
        validate_skill_md(AGENTS_SKILLS_DIR / name / "SKILL.md")
    _validate_mirror_tree(
        AGENTS_SKILLS_DIR,
        ALL_SKILLS + BRAINIAC_SKILLS,
        stamped_skills=frozenset(BRAINIAC_SKILLS),
    )
    for plugin_name, (skills, extra_dirs) in _plugin_skill_map().items():
        for name in skills:
            path = PLUGINS_DIR / plugin_name / "skills" / name / "SKILL.md"
            validate_skill_md(path)
            if name in ALL_SKILLS and path.read_text(encoding="utf-8") != _pointer(name):
                raise ValidationError(f"{path}: unexpected skill pointer")
        _validate_mirror_tree(
            PLUGINS_DIR / plugin_name / "skills",
            skills,
            extra_dirs,
            pointer_skills=frozenset(ALL_SKILLS) if plugin_name != "brainiac-manager" else frozenset(),
            stamped_skills=frozenset(BRAINIAC_SKILLS) if plugin_name == "brainiac-manager" else frozenset(),
        )


def validate_compat_marker() -> None:
    compat_path = DIST_DIR / "COMPAT"
    if not compat_path.exists():
        raise ValidationError(f"missing {compat_path}")
    version = compat_path.read_text(encoding="utf-8").strip()
    if not version:
        raise ValidationError(f"{compat_path}: empty")
    for name in BRAINIAC_SKILLS:
        for base in (AGENTS_SKILLS_DIR, PLUGINS_DIR / "brainiac-manager" / "skills"):
            skill_path = base / name / "SKILL.md"
            text = skill_path.read_text(encoding="utf-8")
            if f"SKILL_VERSION: {version}" not in text:
                raise ValidationError(f"{skill_path}: missing/mismatched SKILL_VERSION marker (expected {version})")


def _stamp_all_installer_pins(version: str) -> None:
    _log(f"[0/4] Installer pins — stamping release tag v{version} + SHA-256 into canonical install texts ...")
    for p in stamp_installer_pins(version):
        _log(f"  wrote {p.relative_to(REPO_ROOT)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--validate-only",
        action="store_true",
        help="skip sync/build, only validate what is currently on disk",
    )
    mode.add_argument("--kb-curator-pilot", action="store_true",
                      help="build only the isolated kb-curator-pilot upload in dist/pilot")
    args = parser.parse_args()

    try:
        version = read_source_version()

        if args.kb_curator_pilot:
            _log(str(build_curator_pilot(version)))
            return 0
        if not args.validate_only:
            _stamp_all_installer_pins(version)

            _log(f"[1/4] Codex — syncing {len(ALL_SKILLS) + len(BRAINIAC_SKILLS)} skills into .agents/skills/ ...")
            for p in sync_agents_skills():
                _log(f"  wrote {p.relative_to(REPO_ROOT)}")

            _log("[1b/4] Engine wheel assets — syncing repo-root scaffold/registration assets into src/brain/_assets/ ...")
            for p in sync_engine_assets():
                _log(f"  wrote {p.relative_to(REPO_ROOT)}")

            _log("[2/4] Claude Code marketplace — syncing kernel + extras + brainiac-manager plugin skills ...")
            for p in sync_plugin_skills():
                _log(f"  wrote {p.relative_to(REPO_ROOT)}")

            _log("[3/4] Cowork — building per-skill ZIPs into dist/cowork-skills/ ...")
            for p in build_cowork_zips(version):
                _log(f"  wrote {p.relative_to(REPO_ROOT)}")

            _log("[4/4] Version marker — stamping dist/COMPAT + SKILL_VERSION into distributed copies ...")
            compat_path = write_compat_marker(version)
            _log(f"  wrote {compat_path.relative_to(REPO_ROOT)} ({version})")
            stamp_path = write_version_stamp(version)
            _log(f"  wrote {stamp_path.relative_to(REPO_ROOT)} ({version}) — committed stamp, ADR-0005 Ruling 1")
            for name in BRAINIAC_SKILLS:
                for base in (AGENTS_SKILLS_DIR, PLUGINS_DIR / "brainiac-manager" / "skills"):
                    stamp_skill_version(base / name / "SKILL.md", version)
            _log(f"  propagating version {version} into all {len(PLUGIN_NAMES)} plugin.json (ADR-0004 Ruling 5) ...")
            for p in write_plugin_versions(version):
                _log(f"  wrote {p.relative_to(REPO_ROOT)}")
            npm_path = write_npm_version(version)
            _log(f"  wrote {npm_path.relative_to(REPO_ROOT)} — npm bootstrap installer")
            settings_path = write_claude_marketplace_ref(version)
            _log(f"  wrote {settings_path.relative_to(REPO_ROOT)} — marketplace ref v{version}")

        _log("\nValidating ...")
        validate_all_skill_sources()
        _log("  OK: all SKILL.md frontmatter (canonical + .agents/skills + plugin copies)")
        validate_engine_assets()
        _log("  OK: src/brain/_assets/ engine asset mirror matches the repo-root originals (PYP-02)")
        validate_marketplace()
        _log("  OK: .claude-plugin/marketplace.json + every plugin.json")
        validate_codex_config()
        _log("  OK: .codex/config.toml parses")
        validate_claude_settings()
        _log("  OK: .claude/settings.json (extraKnownMarketplaces present)")
        # Gitignored build output, absent on a clean checkout (CI); the build
        # path creates it first. Gate on THIS folder, not dist/ (PKG-01).
        if COWORK_DIST_DIR.exists():
            _validate_cowork_archives(version)
            _log(f"  OK: all {len(ALL_SKILLS)} dist/cowork-skills/*.skill zips re-open, parse, and carry the SSOT VERSION")
            validate_compat_marker()
            _log("  OK: dist/COMPAT + SKILL_VERSION markers match")
        else:
            _log("  SKIP: dist/cowork-skills/ absent (gitignored build output) — cowork zips + COMPAT marker not validated")
        validate_plugin_version_lockstep(version)
        _log("  OK: all plugin.json versions match the pyproject.toml SSOT (ADR-0004 Ruling 5)")
        validate_npm_version_lockstep(version)
        _log("  OK: packaging/npm/brainiac-install/package.json matches the pyproject.toml SSOT")
        validate_claude_marketplace_ref(version)
        _log(f"  OK: .claude/settings.json marketplace ref matches v{version}")
        validate_version_stamp(version)
        _log("  OK: src/brain/_version.py stamp matches the pyproject.toml SSOT (ADR-0005 Ruling 1)")
        validate_monotonic_version(version)
        _log("  OK: pyproject.toml SSOT version is not below the release baseline (ADR-0005 Ruling 5)")
        pins = validate_installer_pins(version)
        _log(f"  OK: installer download pins match {pins.tag} ({pins.source})")

    except ValidationError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    _log("\nAll three client packages built + validated OK.")
    return 0


def _validate_cowork_archives(version: str) -> None:
    expected = {f"{name}.skill" for name in ALL_SKILLS}
    stray = sorted(p.name for p in COWORK_DIST_DIR.glob("*.skill") if p.name not in expected)
    if stray:
        raise ValidationError(f"unexpected archive(s) in {COWORK_DIST_DIR}: {', '.join(stray)}")
    for name in ALL_SKILLS:
        validate_cowork_zip(COWORK_DIST_DIR / f"{name}.skill", version)


if __name__ == "__main__":
    raise SystemExit(main())
