"""Collectors, by name. Each is run by hand with ``attest collect <name>``."""

from attest.collectors.adsblol import AdsbLolAircraft
from attest.collectors.base import Collector, RunReport, env_key, run_collector
from attest.collectors.dma import DanishAIS
from attest.collectors.firms import NasaFirms
from attest.collectors.massive import MassiveCorporateActions, MassiveDailyBars
from attest.collectors.sec import SECCompanyFacts, SECCompanyTickers, SECSubmissions
from attest.collectors.usgs import USGSEarthquakes

COLLECTORS: dict[str, type[Collector]] = {
    "usgs_earthquakes": USGSEarthquakes,
    "nasa_firms": NasaFirms,
    "adsblol_aircraft": AdsbLolAircraft,
    "dma_ais": DanishAIS,
    "sec_companyfacts": SECCompanyFacts,
    "sec_submissions": SECSubmissions,
    "sec_company_tickers": SECCompanyTickers,
    "massive_prices": MassiveDailyBars,
    "massive_corporate_actions": MassiveCorporateActions,
}

__all__ = ["COLLECTORS", "Collector", "RunReport", "env_key", "run_collector"]
