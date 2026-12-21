# Agent Setup Instructions (`claude-routing-watch`)

Hand this file to Claude Code (or any coding agent) to install and verify `routing_watch.py` automatically.

## Steps

1. **Copy the hook script** into `~/.claude/hooks/routing_watch.py` and make it executable:
   ```bash
   mkdir -p ~/.claude/hooks ~/.claude/state/routing-watch
   cp routing_watch.py ~/.claude/hooks/routing_watch.py
   chmod +x ~/.claude/hooks/routing_watch.py
   ```

2. **Merge the hook entries** into `~/.claude/settings.json` (preserving any existing hooks under `SessionStart`, `PostToolUse`, and `Stop` — do **not** overwrite existing entries!):
   ```json
   {
     "hooks": {
       "SessionStart": [
         {
           "hooks": [
             {
               "type": "command",
               "command": "python3 ~/.claude/hooks/routing_watch.py session-start",
               "timeout": 5
             }
           ]
         }
       ],
       "PostToolUse": [
         {
           "hooks": [
             {
               "type": "command",
               "command": "python3 ~/.claude/hooks/routing_watch.py post-tool",
               "timeout": 5
             }
           ]
         }
       ],
       "Stop": [
         {
           "hooks": [
             {
               "type": "command",
               "command": "python3 ~/.claude/hooks/routing_watch.py stop",
               "timeout": 10
             }
           ]
         }
       ]
     }
   }
   ```
   *(Replace `python3` and `~` with absolute paths if your shell environment does not expand `~` or put Python 3 on the default hook `PATH`.)*

3. **Validate JSON and smoke-test the hook:**
   ```bash
   python3 -m json.tool ~/.claude/settings.json > /dev/null
   python3 ~/.claude/hooks/routing_watch.py session-start
   python3 ~/.claude/hooks/routing_watch.py --recent 48
   ```

4. **Expected behavior:**
   - On `SessionStart`: prints a 1-line check (~42 tokens) asking Opus to verify its numeric reasoning effort level (`low=3, medium=4, high=8, xhigh=25`; `5/10/15/40` is the older routing).
   - On `PostToolUse` / `Stop`: silent (0 tokens) when healthy; alerts once per anomaly if a mid-session cache wipe, >500k warm-TTFT cliff, parallel-Bash collapse, per-effort thinking/output/speed shift, or protocol/signature/new-checkpoint drift occurs. Labels every session in `~/.claude/state/routing-watch/sessions.json` and logs alerts to `events.jsonl`.
   - To record a baseline for future model/arm/epoch change detection: `python3 ~/.claude/hooks/routing_watch.py --baseline save <name> 336`.
   - To tune the expected effort numbers or per-effort thresholds for future checkpoints, edit `EFFORT_THRESHOLDS` at the top of `~/.claude/hooks/routing_watch.py`.
