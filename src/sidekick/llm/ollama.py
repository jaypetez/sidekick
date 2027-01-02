"""Ollama LLMClient.

Lets sidekick run against a local Ollama server instead of Anthropic.

The agent.py tool-use loop is written against the Anthropic response
shape (`.stop_reason`, `.content` with `.type` / `.text` / `.id` /
`.name` / `.input` blocks). Rather than refactor the loop, this client
adapts the Ollama response into the same shape so agent.py stays
untouched.

Tools and messages also need format translation:
- Anthropic tools: {name, description, input_schema}
- Ollama tools:    {type: "function", function: {name, description, parameters}}
- Anthropic messages may have list-of-blocks content (tool_use,
  tool_result). Ollama uses {role: "tool", tool_call_id, content}.

Model recommendation: `llama3.1:8b` or `qwen2.5:7b` — both have
usable function-calling. Smaller models will misfire on multi-tool
plans, and tool-use reliability is materially below Claude's
regardless of model.
"""

import json
import logging
import uuid
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote, urlsplit

from .. import runtime_config
from ..logging_setup import mask_url_credentials
from ..util import loopback_mounts
from .base import LLMClient, LLMConfigError

logger = logging.getLogger(__name__)

# The ollama library sets no limit, so a server that accepts a request and never
# answers would hold the chat forever. Replies aren't streamed: the read limit
# covers loading the model and writing the whole reply, which can take minutes
# on a CPU-only machine.
CONNECT_TIMEOUT_SECONDS = 10.0
REPLY_TIMEOUT_SECONDS = 600.0


class OllamaClient(LLMClient):
    def __init__(
        self,
        *,
        model: str | None = None,
        base_url: str | None = None,
        client: Any = None,
    ) -> None:
        self.model = model or runtime_config.get("OLLAMA_MODEL") or "llama3.1:8b"
        self._base_url = (
            base_url or runtime_config.get("OLLAMA_BASE_URL") or "http://localhost:11434"
        )
        self._client = client  # lazily constructed when actually used

    async def chat(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> Any:
        import httpx

        client = self._get_client()

        oll_messages = [{"role": "system", "content": system}]
        oll_messages.extend(_messages_anthropic_to_ollama(messages))
        oll_tools = [_tool_anthropic_to_ollama(t) for t in tools]

        options: dict[str, Any] = {"num_predict": max_tokens}
        num_ctx = runtime_config.get_int("OLLAMA_NUM_CTX")
        if num_ctx is not None:
            options["num_ctx"] = num_ctx
        num_gpu = runtime_config.get_int("OLLAMA_NUM_GPU")
        if num_gpu is not None:
            options["num_gpu"] = num_gpu
        keep_alive = runtime_config.get("OLLAMA_KEEP_ALIVE")

        chat_kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": oll_messages,
            "tools": oll_tools or None,
            "options": options,
        }
        if keep_alive:
            chat_kwargs["keep_alive"] = _keep_alive(keep_alive.strip())

        try:
            response = await client.chat(**chat_kwargs)
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise RuntimeError(
                f"Ollama request timed out talking to {mask_url_credentials(self._base_url)} "
                f"(model {self.model}). Is the server reachable and the model pulled?"
            ) from exc
        except Exception as exc:
            # ollama.ResponseError, httpx.ConnectError, etc. — Ollama's exception
            # hierarchy isn't part of our public surface, so catch broadly and
            # re-raise with a clear message the agent layer can surface to the user.
            raise RuntimeError(
                f"Ollama call failed against {mask_url_credentials(self._base_url)} "
                f"(model {self.model}): {exc}"
            ) from exc

        return _response_ollama_to_anthropic(response)

    def _get_client(self) -> Any:
        if self._client is None:
            import httpx
            import ollama

            try:
                self._client = ollama.AsyncClient(
                    host=self._base_url,
                    auth=_url_login(self._base_url),
                    timeout=httpx.Timeout(REPLY_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
                    mounts=loopback_mounts(),
                )
            except (ValueError, httpx.InvalidURL):
                # Not chained: a URL parsing error can quote part of a password.
                raise LLMConfigError(
                    f"OLLAMA_BASE_URL is not a valid URL: {mask_url_credentials(self._base_url)}"
                ) from None
        return self._client


def _url_login(url: str) -> tuple[str, str] | None:
    """User name and password in ``url``; the ollama library drops them."""
    parts = urlsplit(url if "://" in url else f"http://{url}")
    if parts.username is None:
        return None
    return unquote(parts.username), unquote(parts.password or "")


def _keep_alive(value: str) -> str | int:
    """Ollama reads text as a duration with a unit; a bare number must be a number."""
    try:
        return int(value)
    except ValueError:
        return value


# ----------------------------------------------------------------------
# Format translation
# ----------------------------------------------------------------------


def _tool_anthropic_to_ollama(tool: dict[str, Any]) -> dict[str, Any]:
    """Translate a single Anthropic-style tool def to Ollama/OpenAI shape."""
    return {
        "type": "function",
        "function": {
            "name": tool["name"],
            "description": tool.get("description", ""),
            "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
        },
    }


def _messages_anthropic_to_ollama(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten Anthropic messages (which may have list-of-block content) to
    the role/content/tool_calls shape Ollama expects."""
    out: list[dict[str, Any]] = []
    # tool_use id -> tool name. Ollama's Message model drops tool_call_id, so
    # tool results are matched to their call by ``tool_name`` instead;
    # without it the model can't tell parallel results apart.
    tool_names: dict[str, str] = {}
    for msg in messages:
        role = msg["role"]
        content = msg["content"]

        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue

        # content is a list of blocks
        if role == "assistant":
            text_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for block in content:
                btype = _block_attr(block, "type")
                if btype == "text":
                    text_parts.append(_block_attr(block, "text", ""))
                elif btype == "tool_use":
                    tool_names[str(_block_attr(block, "id"))] = str(_block_attr(block, "name"))
                    tool_calls.append(
                        {
                            "id": _block_attr(block, "id"),
                            "type": "function",
                            "function": {
                                "name": _block_attr(block, "name"),
                                "arguments": _block_attr(block, "input", {}),
                            },
                        }
                    )
            entry: dict[str, Any] = {"role": "assistant", "content": "\n".join(text_parts)}
            if tool_calls:
                entry["tool_calls"] = tool_calls
            out.append(entry)
            continue

        if role == "user":
            # User messages may carry tool_result blocks from the prior turn.
            for block in content:
                btype = _block_attr(block, "type")
                if btype == "tool_result":
                    tool_use_id = _block_attr(block, "tool_use_id")
                    tool_msg: dict[str, Any] = {
                        "role": "tool",
                        "tool_call_id": tool_use_id,
                        "content": _block_attr(block, "content", ""),
                    }
                    if str(tool_use_id) in tool_names:
                        tool_msg["tool_name"] = tool_names[str(tool_use_id)]
                    out.append(tool_msg)
                elif btype == "text":
                    out.append({"role": "user", "content": _block_attr(block, "text", "")})
            continue

        # Unknown role/shape — pass through best-effort.
        out.append({"role": role, "content": str(content)})

    return out


def _response_ollama_to_anthropic(response: Any) -> SimpleNamespace:
    """Wrap an Ollama response so the agent's tool-use loop reads it like
    an Anthropic response (`.stop_reason`, `.content[*].{type,text,id,name,input}`)."""
    msg = response["message"] if isinstance(response, dict) else response.message
    tool_calls = (
        msg.get("tool_calls") if isinstance(msg, dict) else getattr(msg, "tool_calls", None)
    ) or []
    text = msg.get("content", "") if isinstance(msg, dict) else getattr(msg, "content", "")

    blocks: list[Any] = []
    # Anthropic rejects whitespace-only text blocks, and this block stays in the
    # history if the user switches provider.
    if text and text.strip():
        blocks.append(SimpleNamespace(type="text", text=text))

    for call in tool_calls:
        fn = call["function"] if isinstance(call, dict) else call.function
        fn_name = fn["name"] if isinstance(fn, dict) else fn.name
        fn_args = fn["arguments"] if isinstance(fn, dict) else fn.arguments
        if isinstance(fn_args, str):
            try:
                fn_args = json.loads(fn_args)
            except json.JSONDecodeError:
                fn_args = {}
        call_id = call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
        blocks.append(
            SimpleNamespace(
                type="tool_use",
                id=call_id or f"call_{uuid.uuid4().hex[:8]}",
                name=fn_name,
                input=fn_args or {},
            )
        )

    done_reason = (
        response.get("done_reason")
        if isinstance(response, dict)
        else getattr(response, "done_reason", None)
    )
    if tool_calls:
        # Ollama only reports calls it parsed completely, so run them even if
        # the text around them was cut off.
        stop_reason = "tool_use"
    elif done_reason == "length":
        stop_reason = "max_tokens"  # hit num_predict (or the context size)
    else:
        stop_reason = "end_turn"
    return SimpleNamespace(stop_reason=stop_reason, content=blocks)


def _block_attr(block: Any, name: str, default: Any = None) -> Any:
    if isinstance(block, dict):
        return block.get(name, default)
    return getattr(block, name, default)
