"""Tests for scripts/scan_secrets.py. Every secret here is fake."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "scan_secrets.py"
FAKE = "fake-token-0123456789"


@pytest.fixture
def scanner():
    spec = importlib.util.spec_from_file_location("scan_secrets", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def scan(scanner, tmp_path, monkeypatch, capsys):
    """Commit ``leaked`` to a throwaway repo, then scan it for the env file's values."""

    def _scan(env_text: str, leaked: str) -> tuple[int, str]:
        repo = tmp_path / "repo"
        repo.mkdir()
        monkeypatch.chdir(repo)
        (repo / "notes.txt").write_text(f"text {leaked} text\n", encoding="utf-8")
        for args in (
            ["init", "-q"],
            ["add", "notes.txt"],
            ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"],
        ):
            subprocess.run(["git", *args], check=True)
        env_file = tmp_path / "test.env"
        env_file.write_text(env_text, encoding="utf-8")
        problems = scanner.known_value_scan([env_file])
        out = capsys.readouterr().out
        assert leaked not in out
        return problems, out

    return _scan


ENV_LINES = [
    f"NAME={FAKE}",
    f"NAME={FAKE}  # note",
    f"NAME='{FAKE}' # note",
    f'export NAME="{FAKE}"  # it\'s a "note"',
    f'NAME="{FAKE}',  # python-dotenv rejects the line; the secret is still one
]


@pytest.mark.parametrize("line", ENV_LINES)
@pytest.mark.parametrize("with_dotenv", [True, False])
def test_leak_is_found(scan, scanner, monkeypatch, line, with_dotenv):
    if not with_dotenv:
        monkeypatch.setattr(scanner, "dotenv_values", None)
    problems, out = scan(line + "\n", FAKE)
    assert problems == 1
    assert "test.env:NAME" in out
    assert "notes.txt" in out


@pytest.mark.parametrize("leaked", [r"fake\"token-0123456789", 'fake"token-0123456789'])
def test_escaped_value_is_found_as_written_and_as_loaded(scan, leaked):
    problems, _ = scan(r'NAME="fake\"token-0123456789"' + "\n", leaked)
    assert problems == 1


def test_value_spanning_lines_is_matched_as_a_whole(scan):
    problems, _ = scan('NAME="first-line-0123\nsecond-line-0123\n"\n', "second-line-0123")
    assert problems == 0


def test_leaked_value_spanning_lines_is_found(scan):
    problems, _ = scan(
        'NAME="first-line-0123\nsecond-line-0123"\n', "first-line-0123\nsecond-line-0123"
    )
    assert problems == 1


@pytest.mark.parametrize("with_dotenv", [True, False])
def test_comment_after_an_empty_value_is_not_a_secret(scan, scanner, monkeypatch, with_dotenv):
    if not with_dotenv:
        monkeypatch.setattr(scanner, "dotenv_values", None)
    problems, _ = scan("NAME=   # get this from the console\n", "# get this from the console")
    assert problems == 0


@pytest.mark.parametrize("key", ["OLLAMA_BASE_URL", "SIDEKICK_API_URL"])
@pytest.mark.parametrize(
    "url",
    [
        f"http://me:{FAKE}@host:11434",
        f"me:{FAKE}@host",
        f"http://me:{FAKE}%2F@host",
        f"http://me:{FAKE}/@host",
    ],
)
def test_password_in_a_url_is_found(scan, key, url):
    leaked = FAKE + url.partition(FAKE)[2].partition("@")[0]
    problems, out = scan(f"{key}={url}\n", leaked)
    assert problems == 1
    assert f"{key} (password)" in out


def test_public_settings_are_not_reported(scan):
    assert scan("SIDEKICK_UPDATE_REPO=jaypetez/sidekick\n", "jaypetez/sidekick")[0] == 0


def test_missing_env_file_is_a_problem_only_if_named(scanner, monkeypatch, capsys):
    monkeypatch.setattr(scanner, "gitleaks_scan", lambda: 0)
    monkeypatch.setattr(scanner, "tracked_file_scan", lambda: 0)
    assert scanner.main(["--env", "no-such-file"]) == 1
    assert "NOT FOUND" in capsys.readouterr().out
    assert scanner.known_value_scan([Path("no-such-file")], required=False) == 0


def test_staged_changes_are_pattern_scanned(scanner, monkeypatch, capsys):
    """gitleaks: ``--pre-commit`` alone covers only unstaged changes."""
    runs = []

    def run(args, **_kwargs):
        runs.append(args)
        return subprocess.CompletedProcess(args, 1 if "--staged" in args else 0, "found", "")

    monkeypatch.setattr(scanner.shutil, "which", lambda _name: "gitleaks")
    monkeypatch.setattr(scanner.subprocess, "run", run)
    assert scanner.gitleaks_scan() == 1
    assert len(runs) == 3


def test_unclosed_quote_with_many_escapes_is_parsed_quickly(tmp_path):
    env_file = tmp_path / "test.env"
    env_file.write_text('NAME="' + r"\a" * 200 + "\n", encoding="utf-8")
    code = (
        "import importlib.util, pathlib, sys\n"
        "spec = importlib.util.spec_from_file_location('s', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "assert 'NAME' in module._parse_env(pathlib.Path(sys.argv[2]))\n"
    )
    # A separate process, because a runaway regex can't be interrupted in this one.
    subprocess.run([sys.executable, "-c", code, str(SCRIPT), str(env_file)], check=True, timeout=20)


@pytest.mark.parametrize("env_arg", [[], ["--env", "../.env"]])
def test_whole_repository_is_checked_from_a_subfolder(
    scanner, tmp_path, monkeypatch, capsys, env_arg
):
    monkeypatch.setattr(scanner, "gitleaks_scan", lambda: 0)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text(f"token {FAKE}\n", encoding="utf-8")
    (tmp_path / "runtime.json").write_text("{}", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    (tmp_path / ".env").write_text(f"NAME={FAKE}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path / "scripts")

    assert scanner.main(env_arg) == 1

    out = capsys.readouterr().out
    assert "docs/a.md" in out
    assert "SHOULD NOT BE COMMITTED: runtime.json" in out


def test_secrets_are_never_on_a_command_line(scanner, tmp_path, monkeypatch, capsys):
    """Every user on the machine can read those while the scan runs."""
    monkeypatch.chdir(tmp_path)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q"], check=True)
    notes = tmp_path / "notes.bin"
    for content in (b"clean", b"\\x00" + FAKE.encode() + b"\\x00", b"clean again"):
        notes.write_bytes(content)
        subprocess.run([*git, "add", "notes.bin"], check=True)
        subprocess.run([*git, "commit", "-qm", "x"], check=True)
    log = subprocess.run(["git", "log", "--format=%h"], capture_output=True, text=True, check=True)
    _, leaking, _ = log.stdout.split()
    env_file = tmp_path / "test.env"
    env_file.write_text(f"NAME={FAKE}\n", encoding="utf-8")
    commands = []
    real_popen = subprocess.Popen

    class Popen(real_popen):
        def __init__(self, args, *rest, **kwargs):
            commands.append(args)
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Popen)

    assert scanner.known_value_scan([env_file]) == 1

    assert leaking in capsys.readouterr().out  # removed since, and in a binary file
    assert len(commands) >= 3
    assert not any(FAKE in arg for args in commands for arg in args)
