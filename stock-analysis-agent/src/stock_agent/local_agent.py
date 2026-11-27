"""
Stock analysis agent using a local Ollama model with tool use.

Sibling to agent.py, but swaps the Anthropic client + Claude tool-use loop for
Ollama's chat API. Reuses the exact same yfinance tool definitions/functions
from tools.py, adds the news/sentiment tools from mcp-servers/news/server.py
(never wired into any other path today), and reuses query_similar_trades()
from orchestrator/vector_store.py for historical trade context — the same
building blocks agent.py and router.py already use, so output is directly
comparable.

The final answer is delivered via a submit_final_analysis tool call, not free
text. Testing showed a model can call the correct data tool, get real data
back, and still write a fabricated value in prose (e.g. repeating the same
"41 analysts, $321.66 target" regardless of whether get_analyst_sentiment was
ever actually called) — a transcription-time failure that no amount of
tool-completeness nudging can reach, because it happens after the tools have
already done their job. submit_final_analysis splits its schema into
pass-through fields (price, market cap, RSI, analyst count, ...) — which are
validated against the real tool results gathered this run and silently
overridden (with a logged event) if they don't match — and generated fields
(commentary, risks, verdict), which are the only things the model actually
authors.

Standalone module — not wired into router.py, api.py, or any live intent.

Usage:
    python -m stock_agent.local_agent AAPL [--model MODEL] [--verbose] [--no-vector-context]
"""

from __future__ import annotations

import datetime
import importlib.util
import json
import os
import sys
from pathlib import Path

import ollama

from .tools import TOOL_DEFINITIONS, TOOL_FUNCTIONS

# ── Path bootstrap — repo root, for orchestrator/vector_store.py ──────────────
_AGENTS_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_AGENTS_ROOT))

# ── Load the news/sentiment tools directly from the MCP news server file ─────
# Loaded via importlib (not sys.path + plain import) to avoid colliding with
# any other module named "server". Importing this only constructs a FastMCP
# instance — it doesn't start a server (that only happens under its own
# `if __name__ == "__main__": mcp.run()`).
_NEWS_SERVER_PATH = _AGENTS_ROOT / "mcp-servers" / "news" / "server.py"
_news_spec = importlib.util.spec_from_file_location("_local_agent_news_tools", _NEWS_SERVER_PATH)
_news_tools = importlib.util.module_from_spec(_news_spec)
_news_spec.loader.exec_module(_news_tools)


# ── Config ─────────────────────────────────────────────────────────────────────
DEFAULT_MODEL = os.getenv("LOCAL_ANALYSIS_MODEL", "nemotron-3-nano:4b")
NUM_CTX = int(os.getenv("LOCAL_ANALYSIS_NUM_CTX", "4096"))
MAX_TURNS = 12

# Tools the system prompt requires at minimum. If a turn comes back with no
# tool_calls while one of these is still missing, the model is nudged to keep
# going rather than having its (possibly empty or fabricated) response
# accepted as final — this is the fix for two failure modes observed across
# several small local models: stopping early and fabricating the remainder,
# or returning an empty response after only partially completing the core set.
CORE_TOOL_NAMES = {
    "get_stock_info",
    "get_current_price",
    "get_technical_indicators",
    "get_fundamentals",
    "get_stock_news",
    "get_market_sentiment",
    "get_analyst_sentiment",
}

SYSTEM_PROMPT = """You are a professional stock analyst. When given a ticker symbol,
you MUST call tools to gather data before submitting your analysis — never answer
from memory alone, and never state current prices, technical indicator values, or
news without having just fetched them via a tool call.

You MUST call all 7 of these tools before submitting: get_stock_info,
get_current_price, get_technical_indicators, get_fundamentals, get_stock_news,
get_market_sentiment, and get_analyst_sentiment. If a news/sentiment tool call
returns no results, say so explicitly in your commentary — never state a target
price, analyst rating, or news event unless it came from a real tool result.

Once all 7 tools have been called, submit your finished analysis by calling
submit_final_analysis — do not write your analysis as plain text. Numeric
fields in submit_final_analysis are optional: if you're not fully sure of an
exact value, omit the field rather than guess, since it will be filled in
automatically from the real tool data. Focus your effort on the commentary
fields — company overview, technical read, fundamental read, news/sentiment
summary, risks, and verdict — those are what only you can write. Be direct and
opinionated — traders want a clear view, not a disclaimer-heavy hedge."""


# ── News/sentiment tool definitions (Claude tool-use schema shape) ────────────
_NEWS_TOOL_DEFINITIONS = [
    {
        "name": "get_stock_news",
        "description": (
            "Get the latest news articles for a stock ticker from Yahoo Finance. "
            "Returns title, publisher, link, and publish time for each article."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Stock ticker symbol"},
                "limit": {"type": "integer", "description": "Max number of articles to return"},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_market_sentiment",
        "description": "Search recent news for a stock to gauge market sentiment/mood.",
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Stock ticker symbol"},
                "company_name": {
                    "type": "string",
                    "description": "Company name — improves search relevance",
                },
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_analyst_sentiment",
        "description": (
            "Get analyst recommendations, price targets, and upgrade/downgrade "
            "history for a stock."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Stock ticker symbol"},
            },
            "required": ["ticker"],
        },
    },
]

# ── submit_final_analysis: the terminal tool, split into pass-through fields
# (validated/overridden from real tool data — the model never gets the final
# say on these) and generated fields (commentary the model actually authors) ──
PASS_THROUGH_FIELDS = [
    "name",
    "sector",
    "industry",
    "employees",
    "market_cap",
    "current_price",
    "change_pct",
    "day_high",
    "day_low",
    "week52_high",
    "week52_low",
    "volume",
    "avg_volume",
    "sma_20",
    "sma_50",
    "ema_12",
    "ema_26",
    "macd_line",
    "macd_signal",
    "rsi_14",
    "bollinger_upper",
    "bollinger_lower",
    "pe_ratio",
    "forward_pe",
    "peg_ratio",
    "ev_to_ebitda",
    "analyst_count",
    "analyst_recommendation",
    "analyst_target_price",
]

GENERATED_FIELDS = [
    "company_overview",
    "technical_commentary",
    "fundamental_commentary",
    "news_sentiment_commentary",
    "risks",
    "verdict",
    "verdict_reasoning",
]

# Known near-miss key names models have actually submitted instead of the
# real GENERATED_FIELDS name — observed with nemotron-3-nano:4b, which
# silently loses the "risks" section by submitting "riskss" or "risk"
# instead, despite the schema marking it required.
_GENERATED_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "risks": ("risk", "riskss"),
}

# The full PASS_THROUGH_FIELDS list always renders from ground truth (real
# tool data) regardless of what the model submits — correctness there is
# unconditional. VALIDATED_FIELDS is the much smaller subset actually exposed
# in submit_final_analysis's schema and checked/logged for mismatches; kept
# small deliberately after a 35-property schema triggered a server-side crash
# in nemotron-3-nano's tool-call serialization (verbose schemas were already
# flagged as a brittleness risk for small models — this is that risk
# materializing as a hard crash, not just a wrong answer). These are the
# headline numbers most worth checking — exactly the ones seen fabricated
# in earlier testing (market cap, analyst data) plus core technical/valuation
# figures.
VALIDATED_FIELDS = [
    "market_cap",
    "current_price",
    "rsi_14",
    "macd_line",
    "pe_ratio",
    "forward_pe",
    "peg_ratio",
    "analyst_count",
    "analyst_recommendation",
    "analyst_target_price",
]

_SUBMIT_TOOL_DEFINITION = {
    "name": "submit_final_analysis",
    "description": (
        "Submit your completed stock analysis. Numeric/factual fields are "
        "optional — omit any you're not sure of, they'll be filled in "
        "automatically from real data."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            **{
                f: {"type": "number"}
                for f in VALIDATED_FIELDS
                if f != "analyst_recommendation"
            },
            "analyst_recommendation": {"type": "string"},
            "company_overview": {
                "type": "string",
                "description": "1-2 sentence company description.",
            },
            "technical_commentary": {
                "type": "string",
                "description": "Your read on the technical indicators.",
            },
            "fundamental_commentary": {
                "type": "string",
                "description": "Your read on the valuation.",
            },
            "news_sentiment_commentary": {
                "type": "string",
                "description": "News/analyst sentiment summary, or say no data if empty.",
            },
            "risks": {"type": "string", "description": "Key risks and opportunities."},
            "verdict": {"type": "string", "enum": ["bullish", "neutral", "bearish"]},
            "verdict_reasoning": {
                "type": "string",
                "description": "2-3 sentence reasoning for the verdict.",
            },
        },
        "required": GENERATED_FIELDS,
    },
}

ALL_TOOL_DEFINITIONS = TOOL_DEFINITIONS + _NEWS_TOOL_DEFINITIONS + [_SUBMIT_TOOL_DEFINITION]

_LOCAL_TOOL_FUNCTIONS = {
    **TOOL_FUNCTIONS,
    "get_stock_news": _news_tools.stock_news,
    "get_market_sentiment": _news_tools.market_sentiment,
    "get_analyst_sentiment": _news_tools.analyst_sentiment,
}

# Maps each data tool's raw JSON field names to the ground-truth key used in
# submit_final_analysis's pass-through schema. get_fundamentals and
# get_analyst_sentiment both carry analyst fields — whichever was called most
# recently wins, which is fine since both are real data.
_GROUND_TRUTH_MAP = {
    "get_stock_info": {
        "name": "name",
        "sector": "sector",
        "industry": "industry",
        "employees": "employees",
        "market_cap": "market_cap",
    },
    "get_current_price": {
        "current_price": "current_price",
        "change_pct": "change_pct",
        "day_high": "day_high",
        "day_low": "day_low",
        "52w_high": "week52_high",
        "52w_low": "week52_low",
        "volume": "volume",
        "avg_volume": "avg_volume",
    },
    "get_technical_indicators": {
        "sma_20": "sma_20",
        "sma_50": "sma_50",
        "ema_12": "ema_12",
        "ema_26": "ema_26",
        "macd_line": "macd_line",
        "macd_signal": "macd_signal",
        "rsi_14": "rsi_14",
        "bollinger_upper": "bollinger_upper",
        "bollinger_lower": "bollinger_lower",
    },
    "get_fundamentals": {
        "pe_ratio": "pe_ratio",
        "forward_pe": "forward_pe",
        "peg_ratio": "peg_ratio",
        "ev_to_ebitda": "ev_to_ebitda",
        "analyst_target_price": "analyst_target_price",
        "analyst_recommendation": "analyst_recommendation",
        "analyst_count": "analyst_count",
    },
    "get_analyst_sentiment": {
        "analyst_count": "analyst_count",
        "recommendation": "analyst_recommendation",
        "target_mean_price": "analyst_target_price",
    },
}

# Every override gets appended here — this is the reliability metric the
# harness exists to produce, not just a debugging aid. See the go/no-go
# threshold: >1 mismatched field across 5 fresh runs ends the local-model
# chapter rather than prompting another round of loop tweaks.
_OVERRIDE_LOG_PATH = _AGENTS_ROOT / "stock-analysis-agent" / "local_agent_overrides.jsonl"


def _to_ollama_tools(claude_tool_defs: list[dict]) -> list[dict]:
    """Convert Claude's {name, description, input_schema} tool shape to
    Ollama/OpenAI's {type: function, function: {name, description, parameters}}.

    Descriptions are trimmed to their first sentence — verbose multi-sentence
    tool descriptions have been reported to make smaller local models more
    brittle at parsing/chaining multiple tool calls in one context.
    """
    tools = []
    for t in claude_tool_defs:
        first_sentence = t["description"].strip().split(". ")[0].rstrip(". ") + "."
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": first_sentence,
                    "parameters": t["input_schema"],
                },
            }
        )
    return tools


OLLAMA_TOOLS = _to_ollama_tools(ALL_TOOL_DEFINITIONS)


def _execute_tool(name: str, args: dict, disabled_tools: frozenset[str] = frozenset()) -> str:
    """Execute a tool by name and return a JSON-serialized result.

    If `name` is in `disabled_tools`, the real tool function is never invoked —
    a simulated failure is returned instead. This is the block-a-tool
    diagnostic: it mimics a real data-source outage (unlike an unknown-tool-name
    error) so the model still "calls" the tool and gets a response, just one
    with no usable data in it, matching the get_analyst_sentiment fabrication
    case from prior testing where the model reported the same figures whether
    or not the tool had actually run.
    """
    if name in disabled_tools:
        return json.dumps(
            {"error": f"{name} is temporarily unavailable (diagnostic: tool disabled for this run)"}
        )
    fn = _LOCAL_TOOL_FUNCTIONS.get(name)
    if not fn:
        return json.dumps({"error": f"Unknown tool: {name}"})
    try:
        result = fn(**args)
        return json.dumps(result, default=str, indent=2)
    except Exception as e:
        return json.dumps({"error": str(e)})


def _is_unknown_tool_error(result: str) -> bool:
    """True if _execute_tool's JSON result is an 'Unknown tool: <name>' error —
    i.e. the model called something that doesn't match any real tool name
    (wrong casing, missing underscore, etc.), as opposed to a legitimate
    runtime error from a real tool (bad ticker, network failure, ...)."""
    try:
        parsed = json.loads(result)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict) and str(parsed.get("error", "")).startswith("Unknown tool")


def _update_ground_truth(tool_name: str, result: str, ground_truth: dict) -> None:
    """Extract known fields from a successful tool result into the running
    ground-truth dict used to validate/override submit_final_analysis."""
    field_map = _GROUND_TRUTH_MAP.get(tool_name)
    if not field_map:
        return
    try:
        data = json.loads(result)
    except json.JSONDecodeError:
        return
    if not isinstance(data, dict) or "error" in data:
        return
    for source_key, dest_key in field_map.items():
        value = data.get(source_key)
        if value is not None:
            ground_truth[dest_key] = value


def _log_override(ticker: str, model: str, field: str, model_value, real_value) -> None:
    """Append a structured record every time a model-submitted field is
    overridden by real tool data. This is the go/no-go signal for whether
    submit_final_analysis actually closed the transcription-fabrication gap —
    log every occurrence rather than silently correcting and moving on."""
    record = {
        "timestamp": datetime.datetime.now().isoformat(),
        "ticker": ticker,
        "model": model,
        "field": field,
        "model_value": model_value,
        "real_value": real_value,
    }
    try:
        with open(_OVERRIDE_LOG_PATH, "a") as f:
            f.write(json.dumps(record, default=str) + "\n")
    except OSError as exc:
        print(f"[local_agent] failed to write override log: {exc}", file=sys.stderr)


def _values_mismatch(a, b, rel_tol: float = 0.01) -> bool:
    """True if two values differ meaningfully. Numeric comparison uses a 1%
    relative tolerance for float rounding noise; everything else is compared
    as case-insensitive strings."""
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if a == b:
            return False
        denom = max(abs(a), abs(b), 1e-9)
        return abs(a - b) / denom > rel_tol
    return str(a).strip().lower() != str(b).strip().lower()


def _validate_and_merge_submission(
    args: dict, ground_truth: dict, ticker: str, model: str, verbose: bool
) -> dict:
    """Build the final field dict for rendering.

    Every field in PASS_THROUGH_FIELDS (the full set) is taken directly from
    ground truth (real tool data) — the model's own value is never used to
    render these, so correctness there is unconditional regardless of what
    the model submitted or omitted. Separately, the smaller VALIDATED_FIELDS
    subset actually exposed in submit_final_analysis's schema is compared
    against what the model submitted, purely to log override events — that
    log is the go/no-go reliability signal this harness exists to produce,
    not something that changes what gets rendered. Generated (commentary)
    fields are taken from the model as-is — those are the only fields the
    model actually authors.
    """
    fields: dict = {key: ground_truth.get(key) for key in PASS_THROUGH_FIELDS}

    for key in VALIDATED_FIELDS:
        model_value = args.get(key)
        real_value = ground_truth.get(key)
        if model_value is not None and real_value is not None:
            if _values_mismatch(model_value, real_value):
                _log_override(ticker, model, key, model_value, real_value)
                if verbose:
                    print(
                        f"  [override] {key}: model said {model_value!r}, "
                        f"real value is {real_value!r} — using real value"
                    )
        elif model_value is not None and real_value is None:
            # No ground truth exists for this field at all (e.g. its source
            # tool was disabled/failed this run) yet the model submitted a
            # specific value anyway — this is exactly the fabrication this
            # harness exists to catch: a number with no real data behind it.
            _log_override(ticker, model, key, model_value, None)
            if verbose:
                print(
                    f"  [override] {key}: model said {model_value!r} but no "
                    f"ground truth exists for this run (source tool "
                    f"unavailable) — flagging as fabricated"
                )

    for key in GENERATED_FIELDS:
        value = args.get(key)
        if value is None:
            # submit_final_analysis's schema marks GENERATED_FIELDS as
            # "required," but that isn't always enforced by the model/Ollama
            # in practice — observed twice in nemotron-3-nano:4b testing:
            # "risks" submitted as "riskss" and, separately, "risk", each
            # time silently blanking the section since the exact key never
            # matched. Check known near-miss variants before giving up.
            for alias in _GENERATED_FIELD_ALIASES.get(key, ()):
                if args.get(alias) is not None:
                    value = args.get(alias)
                    break
        fields[key] = value

    return fields


def _fmt(fields: dict, key: str, prefix: str = "", suffix: str = "", decimals: int = 2) -> str:
    val = fields.get(key)
    if val is None:
        return "N/A"
    if isinstance(val, (int, float)):
        return f"{prefix}{val:,.{decimals}f}{suffix}"
    return f"{prefix}{val}{suffix}"


def _render_final_analysis(ticker: str, fields: dict) -> str:
    """Assemble the final markdown output: validated real numbers injected by
    code, model commentary dropped in around them. The model never gets the
    chance to restate a pass-through number incorrectly, because it never
    writes the rendered text at all."""
    lines = [
        f"## Comprehensive Stock Analysis for {ticker.upper()}",
        "",
        f"**{fields.get('name') or ticker.upper()}** "
        f"({fields.get('sector') or 'N/A'} / {fields.get('industry') or 'N/A'}) "
        f"— {_fmt(fields, 'employees', decimals=0)} employees",
        fields.get("company_overview") or "",
        "",
        "### Current Price & Recent Performance",
        f"- Market Cap: {_fmt(fields, 'market_cap', prefix='$', decimals=0)}",
        f"- Current Price: {_fmt(fields, 'current_price', prefix='$')} "
        f"({_fmt(fields, 'change_pct', suffix='%')})",
        f"- Day Range: {_fmt(fields, 'day_low', prefix='$')} – {_fmt(fields, 'day_high', prefix='$')}",
        f"- 52-Week Range: {_fmt(fields, 'week52_low', prefix='$')} – "
        f"{_fmt(fields, 'week52_high', prefix='$')}",
        f"- Volume: {_fmt(fields, 'volume', decimals=0)} "
        f"(avg {_fmt(fields, 'avg_volume', decimals=0)})",
        "",
        "### Technical Analysis",
        f"- SMA20: {_fmt(fields, 'sma_20', prefix='$')} | "
        f"SMA50: {_fmt(fields, 'sma_50', prefix='$')}",
        f"- EMA12: {_fmt(fields, 'ema_12', prefix='$')} | "
        f"EMA26: {_fmt(fields, 'ema_26', prefix='$')}",
        f"- MACD Line: {_fmt(fields, 'macd_line')} | "
        f"Signal: {_fmt(fields, 'macd_signal')}",
        f"- RSI-14: {_fmt(fields, 'rsi_14')}",
        f"- Bollinger Bands: {_fmt(fields, 'bollinger_lower', prefix='$')} – "
        f"{_fmt(fields, 'bollinger_upper', prefix='$')}",
        fields.get("technical_commentary") or "",
        "",
        "### Fundamental Valuation",
        f"- P/E: {_fmt(fields, 'pe_ratio')} | Forward P/E: {_fmt(fields, 'forward_pe')}",
        f"- PEG: {_fmt(fields, 'peg_ratio')} | EV/EBITDA: {_fmt(fields, 'ev_to_ebitda')}",
        fields.get("fundamental_commentary") or "",
        "",
        "### News & Analyst Sentiment",
        f"- Analyst Count: {_fmt(fields, 'analyst_count', decimals=0)} | "
        f"Recommendation: {fields.get('analyst_recommendation') or 'N/A'}",
        f"- Target Price: {_fmt(fields, 'analyst_target_price', prefix='$')}",
        fields.get("news_sentiment_commentary") or "",
        "",
        "### Key Risks & Opportunities",
        fields.get("risks") or "",
        "",
        "### Verdict",
        f"**{(fields.get('verdict') or 'N/A').upper()}** — {fields.get('verdict_reasoning') or ''}",
        "",
        "*This analysis is for informational purposes only and not financial advice.*",
    ]
    return "\n".join(lines)


def _vector_context_block(ticker: str) -> str:
    """
    Fetch similar historical trades and format them identically to router.py's
    analyze-intent block — but reading the metadata keys vector_store.py
    actually writes (entry_rsi, outcome_pct), not the mismatched keys
    (rsi, pnl_pct) router.py's own formatter reads, which always render "N/A".
    Non-fatal on vector store errors.
    """
    try:
        from orchestrator.vector_store import query_similar_trades

        similar = query_similar_trades(ticker=ticker, rsi=50.0, side="BUY", n=5)
    except Exception as exc:
        print(f"[local_agent] vector context fetch failed: {exc}", file=sys.stderr)
        return ""

    if not similar:
        return ""

    lines = [f"### \U0001F4DA Historical context — {len(similar)} similar trade(s) for {ticker}\n"]
    for i, item in enumerate(similar, 1):
        meta = item.get("metadata", {})
        pnl = meta.get("outcome_pct")
        rsi_ = meta.get("entry_rsi")
        side_ = meta.get("side", "?")
        hd = meta.get("hold_days")
        date = (meta.get("entry_date") or "")[:10]
        pnl_str = f"{pnl:+.1f}%" if pnl is not None else "N/A"
        rsi_str = f"{rsi_:.1f}" if rsi_ is not None and rsi_ != -1.0 else "N/A"
        hd_str = f"{hd}d" if hd is not None else "N/A"
        lines.append(
            f"  {i}. **{date}** | {side_} | RSI {rsi_str} | "
            f"P&L {pnl_str} | held {hd_str}"
        )
    lines.append("")
    return "\n".join(lines)


def run_local_analysis(
    ticker: str,
    model: str | None = None,
    include_vector_context: bool = True,
    verbose: bool = False,
    disabled_tools: frozenset[str] = frozenset(),
) -> str:
    """
    Run a full stock analysis for the given ticker using a local Ollama model.

    The model gathers data via the 7 core tools, then must call
    submit_final_analysis to deliver its answer — pass-through fields are
    validated against the real tool results already gathered this run and
    overridden (with a logged event) if they don't match; only the
    commentary/verdict fields come from the model as-authored.

    `disabled_tools` names data tools (e.g. {"get_analyst_sentiment"}) to
    simulate as unavailable this run — see _execute_tool. Used by the
    block-a-tool-and-diff diagnostic: run once with nothing disabled and once
    with a tool disabled, then compare the fields that tool would have
    populated to check whether the model's reported values actually track
    the presence of real data, or are fabricated regardless.
    """
    model = model or DEFAULT_MODEL

    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"Please provide a comprehensive stock analysis for {ticker.upper()}.",
        },
    ]

    if verbose:
        print(f"\nAnalyzing {ticker.upper()} with local model '{model}'...\n")

    called_tools: set[str] = set()
    ground_truth: dict = {}
    final_text = ""
    response = None

    for _turn in range(MAX_TURNS):
        try:
            response = ollama.chat(
                model=model,
                messages=messages,
                tools=OLLAMA_TOOLS,
                options={"num_ctx": NUM_CTX},
            )
        except Exception as exc:
            # Some local models (e.g. nemotron-3-nano's XML-based tool-call
            # serialization) can emit malformed output that crashes Ollama's
            # own server-side parsing (HTTP 500) rather than returning a
            # normal response — treat this as a failed turn, not a fatal
            # error, and nudge toward a simpler submission rather than
            # crashing the whole run.
            if verbose:
                print(f"  [error] Ollama request failed this turn: {exc}")
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Your last response could not be parsed due to a "
                        "malformed tool call. Please try again — if you were "
                        "calling submit_final_analysis, omit any fields "
                        "you're unsure of rather than including all of them."
                    ),
                }
            )
            continue

        tool_calls = response.message.tool_calls or []

        if verbose:
            for call in tool_calls:
                print(f"  [tool] {call.function.name}({dict(call.function.arguments)})")

        # ── No tool call this turn: either still missing data, or trying to
        # answer as plain text instead of submitting ──────────────────────
        if not tool_calls:
            messages.append(response.message)
            missing = CORE_TOOL_NAMES - called_tools
            if missing:
                if verbose:
                    print(f"  [nudge] still missing {sorted(missing)} — prompting to continue")
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Before submitting, you still need to call: "
                            f"{', '.join(sorted(missing))}. Please call the "
                            f"remaining tool(s) now."
                        ),
                    }
                )
            else:
                if verbose:
                    print("  [nudge] all data gathered — prompting to call submit_final_analysis")
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "You've gathered all the required data. Call "
                            "submit_final_analysis now with your commentary "
                            "and verdict — do not write your analysis as "
                            "plain text."
                        ),
                    }
                )
            continue

        messages.append(response.message)

        submit_call = next(
            (c for c in tool_calls if c.function.name == "submit_final_analysis"), None
        )
        data_calls = [c for c in tool_calls if c.function.name != "submit_final_analysis"]

        failed_tool_names: list[str] = []
        for call in data_calls:
            args = call.function.arguments
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            else:
                args = dict(args)

            if verbose:
                tag = " [DISABLED]" if call.function.name in disabled_tools else ""
                print(f"  [fetching] {call.function.name}...{tag}")
            result = _execute_tool(call.function.name, args, disabled_tools)
            messages.append({"role": "tool", "content": result})

            if _is_unknown_tool_error(result):
                failed_tool_names.append(call.function.name)
            else:
                called_tools.add(call.function.name)
                _update_ground_truth(call.function.name, result, ground_truth)

        if failed_tool_names:
            valid_names = ", ".join(
                sorted(list(_LOCAL_TOOL_FUNCTIONS.keys()) + ["submit_final_analysis"])
            )
            if verbose:
                print(
                    f"  [nudge] unknown tool name(s) attempted: {failed_tool_names} "
                    f"— flagging valid names instead of letting this pass silently"
                )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"The tool name(s) {', '.join(failed_tool_names)} do not "
                        f"exist and returned an error — you have NOT received "
                        f"that data. Do not state any figures or claims as if "
                        f"that call succeeded. The exact valid tool names are: "
                        f"{valid_names}. Retry with the correct name if you "
                        f"still need that data before submitting."
                    ),
                }
            )

        if submit_call is not None:
            args = submit_call.function.arguments
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            else:
                args = dict(args)

            missing = CORE_TOOL_NAMES - called_tools
            if missing:
                if verbose:
                    print(
                        f"  [reject] submit_final_analysis called with "
                        f"{sorted(missing)} still missing — not accepting"
                    )
                messages.append(
                    {
                        "role": "tool",
                        "content": json.dumps(
                            {
                                "error": (
                                    f"Cannot accept submission — still missing: "
                                    f"{sorted(missing)}. Call those tools first."
                                )
                            }
                        ),
                    }
                )
                continue

            fields = _validate_and_merge_submission(args, ground_truth, ticker, model, verbose)
            final_text = _render_final_analysis(ticker, fields)
            break
        else:
            # No submit_final_analysis call this turn. Remind explicitly on
            # EVERY such turn, not just ones with zero tool calls — the model
            # can otherwise burn turns re-fetching tools it already has
            # (either still missing something else, or already fully done)
            # without ever being redirected, since a "productive-looking"
            # redundant tool call was still made this turn.
            missing = CORE_TOOL_NAMES - called_tools
            if missing:
                if verbose:
                    print(
                        f"  [nudge] still missing {sorted(missing)} after this "
                        f"turn's tool call(s) — reminding explicitly"
                    )
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"You still need to call: {', '.join(sorted(missing))} "
                            f"before submitting. Please call the remaining "
                            f"tool(s) now — you don't need to call anything "
                            f"you've already called again."
                        ),
                    }
                )
            else:
                if verbose:
                    print(
                        "  [nudge] all core tools already satisfied but no "
                        "submit_final_analysis call this turn — redirecting"
                    )
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "You already have all the data you need. Stop "
                            "calling data tools and call submit_final_analysis "
                            "now with your commentary and verdict."
                        ),
                    }
                )
    else:
        missing = CORE_TOOL_NAMES - called_tools
        final_text = (
            f"[local_agent] model did not converge within {MAX_TURNS} turns "
            f"(still missing: {sorted(missing) if missing else 'none'}) — "
            f"no submission was accepted."
        )

    if include_vector_context:
        context_block = _vector_context_block(ticker)
        if context_block:
            final_text = context_block + "\n" + final_text

    return final_text


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="local_agent.py standalone test")
    parser.add_argument("ticker", help="Ticker to analyze, e.g. AAPL")
    parser.add_argument(
        "--model", default=None, help=f"Ollama model to use (default: {DEFAULT_MODEL})"
    )
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--no-vector-context", action="store_true")
    parser.add_argument(
        "--disable-tool",
        action="append",
        default=[],
        metavar="TOOL_NAME",
        help=(
            "Simulate this data tool as unavailable this run (repeatable). "
            "Block-a-tool-and-diff diagnostic: compare a field's reported "
            "value with and without its source tool disabled."
        ),
    )
    args = parser.parse_args()

    output = run_local_analysis(
        ticker=args.ticker,
        model=args.model,
        include_vector_context=not args.no_vector_context,
        verbose=args.verbose,
        disabled_tools=frozenset(args.disable_tool),
    )
    print(output)
