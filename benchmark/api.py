"""Standard-library HTTP clients. Credentials never enter logs or model tools."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path

from .paths import SECRETS, read_json, reject_secrets

BASES = {"openai": "https://api.openai.com/v1", "vercel": "https://ai-gateway.vercel.sh/v1",
         "openrouter": "https://openrouter.ai/api/v1"}


def credential(provider: str) -> str:
    if provider not in BASES:
        raise ValueError("Unsupported provider")
    auth = Path.home() / ".local/share/opencode/auth.json"
    data = read_json(auth) if auth.exists() else {}
    entry = data.get(provider, {})
    key = entry.get("key") or entry.get("apiKey")
    if not key and provider == "openai":
        codex = Path.home() / ".codex/auth.json"
        key = read_json(codex).get("OPENAI_API_KEY") if codex.exists() else None
    if not isinstance(key, str) or not key:
        raise ValueError("Missing API credential in authorized auth files")
    SECRETS.add(key)
    return key


class Client:
    def __init__(self, provider: str = "openai", timeout: int = 300):
        if provider not in BASES:
            raise ValueError("Unsupported provider")
        self.provider = provider
        self.timeout = timeout

    def post(self, endpoint: str, body: dict) -> dict:
        key = credential(self.provider)
        request = urllib.request.Request(BASES[self.provider] + endpoint,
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
