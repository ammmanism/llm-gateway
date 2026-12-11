## Summary

<!-- One paragraph: what changes and why. Link the issue if one exists. -->

## Architecture & Key Changes

<!-- Files/modules touched, new interfaces (signatures), data-flow changes,
     and anything reviewers must not regress. Call out deliberate non-goals. -->

## Verification Evidence

<!-- Paste EXACT command output — never paraphrase. Include:
     - pytest (command + result line, e.g. "N passed")
     - ruff check . and ruff format --check .
     - mypy src/
     - benchmark / load-test output, with the committed CSV path under
       benchmarks/results/ for any performance number quoted.
-->

```
# paste exact outputs here
```

## Security & Rollback Checklist

- [ ] No hardcoded secrets; virtual keys stored hashed, never logged raw
- [ ] No machine-specific absolute paths committed
- [ ] New endpoints behind auth/admin-key checks where applicable
- [ ] Deterministic offline tests included (no paid API keys required)
- [ ] Async resources (`httpx` clients, Redis pools, SSE streams, tasks) cleaned up in `finally:`/lifespan
- [ ] Rollback: safe to revert this PR's single squash commit? Any data/config migration to undo?
