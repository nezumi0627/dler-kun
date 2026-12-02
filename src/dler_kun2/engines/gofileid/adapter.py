"""Downloader for public Gofile-style collections hosted on gofile.id."""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

from dler_kun2.domain.contracts import CrawlRequest, DownloadRequest, EngineCapabilities
from dler_kun2.domain.errors import EngineError, ErrorCode
from dler_kun2.domain.models import CrawlResult
from dler_kun2.domain.plans import DownloadPlan
from dler_kun2.infrastructure.http.client import HttpError, HttpRuntime

_SHARE = re.compile(r"^/gs/p-([A-Za-z0-9_-]+)/?$")
_MAKER = re.compile(r"window\.MAKER_PAGE\s*=\s*(.*?)\s*;\s*</script>", re.S)
_VIDEO_SRC = re.compile(r"<video\b[^>]*\bsrc=[\"']([^\"']+)[\"']", re.I | re.S)


class GofileIdEngine:
    engine_id = "gofileid"
    capabilities = EngineCapabilities(download=True, crawl=True)

    def __init__(self, http: HttpRuntime):
        self.http = http

    @staticmethod
    def _share_code(url: str) -> str:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in {"gofile.id", "www.gofile.id"}:
            raise EngineError(ErrorCode.INVALID_REQUEST, "URL is not a supported gofile.id share")
        match = _SHARE.fullmatch(parsed.path)
        if not match:
            raise EngineError(ErrorCode.INVALID_REQUEST, "gofile.id share URL path is not supported")
        return match.group(1)

    async def _text(self, url: str) -> str:
        response = await self.http.request("GET", url)
        return await response.text()

    @staticmethod
    def _media_url(play_html: str, code: str) -> str:
        match = _VIDEO_SRC.search(play_html)
        if not match:
            raise EngineError(ErrorCode.NOT_FOUND, "video source was not present on the play page")
        from html import unescape

        media_url = unescape(match.group(1))
        parsed = urlsplit(media_url)
        host = (parsed.hostname or "").lower()
        filename = parsed.path.rsplit("/", 1)[-1]
        if (
            parsed.scheme != "https"
            or not host.endswith(".r2.cloudflarestorage.com")
            or not parsed.path.startswith("/gofilebid/videos/")
            or not filename.startswith(f"{code}.")
            or not parse_qs(parsed.query).get("X-Amz-Signature")
        ):
            raise EngineError(ErrorCode.INVALID_REQUEST, "video source does not match the verified media host")
        return media_url

    async def resolve_many(self, request: DownloadRequest) -> CrawlResult:
        share_code = self._share_code(request.url)
        try:
            page_html = await self._text(request.url)
            maker = _MAKER.search(page_html)
            if not maker:
                raise EngineError(ErrorCode.NOT_FOUND, "gofile.id collection data was not present")
            page = json.loads(maker.group(1))
            items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(items, list):
                raise EngineError(ErrorCode.NOT_FOUND, "gofile.id collection has no item list")
        except HttpError as exc:
            return CrawlResult(requested=1, errors=(EngineError(exc.code, "gofile.id collection request failed", exc.retry_after),))
        except (json.JSONDecodeError, TypeError, ValueError):
            return CrawlResult(requested=1, errors=(EngineError(ErrorCode.NETWORK_ERROR, "gofile.id collection data was invalid"),))
        except EngineError as exc:
            return CrawlResult(requested=1, errors=(exc,))

        plans: list[DownloadPlan] = []
        errors: list[EngineError] = []
        discovered = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            destination = item.get("destination")
            name = item.get("name")
            if not isinstance(destination, str) or not isinstance(name, str):
                continue
            parsed = urlsplit(destination)
            values = parse_qs(parsed.query)
            code = values.get("code", [None])[0]
            discovered += 1
            if parsed.scheme != "https" or parsed.hostname not in {"gofile.id", "www.gofile.id"} or parsed.path != "/play.php" or not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", code):
                errors.append(EngineError(ErrorCode.INVALID_REQUEST, "collection contains an unsupported video entry"))
                continue
            play_url = f"https://gofile.id/play.php?code={code}"
            try:
                play_html = await self._text(play_url)
                media_url = self._media_url(play_html, code)
                ext = urlsplit(media_url).path.rsplit(".", 1)[-1].lower()
                plans.append(DownloadPlan(media_url, request.url, play_url, ext, name, None, {"share_code": share_code, "item_code": code}))
            except HttpError as exc:
                errors.append(EngineError(exc.code, "gofile.id video page request failed", exc.retry_after))
            except EngineError as exc:
                errors.append(exc)
        return CrawlResult(plans=tuple(plans), requested=1, discovered=discovered, unavailable=discovered - len(plans) - len(errors), errors=tuple(errors))

    async def resolve_download(self, request: DownloadRequest) -> DownloadPlan:
        result = await self.resolve_many(request)
        if result.errors:
            raise result.errors[0]
        if len(result.plans) != 1:
            raise EngineError(ErrorCode.INVALID_REQUEST, "gofile.id share contains multiple videos; use download")
        return result.plans[0]

    async def crawl(self, request: CrawlRequest) -> CrawlResult:
        results = []
        for url in request.seeds:
            results.append(await self.resolve_many(DownloadRequest(url, request.options)))
        return CrawlResult(
            plans=tuple(plan for result in results for plan in result.plans),
            requested=len(request.seeds),
            discovered=sum(result.discovered for result in results),
            unavailable=sum(result.unavailable for result in results),
            errors=tuple(error for result in results for error in result.errors),
        )

    async def ranking(self, request: CrawlRequest) -> CrawlResult:
        raise EngineError(ErrorCode.UNSUPPORTED_CAPABILITY, "gofile.id ranking is unsupported")
