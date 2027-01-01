"""Browser-side behaviour of the settings form (static/js/pages/settings.js)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

import sidekick.web

SETTINGS_JS = Path(sidekick.web.__file__).parent / "static" / "js" / "pages" / "settings.js"

# Just enough DOM for settings.js: every element is a Stub, and the form holds
# one secret field (with its Clear button) and two plain fields.
_HARNESS = """
const KEY = "ANTHROPIC_API_KEY";
class Stub {
  constructor(props = {}) {
    Object.assign(this, { dataset: {}, value: "", placeholder: "", handlers: {}, children: [] }, props);
  }
  addEventListener(name, fn) { this.handlers[name] = fn; }
  appendChild(child) { this.children.push(child); }
  prepend(child) { this.children.push(child); }
  replaceChildren() { this.children = []; }
  querySelector() { return this.meta || null; }
  closest() { return this.container; }
}
globalThis.RadioNodeList = class {};
globalThis.CSS = { escape: (s) => s };

const fields = {};
for (const name of [KEY, "TIMEZONE", "CLAUDE_MODEL"]) {
  fields[name] = new Stub({ name, container: new Stub({ meta: new Stub() }) });
}
const clear = new Stub({ dataset: { clear: KEY } });
const form = new Stub({ elements: { ...fields, LLM_PROVIDER: Object.assign([], { value: "anthropic" }) } });
form.querySelector = (sel) => fields[(sel.match(/^\\[name="(.+)"\\]$/) || [])[1]] || null;
const fieldsets = ["anthropic", "ollama"].map((provider) => new Stub({ dataset: { provider } }));
form.querySelectorAll = (sel) =>
  ({ "button[data-clear]": [clear], "fieldset[data-provider]": fieldsets })[sel] || [];
const byId = { "settings-form": form };
globalThis.document = {
  getElementById: (id) => (byId[id] ||= new Stub()),
  createElement: () => new Stub(),
  querySelector: () => ({ content: "csrf" }),
};

const snapshot = {
  settings: { [KEY]: { set: true, preview: "…old1" }, TIMEZONE: "UTC", CLAUDE_MODEL: "m" },
  sources: { [KEY]: "override", TIMEZONE: "override", CLAUDE_MODEL: "override" },
};
const patches = [];
globalThis.fetch = async (_path, init) => {
  if (init.method === "PATCH") patches.push(JSON.parse(init.body));
  const data = { ...snapshot, editable_keys: Object.keys(fields), secret_keys: [KEY], applied: [] };
  return { ok: true, json: async () => ({ data, error: null }) };
};
const settle = () => new Promise((resolve) => setTimeout(resolve, 20));

await import("./pages/settings.js");
await settle();
const type = (key, text) => {
  fields[key].value = text;
  form.handlers.input({ target: fields[key] });
};
const badge = (key) => fields[key].container.meta.children[0].textContent;
const reset = (key) => fields[key].container.meta.children[1].handlers.click();
const save = async () => {
  await form.handlers.submit({ preventDefault() {} });
  return patches.at(-1);
};
const out = await (async () => { SCENARIO })();
console.log(JSON.stringify(out));
"""


def _run(tmp_path: Path, scenario: str) -> Any:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    shutil.copytree(SETTINGS_JS.parents[1], tmp_path / "js")
    (tmp_path / "js" / "package.json").write_text('{"type": "module"}')
    harness = tmp_path / "js" / "harness.js"
    harness.write_text(_HARNESS.replace("SCENARIO", scenario), encoding="utf-8")
    proc = subprocess.run(
        [node, str(harness)], capture_output=True, encoding="utf-8", check=True, timeout=30
    )
    return json.loads(proc.stdout)


def test_clear_alone_removes_the_secret(tmp_path):
    assert _run(tmp_path, "clear.handlers.click(); return save();") == {"ANTHROPIC_API_KEY": ""}


def test_hidden_provider_section_is_not_validated(tmp_path):
    """An invalid number in it would block Save without a visible message."""
    result = _run(
        tmp_path, "return fieldsets.map((f) => [f.dataset.provider, f.hidden, f.disabled]);"
    )
    assert result == [["anthropic", False, False], ["ollama", True, True]]


def test_typing_after_clear_saves_the_new_secret(tmp_path):
    result = _run(
        tmp_path,
        """clear.handlers.click();
        type(KEY, "sk-new");
        return { placeholder: fields[KEY].placeholder, patch: await save() };""",
    )
    assert result == {"placeholder": "set · …old1", "patch": {"ANTHROPIC_API_KEY": "sk-new"}}


def test_clear_of_an_env_secret_explains_instead_of_promising(tmp_path):
    result = _run(
        tmp_path,
        """snapshot.sources[KEY] = "env";
        type("TIMEZONE", "Europe/Paris");
        await save();  // also loads the new sources
        clear.handlers.click();
        const text = byId["settings-status"].textContent;
        return { text, patch: await save() };""",
    )
    assert "is set in .env" in result["text"]
    assert "ANTHROPIC_API_KEY" not in result["patch"]


def test_save_says_when_the_env_value_still_applies(tmp_path):
    result = _run(
        tmp_path,
        """snapshot.sources.TIMEZONE = "env";
        reset("TIMEZONE");
        await save();
        return byId["settings-status"].textContent;""",
    )
    assert result.endswith("still set in .env: TIMEZONE")


def test_editing_one_reset_field_leaves_the_other_badge_pending(tmp_path):
    result = _run(
        tmp_path,
        """reset("TIMEZONE");
        reset("CLAUDE_MODEL");
        type("CLAUDE_MODEL", "new");
        return { tz: badge("TIMEZONE"), model: badge("CLAUDE_MODEL"), patch: await save() };""",
    )
    assert result == {
        "tz": "resets on save",
        "model": "override",
        "patch": {"TIMEZONE": "", "CLAUDE_MODEL": "new"},
    }
