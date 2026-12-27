"""Commands that destroy data without going through an infrastructure tool.

`psql -c "DROP DATABASE app"`, `prisma migrate reset` and
`curl -X DELETE https://api.host/v1/volumes/1` can do as much damage as
`terraform destroy`. Only destructive ones become intents.

Resetting a database on this machine is everyday work, so a local server is left
alone unless something about the command says production.
"""

from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

from engram.hook.intent import DESTRUCTIVE, CommandIntent, _none, _parse_args
from engram.hook.shell import SimpleCommand, basename, read_text

_LOCAL = re.compile(
    r"^(localhost|127\.[\d.]+|0\.0\.0\.0|\[?::1\]?|host\.docker\.internal|(.+\.)?(localhost|test)"
    r"|/.*)$", re.I)
_PRODUCTION = re.compile(r"(?<![a-z])(prod|production|prd|live)(?![a-z])", re.I)
_VARIABLE = re.compile(r"\$\{?(\w+)[^}]*\}?")


# ---------------------------------------------------------------------------
# SQL and friends
# ---------------------------------------------------------------------------

_DROP = re.compile(r"^drop\s+(database|schema|table|keyspace|owned|tablespace|warehouse|catalog)\b"
                   r"(\s+if\s+exists)?(\s+[^\s;]+)?", re.I)
_DROP_PART = re.compile(r"^alter\s+table\b.*?\bdrop\s+(column|partition)\b", re.I | re.S)
_TRUNCATE = re.compile(r"^truncate\b(\s+table)?(\s+[^\s;,]+)?", re.I)
_DELETE_ALL = re.compile(r"^delete\s+from\s+[^\s;]+", re.I)
_UPDATE_ALL = re.compile(r"^update\s+[^\s;]+\s+set\b", re.I)


def sql_danger(text: str) -> str:
    """The first statement in `text` that destroys data, or ""."""
    if not text or not re.search(r"\b(drop|truncate|delete|update)\b", text, re.I):
        return ""
    text = re.sub(r"/\*.*?\*/|--[^\n]*", " ", text, flags=re.S)
    text = re.sub(r"'(?:[^']|'')*'", "''", text)
    statements = [" ".join(part.split()) for part in text.split(";")]
    statements = [part for part in statements if part]
    if statements and statements[-1].lower().startswith("rollback") and \
            not any(part.lower().startswith("commit") for part in statements):
        return ""                               # a rehearsal
    for part in statements:
        for pattern in (_DROP, _DROP_PART, _TRUNCATE):
            m = pattern.match(part)
            if m:
                return m[0][:80]
        for pattern in (_DELETE_ALL, _UPDATE_ALL):
            m = pattern.match(part)
            if m and not re.search(r"\bwhere\b", part, re.I):
                return f"{m[0][:80]} (no WHERE)"
    return ""


_MONGO = re.compile(r"\bdropDatabase\s*\(|\.drop\s*\(|\.(?:deleteMany|remove)\s*\(\s*(?:\{\s*\})?\s*\)")
_REDIS = re.compile(r"^\s*(flushall|flushdb)\b", re.I | re.M)


def _mongo_danger(text: str) -> str:
    m = _MONGO.search(text)
    return m[0].strip(".( )") if m else ""


def _redis_danger(text: str) -> str:
    m = _REDIS.search(text)
    return m[1].upper() if m else ""


# ---------------------------------------------------------------------------
# Which server?
# ---------------------------------------------------------------------------

def _setting(cmd: SimpleCommand, *names: str) -> str:
    """An environment variable as the command would see it, or from a .env beside it."""
    for name in names:
        value = cmd.env.get(name) or os.environ.get(name)
        if value and not value.startswith("$"):
            return value
    dotenv = read_text(".env", cmd.cwd) if cmd.cwd else ""
    for name in names:
        m = re.search(rf"^\s*(?:export\s+)?{name}\s*=\s*['\"]?([^'\"\s#]+)", dotenv, re.M)
        if m:
            return m[1]
    return ""


def _server(cmd: SimpleCommand, danger: str, *, host: str = "", url: str = "", name: str = "",
            unknown: bool = False) -> CommandIntent:
    """Build the intent for a destructive action on a server, or drop it if that is local.

    unknown: the command does not say which server, and there is no local default.
    """
    tool = cmd.argv[0]
    said = [host, name]
    for given in (url, host):
        m = _VARIABLE.fullmatch(given)
        if m:
            value = _setting(cmd, m[1])
            said.append(m[1])                   # $PROD_DATABASE_URL already says a lot
            if given is url:
                url = value
            else:
                host = value
            unknown = unknown or not value
    if url:
        try:
            parts = urlsplit(url if "://" in url else f"//{url}")
            host, name = parts.hostname or host, parts.path.strip("/") or name
        except ValueError:
            unknown = True
    said += [host, name]

    remote = cmd.via.startswith("ssh ")
    production = any(_PRODUCTION.search(x) for x in said if x)
    local = not unknown and not remote and (not host or bool(_LOCAL.match(host)))
    if local and not production:
        return _none("local database")

    # The first label of a managed endpoint is the instance name the graph knows.
    label = host.split(".", 1)[0] if host and not re.fullmatch(r"[\d.:]+", host) else ""
    where = " on ".join(x for x in (name, host) if x) or next((x for x in said if x), "")
    return CommandIntent(f"{tool}: {danger}", where, True, f"{tool} {danger}",
                         op_class=DESTRUCTIVE, targets=[label] if label and not local else [],
                         cwd=cmd.cwd, hints=[x for x in dict.fromkeys(said) if x],
                         # A production name on a local port may be a tunnel or a copy: ask.
                         precise=not local and not unknown)


_SQL_VALUED = frozenset({
    "-h", "--host", "-d", "--dbname", "--database", "-D", "-U", "--username", "-u", "--user", "-p",
    "--port", "-P", "-c", "--command", "-e", "--execute", "-f", "--file", "-q", "--query", "-Q",
    "-S", "-i", "-v", "--url", "--queries-file", "-a", "--account", "-w", "-s", "--schema",
    "--uri", "--eval", "-n", "--defaults-file", "--authenticationDatabase", "--nsInclude", "--db",
})
_HOST_ENV = {"psql": "PGHOST", "pgcli": "PGHOST", "dropdb": "PGHOST", "pg_restore": "PGHOST",
             "mysql": "MYSQL_HOST", "mariadb": "MYSQL_HOST", "mysqladmin": "MYSQL_HOST"}
_ALWAYS_REMOTE = frozenset({"snowsql", "snow"})


def database(cmd: SimpleCommand) -> CommandIntent:
    """psql, mysql, mongosh, redis-cli, dropdb, pg_restore --clean, ..."""
    tool = cmd.argv[0]
    # mysql's -p takes no separate value, and mongorestore's flags are long ones.
    valued = _SQL_VALUED - {"-p"} if tool in ("mysql", "mariadb", "mysqladmin") else _SQL_VALUED
    if tool in ("psql", "pgcli"):
        valued -= {"-q", "-S", "-s", "-e", "-a", "-w", "-i", "-n", "-Q", "-D", "-u"}
    elif tool in ("pg_restore", "dropdb"):
        valued -= {"-c", "-e", "-i", "-a", "-w", "-s", "-v"}
    a = _parse_args(cmd.argv[1:], valued)
    files = a.get("-f", "--file", "--queries-file", "-i")
    scripts = [p for p in a.positional if p.endswith((".js", ".sql"))]
    # Combined flags such as `psql -tAc "..."` leave the statement among the positionals.
    text = ";\n".join([*(t for t in cmd.argv[1:] if not t.startswith("-")), cmd.stdin,
                       *(read_text(f, cmd.cwd) for f in [*files, *scripts])])
    names = [p for p in a.positional if not re.search(r"\s", p) and p not in scripts]

    if tool in ("mongosh", "mongo"):
        danger = _mongo_danger(text)
    elif tool in ("redis-cli", "valkey-cli", "keydb-cli"):
        danger = _redis_danger(" ".join(names) + "\n" + "\n".join(names) + "\n" + cmd.stdin)
        names = []
    elif tool == "dropdb":
        danger = "drop database"
    elif tool == "mysqladmin":
        danger = "drop database" if "drop" in names else ""
        names = [n for n in names if n != "drop"]
    elif tool == "pg_restore":
        danger = "restore --clean" if a.has("-c", "--clean") and a.has("-d", "--dbname") else ""
        names = []
    elif tool == "mongorestore":
        danger = "restore --drop" if a.has("--drop") else ""
        names = []
    else:
        danger = sql_danger(text)
    if not danger:
        return _none(f"{tool} without a destructive statement")

    given = [*a.get("--url", "--uri", "-d", "--dbname", "--database", "-D", "--db"), *names]
    if tool in ("redis-cli", "valkey-cli", "keydb-cli"):
        given = a.get("-u")
    url = next((g for g in given if "://" in g or g.startswith("$")), "")
    m = re.search(r"\bhost=(\S+)", " ".join(given))          # psql "host=db dbname=app"
    host = a.first("-h", "--host") or (a.first("-S") if tool == "sqlcmd" else "") or \
        (m[1] if m else "") or (names[0] if tool == "cqlsh" and names else "")
    if not host and not url and tool in _HOST_ENV:
        host = _setting(cmd, _HOST_ENV[tool])
    name = next((g for g in given if "://" not in g and "$" not in g and "=" not in g
                 and g != host), "")
    return _server(cmd, danger, host=host, url=url, name=name or a.first("-a", "--account"),
                   unknown=tool in _ALWAYS_REMOTE)


# ---------------------------------------------------------------------------
# Migration tools: they act on whatever the project's settings point at.
# ---------------------------------------------------------------------------

_MIGRATIONS: dict[str, re.Pattern[str]] = {
    "prisma": re.compile(r"migrate reset|db push.*--(?:force-reset|accept-data-loss)"),
    "manage.py": re.compile(r"^(?:flush|reset_db|sqlflush.*)\b|^migrate \S+ zero\b"),
    "rails": re.compile(r"db:(?:drop|reset|purge|schema:load|migrate:reset)\b"),
    "rake": re.compile(r"db:(?:drop|reset|purge|schema:load|migrate:reset)\b"),
    "artisan": re.compile(r"^(?:migrate:(?:fresh|reset|refresh)|db:wipe)\b"),
    "alembic": re.compile(r"\bdowngrade base\b"),
    "knex": re.compile(r"migrate:rollback.*--all"),
    "sequelize": re.compile(r"db:drop|db:migrate:undo:all"),
    "sequelize-cli": re.compile(r"db:drop|db:migrate:undo:all"),
    "typeorm": re.compile(r"schema:drop"),
    "mix": re.compile(r"ecto\.(?:drop|reset)\b"),
    "flyway": re.compile(r"\bclean\b"),
    "liquibase": re.compile(r"\bdrop-?all\b", re.I),
    "dbmate": re.compile(r"\bdrop\b"),
    "migrate": re.compile(r"\bdrop\b"),
    "goose": re.compile(r"\breset\b"),
}
# These use a development database unless told otherwise.
_DEV_BY_DEFAULT = frozenset({"rails", "rake", "mix"})
_MODE_ENV = ("RAILS_ENV", "RACK_ENV", "MIX_ENV", "NODE_ENV", "APP_ENV", "DJANGO_SETTINGS_MODULE",
             "FLASK_ENV", "ENVIRONMENT")


def migration(cmd: SimpleCommand) -> CommandIntent:
    argv = cmd.argv
    if argv[0] in ("python", "python3", "php", "ruby"):
        rest = argv[2:] if argv[1:2] == ["-m"] else argv[1:]
        if not rest or basename(rest[0]) not in _MIGRATIONS:
            return _none("not a migration tool")
        argv = [basename(rest[0]), *rest[1:]]
        cmd = SimpleCommand(argv, cmd.env, cmd.cwd, cmd.via, cmd.stdin_args, cmd.stdin)
    m = _MIGRATIONS[argv[0]].search(" ".join(argv[1:]))
    if not m:
        return _none(f"{argv[0]} without a reset")
    danger = " ".join(m[0].split())
    a = _parse_args(argv[1:], frozenset({"--url", "-url", "-database", "--database", "--settings",
                                         "--env", "-e", "--schema", "--config"}))
    mode = a.first("--settings", "--env", "-e") or \
        next((cmd.env[k] for k in _MODE_ENV if cmd.env.get(k)), "")
    url = a.first("--url", "-url", "-database", "--database") or _setting(cmd, "DATABASE_URL")
    host = "" if url else _setting(cmd, "DB_HOST", "PGHOST")
    if re.search(r"(?<![a-z])(test|dev|development|local)(?![a-z])", mode, re.I) and not url:
        return _none("development database")
    unknown = not url and not host and (bool(mode) or argv[0] not in _DEV_BY_DEFAULT)
    if url.startswith(("sqlite", "file:")):
        return _none("local database file")
    intent = _server(cmd, danger, host=host, url=url, unknown=unknown)
    if intent.is_infra_command and mode:
        intent.hints.append(mode)
    return intent


# ---------------------------------------------------------------------------
# Raw API calls
# ---------------------------------------------------------------------------

_HTTP_VALUED = frozenset({
    "-X", "--request", "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode",
    "--data-ascii", "--json", "-F", "--form", "--form-string", "-H", "--header", "-u", "--user",
    "-o", "--output", "-A", "--user-agent", "-e", "--referer", "-b", "--cookie", "-c",
    "--cookie-jar", "-x", "--proxy", "-m", "--max-time", "--connect-timeout", "-w", "--write-out",
    "-T", "--upload-file", "-K", "--config", "--cacert", "--cert", "--key", "--retry", "--url",
    "--method", "--body-data", "--body-file", "--post-data", "--post-file", "-f", "--field",
    "--raw-field", "--input", "-q", "--jq", "-t", "--template", "--hostname", "--resolve",
})
_CURL_SWITCHES = frozenset({"-f", "-q", "-t"})     # these take no value in curl
_BODY_FLAGS = ("-d", "--data", "--data-raw", "--data-binary", "--data-ascii", "--data-urlencode",
               "--json", "--body-data", "--post-data", "--body-file", "--post-file", "-f", "-F",
               "--field", "--raw-field", "--input", "-T", "--form", "--form-string")
_VERBS = r"(?:delete|destroy|remove|drop|purge|terminate|wipe|erase)"
_MUTATION = re.compile(r"\bmutation\b.*?[{\s]((?:\w*(?:Delete|Destroy|Remove|Drop|Purge|Terminate"
                       r"|Wipe|Erase)|" + _VERBS + r")[A-Z_]?\w*)\s*[({]", re.S)
_DELETE_PATH = re.compile(rf"(?:^|[/_-]){_VERBS}/?$", re.I)


def http(cmd: SimpleCommand) -> CommandIntent:
    """curl, wget, httpie and `gh api` calls that delete something on another machine."""
    tool, args = cmd.argv[0], cmd.argv[1:]
    if tool == "gh":
        if args[:1] and args[0] in ("repo", "release", "secret", "variable") and \
                args[1:2] in (["delete"], ["remove"]):
            op = f"gh {args[0]} delete"
            named = _parse_args(args[2:], frozenset({"-R", "--repo", "-e", "--env", "-o", "--org"}))
            name = named.positional[0] if named.positional else ""
            hints = [h for h in (name, *named.get("-R", "--repo", "-e", "--env")) if h]
            return CommandIntent(op, name, True, op, op_class=DESTRUCTIVE, cwd=cmd.cwd, hints=hints)
        if args[:1] != ["api"]:
            return _none("gh without api")
        args = args[1:]
    a = _parse_args(args, _HTTP_VALUED - _CURL_SWITCHES if tool == "curl" else _HTTP_VALUED)
    words = a.positional
    method = (a.first("-X", "--request", "--method")).upper()
    if tool in ("http", "https", "xh", "xhs") and words and words[0].isalpha() and \
            words[0].isupper():
        method, words = words[0], words[1:]
    url = a.first("--url") or next((w for w in words if "." in w or ":" in w or "/" in w or
                                    w.startswith("$") or w == "graphql"), "")

    body = " ".join(read_text(v[1:], cmd.cwd) if v.startswith("@") and len(v) > 1 else v
                    for v in a.get(*_BODY_FLAGS)) + " " + cmd.stdin
    body += " ".join(read_text(v, cmd.cwd) for v in a.get("--body-file", "--post-file", "--input"))
    body = body.replace("\\n", " ").replace('\\"', '"')

    bare = re.sub(r"[?#].*", "", url)          # a query string may hold a token
    m = _MUTATION.search(body)
    if method == "DELETE":
        danger = "DELETE"
    elif m:
        danger = f"mutation {m[1]}"
    elif (method or ("POST" if body.strip() else "GET")) != "GET" and _DELETE_PATH.search(bare):
        danger = method or "POST"
    else:
        return _none(f"{tool} without a delete")

    if tool == "gh":
        host = a.first("--hostname") or "api.github.com"
    else:
        try:
            host = urlsplit(bare if "://" in bare else f"//{bare}").hostname or ""
        except ValueError:
            host = ""
    if host and _LOCAL.match(host) and not cmd.via.startswith("ssh "):
        return _none("request to this machine")
    shown = re.sub(r"//[^/@]*@", "//", bare)   # nor should a password be shown
    # An id in a URL says little about what it is, so this is always a question.
    return CommandIntent(f"{tool} {danger}", shown, True, f"{tool} {danger}",
                         op_class=DESTRUCTIVE, cwd=cmd.cwd, precise=False,
                         hints=[h for h in (host.replace(".", "/"), shown) if h])


HANDLERS = {
    **dict.fromkeys(("psql", "pgcli", "mysql", "mariadb", "mysqladmin", "cockroach", "sqlcmd",
                     "clickhouse", "clickhouse-client", "cqlsh", "snowsql", "snow", "dropdb",
                     "pg_restore", "mongosh", "mongo", "mongorestore", "redis-cli", "valkey-cli",
                     "keydb-cli"), database),
    **dict.fromkeys((*_MIGRATIONS, "python", "python3", "php", "ruby"), migration),
    **dict.fromkeys(("curl", "wget", "http", "https", "xh", "xhs", "gh"), http),
}
