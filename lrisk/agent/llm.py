"""LLM clients. Deliberately no SDK: one HTTPS POST to the Messages API, so you see the wire format.

LLMResponse.content is the raw list of content blocks ({"type": "text"|"tool_use", ...}),
exactly what you append back into the conversation as the assistant turn.
"""
from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
RETRYABLE = {429, 500, 502, 503, 504, 529}


@dataclass
class LLMResponse:
    content: list[dict]
    stop_reason: str
    usage: dict = field(default_factory=dict)
    raw: dict | None = None


class AnthropicHTTP:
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
        data = json.dumps(body).encode()
        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(API_URL, data=data, method="POST", headers={
                "x-api-key": self.api_key,
                "anthropic-version": API_VERSION,
                "content-type": "application/json",
            })
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    out = json.loads(r.read())
                return LLMResponse(out["content"], out["stop_reason"], out.get("usage", {}), out)
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")
                if e.code in RETRYABLE and attempt < self.max_retries:
                    retry_after = e.headers.get("retry-after")
                    # exponential backoff with jitter; honour retry-after when given
                    wait = float(retry_after) if retry_after else min(60, 2 ** attempt + random.random())
                    time.sleep(wait)
                    continue
                raise RuntimeError(f"API error {e.code}: {detail}") from e
            except urllib.error.URLError:
                if attempt < self.max_retries:
                    time.sleep(min(60, 2 ** attempt + random.random()))
                    continue
                raise
        raise RuntimeError("unreachable")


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
