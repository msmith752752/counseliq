from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

from sec_engine import get_sec_filing_summary
from ai_engine import generate_executive_brief
from quiet_signals_engine import build_quiet_signals
from executive_risk_engine import calculate_executive_risk_score
from institutional_positioning_engine import build_institutional_positioning_intelligence
from convergence_engine import build_convergence, tone_shift_from


DEFAULT_BRIEF_TICKERS = ["AAPL", "NVDA", "MSFT", "JPM", "AMZN"]


def _severity_rank(level: str) -> int:
    if not level:
        return 0

    level = level.lower()

    if "critical" in level:
        return 5
    if "high" in level:
        return 4
    if "elevated" in level:
        return 3
    if "moderate" in level:
        return 2
    if "low" in level:
        return 1

    return 0


def _safe_get_company_intelligence(ticker: str):
    try:
        sec_data = get_sec_filing_summary(ticker)
        ai_brief = generate_executive_brief(ticker, sec_data)
        quiet_signal_data = build_quiet_signals(ticker, sec_data, ai_brief)
        executive_risk = calculate_executive_risk_score(
            ticker,
            sec_data,
            ai_brief,
            quiet_signal_data,
        )
        institutional_positioning = build_institutional_positioning_intelligence(ticker)

        quiet_level = quiet_signal_data.get("quiet_signal_level", "Unknown")

        return {
            "ticker": ticker.upper(),
            "company": ticker.upper(),

            "quiet_signal_level": quiet_level,
            "severity_rank": _severity_rank(quiet_level),
            "leadership_signal_score": ai_brief.get("leadership_signal_score"),
            "leadership_signal_label": ai_brief.get("leadership_signal_label"),
            "leadership_tone": ai_brief.get("leadership_tone"),
            "quiet_signal_summary": quiet_signal_data.get("quiet_signal_summary"),
            "quiet_signals": quiet_signal_data.get("quiet_signals", []),
            "counseliq_interpretation": ai_brief.get("counseliq_interpretation"),

            "selected_filing": sec_data.get("selected_filing"),
            "selected_filing_url": sec_data.get("selected_filing_url"),
            "previous_comparable_filing": sec_data.get("previous_comparable_filing"),
            "filing_changes": sec_data.get("notable_changes", []),
            "late_filing": sec_data.get("late_filing"),
            "tone_shift": tone_shift_from(sec_data),

            "executive_risk_score": executive_risk["executive_risk_score"],
            "executive_risk_level": executive_risk["executive_risk_level"],
            "executive_risk_drivers": executive_risk["executive_risk_drivers"],
            "executive_risk_interpretation": executive_risk[
                "executive_risk_interpretation"
            ],

            "institutional_positioning_level": institutional_positioning[
                "institutional_positioning_level"
            ],
            "institutional_positioning_signals": institutional_positioning[
                "institutional_positioning_signals"
            ],
            "institutional_positioning_interpretation": institutional_positioning[
                "institutional_positioning_interpretation"
            ],

            "status": "ok",
        }

    except Exception as error:
        return {
            "ticker": ticker.upper(),
            "company": ticker.upper(),
            "quiet_signal_level": "Unavailable",
            "severity_rank": 0,
            "executive_risk_score": 0,
            "executive_risk_level": "Unavailable",
            "status": "error",
            "error": str(error),
        }


def _attach_convergence(brief: dict) -> None:
    """Adds a compact convergence result to one company brief (in place)."""
    if brief.get("status") != "ok":
        return
    try:
        narrative = {
            "executive_risk_level": brief.get("executive_risk_level"),
            "executive_risk_score": brief.get("executive_risk_score"),
            "quiet_signal_level": brief.get("quiet_signal_level"),
            "leadership_signal_label": brief.get("leadership_signal_label"),
        }
        c = build_convergence(brief["ticker"], narrative, late_filing=brief.get("late_filing"),
                              tone_shift=brief.get("tone_shift") or 0)
        brief["convergence"] = {
            "status": c.get("status"),
            "lean": c.get("lean"),
            "verdict": c.get("verdict"),
            "what_would_confirm": c.get("what_would_confirm"),
            "convergence_status": c.get("convergence_status"),
            "convergence_score": c.get("convergence_score"),
            "setup": c.get("setup"),
            "narrative_direction": (c.get("narrative") or {}).get("direction"),
            "flow_direction": (c.get("flow") or {}).get("direction"),
            "days_to_earnings": c.get("days_to_earnings"),
            "market_data_enabled": c.get("market_data_enabled"),
        }
    except Exception as error:
        brief["convergence"] = {"status": "error", "error": str(error)}


def generate_market_brief(tickers=None):
    current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    tickers_to_review = tickers or DEFAULT_BRIEF_TICKERS

    # Each company's SEC work runs in parallel. Three at a time keeps us well
    # under the SEC's limit of 10 requests per second.
    with ThreadPoolExecutor(max_workers=3) as pool:
        company_briefs = list(pool.map(_safe_get_company_intelligence, tickers_to_review))

    ranked_company_briefs = sorted(
        company_briefs,
        key=lambda item: item.get("executive_risk_score", 0),
        reverse=True,
    )

    # Signal convergence for each ticker (options data fetched in parallel)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(_attach_convergence, ranked_company_briefs))

    top_risk = ranked_company_briefs[0] if ranked_company_briefs else None

    return {
        "generated_at": current_time,
        "brief_type": "CounselIQ Morning Intelligence Brief",
        "version": "0.4.0",
        "tickers_reviewed": [ticker.upper() for ticker in tickers_to_review],
        "top_executive_risk": top_risk,
        "ranked_company_briefs": ranked_company_briefs,
        "counseliq_summary": (
            "CounselIQ now combines executive risk, quiet signals, filing changes, "
            "leadership interpretation, and institutional positioning intelligence."
        ),
    }