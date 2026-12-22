# Brainiac — supply-chain hardening targets (see .github/workflows/supply-chain.yml).
# The lock is the hash-pinned runtime closure a corporate/managed install should
# resolve against instead of pyproject's open `>=` ranges.

LOCK_EXTRAS = --extra mcp --extra ingest --extra embed

# Empty = tools/run_check.py finds them: this tree's .venv, else the primary
# checkout's .venv (a worktree has none of its own).
PY ?=
RUFF ?=
GOVRUN_WAIT ?= 0

.PHONY: lock audit sbom check check-full gate dep-manifest dep-verify

check:  ## Proof: ruff, vault validator, scoped tests (call tools/run_check.py directly to see exit 75)
	python3 tools/run_check.py --select $(if $(PY),--python "$(PY)") $(if $(RUFF),--ruff "$(RUFF)") --wait "$(GOVRUN_WAIT)"

check-full:  ## Full proof: ruff, vault validator, full non-slow test tier + guard controls
	python3 tools/run_check.py $(if $(PY),--python "$(PY)") $(if $(RUFF),--ruff "$(RUFF)") --wait "$(GOVRUN_WAIT)"

gate:  ## Run the merge gate for HEAD in the foreground (landings the post-merge hook does not see)
	@[ -f tools/merge_gate.py ] || { echo "merge gate: not in this tree"; exit 0; }; python3 tools/merge_gate.py --now

lock:  ## Regenerate the hash-pinned dependency lock from pyproject.toml
	uv pip compile pyproject.toml $(LOCK_EXTRAS) --generate-hashes -o requirements.lock

audit:  ## Fail on any known CVE in the pinned deps (needs pip-audit)
	pip-audit -r requirements.lock --no-deps --disable-pip --desc

sbom:  ## Emit a CycloneDX SBOM from the lock (needs cyclonedx-bom)
	cyclonedx-py requirements requirements.lock -o sbom.cyclonedx.json

dep-manifest:  ## Build the multi-target, hash-complete release dependency manifest
	$(or $(PY),python3) tools/check_dependency_updates.py --pyproject pyproject.toml --build-manifest dist/dependency-manifest.json --public-key-out dist/dependency-manifest.pub

dep-verify:  ## Verify requirements.lock and (when present) dist/dependency-manifest.json
	$(or $(PY),python3) tools/check_dependency_updates.py --pyproject pyproject.toml --verify-lock requirements.lock $(if $(or $(wildcard dist/dependency-manifest.json),$(wildcard dist/dependency-manifest.pub)),--verify-manifest dist/dependency-manifest.json --trusted-public-key-file dist/dependency-manifest.pub)
