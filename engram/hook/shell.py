"""Split a shell command string into the simple commands it would run.

Agents rarely run a bare `terraform destroy`. They run
`cd infra/prod && sudo -E timeout 60 terraform destroy`, or put it in
`bash -c "..."`, `$(...)`, a heredoc or a loop. This module finds every simple
command in such a string, with the directory it would run in, and ignores text
that only mentions a command (`echo "terraform destroy"`, `git commit -m ...`).

It is a reader, not a shell: nothing is executed or expanded.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass, field

from engram.host import local_path

_MAX_DEPTH = 6
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "ash"})
_KEYWORDS = frozenset({
    "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "{", "}", "time",
})
_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*\+?=")

# Wrapper commands run another command. Value: options that consume the next word.
_WRAPPERS: dict[str, frozenset[str]] = {
    "sudo": frozenset({"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "-r", "-t",
                       "--user", "--group", "--host", "--prompt", "--chdir", "--chroot"}),
    "doas": frozenset({"-u", "-C"}),
    "env": frozenset({"-u", "-C", "-S", "--unset", "--chdir"}),
    "timeout": frozenset({"-s", "-k", "--signal", "--kill-after"}),
    "gtimeout": frozenset({"-s", "-k", "--signal", "--kill-after"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "-n", "-p"}),
    "stdbuf": frozenset({"-i", "-o", "-e"}),
    "watch": frozenset({"-n", "--interval"}),
    "xargs": frozenset({"-n", "-P", "-I", "-L", "-s", "-d", "-a", "-E", "-R", "-S", "-J",
                        "--max-args", "--max-procs", "--replace", "--delimiter", "--arg-file"}),
    "aws-vault": frozenset({"-d", "--duration", "-r", "--region"}),
    "op": frozenset({"--env-file", "--account"}),
    "dotenv": frozenset({"-f", "-e"}),
    "caffeinate": frozenset({"-t", "-w"}),
    "nohup": frozenset(), "command": frozenset(), "exec": frozenset({"-a"}),
    "builtin": frozenset(), "setsid": frozenset(), "unbuffer": frozenset(), "chronic": frozenset(),
    "npx": frozenset({"-p", "--package"}), "bunx": frozenset({"-p", "--package"}),
    "uvx": frozenset({"--from", "--with", "-p", "--python"}),
    "sshpass": frozenset({"-p", "-f", "-P"}),
}

# `poetry run X`, `bundle exec X`: the word after the tool, and how many words follow it before X.
_RUNNERS: dict[str, tuple[tuple[str, ...], int]] = {
    "poetry": (("run",), 0), "pipenv": (("run",), 0), "uv": (("run",), 0), "pdm": (("run",), 0),
    "rye": (("run",), 0), "hatch": (("run",), 0), "bundle": (("exec",), 0),
    "doppler": (("run",), 0), "infisical": (("run",), 0), "dotenvx": (("run",), 0),
    "mise": (("exec", "x"), 0), "direnv": (("exec",), 1), "chamber": (("exec",), 1),
    "npm": (("exec", "x"), 0), "pnpm": (("exec", "dlx"), 0), "yarn": (("exec", "dlx"), 0),
    "bun": (("x",), 0),
}
_RUNNER_VALUED = frozenset({
    "-p", "--package", "-c", "--config", "--project", "-e", "--env", "-f", "--env-file", "--with",
    "--python", "--extra", "--group", "--directory", "-C", "--dir", "-w", "--workspace",
})
_NODE_RUNNERS = frozenset({"npm", "pnpm", "yarn", "bun"})

# Cloud CLIs that run a command on another machine, like ssh: the words that say so, the flags
# that hold the command (() means the words that follow), and the flags that name the machine.
_REMOTE: dict[str, tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...]] = {
    "gcloud": (("compute ssh", ("--command",), ()),),
    "aws": (("ssm send-command", ("--parameters",), ("--instance-ids", "--targets")),
            ("ssm start-session", ("--parameters",), ("--target",)),
            ("ecs execute-command", ("--command",), ("--cluster",))),
    "az": (("vm run-command", ("--scripts",), ("-n", "--name", "--vm-name")),
           ("vmss run-command", ("--scripts",), ("-n", "--name", "--vmss-name")),
           ("aks command invoke", ("--command", "-c"), ("-n", "--name")),
           ("container exec", ("--exec-command",), ("-n", "--name"))),
    "fly": (("ssh console", ("-C", "--command"), ("-a", "--app")),),
    "flyctl": (("ssh console", ("-C", "--command"), ("-a", "--app")),),
    "heroku": (("run", (), ("-a", "--app")),),
    "railway": (("ssh", (), ("-s", "--service")),),
    "tsh": (("ssh", (), ()),),
}


@dataclass
class SimpleCommand:
    """One command with its arguments, as the shell would run it."""

    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""            # directory after any `cd` before it; "" if not known
    via: str = ""            # set when found inside xargs, ssh or a script file
    stdin_args: bool = False  # more arguments arrive on stdin (xargs)
    stdin: str = ""          # text fed in by a pipe, heredoc or `< file`, when it can be read


class ShellParseError(ValueError):
    """The string is not something we can read with confidence."""


# ---------------------------------------------------------------------------
# Lexer
# ---------------------------------------------------------------------------

@dataclass
class _Word:
    text: str
    subs: list[str] = field(default_factory=list)   # bodies of $(...) and `...`
    quoted: bool = False


@dataclass
class _Op:
    text: str


@dataclass
class _Heredoc:
    body: str


def _read_balanced(s: str, i: int) -> tuple[str, int]:
    """s[i] is the character after an opening "(": return (body, index after ")")."""
    depth, start = 1, i
    while i < len(s):
        ch = s[i]
        if ch == "\\":
            i += 2
            continue
        if ch in "'\"":
            end = i + 1
            while end < len(s) and s[end] != ch:
                end += 2 if (s[end] == "\\" and ch == '"') else 1
            i = end + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return s[start:i], i + 1
        i += 1
    raise ShellParseError("unbalanced parenthesis")


def _read_dquote(s: str, i: int, word: _Word) -> int:
    """s[i] is the character after an opening double quote."""
    while i < len(s):
        ch = s[i]
        if ch == '"':
            return i + 1
        if ch == "\\" and i + 1 < len(s):
            nxt = s[i + 1]
            if nxt != "\n":
                word.text += nxt if nxt in '"\\$`' else "\\" + nxt
            i += 2
            continue
        if s.startswith("$(", i) and not s.startswith("$((", i):
            body, end = _read_balanced(s, i + 2)
            word.subs.append(body)
            word.text += s[i:end]
            i = end
            continue
        if ch == "`":
            i = _read_backtick(s, i + 1, word)
            continue
        word.text += ch
        i += 1
    raise ShellParseError("unbalanced double quote")


def _read_backtick(s: str, i: int, word: _Word) -> int:
    end = i
    while end < len(s) and s[end] != "`":
        end += 2 if s[end] == "\\" else 1
    if end >= len(s):
        raise ShellParseError("unbalanced backtick")
    body = s[i:end].replace("\\`", "`")
    word.subs.append(body)
    word.text += f"$({body})"
    return end + 1


def _lex(s: str) -> list[_Word | _Op | _Heredoc]:
    s = s.replace("\r\n", "\n")
    out: list[_Word | _Op | _Heredoc] = []
    pending: list[tuple[str, bool]] = []   # heredocs waiting for the next newline
    word: _Word | None = None
    i = 0

    def flush() -> None:
        nonlocal word
        if word is not None:
            out.append(word)
            word = None

    while i < len(s):
        ch = s[i]
        if ch == "\\":
            if s.startswith("\\\n", i):
                i += 2
                continue
            word = word or _Word("")
            word.text += s[i + 1:i + 2]
            i += 2
        elif ch == "'":
            end = s.find("'", i + 1)
            if end < 0:
                raise ShellParseError("unbalanced single quote")
            word = word or _Word("")
            word.text += s[i + 1:end]
            word.quoted = True
            i = end + 1
        elif ch == '"':
            word = word or _Word("")
            word.quoted = True
            i = _read_dquote(s, i + 1, word)
        elif s.startswith("$((", i):
            body, end = _read_balanced(s, i + 2)
            word = word or _Word("")
            word.text += s[i:end]
            i = end
        elif s.startswith("$(", i) or s.startswith("<(", i) or s.startswith(">(", i):
            body, end = _read_balanced(s, i + 2)
            word = word or _Word("")
            word.subs.append(body)
            word.text += s[i:end]
            i = end
        elif s.startswith("${", i):
            end = s.find("}", i)
            if end < 0:
                raise ShellParseError("unbalanced ${")
            word = word or _Word("")
            word.text += s[i:end + 1]
            i = end + 1
        elif ch == "`":
            word = word or _Word("")
            i = _read_backtick(s, i + 1, word)
        elif ch == "#" and word is None:
            nl = s.find("\n", i)
            i = len(s) if nl < 0 else nl
        elif ch == "\n":
            flush()
            out.append(_Op("\n"))
            i += 1
            for delim, strip in pending:
                lines: list[str] = []
                while i < len(s):
                    nl = s.find("\n", i)
                    line = s[i:] if nl < 0 else s[i:nl]
                    i = len(s) if nl < 0 else nl + 1
                    if (line.lstrip("\t") if strip else line) == delim:
                        break
                    lines.append(line)
                out.insert(len(out) - 1, _Heredoc("\n".join(lines)))
            pending.clear()
        elif s.startswith("<<<", i):
            flush()
            out.append(_Op("<<<"))
            i += 3
        elif s.startswith("<<", i):
            flush()
            m = re.compile(r"<<(-?)[ \t]*(['\"]?)([^\s'\";&|()<>]+)\2").match(s, i)
            if not m:
                raise ShellParseError("bad heredoc")
            pending.append((m[3].replace("\\", ""), bool(m[1])))
            i = m.end()
        elif ch in "<>" or (ch == "&" and s[i + 1:i + 2] == ">"):
            # `2>file`: the digit belongs to the redirection, not to the arguments.
            if word is not None and word.text.isdigit() and not word.quoted:
                word = None
            flush()
            m = re.compile(r"&>>?|[<>]&?>?\|?").match(s, i)
            assert m
            out.append(_Op("<" if m[0] == "<" else "redir"))
            i = m.end()
        elif ch in ";&|()":
            flush()
            two = s[i:i + 2]
            op = two if two in ("&&", "||", ";;", "|&") else ch
            out.append(_Op(op))
            i += len(op)
        elif ch in " \t":
            flush()
            i += 1
        else:
            word = word or _Word("")
            word.text += ch
            i += 1
    flush()
    return out


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

def _join(cwd: str, target: str) -> str:
    """Apply `cd target` to cwd. "" when the result depends on something unknown."""
    if not target or target == "-" or "$" in target:
        home = re.fullmatch(r"\$(?:HOME|\{HOME\})(/.*)?", target)
        if not home:
            return ""
        target = "~" + (home[1] or "")
    target = local_path(target)
    if os.path.isabs(target):
        return os.path.normpath(target)
    return os.path.normpath(os.path.join(cwd, target)) if cwd else ""


def parse(command: str, cwd: str = "", *, _depth: int = 0) -> list[SimpleCommand]:
    """Every simple command in `command`, in order. Raises ShellParseError."""
    if _depth > _MAX_DEPTH:
        raise ShellParseError("nested too deeply")
    found: list[SimpleCommand] = []
    words: list[_Word] = []
    heredocs: list[str] = []
    stack: list[str] = []
    here = cwd
    exports: dict[str, str] = {}
    redirect = ""       # "" or the redirection whose file name comes next
    piped = ""          # what the command before a `|` prints, when we can tell

    def finish(pipe: bool = False) -> None:
        nonlocal here, words, heredocs, piped
        for w in words:
            for body in w.subs:
                found.extend(parse(body, here, _depth=_depth + 1))
        prints = _output_of([w.text for w in words], heredocs, here) if pipe else ""
        fed = [*heredocs, piped] if piped else heredocs
        here = _finish_simple(words, fed, here, exports, found, _depth)
        words, heredocs, piped = [], [], prints

    for tok in _lex(command):
        if isinstance(tok, _Heredoc):
            heredocs.append(tok.body)
        elif isinstance(tok, _Word):
            if redirect:
                for body in tok.subs:
                    found.extend(parse(body, here, _depth=_depth + 1))
                if redirect == "<" and not tok.subs:
                    heredocs.append(read_text(tok.text, here))
                redirect = ""
                continue
            words.append(tok)
        elif tok.text in ("redir", "<"):
            redirect = tok.text
        elif tok.text == "<<<":
            # `bash <<< "cmd"` feeds a string to the shell; treat it as a heredoc.
            words.append(_Word("<<<"))
        elif tok.text == "(":
            finish()
            stack.append(here)
        elif tok.text == ")":
            finish()
            if stack:
                here = stack.pop()
        else:
            finish(pipe=tok.text in ("|", "|&"))
    finish()
    return found


def read_text(name: str, cwd: str, limit: int = 64 * 1024) -> str:
    """A small local file named by a command, or "" if it can't be read."""
    path = local_path(name)
    if not os.path.isabs(path):
        path = os.path.join(cwd, path) if cwd else ""
    try:
        if not path or not os.path.isfile(path):
            return ""
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except (OSError, ValueError):
        return ""


def _output_of(texts: list[str], heredocs: list[str], cwd: str) -> str:
    """What `echo x`, `printf x` or `cat file` will print. Anything else is unknown."""
    tool = basename(texts[0]) if texts else ""
    args = [t for t in texts[1:] if not re.fullmatch(r"-[neEuv]+", t)]
    if tool in ("echo", "printf"):
        return " ".join(args).replace("\\n", "\n")
    if tool == "cat":
        return "\n".join([*heredocs, *(read_text(a, cwd) for a in args)])
    return ""


def _finish_simple(words: list[_Word], heredocs: list[str], cwd: str, exports: dict[str, str],
                   found: list[SimpleCommand], depth: int) -> str:
    """Record one simple command and return the cwd for the commands after it."""
    texts = [w.text for w in words]
    if "<<<" in texts:
        at = texts.index("<<<")
        heredocs = heredocs + texts[at + 1:at + 2]
        texts = texts[:at]
        words = words[:at]
    while words and texts[0] in _KEYWORDS and not words[0].quoted:
        words, texts = words[1:], texts[1:]
    env = dict(exports)
    while texts and _ASSIGNMENT.match(texts[0]):
        name, _, value = texts.pop(0).partition("=")
        env[name.rstrip("+")] = value
    if not texts:
        return cwd
    if texts[0] in ("for", "case", "select", "function"):
        return cwd
    if texts[0] in ("cd", "pushd"):
        args = [t for t in texts[1:] if t not in ("-L", "-P", "--")]
        return _join(cwd, args[0] if args else "~")
    if texts[0] in ("export", "declare", "typeset", "readonly", "local"):
        for text in texts[1:]:
            if _ASSIGNMENT.match(text):
                name, _, value = text.partition("=")
                exports[name] = value
        return cwd
    _unwrap(texts, env, cwd, "", False, heredocs, found, depth)
    return cwd


def basename(tool: str) -> str:
    base = tool.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return re.sub(r"\.(exe|cmd|bat)$", "", base)


def _unwrap(argv: list[str], env: dict[str, str], cwd: str, via: str, stdin_args: bool,
            heredocs: list[str], found: list[SimpleCommand], depth: int) -> None:
    """Peel sudo/env/timeout/xargs/... and follow bash -c, eval, ssh and scripts."""

    def nested(text: str, how: str, where: str) -> None:
        for sub in parse(text, where, _depth=depth + 1):
            sub.via = sub.via or how
            sub.env = {**env, **sub.env}
            found.append(sub)

    for _ in range(12):
        if not argv:
            return
        tool = basename(argv[0])

        if tool in _SHELLS:
            i = 1
            while i < len(argv) and argv[i].startswith(("-", "+")):
                if not argv[i].startswith("--") and "c" in argv[i][1:]:
                    if i + 1 < len(argv):
                        nested(argv[i + 1], via, cwd)
                    return
                i += 2 if argv[i] in ("-o", "-O", "--rcfile", "--init-file") else 1
            if i < len(argv):
                _script(argv[i], cwd, nested)
            else:
                for body in heredocs:
                    nested(body, via, cwd)
            return
        if tool in ("source", "."):
            if len(argv) > 1:
                _script(argv[1], cwd, nested)
            return
        if tool == "eval":
            nested(" ".join(argv[1:]), via, cwd)
            return
        if tool == "ssh":
            rest = _skip_options(argv[1:], frozenset("-" + c for c in "bcDEeFIiJLlmOopQRSWw"))
            if len(rest) > 1:
                nested(" ".join(rest[1:]), f"ssh {rest[0]}", "")
            return

        remote = _remote(tool, argv[1:])
        if remote:
            nested(remote[1], f"ssh {remote[0]}", "")

        inside = container_command([tool, *argv[1:]])
        if inside and inside[1]:
            nested(shlex.join(inside[1]), f"container {inside[0]}", cwd)

        if tool not in _WRAPPERS:
            if argv[0].endswith((".sh", ".bash")) and _script(argv[0], cwd, nested):
                return
            verbs, skip = _RUNNERS.get(tool, ((), 0))
            rest = _skip_options(argv[1:], _RUNNER_VALUED)
            if rest[:1] and rest[0] in verbs:
                argv = _skip_options(rest[1:], _RUNNER_VALUED)[skip:]
                argv = argv[1:] if argv[:1] == ["--"] else argv
                continue
            found.append(SimpleCommand([tool, *argv[1:]], env, cwd, via, stdin_args,
                                       "\n".join(heredocs)))
            if tool in _NODE_RUNNERS and rest:
                script = rest[1] if rest[0] in ("run", "run-script") and len(rest) > 1 else rest[0]
                body = _package_script(script, cwd)
                if body:
                    nested(body, f"package.json script {script}", cwd)
                elif tool in ("yarn", "pnpm", "bun") and rest[0] not in _PACKAGE_VERBS:
                    argv = rest        # `yarn cdk destroy` runs a program from node_modules
                    continue
            return

        opts = _WRAPPERS[tool]
        rest = argv[1:]
        if tool == "command" and rest[:1] and rest[0] in ("-v", "-V"):
            return
        for j, word in enumerate(rest):
            if word in ("-C", "-D", "--chdir") and tool in ("env", "sudo") and j + 1 < len(rest):
                cwd = _join(cwd, rest[j + 1])
            if not word.startswith("-"):
                break
        rest = _skip_options(rest, opts)
        if tool == "env":
            while rest and _ASSIGNMENT.match(rest[0]):
                name, _, value = rest.pop(0).partition("=")
                env = {**env, name: value}
        elif tool in ("timeout", "gtimeout"):
            rest = rest[1:]
        elif tool == "aws-vault":
            # aws-vault exec prod -- terraform destroy
            if rest[:1] != ["exec"] or len(rest) < 3:
                return
            env = {**env, "AWS_PROFILE": rest[1]}
            rest = _skip_options(rest[2:], opts)
        elif tool == "op":
            if rest[:1] != ["run"]:
                return
            rest = _skip_options(rest[1:], opts)
        elif tool == "dotenv":
            rest = rest[1:] if rest[:1] == ["run"] else rest
            rest = _skip_options(rest, opts)
        elif tool == "xargs":
            via, stdin_args = "xargs", True
        elif tool == "watch" and len(rest) == 1:
            nested(rest[0], via, cwd)
            return
        argv = rest


# `pnpm rm x` removes a package. These are the package manager's own commands.
_PACKAGE_VERBS = frozenset({
    "add", "install", "i", "ci", "remove", "rm", "uninstall", "un", "unlink", "link", "update",
    "up", "upgrade", "run", "run-script", "test", "start", "stop", "init", "create", "publish",
    "pack", "list", "ls", "why", "info", "view", "config", "cache", "store", "prune", "audit",
    "outdated", "patch", "set", "workspace", "workspaces", "global", "find", "make", "deploy",
})


def _package_script(name: str, cwd: str) -> str:
    text = read_text("package.json", cwd, 512 * 1024) if cwd else ""
    try:
        scripts = json.loads(text).get("scripts") if text else None
        body = scripts.get(name) if isinstance(scripts, dict) else None
        return body if isinstance(body, str) else ""
    except (ValueError, AttributeError):
        return ""


_CONTAINER_TOOLS = frozenset({"docker", "podman", "nerdctl", "docker-compose", "podman-compose",
                              "kubectl", "oc", "k"})
_CONTAINER_VALUED = frozenset(
    "-H --host -c --context --config --log-level -f --file -p --project-name --profile --env-file "
    "--project-directory --ansi --progress -a --attach -e --env -u --user -w --workdir --index "
    "--detach-keys -v --volume --mount --publish --name --network --net --platform --entrypoint -l "
    "--label --label-file -m --memory --cpus --cpu-shares --shm-size --restart --add-host --link -h "
    "--hostname --dns --cap-add --cap-drop --gpus --ulimit --volumes-from --pull --security-opt "
    "--device --log-driver --log-opt --expose --group-add --pid --ipc --runtime --cidfile --tmpfs "
    "--stop-signal --stop-timeout -n --namespace --kubeconfig --cluster --container".split())
# Images, or compose services, whose entry point is the tool itself.
_TOOL_IMAGES = {"aws-cli": "aws", "terraform": "terraform", "opentofu": "tofu", "tofu": "tofu",
                "terragrunt": "terragrunt", "kubectl": "kubectl", "helm": "helm", "pulumi": "pulumi",
                "rclone": "rclone", "restic": "restic"}


def _bundle_takes_value(flag: str) -> bool:
    """`-itu root`: the last of several short options in one word takes the next word."""
    if flag.startswith("--") or not flag[1:].isalpha():
        return False
    valued = [f"-{c}" in _CONTAINER_VALUED for c in flag[1:]]
    return valued[-1] and not any(valued[:-1])          # in `-uroot` the value is attached


def container_command(argv: list[str]) -> tuple[str, list[str]] | None:
    """(container, command) of `docker exec db psql ...`, `docker run image ...` and the like.

    The first word after the container's name starts the command: its options are not Docker's.
    """
    if not argv or argv[0] not in _CONTAINER_TOOLS:
        return None
    kube = argv[0] in ("kubectl", "oc", "k")
    words, entry, i = [], "", 1
    while i < len(argv):
        flag, eq, value = argv[i].partition("=")
        if flag == "--":
            return (words[1], argv[i + 1:]) if kube and words[:1] == ["exec"] and words[1:] else None
        if not flag.startswith("-"):
            if flag in ("compose", "container") and not words and not kube:
                i += 1
                continue
            words.append(argv[i])
            if words[0] not in ("exec", "run") or (kube and words[0] == "run"):
                return None
            if len(words) == 2 and not kube:
                break
        elif not eq and (flag in _CONTAINER_VALUED or _bundle_takes_value(flag)):
            i += 1
            value = argv[i] if i < len(argv) else ""
        if flag == "--entrypoint":
            entry = value
        i += 1
    if kube or len(words) < 2:
        return None
    inner = argv[i + 1:]
    if words[0] == "run":
        tool = entry or _TOOL_IMAGES.get(re.sub(r"[:@].*", "", words[1].rsplit("/", 1)[-1]), "")
        if tool and inner[:1] != [tool]:
            inner = [tool, *inner]
    return words[1], inner


def _remote(tool: str, args: list[str]) -> tuple[str, str] | None:
    """(machine, command) when a cloud CLI runs a command somewhere else."""
    if tool not in _REMOTE:
        return None
    if args[:1] and args[0] in ("alpha", "beta"):
        args = args[1:]
    for verb, holds, names in _REMOTE[tool]:
        words = verb.split()
        if args[:len(words)] != words:
            continue
        rest, machine, text = args[len(words):], [], []
        i = 0
        while i < len(rest):
            flag, eq, value = rest[i].partition("=")
            i += 1
            if flag == "--":
                text += rest[i:]
                break
            if not flag.startswith("-"):
                if holds:
                    machine.append(rest[i - 1])
                    continue
                if tool == "tsh" and not machine:       # tsh ssh user@host rm -rf /data
                    machine.append(rest[i - 1])
                    continue
                # heroku run -a shop rails db:drop: everything from here on, minus our own flags
                body = rest[i - 1:]
                for j, word in enumerate(body[:-1]):
                    if word in names:
                        machine.insert(0, body[j + 1])
                        body = body[:j] + body[j + 2:]
                        break
                text += body
                break
            if not eq and i < len(rest) and not rest[i].startswith("-"):
                value = rest[i]
                i += 1
            if flag in names:
                machine.insert(0, value)
            elif flag in holds:
                text.append(_ssm_commands(value) if flag == "--parameters" else value)
        if text:
            return (machine[0] if machine else ""), " ".join(text)
    return None


def _ssm_commands(value: str) -> str:
    """commands=["a","b"], commands=a or {"commands": ["a"]}, as `aws ssm` accepts them."""
    m = re.search(r"[\"']?commands?[\"']?\s*[=:]\s*(.*)", value, re.S | re.I)
    body = (m[1] if m else value).strip()
    if body.startswith("["):
        try:
            found, _ = json.JSONDecoder().raw_decode(body)
            return "\n".join(map(str, found))
        except ValueError:
            pass
    return body.strip("[]{}\"' ")


def _skip_options(args: list[str], with_value: frozenset[str]) -> list[str]:
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        if args[i] == "--":
            return args[i + 1:]
        i += 2 if args[i] in with_value else 1
    return args[i:]


def _script(name: str, cwd: str, nested) -> bool:
    """Look inside a local script. False if there is nothing to read; a broken one is skipped."""
    text = read_text(name, cwd)
    if not text:
        return False
    try:
        nested(text, f"script {name}", cwd)
    except ShellParseError:
        pass
    return True
