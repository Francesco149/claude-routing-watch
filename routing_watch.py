#!/usr/bin/env python3
"""Claude Code routing & fingerprint watch hook (SessionStart, PostToolUse, Stop) + CLI.

Detects silent model routing flips, compute starvation, A/B tests, and stealth model swaps:
  - SessionStart: tiny 1-line check telling Opus to verify numeric effort (3/4/8/25 vs 5/10/15/40) on turn 1.
  - PostToolUse / Stop: incremental byte-offset tail of transcript_path (<5 ms), silent (0 tokens)
    when healthy. Alerts once per anomaly on:
      1. cache_wipe       : unexplained mid-session full cache wipe (cache_read==0, ctx>=50k, gap<50m)
      2. ttft_cliff_500k  : warm cache-hit TTFT >= 2.8s (4 consecutive) at >=500k ctx (good: 1.3-1.6s; cliff: 3.9-6.0s)
      3. zero_think_spike : Opus xhigh rolling 40-req zero-thinking rate >= 38% (3/4/8/25: ~14%; 5/10/15/40: ~31-36%)
      4. think_tps_shift  : rolling 20-req thinking speed < 76 tok/s (xhigh) / < 65 (other) or > 155 tok/s
      5. think_depth_shift: Opus xhigh rolling 40-req median thinking tokens < 50 or > 1000
      6. fingerprint_drift: model mismatch/change, mid-session signature protobuf header drift, speed/tier/geo/
                            fallback_credit anomaly, or mid-session betas/atis/route change.

CLI:
  python3 ~/.claude/hooks/routing_watch.py --check <session.jsonl>
  python3 ~/.claude/hooks/routing_watch.py --recent [hours=48]
"""
import base64
import datetime
import glob
import json
import os
import statistics
import sys

HOME = os.path.expanduser("~")
STATE_DIR = os.path.join(HOME, ".claude", "state", "routing-watch")
PROJECTS_DIR = os.path.join(HOME, ".claude", "projects")

EXPECTED_SIG_FIELDS_3_7 = [[3, "v", 2], [7, "v", 1]]
EXPECTED_SIG_KINDS = {"thinking", "narration"}


def parse_ts(ts_s):
    if not ts_s:
        return None
    try:
        return datetime.datetime.fromisoformat(ts_s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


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


def empty_state():
    return {
        "offset": 0,
        "api_ts": {},          # requestRef -> unix ts (capped to last 80)
        "pending": {},         # rid -> partial request dict (capped to last 10)
        "order": [],           # ordered finalized rids (capped to last 10)
        "prev_ctx": 0,
        "prev_ts": None,
        "n_xhigh": 0,
        "n_med": 0,
        "n_tool_turns": 0,
        "n_par_turns": 0,
        "xhigh_tt": [],        # rolling last 45 thinking_tokens on Opus xhigh
        "tps_vals": [],        # rolling last 25 thinking tok/s
        "warm_ttft_500k": [],  # rolling last 10 warm TTFT >= 500k ctx
        "first_model": None,
        "first_betas": None,
        "first_atis": None,
        "first_route": None,
        "first_sig_hdr": None,
        "warned": [],          # alert keys already reported
    }


def finalize_req(st, rid, r, alerts):
    """Evaluate a completed request and update rolling stats."""
    eff = r.get("effort")
    model = r.get("model")
    is_opus_xhigh = (model == "claude-opus-5-5" and eff == "xhigh")
    if model == "claude-opus-5-5" and eff == "medium":
        st["n_med"] = st.get("n_med", 0) + 1
    if r.get("n_tool", 0) > 0:
        st["n_tool_turns"] = st.get("n_tool_turns", 0) + 1
        if r.get("n_tool", 0) >= 2:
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
            key = f"cache_wipe:{rid}"
            if key not in st["warned"]:
                st["warned"].append(key)
                diag = r.get("diag")
                diag_s = f", diagnostics={json.dumps(diag)}" if diag else ""
                alerts.append(
                    f"UNEXPLAINED FULL CACHE WIPE mid-session ({gap_min:.1f}m gap, "
                    f"prev_ctx={prev_ctx//1000}k -> cache_read=0, cache_create={cc//1000}k{diag_s}). "
                    "This is the exact signature of a server-side model/checkpoint routing flip."
                )

    if ctx > 0:
        st["prev_ctx"] = ctx
    if r["ts_last"] is not None:
        st["prev_ts"] = r["ts_last"]

    # 2. Warm TTFT >= 500k ctx
    req_start = st["api_ts"].get(r.get("ref"))
    if (req_start is not None and r["ft_ts"] is not None and r["ft_tms"] is not None
            and r["ft_tms"] >= 50 and ctx >= 500000 and cr >= 20000 and cc < 20000):
        ttft = (r["ft_ts"] - req_start) - (r["ft_tms"] / 1000.0)
        if -0.2 <= ttft <= 120.0:
            st["warm_ttft_500k"].append(round(ttft, 3))
            st["warm_ttft_500k"] = st["warm_ttft_500k"][-10:]
            w = st["warm_ttft_500k"]
            consec4 = len(w) >= 4 and all(x >= 2.8 for x in w[-4:])
            if consec4 and "ttft_cliff_500k" not in st["warned"]:
                st["warned"].append("ttft_cliff_500k")
                alerts.append(
                    f"WARM-TTFT CLIFF (>500k ctx): 4 consecutive warm TTFTs >= 2.8s ({w[-4:]}; "
                    f"median {statistics.median(w[-4:]):.2f}s vs 3/4/8/25 baseline 1.3-1.6s; "
                    "5/10/15/40 cliff baseline is 3.9-6.0s)."
                )

    # 3. Thinking tok/s
    if r["total_tms"] >= 400 and r["tt"] >= 40:
        tps = r["tt"] / (r["total_tms"] / 1000.0)
        if 5.0 <= tps <= 500.0:
            st["tps_vals"].append(round(tps, 1))
            st["tps_vals"] = st["tps_vals"][-25:]
            if len(st["tps_vals"]) >= 20:
                med_tps = statistics.median(st["tps_vals"][-20:])
                slow_thresh = 76.0 if is_opus_xhigh else 65.0
                if med_tps < slow_thresh and "think_tps_slow" not in st["warned"]:
                    st["warned"].append("think_tps_slow")
                    alerts.append(
                        f"THINKING SPEED DROP: rolling 20-turn median {med_tps:.1f} tok/s "
                        "(normal xhigh=25 baseline ~107 tok/s; possible compute starvation or routing shift)."
                    )
                elif med_tps > 155.0 and "think_tps_fast" not in st["warned"]:
                    st["warned"].append("think_tps_fast")
                    alerts.append(
                        f"UNUSUAL THINKING SPEEDUP: rolling 20-turn median {med_tps:.1f} tok/s "
                        "(normal baseline ~107 tok/s; possible stealth smaller/faster model or A/B test)."
                    )

    # 4. Opus xhigh zero-thinking rate & thinking depth
    if is_opus_xhigh:
        st["n_xhigh"] += 1
        st["xhigh_tt"].append(r["tt"])
        st["xhigh_tt"] = st["xhigh_tt"][-45:]
        if len(st["xhigh_tt"]) >= 40:
            win = st["xhigh_tt"][-40:]
            zero_pct = 100.0 * sum(1 for x in win if x == 0) / len(win)
            med_tt = statistics.median(win)
            if zero_pct >= 38.0 and "zero_think_spike" not in st["warned"]:
                st["warned"].append("zero_think_spike")
                alerts.append(
                    f"ZERO-THINKING SPIKE (Opus xhigh): {zero_pct:.0f}% of last 40 turns had 0 thinking tokens "
                    "(3/4/8/25 baseline ~14%; 5/10/15/40 baseline is ~31-36%)."
                )
            if med_tt < 50 and "think_depth_low" not in st["warned"]:
                st["warned"].append("think_depth_low")
                alerts.append(
                    f"THINKING DEPTH DROP (Opus xhigh): median {med_tt:.0f} thinking tokens over last 40 turns "
                    "(good xhigh=25 baseline ~208; possible under-thinking / A/B test)."
                )
            elif med_tt > 1000 and "think_depth_high" not in st["warned"]:
                st["warned"].append("think_depth_high")
                alerts.append(
                    f"THINKING DEPTH SURGE (Opus xhigh): median {med_tt:.0f} thinking tokens over last 40 turns "
                    "(good baseline ~208; possible effort-budget A/B test)."
                )


def process_incremental(path, st, finalize_all=False):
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
                    # drop oldest keys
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
                    alerts.append(f"MID-SESSION BETAS CHANGE: +{added} -{removed}")

        elif t == "atis-latch":
            atis = d.get("atis")
            if atis is not None:
                if st["first_atis"] is None:
                    st["first_atis"] = atis
                elif atis != st["first_atis"] and "drift:atis" not in st["warned"]:
                    st["warned"].append("drift:atis")
                    alerts.append(f"MID-SESSION ATIS-LATCH CHANGE: {st['first_atis']} -> {atis}")

        elif t == "api-request-route":
            route = [d.get("provider"), d.get("credential")]
            if st["first_route"] is None:
                st["first_route"] = route
            elif route != st["first_route"] and "drift:route" not in st["warned"]:
                st["warned"].append("drift:route")
                alerts.append(f"MID-SESSION ROUTE CHANGE: {st['first_route']} -> {route}")

        elif t == "assistant":
            m = d.get("message")
            if not isinstance(m, dict):
                continue
            model = m.get("model")
            if not model or model == "<synthetic>":
                continue

            # Fingerprint drift checks on assistant message
            req_model = d.get("requestedModel")
            if req_model and model != req_model and f"drift:model_mismatch:{model}" not in st["warned"]:
                st["warned"].append(f"drift:model_mismatch:{model}")
                alerts.append(f"MODEL MISMATCH: requested {req_model}, got {model}")
            if st["first_model"] is None:
                st["first_model"] = model
            elif model != st["first_model"] and f"drift:model_swap:{model}" not in st["warned"]:
                st["warned"].append(f"drift:model_swap:{model}")
                alerts.append(f"MID-SESSION MODEL SWAP: {st['first_model']} -> {model}")

            u = m.get("usage") or {}
            for field, expected in (("speed", "standard"), ("service_tier", "standard"), ("inference_geo", "global")):
                val = u.get(field)
                if val is not None and val != expected and f"drift:{field}:{val}" not in st["warned"]:
                    st["warned"].append(f"drift:{field}:{val}")
                    alerts.append(f"UNUSUAL USAGE.{field.upper()}: {val!r} (expected {expected!r})")
            if u.get("fallback_credit") is not None and "drift:fallback_credit" not in st["warned"]:
                st["warned"].append("drift:fallback_credit")
                alerts.append(f"FALLBACK CREDIT TRIGGERED: {u.get('fallback_credit')!r}")

            for b in (m.get("content") or []):
                if isinstance(b, dict) and b.get("type") == "thinking" and b.get("signature"):
                    hdr = sig_header(b["signature"])
                    if hdr:
                        # Field 1 is a shared protocol epoch (18/19/20/36 historically); check structure + mid-session drift
                        ok = (len(hdr) == 4 and hdr[0][0] == 1 and hdr[0][1] == "v"
                              and hdr[1:3] == EXPECTED_SIG_FIELDS_3_7
                              and hdr[3][0] == 8 and hdr[3][1] == "s" and hdr[3][2] in EXPECTED_SIG_KINDS)
                        if not ok and f"drift:sig_hdr:{hdr}" not in st["warned"]:
                            st["warned"].append(f"drift:sig_hdr:{hdr}")
                            alerts.append(f"THINKING SIGNATURE HEADER DRIFT: {hdr}")
                        hdr_epoch = hdr[:3]
                        if st.get("first_sig_hdr") is None:
                            st["first_sig_hdr"] = hdr_epoch
                        elif hdr_epoch != st["first_sig_hdr"] and f"drift:sig_epoch:{hdr_epoch}" not in st["warned"]:
                            st["warned"].append(f"drift:sig_epoch:{hdr_epoch}")
                            alerts.append(f"MID-SESSION SIGNATURE EPOCH CHANGE: {st['first_sig_hdr']} -> {hdr_epoch}")
                    break

            rid = d.get("requestId") or d.get("uuid")
            ts = parse_ts(d.get("timestamp"))
            if rid not in st["pending"]:
                # Any earlier pending request is now complete -> finalize it
                for old_rid in list(st["order"]):
                    old_r = st["pending"].pop(old_rid, None)
                    if old_r is not None:
                        finalize_req(st, old_rid, old_r, alerts)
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
                    "n_tool": 0,
                    "diag": None,
                }
            r = st["pending"][rid]
            for b in (m.get("content") or []):
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    r["n_tool"] += 1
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
                finalize_req(st, old_rid, old_r, alerts)
        st["order"] = []

    return alerts


def load_state(sid):
    p = os.path.join(STATE_DIR, f"{sid}.json")
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return empty_state()


def save_state(sid, st):
    os.makedirs(STATE_DIR, exist_ok=True)
    p = os.path.join(STATE_DIR, f"{sid}.json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(st, fh)
    os.replace(tmp, p)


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
    # On Stop, the last assistant request is complete -> finalize it too
    alerts = process_incremental(tp, st, finalize_all=(mode == "stop"))
    save_state(sid, st)
    if not alerts:
        return

    body = (
        "[routing-watch alert] Unusual session fingerprint detected — stop and warn the owner immediately "
        "(possible routing flip to 5/10/15/40 routing, compute starvation, A/B test, or stealth model swap):\n"
        + "\n".join(f"- {a}" for a in alerts)
        + "\nAlso check and report your current numeric reasoning effort level (expected: low=3, med=4, high=8, xhigh=25)."
    )
    summary = "routing-watch: " + "; ".join(a.split(":")[0] for a in alerts)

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


def _atis_tag(atis):
    if atis is None:
        return "none"
    if atis == "":
        return "empty"
    if len(atis) == 16:
        return f"16hex:{atis[:6]}.."
    return f"len{len(atis)}"


def _fmt_summary(p, st, alerts):
    tag = f"ALERT({len(alerts)})" if alerts else "OK"
    nt = st.get("n_tool_turns", 0)
    par_s = f"{100.0 * st.get('n_par_turns', 0) / nt:4.0f}%" if nt else "   -"
    return (
        f"{os.path.basename(p)[:8]}  {tag:9}  xh={st['n_xhigh']:3d}  med={st.get('n_med', 0):3d}  "
        f"par={par_s}  atis={_atis_tag(st.get('first_atis')):14}  warned={st['warned']}"
    )


def cli():
    if sys.argv[1] == "--check" and len(sys.argv) >= 3:
        for p in sys.argv[2:]:
            st = empty_state()
            alerts = process_incremental(p, st, finalize_all=True)
            print(_fmt_summary(p, st, alerts))
            for a in alerts:
                print(f"    - {a}")
    elif sys.argv[1] == "--recent":
        hours = float(sys.argv[2]) if len(sys.argv) >= 3 else 48.0
        cutoff = datetime.datetime.now().timestamp() - hours * 3600
        files = []
        for p in glob.glob(os.path.join(PROJECTS_DIR, "*", "*.jsonl")):
            if os.path.getmtime(p) >= cutoff:
                files.append((os.path.getmtime(p), p))
        files.sort()
        for _, p in files:
            st = empty_state()
            alerts = process_incremental(p, st, finalize_all=True)
            print(_fmt_summary(p, st, alerts))
            for a in alerts:
                print(f"    - {a}")
    elif sys.argv[1] in ("session-start", "post-tool", "stop"):
        run_hook(sys.argv[1])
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
