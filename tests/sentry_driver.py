"""Sentry without a network: a capturing transport, the plugin loaded from its file, Hermes-shaped hooks."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import sentry_sdk
from sentry_sdk.transport import Transport


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/observability/sentry/__init__.py"
FAKE_DSN = "https://public@sentry.example.invalid/1"


class CaptureTransport(Transport):
    def __init__(self):
        super().__init__(None)
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)

    def items(self, kind):
        return [item for envelope in self.envelopes for item in envelope.items if item.type == kind]

    def spans(self):
        """Sent spans with attributes flattened to their values."""
        sentry_sdk.flush(5)
        spans = []
        for item in self.items("span"):
            for span in json.loads(item.get_bytes())["items"]:
                span["attributes"] = {k: v.get("value") for k, v in span.get("attributes", {}).items()}
                spans.append(span)
        return spans

    def events(self):
        sentry_sdk.flush(5)
        return [json.loads(item.get_bytes()) for item in self.items("event")]

    def sent_text(self):
        sentry_sdk.flush(5)
        return b"".join(item.get_bytes() for envelope in self.envelopes for item in envelope.items).decode()


def reset_sentry():
    """Leave no client behind for specs that share this process."""
    sentry_sdk.get_client().close(timeout=2)
    sentry_sdk.get_global_scope().set_client(None)


def load_plugin():
    """A fresh copy of the plugin module, with no initialisation or turn state."""
    spec = importlib.util.spec_from_file_location("taikan_sentry_plugin_under_test", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PluginDriver:
    SESSION = "20261208_101500_abc123"

    def __init__(self):
        self.plugin = load_plugin()
        self.transport = CaptureTransport()

    def close(self):
        reset_sentry()

    def enable(self):
        return self.plugin.initialize({"SENTRY_DSN": FAKE_DSN, "BOT": "eng", "GIT_COMMIT_SHA": "abc1234"},
                                      transport=self.transport)

    def ids(self, turn="turn-1"):
        return {"session_id": self.SESSION, "task_id": "task-1", "turn_id": turn}

    def hook(self, name, **kwargs):
        return getattr(self.plugin, name)(telemetry_schema_version=1, **kwargs)

    def start_turn(self, turn="turn-1", user_message="Why is checkout failing?"):
        self.hook("on_pre_llm_call", **self.ids(turn), user_message=user_message, conversation_history=[],
                  is_first_turn=True, model="claude-opus-5", platform="slack", parent_session_id="",
                  sender_id="U_OWNER")

    def request(self, number, turn="turn-1", messages=None):
        messages = messages or [{"role": "user", "content": "Why is checkout failing?"}]
        self.hook("on_pre_api_request", **self.ids(turn), api_request_id=f"req-{number}", api_call_count=number,
                  retry_count=0, platform="slack", model="claude-opus-5", provider="anthropic",
                  base_url="http://127.0.0.1:40000", api_mode="anthropic_messages", request_messages=messages,
                  system_prompt=[{"type": "text", "text": "You are eng, Taikan's engineer."}], max_tokens=16384,
                  message_count=len(messages), tool_count=3,
                  request={"method": "POST", "body": {"model": "claude-opus-5", "stream": True,
                                                      "output_config": {"effort": "high"}}})

    def response(self, number, turn="turn-1", text="", tool_calls=(), finish_reason="tool_calls"):
        message = SimpleNamespace(role="assistant", content=text, tool_calls=list(tool_calls),
                                  reasoning="Check recent deploys first.")
        self.hook("on_post_api_request", **self.ids(turn), api_request_id=f"req-{number}", api_call_count=number,
                  response_model="claude-opus-5-20261101", finish_reason=finish_reason, assistant_message=message,
                  usage={"input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 5000,
                         "cache_write_tokens": 300, "reasoning_tokens": 0, "request_count": 1,
                         "prompt_tokens": 6300, "total_tokens": 6500})

    def failed_request(self, number, turn="turn-1"):
        self.hook("on_api_request_error", **self.ids(turn), api_request_id=f"req-{number}", api_call_count=number,
                  status_code=529, retryable=True, reason="overloaded",
                  error={"type": "overloaded_error", "message": "Overloaded"})

    def tool(self, name, args, result, call_id="toolu_1", turn="turn-1", status="ok", error_message=None):
        self.hook("on_pre_tool_call", **self.ids(turn), tool_name=name, args=args, tool_call_id=call_id,
                  api_request_id="req-1", middleware_trace=[])
        self.hook("on_post_tool_call", **self.ids(turn), tool_name=name, args=args, tool_call_id=call_id,
                  result=result, duration_ms=42, status=status,
                  error_type="tool_error" if status == "error" else None, error_message=error_message)

    def end_turn(self, turn="turn-1", answer="The last deploy broke checkout.", failed=False):
        if answer:
            self.hook("on_post_llm_call", **self.ids(turn), user_message="Why is checkout failing?",
                      assistant_response=answer, conversation_history=[], model="claude-opus-5", platform="slack")
        self.hook("on_session_end", **self.ids(turn), completed=not failed, failed=failed, interrupted=False,
                  turn_exit_reason="error" if failed else "text_response(end_turn)", model="claude-opus-5",
                  platform="slack")

    def spans_by_name(self):
        spans = {}
        for span in self.transport.spans():
            spans.setdefault(span["name"], []).append(span)
        return spans


def tool_call(call_id, name, arguments):
    return SimpleNamespace(id=call_id, type="function", function=SimpleNamespace(name=name, arguments=arguments))
