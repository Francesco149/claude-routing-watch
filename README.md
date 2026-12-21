# claude-routing-watch

https://github.com/user-attachments/assets/3da47331-604e-41a3-8a58-2a39027f1f00

Empirical forensics and lightweight Claude Code hooks for detecting **silent server-side model/routing flips**, **compute starvation**, and **stealth A/B tests** in Claude Code JSONL transcripts.

---

## Empirical Findings (Dec 19–21, 2026 — 44.5 Hours, 28 Sessions, 5,152 Opus `xhigh` Requests)

During a 44.5-hour window (`2026-12-19 03:29 UTC` → `2026-12-20 23:53 UTC`), two distinct server-side Opus `xhigh` routings were observed under the **exact same model ID and API metadata**:
- **Routing A (`xhigh` reports numeric reasoning effort = `25`)**: fast, thorough, consistent warm cache-hit TTFT even up to 1M context.
- **Routing B (`xhigh` reports numeric reasoning effort = `40`)**: noticeably sloppier, skips thinking on ~1/3 of turns, and exhibits a sharp warm-TTFT cliff above 500k context.

At **`2026-12-20 20:00:00 UTC`**, the backend silently flipped **mid-session** from Routing A (`25`) → Routing B (`40`) across active sessions.

### What did NOT change in the JSONL metadata
Static fields remained identical across both routings:
- `message.model`, `requestedModel`, `effort`, `perTurnEffort`
- `usage.speed` (`"standard"`), `usage.service_tier` (`"standard"`), `usage.inference_geo` (`"global"`)
- `api-request-route`, `atis-latch`, `thinking.signature` protobuf header

### Three Independent Signatures That Reliably Separate Them

#### 1. Exact Mid-Session Flip Marker: Simultaneous 0-Byte Full Prompt Cache Wipe
When the backend switches checkpoints/clusters mid-session, even the cached system prompt (~13k tokens) misses completely (`cache_read_input_tokens == 0`, `cache_creation_input_tokens == full_context`) with `diagnostics.cache_miss_reason.type == "messages_changed"` on a normal turn (`<50 min` gap, not compaction).

Across all 44.5 hours, **only two** non-compaction full cache wipes occurred — **simultaneously right after `20:00:00 UTC`**:

| Anonymized Session | Timestamp (UTC) | Gap Since Prev Turn | Context Before | `cache_read` | `cache_create` | `diagnostics.cache_miss_reason` |
|---|---|---|---|---|---|---|
| Session A (active) | `2026-12-20 20:00:43Z` | 0.8 min | 607k | **0k** | **612k** | `messages_changed` (353k missed) |
| Session B (active) | `2026-12-20 20:00:46Z` | 1.4 min | 703k | **0k** | **705k** | `messages_changed` (399k missed) |

*(A mirror image occurred when switching onto Routing A at `2026-12-19 03:30Z`: three active sessions simultaneously logged `messages_changed` cache wipes at `03:31:50Z`, `03:34:43Z`, and `03:37:14Z`.)*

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

---

## Included Hook: `routing_watch.py`

A zero-dependency Python 3 script (standard library only) that plugs into Claude Code's `SessionStart`, `PostToolUse`, and `Stop` hooks:

- **`SessionStart`** (~32 tokens): tells Opus `xhigh` sessions to check their numeric reasoning effort level on turn 1 and warn immediately if it isn't `25`.
- **`PostToolUse` + `Stop`** (0 tokens when healthy, incremental byte-offset tail in `<5 ms`):
  1. **Unexplained mid-session full cache wipe** (`cache_read == 0`, `cache_create >= 80%` of `prev_ctx >= 50k`, `<50m` gap)
  2. **Warm-TTFT cliff above 500k** (4 consecutive warm cache hits `>= 2.8s`)
  3. **Thinking speed shift** (rolling 20-turn median `< 76 tok/s` on `xhigh` / `< 65` on `medium`, or `> 155 tok/s` for stealth faster/smaller models)
  4. **Zero-thinking rate & depth shift** on `xhigh` (rolling 40-turn zero-thinking `>= 38%`, or median thinking tokens `< 50` / `> 1000`)
  5. **Protocol / stealth A/B drift** (`model` mismatch/swap, `thinking.signature` protobuf header drift, `speed`/`service_tier`/`inference_geo`/`fallback_credit` changes, mid-session `betas`/`atis-latch`/`api-request-route` changes)

### Manual CLI Audit

```bash
# Audit all sessions modified in the last 48 hours:
python3 ~/.claude/hooks/routing_watch.py --recent 48

# Audit a single transcript:
python3 ~/.claude/hooks/routing_watch.py --check /path/to/session.jsonl
```

# Audit different effort levels:
python3 ~/.claude/hooks/routing_watch.py --effort=medium|high|xhigh
```

### Automatic Agent Setup

Give [`AGENT_SETUP.md`](AGENT_SETUP.md) to any coding agent (Claude Code, Codex, etc.) to install and verify the hooks in one shot.
