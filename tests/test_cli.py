"""The command line, end to end on a small synthetic demo."""

import json

from typer.testing import CliRunner

from attest.cli import app
from attest.core import DISCLAIMER

runner = CliRunner()


def invoke(*args):
    return runner.invoke(app, list(args), catch_exceptions=False)


def test_every_command_prints_the_disclaimer(tmp_path):
    r = invoke("init", "--data", str(tmp_path / "d"))
    assert r.exit_code == 0 and DISCLAIMER in r.output


def test_feeds_list_shows_blocked_feeds(tmp_path):
    r = invoke("feeds", "list", "--data", str(tmp_path / "d"))
    line = next(x for x in r.output.splitlines() if x.strip().startswith("opensky_aircraft"))
    assert "blocked" in line and line.rstrip().endswith("no")


def test_restricted_feed_without_exception_is_refused_before_any_request(tmp_path):
    d = str(tmp_path / "d")
    invoke("init", "--data", d)
    r = invoke("collect", "massive_prices", "--data", d)
    assert r.exit_code == 1 and "blocked" in r.output and "restricted" in r.output


def test_demo_reports_and_ledger_round_trip(tmp_path):
    d = tmp_path / "demo"
    r = invoke("demo", "--dir", str(d), "--years", "1.7")
    assert r.exit_code == 0, r.output
    reports = sorted(p.name for p in (d / "reports" / "demo").iterdir())
    assert len(reports) == 4 and any(n.endswith("evaluation.html") for n in reports)
    assert invoke("ledger", "verify", "--data", str(d)).exit_code == 0
    out = tmp_path / "ledger.jsonl"
    assert invoke("ledger", "export", str(out), "--data", str(d)).exit_code == 0
    assert invoke("ledger", "verify-export", str(out)).exit_code == 0
    # Tamper with one exported entry: verification must fail.
    lines = out.read_text().splitlines()
    e = json.loads(lines[5])
    e["body"]["tampered"] = True
    lines[5] = json.dumps(e)
    out.write_text("\n".join(lines) + "\n")
    assert invoke("ledger", "verify-export", str(out)).exit_code == 1
    st = invoke("book", "status", "demo", "--data", str(d))
    assert "trades_paused" in st.output


def test_import_scenemeter_checks_a_lab_export(tmp_path):
    from pathlib import Path

    d = str(tmp_path / "d")
    invoke("init", "--data", d)
    fixture = Path(__file__).parent / "fixtures" / "parallax_synthetic_export.json"
    r = invoke("import-scenemeter", str(fixture), "--data", d)
    assert r.exit_code == 0, r.output
    assert "pipeline test" in r.output and "0 records written" in r.output
    bad = json.loads(fixture.read_text("utf-8"))
    bad["gates"][0]["passed"] = False
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(bad), "utf-8")
    r = invoke("import-scenemeter", str(p), "--data", d)
    assert r.exit_code == 1 and "refused" in r.output
    # The lab's old name still works, with a note.
    r = invoke("import-parallax", str(fixture), "--data", d)
    assert r.exit_code == 0 and "now import-scenemeter" in r.output
