"""Public-web search adapters and a DNS-pinned, bounded HTTP client."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Protocol

from .errors import ToolExecutionError

_DEFAULT_MIME_TYPES = (
    "text/*",
    "application/json",
    "application/xml",
    "application/xhtml+xml",
    "application/*+json",
    "application/*+xml",
)
SAFE_RESPONSE_MIME_TYPES = _DEFAULT_MIME_TYPES
_ALLOWED_REQUEST_CONTENT_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "text/xml",
        "text/plain",
        "application/x-www-form-urlencoded",
    }
)
SAFE_REQUEST_CONTENT_TYPES = tuple(sorted(_ALLOWED_REQUEST_CONTENT_TYPES))
_SENSITIVE_QUERY_NAMES = frozenset(
    {
        "accesskey",
        "accesskeyid",
        "accesstoken",
        "apikey",
        "auth",
        "authorization",
        "authorizationcode",
        "authcode",
        "clientsecret",
        "code",
        "credential",
        "credentials",
        "jwt",
        "key",
        "password",
        "passwd",
        "secret",
        "sessionid",
        "sig",
        "signature",
        "token",
    }
)
_SENSITIVE_QUERY_SUFFIXES = (
    "accesskey",
    "accesskeyid",
    "accesstoken",
    "apikey",
    "auth",
    "authorization",
    "clientsecret",
    "credential",
    "credentials",
    "password",
    "passwd",
    "secret",
    "sessionid",
    "sig",
    "signature",
    "token",
)
_FORBIDDEN_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home",
    ".lan",
    ".test",
    ".invalid",
    ".example",
    ".onion",
    ".arpa",
)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "proxy-authorization",
        "api-key",
        "api-token",
        "x-access-token",
        "x-api-key",
        "x-api-token",
        "x-auth-token",
        "x-client-secret",
        "x-secret",
        "x-secret-key",
        "x-subscription-token",
        "x-token",
    }
)
_SENSITIVE_HEADER_FRAGMENTS = (
    "accesskey",
    "accesstoken",
    "apikey",
    "auth",
    "authorization",
    "cookie",
    "credential",
    "password",
    "passwd",
    "secret",
    "sessionid",
    "sessiontoken",
    "signature",
    "token",
)
_FORBIDDEN_REQUEST_HEADERS = frozenset(
    {
        "connection",
        "content-encoding",
        "content-length",
        "host",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_MIME_TYPE_RE = re.compile(r"^[!#$%&'+.^_`|~0-9A-Za-z-]+/[!#$%&'+.^_`|~0-9A-Za-z-]+$")


def _is_sensitive_header_name(name: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", name.lower())
    return name.lower() in _SENSITIVE_HEADERS or any(
        fragment in normalized for fragment in _SENSITIVE_HEADER_FRAGMENTS
    )


@dataclass(frozen=True)
class _ParsedURL:
    scheme: str
    host: str
    port: int
    authority: str
    target: str
    normalized: str

    @property
    def origin(self) -> tuple[str, str, int]:
        return (self.scheme, self.host, self.port)


@dataclass(frozen=True)
class HttpFetchResponse:
    status: int
    reason: str
    headers: Mapping[str, str]
    content_type: str
    body: bytes
    final_url: str
    redirects: tuple[str, ...] = ()
    truncated: bool = False
    cached: bool = False
    redirect_location: str | None = None


@dataclass(frozen=True)
class WebSearchResult:
    title: str
    url: str
    snippet: str


class WebSearchProvider(Protocol):
    """Adapter contract for pluggable public search services."""

    def search(
        self, query: str, max_results: int, timeout_seconds: float
    ) -> Sequence[WebSearchResult]: ...


class _TransientHttpError(ToolExecutionError):
    """A connection failure eligible for a bounded idempotent GET retry."""


def _is_sensitive_query_name(name: str) -> bool:
    decoded_name = name
    for _ in range(5):
        further_decoded = urllib.parse.unquote_plus(decoded_name)
        if further_decoded == decoded_name:
            break
        decoded_name = further_decoded
    normalized_name = re.sub(r"[^a-z0-9]", "", decoded_name.lower())
    return normalized_name in _SENSITIVE_QUERY_NAMES or any(
        normalized_name.endswith(suffix) for suffix in _SENSITIVE_QUERY_SUFFIXES
    )


def sensitive_query_parameters(url: str) -> tuple[str, ...]:
    """Return credential-like query names after bounded URL decoding."""
    if not isinstance(url, str) or len(url) > 4096:
        return ()
    try:
        parsed = urllib.parse.urlsplit(url)
        fields = urllib.parse.parse_qsl(
            parsed.query.replace(";", "&"), keep_blank_values=True, max_num_fields=100
        )
    except (ValueError, UnicodeError):
        return ()
    return tuple(
        name[:128] for name, _value in fields if _is_sensitive_query_name(name)
    )


def redact_url_for_display(url: str) -> str:
    """Remove URL userinfo/fragments and mask credential-like query values."""
    if not isinstance(url, str) or len(url) > 4096:
        return "(URL unavailable)"
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return "(URL unavailable)"
        host = parsed.hostname
        host_display = f"[{host}]" if ":" in host else host
        port = parsed.port
        default_port = 443 if parsed.scheme.lower() == "https" else 80
        authority = (
            host_display
            if port is None or port == default_port
            else f"{host_display}:{port}"
        )
        fields = urllib.parse.parse_qsl(
            parsed.query.replace(";", "&"),
            keep_blank_values=True,
            max_num_fields=100,
        )
        safe_fields = [
            (name, "[redacted]" if _is_sensitive_query_name(name) else value)
            for name, value in fields
        ]
        query = urllib.parse.urlencode(safe_fields, doseq=True)
        return urllib.parse.urlunsplit(
            (parsed.scheme.lower(), authority, parsed.path, query, "")
        )[:4096]
    except (ValueError, UnicodeError):
        return "(URL unavailable)"


def _normalize_http_url(url: str, *, reject_sensitive_query: bool = True) -> _ParsedURL:
    if not isinstance(url, str) or not url or len(url) > 4096:
        raise ToolExecutionError("URL must be a non-empty string up to 4096 characters")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in url) or "\\" in url:
        raise ToolExecutionError(
            "URL contains a forbidden control or backslash character"
        )
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            raise ToolExecutionError("only HTTP and HTTPS URLs are supported")
        if parsed.username is not None or parsed.password is not None:
            raise ToolExecutionError("credentials embedded in URLs are blocked")
        raw_host = parsed.hostname
        if not raw_host or "%" in raw_host:
            raise ToolExecutionError(
                "URL must contain a valid host without a zone identifier"
            )
        port = parsed.port
    except ValueError as exc:
        raise ToolExecutionError("URL is malformed") from exc

    try:
        host = raw_host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise ToolExecutionError("URL host is not valid IDNA") from exc
    if not host:
        raise ToolExecutionError("URL host is empty")

    try:
        ip_address = ipaddress.ip_address(host)
        if ip_address.version == 6 and ip_address.ipv4_mapped is not None:
            ip_address = ip_address.ipv4_mapped
        host = str(ip_address)
        is_ip_address = True
    except ValueError:
        is_ip_address = False
    if not is_ip_address:
        if "." not in host or len(host) > 253:
            raise ToolExecutionError("single-label and oversized hostnames are blocked")
        if host == "localhost" or host.endswith(_FORBIDDEN_HOST_SUFFIXES):
            raise ToolExecutionError("local and special-use hostnames are blocked")
        for label in host.split("."):
            if (
                not label
                or len(label) > 63
                or label.startswith("-")
                or label.endswith("-")
                or not re.fullmatch(r"[a-z0-9-]+", label)
            ):
                raise ToolExecutionError("URL host is not a valid DNS name")

    try:
        urllib.parse.parse_qsl(
            parsed.query.replace(";", "&"), keep_blank_values=True, max_num_fields=100
        )
    except ValueError as exc:
        raise ToolExecutionError("URL query has too many parameters") from exc
    if reject_sensitive_query and sensitive_query_parameters(url):
        raise ToolExecutionError(
            "URLs with credential-like query parameter names are blocked"
        )

    default_port = 443 if scheme == "https" else 80
    port = default_port if port is None else port
    if not 1 <= port <= 65535:
        raise ToolExecutionError("URL port is outside the valid range")
    host_authority = f"[{host}]" if ":" in host else host
    authority = host_authority if port == default_port else f"{host_authority}:{port}"
    try:
        path = urllib.parse.quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = urllib.parse.quote(parsed.query, safe="/?%:@!$&'()*+,;=-._~")
    except UnicodeError as exc:
        raise ToolExecutionError("URL path or query contains invalid Unicode") from exc
    target = path + (f"?{query}" if query else "")
    normalized = urllib.parse.urlunsplit((scheme, authority, path, query, ""))
    return _ParsedURL(scheme, host, port, authority, target, normalized)


def _response_mime_type(value: str | None) -> str:
    if not value:
        return ""
    mime_type = value.split(";", 1)[0].strip().lower()
    return mime_type if _MIME_TYPE_RE.fullmatch(mime_type) else ""


def _matches_mime_type(mime_type: str, accepted: Sequence[str]) -> bool:
    for pattern in accepted:
        if pattern == "text/*" and mime_type.startswith("text/"):
            return True
        if (
            pattern == "application/*+json"
            and mime_type.startswith("application/")
            and mime_type.endswith("+json")
        ):
            return True
        if (
            pattern == "application/*+xml"
            and mime_type.startswith("application/")
            and mime_type.endswith("+xml")
        ):
            return True
        if pattern == mime_type:
            return True
    return False


def _normalize_mime_allowlist(values: Sequence[str] | None) -> tuple[str, ...]:
    if values is None:
        return _DEFAULT_MIME_TYPES
    if not values or len(values) > 20:
        raise ToolExecutionError(
            "accept_mime_types must contain between 1 and 20 values"
        )
    normalized: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise ToolExecutionError("accept_mime_types entries must be strings")
        mime = value.split(";", 1)[0].strip().lower()
        if mime not in _DEFAULT_MIME_TYPES:
            raise ToolExecutionError(
                f"MIME type {mime!r} is not in the safe text allowlist"
            )
        if mime not in normalized:
            normalized.append(mime)
    return tuple(normalized)


def _normalize_request_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    if headers is None:
        return result
    if not isinstance(headers, Mapping) or len(headers) > 20:
        raise ToolExecutionError(
            "HTTP headers must be a mapping with at most 20 entries"
        )
    total_bytes = 0
    for name, value in headers.items():
        if (
            not isinstance(name, str)
            or not _HEADER_NAME_RE.fullmatch(name)
            or name.lower() in _FORBIDDEN_REQUEST_HEADERS
        ):
            raise ToolExecutionError(
                "HTTP request contains an invalid or restricted header"
            )
        if (
            not isinstance(value, str)
            or len(value) > 4096
            or "\r" in value
            or "\n" in value
        ):
            raise ToolExecutionError(
                "HTTP header values must be bounded single-line strings"
            )
        if any(
            (ord(char) < 0x20 and char != "\t") or ord(char) > 0x7E for char in value
        ):
            raise ToolExecutionError(
                "HTTP header value contains unsupported characters"
            )
        total_bytes += len(name) + len(value)
        if total_bytes > 16_384:
            raise ToolExecutionError("HTTP request headers exceed 16384 bytes")
        lowered = name.lower()
        if lowered in result:
            raise ToolExecutionError("HTTP request contains duplicate header names")
        if lowered == "content-type":
            mime_type = value.split(";", 1)[0].strip().lower()
            if mime_type not in _ALLOWED_REQUEST_CONTENT_TYPES or ";" in value:
                raise ToolExecutionError("HTTP request Content-Type is not allowed")
        result[lowered] = value
    return result


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, address: str, port: int, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._connect_address = address

    def connect(self) -> None:
        if self._tunnel_host:
            raise OSError("HTTP proxy tunnels are disabled")
        self.sock = socket.create_connection(
            (self._connect_address, self.port), self.timeout
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        host: str,
        address: str,
        port: int,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._connect_address = address

    def connect(self) -> None:
        if self._tunnel_host:
            raise OSError("HTTP proxy tunnels are disabled")
        raw_socket = socket.create_connection(
            (self._connect_address, self.port), self.timeout
        )
        try:
            self.sock = self._context.wrap_socket(raw_socket, server_hostname=self.host)
        except BaseException:
            raw_socket.close()
            raise


class SafeHttpClient:
    """Direct HTTP client with DNS pinning, public-IP checks, bounded reads and manual redirects."""

    def __init__(
        self,
        *,
        allowed_ports: Sequence[int] = (80, 443),
        allow_loopback_for_tests: bool = False,
    ) -> None:
        if not isinstance(allow_loopback_for_tests, bool):
            raise TypeError("allow_loopback_for_tests must be a boolean")
        ports = tuple(allowed_ports)
        if not ports or any(
            not isinstance(port, int)
            or isinstance(port, bool)
            or not 1 <= port <= 65535
            for port in ports
        ):
            raise ValueError("allowed_ports must contain valid TCP port numbers")
        self._allowed_ports = frozenset(ports)
        self._allow_loopback_for_tests = allow_loopback_for_tests
        self._ssl_context = ssl.create_default_context()
        self._cache_lock = threading.RLock()
        self._cache: dict[str, tuple[float, HttpFetchResponse]] = {}
        self._max_cache_entries = 32
        self._max_cache_body_bytes = 500_000

    def validate_url(self, url: str, *, allow_sensitive_query: bool = False) -> str:
        """Validate URL syntax, port, and literal IPs without resolving DNS.

        Credential-like query names are rejected by default. Browser requests may
        opt into validation-only handling so the browser approval layer can gate the
        exact request while masking its values from approval details.
        """
        if not isinstance(allow_sensitive_query, bool):
            raise TypeError("allow_sensitive_query must be a boolean")
        parsed = _normalize_http_url(
            url, reject_sensitive_query=not allow_sensitive_query
        )
        if parsed.port not in self._allowed_ports:
            raise ToolExecutionError("destination TCP port is not allowed")
        try:
            address = ipaddress.ip_address(parsed.host)
        except ValueError:
            address = None
        if address is not None:
            if address.version == 6 and address.ipv4_mapped is not None:
                address = address.ipv4_mapped
            if address.is_loopback and self._allow_loopback_for_tests:
                pass
            elif (
                not address.is_global
                or address.is_multicast
                or address.is_unspecified
                or address.is_reserved
            ):
                raise ToolExecutionError(
                    "destination is a non-public or reserved IP address"
                )
        return parsed.normalized

    def _resolve_public_addresses(self, host: str, port: int) -> tuple[str, ...]:
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            try:
                records = socket.getaddrinfo(
                    host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
                )
            except OSError as exc:
                raise _TransientHttpError(
                    "destination host could not be resolved"
                ) from exc
            if len(records) > 32:
                raise ToolExecutionError("DNS returned too many destination addresses")
            candidates = []
            for record in records:
                try:
                    candidates.append(
                        ipaddress.ip_address(record[4][0].split("%", 1)[0])
                    )
                except ValueError:
                    raise ToolExecutionError("DNS returned an invalid IP address")
        else:
            candidates = [literal]

        addresses: list[str] = []
        for address in candidates:
            if address.version == 6 and address.ipv4_mapped is not None:
                address = address.ipv4_mapped
            if address.is_loopback and self._allow_loopback_for_tests:
                pass
            elif not address.is_global:
                raise ToolExecutionError(
                    "destination resolves to a non-public IP address"
                )
            if address.is_multicast or address.is_unspecified or address.is_reserved:
                raise ToolExecutionError(
                    "destination resolves to a reserved IP address"
                )
            value = str(address)
            if value not in addresses:
                addresses.append(value)
        if not addresses:
            raise _TransientHttpError("destination host has no usable IP address")
        return tuple(addresses)

    @staticmethod
    def _cache_key(
        url: str,
        method: str,
        headers: Mapping[str, str],
        max_bytes: int,
        mime_types: Sequence[str],
    ) -> str:
        header_digest = json.dumps(
            sorted((name.lower(), value) for name, value in headers.items()),
            ensure_ascii=True,
            separators=(",", ":"),
        )
        material = json.dumps(
            [url, method, max_bytes, list(mime_types), header_digest],
            ensure_ascii=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _cache_get(self, key: str) -> HttpFetchResponse | None:
        now = time.monotonic()
        with self._cache_lock:
            cached = self._cache.get(key)
            if cached is None:
                return None
            expires_at, response = cached
            if expires_at <= now:
                self._cache.pop(key, None)
                return None
            return replace(response, cached=True)

    def _cache_put(self, key: str, response: HttpFetchResponse, ttl: int) -> None:
        if len(response.body) > self._max_cache_body_bytes:
            return
        cache_control_items = response.headers.get("cache-control", "").split(",")
        cache_control = {
            item.split("=", 1)[0].strip().lower() for item in cache_control_items
        }
        if cache_control & {"no-store", "no-cache", "private"}:
            return
        if "*" in {
            item.strip() for item in response.headers.get("vary", "").split(",")
        }:
            return
        if "set-cookie" in response.headers:
            return
        for item in cache_control_items:
            directive, separator, value = item.partition("=")
            if separator and directive.strip().lower() == "max-age":
                try:
                    ttl = min(ttl, max(0, int(value.strip().strip('"'))))
                except ValueError:
                    return
        if ttl <= 0:
            return
        with self._cache_lock:
            now = time.monotonic()
            expired = [
                name for name, (expiry, _value) in self._cache.items() if expiry <= now
            ]
            for name in expired:
                self._cache.pop(name, None)
            if len(self._cache) >= self._max_cache_entries:
                oldest = min(self._cache, key=lambda name: self._cache[name][0])
                self._cache.pop(oldest, None)
            self._cache[key] = (now + ttl, replace(response, cached=False))

    @staticmethod
    def _read_bounded_response(
        response: http.client.HTTPResponse,
        connection: http.client.HTTPConnection,
        max_bytes: int,
        deadline: float,
    ) -> bytes:
        payload = bytearray()
        while len(payload) <= max_bytes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("HTTP request deadline exceeded")
            if connection.sock is not None:
                connection.sock.settimeout(remaining)
            chunk = response.read1(min(16_384, max_bytes + 1 - len(payload)))
            if not chunk:
                if time.monotonic() >= deadline:
                    raise TimeoutError("HTTP request deadline exceeded")
                break
            payload.extend(chunk)
        return bytes(payload)

    def _request_once(
        self,
        parsed: _ParsedURL,
        method: str,
        body: bytes | None,
        headers: Mapping[str, str],
        max_bytes: int,
        deadline: float,
        mime_types: Sequence[str],
    ) -> HttpFetchResponse:
        addresses = self._resolve_public_addresses(parsed.host, parsed.port)
        last_error: OSError | http.client.HTTPException | None = None
        for address in addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _TransientHttpError("HTTP request deadline exceeded")
            connection: http.client.HTTPConnection
            if parsed.scheme == "https":
                connection = _PinnedHTTPSConnection(
                    parsed.host,
                    address,
                    parsed.port,
                    remaining,
                    self._ssl_context,
                )
            else:
                connection = _PinnedHTTPConnection(
                    parsed.host, address, parsed.port, remaining
                )
            request_headers = dict(headers)
            request_headers["host"] = parsed.authority
            request_headers["accept-encoding"] = "identity"
            abort_timer: threading.Timer | None = None
            try:
                connection.connect()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("HTTP request deadline exceeded")
                if connection.sock is not None:
                    connection.sock.settimeout(remaining)

                transport_socket = connection.sock

                def abort_transport(sock: socket.socket | None) -> None:
                    if sock is None:
                        return
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    try:
                        sock.close()
                    except OSError:
                        pass

                abort_timer = threading.Timer(
                    remaining, abort_transport, args=(transport_socket,)
                )
                abort_timer.daemon = True
                abort_timer.start()
                connection.request(
                    method, parsed.target, body=body, headers=request_headers
                )
                response = connection.getresponse()
                raw_headers = response.getheaders()
                response_header_values: dict[str, str] = {}
                critical_headers = {
                    "cache-control",
                    "content-encoding",
                    "content-length",
                    "content-type",
                    "location",
                    "set-cookie",
                    "transfer-encoding",
                    "vary",
                }
                header_bytes = 0
                for name, value in raw_headers:
                    lowered_name = name.lower()
                    header_bytes += len(name) + len(value)
                    if header_bytes > 32_768:
                        raise ToolExecutionError(
                            "HTTP response headers exceed 32768 bytes"
                        )
                    if (
                        lowered_name in critical_headers
                        and lowered_name in response_header_values
                    ):
                        raise ToolExecutionError(
                            "HTTP response contains duplicate security-sensitive headers"
                        )
                    response_header_values[lowered_name] = value
                if (
                    "content-length" in response_header_values
                    and "transfer-encoding" in response_header_values
                ):
                    raise ToolExecutionError(
                        "HTTP response has conflicting body-framing headers"
                    )
                response_headers = MappingProxyType(response_header_values)
                content_type = _response_mime_type(response_headers.get("content-type"))
                location = response_headers.get("location")
                if response.status in _REDIRECT_STATUSES and location:
                    return HttpFetchResponse(
                        status=response.status,
                        reason=response.reason or "",
                        headers=response_headers,
                        content_type=content_type,
                        body=b"",
                        final_url=parsed.normalized,
                        redirect_location=location,
                    )
                if response.status in _RETRY_STATUSES:
                    safe_reason = " ".join((response.reason or "").split())[:160]
                    return HttpFetchResponse(
                        status=response.status,
                        reason=safe_reason,
                        headers=response_headers,
                        content_type=content_type,
                        body=b"",
                        final_url=parsed.normalized,
                    )
                if response.status in {204, 304}:
                    safe_reason = " ".join((response.reason or "").split())[:160]
                    return HttpFetchResponse(
                        status=response.status,
                        reason=safe_reason,
                        headers=response_headers,
                        content_type=content_type or "text/plain",
                        body=b"",
                        final_url=parsed.normalized,
                    )
                if not _matches_mime_type(content_type, mime_types):
                    raise ToolExecutionError(
                        f"HTTP response MIME type {content_type or '(missing)'} is not allowed"
                    )
                encoding = response_headers.get("content-encoding", "identity").lower()
                if encoding not in {"", "identity"}:
                    raise ToolExecutionError("compressed HTTP responses are blocked")
                transfer_encoding = response_headers.get(
                    "transfer-encoding", ""
                ).lower()
                if transfer_encoding not in {"", "chunked"}:
                    raise ToolExecutionError("unsupported HTTP transfer encoding")
                declared_length = response_headers.get("content-length")
                declared_size: int | None = None
                declared_too_large = False
                if declared_length is not None:
                    try:
                        declared_size = int(declared_length)
                    except ValueError as exc:
                        raise ToolExecutionError(
                            "HTTP Content-Length is invalid"
                        ) from exc
                    if declared_size < 0:
                        raise ToolExecutionError("HTTP Content-Length is invalid")
                    declared_too_large = declared_size > max_bytes
                payload = self._read_bounded_response(
                    response, connection, max_bytes, deadline
                )
                if (
                    declared_size is not None
                    and not declared_too_large
                    and len(payload) < declared_size
                ):
                    raise http.client.IncompleteRead(
                        payload, declared_size - len(payload)
                    )
                truncated = len(payload) > max_bytes or declared_too_large
                payload = payload[:max_bytes]
                safe_reason = " ".join((response.reason or "").split())[:160]
                return HttpFetchResponse(
                    status=response.status,
                    reason=safe_reason,
                    headers=response_headers,
                    content_type=content_type or "text/plain",
                    body=payload,
                    final_url=parsed.normalized,
                    truncated=truncated,
                )
            except ToolExecutionError:
                raise
            except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
                last_error = exc
            finally:
                if abort_timer is not None:
                    abort_timer.cancel()
                    if abort_timer.is_alive():
                        abort_timer.join(timeout=0.1)
                connection.close()
        error_name = last_error.__class__.__name__ if last_error else "ConnectionError"
        raise _TransientHttpError(
            f"HTTP connection failed ({error_name})"
        ) from last_error

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int = 100_000,
        timeout_seconds: float = 10.0,
        max_redirects: int = 3,
        retries: int = 1,
        allowed_mime_types: Sequence[str] | None = None,
        cache_ttl_seconds: int = 0,
        on_cross_origin_redirect: Callable[[str, str, str, int], None] | None = None,
    ) -> HttpFetchResponse:
        method = method.upper() if isinstance(method, str) else ""
        if method not in {"GET", "POST"}:
            raise ToolExecutionError("HTTP method must be GET or POST")
        request_headers = _normalize_request_headers(headers)
        if method == "GET" and body is not None:
            raise ToolExecutionError("GET requests may not include a body")
        if method == "POST":
            if not isinstance(body, bytes) or len(body) > 1_000_000:
                raise ToolExecutionError("POST body must be bytes up to 1000000 bytes")
            if "content-type" not in request_headers:
                raise ToolExecutionError(
                    "POST requests require an allowed Content-Type"
                )
            if retries:
                raise ToolExecutionError(
                    "automatic retries are supported only for GET requests"
                )
        if (
            not isinstance(max_bytes, int)
            or isinstance(max_bytes, bool)
            or not 1 <= max_bytes <= 1_000_000
        ):
            raise ToolExecutionError("max_bytes must be between 1 and 1000000")
        if (
            not isinstance(timeout_seconds, (int, float))
            or isinstance(timeout_seconds, bool)
            or not 0.1 <= float(timeout_seconds) <= 30
        ):
            raise ToolExecutionError("timeout_seconds must be between 0.1 and 30")
        if (
            not isinstance(max_redirects, int)
            or isinstance(max_redirects, bool)
            or not 0 <= max_redirects <= 5
        ):
            raise ToolExecutionError("max_redirects must be between 0 and 5")
        if (
            not isinstance(retries, int)
            or isinstance(retries, bool)
            or not 0 <= retries <= 2
        ):
            raise ToolExecutionError("retries must be between 0 and 2")
        if (
            not isinstance(cache_ttl_seconds, int)
            or isinstance(cache_ttl_seconds, bool)
            or not 0 <= cache_ttl_seconds <= 3600
        ):
            raise ToolExecutionError("cache_ttl_seconds must be between 0 and 3600")
        if method != "GET" and cache_ttl_seconds:
            raise ToolExecutionError("only GET requests may be cached")
        parsed = _normalize_http_url(self.validate_url(url))
        mime_types = _normalize_mime_allowlist(allowed_mime_types)
        cacheable = (
            method == "GET"
            and cache_ttl_seconds > 0
            and not any(_is_sensitive_header_name(name) for name in request_headers)
        )
        key = (
            self._cache_key(
                parsed.normalized,
                method,
                request_headers,
                max_bytes,
                mime_types,
            )
            if cacheable
            else None
        )
        if key is not None:
            cached = self._cache_get(key)
            if cached is not None:
                return cached

        deadline = [time.monotonic() + float(timeout_seconds)]
        last_transient: _TransientHttpError | None = None
        for attempt in range(retries + 1):
            try:
                response = self._request_redirects(
                    parsed,
                    method,
                    body,
                    request_headers,
                    max_bytes,
                    deadline,
                    max_redirects,
                    mime_types,
                    on_cross_origin_redirect,
                )
                delay = min(0.25 * (2**attempt), 1.0)
                if (
                    response.status in _RETRY_STATUSES
                    and attempt < retries
                    and time.monotonic() + delay < deadline[0]
                ):
                    time.sleep(delay)
                    continue
                if (
                    key is not None
                    and not response.redirects
                    and 200 <= response.status < 300
                    and not response.truncated
                ):
                    self._cache_put(key, response, cache_ttl_seconds)
                return response
            except _TransientHttpError as exc:
                last_transient = exc
                delay = min(0.25 * (2**attempt), 1.0)
                if attempt >= retries or time.monotonic() + delay >= deadline[0]:
                    raise
                time.sleep(delay)
        if last_transient is not None:
            raise last_transient
        raise ToolExecutionError("HTTP request failed")

    def _request_redirects(
        self,
        parsed: _ParsedURL,
        method: str,
        body: bytes | None,
        headers: Mapping[str, str],
        max_bytes: int,
        deadline: list[float],
        max_redirects: int,
        mime_types: Sequence[str],
        on_cross_origin_redirect: Callable[[str, str, str, int], None] | None,
    ) -> HttpFetchResponse:
        current = parsed
        current_method = method
        current_body = body
        current_headers = dict(headers)
        visited = {current.normalized}
        history: list[str] = []
        for hop in range(max_redirects + 1):
            response = self._request_once(
                current,
                current_method,
                current_body,
                current_headers,
                max_bytes,
                deadline[0],
                mime_types,
            )
            location = response.redirect_location
            if response.status not in _REDIRECT_STATUSES or not location:
                return replace(
                    response,
                    final_url=current.normalized,
                    redirects=tuple(history),
                )
            if hop >= max_redirects:
                raise ToolExecutionError("HTTP redirect limit exceeded")
            try:
                raw_next_url = urllib.parse.urljoin(current.normalized, location)
                next_url = _normalize_http_url(self.validate_url(raw_next_url))
            except ValueError as exc:
                raise ToolExecutionError("HTTP redirect target is malformed") from exc
            if current.scheme == "https" and next_url.scheme != "https":
                raise ToolExecutionError("HTTPS-to-HTTP redirect downgrade is blocked")
            if next_url.normalized in visited:
                raise ToolExecutionError("HTTP redirect loop detected")

            next_method = current_method
            next_body = current_body
            next_headers = dict(current_headers)
            if response.status == 303 and current_method == "POST":
                next_method = "GET"
                next_body = None
                next_headers.pop("content-type", None)
            elif response.status in {301, 302} and current_method == "POST":
                raise ToolExecutionError(
                    "POST redirects require an explicit 303 response"
                )

            if next_url.origin != current.origin:
                if on_cross_origin_redirect is None:
                    raise ToolExecutionError(
                        "cross-origin HTTP redirect requires approval"
                    )
                # The network deadline pauses while an explicit approval waits for a user.
                approval_started = time.monotonic()
                on_cross_origin_redirect(
                    current.normalized,
                    next_url.normalized,
                    next_method,
                    len(next_body or b""),
                )
                deadline[0] += time.monotonic() - approval_started
                for name in tuple(next_headers):
                    if _is_sensitive_header_name(name):
                        next_headers.pop(name, None)

            visited.add(next_url.normalized)
            history.append(next_url.normalized)
            current = next_url
            current_method = next_method
            current_body = next_body
            current_headers = next_headers
        raise ToolExecutionError("HTTP redirect limit exceeded")


class BraveSearchProvider:
    """Brave Web Search API adapter; the API credential is read only from the environment."""

    name = "brave"

    def __init__(
        self,
        *,
        api_key_env: str = "BRAVE_SEARCH_API_KEY",
        client: SafeHttpClient | None = None,
    ) -> None:
        self.api_key_env = api_key_env
        self.client = SafeHttpClient() if client is None else client

    def search(
        self, query: str, max_results: int, timeout_seconds: float
    ) -> Sequence[WebSearchResult]:
        if not isinstance(self.api_key_env, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]{0,127}", self.api_key_env
        ):
            raise ToolExecutionError("Brave search API key environment name is invalid")
        if not isinstance(query, str) or not query.strip() or len(query) > 1000:
            raise ToolExecutionError("search query must contain 1 to 1000 characters")
        try:
            query_bytes = query.encode("utf-8")
        except UnicodeError as exc:
            raise ToolExecutionError("search query contains invalid Unicode") from exc
        if len(query_bytes) > 1000:
            raise ToolExecutionError("search query must not exceed 1000 UTF-8 bytes")
        if (
            not isinstance(max_results, int)
            or isinstance(max_results, bool)
            or not 1 <= max_results <= 20
        ):
            raise ToolExecutionError("max_results must be between 1 and 20")
        if (
            not isinstance(timeout_seconds, (int, float))
            or isinstance(timeout_seconds, bool)
            or not 0.1 <= float(timeout_seconds) <= 30
        ):
            raise ToolExecutionError("timeout_seconds must be between 0.1 and 30")
        api_key = os.environ.get(self.api_key_env)
        if not api_key:
            raise ToolExecutionError(
                f"web search is not configured; set {self.api_key_env} or register another provider"
            )
        count = max(1, min(int(max_results), 20))
        query_string = urllib.parse.urlencode({"q": query, "count": count})
        response = self.client.request(
            f"https://api.search.brave.com/res/v1/web/search?{query_string}",
            method="GET",
            headers={
                "accept": "application/json",
                "x-subscription-token": api_key,
            },
            max_bytes=1_000_000,
            timeout_seconds=timeout_seconds,
            max_redirects=0,
            retries=1,
            allowed_mime_types=("application/json",),
        )
        if response.status != 200:
            raise ToolExecutionError(
                f"Brave search returned HTTP status {response.status}"
            )
        if response.truncated:
            raise ToolExecutionError("Brave search response exceeded the size limit")
        try:
            payload = json.loads(response.body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise ToolExecutionError("Brave search returned invalid JSON") from exc
        web = payload.get("web") if isinstance(payload, dict) else None
        raw_results = web.get("results") if isinstance(web, dict) else None
        if not isinstance(raw_results, list):
            raise ToolExecutionError("Brave search response has no result list")
        results: list[WebSearchResult] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            title = item.get("title")
            url = item.get("url")
            snippet = item.get("description", "")
            if (
                not isinstance(title, str)
                or not title.strip()
                or not isinstance(url, str)
                or not isinstance(snippet, str)
            ):
                continue
            if not is_safe_public_url_syntax(url):
                continue
            results.append(
                WebSearchResult(
                    title=title[:500],
                    url=url[:2048],
                    snippet=snippet[:2000],
                )
            )
            if len(results) >= count:
                break
        return tuple(results)


def is_safe_public_url_syntax(url: str) -> bool:
    if not isinstance(url, str) or len(url) > 2048:
        return False
    try:
        parsed = _normalize_http_url(url)
        try:
            address = ipaddress.ip_address(parsed.host)
        except ValueError:
            return True
        return address.is_global
    except (ToolExecutionError, ValueError):
        return False
