"""Resolve one media plan, then transfer it through shared infrastructure."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

from dler_kun2.domain.contracts import DownloadRequest
from dler_kun2.domain.errors import EngineError, ErrorCode
from dler_kun2.domain.models import CrawlResult, DownloadResult
from dler_kun2.domain.plans import DownloadPlan
from dler_kun2.domain.types import EngineOptions, int_option
from dler_kun2.routing.registry import EngineRegistry, RouteError


class TransferService(Protocol):
    async def transfer(self, plan: DownloadPlan, output_dir: Path, *, force: bool = False, metadata: bool = False, options: EngineOptions | None = None) -> Path: ...


@runtime_checkable
class VendorDownloader(Protocol):
    async def run_vendor(self, request: DownloadRequest, output_dir: Path) -> tuple[Path, ...]: ...


@runtime_checkable
class MultiPlanResolver(Protocol):
    async def resolve_many(self, request: DownloadRequest) -> CrawlResult: ...


@runtime_checkable
class PlanDownloader(Protocol):
    async def download_plan(
        self, plan: DownloadPlan, output_dir: Path, *, options: EngineOptions | None = None
    ) -> Path: ...


async def transfer_plans(
    plans: Sequence[DownloadPlan],
    output_dir: Path,
    transfer: TransferService | None,
    options: EngineOptions,
    *,
    concurrency: int = 4,
    downloader: Callable[[DownloadPlan], Awaitable[Path]] | None = None,
) -> tuple[tuple[Path, ...], tuple[EngineError, ...]]:
    if not 1 <= concurrency <= 64:
        raise EngineError(ErrorCode.INVALID_REQUEST, "parallel download count must be 1..64")
    if downloader is None and transfer is None:
        raise EngineError(ErrorCode.DEPENDENCY_MISSING, "transfer service is pending")
    semaphore = asyncio.Semaphore(concurrency)

    async def one(plan: DownloadPlan) -> Path | EngineError:
        async with semaphore:
            try:
                if downloader is not None:
                    return await downloader(plan)
                assert transfer is not None
                return await transfer.transfer(
                    plan,
                    output_dir,
                    force=bool(options.get("force") or options.get("overwrite")),
                    metadata=bool(options.get("metadata")),
                    options=options,
                )
            except EngineError as exc:
                return exc
            except Exception as exc:
                from dler_kun2.infrastructure.http.client import HttpError

                if isinstance(exc, HttpError):
                    return EngineError(exc.code, "media transfer failed", exc.retry_after)
                return EngineError(ErrorCode.DOWNLOAD_FAILED, "media transfer failed")

    results = await asyncio.gather(*(one(plan) for plan in plans))
    return (
        tuple(value for value in results if isinstance(value, Path)),
        tuple(value for value in results if isinstance(value, EngineError)),
    )


async def download(url: str, output_dir: Path, registry: EngineRegistry, transfer: TransferService | None = None, options: EngineOptions | None = None) -> DownloadResult:
    try:
        engine = registry.resolve(url)
    except RouteError as exc:
        settings = options or {}
        if exc.error.code != ErrorCode.UNSUPPORTED_SERVICE or settings.get("experimental_fallback", True) is not True:
            raise
        from .experimental import experimental_download

        return await experimental_download(url, output_dir, registry, transfer, settings)
    if not engine.capabilities.download:
        raise RouteError(EngineError(ErrorCode.UNSUPPORTED_CAPABILITY, "download is unsupported"))
    request = DownloadRequest(url, options or {})
    if isinstance(engine, VendorDownloader):
        paths = await engine.run_vendor(request, output_dir)
        return DownloadResult(output_paths=paths, requested=1, discovered=len(paths), completed=len(paths))
    if transfer is None:
        raise RouteError(EngineError(ErrorCode.DEPENDENCY_MISSING, "transfer service is pending"))
    if isinstance(engine, MultiPlanResolver):
        result = await engine.resolve_many(request)
        errors = list(result.errors)
        try:
            concurrency = int_option(request.options, "parallel_downloads", 4)
        except (TypeError, ValueError) as exc:
            raise EngineError(ErrorCode.INVALID_REQUEST, "parallel download count must be an integer") from exc
        downloader: Callable[[DownloadPlan], Awaitable[Path]] | None = None
        transfer_headers = cast(Any, getattr(engine, "transfer_headers", None))
        if callable(transfer_headers):
            async def download_with_engine_headers(plan: DownloadPlan) -> Path:
                headers = await cast(Callable[[DownloadPlan], Awaitable[Mapping[str, str]]], transfer_headers)(plan)
                return await cast(Any, transfer).transfer(
                    plan,
                    output_dir,
                    force=bool(request.options.get("force") or request.options.get("overwrite")),
                    metadata=bool(request.options.get("metadata")),
                    options=request.options,
                    headers=headers,
                )
            downloader = download_with_engine_headers

        paths, transfer_errors = await transfer_plans(result.plans, output_dir, transfer, request.options, concurrency=concurrency, downloader=downloader)
        errors.extend(transfer_errors)
        return DownloadResult(output_paths=tuple(paths), requested=result.requested, discovered=result.discovered, completed=len(paths), unavailable=result.unavailable, errors=tuple(errors))
    plan = await engine.resolve_download(request)
    path = await transfer.transfer(plan, output_dir, force=bool(request.options.get("force")), metadata=bool(request.options.get("metadata")), options=request.options)
    return DownloadResult(output_paths=(path,), requested=1, discovered=1, completed=1)


async def download_many(
    urls: tuple[str, ...],
    output_dir: Path,
    registry: EngineRegistry,
    transfer: TransferService | None = None,
    options: EngineOptions | None = None,
    *,
    concurrency: int = 4,
) -> DownloadResult:
    if not urls:
        raise EngineError(ErrorCode.INVALID_REQUEST, "at least one URL is required")
    if not 1 <= concurrency <= 64:
        raise EngineError(ErrorCode.INVALID_REQUEST, "concurrency must be 1..64")

    semaphore = asyncio.Semaphore(concurrency)
    unique_urls = tuple(dict.fromkeys(urls))

    async def run_one(url: str) -> DownloadResult | EngineError:
        async with semaphore:
            try:
                return await download(url, output_dir, registry, transfer, options)
            except RouteError as exc:
                return exc.error
            except EngineError as exc:
                return exc
            except Exception as exc:
                from dler_kun2.infrastructure.http.client import HttpError

                if isinstance(exc, HttpError):
                    return EngineError(exc.code, "download request failed", exc.retry_after)
                return EngineError(ErrorCode.DOWNLOAD_FAILED, "download request failed")

    results = await asyncio.gather(*(run_one(url) for url in unique_urls))
    successful = [result for result in results if isinstance(result, DownloadResult)]
    errors = [result for result in results if isinstance(result, EngineError)]
    return DownloadResult(
        output_paths=tuple(path for result in successful for path in result.output_paths),
        requested=sum(result.requested for result in successful) + len(errors),
        discovered=sum(result.discovered for result in successful),
        completed=sum(result.completed for result in successful),
        unavailable=sum(result.unavailable for result in successful),
        errors=tuple(error for result in successful for error in result.errors) + tuple(errors),
        experimental=any(result.experimental for result in successful),
    )
