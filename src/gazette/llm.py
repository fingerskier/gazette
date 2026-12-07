"""Writer models: any OpenAI-compatible endpoint, or a provider signed in to Hermes Agent."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from typing import Protocol

import httpx

from . import credentials
from .config import LLMConfig


class LLMError(RuntimeError):
    pass


class ChatModel(Protocol):
    name: str

    def complete(self, system: str, user: str) -> str: ...


def from_config(cfg: LLMConfig | None, notes: list[str]) -> "ChatModel | None":
    """Build the configured model, or record why it is unavailable and return None."""
    if cfg is None:
        return None
    try:
        if cfg.backend == "hermes":
            return HermesModel(cfg)
        return OpenAICompatible(cfg)
    except (credentials.SecretError, LLMError) as exc:
        notes.append(f"LLM writer unavailable ({exc}); used extractive copy")
        return None


class OpenAICompatible:
    def __init__(self, cfg: LLMConfig, transport: httpx.BaseTransport | None = None):
        self.cfg = cfg
        self.name = cfg.model
        key = credentials.resolve(cfg.api_key) if cfg.api_key else "none"
        self.client = httpx.Client(
            base_url=(cfg.base_url or "").rstrip("/"),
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


# Runs inside Hermes's own interpreter: borrows its provider routing and stored credentials,
# reads one request as JSON on stdin and writes the reply as JSON on stdout.
_HERMES_BRIDGE = """
import json, os, sys
for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
    os.environ.pop(name, None)
sys.path.insert(0, ROOT)
sys._hermes_pin_default_home = True
import hermes_bootstrap  # noqa: F401
from hermes_constants import get_default_hermes_root
os.environ.setdefault("HERMES_HOME", str(get_default_hermes_root()))
req = json.load(sys.stdin)
try:
    from agent.auxiliary_client import call_llm
    resp = call_llm(provider=req["provider"], model=req["model"], messages=req["messages"],
                    temperature=req["temperature"], max_tokens=req["max_tokens"], timeout=req["timeout"])
    out = {"content": resp.choices[0].message.content, "model": getattr(resp, "model", None)}
except Exception as exc:
    out = {"error": f"{type(exc).__name__}: {exc}"}
json.dump(out, sys.stdout)
"""


def hermes_runtime(command: str = "hermes") -> tuple[list[str], str]:
    """Interpreter argv and checkout root of the installed Hermes Agent."""
    exe = shutil.which(command)
    if not exe:
        raise LLMError(f"`{command}` not found; install Hermes Agent or use the openai backend")
    try:
        out = subprocess.run([exe, "--print-runtime-command"], capture_output=True, text=True, timeout=30)
        argv = json.loads(out.stdout)
        root = re.search(r"sys\.path\.insert\(0, '([^']+)'\)", argv[-1])
    except (subprocess.SubprocessError, ValueError, IndexError, TypeError) as exc:
        raise LLMError(f"could not locate the Hermes runtime: {exc}") from exc
    if not root or argv[-2] != "-c":
        raise LLMError("unrecognized `hermes --print-runtime-command` output")
    return argv[:-2], root.group(1)


class HermesModel:
    """A provider already signed in to Hermes Agent (Claude, ChatGPT/Codex, Grok, ...)."""

    def __init__(self, cfg: LLMConfig, runtime: tuple[list[str], str] | None = None,
                 run=subprocess.run):
        self.cfg = cfg
        self.name = f"{cfg.provider}/{cfg.model}"
        self.argv, root = runtime or hermes_runtime()
        self.code = f"ROOT = {root!r}\n" + _HERMES_BRIDGE
        self.run = run

    def complete(self, system: str, user: str) -> str:
        request = {
            "provider": self.cfg.provider, "model": self.cfg.model, "temperature": 0.3,
            "max_tokens": self.cfg.max_tokens, "timeout": self.cfg.timeout,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        try:
            proc = self.run(self.argv + ["-c", self.code], input=json.dumps(request),
                            capture_output=True, text=True, timeout=self.cfg.timeout + 60)
        except subprocess.TimeoutExpired as exc:
            raise LLMError(f"{self.name} timed out") from exc
        try:
            reply = json.loads(proc.stdout)
        except ValueError as exc:
            tail = (proc.stderr or proc.stdout).strip()[-300:]
            raise LLMError(f"Hermes bridge failed (exit {proc.returncode}): {tail}") from exc
        if "error" in reply:
            raise LLMError(f"{self.name}: {reply['error'][:300]}")
        content = reply.get("content")
        if not isinstance(content, str):
            raise LLMError(f"{self.name} returned no text")
        return content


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
