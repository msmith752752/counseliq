"""
convergence_engine.py
CounselIQ — Signal Convergence Module

Cross-references two independent reads on a company:

  1. NARRATIVE  — what management's SEC filings say beneath the surface
                  (executive risk, quiet signals, leadership tone)
  2. FLOW       — what options traders are actually doing right now
                  (call/put mix, put/call ratio, IV skew, unusual calls)

When both point the same way, that's convergence: a stronger, cleaner
setup for a defined-risk options position (buy calls or buy puts).
When they disagree, that's divergence: the app says stay out.

Educational use only. Not financial advice.
"""

from datetime import datetime, date

from sec_engine import get_sec_filing_summary
from ai_engine import generate_executive_brief
from quiet_signals_engine import build_quiet_signals
from executive_risk_engine import calculate_executive_risk_score
from config import MARKET_DATA_ENABLED
from options_signals_engine import build_options_signals, score_flow
from stock_analysis_engine import build_stock_analysis


# ── Narrative side ───────────────────────────────────────────────────────────

_EXEC_RISK_BEAR = {"severe": 3, "high": 3, "elevated": 2, "moderate": 2, "watch": 1, "low": 0}
_QUIET_BEAR = {"elevated": 2, "watch": 1, "calm": 0}
_LEADERSHIP = {"strong": 2, "stable": 1, "cautious": -1, "weak": -2, "defensive": -2}


_PLAIN_LEVEL = {"watch": "worth watching"}


def _plain(level):
    l = (level or "").strip()
    return _PLAIN_LEVEL.get(l.lower(), l.lower())


def _score_narrative(exec_risk_level, quiet_level, leadership_label):
    """Returns (score, reasons). Negative = bearish, positive = bullish."""
    reasons = []
    score = 0

    er = (exec_risk_level or "").lower()
    bear = _EXEC_RISK_BEAR.get(er, 0)
    if bear:
        score -= bear
        reasons.append(f"Executive risk: {_plain(exec_risk_level)}")
    elif er == "low":
        score += 1
        reasons.append("Executive risk: low")

    ql = (quiet_level or "").lower()
    qb = _QUIET_BEAR.get(ql, 0)
    if qb:
        score -= qb
        reasons.append(f"Quiet signals: {_plain(quiet_level)}")
    elif ql == "calm":
        score += 1
        reasons.append("Quiet signals: calm")

    ll = (leadership_label or "").lower()
    lp = _LEADERSHIP.get(ll, 0)
    if lp:
        score += lp
        reasons.append(f"Leadership tone: {_plain(leadership_label)}")

    return score, reasons


# ── Flow side ────────────────────────────────────────────────────────────────

def _num(v):
    try:
        return float(v)
    except Exception:
        return None


def _score_flow(options):
    """Returns (score, reasons). Negative = bearish, positive = bullish."""
    return score_flow((options or {}).get("summary") or {})


def _direction(score, threshold=2):
    if score >= threshold:
        return "Bullish"
    if score <= -threshold:
        return "Bearish"
    return "Neutral"


# ── Earnings timing ──────────────────────────────────────────────────────────

def _days_to_earnings(earnings_date):
    if not earnings_date:
        return None
    try:
        d = datetime.fromisoformat(str(earnings_date)[:10]).date()
        return (d - date.today()).days
    except Exception:
        return None


# ── Plain-English verdict ───────────────────────────────────────────────────

def plain_verdict(n_dir, f_dir):
    """Returns (lean, verdict, what_would_confirm) in everyday language.

    `lean` is deliberately not "Calls"/"Puts": it describes what the data
    leans toward, not a trade to make.
    """
    if n_dir == f_dir == "Bullish":
        return ("Bullish lean",
                "Filings and options both lean bullish.",
                "Watch for put buying to pick up or the filings to turn cautious.")
    if n_dir == f_dir == "Bearish":
        return ("Bearish lean",
                "Filings turned cautious and options traders agree.",
                "Watch for call buying to return or the filings to steady.")
    if n_dir != "Neutral" and f_dir != "Neutral":
        return ("Mixed",
                f"Filings lean {n_dir.lower()}, but options traders lean {f_dir.lower()}.",
                "One side changing direction would settle it.")
    if n_dir == "Bearish":
        return ("Watch",
                "Filings turned cautious. Options traders haven't followed yet.",
                "Put buying picks up, or puts start costing more than calls.")
    if n_dir == "Bullish":
        return ("Watch",
                "Filings got more confident. Options traders haven't followed yet.",
                "Call buying picks up, or calls start costing more than puts.")
    if f_dir == "Bullish":
        return ("Watch",
                "Options traders lean bullish. The filings haven't confirmed it.",
                "A filing with more confident language or less risk language.")
    if f_dir == "Bearish":
        return ("Watch",
                "Options traders lean bearish. The filings haven't confirmed it.",
                "A filing with more risk or debt language.")
    return ("No clear signal",
            "No strong lean in the filings or the options right now.",
            "A new filing or a shift in options flow.")


def _warning_count(narrative):
    """How many filing reads point to caution (worth watching or worse)."""
    n = 0
    if _EXEC_RISK_BEAR.get((narrative.get("executive_risk_level") or "").lower(), 0):
        n += 1
    if _QUIET_BEAR.get((narrative.get("quiet_signal_level") or "").lower(), 0):
        n += 1
    if _LEADERSHIP.get((narrative.get("leadership_signal_label") or "").lower(), 0) < 0:
        n += 1
    return n


def filings_verdict(n_dir, late_filing=None, warnings=0):
    """(lean, verdict, what_to_watch) when only SEC data is available."""
    if late_filing and not late_filing.get("report_filed_since"):
        return ("Watch",
                "The company told the SEC its report would be late, and it hasn't been filed yet.",
                "Whether the report arrives, and whether it brings a restatement or auditor changes.")
    if n_dir == "Bearish":
        return ("Cautious",
                "The latest filing turned more cautious: more risk, legal or debt language than the last one.",
                "Whether the next filing adds more of the same, or walks it back.")
    if n_dir == "Bullish":
        return ("Confident",
                "The latest filing looks healthy: low executive risk, no quiet warning signs and a steady leadership tone.",
                "Whether the next filing stays this clean.")
    # Steady overall. Name any warning signs so the badge never contradicts
    # the signals listed under it; never claim an upbeat tone we didn't measure.
    if warnings:
        return ("Steady",
                "Mostly steady, with a few warning signs in this filing. Not enough to call it cautious.",
                "Whether those warning signs grow in the next filing. That would turn it cautious.")
    return ("Steady",
            "No big change in tone from the company's last filing.",
            "New legal, debt or risk language in the next filing.")


# ── Combine ──────────────────────────────────────────────────────────────────

def score_convergence(narrative, options, stock=None):
    """
    Pure scoring function (no network). `narrative` needs:
      executive_risk_level, executive_risk_score, quiet_signal_level, leadership_signal_label
    """
    n_score, n_reasons = _score_narrative(
        narrative.get("executive_risk_level"),
        narrative.get("quiet_signal_level"),
        narrative.get("leadership_signal_label"),
    )
    f_score, f_reasons = _score_flow(options)

    n_dir = _direction(n_score)
    f_dir = _direction(f_score)
    strength = abs(n_score) + abs(f_score)

    if n_dir == f_dir and n_dir != "Neutral":
        status = f"{n_dir} Convergence"
        setup = "Calls" if n_dir == "Bullish" else "Puts"
        score = min(100, 50 + strength * 4)
        headline = (
            f"Filings and options flow both lean {n_dir.lower()}. "
            f"This is the cleanest kind of setup CounselIQ looks for."
        )
    elif "Neutral" not in (n_dir, f_dir):
        status = "Divergence"
        setup = "Stay out"
        score = max(0, 30 - strength * 3)
        headline = (
            f"Filings lean {n_dir.lower()} but options traders lean {f_dir.lower()}. "
            f"The two reads disagree, so there's no clean edge."
        )
    elif n_dir == "Neutral" and f_dir == "Neutral":
        status = "No Edge"
        setup = "Stay out"
        score = 25
        headline = "Neither the filings nor the options flow show a strong lean right now."
    else:
        lean = n_dir if n_dir != "Neutral" else f_dir
        source = "filings" if n_dir != "Neutral" else "options flow"
        status = f"Partial ({lean})"
        setup = "Watch"
        score = min(60, 35 + strength * 4)
        headline = (
            f"The {source} lean {lean.lower()}, but the other side hasn't confirmed yet. "
            f"Worth watching for the second signal."
        )

    # Earnings / IV-crush caution
    cautions = []
    dte = _days_to_earnings((stock or {}).get("earnings_date"))
    if dte is not None and 0 <= dte <= 14:
        cautions.append(
            f"Earnings in {dte} day(s). Options get repriced after the report (IV crush), "
            f"so a correct direction can still lose money."
        )
    if options and options.get("error"):
        cautions.append(f"Options data issue: {options['error']}")

    playbook = []
    if setup in ("Calls", "Puts"):
        playbook = [
            "Defined risk only: buy the option, never sell naked.",
            "Give it time: 60–90 days to expiration so time decay doesn't eat the trade early.",
            "Slightly out of the money keeps the premium cheap.",
            "Size small: assume the premium can go to zero.",
        ]

    lean, verdict, confirm = plain_verdict(n_dir, f_dir)

    return {
        "lean": lean,
        "verdict": verdict,
        "what_would_confirm": confirm,
        "convergence_status": status,
        "convergence_score": int(score),
        "setup": setup,
        "headline": headline,
        "narrative": {
            "direction": n_dir,
            "score": n_score,
            "reasons": n_reasons,
            "executive_risk_level": narrative.get("executive_risk_level"),
            "executive_risk_score": narrative.get("executive_risk_score"),
            "quiet_signal_level": narrative.get("quiet_signal_level"),
            "leadership_signal_label": narrative.get("leadership_signal_label"),
        },
        "flow": {
            "direction": f_dir,
            "score": f_score,
            "reasons": f_reasons,
            "options_signal_level": (options or {}).get("options_signal_level"),
            "summary": (options or {}).get("summary"),
        },
        "days_to_earnings": dte,
        "cautions": cautions,
        "playbook": playbook,
        "disclaimer": "Educational use only. CounselIQ is not financial advice.",
    }


TONE_SHIFT_WARNING = 10  # net extra risk/less confidence mentions that count as a warning sign


def tone_shift_from(sec_data):
    """Net shift toward caution between the two compared filings:
    more risk mentions and fewer confidence mentions both push it up."""
    comp = (sec_data or {}).get("filing_comparison") or {}
    if not comp.get("comparison_available", True):
        return 0
    return int(comp.get("risk_language_delta") or 0) - int(comp.get("confidence_language_delta") or 0)


def narrative_from_parts(ai_brief, quiet, risk):
    return {
        "executive_risk_level": (risk or {}).get("executive_risk_level"),
        "executive_risk_score": (risk or {}).get("executive_risk_score"),
        "quiet_signal_level": (quiet or {}).get("quiet_signal_level"),
        "leadership_signal_label": (ai_brief or {}).get("leadership_signal_label"),
    }


def build_convergence(ticker: str, narrative: dict = None, late_filing: dict = None,
                      tone_shift: int = 0) -> dict:
    """
    If `narrative` is passed (e.g. from /brief, which already ran the SEC
    pipeline), it's reused. Otherwise the SEC pipeline runs here.
    """
    ticker = ticker.upper()
    if narrative is None:
        try:
            sec_data = get_sec_filing_summary(ticker)
            ai_brief = generate_executive_brief(ticker, sec_data)
            quiet = build_quiet_signals(ticker, sec_data, ai_brief)
            risk = calculate_executive_risk_score(ticker, sec_data, ai_brief, quiet)
            narrative = narrative_from_parts(ai_brief, quiet, risk)
            tone_shift = tone_shift_from(sec_data)
            late_filing = late_filing or sec_data.get("late_filing")
        except Exception as e:
            return {"ticker": ticker, "status": "error", "error": f"Narrative analysis failed: {e}"}

    if not MARKET_DATA_ENABLED:
        result = score_convergence(narrative, None, {})
        n_dir = result["narrative"]["direction"]
        warnings = _warning_count(narrative)
        if tone_shift >= TONE_SHIFT_WARNING:
            # The filing itself turned more cautious; never call it Confident.
            warnings += 1
            if n_dir == "Bullish":
                n_dir = "Neutral"
        lean, verdict, watch = filings_verdict(n_dir, late_filing, warnings)
        result.update({
            "lean": lean,
            "verdict": verdict,
            "what_would_confirm": watch,
            "headline": verdict,
            "convergence_status": lean,
            "setup": None,
            "playbook": [],
            "flow": {"direction": "Unavailable", "score": 0, "reasons": [],
                     "options_signal_level": None, "summary": None},
            "market_data_enabled": False,
            "ticker": ticker,
            "status": "ok",
            "current_price": None,
            "earnings_date": None,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "error": None,
        })
        return result

    options = build_options_signals(ticker)

    try:
        stock = build_stock_analysis(ticker)
    except Exception:
        stock = {}

    result = score_convergence(narrative, options, stock)
    result["market_data_enabled"] = True
    result.update({
        "ticker": ticker,
        "status": "ok",
        "current_price": stock.get("current_price"),
        "earnings_date": stock.get("earnings_date"),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "error": None,
    })
    return result
