"""Client for an OpenAI-compatible chat endpoint (vLLM, or any local server exposing /v1/chat/completions).

The operator fixes base_url, model, timeout and the NAME of the environment variable holding the API key.
Nothing in a request — model output or task data — can change the address: the endpoint is computed once at
construction, redirects are refused, proxy environment variables are ignored, and the client has no method that
accepts a URL. Defaults are local and there is no telemetry.
"""
from __future__ import annotations

import os
import urllib.parse

import httpx


class ModelEndpointError(RuntimeError):
    pass


class OpenAICompatClient:
    def __init__(self, base_url: str, model: str, timeout_s: float = 60.0, api_key_env: str | None = None,
                 max_tokens: int = 1024, allow_remote: bool = False, transport: httpx.AsyncBaseTransport | None = None):
        u = urllib.parse.urlsplit(base_url)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError("base_url must be a plain http(s) URL without credentials, query or fragment")
        if not allow_remote and u.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("non-local model endpoint: set allow_remote = true explicitly in the operator config")
        self.endpoint = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.max_tokens = max_tokens
        key = os.environ.get(api_key_env, "") if api_key_env else ""
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        self._http = httpx.AsyncClient(timeout=timeout_s, follow_redirects=False, trust_env=False, headers=headers,
                                       transport=transport)   # transport: tests only (mock server)

    def __repr__(self) -> str:   # never print the key
        return f"OpenAICompatClient(endpoint={self.endpoint!r}, model={self.model!r})"

    async def chat(self, messages: list[dict], json_schema: dict | None = None) -> str:
        """json_schema: ask the server for structured output (OpenAI `response_format: json_schema`, supported by vLLM and
        other compatible servers) so the decoder can only produce allowed values. If the server rejects the field (HTTP 400),
        the request is retried once without it; the engine validates the answer either way."""
        payload = {"model": self.model, "messages": messages, "temperature": 0, "max_tokens": self.max_tokens, "stream": False}
        if json_schema is not None:
            payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "answer", "schema": json_schema, "strict": True}}
        r = await self._http.post(self.endpoint, json=payload)
        if json_schema is not None and r.status_code == 400:
            payload.pop("response_format", None)
            r = await self._http.post(self.endpoint, json=payload)
        if r.is_redirect or 300 <= r.status_code < 400:
            raise ModelEndpointError("redirect refused (the model endpoint is fixed by the operator)")
        if r.status_code != 200:
            raise ModelEndpointError(f"model endpoint returned HTTP {r.status_code}")
        try:
            data = r.json()
            return data["choices"][0]["message"]["content"] or ""
        except Exception as e:
            raise ModelEndpointError("unexpected response shape") from e

    async def aclose(self) -> None:
        await self._http.aclose()
