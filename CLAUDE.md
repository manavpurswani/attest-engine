# Research engine: working context for Claude Code

Working repo name: `attest-engine` (placeholder, owner has not confirmed it is free). Read `docs/VISION.md` for the full spec of what the finished product does. This file is the short version you load every session.

## What this is
A research engine that (1) produces base trade ideas with ordinary, well-understood methods (Stefan Jansen's Machine Learning for Trading toolkit, SEC filings, OpenBB fundamentals), (2) collects alternative data (aircraft, vessels, fires, news, camera counts) into a point-in-time evidence store, and (3) uses that evidence only to label an already-existing idea as confirmed, neutral or contradicted. Everything is paper traded and logged in an append-only ledger. A negative result ("the overlay added nothing") is a valid, finished outcome.

## Hard rules (do not break, even if asked in passing)
1. **Paper only.** No brokerage code, no order routing, no live-trading integration. Go-live criteria are written and dated before paper trading starts and are never edited afterward. No date or personal milestone is a criterion.
2. **Alternative data confirms, it never originates.** No code path may create a trade idea from alt data alone.
3. **Point-in-time.** Every record has `event_time` and `ingestion_time` (UTC). Any backtest or label may read only records with `ingestion_time` earlier than the decision time.
4. **Raw data is immutable.** Fixes go in a new version beside the original, naming the rule that made them.
5. **Pre-register.** Rules (feed, entity link, window, baseline, threshold) are written and timestamped before any outcome is known. Labels are written to the ledger before outcomes exist. At most two checks per trade type.
6. **Ledger is append-only and hash-chained.** Corrections are new entries pointing to the old one.
7. **Every output says it is research, not investment advice.**
8. **Public, openly licensed feeds only.** Every feed has a registry entry with terms; a feed with unknown terms is not collected. No tips, scraped private pages or data of unclear origin.
9. **No secrets in the repo.** If an API key shows up in a chat, commit or log, stop and tell the user to revoke it immediately before doing anything else.
10. **Do not invent facts about feeds, licenses or history.** If something is unverified, say so in the code comments and the registry ("unverified").

## Conventions
- All stored times in UTC. Python 3.11 or 3.12, lockfile, pinned dependencies.
- Tests with pytest; lint with ruff; pre-commit hooks including gitleaks.
- `data/` is gitignored; commit hashes and download scripts, never raw data. Commit `.env.example` only.
- Rules and mandates live in versioned YAML config; each registration is a git tag plus a published hash of the rule (hash is public, rule text may stay private).
- No real name, school or city in repo metadata or commit emails; use the GitHub no-reply address.
- Public repo holds the generic engine, method and evaluation code. Live rules, collected data, ledger and keys for any real book live in a separate private deployment and are never committed here.
- Support multiple **books** from the start (each with its own mandate file, positions, benchmark, go-live criteria). Records in one book can never be changed from another.

## Interfaces with the other projects
- **Perception lab** (`parallax-lab`, separate repo) exports time series into this store through the intake checks. It never writes labels. See "Perception-lab intake" in `docs/VISION.md`.
- **Terminal** (`contrastia`, separate repo) reads ideas, labels, checks, ledger entries and evidence snapshots through a read-only interface. It cannot change labels or rules.
- Neither depends on the other's cache. Each project must run if the others are missing.

## Proposed build order (owner has not approved this yet)
Slice 1 only: evidence store (raw layer, both timestamps, entity field, quality flags), one collector (aircraft or vessels) with its own health record, and the ledger (append-only, hash-chained, multi-book). No machine learning and no overlay in slice 1. Then the feed registry, then the base-idea layer, then the overlay and evaluation.

## Unverified or open (check before relying on)
- Which free feeds have recoverable history; assume forward-only until shown otherwise.
- Exact terms of every free feed (including commercial use).
- The owner's country's rules for brokerage access, moving money abroad and taxes: not researched. Do not assume anything.
- Jansen's repository: code is MIT, the book is paid, some datasets need separate licenses or keys. Free data: `data/download_all.py --free-only` (about 4 GB) or `--skip-firm-characteristics` (about 75 MB). Docker needed on Apple Silicon; WSL2 on Windows.
- The owner's computer and operating system are not known yet.
