"""
Company financials from the SEC's free XBRL "company facts" API
(data.sec.gov). Public data: no license, key or fee.

Returns trailing-twelve-month revenue, growth, net income and margin,
operating cash flow, capital spending and free cash flow, plus cash and
debt from the latest balance sheet.
"""
from datetime import date

import requests

from cache import ttl_cache
from sec_engine import SEC_HEADERS, get_cik_for_ticker

REVENUE_TAGS = [
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenuesNetOfInterestExpense",  # banks: total net revenue
    "Revenues",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
]
NET_INCOME_TAGS = ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"]
OCF_TAGS = [
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
]
CAPEX_TAGS = ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"]
SHORT_TERM_INVESTMENT_TAGS = [
    "MarketableSecuritiesCurrent",
    "ShortTermInvestments",
    "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
    "DebtSecuritiesCurrent",
]
CASH_TAGS = [
    "CashAndCashEquivalentsAtCarryingValue",
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    "Cash",
]


def _d(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def _usd_facts(facts, tag):
    return (((facts.get("us-gaap") or {}).get(tag) or {}).get("units") or {}).get("USD") or []


STALE_DAYS = 200  # older than about two quarters behind the latest period → ignored


# ── Duration facts → discrete quarters ───────────────────────────────────────

def _quarters(entries):
    """Discrete quarterly values keyed by quarter end date.

    Companies report quarters directly, but also year-to-date (6 and 9 months)
    and full-year totals; cash-flow items are often only year-to-date. Grouping
    by start date turns each cumulative series into quarters
    (Q2 = 6-month YTD - Q1, Q4 = full year - 9-month YTD).
    """
    latest = {}
    for e in entries:
        s, en = _d(e.get("start")), _d(e.get("end"))
        if not s or not en or e.get("val") is None:
            continue
        key = (s, en)
        filed = str(e.get("filed") or "")
        if key not in latest or filed > latest[key][0]:
            latest[key] = (filed, float(e["val"]))

    by_start = {}
    for (s, en), (_, val) in latest.items():
        by_start.setdefault(s, []).append((en, val))

    quarters = {}
    for s, series in by_start.items():
        series.sort()
        prev_end, prev_val = s, 0.0
        for en, val in series:
            months = (en - s).days / 30.4
            if months > 12.6:
                break
            span = (en - prev_end).days
            if 80 <= span <= 100:
                q = val - prev_val
                # a directly reported quarter wins over a derived one
                direct = (en - s).days <= 100
                if en not in quarters or direct:
                    quarters[en] = q
            prev_end, prev_val = en, val
    return quarters


def _ttm(quarters, offset=0):
    """Sum of 4 consecutive quarters (offset 4 = the year before). None if gaps."""
    ends = sorted(quarters, reverse=True)
    window = ends[offset:offset + 4]
    if len(window) < 4:
        return None, None
    for a, b in zip(window, window[1:]):
        if not 80 <= (a - b).days <= 100:
            return None, None
    return sum(quarters[e] for e in window), window[0]


def _best_flow(facts, tags):
    """(ttm, prior_ttm, period_end). Tags are merged, earlier tags win, so a
    company that switched revenue tags still gets a year-over-year comparison."""
    merged = {}
    for tag in reversed(tags):
        merged.update(_quarters(_usd_facts(facts, tag)))
    ttm, end = _ttm(merged)
    if ttm is None:
        return None, None, None
    prior, _ = _ttm(merged, offset=4)
    return ttm, prior, end


def _latest_instant(facts, tags):
    best = None
    for tag in tags:
        for e in _usd_facts(facts, tag):
            if e.get("start") or e.get("val") is None:
                continue
            en = _d(e.get("end"))
            if en and (best is None or en > best[1]):
                best = (float(e["val"]), en)
    return best or (None, None)


def _instant_on(facts, tags, when):
    """First tag's balance-sheet value dated exactly `when` (same report as cash)."""
    if when is None:
        return None
    for tag in tags:
        for e in _usd_facts(facts, tag):
            if not e.get("start") and _d(e.get("end")) == when and e.get("val") is not None:
                return float(e["val"])
    return None


def _debt(facts):
    """Total debt from the most recent balance sheet, across the tags companies use."""
    candidates = []
    total, end = _latest_instant(facts, [
        "LongTermDebt",
        "DebtLongtermAndShorttermCombinedAmount",
        "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
    ])
    if total is not None:
        candidates.append((end, 1, total))
    noncurrent, nend = _latest_instant(facts, ["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations"])
    if noncurrent is not None:
        current, cend = _latest_instant(facts, ["LongTermDebtCurrent", "DebtCurrent"])
        if current is not None and cend == nend:
            noncurrent += current
        candidates.append((nend, 0, noncurrent))
    if not candidates:
        return None, None
    end, _, val = max(candidates)  # newest date; a reported total wins a tie
    return val, end


# ── Formatting ───────────────────────────────────────────────────────────────

def fmt_usd(v):
    if v is None:
        return "N/A"
    sign = "-" if v < 0 else ""
    a = abs(v)
    for size, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= size:
            return f"{sign}${a / size:.2f}{suffix}"
    return f"{sign}${a:,.0f}"


def fmt_pct(v):
    return "N/A" if v is None else f"{v * 100:.1f}%"


# ── Public API ───────────────────────────────────────────────────────────────

def _fetch_json(url):
    r = requests.get(url, headers=SEC_HEADERS, timeout=20)
    r.raise_for_status()
    return r.json()


def summarize_company_facts(facts: dict) -> dict:
    """Pure function (no network): company facts JSON → summary metrics.
    Accepts the full API response ({"facts": {"us-gaap": ...}}) or the inner facts dict."""
    if "facts" in facts and isinstance(facts["facts"], dict):
        facts = facts["facts"]
    rev, rev_prior, rev_end = _best_flow(facts, REVENUE_TAGS)
    ni, _, ni_end = _best_flow(facts, NET_INCOME_TAGS)
    ocf, _, ocf_end = _best_flow(facts, OCF_TAGS)
    capex, _, capex_end = _best_flow(facts, CAPEX_TAGS)
    cash, cash_end = _latest_instant(facts, CASH_TAGS)
    cash_only = cash
    investments = _instant_on(facts, SHORT_TERM_INVESTMENT_TAGS, cash_end)
    if investments:
        cash = cash + investments
    debt, debt_end = _debt(facts)

    # Drop anything far older than the company's latest reported period: a tag
    # the company stopped using years ago must never pass for current data.
    ref = max([d for d in (rev_end, ni_end, ocf_end, cash_end, debt_end) if d], default=None)

    def fresh(end):
        return end is not None and ref is not None and (ref - end).days <= STALE_DAYS

    if not fresh(rev_end):
        rev = rev_prior = rev_end = None
    if not fresh(ni_end):
        ni = ni_end = None
    if not fresh(ocf_end):
        ocf = ocf_end = None
    if not fresh(capex_end):
        capex = capex_end = None
    if not fresh(cash_end):
        cash = cash_end = None
    if not fresh(debt_end):
        debt = debt_end = None

    growth = (rev - rev_prior) / abs(rev_prior) if rev is not None and rev_prior else None
    margin = ni / rev if ni is not None and rev and ni_end == rev_end else None
    fcf = ocf - capex if ocf is not None and capex is not None and ocf_end == capex_end else None

    as_of = max([d for d in (rev_end, cash_end) if d], default=None)
    return {
        "revenue_ttm": rev, "revenue_ttm_fmt": fmt_usd(rev),
        "revenue_growth": growth, "revenue_growth_fmt": fmt_pct(growth),
        "net_income_ttm": ni, "net_income_ttm_fmt": fmt_usd(ni),
        "profit_margin": margin, "profit_margin_fmt": fmt_pct(margin),
        "operating_cash_flow_ttm": ocf, "operating_cash_flow_ttm_fmt": fmt_usd(ocf),
        "capex_ttm": capex, "capex_ttm_fmt": fmt_usd(capex),
        "free_cash_flow_ttm": fcf, "free_cash_flow_ttm_fmt": fmt_usd(fcf),
        "cash": cash, "cash_fmt": fmt_usd(cash),
        "cash_only": cash_only if cash is not None else None,
        "cash_includes_investments": bool(investments) and cash is not None,
        "debt": debt, "debt_fmt": fmt_usd(debt),
        "as_of": as_of.isoformat() if as_of else None,
    }


def is_financial_sic(sic) -> bool:
    """SEC SIC 6000-6299: banks, credit institutions, brokers and dealers."""
    try:
        return 6000 <= int(sic) <= 6299
    except (TypeError, ValueError):
        return False


def build_company_snapshot(ticker: str) -> dict:
    ticker = ticker.upper().strip()
    company = get_cik_for_ticker(ticker)
    if not company:
        return {"ticker": ticker, "status": "error", "error": f"No SEC company found for {ticker}."}
    cik = company["cik"]
    try:
        facts = _fetch_json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json")
    except Exception as e:
        return {"ticker": ticker, "status": "error", "error": f"Could not load SEC financial data: {e}"}
    try:
        sub = _fetch_json(f"https://data.sec.gov/submissions/CIK{cik}.json")
    except Exception:
        sub = {}

    result = {
        "ticker": ticker,
        "status": "ok",
        "company_name": facts.get("entityName") or company.get("company_name"),
        "industry": (sub.get("sicDescription") or "").title() or None,
        "exchange": ", ".join(dict.fromkeys(x for x in (sub.get("exchanges") or []) if x)) or None,
        "fiscal_year_end": sub.get("fiscalYearEnd"),
        "source": "SEC EDGAR (XBRL company facts)",
        "error": None,
    }
    result.update(summarize_company_facts(facts))
    result["is_financial"] = is_financial_sic(sub.get("sic"))
    if result["is_financial"]:
        # Bank cash flow swings with trading and lending balances; capex and
        # free cash flow don't describe a bank. Leave them out rather than mislead.
        for k in ("operating_cash_flow_ttm", "capex_ttm", "free_cash_flow_ttm"):
            result[k] = None
            result[k + "_fmt"] = "N/A"
        # A bank's securities are its business, not spare cash: show cash alone.
        if result.get("cash_includes_investments"):
            result["cash"] = result.get("cash_only")
            result["cash_fmt"] = fmt_usd(result["cash"])
            result["cash_includes_investments"] = False
    return result


build_company_snapshot = ttl_cache("company_snapshot", 12 * 3600, maxsize=200)(build_company_snapshot)
