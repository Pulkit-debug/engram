# Platform support

Engram is Python 3.11+ with no compiled code of its own. CI is set up to run the test suite on
Ubuntu, macOS and Windows with Python 3.11 and 3.12;
[see the latest runs](https://github.com/Pulkit-debug/engram/actions/workflows/ci.yml).

| | Differences |
|---|---|
| **Linux** | None known. |
| **macOS** | None known. |
| **Windows** | File modes do not apply, so the data directory and signing key are protected by your user profile's permissions only. Tests that need POSIX modes, hard links or symlinks are skipped. |

The shell scripts in `tests/` need bash (Git Bash works on Windows).

Where things are kept:

| | |
|---|---|
| Config | `~/.engram/config.yaml` |
| Database and signing key | `~/.engram/data/`, or `$ENGRAM_DATA_DIR` |

Problem on your platform? Please open an issue with the output of `engram diagnose`. Check it
first: it contains paths from your machine.
