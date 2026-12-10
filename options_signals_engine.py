"""
options_signals_engine.py
CounselIQ — Options Intelligence Module

Pulls options chain data from yfinance and surfaces unusual activity signals:
- Volume vs. open interest ratio (fresh positioning)
- Call/put skew
- Relative volume vs. average (approximated)
- IV rank context
- Top unusual contracts
- Signal level: Elevated / Watch / Neutral
"""

import yfinance as yf


def _safe(val, default=None):
    try:
        if val is None:
            return default
        v = float(val)
        import math
        if math.isnan(v) or math.isinf(v):
            return default
        return v
    except Exception:
        return default


def _fmt(val, decimals=2, default="N/A"):
    v = _safe(val)
    if v is None:
        return default
    return f"{v:,.{decimals}f}"


def _pct(val, default="N/A"):
    v = _safe(val)
    if v is None:
        return default
    return f"{v:.1f}%"


# Calibration. On a normal day calls are ~55-65% of volume for most large
# stocks, so those levels are "Neutral", not bullish.
BULLISH_CALL_PCT = 72
BEARISH_PUT_PCT = 50
MIN_UNUSUAL_VOLUME = 500
MIN_UNUSUAL_DTE = 7


def score_flow(summary: dict):
    """Returns (score, reasons). Positive = bullish, negative = bearish.

    Shared by the options screen and the convergence engine so both always
    agree on direction.
    """
    summary = summary or {}

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    call_pct = num(summary.get("call_pct")) or 0
    put_pct = num(summary.get("put_pct")) or 0
    skew = (summary.get("iv_skew") or "").lower()
    calls = int(num(summary.get("unusual_contracts_found")) or 0)
    puts = int(num(summary.get("unusual_puts_found")) or 0)
    total = (num(summary.get("total_call_volume")) or 0) + (num(summary.get("total_put_volume")) or 0)
    if total == 0:
        return 0, ["No options volume to read"]

    score, reasons = 0, []
    if call_pct >= 80:
        score += 2
        reasons.append(f"{call_pct:.0f}% of options volume is calls")
    elif call_pct >= BULLISH_CALL_PCT:
        score += 1
        reasons.append(f"{call_pct:.0f}% of options volume is calls")
    if put_pct >= 60:
        score -= 2
        reasons.append(f"{put_pct:.0f}% of options volume is puts")
    elif put_pct >= BEARISH_PUT_PCT:
        score -= 1
        reasons.append(f"{put_pct:.0f}% of options volume is puts")
    if calls >= 3:
        score += 2
        reasons.append(f"{calls} new call bets at or above today's price")
    elif calls >= 1:
        score += 1
        reasons.append(f"{calls} new call bet{'s' if calls != 1 else ''} at or above today's price")
    if puts >= 3:
        score -= 2
        reasons.append(f"{puts} new put bets at or below today's price")
    elif puts >= 1:
        score -= 1
        reasons.append(f"{puts} new put bet{'s' if puts != 1 else ''} at or below today's price")
    if "bullish" in skew:
        score += 1
        reasons.append("Calls priced richer than puts")
    elif "bearish" in skew:
        score -= 1
        reasons.append("Puts priced richer than calls")
    if not reasons:
        reasons.append(f"Normal mix of calls and puts ({call_pct:.0f}% calls)")
    return score, reasons


def flow_direction(score, threshold=2):
    if score >= threshold:
        return "Bullish"
    if score <= -threshold:
        return "Bearish"
    return "Neutral"


def build_options_signals(ticker: str) -> dict:
    try:
        tk = yf.Ticker(ticker.upper())

        # Get current price for context
        info = tk.fast_info
        current_price = _safe(getattr(info, "last_price", None))

        # Get all available expiration dates
        expirations = tk.options
        if not expirations:
            return _empty(ticker, "No options data available for this ticker.")

        # Pull chains for expirations within ~45 days (max 6). The nearest
        # weeklies are mostly day-trading noise; later ones show real bets.
        from datetime import date as _date
        today = _date.today()
        selected = []
        for exp in expirations:
            try:
                dte = (_date.fromisoformat(str(exp)[:10]) - today).days
            except Exception:
                continue
            if dte <= 45:
                selected.append(exp)
            if len(selected) >= 6:
                break
        if not selected:
            selected = list(expirations[:3])

        all_calls = []
        all_puts = []

        for exp in selected:
            try:
                chain = tk.option_chain(exp)
                calls = chain.calls.copy()
                puts = chain.puts.copy()
                calls["expiration"] = exp
                puts["expiration"] = exp
                all_calls.append(calls)
                all_puts.append(puts)
            except Exception:
                continue

        if not all_calls:
            return _empty(ticker, "Could not load options chain.")

        import pandas as pd
        calls_df = pd.concat(all_calls, ignore_index=True)
        puts_df = pd.concat(all_puts, ignore_index=True)

        # ── Aggregate volume stats ──────────────────────────────────────────
        total_call_vol = int(calls_df["volume"].fillna(0).sum())
        total_put_vol = int(puts_df["volume"].fillna(0).sum())
        total_vol = total_call_vol + total_put_vol

        call_pct = round(total_call_vol / total_vol * 100, 1) if total_vol > 0 else 0
        put_pct = round(total_put_vol / total_vol * 100, 1) if total_vol > 0 else 0
        pc_ratio = round(total_put_vol / total_call_vol, 2) if total_call_vol > 0 else None

        # ── Volume / Open Interest ratio (fresh positioning signal) ──────────
        calls_df["vol_oi_ratio"] = calls_df.apply(
            lambda r: _safe(r["volume"]) / _safe(r["openInterest"])
            if _safe(r["openInterest"], 0) > 0 and _safe(r["volume"], 0) > 0
            else None,
            axis=1,
        )
        puts_df["vol_oi_ratio"] = puts_df.apply(
            lambda r: _safe(r["volume"]) / _safe(r["openInterest"])
            if _safe(r["openInterest"], 0) > 0 and _safe(r["volume"], 0) > 0
            else None,
            axis=1,
        )

        # ── Unusual contracts: real directional bets only ─────────────────────
        # Volume must exceed open interest (new positions), with real size, at
        # least a week to expiry, and a strike near or beyond today's price.
        # Deep in-the-money and expiring-this-week contracts are usually
        # closing trades or stock substitutes, not bets on a move.
        def _dte(exp):
            try:
                return (_date.fromisoformat(str(exp)[:10]) - today).days
            except Exception:
                return -1

        calls_df["dte"] = calls_df["expiration"].map(_dte)
        puts_df["dte"] = puts_df["expiration"].map(_dte)
        price = current_price or 0

        def _unusual(df, near_or_otm):
            return df[
                (df["volume"].fillna(0) >= MIN_UNUSUAL_VOLUME) &
                (df["vol_oi_ratio"].fillna(0) >= 1.0) &
                (df["dte"] >= MIN_UNUSUAL_DTE) &
                near_or_otm
            ].copy()

        if price > 0:
            unusual_calls = _unusual(calls_df, calls_df["strike"] >= price * 0.97)
            unusual_puts = _unusual(puts_df, puts_df["strike"] <= price * 1.03)
        else:
            unusual_calls = calls_df.iloc[0:0].copy()
            unusual_puts = puts_df.iloc[0:0].copy()
        unusual_put_count = int(min(len(unusual_puts), 5))

        unusual_calls = unusual_calls.sort_values("vol_oi_ratio", ascending=False).head(5)

        top_contracts = []
        for _, row in unusual_calls.iterrows():
            strike = _safe(row.get("strike"))
            vol = _safe(row.get("volume"))
            oi = _safe(row.get("openInterest"))
            iv = _safe(row.get("impliedVolatility"))
            voi = _safe(row.get("vol_oi_ratio"))
            exp = row.get("expiration", "")
            last = _safe(row.get("lastPrice"))

            # OTM/ITM context
            moneyness = "N/A"
            if current_price and strike:
                diff_pct = (strike - current_price) / current_price * 100
                if diff_pct > 5:
                    moneyness = f"OTM +{diff_pct:.1f}%"
                elif diff_pct < -5:
                    moneyness = f"ITM {diff_pct:.1f}%"
                else:
                    moneyness = f"ATM ({diff_pct:+.1f}%)"

            bid = _safe(row.get("bid"))
            ask = _safe(row.get("ask"))
            # Use the mid of bid/ask when both exist, else the last trade.
            premium = (bid + ask) / 2 if bid and ask else last
            days_left = None
            try:
                from datetime import date
                days_left = (date.fromisoformat(str(exp)[:10]) - date.today()).days
            except Exception:
                pass

            top_contracts.append({
                "type": "CALL",
                "contract_symbol": row.get("contractSymbol", ""),
                "strike_value": strike,
                "last_price_value": last,
                "bid": bid,
                "ask": ask,
                "premium": round(premium, 2) if premium else None,
                "cost_per_contract": round(premium * 100, 2) if premium else None,
                "breakeven": round(strike + premium, 2) if strike and premium else None,
                "days_to_expiration": days_left,
                "implied_volatility_pct": round(iv * 100, 1) if iv else None,
                "underlying_price": current_price,
                "strike_vs_price_pct": round((strike - current_price) / current_price * 100, 1) if strike and current_price else None,
                "strike": _fmt(strike),
                "expiration": exp,
                "moneyness": moneyness,
                "volume": int(vol) if vol else 0,
                "open_interest": int(oi) if oi else 0,
                "vol_oi_ratio": _fmt(voi),
                "implied_volatility": _pct(iv * 100 if iv else None),
                "last_price": _fmt(last),
            })

        # ── IV summary ────────────────────────────────────────────────────────
        # Only near-the-money contracts that actually traded and have a real
        # bid; far strikes and stale quotes report nonsense IVs (e.g. 6%).
        def _clean_iv(df):
            m = (
                (df["volume"].fillna(0) > 0) &
                (df["bid"].fillna(0) > 0) &
                (df["impliedVolatility"].between(0.05, 3.0))
            )
            if price > 0:
                m &= df["strike"].between(price * 0.90, price * 1.10)
            return df.loc[m, "impliedVolatility"]

        call_ivs = _clean_iv(calls_df)
        put_ivs = _clean_iv(puts_df)
        avg_call_iv = call_ivs.median() if len(call_ivs) >= 3 else float("nan")
        avg_put_iv = put_ivs.median() if len(put_ivs) >= 3 else float("nan")
        if avg_call_iv != avg_call_iv or avg_put_iv != avg_put_iv:  # NaN: not enough clean data
            iv_skew = "Neutral"
        else:
            iv_skew = "Put premium (bearish skew)" if avg_put_iv > avg_call_iv * 1.25 \
                else "Call premium (bullish skew)" if avg_call_iv > avg_put_iv * 1.25 \
                else "Neutral"

        # ── Signal detection ──────────────────────────────────────────────────
        # severity: "bullish" | "bearish" | "note"
        signals = []

        if call_pct >= 80:
            signals.append({"signal": "Heavy call buying",
                            "detail": f"{call_pct}% of options volume is calls, well above a normal day.",
                            "severity": "bullish"})
        elif call_pct >= BULLISH_CALL_PCT:
            signals.append({"signal": "Call-heavy trading",
                            "detail": f"{call_pct}% of options volume is calls, more than usual.",
                            "severity": "bullish"})
        if put_pct >= 60:
            signals.append({"signal": "Heavy put buying",
                            "detail": f"{put_pct}% of options volume is puts, which points to hedging or bearish bets.",
                            "severity": "bearish"})
        elif put_pct >= BEARISH_PUT_PCT:
            signals.append({"signal": "Put-heavy trading",
                            "detail": f"{put_pct}% of options volume is puts, more than usual.",
                            "severity": "bearish"})

        if top_contracts:
            signals.append({"signal": f"{len(top_contracts)} new call bet{'s' if len(top_contracts) != 1 else ''}",
                            "detail": "Calls at or above today's price, at least a week out, where volume beat open interest — fresh money betting on a rise.",
                            "severity": "bullish"})
        if unusual_put_count:
            signals.append({"signal": f"{unusual_put_count} new put bet{'s' if unusual_put_count != 1 else ''}",
                            "detail": "Puts at or below today's price, at least a week out, where volume beat open interest — fresh money hedging or betting on a drop.",
                            "severity": "bearish"})

        if "bullish" in iv_skew.lower():
            signals.append({"signal": "Calls priced richer than puts",
                            "detail": "Traders are paying up for upside.",
                            "severity": "bullish"})
        elif "bearish" in iv_skew.lower():
            signals.append({"signal": "Puts priced richer than calls",
                            "detail": "Traders are paying up for downside protection.",
                            "severity": "bearish"})

        summary = {
            "total_call_volume": total_call_vol,
            "total_put_volume": total_put_vol,
            "call_pct": call_pct,
            "put_pct": put_pct,
            "put_call_ratio": pc_ratio,
            "avg_call_iv": _pct(avg_call_iv * 100 if _safe(avg_call_iv) else None),
            "avg_put_iv": _pct(avg_put_iv * 100 if _safe(avg_put_iv) else None),
            "iv_skew": iv_skew,
            "unusual_contracts_found": len(top_contracts),
            "unusual_puts_found": unusual_put_count,
        }
        flow_score, _ = score_flow(summary)
        signal_level = flow_direction(flow_score)
        if signal_level == "Neutral" and any(x["severity"] == "bullish" for x in signals) \
                and any(x["severity"] == "bearish" for x in signals):
            signal_level = "Mixed"

        return {
            "ticker": ticker.upper(),
            "options_signal_level": signal_level,
            "options_signals": signals,
            "expirations_analyzed": list(selected),
            "summary": summary,
            "top_unusual_calls": top_contracts,
            "error": None,
        }

    except Exception as e:
        return _empty(ticker, str(e))


def _empty(ticker, error_msg):
    return {
        "ticker": ticker.upper(),
        "options_signal_level": "Neutral",
        "options_signals": [],
        "expirations_analyzed": [],
        "summary": {
            "total_call_volume": 0,
            "total_put_volume": 0,
            "call_pct": 0,
            "put_pct": 0,
            "put_call_ratio": None,
            "avg_call_iv": "N/A",
            "avg_put_iv": "N/A",
            "iv_skew": "N/A",
            "unusual_contracts_found": 0,
        },
        "top_unusual_calls": [],
        "error": error_msg,
    }


# ── Caching ──────────────────────────────────────────────────────────────────
# Options flow changes through the day; 15 minutes keeps it fresh.
from cache import ttl_cache

build_options_signals = ttl_cache("options_flow", 15 * 60, maxsize=100)(build_options_signals)
