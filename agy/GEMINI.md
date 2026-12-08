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
