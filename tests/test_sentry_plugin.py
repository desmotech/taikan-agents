import json
import unittest

import sentry_sdk

from sentry_driver import PluginDriver, load_plugin, reset_sentry, tool_call


class InertPluginTests(unittest.TestCase):
    def setUp(self):
        reset_sentry()
        self.addCleanup(reset_sentry)

    def test_without_a_dsn_hooks_do_nothing(self):
        plugin = load_plugin()
        self.assertFalse(plugin.initialize({"BOT": "eng"}))
        for hook in (plugin.on_pre_llm_call, plugin.on_pre_api_request, plugin.on_post_api_request,
                     plugin.on_pre_tool_call, plugin.on_post_tool_call, plugin.on_session_end):
            self.assertIsNone(hook(session_id="s", turn_id="t", tool_name="x", user_message="hi"))
        self.assertFalse(sentry_sdk.get_client().is_active())
        self.assertEqual(plugin._turns, {})


class TurnTracingTests(unittest.TestCase):
    def setUp(self):
        reset_sentry()
        self.driver = PluginDriver()
        self.addCleanup(self.driver.close)
        self.assertTrue(self.driver.enable())

    def run_turn(self):
        d = self.driver
        d.start_turn()
        d.request(1)
        d.response(1, tool_calls=[tool_call("toolu_1", "mcp__prod__db_query", '{"sql": "SELECT 1", "limit": 5}')])
        d.tool("mcp__prod__db_query", {"sql": "SELECT 1", "limit": 5}, '{"columns": ["?column?"], "rows": [[1]]}')
        d.request(2, messages=[
            {"role": "user", "content": "Why is checkout failing?"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "mcp__prod__db_query",
                                               "input": {"sql": "SELECT 1"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "[[1]]"}]},
        ])
        d.response(2, text="The last deploy broke checkout.", finish_reason="end_turn")
        d.end_turn()
        return d.spans_by_name()

    def test_turn_is_an_agent_span_with_chat_and_tool_children(self):
        spans = self.run_turn()
        self.assertEqual(sorted((n, len(s)) for n, s in spans.items()),
                         [("chat claude-opus-5", 2), ("execute_tool mcp__prod__db_query", 1), ("invoke_agent eng", 1)])
        [agent] = spans["invoke_agent eng"]
        children = spans["chat claude-opus-5"] + spans["execute_tool mcp__prod__db_query"]
        self.assertNotIn("parent_span_id", agent)
        for span in [agent] + children:
            self.assertEqual(span["trace_id"], agent["trace_id"])
            self.assertEqual(span["attributes"]["gen_ai.conversation.id"], PluginDriver.SESSION)
            self.assertEqual(span["attributes"]["gen_ai.agent.name"], "eng")
            self.assertEqual(span["attributes"]["sentry.release"], "abc1234")
            self.assertEqual(span["attributes"]["sentry.environment"], "production")
            self.assertEqual(span["status"], "ok")
        for span in children:
            self.assertEqual(span["parent_span_id"], agent["span_id"])
        self.assertEqual(agent["attributes"]["sentry.op"], "gen_ai.invoke_agent")
        self.assertEqual(agent["attributes"]["gen_ai.operation.name"], "invoke_agent")
        self.assertEqual(json.loads(agent["attributes"]["gen_ai.input.messages"]),
                         [{"role": "user", "parts": [{"type": "text", "content": "Why is checkout failing?"}]}])
        self.assertEqual(json.loads(agent["attributes"]["gen_ai.output.messages"])[0]["parts"][0]["content"],
                         "The last deploy broke checkout.")

    def test_chat_spans_carry_model_usage_and_content(self):
        first, second = sorted(self.run_turn()["chat claude-opus-5"], key=lambda s: s["attributes"]["hermes.api_call_count"])
        a = first["attributes"]
        self.assertEqual((a["sentry.op"], a["gen_ai.operation.name"], a["gen_ai.provider.name"]),
                         ("gen_ai.chat", "chat", "anthropic"))
        self.assertEqual(a["gen_ai.request.model"], "claude-opus-5")
        self.assertEqual(a["gen_ai.response.model"], "claude-opus-5-20261101")
        self.assertEqual(json.loads(a["gen_ai.response.finish_reasons"]), ["tool_calls"])
        # Sentry's input total includes cache reads and writes; Anthropic's input_tokens does not.
        self.assertEqual((a["gen_ai.usage.input_tokens"], a["gen_ai.usage.cache_read.input_tokens"],
                          a["gen_ai.usage.cache_creation.input_tokens"], a["gen_ai.usage.output_tokens"]),
                         (6300, 5000, 300, 200))
        self.assertEqual(a["gen_ai.request.reasoning.level"], "high")
        self.assertIn("You are eng", a["gen_ai.system_instructions"])
        self.assertNotIn("gen_ai.system_instructions", second["attributes"])
        output = json.loads(a["gen_ai.output.messages"])[0]["parts"]
        self.assertEqual(output[0], {"type": "reasoning", "content": "Check recent deploys first."})
        self.assertEqual(output[1], {"type": "tool_call", "id": "toolu_1", "name": "mcp__prod__db_query",
                                     "arguments": {"sql": "SELECT 1", "limit": 5}})
        replay = json.loads(second["attributes"]["gen_ai.input.messages"])
        self.assertEqual([m["role"] for m in replay], ["user", "assistant", "tool"])
        self.assertEqual(replay[2]["parts"][0], {"type": "tool_call_response", "id": "toolu_1", "content": "[[1]]"})

    def test_tool_span_records_arguments_and_result(self):
        [tool] = self.run_turn()["execute_tool mcp__prod__db_query"]
        a = tool["attributes"]
        self.assertEqual((a["sentry.op"], a["gen_ai.operation.name"], a["gen_ai.tool.name"], a["gen_ai.tool.call.id"]),
                         ("gen_ai.execute_tool", "execute_tool", "mcp__prod__db_query", "toolu_1"))
        self.assertEqual(json.loads(a["gen_ai.tool.call.arguments"]), {"sql": "SELECT 1", "limit": 5})
        self.assertIn('"rows": [[1]]', a["gen_ai.tool.call.result"])

    def test_failures_mark_the_failing_spans(self):
        d = self.driver
        d.start_turn()
        d.request(1)
        d.failed_request(1)
        d.request(2)
        d.response(2, tool_calls=[tool_call("toolu_9", "terminal", '{"command": "false"}')])
        d.tool("terminal", {"command": "false"}, '{"error": "exit 1"}', call_id="toolu_9", status="error",
               error_message="exit 1")
        d.end_turn(answer=None, failed=True)
        spans = d.spans_by_name()
        failed_chat = [s for s in spans["chat claude-opus-5"] if s["status"] == "error"]
        self.assertEqual(len(failed_chat), 1)
        self.assertEqual(failed_chat[0]["attributes"]["error.type"], "overloaded_error")
        self.assertEqual(failed_chat[0]["attributes"]["http.response.status_code"], 529)
        [tool] = spans["execute_tool terminal"]
        self.assertEqual((tool["status"], tool["attributes"]["error.type"]), ("error", "tool_error"))
        [agent] = spans["invoke_agent eng"]
        self.assertEqual(agent["status"], "error")

    def test_unfinished_calls_end_with_the_turn(self):
        d = self.driver
        d.start_turn()
        d.request(1)
        d.hook("on_pre_tool_call", **d.ids(), tool_name="terminal", args={}, tool_call_id="toolu_2")
        d.end_turn(answer=None)
        spans = d.spans_by_name()
        self.assertEqual(spans["chat claude-opus-5"][0]["attributes"]["error.type"], "abandoned")
        self.assertEqual(spans["execute_tool terminal"][0]["attributes"]["error.type"], "abandoned")
        self.assertEqual(d.plugin._turns, {})

    def test_each_turn_is_its_own_trace_in_one_conversation(self):
        d = self.driver
        for turn in ("turn-1", "turn-2"):
            d.start_turn(turn)
            d.request(1, turn=turn)
            d.response(1, turn=turn, text="ok", finish_reason="end_turn")
            d.end_turn(turn)
        agents = d.spans_by_name()["invoke_agent eng"]
        self.assertEqual(len({a["trace_id"] for a in agents}), 2)
        self.assertEqual({a["attributes"]["gen_ai.conversation.id"] for a in agents}, {PluginDriver.SESSION})

    def test_large_content_is_clipped(self):
        d = self.driver
        d.start_turn(user_message="x" * 50_000)
        d.tool("read_file", {"path": "big.log"}, "y" * 100_000)
        d.end_turn(answer=None)
        spans = d.spans_by_name()
        self.assertLess(len(spans["invoke_agent eng"][0]["attributes"]["gen_ai.input.messages"]), 9_000)
        self.assertLess(len(spans["execute_tool read_file"][0]["attributes"]["gen_ai.tool.call.result"]), 17_000)

    def test_hook_failures_never_reach_hermes(self):
        d = self.driver

        def broken(*_args, **_kwargs):
            raise RuntimeError("span backend failed")

        original = d.plugin._child
        d.plugin._child = broken
        d.start_turn()
        self.assertIsNone(d.hook("on_pre_api_request", **d.ids(), api_call_count=1, request="not-a-dict"))
        self.assertIsNone(d.hook("on_pre_tool_call", **d.ids(), tool_name="terminal", args=object()))
        self.assertIsNone(d.hook("on_post_api_request", **d.ids(), api_call_count=1, usage="garbage",
                                 assistant_message=object()))
        self.assertIsNone(d.hook("on_post_tool_call", **d.ids(), tool_name="terminal", result=object()))
        d.plugin._child = original
        d.request(1)
        d.response(1, text="ok", finish_reason="end_turn")
        d.end_turn()
        self.assertIn("chat claude-opus-5", d.spans_by_name())


if __name__ == "__main__":
    unittest.main()
