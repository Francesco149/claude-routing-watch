# Detecting Silent Mid-Session Opus Routing Flips (`xhigh = 25` vs `xhigh = 40`) — 44.5 Hours of JSONL Data + Open-Source Watch Hook

**TL;DR:** Across 44.5 hours (28 sessions, 5,152 Opus `xhigh` requests), I caught a **silent mid-session server-side routing flip** at **`2026-12-20 20:00:00 UTC`** that switched active sessions from the fast/sharp `xhigh = 25` routing back to the slower/sloppier `xhigh = 40` routing — with **zero change** to `model`, `effort`, `speed`, `service_tier`, or `inference_geo` in the API response.

You *can* detect it reliably from your local Claude Code `.jsonl` logs with **three independent fingerprints** (repo + drop-in hook link below).

---

### The 3 Fingerprints

1. **Exact mid-session flip marker (to the second):**
   At `20:00:43Z` and `20:00:46Z`, two completely independent active sessions (only 0.8–1.4 min after their previous turns) **simultaneously suffered a 100% prompt cache wipe** (`cache_read = 0`, `cache_create = 612k / 705k`, `diagnostics.cache_miss_reason = "messages_changed"`). Not even the ~13k system prompt hit cache. Those were the **only two** non-compaction full cache wipes in the entire 44.5-hour window.

2. **Warm cache-hit TTFT cliff above 500k context (zero overlap):**
   Measuring exact warm TTFT (`(first_thinking_ts - api_request.timestamp) - thinkingDurationMs/1000` on cache-hit turns):
   - **`xhigh = 25` (`12/19 03:29Z – 12/20 20:00Z`):**
     - `500–700k` ctx: **`1.30s`** `[p10–p90: 1.0–1.8s]` (n=1,043)
     - `700–1000k` ctx: **`1.55s`** `[p10–p90: 1.1–2.2s]` (n=816)
   - **`xhigh = 40` (`12/20 20:00Z – 23:53Z`):**
     - `500–700k` ctx: **`4.12s`** `[p10–p90: 3.3–5.7s]` (n=126)
     - `700–1000k` ctx: **`6.01s`** `[p10–p90: 4.6–7.5s]` (n=107)
   - Even inside a single session that started after `20:00Z`, warm TTFT stayed `0.89s` up to `500k` and jumped vertically to `3.99s` the instant context crossed `500k`.

3. **Zero-thinking rate & throughput (works under 500k too):**
   - `thinking_tokens == 0` jumps from **14.1%** (`xhigh = 25`) to **30–36%** (`xhigh = 40`) — it literally skips thinking on a third of turns.
   - Median thinking tokens/turn drops **~40%** (`208 → 126`), thinking speed drops (`106.6 → 78–95 tok/s`), and wall-clock output speed gets cut roughly in half above 500k (`118 → 55–76 tok/s`).

Same session, same task, before vs. after `20:00:00 UTC`:
- **Session A:** Warm TTFT `1.18s → 5.08s` | Wall tok/s `117 → 56` | 0%-thinking `13% → 31%`
- **Session B:** Warm TTFT `1.44s → 6.33s` | Wall tok/s `113 → 55` | 0%-thinking `15% → 30%`

---

### Free Hook + Audit Tool

I packaged a zero-dependency Python hook (`routing_watch.py`) + agent setup guide (`AGENT_SETUP.md`) that:
- **`SessionStart` (~32 tokens):** asks Opus `xhigh` to verify its numeric effort level == `25` on turn 1 and warn immediately if not.
- **`PostToolUse` + `Stop` (0 tokens when healthy, <5 ms incremental tail):** alerts once mid-session on unexplained full cache wipes, `>500k` warm-TTFT cliffs, zero-thinking/speed shifts, or signature/protocol/model A/B drift.
- **CLI mode:** `python3 routing_watch.py --recent 48` to audit your past sessions and see which ones got flipped so you can review their commits.

Repo: https://github.com/Francesco149/claude-routing-watch
