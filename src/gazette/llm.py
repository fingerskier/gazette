"""Minimal OpenAI-compatible chat client (hermes proxy, Ollama, vLLM, hosted APIs)."""

from __future__ import annotations

import json
import re
from typing import Protocol

import httpx

from . import credentials
from .config import LLMConfig


class LLMError(RuntimeError):
    pass


class ChatModel(Protocol):
    name: str

    def complete(self, system: str, user: str) -> str: ...


def from_config(cfg: LLMConfig | None, notes: list[str]) -> "OpenAICompatible | None":
    """Build the configured model, or record why it is unavailable and return None."""
    if cfg is None:
        return None
    try:
        return OpenAICompatible(cfg)
    except credentials.SecretError as exc:
        notes.append(f"LLM writer unavailable ({exc}); used extractive copy")
        return None


class OpenAICompatible:
    def __init__(self, cfg: LLMConfig, transport: httpx.BaseTransport | None = None):
        self.cfg = cfg
        self.name = cfg.model
        key = credentials.resolve(cfg.api_key) if cfg.api_key else "none"
        self.client = httpx.Client(
            base_url=cfg.base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {key}"},
            timeout=cfg.timeout,
            transport=transport,
        )

    def complete(self, system: str, user: str) -> str:
        resp = self.client.post("/chat/completions", json={
            "model": self.cfg.model,
            "temperature": 0.3,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        })
        if resp.status_code >= 400:
            raise LLMError(f"{resp.status_code} from {self.cfg.base_url}: {resp.text[:300]}")
        try:
            return resp.json()["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError) as exc:
            raise LLMError(f"unexpected response shape: {resp.text[:300]}") from exc


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def parse_json(text: str) -> dict:
    """Pull the JSON object out of a model reply (tolerates fences and preamble)."""
    stripped = _FENCE.sub("", text.strip())
    start, end = stripped.find("{"), stripped.rfind("}")
    if start < 0 or end <= start:
        raise LLMError("model reply contained no JSON object")
    try:
        return json.loads(stripped[start : end + 1])
    except json.JSONDecodeError as exc:
        raise LLMError(f"model reply was not valid JSON: {exc}") from exc
