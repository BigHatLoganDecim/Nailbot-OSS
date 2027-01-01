# Contributing to NLBot

Real-world feedback, bug reports, documentation fixes and small reproducible patches are welcome.

## Start here

1. Read the [README](README.md) and run the offline demo.
2. Open an issue describing the problem or use case before large changes. Include operating system, Python version, steps, expected behavior and actual behavior.
3. Fork the repo, create a branch, install requirements, and run `python scripts/run_tests.py` and `python examples/offline_demo.py`.
4. Include a focused regression test for behavior changes. Pull requests should explain what changed and why.

The primary booking invariants are exclusive slot ownership in PostgreSQL, idempotent retry/cancellation and a calendar projection that does not become the source of truth. Do not bypass these for UX shortcuts.

Use only fictional clients, masters, phone numbers and calendars in examples or test fixtures. Never attach production logs, databases, tokens, service-account keys or identifying data. Use a GitHub noreply address for public commits if desired.

Database integration tests may modify the database; run those only against a fresh, disposable instance. The standard runner deliberately disables live services.

See [SECURITY.md](SECURITY.md) for private vulnerability reporting.
