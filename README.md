# claude-routing-watch

https://github.com/user-attachments/assets/3da47331-604e-41a3-8a58-2a39027f1f00

Empirical forensics and lightweight Claude Code hooks for detecting **silent server-side model/routing flips**, **compute starvation**, and **stealth A/B tests** in Claude Code JSONL transcripts.

---

## Empirical Findings (Oct 17 – Dec 21, 2026 — 94,112 Opus Requests Across 542 Sessions)

Across two months of Claude Code JSONL transcripts on three machines (**58,689 `medium` + 35,419 `xhigh` + `low`/`high` probes**, all under the exact same `claude-opus-5-5` model ID), two distinct server-side Opus routings were observed with different internal numeric effort scales:

| Effort setting | Routing A (`claude-opus-5-6`) | Routing B (`claude-opus-5-5`) |
|---|---|---|
| `low` | **`3`** | **`5`** |
| `medium` | **`4`** | **`10`** |
| `high` | **`8`** | **`15`** |
| `xhigh` | **`25`** | **`40`** |

*(These are different models' internal scales, not "higher number = more effort": `medium = 4` on Routing A thinks ~2× more often, ~2× deeper, and writes ~2.3× longer outputs than `medium = 10` on Routing B.)*

- **Routing A (`3 / 4 / 8 / 25` — confirmed to be `claude-opus-5-6`)**: fast, thorough, consistent warm cache-hit TTFT up to 1M context, skips thinking on only ~14% (`xhigh`) / ~16–24% (`medium`) of turns, and heavily batches parallel tool calls. Observed across multiple stealth A/B waves under `claude-opus-5-5` starting **Dec 10** (`medium`) and **Dec 15 / Dec 19–20** (`xhigh` + `medium`).
- **Routing B (`5 / 10 / 15 / 40` — `claude-opus-5-5`)**: skips thinking on ~31–36% (`xhigh`) / ~33–40% (`medium`) of turns, rarely batches parallel `Bash` calls, and exhibits a sharp warm-TTFT cliff above 500k context in Dec 6, Dec 13, and Dec 20–21 `xhigh` sessions.

At **`2026-12-20 20:00:00 UTC`**, the backend silently flipped **mid-session** from Routing A (`25`) → Routing B (`40`) across active `xhigh` sessions (and a `medium` session on another machine flipped with a full cache wipe at `20:53:26 UTC`).

---

## Update (Dec 21, 2026): Routing A Confirmed as `claude-opus-5-6` & Causal Proof of `atis`

### 1. Direct Confirmation of `claude-opus-5-6` (`3 / 4 / 8 / 25`)
`@anthropic-ai/claude-code@2.1.354` (now `latest` on npm) introduced `claude-opus-5-6` / `opus_5_6_prompt_bundle` and **natively resolves `"model": "opus"` to `claude-opus-5-6`** without any model pinning. Querying `claude-opus-5-6` directly confirms:

- **Accounts with access** (tested on Ultra) receive `claude-opus-5-6` directly with empty `atis-latch`, returning the exact Routing A numeric effort scale (**`low=3, medium=4, high=8, xhigh=25`**).
- **Accounts without access** (tested on Pro prior to broader rollout) received `404 not_found_error` (`"There's an issue with the selected model (claude-opus-5-6). It may not exist or you may not have access to it."`).
- **Works on older Claude Code binaries too**: `--model claude-opus-5-6` works on `2.1.336` and `2.1.353` as well as `2.1.354`, though older binaries (`<= 2.1.353`) still resolve unpinned `"model": "opus"` to `claude-opus-5-5` (`40`).

### 2. Check If Your Account Has Direct Access to `claude-opus-5-6`

Update to `2.1.354+` (`claude update`) and run a quick 1-turn probe (no tools, no session saved):

```bash
claude -p --tools "" --no-session-persistence --model claude-opus-5-6 --effort xhigh \
  "Reply with ONLY your internal numeric reasoning effort level (just the number)."
```

- If it replies **`25`**, your account has direct access to Opus 5.6 (bypassing the `claude-opus-5-5` `atis` A/B lottery).
- On **`2.1.354+`**, `"model": "opus"` routes to `claude-opus-5-6` automatically with no extra config. If you are on an older binary (`<= 2.1.353`, e.g., before the VS Code extension updates), you can temporarily route `opus` (default sessions + subagents) to `claude-opus-5-6` via `~/.claude/settings.json` (remember to remove the pin once updated so future Opus releases aren't pinned to 5.6):

```json
{
  "model": "opus",
  "env": {
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-6"
  }
}
```

### 3. Correlation with 49Agents' `atis` Research & Direct Causal Proof

[49Agents independently documented](https://49agents.com/research/claude-code-atis-hidden-value/) that Claude Code downloads a hidden per-account/model `atis` string on startup, caches it on disk, and sends it back on requests — causing tool calls per request to jump from `1.27` (no `atis`) to `3.20` (with `atis`), and from `1.16–1.25` to `6.14–6.83` on a controlled 5-question benchmark.

Inspecting Claude Code (`2.1.336`–`2.1.354`) and our local transcripts confirms this is the **exact same mechanism** behind Routing A vs Routing B:

- **Mechanism:** Claude Code fetches `/api/oauth/operon/client_data`, caches `data.atis` in `~/.claude.json` under `clientDataCacheSlots["bi1-<hash>"]` (keyed by org, model, entrypoint, and `cc_version`), latches it as `atis-latch`, and sends it to first-party endpoints (`x-cc-atis-current`).
- **Tool-calls-per-request correlation** across 22,700+ local Opus 5.5 requests:

| `atis-latch` arm | Sessions | Reqs | Tool calls / req | Tool calls / tool-req | Parallel `Bash` | Effort scale |
|---|---:|---:|---:|---:|---:|---|
| `(empty)` | 131 | 21,373 | **1.01** | **1.07** | **1.7%** | `5/10/15/40` (Routing B) |
| `70c0f6..` (Dec 10–11) | 4 | 301 | **1.49** | **1.62** | **31.0%** | `3/4/8/25` (Routing A) |
| `ed255b..` (Dec 15–17) | 6 | 375 | **1.67** | **1.85** | **31.9%** | `3/4/8/25` (Routing A) |
| `b22b9b..` (Dec 18–20) | 8 | 922 | **1.75** | **1.80** | **48.6%** | `3/4/8/25` (Routing A) |
| `358106..` (Dec 21) | 12 | 54 | **1.48** | **1.90** | **73.7%** | `3/4/8/25` (Routing A) |
| `a3f348..` (Dec 21) | 4 | 9 | **0.22** | **1.00** | **0.0%** | `5/10/15/40` (Routing B control) |

- **Causal A/B test on the same enrolled account (`claude-opus-5-5`, `xhigh`, same `2.1.353` binary, same entrypoint, isolated `CLAUDE_CONFIG_DIR`):**
  1. `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` + cached Routing-A `atis` kept → **`xhigh = 25`** (Routing A / Opus 5.6)
  2. `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` + `atis` removed → **`xhigh = 40`** (Routing B / Opus 5.5)
  3. `atis` removed *without* `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` → immediately re-downloaded `atis` from `/api/oauth/operon/client_data` and returned **`xhigh = 25`** (reproducing 49Agents §05).
- **Server-side account binding & version gating:**
  - Injecting an enrolled account's Routing-A `atis` into a non-enrolled account's cache slot latches the string locally, but the server still routes it to **`xhigh = 40`**. You can opt *out* of an enrolled arm by stripping `atis` + disabling `client_data` fetches, but you cannot opt *into* another account's arm.
  - `/api/oauth/operon/client_data` also gates `atis` by client version/entrypoint (e.g., on the same enrolled account, `2.1.353` `claude-vscode` received the Routing-A `atis` while `2.1.336` and `2.1.354` received `None` → `xhigh = 40`).

### What did NOT change in the JSONL metadata
Static fields remained identical across both routings:
- `message.model`, `requestedModel`, `effort`, `perTurnEffort`, `output_config.effort`, `thinking` (`adaptive`/`updates`), `max_tokens` (`128000`)
- `usage.speed` (`"standard"`), `usage.service_tier` (`"standard"`), `usage.inference_geo` (`"global"`)
- `api-request-route`, and `thinking.signature` protobuf header structure *(field 1 is a shared protocol epoch across models — `18 → 19 → 20 → 36` over Oct–Dec — not an Opus checkpoint ID)*
- Within an already-running session, `atis-latch` did **not** change during the mid-session flip (see `atis-latch` note below for fresh session starts).

### Four Independent Signatures That Reliably Separate Them

#### 1. Exact Mid-Session Flip Marker: Simultaneous 0-Byte Full Prompt Cache Wipe
When the backend switches checkpoints/clusters mid-session, even the cached system prompt (~13k tokens) misses completely (`cache_read_input_tokens == 0`, `cache_creation_input_tokens == full_context`) with `diagnostics.cache_miss_reason.type == "messages_changed"` on a normal turn (`<50 min` gap, not compaction).

Across all 44.5 hours, **only two** non-compaction full cache wipes occurred — **simultaneously right after `20:00:00 UTC`**:

| Anonymized Session | Timestamp (UTC) | Gap Since Prev Turn | Context Before | `cache_read` | `cache_create` | `diagnostics.cache_miss_reason` |
|---|---|---|---|---|---|---|
| Session A (active) | `2026-12-20 20:00:43Z` | 0.8 min | 607k | **0k** | **612k** | `messages_changed` (353k missed) |
| Session B (active) | `2026-12-20 20:00:46Z` | 1.4 min | 703k | **0k** | **705k** | `messages_changed` (399k missed) |

*(Additional mid-session `messages_changed` full cache wipes were also observed on `medium` sessions at experiment wave boundaries: `2026-12-17 22:34:08Z` (`424k → 0k read / 426k create`, 3.8 min gap) and `2026-12-20 20:53:26Z` (`611k → 0k read / 612k create`, 29.6 min gap).)*

#### 2. Warm Cache-Hit TTFT Cliff Above 500k Context (Zero Overlap)
Measuring exact warm TTFT from the JSONL (`(first_thinking_ts - api_request.timestamp) - thinkingDurationMs/1000`, filtered to warm cache hits with `cache_read >= 20k`, `cache_create < 20k`, `first_thinking_tms >= 50`):

| Context Window | Routing A (`xhigh = 25`, 12/19 03:29Z – 12/20 20:00Z) | Routing B (`xhigh = 40`, 12/20 20:00Z – 23:53Z) |
|---|---|---|
| `0 – 150k` | `0.83s` `[p10–p90: 0.7–1.2s]` (n=218) | `1.30s` `[0.7–2.3s]` (n=46) |
| `150 – 300k` | `0.96s` `[0.8–1.3s]` (n=624) | `0.83s` `[0.8–1.0s]` (n=70) |
| `300 – 500k` | `1.12s` `[0.9–1.5s]` (n=1,048) | `0.84s` `[0.7–1.1s]` (n=86) |
| **`500 – 700k`** | **`1.30s` `[1.0–1.8s]`** (n=1,043) | **`4.12s` `[3.3–5.7s]`** (n=126) |
| **`700 – 1000k`** | **`1.55s` `[1.1–2.2s]`** (n=816) | **`6.01s` `[4.6–7.5s]`** (n=107) |

There is **zero overlap** between Routing A's p90 (`1.8–2.2s`) and Routing B's p10 (`3.3–4.6s`) above 500k context. Even inside a single session that started after `20:00Z` (Session C), warm TTFT jumped vertically from **`0.89s`** (`450–500k`) to **`3.99s`** (`500–550k`, minimum `2.88s` across 95 requests >500k).

#### 3. Zero-Thinking Turn Rate & Throughput (Works Below 500k Too)

| Metric (Opus `xhigh`) | Routing A (`xhigh = 25`) | Routing B (`xhigh = 40`) |
|---|---|---|
| Zero-thinking turns (`thinking_tokens == 0`) | **14.1%** (range 9–24%) | **30–36%** (~2.3× higher) |
| Median thinking tokens / turn | **208** | **126** (~40% less) |
| Median thinking tok/s | **106.6 tok/s** | **78–95 tok/s** (above 500k) |
| Median wall-clock output tok/s | **118.2 tok/s** | **55–76 tok/s** (above 500k) |

**Per-session before/after proof (same session, same task, split at `20:00:00 UTC`):**

| Session | Slice | Reqs | Median Ctx | Warm TTFT | Think tok/s | Wall tok/s | 0%-Think Turns |
|---|---|---|---|---|---|---|---|
| Session A | Pre `20:00Z` | 355 | 465k | `1.18s` | `98.7` | `117.1` | `13%` |
| Session A | **Post `20:00Z`** | 86 | 695k | **`5.08s`** | **`82.1`** | **`55.8`** | **`31%`** |
| Session B | Pre `20:00Z` | 207 | 427k | `1.44s` | `101.8` | `113.0` | `15%` |
| Session B | **Post `20:00Z`** | 116 | 821k | **`6.33s`** | **`78.4`** | **`55.2`** | **`30%`** |

#### 4. Lower Efforts (`medium`), Parallel Tool Batching, and `atis-latch`
The same behavioral split shows up clearly at **`medium`** effort and in **parallel tool-call batching** (measured on turns where the first tool is `Bash` within the same project, to avoid tool-mix confounders):

| Metric | Routing A (`3/4/8/25` waves, Dec 10–21) | Routing B (`5/10/15/40`, Nov 5–Dec 20) |
|---|---|---|
| `medium` zero-thinking rate | **16–24%** *(5.6% on one variant)* | **33–40%** |
| `medium` median thinking tokens | **109–265** | **61–84** |
| `medium` median output tokens | **838–1,542** | **364–402** |
| Parallel `Bash` (`Bash,Bash` in 1 turn, `medium`) | **15–34%+** *(up to 71%)* | **1.6%** *(n=20,282)* |
| Parallel `Bash` (`xhigh`, paired `20:00Z` flip) | **21.6%** *(pre-`20:00Z`)* | **1.2%** *(post-`20:00Z`, 18× drop)* |

- **`atis-latch` (session-start routing/experiment arm ID):** As the community has also observed, `atis-latch` records the session's assigned routing arm at session start. Through Dec 20, empty `atis` correlated with `5/10/15/40` and nonempty 16-hex (or signed `v1.<16-hex>...`) values correlated with `3/4/8/25` waves going back to Dec 10. Starting **Dec 21 00:45Z**, `5/10/15/40` sessions also began receiving a nonempty 16-hex `atis-latch` — confirming it is a routing arm ID rather than a static empty/nonempty flag. Ongoing sessions keep their initial latch string across a mid-session flip, so `atis-latch` is useful at session start, not for detecting mid-session flips.

---

## Is Current Opus 5.5 Degraded Compared to Oldest 5.5 (Oct–Nov)?

Reanalyzing the full 2-month archive (Oct 17–Nov 5 `xhigh`, Nov 5–Dec 20 `medium`, Dec 6–21 `xhigh` across 3 machines):

- **No behavioral fingerprint in the logs definitively proves current 5.5 is degraded vs. oldest 5.5.** Controlling for a mid-November narration token-accounting change (which moved standalone narration tokens out of `thinking_tokens` between Nov 14 and Nov 20) and tool-mix differences, the oldest 5.5 sessions and current 5.5 sessions look broadly flat on:
  - Per-session zero-thinking rate (`xhigh`: `26–33%` Oct–Nov vs `31–32%` Dec; `medium`: `42.5%` → `32.7%`)
  - Pure-thinking token median (`xhigh`: `165–211` Oct–Nov vs `176–178` Dec; `medium`: `106` → `122–132`)
  - Output token length, clean thinking decode speed (`90–104 tok/s`), Bash-controlled parallelism, and tool/Edit/Bash error rates (`~1–2%`)
- **What *did* clearly regress is >500k warm-TTFT serving latency:** `0/27` Oct–Nov `xhigh` crossings and `0/32` Nov `medium` crossings had a >500k cliff (median `1.40s` above 500k), whereas Dec 6, Dec 13, and 100% of Dec 20 post-`20:00Z` `xhigh` sessions jumped `+2.0s` to `+3.1s` around 500k (`3.9–6.0s`).
- **Important caveat:** Transcript telemetry cannot rule out weight-level changes such as lower quantization, which could preserve similar token counts, skip rates, decode speeds, and tool-error rates while still subtly degrading output quality. Whether current 5.5 is genuinely degraded or feels worse by contrast after getting used to the stronger `3/4/8/25` model remains open — what *is* strongly established is that `3/4/8/25` is a distinctly different, much stronger, differently served model.

---

## Included Hook: `routing_watch.py`

A zero-dependency Python 3 script (standard library only) that plugs into Claude Code's `SessionStart`, `PostToolUse`, and `Stop` hooks:

- **`SessionStart`** (~42 tokens): tells Opus sessions to check their internal numeric reasoning effort level on turn 1 (`low=3, medium=4, high=8, xhigh=25`; `5/10/15/40` is the older routing) and warn immediately if it doesn't match.
- **`PostToolUse` + `Stop`** (0 tokens when healthy, incremental byte-offset tail in `<5 ms`):
  1. **Unexplained mid-session full cache wipe** (`cache_read == 0`, `cache_create >= 80%` of `prev_ctx >= 50k`, `<50m` gap)
  2. **Warm-TTFT cliff above 500k** (4 consecutive warm cache hits `>= 2.8s`)
  3. **Parallel `Bash` collapse** (Opus `medium`/`high`/`xhigh` parallel `Bash,Bash` rate `<= 4%` over 25 Bash-first turns, or mid-session drop from `>= 20%` to `<= 5%`)
  4. **Per-effort zero-thinking rate, thinking depth, and output length shifts** across `low`, `medium`, `high`, and `xhigh` (including `medium` output-token drop `< 420`)
  5. **Per-effort thinking speed shift** (rolling 20-turn median `< 72 tok/s` on `xhigh` / `< 60` on `high` / `< 48` on `medium` / `< 45` on `low`, or `> 155 tok/s` for stealth faster/smaller models)
  6. **Protocol / stealth A/B & new-checkpoint drift** (`model` mismatch/swap, `thinking.signature` protobuf header structure or mid-session epoch drift, `speed`/`service_tier`/`inference_geo`/`fallback_credit` changes, mid-session `betas`/`atis-latch`/`api-request-route` changes, plus one-time alerts on first sighting of a new model, `atis-latch` arm, or signature epoch when `baselines.json` is initialized)
- **Automatic session labeling & event log**: every session is classified (`routing-A`, `routing-B`, `flipped:A->B`, `lean-A`/`lean-B`, `mixed`, `short`, `non-opus`) and indexed in `~/.claude/state/routing-watch/sessions.json`; all triggered alerts are appended to `~/.claude/state/routing-watch/events.jsonl`.
- **CLI audit** (`--check` / `--recent`): unchanged interface, showing session routing label, `xhigh` & `medium` request counts, parallel `Bash` rate (`pb=`), and masked `atis-latch` arm (`empty` vs `16hex:<prefix>..`).

### Manual CLI Audit

```bash
# Audit all sessions modified in the last 48 hours:
python3 ~/.claude/hooks/routing_watch.py --recent 48

# Audit a single transcript:
python3 ~/.claude/hooks/routing_watch.py --check /path/to/session.jsonl
```

### Baseline Profiling & Session Labels (New Models / Checkpoints)

```bash
# Profile behavior & fingerprints grouped by (model, effort, atis-latch) over the last 7 days:
python3 ~/.claude/hooks/routing_watch.py --profile 168

# Save a baseline snapshot (enables one-time alerts for new models, atis-latch arms, and signature epochs):
python3 ~/.claude/hooks/routing_watch.py --baseline save opus-5-5-dec21 336

# Backfill & inspect probable routing labels for past sessions:
python3 ~/.claude/hooks/routing_watch.py --backfill 336
python3 ~/.claude/hooks/routing_watch.py --labels 168
```

### Automatic Agent Setup

Give [`AGENT_SETUP.md`](AGENT_SETUP.md) to any coding agent (Claude Code, Codex, etc.) to install and verify the hooks in one shot.
