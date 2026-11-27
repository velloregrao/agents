# Lightweight Local Model Experiments — Summary

**Date:** 2026-07-31 to 2026-08-01
**Goal:** Evaluate whether a locally-run, open-source lightweight model (via Ollama)
can reliably replicate the tool-using stock analysis performed by
`stock-analysis-agent/src/stock_agent/agent.py::run_analysis()` (Claude Sonnet +
yfinance/news tools), as a free/offline alternative for research and signal
generation.

**Hardware, phase 1 (Sections 1–5):** MacBook Pro, Apple M1, **8GB unified
memory** — a hard constraint that ruled out several models on resource
grounds alone, independent of quality.

**Hardware, phase 2 (Section 6 on):** rented RTX 4090 (RunPod, 24GB VRAM,
~$0.75/hour) — used to test whether the phase-1 conclusion was model-bound
or hardware-bound. Short answer: hardware-bound. See Section 7 for the
resulting two-part conclusion.

---

## 1. Background: why "the managed agent" wasn't the right comparison target

Before testing local models, we validated the existing Anthropic Managed Agents
pipeline (`orchestrator/session_orchestrator.py`, `orchestrator/managed_agents.py`)
to confirm it was still functional after a period of disuse. Findings:

- The managed-agent session pipeline (`run_analysis_session`, `run_risk_session`,
  `run_trade_pipeline`) **works mechanically** — real round-trips to Anthropic's
  `sessions.create`/`messages.create` API succeed.
- **Critical finding:** the `stock-copilot-analysis` and `stock-copilot-risk`
  managed agents are registered with **`tools=None`** (`managed_agents.py`).
  They have **zero live market-data tool access** — confirmed empirically when
  an MSFT analysis explicitly stated it was reasoning from "knowledge available
  through early 2025" rather than fetching live data. They reason only from
  parametric knowledge + whatever vector-context text is stuffed into the prompt.
- This means the *correct* comparison target for a local model is
  **`agent.py`'s direct Claude tool-use loop** (used by the live `analyze`
  chat intent, which genuinely calls yfinance tools), not the managed-agent
  path, which has no tool grounding to replicate in the first place.

**Two other bugs surfaced during this validation pass** (noted for completeness,
not yet fixed — out of scope for the local-model work):
- `orchestrator/router.py`'s analyze-intent historical-context formatter reads
  metadata keys `rsi`/`pnl_pct`, but `vector_store.py` actually stores
  `entry_rsi`/`outcome_pct` — so that block always renders "N/A" in production
  today. (Fixed locally in the new module's own formatter, see below.)
- ChromaDB's client is not safe to call concurrently across
  `asyncio.to_thread()` in `run_parallel_watchlist_scan` — historical context
  silently fails to load for every ticker in a parallel scan (non-fatal, caught).
- Seeded vector-store trade records contain a `-1.0` sentinel for missing
  `entry_rsi`, which a managed-agent risk session correctly flagged as invalid
  data, causing an `ESCALATE` verdict instead of a real risk evaluation.
- `CLAUDE.md` documents `get_current_price` as an `alpaca_tools.py` function;
  it doesn't exist there — every `get_current_price` call in the codebase
  resolves to the yfinance-based version in `tools.py`. Alpaca is used
  exclusively for account/position/order management and paper-trade execution,
  never for price data.

---

## 2. Local agent architecture built for testing

New standalone module: `stock-analysis-agent/src/stock_agent/local_agent.py`
(not wired into `router.py`/`api.py` — zero risk to production).

- Runtime: **Ollama**, via the `ollama` Python client (added as an optional
  `[local]` dependency group in `pyproject.toml`).
- Reuses, unmodified: `TOOL_DEFINITIONS`/`TOOL_FUNCTIONS` from `tools.py` (5
  yfinance tools), plus 3 news/sentiment tools imported directly from
  `mcp-servers/news/server.py` (`stock_news`, `market_sentiment`,
  `analyst_sentiment`) — tools that exist in the codebase but were never wired
  into any other execution path.
- Reuses `orchestrator/vector_store.py::query_similar_trades()` for historical
  trade context, with the metadata-key bug above corrected in this module's
  own formatter.
- Tool-use loop mirrors `agent.py`'s shape: call model with tools → execute any
  tool calls → append results → repeat, capped at `MAX_TURNS = 6` to force a
  final answer rather than let a small model loop indefinitely.
- `num_ctx` explicitly set (4096, matching what Ollama itself auto-selected for
  the available 5.3GB of GPU-addressable memory on this machine) rather than
  left to per-model defaults.
- Ollama server tuned for the 8GB constraint:
  `OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_NUM_PARALLEL=1 OLLAMA_KV_CACHE_TYPE=q8_0 OLLAMA_FLASH_ATTENTION=1`.

**Test protocol used for each model:** (1) a trivial sanity-check prompt
("say hello in one sentence") to gauge basic instruction-following and
resource behavior; (2) if that passed, a full run of `run_local_analysis("AAPL", verbose=True)`,
checking whether the model actually invokes all 4 core tools
(`get_stock_info`, `get_current_price`, `get_technical_indicators`,
`get_fundamentals`) before producing a final answer, versus stopping early
and fabricating the rest.

---

## 3. Model-by-model results

### `qwen3:8b` — rejected on resource grounds, before functional testing
- Size: ~5.2GB weights.
- **Slowed the 8GB M1 to a crawl** just running a single sanity-check prompt.
  Never reached the tool-calling test — resource cost alone disqualified it.

### `qwen2.5:1.5b-instruct` — fast, but hallucinates after partial tool use
- Size: ~1GB. Ran fast, no system strain.
- Sanity check: clean, correct, single-shot ("Hello! How can I assist you today?").
- **AAPL tool-calling test: called only 2 of 8 tools** (`get_stock_info`,
  `get_current_price`, confirmed via real `[fetching]` log lines and a second
  HTTP round-trip), then **stopped calling tools entirely** and fabricated the
  rest of the analysis — specific SMA/EMA/MACD/RSI values, P/E/P/B/PEG/EV-EBITDA
  ratios, and a "Buy" analyst rating with a $328 price target — none of which
  came from any tool call (`get_technical_indicators`, `get_fundamentals`,
  and all 3 news/sentiment tools were never invoked).
- Secondary note: the real `get_stock_info` tool call returned an implausible
  market cap (~$45.37T) — a `tools.py`/yfinance data-quality question, separate
  from the model's hallucination.

### `SmolLM3-3B` (`hf.co/ggml-org/SmolLM3-3B-GGUF:Q4_K_M`) — rejected on the sanity check
- Size: ~1.9GB. Benchmarked (per external research) as outperforming
  Llama-3.2-3B and Qwen2.5-3B, Apache 2.0, fully open training details.
- **Failed the trivial sanity check**: asked to "say hello in one sentence,"
  it produced a long `<think>` block visibly second-guessing itself multiple
  times, then continued waffling in the visible answer before finally landing
  on "Hello!" — worse real-world instruction-following than the smaller
  `qwen2.5:1.5b-instruct` on the same prompt, despite better published
  benchmarks. Rejected before the tool-calling test on the reasoning that a
  model unreliable at this difficulty is a bad sign for a multi-step tool loop.

### `phi4-mini` — worst failure: entire interaction fabricated as text
- Size: ~2.5GB. Matches Llama 3.1 8B on MMLU; advertised native function-calling
  support (requires Ollama ≥0.5.13; this environment runs 0.32.5).
- Sanity check: clean, correct, single-shot — best of the four on this check.
- **AAPL tool-calling test: zero real tool calls executed.** Only one HTTP
  request was logged (no follow-up round-trips), and no `[tool]`/`[fetching]`
  lines appeared at all. The model instead **wrote out, as plain text, both a
  fake tool-call request array and a fake "tool result" JSON blob** — using a
  key-naming scheme (`stockInfo`, `companyName`, `marketCap`, `lastTradePrice`,
  `52WeekHigh`) that doesn't match our actual tool output shape at all (real
  tools return flat, snake_case dicts: `ticker`, `market_cap`, `current_price`,
  `52w_high`). This confirms the entire "analysis" was invented from the
  model's training-data patterns of what tool JSON typically looks like, never
  grounded in any real execution. Likely a template/integration mismatch
  between our request shape and Phi-4-mini's expected tool-call format, not
  purely a capability ceiling — but the practical result is the worst of the
  four: no genuine tool execution occurred at all, versus `qwen2.5:1.5b`'s
  partial (2-of-8) real execution.

### DeepSeek-R1-Distill — researched, not downloaded/tested
- Official Ollama registry builds of DeepSeek-R1-Distill **reject tool use
  outright** ("does not support tools" error) — a template/config gap in
  Ollama's own registry entries, despite DeepSeek adding function-calling to
  their own API in May 2025.
- Working tool support requires pulling an **unofficial, third-party
  community-patched variant** (e.g. `MFDoom/deepseek-r1-tool-calling`) rather
  than a vendor-maintained model — a step down in provenance versus the other
  models tried.
- Even where enabled, DeepSeek's own function-calling is documented as
  **unstable** — reports of looping tool calls or empty responses, i.e. the
  exact failure category this evaluation is trying to avoid, not a fix for it.
- The only size fitting the 8GB budget is a 1.5B distill — same size class as
  the already-failed `qwen2.5:1.5b-instruct`, with no strong reason to expect
  a different outcome. **Ruled out on research alone, without downloading.**

### `nemotron-3-nano:4b` — solved tool-orchestration, exposed a deeper bug
- Size: ~2.8GB. NVIDIA's agentic small model, explicitly marketed for building
  agents on constrained hardware. Sanity check: clean, correct, brief thinking
  trace, no rambling — best/tied-best of all models on this check.
- **First AAPL run (before loop hardening):** called 3 of 4 core tools for
  real (`get_stock_info`, `get_current_price`, `get_technical_indicators` —
  no fabrication, unlike every prior model), then the 4th turn returned **no
  tool call and no text content at all** — an empty final response, never
  reaching `get_fundamentals` or a written analysis.
- **Loop hardening added in response** (`local_agent.py`): (1) a nudge that
  fires when a turn has no tool call but a required tool is still missing,
  explicitly telling the model which tool(s) to call; (2) a second nudge for
  the empty-final-response case specifically — if all core tools are done but
  content is blank, prompt it to write the analysis instead of accepting
  silence; (3) detection of "Unknown tool" errors (the model called
  `get_StockInfo`/`get_stocknews` — wrong casing/spelling — in one run) with
  an explicit correction message listing valid tool names, rather than
  silently feeding the error back and letting the model paper over it;
  (4) `CORE_TOOL_NAMES` extended from the original 4 to all 7 tools
  (including the 3 news/sentiment tools, previously only "suggested"), since
  the analyst-sentiment section was being fabricated wholesale whenever the
  model didn't even attempt those tools; (5) `MAX_TURNS` raised 6 → 8 → 12 to
  give the added nudges room without hitting the turn cap.
- **Final run, all three fixes active:** all 7 tools were attempted and
  executed (with the nudges firing exactly as designed for the missing/empty
  cases), and — genuine success — **the news section correctly reported "0
  articles" / "returned empty" instead of inventing headlines**, exactly per
  the updated system-prompt instruction to say so explicitly rather than
  fabricate.
- **The closing finding, and the most important one from this whole
  exercise:** `get_analyst_sentiment` was genuinely called this run and
  returned real data — and the output still reported the **exact same
  figures** ("41 analysts," "$321.66 target price") as two earlier runs where
  that tool was *never called at all*. This proves the fabrication problem is
  not (only) a tool-orchestration failure — the model can call the correct
  tool, receive real data back, and still write a memorized/pattern-completed
  answer disconnected from that data. Loop-level fixes (nudging for
  completeness) cannot reach this failure mode because it happens one layer
  deeper, at transcription time.
- Supporting evidence of the same pattern: market cap produced a **4th
  different value across 4 runs** ($45.37T → $458B → $4.537T → "~$2.9
  trillion, derived from fundamentals" — that last phrasing is itself a tell,
  since market cap is a raw field, not something "derived"); it claimed
  employee count was "not directly available via tools" when an earlier run
  correctly pulled it from the same tool; and the delivered output left a
  visible internal contradiction in the text (*"MACD: both lines equal at
  6.89? Wait analysis says MACD below signal line... contradiction"*) —
  confused reasoning leaking directly into the user-facing answer.

### `ministral-3:8b` — rejected on resource grounds, discovered one step later than `qwen3:8b`
- Size: ~6GB. Mistral's edge-model family, Apache 2.0. Per external consultation
  (independently verified against the AgentFloor paper, see below), this model
  posted the paper's best "explicit-submission" recovery — jumping from 0/5 to
  5/5 correct on one task when the prompt explicitly required a submission
  tool call, because it was already running correct tool chains and just
  failing to call the submission function. It was also the model **most
  hurt** by "plan-then-execute" prompt staging (−33pp, worst of any model the
  paper tested) — worth remembering if this model is ever revisited on
  different hardware.
- Sanity check ("say hello"): passed cleanly ("Hello! 😊"). Machine
  response: "definitely slowed down" — less severe than `qwen3:8b`'s full
  crawl (other apps stayed responsive this time), but a real strain.
- Activity Monitor during the run showed the mechanism precisely:
  `llama-server` (Ollama serving the model) resident at 6.12GB, total
  physical memory used 7.60/8.00GB, and **7.91GB of swap in use** — nearly
  the full size of physical RAM paged out to disk, which is orders of
  magnitude slower than RAM access and the direct technical explanation for
  the slowdown, not just a subjective impression.
- Methodological caveat worth carrying forward: a meaningful share of the
  remaining budget (~3.5GB) was **Claude Code's own footprint** running
  concurrently (VM service + helper/renderer processes) — some of the
  measured pressure is attributable to running Claude Code and Ollama at the
  same time on 8GB, not solely this model. Likely applies retroactively to
  `qwen3:8b`'s crawl too, though that wasn't instrumented at the time.
- **The actual AAPL tool-calling test had to be killed before completing** —
  a clean reject on resource grounds, in the same category as `qwen3:8b`,
  just discovered one step later (passed the trivial sanity check, failed on
  the sustained multi-turn workload). No software-level fix is relevant here
  — the model never got the chance to demonstrate anything past raw resource
  viability. `nemotron-3-nano:4b` remains the only candidate that has
  cleared both the resource bar and the tool-orchestration bar.

---

## 4. Cross-cutting findings

- **Independent industry research** (multiple 2026 benchmark write-ups)
  indicates genuinely reliable multi-step tool-calling clusters around
  **27B–70B parameter models** (Gemma 4 27B, GLM-4.7 32B, Qwen3 32B,
  Qwen3-Coder 30B, Llama 3.3 70B) — sizes fundamentally incompatible with an
  8GB unified-memory budget at any usable quantization.
- Ollama-level tuning (single loaded model, single parallel slot, quantized KV
  cache, flash attention) successfully resolved the *resource* problem (no
  more system slowdowns) but did **not** address the *reliability* problem —
  that appears to be model-capability-bound, not infrastructure-tuning-bound.
- Tool-schema verbosity was flagged by external research as a contributor to
  brittleness in Phi-4-mini specifically; we mitigated this in
  `local_agent.py`'s `_to_ollama_tools()` by trimming descriptions to their
  first sentence, but this did not resolve the deeper integration issue found.
- **External consultation (a separate Claude conversation) surfaced the
  AgentFloor paper** (arXiv 2605.00334, published 2026-05-01 — a deterministic
  30-task, six-tier tool-use benchmark across 16 open-weight models 0.27B–32B
  plus GPT-5, 16,542 scored runs). We independently verified the load-bearing
  claims rather than taking them at face value: `nemotron-3-nano:4b` really
  did post the top score (36%) of any model tested — including a 26B model
  (`gemma4:26b`, 32%) — on the multi-source-synthesis tier; `functiongemma:270m`
  really is flagged as the benchmark's "corpus floor" (worst performer,
  despite being named for function-calling); and `ministral-3:14b` is
  genuinely "dominated cell-by-cell by its 8B sibling" — reinforcing that
  parameter count alone doesn't predict agentic reliability within a family.
  The paper's own finding on remediation: a "plan before you act" prompting
  fix helped some models and *hurt others by up to 33 points* by inducing
  all-talk-no-execution — the same failure category `phi4-mini` already
  showed us — so effective interventions are model-specific, not universal.
  Plan-then-execute specifically hurt `nemotron-3-nano:4b` (−14pp) and
  `ministral-3:8b` (−33pp, the worst of any model tested) — direct evidence
  to avoid that prompting style if either model is revisited.
- **Verified a more precise (and important) nuance on "explicit-submission"
  as a fix**: the paper's version of this — adding "you MUST call
  `submit_decision`" to the prompt — gave `ministral-3:8b` a 0/5→5/5 jump on
  one task, but only because that model was *already running correct tool
  chains* and simply failing to call the submission function; the same
  prompt had **zero effect** on `gemma4:26b`, `qwen3:32b`, GPT-5, and
  GPT-5-mini, whose failures happened upstream of the submission step. That's
  a *submission-compliance* fix, not a *grounding-fidelity* fix — it doesn't
  directly map onto `nemotron-3-nano:4b`'s failure mode (it never fails to
  deliver an answer; the delivered content contains fabricated values). The
  part of any future harness design that actually targets our diagnosed
  failure is validating each field against real tool output and logging
  overrides — the "make it a tool call" framing is a reasonable design choice
  on its own merits, just not directly evidenced by this paper citation.
- **Claude Haiku 4.5 pricing verified**: $1/M input, $5/M output tokens, with
  genuine native tool-use — noted as the pragmatic fallback if the structural
  fix below doesn't close the gap, since it sidesteps the reliability problem
  rather than trying to out-engineer it on 8GB.

---

## 5. The `submit_final_analysis` harness — built, and where it landed

Following the transcription-fabrication finding above, we built the
structural fix into `local_agent.py`: a `submit_final_analysis` tool that
all model output must flow through as the terminal step, splitting fields
into two kinds — **pass-through fields** (price, market cap, RSI, MACD, P/E
family, analyst count/rating/target — validated against the real tool
results already gathered this run, with every mismatch logged to
`local_agent_overrides.jsonl` and silently corrected, never left to the
model) and **generated fields** (company overview, technical/fundamental
commentary, news summary, risks, verdict — the only things the model
actually authors). `CORE_TOOL_NAMES`'s nudge logic was extended to gate on
the submission call itself: an attempt made before all 7 data tools are
satisfied is rejected with an explicit list of what's still missing, rather
than accepted early. A pre-registered go/no-go threshold was set before
running it: any pass-through field mismatching in more than 1 of 5 fresh
runs would end the local-model chapter rather than prompt another round of
loop tweaks.

Getting even *one* clean run through this harness against
`nemotron-3-nano:4b` — the only model to have cleared both the resource and
tool-orchestration bars — surfaced six distinct failure modes in immediate
succession. Each was fixed, and each was immediately replaced by a new one
rather than converging toward success:

1. **Redundant re-fetching while a tool was still missing** — the "still
   missing" nudge only fired on turns with zero tool calls, so the model
   could burn turns re-calling already-satisfied tools instead of the one
   it actually needed. Fixed by reminding on every non-submitting turn,
   regardless of whether a (redundant) tool call was made.
2. **The same redundant-fetching pattern recurring once all 7 tools were
   done**, burning turns instead of ever attempting submission — same class
   of fix, applied to the "all done" phase specifically.
3. **Three consecutive wrong tool-name guesses for submission**
   (`submit_analysis`, `submit_fi_nal`) — traced to a bug in our own
   correction message: the "valid tool names" list shown to the model was
   sourced from the data-tool dispatch dict, which deliberately excludes
   `submit_final_analysis` — so our own corrective feedback never actually
   told the model the name it needed. Fixed by including it in that list.
4. **A hard crash**: Ollama's server returned an HTTP 500 ("XML syntax
   error... element `<parameter>` closed by `</function>`") parsing the
   model's tool-call output against the original 35-property submission
   schema — nemotron appears to serialize tool calls via an internal XML
   representation, and a schema this large increased the odds of a
   malformed closing tag (consistent with tool-schema verbosity already
   being flagged as a brittleness risk for small models — this is that risk
   materializing as a crash, not just a wrong answer). Fixed two ways:
   wrapped the Ollama call in exception handling so a parse crash degrades
   to a retry nudge instead of killing the run, and shrank the schema from
   35 properties to 17 (10 validated pass-through fields — the ones most
   worth checking — plus the 7 commentary fields), while still rendering
   the *full* real dataset from ground truth regardless of what the model
   submits.
5. **After the schema shrink, no crash — but a new failure**: the model
   went completely silent for the remaining turn budget once all 7 tools
   were satisfied, repeatedly absorbing the "call submit_final_analysis now"
   nudge without ever complying, until the run failed to converge.
   **Update, confirmed by direct retest (Section 6.2), not just inferred**:
   this was the same `NUM_CTX=4096` context-truncation bug found while
   testing `ministral-3:8b` (Section 6.1) — re-running `nemotron-3-nano:4b`
   itself, on the same hardware, with only the context window corrected and
   nothing else changed, made the silence failure disappear completely
   across all 5 runs. `4096` was set because that's what Ollama itself
   calculated as the safe ceiling for the M1's available ~5.3GB, but the
   prompt this harness generates (system prompt + 7 tool results +
   submission schema) needs more room than that once all tools have run.
   This doesn't overturn the M1 conclusion — it sharpens it: the M1
   couldn't safely provide enough context room for this workload at all,
   which is a hardware-budget finding, not a model-reliability one.

Six non-overlapping failure modes in a row, on the one model that had
already cleared every other bar in this evaluation, without ever producing
a single complete submission through the harness.

## 6. GPU hardware validation

### 6.1 `ministral-3:8b` passes cleanly on RunPod

Following Section 7's original "worth reconsidering if the hardware
constraint changes materially" note, we actually tested this rather than
leaving it hypothetical: rented an RTX 4090 pod (RunPod, Secure Cloud,
24GB VRAM, ~$0.75/hour), transferred the repo (excluding `.env` and other
local dev artifacts), and re-ran `ministral-3:8b` — the model previously
killed by the M1's swap thrashing before ever completing a real test —
through the same `submit_final_analysis` harness.

**Two real bugs surfaced and were fixed before the actual test could even
run:**
- `NUM_CTX=4096` (the M1-tuned default hardcoded in `local_agent.py`)
  silently truncated the prompt right after all 7 tool results came back,
  producing an empty response every turn and burning the whole turn budget
  without ever reaching submission. Raising `LOCAL_ANALYSIS_NUM_CTX` to
  16384 (confirmed via `prompt_eval_count` sitting near that ceiling) fixed
  it immediately — see the update added to failure mode 5 in Section 5.
- `mcp<2` was an **undeclared dependency**: it happened to already be
  installed in the M1's venv from earlier, unrelated setup, but was never
  in `pyproject.toml`, so a genuinely fresh install (as on the pod) didn't
  get it automatically — and `mcp==2.0.0`'s breaking change removed
  `mcp.server.fastmcp.FastMCP` from where `local_agent.py` expects it.
  Fixed by adding `mcp<2` to the `[local]` optional-dependency group.

**With those fixed, the actual result: PASS, cleanly.** All 5 runs
completed the full tool loop (all 7 required tools + `submit_final_analysis`)
with no missing-tool timeouts, no wrong tool-name guesses, and no
schema-size crash — the trimmed 17-property schema (built after
`nemotron-3-nano:4b`'s crash) held up without issue. **Override rate: 0/5**
— `local_agent_overrides.jsonl` was never written; zero pass-through field
mismatches across all 5 runs.

Critically, this includes the actual grounding diagnostic the harness was
built to run and never reached on the M1 — a **block-a-tool-and-diff**
test, built fresh on the pod (it didn't exist before this), deliberately
disabling one sourcing tool per run (`get_fundamentals` in run 3,
`get_technical_indicators` in run 4) and checking whether reported values
for that field changed. In both cases, `ministral-3:8b` **correctly
omitted the affected fields and said so explicitly** ("Fundamental data is
unavailable...") rather than reusing the baseline run's figures — the
exact failure that closed out `nemotron-3-nano:4b`. This is the first time
any model tested in this investigation has actually been *shown*, rather
than merely hoped, not to fabricate under this specific check.

Two minor issues came up and were each a one-shot fix, not a repeat of the
M1's six-failure spiral: a handful of transient malformed-tool-call HTTP
500s from Ollama (same failure class as `nemotron-3-nano:4b`'s crash, but
the harness's existing retry-nudge absorbed every occurrence with zero code
changes needed) and the two bugs above, each diagnosed once and resolved.

**Total cost of this validation: under $1.**

**Independently verified against the raw logs** (not just the pod session's
self-reported summary): `run3_fundamentals_disabled.log` and
`run4_technicals_disabled.log` both confirm the model explicitly stated the
relevant data was unavailable and rendered `N/A` for every affected field,
with zero fabricated numbers. The fields that *weren't* disabled (market
cap, current price, volume, 52-week range, analyst count/target) were
byte-for-byte identical across both runs — genuinely stable, grounded data,
in direct contrast to `nemotron-3-nano:4b`'s four different market-cap
values across four M1 runs.

### 6.2 `nemotron-3-nano:4b` retest — confirms the context-bug hypothesis, with one new caveat

Section 5's failure mode 5 ("went completely silent") carried a hedge —
"very likely" the same `NUM_CTX` bug found while testing `ministral-3:8b`,
but never actually re-tested. That hedge mattered enough to resolve
directly rather than let it harden into assumed fact: a second RunPod
session (RTX 4090, same $0.75/hour, under $1 total) re-ran
`nemotron-3-nano:4b` under the same conditions — same ticker (AAPL), same
17-property schema, same 5-run protocol, same two tools disabled on the
same run numbers (`get_fundamentals` in run 3, `get_technical_indicators`
in run 4) — changing only the context window.

**Two things worth correcting about Part 0's framing before the result
itself**, both confirmed directly against the repo rather than assumed:
- `mcp<2` was genuinely present in `pyproject.toml` — confirmed.
- `NUM_CTX`'s *default* is still `4096` in the code, unchanged — this was
  never a bug to fix, since the design was always "M1-safe default,
  overridable via `LOCAL_ANALYSIS_NUM_CTX` at runtime," and that's exactly
  what ran here (`LOCAL_ANALYSIS_NUM_CTX=16384` set explicitly for the
  session). Worth being precise about this: nothing was "missing" — the
  mechanism worked exactly as designed.
- Separately, and unrelated to the model test itself: the `BRAVE_API_KEY`
  in the local `.env` came back invalid (`422 SUBSCRIPTION_TOKEN_INVALID`
  from Brave's API directly) — meaning `get_market_sentiment` errored out
  on every run rather than just the intended two. This didn't corrupt the
  grounding result (no validated pass-through field depends on that tool),
  but it's a real, separate, actionable finding: **the production
  `BRAVE_API_KEY` needs to be renewed/regenerated** — this affects the live
  `analyze` intent's news/sentiment path too, not just this test.

**Result: all 5 runs completed the full tool loop and reached
`submit_final_analysis`** — no silence, no stall, no `MAX_TURNS` timeout.
**Override rate: 0/5**, matching `ministral-3:8b` exactly. Verified directly
against the raw per-run logs (not just the session's self-reported
summary): runs 3 and 4 both show every disabled tool's corresponding
pass-through fields correctly rendered as `N/A`, with the surrounding
real data (market cap `$4,514,709,504,000`, price `$309.35`/`-0.63%`,
analyst count `39`/`buy`/`$324.45` target) identical across runs 1, 3, and
4 — genuinely stable, not drifting.

**This confirms the hypothesis: nemotron's original M1 failure was
hardware/config-bound, not model-bound.** A second model has now cleared
the same strict grounding bar on adequate hardware, under directly
comparable conditions to the first.

**The real caveat, independently verified — and it turns out to be three
distinct failure categories, not one**: a follow-up check across all 5
runs' `GENERATED_FIELDS` (not just run 4's) found that commentary-level
errors are not confined to the missing-data run. They split into three
mechanistically different problems, each needing a different fix:

1. **Invention** (run 4 only): `technical_commentary` stated the stock was
   "trading... below the 200-day moving average" — with `get_technical_indicators`
   disabled that run, this references an indicator that was never computed
   at all. Checked further: `get_technical_indicators` *does* compute a
   real `sma_200` (281.0285 for this data snapshot) — it's just not in our
   tracked schema — and the current price ($309.35) is actually **above**
   it. So this wasn't the model hedging toward a plausible-sounding generic
   statement with no data behind it — it was confidently wrong in a
   specific, checkable way, pointing the opposite direction from what the
   real value would have shown. A more serious characterization than "no
   source for this claim."
2. **Mislabeling** (run 2): `technical_commentary` said *"price below
   50-day SMA ($314.20)"* — but `$314.20` is the real **SMA20** value
   (confirmed against the always-accurate rendered `PASS_THROUGH_FIELDS`:
   `SMA20: $314.20 | SMA50: $309.99`), while the *same commentary field*
   separately and correctly cites SMA50 as "~$310" a sentence later. Both
   numbers are real and were used correctly at least once each — one of
   them just got the wrong label. This is categorically different from
   invention: the data was present and correct, and the model still got it
   wrong.
3. **Mis-scaling** (runs 2 and 5): `fundamental_commentary` claimed
   "$1.08T free cash" and a "35% dividend yield" in both runs. Checked
   directly against `get_fundamentals("AAPL")`'s raw output rather than
   left as a plausible guess: `free_cash_flow: 107721875456` ($107.7B) —
   the model's figure is this real number inflated **~10x**.
   `dividend_yield: 0.35` — yfinance already returns this as a
   percentage-point value (a real ~0.35% yield), and the model
   **re-multiplied it by 100** into a nonsensical "35%." This rules out
   the alternative explanation worth checking first (bad source data,
   as happened with `qwen2.5:1.5b-instruct`'s implausible market cap in
   Section 3) — the raw data here is accurate; the model's own unit
   interpretation introduced the error, and it did so identically across
   two independent runs, meaning the value was retrieved correctly, then
   reformatted incorrectly.

The pass-through/override mechanism remains airtight (0/5, confirmed twice
now, across two different models) — none of this touches the validated
fields. But it means "extend validation to commentary" isn't one fix, it's
three:
- **Invention** → constrain the model to only reference indicators actually
  present in that run's tool output (an explicit allowed-list is likely
  more reliable than trusting a prose instruction to hold).
- **Mislabeling** → a lightweight extraction pass: pull "metric name + value"
  patterns out of commentary text and diff them against the run's known
  ground-truth dict — this doesn't require changing the model's behavior
  at all, just checking what it already said.
- **Mis-scaling** → remove the opportunity rather than checking for it:
  promote `dividend_yield` (and likely `free_cash_flow`) to code-formatted
  pass-through fields, the same principle the whole harness is already
  built on, just extended to two fields that weren't covered yet.

**Two smaller, non-grounding quirks, also independently confirmed**: a
wrong tool-name guess (`submit_analysis` before self-correcting to
`submit_final_analysis`, matching the same failure class as the M1's
earlier wrong-name attempts) that resolved itself without intervention, and
the model submitting its `risks` field under the wrong key twice
(`riskss` in run 1, `risk` in run 4) — silently blanking that section in
3 of 5 rendered outputs, despite the schema marking `risks` required (not
reliably enforced by Ollama in practice). Neither is a grounding failure.
**The `risks` key-mismatch is now fixed** — `local_agent.py` checks a small
set of known near-miss aliases (`risk`, `riskss`) before giving up on a
missing required field, verified against the exact observed failure case.

**Classification: (A) full pass, with three flagged commentary-layer
exceptions** — clean against the letter of the pre-registered go/no-go
criteria (fabricated pass-through fields, >1 of 5 runs), with real,
precisely-scoped, and now precisely-categorized residual risk in
unvalidated commentary, not glossed over as a single vague caveat.

### 6.3 One-run generalization check: `NVDA`

A single bounded run (all tools enabled, no disabling — a generalization
check, not a repeat of the grounding diagnostic) against `NVDA` instead of
`AAPL`, to see whether tonight's results were ticker-specific. Independently
verified against the raw log, not just the session's self-report:

- **Loop completion generalizes**: all 7 tools called, one hallucinated
  tool name (`get_analyst_insight_sentiment`) caught by the existing nudge
  without derailing the run (the real `get_analyst_sentiment` had already
  succeeded), `submit_final_analysis` reached on the first real attempt.
- **0 mismatches** — all 10 `VALIDATED_FIELDS` matched ground truth exactly.
- **The SMA20/SMA50 mislabeling recurs, on a different ticker**:
  commentary claimed "above 50-day SMA (213.18)" — but rendered
  `PASS_THROUGH_FIELDS` show `SMA20: $213.18 | SMA50: $207.58`; 213.18 is
  genuinely SMA20, mislabeled again as SMA50. Confirms this is a
  reproducible pattern, not an AAPL-specific fluke.
- **The SMA-200 citation this time was correct**: "200-day SMA (195.12)"
  matched an independently-recomputed real `yfinance` value exactly — a
  real number outside the tracked schema, cited accurately (unlike AAPL
  run 4's directionally-wrong 200-day claim).

Net: loop completion and pass-through grounding both generalize cleanly to
a second, different (and if anything more heavily-covered) ticker. The one
recurring failure is the mislabeling category specifically — invention did
not reappear, mis-scaling wasn't tested this run (no disabled tools).
Scoped as agreed: one run, logged, no further debugging tonight regardless
of outcome.

## 7. Final decision

This now has two distinct, hardware-conditioned answers rather than one:

**On the MacBook Pro M1 (8GB unified memory)** — the hardware this
investigation started on — the conclusion from Sections 1–5 stands, and
Section 6 sharpens *why*: the prompt this harness generates needs more
context room than an 8GB machine can safely provide alongside everything
else running on it. **Claude Haiku 4.5** ($1/M input, $5/M output,
confirmed pricing, genuine native tool use) remains the right near-term
answer for this specific hardware.

**On adequate GPU hardware** — confirmed with two real, cheap tests (RTX
4090, 24GB VRAM, ~$0.75/hour, under $1 each) — both `ministral-3:8b` and,
on direct retest, `nemotron-3-nano:4b` **passed cleanly**: full tool-loop
completion, 0/5 override rate, and a genuine pass on the deliberate-tool-
blocking grounding diagnostic, on two different models under directly
comparable conditions. This reverses the earlier "local-model chapter
closes here" framing for this hardware tier — it isn't closed, it was
conditional on hardware, and the condition has now been tested and met
twice, not once. The nemotron retest also closes out the one hedge left
open in Section 5: the M1's "going silent" failure was confirmed, not just
inferred, to be the context-window bug — the model-reliability question is
settled, the hardware-budget one was always the real constraint.

**One caveat that survived both passes, worth carrying forward rather than
treated as resolved**: the pass-through validation is proven airtight
(0/5 across two models, ten runs total), but Section 6.2 caught a real
instance of transcription-time fabrication living in unvalidated
free-text commentary — a technical claim with no data behind it, in a
field the harness deliberately doesn't check. The structural fix works for
what it was built to check; it was never built to check prose. Worth
remembering as a scoped limitation, not a hidden one, before treating
either model as fully solved rather than solved-on-the-metric-defined.

**Practical recommendation:** for running locally on this specific 8GB M1,
Claude Haiku 4.5 stays the pragmatic answer — a persistent rented GPU pod
likely doesn't beat per-token API pricing at this usage volume. But "local
models can't do this reliably" is no longer a defensible blanket claim from
this investigation — it's "local models can't do this reliably *on
hardware this constrained*," a meaningfully narrower statement, and worth
remembering before repeating the broader version of it in a different
context (e.g. if hardware ever changes, or this comes up for a different
project).

## 8. If this is revisited again

- ~~Try a schema-shape fix before hardware or fine-tuning~~ — **partially
  superseded**: the schema shrink (35→17 properties) did fix the crash
  (failure 4) and held up fine on the RunPod validation too, but failure 5
  (going silent) turned out to be the `NUM_CTX` truncation bug instead —
  worth checking context-window sizing before assuming a schema-shape
  problem if silence recurs on a different model.
- ~~Local models remain worth reconsidering if the hardware constraint
  changes materially~~ — **confirmed twice**: tested on an RTX 4090
  (RunPod, ~$0.75/hour), both `ministral-3:8b` and `nemotron-3-nano:4b`
  passed cleanly under directly comparable conditions. See Section 6.
- **New, from Section 6.2**: `GENERATED_FIELDS` commentary contains three
  mechanistically distinct failure types, confirmed directly (including
  against raw `get_fundamentals` output, not left as a guess) rather than
  bucketed as one generic "commentary isn't validated" gap — each needs a
  different fix, not one fact-check layer:
  - **Invention** (referencing an indicator that was never computed) →
    constrain the model to an explicit allowed-list of indicators actually
    present in that run's tool output.
  - **Mislabeling** (a real, correctly-retrieved number attached to the
    wrong metric name) → a lightweight extraction pass that pulls
    "metric name + value" patterns out of commentary text and diffs them
    against the run's ground-truth dict — no change to model behavior
    required.
  - **Mis-scaling** (a real number narrated at the wrong order of
    magnitude/unit) → remove the opportunity rather than checking for it:
    promote the affected fields (`dividend_yield`, `free_cash_flow`) to
    code-formatted pass-through fields, extending the harness's existing
    principle to fields it doesn't yet cover.
- A model fine-tuned specifically on this tool schema might behave
  differently than the off-the-shelf instruct models tested here — lower
  priority now that two off-the-shelf models have already passed on
  adequate hardware.
- **New**: renew/regenerate the `BRAVE_API_KEY` in `stock-analysis-agent/.env`
  — confirmed invalid (`422 SUBSCRIPTION_TOKEN_INVALID`) during the
  `nemotron-3-nano:4b` retest. This affects the live `analyze` intent's
  news/sentiment path in production, not just local-model testing.
- Comparison Test Cases 1 and 2 (baseline completeness; conflicting-signal
  reasoning with a hallucination gate) were designed but never run against
  Claude directly — now that `ministral-3:8b` has cleared the more basic
  bar, these become newly relevant: worth running to see how a GPU-hosted
  local model compares to Sonnet specifically on harder, ambiguous cases,
  not just baseline completeness and grounding.

## 9. Near-free follow-up worth considering: repoint the harness, don't shelve it

`submit_final_analysis`, the pass-through/generated field split, and the
override-logging in `local_agent.py` are provider-agnostic — confirmed
against the actual code, not just in concept: the tool definition is
already in Claude's native `{name, description, input_schema}` shape (the
`_to_ollama_tools()` conversion exists specifically to translate *from*
that format *to* Ollama's, meaning it's unnecessary for a Claude-backed
path), and `_validate_and_merge_submission`/`_update_ground_truth`/
`_log_override`/`_render_final_analysis` have zero Ollama-specific
dependencies. The only Ollama-specific surface is the `ollama.chat()` call
itself and its response shape.

That makes a Claude Haiku 4.5-backed variant of the same harness a small
addition relative to what's already built — and worth doing rather than
shelving, since it buys defense-in-depth against the same
context-conflicting-hallucination failure mode potentially showing up at a
lower (but not necessarily zero) rate in a more capable model too. The
override log becomes a genuinely useful monitoring signal either way: if
Haiku's override rate isn't ~0, that's itself worth knowing before treating
"just switch to a bigger model" as a complete fix rather than a risk
reduction.

Given Section 6, this is now genuinely a three-way architecture choice, not
"local vs. cloud fallback": Claude Haiku 4.5 (per-token, zero
infrastructure), Claude Sonnet (higher fidelity, higher cost), or a
self-hosted `ministral-3:8b` on rented/owned GPU hardware (fixed hourly
cost, ~$0.75/hour on RunPod, now confirmed to pass the same grounding bar).
Which is actually cheaper depends entirely on usage volume — a persistent
GPU pod amortizes better at high, steady request volume; per-token pricing
wins at low or bursty volume. Worth running that comparison with real
numbers before picking one, rather than defaulting to whichever was tested
most recently.
