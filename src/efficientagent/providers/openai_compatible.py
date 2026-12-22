"""OpenAI chat-completions compatible provider using only urllib."""

from __future__ import annotations

import datetime
import email.utils
import ipaddress
import json
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from ..config import ProviderConfig
from ..errors import ConfigurationError, ProviderError
from ..models import Message, ModelRequest, ModelResponse, ToolCall, Usage

_MAX_PROVIDER_RESPONSE_BYTES = 16_000_000
_MAX_RETRY_AFTER_SECONDS = 120.0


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
        endpoint = urllib.parse.urlsplit(self.endpoint)
        self.scheduler_key = (
            f"openai-compatible:{endpoint.scheme}://{endpoint.netloc}{endpoint.path}"
            f"#{config.model}"
        )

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

    @staticmethod
    def _parse_retry_after(value: str | None) -> float | None:
        if not value:
            return None
        try:
            seconds = float(value.strip())
            if seconds >= 0:
                return min(seconds, 3600.0)
        except (ValueError, OverflowError):
            pass
        try:
            parsed = email.utils.parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.UTC)
            seconds = parsed.timestamp() - time.time()
            if seconds >= 0:
                return min(seconds, 3600.0)
        except (TypeError, ValueError, OverflowError):
            pass
        return None

    @staticmethod
    def _parse_reset(value: str | None) -> float | None:
        if not value:
            return None
        raw = value.strip().lower()
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(ms|s|m|h)?", raw)
        if match:
            number = float(match.group(1))
            unit = match.group(2) or "s"
            multiplier = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}[unit]
            return min(max(0.0, number * multiplier), 3600.0)
        return OpenAICompatibleProvider._parse_retry_after(value)

    @staticmethod
    def _response_metadata(headers: Any, retry_count: int) -> dict[str, Any]:
        metadata: dict[str, Any] = {"retry_count": retry_count}
        if headers is None:
            return metadata
        for header, key in (
            ("x-ratelimit-limit-requests", "rate_limit_limit_requests"),
            ("x-ratelimit-remaining-requests", "rate_limit_remaining_requests"),
            ("x-ratelimit-limit-tokens", "rate_limit_limit_tokens"),
            ("x-ratelimit-remaining-tokens", "rate_limit_remaining_tokens"),
        ):
            try:
                value = headers.get(header)
                parsed = float(value) if value is not None else None
            except (TypeError, ValueError, OverflowError):
                parsed = None
            if parsed is not None and 0 <= parsed <= 1_000_000_000:
                metadata[key] = parsed
        reset = OpenAICompatibleProvider._parse_reset(
            headers.get("x-ratelimit-reset-requests") or headers.get("retry-after")
        )
        if reset is not None:
            metadata["rate_limit_reset_seconds"] = reset
        request_id = headers.get("x-request-id") or headers.get("request-id")
        if (
            isinstance(request_id, str)
            and len(request_id) <= 128
            and "\n" not in request_id
        ):
            metadata["request_id"] = request_id
        return metadata

    def complete(self, request: ModelRequest) -> ModelResponse:
        return self._complete(request, retry_observer=None)

    def complete_with_observer(
        self,
        request: ModelRequest,
        retry_observer: Any,
    ) -> ModelResponse:
        """Scheduler extension point for immediate 429/overload feedback."""
        return self._complete(request, retry_observer=retry_observer)

    def _complete(self, request: ModelRequest, retry_observer: Any) -> ModelResponse:
        body = json.dumps(self._payload(request), ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        key = self.config.api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        attempts = self.config.max_retries + 1
        last_error: ProviderError | None = None

        for attempt in range(attempts):
            http_request = urllib.request.Request(
                self.endpoint, data=body, headers=headers, method="POST"
            )
            try:
                with urllib.request.urlopen(
                    http_request, timeout=self.config.timeout_seconds
                ) as response:
                    raw = response.read(_MAX_PROVIDER_RESPONSE_BYTES + 1)
                    if len(raw) > _MAX_PROVIDER_RESPONSE_BYTES:
                        raise ProviderError("Provider response exceeded its size limit")
                    metadata = self._response_metadata(response.headers, attempt)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    raise ProviderError("Provider returned invalid JSON") from exc
                return self._parse_response(payload, provider_metadata=metadata)
            except urllib.error.HTTPError as exc:
                # Do not include response bodies: gateways sometimes echo request metadata.
                status = exc.code
                retry_after_header = (
                    exc.headers.get("Retry-After") if exc.headers else None
                )
                retry_after = self._parse_retry_after(retry_after_header)
                retryable = status == 429 or 500 <= status < 600
                last_error = ProviderError(
                    f"Provider returned HTTP {status}",
                    status_code=status,
                    retry_after_seconds=retry_after,
                    retry_count=attempt,
                    retryable=retryable,
                )
                try:
                    exc.close()
                except OSError:
                    pass
                if not retryable or attempt + 1 >= attempts:
                    raise last_error from None
                if retry_after is not None and retry_after > _MAX_RETRY_AFTER_SECONDS:
                    raise last_error from None
                delay = self._retry_delay(attempt, retry_after)
                if callable(retry_observer):
                    retry_observer(status, retry_after)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = ProviderError(
                    f"Provider connection failed ({exc.__class__.__name__})",
                    retry_count=attempt,
                    retryable=True,
                )
                if attempt + 1 >= attempts:
                    raise last_error from None
                delay = self._retry_delay(attempt, None)
                if callable(retry_observer):
                    retry_observer(None, None)
            if delay:
                time.sleep(delay)
        raise last_error or ProviderError("Provider request failed")

    def _retry_delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            jitter = random.uniform(0.0, min(0.25, max(0.01, retry_after * 0.1)))
            return min(retry_after + jitter, _MAX_RETRY_AFTER_SECONDS)
        cap = min(self.config.retry_base_seconds * (2**attempt), 8.0)
        return random.uniform(0.0, cap) if cap > 0 else 0.0

    @staticmethod
    def _parse_response(
        payload: Any, *, provider_metadata: dict[str, Any] | None = None
    ) -> ModelResponse:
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
        try:
            input_tokens = int(raw_usage.get("prompt_tokens", 0) or 0)
            output_tokens = int(raw_usage.get("completion_tokens", 0) or 0)
            total_tokens = int(
                raw_usage.get("total_tokens", input_tokens + output_tokens)
                or input_tokens + output_tokens
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise ProviderError("Provider returned invalid usage metadata") from exc
        if min(input_tokens, output_tokens, total_tokens) < 0:
            raise ProviderError("Provider returned negative token usage")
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
            provider_metadata=provider_metadata or {},
        )
