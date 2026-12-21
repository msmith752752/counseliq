import re
import requests

from filing_parser import (
    clean_filing_text,
    extract_text_preview,
    extract_key_sections,
    extract_narrative_chunks,
)


SEC_HEADERS = {
    "User-Agent": "CounselIQ support@the201group.com"
}


RISK_KEYWORDS = [
    "risk",
    "uncertainty",
    "decline",
    "decrease",
    "adverse",
    "material adverse",
    "weakness",
    "litigation",
    "regulatory",
    "investigation",
    "impairment",
    "disruption",
    "supply chain",
    "competition",
    "macroeconomic",
]


CONFIDENCE_KEYWORDS = [
    "strong demand",
    "continued growth",
    "expects",
    "believes",
    "confident",
    "favorable",
    "opportunity",
    "momentum",
    "growth",
    "innovation",
    "expanded",
    "improved",
]


LIQUIDITY_DEBT_KEYWORDS = [
    "liquidity",
    "debt",
    "borrowings",
    "credit facility",
    "refinancing",
    "cash flow",
    "capital resources",
    "convertible",
    "notes payable",
    "going concern",
]


CAPITAL_ALLOCATION_KEYWORDS = [
    "repurchase",
    "share repurchase",
    "dividend",
    "capital return",
    "shareholder return",
    "marketable securities",
    "cash equivalents",
    "debt securities",
]


COMPARABLE_FORMS = ["10-Q", "10-K"]


def _load_ticker_map():
    """SEC's full ticker list (about 10,000 companies), keyed by ticker."""
    url = "https://www.sec.gov/files/company_tickers.json"
    response = requests.get(url, headers=SEC_HEADERS, timeout=10)
    response.raise_for_status()
    return {
        str(company["ticker"]).upper(): company
        for company in response.json().values()
    }


def get_cik_for_ticker(ticker: str):
    # SEC writes share classes with a dash: BRK.B -> BRK-B
    ticker = ticker.upper().strip().replace(".", "-")

    company = _load_ticker_map().get(ticker)
    if company is None:
        return None

    cik = str(company["cik_str"]).zfill(10)
    return {
        "ticker": company["ticker"],
        "company_name": company["title"],
        "cik": cik,
        "cik_no_leading_zeroes": str(company["cik_str"]),
    }


LATE_FILING_FORMS = {"NT 10-Q", "NT 10-K", "NT 10-Q/A", "NT 10-K/A"}
LATE_FILING_WINDOW_DAYS = 120


def detect_late_filing(filings: list, today=None):
    """Finds a recent notice that a 10-Q or 10-K will be late (SEC Form 12b-25).

    Companies file "NT 10-Q" / "NT 10-K" when they can't file a quarterly or
    annual report on time. It is rare for large companies and often comes
    before an accounting review, a restatement or an auditor problem.
    Returns the newest notice from the last 120 days, or None.
    """
    from datetime import date, datetime

    today = today or date.today()
    for filing in filings:
        form = (filing.get("form") or "").upper()
        if form not in LATE_FILING_FORMS:
            continue
        try:
            filed = datetime.strptime(filing.get("filing_date") or "", "%Y-%m-%d").date()
        except ValueError:
            continue
        days_ago = (today - filed).days
        if days_ago < 0 or days_ago > LATE_FILING_WINDOW_DAYS:
            continue
        report = "annual report (10-K)" if "10-K" in form else "quarterly report (10-Q)"
        # A late report that has since been filed is less urgent.
        target = "10-K" if "10-K" in form else "10-Q"
        filed_since = any(
            f.get("form") == target and (f.get("filing_date") or "") >= filing.get("filing_date")
            for f in filings
        )
        return {
            "form": filing.get("form"),
            "filing_date": filing.get("filing_date"),
            "days_ago": days_ago,
            "report_filed_since": filed_since,
            "message": (
                f"Told the SEC on {filing.get('filing_date')} that its {report} would be late."
                + (" The report has since been filed." if filed_since else " The report has not been filed yet.")
            ),
        }
    return None


FORM_LABELS = {
    "10-K": "Annual report",
    "10-K/A": "Annual report (amended)",
    "10-Q": "Quarterly report",
    "10-Q/A": "Quarterly report (amended)",
    "8-K": "Major event",
    "8-K/A": "Major event (amended)",
    "20-F": "Annual report",
    "40-F": "Annual report",
    "6-K": "Company update",
    "DEF 14A": "Shareholder meeting",
    "NT 10-K": "Late annual report notice",
    "NT 10-Q": "Late quarterly report notice",
    "S-1": "Share offering",
    "S-3": "Share offering",
    "SC 13D": "Big stake disclosed",
    "SC 13G": "Big stake disclosed",
    "SC 13D/A": "Big stake update",
    "SC 13G/A": "Big stake update",
}
INSIDER_FORMS = {"3", "4", "5", "144", "4/A", "3/A", "5/A"}


def summarize_recent_filings(filings: list, limit: int = 6) -> dict:
    """Key filings in plain English, with insider paperwork folded into one count."""
    key = []
    insider = [f for f in filings[:50] if f.get("form") in INSIDER_FORMS]
    for f in filings:  # newest 50, then older 10-Ks/10-Qs (banks bury them under bond filings)
        form = f.get("form")
        if form in FORM_LABELS:
            key.append({**f, "label": FORM_LABELS[form]})
        if len(key) >= limit:
            break
    latest_insider = max((f.get("filing_date") or "" for f in insider), default=None) or None
    return {
        "key_filings": key,
        "insider_filings": {"count": len(insider), "latest_date": latest_insider},
    }


def get_recent_sec_filings(cik: str, limit: int = 80):
    url = f"https://data.sec.gov/submissions/CIK{cik}.json"
    response = requests.get(url, headers=SEC_HEADERS, timeout=10)
    response.raise_for_status()

    data = response.json()
    recent = data.get("filings", {}).get("recent", {})

    filings = []

    total_available = len(recent.get("form", []))

    for i in range(min(limit, total_available)):
        filings.append({
            "form": recent["form"][i],
            "filing_date": recent["filingDate"][i],
            "report_date": recent["reportDate"][i],
            "accession_number": recent["accessionNumber"][i],
            "primary_document": recent["primaryDocument"][i],
        })

    return filings


def _rows_from_columns(block: dict, limit: int = 100000):
    rows = []
    for i in range(min(limit, len(block.get("form", [])))):
        rows.append({
            "form": block["form"][i],
            "filing_date": block["filingDate"][i],
            "report_date": block["reportDate"][i],
            "accession_number": block["accessionNumber"][i],
            "primary_document": block["primaryDocument"][i],
        })
    return rows


def get_older_periodic_filings(cik: str, needed: int = 2, max_pages: int = 8):
    """
    Very active filers (big banks) can push their last 10-Q out of the SEC's
    'recent' list with thousands of bond documents. The SEC keeps older
    filings on extra pages; read up to `max_pages` of them for 10-Q / 10-K.
    """
    url = f"https://data.sec.gov/submissions/CIK{cik}.json"
    response = requests.get(url, headers=SEC_HEADERS, timeout=10)
    response.raise_for_status()
    pages = response.json().get("filings", {}).get("files", [])
    # The SEC doesn't list these pages newest-first: sort by their end date.
    pages = sorted(pages, key=lambda p: p.get("filingTo", ""), reverse=True)

    found = []
    for page in pages[:max_pages]:
        name = page.get("name")
        if not name:
            continue
        page_response = requests.get(
            f"https://data.sec.gov/submissions/{name}", headers=SEC_HEADERS, timeout=15
        )
        page_response.raise_for_status()
        for row in _rows_from_columns(page_response.json()):
            if row["form"] in COMPARABLE_FORMS:
                found.append(row)
        if len(found) >= needed:
            break
    found.sort(key=lambda f: f.get("filing_date", ""), reverse=True)
    return found


def get_comparable_periodic_filings(filings: list):
    comparable = []

    for filing in filings:
        if filing.get("form") in COMPARABLE_FORMS:
            comparable.append(filing)

    return comparable


def choose_best_filing_for_analysis(filings: list):
    comparable_filings = get_comparable_periodic_filings(filings)

    if comparable_filings:
        return comparable_filings[0]

    preferred_forms = ["8-K", "S-3", "S-1", "424B", "4", "144"]

    for preferred_form in preferred_forms:
        for filing in filings:
            if filing.get("form") == preferred_form:
                return filing

    return filings[0] if filings else None


def choose_previous_comparable_filing(filings: list, selected_filing: dict):
    if not selected_filing:
        return None

    selected_form = selected_filing.get("form")
    selected_accession = selected_filing.get("accession_number")

    comparable_filings = [
        filing for filing in filings
        if filing.get("form") == selected_form
    ]

    for filing in comparable_filings:
        if filing.get("accession_number") != selected_accession:
            return filing

    return None


def build_filing_document_url(cik_no_leading_zeroes: str, filing: dict):
    accession_clean = filing["accession_number"].replace("-", "")
    primary_document = filing["primary_document"]

    return (
        f"https://www.sec.gov/Archives/edgar/data/"
        f"{cik_no_leading_zeroes}/{accession_clean}/{primary_document}"
    )


def get_filing_document_text(cik_no_leading_zeroes: str, filing: dict):
    document_url = build_filing_document_url(cik_no_leading_zeroes, filing)

    response = requests.get(document_url, headers=SEC_HEADERS, timeout=20)
    response.raise_for_status()

    raw_text = response.text
    cleaned_text = clean_filing_text(raw_text)
    cleaned_preview = extract_text_preview(cleaned_text, max_length=3000)
    key_sections = extract_key_sections(cleaned_text)
    narrative_chunks = extract_narrative_chunks(cleaned_text, max_chunks=15)

    return {
        "document_url": document_url,
        "raw_text": raw_text,
        "cleaned_text": cleaned_text,
        "raw_text_length": len(raw_text),
        "cleaned_text_length": len(cleaned_text),
        "cleaned_text_preview": cleaned_preview,
        "key_sections": key_sections,
        "narrative_chunks": narrative_chunks,
    }


def count_keyword_hits(text: str, keywords: list):
    lower_text = text.lower()
    total = 0

    for keyword in keywords:
        total += lower_text.count(keyword.lower())

    return total


def detect_new_keywords(current_text: str, previous_text: str, keywords: list):
    current_lower = current_text.lower()
    previous_lower = previous_text.lower()

    new_terms = []

    for keyword in keywords:
        if keyword.lower() in current_lower and keyword.lower() not in previous_lower:
            new_terms.append(keyword)

    return new_terms


LEGAL_KEYWORDS = [
    "subpoena",
    "plaintiffs",
    "lawsuit",
    "class action",
    "court",
    "settlement",
    "penalty",
    "penalties",
    "fine",
    "sanction",
    "enforcement",
    "consent order",
    "investigation",
    "litigation",
]

EVIDENCE_PENALTIES = {
    "immaterial": 6,
    "not material": 6,
    "not expected to have a material": 8,
    "not have a material adverse effect": 12,
}

EVIDENCE_WEIGHTS = {
    "going concern": 10,
    "subpoena": 8,
    "consent order": 8,
    "class action": 6,
    "plaintiffs": 5,
    "lawsuit": 5,
    "court": 4,
    "settlement": 4,
    "penalty": 4,
    "penalties": 4,
    "sanction": 4,
    "enforcement": 4,
    "investigation": 8,
    "material adverse": 6,
    "litigation": 6,
    "regulatory": 6,
    "impairment": 5,
    "refinancing": 4,
    "credit facility": 3,
    "borrowings": 3,
    "convertible": 3,
    "share repurchase": 3,
    "dividend": 2,
}

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z\u201c\"])")


_MONTHS = re.compile(
    r"\b(january|february|march|april|may|june|july|august|september|october|november|december)\b"
)


def _normalize_sentence(sentence: str):
    s = sentence.lower()
    s = re.sub(r"\d", "#", s)          # numbers change every quarter
    s = _MONTHS.sub("month", s)        # so do the months in "As of June 30"
    s = re.sub(r"[^a-z#]+", " ", s)
    return s.strip()


def _shingles(normalized: str, size: int = 5):
    words = normalized.split()
    return {" ".join(words[i:i + size]) for i in range(max(1, len(words) - size + 1))}


def _sentences(text: str):
    for line in text.split("\n"):
        line = " ".join(line.split())
        if len(line) < 60:
            continue
        for sentence in _SENTENCE_SPLIT.split(line):
            sentence = sentence.strip()
            complete = re.search(r"[.!?][\"\u201d\u2019)]?$", sentence)
            starts_well = re.match(r"[A-Z\"\u201c]", sentence)
            if complete and starts_well and 80 <= len(sentence) <= 450 and len(sentence.split()) >= 12:
                if sum(c.isdigit() for c in sentence) <= len(sentence) * 0.08:
                    yield sentence


def extract_new_sentences(current_text: str, previous_text: str, max_items: int = 3, min_score: int = 5):
    """
    Sentences in the latest filing that were not in the prior comparable one,
    limited to risk, debt/liquidity and capital-allocation language. These are
    the evidence shown to users: what the company actually added.
    """
    # A sentence counts as new only if most of its wording is new: reworded
    # boilerplate ("As of June 30..." becoming "As of September 30...") is not.
    previous_shingles = set()
    for prev_sentence in _sentences(previous_text):
        previous_shingles |= _shingles(_normalize_sentence(prev_sentence))
    categories = [
        ("Legal", LEGAL_KEYWORDS),
        ("Risk", RISK_KEYWORDS),
        ("Debt & liquidity", LIQUIDITY_DEBT_KEYWORDS),
        ("Capital allocation", CAPITAL_ALLOCATION_KEYWORDS),
    ]
    found = []
    seen = set()
    for sentence in _sentences(current_text):
        norm = _normalize_sentence(sentence)
        if norm[:80] in seen:
            continue
        grams = _shingles(norm)
        unseen = sum(1 for g in grams if g not in previous_shingles)
        if unseen / len(grams) < 0.6:
            continue
        lower = sentence.lower()
        category = None
        matched = set()
        for name, keywords in categories:
            # Word-start match, so "fine" doesn't hit "defined".
            hits = [k for k in keywords if re.search(r"\b" + re.escape(k), lower)]
            if hits and category is None:
                category = name
            matched.update(hits)
        score = sum(EVIDENCE_WEIGHTS.get(k, 1) for k in matched)
        score -= sum(v for k, v in EVIDENCE_PENALTIES.items() if k in lower)
        if category is None or score < min_score:
            continue
        seen.add(norm[:80])
        found.append({"text": sentence, "category": category, "score": score})

    found.sort(key=lambda item: item["score"], reverse=True)
    return [{"text": f["text"], "category": f["category"]} for f in found[:max_items]]


def build_filing_comparison(current_filing_data: dict, previous_filing_data: dict):
    if not current_filing_data or not previous_filing_data:
        return {
            "comparison_available": False,
            "summary": "Prior comparable filing was not available for comparison.",
            "tone_shift": "Unavailable",
            "new_risk_terms": [],
            "new_liquidity_debt_terms": [],
            "new_capital_allocation_terms": [],
            "confidence_language_change": "Unavailable",
            "risk_language_change": "Unavailable",
            "liquidity_debt_language_change": "Unavailable",
            "capital_allocation_language_change": "Unavailable",
        }

    current_text = current_filing_data["cleaned_text"]
    previous_text = previous_filing_data["cleaned_text"]

    current_risk_count = count_keyword_hits(current_text, RISK_KEYWORDS)
    previous_risk_count = count_keyword_hits(previous_text, RISK_KEYWORDS)

    current_confidence_count = count_keyword_hits(current_text, CONFIDENCE_KEYWORDS)
    previous_confidence_count = count_keyword_hits(previous_text, CONFIDENCE_KEYWORDS)

    current_liquidity_debt_count = count_keyword_hits(current_text, LIQUIDITY_DEBT_KEYWORDS)
    previous_liquidity_debt_count = count_keyword_hits(previous_text, LIQUIDITY_DEBT_KEYWORDS)

    current_capital_allocation_count = count_keyword_hits(current_text, CAPITAL_ALLOCATION_KEYWORDS)
    previous_capital_allocation_count = count_keyword_hits(previous_text, CAPITAL_ALLOCATION_KEYWORDS)

    new_risk_terms = detect_new_keywords(current_text, previous_text, RISK_KEYWORDS)
    new_liquidity_debt_terms = detect_new_keywords(current_text, previous_text, LIQUIDITY_DEBT_KEYWORDS)
    new_capital_allocation_terms = detect_new_keywords(current_text, previous_text, CAPITAL_ALLOCATION_KEYWORDS)

    risk_delta = current_risk_count - previous_risk_count
    confidence_delta = current_confidence_count - previous_confidence_count
    liquidity_debt_delta = current_liquidity_debt_count - previous_liquidity_debt_count
    capital_allocation_delta = current_capital_allocation_count - previous_capital_allocation_count

    if risk_delta > 20 or liquidity_debt_delta > 10:
        tone_shift = "More defensive"
    elif confidence_delta > 10 and risk_delta <= 0:
        tone_shift = "More confident"
    elif abs(risk_delta) <= 10 and abs(confidence_delta) <= 10:
        tone_shift = "Stable"
    else:
        tone_shift = "Mixed"

    summary = (
        f"Compared latest {current_filing_data.get('form', 'filing')} against the prior comparable filing. "
        f"Mentions of risk changed by {risk_delta:+d}, confidence by {confidence_delta:+d}, "
        f"cash and debt by {liquidity_debt_delta:+d}, and capital allocation by {capital_allocation_delta:+d}."
    )

    return {
        "comparison_available": True,
        "summary": summary,
        "tone_shift": tone_shift,
        "new_sentences": extract_new_sentences(current_text, previous_text),
        "new_risk_terms": new_risk_terms,
        "new_liquidity_debt_terms": new_liquidity_debt_terms,
        "new_capital_allocation_terms": new_capital_allocation_terms,
        "current_risk_count": current_risk_count,
        "previous_risk_count": previous_risk_count,
        "risk_language_delta": risk_delta,
        "current_confidence_count": current_confidence_count,
        "previous_confidence_count": previous_confidence_count,
        "confidence_language_delta": confidence_delta,
        "current_liquidity_debt_count": current_liquidity_debt_count,
        "previous_liquidity_debt_count": previous_liquidity_debt_count,
        "liquidity_debt_language_delta": liquidity_debt_delta,
        "current_capital_allocation_count": current_capital_allocation_count,
        "previous_capital_allocation_count": previous_capital_allocation_count,
        "capital_allocation_language_delta": capital_allocation_delta,
        "confidence_language_change": (
            "Increased" if confidence_delta > 0 else "Decreased" if confidence_delta < 0 else "Stable"
        ),
        "risk_language_change": (
            "Increased" if risk_delta > 0 else "Decreased" if risk_delta < 0 else "Stable"
        ),
        "liquidity_debt_language_change": (
            "Increased" if liquidity_debt_delta > 0 else "Decreased" if liquidity_debt_delta < 0 else "Stable"
        ),
        "capital_allocation_language_change": (
            "Increased" if capital_allocation_delta > 0 else "Decreased" if capital_allocation_delta < 0 else "Stable"
        ),
    }


def build_notable_changes(filing_comparison: dict):
    if not filing_comparison or not filing_comparison.get("comparison_available"):
        return []

    changes = []

    def word(n):
        return "mention" if abs(n) == 1 else "mentions"

    phrasing = [
        ("risk_language_delta", "risk"),
        ("confidence_language_delta", "confidence and growth"),
        ("liquidity_debt_language_delta", "cash and debt"),
    ]
    for key, topic in phrasing:
        delta = filing_comparison.get(key) or 0
        if delta > 0:
            changes.append(f"{delta} more {word(delta)} of {topic} than the prior comparable report.")
        elif delta < 0:
            changes.append(f"{abs(delta)} fewer {word(delta)} of {topic} than the prior comparable report.")

    if filing_comparison["new_risk_terms"]:
        changes.append(
            "New risk-related terms detected: "
            + ", ".join(filing_comparison["new_risk_terms"])
        )

    if filing_comparison["new_liquidity_debt_terms"]:
        changes.append(
            "New liquidity/debt terms detected: "
            + ", ".join(filing_comparison["new_liquidity_debt_terms"])
        )

    if not changes:
        changes.append("No major filing-language changes detected versus the prior comparable filing.")

    return [re.sub(r"\bby 1 references\b", "by 1 reference", c) for c in changes]


def get_sec_filing_summary(ticker: str):
    company = get_cik_for_ticker(ticker)

    if company is None:
        return {
            "ticker": ticker.upper(),
            "company_name": None,
            "cik": None,
            "latest_filings_reviewed": [],
            "selected_filing": None,
            "previous_comparable_filing": None,
            "selected_filing_text_preview": None,
            "selected_filing_url": None,
            "previous_filing_url": None,
            "selected_filing_text_length": 0,
            "selected_filing_cleaned_text_length": 0,
            "key_sections": {},
            "narrative_chunks": [],
            "filing_summary": "Ticker not found in SEC company ticker mapping.",
            "notable_changes": [],
            "risk_flags": ["Ticker lookup failed"],
            "filing_comparison": {
                "comparison_available": False,
                "summary": "Ticker lookup failed.",
            },
        }

    # Big issuers (banks especially) file tens of thousands of 424B2 bond
    # documents a year, so read the SEC's whole recent list, then keep only the
    # newest 50 filings plus every 10-Q / 10-K to keep memory small.
    filings = get_recent_sec_filings(company["cik"], limit=100000)
    # Check the whole list: a heavy filer's late notice can sit past the first 50.
    late_filing = detect_late_filing(filings)
    filings = filings[:50] + [
        f for f in filings[50:] if f.get("form") in COMPARABLE_FORMS
    ]
    if len(get_comparable_periodic_filings(filings)) < 2:
        try:
            filings = filings + get_older_periodic_filings(company["cik"])
        except Exception:
            pass
    selected_filing = choose_best_filing_for_analysis(filings)
    previous_comparable_filing = choose_previous_comparable_filing(
        filings,
        selected_filing,
    )

    filing_text_data = None
    previous_filing_text_data = None

    if selected_filing:
        filing_text_data = get_filing_document_text(
            company["cik_no_leading_zeroes"],
            selected_filing,
        )

        filing_text_data["form"] = selected_filing.get("form")
        filing_text_data["filing_date"] = selected_filing.get("filing_date")

    if previous_comparable_filing:
        previous_filing_text_data = get_filing_document_text(
            company["cik_no_leading_zeroes"],
            previous_comparable_filing,
        )

        previous_filing_text_data["form"] = previous_comparable_filing.get("form")
        previous_filing_text_data["filing_date"] = previous_comparable_filing.get("filing_date")

    filing_comparison = build_filing_comparison(
        filing_text_data,
        previous_filing_text_data,
    )

    # Evidence quotes only make sense for quarterly/annual reports; a bond
    # prospectus's "new sentences" are boilerplate, not company news.
    if not selected_filing or selected_filing.get("form") not in COMPARABLE_FORMS:
        filing_comparison["new_sentences"] = []

    notable_changes = build_notable_changes(filing_comparison)

    return {
        "ticker": company["ticker"],
        "company_name": company["company_name"],
        "cik": company["cik"],
        "latest_filings_reviewed": summarize_recent_filings(filings)["key_filings"],
        "insider_filings": summarize_recent_filings(filings)["insider_filings"],
        "selected_filing": selected_filing,
        "previous_comparable_filing": previous_comparable_filing,
        "selected_filing_url": filing_text_data["document_url"] if filing_text_data else None,
        "previous_filing_url": previous_filing_text_data["document_url"] if previous_filing_text_data else None,
        "selected_filing_text_preview": filing_text_data["cleaned_text_preview"] if filing_text_data else None,
        "selected_filing_text_length": filing_text_data["raw_text_length"] if filing_text_data else 0,
        "selected_filing_cleaned_text_length": filing_text_data["cleaned_text_length"] if filing_text_data else 0,
        "key_sections": filing_text_data["key_sections"] if filing_text_data else {},
        "narrative_chunks": filing_text_data["narrative_chunks"] if filing_text_data else [],
        "filing_summary": f"Retrieved {len(filings[:10])} recent SEC filings for {company['company_name']}.",
        "notable_changes": notable_changes,
        "risk_flags": ["Late filing notice"] if late_filing else [],
        "late_filing": late_filing,
        "filing_comparison": filing_comparison,
    }


# ── Caching ──────────────────────────────────────────────────────────────────
# The SEC ticker map rarely changes; filings change a few times a year.
from cache import ttl_cache

_load_ticker_map = ttl_cache("sec_ticker_map", 24 * 3600, maxsize=1)(_load_ticker_map)
get_cik_for_ticker = ttl_cache("sec_ticker_lookup", 24 * 3600, maxsize=500)(get_cik_for_ticker)
get_sec_filing_summary = ttl_cache("sec_filings", 6 * 3600, maxsize=60)(get_sec_filing_summary)
