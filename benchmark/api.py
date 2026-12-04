"""Standard-library HTTP clients. Credentials never enter logs or model tools."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from .paths import SECRETS, read_json, reject_secrets

BASES = {"openai": "https://api.openai.com/v1", "vercel": "https://ai-gateway.vercel.sh/v1",
         "openrouter": "https://openrouter.ai/api/v1"}
PROVIDERS = (*BASES, "openai-compatible")
ENV_KEYS = {
    "openai": ("OPENAI_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "vercel": ("VERCEL_AI_GATEWAY_API_KEY", "AI_GATEWAY_API_KEY"),
    "openai-compatible": ("OPENAI_COMPAT_API_KEY", "OPENAI_API_KEY"),
}
ENV_BASES = {
    "openai": ("OPENAI_BASE_URL",),
    "openrouter": ("OPENROUTER_BASE_URL",),
    "vercel": ("VERCEL_AI_GATEWAY_BASE_URL",),
    "openai-compatible": ("OPENAI_COMPAT_BASE_URL", "OPENAI_BASE_URL"),
}


def resolve_base_url(provider: str, base_url: str | None = None) -> str:
    if provider not in PROVIDERS:
        raise ValueError("Unsupported provider")
    url = (base_url or "").strip()
    if not url:
        for env_name in ENV_BASES[provider]:
            val = os.environ.get(env_name, "").strip()
            if val:
                url = val
                break
    if not url:
        url = BASES.get(provider, "")
    url = url.rstrip("/")
    if not url:
        raise ValueError("Missing base_url for openai-compatible provider; pass --base-url or set OPENAI_BASE_URL")
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("base_url must start with http:// or https://")
    return url


def credential(provider: str) -> str:
    if provider not in PROVIDERS:
        raise ValueError("Unsupported provider")
    key = None
    for env_name in ENV_KEYS[provider]:
        val = os.environ.get(env_name, "").strip()
        if val:
            key = val
            break
    if not key:
        auth = Path.home() / ".local/share/opencode/auth.json"
        data = read_json(auth) if auth.exists() else {}
        entry = data.get(provider, {})
        key = entry.get("key") or entry.get("apiKey")
    if not key and provider in ("openai", "openai-compatible"):
        codex = Path.home() / ".codex/auth.json"
        key = read_json(codex).get("OPENAI_API_KEY") if codex.exists() else None
    if not isinstance(key, str) or not key:
        env_hint = "/".join(ENV_KEYS[provider])
        raise ValueError(f"Missing API credential: set {env_hint} or configure auth.json")
    SECRETS.add(key)
    return key


class Client:
    def __init__(self, provider: str = "openai", timeout: int = 300, base_url: str | None = None):
        if provider not in PROVIDERS:
            raise ValueError("Unsupported provider")
        self.provider = provider
        self.timeout = timeout
        self.base_url = resolve_base_url(provider, base_url)

    def post(self, endpoint: str, body: dict) -> dict:
        key = credential(self.provider)
        request = urllib.request.Request(self.base_url + endpoint,
                                        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        for attempt in range(4):  # initial attempt + three retries
            retryable = True
            code = "network"
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    result = json.load(response)
                reject_secrets(json.dumps(result, ensure_ascii=False))
                return result
            except urllib.error.HTTPError as exc:
                code = str(exc.code)
                retryable = exc.code in (408, 409, 429) or exc.code >= 500
                exc.close()  # Never log HTTP bodies, headers, or request repr.
            except (urllib.error.URLError, TimeoutError, OSError):
                pass
            if not retryable or attempt == 3:
                raise RuntimeError(f"Provider request failed ({code}); response details suppressed") from None
            time.sleep(2 ** attempt)
        raise RuntimeError("Unreachable retry state")

    def turn(self, model: str, messages: list[dict], *, effort: str | None = None,
             max_output_tokens: int = 6000, tools: list[dict] | None = None) -> dict:
        """Return normalized {text, calls, history, usage}, replayable on all providers."""
        if model.rsplit("/", 1)[-1] == "gpt-6-luna":
            effort, max_output_tokens = "none", max(800, max_output_tokens)
        if self.provider == "openai":
            body = {"model": model, "input": messages, "max_output_tokens": max_output_tokens,
                    "store": False}
            if effort is not None:
                body["reasoning"] = {"effort": effort}
            # Replayed reasoning items need encrypted state when store=False.
            body["include"] = ["reasoning.encrypted_content"]
            if tools:
                body["tools"] = tools
            result = self.post("/responses", body)
            output = result.get("output", [])
            text = "\n".join(p.get("text", "") for item in output if item.get("type") == "message"
                             for p in item.get("content", []) if p.get("type") in ("text", "output_text"))
            calls = [{"id": x["call_id"], "name": x["name"], "arguments": x.get("arguments", "{}")} for x in output if x.get("type") == "function_call"]
            history = [x for x in output if x.get("type") in ("message", "function_call", "reasoning")]
            if result.get("status") == "incomplete":
                raise ValueError("Incomplete model output; increase token budget")
        else:
            body = {"model": model, "messages": messages, "max_tokens": max_output_tokens}
            if effort is not None:
                if self.provider == "openrouter":
                    body["reasoning"] = {"effort": effort}
                else:
                    body["reasoning_effort"] = effort
            if tools:
                body["tools"] = [{"type": "function", "function": {k: v for k, v in t.items() if k != "type"}} for t in tools]
            result = self.post("/chat/completions", body)
            choice = result["choices"][0]
            if choice.get("finish_reason") in ("length", "content_filter"):
                raise ValueError("Incomplete model output")
            message = choice["message"]
            text = message.get("content") or ""
            calls = [{"id": x["id"], **x["function"]} for x in message.get("tool_calls", [])]
            history = [message]
        if not text.strip() and not calls:
            raise ValueError("Empty model response")
        return {"text": text.strip(), "calls": calls, "history": history, "usage": result.get("usage", {})}

    def complete(self, model: str, system: str, user: str, *, effort: str | None = None,
                 max_output_tokens: int = 6000) -> str:
        return self.turn(model, [{"role": "system", "content": system}, {"role": "user", "content": user}],
                         effort=effort, max_output_tokens=max_output_tokens)["text"]

    def tool_result(self, call: dict, output: str) -> dict:
        if self.provider == "openai":
            return {"type": "function_call_output", "call_id": call["id"], "output": output}
        return {"role": "tool", "tool_call_id": call["id"], "content": output}


def extract_json(text: str) -> dict:
    decoder = json.JSONDecoder()
    for i, char in enumerate(text):
        if char == "{":
            try:
                result, _ = decoder.raw_decode(text[i:])
                if isinstance(result, dict):
                    return result
            except json.JSONDecodeError:
                continue
    raise ValueError("No JSON object in judge output")
