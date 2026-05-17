"""
Options briefing engine — reads the Options spreadsheet + Schwab API + yfinance.

Three entry points:
  get_regime()             → VIX + SPY 50MA → R1/R2/R3/R4 label + recommended bias
  generate_daily_briefing() → Morning action report for all open positions
  find_roll_candidates()   → Live option chain → specific roll strike + credit
"""

import os
import re
from datetime import date, datetime, timedelta
from typing import Optional
import pandas as pd
import yfinance as yf

# Valid ticker: 1–6 uppercase letters only (A–Z, no digits, no spaces)
_TICKER_RE = re.compile(r'^[A-Z]{1,6}$')

# ── Config ─────────────────────────────────────────────────────────────────────

SPREADSHEET_PATH = os.environ.get(
    "OPTIONS_SPREADSHEET",
    "/Users/velloregrao/Projects/Options/Master Tracker Options Paper Trading Dashboard.xlsx",
)

# Strategy → profit-harvest trigger (% of max profit to close)
HARVEST_TRIGGERS: dict[str, float] = {
    "Iron Condor":         0.60,
    "Bull Put Spread":     0.50,
    "Bear Call Spread":    0.50,
    "Short Put (CSP)":     0.50,
    "Covered Call":        0.50,
    "Diagonal Spread":     0.25,
    "Calendar Spread":     0.25,
    "Butterfly Spread":    0.25,
    "Back Ratio 1×2C":     1.00,
    "Back Ratio 1×2P":     1.00,
}

# DTE thresholds (days to expiry)
DTE_CRITICAL = 7
DTE_URGENT   = 14
DTE_WATCH    = 21

# R1–R4 regime rules
REGIME_RULES = {
    "R1": {
        "label":       "R1 — Bull / Low Vol",
        "condition":   "SPY above 50MA + VIX < 20",
        "bias":        "Sell premium aggressively. Full size on ICs, CSPs, CCs. Theta targets: +$50–80/day",
        "strategies":  ["Iron Condor", "Short Put (CSP)", "Covered Call", "Calendar Spread"],
        "avoid":       ["Long Straddles", "Long Strangles"],
    },
    "R2": {
        "label":       "R2 — Bull / High Vol",
        "condition":   "SPY above 50MA + VIX ≥ 20",
        "bias":        "Size down 30–50%. Favour defined risk. IVR elevated = better premium. Wait for VIX < 20 before adding.",
        "strategies":  ["Bull Put Spread", "Diagonal Spread", "Short Put (CSP) half size"],
        "avoid":       ["Iron Condor (full size)", "Naked puts"],
    },
    "R3": {
        "label":       "R3 — Bear / Low Vol",
        "condition":   "SPY below 50MA + VIX < 20",
        "bias":        "Reduce delta. Add protective structures. Favour bear call spreads. Theta targets reduced: +$20–40/day.",
        "strategies":  ["Bear Call Spread", "Butterfly Spread", "Calendar Spread"],
        "avoid":       ["Short Puts (naked)", "Covered Calls (limit profit)"],
    },
    "R4": {
        "label":       "R4 — Bear / High Vol",
        "condition":   "SPY below 50MA + VIX ≥ 20",
        "bias":        "Maximum defence. No new short premium. Close losers. Hold winners passively. Cash is a position.",
        "strategies":  ["Long Puts (protective)", "Hold cash", "Close losers"],
        "avoid":       ["All short premium strategies"],
    },
}

# Delta guardrails per strategy
DELTA_GUARDRAILS: dict[str, tuple[float, float]] = {
    "Iron Condor":     (-0.25, 0.25),   # symmetric neutral
    "Covered Call":    (40.0, 100.0),   # long stock + short call
    "Short Put (CSP)": (20.0, 50.0),    # short put delta (positive)
    "Diagonal Spread": (20.0, 70.0),    # net long
    "Bear Call Spread":(-30.0, 0.0),    # net short
    "Calendar Spread": (-15.0, 15.0),   # near neutral
    "Butterfly Spread":(-10.0, 10.0),   # near neutral
    "Back Ratio 1×2C": (10.0, 60.0),    # net long call position
}


# ── Regime Engine ──────────────────────────────────────────────────────────────

def get_regime() -> dict:
    """
    Classify the current market regime using VIX + SPY 50-day SMA.

    Returns R1/R2/R3/R4 label with VIX level, SPY trend, theta target,
    recommended strategies, and strategies to avoid.
    """
    try:
        # VIX current level
        vix_ticker = yf.Ticker("^VIX")
        vix_hist   = vix_ticker.history(period="5d")
        vix_now    = float(vix_hist["Close"].iloc[-1]) if not vix_hist.empty else None

        # SPY — 60 days for reliable 50MA
        spy_ticker = yf.Ticker("SPY")
        spy_hist   = spy_ticker.history(period="60d")
        if spy_hist.empty:
            return {"error": "Unable to fetch SPY data from yfinance"}

        spy_price  = float(spy_hist["Close"].iloc[-1])
        spy_50ma   = float(spy_hist["Close"].rolling(50).mean().iloc[-1]) \
                     if len(spy_hist) >= 50 else float(spy_hist["Close"].mean())
        spy_trend  = "BULLISH" if spy_price > spy_50ma else "BEARISH"

        # VIX3M for term structure (optional, may not always be available)
        vix3m_now = None
        try:
            vix3m_hist = yf.Ticker("^VIX3M").history(period="5d")
            if not vix3m_hist.empty:
                vix3m_now = float(vix3m_hist["Close"].iloc[-1])
        except Exception:
            pass

        # Regime classification
        if spy_trend == "BULLISH" and vix_now is not None and vix_now < 20:
            regime_key = "R1"
        elif spy_trend == "BULLISH" and (vix_now is None or vix_now >= 20):
            regime_key = "R2"
        elif spy_trend == "BEARISH" and (vix_now is None or vix_now < 20):
            regime_key = "R3"
        else:
            regime_key = "R4"

        # VIX characterisation
        if vix_now is None:
            vix_label = "unknown"
        elif vix_now < 15:
            vix_label = "LOW (< 15) — premium cheap"
        elif vix_now < 20:
            vix_label = "NORMAL (15–20) — fair premium"
        elif vix_now < 25:
            vix_label = "ELEVATED (20–25) — rich premium, size carefully"
        elif vix_now < 30:
            vix_label = "HIGH (25–30) — very rich premium, defined risk only"
        else:
            vix_label = "CRISIS (> 30) — maximum defence"

        rule = REGIME_RULES[regime_key]

        return {
            "regime":           regime_key,
            "label":            rule["label"],
            "vix":              round(vix_now, 2) if vix_now else None,
            "vix_label":        vix_label,
            "vix3m":            round(vix3m_now, 2) if vix3m_now else None,
            "term_structure":   (
                "contango (normal)" if vix3m_now and vix_now and vix3m_now > vix_now
                else "backwardation (stressed)" if vix3m_now and vix_now and vix3m_now < vix_now
                else "n/a"
            ),
            "spy_price":        round(spy_price, 2),
            "spy_50ma":         round(spy_50ma, 2),
            "spy_pct_vs_50ma":  round((spy_price / spy_50ma - 1) * 100, 2),
            "spy_trend":        spy_trend,
            "condition":        rule["condition"],
            "bias":             rule["bias"],
            "recommended_strategies": rule["strategies"],
            "avoid":            rule["avoid"],
            "as_of":            datetime.utcnow().isoformat(),
        }

    except Exception as e:
        return {"error": str(e)}


# ── Spreadsheet reader ─────────────────────────────────────────────────────────

def _read_open_positions() -> list[dict]:
    """
    Parse OPEN POSITIONS sheet from the spreadsheet.
    Returns list of position dicts with all available fields.
    """
    try:
        # Row 1 = merged title, Row 2 = headers, Row 3 = color legend, Row 4+ = data
        df = pd.read_excel(
            SPREADSHEET_PATH,
            sheet_name="OPEN POSITIONS",
            header=1,          # Row index 1 (Excel row 2) = column headers
        )

        # Drop the color-coding legend row (row index 0 in df = Excel row 3)
        df = df.iloc[1:].reset_index(drop=True)

        # Keep only rows with a real symbol (AAPL, QQQ etc.)
        df = df[df.iloc[:, 0].notna()].copy()
        df = df[df.iloc[:, 0].astype(str).str.strip().ne("")].copy()
        df = df[~df.iloc[:, 0].astype(str).str.startswith("Red")].copy()  # skip legend rows

        positions = []
        today = date.today()

        for _, row in df.iterrows():
            symbol    = str(row.iloc[0]).strip()
            # Skip empty, nan, or non-ticker rows (legend text, etc.)
            if not symbol or symbol == "nan":
                continue
            if not _TICKER_RE.match(symbol):
                continue

            strategy  = str(row.iloc[1]).strip()  if pd.notna(row.iloc[1])  else ""
            direction = str(row.iloc[2]).strip()  if pd.notna(row.iloc[2])  else ""
            entry_dt  = row.iloc[3]
            exp_dt    = row.iloc[4]
            structure = str(row.iloc[6]).strip()  if pd.notna(row.iloc[6])  else ""

            # Parse expiry for live DTE
            exp_date = None
            try:
                if isinstance(exp_dt, datetime):
                    exp_date = exp_dt.date()
                elif isinstance(exp_dt, str) and exp_dt:
                    exp_date = pd.to_datetime(exp_dt).date()
            except Exception:
                pass

            live_dte = (exp_date - today).days if exp_date else None

            def _safe_float(v):
                try:
                    return float(v) if pd.notna(v) else None
                except Exception:
                    return None

            def _safe_str(v):
                return str(v).strip() if pd.notna(v) and str(v).strip() not in ("", "nan") else None

            entry_price   = _safe_float(row.iloc[7])
            current_mark  = _safe_float(row.iloc[8])
            cap_deployed  = _safe_float(row.iloc[9])
            max_profit    = _safe_float(row.iloc[11])
            max_loss      = _safe_float(row.iloc[12])
            pnl_open_dol  = _safe_float(row.iloc[14])
            pnl_open_pct  = _safe_float(row.iloc[15])
            pct_of_max    = _safe_float(row.iloc[16])
            pnl_today     = _safe_float(row.iloc[17])
            delta         = _safe_float(row.iloc[18])
            theta         = _safe_float(row.iloc[19])
            vega          = _safe_float(row.iloc[20])
            status        = _safe_str(row.iloc[21])
            alert_level   = _safe_str(row.iloc[22])
            harvest_trig  = _safe_float(row.iloc[23])
            harvest_tgt   = _safe_float(row.iloc[24])
            at_harvest    = _safe_str(row.iloc[25])
            action_req    = _safe_str(row.iloc[26])

            # Determine harvest trigger from spreadsheet OR strategy lookup
            if harvest_trig is None:
                harvest_trig = HARVEST_TRIGGERS.get(strategy)

            # DTE alert level
            if live_dte is None:
                dte_alert = "unknown"
            elif live_dte <= DTE_CRITICAL:
                dte_alert = "🔴 CRITICAL — close or roll immediately"
            elif live_dte <= DTE_URGENT:
                dte_alert = "🟠 URGENT — act this week"
            elif live_dte <= DTE_WATCH:
                dte_alert = "🟡 WATCH — plan your roll"
            else:
                dte_alert = "✅ OK"

            # Harvest check
            harvest_flag = False
            if pct_of_max is not None and harvest_trig is not None:
                harvest_flag = (pct_of_max / 100.0) >= harvest_trig

            # Delta guardrail check
            delta_ok   = True
            delta_note = ""
            if delta is not None and strategy in DELTA_GUARDRAILS:
                lo, hi = DELTA_GUARDRAILS[strategy]
                if not (lo <= delta <= hi):
                    delta_ok   = False
                    delta_note = f"Delta {delta:.1f} outside guardrail [{lo}, {hi}]"

            positions.append({
                "symbol":          symbol,
                "strategy":        strategy,
                "direction":       direction,
                "expiry":          exp_date.isoformat() if exp_date else None,
                "dte":             live_dte,
                "dte_alert":       dte_alert,
                "structure":       structure,
                "entry_price":     entry_price,
                "current_mark":    current_mark,
                "capital_deployed": cap_deployed,
                "max_profit":      max_profit,
                "max_loss":        max_loss,
                "pnl_open_usd":    pnl_open_dol,
                "pnl_open_pct":    round(pnl_open_pct * 100, 1) if pnl_open_pct and abs(pnl_open_pct) < 1 else pnl_open_pct,
                "pct_of_max":      pct_of_max,
                "pnl_today":       pnl_today,
                "delta":           delta,
                "theta":           theta,
                "vega":            vega,
                "status":          status,
                "alert_level":     alert_level,
                "harvest_trigger": harvest_trig,
                "harvest_target":  harvest_tgt,
                "at_harvest":      at_harvest,
                "action_required": action_req,
                "harvest_flag":    harvest_flag,
                "delta_ok":        delta_ok,
                "delta_note":      delta_note,
            })

        return positions

    except Exception as e:
        return [{"error": str(e)}]


# ── Daily Briefing ─────────────────────────────────────────────────────────────

def generate_daily_briefing() -> dict:
    """
    Morning options briefing.

    Reads the spreadsheet for position data (from last TOS export),
    fetches live underlying prices via yfinance (free, no auth needed),
    runs regime check, and returns a structured action report.

    Output sections:
      regime     — R1/R2/R3/R4 with VIX + SPY trend
      critical   — positions needing immediate action today
      warnings   — positions to monitor this week
      positions  — full per-position table with DTE / harvest / delta flags
      portfolio  — aggregate Greeks, theta harvest rate, capital utilisation
    """
    try:
        # 1. Regime
        regime = get_regime()

        # 2. Read positions
        positions = _read_open_positions()
        if positions and "error" in positions[0]:
            return {"error": positions[0]["error"]}

        # 3. Fetch live underlying prices (yfinance is free + fast)
        underlyings = list({p["symbol"] for p in positions if p["symbol"]})
        live_prices: dict[str, float] = {}
        if underlyings:
            try:
                tickers_str = " ".join(underlyings)
                raw = yf.download(tickers_str, period="2d", auto_adjust=True, progress=False)
                if "Close" in raw.columns:
                    latest = raw["Close"].iloc[-1]
                    if hasattr(latest, "items"):
                        live_prices = {
                            sym: round(float(v), 2)
                            for sym, v in latest.items()
                            if pd.notna(v)
                        }
                    else:
                        # single ticker
                        sym = underlyings[0]
                        live_prices = {sym: round(float(latest), 2)}
            except Exception:
                pass  # non-fatal — briefing still works without live prices

        # 4. Annotate positions with live price + priority
        critical, warnings, ok = [], [], []

        for p in positions:
            sym = p["symbol"]
            p["live_price"] = live_prices.get(sym)

            # Assign priority bucket
            dte    = p["dte"]
            h_flag = p["harvest_flag"]
            d_ok   = p["delta_ok"]
            alert  = (p["alert_level"] or "").lower()

            if (
                (dte is not None and dte <= DTE_CRITICAL)
                or "🔴" in (p["alert_level"] or "")
                or ("act" in alert)
            ):
                p["priority"] = "CRITICAL"
                critical.append(p)
            elif (
                (dte is not None and DTE_CRITICAL < dte <= DTE_URGENT)
                or h_flag
                or not d_ok
                or "⚠" in (p["alert_level"] or "")
                or "watch" in alert
                or "urgent" in alert
            ):
                p["priority"] = "WARNING"
                warnings.append(p)
            else:
                p["priority"] = "OK"
                ok.append(p)

        # 5. Portfolio roll-up
        valid_theta    = [p["theta"] for p in positions if p.get("theta") is not None]
        valid_delta    = [p["delta"] for p in positions if p.get("delta") is not None]
        valid_pnl      = [p["pnl_open_usd"] for p in positions if p.get("pnl_open_usd") is not None]
        valid_cap      = [p["capital_deployed"] for p in positions if isinstance(p.get("capital_deployed"), (int, float))]

        total_theta    = round(sum(valid_theta), 2) if valid_theta else None
        total_delta    = round(sum(valid_delta), 2) if valid_delta else None
        total_pnl      = round(sum(valid_pnl), 2)  if valid_pnl  else None
        total_cap      = round(sum(valid_cap), 2)   if valid_cap  else None

        return {
            "generated_at":       datetime.utcnow().isoformat(),
            "spreadsheet_date":   "See DASHBOARD row 2 for TOS export date",
            "regime":             regime,
            "portfolio": {
                "open_positions":   len(positions),
                "total_theta":      total_theta,
                "total_delta":      total_delta,
                "total_pnl_open":   total_pnl,
                "capital_deployed": total_cap,
                "theta_weekly_run": round(total_theta * 5, 2) if total_theta else None,
            },
            "action_summary": {
                "critical_count": len(critical),
                "warning_count":  len(warnings),
                "ok_count":       len(ok),
            },
            "critical":     critical,
            "warnings":     warnings,
            "ok":           ok,
            "live_prices":  live_prices,
        }

    except Exception as e:
        import traceback
        return {"error": str(e), "traceback": traceback.format_exc()}


# ── Roll Finder ────────────────────────────────────────────────────────────────

def find_roll_candidates(
    underlying:     str,
    short_strike:   float,
    short_expiry:   str,          # YYYY-MM-DD of the current short leg
    option_type:    str = "CALL", # CALL or PUT
    min_credit:     float = 0.0,  # minimum net credit for the roll (negative = debit allowed)
    min_dte:        int   = 21,   # minimum DTE for the roll target
    max_dte:        int   = 75,   # maximum DTE for the roll target
    strike_range:   float = 30.0, # ±range around short_strike to search (points)
) -> dict:
    """
    Find optimal roll candidates from the live Schwab option chain.

    Fetches the chain for `underlying`, finds the current short leg cost
    (buy-back price), then scans future expirations for the best roll credit.

    Returns the top 5 roll candidates sorted by net credit descending.

    Called by the schwab_find_roll MCP tool — needs the Schwab client.
    This function is called from server.py which imports schwab_tools._get_client().
    """
    from schwab_tools import _get_client
    client = _get_client()

    today = date.today()
    ct    = getattr(client.Options.ContractType, option_type.upper(),
                    client.Options.ContractType.ALL)

    # ── Step 1: fetch the current short leg mark (to buy back) ──────────────
    try:
        short_exp = date.fromisoformat(short_expiry)
    except ValueError:
        return {"error": f"Invalid short_expiry format '{short_expiry}' — use YYYY-MM-DD"}

    resp = client.get_option_chain(
        symbol        = underlying,
        contract_type = ct,
        from_date     = short_exp,
        to_date       = short_exp,
    )
    resp.raise_for_status()
    chain = resp.json()

    exp_map_key  = "callExpDateMap" if option_type.upper() == "CALL" else "putExpDateMap"
    exp_map      = chain.get(exp_map_key, {})
    underlying_price = (chain.get("underlying") or {}).get("last") or \
                       (chain.get("underlying") or {}).get("mark")

    buy_back_ask = None
    current_leg  = None

    for _exp_key, strikes in exp_map.items():
        for strike_str, contracts in strikes.items():
            if abs(float(strike_str) - short_strike) < 0.01:
                c             = contracts[0]
                buy_back_ask  = c.get("ask")   # cost to buy back = ask
                current_leg   = {
                    "symbol":  c.get("symbol"),
                    "strike":  float(strike_str),
                    "expiry":  short_expiry,
                    "mark":    c.get("mark"),
                    "bid":     c.get("bid"),
                    "ask":     buy_back_ask,
                    "delta":   c.get("delta"),
                    "theta":   c.get("theta"),
                    "iv":      c.get("volatility"),
                    "oi":      c.get("openInterest"),
                }
                break
        if current_leg:
            break

    if buy_back_ask is None:
        return {
            "error": (
                f"Could not find {underlying} {short_strike}{option_type[0]} "
                f"expiring {short_expiry} in the chain"
            ),
            "underlying": underlying,
        }

    # ── Step 2: scan future expirations for roll targets ────────────────────
    roll_from = today + timedelta(days=min_dte)
    roll_to   = today + timedelta(days=max_dte)

    resp2 = client.get_option_chain(
        symbol        = underlying,
        contract_type = ct,
        from_date     = roll_from,
        to_date       = roll_to,
        strike_count  = 20,
    )
    resp2.raise_for_status()
    chain2  = resp2.json()
    exp_map2 = chain2.get(exp_map_key, {})

    candidates = []

    for exp_key, strikes in exp_map2.items():
        parts   = exp_key.split(":")
        exp_str = parts[0]
        dte     = int(parts[1]) if len(parts) > 1 else None

        for strike_str, contracts in strikes.items():
            strike = float(strike_str)

            # For calls: roll to same or higher strike (sell same + higher to avoid loss)
            # For puts: roll to same or lower strike
            if option_type.upper() == "CALL" and strike < short_strike - 5:
                continue
            if option_type.upper() == "PUT" and strike > short_strike + 5:
                continue
            if abs(strike - short_strike) > strike_range:
                continue

            c   = contracts[0]
            bid = c.get("bid")   # proceeds from selling new leg = bid
            if bid is None:
                continue

            net_credit = round(bid - buy_back_ask, 2)  # + = credit, - = debit

            if net_credit < min_credit:
                continue

            candidates.append({
                "expiry":       exp_str,
                "dte":          dte,
                "strike":       strike,
                "symbol":       c.get("symbol"),
                "new_leg_bid":  bid,
                "new_leg_ask":  c.get("ask"),
                "new_leg_mark": c.get("mark"),
                "buy_back_ask": buy_back_ask,
                "net_credit":   net_credit,
                "delta":        c.get("delta"),
                "theta":        c.get("theta"),
                "iv":           round(c.get("volatility", 0) or 0, 1),
                "oi":           c.get("openInterest"),
                "itm":          c.get("inTheMoney", False),
            })

    candidates.sort(key=lambda x: x["net_credit"], reverse=True)
    top5 = candidates[:5]

    return {
        "underlying":       underlying,
        "underlying_price": round(underlying_price, 2) if underlying_price else None,
        "current_short":    current_leg,
        "option_type":      option_type,
        "buy_back_cost":    buy_back_ask,
        "roll_candidates":  top5,
        "total_found":      len(candidates),
        "search_window":    f"{min_dte}–{max_dte} DTE",
        "as_of":            datetime.utcnow().isoformat(),
    }
