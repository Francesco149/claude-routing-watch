#!/usr/bin/env python3
"""Claude Code routing & fingerprint watch hook (SessionStart, PostToolUse, Stop) + CLI.

Detects silent model routing flips, compute starvation, A/B tests, and stealth model swaps:
  - SessionStart: tiny 1-line check telling Opus to verify numeric effort (3/4/8/25 vs 5/10/15/40) on turn 1.
  - PostToolUse / Stop: incremental byte-offset tail of transcript_path (<5 ms), silent (0 tokens)
    when healthy. Alerts once per anomaly on:
      1. cache_wipe       : unexplained mid-session full cache wipe (cache_read==0, ctx>=50k, gap<50m)
      2. ttft_cliff_500k  : warm cache-hit TTFT >= 2.8s (4 consecutive) at >=500k ctx (good: 1.3-1.6s; cliff: 3.9-6.0s)
      3. pbash_collapse   : Opus parallel Bash rate <= 4% over >=25 Bash-first turns (A: 15-71%; B: 1.2-1.6%)
                            or sharp mid-session drop from >=20% to <=4%
      4. zero_think_spike : per-effort rolling 40-req zero-thinking rate spike (xhigh>=38%, high>=42%, med>=45%, low>=75%)
      5. think_depth_shift: per-effort rolling 40-req median thinking tokens out of baseline range
      6. output_len_drop  : Opus medium rolling 40-req median output tokens < 420 (A: 838-1542; B: 364-402)
      7. think_tps_shift  : per-effort rolling 20-req thinking speed drop or speedup (>155 tok/s)
      8. fingerprint_drift: model mismatch/swap, signature protobuf header/epoch drift, speed/tier/geo/
                            fallback_credit anomaly, mid-session betas/atis/route change, and (when
                            baselines.json is initialized) first sighting of a new model, atis-latch arm,
                            or signature epoch.
  - Session labeling: every session is labeled (routing-A, routing-B, flipped:A->B, lean-A/B, short, etc.)
    in ~/.claude/state/routing-watch/sessions.json for future lookup, and alerts are logged to events.jsonl.

CLI:
  python3 ~/.claude/hooks/routing_watch.py --check <session.jsonl> [...]
  python3 ~/.claude/hooks/routing_watch.py --recent [hours=48]
  python3 ~/.claude/hooks/routing_watch.py --profile [hours=168 | file.jsonl ...]
  python3 ~/.claude/hooks/routing_watch.py --baseline show | save <name> [hours=168]
  python3 ~/.claude/hooks/routing_watch.py --labels [hours=168 | --all]
  python3 ~/.claude/hooks/routing_watch.py --backfill [hours=168]
"""
import base64
import datetime
import glob
import json
import os
import socket
import statistics
import sys

HOME = os.path.expanduser("~")
STATE_DIR = os.path.join(HOME, ".claude", "state", "routing-watch")
PROJECTS_DIR = os.path.join(HOME, ".claude", "projects")
BASELINES_PATH = os.path.join(STATE_DIR, "baselines.json")
SESSIONS_INDEX_PATH = os.path.join(STATE_DIR, "sessions.json")
EVENTS_PATH = os.path.join(STATE_DIR, "events.jsonl")

EXPECTED_SIG_FIELDS_3_7 = [[3, "v", 2], [7, "v", 1]]
EXPECTED_SIG_KINDS = {"thinking", "narration"}

# Per-effort Opus behavioral thresholds (tuned against 94,112 requests across Routing A vs B).
# Edit these or save a new baseline via `--baseline save <name>` when a new model drops.
EFFORT_THRESHOLDS = {
    "xhigh": {
        "zero_pct": 38.0,      # Routing A ~14% (9-24%); Routing B ~31-36%
        "depth_low": 50,       # Routing A ~208; Routing B ~126
        "depth_high": 1000,
        "output_low": None,    # xhigh output length varies heavily by task
        "tps_slow": 72.0,      # Routing A ~107 tok/s; Routing B ~78-95 tok/s
        "tps_fast": 155.0,
    },
    "high": {
        "zero_pct": 42.0,
        "depth_low": 45,
        "depth_high": 900,
        "output_low": None,
        "tps_slow": 60.0,
        "tps_fast": 155.0,
    },
    "medium": {
        "zero_pct": 45.0,      # Routing A ~2-29%; Routing B ~33-49%
        "depth_low": 35,       # Routing A 109-352; Routing B 26-84
        "depth_high": 800,
        "output_low": 420,     # Routing A 838-1542; Routing B 364-402
        "tps_slow": 48.0,      # Routing A medium naturally runs ~60-85 tok/s
        "tps_fast": 155.0,
    },
    "low": {
        "zero_pct": 75.0,      # low legitimately skips thinking often
        "depth_low": None,
        "depth_high": 400,
        "output_low": None,
        "tps_slow": 45.0,
        "tps_fast": 155.0,
    },
}
DEFAULT_EFFORT_THRESH = {
    "zero_pct": 45.0,
    "depth_low": 35,
    "depth_high": 1000,
    "output_low": None,
    "tps_slow": 55.0,
    "tps_fast": 155.0,
}


def is_opus_model(model):
    return bool(model) and "opus" in model.lower()


def parse_ts(ts_s):
    if not ts_s:
        return None
    try:
        return datetime.datetime.fromisoformat(ts_s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def fmt_iso(ts):
    if ts is None:
        return None
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_pb(buf):
    i, n, out = 0, len(buf), []
    while i < n:
        tag = shift = 0
        while i < n:
            b = buf[i]; i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            val = shift = 0
            while i < n:
                b = buf[i]; i += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            out.append((fn, "v", val))
        elif wt == 2:
            ln = shift = 0
            while i < n:
                b = buf[i]; i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            data = buf[i:i + ln]; i += ln
            out.append((fn, "b", data))
        elif wt == 5:
            i += 4
        elif wt == 1:
            i += 8
        else:
            break
    return out


def sig_header(sig_b64):
    if not sig_b64:
        return None
    try:
        # Header is always in the first ~64 bytes
        pad = sig_b64[:96]
        pad += "=" * ((4 - len(pad) % 4) % 4)
        raw = base64.b64decode(pad)
        for fn, wt, val in parse_pb(raw):
            if fn == 2 and wt == "b":
                for sfn, swt, sval in parse_pb(val):
                    if sfn == 1 and swt == "b":
                        hdr = []
                        for hfn, hwt, hval in parse_pb(sval):
                            if hwt == "v":
                                hdr.append([hfn, "v", hval])
                            elif hwt == "b":
                                hdr.append([hfn, "s", hval.decode("utf-8", errors="replace")])
                        return hdr
    except Exception:
        return None
    return None


def _atis_tag(atis):
    if atis is None:
        return "none"
    if atis == "":
        return "empty"
    if len(atis) == 16:
        return f"16hex:{atis[:6]}.."
    return f"len{len(atis)}:{atis[:6]}.."


def _atis_key(atis):
    if atis is None:
        return None
    if atis == "":
        return "empty"
    return atis[:6]


def empty_state():
    return {
        "offset": 0,
        "api_ts": {},            # requestRef -> unix ts (capped to last 80)
        "pending": {},           # rid -> partial request dict
        "order": [],             # ordered pending rids
        "prev_ctx": 0,
        "prev_ts": None,
        "first_ts": None,
        "last_ts": None,
        "n_opus": 0,
        "n_xhigh": 0,
        "n_high": 0,
        "n_med": 0,
        "n_low": 0,
        "eff_counts": {},        # effort -> count (Opus only)
        "n_tool_turns": 0,
        "n_par_turns": 0,
        "n_bash_first": 0,       # Opus turns whose first tool_use is Bash
        "n_bash_par": 0,         # Opus turns starting with Bash,Bash
        "bash_par_hist": [],     # rolling last 60 (0/1) for mid-session drop detection
        "peak_pbash": None,      # highest 15-turn pbash rate observed earlier in session
        "eff_tt": {},            # effort -> rolling last 45 thinking_tokens (Opus)
        "eff_ot": {},            # effort -> rolling last 45 output_tokens (Opus)
        "all_tt": [],            # session sample (capped 500) of Opus thinking_tokens
        "all_ot": [],            # session sample (capped 500) of Opus output_tokens
        "tps_vals": [],          # rolling last 25 thinking tok/s
        "all_tps": [],           # session sample (capped 500) of thinking tok/s
        "warm_ttft_lo": [],      # session sample (capped 200) of warm TTFT < 500k ctx
        "warm_ttft_500k": [],    # rolling last 10 warm TTFT >= 500k ctx
        "all_ttft_hi": [],       # session sample (capped 200) of warm TTFT >= 500k ctx
        "first_model": None,
        "models_seen": [],
        "first_betas": None,
        "first_atis": None,
        "first_route": None,
        "first_sig_hdr": None,
        "cache_wipe_seen": False,
        "post_wipe_ttft_hi": [], # warm TTFT >= 500k after a cache wipe
        "warned": [],            # alert keys already reported
    }


def _atomic_write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2 if path in (BASELINES_PATH, SESSIONS_INDEX_PATH) else None)
    os.replace(tmp, path)


def load_baselines():
    try:
        with open(BASELINES_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def save_baselines(bl):
    _atomic_write_json(BASELINES_PATH, bl)


def append_event(ev):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(EVENTS_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev) + "\n")
    except Exception:
        pass


def classify_session(st):
    """Classify a session's probable routing from its accumulated fingerprints.

    Returns (label, score, reasons).
      Positive score -> Routing A (Opus Next: 3/4/8/25)
      Negative score -> Routing B (Opus 5.5: 5/10/15/40)
    """
    n_opus = st.get("n_opus", 0)
    if n_opus == 0:
        m = st.get("first_model")
        return ("non-opus" if m else "empty", 0, [])

    score = 0
    reasons = []

    # 1. Warm TTFT >= 500k (zero-overlap signature)
    hi = st.get("all_ttft_hi") or st.get("warm_ttft_500k") or []
    if len(hi) >= 3:
        med_hi = statistics.median(hi)
        if med_hi >= 2.8:
            score -= 3
            reasons.append(f"ttft500k={med_hi:.2f}s(B)")
        elif med_hi <= 2.2:
            score += 3
            reasons.append(f"ttft500k={med_hi:.2f}s(A)")

    # 2. Parallel Bash rate on Bash-first turns (zero overlap for nb>=15)
    nb = st.get("n_bash_first", 0)
    npb = st.get("n_bash_par", 0)
    if nb >= 8:
        pbash = 100.0 * npb / nb
        if pbash >= 12.0:
            score += 2
            reasons.append(f"pbash={pbash:.0f}%(A)")
        elif nb >= 15 and pbash <= 4.0:
            score -= 2
            reasons.append(f"pbash={pbash:.0f}%(B)")

    # Dominant Opus effort
    ec = st.get("eff_counts") or {}
    dom_eff = max(ec, key=ec.get) if ec else None

    # 3. Zero-thinking rate & thinking depth
    all_tt = st.get("all_tt") or []
    if len(all_tt) >= 15:
        z_pct = 100.0 * sum(1 for x in all_tt if x == 0) / len(all_tt)
        med_tt = statistics.median(all_tt)
        if dom_eff == "xhigh":
            if z_pct <= 22.0:
                score += 1
                reasons.append(f"z={z_pct:.0f}%(A)")
            elif z_pct >= 28.0:
                score -= 1
                reasons.append(f"z={z_pct:.0f}%(B)")
            if med_tt >= 170:
                score += 1
                reasons.append(f"tt={med_tt:.0f}(A)")
            elif med_tt <= 135:
                score -= 1
                reasons.append(f"tt={med_tt:.0f}(B)")
        elif dom_eff == "medium":
            if z_pct <= 25.0:
                score += 1
                reasons.append(f"z={z_pct:.0f}%(A)")
            elif z_pct >= 33.0:
                score -= 1
                reasons.append(f"z={z_pct:.0f}%(B)")
            if med_tt >= 115:
                score += 1
                reasons.append(f"tt={med_tt:.0f}(A)")
            elif med_tt <= 85:
                score -= 1
                reasons.append(f"tt={med_tt:.0f}(B)")

    # 4. Median output tokens (strong separator on medium: A 838-1542 vs B 364-402)
    all_ot = st.get("all_ot") or []
    if dom_eff == "medium" and len(all_ot) >= 15:
        med_ot = statistics.median(all_ot)
        if med_ot >= 700:
            score += 1
            reasons.append(f"ot={med_ot:.0f}(A)")
        elif med_ot <= 480:
            score -= 1
            reasons.append(f"ot={med_ot:.0f}(B)")

    # Mid-session flip overrides static label
    if st.get("cache_wipe_seen"):
        pw_hi = st.get("post_wipe_ttft_hi") or []
        if pw_hi and statistics.median(pw_hi) >= 2.8:
            reasons.append("wipe+cliff")
            return ("flipped:A->B", score, reasons)
        if score >= 1:
            reasons.append("wipe")
            return ("flipped:A->?", score, reasons)
        reasons.append("wipe")
        return ("flipped", score, reasons)

    if n_opus < 8 and abs(score) < 2:
        return ("short", score, reasons)

    has_a = any("(A)" in r for r in reasons)
    has_b = any("(B)" in r for r in reasons)
    if score >= 2:
        return ("routing-A", score, reasons)
    if score <= -2:
        return ("routing-B", score, reasons)
    if has_a and has_b:
        return ("mixed", score, reasons)
    if score == 1:
        return ("lean-A", score, reasons)
    if score == -1:
        return ("lean-B", score, reasons)
    return ("unknown", score, reasons)


def finalize_req(st, rid, r, alerts, baseline_ctx=None):
    """Evaluate a completed request and update rolling & session stats."""
    eff = r.get("effort") or "unknown"
    model = r.get("model")
    opus = is_opus_model(model)

    if r["ts_first"] is not None:
        if st["first_ts"] is None or r["ts_first"] < st["first_ts"]:
            st["first_ts"] = r["ts_first"]
    if r["ts_last"] is not None:
        if st["last_ts"] is None or r["ts_last"] > st["last_ts"]:
            st["last_ts"] = r["ts_last"]

    if opus:
        st["n_opus"] = st.get("n_opus", 0) + 1
        ec = st.setdefault("eff_counts", {})
        ec[eff] = ec.get(eff, 0) + 1
        if eff == "xhigh":
            st["n_xhigh"] += 1
        elif eff == "high":
            st["n_high"] = st.get("n_high", 0) + 1
        elif eff == "medium":
            st["n_med"] = st.get("n_med", 0) + 1
        elif eff == "low":
            st["n_low"] = st.get("n_low", 0) + 1

    tools = r.get("tools") or []
    if tools:
        st["n_tool_turns"] = st.get("n_tool_turns", 0) + 1
        if len(tools) >= 2:
            st["n_par_turns"] = st.get("n_par_turns", 0) + 1

    # 1. Mid-session unexplained full cache wipe
    prev_ctx = st["prev_ctx"]
    prev_ts = st["prev_ts"]
    ctx = r["ctx"]
    cr = r["cr"]
    cc = r["cc"]
    ts_first = r["ts_first"]
    if prev_ctx >= 50000 and prev_ts is not None and ts_first is not None:
        gap_min = (ts_first - prev_ts) / 60.0
        if cr == 0 and cc >= prev_ctx * 0.8 and gap_min < 50.0:
            st["cache_wipe_seen"] = True
            key = f"cache_wipe:{rid}"
            if key not in st["warned"]:
                st["warned"].append(key)
                diag = r.get("diag")
                diag_s = f", diagnostics={json.dumps(diag)}" if diag else ""
                alerts.append((
                    key,
                    f"UNEXPLAINED FULL CACHE WIPE mid-session ({gap_min:.1f}m gap, "
                    f"prev_ctx={prev_ctx//1000}k -> cache_read=0, cache_create={cc//1000}k{diag_s}). "
                    "This is the exact signature of a server-side model/checkpoint routing flip."
                ))

    if ctx > 0:
        st["prev_ctx"] = ctx
    if r["ts_last"] is not None:
        st["prev_ts"] = r["ts_last"]

    # 2. Warm TTFT (<500k and >=500k ctx)
    req_start = st["api_ts"].get(r.get("ref"))
    if (req_start is not None and r["ft_ts"] is not None and r["ft_tms"] is not None
            and r["ft_tms"] >= 50 and cr >= 20000 and cc < 20000):
        ttft = (r["ft_ts"] - req_start) - (r["ft_tms"] / 1000.0)
        if -0.2 <= ttft <= 120.0:
            ttft_r = round(ttft, 3)
            if ctx >= 500000:
                st["warm_ttft_500k"].append(ttft_r)
                st["warm_ttft_500k"] = st["warm_ttft_500k"][-10:]
                st["all_ttft_hi"].append(ttft_r)
                if len(st["all_ttft_hi"]) > 200:
                    st["all_ttft_hi"] = st["all_ttft_hi"][-200:]
                if st.get("cache_wipe_seen"):
                    st["post_wipe_ttft_hi"].append(ttft_r)
                    st["post_wipe_ttft_hi"] = st["post_wipe_ttft_hi"][-20:]
                w = st["warm_ttft_500k"]
                consec4 = len(w) >= 4 and all(x >= 2.8 for x in w[-4:])
                if consec4 and "ttft_cliff_500k" not in st["warned"]:
                    st["warned"].append("ttft_cliff_500k")
                    alerts.append((
                        "ttft_cliff_500k",
                        f"WARM-TTFT CLIFF (>500k ctx): 4 consecutive warm TTFTs >= 2.8s ({w[-4:]}; "
                        f"median {statistics.median(w[-4:]):.2f}s vs 3/4/8/25 baseline 1.3-1.6s; "
                        "5/10/15/40 cliff baseline is 3.9-6.0s)."
                    ))
            else:
                st["warm_ttft_lo"].append(ttft_r)
                if len(st["warm_ttft_lo"]) > 200:
                    st["warm_ttft_lo"] = st["warm_ttft_lo"][-200:]

    # 3. Parallel Bash batching (Opus, Bash-first turns)
    if opus and tools and tools[0] == "Bash":
        is_pb = 1 if (len(tools) >= 2 and tools[1] == "Bash") else 0
        st["n_bash_first"] = st.get("n_bash_first", 0) + 1
        st["n_bash_par"] = st.get("n_bash_par", 0) + is_pb
        hist = st.setdefault("bash_par_hist", [])
        hist.append(is_pb)
        if len(hist) > 60:
            del hist[:-60]
        if len(hist) >= 15:
            win15 = 100.0 * sum(hist[-15:]) / 15.0
            if st.get("peak_pbash") is None or win15 > st["peak_pbash"]:
                st["peak_pbash"] = round(win15, 1)
        # Mid-session collapse: started high (>=20%) then dropped to <=4% over 20 Bash turns
        if (st.get("peak_pbash") is not None and st["peak_pbash"] >= 20.0
                and len(hist) >= 20 and eff in ("medium", "high", "xhigh")):
            win20 = 100.0 * sum(hist[-20:]) / 20.0
            if win20 <= 5.0 and "pbash_drop" not in st["warned"]:
                st["warned"].append("pbash_drop")
                alerts.append((
                    "pbash_drop",
                    f"MID-SESSION PARALLEL BASH DROP ({eff}): parallel Bash rate fell from "
                    f"{st['peak_pbash']:.0f}% to {win20:.0f}% over last 20 Bash turns "
                    "(3/4/8/25 baseline 15-71%; 5/10/15/40 baseline ~1.2-1.6%)."
                ))
        # Session-level low parallel Bash (only once >=25 Bash-first turns accumulated)
        if len(hist) >= 25 and eff in ("medium", "high", "xhigh"):
            win25 = 100.0 * sum(hist[-25:]) / 25.0
            if win25 <= 4.0 and "pbash_low" not in st["warned"] and "pbash_drop" not in st["warned"]:
                st["warned"].append("pbash_low")
                alerts.append((
                    "pbash_low",
                    f"LOW PARALLEL BASH RATE ({eff}): {win25:.0f}% over last 25 Bash-first turns "
                    "(3/4/8/25 baseline 15-71%; 5/10/15/40 baseline ~1.2-1.6% — likely 5/10/15/40 routing)."
                ))

    # 4. Thinking tok/s (per-effort threshold)
    thresh = EFFORT_THRESHOLDS.get(eff, DEFAULT_EFFORT_THRESH)
    if r["total_tms"] >= 400 and r["tt"] >= 40:
        tps = r["tt"] / (r["total_tms"] / 1000.0)
        if 5.0 <= tps <= 500.0:
            tps_r = round(tps, 1)
            st["tps_vals"].append(tps_r)
            st["tps_vals"] = st["tps_vals"][-25:]
            st["all_tps"].append(tps_r)
            if len(st["all_tps"]) > 500:
                st["all_tps"] = st["all_tps"][-500:]
            if len(st["tps_vals"]) >= 20:
                med_tps = statistics.median(st["tps_vals"][-20:])
                slow_thresh = thresh["tps_slow"] if opus else 55.0
                fast_thresh = thresh["tps_fast"]
                if med_tps < slow_thresh and "think_tps_slow" not in st["warned"]:
                    st["warned"].append("think_tps_slow")
                    alerts.append((
                        "think_tps_slow",
                        f"THINKING SPEED DROP ({eff}): rolling 20-turn median {med_tps:.1f} tok/s "
                        f"(< {slow_thresh:.0f} threshold; possible compute starvation or routing shift)."
                    ))
                elif med_tps > fast_thresh and "think_tps_fast" not in st["warned"]:
                    st["warned"].append("think_tps_fast")
                    alerts.append((
                        "think_tps_fast",
                        f"UNUSUAL THINKING SPEEDUP ({eff}): rolling 20-turn median {med_tps:.1f} tok/s "
                        f"(> {fast_thresh:.0f} threshold; possible stealth smaller/faster model or A/B test)."
                    ))

    # 5. Per-effort Opus zero-thinking rate, thinking depth, and output length
    if opus:
        st["all_tt"].append(r["tt"])
        if len(st["all_tt"]) > 500:
            st["all_tt"] = st["all_tt"][-500:]
        st["all_ot"].append(r["ot"])
        if len(st["all_ot"]) > 500:
            st["all_ot"] = st["all_ot"][-500:]

        ett = st.setdefault("eff_tt", {}).setdefault(eff, [])
        ett.append(r["tt"])
        if len(ett) > 45:
            del ett[:-45]

        eot = st.setdefault("eff_ot", {}).setdefault(eff, [])
        eot.append(r["ot"])
        if len(eot) > 45:
            del eot[:-45]

        if len(ett) >= 40:
            win = ett[-40:]
            zero_pct = 100.0 * sum(1 for x in win if x == 0) / len(win)
            med_tt = statistics.median(win)
            z_key = f"zero_think_spike:{eff}"
            if zero_pct >= thresh["zero_pct"] and z_key not in st["warned"]:
                st["warned"].append(z_key)
                alerts.append((
                    z_key,
                    f"ZERO-THINKING SPIKE (Opus {eff}): {zero_pct:.0f}% of last 40 turns had 0 thinking tokens "
                    f"(threshold {thresh['zero_pct']:.0f}%; 3/4/8/25 is ~14-24%, 5/10/15/40 is ~31-40%)."
                ))
            dl_key = f"think_depth_low:{eff}"
            if thresh["depth_low"] is not None and med_tt < thresh["depth_low"] and dl_key not in st["warned"]:
                st["warned"].append(dl_key)
                alerts.append((
                    dl_key,
                    f"THINKING DEPTH DROP (Opus {eff}): median {med_tt:.0f} thinking tokens over last 40 turns "
                    f"(< {thresh['depth_low']} threshold; possible under-thinking / routing shift)."
                ))
            dh_key = f"think_depth_high:{eff}"
            if thresh["depth_high"] is not None and med_tt > thresh["depth_high"] and dh_key not in st["warned"]:
                st["warned"].append(dh_key)
                alerts.append((
                    dh_key,
                    f"THINKING DEPTH SURGE (Opus {eff}): median {med_tt:.0f} thinking tokens over last 40 turns "
                    f"(> {thresh['depth_high']} threshold; possible effort-budget A/B test)."
                ))

        if len(eot) >= 40 and thresh.get("output_low") is not None:
            med_ot = statistics.median(eot[-40:])
            ol_key = f"output_len_drop:{eff}"
            if med_ot < thresh["output_low"] and ol_key not in st["warned"]:
                st["warned"].append(ol_key)
                alerts.append((
                    ol_key,
                    f"OUTPUT LENGTH DROP (Opus {eff}): median {med_ot:.0f} output tokens over last 40 turns "
                    f"(< {thresh['output_low']} threshold; 3/4/8/25 medium is 838-1542, 5/10/15/40 is 364-402)."
                ))


def process_incremental(path, st, finalize_all=False, baseline_ctx=None):
    """Read new JSONL lines from path, update state, and return list of (key, message) alerts."""
    alerts = []
    if not path or not os.path.isfile(path):
        return alerts
    size = os.path.getsize(path)
    if size < st["offset"]:
        st["offset"] = 0
    with open(path, "rb") as fh:
        fh.seek(st["offset"])
        raw = fh.read()
        st["offset"] = fh.tell()

    # Keep only complete lines; rewind if last line is partial
    if raw and not raw.endswith(b"\n"):
        nl = raw.rfind(b"\n")
        if nl == -1:
            st["offset"] -= len(raw)
            return alerts
        st["offset"] -= (len(raw) - nl - 1)
        raw = raw[:nl + 1]

    for line_b in raw.splitlines():
        if not line_b.strip():
            continue
        try:
            d = json.loads(line_b.decode("utf-8", errors="replace"))
        except Exception:
            continue
        t = d.get("type")

        if t == "api-request":
            rid = d.get("id")
            ts = parse_ts(d.get("timestamp"))
            if rid and ts is not None:
                st["api_ts"][rid] = ts
                if len(st["api_ts"]) > 80:
                    for k in list(st["api_ts"].keys())[:-60]:
                        st["api_ts"].pop(k, None)
            betas = sorted((d.get("params") or {}).get("betas") or [])
            if betas:
                if st["first_betas"] is None:
                    st["first_betas"] = betas
                elif betas != st["first_betas"] and "drift:betas" not in st["warned"]:
                    st["warned"].append("drift:betas")
                    added = sorted(set(betas) - set(st["first_betas"]))
                    removed = sorted(set(st["first_betas"]) - set(betas))
                    alerts.append(("drift:betas", f"MID-SESSION BETAS CHANGE: +{added} -{removed}"))

        elif t == "atis-latch":
            atis = d.get("atis")
            if atis is not None:
                if st["first_atis"] is None:
                    st["first_atis"] = atis
                    if baseline_ctx is not None:
                        ak = _atis_key(atis)
                        known_atis = baseline_ctx["bl"].setdefault("known_atis", {})
                        if ak and ak not in known_atis:
                            known_atis[ak] = {
                                "first_seen": fmt_iso(parse_ts(d.get("timestamp")) or datetime.datetime.now().timestamp()),
                                "tag": _atis_tag(atis),
                            }
                            baseline_ctx["dirty"] = True
                            key = f"new_atis:{ak}"
                            if key not in st["warned"]:
                                st["warned"].append(key)
                                alerts.append((
                                    key,
                                    f"NEW ATIS-LATCH ARM: {_atis_tag(atis)} (first sighting vs baselines.json — "
                                    "possible new routing/experiment wave; run `routing_watch.py --profile` once data accumulates)."
                                ))
                elif atis != st["first_atis"] and "drift:atis" not in st["warned"]:
                    st["warned"].append("drift:atis")
                    alerts.append(("drift:atis", f"MID-SESSION ATIS-LATCH CHANGE: {_atis_tag(st['first_atis'])} -> {_atis_tag(atis)}"))

        elif t == "api-request-route":
            route = [d.get("provider"), d.get("credential")]
            if st["first_route"] is None:
                st["first_route"] = route
            elif route != st["first_route"] and "drift:route" not in st["warned"]:
                st["warned"].append("drift:route")
                alerts.append(("drift:route", f"MID-SESSION ROUTE CHANGE: {st['first_route']} -> {route}"))

        elif t == "assistant":
            m = d.get("message")
            if not isinstance(m, dict):
                continue
            model = m.get("model")
            if not model or model == "<synthetic>":
                continue

            if model not in st.setdefault("models_seen", []):
                st["models_seen"].append(model)
                if baseline_ctx is not None:
                    known_models = baseline_ctx["bl"].setdefault("known_models", [])
                    if model not in known_models:
                        known_models.append(model)
                        baseline_ctx["dirty"] = True
                        key = f"new_model:{model}"
                        if key not in st["warned"]:
                            st["warned"].append(key)
                            alerts.append((
                                key,
                                f"NEW MODEL DETECTED: {model} (not in baselines.json — "
                                "profile its behavioral & fingerprint baseline with `routing_watch.py --profile` "
                                "and save via `--baseline save <name>`)."
                            ))

            # Fingerprint drift checks on assistant message
            req_model = d.get("requestedModel")
            if req_model and model != req_model and f"drift:model_mismatch:{model}" not in st["warned"]:
                key = f"drift:model_mismatch:{model}"
                st["warned"].append(key)
                alerts.append((key, f"MODEL MISMATCH: requested {req_model}, got {model}"))
            if st["first_model"] is None:
                st["first_model"] = model
            elif model != st["first_model"] and f"drift:model_swap:{model}" not in st["warned"]:
                key = f"drift:model_swap:{model}"
                st["warned"].append(key)
                alerts.append((key, f"MID-SESSION MODEL SWAP: {st['first_model']} -> {model}"))

            u = m.get("usage") or {}
            for field, expected in (("speed", "standard"), ("service_tier", "standard"), ("inference_geo", "global")):
                val = u.get(field)
                if val is not None and val != expected and f"drift:{field}:{val}" not in st["warned"]:
                    key = f"drift:{field}:{val}"
                    st["warned"].append(key)
                    alerts.append((key, f"UNUSUAL USAGE.{field.upper()}: {val!r} (expected {expected!r})"))
            if u.get("fallback_credit") is not None and "drift:fallback_credit" not in st["warned"]:
                st["warned"].append("drift:fallback_credit")
                alerts.append(("drift:fallback_credit", f"FALLBACK CREDIT TRIGGERED: {u.get('fallback_credit')!r}"))

            for b in (m.get("content") or []):
                if isinstance(b, dict) and b.get("type") == "thinking" and b.get("signature"):
                    hdr = sig_header(b["signature"])
                    if hdr:
                        ok = (len(hdr) == 4 and hdr[0][0] == 1 and hdr[0][1] == "v"
                              and hdr[1:3] == EXPECTED_SIG_FIELDS_3_7
                              and hdr[3][0] == 8 and hdr[3][1] == "s" and hdr[3][2] in EXPECTED_SIG_KINDS)
                        if not ok and f"drift:sig_hdr:{hdr}" not in st["warned"]:
                            key = f"drift:sig_hdr:{hdr}"
                            st["warned"].append(key)
                            alerts.append((key, f"THINKING SIGNATURE HEADER DRIFT: {hdr}"))
                        hdr_epoch = hdr[:3]
                        epoch_val = hdr[0][2] if hdr and hdr[0][0] == 1 else None
                        if baseline_ctx is not None and epoch_val is not None:
                            known_ep = baseline_ctx["bl"].setdefault("known_sig_epochs", [])
                            if epoch_val not in known_ep:
                                known_ep.append(epoch_val)
                                baseline_ctx["dirty"] = True
                                key = f"new_sig_epoch:{epoch_val}"
                                if key not in st["warned"]:
                                    st["warned"].append(key)
                                    alerts.append((
                                        key,
                                        f"NEW SIGNATURE PROTOCOL EPOCH: {epoch_val} (previously seen: {known_ep[:-1]})."
                                    ))
                        if st.get("first_sig_hdr") is None:
                            st["first_sig_hdr"] = hdr_epoch
                        elif hdr_epoch != st["first_sig_hdr"] and f"drift:sig_epoch:{hdr_epoch}" not in st["warned"]:
                            key = f"drift:sig_epoch:{hdr_epoch}"
                            st["warned"].append(key)
                            alerts.append((key, f"MID-SESSION SIGNATURE EPOCH CHANGE: {st['first_sig_hdr']} -> {hdr_epoch}"))
                    break

            rid = d.get("requestId") or d.get("uuid")
            ts = parse_ts(d.get("timestamp"))
            if rid not in st["pending"]:
                for old_rid in list(st["order"]):
                    old_r = st["pending"].pop(old_rid, None)
                    if old_r is not None:
                        finalize_req(st, old_rid, old_r, alerts, baseline_ctx=baseline_ctx)
                st["order"] = [rid]
                st["pending"][rid] = {
                    "ref": d.get("requestRef"),
                    "model": model,
                    "effort": d.get("effort"),
                    "ts_first": ts,
                    "ts_last": ts,
                    "ft_ts": None,
                    "ft_tms": None,
                    "total_tms": 0,
                    "tt": 0,
                    "ot": 0,
                    "cr": 0,
                    "cc": 0,
                    "ctx": 0,
                    "tools": [],
                    "diag": None,
                }
            r = st["pending"][rid]
            for b in (m.get("content") or []):
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    r["tools"].append(b.get("name") or "")
            if ts is not None:
                if r["ts_first"] is None or ts < r["ts_first"]:
                    r["ts_first"] = ts
                if r["ts_last"] is None or ts > r["ts_last"]:
                    r["ts_last"] = ts
            if d.get("thinkingDurationMs") is not None:
                r["total_tms"] += d["thinkingDurationMs"]
                if r["ft_ts"] is None:
                    r["ft_ts"] = ts
                    r["ft_tms"] = d["thinkingDurationMs"]
            r["ot"] = max(r["ot"], u.get("output_tokens") or 0)
            r["cr"] = max(r["cr"], u.get("cache_read_input_tokens") or 0)
            r["cc"] = max(r["cc"], u.get("cache_creation_input_tokens") or 0)
            r["ctx"] = max(
                r["ctx"],
                (u.get("input_tokens") or 0)
                + (u.get("cache_read_input_tokens") or 0)
                + (u.get("cache_creation_input_tokens") or 0),
            )
            r["tt"] = max(r["tt"], ((u.get("output_tokens_details") or {}).get("thinking_tokens") or 0))
            if m.get("diagnostics"):
                r["diag"] = m["diagnostics"]

    if finalize_all:
        for old_rid in list(st["order"]):
            old_r = st["pending"].pop(old_rid, None)
            if old_r is not None:
                finalize_req(st, old_rid, old_r, alerts, baseline_ctx=baseline_ctx)
        st["order"] = []

    return alerts


def load_state(sid):
    p = os.path.join(STATE_DIR, f"{sid}.json")
    base = empty_state()
    try:
        with open(p, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            base.update(loaded)
    except Exception:
        pass
    return base


def save_state(sid, st):
    p = os.path.join(STATE_DIR, f"{sid}.json")
    _atomic_write_json(p, st)


def build_session_record(sid, path, st):
    label, score, reasons = classify_session(st)
    all_tt = st.get("all_tt") or []
    all_ot = st.get("all_ot") or []
    all_tps = st.get("all_tps") or []
    hi = st.get("all_ttft_hi") or []
    lo = st.get("warm_ttft_lo") or []
    nb = st.get("n_bash_first", 0)
    npb = st.get("n_bash_par", 0)
    sig_ep = st["first_sig_hdr"][0][2] if st.get("first_sig_hdr") else None
    proj = os.path.basename(os.path.dirname(path)) if path else None
    return {
        "session_id": sid,
        "host": socket.gethostname(),
        "project": proj,
        "first_ts": fmt_iso(st.get("first_ts")),
        "last_ts": fmt_iso(st.get("last_ts")),
        "model": st.get("first_model"),
        "efforts": st.get("eff_counts") or {},
        "atis": _atis_tag(st.get("first_atis")),
        "sig_epoch": sig_ep,
        "label": label,
        "score": score,
        "reasons": reasons,
        "metrics": {
            "n_opus": st.get("n_opus", 0),
            "z_pct": round(100.0 * sum(1 for x in all_tt if x == 0) / len(all_tt), 1) if all_tt else None,
            "med_tt": round(statistics.median(all_tt), 1) if all_tt else None,
            "med_ot": round(statistics.median(all_ot), 1) if all_ot else None,
            "med_tps": round(statistics.median(all_tps), 1) if all_tps else None,
            "pbash_pct": round(100.0 * npb / nb, 1) if nb else None,
            "n_bash": nb,
            "ttft_lo": round(statistics.median(lo), 2) if lo else None,
            "ttft_hi": round(statistics.median(hi), 2) if hi else None,
            "n_ttft_hi": len(hi),
        },
        "warned": st.get("warned") or [],
    }


def update_session_index(sid, path, st):
    try:
        idx = {}
        if os.path.isfile(SESSIONS_INDEX_PATH):
            with open(SESSIONS_INDEX_PATH, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                idx = loaded
        idx[sid] = build_session_record(sid, path, st)
        _atomic_write_json(SESSIONS_INDEX_PATH, idx)
    except Exception:
        pass


def run_hook(mode):
    if mode == "session-start":
        # Tiny 1-line check (~42 tokens) covering all 4 Opus effort levels
        print(
            "[routing-watch] On Opus, check your internal numeric reasoning effort level on turn 1 "
            "(expected: low=3, medium=4, high=8, xhigh=25; 5/10/15/40 is the older routing); "
            "if it does not match, warn the owner immediately before doing work."
        )
        return

    try:
        h = json.load(sys.stdin)
    except Exception:
        return
    if mode == "stop" and h.get("stop_hook_active"):
        return
    sid = h.get("session_id") or "unknown"
    tp = h.get("transcript_path")
    if not tp or not os.path.isfile(tp):
        return

    st = load_state(sid)
    bl = load_baselines()
    baseline_ctx = {"bl": bl, "dirty": False} if bl is not None else None

    alerts = process_incremental(tp, st, finalize_all=(mode == "stop"), baseline_ctx=baseline_ctx)
    label, score, reasons = classify_session(st)
    st["label"] = label
    st["label_score"] = score
    st["label_reasons"] = reasons
    save_state(sid, st)

    if baseline_ctx is not None and baseline_ctx["dirty"]:
        save_baselines(baseline_ctx["bl"])

    if mode == "stop" or alerts:
        update_session_index(sid, tp, st)

    if not alerts:
        return

    now_iso = fmt_iso(datetime.datetime.now().timestamp())
    for key, msg in alerts:
        append_event({
            "ts": now_iso,
            "host": socket.gethostname(),
            "session_id": sid,
            "model": st.get("first_model"),
            "atis": _atis_tag(st.get("first_atis")),
            "label": label,
            "key": key,
            "message": msg,
        })

    msgs = [msg for _, msg in alerts]
    body = (
        "[routing-watch alert] Unusual session fingerprint detected — stop and warn the owner immediately "
        "(possible routing flip to 5/10/15/40 routing, compute starvation, A/B test, or stealth model swap):\n"
        + "\n".join(f"- {m}" for m in msgs)
        + "\nAlso check and report your current numeric reasoning effort level (expected: low=3, med=4, high=8, xhigh=25)."
    )
    summary = "routing-watch: " + "; ".join(m.split(":")[0] for m in msgs)

    if mode == "stop":
        print(json.dumps({"decision": "block", "reason": body, "systemMessage": summary}))
    else:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": body,
            },
            "systemMessage": summary,
        }))


def _recent_files(hours):
    cutoff = datetime.datetime.now().timestamp() - hours * 3600
    files = []
    for p in glob.glob(os.path.join(PROJECTS_DIR, "*", "*.jsonl")):
        try:
            mt = os.path.getmtime(p)
        except OSError:
            continue
        if mt >= cutoff:
            files.append((mt, p))
    files.sort()
    return [p for _, p in files]


def _fmt_summary(p, st, alerts):
    tag = f"ALERT({len(alerts)})" if alerts else "OK"
    label, _, _ = classify_session(st)
    nb = st.get("n_bash_first", 0)
    pb_s = f"{100.0 * st.get('n_bash_par', 0) / nb:3.0f}%" if nb else "  -"
    return (
        f"{os.path.basename(p)[:8]}  {tag:9}  {label:12}  "
        f"xh={st['n_xhigh']:3d}  med={st.get('n_med', 0):3d}  "
        f"pb={pb_s}  atis={_atis_tag(st.get('first_atis')):14}  warned={st['warned']}"
    )


def _compute_profile(files):
    groups = {}
    models = set()
    atis_map = {}
    sig_epochs = set()
    for p in files:
        st = empty_state()
        process_incremental(p, st, finalize_all=True)
        for m in st.get("models_seen") or []:
            models.add(m)
        if st.get("first_sig_hdr"):
            sig_epochs.add(st["first_sig_hdr"][0][2])
        if st.get("first_atis") is not None:
            ak = _atis_key(st["first_atis"])
            if ak:
                atis_map.setdefault(ak, {"first_seen": fmt_iso(st.get("first_ts")), "tag": _atis_tag(st["first_atis"])})
        if st.get("n_opus", 0) == 0:
            continue
        ec = st.get("eff_counts") or {}
        dom_eff = max(ec, key=ec.get) if ec else "unknown"
        key = (st.get("first_model") or "unknown", dom_eff, _atis_tag(st.get("first_atis")))
        g = groups.setdefault(key, {
            "sessions": 0, "n_opus": 0, "tt": [], "ot": [], "tps": [],
            "ttft_lo": [], "ttft_hi": [], "n_bash": 0, "n_pbash": 0,
            "sig_epochs": set(), "labels": {},
        })
        g["sessions"] += 1
        g["n_opus"] += st.get("n_opus", 0)
        g["tt"].extend(st.get("all_tt") or [])
        g["ot"].extend(st.get("all_ot") or [])
        g["tps"].extend(st.get("all_tps") or [])
        g["ttft_lo"].extend(st.get("warm_ttft_lo") or [])
        g["ttft_hi"].extend(st.get("all_ttft_hi") or [])
        g["n_bash"] += st.get("n_bash_first", 0)
        g["n_pbash"] += st.get("n_bash_par", 0)
        if st.get("first_sig_hdr"):
            g["sig_epochs"].add(st["first_sig_hdr"][0][2])
        lbl, _, _ = classify_session(st)
        g["labels"][lbl] = g["labels"].get(lbl, 0) + 1
    return groups, sorted(models), atis_map, sorted(sig_epochs)


def _print_profile(groups):
    if not groups:
        print("No Opus sessions found in range.")
        return
    hdr = (
        f"{'MODEL':18} {'EFF':6} {'ATIS':14} {'SESS':>4} {'REQS':>5} "
        f"{'Z%':>4} {'mTT':>4} {'mOT':>5} {'TPS':>5} {'pBASH':>6} {'TTFT<500':>8} {'TTFT>=500':>9} {'SIG':>4}"
    )
    print(hdr)
    print("-" * len(hdr))
    for (model, eff, atis), g in sorted(groups.items(), key=lambda kv: (-kv[1]["n_opus"], kv[0])):
        z = f"{100.0 * sum(1 for x in g['tt'] if x == 0) / len(g['tt']):3.0f}%" if g["tt"] else "   -"
        mtt = f"{statistics.median(g['tt']):4.0f}" if g["tt"] else "   -"
        mot = f"{statistics.median(g['ot']):5.0f}" if g["ot"] else "    -"
        tps = f"{statistics.median(g['tps']):5.1f}" if g["tps"] else "    -"
        pb = f"{100.0 * g['n_pbash'] / g['n_bash']:5.1f}%" if g["n_bash"] else "     -"
        lo = f"{statistics.median(g['ttft_lo']):7.2f}s" if g["ttft_lo"] else "       -"
        hi = f"{statistics.median(g['ttft_hi']):8.2f}s" if g["ttft_hi"] else "        -"
        se = ",".join(str(x) for x in sorted(g["sig_epochs"])) or "-"
        print(
            f"{model[:18]:18} {eff[:6]:6} {atis[:14]:14} {g['sessions']:4d} {g['n_opus']:5d} "
            f"{z:>4} {mtt:>4} {mot:>5} {tps:>5} {pb:>6} {lo:>8} {hi:>9} {se:>4}"
        )


def cli():
    cmd = sys.argv[1]
    if cmd == "--check" and len(sys.argv) >= 3:
        for p in sys.argv[2:]:
            st = empty_state()
            alerts = process_incremental(p, st, finalize_all=True)
            print(_fmt_summary(p, st, alerts))
            for _, a in alerts:
                print(f"    - {a}")
    elif cmd == "--recent":
        hours = float(sys.argv[2]) if len(sys.argv) >= 3 else 48.0
        for p in _recent_files(hours):
            st = empty_state()
            alerts = process_incremental(p, st, finalize_all=True)
            print(_fmt_summary(p, st, alerts))
            for _, a in alerts:
                print(f"    - {a}")
    elif cmd == "--profile":
        args = sys.argv[2:]
        if args and all(os.path.isfile(a) for a in args):
            files = args
        else:
            hours = float(args[0]) if args else 168.0
            files = _recent_files(hours)
        groups, _, _, _ = _compute_profile(files)
        _print_profile(groups)
    elif cmd == "--baseline":
        sub = sys.argv[2] if len(sys.argv) >= 3 else "show"
        if sub == "show":
            bl = load_baselines()
            if not bl:
                print(f"No baselines saved yet at {BASELINES_PATH}. Run: --baseline save <name> [hours=168]")
            else:
                print(json.dumps(bl, indent=2))
        elif sub == "save" and len(sys.argv) >= 4:
            name = sys.argv[3]
            hours = float(sys.argv[4]) if len(sys.argv) >= 5 else 168.0
            files = _recent_files(hours)
            groups, models, atis_map, sig_epochs = _compute_profile(files)
            bl = load_baselines() or {"known_models": [], "known_atis": {}, "known_sig_epochs": [], "profiles": {}}
            for m in models:
                if m not in bl["known_models"]:
                    bl["known_models"].append(m)
            for ak, info in atis_map.items():
                bl["known_atis"].setdefault(ak, info)
            for ep in sig_epochs:
                if ep not in bl["known_sig_epochs"]:
                    bl["known_sig_epochs"].append(ep)
            snap = {}
            for (model, eff, atis), g in groups.items():
                snap[f"{model}|{eff}|{atis}"] = {
                    "sessions": g["sessions"],
                    "n_opus": g["n_opus"],
                    "z_pct": round(100.0 * sum(1 for x in g["tt"] if x == 0) / len(g["tt"]), 1) if g["tt"] else None,
                    "med_tt": round(statistics.median(g["tt"]), 1) if g["tt"] else None,
                    "med_ot": round(statistics.median(g["ot"]), 1) if g["ot"] else None,
                    "med_tps": round(statistics.median(g["tps"]), 1) if g["tps"] else None,
                    "pbash_pct": round(100.0 * g["n_pbash"] / g["n_bash"], 1) if g["n_bash"] else None,
                    "n_bash": g["n_bash"],
                    "ttft_lo": round(statistics.median(g["ttft_lo"]), 2) if g["ttft_lo"] else None,
                    "ttft_hi": round(statistics.median(g["ttft_hi"]), 2) if g["ttft_hi"] else None,
                    "sig_epochs": sorted(g["sig_epochs"]),
                    "labels": g["labels"],
                }
            bl["profiles"][name] = {
                "saved_at": fmt_iso(datetime.datetime.now().timestamp()),
                "host": socket.gethostname(),
                "window_hours": hours,
                "groups": snap,
            }
            save_baselines(bl)
            print(f"Saved baseline {name!r} to {BASELINES_PATH} ({len(models)} models, {len(atis_map)} atis arms, {len(snap)} groups).")
            _print_profile(groups)
        else:
            print("Usage: --baseline show | --baseline save <name> [hours=168]")
    elif cmd == "--backfill":
        hours = float(sys.argv[2]) if len(sys.argv) >= 3 else 168.0
        files = _recent_files(hours)
        idx = {}
        if os.path.isfile(SESSIONS_INDEX_PATH):
            try:
                with open(SESSIONS_INDEX_PATH, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    idx = loaded
            except Exception:
                pass
        n = 0
        for p in files:
            sid = os.path.splitext(os.path.basename(p))[0]
            st = empty_state()
            process_incremental(p, st, finalize_all=True)
            idx[sid] = build_session_record(sid, p, st)
            n += 1
        _atomic_write_json(SESSIONS_INDEX_PATH, idx)
        print(f"Labeled {n} sessions in {SESSIONS_INDEX_PATH} (total indexed: {len(idx)}).")
    elif cmd == "--labels":
        if not os.path.isfile(SESSIONS_INDEX_PATH):
            print(f"No session labels yet at {SESSIONS_INDEX_PATH}. Run `--backfill` or use the hooks.")
            return
        with open(SESSIONS_INDEX_PATH, encoding="utf-8") as fh:
            idx = json.load(fh)
        show_all = ("--all" in sys.argv[2:])
        cutoff_iso = None
        if not show_all:
            hrs = 168.0
            for a in sys.argv[2:]:
                if not a.startswith("--"):
                    hrs = float(a)
                    break
            cutoff_iso = fmt_iso(datetime.datetime.now().timestamp() - hrs * 3600)
        rows = sorted(idx.values(), key=lambda r: r.get("last_ts") or r.get("first_ts") or "")
        for r in rows:
            ts = r.get("last_ts") or r.get("first_ts") or ""
            if cutoff_iso and ts and ts < cutoff_iso:
                continue
            m = r.get("metrics") or {}
            pb = f"{m['pbash_pct']:4.0f}%" if m.get("pbash_pct") is not None else "    -"
            effs = ",".join(f"{k}:{v}" for k, v in (r.get("efforts") or {}).items()) or "-"
            print(
                f"{ts[:16]:16}  {r['session_id'][:8]}  {r['label']:12}  "
                f"atis={r.get('atis', 'none'):14}  pb={pb}  eff={effs}"
            )
    elif cmd in ("session-start", "post-tool", "stop"):
        run_hook(cmd)
    else:
        print(__doc__)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        if len(sys.argv) >= 2:
            cli()
        else:
            run_hook("stop")
    except SystemExit:
        raise
    except Exception as e:
        if len(sys.argv) >= 2 and sys.argv[1].startswith("--"):
            raise
        print(json.dumps({"systemMessage": f"routing_watch failed: {e}", "suppressOutput": True}))
