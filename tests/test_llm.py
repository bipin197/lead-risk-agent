"""Vendor independence: the OpenAI-compatible adapter, model settings and .env loading. Offline."""
import io
import json
import os
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from lrisk.agent import llm as llm_mod
from lrisk.agent.llm import OpenAICompatHTTP, llm_settings, make_llm, text, tool_use
from lrisk.agent.loop import Agent, Budget
from lrisk.agent.prompt import build_system_prompt
from lrisk.config import load_dotenv
from lrisk.core.tools import ToolContext, build_core_tools
from lrisk.data.generate_piping import generate
from lrisk.packs.base import load_pack

CLEAN_ENV = {k: "" for k in ("LRISK_PROVIDER", "LRISK_MODEL", "LRISK_LLM_BASE_URL", "LRISK_LLM_API_VERSION",
                             "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "LRISK_LLM_API_KEY",
                             "AZURE_OPENAI_API_KEY")}


def env(**kw):
    return mock.patch.dict(os.environ, {**CLEAN_ENV, **kw})


class Translation(unittest.TestCase):
    def test_conversation_to_chat_messages(self):
        msgs = [
            {"role": "user", "content": "What is at risk?"},
            {"role": "assistant", "content": [text("Checking."), tool_use("t1", "find_at_risk", {"project": "P"}),
                                              tool_use("t2", "compute_float", {"need_by": "x", "eta": "y"})]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": '{"ref": "R1"}'},
                {"type": "tool_result", "tool_use_id": "t2", "content": '{"error": "bad date"}', "is_error": True},
                {"type": "text", "text": "STOP: write up now."}]},
        ]
        out = OpenAICompatHTTP.to_messages("You are an analyst.", msgs)
        self.assertEqual([m["role"] for m in out], ["system", "user", "assistant", "tool", "tool", "user"])
        a = out[2]
        self.assertEqual(a["content"], "Checking.")
        self.assertEqual([c["id"] for c in a["tool_calls"]], ["t1", "t2"])
        self.assertEqual(json.loads(a["tool_calls"][0]["function"]["arguments"]), {"project": "P"})
        self.assertEqual((out[3]["tool_call_id"], out[4]["content"]), ("t1", 'ERROR: {"error": "bad date"}'))
        self.assertEqual(out[5]["content"], "STOP: write up now.")

    def test_tools_become_functions(self):
        spec = {"name": "lookup", "description": "d", "input_schema": {"type": "object", "properties": {}}}
        self.assertEqual(OpenAICompatHTTP.to_tools([spec]),
                         [{"type": "function", "function": {"name": "lookup", "description": "d",
                                                            "parameters": {"type": "object", "properties": {}}}}])

    def test_reply_to_blocks(self):
        r = OpenAICompatHTTP.from_response({
            "choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": '{"a": 1}'}},
                {"type": "function", "function": {"name": "lookup", "arguments": "{not json"}}]}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7}})
        self.assertEqual(r.stop_reason, "tool_use")
        self.assertEqual(r.usage, {"input_tokens": 11, "output_tokens": 7})
        self.assertEqual(r.content[0], {"type": "tool_use", "id": "c1", "name": "lookup", "input": {"a": 1}})
        self.assertTrue(r.content[1]["id"].startswith("call_"))                 # missing id is filled in
        self.assertEqual(r.content[1]["input"], {"_unparseable_arguments": "{not json"})
        # a vendor that says "stop" while calling tools is still treated as a tool call
        r = OpenAICompatHTTP.from_response({"choices": [{"finish_reason": "stop", "message": {
            "tool_calls": [{"id": "c", "function": {"name": "x", "arguments": "{}"}}]}}]})
        self.assertEqual(r.stop_reason, "tool_use")
        for reason, stop in (("stop", "end_turn"), ("length", "max_tokens"), ("content_filter", "refusal")):
            r = OpenAICompatHTTP.from_response({"choices": [{"finish_reason": reason, "message": {"content": "hi"}}]})
            self.assertEqual((r.stop_reason, r.content), (stop, [text("hi")]))


class FakeChatServer:
    """Answers like a Chat Completions API from a script, and records every request."""

    def __init__(self, replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, req, timeout):
        self.requests.append({"url": req.full_url, "headers": dict(req.header_items()), "body": json.loads(req.data)})
        return io.BytesIO(json.dumps(self.replies.pop(0)).encode())


def reply(content=None, calls=(), finish="tool_calls"):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [{"id": i, "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
                             for i, n, a in calls]
    return {"choices": [{"index": 0, "finish_reason": finish, "message": msg}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20}}


class AgentOnAnotherVendor(unittest.TestCase):
    """The unchanged agent loop, approval gate and citation checks, running on an OpenAI-style API."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = str(Path(cls.tmp.name) / "t.db")
        cls.gt = generate(cls.db, cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_full_run_with_tools_approval_and_budget_ending(self):
        slip = next(c["demand_id"] for c in self.gt["cases"] if c["case"] == "SLIPPING_SUPPLIER")
        server = FakeChatServer([
            reply(calls=[("a", "find_at_risk", {"project": "PRJ-ALPHA"})]),
            reply("Looking closer.", calls=[("b", "get_demand_detail", {"demand_id": slip}),
                                            ("c", "get_supplier_history", {"supplier_id": "S01", "item_class": "VALVE_GATE"})]),
            reply(calls=[("d", "propose_action", {"demand_id": slip, "action_type": "EXPEDITE", "rationale": "slips [R3]"})]),
            reply("## Summary\n6 items at risk [R1]; S01 slips [R3]; expedite approved [R4].", finish="stop"),
        ])
        ctx = ToolContext(self.db, load_pack("piping"))
        client = OpenAICompatHTTP("some-model", "https://api.example.com/v1", "sk-test", provider="openai",
                                  token_param="max_completion_tokens")
        with mock.patch.object(urllib.request, "urlopen", server):
            res = Agent(client, build_core_tools(ctx), build_system_prompt(ctx, "PRJ-ALPHA"),
                        lambda n, i: (True, "tester")).run("What is at risk?")
        self.assertEqual((res.stop, res.cited_refs, res.unknown_refs), ("end_turn", {"R1", "R3", "R4"}, set()))
        self.assertEqual(len(res.approved_actions), 1)
        self.assertEqual(res.budget.input_tokens, 400)
        first, third = server.requests[0], server.requests[2]
        self.assertEqual(first["url"], "https://api.example.com/v1/chat/completions")
        self.assertEqual(first["headers"]["Authorization"], "Bearer sk-test")
        self.assertEqual(first["body"]["max_completion_tokens"], 4096)
        self.assertEqual(first["body"]["messages"][0]["role"], "system")
        self.assertIn("propose_action", [t["function"]["name"] for t in first["body"]["tools"]])
        # every tool call is answered by a tool message, in order, straight after the assistant turn
        roles = [m["role"] for m in third["body"]["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "tool", "assistant", "tool", "tool"])
        self.assertEqual([m["tool_call_id"] for m in third["body"]["messages"] if m["role"] == "tool"], ["a", "b", "c"])

    def test_budget_ending_sends_tool_choice_none(self):
        server = FakeChatServer([reply(calls=[("a", "compute_float", {"need_by": "2027-01-10", "eta": "2027-01-01"})]),
                                 reply("Float is 9 days [R1].", finish="stop")])
        ctx = ToolContext(self.db, load_pack("piping"))
        client = OpenAICompatHTTP("m", "https://api.example.com/v1", "k")
        with mock.patch.object(urllib.request, "urlopen", server):
            res = Agent(client, build_core_tools(ctx), "sys", lambda n, i: (True, "t"),
                        budget=Budget(max_steps=1)).run("q")
        self.assertTrue(res.stop.startswith("budget"))
        last = server.requests[-1]["body"]
        self.assertEqual((last["tool_choice"], last["max_tokens"]), ("none", 4096))
        self.assertEqual(last["messages"][-1]["role"], "user")                  # the STOP note follows the tool result

    def test_api_errors_and_retries_use_the_shared_client(self):
        calls = []

        def fail_then_ok(req, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise TimeoutError("read timed out")
            return io.BytesIO(json.dumps(reply("ok", finish="stop")).encode())
        with mock.patch.object(urllib.request, "urlopen", fail_then_ok), mock.patch.object(llm_mod.time, "sleep", lambda s: None):
            r = OpenAICompatHTTP("m", "https://api.example.com/v1", "k").create(system="s", tools=[], messages=[
                {"role": "user", "content": "hi"}])
        self.assertEqual((r.stop_reason, len(calls)), ("end_turn", 2))


class NoPointlessRetries(unittest.TestCase):
    def test_out_of_credit_429_fails_at_once_but_rate_limit_is_retried(self):
        import urllib.error
        calls = []

        def answer(body):
            def fake(req, timeout):
                calls.append(1)
                if len(calls) == 1 or body.startswith('{"error": {"code": "credit'):
                    raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(body.encode()))
                return io.BytesIO(json.dumps(reply("ok", finish="stop")).encode())
            return fake
        client = OpenAICompatHTTP("m", "https://api.example.com/v1", "k")
        msgs = [{"role": "user", "content": "hi"}]
        with mock.patch.object(llm_mod.time, "sleep", lambda s: None):
            with mock.patch.object(urllib.request, "urlopen", answer('{"error": {"code": "credit_balance_exhausted"}}')):
                with self.assertRaises(RuntimeError) as e:
                    client.create(system="s", tools=[], messages=msgs)
            self.assertEqual(len(calls), 1)                                    # no retries
            self.assertIn("credit_balance_exhausted", str(e.exception))
            calls.clear()
            with mock.patch.object(urllib.request, "urlopen", answer('{"error": {"type": "rate_limit_exceeded"}}')):
                self.assertEqual(client.create(system="s", tools=[], messages=msgs).stop_reason, "end_turn")
            self.assertEqual(len(calls), 2)                                    # a real rate limit is retried


class Azure(unittest.TestCase):
    def test_portal_urls_are_normalised(self):
        from lrisk.agent.llm import normalise_azure_url
        self.assertEqual(normalise_azure_url("https://acme.openai.azure.com/"),
                         ("https://acme.openai.azure.com/openai/v1", None, None))
        self.assertEqual(normalise_azure_url("https://acme.services.ai.azure.com/openai/v1/"),
                         ("https://acme.services.ai.azure.com/openai/v1", None, None))
        self.assertEqual(normalise_azure_url(
            "https://acme.openai.azure.com/openai/deployments/gpt-risk/chat/completions?api-version=2025-01-01-preview"),
            ("https://acme.openai.azure.com/openai/deployments/gpt-risk", "2025-01-01-preview", "gpt-risk"))

    def test_settings_and_request_shape(self):
        with env(LRISK_PROVIDER="azure", AZURE_OPENAI_API_KEY="az-key"):
            self.assertIn("Azure endpoint", llm_settings().problem())
        with env(LRISK_PROVIDER="azure", AZURE_OPENAI_API_KEY="az-key",
                 LRISK_LLM_BASE_URL="https://acme.openai.azure.com/openai/deployments/gpt-risk/chat/completions?api-version=2025-01-01-preview"):
            st = llm_settings()
            self.assertEqual((st.model, st.api_version, st.problem()), ("gpt-risk", "2025-01-01-preview", None))
            client = make_llm()
        server = FakeChatServer([reply("ok", finish="stop")])
        with mock.patch.object(urllib.request, "urlopen", server):
            client.create(system="s", tools=[], messages=[{"role": "user", "content": "hi"}])
        req = server.requests[0]
        self.assertEqual(req["url"], "https://acme.openai.azure.com/openai/deployments/gpt-risk/chat/completions"
                                     "?api-version=2025-01-01-preview")
        self.assertEqual(req["headers"].get("Api-key"), "az-key")             # urllib capitalises header names
        self.assertNotIn("Authorization", req["headers"])
        self.assertEqual((req["body"]["model"], req["body"]["max_completion_tokens"]), ("gpt-risk", 4096))

    def test_token_limit_parameter_switches_once_when_rejected(self):
        import urllib.error
        seen = []

        def fake(req, timeout):
            body = json.loads(req.data)
            seen.append(sorted(k for k in body if "tokens" in k))
            if "max_completion_tokens" in body:
                raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(
                    b'{"error": {"message": "Unknown parameter: max_completion_tokens"}}'))
            return io.BytesIO(json.dumps(reply("ok", finish="stop")).encode())
        client = OpenAICompatHTTP("llama-deploy", "https://acme.services.ai.azure.com/openai/v1", "k",
                                  provider="azure", auth="api-key", token_param="max_completion_tokens")
        with mock.patch.object(urllib.request, "urlopen", fake):
            for _ in range(2):
                self.assertEqual(client.create(system="s", tools=[], messages=[{"role": "user", "content": "hi"}]).stop_reason,
                                 "end_turn")
        self.assertEqual(seen, [["max_completion_tokens"], ["max_tokens"], ["max_tokens"]])   # remembered after one switch

    def test_other_400s_are_not_retried(self):
        import urllib.error
        calls = []

        def fake(req, timeout):
            calls.append(1)
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(
                b'{"error": {"message": "The API deployment for this resource does not exist."}}'))
        client = OpenAICompatHTTP("nope", "https://acme.openai.azure.com/openai/v1", "k", auth="api-key")
        with mock.patch.object(urllib.request, "urlopen", fake):
            with self.assertRaises(RuntimeError) as e:
                client.create(system="s", tools=[], messages=[{"role": "user", "content": "hi"}])
        self.assertEqual(len(calls), 1)
        self.assertIn("deployment", str(e.exception))


class Settings(unittest.TestCase):
    def test_default_is_anthropic_with_its_default_model(self):
        with env(ANTHROPIC_API_KEY="k"):
            s = llm_settings()
            self.assertEqual((s.provider, s.model, s.problem()), ("anthropic", "claude-sonnet-5-5", None))
            self.assertEqual(type(make_llm()).__name__, "AnthropicHTTP")

    def test_other_vendors_need_a_key_and_a_named_model(self):
        with env(LRISK_PROVIDER="openai"):
            self.assertIn("OPENAI_API_KEY is not set", llm_settings().problem())
        with env(LRISK_PROVIDER="openai", OPENAI_API_KEY="k"):
            self.assertIn("LRISK_MODEL", llm_settings().problem())
            with self.assertRaises(RuntimeError):
                make_llm()
        with env(LRISK_PROVIDER="gemini", GEMINI_API_KEY="k", LRISK_MODEL="some-gemini-model"):
            c = make_llm()
            self.assertEqual((c.provider, c.url, c.token_param),
                             ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                              "max_tokens"))
            self.assertEqual(llm_settings().label, "gemini:some-gemini-model")

    def test_local_and_custom_endpoints(self):
        with env(LRISK_PROVIDER="ollama", LRISK_MODEL="llama"):
            c = make_llm()
            self.assertEqual((c.url, c.api_key), ("http://localhost:11434/v1/chat/completions", None))
        with env(LRISK_PROVIDER="openai_compatible", LRISK_LLM_API_KEY="k", LRISK_MODEL="m"):
            self.assertIn("LRISK_LLM_BASE_URL", llm_settings().problem())
        with env(LRISK_PROVIDER="openai_compatible", LRISK_LLM_API_KEY="k", LRISK_MODEL="m",
                 LRISK_LLM_BASE_URL="https://llm.internal.example/v1/"):
            self.assertEqual(make_llm().url, "https://llm.internal.example/v1/chat/completions")
        with env(LRISK_PROVIDER="nope"):
            with self.assertRaises(RuntimeError) as e:
                llm_settings()
            self.assertIn("openai", str(e.exception))

    def test_command_line_overrides_settings(self):
        with env(LRISK_PROVIDER="openai", OPENAI_API_KEY="k", LRISK_MODEL="a", MISTRAL_API_KEY="m"):
            s = llm_settings("mistral", "b")
            self.assertEqual((s.provider, s.model, s.problem()), ("mistral", "b", None))


class DotEnv(unittest.TestCase):
    def test_reads_only_known_names_never_executes_and_environment_wins(self):
        with tempfile.TemporaryDirectory() as d, env(OPENAI_API_KEY="from-shell"):
            f = Path(d) / ".env"
            marker = Path(d) / "pwned"
            f.write_text("# comment\n"
                         "export LRISK_PROVIDER=gemini\n"
                         "GEMINI_API_KEY=\"g-key\"\n"
                         "OPENAI_API_KEY=from-file\n"
                         f"LRISK_MODEL=$(touch {marker})\n"
                         "PATH=/evil\n"
                         "LRISK_LLM_BASE_URL=\n")
            path_before = os.environ.get("PATH")
            loaded = load_dotenv(f)
            self.assertEqual(sorted(loaded), ["GEMINI_API_KEY", "LRISK_MODEL", "LRISK_PROVIDER"])
            self.assertEqual((os.environ["LRISK_PROVIDER"], os.environ["GEMINI_API_KEY"]), ("gemini", "g-key"))
            self.assertEqual(os.environ["OPENAI_API_KEY"], "from-shell")            # environment wins
            self.assertEqual(os.environ["PATH"], path_before)                      # unknown names ignored
            self.assertFalse(marker.exists())                                      # text, never executed
        self.assertEqual(load_dotenv("/nonexistent/.env"), [])

    def test_gemini_error_list_is_unwrapped(self):
        from lrisk.etl_cli import _api_message
        e = RuntimeError('API error 400: [{"error": {"code": 400, "message": "Please pass a valid API key"}}]')
        self.assertEqual(_api_message(e), "Please pass a valid API key")


if __name__ == "__main__":
    unittest.main()
