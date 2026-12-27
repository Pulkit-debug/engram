"""Claude Code on Windows also has a PowerShell tool. This rewrites its commands for shell.py.

The programs that matter (terraform, kubectl, aws, ...) take the same arguments in both
shells. What differs is quoting, environment variables, and how files are deleted.
Cmdlets that talk to a cloud, such as Remove-AzResourceGroup, are not covered.
"""

from __future__ import annotations

import re

_REWRITES = [(re.compile(pattern, re.IGNORECASE | re.MULTILINE), new) for pattern, new in (
    (r"`\r?\n", " "),                                       # a backtick continues the line
    (r"`(.)", r"\1"),                                       # and escapes a character
    (r"\\", "/"),                                           # a backslash is only a separator
    (r"\$env:(\w+)\s*=\s*", r"export \1="),
    (r"\$env:(\w+)", r"$\1"),
    (r"\|\s*(?:ForEach-Object|foreach|%)\s*(?=\{)", "; "),  # its block runs commands
    (r"(^|[;|&({]\s*)(?:Set-Location|sl|Push-Location)\s+(?:-(?:Literal)?Path\s+)?", r"\1cd "),
    (r"(^|[;|&({]\s*)(?:Remove-Item|ri|rd|rmdir|del|erase)(?=\s)", r"\1rm"),
    (r"(?:Get-ChildItem|gci|dir|ls)\s([^|;\n]*)\|\s*rm\b", r"rm -r \1 "),
)]


def to_sh(command: str) -> str:
    for pattern, new in _REWRITES:
        command = pattern.sub(new, command)
    return command
