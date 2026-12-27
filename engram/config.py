"""Engram configuration: one dataclass, one YAML file, two env-var overrides.

Unknown keys are ignored, so config files written for older versions keep loading.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from engram.host import local_path

# No third-party imports up here: the hook loads this module before every
# infrastructure command. yaml is imported only when there is a file to parse.

_USER_CONFIG_DIR = Path.home() / ".engram"
_USER_CONFIG_FILE = _USER_CONFIG_DIR / "config.yaml"


class EngramError(Exception):
    """A problem the user can fix. The CLI prints the message instead of a traceback."""

    code = "error"


class ConfigError(EngramError):
    code = "bad_config"


@dataclass
class Config:
    """Runtime configuration. Defaults are tuned for the common solo case."""

    data_dir: Path = _USER_CONFIG_DIR / "data"
    log_dir: Path = _USER_CONFIG_DIR / "logs"

    # Directories `engram index` scans when no --path is given.
    watch_paths: list[Path] = field(default_factory=list)

    # Ignore globs (fnmatch). Dotdirs are skipped wholesale by the crawler.
    ignore_globs: list[str] = field(default_factory=lambda: [
        "node_modules", "__pycache__", "dist", "build", "target",
        ".terraform", "*.lock", "*.min.js", "*.min.css", "*.map",
    ])

    # Hard cap to keep the indexer well-behaved on a $400 laptop.
    max_file_size_kb: int = 500

    # The HMAC key used to sign codified-context emissions. If empty, a random one
    # is created on first use and kept in <data_dir>/signing.key.
    signing_key: str = ""

    # Markers used to detect project roots when walking directories.
    project_markers: list[str] = field(default_factory=lambda: [
        ".git", "package.json", "pyproject.toml", "requirements.txt",
        "Dockerfile", "docker-compose.yml", "docker-compose.yaml",
        "Makefile", "go.mod", "Cargo.toml", "Jenkinsfile",
        "Chart.yaml", "kustomization.yaml", "main.tf", "terragrunt.hcl",
    ])

    @property
    def db_path(self) -> Path:
        return self.data_dir / "engram.db"

    def ensure_dirs(self) -> None:
        private_dir(self.data_dir)


def private_dir(path: Path) -> None:
    """Create a directory only its owner can enter.

    A directory that already exists is left alone unless it is ours (~/.engram):
    ENGRAM_DATA_DIR may point somewhere shared.
    """
    home = _USER_CONFIG_DIR
    if home in path.parents and not home.exists():
        home.mkdir(parents=True, mode=0o700)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        for p in (home, path):
            if (p == home or home in p.parents) and p.exists() and p.stat().st_mode & 0o077:
                p.chmod(0o700)


def load_config(path: Path | None = None) -> Config:
    """Load config from ~/.engram/config.yaml (or *path*) over the defaults."""
    cfg = Config()
    data = _read(path or _USER_CONFIG_FILE)

    if data.get("data_dir"):
        cfg.data_dir = _expand(data["data_dir"])
    if data.get("log_dir"):
        cfg.log_dir = _expand(data["log_dir"])
    cfg.watch_paths = [_expand(p) for p in _as_list(data.get("watch_paths"))]
    if isinstance(data.get("ignore_globs"), list):
        cfg.ignore_globs = [str(g) for g in data["ignore_globs"]]
    if isinstance(data.get("max_file_size_kb"), int):
        cfg.max_file_size_kb = data["max_file_size_kb"]
    if data.get("signing_key"):
        cfg.signing_key = str(data["signing_key"])

    # Env var overrides win over file. Useful for CI and ephemeral testing.
    if os.environ.get("ENGRAM_DATA_DIR"):
        cfg.data_dir = _expand(os.environ["ENGRAM_DATA_DIR"])
    if os.environ.get("ENGRAM_SIGNING_KEY"):
        cfg.signing_key = os.environ["ENGRAM_SIGNING_KEY"]

    try:
        cfg.ensure_dirs()
    except OSError as exc:
        raise ConfigError(f"Cannot create {exc.filename or cfg.data_dir}: {exc.strerror or exc}. "
                          "Set ENGRAM_DATA_DIR to a directory you can write to.") from exc
    return cfg


def write_default_user_config() -> Path:
    """Create ~/.engram/config.yaml with sane defaults if it doesn't exist."""
    if not _USER_CONFIG_FILE.exists():
        _write(_USER_CONFIG_FILE,
               "# Engram configuration\n"
               "# Directories to index. `engram init --path DIR` adds one.\n"
               "watch_paths: []\n")
    return _USER_CONFIG_FILE


def add_watch_paths(paths: Iterable[Path], file: Path | None = None) -> list[str]:
    """Add directories to watch_paths in the config file. Returns the ones that were new.

    Only the watch_paths entry is rewritten; comments and other settings stay as they are.
    """
    file = file or _USER_CONFIG_FILE
    current = [str(p) for p in _as_list(_read(file).get("watch_paths"))]
    known = {_expand(p) for p in current}
    added = []
    for p in map(_expand, paths):
        if p not in known:
            known.add(p)
            added.append(str(p))
    if not added:
        return []

    import yaml

    block = yaml.safe_dump({"watch_paths": current + added}, allow_unicode=True,
                           default_flow_style=False, width=10**6)
    text = _read_text(file)
    span = _key_span(text, "watch_paths")
    if span:
        text = text[:span[0]] + block.rstrip("\n") + text[span[1]:]
    else:
        text = text + ("" if not text or text.endswith("\n") else "\n") + block
    _write(file, text)
    return added


def _key_span(text: str, key: str) -> tuple[int, int] | None:
    """Where `key: value` sits in a YAML mapping, without the comments after it."""
    import yaml

    root = yaml.compose(text, Loader=yaml.SafeLoader)
    for k, v in root.value if isinstance(root, yaml.MappingNode) else []:
        if k.value == key:
            # A block list's own end mark runs on to the next token.
            last = v.value[-1] if isinstance(v, yaml.SequenceNode) and v.value and not v.flow_style else v
            return k.start_mark.index, last.end_mark.index
    return None


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path} is not UTF-8 text ({exc.reason} at byte {exc.start}). "
                          "Save it as UTF-8.") from exc
    except OSError as exc:
        raise ConfigError(f"Cannot read {path}: {exc.strerror or exc}.") from exc


def _read(path: Path) -> dict[str, Any]:
    text = _read_text(path)
    if not text.strip():
        return {}
    import yaml

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        what = getattr(exc, "problem", None) or "cannot be parsed"
        raise ConfigError(f"{path} is not valid YAML:{where}: {what}. "
                          "Fix that line, or delete the file to go back to the defaults.") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain `key: value` settings, not a {type(data).__name__}.")
    return data


def _write(path: Path, text: str) -> None:
    """Write the config file so that only the owner can read it: it may hold signing_key."""
    private_dir(path.parent)
    target = path.resolve()  # keep a symlinked config a symlink
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with open(os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w",
                  encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return [v for v in value if v]
    return [value] if isinstance(value, str) and value else []


def _expand(p: str | Path) -> Path:
    return Path(local_path(os.path.expandvars(str(p)))).resolve()
