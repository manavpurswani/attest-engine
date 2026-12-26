"""Where a deployment's private state lives, and how the pieces are wired together.

Everything private sits under one data directory (``./data`` by default, or
``$ATTEST_DATA``), which is gitignored:

    data/evidence.sqlite      evidence store (raw index, records, health, gaps, features)
    data/raw/                 raw response blobs, read-only files addressed by hash
    data/ledger.sqlite        all books, one hash chain each
    data/private/feeds.yaml   private feed entries (optional)
    data/private/collectors.yaml   collector options: places, zones, tickers (optional)
    data/private/books/<id>/  mandate.yaml and rules/*.yaml for each private book
    data/reports/             generated reports
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from attest.core import Clock, SystemClock
from attest.ledger import Ledger
from attest.registry import Registry, load_registry
from attest.store import EvidenceStore


def default_data_dir() -> Path:
    return Path(os.environ.get("ATTEST_DATA", "data")).resolve()


@dataclass
class Workspace:
    root: Path = field(default_factory=default_data_dir)
    clock: Clock = field(default_factory=SystemClock)

    @property
    def private_dir(self) -> Path:
        return self.root / "private"

    @property
    def reports_dir(self) -> Path:
        return self.root / "reports"

    @property
    def ledger_path(self) -> Path:
        return self.root / "ledger.sqlite"

    def exists(self) -> bool:
        return (self.root / "evidence.sqlite").exists()

    def store(self, read_only: bool = False) -> EvidenceStore:
        return EvidenceStore(self.root, clock=self.clock, read_only=read_only)

    def registry(self, with_exceptions: bool = True) -> Registry:
        reg = load_registry(self.private_dir / "feeds.yaml")
        if with_exceptions and self.ledger_path.exists():
            lg = Ledger(self.ledger_path, read_only=True)
            try:
                reg.add_exceptions(lg.feed_exceptions())
            finally:
                lg.close()
        return reg

    def ledger(self, read_only: bool = False) -> Ledger:
        reg = load_registry(self.private_dir / "feeds.yaml")
        if read_only and not self.ledger_path.exists():
            raise FileNotFoundError(f"no ledger at {self.ledger_path}; run `attest init`")
        return Ledger(self.ledger_path, clock=self.clock, feed_roles=reg.role,
                      read_only=read_only)

    def collector_options(self, name: str) -> dict[str, Any]:
        path = self.private_dir / "collectors.yaml"
        if path.exists():
            text = path.read_text("utf-8")
        else:
            text = resources.files("attest").joinpath("defaults/collectors.yaml") \
                .read_text("utf-8")
        data = yaml.safe_load(text) or {}
        opts = dict(data.get(name) or {})
        opts.setdefault("tmp_dir", str(self.root / "tmp"))
        return opts
