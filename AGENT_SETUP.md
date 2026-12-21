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
   python3 ~/.claude/hooks/routing_watch.py --recent 48 --effort=medium
   ```

4. **Expected behavior:**
   - On `SessionStart`: prints a 1-line check (~32 tokens) asking Opus `xhigh` to verify numeric reasoning effort == `25`.
   - On `PostToolUse` / `Stop`: silent (0 tokens) when healthy; alerts once per anomaly if a mid-session cache wipe, >500k warm-TTFT cliff, thinking-rate/speed shift, or protocol/signature drift occurs.
   - To tune the expected effort number or thresholds for future checkpoints, edit the constants at the top of `~/.claude/hooks/routing_watch.py`.
