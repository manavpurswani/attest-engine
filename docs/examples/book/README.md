# Example book

A starting point for a real paper book. Copy the folder to
`data/private/books/<book_id>/` (gitignored), rename `book_id`, and edit.

| File | Written to the ledger by | Can it change later? |
|---|---|---|
| `mandate.yaml` | `attest book create <book_id>` | Only with `attest book mandate-change`, dated, never backdated |
| `golive.yaml` | `attest book golive <book_id>` | No. Once, before the first paper trade |
| `rules/*.yaml` | `attest book rule <book_id> <file>` | No. A new version is a new registration |

The tickers here (AAA, BBB, CCC) and the feed `my_prices` are placeholders. A
price feed of your own needs a private registry entry; see
[COLLECTING.md](../../COLLECTING.md). The test suite loads these files with the
same validators the CLI uses, so they stay in step with the code.

Research output, not investment advice. Paper trading only.
