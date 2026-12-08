"""Sentry Agent Monitoring for Hermes.

Each agent turn becomes one trace: an ``invoke_agent`` span with a ``chat``
child per model request and an ``execute_tool`` child per tool call, following
https://docs.sentry.io/platforms/python/agent-tracing/manual-instrumentation/.
``gen_ai.conversation.id`` is the Hermes session id, so a Slack thread is one
Sentry Conversation. Prompt, response and tool content are recorded, clipped
to stay within Sentry's payload limits.

Loaded only when ``observability/sentry`` is in ``plugins.enabled``; inert
unless ``SENTRY_DSN`` is set and ``sentry_sdk`` imports. Hooks never raise and
never block: Hermes runs them on worker threads with a timeout, and a
``pre_tool_call`` callback that times out blocks the tool. Spans are therefore
parented explicitly and never made active on a scope, because each hook runs
in a different thread and context.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Per-part and per-attribute character caps. A chat request repeats the whole
# conversation, so input messages keep only the newest ones that fit.
PART_MAX_CHARS = 8_000
TOOL_IO_MAX_CHARS = 16_000
INPUT_MESSAGES_MAX_CHARS = 60_000
SYSTEM_MAX_CHARS = 32_000
# Turns that never reach on_session_end (a crash between hooks) are ended
# oldest-first beyond this many, so state cannot grow without bound.
MAX_LIVE_TURNS = 64

_INIT_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_ready: Optional[bool] = None
_agent_name = "hermes"
_turns: Dict[str, "_Turn"] = {}


class _Turn:
    __slots__ = ("scope", "span", "session_id", "chats", "tools", "pending_tools", "chat_count",
                 "updated")

    def __init__(self, scope: Any, span: Any, session_id: str) -> None:
        self.scope = scope
        self.span = span
        self.session_id = session_id
        self.chats: Dict[str, Any] = {}
        self.tools: Dict[str, Any] = {}
        self.pending_tools: Dict[str, List[Any]] = {}
        self.chat_count = 0
        self.updated = time.monotonic()


def initialize(environ: Optional[Dict[str, str]] = None, transport: Any = None) -> bool:
    """Initialise Sentry once; False (and inert hooks) without a DSN or the SDK."""
    global _ready, _agent_name
    if _ready is not None:
        return _ready
    with _INIT_LOCK:
        if _ready is not None:
            return _ready
        env = os.environ if environ is None else environ
        dsn = (env.get("SENTRY_DSN") or "").strip()
        if not dsn:
            _ready = False
            return False
        try:
            import sentry_sdk
            from sentry_sdk.integrations.atexit import AtexitIntegration

            release = (env.get("GIT_COMMIT_SHA") or "").strip()
            _agent_name = (env.get("BOT") or "").strip() or "hermes"
            options: Dict[str, Any] = dict(
                dsn=dsn,
                environment="production",
                release=release if release and release != "unknown" else None,
                server_name=_agent_name,
                traces_sample_rate=1.0,
                # Spans come from this plugin only. The auto-enabled Anthropic
                # integration would report every model call a second time as
                # an orphan trace, and the HTTP integrations would add trace
                # headers to every third-party MCP and Slack request. Stack
                # locals stay off: Hermes frames hold integration tokens.
                default_integrations=False,
                integrations=[AtexitIntegration()],
                data_collection={"gen_ai": {"inputs": True, "outputs": True},
                                 "stack_frame_variables": False},
                send_client_reports=False,
            )
            if transport is not None:
                options["transport"] = transport
            sentry_sdk.init(**options)
            atexit.register(_end_all, "shutdown")
            _ready = True
        except Exception as exc:
            logger.warning("Sentry agent monitoring disabled: %s", type(exc).__name__)
            _ready = False
        return _ready


# ---------------------------------------------------------------------------
# Content conversion (Sentry gen_ai message format: {role, parts})
# ---------------------------------------------------------------------------

def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"…[truncated {len(text) - limit} chars]"


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return str(value)


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _arguments(value: Any) -> Any:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return _clip(value, TOOL_IO_MAX_CHARS)
    text = _text(value)
    return value if len(text) <= TOOL_IO_MAX_CHARS else _clip(text, TOOL_IO_MAX_CHARS)


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _tool_call_part(call: Any) -> Dict[str, Any]:
    function = _get(call, "function")
    name = _get(function, "name") if function is not None else _get(call, "name")
    arguments = _get(function, "arguments") if function is not None else _get(call, "input")
    return {"type": "tool_call", "id": _get(call, "id"), "name": name, "arguments": _arguments(arguments)}


def _block_parts(content: Any, role: str) -> tuple:
    """(parts for this message, tool messages split out of it) from string or block content."""
    if content is None:
        return [], []
    if isinstance(content, str):
        return ([{"type": "text", "content": _clip(content, PART_MAX_CHARS)}] if content else []), []
    if not isinstance(content, list):
        return [{"type": "text", "content": _clip(_text(content), PART_MAX_CHARS)}], []
    parts: List[Dict[str, Any]] = []
    tool_messages: List[Dict[str, Any]] = []
    for block in content:
        if isinstance(block, str):
            parts.append({"type": "text", "content": _clip(block, PART_MAX_CHARS)})
            continue
        kind = _get(block, "type")
        if kind == "text":
            parts.append({"type": "text", "content": _clip(_text(_get(block, "text", "")), PART_MAX_CHARS)})
        elif kind == "thinking":
            parts.append({"type": "reasoning", "content": _clip(_text(_get(block, "thinking", "")), PART_MAX_CHARS)})
        elif kind == "tool_use":
            parts.append(_tool_call_part(block))
        elif kind == "tool_result":
            result = _get(block, "content")
            if isinstance(result, list):
                result = "\n".join(_text(_get(b, "text", b)) for b in result)
            tool_messages.append({"role": "tool", "parts": [{
                "type": "tool_call_response", "id": _get(block, "tool_use_id"),
                "content": _clip(_text(result), TOOL_IO_MAX_CHARS)}]})
        elif kind in ("image", "document", "image_url"):
            parts.append({"type": "text", "content": f"[{kind}]"})
        elif kind == "redacted_thinking":
            continue
        else:
            parts.append({"type": "text", "content": _clip(_text(block), PART_MAX_CHARS)})
    return parts, tool_messages


def _convert_message(message: Any) -> List[Dict[str, Any]]:
    role = _get(message, "role")
    if role not in ("user", "assistant", "tool", "system"):
        return []
    if role == "tool":
        return [{"role": "tool", "parts": [{
            "type": "tool_call_response", "id": _get(message, "tool_call_id"), "name": _get(message, "name"),
            "content": _clip(_text(_get(message, "content")), TOOL_IO_MAX_CHARS)}]}]
    parts: List[Dict[str, Any]] = []
    reasoning = _get(message, "reasoning") or _get(message, "reasoning_content")
    if role == "assistant" and isinstance(reasoning, str) and reasoning:
        parts.append({"type": "reasoning", "content": _clip(reasoning, PART_MAX_CHARS)})
    content_parts, tool_messages = _block_parts(_get(message, "content"), role)
    parts.extend(content_parts)
    for call in _get(message, "tool_calls") or []:
        parts.append(_tool_call_part(call))
    converted = [{"role": role, "parts": parts}] if parts else []
    # A user message carrying tool results reads as tool messages first.
    return tool_messages + converted


def _input_messages(messages: Any) -> tuple:
    """(gen_ai.input.messages JSON or None, system text found inline) within the input budget."""
    if not isinstance(messages, list):
        return None, None
    system = None
    converted: List[List[Dict[str, Any]]] = []
    for message in messages:
        if _get(message, "role") == "system":
            system = _text(_get(message, "content"))
            continue
        converted.append(_convert_message(message))
    kept: List[Dict[str, Any]] = []
    used = 0
    for group in reversed(converted):
        size = len(_dumps(group))
        if kept and used + size > INPUT_MESSAGES_MAX_CHARS:
            break
        kept[:0] = group
        used += size
    return (_dumps(kept) if kept else None), system


def _system_text(system: Any) -> Optional[str]:
    if isinstance(system, str):
        return system or None
    if isinstance(system, list):
        pieces = [_text(_get(b, "text", "")) if not isinstance(b, str) else b for b in system]
        text = "\n\n".join(p for p in pieces if p)
        return text or None
    return None


# ---------------------------------------------------------------------------
# Span bookkeeping
# ---------------------------------------------------------------------------

def _turn_key(turn_id: str = "", task_id: str = "", session_id: str = "") -> str:
    return turn_id or task_id or session_id or f"thread:{threading.get_ident()}"


def _end_span(span: Any, error_type: Optional[str] = None, message: Optional[str] = None) -> None:
    try:
        if error_type:
            span.status = "error"
            span.set_attribute("error.type", error_type)
            if message:
                span.set_attribute("sentry.status.message", _clip(message, 500))
        span.end()
    except Exception:
        pass


def _close_turn(turn: _Turn, error_type: Optional[str] = None, message: Optional[str] = None) -> None:
    for span in list(turn.chats.values()) + list(turn.tools.values()):
        _end_span(span, "abandoned", "The turn ended before this call finished.")
    for queue in turn.pending_tools.values():
        for span in queue:
            _end_span(span, "abandoned", "The turn ended before this call finished.")
    _end_span(turn.span, error_type, message)


def _start_turn(key: str, *, session_id: str, model: str = "", platform: str = "",
                user_message: Any = None, sender_id: str = "") -> _Turn:
    """Caller holds _STATE_LOCK."""
    import sentry_sdk

    scope = sentry_sdk.get_current_scope().fork()
    scope.set_new_propagation_context()
    if session_id:
        scope.set_conversation_id(session_id)
    if sender_id:
        scope.set_user({"id": sender_id})
    attributes = {
        "sentry.op": "gen_ai.invoke_agent",
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": _agent_name,
        "hermes.turn_key": key,
    }
    if model:
        attributes["gen_ai.request.model"] = model
    if platform:
        attributes["hermes.platform"] = platform
    if session_id:
        attributes["gen_ai.conversation.id"] = session_id
    if user_message:
        attributes["gen_ai.input.messages"] = _dumps([{"role": "user", "parts": [
            {"type": "text", "content": _clip(_text(user_message), PART_MAX_CHARS)}]}])
    span = scope.start_span(f"invoke_agent {_agent_name}", attributes, None, False)
    turn = _Turn(scope, span, session_id)
    if len(_turns) >= MAX_LIVE_TURNS:
        oldest = min(_turns, key=lambda k: _turns[k].updated)
        _close_turn(_turns.pop(oldest), "abandoned", "Turn state evicted before the turn ended.")
    _turns[key] = turn
    return turn


def _turn_for(key: str, session_id: str, model: str = "", platform: str = "") -> _Turn:
    """Caller holds _STATE_LOCK. A request outside a known turn gets its own turn span."""
    turn = _turns.get(key)
    if turn is None:
        turn = _start_turn(key, session_id=session_id, model=model, platform=platform)
    turn.updated = time.monotonic()
    return turn


def _child(turn: _Turn, name: str, attributes: Dict[str, Any]) -> Any:
    attributes["gen_ai.agent.name"] = _agent_name
    if turn.session_id:
        attributes["gen_ai.conversation.id"] = turn.session_id
    return turn.scope.start_span(name, attributes, turn.span, False)


def _end_all(reason: str) -> None:
    with _STATE_LOCK:
        turns = list(_turns.values())
        _turns.clear()
    for turn in turns:
        _close_turn(turn, "abandoned", f"Hermes {reason} before the turn ended.")


def _safe(hook):
    def wrapped(**kwargs: Any) -> None:
        if not initialize():
            return None
        try:
            hook(**kwargs)
        except Exception as exc:
            logger.debug("Sentry hook %s failed: %s", hook.__name__, exc, exc_info=True)
        return None
    wrapped.__name__ = hook.__name__
    return wrapped


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------

@_safe
def on_pre_llm_call(*, session_id: str = "", task_id: str = "", turn_id: str = "", user_message: Any = None,
                    model: str = "", platform: str = "", sender_id: str = "", **_: Any) -> None:
    key = _turn_key(turn_id, task_id, session_id)
    with _STATE_LOCK:
        previous = _turns.pop(key, None)
        if previous is not None:
            _close_turn(previous, "abandoned", "A new turn started with the same id.")
        _start_turn(key, session_id=session_id or "", model=model or "", platform=platform or "",
                    user_message=user_message, sender_id=sender_id or "")


@_safe
def on_pre_api_request(*, session_id: str = "", task_id: str = "", turn_id: str = "", api_request_id: str = "",
                       api_call_count: int = 0, model: str = "", provider: str = "", platform: str = "",
                       request_messages: Any = None, system_prompt: Any = None, max_tokens: Any = None,
                       retry_count: Any = None, request: Any = None, **_: Any) -> None:
    body = request.get("body") if isinstance(request, dict) else None
    body = body if isinstance(body, dict) else {}
    requested = body.get("model") if isinstance(body.get("model"), str) and body.get("model") else model
    attributes: Dict[str, Any] = {
        "sentry.op": "gen_ai.chat",
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": provider or "anthropic",
        "gen_ai.request.model": requested or "unknown",
        "hermes.api_call_count": int(api_call_count or 0),
    }
    if isinstance(max_tokens, int):
        attributes["gen_ai.request.max_tokens"] = max_tokens
    if isinstance(retry_count, int) and retry_count:
        attributes["hermes.retry_count"] = retry_count
    if isinstance(body.get("stream"), bool):
        attributes["gen_ai.response.streaming"] = body["stream"]
    effort = (body.get("output_config") or {}).get("effort") if isinstance(body.get("output_config"), dict) else None
    if isinstance(effort, str):
        attributes["gen_ai.request.reasoning.level"] = effort
    messages, inline_system = _input_messages(
        request_messages if isinstance(request_messages, list) else body.get("messages"))
    if messages:
        attributes["gen_ai.input.messages"] = messages
    key = _turn_key(turn_id, task_id, session_id)
    with _STATE_LOCK:
        turn = _turn_for(key, session_id or "", model, platform)
        turn.chat_count += 1
        # The system prompt is stable within a turn; record it once.
        if turn.chat_count == 1:
            system = _system_text(system_prompt) or _system_text(body.get("system")) or inline_system
            if system:
                attributes["gen_ai.system_instructions"] = _clip(system, SYSTEM_MAX_CHARS)
        chat_key = api_request_id or str(api_call_count or 0)
        previous = turn.chats.pop(chat_key, None)
        if previous is not None:
            _end_span(previous, "retried", "Superseded by a retry of the same request.")
        turn.chats[chat_key] = _child(turn, f"chat {attributes['gen_ai.request.model']}", attributes)


def _usage_attributes(usage: Any) -> Dict[str, int]:
    if not isinstance(usage, dict):
        return {}

    def count(name: str) -> int:
        value = usage.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0

    cache_read, cache_write = count("cache_read_tokens"), count("cache_write_tokens")
    # Anthropic reports input_tokens without cache tokens; Sentry wants the total.
    total_input = count("prompt_tokens") or count("input_tokens") + cache_read + cache_write
    output = count("output_tokens")
    result = {"gen_ai.usage.input_tokens": total_input, "gen_ai.usage.output_tokens": output,
              "gen_ai.usage.total_tokens": total_input + output}
    if cache_read:
        result["gen_ai.usage.cache_read.input_tokens"] = cache_read
    if cache_write:
        result["gen_ai.usage.cache_creation.input_tokens"] = cache_write
    if count("reasoning_tokens"):
        result["gen_ai.usage.reasoning.output_tokens"] = count("reasoning_tokens")
    return result


def _pop_chat(turn_id: str, task_id: str, session_id: str, api_request_id: str, api_call_count: Any):
    with _STATE_LOCK:
        turn = _turns.get(_turn_key(turn_id, task_id, session_id))
        if turn is None:
            return None
        turn.updated = time.monotonic()
        return turn.chats.pop(api_request_id or str(api_call_count or 0), None)


@_safe
def on_post_api_request(*, session_id: str = "", task_id: str = "", turn_id: str = "", api_request_id: str = "",
                        api_call_count: int = 0, response_model: Any = None, finish_reason: Any = None,
                        usage: Any = None, assistant_message: Any = None, response: Any = None,
                        **_: Any) -> None:
    span = _pop_chat(turn_id, task_id, session_id, api_request_id, api_call_count)
    if span is None:
        return
    if not isinstance(response_model, str) and isinstance(response, dict):
        response_model = response.get("model")
    span.set_attribute("gen_ai.response.model",
                       response_model if isinstance(response_model, str) and response_model
                       else span.get_attributes().get("gen_ai.request.model", "unknown"))
    if finish_reason:
        span.set_attribute("gen_ai.response.finish_reasons", _dumps([str(finish_reason)]))
    if usage is None and isinstance(response, dict):
        usage = response.get("usage")
    span.set_attributes(_usage_attributes(usage))
    message = assistant_message
    if message is None and isinstance(response, dict):
        message = response.get("assistant_message")
    if message is not None:
        output = _convert_message({"role": "assistant", "content": _get(message, "content"),
                                   "tool_calls": _get(message, "tool_calls"),
                                   "reasoning": _get(message, "reasoning") or _get(message, "reasoning_content")})
        if output:
            span.set_attribute("gen_ai.output.messages", _dumps(output))
    _end_span(span)


@_safe
def on_api_request_error(*, session_id: str = "", task_id: str = "", turn_id: str = "", api_request_id: str = "",
                         api_call_count: int = 0, status_code: Any = None, retryable: Any = None,
                         reason: Any = None, error: Any = None, **_: Any) -> None:
    span = _pop_chat(turn_id, task_id, session_id, api_request_id, api_call_count)
    if span is None:
        return
    kind = _get(error, "type") if isinstance(error, dict) else None
    message = _get(error, "message") if isinstance(error, dict) else None
    if isinstance(status_code, int):
        span.set_attribute("http.response.status_code", status_code)
    if isinstance(retryable, bool):
        span.set_attribute("hermes.retryable", retryable)
    if reason:
        span.set_attribute("hermes.error_reason", str(reason))
    _end_span(span, str(kind or reason or "api_request_error"), str(message) if message else None)


@_safe
def on_pre_tool_call(*, tool_name: str = "", args: Any = None, session_id: str = "", task_id: str = "",
                     turn_id: str = "", tool_call_id: str = "", **_: Any) -> None:
    attributes: Dict[str, Any] = {
        "sentry.op": "gen_ai.execute_tool",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": tool_name or "unknown",
        "gen_ai.tool.call.arguments": _clip(_text(args if args is not None else {}), TOOL_IO_MAX_CHARS),
    }
    if tool_call_id:
        attributes["gen_ai.tool.call.id"] = tool_call_id
    key = _turn_key(turn_id, task_id, session_id)
    with _STATE_LOCK:
        turn = _turn_for(key, session_id or "")
        span = _child(turn, f"execute_tool {tool_name or 'unknown'}", attributes)
        if tool_call_id:
            turn.tools[tool_call_id] = span
        else:
            turn.pending_tools.setdefault(tool_name, []).append(span)


@_safe
def on_post_tool_call(*, tool_name: str = "", result: Any = None, session_id: str = "", task_id: str = "",
                      turn_id: str = "", tool_call_id: str = "", status: Any = None, error_type: Any = None,
                      error_message: Any = None, duration_ms: Any = None, **_: Any) -> None:
    with _STATE_LOCK:
        turn = _turns.get(_turn_key(turn_id, task_id, session_id))
        if turn is None:
            return
        span = turn.tools.pop(tool_call_id, None) if tool_call_id else None
        if span is None and turn.pending_tools.get(tool_name):
            span = turn.pending_tools[tool_name].pop(0)
        turn.updated = time.monotonic()
    if span is None:
        return
    if result is not None:
        span.set_attribute("gen_ai.tool.call.result", _clip(_text(result), TOOL_IO_MAX_CHARS))
    if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool):
        span.set_attribute("hermes.duration_ms", duration_ms)
    if status == "error":
        _end_span(span, str(error_type or "tool_error"), str(error_message) if error_message else None)
    else:
        _end_span(span)


@_safe
def on_post_llm_call(*, session_id: str = "", task_id: str = "", turn_id: str = "", assistant_response: Any = None,
                     **_: Any) -> None:
    with _STATE_LOCK:
        turn = _turns.get(_turn_key(turn_id, task_id, session_id))
    if turn is not None and assistant_response:
        turn.span.set_attribute("gen_ai.output.messages", _dumps([{"role": "assistant", "parts": [
            {"type": "text", "content": _clip(_text(assistant_response), PART_MAX_CHARS)}]}]))


@_safe
def on_session_end(*, session_id: str = "", task_id: str = "", turn_id: str = "", completed: Any = None,
                   failed: Any = None, interrupted: Any = None, turn_exit_reason: Any = None, **_: Any) -> None:
    """Hermes fires this at the end of every turn, not only when a session closes."""
    with _STATE_LOCK:
        turn = _turns.pop(_turn_key(turn_id, task_id, session_id), None)
    if turn is None:
        return
    if turn_exit_reason:
        turn.span.set_attribute("hermes.turn_exit_reason", str(turn_exit_reason))
    if isinstance(interrupted, bool):
        turn.span.set_attribute("hermes.interrupted", interrupted)
    if failed is True:
        _close_turn(turn, "turn_failed", str(turn_exit_reason) if turn_exit_reason else None)
    else:
        _close_turn(turn)


@_safe
def on_session_finalize(*, session_id: str = "", **_: Any) -> None:
    if not session_id:
        return
    with _STATE_LOCK:
        keys = [k for k, t in _turns.items() if t.session_id == session_id]
        turns = [_turns.pop(k) for k in keys]
    for turn in turns:
        _close_turn(turn, "abandoned", "The session closed before the turn ended.")


def register(ctx) -> None:
    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_hook("pre_api_request", on_pre_api_request)
    ctx.register_hook("post_api_request", on_post_api_request)
    ctx.register_hook("api_request_error", on_api_request_error)
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_hook("post_tool_call", on_post_tool_call)
    ctx.register_hook("post_llm_call", on_post_llm_call)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("on_session_finalize", on_session_finalize)
