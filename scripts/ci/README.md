# Engineering CI gates

This directory contains the fast, dependency-free checks used by
`.github/workflows/ci.yml`. The goal is phased enforcement: checks that are
green today block pull requests immediately; the backend pytest suite, which
still has roughly 198 pre-existing failures on a clean checkout, is staged so
it can be triaged without a permanently red badge.

## Gate matrix

| Gate | Command | Default mode | Enable blocking |
| --- | --- | --- | --- |
| Event contract | `pytest tests/test_event_contract.py tests/test_introspect_providers.py` (in `core/`) | blocking | already |
| Ruff (clean paths) | see `.github/workflows/ci.yml` `lint` job | blocking | already |
| Frontend typecheck | `npm --prefix frontend run typecheck` | blocking | already |
| Frontend vitest | `npm --prefix frontend test` | blocking | already |
| SQLite schema contract | `python scripts/ci/check_sqlite_schema.py` | blocking | already |
| Architecture import boundaries | `python scripts/ci/architecture_check.py` | blocking | already |
| Code-health ratchet | `python -m scripts.code_health --check --base <ref>` | blocking | already |
| Backend pytest (affected subset, PRs) | `python scripts/ci/affected_pytest.py --base <sha> --run` | report-only | repository variable `CI_STRICT_AFFECTED=true` |
| Backend pytest (full suite) | `pytest -q -o addopts= -m "not live and not desktop"` (in `core/`) | nightly/report-only | repository variable `CI_STRICT_FULL=true` |

`CI_STRICT_AFFECTED` and `CI_STRICT_FULL` are GitHub **repository variables**
(Settings -> Secrets and variables -> Actions -> Variables), not secrets. They
are read directly by the workflow with `vars.*`, so flipping them requires no
YAML edit and no redeploy:

```bash
gh variable set CI_STRICT_AFFECTED --body true
gh variable set CI_STRICT_FULL --body true

# To return a gate to report-only:
gh variable delete CI_STRICT_AFFECTED
```

Phase ordering:

1. **Now (phase 0).** All static gates and frontend tests block. Backend
   affected tests run on every PR and the full suite runs nightly; both upload
   results but do not fail the PR.
2. **Phase 1.** After the affected subset has been triaged, set
   `CI_STRICT_AFFECTED=true`. New backend regressions in touched areas then
   block merge.
3. **Phase 2.** After the full suite is green from a clean checkout, set
   `CI_STRICT_FULL=true`. The full suite then runs and blocks on PRs too.

Do not claim the ~198 failures are fixed by this scaffolding. The failure count
must come down through actual triage; these gates only make the debt visible
and keep it from growing.

## SQLite schema gate

`check_sqlite_schema.py` extracts `_BASE_SCHEMA_SQL`, `SESSION_EVENTS_V32_DDL`,
`SCHEMA_VERSION`, and `SESSION_EVENTS_SCHEMA_VERSION` from
`core/atlas/engine/state/atlas_state_common.py` with `ast` (no runtime imports),
applies the DDL twice to an in-memory SQLite database, verifies core tables and
the append-only `session_events` triggers, and rejects UPDATE/DELETE. It exits
1 on a schema-contract violation and 2 if the source cannot be read.

## Architecture gate

`architecture-policy.json` maps source subtrees to forbidden import prefixes.
The checker resolves absolute and relative imports across `core/atlas` and fails
on new violations. Known, deliberately accepted violations live in
`architecture-baseline.json` (currently two lazy `from atlas import server`
imports in `agent/tool_node.py` and `engine/goals.py`, kept so the gate can be
adopted without rewriting those call sites).

```bash
# Re-run after changing the policy; exits 1 only for NEW violations.
python scripts/ci/architecture_check.py

# Rewrite the accepted baseline after a reviewed decision.
python scripts/ci/architecture_check.py --update-baseline
```

## Affected backend pytest

`affected_pytest.py` maps `core/atlas/<pkg>/<module>.py` changes to test files
that import `atlas.pkg.module` (or a parent package above `atlas`). It selects
all tests when `core/pyproject.toml` or a `conftest.py` changes, always selects
a changed test file, and selects nothing for non-backend changes.

```bash
python scripts/ci/affected_pytest.py --files core/atlas/config.py --json
python scripts/ci/affected_pytest.py --base origin/main --run
```

Exit codes: 0 pass / nothing selected, 1 pytest failed, 2 cannot run.

## Windows Authenticode signing

`frontend/electron-builder.config.cjs` enables signing only when certificate
material is present; otherwise it prints
`Windows Authenticode signing skipped ... Artifacts will be UNSIGNED` and keeps
`signExecutable: false`. Nothing fakes a signature. When a certificate is
configured, `forceCodeSigning: true` makes a signing failure fail the build, and
`frontend/scripts/after-sign.cjs` rewrites the runtime release manifest after
signing so the installed app's integrity check validates the signed bytes.

Environment variables (placeholders; never commit a real certificate):

| Variable | Meaning |
| --- | --- |
| `ATLAS_WIN_CERT_FILE` | Path to the `.pfx` file. |
| `ATLAS_WIN_CERT_PASSWORD` | Password for the `.pfx`. |
| `ATLAS_WIN_PUBLISHER_NAME` | Certificate subject CN, written to `signtoolOptions.publisherName`. |
| `WIN_CSC_LINK` / `CSC_LINK` | electron-builder native alternatives (path, URL, or base64). |
| `WIN_CSC_KEY_PASSWORD` / `CSC_KEY_PASSWORD` | Passwords for the native link variables. |

Local signed build:

```powershell
$env:ATLAS_WIN_CERT_FILE = 'C:\certs\atlas-codesign.pfx'
$env:ATLAS_WIN_CERT_PASSWORD = '<password>'
$env:ATLAS_WIN_PUBLISHER_NAME = '<certificate subject CN>'
npm --prefix frontend run dist:win
powershell -ExecutionPolicy Bypass -File frontend/scripts/verify-signature.ps1 `
  -InstallerPath frontend/windows-release/Atlas-<version>-Setup.exe -RequireSigned
```

### Certificate prerequisites for the release workflow

The release workflow expects these repository secrets:

| Secret / variable | Contents |
| --- | --- |
| Secret `ATLAS_WIN_CERT_BASE64` | Base64 of the `.pfx`: `[Convert]::ToBase64String([IO.File]::ReadAllBytes('cert.pfx'))`. |
| Secret `ATLAS_WIN_CERT_PASSWORD` | `.pfx` password. |
| Variable `ATLAS_WIN_PUBLISHER_NAME` | Certificate subject CN exactly as issued. |
| Variable `HERMES_SOURCE_ROOT` | Path to the `hermes-agent` checkout required by `build-backend.mjs`; the backend bundle `pip install -e`s it and collects `hermes_cli`. |
| Variable `RELEASE_RUNNER` | Optional self-hosted Windows runner label, e.g. `windows-release`. Defaults to `windows-latest`. |
| Variable `RELEASE_REQUIRE_SIGNING` | Set to `true` to fail the release instead of publishing an unsigned installer. |

The workflow decodes the PFX to `$RUNNER_TEMP/atlas-codesign.pfx` and exports
`ATLAS_WIN_CERT_FILE`. If `ATLAS_WIN_CERT_BASE64` is absent it emits a workflow
warning and builds unsigned; that artifact is for manual install only because
`frontend/src/main/releaseUpdate.ts` refuses unsigned installers. A real
Authenticode certificate (OV or EV, exportable PFX, timestamping network access
to `http://timestamp.digicert.com`) is required before enabling auto-update
distribution. No certificate exists in this repository.

## E2E scaffolding status

The existing GUI smokes remain manual: `npm --prefix frontend run e2e:smoke:w7`
and `e2e:smoke:w8` require a built Electron app, a real provider configuration,
and an isolated `ATLAS_DATA_DIR`; they are intentionally not wired into CI.
There is no WDIO/Electron harness, capture/replay fixture server, or general
fault-injection matrix in this tree; those remain follow-up work (test tooling,
not product runtime).
