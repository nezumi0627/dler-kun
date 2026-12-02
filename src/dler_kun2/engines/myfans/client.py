"""Unauthenticated MyFans public page and preview API client."""

from __future__ import annotations

from dler_kun2.domain.errors import EngineError, ErrorCode

_MAX_BODY = 2 * 1024 * 1024
_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Origin": "https://myfans.jp",
    "Referer": "https://myfans.jp/",
    "google-ga-data": "event328",
    "x-vercel-env": "production",
}


class MyFansClient:
    def __init__(self, runtime):
        self.runtime = runtime

    async def _get(self, url: str, *, headers=None) -> bytes:
        hosts = frozenset({"api.myfans.jp"}) if url.startswith("https://api.myfans.jp/") else frozenset({"myfans.jp", "www.myfans.jp"})
        response = await self.runtime.request("GET", url, headers=headers or {"Referer": "https://myfans.jp/"}, allowed_redirect_hosts=hosts)
        try:
            body = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                if len(body) + len(chunk) > _MAX_BODY:
                    raise EngineError(ErrorCode.NETWORK_ERROR, "MyFans response exceeds the size limit")
                body.extend(chunk)
            return bytes(body)
        finally:
            response.release()

    async def post_html(self, canonical_url: str) -> str:
        return (await self._get(canonical_url, headers={"Accept": "text/html", "Referer": "https://myfans.jp/"})).decode("utf-8", errors="replace")

    async def trial_payload(self, post_id: str) -> bytes:
        url = f"https://api.myfans.jp/api/v2/posts/{post_id}/videos"
        return await self._get(url, headers=_HEADERS)
