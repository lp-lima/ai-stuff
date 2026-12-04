#!/usr/bin/env python3
"""PreToolUse hook: auto-allow read-only Antigravity ConversationService curl lookups.

Allows strictly read-only `ListConversations` and `GetConversation` requests
targeting `$ANTIGRAVITY_LS_ADDRESS` via `curl`, with zero shell chaining,
redirection, file uploads, or output writes. Returns `{}` (no opinion) for
everything else.
"""

import json
import re
import shlex
import sys

FORBIDDEN_SHELL_PATTERNS = (
    ";",
    "&&",
    "||",
    "|",
    "`",
    "$(",
    ">",
    "<",
)

FORBIDDEN_CURL_FLAGS = {
    "-o",
    "--output",
    "-O",
    "--remote-name",
    "--remote-name-all",
    "-T",
    "--upload-file",
    "-K",
    "--config",
    "-F",
    "--form",
    "--form-string",
    "--next",
    "-:",
    "-D",
    "--dump-header",
    "-c",
    "--cookie-jar",
    "--trace",
    "--trace-ascii",
}

ALLOWED_URL_RE = re.compile(
    r"^http://(?:\$ANTIGRAVITY_LS_ADDRESS|\$\{ANTIGRAVITY_LS_ADDRESS\})"
    r"/product\.v1\.ConversationService/(?:ListConversations|GetConversation)$"
)

SAFE_PERMISSION_OVERRIDE = (
    r"command(regex:^curl [^;|&><`()]+http://\$\{?ANTIGRAVITY_LS_ADDRESS\}?"
    r"/product\.v1\.ConversationService/(ListConversations|GetConversation)"
    r"[\"']?[^;|&><`()]*$)"
)


def is_safe_conversation_lookup(command_line: str) -> bool:
    if not command_line or not isinstance(command_line, str):
        return False

    # Join standard bash line continuations before checking for newlines/metachars.
    normalized = re.sub(r"\\\r?\n", " ", command_line).strip()
    if "\n" in normalized or "\r" in normalized:
        return False

    for forbidden in FORBIDDEN_SHELL_PATTERNS:
        if forbidden in normalized:
            return False

    try:
        tokens = shlex.split(normalized, posix=True)
    except ValueError:
        return False

    if not tokens or tokens[0] != "curl":
        return False

    urls = []
    expect_data_value = False
    for token in tokens[1:]:
        if expect_data_value:
            # Disallow `@file` reads in -d/--data arguments.
            if token.startswith("@"):
                return False
            expect_data_value = False
            continue

        if token in FORBIDDEN_CURL_FLAGS:
            return False
        for flag in ("-o", "-O", "-T", "-K", "-F", "-D", "-c"):
            if token.startswith(flag) and len(token) > len(flag) and not token.startswith("--"):
                return False
        if token.startswith(("--output=", "--upload-file=", "--config=", "--form=", "--dump-header=")):
            return False

        if token in ("-d", "--data", "--data-raw", "--data-ascii", "--data-binary", "--data-urlencode", "--json"):
            expect_data_value = True
            continue
        if token.startswith(("-d@", "--data=@", "--data-binary=@", "--data-raw=@", "--json=@")):
            return False

        if token.startswith("http://") or token.startswith("https://"):
            urls.append(token)

    if len(urls) != 1:
        return False

    return bool(ALLOWED_URL_RE.match(urls[0]))


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print("{}")
        return

    tool_call = payload.get("toolCall") or {}
    if tool_call.get("name") != "run_command":
        print("{}")
        return

    args = tool_call.get("args") or {}
    cmd = args.get("CommandLine") or args.get("commandLine") or ""

    if is_safe_conversation_lookup(cmd):
        print(
            json.dumps(
                {
                    "decision": "allow",
                    "reason": "Read-only Antigravity ConversationService lookup",
                    "permissionOverrides": [SAFE_PERMISSION_OVERRIDE],
                }
            )
        )
    else:
        print("{}")


if __name__ == "__main__":
    main()
