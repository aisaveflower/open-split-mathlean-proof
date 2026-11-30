"""A native DeepSeek model for Google ADK (`BaseLlm`).

ADK talks to Gemini natively and to everything else through LiteLLM.  LiteLLM
works, but it relays DeepSeek's `reasoning_content` back into the model turn,
where it is indistinguishable from answer text; this adapter keeps the reasoning
trace out of the transcript and reports it as ADK `thought` parts instead, so a
supervisor reading `event.content` sees only the agent's actual answer.

It also does one thing first-class that matters for a math factory: every call is
appended to a JSONL transcript when `DQ_TRACE=1`, giving an auditable record of
what each agent was told and what it claimed.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, AsyncGenerator, Iterable

import httpx

from google.adk.models.base_llm import BaseLlm, LlmCapabilities
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from openai import AsyncOpenAI

TRANSIENT = (408, 409, 429, 500, 502, 503, 504)


def _part_text(part: types.Part) -> str:
    if not part.text:
        return ""
    return part.text


def contents_to_messages(contents: Iterable[types.Content], system: str, include_thoughts: bool = False) -> list[dict]:
    """ADK Content list -> OpenAI chat messages."""
    msgs: list[dict] = []
    if system:
        msgs.append({"role": "system", "content": system})
    for content in contents:
        role = content.role or "user"
        parts = content.parts or []
        if role == "model":
            texts = [p.text for p in parts if p.text and not p.thought]
            thoughts = [p.text for p in parts if p.text and p.thought]
            calls = [p.function_call for p in parts if p.function_call]
            msg: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts)}
            if include_thoughts and thoughts:
                msg["reasoning_content"] = "\n".join(thoughts)
            if calls:
                msg["tool_calls"] = [
                    {"id": fc.id or f"call_{i}", "type": "function",
                     "function": {"name": fc.name, "arguments": json.dumps(fc.args or {})}}
                    for i, fc in enumerate(calls)
                ]
            if not msg["content"] and not calls:
                continue
            msgs.append(msg)
        else:
            texts = [p.text for p in parts if p.text]
            responses = [p.function_response for p in parts if p.function_response]
            if texts:
                msgs.append({"role": "user", "content": "\n".join(texts)})
            for fr in responses:
                payload = fr.response
                if not isinstance(payload, str):
                    payload = json.dumps(payload, ensure_ascii=False, default=str)
                msgs.append({"role": "tool", "tool_call_id": fr.id or "", "content": payload})
    return msgs


def tools_to_openai(tools_dict: dict[str, Any]) -> list[dict]:
    out: list[dict] = []
    for tool in (tools_dict or {}).values():
        try:
            decl = tool._get_declaration()
        except Exception:
            continue
        if decl is None:
            continue
        params = decl.parameters_json_schema or (decl.parameters.model_dump(exclude_none=True) if decl.parameters else None)
        if params is None:
            params = {"type": "object", "properties": {}}
        out.append({"type": "function", "function": {
            "name": decl.name,
            "description": decl.description or "",
            "parameters": params,
        }})
    return out


class DeepSeekModel(BaseLlm):
    api_base: str = "https://api.deepseek.com"
    api_key: str = ""
    effort: str = "high"
    max_tokens: int = 16000
    temperature: float = 0.3
    trace_path: str | None = None
    max_retries: int = 4
    timeout_s: float = 900.0
    _client: Any = None

    model_config = {"arbitrary_types_allowed": True}

    @property
    def capabilities(self) -> LlmCapabilities:
        return LlmCapabilities(output_schema_and_tools=False)

    def client(self) -> AsyncOpenAI:
        """One client per call: ADK runs each invocation on a fresh event loop in the
        benchmark harness, and a cached httpx client bound to a closed loop leaks
        `Event loop is closed` noise at shutdown.

        `trust_env=False`: on this Windows host httpx otherwise picks up a dead
        system proxy and every request dies with APIConnectionError, even though a
        direct TLS connection to api.deepseek.com works.
        """
        return AsyncOpenAI(
            base_url=self.api_base, api_key=self.api_key, timeout=self.timeout_s,
            max_retries=0,
            http_client=httpx.AsyncClient(trust_env=False, timeout=self.timeout_s),
        )

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False) -> AsyncGenerator[LlmResponse, None]:
        config = llm_request.config or types.GenerateContentConfig()
        system = config.system_instruction or ""
        if isinstance(system, types.Content):
            system = "\n".join(p.text or "" for p in (system.parts or []))
        messages = contents_to_messages(llm_request.contents, str(system))
        tools = tools_to_openai(llm_request.tools_dict)
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
        }
        if tools and not config.response_schema:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if self.effort:
            body["reasoning_effort"] = self.effort

        try:
            response = await self._call_with_retry(body)
        except Exception as exc:  # network/API failure: surface it as a model error, don't kill the run
            self._trace({"ts": time.time(), "model": self.model, "error": f"{type(exc).__name__}: {exc}"[:500]})
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text=(
                    "MODEL CALL FAILED: " + f"{type(exc).__name__}: {exc}"[:400] +
                    " -- do not retry the same tool call blindly; report the failure."))]),
                error_code="API_ERROR", error_message=str(exc)[:500],
            )
            return
        msg = response["choices"][0]["message"]
        parts: list[types.Part] = []
        reasoning = msg.get("reasoning_content") or ""
        if reasoning:
            parts.append(types.Part(text=reasoning, thought=True))
        text = msg.get("content") or ""
        if text:
            parts.append(types.Part(text=text))
        for call in msg.get("tool_calls") or []:
            fn = call.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {"__raw__": fn.get("arguments")}
            parts.append(types.Part(function_call=types.FunctionCall(
                id=call.get("id") or f"call_{len(parts)}", name=fn.get("name"), args=args)))

        usage = response.get("usage") or {}
        meta = types.GenerateContentResponseUsageMetadata(
            prompt_token_count=usage.get("prompt_tokens", 0),
            candidates_token_count=usage.get("completion_tokens", 0),
            total_token_count=usage.get("total_tokens", 0),
            thoughts_token_count=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or None,
        )
        self._trace({"ts": time.time(), "model": self.model, "messages": messages,
                     "tools": [t["function"]["name"] for t in tools], "usage": usage,
                     "tool_calls": [p.function_call.name for p in parts if p.function_call]})
        yield LlmResponse(
            content=types.Content(role="model", parts=parts),
            model_version=response.get("model", self.model),
            usage_metadata=meta,
        )

    async def _call_with_retry(self, body: dict) -> dict:
        last: Exception | None = None
        client = self.client()
        try:
            for attempt in range(self.max_retries + 1):
                try:
                    resp = await client.chat.completions.create(**body)
                    return resp.model_dump()
                except Exception as exc:  # openai.APIStatusError / APIConnectionError / ...
                    status = getattr(exc, "status_code", None)
                    last = exc
                    retryable = status is None or status in TRANSIENT
                    if not retryable or attempt == self.max_retries:
                        raise
                    await asyncio.sleep(min(2 ** attempt + 0.5, 20))
            raise last  # pragma: no cover
        finally:
            try:
                await client.close()
            except Exception:
                pass

    def _trace(self, record: dict) -> None:
        if not self.trace_path:
            return
        try:
            with open(self.trace_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass


def make_model(model: str, *, api_base: str, api_key: str, effort: str = "high",
               max_tokens: int = 16000, temperature: float = 0.3,
               trace_path: str | None = None) -> DeepSeekModel:
    return DeepSeekModel(model=model, api_base=api_base, api_key=api_key, effort=effort,
                         max_tokens=max_tokens, temperature=temperature, trace_path=trace_path)
