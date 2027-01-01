"""Provider-agnostic LLM wrapper with automatic fallback across several backends.

Each agent gets an ordered list of backends (see config.backends_for). A call tries them in order:
  - rate limit (429) / overloaded  -> backend skipped for RATE_LIMIT_COOLDOWN_SEC, try next
  - invalid / expired key (401/403) -> backend disabled until the app restarts, try next
  - timeout / server error / bad JSON -> try next
Only if every backend fails does the call raise LLMError (and the pipeline fails safe).
"""
from __future__ import annotations

import json
import re
import time

import config


class LLMError(RuntimeError):
    pass


def extract_json(text: str) -> dict:
    """Pull the first JSON object out of a model reply (handles ```json fences and chatter)."""
    if not text:
        raise ValueError("empty response")
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if fence:
        text = fence.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object found")
    return json.loads(text[start:end + 1])


def _status(e: Exception) -> int | None:
    code = getattr(e, "status_code", None)
    if code is None and getattr(e, "response", None) is not None:
        code = getattr(e.response, "status_code", None)
    return code


class Backend:
    # shared across agents so a rate-limited key is skipped everywhere
    _cooldown_until: dict[str, float] = {}
    _disabled: dict[str, str] = {}

    def __init__(self, cfg: dict):
        self.name, self.provider, self.model = cfg["name"], cfg["provider"], cfg["model"]
        self.key = f"{self.name}:{self.model}"
        self.reasoning_effort = cfg.get("reasoning_effort")
        self.json_mode = cfg.get("json_mode", True)
        if self.provider == "anthropic":
            import anthropic
            self.client = anthropic.Anthropic(api_key=cfg.get("api_key"), max_retries=1, timeout=90)
        elif self.provider == "openai":
            from openai import OpenAI
            self.client = OpenAI(api_key=cfg.get("api_key") or "not-needed", base_url=cfg.get("base_url"),
                                 max_retries=1, timeout=90)
        else:
            raise ValueError(f"Unknown provider '{self.provider}' for {self.name} (use 'anthropic' or 'openai')")

    def available(self) -> bool:
        return self.key not in Backend._disabled and time.time() >= Backend._cooldown_until.get(self.key, 0)

    def mark_failure(self, e: Exception) -> None:
        code = _status(e)
        if code in (401, 403):
            Backend._disabled[self.key] = f"auth error {code}"
        elif code in (429, 529) or "rate" in str(e).lower() or "quota" in str(e).lower():
            Backend._cooldown_until[self.key] = time.time() + config.RATE_LIMIT_COOLDOWN_SEC

    def chat(self, system: str, user: str, max_tokens: int, want_json: bool = False) -> str:
        if self.provider == "anthropic":
            resp = self.client.messages.create(model=self.model, system=system, max_tokens=max_tokens,
                                               messages=[{"role": "user", "content": user}])
            return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        while True:
            extra = {}
            if self.reasoning_effort:
                extra["reasoning_effort"] = self.reasoning_effort
            if want_json and self.json_mode:
                extra["response_format"] = {"type": "json_object"}
            try:
                resp = self.client.chat.completions.create(
                    model=self.model, max_tokens=max_tokens,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": user}], **extra)
                return resp.choices[0].message.content or ""
            except Exception as e:
                # Provider rejected an optional speed setting -> switch it off for this backend and retry
                msg = str(e).lower()
                if _status(e) == 400 and "reasoning" in msg and self.reasoning_effort:
                    print(f"[llm] {self.key} doesn't accept reasoning_effort={self.reasoning_effort}; disabling it")
                    self.reasoning_effort = None
                elif _status(e) == 400 and ("response_format" in msg or "json" in msg) and want_json and self.json_mode:
                    print(f"[llm] {self.key} doesn't support JSON mode; disabling it")
                    self.json_mode = False
                else:
                    raise


class LLM:
    def __init__(self, backends: list[dict]):
        self.backends = [Backend(b) for b in backends]
        self.last_used: str | None = None   # recorded in each case for auditing

    def _try_all(self, fn):
        errors = []
        candidates = [b for b in self.backends if b.available()] or self.backends  # all cooling? try anyway
        for b in candidates:
            try:
                result = fn(b)
                self.last_used = b.key
                return result
            except Exception as e:
                b.mark_failure(e)
                errors.append(f"{b.key}: {type(e).__name__}: {str(e)[:200]}")
                print(f"[llm] {b.key} failed, trying next backend -> {errors[-1]}")
        raise LLMError("All LLM backends failed: " + " | ".join(errors))

    def chat(self, system: str, user: str, max_tokens: int = 2000) -> str:
        return self._try_all(lambda b: b.chat(system, user, max_tokens))

    def chat_json(self, system: str, user: str, max_tokens: int = 2000) -> dict:
        def attempt(b: Backend) -> dict:
            raw = b.chat(system, user, max_tokens, want_json=True)
            try:
                return extract_json(raw)
            except (ValueError, json.JSONDecodeError):
                raw = b.chat(system, user + "\n\nYour previous reply was not valid JSON. "
                                            "Reply with ONLY one valid JSON object.", max_tokens, want_json=True)
                return extract_json(raw)   # if still bad, raises -> next backend
        return self._try_all(attempt)
