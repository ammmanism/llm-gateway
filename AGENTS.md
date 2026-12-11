# AGENTS.md — Engineering Contracts for `llm-gateway`

These rules bind every human and AI session working in this repository.
When instructions conflict, this file wins for process; correctness wins
over speed, always.

## 1. Branching & commits

- **Never commit directly to `main`.** Always branch from an up-to-date
  `main`: `git checkout main && git pull --ff-only origin main`, then
  `git checkout -b <type>/<short-topic>`.
- **Conventional Commits are mandatory:** `feat:`, `fix:`, `perf:`,
  `test:`, `ci:`, `docs:`, `chore:` (optional scope: `feat(auth): …`).
- **Small atomic commits**, one subsystem per commit. A reviewer must be
  able to revert any single commit without breaking the others.
- Open a PR for every branch; **squash-merge** once checks are green, then
  delete the branch and re-sync `main` (`git pull --ff-only`).

## 2. Secrets, paths, and claims

- **Zero hardcoded secrets.** Keys/tokens come from the environment or a
  secret manager. Virtual API keys are stored only as SHA-256 hashes and
  never logged raw.
- **Zero machine-specific absolute paths** (e.g. `C:\Users\...`,
  `/home/<user>/...`) in code, docs, tests, or CI. Use repo-relative paths
  and environment variables.
- **Zero unverified benchmark numbers in Markdown.** A performance claim
  requires a committed CSV under `benchmarks/results/` produced by a
  runnable script; paste the exact command output, never paraphrase.

## 3. Verification gate (every PR, no exceptions)

Every new feature MUST include deterministic **offline** `pytest` tests
(no paid API keys, no live upstreams — use fakes/`fakeredis`/mocks) and
pass, with exact output pasted into the PR's Verification Evidence section:

```bash
ruff check .
ruff format --check .
mypy src/
pytest -v            # or the scoped equivalent, stated explicitly
```

If a test fails, **stop and report it**. Never fix around a failing test
silently, skip it, or weaken its assertions to make the run green.

## 4. Resource cleanup

Every async I/O resource — `httpx.AsyncClient`, Redis client/pool, SSE
stream, background task — MUST be cleaned up in a `finally:` block or a
FastAPI lifespan handler. Fire-and-forget tasks must be tracked (bounded
set/group) and drained on shutdown; a hanging shadow/background call must
never leak or block the primary response.

## 5. Change discipline

- Do not touch more than **one coupled core area** per task
  (`core/server.py`, provider factories, and billing paths are coupled;
  coordinate before editing two at once).
- Keep production modules focused and ≤ ~200 lines where practical;
  deliver by function/class, not by mass rewrite.
- Preserve backward-compatible public APIs unless the PR explicitly
  documents a breaking change and its migration.
- Correctness precedes performance: parity/behaviour tests gate any
  optimisation claim.
