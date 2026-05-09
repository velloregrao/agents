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
from schwab_tools import (
    get_account_summary,
    get_positions,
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


if __name__ == "__main__":
    mcp.run()
