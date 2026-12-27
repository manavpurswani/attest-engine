# Contributing

```sh
uv sync                      # Python 3.11 or 3.12
uv run ruff check src tests
uv run pytest -q             # fast suite, about 30 seconds
ATTEST_SLOW=1 uv run pytest -q tests/test_known_answer.py   # full synthetic runs, a few minutes
pre-commit install           # ruff, gitleaks, and a hook that refuses data/ and .env
```

Ground rules, enforced by tests where they can be:

- **No brokerage or order-routing code.** Paper only.
- **Alternative data never creates an idea.** It only labels one.
- **Every read names an `as_of`.** No code path reads records ingested after a decision.
- **Raw data and ledger entries are never changed.** Corrections are new entries.
- **A new feed needs a registry entry** with its terms, the live pages they came from
  and the date they were read. If the terms are unclear, mark them `unverified`; the
  collector will refuse to run, which is the point.
- **No collected data, keys or live rules in commits.** Tests use invented data
  (`SYN-...` tickers, "Example Team" names).
- **Every new invariant gets a test**, and every kill rule a test against a simulated
  failure.

Copy in docs and reports: plain words, no em dashes, numbers with their sample size
and interval.

macOS note: if `uv run` cannot import `attest`, the editable-install `.pth` file in
`.venv/lib/python3.*/site-packages/` may have picked up the hidden flag; clear it with
`chflags nohidden .venv/lib/python3.*/site-packages/*.pth`.
