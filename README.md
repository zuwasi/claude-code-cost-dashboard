# Claude Code Cost Dashboard (Qt6)

Desktop dashboard built on top of the `claude_cost_forecast.py` script in
the parent directory. Same idea — use Claude Code's own per-call cost
reporting to forecast spend — but interactive:

1. **Point at a repo** on disk.
2. **Analyze** — Claude reads the repo and suggests 5–7 *typical* tasks
   tailored to that codebase (specific files, real refactor targets, etc.).
3. **Pick** the tasks you actually care about and tweak how often per day
   each is done.
4. **Estimate real cost** — for each chosen task, Claude is asked to do
   the task **properly, with documentation and testing**, and the
   per-call `total_cost_usd` is captured.
5. **Forecast** — per-task cost rolls up into a per-dev / per-team /
   per-year estimate, plus a rough comparison to Premium seat pricing.

## Requirements

- Python 3.9+
- [PyQt6](https://pypi.org/project/PyQt6/) (`pip install PyQt6`)
- [Claude Code](https://docs.claude.com/en/docs/claude-code) installed and
  authenticated, with `claude` on your `PATH`

## Run

```powershell
pip install -r requirements.txt
python claude_cost_dashboard.py
```

The dashboard will warn in the status bar if `claude` is not on PATH.

## Notes

- The estimate prompt explicitly asks Claude to write the change, write
  the docs, and write the tests — all in its response (no files are
  modified). That makes the captured `total_cost_usd` a realistic per-
  task figure rather than a quick-sketch lower bound.
- The repo analysis itself costs a small amount; that one-off cost is
  reported separately in the Forecast panel.
- Use `--permission-mode bypassPermissions` is set internally so that
  Claude doesn't pause for confirmation prompts mid-run.
- All tasks are read-only by design; nothing is written to disk.
- Real bills can still run 1.5–3× the forecast for the reasons listed in
  the parent `README.md` (long autonomous sessions, agent teams, MCP
  context bloat, iteration churn).
