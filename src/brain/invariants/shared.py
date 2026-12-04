"""Leaf definitions shared by the corpus-invariant metrics and the folds they
measure: the sampling cap, the fold's state key, the supersession families and
the body-identity helpers (re-exported from ``brain._support.family_floor``)."""
from __future__ import annotations

from .._support.family_floor import (  # re-export
    _body_bytes as _body_bytes,
    _floor_bytes as _floor_bytes,
    _normalize_body_for_hash as _normalize_body_for_hash,
    _supersession_families as _supersession_families,
    body_sha256 as body_sha256,
)

SAMPLE_CAP = 10

# The state key this fold owns inside maintain-state.json. It is a plain
# (non-`_`-prefixed) key on purpose: `maintenance.maintain_escalation` and
# `doctor.check_vm_maintain_heartbeat` iterate those and therefore give the
# fold ES-01 liveness escalation for free, on top of the explicit
# max-age check in the facade.
STATE_KEY = "corpus_invariants"
