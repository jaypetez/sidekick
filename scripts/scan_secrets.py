"""Check that no secrets have leaked into this git repository.

Three passes, each reporting *where* a problem is, never the secret itself:

1. **Pattern scan** with gitleaks (if it's on PATH): every commit on every
   branch, plus uncommitted changes. Known test fixtures are listed in
   ``.gitleaksignore``.
2. **Known-value scan:** every real-looking value in your env files
   (``.env`` by default) is searched for in tracked files and in the full
   history. This catches leaks that no generic pattern would flag, such as a
   token pasted into a doc. Only the variable *name* is printed.
3. **Tracked-file check:** files that should never be committed (``.env``,
   ``*.secret``, SQLite DBs, compose overrides, key files).

Run it wherever the real ``.env`` lives, e.g. on the server that hosts the bot:

    python scripts/scan_secrets.py                 # uses the repository's .env
    python scripts/scan_secrets.py --env /path/to/other.env --env ~/tunnel.env

Exit status is 0 when clean, 1 when anything needs a look.
"""

from __future__ import annotations

import argparse
import fnmatch
import io
import os
import re
import shutil
import subprocess  # nosec B404 - runs git/gitleaks with fixed argument lists
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

try:
    from dotenv import dotenv_values
except ImportError:  # copied to a host without the bot's Python environment
    dotenv_values = None

# Values shorter than this are too likely to match by accident ("true", ports).
MIN_VALUE_LEN = 12

# Values that are placeholders or ordinary settings, not secrets.
PLACEHOLDER_HINTS = (
    "your_",
    "_here",
    "replace",
    "example",
    "changeme",
    "placeholder",
    "xxxxxxxx",
)
NON_SECRET_KEYS = {
    "TIMEZONE",
    "LLM_PROVIDER",
    "CLAUDE_MODEL",
    "OLLAMA_MODEL",
    "OLLAMA_BASE_URL",
    "SIDEKICK_WEB_HOST",
    "SIDEKICK_API_URL",
    "SIDEKICK_CONFIG_DIR",
    "SIDEKICK_DB_PATH",
    "SIDEKICK_HOST_CONFIG",
    "SIDEKICK_UPDATE_REPO",
}
# Not secret as a whole, but may contain a password: ``http://user:pass@host``.
URL_KEYS = {"OLLAMA_BASE_URL", "SIDEKICK_API_URL"}

FORBIDDEN_TRACKED = (
    ".env",
    ".env.*",
    "*.secret",
    "*.db",
    "*.sqlite",
    "*.pem",
    "*.key",
    "id_rsa*",
    "id_ed25519*",
    "credentials.json",
    "token.json",
    "runtime.json",
    "runtime.json.corrupt-*",
    "docker-compose.override.yml",
    "tunnel.env",
)
ALLOWED_TRACKED = {".env.example"}


def _git(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run git. Never pass a secret in ``args``: every user can list them. Use ``stdin``."""
    return subprocess.run(  # nosec B603 B607 - fixed git invocation
        ["git", *args],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _blobs_containing(values: set[str]) -> dict[str, list[str]]:
    """Map each value to the ids of the files in history (any version) that hold it."""
    needles = {value: value.encode("utf-8") for value in values}
    found: dict[str, list[str]] = {value: [] for value in values}
    listed = _git("rev-list", "--objects", "--all")
    if listed.returncode:
        raise RuntimeError("git rev-list failed; the history was not searched")
    with tempfile.TemporaryFile() as ids:  # a pipe could fill up and block both sides
        ids.write(
            "".join(
                f"{line.split(' ', 1)[0]}\n" for line in listed.stdout.split("\n") if line
            ).encode()
        )
        ids.seek(0)
        with subprocess.Popen(  # nosec B603 B607 - fixed git invocation
            ["git", "cat-file", "--batch", "--buffer"], stdin=ids, stdout=subprocess.PIPE
        ) as proc:
            while header := proc.stdout.readline().split():
                oid, kind, size = header
                data = proc.stdout.read(int(size) + 1)
                if kind == b"blob":
                    for value, needle in needles.items():
                        if needle in data:
                            found[value].append(oid.decode())
    if proc.returncode:
        raise RuntimeError("git cat-file failed; the history was not searched")
    return found


def _parse_env(path: Path) -> dict[str, set[str]]:
    """Map each variable to the forms of its value to look for.

    That is the value the bot loads (python-dotenv) plus the value as written,
    which differs when it has escapes or ``${VAR}``, and is all there is when
    python-dotenv is missing or rejects the line.
    """
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    written: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.removeprefix("export ").strip()
        quoted = re.match(r"""\s*(['"])((?:\\.|(?!\1)[^\\])*)\1""", value)
        if quoted:
            written[key] = quoted[2]
        else:
            written[key] = re.sub(r"\s+#.*", "", value).strip().strip("'\"")
    loaded = dotenv_values(stream=io.StringIO(text)) if dotenv_values else {}
    values: dict[str, set[str]] = {}
    for source in (written, loaded):
        for key, parsed in source.items():
            if parsed:
                values.setdefault(key, set()).add(parsed)
    return values


def _url_passwords(url: str) -> set[str]:
    """The password in ``url``, as written and decoded."""
    try:
        password = urlsplit(url if "://" in url else f"http://{url}").password
    except ValueError:
        password = None
    if password is None:
        # Not a valid URL, such as one with an unescaped "/" in the password.
        password = url.rpartition("@")[0].rpartition("://")[2].partition(":")[2]
    return {password, unquote(password)} - {""}


def _looks_secret(key: str, value: str) -> bool:
    if key in NON_SECRET_KEYS or len(value) < MIN_VALUE_LEN:
        return False
    lowered = value.lower()
    return not any(hint in lowered for hint in PLACEHOLDER_HINTS)


def gitleaks_scan() -> int:
    exe = shutil.which("gitleaks")
    if exe is None:
        print("[1/3] gitleaks not installed - pattern scan SKIPPED.")
        print("      Install: https://github.com/gitleaks/gitleaks#installing")
        return 0
    problems = 0
    for label, extra in (
        ("history", []),
        ("unstaged changes", ["--pre-commit"]),
        ("staged changes", ["--pre-commit", "--staged"]),
    ):
        result = subprocess.run(  # nosec B603 - fixed gitleaks invocation
            [exe, "git", "--redact", "--no-banner", "--log-level", "warn", *extra, "."],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode == 0:
            print(f"[1/3] gitleaks {label}: clean")
        else:
            problems += 1
            print(f"[1/3] gitleaks {label}: FINDINGS (values redacted)")
            print(result.stdout or result.stderr)
    return problems


def known_value_scan(env_files: list[Path], *, required: bool = True) -> int:
    """``required``: a missing file is a problem, because its values go unchecked."""
    problems = 0
    candidates: dict[str, set[str]] = {}
    if dotenv_values is None:
        print("[2/3] python-dotenv not installed - values spanning several lines are not checked")
    for env_file in env_files:
        if not env_file.is_file():
            problems += required
            print(f"[2/3] {env_file}: " + ("NOT FOUND" if required else "not found, skipped"))
            continue
        for key, values in _parse_env(env_file).items():
            if key in URL_KEYS:
                values = set().union(*(_url_passwords(value) for value in values))
                key = f"{key} (password)"
            secrets = {value for value in values if _looks_secret(key, value)}
            if secrets:
                candidates.setdefault(f"{env_file.name}:{key}", set()).update(secrets)
    if not candidates:
        print("[2/3] known-value scan: no real-looking values to check")
        return problems
    leaks = 0
    in_history = _blobs_containing(set().union(*candidates.values()))
    for label, values in sorted(candidates.items()):
        tracked: list[str] = []
        commits: list[str] = []
        for value in sorted(values):
            # git grep would look for each line on its own, and match every file on
            # an empty one. The history search takes the value as a whole.
            if "\n" not in value:
                found = _git("grep", "-l", "-F", "-f", "-", stdin=value + "\n")
                tracked += found.stdout.splitlines()
            for blob in in_history[value]:
                log = _git("log", "--all", "--format=%ct %h", "-m", f"--find-object={blob}")
                commits += log.stdout.splitlines()
        tracked = list(dict.fromkeys(tracked))
        # Oldest first: that is where the value came in. Later ones may only have
        # edited the file around it.
        commits = [line.split()[1] for line in sorted(set(commits))]
        if tracked or commits:
            leaks += 1
            where = ", ".join(tracked) or "-"
            print(
                f"[2/3] LEAK: value of {label} found - tracked files: {where}; "
                f"commits: {', '.join(commits[:10]) or '-'}"
            )
    if not leaks:
        print(f"[2/3] known-value scan: {len(candidates)} values checked, none in git")
    return problems + leaks


def tracked_file_scan() -> int:
    problems = 0
    for path in _git("ls-files").stdout.splitlines():
        name = Path(path).name
        if name in ALLOWED_TRACKED:
            continue
        if any(fnmatch.fnmatch(name, pattern) for pattern in FORBIDDEN_TRACKED):
            problems += 1
            print(f"[3/3] TRACKED FILE SHOULD NOT BE COMMITTED: {path}")
    if not problems:
        print("[3/3] tracked-file check: clean")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--env",
        action="append",
        type=Path,
        help="env file whose values must never appear in git (repeatable; default: the repository's .env)",
    )
    args = parser.parse_args(argv)
    top = _git("rev-parse", "--show-toplevel")
    if top.returncode != 0:
        print("Run this from inside the git repository.", file=sys.stderr)
        return 2
    args.env = [path.resolve() for path in args.env or ()]
    # From a subfolder, git would search only that folder and ./.env wouldn't exist.
    os.chdir(top.stdout.rstrip("\n"))
    problems = gitleaks_scan()
    problems += known_value_scan(args.env or [Path(".env")], required=bool(args.env))
    problems += tracked_file_scan()
    print("RESULT:", "clean" if problems == 0 else f"{problems} problem(s) - see above")
    return 0 if problems == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
