## Summary

<!-- Briefly describe what changed and why. -->

## Verification

- [ ] `pre-commit run --all-files` (`ruff check`, `ruff format`, `markdownlint`, `zizmor`)
- [ ] `ty check src`
- [ ] `pytest`
- [ ] Checked against live NYT APIs if changing endpoints or models (`pytest -m live` or `python scripts/live_check.py` — describe what was checked, never include `NYT-S` cookies)
