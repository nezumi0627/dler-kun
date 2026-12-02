"""Single-post public trial resolver for MyFans."""

from __future__ import annotations

from dler_kun2.domain.contracts import CrawlRequest, DownloadRequest, EngineCapabilities
from dler_kun2.domain.errors import EngineError, ErrorCode
from dler_kun2.domain.models import CrawlResult
from dler_kun2.domain.plans import DownloadPlan
from dler_kun2.infrastructure.http.client import HttpError

from .client import MyFansClient
from .parser import canonical_post_url, parse_post_metadata, parse_trial


class MyFansEngine:
    engine_id = "myfans"
    capabilities = EngineCapabilities(download=True)

    def __init__(self, runtime):
        self.client = MyFansClient(runtime)

    async def resolve_download(self, request: DownloadRequest) -> DownloadPlan:
        post_id, canonical_url = canonical_post_url(request.url)
        try:
            title, _ = parse_post_metadata(await self.client.post_html(canonical_url))
            sample_url = parse_trial(await self.client.trial_payload(post_id))
        except HttpError as exc:
            raise EngineError(exc.code, "MyFans public sample lookup failed", exc.retry_after) from exc
        safe_title = "".join(ch if ch.isalnum() or ch in " ._()[]-" else "_" for ch in title).strip(" .")[:80] or post_id
        return DownloadPlan(
            media_url=sample_url,
            source_url=canonical_url,
            source_page=canonical_url,
            media_kind="hls",
            suggested_name=f"{safe_title}-{post_id}-sample.mp4",
            size=None,
            metadata={"post_id": post_id, "sample_only": True, "hls_allowed_hosts": "content.mfcdn.jp", "hls_allow_encryption": False},
        )

    async def crawl(self, request: CrawlRequest) -> CrawlResult:
        raise EngineError(ErrorCode.UNSUPPORTED_CAPABILITY, "MyFans profile crawling is not supported")

    async def ranking(self, request: CrawlRequest) -> CrawlResult:
        raise EngineError(ErrorCode.UNSUPPORTED_CAPABILITY, "MyFans ranking is not supported")
