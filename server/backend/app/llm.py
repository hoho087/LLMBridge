"""Client for the existing OpenAI-compatible inference API (already running on the home host).

Only two endpoints are used: GET /models and POST /chat/completions (streamed for answers,
non-streamed for the short planning calls of the retrieval loop).
Streaming responses are Server-Sent Events: lines of `data: {json}` ending with `data: [DONE]`.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import AsyncIterator

import httpx

from .config import Config


class LLMError(Exception):
    pass


@dataclass
class Delta:
    content: str = ""
    reasoning: str = ""
    usage: dict | None = None
    finish_reason: str | None = None


class LLMClient:
    def __init__(self, cfg: Config):
        self._cfg = cfg
        headers = {"Authorization": f"Bearer {cfg.llm_api_key}"} if cfg.llm_api_key else {}
        # No read timeout on the stream itself: long reasoning can pause for a while.
        self._http = httpx.AsyncClient(
            base_url=cfg.llm_base_url,
            headers=headers,
            timeout=httpx.Timeout(connect=10.0, read=600.0, write=30.0, pool=10.0),
        )
        self._models_cache: tuple[float, list[str]] = (0.0, [])

    async def close(self) -> None:
        await self._http.aclose()

    async def list_models(self) -> list[str]:
        cached_at, models = self._models_cache
        if models and time.monotonic() - cached_at < 30:
            return models
        try:
            resp = await self._http.get("/models", timeout=10.0)
            resp.raise_for_status()
            models = [m["id"] for m in resp.json().get("data", [])]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise LLMError(f"cannot list models: {exc}") from exc
        self._models_cache = (time.monotonic(), models)
        return models

    async def resolve_model(self, requested: str | None = None) -> str:
        if requested:
            return requested
        if self._cfg.llm_model:
            return self._cfg.llm_model
        models = await self.list_models()
        if not models:
            raise LLMError("the inference server reports no models")
        return models[0]

    async def complete(
        self,
        messages: list[dict],
        *,
        model: str,
        reasoning_effort: str | None = None,
        max_tokens: int = 512,
        timeout: float = 120.0,
    ) -> str:
        """One non-streaming completion; returns the answer text (thinking excluded)."""
        body: dict = {"model": model, "messages": messages, "stream": False,
                      "max_tokens": max_tokens, "temperature": 0}
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort
        try:
            resp = await self._http.post("/chat/completions", json=body, timeout=timeout)
        except httpx.HTTPError as exc:
            raise LLMError(f"inference API unreachable: {exc}") from exc
        if resp.status_code != 200:
            raise LLMError(f"inference API returned {resp.status_code}: {resp.text[:500]}")
        try:
            return resp.json()["choices"][0]["message"].get("content") or ""
        except (ValueError, KeyError, IndexError) as exc:
            raise LLMError(f"unexpected completion response: {exc}") from exc

    async def stream_chat(
        self,
        messages: list[dict],
        *,
        model: str,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[Delta]:
        body: dict = {
            "model": model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort

        async with self._http.stream("POST", "/chat/completions", json=body) as resp:
            if resp.status_code != 200:
                detail = (await resp.aread()).decode("utf-8", "replace")[:500]
                raise LLMError(f"inference API returned {resp.status_code}: {detail}")
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    return
                try:
                    event = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if "error" in event:
                    raise LLMError(str(event["error"]))
                delta = Delta(usage=event.get("usage"))
                for choice in event.get("choices") or []:
                    d = choice.get("delta") or {}
                    delta.content += d.get("content") or ""
                    # Servers differ in the field name for thinking tokens.
                    delta.reasoning += d.get("reasoning_content") or d.get("reasoning") or ""
                    delta.finish_reason = choice.get("finish_reason") or delta.finish_reason
                yield delta
