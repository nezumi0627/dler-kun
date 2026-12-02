"""Official GoFile public API client with conservative rate-limit handling."""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import math
import os
import time
from typing import Any, Protocol
from urllib.parse import urlencode

from dler_kun2.domain.errors import EngineError, ErrorCode
from dler_kun2.infrastructure.http.client import HttpError

from .token_store import GuestTokenStore

API = "https://api.gofile.io"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/149.0.0.0 Safari/537.36"
WT_FALLBACK_SALT = "12af056dacea0b"


class JsonResponse(Protocol):
    headers: Any
    async def json(self) -> Any: ...


class HttpClient(Protocol):
    async def request(self, method: str, url: str, **kwargs: Any) -> JsonResponse: ...


class WebsiteTokenProvider(Protocol):
    async def generate(self, account_token: str) -> tuple[str, str, str]: ...


class GoFileClient:
    def __init__(
        self,
        http: HttpClient,
        token_store: GuestTokenStore | None = None,
        *,
        clock=time.time,
        website_token_provider: WebsiteTokenProvider | None = None,
    ):
        self.http = http
        self.token_store = token_store or GuestTokenStore()
        self._clock = clock
        self._token: str | None = os.environ.get("GF_TOKEN") or os.environ.get("GOFILE_TOKEN")
        self._configured_token = self._token is not None
        self._token_lock = asyncio.Lock()
        self._wt_salt = os.environ.get("GOFILE_WT_SALT") or WT_FALLBACK_SALT
        self._website_token_provider = website_token_provider
        self._website_token_lock = asyncio.Lock()
        self._website_token_cache: dict[tuple[str, int], tuple[str, str, str]] = {}

    async def _signing_data(self, account_token: str) -> tuple[str, str, str]:
        if self._website_token_provider is None:
            return self._website_token(account_token), USER_AGENT, "en-US"
        timeblock = math.floor(self._clock() / 14400)
        key = (account_token, timeblock)
        async with self._website_token_lock:
            if key not in self._website_token_cache:
                self._website_token_cache.clear()
                self._website_token_cache[key] = await self._website_token_provider.generate(account_token)
            return self._website_token_cache[key]

    def _website_token(self, account_token: str) -> str:
        timeblock = str(math.floor(self._clock() / 14400))
        raw = f"{USER_AGENT}::en-US::{account_token}::{timeblock}::{self._wt_salt}"
        return hashlib.sha256(raw.encode()).hexdigest()

    @staticmethod
    def _headers(token: str, website_token: str, user_agent: str = USER_AGENT, language: str = "en-US") -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "X-Website-Token": website_token,
            "X-BL": language,
            "User-Agent": user_agent,
            "Accept": "application/json",
            "Accept-Language": f"{language},{language.split('-')[0]};q=0.9",
            "Origin": "https://gofile.io",
            "Referer": "https://gofile.io/",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
        }

    @staticmethod
    def _check_http_error(exc: HttpError) -> EngineError:
        return EngineError(exc.code, "GoFile API request failed", exc.retry_after)

    async def account_token(self) -> str:
        if self._token:
            return self._token
        async with self._token_lock:
            if self._token:
                return self._token
            self._token = self.token_store.load()
            if self._token:
                return self._token
            self._token = await self._create_guest_token()
            return self._token

    async def _create_guest_token(self, *, replace: bool = False) -> str:
        try:
            website_token, user_agent, language = await self._signing_data("")
            response = await self.http.request(
                "POST",
                f"{API}/accounts",
                headers=self._headers("", website_token, user_agent, language),
                json={},
            )
            payload = await response.json()
        except HttpError as exc:
            raise self._check_http_error(exc) from exc
        except (ValueError, TypeError) as exc:
            raise EngineError(ErrorCode.NETWORK_ERROR, "invalid GoFile account response") from exc
        if not isinstance(payload, dict) or payload.get("status") != "ok" or not isinstance(payload.get("data"), dict):
            raise EngineError(ErrorCode.NETWORK_ERROR, "GoFile guest account could not be created")
        token = payload["data"].get("token")
        if not isinstance(token, str) or not token:
            raise EngineError(ErrorCode.NETWORK_ERROR, "GoFile account response has no token")
        return self.token_store.save(token, replace=replace)

    async def _refresh_rejected_guest_token(self, rejected_token: str) -> str:
        if self._configured_token:
            raise EngineError(ErrorCode.AUTH_REQUIRED, "GoFile configured token was rejected")
        async with self._token_lock:
            if self._token != rejected_token:
                return await self.account_token()
            self._token = await self._create_guest_token(replace=True)
            return self._token

    async def content(self, content_id: str, *, password: str | None = None, page: int = 1, page_size: int = 1000):
        token = await self.account_token()
        params: dict[str, str] = {
            "contentFilter": "",
            "page": str(page),
            "pageSize": str(page_size),
            "sortField": "createTime",
            "sortDirection": "-1",
            "cache": "true",
        }
        if password:
            params["password"] = hashlib.sha256(password.encode()).hexdigest()
        url = f"{API}/contents/{content_id}?{urlencode(params)}"
        async def request_content(current_token: str):
            try:
                website_token, user_agent, language = await self._signing_data(current_token)
                headers = self._headers(current_token, website_token, user_agent, language)
                response = await self.http.request("GET", url, headers=headers)
                return await response.json(), response.headers
            except HttpError as exc:
                raise self._check_http_error(exc) from exc
            except (ValueError, TypeError) as exc:
                raise EngineError(ErrorCode.NETWORK_ERROR, "invalid GoFile content response") from exc

        try:
            payload, response_headers = await request_content(token)
        except EngineError as exc:
            if exc.code != ErrorCode.AUTH_REQUIRED or self._configured_token:
                raise
            token = await self._refresh_rejected_guest_token(token)
            payload, response_headers = await request_content(token)
        if (
            isinstance(payload, dict)
            and payload.get("status") in {"error-notAuthenticated", "error-wrongToken"}
            and not self._configured_token
        ):
            token = await self._refresh_rejected_guest_token(token)
            payload, response_headers = await request_content(token)
        if isinstance(payload, dict):
            errors = payload.get("errors", [])
            if payload.get("status") == "error-rateLimit" or (isinstance(errors, (list, tuple, set, str)) and "error-rateLimit" in errors):
                raise EngineError(ErrorCode.RATE_LIMITED, "GoFile rate limit reached", _retry_after(response_headers, payload, now=self._clock()))
        return payload


def _retry_after(headers: Any, payload: dict[str, Any], *, now: float) -> float | None:
    raw = headers.get("Retry-After") if headers is not None else None
    if raw is None:
        raw = payload.get("retryAfter") or payload.get("retry_after")
    if raw is None:
        return None
    try:
        value = float(raw)
        return max(0.0, value) if math.isfinite(value) else None
    except (TypeError, ValueError):
        try:
            date = email.utils.parsedate_to_datetime(str(raw))
            if date.tzinfo is None:
                from datetime import timezone

                date = date.replace(tzinfo=timezone.utc)
            return max(0.0, date.timestamp() - now)
        except (TypeError, ValueError, OverflowError):
            return None
