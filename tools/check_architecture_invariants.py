#!/usr/bin/env python3
"""Architecture invariants for ``src/brain/`` (Plan 3, CORE-01).

Measures, on the source tree only (``src/brain/_assets/`` excluded):

1. flat non-shim ``.py`` files in the ``src/brain/`` root (a file carrying the
   ``# brain-deprecated-shim`` marker is counted apart, never as real code);
2. Tarjan strongly connected components (size >= 2) of the import graph, at
   MODULE level and at SUBPACKAGE level, tracked separately. The graph covers
   top-level and deferred in-function imports, package ``__init__`` and
   relative imports, ``importlib.import_module("<literal>")`` and the
   ``MODULES`` tuple loader in ``brain/mcp_tools/__init__.py``. Imports under
   ``if TYPE_CHECKING:`` are ignored unless ``--include-type-checking``.
   An edge to an alias shim resolves to the shim's ``import_module`` target;
3. ``import *`` sites;
4. ``sys.path`` mutations (AST call/assignment sites) plus every textual
   ``sys.path`` mention (R18 counts the grep).

The default run is a RATCHET against ``.architecture-invariants.json``: it
exits 1 when any count rises above the baseline, or when a cyclic edge appears
that the baseline does not hold (baseline names are mapped through its
``renames`` prefix table and through live alias shims first, so a pure move
is not a new edge). ``--write-baseline`` records the current state.

``--max-type-diagnostics N`` also READS ``.type-exceptions`` and fails when
the summed ``count`` of entries whose ``file`` starts with ``src/brain/`` is
above N. It never runs ty: the ty version pin lives in the gate argv.

Any ``src/brain/`` module other than a shim that imports a shim fails the run
outright (ADR-0016: internal code imports canonical paths only).
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

SHIM_MARKER = "# brain-deprecated-shim"
BASELINE_NAME = ".architecture-invariants.json"
COUNT_KEYS = (
    "root_non_shim_files", "module_cycles", "module_cycle_nodes",
    "module_mutual_pairs", "package_cycles", "package_cycle_nodes",
    "star_import_sites", "sys_path_mutation_sites", "sys_path_mentions")
PACKAGE_KEYS = ("package_cycles", "package_cycle_nodes")
FROZEN_SHIMS = {  # ADR-0016 §4.2: old dotted path -> canonical module. Frozen; change only with the ADR.
    "brain.maintain_state_store": "brain.maintenance.state_store",
    "brain.maintenance_outcomes": "brain.maintenance.outcomes",
    "brain.remediation_state": "brain.remediation.state",
    "brain.brief": "brain.reports.brief",
    "brain.healthreport": "brain.reports.healthreport",
    "brain.interview_detect": "brain.maintenance.interview_detect",
    "brain.maintenance_notify": "brain.maintenance.notify",
    "brain.audit_chain": "brain.auditing.chain",
    "brain.deliverables_shelf": "brain.deliverables.shelf",
    "brain.embed": "brain.retrieval.embed",
    "brain.vectors": "brain.retrieval.vectors",
    "brain.versionlink_stages": "brain.maintenance.versionlink_stages",
}


def _modname(src_root: Path, path: Path) -> str:
    parts = list(path.relative_to(src_root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _bound_names(tree: ast.AST, module: str, name: str | None, default: set[str]) -> set[str]:
    """Local names bound to ``module`` (name None) or to ``module.name`` by imports anywhere in the tree."""
    out = set(default)
    for n in ast.walk(tree):
        if name is None and isinstance(n, ast.Import):
            out.update(a.asname for a in n.names if a.name == module and a.asname)
        elif name and isinstance(n, ast.ImportFrom) and n.module == module and not n.level:
            out.update(a.asname or a.name for a in n.names if a.name == name)
    return out


def _is_type_checking(test: ast.expr, names: set[str]) -> bool:
    return (isinstance(test, ast.Name) and test.id in names) or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _walk(tree: ast.AST, include_tc: bool):
    """ast.walk that skips the static-only branch of ``if TYPE_CHECKING:`` / ``if not TYPE_CHECKING:``."""
    names = _bound_names(tree, "typing", "TYPE_CHECKING", {"TYPE_CHECKING"}) | _bound_names(
        tree, "typing_extensions", "TYPE_CHECKING", set())
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, ast.If) and not include_tc:
            t = node.test
            if _is_type_checking(t, names):
                stack.extend(node.orelse)
                continue
            if isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not) and _is_type_checking(t.operand, names):
                stack.append(t)
                stack.extend(node.body)
                continue
        stack.extend(ast.iter_child_nodes(node))


def _is_sys_path(node: ast.expr, sys_names: set[str], path_names: set[str]) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "path"
            and isinstance(node.value, ast.Name) and node.value.id in sys_names) or (
        isinstance(node, ast.Name) and node.id in path_names)


def _refs_own_name(node: ast.AST | None) -> bool:
    return node is not None and any(isinstance(n, ast.Name) and n.id in {"__name__", "__package__"}
                                    for n in ast.walk(node))


def _modules_tuple(tree: ast.Module) -> list[str]:
    for node in tree.body:
        targets = [node.target] if isinstance(node, ast.AnnAssign) else getattr(node, "targets", [])
        value = getattr(node, "value", None)
        if any(isinstance(t, ast.Name) and t.id == "MODULES" for t in targets) and \
                isinstance(value, (ast.Tuple, ast.List)):
            return [e.value for e in value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return []


def _shim_target(tree: ast.Module) -> str | None:
    """The canonical module of a ``sys.modules[__name__] = import_module(X)`` shim."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            t = node.targets[0]
            if (isinstance(t, ast.Subscript) and isinstance(t.value, ast.Attribute) and t.value.attr == "modules"
                    and isinstance(t.slice, ast.Name) and t.slice.id == "__name__"):
                arg = node.value.args[0] if node.value.args else None
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    return arg.value
    return None


class Scan:
    def __init__(self, src_root: Path, pkg: str = "brain", include_tc: bool = False):
        self.src_root, self.pkg, self.include_tc = src_root, pkg, include_tc
        pkg_dir = src_root / pkg
        self.files: dict[str, Path] = {}
        self.shadowed: list[str] = []  # x.py beside x/__init__.py: Python imports the package
        for p in sorted(pkg_dir.rglob("*.py")):
            if "_assets" in p.relative_to(pkg_dir).parts:
                continue
            m = _modname(src_root, p)
            if m in self.files:
                flat = p if p.name != "__init__.py" else self.files[m]
                self.shadowed.append(str(flat.relative_to(src_root)))
                if p.name != "__init__.py":
                    continue
            self.files[m] = p
        self.is_pkg = {m for m, p in self.files.items() if p.name == "__init__.py"}
        self.trees: dict[str, ast.Module] = {}
        self.text: dict[str, str] = {}
        for m, p in self.files.items():
            self.text[m] = p.read_text(encoding="utf-8")
            self.trees[m] = ast.parse(self.text[m], filename=str(p))
        self.shims = {m for m, t in self.text.items() if SHIM_MARKER in t}
        self.alias = {m: tgt for m in self.shims if (tgt := _shim_target(self.trees[m])) in self.files}
        self.star_sites: list[str] = []
        self.sys_path_sites: list[str] = []
        self.shim_imports: list[str] = []
        self.edges = self._edges()

    def _canon(self, m: str) -> str:
        seen = set()
        while m in self.alias and m not in seen:
            seen.add(m)
            m = self.alias[m]
        return m

    def _existing(self, dotted: str) -> str | None:
        parts = dotted.split(".")
        for i in range(len(parts), 0, -1):
            cand = ".".join(parts[:i])
            if cand in self.files:
                return cand
        return None

    def _base(self, mod: str, level: int, name: str | None) -> str:
        if not level:
            return name or ""
        here = mod.split(".") if mod in self.is_pkg else mod.split(".")[:-1]
        here = here[: len(here) - (level - 1)] if level > 1 else here
        return ".".join(here + ([name] if name else []))

    def _targets(self, mod: str, tree: ast.Module):
        rel = self.files[mod].relative_to(self.src_root)
        self._sys = _bound_names(tree, "sys", None, {"sys", "_sys"})
        self._path = _bound_names(tree, "sys", "path", set())
        for node in _walk(tree, self.include_tc):
            if isinstance(node, ast.Import):
                for a in node.names:
                    yield a.name
            elif isinstance(node, ast.ImportFrom):
                base = self._base(mod, node.level, node.module)
                for a in node.names:
                    if a.name == "*":
                        self.star_sites.append(f"{rel}:{node.lineno}")
                        yield base
                    else:
                        sub = f"{base}.{a.name}"
                        yield sub if sub in self.files or _excluded(sub) else base
            elif isinstance(node, ast.Call):
                yield from self._call(mod, tree, node, rel)
            elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
                tgts = getattr(node, "targets", None) or [node.target]
                if any(self._sp(t) or (isinstance(t, ast.Subscript) and self._sp(t.value)) for t in tgts):
                    self.sys_path_sites.append(f"{rel}:{node.lineno}")

    def _call(self, mod: str, tree: ast.Module, node: ast.Call, rel: Path):
        """sys.path.<mutator>(...) sites, and import_module() targets."""
        f = node.func
        fname = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        if isinstance(f, ast.Attribute) and self._sp(f.value) and f.attr in {
                "insert", "append", "extend", "remove", "pop", "clear", "reverse", "sort",
                "__setitem__", "__delitem__", "__iadd__"}:
            self.sys_path_sites.append(f"{rel}:{node.lineno}")
        if fname == "import_module" and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                rest = arg.value.lstrip(".")
                level = len(arg.value) - len(rest)  # import_module('.b', __package__)
                yield self._base(mod, level, rest or None) if level else arg.value
            elif isinstance(arg, ast.JoinedStr) or _refs_own_name(arg) or _refs_own_name(
                    node.args[1] if len(node.args) > 1 else None):
                # f"{__name__}.{name}" / __name__ + "." + name over the MODULES tuple
                pkg = self._base(mod, 1, None)
                yield from (f"{pkg}.{m}" for m in _modules_tuple(tree))

    def _sp(self, node: ast.expr) -> bool:
        return _is_sys_path(node, self._sys, self._path)

    def _edges(self) -> dict[str, set[str]]:
        edges: dict[str, set[str]] = {}
        for mod, tree in self.trees.items():
            if mod in self.alias:
                continue
            out = edges.setdefault(mod, set())
            for dotted in self._targets(mod, tree):
                if (dotted != self.pkg and not dotted.startswith(self.pkg + ".")) or _excluded(dotted):
                    continue
                tgt = self._existing(dotted)
                if tgt in self.shims and mod not in self.shims:
                    self.shim_imports.append(f"{mod} -> {tgt}")
                if tgt and (tgt := self._canon(tgt)) != mod:
                    out.add(tgt)
                    out.update(self._parent_inits(mod, tgt))
        return edges

    def _parent_inits(self, mod: str, tgt: str):
        """Importing a.b.c runs a/__init__ and a/b/__init__ first; the importer's own ancestors are already running."""
        parts = tgt.split(".")
        for i in range(2, len(parts)):
            p = ".".join(parts[:i])
            if p in self.is_pkg and p != mod and not mod.startswith(p + "."):
                yield self._canon(p)

    def package_of(self, m: str) -> str:
        parts = m.split(".")
        if len(parts) >= 2 and f"{parts[0]}.{parts[1]}" in self.is_pkg:
            return f"{parts[0]}.{parts[1]}"
        return m

    def package_edges(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for a, bs in self.edges.items():
            pa = self.package_of(a)
            out.setdefault(pa, set()).update(pb for b in bs if (pb := self.package_of(b)) != pa)
        return out

    def root_files(self) -> tuple[list[str], list[str]]:
        root = [m for m, p in self.files.items() if p.parent == self.src_root / self.pkg]
        return [m for m in root if m not in self.shims], [m for m in root if m in self.shims]


def _excluded(dotted: str) -> bool:
    return "_assets" in dotted.split(".")


def tarjan(graph: dict[str, set[str]]) -> list[list[str]]:
    """Iterative Tarjan; returns SCCs of size >= 2, each sorted, list sorted."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on: set[str] = set()
    stack: list[str] = []
    sccs: list[list[str]] = []
    counter = 0
    nodes = set(graph) | {b for bs in graph.values() for b in bs}
    for root in sorted(nodes):
        if root in index:
            continue
        work = [(root, iter(sorted(graph.get(root, ()))))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on.add(root)
        while work:
            v, it = work[-1]
            nxt = next(it, None)
            if nxt is not None:
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on.add(nxt)
                    work.append((nxt, iter(sorted(graph.get(nxt, ())))))
                elif nxt in on:
                    low[v] = min(low[v], index[nxt])
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                if len(comp) >= 2:
                    sccs.append(sorted(comp))
    return sorted(sccs)


def _cyclic_edges(graph: dict[str, set[str]], sccs: list[list[str]]) -> list[str]:
    comp = {n: i for i, c in enumerate(sccs) for n in c}
    return sorted(f"{a} -> {b}" for a, bs in graph.items() for b in bs
                  if a in comp and comp.get(b) == comp[a])


def _exact_shim(tree: ast.Module) -> bool:
    """Only a docstring, ``import importlib``/``import sys`` and the one alias assignment."""
    for n in tree.body:
        if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant):
            continue
        if isinstance(n, ast.Import) and {a.name for a in n.names} <= {"importlib", "sys"}:
            continue
        if isinstance(n, ast.Assign) and _shim_target(ast.Module(body=[n], type_ignores=[])):
            continue
        return False
    return True


def shim_problems(s: "Scan") -> list[str]:
    """Every shim is on the frozen list, has the exact alias form and points at its real canonical module."""
    bad = []
    for m in sorted(s.shims):
        want = FROZEN_SHIMS.get(m)
        got = _shim_target(s.trees[m])
        if want is None:
            bad.append(f"{m}: shim not on the ADR-0016 frozen list")
        elif got != want:
            bad.append(f"{m}: shim targets {got!r}, frozen list says {want!r}")
        elif want not in s.files or want in s.shims:
            bad.append(f"{m}: canonical {want} is missing or is itself a shim")
        elif not _exact_shim(s.trees[m]):
            bad.append(f"{m}: shim holds more than the alias statement")
    for old, new in FROZEN_SHIMS.items():
        if new in s.files and old not in s.shims:
            bad.append(f"{old}: canonical {new} exists but the old path is " +
                       ("a second real module" if old in s.files else "gone (shims stay through 0.x)"))
    return bad


def measure(src_root: Path, include_tc: bool = False) -> dict:
    s = Scan(src_root, include_tc=include_tc)
    mod_sccs = tarjan(s.edges)
    pkg_graph = s.package_edges()
    pkg_sccs = tarjan(pkg_graph)
    mutual = sorted({" <-> ".join(sorted((a, b))) for a, bs in s.edges.items()
                     for b in bs if a in s.edges.get(b, ())})
    real, shims = s.root_files()
    mentions = [f"{s.files[m].relative_to(src_root)}:{i}" for m, t in s.text.items()
                for i, ln in enumerate(t.splitlines(), 1) if "sys.path" in ln]
    return {
        "root_non_shim_files": len(real), "root_shim_files": len(shims),
        "root_total_files": len(real) + len(shims),
        "module_cycles": len(mod_sccs), "module_cycle_nodes": sum(map(len, mod_sccs)),
        "module_mutual_pairs": len(mutual),
        "package_cycles": len(pkg_sccs), "package_cycle_nodes": sum(map(len, pkg_sccs)),
        "star_import_sites": len(s.star_sites),
        "sys_path_mutation_sites": len(s.sys_path_sites), "sys_path_mentions": len(mentions),
        "detail": {
            "packages": sorted(p for p in s.is_pkg if p.count(".") == 1),
            "shim_problems": shim_problems(s),
            "root_non_shim": sorted(real), "root_shims": sorted(shims), "aliases": s.alias,
            "module_sccs": mod_sccs, "package_sccs": pkg_sccs, "mutual_pairs": mutual,
            "module_cyclic_edges": _cyclic_edges(s.edges, mod_sccs),
            "package_cyclic_edges": _cyclic_edges(pkg_graph, pkg_sccs),
            "star_import_sites": s.star_sites, "sys_path_mutation_sites": s.sys_path_sites,
            "sys_path_mentions": mentions, "shim_internal_imports": sorted(set(s.shim_imports)),
            "shadowed_files": sorted(s.shadowed),
        },
    }


def _rename(name: str, renames: dict[str, str], alias: dict[str, str]) -> str:
    for old in sorted(renames, key=len, reverse=True):
        if name == old or name.startswith(old + "."):
            name = renames[old] + name[len(old):]
            break
    return alias.get(name, name)


def compare(cur: dict, base: dict) -> list[str]:
    """Ratchet problems: counts above baseline, or cyclic edges the baseline lacks."""
    bad = [f"{k}: {cur[k]} > baseline {base[k]}" for k in COUNT_KEYS if k in base and cur[k] > base[k]]
    renames, alias = base.get("renames", {}), cur["detail"]["aliases"]
    pkgs = set(cur["detail"].get("packages", []))

    def pkg(n: str) -> str:
        two = ".".join(n.split(".")[:2])
        return two if two in pkgs else n
    for key in ("module_cyclic_edges", "package_cyclic_edges"):
        to = (lambda n: pkg(_rename(n, renames, alias))) if key.startswith("package") else (
            lambda n: _rename(n, renames, alias))
        known = {" -> ".join(to(n) for n in e.split(" -> "))
                 for e in base.get("detail", {}).get(key, [])}
        bad += [f"new {key[:-1]}: {e}" for e in cur["detail"][key] if e not in known]
    return bad


def type_diagnostics(path: Path) -> int:
    d = json.loads(path.read_text(encoding="utf-8"))
    return sum(int(e["count"]) for e in d["exceptions"] if str(e["file"]).startswith("src/brain/"))


def _write_baseline(cur: dict, base_path: Path) -> int:
    old = json.loads(base_path.read_text(encoding="utf-8")) if base_path.is_file() else {}
    held = [p for p in (compare(cur, old) if old else []) + _hard_problems(cur)
            if not p.startswith(PACKAGE_KEYS) and not p.startswith("new package_cyclic_edge")]
    if held:
        for p in held:
            print(f"REFUSED {p}")
        print(f"baseline {base_path} left unchanged (ADR-0016 §9)")
        return 1
    for k in PACKAGE_KEYS:
        if old and cur[k] != old.get(k):
            print(f"delta {k}: {old.get(k)} -> {cur[k]} (record in the session evidence)")
    base_path.write_text(json.dumps({**cur, "renames": old.get("renames", {})}, indent=1,
                                    sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {base_path}")
    return 0


def _hard_problems(cur: dict) -> list[str]:
    """Failures no baseline can absorb."""
    d = cur["detail"]
    return ([f"internal import of deprecated shim: {e}" for e in d["shim_internal_imports"]]
            + [f"shim: {p}" for p in d["shim_problems"]]
            + [f"flat file shadowed by a same-name package: {f}" for f in d["shadowed_files"]])


def _empty_problems(cur: dict) -> list[str]:
    """All-zero counts from a tree with no source are not a pass."""
    return [] if cur["root_total_files"] else ["no src/brain/ source files found; nothing was measured"]


def _final_problems(cur: dict) -> list[str]:
    bad = _empty_problems(cur) + [f"final: {k}={cur[k]} (must be 0)" for k in (
        "module_cycles", "package_cycles", "star_import_sites", "sys_path_mutation_sites",
        "sys_path_mentions") if cur[k]]
    if cur["root_non_shim_files"] >= 30:
        bad.append(f"final: root_non_shim_files={cur['root_non_shim_files']} (must be < 30)")
    return bad


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Architecture invariants for src/brain/ (ratchet).")
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1],
                    help="checkout root holding src/brain/ (default: this tool's checkout)")
    ap.add_argument("--baseline", type=Path, help=f"default: <root>/{BASELINE_NAME}")
    ap.add_argument("--write-baseline", action="store_true",
                    help="record the current state; refused when a non-package count rises or a new module cycle edge appears")
    ap.add_argument("--final", action="store_true",
                    help="ADR-0016 end state: 0 module/package SCCs, 0 import *, 0 sys.path lines, <30 real root files")
    ap.add_argument("--require-zero-sys-path", action="store_true",
                    help="also fail on any sys.path mutation site or textual line")
    ap.add_argument("--json", action="store_true", help="print the full report as JSON")
    ap.add_argument("--include-type-checking", action="store_true")
    ap.add_argument("--max-type-diagnostics", type=int, default=None, metavar="N")
    ap.add_argument("--type-exceptions", type=Path, help="default: <root>/.type-exceptions")
    a = ap.parse_args(argv)
    root = a.root.resolve()
    cur = measure(root / "src", include_tc=a.include_type_checking)
    base_path = a.baseline or root / BASELINE_NAME
    if a.write_baseline:
        return _write_baseline(cur, base_path)
    problems = _hard_problems(cur)
    if a.final:
        problems += _final_problems(cur)
    if a.require_zero_sys_path:
        problems += _empty_problems(cur) + [f"{k}={cur[k]} (must be 0)" for k in
                                            ("sys_path_mutation_sites", "sys_path_mentions") if cur[k]]
    if base_path.is_file():
        problems += compare(cur, json.loads(base_path.read_text(encoding="utf-8")))
    elif not a.final:  # --final is absolute (ADR-0016 §9): it needs no baseline
        problems.append(f"no baseline at {base_path}; run with --write-baseline")
    if a.max_type_diagnostics is not None:
        n = type_diagnostics(a.type_exceptions or root / ".type-exceptions")
        print(f"src/brain/ type diagnostics (.type-exceptions): {n} (limit {a.max_type_diagnostics})")
        if n > a.max_type_diagnostics:
            problems.append(f"type diagnostics {n} > {a.max_type_diagnostics}")
    if a.json:
        print(json.dumps(cur, indent=1, sort_keys=True))
    print(", ".join(f"{k}={cur[k]}" for k in ("root_total_files", "root_shim_files", *COUNT_KEYS)))
    for p in problems:
        print(f"FAIL {p}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
