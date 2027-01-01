"""Browser-side behaviour of the chat form (static/js/pages/chat.js)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

import sidekick.web

WEB_DIR = Path(sidekick.web.__file__).parent
CHAT_JS = WEB_DIR / "static" / "js" / "pages" / "chat.js"

# Minimal DOM: fires one htmx:afterRequest and prints the resulting state.
_HARNESS = """
const [detail, typed] = JSON.parse(process.argv[2]);
const handlers = {};
const input = { value: typed };
let empty = { remove: () => (empty = null) };
const messages = {
  scrollTop: 0, scrollHeight: 500,
  querySelector: (sel) => (sel === ".chat-empty" ? empty : null),
};
const status = { dataset: {}, textContent: "" };
const form = { elements: { message: input }, addEventListener: (n, f) => (handlers[n] = f) };
globalThis.document = {
  querySelector: () => form,
  getElementById: (id) => ({ messages, "chat-status": status })[id],
};
await import("./chat.mjs");
handlers["htmx:beforeRequest"]({ detail });
handlers["htmx:afterRequest"]({ detail });
console.log(JSON.stringify({
  input: input.value, scrollTop: messages.scrollTop,
  error: status.textContent, kind: status.dataset.kind, showsEmptyText: empty !== null,
}));
"""


def _after_request(
    tmp_path: Path, status: int, *, body: str = "", sent: str = "hi", typed: str = "hi"
) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    shutil.copy(CHAT_JS, tmp_path / "chat.mjs")
    (tmp_path / "harness.mjs").write_text(_HARNESS)
    detail = {
        "successful": 200 <= status < 300,
        "xhr": {"status": status, "responseText": body},
        "requestConfig": {"parameters": {"message": sent}},
    }
    proc = subprocess.run(
        [node, str(tmp_path / "harness.mjs"), json.dumps([detail, typed])],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    result: dict[str, Any] = json.loads(proc.stdout)
    return result


def test_success_clears_input_and_scrolls(tmp_path):
    state = _after_request(tmp_path, 200)
    del state["showsEmptyText"]
    assert state == {"input": "", "scrollTop": 500, "error": "", "kind": ""}


def test_empty_chat_text_goes_with_the_first_message(tmp_path):
    assert _after_request(tmp_path, 200)["showsEmptyText"] is False


def test_empty_chat_text_stays_after_a_failure(tmp_path):
    assert _after_request(tmp_path, 500)["showsEmptyText"] is True


def test_success_keeps_text_typed_while_waiting(tmp_path):
    assert _after_request(tmp_path, 200, typed="next question")["input"] == "next question"


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (429, '{"message": "slow down please"}', "slow down please"),
        (429, "<html>", "too quickly"),
        (403, "", "session has expired"),
        (503, "", "503"),
        (0, "", "could not reach"),
    ],
)
def test_failure_keeps_input_and_shows_error(tmp_path, status, body, expected):
    state = _after_request(tmp_path, status, body=body)
    assert state["input"] == "hi"
    assert state["kind"] == "error"
    assert expected in state["error"]


def test_templates_avoid_htmx_features_the_csp_blocks():
    """htmx compiles hx-on attributes with ``new Function``; our CSP has no unsafe-eval."""
    for template in (WEB_DIR / "templates").rglob("*.html"):
        assert "hx-on" not in template.read_text(encoding="utf-8"), template.name


@pytest.mark.asyncio
async def test_chat_page_loads_the_script(client, bot_data):
    bot_data["agent"].conversation_history = {}
    body = await (await client.get("/chat")).text()
    assert 'src="/static/js/pages/chat.js"' in body
    assert 'id="chat-status"' in body
