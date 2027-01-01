"""Tests for the runtime_config overlay."""

from __future__ import annotations

import fnmatch
import json
import os
import runpy
import stat
import sys
from pathlib import Path

import pytest

from sidekick import runtime_config


def test_get_falls_back_to_environ(monkeypatch):
    monkeypatch.setenv("TIMEZONE", "Europe/Berlin")
    runtime_config.reset_cache()
    assert runtime_config.get("TIMEZONE") == "Europe/Berlin"


def test_get_default_when_missing(monkeypatch):
    monkeypatch.delenv("OLLAMA_NUM_CTX", raising=False)
    runtime_config.reset_cache()
    assert runtime_config.get("OLLAMA_NUM_CTX") is None
    assert runtime_config.get("OLLAMA_NUM_CTX", "4096") == "4096"


def test_overlay_wins_over_environ(monkeypatch):
    monkeypatch.setenv("TIMEZONE", "Europe/Berlin")
    runtime_config.set_value("TIMEZONE", "Asia/Tokyo")
    assert runtime_config.get("TIMEZONE") == "Asia/Tokyo"


def test_unset_falls_back_to_environ(monkeypatch):
    monkeypatch.setenv("TIMEZONE", "Europe/Berlin")
    runtime_config.set_value("TIMEZONE", "Asia/Tokyo")
    runtime_config.unset("TIMEZONE")
    assert runtime_config.get("TIMEZONE") == "Europe/Berlin"


def test_set_persists_to_disk(isolated_runtime_config):
    runtime_config.set_value("OLLAMA_NUM_GPU", "999")
    raw = json.loads(Path(isolated_runtime_config).read_text())
    assert raw == {"OLLAMA_NUM_GPU": "999"}


def test_set_rejects_unknown_keys():
    with pytest.raises(runtime_config.ConfigError):
        runtime_config.set_value("ARBITRARY_VAR", "x")


def test_unset_rejects_unknown_keys():
    with pytest.raises(runtime_config.ConfigError):
        runtime_config.unset("ARBITRARY_VAR")


def test_get_int_parses_overlay():
    runtime_config.set_value("OLLAMA_NUM_GPU", "42")
    assert runtime_config.get_int("OLLAMA_NUM_GPU") == 42


def test_get_int_returns_default_on_garbage(monkeypatch):
    # set_value() rejects garbage now, but a hand-edited .env can still carry it.
    monkeypatch.setenv("OLLAMA_NUM_GPU", "not-a-number")
    assert runtime_config.get_int("OLLAMA_NUM_GPU", default=7) == 7


def test_get_bool_treats_truthy_strings_as_true():
    runtime_config.set_value("OLLAMA_KEEP_ALIVE", "true")
    assert runtime_config.get_bool("OLLAMA_KEEP_ALIVE") is True
    runtime_config.set_value("OLLAMA_KEEP_ALIVE", "no")
    assert runtime_config.get_bool("OLLAMA_KEEP_ALIVE") is False


def test_as_dict_redacts_secrets():
    runtime_config.set_value("ANTHROPIC_API_KEY", "sk-test-abc123-secret-tail")
    snapshot = runtime_config.as_dict(redacted=True)
    val = snapshot["ANTHROPIC_API_KEY"]
    assert isinstance(val, dict)
    assert val["set"] is True
    assert "secret-tail" not in val["preview"]
    assert val["preview"].endswith("tail")
    # Other (non-secret) editable keys appear as plain values
    assert isinstance(snapshot["LLM_PROVIDER"], str)


def test_as_dict_unredacted_returns_raw_value():
    runtime_config.set_value("ANTHROPIC_API_KEY", "sk-raw")
    snapshot = runtime_config.as_dict(redacted=False)
    assert snapshot["ANTHROPIC_API_KEY"] == "sk-raw"


def test_as_dict_handles_unset_secret():
    snapshot = runtime_config.as_dict(redacted=True)
    val = snapshot["ANTHROPIC_API_KEY"]
    # Either an unset-secret dict, or empty string when env var is empty
    assert val == {"set": False, "preview": ""} or val == {"set": True, "preview": "…real"}


def test_cache_reload_picks_up_external_write(isolated_runtime_config):
    runtime_config.set_value("CLAUDE_MODEL", "claude-x")
    # Simulate another process writing to the same file
    Path(isolated_runtime_config).write_text(
        json.dumps({"CLAUDE_MODEL": "claude-y", "OLLAMA_MODEL": "qwen2.5:14b"})
    )
    runtime_config.reset_cache()
    assert runtime_config.get("CLAUDE_MODEL") == "claude-y"
    assert runtime_config.get("OLLAMA_MODEL") == "qwen2.5:14b"


def test_persist_writes_sorted_json(isolated_runtime_config):
    runtime_config.set_value("OLLAMA_MODEL", "a")
    runtime_config.set_value("CLAUDE_MODEL", "b")
    text = Path(isolated_runtime_config).read_text()
    # Sorted keys: CLAUDE_MODEL appears before OLLAMA_MODEL
    assert text.index("CLAUDE_MODEL") < text.index("OLLAMA_MODEL")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only file mode check")
def test_persist_writes_with_0600_mode(isolated_runtime_config):
    runtime_config.set_value("ANTHROPIC_API_KEY", "sk-secret")
    mode = os.stat(isolated_runtime_config).st_mode & 0o777
    assert mode == stat.S_IRUSR | stat.S_IWUSR  # 0o600


def test_unset_missing_key_is_noop():
    # Nothing previously set; unset should not raise and should not create a file.
    runtime_config.unset("OLLAMA_NUM_CTX")
    # Even after unset, the lookup still works (falls through to env or None).
    assert runtime_config.get("OLLAMA_NUM_CTX") in (None, "", *map(str, range(1, 100000)))


def test_current_path_reflects_use_path(tmp_path):
    new_path = str(tmp_path / "other.json")
    runtime_config.use_path(new_path)
    assert runtime_config.current_path() == new_path


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TIMEZONE", "Mars/Olympus_Mons"),
        ("MORNING_REMINDER_TIME", "7:5"),
        ("MORNING_REMINDER_TIME", "24:00"),
        ("PRE_EVENT_REMINDER_MINUTES", "-5"),
        ("PRE_EVENT_REMINDER_MINUTES", "soon"),
        ("OLLAMA_NUM_CTX", "big"),
        ("LLM_PROVIDER", "gpt"),
    ],
)
def test_validate_rejects_bad_values(key, value):
    with pytest.raises(runtime_config.ConfigError):
        runtime_config.set_value(key, value)
    assert runtime_config.get(key) != value


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TIMEZONE", "Europe/Berlin"),
        ("MORNING_REMINDER_TIME", "07:05"),
        ("MORNING_REMINDER_TIME", "23:59"),
        ("PRE_EVENT_REMINDER_MINUTES", "0"),
        ("LLM_PROVIDER", "Ollama"),
    ],
)
def test_validate_accepts_good_values(key, value):
    runtime_config.set_value(key, value)
    assert runtime_config.get(key) == value


def test_timezone_name_prefers_overlay(monkeypatch):
    monkeypatch.setenv("TIMEZONE", "UTC")
    assert runtime_config.timezone_name() == "UTC"
    runtime_config.set_value("TIMEZONE", "Asia/Tokyo")
    assert runtime_config.timezone_name() == "Asia/Tokyo"


def test_pinned_timezone_ignores_later_changes(monkeypatch):
    monkeypatch.setenv("TIMEZONE", "UTC")
    runtime_config.set_value("TIMEZONE", "America/Chicago")
    runtime_config.pin_timezone()
    runtime_config.set_value("TIMEZONE", "Asia/Tokyo")
    assert runtime_config.timezone_name() == "America/Chicago"
    assert runtime_config.get("TIMEZONE") == "Asia/Tokyo"  # what Settings shows
    runtime_config.unset("TIMEZONE")
    assert runtime_config.timezone_name() == "America/Chicago"


def test_default_path_honors_config_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("SIDEKICK_RUNTIME_CONFIG", raising=False)
    monkeypatch.setenv("SIDEKICK_CONFIG_DIR", str(tmp_path / "cfg"))
    assert runtime_config._default_path() == str(tmp_path / "cfg" / "runtime.json")


def test_persist_leaves_no_temp_files(isolated_runtime_config):
    runtime_config.set_value("CLAUDE_MODEL", "a")
    runtime_config.set_value("CLAUDE_MODEL", "b")
    leftovers = [p.name for p in Path(isolated_runtime_config).parent.iterdir()]
    assert leftovers == [Path(isolated_runtime_config).name]


@pytest.fixture
def unwritable(monkeypatch):
    """Make every write to runtime.json fail, as on a full disk."""

    def _fail(_src, _dst):
        raise OSError("No space left on device")

    def _break() -> None:
        monkeypatch.setattr("sidekick.runtime_config.os.replace", _fail)

    return _break


@pytest.mark.parametrize(
    "save",
    [
        lambda: runtime_config.set_value("CLAUDE_MODEL", "new"),
        lambda: runtime_config.unset("CLAUDE_MODEL"),
        lambda: runtime_config.set_builtin_paused("morning_summary", True),
    ],
    ids=["set_value", "unset", "set_builtin_paused"],
)
def test_overlay_is_replaced_only_after_the_write(monkeypatch, save):
    """Readers take no lock, so the dict they hold must never change under them."""
    runtime_config.set_value("CLAUDE_MODEL", "old")
    held = runtime_config._load()

    def _fail(_src, _dst):
        raise OSError("No space left on device")

    with monkeypatch.context() as broken:
        broken.setattr("sidekick.runtime_config.os.replace", _fail)
        with pytest.raises(OSError, match="No space left"):
            save()
    assert runtime_config._load() == {"CLAUDE_MODEL": "old"}

    save()
    assert held == {"CLAUDE_MODEL": "old"}
    assert runtime_config._load() != held


@pytest.mark.parametrize(
    "content",
    [
        b'{"CLAUDE_MODEL": "kept-aside",}',  # trailing comma from a hand edit
        '{"CLAUDE_MODEL": "kept-aside"}'.encode("utf-16"),
        b'["kept-aside"]',
    ],
    ids=["trailing-comma", "utf-16", "not-an-object"],
)
def test_damaged_file_is_quarantined_not_overwritten(
    isolated_runtime_config, monkeypatch, caplog, content
):
    monkeypatch.setenv("CLAUDE_MODEL", "from-env")
    path = Path(isolated_runtime_config)
    path.write_bytes(content)
    path.chmod(0o644)
    runtime_config.reset_cache()

    assert runtime_config.get("CLAUDE_MODEL") == "from-env"
    runtime_config.set_value("OLLAMA_MODEL", "new")

    [quarantined] = path.parent.glob("runtime.json.corrupt-*")
    assert quarantined.read_bytes() == content
    if sys.platform != "win32":
        assert stat.S_IMODE(quarantined.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"OLLAMA_MODEL": "new"}
    [record] = [r for r in caplog.records if r.levelname == "ERROR"]
    assert str(quarantined) in record.getMessage()
    # A repaired file moved back under a running Sidekick would be overwritten.
    assert "stop Sidekick, fix that file, move it back, then start" in record.getMessage()
    assert "kept-aside" not in caplog.text  # the file can hold API keys


def test_damaged_file_that_cannot_be_moved_is_never_overwritten(
    isolated_runtime_config, monkeypatch, caplog
):
    monkeypatch.setenv("CLAUDE_MODEL", "from-env")
    path = Path(isolated_runtime_config)
    path.write_text("{")
    real_replace = Path.replace
    writable = False

    def _replace(self, target):
        if not writable:
            raise PermissionError("read-only directory")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", _replace)
    runtime_config.reset_cache()
    # Reading settings (also at startup) still works.
    assert runtime_config.get("CLAUDE_MODEL") == "from-env"
    assert "could not be moved aside" in caplog.text

    with pytest.raises(OSError, match="not overwriting"):
        runtime_config.set_value("OLLAMA_MODEL", "new")
    assert path.read_text() == "{"

    writable = True
    runtime_config.set_value("OLLAMA_MODEL", "new")
    [quarantined] = path.parent.glob("runtime.json.corrupt-*")
    assert quarantined.read_text() == "{"
    assert json.loads(path.read_text()) == {"OLLAMA_MODEL": "new"}


def test_unreadable_file_is_kept_when_settings_are_saved(isolated_runtime_config, monkeypatch):
    """Copied as another user, say: reading fails, but the folder is writable."""
    path = Path(isolated_runtime_config)
    path.write_text('{"ANTHROPIC_API_KEY": "kept-aside"}')
    real_read = Path.read_text

    def _read(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, "Permission denied")
        return real_read(self, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_text", _read)
        runtime_config.reset_cache()
        assert runtime_config.get("ANTHROPIC_API_KEY") != "kept-aside"
        assert path.exists()  # left alone until a save needs the name
        runtime_config.set_value("OLLAMA_MODEL", "new")

    [kept] = path.parent.glob("runtime.json.corrupt-*")
    assert json.loads(kept.read_text()) == {"ANTHROPIC_API_KEY": "kept-aside"}
    assert json.loads(path.read_text()) == {"OLLAMA_MODEL": "new"}


def test_null_means_not_set(isolated_runtime_config, monkeypatch):
    monkeypatch.setenv("TIMEZONE", "America/Denver")
    Path(isolated_runtime_config).write_text('{"TIMEZONE": null, "LLM_PROVIDER": null}')
    runtime_config.reset_cache()
    assert runtime_config.timezone_name() == "America/Denver"
    assert runtime_config.get("LLM_PROVIDER", "anthropic") != "None"


def test_save_works_once_an_unmovable_damaged_file_is_gone(isolated_runtime_config, monkeypatch):
    path = Path(isolated_runtime_config)
    path.write_text("{")

    def _denied(self, target):
        raise PermissionError("read-only directory")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "replace", _denied)
        runtime_config.reset_cache()
        runtime_config.get("CLAUDE_MODEL")
    path.unlink()
    runtime_config.set_value("OLLAMA_MODEL", "new")
    assert json.loads(path.read_text()) == {"OLLAMA_MODEL": "new"}


def test_secret_scan_flags_a_tracked_quarantine_file():
    script = Path(__file__).parents[1] / "scripts" / "scan_secrets.py"
    patterns = runpy.run_path(str(script))["FORBIDDEN_TRACKED"]
    assert any(fnmatch.fnmatch("runtime.json.corrupt-1700000000", p) for p in patterns)


def test_file_with_utf8_bom_is_read(isolated_runtime_config):
    Path(isolated_runtime_config).write_text('{"CLAUDE_MODEL": "m"}', encoding="utf-8-sig")
    runtime_config.reset_cache()
    assert runtime_config.get("CLAUDE_MODEL") == "m"


@pytest.mark.parametrize(
    "save",
    [
        lambda: runtime_config.set_value("CLAUDE_MODEL", "new"),
        lambda: runtime_config.unset("CLAUDE_MODEL"),
        lambda: runtime_config.update({"OLLAMA_MODEL": "new", "CLAUDE_MODEL": ""}),
    ],
    ids=["set_value", "unset", "update"],
)
def test_failed_write_changes_nothing(monkeypatch, unwritable, save):
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    runtime_config.set_value("CLAUDE_MODEL", "old")
    unwritable()
    with pytest.raises(OSError, match="No space left"):
        save()
    assert runtime_config.get("CLAUDE_MODEL") == "old"
    assert runtime_config.get("OLLAMA_MODEL") is None


def test_update_sets_and_removes_in_one_write(isolated_runtime_config):
    runtime_config.set_value("CLAUDE_MODEL", "old")
    runtime_config.update({"OLLAMA_MODEL": "new", "CLAUDE_MODEL": "", "TIMEZONE": ""})
    assert json.loads(Path(isolated_runtime_config).read_text()) == {"OLLAMA_MODEL": "new"}
    assert runtime_config.source("CLAUDE_MODEL") != "override"


def test_update_with_unchanged_values_restores_a_missing_file(isolated_runtime_config):
    path = Path(isolated_runtime_config)
    runtime_config.update({"CLAUDE_MODEL": "m"})
    path.unlink()
    runtime_config.update({"CLAUDE_MODEL": "m"})
    assert json.loads(path.read_text()) == {"CLAUDE_MODEL": "m"}


def test_source_reports_override_env_and_default(monkeypatch):
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    assert runtime_config.source("OLLAMA_MODEL") == "default"
    monkeypatch.setenv("OLLAMA_MODEL", "env-model")
    assert runtime_config.source("OLLAMA_MODEL") == "env"
    runtime_config.set_value("OLLAMA_MODEL", "override-model")
    assert runtime_config.source("OLLAMA_MODEL") == "override"
    runtime_config.unset("OLLAMA_MODEL")
    assert runtime_config.source("OLLAMA_MODEL") == "env"


def test_source_for_non_editable_key_reads_env(monkeypatch):
    monkeypatch.setenv("SIDEKICK_WEB_PORT", "9000")
    assert runtime_config.source("SIDEKICK_WEB_PORT") == "env"
    monkeypatch.delenv("SIDEKICK_WEB_PORT")
    assert runtime_config.source("SIDEKICK_WEB_PORT") == "default"


@pytest.mark.parametrize(
    "url",
    [
        "http://user:hunter2@gpu-box:abc",
        "http://gpu-box:99999",
        "gpu-box:abc",
        "http://[::1",
        "http://user:hunter2/x@gpu-box:11434",
    ],
)
def test_ollama_base_url_rejects_malformed_url(url):
    with pytest.raises(runtime_config.ConfigError) as excinfo:
        runtime_config.set_value("OLLAMA_BASE_URL", url)
    assert "hunter2" not in str(excinfo.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:11434",
        "https://user:hunter2@gpu-box/ollama",
        "gpu-box",
        "gpu-box:11434",
        "192.0.2.5:11434/",
        "http://[::1]:11434",
    ],
)
def test_ollama_base_url_accepts_what_the_client_accepts(url):
    runtime_config.set_value("OLLAMA_BASE_URL", url)
    assert runtime_config.get("OLLAMA_BASE_URL") == url
