"""OpenAI chat-completions compatible provider using only urllib."""

from __future__ import annotations

import ipaddress
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from ..config import ProviderConfig
from ..errors import ConfigurationError, ProviderError
from ..models import Message, ModelRequest, ModelResponse, ToolCall, Usage


class OpenAICompatibleProvider:
    """Adapter for NVIDIA NIM and other compatible chat-completions endpoints."""

    def __init__(self, config: ProviderConfig):
        self.config = config
        if not config.base_url:
            raise ConfigurationError(
                "Set provider.base_url in .efficientagent/config.toml or EFFICIENTAGENT_BASE_URL"
            )
        if not config.model:
            raise ConfigurationError(
                "Set provider.model in .efficientagent/config.toml or EFFICIENTAGENT_MODEL"
            )
        parsed = urllib.parse.urlparse(config.base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ConfigurationError(
                "provider.base_url must be an absolute http(s) URL"
            )
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ConfigurationError(
                "provider.base_url must not embed credentials, query parameters, or fragments"
            )
        if config.api_key() and parsed.scheme != "https":
            host = (parsed.hostname or "").lower()
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = host == "localhost"
            if not loopback:
                raise ConfigurationError(
                    "API keys require HTTPS except for a local loopback endpoint"
                )
        self.endpoint = self._endpoint(config.base_url)

    @staticmethod
    def _endpoint(base_url: str) -> str:
        base = base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    @staticmethod
    def _message_to_wire(message: Message) -> dict[str, Any]:
        item: dict[str, Any] = {"role": message.role}
        if message.content is not None:
            item["content"] = message.content
        if message.name is not None:
            item["name"] = message.name
        if message.tool_call_id is not None:
            item["tool_call_id"] = message.tool_call_id
        if message.tool_calls:
            item["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(
                            dict(call.arguments),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    },
                }
                for call in message.tool_calls
            ]
        return item

    def _payload(self, request: ModelRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [
                self._message_to_wire(message) for message in request.messages
            ],
            "temperature": request.temperature,
        }
        token_limit = request.max_output_tokens or self.config.max_output_tokens
        payload["max_tokens"] = token_limit
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": dict(tool.parameters),
                    },
                }
                for tool in request.tools
            ]
            payload["tool_choice"] = "auto"
        return payload

    def complete(self, request: ModelRequest) -> ModelResponse:
        body = json.dumps(self._payload(request), ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        key = self.config.api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        attempts = self.config.max_retries + 1
        last_error: Exception | None = None

        for attempt in range(attempts):
            http_request = urllib.request.Request(
                self.endpoint, data=body, headers=headers, method="POST"
            )
            try:
                with urllib.request.urlopen(
                    http_request, timeout=self.config.timeout_seconds
                ) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                return self._parse_response(payload)
            except urllib.error.HTTPError as exc:
                # Do not include response bodies: gateways sometimes echo request metadata.
                status = exc.code
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                last_error = ProviderError(f"Provider returned HTTP {status}")
                retryable = status == 429 or 500 <= status < 600
                if not retryable or attempt + 1 >= attempts:
                    raise last_error from None
                delay = self._retry_delay(attempt, retry_after)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = ProviderError(
                    f"Provider connection failed ({exc.__class__.__name__})"
                )
                if attempt + 1 >= attempts:
                    raise last_error from None
                delay = self._retry_delay(attempt, None)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ProviderError("Provider returned invalid JSON") from exc
            if delay:
                time.sleep(delay)
        raise last_error or ProviderError("Provider request failed")

    def _retry_delay(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(max(float(retry_after), 0.0), 30.0)
            except ValueError:
                pass
        return min(self.config.retry_base_seconds * (2**attempt), 8.0)

    @staticmethod
    def _parse_response(payload: Any) -> ModelResponse:
        if not isinstance(payload, dict):
            raise ProviderError("Provider returned an unexpected response shape")
        choices = payload.get("choices")
        if (
            not isinstance(choices, list)
            or not choices
            or not isinstance(choices[0], dict)
        ):
            raise ProviderError("Provider response contained no choices")
        message = choices[0].get("message") or {}
        if not isinstance(message, dict):
            raise ProviderError("Provider response contained an invalid message")
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            # Some compatible providers return structured text blocks; retain text only.
            if isinstance(content, list):
                content = "".join(
                    str(part.get("text", ""))
                    for part in content
                    if isinstance(part, dict)
                )
            else:
                content = str(content)

        parsed_calls: list[ToolCall] = []
        raw_calls = message.get("tool_calls") or []
        if not isinstance(raw_calls, list):
            raise ProviderError("Provider returned invalid tool calls")
        for index, raw in enumerate(raw_calls):
            if not isinstance(raw, dict):
                continue
            function = raw.get("function") or {}
            if not isinstance(function, dict):
                continue
            name = function.get("name")
            raw_args = function.get("arguments", "{}")
            try:
                arguments = (
                    json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                )
            except json.JSONDecodeError as exc:
                raise ProviderError(
                    f"Provider returned invalid arguments for tool call {index + 1}"
                ) from exc
            if not isinstance(name, str) or not isinstance(arguments, dict):
                raise ProviderError(
                    f"Provider returned an invalid tool call at index {index}"
                )
            call_id = raw.get("id")
            parsed_calls.append(
                ToolCall(
                    id=str(call_id or f"call_{index}"), name=name, arguments=arguments
                )
            )

        raw_usage = payload.get("usage") or {}
        if not isinstance(raw_usage, dict):
            raw_usage = {}
        input_tokens = int(raw_usage.get("prompt_tokens", 0) or 0)
        output_tokens = int(raw_usage.get("completion_tokens", 0) or 0)
        total_tokens = int(
            raw_usage.get("total_tokens", input_tokens + output_tokens) or 0
        )
        usage = Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
        )
        finish_reason = choices[0].get("finish_reason")
        return ModelResponse(
            content=content,
            tool_calls=tuple(parsed_calls),
            usage=usage,
            finish_reason=str(finish_reason) if finish_reason is not None else None,
        )
