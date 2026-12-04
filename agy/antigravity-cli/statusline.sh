#!/usr/bin/env python3
import sys
import json
import os
import sqlite3
import unicodedata

def format_tokens(num):
    if num >= 1_000_000:
        return f"{num / 1_000_000:.1f}m"
    elif num >= 1_000:
        return f"{num / 1_000:.1f}k"
    return str(num)

def visual_len(s):
    width = 0
    for ch in s:
        if unicodedata.combining(ch) or ord(ch) == 0xFE0F:
            continue
        if unicodedata.east_asian_width(ch) in ("W", "F") or ord(ch) >= 0x1F300:
            width += 2
        else:
            width += 1
    return width

def get_context_color(pct):
    # Green: <= 50%, Yellow: 51-80%, Orange: 81-95%, Red: > 95%
    if pct > 95:
        return "\033[31m"        # Red
    elif pct > 80:
        return "\033[38;5;208m"  # Orange (256-color)
    elif pct > 50:
        return "\033[93m"        # Bright Yellow
    else:
        return "\033[32m"        # Green

def build_context_bar(pct, width=10, color="", dim="\033[2m", reset="\033[0m"):
    clamped = max(0.0, min(100.0, pct))
    filled_count = int(round((clamped / 100.0) * width))
    empty_count = width - filled_count
    raw = f"[{'█' * filled_count}{'░' * empty_count}]"
    colored = f"{color}[{'█' * filled_count}{dim}{'░' * empty_count}{reset}{color}]{reset}"
    return raw, colored

try:
    payload = sys.stdin.read()
    data = json.loads(payload) if payload.strip() else {}
except Exception:
    data = {}

session_id = data.get("conversation_id", "")
cwd = data.get("cwd", "")
terminal_width = data.get("terminal_width", 120)

# Fetch Context stats
context = data.get("context_window", {})
used_tokens = context.get("total_input_tokens", 0) + context.get("total_output_tokens", 0)
max_tokens = context.get("context_window_size", 0)

used_str = format_tokens(used_tokens)
max_str = format_tokens(max_tokens) if max_tokens else "?"
used_pct = (used_tokens / max_tokens * 100.0) if max_tokens > 0 else 0.0

# Fetch Model & Effort
model_data = data.get("model", {})
model_name = model_data.get("display_name", "Unknown Model")
effort = model_data.get("effort", "")

if effort and effort.lower() not in model_name.lower():
    model_str = f"{model_name} ({effort.title()})"
else:
    model_str = model_name

# Fetch Mode (passed by Antigravity CLI as "cycle_mode")
raw_mode = (
    data.get("cycle_mode")
    or data.get("permission_mode")
    or data.get("mode")
    or "default"
)

MODE_MAP = {
    "default": "Manual",
    "manual": "Manual",
    "auto": "Auto",
    "auto_mode": "Auto",
    "auto-mode": "Auto",
    "acceptEdits": "Auto-Edit",
    "accept-edits": "Auto-Edit",
    "accept_edits": "Auto-Edit",
    "auto-edit": "Auto-Edit",
    "plan": "Plan",
    "plan_mode": "Plan",
    "plan-mode": "Plan",
    "best-of-n": "Best-of-N",
    "bestOfN": "Best-of-N",
}
mode_str = MODE_MAP.get(str(raw_mode), str(raw_mode).replace("_", "-").title())

# Fetch Session name (now in payload as conversation_title, with SQLite fallback)
session_name = (data.get("conversation_title") or "").strip()
if not session_name:
    if session_id and str(session_id).lower() != "null":
        db_path = os.path.expanduser("~/.gemini/antigravity-cli/conversation_summaries.db")
        if os.path.exists(db_path):
            try:
                conn = sqlite3.connect(db_path)
                cursor = conn.cursor()
                cursor.execute("SELECT title FROM conversation_summaries WHERE conversation_id = ?", (session_id,))
                result = cursor.fetchone()
                if result and result[0]:
                    session_name = result[0].strip()
                conn.close()
            except Exception:
                pass
        
        if not session_name:
            session_name = str(session_id)
    else:
        session_name = "N/A"

if cwd and str(cwd).lower() != "null":
    project = os.path.basename(str(cwd))
else:
    project = "Unknown"

# Colors
CYAN = "\033[36m"
GREEN = "\033[32m"
DIM = "\033[2m"
RESET = "\033[0m"

ctx_color = get_context_color(used_pct)
bar_raw, bar_colored = build_context_bar(used_pct, width=10, color=ctx_color, dim=DIM, reset=RESET)
ctx_val_raw = f"{bar_raw} {used_str}/{max_str}"
ctx_val_colored = f"{bar_colored} {ctx_color}{used_str}/{max_str}{RESET}"

# Build raw components to calculate lengths
left_raw = f" 📁 Project: {project} | 🧠 Model: {model_str} | ⚡ Mode: {mode_str} | 📊 Context: {ctx_val_raw}"
left_colored = f" {CYAN}📁 Project:{RESET} {project} | {CYAN}🧠 Model:{RESET} {model_str} | {CYAN}⚡ Mode:{RESET} {mode_str} | {CYAN}📊 Context:{RESET} {ctx_val_colored}"

right_raw = f"💬 Session: {session_name} "
right_colored = f"{GREEN}💬 Session:{RESET} {session_name} "

left_visual_len = visual_len(left_raw)
right_visual_len = visual_len(right_raw)

if left_visual_len + right_visual_len > terminal_width:
    left_raw = f" 📁 {project} | 🧠 {model_str} | ⚡ {mode_str} | 📊 {ctx_val_raw}"
    left_colored = f" {CYAN}📁{RESET} {project} | {CYAN}🧠{RESET} {model_str} | {CYAN}⚡{RESET} {mode_str} | {CYAN}📊{RESET} {ctx_val_colored}"
    left_visual_len = visual_len(left_raw)

if left_visual_len + right_visual_len > terminal_width:
    bar_raw, bar_colored = build_context_bar(used_pct, width=6, color=ctx_color, dim=DIM, reset=RESET)
    ctx_val_raw = f"{bar_raw} {used_str}/{max_str}"
    ctx_val_colored = f"{bar_colored} {ctx_color}{used_str}/{max_str}{RESET}"
    left_raw = f" 📁 {project} | 🧠 {model_str} | ⚡ {mode_str} | 📊 {ctx_val_raw}"
    left_colored = f" {CYAN}📁{RESET} {project} | {CYAN}🧠{RESET} {model_str} | {CYAN}⚡{RESET} {mode_str} | {CYAN}📊{RESET} {ctx_val_colored}"
    left_visual_len = visual_len(left_raw)

padding_length = terminal_width - left_visual_len - right_visual_len

if padding_length > 0:
    padding = " " * padding_length
    print(f"{left_colored}{padding}{right_colored}", end="")
else:
    print(f"{left_colored} | {right_colored}", end="")
