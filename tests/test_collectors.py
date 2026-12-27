"""Collectors against mocked HTTP: terms gate, raw-first storage, health, gaps, secrets."""

import io
import json
import zipfile
from datetime import UTC, datetime, timedelta

import httpx

from attest.collectors import run_collector
from attest.collectors.adsblol import AdsbLolAircraft
from attest.collectors.dma import DanishAIS
from attest.collectors.firms import NasaFirms
from attest.collectors.massive import MassiveDailyBars, served_at
from attest.collectors.sec import SECCompanyFacts
from attest.collectors.usgs import USGSEarthquakes

SECRET = "sk_test_DO_NOT_LEAK_123"


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def no_network(request):
    raise AssertionError(f"network must not be touched: {request.url}")


def nosleep(_):
    return None


USGS_BODY = json.dumps({"features": [
    {"id": "us1", "properties": {"time": 1735689600000, "updated": 1735693200000, "mag": 5.1,
                                 "magType": "mww", "place": "Example Ridge", "status": "reviewed",
                                 "type": "earthquake", "tsunami": 0, "sig": 400, "net": "us"},
     "geometry": {"coordinates": [140.1, 35.2, 10.0]}},
    {"id": "us2", "properties": {"time": 1735693200000, "mag": None, "status": "automatic"},
     "geometry": {"coordinates": [10.0, 50.0, 5.0]}},
]}).encode()


def test_usgs_raw_first_records_and_health(store, registry):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, content=USGS_BODY,
                              headers={"content-type": "application/json"})
    c = USGSEarthquakes(client(handler), sleep=nosleep)
    rep = run_collector(c, store, registry, start=datetime(2025, 1, 1, tzinfo=UTC),
                        end=datetime(2025, 1, 2, tzinfo=UTC))
    assert rep.status == "ok" and rep.raw_count == 1 and rep.records_written == 2
    recs = store.query(as_of=store.clock.now() + timedelta(seconds=1), feed_id="usgs_earthquakes")
    by = {r.record_key: r for r in recs}
    assert by["us1"].payload["mag"] == 5.1 and by["us1"].lat == 35.2
    flags = by["us2"].quality_flags
    assert "missing_magnitude" in flags and "unreviewed" in flags
    assert by["us1"].lineage["parser"] == "usgs_geojson@1"
    raw_id = by["us1"].lineage["raw_ids"][0]
    assert store.read_raw(raw_id) == USGS_BODY
    run = store.runs("usgs_earthquakes")[0]
    assert run["status"] == "ok" and run["records_written"] == 2


def test_backfill_sets_assumed_availability(store, registry):
    c = USGSEarthquakes(client(lambda r: httpx.Response(200, content=USGS_BODY)), sleep=nosleep)
    run_collector(c, store, registry, start=datetime(2025, 1, 1, tzinfo=UTC),
                  end=datetime(2025, 1, 2, tzinfo=UTC), backfill=True)
    r = next(x for x in store.query(as_of=store.clock.now() + timedelta(seconds=1))
             if x.record_key == "us1")
    assert r.available_time_assumed == r.event_time + timedelta(hours=1)
    assert "availability_assumed" in r.quality_flags


def test_blocked_feed_sends_no_request_and_logs_blocked(store, registry):
    class OpenSkyProbe(USGSEarthquakes):
        feed_id = "opensky_aircraft"

    rep = run_collector(OpenSkyProbe(client(no_network), sleep=nosleep), store, registry)
    assert rep.status == "blocked" and "written agreement" in rep.errors[0]
    assert store.runs("opensky_aircraft")[0]["status"] == "blocked"


def test_overdue_terms_check_blocks_collection(tmp_path, registry):
    from attest.core import SimulatedClock
    from attest.store import EvidenceStore

    checked = registry.get("usgs_earthquakes").checked
    late = SimulatedClock(datetime.combine(checked + timedelta(days=120), datetime.min.time(),
                                           tzinfo=UTC))
    st = EvidenceStore(tmp_path / "late", clock=late)
    rep = run_collector(USGSEarthquakes(client(no_network), sleep=nosleep), st, registry)
    assert rep.status == "blocked" and "Re-read the terms page" in rep.errors[0]


def test_missing_key_is_blocked_with_plain_reason(store, registry):
    rep = run_collector(NasaFirms(client(no_network), key=None, sleep=nosleep), store, registry)
    assert rep.status == "blocked" and "FIRMS_MAP_KEY" in rep.errors[0]


def test_restricted_feed_without_exception_is_blocked(store, registry):
    rep = run_collector(MassiveDailyBars(client(no_network), key=SECRET, sleep=nosleep), store,
                        registry)
    assert rep.status == "blocked" and "restricted" in rep.errors[0]


FIRMS_CSV = ("latitude,longitude,bright_ti4,scan,track,acq_date,acq_time,satellite,instrument,"
             "confidence,version,bright_ti5,frp,daynight\n"
             "40.1,-95.2,330.1,0.4,0.4,2025-01-01,0712,N,VIIRS,n,2.0NRT,290.0,4.2,N\n"
             "41.1,-96.2,320.1,0.4,0.4,2025-01-01,1930,N,VIIRS,l,2.0NRT,280.0,1.2,D\n")


def test_firms_key_never_reaches_store_or_errors(store, registry):
    seen = []

    def handler(req):
        seen.append(str(req.url))
        if "data_availability" in str(req.url):
            return httpx.Response(200, text="data_id,min_date,max_date\n")
        return httpx.Response(200, text=FIRMS_CSV)
    c = NasaFirms(client(handler), key=SECRET, sleep=nosleep)
    rep = run_collector(c, store, registry, start=datetime(2025, 1, 1, tzinfo=UTC),
                        end=datetime(2025, 1, 2, tzinfo=UTC))
    assert rep.records_written == 2 and SECRET in seen[0]  # the key is used in the request...
    rows = store.conn.execute("SELECT endpoint, params FROM raw_responses").fetchall()
    dump = json.dumps([dict(r) for r in rows])
    assert SECRET not in dump and "{MAP_KEY}" in dump  # ...but never stored
    recs = store.query(as_of=store.clock.now() + timedelta(seconds=1), feed_id="nasa_firms")
    assert sorted(r.event_time.hour for r in recs) == [7, 19]
    assert any("low_confidence" in r.quality_flags for r in recs)


def test_firms_quiet_day_is_kept_as_an_empty_window_marker(store, registry):
    header = FIRMS_CSV.splitlines()[0] + "\n"

    def handler(req):
        if "data_availability" in str(req.url):
            return httpx.Response(200, text="data_id,min_date,max_date\n")
        return httpx.Response(200, text=header)
    c = NasaFirms(client(handler), key=SECRET, sleep=nosleep)
    rep = run_collector(c, store, registry, start=datetime(2025, 1, 1, tzinfo=UTC),
                        end=datetime(2025, 1, 2, tzinfo=UTC))
    (r,) = store.query(as_of=store.clock.now() + timedelta(seconds=1), feed_id="nasa_firms")
    assert rep.records_written == 1 and r.quality_flags == ("empty_window",)
    assert r.payload["detections"] == 0


def test_http_error_records_a_gap_and_partial_status(store, registry):
    c = NasaFirms(client(lambda r: httpx.Response(503, text="down")), key=SECRET, sleep=nosleep)
    rep = run_collector(c, store, registry, start=datetime(2025, 1, 1, tzinfo=UTC),
                        end=datetime(2025, 1, 2, tzinfo=UTC))
    assert rep.status == "partial" and rep.gaps
    assert store.gaps("nasa_firms")[0]["reason"].startswith("HTTP 503")
    assert SECRET not in json.dumps(rep.errors)


def test_rate_limit_stops_the_run(store, registry):
    n = []

    def handler(req):
        n.append(1)
        return httpx.Response(429, headers={"Retry-After": "60"})
    c = USGSEarthquakes(client(handler), sleep=nosleep)
    rep = run_collector(c, store, registry, start=datetime(2025, 1, 1, tzinfo=UTC),
                        end=datetime(2025, 3, 1, tzinfo=UTC))
    assert rep.status == "failed" and len(n) == 1 and "429" in rep.errors[0]
    assert store.gaps("usgs_earthquakes")


def test_parse_error_keeps_raw_and_reports(store, registry):
    c = USGSEarthquakes(client(lambda r: httpx.Response(200, content=b"not json")),
                        sleep=nosleep)
    rep = run_collector(c, store, registry, start=datetime(2025, 1, 1, tzinfo=UTC),
                        end=datetime(2025, 1, 2, tzinfo=UTC))
    assert rep.status == "partial" and rep.raw_count == 1 and "parse error" in rep.errors[0]


ADSB_BODY = json.dumps({"now": 1735732800000, "ac": [
    {"hex": "a1b2c3", "flight": "DAL123 ", "t": "B738", "alt_baro": 3000, "lat": 33.6,
     "lon": -84.4, "seen_pos": 2},
    {"hex": "d4e5f6", "flight": "N12345", "dbFlags": 8, "lat": 33.7, "lon": -84.5},  # LADD
    {"hex": "aaaaaa", "dbFlags": 4, "lat": 33.7, "lon": -84.5},  # PIA
    {"hex": "~123456", "lat": 33.7, "lon": -84.5},  # TIS-B, no stable identity
]}).encode()


def test_adsblol_drops_privacy_flagged_aircraft(store, registry):
    c = AdsbLolAircraft(client(lambda r: httpx.Response(200, content=ADSB_BODY)), sleep=nosleep,
                        places=[{"id": "KATL", "lat": 33.6367, "lon": -84.4281,
                                 "radius_nm": 15}])
    rep = run_collector(c, store, registry)
    assert rep.records_written == 1
    (r,) = store.query(as_of=store.clock.now() + timedelta(seconds=1),
                       feed_id="adsblol_aircraft")
    assert r.entity_id == "a1b2c3" and r.region == "KATL"


def test_adsblol_empty_snapshot_is_kept_as_evidence(store, registry):
    body = json.dumps({"now": 1735732800000, "ac": []}).encode()
    c = AdsbLolAircraft(client(lambda r: httpx.Response(200, content=body)), sleep=nosleep,
                        places=[{"id": "KATL", "lat": 33.6, "lon": -84.4}])
    run_collector(c, store, registry)
    (r,) = store.query(as_of=store.clock.now() + timedelta(seconds=1))
    assert "empty_snapshot" in r.quality_flags


def make_dma_zip():
    header = ("# Timestamp,Type of mobile,MMSI,Latitude,Longitude,Navigational status,ROT,SOG,"
              "COG,Heading,IMO,Callsign,Name,Ship type,Cargo type,Width,Length,"
              "Type of position fixing device,Draught,Destination,ETA,Data source type,A,B,C,D")
    rows = [
        "23/12/2026 10:00:01,Class A,219000001,57.70,10.60,Moored,,0,,,IMO1,OXAA,TANKER ONE,"
        "Tanker,,20,180,GPS,9.5,SKAGEN,,AIS,,,,",
        "23/12/2026 10:30:01,Class A,219000001,57.71,10.61,Moored,,0,,,IMO1,OXAA,TANKER ONE,"
        "Tanker,,20,180,GPS,9.5,SKAGEN,,AIS,,,,",  # same hour: deduplicated
        "23/12/2026 11:00:01,Class A,219000001,57.71,10.61,Moored,,0,,,IMO1,OXAA,TANKER ONE,"
        "Tanker,,20,180,GPS,9.5,SKAGEN,,AIS,,,,",
        "23/12/2026 10:00:01,Class B,219999999,57.70,10.60,,,5,,,,,MY BOAT,Pleasure,,3,9,GPS,,,"
        ",AIS,,,,",
        "23/12/2026 10:00:01,Class A,219000002,54.00,8.00,Under way,,12,,,IMO2,OXBB,FAR AWAY,"
        "Tanker,,20,180,GPS,9.5,ROTTERDAM,,AIS,,,,",
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("aisdk-2026-12-23.csv", "\n".join([header, *rows]) + "\n")
    return buf.getvalue()


def test_dma_keeps_tankers_in_zones_and_drops_leisure_craft(store, registry, tmp_path):
    zbytes = make_dma_zip()
    listing = ("<ListBucketResult><Contents><Key>aisdk-2026-12-23.zip</Key>"
               "<LastModified>2026-12-26T00:15:00.000Z</LastModified><ETag>x</ETag>"
               "<Size>123</Size></Contents></ListBucketResult>")

    def handler(req):
        if "list-type" in str(req.url):
            return httpx.Response(200, text=listing)
        return httpx.Response(200, content=zbytes)
    c = DanishAIS(client(handler), sleep=nosleep, tmp_dir=str(tmp_path), ship_types=["Tanker"])
    rep = run_collector(c, store, registry, start=datetime(2026, 12, 23, tzinfo=UTC),
                        end=datetime(2026, 12, 24, tzinfo=UTC), backfill=True)
    assert rep.status == "ok", rep.errors
    recs = store.query(as_of=store.clock.now() + timedelta(seconds=1), feed_id="dma_ais")
    assert [r.record_key for r in recs] == ["219000001:skagen_anchorage:2026-12-23T10",
                                            "219000001:skagen_anchorage:2026-12-23T11"]
    assert all("tz_assumed_utc" in r.quality_flags for r in recs)
    assert recs[0].available_time_assumed == datetime(2026, 12, 26, 0, 15, tzinfo=UTC)
    raw_path = store.raw_path(recs[0].lineage["raw_ids"][0])
    assert raw_path.suffix == ".bin" and raw_path.read_bytes() == zbytes


def test_massive_with_exception_stores_unadjusted_bars(store, registry):
    feed = registry.get("massive_prices")
    registry.add_exceptions([{"feed": "massive_prices", "terms_ref": feed.terms_ref}])
    body = json.dumps({"status": "OK", "results": [
        {"T": "DAL", "o": 50, "h": 51, "l": 49, "c": 50.5, "v": 1e6, "vw": 50.2, "n": 9,
         "t": 1734728400000}]}).encode()
    auth = []

    def handler(req):
        auth.append(req.headers.get("authorization"))
        assert "apiKey" not in str(req.url)
        return httpx.Response(200, content=body)
    c = MassiveDailyBars(client(handler), key=SECRET, sleep=nosleep)
    rep = run_collector(c, store, registry, start=datetime(2024, 12, 20, tzinfo=UTC),
                        end=datetime(2024, 12, 21, tzinfo=UTC), backfill=True)
    assert rep.records_written == 1 and auth == [f"Bearer {SECRET}"]
    (r,) = store.query(as_of=store.clock.now() + timedelta(seconds=1), feed_id="massive_prices")
    assert r.payload["adjusted"] is False and r.payload["c"] == 50.5
    assert r.available_time_assumed == served_at(datetime(2024, 12, 20).date())
    dump = json.dumps([dict(x) for x in store.conn.execute("SELECT * FROM raw_responses")])
    assert SECRET not in dump


def test_sec_user_agent_is_sent_but_never_stored(store, registry):
    ua = "Example Research you@example.com"
    facts = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [
        {"start": "2023-01-01", "end": "2023-12-31", "val": 1000, "accn": "0001-23",
         "fy": 2023, "fp": "FY", "form": "10-K", "filed": "2024-02-10"}]}}}}}

    def handler(req):
        assert req.headers["user-agent"] == ua
        if req.url.path.endswith("company_tickers.json"):
            return httpx.Response(200, json={"0": {"cik_str": 27904, "ticker": "DAL",
                                                   "title": "Example"}})
        return httpx.Response(200, json=facts)
    c = SECCompanyFacts(client(handler), key=ua, sleep=nosleep, tickers=["DAL"])
    rep = run_collector(c, store, registry, backfill=True)
    assert rep.records_written == 1
    (r,) = store.query(as_of=store.clock.now() + timedelta(seconds=1),
                       feed_id="sec_companyfacts")
    assert r.available_time_assumed == datetime(2024, 2, 11, 12, tzinfo=UTC)
    everything = json.dumps([dict(x) for x in store.conn.execute("SELECT * FROM raw_responses")])
    assert "you@example.com" not in everything


def test_network_blips_are_retried_then_recorded_as_a_gap(store, registry):
    from attest.collectors.base import TRANSIENT_RETRIES

    tries = []

    def flaky(req):
        tries.append(req)
        if len(tries) <= 2:
            raise httpx.ConnectError("connection reset by peer", request=req)
        return httpx.Response(200, content=USGS_BODY)
    waits = []
    c = USGSEarthquakes(client(flaky), sleep=waits.append)
    win = {"start": datetime(2025, 1, 1, tzinfo=UTC), "end": datetime(2025, 1, 2, tzinfo=UTC)}
    rep = run_collector(c, store, registry, **win)
    assert rep.status == "ok" and rep.records_written == 2 and len(tries) == 3
    assert len([w for w in waits if w >= 30]) == 2

    def down(req):
        raise httpx.ConnectError("nodename nor servname provided", request=req)
    calls = []
    rep = run_collector(USGSEarthquakes(client(lambda r: calls.append(r) or down(r)),
                                        sleep=nosleep), store, registry, **win)
    assert rep.status == "failed" and len(calls) == TRANSIENT_RETRIES + 1
    assert store.gaps("usgs_earthquakes")
