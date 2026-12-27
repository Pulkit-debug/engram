"""Keep secrets out of the graph and out of MCP responses.

Engram indexes .env files, compose files and manifests, and hands what it finds
to an AI agent. The agent needs to know THAT `STRIPE_KEY` exists and WHICH host
`DATABASE_URL` points at. It never needs the credential itself, so values are
redacted before they are stored. Hostnames, ARNs, bucket names, ports and plain
settings survive, because value-match inference and people both rely on them.
"""

from __future__ import annotations

import math
import re

REDACTED = "<redacted>"

# Matched against whole name segments, so KEYCLOAK_HOST and TOKENIZER are not secrets.
_SECRET_SEGMENTS = frozenset({
    "password", "passwd", "pass", "pwd", "passphrase", "secret", "secrets", "token",
    "tokens", "credential", "credentials", "creds", "privatekey", "auth",
    "salt", "signature", "jwt", "pat", "cookie", "webhook", "requirepass", "masterauth",
    "dbpass", "userpass", "keypass", "storepass", "pw",
})
# PGPASSWORD, clientsecret, authtoken: the last part is glued to a prefix.
_SECRET_ENDING = re.compile(r"(?:password|passwd|passphrase|secret|token|apikey|secretkey|accesskey)$")
_KEY_QUALIFIERS = frozenset({
    "api", "access", "private", "secret", "signing", "encryption", "master", "account",
    "service", "shared", "storage", "license", "ssh", "deploy", "app", "publishable",
    "stripe", "client", "session", "auth", "host", "admin", "webhook", "hmac", "aes",
})
_PIN_QUALIFIERS = frozenset({"admin", "user", "security", "access", "login", "card", "auth"})
# NAME says "secret" but the value is about one, or points to one: useful and harmless.
_POINTER_SUFFIXES = frozenset({
    "name", "arn", "path", "file", "id", "url", "uri", "endpoint", "host", "ref", "type",
    "expiry", "ttl", "length", "enabled", "issuer", "algorithm", "region", "bucket", "table",
    "queue", "topic", "service", "server", "db", "database", "port", "provider", "mode", "method",
    "role", "count", "limit", "size", "window", "version", "class", "image", "env", "prefix",
    "audience", "scope", "scopes", "store", "namespace", "domain", "dir", "directory", "user",
    "username", "group", "project", "backend", "rotation", "days", "hours", "minutes", "seconds",
})

_URL_USERINFO = re.compile(r"(?<![\w+.\-])(?P<scheme>[a-zA-Z][\w+.\-]{0,30})://(?P<info>(?:(?!://)[^\s\"'<>])*)@")
_QUERY_SECRET = re.compile(
    r"(?i)([?&;](?:password|pwd|pass|token|secret|sig|signature|key|api_?key|access_?key|"
    r"sharedaccesskey|accountkey|auth|access_token|client_secret)=)[^&;\s\"']+")
_VALUE = re.compile(r"""(?P<value>"(?:[^"\\\n]|\\.)*"|'[^'\n]*'|[^\s;,&"'<>]+)""")
# NAME=value, NAME: value, "name": "value"
_ASSIGN = re.compile(r"""(?<![\w:/.\-])(?P<name>(?:--?)?[A-Za-z_][\w.\-]*)(?P<sep>["']?[ \t]*(?:=>|[=:])[ \t]*)""")
_FLAG = re.compile(r"(?<!\S)(?P<name>--?[A-Za-z][\w\-]+)(?P<sep>[ \t]+)(?!-)")
_DEFAULT = re.compile(r"\$\{(?P<name>\w+)(?P<sep>:?[-=+])(?P<value>[^{}]*)\}")
_AUTH_HEADER = re.compile(r"(?i)(\bauthorization[\"']?\s*[:=]\s*[\"']?(?:\w+\s+)?)([^\s\"']+)")
_BEARER = re.compile(r"(?i)\b(bearer|basic)(\s+)(?=\S*\d|\S{20,})([\w.~+/=\-]{6,})")
_CURL_USER = re.compile(r"(\bcurl\b[^\n|;]{0,400}?\s(?:-u|--user|-U|--proxy-user)[ =]?[\"']?[^\s:\"']+:)"
                        r"([^\s\"']+)")
_SHORT_PASSWORD = re.compile(r"(\b(?:mysql\w*|mariadb)\b[^\n|;]{0,400}?\s-p|\bsshpass\s+-p\s*)([^\s\"']+)")
# Values that hold no secret themselves: another variable, an expression, a plain setting.
_CODE = re.compile(
    r"^(?:\$|\{\{|<|%\(|\(|\[|\{|(?:var|local|data|module|each|self|secrets|vars|env|config|settings"
    r"|process\.env|os|import\.meta|random_\w+|aws_\w+|google_\w+|azurerm_\w+|kubernetes_\w+"
    r"|vault_\w+)\.[\w\[(]|(?:true|false|null|none|nil|yes|no|on|off|required|optional|enabled"
    r"|disabled|string|\d{1,3}|\|-?|>-?|~)$)", re.I)
_KNOWN_TOKENS = re.compile(
    r"(?:\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b|\bglpat-[\w\-]{16,}"
    r"|\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{4,}|\bsk-[A-Za-z0-9_\-]{16,}"
    r"|\bxox[abprs]-[A-Za-z0-9\-]{8,}|\bAIza[0-9A-Za-z_\-]{30,}|\bnpm_[A-Za-z0-9]{30,}"
    r"|\bSG\.[\w\-]{16,}\.[\w\-]{16,}|\bhvs\.[\w\-]{20,}|\bdop_v1_[a-f0-9]{40,}"
    r"|\beyJ[\w\-]{8,}\.[\w\-]{8,}\.[\w\-]*"
    r"|\bwhsec_[A-Za-z0-9]{16,}|\bya29\.[\w\-]{20,}|\bbot\d{6,}:[\w\-]{30,}"
    r"|https://hooks\.slack\.com/services/\S+"
    r"|https://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\S+"
    r"|-----BEGIN[ A-Z]*PRIVATE KEY-----[\s\S]*?(?:-----END[ A-Z]*PRIVATE KEY-----|\Z))")
_REFERENCE = re.compile(r"^\s*(?:\$\w+|\$\{[\w.\-]+(?::?\?[^}]*)?\}|\{\{[^{}]*\}\}|<[^>]*>)\s*$")


def _segments(name: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name or "")
    return [s for s in re.split(r"[^a-z0-9]+", spaced.lower()) if s]


def is_secret_name(name: str) -> bool:
    """True if a variable with this name conventionally holds a credential."""
    segs = _segments(name)
    if not segs:
        return False
    if len(segs) > 1 and segs[-1] in _POINTER_SUFFIXES:
        return False
    if any(s in _SECRET_SEGMENTS or _SECRET_ENDING.search(s) for s in segs):
        return True
    if segs[-1] == "pin" and len(segs) > 1 and segs[-2] in _PIN_QUALIFIERS:
        return True
    return any(s == "key" and i > 0 and segs[i - 1] in _KEY_QUALIFIERS
               for i, s in enumerate(segs))


def _looks_random(value: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9+/=_\-]{28,}", value) or "/" in value.strip("/")[:12]:
        return False
    if not (re.search(r"\d", value) and re.search(r"[A-Za-z]", value)):
        return False
    # my-prod-uploads-2024-archive-logs is a name someone typed, not a key.
    words = re.split(r"[-_]", value)
    if len(words) >= 3 and all(w.isalpha() or w.isdigit() for w in words if w):
        return False
    counts = [value.count(c) / len(value) for c in set(value)]
    return -sum(p * math.log2(p) for p in counts) > 3.9


def _userinfo(m: re.Match[str]) -> str:
    """user:password@ in a URL. The password may itself contain "@", "/" or ":"."""
    scheme, info = m["scheme"], m["info"]
    user, colon, password = info.partition(":")
    if "/" in user or "?" in user:
        return m[0]                                 # an "@" in the path or the query
    web = scheme.lower() in ("http", "https")
    if colon:
        if web and re.match(r"\d+(?:[/?]|$)", password) and "/" in password:
            return m[0]                             # https://host:8443/@scope/package
        return f"{scheme}://{user}:{REDACTED}@"
    if (web and user.lower() != "git") or _looks_random(user):
        return f"{scheme}://{REDACTED}@"            # https://<token>@host
    return m[0]


def _hide_named(pattern: re.Pattern[str], text: str) -> str:
    """Hide the value in NAME=value wherever the name says it is a credential.

    Only the name is skipped when it is harmless, so `notes: password=x` is still caught.
    """
    out, done = [], 0
    for m in pattern.finditer(text):
        name, sep = m["name"], m["sep"]
        if m.start() < done or not is_secret_name(name):
            continue
        v = _VALUE.match(text, m.end())
        if not v:
            continue
        value, bare = v[0], v[0].strip("\"'")
        if not bare or REDACTED in value or _CODE.match(bare) or \
                "://" in bare or bare.startswith("arn:"):
            continue
        if sep == ":" and not re.search(r"(?i)pass(?:word|wd|phrase)?$|pwd$", name):
            continue                                # auth-token:1.4 is an image, not a secret
        quote = value[0] if value[0] in "\"'" else ""
        out += [text[done:v.start()], quote, REDACTED, quote]
        done = v.end()
    return "".join([*out, text[done:]])


def redact_text(text: str) -> str:
    """Scrub recognisable credentials from free text, such as a context snippet."""
    if not text:
        return text
    text = _KNOWN_TOKENS.sub(REDACTED, text)
    text = _URL_USERINFO.sub(_userinfo, text)
    text = _QUERY_SECRET.sub(lambda m: m[1] + REDACTED, text)
    text = _DEFAULT.sub(_default, text)
    for pattern in (_AUTH_HEADER, _CURL_USER, _SHORT_PASSWORD):
        text = pattern.sub(lambda m: m[0] if m[2][0] in "$<{" else m[1] + REDACTED, text)
    text = _BEARER.sub(lambda m: m[1] + m[2] + REDACTED, text)
    return _hide_named(_ASSIGN, _hide_named(_FLAG, text))


def _default(m: re.Match[str]) -> str:
    """${DB_PASSWORD:-hunter2} carries a real password."""
    if m["value"] and is_secret_name(m["name"]) and "://" not in m["value"]:
        return f"${{{m['name']}{m['sep']}{REDACTED}}}"
    return m[0]


def redact_value(name: str, value: str) -> str:
    """The version of an env var's value that is safe to store and to show an agent."""
    if not value or _REFERENCE.match(value):
        return value
    scrubbed = redact_text(value)
    secret = is_secret_name(name)
    m = _DEFAULT.fullmatch(scrubbed.strip())
    if m:
        if secret and m["value"] and "://" not in m["value"]:
            return f"${{{m['name']}{m['sep']}{REDACTED}}}"
        return scrubbed
    # A URL keeps its host, and an ARN its name, even when the variable's name says "secret".
    if "://" in scrubbed or scrubbed.startswith("arn:") or \
            scrubbed.lower() in ("true", "false", "yes", "no"):
        return scrubbed
    if secret or _looks_random(scrubbed.strip()):
        return REDACTED
    return scrubbed
