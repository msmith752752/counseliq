"""App-wide switches."""
import os

# Live prices, analyst targets and options data come from a licensed market
# data provider. Until one is in place this stays OFF, and CounselIQ runs on
# free, public SEC data only. Turn on with COUNSELIQ_MARKET_DATA=1.
MARKET_DATA_ENABLED = os.getenv("COUNSELIQ_MARKET_DATA", "0") == "1"
