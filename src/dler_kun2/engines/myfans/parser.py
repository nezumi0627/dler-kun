"""Strict parsing for public MyFans post pages and trial HLS responses."""

from __future__ import annotations

import json
import re
import unicodedata
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from dler_kun2.domain.errors import EngineError, ErrorCode

_AGE_CUES = re.compile(
    r"jk|jc|j[◯○〇]|女子\s*高\s*生|女子\s*中\s*学生|高校生|中学生|小学生|未成年|児童|幼児|小学校|ランドセル|スクール水着|スク水",
    re.I,
)


class _MetaParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.values: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs):
        if tag.lower() != "meta":
            return
        values = {key.lower(): value or "" for key, value in attrs if key}
        key = values.get("property", values.get("name", "")).lower()
        if key in {"og:title", "og:description"} and values.get("content"):
            self.values[key] = values["content"]


def canonical_post_url(value: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(value)
        parts = parsed.path.strip("/").split("/")
        if parsed.scheme != "https" or parsed.hostname not in {"myfans.jp", "www.myfans.jp"} or parsed.username or parsed.password or len(parts) != 2 or parts[0] != "posts":
            raise ValueError
        post_id = str(UUID(parts[1]))
    except (ValueError, AttributeError) as exc:
        raise EngineError(ErrorCode.INVALID_REQUEST, "MyFans URL must be a single post URL") from exc
    return post_id, urlunsplit(("https", "myfans.jp", f"/posts/{post_id}", "", ""))


def parse_post_metadata(html: str) -> tuple[str, str]:
    parser = _MetaParser()
    parser.feed(html)
    title, description = parser.values.get("og:title", "").strip(), parser.values.get("og:description", "").strip()
    if not title or not description:
        raise EngineError(ErrorCode.NOT_FOUND, "MyFans post metadata is unavailable")
    framing = unicodedata.normalize("NFKC", f"{title} {description}").casefold()
    if _AGE_CUES.search(framing):
        raise EngineError(ErrorCode.UNSUPPORTED_CAPABILITY, "MyFans post framing is outside the supported sample scope")
    return title[:200], description[:1000]


def parse_trial(payload: bytes) -> str:
    try:
        document = json.loads(payload)
        trial = document.get("trial") if isinstance(document, dict) else None
        if not isinstance(trial, list):
            raise ValueError
        candidates: list[tuple[int, str]] = []
        for item in trial:
            if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                continue
            url = item["url"]
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.hostname != "content.mfcdn.jp" or parsed.username or parsed.password or not parsed.path.lower().endswith(".m3u8"):
                continue
            resolution = item.get("resolution", 0)
            candidates.append((int(resolution) if str(resolution).isdigit() else 0, url))
        if not candidates:
            raise ValueError
        return max(candidates, key=lambda item: item[0])[1]
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise EngineError(ErrorCode.NOT_FOUND, "public MyFans sample is unavailable") from exc
