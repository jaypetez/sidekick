"""Tests for the SidekickAgent tool-use loop and reminder dispatch."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import anthropic
import pytest

from sidekick.agent import REFUSED_AFTER_TOOLS_NOTE, REFUSED_NOTE, SidekickAgent


def _make_agent(*, scheduler=None, bot=None, llm=None):
    return SidekickAgent(
        mcp_session=MagicMock(),
        scheduler=scheduler,
        bot=bot,
        llm=llm,
    )


def _text_response(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text=text)],
    )


def _tool_use_response(tool_name: str, args: dict, *, call_id: str = "t1") -> SimpleNamespace:
    return SimpleNamespace(
        stop_reason="tool_use",
        content=[SimpleNamespace(type="tool_use", id=call_id, name=tool_name, input=args)],
    )


# -------------------------------------------------------------------
# _run_tool_loop / process_message
# -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_message_end_turn_returns_text():
    llm = MagicMock()
    llm.chat = AsyncMock(return_value=_text_response("Hello!"))
    agent = _make_agent(llm=llm)
    reply = await agent.process_message(42, "hi")
    assert reply == "Hello!"
    assert llm.chat.await_count == 1


@pytest.mark.asyncio
async def test_process_message_routes_mcp_tool_to_session():
    """Tool name not in LOCAL_REMINDER_TOOLS gets forwarded to MCP."""
    llm = MagicMock()
    llm.chat = AsyncMock(
        side_effect=[
            _tool_use_response("list_events", {"start_date": "2026-05-01"}),
            _text_response("You have 2 events."),
        ]
    )
    agent = _make_agent(llm=llm)
    agent.session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text='[{"summary": "Dentist"}]')])
    )

    reply = await agent.process_message(42, "what's tomorrow?")

    assert reply == "You have 2 events."
    agent.session.call_tool.assert_awaited_once_with("list_events", {"start_date": "2026-05-01"})
    # Two LLM round trips: one tool_use, one end_turn.
    assert llm.chat.await_count == 2


def _text_and_tool_response(text: str) -> SimpleNamespace:
    response = _tool_use_response("remember", {"text": "prefers mornings"})
    response.content.insert(0, SimpleNamespace(type="text", text=text))
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ending", "expected"),
    [
        (SimpleNamespace(stop_reason="end_turn", content=[]), "Friday: dentist at 2pm."),
        (_text_response("Noted!"), "Friday: dentist at 2pm.\n\nNoted!"),
        (_text_response("Friday: dentist at 2pm."), "Friday: dentist at 2pm."),
        (
            SimpleNamespace(stop_reason="refusal", content=[]),
            f"Friday: dentist at 2pm.\n\n{REFUSED_AFTER_TOOLS_NOTE}",
        ),
    ],
    ids=["nothing", "short", "repeated", "refusal"],
)
async def test_answer_next_to_a_tool_call_is_returned(ending, expected):
    llm = MagicMock()
    llm.chat = AsyncMock(side_effect=[_text_and_tool_response("Friday: dentist at 2pm."), ending])
    agent = _make_agent(llm=llm)
    agent.session.call_tool = AsyncMock(return_value=SimpleNamespace(content=[], isError=False))

    assert await agent.process_message(42, "What's on Friday? I prefer mornings.") == expected
    # A refused turn isn't stored; any other ends with the assistant's message.
    history = agent.conversation_history[42]
    assert [m["role"] for m in history[-1:]] == (
        [] if ending.stop_reason == "refusal" else ["assistant"]
    )


@pytest.mark.asyncio
async def test_process_message_routes_local_reminder_tool():
    """A tool name in LOCAL_REMINDER_TOOLS is handled in-process, not via MCP."""
    llm = MagicMock()
    llm.chat = AsyncMock(
        side_effect=[
            _tool_use_response("list_reminders", {}),
            _text_response("You have 3 reminders."),
        ]
    )
    scheduler = MagicMock()
    scheduler.get_jobs.return_value = []
    agent = _make_agent(llm=llm, scheduler=scheduler, bot=MagicMock())
    agent.session.call_tool = AsyncMock()

    reply = await agent.process_message(42, "list reminders")

    assert reply == "You have 3 reminders."
    # MCP must NOT be called for reminder tools.
    agent.session.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_message_mcp_empty_content_emits_no_result():
    """When MCP returns no content blocks, the loop substitutes an error string."""
    llm = MagicMock()
    captured: list[list[dict]] = []

    async def fake_chat(*, system, messages, tools):
        captured.append([dict(m) for m in messages])
        if len(captured) == 1:
            return _tool_use_response("list_events", {})
        return _text_response("done")

    llm.chat = fake_chat
    agent = _make_agent(llm=llm)
    agent.session.call_tool = AsyncMock(return_value=SimpleNamespace(content=[]))

    reply = await agent.process_message(42, "go")
    assert reply == "done"

    # On the second turn the tool_result should carry the error.
    tool_results_message = captured[1][-1]
    assert tool_results_message["role"] == "user"
    assert json.loads(tool_results_message["content"][0]["content"]) == {"error": "no result"}


def _bad_request(message: str = "bad") -> anthropic.BadRequestError:
    return anthropic.BadRequestError(
        message=message, response=MagicMock(), body={"error": {"message": message}}
    )


PRIOR = [{"role": "user", "content": "prior"}, {"role": "assistant", "content": "ok"}]


@pytest.mark.asyncio
async def test_bad_request_caused_by_history_drops_it_and_answers():
    """Corrupt or overlong history: the turn works without it, so only then drop it."""
    sent: list[list[dict]] = []

    async def chat(*, system, messages, tools):
        sent.append(list(messages))
        if messages[0]["content"] == "prior":
            raise _bad_request("prompt is too long")
        return _text_response("Hello!")

    agent = _make_agent(llm=MagicMock(chat=chat))
    agent.conversation_history[42] = list(PRIOR)

    reply = await agent.process_message(42, "hi")

    assert reply.endswith("Hello!")
    assert "forget our earlier conversation" in reply
    assert [len(m) for m in sent] == [3, 1]
    history = agent.conversation_history[42]
    assert history[0] == {"role": "user", "content": "hi"}
    assert len(history) == 2
    # The chat is healthy again: no retry and no note on the next turn.
    assert await agent.process_message(42, "again") == "Hello!"
    assert len(sent) == 3


@pytest.mark.asyncio
async def test_model_is_told_when_earlier_turns_were_dropped():
    """ "Yes, the first one" without its context must not be guessed at."""
    systems: list[str] = []

    async def chat(*, system, messages, tools):
        systems.append(system)
        if messages[0]["content"] == "prior":
            raise _bad_request("prompt is too long")
        return _tool_use_response("list_tasks", {}) if len(systems) == 2 else _text_response("?")

    agent = _make_agent(llm=MagicMock(chat=chat))
    agent.session.call_tool = AsyncMock(return_value=SimpleNamespace(content=[]))
    agent.conversation_history[42] = list(PRIOR)

    await agent.process_message(42, "yes, the first one")
    await agent.process_message(42, "thanks")

    # Rejected call, retry, call after the tool result, then the next turn.
    told = ["earlier messages in this conversation were lost" in s for s in systems]
    assert told == [False, True, True, False]


@pytest.mark.asyncio
async def test_bad_request_unrelated_to_history_keeps_it():
    """A spend limit is also a 400; it fails with or without the history."""
    llm = MagicMock()
    llm.chat = AsyncMock(side_effect=_bad_request("spend limit reached"))
    agent = _make_agent(llm=llm)
    agent.conversation_history[42] = list(PRIOR)

    with pytest.raises(anthropic.BadRequestError):
        await agent.process_message(42, "hi")

    assert agent.conversation_history[42] == PRIOR
    assert llm.chat.await_count == 2


@pytest.mark.asyncio
async def test_bad_request_mid_turn_does_not_rerun_tools():
    """History that only becomes too long after a tool result: retry the call, not the tool."""
    sent: list[list[dict]] = []

    async def chat(*, system, messages, tools):
        sent.append(list(messages))
        if len(sent) == 1:
            return _tool_use_response("add_task", {"title": "milk"})
        if messages[0]["content"] == "prior":
            raise _bad_request("prompt is too long")
        return _text_response("Added.")

    agent = _make_agent(llm=MagicMock(chat=chat))
    agent.session.call_tool = AsyncMock(return_value=SimpleNamespace(content=[]))
    agent.conversation_history[42] = list(PRIOR)

    reply = await agent.process_message(42, "add milk")

    assert reply.endswith("Added.")
    agent.session.call_tool.assert_awaited_once()
    # The retry still pairs the tool_use with its tool_result.
    assert [m["role"] for m in sent[-1]] == ["user", "assistant", "user"]
    assert sent[-1][0] == {"role": "user", "content": "add milk"}


@pytest.mark.asyncio
async def test_bad_request_without_history_is_raised():
    """With no earlier turns there is no history to blame, so callers see the error."""
    llm = MagicMock()
    llm.chat = AsyncMock(
        side_effect=anthropic.BadRequestError(message="bad", response=MagicMock(), body=None)
    )
    agent = _make_agent(llm=llm)
    with pytest.raises(anthropic.BadRequestError):
        await agent.process_message(42, "hi")


@pytest.mark.asyncio
async def test_process_message_restores_history_on_unknown_error():
    llm = MagicMock()
    llm.chat = AsyncMock(side_effect=RuntimeError("boom"))
    agent = _make_agent(llm=llm)
    agent.conversation_history[42] = [{"role": "user", "content": "prior"}]
    with pytest.raises(RuntimeError):
        await agent.process_message(42, "hi")
    # History restored to the snapshot from before the failed call.
    assert agent.conversation_history[42] == [{"role": "user", "content": "prior"}]


@pytest.mark.asyncio
async def test_process_message_unexpected_stop_reason_returns_text():
    llm = MagicMock()
    llm.chat = AsyncMock(
        return_value=SimpleNamespace(
            stop_reason="max_tokens",
            content=[SimpleNamespace(type="text", text="Truncated reply.")],
        )
    )
    agent = _make_agent(llm=llm)
    reply = await agent.process_message(42, "hi")
    assert reply.startswith("Truncated reply.")
    assert "cut off" in reply
    # The truncated turn is kept, ending with an assistant message.
    assert agent.conversation_history[42][-1] == {"role": "assistant", "content": reply}


@pytest.mark.asyncio
async def test_process_message_unexpected_stop_reason_with_no_text():
    llm = MagicMock()
    llm.chat = AsyncMock(return_value=SimpleNamespace(stop_reason="stop_sequence", content=[]))
    agent = _make_agent(llm=llm)
    reply = await agent.process_message(42, "hi")
    assert reply == "(no response)"
    assert agent.conversation_history[42][-1]["role"] == "assistant"


@pytest.mark.asyncio
async def test_max_tokens_drops_partial_tool_use():
    """A tool_use cut off mid-generation has no result; keeping it would make
    the next request fail with a 400."""
    llm = MagicMock()
    llm.chat = AsyncMock(
        return_value=SimpleNamespace(
            stop_reason="max_tokens",
            content=[
                SimpleNamespace(type="text", text="Adding those"),
                SimpleNamespace(type="tool_use", id="t9", name="add_tasks", input={}),
            ],
        )
    )
    agent = _make_agent(llm=llm)
    await agent.process_message(42, "add 40 things")
    last = agent.conversation_history[42][-1]
    assert last["role"] == "assistant"
    assert isinstance(last["content"], str)


@pytest.mark.asyncio
async def test_tool_loop_is_capped():
    """A model that never stops calling tools must not loop forever."""
    from sidekick.agent import MAX_TOOL_ITERATIONS

    llm = MagicMock()
    llm.chat = AsyncMock(return_value=_tool_use_response("list_events", {}))
    agent = _make_agent(llm=llm)
    agent.session.call_tool = AsyncMock(return_value=SimpleNamespace(content=[]))

    reply = await agent.process_message(42, "loop please")

    assert llm.chat.await_count == MAX_TOOL_ITERATIONS
    assert "too many tool calls" in reply
    history = agent.conversation_history[42]
    assert history[-1]["role"] == "assistant"
    # Every tool_use in history still has its tool_result right after it.
    for i, msg in enumerate(history):
        if msg["role"] == "assistant" and isinstance(msg["content"], list):
            assert history[i + 1]["role"] == "user"
            assert history[i + 1]["content"][0]["type"] == "tool_result"


@pytest.mark.asyncio
async def test_failure_mid_tool_exchange_leaves_history_untouched():
    """Rate limit on the *second* LLM call (after a tool ran) used to leave a
    dangling tool_use in history once trimming had shifted the snapshot."""
    from sidekick.agent import MAX_HISTORY_TURNS

    llm = MagicMock()
    llm.chat = AsyncMock(
        side_effect=[_tool_use_response("list_events", {}), RuntimeError("rate limited")]
    )
    agent = _make_agent(llm=llm)
    agent.session.call_tool = AsyncMock(return_value=SimpleNamespace(content=[]))
    full = []
    for i in range(MAX_HISTORY_TURNS):
        full += [{"role": "user", "content": f"q{i}"}, {"role": "assistant", "content": f"a{i}"}]
    agent.conversation_history[42] = list(full)

    with pytest.raises(RuntimeError):
        await agent.process_message(42, "one more")

    assert agent.conversation_history[42] == full


@pytest.mark.asyncio
async def test_concurrent_turns_on_one_chat_do_not_interleave():
    """Two overlapping messages on one chat run one after the other."""
    gate = asyncio.Event()
    calls: list[str] = []

    async def chat(**kwargs):
        user_msgs = [m for m in kwargs["messages"] if isinstance(m.get("content"), str)]
        calls.append(user_msgs[-1]["content"])
        if len(calls) == 1:
            await gate.wait()
        return _text_response(f"re: {calls[-1]}")

    llm = MagicMock()
    llm.chat = chat
    agent = _make_agent(llm=llm)

    first = asyncio.create_task(agent.process_message(42, "first"))
    await asyncio.sleep(0)
    second = asyncio.create_task(agent.process_message(42, "second"))
    await asyncio.sleep(0.05)
    assert calls == ["first"]  # second is waiting on the chat lock
    gate.set()
    assert await first == "re: first"
    assert await second == "re: second"

    roles = [m["role"] for m in agent.conversation_history[42]]
    assert roles == ["user", "assistant", "user", "assistant"]


@pytest.mark.asyncio
async def test_reset_during_turn_wins():
    """/reset while a turn is in flight must not be undone by that turn."""
    gate = asyncio.Event()

    async def chat(**kwargs):
        await gate.wait()
        return _text_response("done")

    llm = MagicMock()
    llm.chat = chat
    agent = _make_agent(llm=llm)
    agent.conversation_history[42] = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "old reply"},
    ]

    task = asyncio.create_task(agent.process_message(42, "new"))
    await asyncio.sleep(0)
    agent.clear_history(42)
    gate.set()
    await task
    assert 42 not in agent.conversation_history


@pytest.mark.asyncio
async def test_reset_frees_a_chat_whose_turn_is_stuck():
    llm = MagicMock()
    never = asyncio.Event()

    async def chat(*, messages, **_kwargs):
        if messages[-1]["content"] == "stuck":
            await never.wait()
        return _text_response("Hello!")

    llm.chat = chat
    agent = _make_agent(llm=llm)
    stuck = asyncio.create_task(agent.process_message(42, "stuck"))
    await asyncio.sleep(0)
    agent.clear_history(42)

    assert await asyncio.wait_for(agent.process_message(42, "hi"), 2) == "Hello!"
    never.set()
    await stuck
    assert [m["content"] for m in agent.conversation_history[42] if m["role"] == "user"] == ["hi"]


@pytest.mark.asyncio
async def test_mcp_tool_failure_becomes_tool_result_with_is_error():
    """When session.call_tool raises, the loop must surface an error
    tool_result back to the LLM rather than aborting the whole turn."""
    llm = MagicMock()
    captured_messages: list[list[dict]] = []

    async def fake_chat(*, system, messages, tools):
        captured_messages.append([dict(m) for m in messages])
        if len(captured_messages) == 1:
            return _tool_use_response("list_events", {})
        return _text_response("Recovered.")

    llm.chat = fake_chat
    agent = _make_agent(llm=llm)
    agent.session.call_tool = AsyncMock(
        side_effect=RuntimeError("mcp transport gone: Bearer FAKEVALUE")
    )

    reply = await agent.process_message(42, "go")
    assert reply == "Recovered."

    # On the recovery turn the user message must contain a tool_result with
    # is_error=True so the LLM knows the call failed.
    follow_up = captured_messages[1][-1]
    assert follow_up["role"] == "user"
    block = follow_up["content"][0]
    assert block["type"] == "tool_result"
    assert block.get("is_error") is True
    payload = json.loads(block["content"])
    assert "mcp transport gone: Bearer [REDACTED]" in payload["error"]


@pytest.mark.asyncio
async def test_local_reminder_tool_failure_becomes_tool_result_with_is_error():
    """Local reminder tool exceptions are also captured into tool_result, not raised."""
    llm = MagicMock()
    captured_messages: list[list[dict]] = []

    async def fake_chat(*, system, messages, tools):
        captured_messages.append([dict(m) for m in messages])
        if len(captured_messages) == 1:
            return _tool_use_response("list_reminders", {})
        return _text_response("Handled.")

    llm.chat = fake_chat
    scheduler = MagicMock()
    agent = _make_agent(llm=llm, scheduler=scheduler, bot=MagicMock())
    with patch(
        "sidekick.agent.get_all_reminders",
        side_effect=RuntimeError("scheduler crashed: token=FAKEVALUE"),
    ):
        reply = await agent.process_message(42, "list")

    assert reply == "Handled."
    follow_up = captured_messages[1][-1]
    block = follow_up["content"][0]
    assert block.get("is_error") is True
    error = json.loads(block["content"])["error"]
    assert error == "scheduler crashed: token=[REDACTED]"


# -------------------------------------------------------------------
# _handle_reminder_tool dispatch
# -------------------------------------------------------------------


def test_handle_reminder_tool_no_scheduler_returns_error():
    agent = _make_agent(scheduler=None, bot=None)
    result = agent._handle_reminder_tool("list_reminders", {})
    assert result == {"error": "Reminder system not available"}


def test_handle_reminder_tool_list_reminders_calls_helper():
    scheduler = MagicMock()
    bot = MagicMock()
    agent = _make_agent(scheduler=scheduler, bot=bot)
    with patch("sidekick.agent.get_all_reminders", return_value=[{"id": "morning"}]) as helper:
        result = agent._handle_reminder_tool("list_reminders", {})
    helper.assert_called_once_with(scheduler)
    assert result == [{"id": "morning"}]


def test_handle_reminder_tool_add_reminder_passes_through(monkeypatch):
    monkeypatch.setenv("REMINDER_CHAT_ID", "1")
    scheduler = MagicMock()
    bot = MagicMock()
    agent = _make_agent(scheduler=scheduler, bot=bot)
    with patch("sidekick.agent.add_reminder", return_value={"id": "r1"}) as helper:
        result = agent._handle_reminder_tool(
            "add_reminder",
            {"message": "prep lunches", "hour": 17, "minute": 0, "day_of_week": "sun"},
        )
    helper.assert_called_once()
    kwargs = helper.call_args.kwargs
    assert kwargs["message"] == "prep lunches"
    assert kwargs["hour"] == 17
    assert kwargs["minute"] == 0
    assert kwargs["day_of_week"] == "sun"
    assert result == {"id": "r1"}


def test_handle_reminder_tool_update_reminder_passes_through(monkeypatch):
    monkeypatch.setenv("REMINDER_CHAT_ID", "1")
    scheduler = MagicMock()
    agent = _make_agent(scheduler=scheduler, bot=MagicMock())
    with patch("sidekick.agent.update_reminder", return_value={"status": "updated"}) as helper:
        result = agent._handle_reminder_tool(
            "update_reminder",
            {"reminder_id": "morning_summary", "enabled": False},
        )
    helper.assert_called_once()
    assert helper.call_args.kwargs["reminder_id"] == "morning_summary"
    assert helper.call_args.kwargs["enabled"] is False
    assert result == {"status": "updated"}


def test_handle_reminder_tool_remove_reminder_passes_through():
    scheduler = MagicMock()
    agent = _make_agent(scheduler=scheduler, bot=MagicMock())
    with patch("sidekick.agent.remove_reminder", return_value={"status": "removed"}) as helper:
        result = agent._handle_reminder_tool("remove_reminder", {"reminder_id": "r1"})
    helper.assert_called_once_with(scheduler, "r1")
    assert result == {"status": "removed"}


def test_handle_reminder_tool_unknown_name_returns_error():
    agent = _make_agent(scheduler=MagicMock(), bot=MagicMock())
    result = agent._handle_reminder_tool("nope", {})
    assert result == {"error": "Unknown reminder tool: nope"}


@pytest.mark.asyncio
async def test_ollama_history_survives_switch_to_anthropic(aiohttp_server, monkeypatch):
    """Blocks stored from Ollama replies must serialise in a later Anthropic request."""
    from aiohttp import web

    from sidekick.llm.anthropic import AnthropicClient
    from sidekick.llm.ollama import OllamaClient

    requests: list[dict] = []

    async def messages(request):
        requests.append(await request.json())
        return web.json_response(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-test",
                "content": [{"type": "text", "text": "hello from claude"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        )

    app = web.Application()
    app.router.add_post("/v1/messages", messages)
    server = await aiohttp_server(app)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", str(server.make_url("")).rstrip("/"))

    call = {"id": "call_1", "function": {"name": "list_events", "arguments": {"days": 1}}}
    fake = MagicMock()
    fake.chat = AsyncMock(
        side_effect=[
            {"message": {"content": "\n", "tool_calls": [call]}},
            {"message": {"content": "Nothing on."}},
        ]
    )
    agent = _make_agent(llm=OllamaClient(model="m", client=fake))
    agent.session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text="[]")])
    )
    assert await agent.process_message(42, "what's on?") == "Nothing on."

    agent.llm = AnthropicClient(model="claude-test", api_key="test-key")
    assert await agent.process_message(42, "and now?") == "hello from claude"

    assert requests[0]["messages"] == [
        {"role": "user", "content": "what's on?"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "call_1", "name": "list_events", "input": {"days": 1}}
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "[]"}],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "Nothing on."}]},
        {"role": "user", "content": "and now?"},
    ]


@pytest.mark.parametrize("content", [[], [SimpleNamespace(type="text", text=" \n")]])
@pytest.mark.asyncio
async def test_empty_end_turn_gets_placeholder_and_valid_history(content):
    """Claude can end its turn with no text, e.g. right after a tool result."""
    llm = MagicMock()
    llm.chat = AsyncMock(
        side_effect=[
            _tool_use_response("list_events", {}),
            SimpleNamespace(stop_reason="end_turn", content=content),
        ]
    )
    agent = _make_agent(llm=llm)
    agent.session.call_tool = AsyncMock(return_value=SimpleNamespace(content=[]))

    reply = await agent.process_message(42, "go")

    assert reply == "(no response)"
    assert agent.conversation_history[42][-1] == {"role": "assistant", "content": reply}


@pytest.mark.asyncio
@pytest.mark.parametrize("finishes_last", ["before reset", "after reset"])
async def test_reset_drops_queued_turn_and_keeps_later_one(finishes_last):
    """A turn still queued at /reset must not land in the new history, nor replace it."""
    release = {text: asyncio.Event() for text in ("first", "before reset", "after reset")}

    async def chat(*, messages, **_kwargs):
        text = messages[-1]["content"]
        await release[text].wait()
        return _text_response(f"re: {text}")

    agent = _make_agent(llm=SimpleNamespace(chat=chat, model="m"))
    first = asyncio.create_task(agent.process_message(1, "first"))
    await asyncio.sleep(0)
    queued = asyncio.create_task(agent.process_message(1, "before reset"))
    await asyncio.sleep(0)
    agent.clear_history(1)
    later = asyncio.create_task(agent.process_message(1, "after reset"))
    await asyncio.sleep(0)

    turns = {"before reset": queued, "after reset": later}
    release["first"].set()
    await first
    for text in sorted(turns, key=lambda t: t == finishes_last):
        release[text].set()
        assert await turns[text] == f"re: {text}"

    assert [m["content"] for m in agent.conversation_history[1] if m["role"] == "user"] == [
        "after reset"
    ]


def _thinking(kind: str = "thinking") -> SimpleNamespace:
    return SimpleNamespace(type=kind, thinking="hm", signature="sig")


def _sent_thinking(messages) -> bool:
    return any(
        b["type"] in ("thinking", "redacted_thinking")
        for m in messages
        if isinstance(m["content"], list)
        for b in m["content"]
    )


@pytest.mark.asyncio
async def test_thinking_is_sent_back_within_a_turn_but_not_kept_after_it():
    """The prompt changes between turns, and Claude then rejects old thinking."""
    sent = []
    tool = _tool_use_response("list_events", {})
    tool.content.insert(0, _thinking())
    final = _text_response("You're free")
    final.content.insert(0, _thinking("redacted_thinking"))
    responses = [tool, final, _text_response("Sure")]

    async def chat(*, messages, **_kwargs):
        sent.append(list(messages))
        return responses[len(sent) - 1]

    agent = _make_agent(llm=SimpleNamespace(chat=chat, model="m"))
    agent.session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text="[]")])
    )

    await agent.process_message(1, "am I free?")
    await agent.process_message(1, "book it")

    assert [_sent_thinking(messages) for messages in sent] == [False, True, False]
    # Nothing else is lost: question, tool call, tool result, answer, new question.
    assert [m["role"] for m in sent[2]] == ["user", "assistant", "user", "assistant", "user"]
    assert [b["type"] for b in sent[2][1]["content"]] == ["tool_use"]


@pytest.mark.asyncio
async def test_retry_without_history_leaves_out_this_turns_thinking():
    sent = []
    tool = _tool_use_response("list_events", {})
    tool.content.insert(0, _thinking())

    async def chat(*, messages, **_kwargs):
        sent.append(list(messages))
        if len(sent) == 2:
            raise _bad_request("prompt is too long")
        return tool if len(sent) == 1 else _text_response("ok")

    agent = _make_agent(llm=SimpleNamespace(chat=chat, model="m"))
    agent.conversation_history[1] = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "older"},
    ]
    agent.session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text="[]")])
    )

    await agent.process_message(1, "am I free?")

    assert len(sent[2]) == 3
    assert not _sent_thinking(sent[2])


@pytest.mark.asyncio
async def test_refused_turn_is_explained_and_left_out_of_the_history():
    """With the declined message in the history, the next ones are refused too."""
    partial = [SimpleNamespace(type="text", text="Step 1 is to open the")]

    async def chat(*, messages, **_kwargs):
        if any(m["content"] == "bad" for m in messages):
            return SimpleNamespace(stop_reason="refusal", content=partial)
        return _text_response("Nothing on today.")

    agent = _make_agent(llm=SimpleNamespace(chat=chat, model="m"))

    await agent.process_message(1, "hi")
    assert await agent.process_message(1, "bad") == REFUSED_NOTE
    assert await agent.process_message(1, "what's on today?") == "Nothing on today."
    asked = [m["content"] for m in agent.conversation_history[1] if m["role"] == "user"]
    assert asked == ["hi", "what's on today?"]
