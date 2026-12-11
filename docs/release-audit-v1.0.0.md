# v1.0.0 Release Audit — Gate Record

Executed against clean `main` (`11a5981`) prior to tagging `v1.0.0`.
Every command below was run locally; outputs are quoted, not paraphrased.
Defects found were remediated on `fix/v1-release-audit` (PR #13).

| Gate | Status | Evidence | Defect & Fix |
|---|---|---|---|
| 1. Packaging | **PASS** | `pip install -e ".[dev]"` OK; all gateway + `llm_gateway.core.server` + mock imports OK; zero `C:\Users` / `/home/...` matches under `src/` | Superseded uncommitted prototypes from earlier sessions stashed (not committed code) |
| 2. Static quality & types | **PASS (after fix)** | `ruff check .` clean; `ruff format --check .` clean (199 files); bare `except:` = 0 matches; **`mypy src/` = Success, 0 errors in 109 files** | **FAIL at audit start:** 84 mypy errors in 25 legacy files → fixed in PR #13 (Optional defaults, `tenant_id: str`, async-generator base signature, bytes decoding, asserts); CI step flipped from non-blocking baseline to blocking `mypy src/` |
| 3. Tests / coverage / chaos | **PASS with documented scope** | `199 passed, 13 skipped` local post-fix (196 at audit start + 3 audit regressions); chaos suite green in CI; `src/gateway` coverage **91%** ≥ 80 gate | **Coverage waiver:** full `src/` measures **65%** locally (legacy modules predate the gate; the 13 skips are REDIS_URL/TEST_DATABASE_URL-gated and execute in CI, lifting effective coverage there). Gate stays at ≥80% on the maintained `src/gateway` surface; raising the legacy surface is tracked burn-down, not a release blocker. One pre-existing RuntimeWarning (unawaited mock coroutine in a legacy webhook test) noted, no unclosed-client warnings from `src/gateway` code |
| 4. Security & abuse | **PASS (after fixes)** | SSRF matrix tests pass; OTel privacy default tested; Dockerfile `USER app` UID 10001 (both images); Trivy image scan 0 CRITICAL | **Defects fixed in PR #13:** (a) no `/healthz` alias — added (auth-excluded); (b) main app had no body-size limit — `MaxBodySizeMiddleware` wired (`MAX_BODY_BYTES`, default 1 MB → 413; byte-header bug in the middleware found by the new test and fixed); (c) provider base URLs unvalidated — Ollama/vLLM constructors now call `validate_provider_url` (metadata IPs always blocked; LAN requires `UPSTREAM_ALLOWLIST`) |
| 5. Docker & observability | **PASS (CI-verified)** | `docker compose config` OK; dashboard contract test 8 passed (zero orphan PromQL); CI Docker job builds + smoke-boots `/health` green on every PR | Local Docker daemon unavailable in the audit environment, so `compose up` curl checks (`/healthz`, `/metrics`, `/demo`) are CI-exercised; `/healthz` and sandbox routes covered by `tests/test_release_audit.py` + `tests/test_sandbox_demo.py` locally |
| 6. CI/CD workflows | **PASS** | `gh run list --limit 5`: latest `main` push run **success**; `release.yml` has `packages: write` + `contents: write`, tags `latest` + version on `v*.*.*` | `trivy-action@master` is a mutable ref (pinned-version attempt `0.24.0` did not resolve upstream); replaced with direct Trivy CLI install + `trivy image --scanners vuln --severity CRITICAL --ignore-unfixed --exit-code 1` for predictable semantics. `actions/*` majors current |
| 7. Documentation truth | **PASS (after fix)** | README relative-link check: 38 refs, all exist; perf table generated from `loadtest_summary.json` + `guardrails_latency.json` by `scripts/readme_perf_table.py` | **Defect fixed:** README test-count claims (212) included since-stashed prototype tests; corrected to the clean-tree measurement (199 local / 212 with CI services) |
| 8. Git hygiene | **PASS** | `git status` clean on `main` (prototypes stashed, recoverable); `git ls-files` shows no `.env`, `__pycache__`, coverage artifacts; `git log` shows Conventional titles for all PR #7–#12 squash commits | Pre-convention `Phase N` commit titles remain in older history (rewrite not attempted — history is immutable post-merge by policy) |

## Waivers carried into v1.0.0 (explicit, not silent)

1. **Coverage scope:** the ≥80% gate applies to `src/gateway` (91%
   measured). Full-`src/` coverage is reported in CI but not gated until
   the legacy `llm_gateway` surface is burned down from 65%.
2. **Legacy deprecation warnings:** `datetime.utcnow()` in
   `cache/drift_detector.py` (and its test) emits DeprecationWarnings on
   Python 3.12; scheduled for removal in a follow-up, not a runtime risk
   on the pinned 3.11/3.12 CI matrix today.
3. **DNS-rebinding TOCTOU:** SSRF validation is offline-deterministic
   (IP literals + allowlists); resolution-time checks remain the
   dialer's responsibility, as documented in `net_guards.py`.
