"""Minimal OpenAI-compatible chat client (stdlib only).

Any OpenAI-compatible /chat/completions endpoint works; the endpoint, key and model are
environment variables, so switching provider is configuration and not code:

    LLM_BASE_URL   LLM_API_KEY   LLM_MODEL   [LLM_FALLBACK_MODELS]

`OPENAI_BASE_URL` / `OPENAI_API_KEY` / `AGENT_MODEL` are accepted as aliases so an existing
environment keeps working unchanged.

Two provider behaviours are handled here rather than in the loop: strict rate limits (the
client paces its own requests) and reasoning models that spend the token budget on hidden
`reasoning_content` and return `content: null` (thinking is turned off by default).
"""

from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.request

from contract import log


class LLMError(RuntimeError):
    pass


class LLMTimeout(LLMError):
    pass


DEFAULT_BASE = "https://integrate.api.nvidia.com/v1"
DEFAULT_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"

#: Absolute time of the last request, for client-side pacing against a per-minute limit.
_last_request = 0.0


def is_quota_error(detail: str) -> bool:
    """True when a 429 means 'out of quota', which no short retry can fix."""
    d = (detail or "").lower()
    return any(
        marker in d
        for marker in ("per-day", "per day", "daily limit", "free-models-per-day", "quota exceeded")
    )


def _env(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


def config() -> dict:
    key = _env("LLM_API_KEY", "NVIDIA_API_KEY", "OPENAI_API_KEY")
    if not key:
        raise LLMError(
            "No API key. Set LLM_API_KEY (see .env.example). This is a credential problem, "
            "not a data problem."
        )
    base = _env("LLM_BASE_URL", "OPENAI_BASE_URL", default=DEFAULT_BASE).rstrip("/")
    model = _env("LLM_MODEL", "AGENT_MODEL", default=DEFAULT_MODEL)
    fallbacks = _env("LLM_FALLBACK_MODELS")
    return {
        "key": key,
        "base": base,
        "models": [model] + [m.strip() for m in fallbacks.split(",") if m.strip()],
        "temperature": float(os.environ.get("AGENT_TEMPERATURE", "0")),
        "timeout": float(os.environ.get("LLM_TIMEOUT_S", "60")),
        # Deliberate client-side pacing: 40 requests/minute is 1.5 s, and a burst of parallel
        # questions would otherwise trip the provider's limiter and look like an outage.
        "min_interval": float(os.environ.get("LLM_MIN_INTERVAL_S", "0")),
        # Reasoning models return hidden reasoning tokens; on a fixed max_tokens budget that
        # truncates the visible answer, so it is off unless asked for.
        "thinking": os.environ.get("LLM_ENABLE_THINKING", "0").lower() in ("1", "true", "yes"),
    }


def _provider_extras(cfg: dict) -> dict:
    """Body fields a specific provider needs, kept out of the portable payload."""
    extras: dict = {}
    if "nvidia.com" in cfg["base"]:
        # NVIDIA NIM: thinking is a chat-template flag, and its budget is separate from
        # max_tokens only when the flag is on.
        extras["chat_template_kwargs"] = {"enable_thinking": cfg["thinking"]}
    return extras


def _pace(cfg: dict) -> None:
    global _last_request
    gap = cfg["min_interval"]
    if gap <= 0:
        return
    wait = _last_request + gap - time.time()
    if wait > 0:
        time.sleep(wait)
    _last_request = time.time()


def _post(cfg: dict, model: str, payload: dict, timeout: float) -> dict:
    body = dict(payload, model=model, **_provider_extras(cfg))
    headers = {
        "Authorization": f"Bearer {cfg['key']}",
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(
        f"{cfg['base']}/chat/completions",
        data=json.dumps(body).encode(),
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=max(5.0, timeout)) as r:
        return json.loads(r.read().decode())


def chat(messages: list[dict], tools: list[dict], deadline: float) -> dict:
    """One completion. Tries each configured model, retrying on 429/5xx.

    `deadline` is an absolute time.time() value; the call fails fast rather than running past it.
    Returns the assistant message dict, with a "_model" key recording which model answered.
    """
    cfg = config()
    last_error = "no attempt made"
    attempt = 0
    daily_exhausted: set[str] = set()

    while time.time() < deadline:
        candidates = [m for m in cfg["models"] if m not in daily_exhausted]
        if not candidates:
            raise LLMError(
                "Every configured model is out of quota: " + "; ".join(
                    f"{m} ({last_error[:120]})" for m in cfg["models"]
                )
            )
        model = candidates[attempt % len(candidates)]
        attempt += 1
        remaining = deadline - time.time()
        if remaining < 3:
            break
        payload = {
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": cfg["temperature"],
            "max_tokens": int(os.environ.get("AGENT_MAX_TOKENS", "1400")),
        }
        try:
            _pace(cfg)
            resp = _post(cfg, model, payload, min(cfg["timeout"], remaining))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode()[:300]
            except Exception:
                pass
            last_error = f"HTTP {e.code} from {model}: {detail}"
            log(f"[llm] {last_error}")
            if e.code in (401, 403):
                raise LLMError(f"Authentication failed for {model}. Check LLM_API_KEY. {detail[:200]}")
            if e.code == 404:
                continue  # unknown/retired model id: no point retrying it
            if e.code == 429 and is_quota_error(detail):
                # A daily cap will not clear inside one question's budget; drop the model.
                daily_exhausted.add(model)
                log(f"[llm] {model} is out of quota; excluding it")
                continue
            # A per-minute limit does clear: back off and retry, honouring Retry-After.
            retry_after = e.headers.get("Retry-After") if e.headers else None
            if retry_after and retry_after.isdigit():
                sleep = min(float(retry_after), max(0.0, deadline - time.time()))
            else:
                sleep = min(2 ** min(attempt, 4), 8) * (0.5 + random.random())
            time.sleep(max(0.0, min(sleep, deadline - time.time())))
            continue
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_error = f"network error from {model}: {e}"
            log(f"[llm] {last_error}")
            time.sleep(min(2, max(0.0, deadline - time.time())))
            continue
        except json.JSONDecodeError as e:
            last_error = f"malformed JSON from {model}: {e}"
            continue

        if not isinstance(resp, dict):
            last_error = "response was not a JSON object"
            continue
        if "error" in resp and not resp.get("choices"):
            last_error = f"provider error: {str(resp['error'])[:200]}"
            log(f"[llm] {last_error}")
            time.sleep(1.0)
            continue
        choices = resp.get("choices") or []
        if not choices:
            last_error = "no choices in response"
            continue
        msg = choices[0].get("message") or {}
        finish = choices[0].get("finish_reason")
        if finish == "length" and not msg.get("tool_calls") and not (msg.get("content") or "").strip():
            # The whole budget went to hidden reasoning: that is a truncation, not an answer.
            last_error = "token budget exhausted by reasoning before any visible output"
            log(f"[llm] {model}: {last_error} (set LLM_ENABLE_THINKING=0 or raise AGENT_MAX_TOKENS)")
            continue
        msg["_model"] = resp.get("model", model)
        return msg

    raise LLMTimeout(
        f"The language model did not produce an answer before the time limit "
        f"(last problem: {last_error})."
    )
