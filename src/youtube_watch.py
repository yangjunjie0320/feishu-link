"""Poll YouTube channel RSS feeds and push new regular videos to a chat.

Each round posts one digest card listing every new video (author + title
linking to the video), then replies with the standard video card for each one
inside the digest's thread. See DESIGN.md (2026-12-05).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

import httpx
import yaml

from .card import build_notice_card, card_message_wire_size
from .config import Settings
from .parsers.base import LinkMetadata
from .sender import CardSender
from .time_utils import format_beijing, now_utc

logger = logging.getLogger(__name__)

_FEED_URL = "https://www.youtube.com/feeds/videos.xml"
_WATCH_URL = "https://www.youtube.com/watch"
_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
# Seen ids kept per channel; a feed lists the latest 15 entries.
_SEEN_PER_CHANNEL = 50
# Target well under Feishu's 30 KiB hard limit for one card message.
_MAX_WIRE_BYTES = 24 * 1024
# videoDetails (the page's own video) holds these flags; related videos carry
# their own copies later in the page, so only this window is searched.
_DETAILS_WINDOW = 30_000


@dataclass(frozen=True)
class WatchedChannel:
    channel_id: str
    name: str
    desk: str
    category: str


@dataclass(frozen=True)
class FeedEntry:
    video_id: str
    channel_id: str
    title: str
    url: str
    published: datetime

    @property
    def is_short(self) -> bool:
        return "/shorts/" in self.url


@dataclass(frozen=True)
class DigestItem:
    channel: WatchedChannel
    entry: FeedEntry
    title: str


class CardPreparer(Protocol):
    async def prepare_link_card(self, url: str) -> tuple[LinkMetadata, str, bool]: ...


def load_channels(path: str | Path) -> list[WatchedChannel]:
    """Read the watch list. A channel listed under several categories keeps
    the first one, so it is fetched and announced once."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or []
    channels: list[WatchedChannel] = []
    seen: set[str] = set()
    for group in raw:
        desk = str(group.get("desk") or "").strip()
        category = str(group.get("category") or "").strip()
        for item in group.get("channels") or []:
            channel_id = str(item.get("id") or "").strip()
            if not channel_id or channel_id in seen:
                continue
            seen.add(channel_id)
            name = str(item.get("name") or channel_id).strip()
            channels.append(WatchedChannel(channel_id, name, desk, category))
    return channels


def parse_feed(xml_text: str) -> list[FeedEntry]:
    root = ET.fromstring(xml_text)
    entries: list[FeedEntry] = []
    for node in root.findall("atom:entry", _NS):
        video_id = node.findtext("yt:videoId", default="", namespaces=_NS).strip()
        channel_id = node.findtext("yt:channelId", default="", namespaces=_NS).strip()
        published = node.findtext("atom:published", default="", namespaces=_NS).strip()
        link = node.find("atom:link[@rel='alternate']", _NS)
        if not video_id or not published:
            continue
        url = (link.get("href") if link is not None else "") or (f"{_WATCH_URL}?v={video_id}")
        entries.append(
            FeedEntry(
                video_id=video_id,
                channel_id=channel_id,
                title=node.findtext("atom:title", default="", namespaces=_NS).strip(),
                url=url,
                published=datetime.fromisoformat(published),
            )
        )
    return entries


def live_flags(page: str, video_id: str) -> tuple[bool, bool] | None:
    """(is_live_content, is_upcoming) from the watch page's own videoDetails,
    or None when the block is missing (consent wall, error page)."""
    start = page.find(f'"videoDetails":{{"videoId":"{video_id}"')
    if start < 0:
        return None
    window = page[start : start + _DETAILS_WINDOW]
    return '"isLiveContent":true' in window, '"isUpcoming":true' in window


class SeenStore:
    """channel_id -> recent video ids, persisted as JSON with atomic replace."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._data: dict[str, list[str]] = {}
        if self._path.exists():
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
            self._data = {str(k): [str(v) for v in vs] for k, vs in loaded.items()}

    def knows(self, channel_id: str) -> bool:
        return channel_id in self._data

    def seen(self, channel_id: str, video_id: str) -> bool:
        return video_id in self._data.get(channel_id, ())

    def mark(self, channel_id: str, video_ids: Sequence[str]) -> None:
        current = self._data.setdefault(channel_id, [])
        for video_id in video_ids:
            if video_id not in current:
                current.insert(0, video_id)
        del current[_SEEN_PER_CHANNEL:]

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=self._path.name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, ensure_ascii=False, indent=1)
            os.replace(tmp, self._path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def _link_text(text: str) -> str:
    # Square brackets would end the markdown link label early.
    return re.sub(r"\s+", " ", text).replace("[", "［").replace("]", "］").strip()


def _digest_body(items: Sequence[DigestItem]) -> str:
    lines: list[str] = []
    current: tuple[str, str] | None = None
    for item in items:
        group = (item.channel.desk, item.channel.category)
        if group != current:
            if lines:
                lines.append("")
            heading = " · ".join(part for part in group if part) or "未分类"
            lines.append(f"**{heading}**")
            current = group
        title = _link_text(item.title) or item.entry.video_id
        lines.append(f"- {item.channel.name} · [{title}]({item.entry.url})")
    return "\n".join(lines)


def build_digest_cards(items: Sequence[DigestItem], stamp: str) -> list[str]:
    """One card when it fits, otherwise consecutive parts that each fit."""
    # Measure with the longest title a part can get, so no final part overflows.
    widest_title = f"YouTube 更新 {len(items)} 条 · {stamp}（{len(items)}/{len(items)}）"
    chunks: list[list[DigestItem]] = []
    current: list[DigestItem] = []
    for item in items:
        candidate = [*current, item]
        card = build_notice_card(widest_title, _digest_body(candidate))
        if current and card_message_wire_size(card) > _MAX_WIRE_BYTES:
            chunks.append(current)
            current = [item]
        else:
            current = candidate
    if current:
        chunks.append(current)

    total = len(items)
    cards: list[str] = []
    for index, chunk in enumerate(chunks, start=1):
        part = f"（{index}/{len(chunks)}）" if len(chunks) > 1 else ""
        title = f"YouTube 更新 {total} 条 · {stamp}{part}"
        cards.append(build_notice_card(title, _digest_body(chunk)))
    return cards


class YouTubeWatcher:
    def __init__(
        self,
        settings: Settings,
        preparer: CardPreparer,
        sender: CardSender,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._preparer = preparer
        self._sender = sender
        self._client = client or httpx.AsyncClient(
            timeout=settings.youtube_watch_feed_timeout,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT, "Accept-Language": "en"},
        )

    def _chat_id(self) -> str:
        return self._settings.youtube_watch_chat_id or self._settings.report_chat_id

    async def run(self) -> None:
        logger.info(
            "youtube watch started: interval=%ss channels_file=%s chat_id=%s",
            self._settings.youtube_watch_interval_seconds,
            self._settings.youtube_watch_channels_file,
            self._chat_id(),
        )
        while True:
            try:
                await self.check_once()
            except Exception:
                logger.exception("youtube watch round failed")
            await asyncio.sleep(self._settings.youtube_watch_interval_seconds)

    async def _fetch_feed(
        self, channel: WatchedChannel, gate: asyncio.Semaphore
    ) -> list[FeedEntry] | None:
        async with gate:
            try:
                response = await self._client.get(
                    _FEED_URL, params={"channel_id": channel.channel_id}
                )
                response.raise_for_status()
                return parse_feed(response.text)
            except (httpx.HTTPError, ET.ParseError, ValueError) as e:
                logger.warning(
                    "youtube feed failed: channel=%s id=%s error=%s",
                    channel.name,
                    channel.channel_id,
                    str(e) or type(e).__name__,
                )
                return None

    async def _skip_reason(self, entry: FeedEntry, gate: asyncio.Semaphore) -> str | None:
        """'short', 'live', 'upcoming', '' for a regular video, None if unknown."""
        if entry.is_short:
            return "short"
        async with gate:
            try:
                response = await self._client.get(_WATCH_URL, params={"v": entry.video_id})
                response.raise_for_status()
            except httpx.HTTPError as e:
                logger.warning(
                    "youtube watch page failed: video=%s error=%s",
                    entry.video_id,
                    str(e) or type(e).__name__,
                )
                return None
        flags = live_flags(response.text, entry.video_id)
        if flags is None:
            logger.warning("youtube watch page has no videoDetails: video=%s", entry.video_id)
            return None
        is_live, is_upcoming = flags
        if is_upcoming:
            return "upcoming"
        if is_live:
            return "live"
        return ""

    async def _prepare(
        self, item: tuple[WatchedChannel, FeedEntry], gate: asyncio.Semaphore
    ) -> tuple[DigestItem, str]:
        channel, entry = item
        async with gate:
            try:
                meta, card_json, _ = await self._preparer.prepare_link_card(entry.url)
            except Exception:
                logger.exception("youtube card preparation failed: video=%s", entry.video_id)
                meta, card_json = None, ""
        title = (meta.translated_title or meta.title) if meta else ""
        return DigestItem(channel, entry, title or entry.title), card_json

    async def check_once(self) -> int:
        """Run one round; return how many videos were announced."""
        chat_id = self._chat_id()
        if not chat_id:
            logger.warning("youtube watch skipped: no youtube_watch_chat_id or report_chat_id")
            return 0
        try:
            channels = load_channels(self._settings.youtube_watch_channels_file)
        except (OSError, yaml.YAMLError) as e:
            logger.error("youtube watch list unreadable: %s", e)
            return 0
        store = SeenStore(self._settings.youtube_watch_state_file)
        gate = asyncio.Semaphore(self._settings.youtube_watch_concurrency)
        feeds = await asyncio.gather(*(self._fetch_feed(c, gate) for c in channels))

        cutoff = now_utc() - timedelta(hours=self._settings.youtube_watch_max_age_hours)
        candidates: list[tuple[WatchedChannel, FeedEntry]] = []
        seeded = failed = stale = 0
        for channel, entries in zip(channels, feeds, strict=True):
            if entries is None:
                failed += 1
                continue
            if not store.knows(channel.channel_id):
                store.mark(channel.channel_id, [e.video_id for e in entries])
                seeded += 1
                continue
            for entry in entries:
                if store.seen(channel.channel_id, entry.video_id):
                    continue
                if entry.published < cutoff:
                    store.mark(channel.channel_id, [entry.video_id])
                    stale += 1
                    continue
                candidates.append((channel, entry))

        reasons = await asyncio.gather(*(self._skip_reason(e, gate) for _, e in candidates))
        regular: list[tuple[WatchedChannel, FeedEntry]] = []
        skipped: dict[str, int] = {}
        for (channel, entry), reason in zip(candidates, reasons, strict=True):
            if reason is None:
                continue  # unknown: retry next round
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
                store.mark(channel.channel_id, [entry.video_id])
                continue
            regular.append((channel, entry))
        store.save()

        logger.info(
            "youtube watch round: channels=%d failed=%d seeded=%d stale=%d candidates=%d "
            "regular=%d skipped=%s",
            len(channels),
            failed,
            seeded,
            stale,
            len(candidates),
            len(regular),
            skipped or "{}",
        )
        if not regular:
            return 0

        order = {c.channel_id: index for index, c in enumerate(channels)}
        regular.sort(key=lambda pair: (order[pair[0].channel_id], pair[1].published))
        prepared = await asyncio.gather(*(self._prepare(pair, gate) for pair in regular))
        items = [item for item, _ in prepared]

        stamp = format_beijing(now_utc(), "%m-%d %H:%M")
        digest_ids: list[str] = []
        for card_json in build_digest_cards(items, stamp):
            message_id = await self._sender.send_to_chat_returning_id(card_json, chat_id)
            if message_id is None:
                logger.error("youtube digest send failed; will retry next round")
                return 0
            digest_ids.append(message_id)
        # The digest is out: from here on a retry would repeat it, so record
        # every announced video even if its own card fails below.
        for item in items:
            store.mark(item.channel.channel_id, [item.entry.video_id])
        store.save()

        root = digest_ids[0]
        for item, card_json in prepared:
            if not card_json:
                continue
            sent = (
                await self._sender.reply_in_thread(card_json, root)
                if root
                else await self._sender.send_to_chat(card_json, chat_id)
            )
            if not sent:
                logger.error("youtube video card send failed: video=%s", item.entry.video_id)
        logger.info(
            "youtube watch announced %d video(s): chat_id=%s digest_cards=%d",
            len(items),
            chat_id,
            len(digest_ids),
        )
        return len(items)
