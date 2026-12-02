"""Cards for links that are an account page or a non-video post, not one video.

YouTube channels, Bilibili spaces, YouTube community posts and Grok shares all
expose their public identity anonymously, so each gets a single light source
instead of the video-oriented oEmbed / yt-dlp / browser chain. See DESIGN.md.
"""

from __future__ import annotations

import logging
import re
from typing import Literal
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from ..card_metadata import CardSourceError, is_placeholder
from ..config import Settings
from ..platforms import detect_platform
from .base import LinkMetadata, MediaType
from .card_http import get_response, json_object
from .og_meta import _extract_og, _request_headers

logger = logging.getLogger(__name__)

PageKind = Literal["content", "profile", "post"]

_YOUTUBE_CHANNEL = re.compile(
    r"^/(?P<id>@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)"
    r"(?:/(?:videos|shorts|streams|featured|playlists|community|posts|about))?/?$"
)
_YOUTUBE_POST = re.compile(r"^/post/(?P<id>[A-Za-z0-9_-]+)/?$")
_GROK_SHARE = re.compile(r"^/i/grok/share/(?P<id>[A-Za-z0-9]+)/?$")
_BILIBILI_SPACE = re.compile(r"^/(?P<id>\d+)(?:/.*)?$")

# First occurrence on a channel page is the channel's own header. The text
# follows the egress locale: "11.2万位订阅者", "113K 位訂閱者", "1.2M subscribers".
_SUBSCRIBERS = re.compile(
    r"(?P<number>\d+(?:[.,]\d+)*)\s*(?P<unit>[KMB万萬亿億]?)\s*位?\s*"
    r"(?:订阅者|訂閱者|subscribers?)",
    re.IGNORECASE,
)
_UNITS = {
    "": 1,
    "K": 1_000,
    "M": 1_000_000,
    "B": 1_000_000_000,
    "万": 10_000,
    "萬": 10_000,
    "亿": 100_000_000,
    "億": 100_000_000,
}

_BILIBILI_CARD_API = "https://api.bilibili.com/x/web-interface/card"
_BILIBILI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://space.bilibili.com/",
}

_SITE_NAMES = {
    ("youtube", "profile"): "YouTube 频道",
    ("youtube", "post"): "YouTube 社区",
    ("bilibili", "profile"): "Bilibili 空间",
    ("x", "post"): "Grok",
}


def page_kind(url: str, platform: str) -> PageKind:
    """Whether a URL is one piece of content, an account page, or a non-video post."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path
    if platform == "youtube" and host != "youtu.be":
        if _YOUTUBE_CHANNEL.match(path):
            return "profile"
        if _YOUTUBE_POST.match(path):
            return "post"
    if platform == "bilibili" and host == "space.bilibili.com" and _BILIBILI_SPACE.match(path):
        return "profile"
    if platform == "x" and _GROK_SHARE.match(path):
        return "post"
    return "content"


def page_canonical_url(url: str, platform: str) -> str:
    """Drop listing sub-pages and tracking parameters so one page archives once."""
    path = urlparse(url).path
    if platform == "youtube":
        if match := _YOUTUBE_CHANNEL.match(path):
            return f"https://www.youtube.com/{match['id']}"
        if match := _YOUTUBE_POST.match(path):
            return f"https://www.youtube.com/post/{match['id']}"
    if platform == "bilibili" and (match := _BILIBILI_SPACE.match(path)):
        return f"https://space.bilibili.com/{match['id']}"
    if platform == "x" and (match := _GROK_SHARE.match(path)):
        return f"https://x.com/i/grok/share/{match['id']}"
    return ""


def page_site_name(platform: str, kind: PageKind) -> str:
    return _SITE_NAMES.get((platform, kind), "")


def parse_subscriber_count(text: str) -> int | None:
    match = _SUBSCRIBERS.search(text)
    if match is None:
        return None
    number = match["number"]
    unit = match["unit"].upper() if match["unit"].isascii() else match["unit"]
    # "1,234" is a thousands separator; "1.2" with a unit is a decimal.
    if "," in number and not unit:
        number = number.replace(",", "")
    try:
        value = float(number.replace(",", "."))
    except ValueError:
        return None
    return round(value * _UNITS[unit])


class ProfilePageParser:
    def __init__(self, client: httpx.AsyncClient, settings: Settings | None = None) -> None:
        self._client = client
        self._settings = settings

    async def parse(self, url: str) -> LinkMetadata:
        platform = detect_platform(url)
        kind = page_kind(url, platform)
        if platform == "bilibili" and kind == "profile":
            meta = await self._bilibili_space(url)
        else:
            meta = await self._page(url, platform, kind)
        meta.page_kind = kind
        meta.canonical_url = page_canonical_url(url, platform)
        meta.site_name = page_site_name(platform, kind) or meta.site_name
        return meta

    async def _page(self, url: str, platform: str, kind: PageKind) -> LinkMetadata:
        response = await get_response(
            self._client,
            url,
            source_url=url,
            label="profile page",
            headers=_request_headers(url, self._settings),
        )
        og = _extract_og(BeautifulSoup(response.text, "lxml"))
        title = og.get("og:title", "").strip()
        description = (og.get("og:description") or og.get("description") or "").strip()
        cover = og.get("og:image", "").strip()
        if platform == "x":
            # Grok shares carry X's generic app icon, not an image of the content.
            cover = ""
        if is_placeholder(title, platform, url) and is_placeholder(description, platform, url):
            raise CardSourceError(url, "profile page has no public metadata", kind="content")
        follower_count = None
        if platform == "youtube" and kind == "profile":
            follower_count = parse_subscriber_count(response.text)
        return LinkMetadata(
            source_url=url,
            title=title,
            description=description,
            cover_url=cover,
            cover_candidates=[cover] if cover else [],
            platform=platform,
            media_type=MediaType.ARTICLE,
            has_visual=bool(cover),
            content_verified=True,
            follower_count=follower_count,
        )

    async def _bilibili_space(self, url: str) -> LinkMetadata:
        match = _BILIBILI_SPACE.match(urlparse(url).path)
        mid = match["id"] if match else ""
        response = await get_response(
            self._client,
            _BILIBILI_CARD_API,
            source_url=url,
            label="bilibili space",
            headers=_BILIBILI_HEADERS,
            params={"mid": mid},
        )
        payload = json_object(response, url, "bilibili space")
        if payload.get("code") != 0:
            raise CardSourceError(
                url,
                f"bilibili space code {payload.get('code')}: {payload.get('message')}",
                kind="content",
            )
        data = payload.get("data") or {}
        card = data.get("card") or {}
        name = str(card.get("name") or "").strip()
        if not name:
            raise CardSourceError(url, "bilibili space returned no name", kind="content")
        face = str(card.get("face") or "").strip()
        fans = data.get("follower", card.get("fans"))
        return LinkMetadata(
            source_url=url,
            title=name,
            description=str(card.get("sign") or "").strip(),
            cover_url=face,
            cover_candidates=[face] if face else [],
            platform="bilibili",
            media_type=MediaType.ARTICLE,
            has_visual=bool(face),
            content_verified=True,
            follower_count=int(fans) if str(fans).isdigit() else None,
        )
