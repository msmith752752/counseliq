import os
import re
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from sec_engine import get_sec_filing_summary
from ai_engine import generate_executive_brief
from quiet_signals_engine import build_quiet_signals
from executive_risk_engine import calculate_executive_risk_score
from market_brief_engine import generate_market_brief
from stock_analysis_engine import build_stock_analysis
from options_signals_engine import build_options_signals
from convergence_engine import build_convergence, narrative_from_parts, tone_shift_from
from config import MARKET_DATA_ENABLED
from sec_financials_engine import build_company_snapshot
from cache import cache_status

app = FastAPI(
    title="CounselIQ API",
    description="Executive intelligence platform for SEC filings, leadership signals, and corporate strategy.",
    version="0.5.0",
)

# Web pages. Only these three files are served: mounting the whole folder
# would also expose the Python source, logs and anything else saved here.
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_WEB_PAGES = {"dashboard.html", "market_brief.html", "stock_analysis.html"}

# Tickers: letters/digits plus . or - (BRK.B, BF-B), at most 10 characters.
_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
MAX_BRIEF_TICKERS = 10


def _clean_ticker(raw: str) -> str:
    ticker = (raw or "").strip().upper()
    if not _TICKER_RE.match(ticker):
        raise HTTPException(status_code=400, detail=f"'{raw}' is not a valid ticker.")
    return ticker

# Allow local dashboard access
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def home():
    return {
        "app": "CounselIQ",
        "status": "running",
        "message": "CounselIQ backend is live.",
        "available_endpoints": [
            "/brief/{ticker}",
            "/market-brief",
            "/stock/{ticker}",
            "/company/{ticker}",
            "/options/{ticker}",
            "/convergence/{ticker}",
        ],
    }


@app.get("/ui/{page}")
def get_web_page(page: str):
    if page not in _WEB_PAGES:
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(os.path.join(_BASE_DIR, page), media_type="text/html")


@app.get("/market-brief")
def get_market_brief(tickers: Optional[str] = None):
    ticker_list = None
    if tickers:
        ticker_list = []
        for raw in tickers.split(","):
            if raw.strip():
                t = _clean_ticker(raw)
                if t not in ticker_list:
                    ticker_list.append(t)
        if len(ticker_list) > MAX_BRIEF_TICKERS:
            raise HTTPException(
                status_code=400,
                detail=f"At most {MAX_BRIEF_TICKERS} tickers per brief.",
            )
    return generate_market_brief(ticker_list or None)


@app.get("/brief/{ticker}")
def get_company_brief(ticker: str):
    ticker = _clean_ticker(ticker)

    # Retrieve SEC filing intelligence
    sec_data = get_sec_filing_summary(ticker)

    # Generate executive intelligence layer
    ai_brief = generate_executive_brief(ticker, sec_data)

    # Generate behind-the-scenes quiet signal intelligence
    quiet_signal_data = build_quiet_signals(ticker, sec_data, ai_brief)

    # Generate executive risk score
    executive_risk = calculate_executive_risk_score(
        ticker,
        sec_data,
        ai_brief,
        quiet_signal_data,
    )

    # Signal convergence (filings vs. options flow) — never let it break the brief
    try:
        convergence = build_convergence(
            ticker,
            narrative_from_parts(ai_brief, quiet_signal_data, executive_risk),
            late_filing=sec_data.get("late_filing"),
            tone_shift=tone_shift_from(sec_data),
        )
    except Exception as e:
        convergence = {"status": "error", "error": str(e)}

    return {
        "ticker": ticker.upper(),

        # Signal Convergence
        "convergence": convergence,
        "market_data_enabled": MARKET_DATA_ENABLED,

        # Executive intelligence
        "executive_summary": ai_brief["executive_summary"],
        "leadership_signal_score": ai_brief["leadership_signal_score"],
        "leadership_signal_label": ai_brief["leadership_signal_label"],
        "leadership_signal_explanation": ai_brief["leadership_signal_explanation"],
        "leadership_tone": ai_brief["leadership_tone"],
        "strategic_focus": ai_brief["strategic_focus"],
        "capital_allocation": ai_brief["capital_allocation"],
        "risk_themes": ai_brief["risk_themes"],
        "counseliq_interpretation": ai_brief["counseliq_interpretation"],

        # Quiet Signals Engine
        "quiet_signal_level": quiet_signal_data["quiet_signal_level"],
        "quiet_signal_summary": quiet_signal_data["quiet_signal_summary"],
        "quiet_signals": quiet_signal_data["quiet_signals"],

        # Executive Risk Engine
        "executive_risk_score": executive_risk["executive_risk_score"],
        "executive_risk_level": executive_risk["executive_risk_level"],
        "executive_risk_drivers": executive_risk["executive_risk_drivers"],
        "executive_risk_interpretation": executive_risk["executive_risk_interpretation"],

        # SEC filing intelligence
        "sec_summary": sec_data["filing_summary"],
        "latest_filings_reviewed": sec_data["latest_filings_reviewed"],
        "insider_filings": sec_data.get("insider_filings"),
        "selected_filing": sec_data["selected_filing"],
        "selected_filing_url": sec_data["selected_filing_url"],
        "selected_filing_text_length": sec_data["selected_filing_text_length"],
        "selected_filing_cleaned_text_length": sec_data["selected_filing_cleaned_text_length"],
        "selected_filing_text_preview": sec_data["selected_filing_text_preview"],

        # Late-filing notice (NT 10-Q / NT 10-K) in the last 120 days, if any
        "late_filing": sec_data.get("late_filing"),

        # Filing comparison engine
        "previous_comparable_filing": sec_data["previous_comparable_filing"],
        "previous_filing_url": sec_data["previous_filing_url"],
        "filing_comparison": sec_data["filing_comparison"],
        "filing_changes": sec_data["notable_changes"],

        # Additional analysis
        "risk_signals": sec_data["risk_flags"],
        "key_sections": sec_data["key_sections"],
        "narrative_chunks": sec_data["narrative_chunks"],

        # Future intelligence modules
        "insider_activity": "Pending insider analysis.",
    }


@app.get("/stock/{ticker}")
def get_stock_analysis(ticker: str):
    ticker = _clean_ticker(ticker)
    if not MARKET_DATA_ENABLED:
        raise HTTPException(status_code=404, detail="Market data is not available.")
    return build_stock_analysis(ticker)


@app.get("/company/{ticker}")
def get_company_snapshot(ticker: str):
    """Company profile and financials from free SEC data."""
    ticker = _clean_ticker(ticker)
    return build_company_snapshot(ticker)


@app.get("/options/{ticker}")
def get_options_signals(ticker: str):
    ticker = _clean_ticker(ticker)
    if not MARKET_DATA_ENABLED:
        raise HTTPException(status_code=404, detail="Market data is not available.")
    return build_options_signals(ticker)


@app.get("/convergence/{ticker}")
def get_signal_convergence(ticker: str):
    ticker = _clean_ticker(ticker)
    return build_convergence(ticker)


@app.get("/cache-status")
def get_cache_status():
    return cache_status()
