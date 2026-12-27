"""Terminal output that survives a pipe.

rich reads `[text]` in a string as markup and `:name:` as an emoji, so a path such as
`app/[slug]/k8s:key:x` loses characters or raises. It also wraps at 80 columns when the
output is not a terminal, which breaks grep. `say` takes literal text and does neither.
"""

from __future__ import annotations

import sys

from rich.console import Console
from rich.text import Text

# Tables ignore soft_wrap, so give them room when nobody is looking at a screen.
_PIPED_WIDTH = 200

console = Console(highlight=False, emoji=False, soft_wrap=True,
                  width=None if sys.stdout and sys.stdout.isatty() else _PIPED_WIDTH)
err_console = Console(highlight=False, emoji=False, soft_wrap=True, stderr=True,
                      width=None if sys.stderr and sys.stderr.isatty() else _PIPED_WIDTH)


def count(n: int, thing: str) -> str:
    """"1 file", "2 files"."""
    return f"{n:,} {thing}{'' if n == 1 else 's'}"


def say(*parts: object | tuple[object, str], err: bool = False) -> None:
    """Print one line. A part is literal text, or a (text, style) pair."""
    line = Text()
    for part in parts:
        text, style = part if isinstance(part, tuple) else (part, "")
        line.append(str(text), style=style)
    target = err_console if err else console
    try:
        target.print(line)
    except UnicodeEncodeError:  # a Windows code page or LANG=C cannot show it
        print(line.plain.encode("ascii", "backslashreplace").decode(), file=target.file)
