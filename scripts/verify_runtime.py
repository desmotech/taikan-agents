#!/usr/bin/env python3
"""Run inside the built image with --network none; no real keys or providers."""

import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sys
import subprocess
import tempfile
import threading
from types import SimpleNamespace

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from cost_guard_driver import CostGuardDriver
from runtime_policy import prepare, install_hooks

LOCAL_KEY = "taikan-local-test"


def guarded_home(home, base_url="http://127.0.0.1:12345", bot="eng"):
    """A Hermes home holding config/<bot>.yaml as the entrypoint prepares it."""
    os.environ.update(HERMES_HOME=home, ANTHROPIC_API_KEY=LOCAL_KEY, ANTHROPIC_BASE_URL=base_url)
    path = Path(home) / "config.yaml"
    path.write_text((ROOT / f"config/{bot}.yaml").read_text())
    prepare(path)
    return path


def verify_title_generation():
    """Hermes's real title request passes the guard and is accounted on Haiku."""
    driver = CostGuardDriver()
    driver.server.token = LOCAL_KEY
    try:
        with tempfile.TemporaryDirectory() as home:
            guarded_home(home, f"http://127.0.0.1:{driver.server.server_port}")
            from hermes_cli.runtime_provider import resolve_runtime_provider
            from agent.title_generator import generate_title

            generate_title("Why is checkout failing after the deploy?",
                           main_runtime=resolve_runtime_provider(requested="anthropic"))
            [body] = driver.generation_calls()
            assert body["model"] == "claude-haiku-4-5", body["model"]
            assert body["output_config"]["format"]["type"] == "json_schema", body["output_config"]
            assert [model for model, _ in driver.rows()] == ["claude-haiku-4-5"]
            print("Title generation request passes the guard; fields:", sorted(body),
                  "output_config keys:", sorted(body["output_config"]))
    finally:
        driver.close()


class EnvelopeSink(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
        self.server.envelopes.append(data)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


def received_spans(envelopes):
    from sentry_sdk.envelope import Envelope

    spans = []
    for raw in envelopes:
        for item in Envelope.deserialize(raw).items:
            if item.type == "span":
                spans.extend(json.loads(item.get_bytes())["items"])
    return spans


def verify_sentry_plugin():
    """Hermes loads the Sentry plugin for eng and its hooks reach a local Sentry sink."""
    sink = ThreadingHTTPServer(("127.0.0.1", 0), EnvelopeSink)
    sink.envelopes = []
    threading.Thread(target=sink.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory() as home:
            os.environ.update(SENTRY_DSN=f"http://public@127.0.0.1:{sink.server_port}/1", BOT="eng",
                              GIT_COMMIT_SHA="verify-runtime")
            guarded_home(home)
            from hermes_cli.plugins import discover_plugins, get_plugin_manager
            from hermes_cli.lifecycle import invoke_hook

            discover_plugins()
            [loaded] = [p for p in get_plugin_manager().list_plugins() if p.get("key") == "observability/sentry"]
            assert loaded["enabled"] and not loaded.get("error"), loaded
            ids = dict(session_id="verify-session", task_id="verify-task", turn_id="verify-turn")
            invoke_hook("pre_llm_call", **ids, user_message="Is checkout healthy?", model="claude-opus-5",
                        platform="slack", conversation_history=[], is_first_turn=True, sender_id="U_OWNER")
            invoke_hook("pre_api_request", **ids, api_request_id="r1", api_call_count=1, model="claude-opus-5",
                        provider="anthropic", request_messages=[{"role": "user", "content": "Is checkout healthy?"}],
                        system_prompt="You are eng.", max_tokens=16384)
            call = SimpleNamespace(id="toolu_1", function=SimpleNamespace(name="mcp__prod__db_activity",
                                                                          arguments="{}"))
            invoke_hook("post_api_request", **ids, api_request_id="r1", api_call_count=1,
                        response_model="claude-opus-5", finish_reason="tool_calls",
                        usage={"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 90,
                               "cache_write_tokens": 0, "prompt_tokens": 100},
                        assistant_message=SimpleNamespace(content="", tool_calls=[call]))
            invoke_hook("pre_tool_call", **ids, tool_name="mcp__prod__db_activity", args={}, tool_call_id="toolu_1")
            invoke_hook("post_tool_call", **ids, tool_name="mcp__prod__db_activity", args={},
                        tool_call_id="toolu_1", result='{"sessions": 3}', status="ok", duration_ms=12)
            invoke_hook("post_llm_call", **ids, assistant_response="Checkout is healthy.")
            invoke_hook("on_session_end", **ids, completed=True, failed=False, interrupted=False)
            import sentry_sdk

            sentry_sdk.flush(10)
            spans = {s["name"]: s for s in received_spans(sink.envelopes)}
            assert set(spans) == {"invoke_agent eng", "chat claude-opus-5", "execute_tool mcp__prod__db_activity"}, \
                sorted(spans)
            agent = spans["invoke_agent eng"]
            for span in spans.values():
                assert span["trace_id"] == agent["trace_id"]
                assert span["attributes"]["gen_ai.conversation.id"]["value"] == "verify-session"
            assert spans["chat claude-opus-5"]["parent_span_id"] == agent["span_id"]
            assert spans["chat claude-opus-5"]["attributes"]["gen_ai.usage.input_tokens"]["value"] == 100
            print(f"Hermes loaded observability/sentry; {len(spans)} spans reached the local Sentry sink.")
    finally:
        sink.shutdown()
        sink.server_close()


def verify_tool_filters():
    """eng's MCP allowlists pass Hermes's config checks and filter registration."""
    with tempfile.TemporaryDirectory() as home:
        guarded_home(home)
        from hermes_cli.config import load_config, validate_config_structure
        from tools.mcp_tool import _register_server_tools

        config = load_config()
        issues = [i for i in validate_config_structure(config)
                  if "mcp" in i.message.lower() or "plugin" in i.message.lower()]
        assert not issues, [(i.severity, i.message) for i in issues]
        assert config["plugins"]["enabled"] == ["observability/sentry"]
        github = config["mcp_servers"]["github"]
        caps = SimpleNamespace(tools=SimpleNamespace(), resources=SimpleNamespace(), prompts=SimpleNamespace())
        server = SimpleNamespace(
            name="github", tool_timeout=120, session=None,
            initialize_result=SimpleNamespace(capabilities=caps),
            _tools=[SimpleNamespace(name=n, description=n, inputSchema={"type": "object", "properties": {}},
                                    annotations=None) for n in ("merge_pull_request", "delete_file")])
        registered = _register_server_tools("github", server, github)
        assert registered == ["mcp__github__merge_pull_request"], registered
        print("MCP tool allowlists accepted; unlisted tools and resource/prompt utilities stay hidden.")


def verify_prompt_cache():
    """eng's first Slack request carries 1h cache markers and only eng's toolsets, and the guard admits it."""
    driver = CostGuardDriver()
    driver.server.token = LOCAL_KEY
    try:
        with tempfile.TemporaryDirectory() as home:
            path = guarded_home(home, f"http://127.0.0.1:{driver.server.server_port}")
            config = yaml.safe_load(path.read_text())
            config["mcp_servers"] = {}  # The check never contacts integrations.
            path.write_text(yaml.safe_dump(config, sort_keys=False))
            shutil.copy(ROOT / "souls/eng.md", Path(home) / "SOUL.md")
            from hermes_cli.config import load_config
            from hermes_cli.tools_config import _get_platform_tools
            from run_agent import AIAgent

            config = load_config()
            agent = AIAgent(model="claude-opus-5", provider="anthropic", base_url=os.environ["ANTHROPIC_BASE_URL"],
                            api_key=LOCAL_KEY, platform="slack", quiet_mode=True, max_tokens=16384,
                            enabled_toolsets=sorted(_get_platform_tools(config, "slack")),
                            disabled_toolsets=config["agent"]["disabled_toolsets"])
            agent.run_conversation(user_message="Is checkout healthy?")
            [body] = [b for b in driver.generation_calls() if b["model"] == "claude-opus-5"]
            markers = []

            def collect(item):
                if isinstance(item, dict):
                    if "cache_control" in item:
                        markers.append(item["cache_control"])
                    for value in item.values():
                        collect(value)
                elif isinstance(item, list):
                    for value in item:
                        collect(value)

            collect(body)
            assert markers and all(m == {"type": "ephemeral", "ttl": "1h"} for m in markers), markers
            tools = {t["name"] for t in body["tools"]}
            assert {"terminal", "process", "read_file", "write_file", "patch", "search_files", "memory",
                    "todo"} <= tools, sorted(tools)
            disabled = {"skills_list", "skill_view", "skill_manage", "execute_code", "clarify", "delegate_task",
                        "cronjob"}
            assert not tools & disabled, sorted(tools & disabled)
            system = "".join(block["text"] for block in body["system"])
            assert "<available_skills>" not in system
            assert "claude-opus-5" in [model for model, _ in driver.rows()]
            print(f"eng's first request: {len(markers)} 1h cache markers, {len(tools)} tools, "
                  f"{len(system)} system characters; the guard admitted and accounted it.")
    finally:
        driver.close()


def verify_product_init():
    with tempfile.TemporaryDirectory() as home:
        os.environ["HERMES_HOME"] = home
        os.environ["ANTHROPIC_API_KEY"] = "taikan-local-test"
        os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:12345"
        config = yaml.safe_load((ROOT / "config/product.yaml").read_text())
        config["mcp_servers"] = {}  # The initialization check never contacts integrations.
        path = Path(home) / "config.yaml"
        path.write_text(yaml.safe_dump(config))
        prepare(path)
        from run_agent import AIAgent
        agent = AIAgent(model=config["model"]["default"], provider="anthropic",
                        base_url=os.environ["ANTHROPIC_BASE_URL"], api_key="taikan-local-test",
                        enabled_toolsets=[], skip_context_files=True, skip_memory=True,
                        skip_background_review=True, quiet_mode=True, max_tokens=4096)
        assert agent.context_compressor.context_length == 64000
        print("Product agent initializes with a 64K context window.")


def main():
    # Fresh processes: Hermes caches config and home paths at import time.
    for check in CHECKS:
        subprocess.run([sys.executable, __file__, check], check=True)
    with tempfile.TemporaryDirectory() as home:
        os.environ["HERMES_HOME"] = home
        os.environ["ANTHROPIC_API_KEY"] = "taikan-local-test"
        os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:12345"
        config_path = Path(home) / "config.yaml"
        config_path.write_text((ROOT / "config/eng.yaml").read_text())
        prepare(config_path)

        from hermes_cli.config import load_config
        cfg = load_config()
        assert cfg["model"]["default"] == "claude-opus-5"
        assert cfg["agent"]["max_turns"] == 40
        assert cfg["model"]["max_tokens"] == 16384
        assert cfg["model"]["context_length"] == 120000
        assert cfg["compression"]["threshold_tokens"] == 80000
        assert cfg["auxiliary"]["background_review"]["enabled"] is False
        assert cfg["curator"]["enabled"] is False

        install_hooks()
        from agent.background_review import load_background_review_settings
        from cron.scheduler_provider import resolve_cron_scheduler
        assert load_background_review_settings()[0] is False
        stopped = threading.Event()
        stopped.set()
        # A stopped scheduler returns without ever reading/running stored jobs.
        resolve_cron_scheduler().start(stopped)

        # Production routing: main loop and every side-call reach the loopback guard;
        # side-calls run on Haiku instead of inheriting Opus.
        from hermes_cli.runtime_provider import resolve_runtime_provider
        from agent.auxiliary_client import get_text_auxiliary_client
        from runtime_policy import OPUS_AUXILIARY_TASKS
        runtime = resolve_runtime_provider(requested="anthropic")
        assert runtime["base_url"].startswith("http://127.0.0.1:"), runtime["base_url"]
        for task in OPUS_AUXILIARY_TASKS:
            client, model = get_text_auxiliary_client(task, main_runtime=runtime)
            assert model == "claude-haiku-4-5", (task, model)
            assert str(client.base_url).startswith("http://127.0.0.1:"), (task, client.base_url)

        from agent.anthropic_adapter import build_anthropic_client
        import anthropic
        driver = CostGuardDriver()
        try:
            base = f"http://127.0.0.1:{driver.server.server_port}"
            from hermes_cli.models import _fetch_anthropic_models
            models = _fetch_anthropic_models(base_url=base, api_key=driver.server.token)
            assert models is not None and "claude-opus-5" in models, models
            assert set(models) == {"claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"}, models
            assert driver.upstream.requests == []
            client = build_anthropic_client(driver.server.token, base, timeout=5)
            result = client.messages.create(model="claude-opus-5", max_tokens=16384,
                                            messages=[{"role": "user", "content": "hello"}])
            assert result.content[0].text == "test"
            assert driver.rows() == [("claude-opus-5", 7500)]
            with client.messages.stream(model="claude-opus-5", max_tokens=16384,
                                        messages=[{"role": "user", "content": "hello"}]) as stream:
                assert "".join(stream.text_stream) == "test"
                assert stream.get_final_message().usage.output_tokens == 100
            assert sum(row[1] for row in driver.rows()) == 15000
            # The real SDK must see provider overload as retryable, not a terminal 400.
            driver.upstream.status = 529
            try:
                client.with_options(max_retries=0).messages.create(
                    model="claude-opus-5", max_tokens=16384,
                    messages=[{"role": "user", "content": "overloaded"}])
            except anthropic.APIStatusError as exc:
                assert exc.status_code == 529 and not isinstance(exc, anthropic.BadRequestError)
            else:
                raise AssertionError("Provider overload was not relayed")
            driver.upstream.status = 200
            client.messages.create(model="claude-opus-5", max_tokens=16384,
                                   messages=[{"role": "user", "content": "recovered"}])
            assert len(driver.rows()) == 3
            client.close()
        finally:
            driver.close()
    print("Real Hermes config, runtime hooks, native Anthropic adapter and error relay verified offline.")


CHECKS = {"--product-init": verify_product_init, "--title-generation": verify_title_generation,
          "--sentry-plugin": verify_sentry_plugin, "--tool-filters": verify_tool_filters,
          "--prompt-cache": verify_prompt_cache}


if __name__ == "__main__":
    if len(sys.argv) > 1:
        CHECKS[sys.argv[1]]()
    else:
        main()
