"""
Schwab Options MCP server — local-only, runs on your Mac via Claude Desktop.

Registered in: ~/Library/Application Support/Claude/claude_desktop_config.json

Tools exposed:
  schwab_account_summary   — balances, buying power, option level
  schwab_positions         — all open positions (stocks + options) with P&L
  schwab_quotes            — real-time bid/ask/last/greeks for any symbol
  schwab_options_chain     — full options chain with delta/gamma/theta/vega/IV/OI
  schwab_order_history     — recent orders across all accounts
  schwab_cancel_order      — cancel an open order by ID
  schwab_place_options_order — place a single-leg options order (with risk preflight)

Safety rules baked in:
  - Max $500 premium per order (100 × $5.00 per contract)
  - Defined-risk only: BUY_TO_OPEN and BUY_TO_CLOSE allowed without restriction
  - SELL_TO_OPEN (naked shorts, uncovered) blocked entirely
  - SELL_TO_CLOSE (taking profit on longs) allowed
  - All orders are LIMIT by default; MARKET orders blocked for buys
"""

import sys
import os
from pathlib import Path

# Load env from stock-analysis-agent/.env
_AGENTS_ROOT = Path(__file__).resolve().parent.parent.parent
_ENV_FILE    = _AGENTS_ROOT / "stock-analysis-agent" / ".env"

from dotenv import load_dotenv
load_dotenv(_ENV_FILE)

# Add schwab_tools to path
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.fastmcp import FastMCP
from options_briefing import (
    get_regime,
    generate_daily_briefing,
    find_roll_candidates,
)
from schwab_tools import (
    get_account_summary,
    get_positions,
    get_futures_quotes,
    get_quotes,
    get_options_chain,
    get_order_history,
    cancel_order,
    place_options_order,
)

mcp = FastMCP("schwab-options")

# ── Risk constants ────────────────────────────────────────────────────────────
MAX_PREMIUM_PER_ORDER = 500.00   # $500 max debit per order
BLOCKED_INSTRUCTIONS  = {"SELL_TO_OPEN"}  # no naked shorts / uncovered puts


# ── Account ───────────────────────────────────────────────────────────────────

@mcp.tool()
def schwab_account_summary() -> dict:
    """
    Get Schwab account balances, cash, option buying power, and account type.
    Use this first to know which account hash to use for placing orders.
    """
    return get_account_summary()


@mcp.tool()
def schwab_positions() -> dict:
    """
    Get all open positions in the Schwab account, including options.
    Options positions include: put/call, strike, expiry, delta, current P&L.
    """
    return get_positions()


# ── Market data ───────────────────────────────────────────────────────────────

@mcp.tool()
def schwab_futures_quotes(symbols: list[str] = None) -> dict:
    """
    Fetch real-time quotes for equity index futures from Schwab.

    Use /PREFIX format — Schwab auto-resolves to the active front-month contract:
      /ES  → E-mini S&P 500   (multiplier $50/pt)
      /NQ  → E-mini Nasdaq 100 (multiplier $20/pt)
      /RTY → E-mini Russell 2000 (multiplier $50/pt)
      /YM  → Mini Dow Jones    (multiplier $5/pt)

    Call with no arguments to get all four index futures at once.

    Returns for each contract:
      last, bid, ask, mark
      open, high, low, prev_settle
      net_change, change_pct
      volume, open_interest
      tick_size, multiplier, expiry

    Data is real-time during market hours (futures trade 23hrs/day, Sun–Fri).
    Useful for pre-market gap assessment before checking your options positions.

    Examples:
      schwab_futures_quotes()                    → all four index futures
      schwab_futures_quotes(["/ES", "/NQ"])      → S&P and Nasdaq only
    """
    return get_futures_quotes(symbols)


@mcp.tool()
def schwab_quotes(symbols: list[str]) -> dict:
    """
    Fetch real-time quotes for a list of symbols.
    Works for stocks (e.g. ["AAPL", "NVDA"]) and OCC option symbols.
    Returns: last, bid, ask, mark, volume, net change, change %.
    """
    return get_quotes(symbols)


@mcp.tool()
def schwab_options_chain(
    symbol:          str,
    expiration_date: str  = "",    # YYYY-MM-DD; empty = nearest expiry
    option_type:     str  = "ALL", # ALL, CALL, PUT
    strike_count:    int  = 10,    # number of strikes around ATM
) -> dict:
    """
    Fetch the options chain for an underlying (e.g. "AAPL", "NVDA", "SPY").

    Returns all strikes with: bid, ask, mark, delta, gamma, theta, vega,
    implied volatility, open interest, volume, in-the-money flag, OCC symbol.

    Use expiration_date (YYYY-MM-DD) to pin a specific expiry.
    Leave blank to get the nearest available expiry.
    strike_count controls how many strikes above/below ATM are returned.

    Example: schwab_options_chain("AAPL", "2025-05-16", "CALL", 5)
    """
    exp = expiration_date if expiration_date else None
    return get_options_chain(
        symbol          = symbol,
        expiration_date = exp,
        option_type     = option_type,
        strike_count    = strike_count,
    )


# ── Orders ────────────────────────────────────────────────────────────────────

@mcp.tool()
def schwab_order_history(days_back: int = 30) -> dict:
    """
    Get recent order history for all Schwab accounts.
    Shows status (FILLED, CANCELLED, WORKING), price, quantity, and legs.
    """
    return get_order_history(days_back=days_back)


@mcp.tool()
def schwab_cancel_order(order_id: str) -> dict:
    """
    Cancel an open Schwab order by its order ID.
    Get order IDs from schwab_order_history.
    """
    return cancel_order(order_id)


@mcp.tool()
def schwab_place_options_order(
    account_hash:   str,
    symbol:         str,
    instruction:    str,
    quantity:       int,
    limit_price:    float,
) -> dict:
    """
    Place a single-leg options order on Schwab.

    Parameters:
      account_hash  — from schwab_account_summary (the hashValue field)
      symbol        — full OCC symbol, e.g. "AAPL  250516C00200000"
                      Get from schwab_options_chain (the "symbol" field per strike)
      instruction   — one of:
                        BUY_TO_OPEN   (open a long call or put)
                        SELL_TO_CLOSE (close a long position you hold)
                        BUY_TO_CLOSE  (close a short position)
      quantity      — number of contracts (1 contract = 100 shares)
      limit_price   — price per contract in dollars (e.g. 1.50 = $150 total per contract)

    Safety rules enforced:
      - SELL_TO_OPEN is blocked (no naked shorts)
      - Total order cost (limit_price × quantity × 100) must not exceed $500
      - All orders are LIMIT only

    Returns: success flag, order_id on success, or error message.
    """
    # Block naked shorts
    if instruction.upper() in BLOCKED_INSTRUCTIONS:
        return {
            "success": False,
            "message": (
                f"SELL_TO_OPEN is blocked. Only BUY_TO_OPEN, SELL_TO_CLOSE, "
                f"and BUY_TO_CLOSE are allowed. Use SELL_TO_CLOSE to exit a long."
            ),
        }

    # Premium cap: limit_price is per-contract, each contract = 100 shares
    total_premium = limit_price * quantity * 100
    if total_premium > MAX_PREMIUM_PER_ORDER:
        return {
            "success": False,
            "message": (
                f"Order total ${total_premium:.2f} exceeds the ${MAX_PREMIUM_PER_ORDER:.0f} "
                f"max premium limit. Reduce quantity or limit_price."
            ),
            "total_premium":     total_premium,
            "max_allowed":       MAX_PREMIUM_PER_ORDER,
            "quantity":          quantity,
            "limit_price":       limit_price,
        }

    return place_options_order(
        account_hash = account_hash,
        symbol       = symbol,
        instruction  = instruction,
        quantity     = quantity,
        order_type   = "LIMIT",
        limit_price  = limit_price,
    )


# ── Options intelligence ──────────────────────────────────────────────────────

@mcp.tool()
def schwab_regime_check() -> dict:
    """
    Classify the current market regime using VIX + SPY 50-day SMA.

    Returns:
      regime        — R1 / R2 / R3 / R4
      label         — human-readable label (e.g. "R1 — Bull / Low Vol")
      vix           — current VIX level
      vix_label     — LOW / NORMAL / ELEVATED / HIGH / CRISIS
      vix3m         — VIX 3-month (term structure context), if available
      term_structure — contango (normal) or backwardation (stressed)
      spy_price     — SPY last close
      spy_50ma      — SPY 50-day SMA
      spy_pct_vs_50ma — how far SPY is above/below its 50MA (%)
      spy_trend     — BULLISH or BEARISH
      bias          — recommended trading posture for this regime
      recommended_strategies — strategies to favour right now
      avoid         — strategies to avoid right now

    Regime definitions:
      R1: SPY > 50MA + VIX < 20  → sell premium aggressively
      R2: SPY > 50MA + VIX ≥ 20  → defined risk only, size down
      R3: SPY < 50MA + VIX < 20  → reduce delta, bear spreads
      R4: SPY < 50MA + VIX ≥ 20  → maximum defence, no new shorts
    """
    return get_regime()


@mcp.tool()
def schwab_daily_briefing() -> dict:
    """
    Morning options briefing — reads the Options spreadsheet + live prices.

    Combines three data sources:
      1. Spreadsheet (OPEN POSITIONS sheet) — position data from last TOS export
      2. yfinance — live underlying prices + regime check (VIX/SPY)
      3. Spreadsheet rules — harvest triggers, DTE thresholds, delta guardrails

    Returns a structured report with:
      regime        — current R1–R4 regime with VIX + SPY trend
      portfolio     — aggregate Greeks (theta, delta), total open P&L
      action_summary — counts: critical / warnings / ok positions
      critical      — positions needing action TODAY
                       (DTE ≤ 7, 🔴 alert, "Act Now" flag)
      warnings      — positions to address this week
                       (DTE 8–14, harvest threshold hit, delta guardrail breach)
      ok            — positions to hold (no action needed)
      live_prices   — latest price for each underlying from yfinance

    Run this every morning before market open.
    The spreadsheet data reflects your last TOS export — update it after each
    trade for accurate P&L figures.
    """
    return generate_daily_briefing()


@mcp.tool()
def schwab_find_roll(
    underlying:   str,
    short_strike: float,
    short_expiry: str,
    option_type:  str  = "CALL",
    min_credit:   float = 0.0,
    min_dte:      int   = 21,
    max_dte:      int   = 75,
) -> dict:
    """
    Find specific roll candidates from the live Schwab option chain.

    Fetches the current cost to buy back the expiring short leg, then scans
    future expirations for the best roll — returning bid/ask/mark/delta/theta
    and the net credit (or debit) for each candidate.

    Parameters:
      underlying    — ticker, e.g. "QQQ", "AAPL", "SPY"
      short_strike  — strike of the current short leg, e.g. 750.0
      short_expiry  — expiry of the current short in YYYY-MM-DD, e.g. "2026-07-17"
      option_type   — "CALL" or "PUT" (default "CALL")
      min_credit    — minimum net credit to include (default 0.0 = credit-only rolls)
                      set negative (e.g. -0.50) to allow small debit rolls
      min_dte       — minimum DTE for the roll target (default 21)
      max_dte       — maximum DTE for the roll target (default 75)

    Returns:
      current_short   — live mark/bid/ask/delta of the leg being bought back
      buy_back_cost   — ask price to close the current short
      roll_candidates — top 5 roll targets sorted by net credit (best first)
        Each candidate: expiry, dte, strike, new_leg_bid/ask/mark,
                        net_credit, delta, theta, IV, open interest

    Example — roll QQQ 750C Jul17 to next expiry:
      schwab_find_roll("QQQ", 750, "2026-07-17", "CALL", min_credit=0)
    """
    return find_roll_candidates(
        underlying   = underlying,
        short_strike = short_strike,
        short_expiry = short_expiry,
        option_type  = option_type,
        min_credit   = min_credit,
        min_dte      = min_dte,
        max_dte      = max_dte,
    )


if __name__ == "__main__":
    mcp.run()
