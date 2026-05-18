"""Schwab API wrapper tools for options trading via schwab-py."""

import os
import json
from pathlib import Path
from datetime import datetime, date
from typing import Optional

import schwab


# ── Auth ─────────────────────────────────────────────────────────────────────

def _get_client():
    """Return an authenticated schwab-py client, loading tokens from file."""
    app_key      = os.environ["SCHWAB_APP_KEY"]
    app_secret   = os.environ["SCHWAB_APP_SECRET"]
    callback_url = os.environ.get("SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182")
    token_path   = os.environ.get("SCHWAB_TOKEN_PATH",
                                  str(Path.home() / ".schwab_token.json"))

    return schwab.auth.client_from_token_file(
        token_path   = token_path,
        api_key      = app_key,
        app_secret   = app_secret,
        asyncio      = False,
    )


# ── Account ───────────────────────────────────────────────────────────────────

def get_account_summary() -> dict:
    """Fetch account numbers, balances, buying power, and option level."""
    client = _get_client()

    # Get account numbers first
    resp = client.get_account_numbers()
    resp.raise_for_status()
    accounts = resp.json()

    result = []
    for acct in accounts:
        hash_val  = acct.get("hashValue")
        acct_num  = acct.get("accountNumber")

        detail_resp = client.get_account(hash_val, fields=[client.Account.Fields.POSITIONS])
        detail_resp.raise_for_status()
        detail = detail_resp.json()

        sec_acct = detail.get("securitiesAccount", {})
        balances = sec_acct.get("currentBalances", {})

        result.append({
            "account_number":      acct_num,
            "account_hash":        hash_val,
            "account_type":        sec_acct.get("type"),
            "equity":              balances.get("equity"),
            "cash_balance":        balances.get("cashBalance"),
            "buying_power":        balances.get("optionBuyingPower", balances.get("buyingPower")),
            "long_option_value":   balances.get("longOptionMarketValue"),
            "short_option_value":  balances.get("shortOptionMarketValue"),
            "option_level":        sec_acct.get("roundTrips"),   # field name varies
        })

    return {"accounts": result, "as_of": datetime.utcnow().isoformat()}


def get_positions() -> dict:
    """Get all open positions (stock + options) with current P&L."""
    client  = _get_client()

    resp = client.get_account_numbers()
    resp.raise_for_status()
    accounts = resp.json()

    all_positions = []
    for acct in accounts:
        hash_val = acct.get("hashValue")
        detail_resp = client.get_account(hash_val, fields=[client.Account.Fields.POSITIONS])
        detail_resp.raise_for_status()
        detail = detail_resp.json()

        sec_acct  = detail.get("securitiesAccount", {})
        positions = sec_acct.get("positions", [])

        for p in positions:
            instr  = p.get("instrument", {})
            symbol = instr.get("symbol", "")
            asset  = instr.get("assetType", "")

            pos = {
                "symbol":          symbol,
                "asset_type":      asset,
                "quantity":        p.get("longQuantity", 0) - p.get("shortQuantity", 0),
                "average_price":   p.get("averagePrice"),
                "market_value":    p.get("marketValue"),
                "current_day_pnl": p.get("currentDayProfitLoss"),
                "current_day_pnl_pct": p.get("currentDayProfitLossPercentage"),
            }

            if asset == "OPTION":
                pos.update({
                    "put_call":          instr.get("putCall"),
                    "strike_price":      instr.get("strikePrice"),
                    "expiration_date":   instr.get("maturityDate", instr.get("optionExpirationDate")),
                    "underlying_symbol": instr.get("underlyingSymbol"),
                    "description":       instr.get("description"),
                })

            all_positions.append(pos)

    return {"positions": all_positions, "count": len(all_positions), "as_of": datetime.utcnow().isoformat()}


# ── Market data ───────────────────────────────────────────────────────────────

def get_futures_quotes(symbols: list[str] | None = None) -> dict:
    """
    Fetch real-time quotes for equity index futures.
    Symbols use the /PREFIX format (e.g. /ES, /NQ, /RTY, /YM).
    Schwab auto-resolves to the active front-month contract.
    """
    client = _get_client()

    if not symbols:
        symbols = ["/ES", "/NQ", "/RTY", "/YM"]

    resp = client.get_quotes(symbols)
    resp.raise_for_status()
    data = resp.json()

    results = {}
    for sym, payload in data.items():
        if sym == "errors":
            continue
        q   = payload.get("quote", {})
        ref = payload.get("reference", {})

        net_change = q.get("netChange")
        prev_close = q.get("closePrice")     # settlement / prior close
        last       = q.get("lastPrice")
        pct_chg    = q.get("futurePercentChange")

        results[ref.get("product", sym)] = {
            "symbol":        sym,                    # e.g. /ESM26
            "description":   ref.get("description"),
            "last":          last,
            "bid":           q.get("bidPrice"),
            "ask":           q.get("askPrice"),
            "mark":          q.get("mark"),
            "open":          q.get("openPrice"),
            "high":          q.get("highPrice"),
            "low":           q.get("lowPrice"),
            "prev_settle":   prev_close,
            "net_change":    net_change,
            "change_pct":    round(pct_chg, 4) if pct_chg else None,
            "volume":        q.get("totalVolume"),
            "open_interest": q.get("openInterest"),
            "tick_size":     q.get("tick"),
            "multiplier":    ref.get("futureMultiplier"),  # $ per point
            "expiry_ts":     ref.get("futureExpirationDate"),
            "realtime":      payload.get("realtime", False),
        }

    invalid = data.get("errors", {}).get("invalidSymbols", [])
    return {
        "futures":         results,
        "invalid_symbols": invalid,
        "as_of":           datetime.utcnow().isoformat(),
    }


def get_quotes(symbols: list[str]) -> dict:
    """Fetch real-time quotes for a list of symbols (stocks or option symbols)."""
    client = _get_client()

    resp = client.get_quotes(symbols)
    resp.raise_for_status()
    data = resp.json()

    result = {}
    for sym, q in data.items():
        quote = q.get("quote", q)
        result[sym] = {
            "last":       quote.get("lastPrice"),
            "bid":        quote.get("bidPrice"),
            "ask":        quote.get("askPrice"),
            "volume":     quote.get("totalVolume"),
            "change":     quote.get("netChange"),
            "change_pct": quote.get("netPercentChangeInDouble"),
            "mark":       quote.get("mark"),
        }

    return {"quotes": result, "as_of": datetime.utcnow().isoformat()}


def get_options_chain(
    symbol:          str,
    expiration_date: Optional[str] = None,   # YYYY-MM-DD; None = nearest expiry
    option_type:     str = "ALL",             # ALL, CALL, PUT
    strike_count:    int = 10,                # wings around ATM
    include_quotes:  bool = True,
) -> dict:
    """
    Fetch the full options chain for an underlying symbol.

    Returns strikes with bid/ask, delta, gamma, theta, vega, IV, OI, volume.
    """
    client = _get_client()

    # Map option_type string to enum; fall back to None (= ALL)
    ct_enum = getattr(client.Options.ContractType, option_type, None)

    kwargs: dict = {
        "symbol":                   symbol,
        "contract_type":            ct_enum,
        "strike_count":             strike_count,
        "include_underlying_quote": True,
        "strategy":                 client.Options.Strategy.SINGLE,
    }

    if expiration_date:
        exp = date.fromisoformat(expiration_date)
        kwargs["from_date"] = exp
        kwargs["to_date"]   = exp

    resp = client.get_option_chain(**kwargs)
    resp.raise_for_status()
    chain = resp.json()

    # Flatten for readability
    calls = _flatten_strikes(chain.get("callExpDateMap", {}), "CALL")
    puts  = _flatten_strikes(chain.get("putExpDateMap",  {}), "PUT")

    underlying = chain.get("underlying", {})

    return {
        "symbol":             symbol,
        "underlying_price":   underlying.get("last") or underlying.get("mark"),
        "calls":              calls,
        "puts":               puts,
        "total_options":      len(calls) + len(puts),
        "as_of":              datetime.utcnow().isoformat(),
    }


def _flatten_strikes(exp_map: dict, side: str) -> list[dict]:
    rows = []
    for exp_date, strikes in exp_map.items():
        # exp_date like "2025-05-16:7" (date:daysToExpiry)
        parts = exp_date.split(":")
        expiry  = parts[0]
        dte     = int(parts[1]) if len(parts) > 1 else None

        for strike_str, contracts in strikes.items():
            for contract in contracts:
                rows.append({
                    "side":           side,
                    "expiry":         expiry,
                    "dte":            dte,
                    "strike":         float(strike_str),
                    "symbol":         contract.get("symbol"),
                    "description":    contract.get("description"),
                    "bid":            contract.get("bid"),
                    "ask":            contract.get("ask"),
                    "mark":           contract.get("mark"),
                    "last":           contract.get("last"),
                    "volume":         contract.get("totalVolume"),
                    "open_interest":  contract.get("openInterest"),
                    "iv":             contract.get("volatility"),
                    "delta":          contract.get("delta"),
                    "gamma":          contract.get("gamma"),
                    "theta":          contract.get("theta"),
                    "vega":           contract.get("vega"),
                    "in_the_money":   contract.get("inTheMoney", False),
                })
    return rows


# ── Orders ────────────────────────────────────────────────────────────────────

def get_order_history(days_back: int = 30) -> dict:
    """Get recent order history for all accounts."""
    from datetime import timedelta

    client = _get_client()
    resp   = client.get_account_numbers()
    resp.raise_for_status()
    accounts = resp.json()

    all_orders = []
    now  = datetime.utcnow()
    from_dt = now - timedelta(days=days_back)

    for acct in accounts:
        hash_val = acct.get("hashValue")
        o_resp   = client.get_orders_for_account(
            hash_val,
            from_entered_datetime = from_dt,
            to_entered_datetime   = now,
        )
        o_resp.raise_for_status()
        orders = o_resp.json()

        for o in orders:
            legs = o.get("orderLegCollection", [])
            all_orders.append({
                "order_id":    o.get("orderId"),
                "status":      o.get("status"),
                "order_type":  o.get("orderType"),
                "price":       o.get("price"),
                "quantity":    o.get("quantity"),
                "filled_qty":  o.get("filledQuantity"),
                "entered_time": o.get("enteredTime"),
                "close_time":   o.get("closeTime"),
                "legs": [
                    {
                        "instruction": leg.get("instruction"),
                        "symbol":      leg.get("instrument", {}).get("symbol"),
                        "asset_type":  leg.get("instrument", {}).get("assetType"),
                        "quantity":    leg.get("quantity"),
                    }
                    for leg in legs
                ],
            })

    return {"orders": all_orders, "count": len(all_orders)}


def cancel_order(order_id: str) -> dict:
    """Cancel a specific open order by order ID."""
    client = _get_client()

    resp = client.get_account_numbers()
    resp.raise_for_status()
    accounts = resp.json()

    for acct in accounts:
        hash_val = acct.get("hashValue")
        try:
            c_resp = client.cancel_order(order_id, hash_val)
            if c_resp.status_code in (200, 204):
                return {"success": True, "order_id": order_id, "message": "Order cancelled"}
        except Exception:
            continue

    return {"success": False, "order_id": order_id, "message": "Order not found or already filled"}


def place_options_order(
    account_hash:   str,
    symbol:         str,       # full OCC symbol e.g. "AAPL  250516C00200000"
    instruction:    str,       # BUY_TO_OPEN, SELL_TO_OPEN, BUY_TO_CLOSE, SELL_TO_CLOSE
    quantity:       int,       # number of contracts
    order_type:     str = "LIMIT",
    limit_price:    Optional[float] = None,
) -> dict:
    """
    Place a single-leg options order.

    instruction must be one of:
      BUY_TO_OPEN  — entering a long position
      SELL_TO_OPEN — entering a short position (selling options, requires margin)
      BUY_TO_CLOSE — closing a short position
      SELL_TO_CLOSE — closing a long position (taking profit)

    For LIMIT orders, limit_price is required.
    For MARKET orders, limit_price is ignored.

    Returns order details on success.
    """
    from schwab.orders.options import (
        option_buy_to_open_limit,
        option_buy_to_open_market,
        option_sell_to_close_limit,
        option_sell_to_close_market,
        option_sell_to_open_limit,
        option_buy_to_close_limit,
    )

    instruction = instruction.upper()

    if order_type.upper() == "MARKET":
        if instruction == "BUY_TO_OPEN":
            order = option_buy_to_open_market(symbol, quantity)
        elif instruction == "SELL_TO_CLOSE":
            order = option_sell_to_close_market(symbol, quantity)
        else:
            return {
                "success": False,
                "message": f"MARKET orders not supported for {instruction} — use LIMIT",
            }
    else:
        # LIMIT
        if limit_price is None:
            return {"success": False, "message": "limit_price required for LIMIT orders"}

        if instruction == "BUY_TO_OPEN":
            order = option_buy_to_open_limit(symbol, quantity, limit_price)
        elif instruction == "SELL_TO_CLOSE":
            order = option_sell_to_close_limit(symbol, quantity, limit_price)
        elif instruction == "SELL_TO_OPEN":
            order = option_sell_to_open_limit(symbol, quantity, limit_price)
        elif instruction == "BUY_TO_CLOSE":
            order = option_buy_to_close_limit(symbol, quantity, limit_price)
        else:
            return {
                "success": False,
                "message": f"Unknown instruction: {instruction}",
            }

    client = _get_client()
    resp   = client.place_order(account_hash, order)

    # Success = 201 Created; Schwab returns the order location in headers
    if resp.status_code == 201:
        location  = resp.headers.get("Location", "")
        order_id  = location.split("/")[-1] if location else "unknown"
        return {
            "success":   True,
            "order_id":  order_id,
            "symbol":    symbol,
            "instruction": instruction,
            "quantity":  quantity,
            "price":     limit_price,
            "message":   "Order placed successfully",
        }
    else:
        return {
            "success":  False,
            "status":   resp.status_code,
            "message":  resp.text,
        }
