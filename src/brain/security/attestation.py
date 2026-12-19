"""Is this release the one our own CI published?

A-03 (owner decision, 2026-08-25). The nightly upgrades itself with no human
present, so a compromised index account, a stolen token or a hijacked plugin
marketplace runs install hooks as the owner — with the vault, the index and the
signing key environment all in reach. The post-update `brain doctor` cannot
help: by the time it runs, the hooks have already run.

**What this checks, and what it deliberately does not.** PyPI accepts a PEP 740
attestation ONLY from a Trusted Publisher, and the attestation names the
repository and workflow that built the file. So the question this answers is
narrow and useful: *did this version come out of the same publisher every other
version came out of?* An attacker who steals an upload token cannot forge that;
an attacker who takes over the PyPI account and re-points the publisher can
still publish, but the publisher changes — and that is exactly the change this
refuses to install through.

It is NOT a check that the code is good, and it is NOT release eligibility.
An attestation tells you *where* a file came from (publisher provenance), never
whether a release is currently eligible, pilot-gated, unexpired, or withdrawn —
that decision belongs to ``brain.update.release_policy`` (TUF 1.0 role metadata).
If our CI is compromised, publisher attestation alone passes.

**Attended runs are not gated, and the split is by CALLER, not by a flag.**
The risk here is *unattended* execution; an operator who types the update
command is the authority for it. Only `update_ops._maybe_auto_update` — the
nightly fold's path — calls this. `brain update` goes straight to
`brain_update.run_update` and runs the whole chain end to end.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

PROJECT = "brainiac-cli"

#: The one publisher every legitimate release comes from. Hardcoded, not
#: configured: a value an attacker can edit is not a control, and a user
#: installing this project expects it from this project's own repository.
EXPECTED_REPOSITORY = "Autopsias/brainiac"
EXPECTED_WORKFLOW = "pypi-publish.yml"

_TIMEOUT = 15
_FILES_HOST = "https://files.pythonhosted.org/"
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _get_json(url: str, timeout: int) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as fh:  # noqa: S310
        return json.loads(fh.read().decode("utf-8"))


def verify_publisher(version: str, *, timeout: int = _TIMEOUT) -> dict[str, Any]:
    """``{ok, reason, publisher}`` for ``version`` on PyPI.

    FAILS CLOSED on every uncertainty — no attestation, an unreachable index, a
    shape we do not recognise. A hold skips this install. The next eligible
    maintenance run checks the publisher again.
    """
    try:
        meta = _get_json(f"https://pypi.org/pypi/{PROJECT}/{version}/json", timeout)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        return {"ok": False, "reason": f"could not reach PyPI: {exc}", "publisher": None,
                "metadata_pending": isinstance(exc, urllib.error.HTTPError) and exc.code == 404}

    entries = [e for e in (meta.get("urls") or []) if e.get("filename")]
    files = [e["filename"] for e in entries]
    if not files:
        return {"ok": False, "reason": f"PyPI lists no files for {version}",
                "publisher": None}

    # EVERY file, not the first one. A release is what `pip install` may pick,
    # and it may pick the sdist — so an attested wheel beside an unattested
    # sdist is not an attested release.
    for name in files:
        # THE INTEGRITY ENDPOINT, not the JSON API's `provenance` field.
        # Measured 2026-08-25 against pypa/sampleproject 4.0.0: the JSON API
        # reports `provenance: null` for BOTH files while this endpoint returns
        # a full attestation bundle for each. Reading the JSON field would have
        # shipped a gate that holds every release forever, including correctly
        # attested ones — a check that cannot pass, which is the same defect as
        # a check that cannot fail.
        url = (f"https://pypi.org/integrity/{PROJECT}/{version}/"
               f"{urllib.parse.quote(name)}/provenance")
        try:
            prov = _get_json(url, timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {
                    "ok": False,
                    "reason": (f"{name} carries no attestation — this project "
                               "has published from CI since 0.20.30; a release "
                               "without one did not come from that path"),
                    "publisher": None,
                }
            return {"ok": False, "reason": f"{name}: provenance unreadable: {exc}",
                    "publisher": None}
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            return {"ok": False, "reason": f"{name}: provenance unreadable: {exc}",
                    "publisher": None}
        bundles = prov.get("attestation_bundles") or []
        if not bundles:
            return {"ok": False, "reason": f"{name}: provenance carries no bundle",
                    "publisher": None}
        for bundle in bundles:
            pub = bundle.get("publisher") or {}
            repo, workflow = pub.get("repository"), pub.get("workflow")
            if repo != EXPECTED_REPOSITORY or workflow != EXPECTED_WORKFLOW:
                return {
                    "ok": False,
                    "reason": (f"{name}: published by {repo}/{workflow}, not "
                               f"{EXPECTED_REPOSITORY}/{EXPECTED_WORKFLOW} — the "
                               "trusted publisher changed, which is what an "
                               "account takeover looks like"),
                    "publisher": pub,
                }
    # F36/F37: hand back WHAT was attested (url + sha256), so the install can be
    # bound to those exact bytes instead of re-resolving `==version` later.
    artifacts = []
    for entry in entries:
        url = str(entry.get("url") or "")
        digest = str((entry.get("digests") or {}).get("sha256") or "")
        if not url.startswith(_FILES_HOST) or not _SHA256.fullmatch(digest):
            return {"ok": False,
                    "reason": (f"{entry['filename']}: PyPI gave no pinnable "
                               "files.pythonhosted.org url + sha256 digest"),
                    "publisher": None}
        artifacts.append({"filename": entry["filename"], "url": url, "sha256": digest})
    return {
        "ok": True,
        "reason": (f"every file attested to {EXPECTED_REPOSITORY} "
                   f"/{EXPECTED_WORKFLOW}"),
        "publisher": {"repository": EXPECTED_REPOSITORY, "workflow": EXPECTED_WORKFLOW},
        "artifacts": artifacts,
    }


def pick_pin_artifact(artifacts: list[dict[str, str]] | None) -> dict[str, str] | None:
    """The attested file to install: a wheel when there is one, else the first."""
    if not artifacts:
        return None
    wheels = [a for a in artifacts if a["filename"].endswith(".whl")]
    return (wheels or artifacts)[0]


def verify_pilot_artifact_origin(
    policy_verdict: dict[str, Any] | None,
) -> dict[str, Any]:
    """Verify publisher/origin binding for a private pilot artifact (separate from eligibility).

    A private pilot build is never published to public PyPI, so PEP 740 public
    index provenance does not exist for it. Instead, origin authenticity is bound
    to the verified TUF 1.0 targets metadata chain and exact wheel SHA-256 digest.
    """
    if not isinstance(policy_verdict, dict) or not policy_verdict.get("tuf_verified"):
        return {
            "ok": False,
            "reason": "private pilot artifact lacks verified TUF publisher metadata",
            "publisher": None,
        }
    art = policy_verdict.get("artifact")
    if not isinstance(art, dict):
        return {
            "ok": False,
            "reason": "private pilot policy carries no wheel artifact binding",
            "publisher": None,
        }
    fname = str(art.get("filename") or "").strip()
    digest = str(art.get("sha256") or "").strip()
    url = str(art.get("url") or "").strip()
    if not fname.endswith(".whl") or "/" in fname or "\\" in fname or not _SHA256.fullmatch(digest) or not url:
        return {
            "ok": False,
            "reason": "private pilot artifact missing pinnable wheel filename, URL, or sha256",
            "publisher": None,
        }
    return {
        "ok": True,
        "reason": f"private pilot artifact {fname} authenticated by signed TUF targets",
        "publisher": {"kind": "private-pilot-tuf", "origin": art.get("origin")},
        "artifacts": [{"filename": fname, "url": url, "sha256": digest}],
    }
