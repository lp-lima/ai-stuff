# Personal Preferences & Behavioral Mandates

## Communication & Execution Protocol
- **The "Question-Wait" Rule**: Whenever the user asks a question, requests a proposal, or initiates an inquiry (e.g., "What is your plan?", "How would you handle X?"), the agent MUST provide the explanation/answer and then IMMEDIATELY STOP.
- **No Speculative Action**: The agent MUST NOT proceed with any file modifications, tool executions (other than read-only research needed to answer the question), or implementation steps until a specific directive is issued by the user following the answer.
- **Focus on Inquiries**: Inquiries are strictly for research and strategy. Fulfilling a directive is a separate phase that only begins after the inquiry is resolved and a new instruction is given.

## System Configuration
- **Downloads Folder**: `/mnt/c/Users/lplim/Downloads`

## Terminal & Tool Execution Hygiene
- **NEVER prepend or include decorative `echo` commands** (e.g., `echo "=== ... ==="`, section headers, or status prints) in `run_command` calls, EVER.
- **Keep `run_command` calls uniform and minimal**: Always start directly with the actual command/prefix and avoid unnecessary shell wrappers or chaining so prefix-based allowlists match cleanly and minimize permission prompts at all times.
- **NEVER borrow another skill's `venv`** (e.g., never call `import-nubank-expenses/venv` for unrelated tasks). Use system `python3` (which has `google-auth`, `google-auth-oauthlib`, `requests`, `pillow`, `gspread` installed) for general tasks, and use a dedicated `venv` only for the project/skill it belongs to (e.g., `/home/lp-lima/.gemini/venvs/ebd-google/bin/python3` for EBD scripts/MCP).
- **NEVER fragment work into multiple ad-hoc scripts**: Prefer existing MCP tools (`ebd-google`, `canva`, `notion`). When a custom Python script is genuinely necessary (especially with network/BypassSandbox), consolidate inspection and execution into **a single script** instead of spawning multiple separate `.py` files or varied `python3 -c` calls that break prefix allowlist reuse.
- **Editing `ebd-google` MCP**: Edit the real workspace file at `/mnt/c/Users/lplim/repos/ebd-google-mcp/server.py` (symlinked into `~/.gemini/config/mcp_servers/ebd_google/server.py` so changes are immediately live on MCP reload without hitting the `~/.gemini/config/` protection boundary).
