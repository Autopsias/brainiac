#!/usr/bin/env python3
"""EV-03 — write eval/golden_set.manifest.json, the tracked summary of the two
PRIVATE golden files (golden_set.json, golden_set_cal.json): schema, query
count per stratum and language, sorted query ids and sha256. Never query text.

    python3 eval/golden_manifest.py [--golden PATH] [--cal PATH] [--out PATH]

A file that is absent keeps its existing manifest entry (the summary of a
private file is only rewritten from the file itself).
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "golden_set.manifest.json"
FILES = ("golden_set.json", "golden_set_cal.json")


def summarize(path: Path) -> dict:
    raw = path.read_bytes()
    doc = json.loads(raw)
    qs = doc["queries"]
    return {
        "schema": doc.get("schema_version"),
        "n_queries": len(qs),
        "per_stratum": dict(sorted(Counter(q["stratum"] for q in qs).items())),
        "per_language": dict(sorted(Counter(q["lang"] for q in qs).items())),
        "query_ids": sorted(q["id"] for q in qs),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--golden", default=str(HERE / FILES[0]))
    ap.add_argument("--cal", default=str(HERE / FILES[1]))
    ap.add_argument("--out", default=str(MANIFEST))
    args = ap.parse_args()
    out = Path(args.out)
    manifest = json.loads(out.read_text()) if out.is_file() else {"files": {}}
    for name, p in zip(FILES, (args.golden, args.cal)):
        if Path(p).is_file():
            manifest["files"][name] = summarize(Path(p))
            print(f"summarised {name}: {manifest['files'][name]['n_queries']} queries")
        else:
            print(f"absent {name}: entry kept as is")
    out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
