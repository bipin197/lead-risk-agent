"""LLM clients. Deliberately no SDK: one HTTPS POST per call, so you see the wire format.

The agent loop speaks one format internally: Anthropic-style content blocks. LLMResponse.content
is a list of {"type": "text"|"tool_use", ...} blocks, exactly what goes back into the conversation
as the assistant turn, and tool results come back as {"type": "tool_result", ...} blocks.

Two clients turn that into a vendor's wire format:
- AnthropicHTTP: the Messages API, which is the internal format, so it passes straight through.
- OpenAICompatHTTP: the Chat Completions format that OpenAI and many others accept (Azure AI
  Foundry / Azure OpenAI, Google Gemini, Mistral, DeepSeek, Groq, OpenRouter, local Ollama).
  It translates in both directions.
make_llm() picks one from settings (LRISK_PROVIDER, LRISK_MODEL, the vendor's key variable).
"""
from __future__ import annotations

import http.client
import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Callable

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
RETRYABLE = {429, 500, 502, 503, 504, 529}

# Vendors that accept the Chat Completions format. Only Anthropic has a default model here: model
# names change often, so for the others you name the model yourself (LRISK_MODEL or --model).
PROVIDERS: dict[str, dict] = {
    "anthropic":  {"key_env": "ANTHROPIC_API_KEY", "default_model": "claude-sonnet-5-5"},
    "openai":     {"key_env": "OPENAI_API_KEY", "base_url": "https://api.openai.com/v1",
                   "token_param": "max_completion_tokens"},
    "gemini":     {"key_env": "GEMINI_API_KEY", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai"},
    "mistral":    {"key_env": "MISTRAL_API_KEY", "base_url": "https://api.mistral.ai/v1"},
    "deepseek":   {"key_env": "DEEPSEEK_API_KEY", "base_url": "https://api.deepseek.com/v1"},
    "groq":       {"key_env": "GROQ_API_KEY", "base_url": "https://api.groq.com/openai/v1"},
    "openrouter": {"key_env": "OPENROUTER_API_KEY", "base_url": "https://openrouter.ai/api/v1"},
    "ollama":     {"key_env": None, "base_url": "http://localhost:11434/v1"},          # local, no key
    # Azure AI Foundry / Azure OpenAI: your resource's endpoint (LRISK_LLM_BASE_URL) and your
    # deployment name as the model; the key goes in an "api-key" header.
    "azure":      {"key_env": "AZURE_OPENAI_API_KEY", "base_url": None, "auth": "api-key",
                   "token_param": "max_completion_tokens"},
    "openai_compatible": {"key_env": "LRISK_LLM_API_KEY", "base_url": None},          # any other: set LRISK_LLM_BASE_URL
}


@dataclass
class LLMResponse:
    content: list[dict]
    stop_reason: str
    usage: dict = field(default_factory=dict)
    raw: dict | None = None


def _post_json(url: str, headers: dict, body: dict, *, max_retries: int, timeout: int) -> dict:
    """POST with retries on rate limits, overload and network failures. Other HTTP errors raise
    RuntimeError("API error <code>: <body>") at once (a bad key or no credit will not fix itself)."""
    data = json.dumps(body).encode()
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(url, data=data, method="POST", headers={"content-type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:  # subclass of URLError, so it must come first
            with e:   # close the error response once read
                detail = e.read().decode(errors="replace")
            if e.code in RETRYABLE and attempt < max_retries and not _out_of_credit(detail):
                time.sleep(_retry_wait(attempt, e.headers.get("retry-after")))
                continue
            raise RuntimeError(f"API error {e.code}: {detail}") from e
        # Network failures. URLError covers DNS/connect errors; a timeout or a dropped connection
        # while reading the response surfaces as TimeoutError / ConnectionError / HTTPException instead.
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException):
            if attempt < max_retries:
                time.sleep(_retry_wait(attempt))
                continue
            raise
    raise RuntimeError("unreachable")


class AnthropicHTTP:
    provider = "anthropic"

    def __init__(self, model: str, api_key: str | None = None, max_retries: int = 5, timeout: int = 120):
        self.model = model
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not self.api_key:
            raise RuntimeError("Set ANTHROPIC_API_KEY")
        self.max_retries = max_retries
        self.timeout = timeout

    def create(self, *, system: str, tools: list[dict], messages: list[dict],
               max_tokens: int = 4096, tool_choice: dict | None = None) -> LLMResponse:
        body = {"model": self.model, "max_tokens": max_tokens, "system": system, "messages": messages}
        if tools:
            body["tools"] = tools
        if tool_choice:
            body["tool_choice"] = tool_choice
        out = _post_json(API_URL, {"x-api-key": self.api_key, "anthropic-version": API_VERSION}, body,
                         max_retries=self.max_retries, timeout=self.timeout)
        return LLMResponse(out["content"], out["stop_reason"], out.get("usage", {}), out)


class OpenAICompatHTTP:
    """Chat Completions client. Translates the loop's content blocks to messages with tool_calls and
    role="tool" results, and translates the reply back, so the agent loop does not change."""

    FINISH = {"tool_calls": "tool_use", "function_call": "tool_use", "stop": "end_turn",
              "length": "max_tokens", "content_filter": "refusal"}

    def __init__(self, model: str, base_url: str, api_key: str | None, *, provider: str = "openai_compatible",
                 token_param: str = "max_tokens", auth: str = "bearer", api_version: str | None = None,
                 max_retries: int = 5, timeout: int = 120):
        self.model, self.provider, self.api_key = model, provider, api_key
        self.url = base_url.rstrip("/") + "/chat/completions"
        if api_version:
            self.url += "?" + urllib.parse.urlencode({"api-version": api_version})
        self.token_param = token_param
        self.auth = auth                     # "bearer" (Authorization header) or "api-key" (Azure)
        self.max_retries, self.timeout = max_retries, timeout

    # ---------------------------------------------------------- to the vendor
    @staticmethod
    def to_messages(system: str, messages: list[dict]) -> list[dict]:
        out = [{"role": "system", "content": system}] if system else []
        for m in messages:
            content = m["content"]
            if isinstance(content, str):
                out.append({"role": m["role"], "content": content})
                continue
            if m["role"] == "assistant":
                text = "".join(b["text"] for b in content if b["type"] == "text")
                calls = [{"id": b["id"], "type": "function",
                          "function": {"name": b["name"], "arguments": json.dumps(b["input"])}}
                         for b in content if b["type"] == "tool_use"]
                msg = {"role": "assistant", "content": text or None}
                if calls:
                    msg["tool_calls"] = calls
                out.append(msg)
                continue
            # user turn: tool results become role="tool" messages (they must come straight after the
            # assistant's tool calls); any text in the same turn follows as a user message
            texts = []
            for b in content:
                if b["type"] == "tool_result":
                    body = b["content"] if isinstance(b["content"], str) else json.dumps(b["content"])
                    out.append({"role": "tool", "tool_call_id": b["tool_use_id"],
                                "content": ("ERROR: " + body) if b.get("is_error") else body})
                elif b["type"] == "text":
                    texts.append(b["text"])
            if texts:
                out.append({"role": "user", "content": "\n\n".join(texts)})
        return out

    @staticmethod
    def to_tools(tools: list[dict]) -> list[dict]:
        return [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                                  "parameters": t["input_schema"]}} for t in tools]

    # ---------------------------------------------------------- from the vendor
    @classmethod
    def from_response(cls, out: dict) -> LLMResponse:
        if not out.get("choices"):
            raise RuntimeError(f"API error 200: no choices in response: {json.dumps(out)[:300]}")
        choice = out["choices"][0]
        msg = choice.get("message") or {}
        blocks: list[dict] = []
        if msg.get("content"):
            blocks.append({"type": "text", "text": msg["content"]})
        for call in msg.get("tool_calls") or []:
            fn = call.get("function", {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    raise ValueError
            except ValueError:
                # bad JSON from the model: pass it on so the tool returns an actionable input error
                args = {"_unparseable_arguments": fn.get("arguments")}
            blocks.append({"type": "tool_use", "id": call.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                           "name": fn.get("name", ""), "input": args})
        stop = cls.FINISH.get(choice.get("finish_reason"), choice.get("finish_reason") or "end_turn")
        if any(b["type"] == "tool_use" for b in blocks) and stop == "end_turn":
            stop = "tool_use"          # some vendors report "stop" even when they called tools
        u = out.get("usage") or {}
        return LLMResponse(blocks, stop, {"input_tokens": u.get("prompt_tokens", 0),
                                          "output_tokens": u.get("completion_tokens", 0)}, out)

    def create(self, *, system: str, tools: list[dict], messages: list[dict],
               max_tokens: int = 4096, tool_choice: dict | None = None) -> LLMResponse:
        body = {"model": self.model, "messages": self.to_messages(system, messages), self.token_param: max_tokens}
        if tools:
            body["tools"] = self.to_tools(tools)
            if tool_choice:
                body["tool_choice"] = {"none": "none", "auto": "auto", "any": "required"}.get(tool_choice.get("type"), "auto")
        headers = {}
        if self.api_key:
            headers = {"api-key": self.api_key} if self.auth == "api-key" else {"Authorization": f"Bearer {self.api_key}"}
        try:
            out = _post_json(self.url, headers, body, max_retries=self.max_retries, timeout=self.timeout)
        except RuntimeError as e:
            # Newer OpenAI models want max_completion_tokens; many other models only know max_tokens.
            # If the vendor rejects the one we sent, switch once and remember it for later calls.
            other = "max_tokens" if self.token_param == "max_completion_tokens" else "max_completion_tokens"
            msg = str(e)
            if not (msg.startswith("API error 400") and self.token_param in msg):
                raise
            body[other] = body.pop(self.token_param)
            self.token_param = other
            out = _post_json(self.url, headers, body, max_retries=self.max_retries, timeout=self.timeout)
        return self.from_response(out)


# ------------------------------------------------------------------ choosing a client
@dataclass
class LLMSettings:
    provider: str
    model: str | None
    key_env: str | None
    has_key: bool
    base_url: str | None
    api_version: str | None = None

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}" if self.provider != "anthropic" else str(self.model)

    def problem(self) -> str | None:
        """What is missing before a real model can be called, or None."""
        if self.key_env and not self.has_key:
            return f"{self.key_env} is not set (in the environment or .env)"
        if not self.base_url and self.provider == "azure":
            return ("LRISK_LLM_BASE_URL is not set: your Azure endpoint, e.g. "
                    "https://<resource>.openai.azure.com/openai/v1 (the portal's Target URI also works)")
        if not self.base_url and self.provider != "anthropic":
            return "LRISK_LLM_BASE_URL is not set (the vendor's OpenAI-compatible URL, ending in /v1)"
        if not self.model:
            if self.provider == "azure":
                return "no deployment chosen: set LRISK_MODEL to your deployment's name in Azure AI Foundry"
            return f"no model chosen for {self.provider}: set LRISK_MODEL (or pass --model) to one of its model names"
        return None


def llm_settings(provider: str | None = None, model: str | None = None) -> LLMSettings:
    provider = (provider or os.environ.get("LRISK_PROVIDER") or "anthropic").strip().lower()
    if provider not in PROVIDERS:
        raise RuntimeError(f"Unknown LRISK_PROVIDER '{provider}'. Choose one of: {', '.join(PROVIDERS)}.")
    p = PROVIDERS[provider]
    key_env = p.get("key_env")
    base_url = os.environ.get("LRISK_LLM_BASE_URL") or p.get("base_url")
    api_version = os.environ.get("LRISK_LLM_API_VERSION")
    model = model or os.environ.get("LRISK_MODEL") or p.get("default_model")
    if base_url and provider == "azure":
        base_url, url_version, url_deployment = normalise_azure_url(base_url)
        api_version = api_version or url_version
        model = model or url_deployment
    return LLMSettings(provider=provider, model=model, key_env=key_env,
                       has_key=bool(key_env and os.environ.get(key_env)), base_url=base_url, api_version=api_version)


def normalise_azure_url(url: str) -> tuple[str, str | None, str | None]:
    """Accept whatever the Azure portal shows and return (base URL, api-version, deployment):
    - https://<res>.openai.azure.com                     -> .../openai/v1 (the version-free v1 API)
    - https://<res>.services.ai.azure.com/openai/v1/     -> as is
    - .../openai/deployments/<dep>/chat/completions?api-version=X  (the "Target URI")
                                                         -> .../openai/deployments/<dep>, X, <dep>"""
    u = urllib.parse.urlsplit(url.strip())
    path = u.path.rstrip("/")
    if path.endswith("/chat/completions"):
        path = path[: -len("/chat/completions")]
    version = urllib.parse.parse_qs(u.query).get("api-version", [None])[0]
    deployment = None
    parts = path.split("/")
    if "deployments" in parts and parts.index("deployments") + 1 < len(parts):
        deployment = parts[parts.index("deployments") + 1]
    if path in ("", "/openai"):
        path = "/openai/v1"
    return urllib.parse.urlunsplit((u.scheme, u.netloc, path, "", "")), version, deployment


def make_llm(provider: str | None = None, model: str | None = None):
    """The client the settings ask for. Raises RuntimeError with what to set if something is missing."""
    s = llm_settings(provider, model)
    problem = s.problem()
    if problem:
        raise RuntimeError(f"Cannot call the model: {problem}.")
    if s.provider == "anthropic":
        return AnthropicHTTP(s.model)
    p = PROVIDERS[s.provider]
    return OpenAICompatHTTP(s.model, s.base_url, os.environ.get(s.key_env) if s.key_env else None,
                            provider=s.provider, token_param=p.get("token_param", "max_tokens"),
                            auth=p.get("auth", "bearer"), api_version=s.api_version)


def _out_of_credit(detail: str) -> bool:
    """Some vendors (OpenAI) report an empty account as 429, like a rate limit. Waiting cannot fix
    that, so it is not retried."""
    d = detail.lower()
    return any(m in d for m in ("insufficient_quota", "credit_balance", "no credits", "billing"))


def _out_of_credit(detail: str) -> bool:
    """Some vendors (OpenAI) report an empty account as 429, like a rate limit. Waiting cannot fix
    that, so it is not retried."""
    d = detail.lower()
    return any(m in d for m in ("insufficient_quota", "credit_balance", "no credits", "billing"))


def _retry_wait(attempt: int, retry_after: str | None = None) -> float:
    """Honour a numeric retry-after header; otherwise exponential backoff with jitter, capped at 60s.
    (retry-after may also be an HTTP date; we fall back to backoff rather than parse it.)"""
    if retry_after:
        try:
            return min(60.0, max(0.0, float(retry_after)))
        except ValueError:
            pass
    return min(60.0, 2 ** attempt + random.random())


class ScriptedLLM:
    """Offline stand-in for tests. Each script step is an LLMResponse or a callable(**call) -> LLMResponse.
    Every call's arguments are recorded in .calls so tests can assert on what the loop sent."""

    def __init__(self, script: list[LLMResponse | Callable[..., LLMResponse]]):
        self.script = list(script)
        self.calls: list[dict] = []

    def create(self, **call) -> LLMResponse:
        self.calls.append(json.loads(json.dumps(call)))  # deep copy snapshot
        if not self.script:
            raise RuntimeError("ScriptedLLM ran out of steps")
        step = self.script.pop(0)
        return step(**call) if callable(step) else step


def text(t: str) -> dict:
    return {"type": "text", "text": t}


def tool_use(id_: str, name: str, inp: dict) -> dict:
    return {"type": "tool_use", "id": id_, "name": name, "input": inp}
