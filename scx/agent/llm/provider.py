"""Provider-neutral turns and a stateless Chat Completions transport."""

import asyncio
import http.client
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit


class ProviderError(RuntimeError):
    pass


@dataclass(frozen=True)
class Call:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class Turn:
    text: str = ""
    calls: tuple[Call, ...] = ()


class Provider(Protocol):
    async def complete(
        self, messages: list[dict], tools: list[dict], timeout: float
    ) -> Turn: ...


def strict_json(raw):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("Duplicate field")
        return dict(pairs)

    def invalid(_):
        raise ValueError("Non-finite number")

    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)


def decode_turn(raw):
    try:
        choice = strict_json(raw)["choices"][0]
        msg = choice["message"]
        reason = choice["finish_reason"]
        if (
            msg["role"] != "assistant"
            or reason not in ("stop", "tool_calls")
            or msg.get("refusal")
        ):
            raise ProviderError("Incomplete or refused model turn")
        calls = []
        for item in msg.get("tool_calls") or []:
            if item["type"] != "function":
                raise ProviderError("Only function calls are supported")
            fn = item["function"]
            calls.append(Call(item["id"], fn["name"], fn["arguments"]))
        if reason == "tool_calls" and not calls:
            raise ValueError
        return Turn(msg.get("content") or "", tuple(calls))
    except (
        ValueError,
        IndexError,
        KeyError,
        AttributeError,
        TypeError,
        RecursionError,
    ):
        raise ProviderError("Invalid chat response") from None


class ChatProvider:
    def __init__(self, base, model, *, key="", deepseek=False):
        endpoint = urlsplit(base)
        if (
            not endpoint.hostname
            or endpoint.username is not None
            or endpoint.query
            or endpoint.fragment
            or endpoint.scheme not in ("https", "http")
            or (
                endpoint.scheme == "http"
                and endpoint.hostname not in ("127.0.0.1", "localhost", "::1")
            )
        ):
            raise ValueError("Use HTTPS or a loopback HTTP model service")
        if not re.fullmatch(r"[a-zA-Z0-9._:/-]{1,150}", model):
            raise ValueError("Invalid model identifier")
        self.endpoint = endpoint
        self.model = model
        self._key = key
        self.deepseek = deepseek
        self.transport = []

    def _request(self, messages, tools, timeout):
        # No redirects, environment proxies, response-body logging or credential forwarding.
        base = self.endpoint
        transport = (
            http.client.HTTPSConnection
            if base.scheme == "https"
            else http.client.HTTPConnection
        )
        payload = {
            "messages": messages,
            "tools": tools,
            "model": self.model,
            "stream": False,
        }
        if self.deepseek:
            payload["thinking"] = {"type": "disabled"}
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = "Bearer " + self._key
        conn = transport(base.hostname, base.port, timeout=timeout)
        start = time.monotonic()
        record = {"round": len(self.transport) + 1}
        try:
            conn.request(
                "POST",
                base.path.rstrip("/") + "/chat/completions",
                json.dumps(payload, allow_nan=False).encode(),
                headers,
            )
            response = conn.getresponse()
            record["status"] = response.status
            if response.status != 200:
                raise ProviderError(f"Model service HTTP {response.status}")
            data = response.read(524289)
            if len(data) > 524288:
                raise ProviderError("Model response exceeds limit")
            turn = decode_turn(data)
            body = strict_json(data)
            usage = body.get("usage")
            if isinstance(usage, dict):
                record["usage"] = {
                    k: usage[k]
                    for k in (
                        "prompt_tokens",
                        "completion_tokens",
                        "total_tokens",
                        "prompt_cache_hit_tokens",
                    )
                    if type(usage.get(k)) is int
                }
            record["model_matches_request"] = body.get("model") == self.model
            record["response"] = "tool_calls" if turn.calls else "answer"
            return turn
        except (OSError, http.client.HTTPException, ValueError, UnicodeError):
            raise ProviderError("Model transport failed or timed out") from None
        finally:
            record["elapsed_ms"] = round((time.monotonic() - start) * 1000, 2)
            self.transport.append(record)
            conn.close()

    async def complete(self, messages, tools, timeout):
        return await asyncio.to_thread(self._request, messages, tools, timeout)


def configure(name, model, base):
    if name == "mock":
        if base or model:
            raise ValueError(
                "Select a real provider before setting --model or --base-url"
            )
        from .mock import MockProvider

        return MockProvider()
    if not model:
        raise ValueError("Choose a tool-capable model with --model")
    if name == "compatible":
        if not base:
            raise ValueError("Provide --base-url for a compatible server")
        return ChatProvider(base, model, key=os.getenv("EULERSCOPE_LLM_KEY", ""))
    if base:
        raise ValueError("Custom endpoints require --provider compatible")
    if name == "ollama":
        return ChatProvider("http://127.0.0.1:11434/v1", model)
    url, var = {
        "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
        "deepseek": ("https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    }[name]
    key = os.getenv(var, "")
    if not key.strip():
        raise ValueError("Missing " + var)
    return ChatProvider(url, model, key=key, deepseek=name == "deepseek")
