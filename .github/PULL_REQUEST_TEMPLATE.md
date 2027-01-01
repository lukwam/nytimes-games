## Summary

<!-- Briefly describe what changed and why. -->

## Verification

- [ ] `pre-commit run --all-files` (or `ruff check`)
- [ ] `pytest`
- [ ] Checked against live NYT APIs if changing endpoints or models (`pytest -m live` or `python scripts/live_check.py` — describe what was checked, never include `NYT-S` cookies)
