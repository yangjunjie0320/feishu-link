"""Poll YouTube channel RSS feeds and push new videos to a chat.

Every poll queues new videos (Shorts included; live streams, upcoming streams
and premieres skipped). The watch list sorts groups into digests, each with
its own schedule on the Beijing clock; when a digest's slot turns over, its
share of the queue goes out as one digest card with a collapsed panel per
group, each line naming the channel, its subscriber count, the Beijing
publish time and the Chinese title (the original when translation fails)
linking to the video; the standard video card for each item then follows
inside the digest's thread. See DESIGN.md
(2026-12-05, 2026-12-14).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import httpx
import yaml

from .card import build_notice_card, build_panel_card, card_message_wire_size
from .config import Settings
from .parsers.base import LinkMetadata
from .sender import CardSender
from .time_utils import format_beijing, now_utc

logger = logging.getLogger(__name__)

_FEED_URL = "https://www.youtube.com/feeds/videos.xml"
_WATCH_URL = "https://www.youtube.com/watch"
_CHANNEL_URL = "https://www.youtube.com/channel/{}"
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
# The channel's own header is the last pageHeaderViewModel in the page;
# featured and related channels, with their own subscriber counts, come
# earlier. Only a short window after it is searched.
_HEADER_MARKER = '"pageHeaderViewModel"'
_HEADER_WINDOW = 20_000
# e.g. "accessibilityLabel":"4.18 million subscribers, ..." or "38 thousand subscribers"
_SUBSCRIBERS_LABEL_RE = re.compile(
    r'"accessibilityLabel":"([\d.,]+)\s*(thousand|million|billion)?\s*subscribers?\b'
)
# e.g. "content":"8.03M subscribers"
_SUBSCRIBERS_SHORT_RE = re.compile(r'"content":"([\d.,]+)\s*([KMB]?) subscribers?"')
# Digest slots are aligned to Beijing midnight (UTC+8, no DST).
_BEIJING_OFFSET_SECONDS = 8 * 3600
# Card title word for the default digest (a watch list without digest blocks).
_DEFAULT_LABEL = "更新"
_MULTIPLIER = {
    "": 1,
    "K": 1_000,
    "M": 1_000_000,
    "B": 1_000_000_000,
    "thousand": 1_000,
    "million": 1_000_000,
    "billion": 1_000_000_000,
}


@dataclass(frozen=True)
class WatchedChannel:
    channel_id: str
    name: str
    group: str
    # Name of the digest the channel's group belongs to; "" is the default one.
    digest: str = ""


@dataclass(frozen=True)
class DigestSchedule:
    """One digest: its slots are interval_minutes wide, shifted offset_minutes
    from Beijing midnight."""

    name: str
    interval_minutes: int
    offset_minutes: int = 0

    @property
    def label(self) -> str:
        return self.name or _DEFAULT_LABEL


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

    def to_json(self) -> dict[str, str]:
        return {
            "video_id": self.video_id,
            "channel_id": self.channel_id,
            "title": self.title,
            "url": self.url,
            "published": self.published.isoformat(),
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> FeedEntry:
        return cls(
            video_id=str(data["video_id"]),
            channel_id=str(data["channel_id"]),
            title=str(data.get("title") or ""),
            url=str(data["url"]),
            published=datetime.fromisoformat(str(data["published"])),
        )


@dataclass(frozen=True)
class DigestItem:
    channel: WatchedChannel
    entry: FeedEntry
    subscribers: int | None = None
    # Chinese title from the card's translation; empty falls back to the
    # original feed title.
    title: str = ""


class CardPreparer(Protocol):
    async def prepare_link_card(self, url: str) -> tuple[LinkMetadata, str, bool]: ...


def load_channels(path: str | Path) -> list[WatchedChannel]:
    """Read the watch list's channels; see load_watch_list."""
    return load_watch_list(path)[0]


def load_watch_list(
    path: str | Path, default_interval_minutes: int = 60
) -> tuple[list[WatchedChannel], list[DigestSchedule]]:
    """Read the watch list: digest blocks (digest, every_hours, offset_hours,
    groups) and/or bare group blocks, which form the default digest on
    default_interval_minutes. A channel listed several times keeps its first
    group, so it is fetched and announced once. Raises ValueError on a bad
    schedule."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or []
    if not isinstance(raw, list):
        raise ValueError("watch list must be a list of digest or group blocks")
    channels: list[WatchedChannel] = []
    digests: list[DigestSchedule] = []
    seen: set[str] = set()

    def add_group(block: dict[str, Any], digest: str) -> None:
        group = str(block.get("group") or "").strip() or "未分类"
        for item in block.get("channels") or []:
            channel_id = str(item.get("id") or "").strip()
            if not channel_id or channel_id in seen:
                continue
            seen.add(channel_id)
            name = str(item.get("name") or channel_id).strip()
            channels.append(WatchedChannel(channel_id, name, group, digest))

    for block in raw:
        if "digest" in block:
            name = str(block.get("digest") or "").strip()
            if not name:
                raise ValueError("digest block without a name")
            if any(d.name == name for d in digests):
                raise ValueError(f"digest {name!r} listed twice")
            digests.append(_digest_schedule(name, block))
            for group_block in block.get("groups") or []:
                add_group(group_block, name)
        else:
            if not any(d.name == "" for d in digests):
                digests.append(DigestSchedule("", default_interval_minutes))
            add_group(block, "")
    return channels, digests


def _digest_schedule(name: str, block: dict[str, Any]) -> DigestSchedule:
    try:
        every = int(block.get("every_hours", 1))
        offset = int(block.get("offset_hours", 0))
    except (TypeError, ValueError) as e:
        raise ValueError(f"digest {name!r}: every_hours/offset_hours must be integers") from e
    if every < 1 or 24 % every:
        raise ValueError(f"digest {name!r}: every_hours must divide 24, got {every}")
    if not 0 <= offset < every:
        raise ValueError(f"digest {name!r}: offset_hours must be 0..{every - 1}, got {offset}")
    return DigestSchedule(name, every * 60, offset * 60)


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
        url = (link.get("href") if link is not None else "") or f"{_WATCH_URL}?v={video_id}"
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


def parse_subscribers(page: str) -> int | None:
    """Subscriber count from the channel's own page header, or None."""
    start = page.rfind(_HEADER_MARKER)
    if start < 0:
        return None
    window = page[start : start + _HEADER_WINDOW]
    match = _SUBSCRIBERS_LABEL_RE.search(window) or _SUBSCRIBERS_SHORT_RE.search(window)
    if not match:
        return None
    number = float(match.group(1).replace(",", ""))
    return round(number * _MULTIPLIER[match.group(2) or ""])


def format_count_cn(count: int) -> str:
    """803万, 3.2万, 1.2亿, 3450."""
    if count >= 100_000_000:
        text = f"{count / 100_000_000:.1f}亿"
    elif count >= 1_000_000:
        text = f"{count / 10_000:.0f}万"
    elif count >= 10_000:
        text = f"{count / 10_000:.1f}万"
    else:
        return str(count)
    return text.replace(".0亿", "亿").replace(".0万", "万")


def _shifted(moment: datetime, offset_minutes: int) -> float:
    """Seconds on the Beijing clock, minus the digest's offset."""
    return moment.timestamp() + _BEIJING_OFFSET_SECONDS - offset_minutes * 60


def _slot(moment: datetime, interval_minutes: int, offset_minutes: int = 0) -> int:
    return int(_shifted(moment, offset_minutes) // (interval_minutes * 60))


def digest_due(
    now: datetime, last: datetime | None, interval_minutes: int, offset_minutes: int = 0
) -> bool:
    """True once now has entered a later slot than the last digest. Slots
    start at Beijing midnight plus offset_minutes and repeat every
    interval_minutes, so 180/60 turns over at 01:00, 04:00, ... Beijing."""
    if last is None:
        return True
    return _slot(now, interval_minutes, offset_minutes) > _slot(
        last, interval_minutes, offset_minutes
    )


def seconds_until_tick(now: datetime, width_seconds: float, lead_seconds: float = 0) -> float:
    """Seconds until the next clock-aligned tick: multiples of width_seconds
    (epoch-aligned, so whole minutes/hours in Beijing time), shifted
    lead_seconds earlier. Never less than one second."""
    shifted = now.timestamp() + lead_seconds
    delay = width_seconds - (shifted % width_seconds)
    return delay if delay >= 1 else delay + width_seconds


def upcoming_boundary(
    now: datetime, interval_minutes: int, lead_seconds: float, offset_minutes: int = 0
) -> datetime | None:
    """The next slot boundary when now is at most lead_seconds before it."""
    width = interval_minutes * 60
    shifted = _shifted(now, offset_minutes)
    remaining = (shifted // width + 1) * width - shifted
    if remaining > lead_seconds:
        return None
    return datetime.fromtimestamp(now.timestamp() + remaining, tz=UTC)


class WatchState:
    """Persisted watcher state: seen ids per channel, the pending queue, the
    subscriber cache and when each digest last went out. Saved with an atomic
    replace. A plain {channel_id: [video_id]} file from the first version is
    read as the seen map; a digest without its own time falls back to the
    single last_digest of files written before digests were split."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self.seen: dict[str, list[str]] = {}
        self.pending: list[FeedEntry] = []
        self.subscribers: dict[str, dict[str, Any]] = {}
        self.last_digests: dict[str, datetime] = {}
        self._legacy_last: datetime | None = None
        if not self._path.exists():
            return
        loaded = json.loads(self._path.read_text(encoding="utf-8"))
        if "seen" not in loaded:
            loaded = {"seen": loaded}
            logger.info("youtube watch state migrated: channels=%d", len(loaded["seen"]))
        self.seen = {str(k): [str(v) for v in vs] for k, vs in loaded["seen"].items()}
        self.pending = [FeedEntry.from_json(item) for item in loaded.get("pending") or []]
        self.subscribers = dict(loaded.get("subscribers") or {})
        # Files from before the split only have last_digest; later files keep
        # that original time under legacy_last_digest, since their
        # last_digest is the latest send (for rollback) and must not become
        # the fallback of a digest that has not gone out yet.
        legacy_key = "legacy_last_digest" if "last_digests" in loaded else "last_digest"
        last = loaded.get(legacy_key)
        self._legacy_last = datetime.fromisoformat(last) if last else None
        self.last_digests = {
            str(name): datetime.fromisoformat(str(when))
            for name, when in (loaded.get("last_digests") or {}).items()
        }

    def last_for(self, digest: str) -> datetime | None:
        return self.last_digests.get(digest, self._legacy_last)

    @property
    def last_digest(self) -> datetime | None:
        """The default digest's last send."""
        return self.last_for("")

    @last_digest.setter
    def last_digest(self, when: datetime) -> None:
        self.last_digests[""] = when

    def knows(self, channel_id: str) -> bool:
        return channel_id in self.seen

    def is_seen(self, channel_id: str, video_id: str) -> bool:
        return video_id in self.seen.get(channel_id, ())

    def mark(self, channel_id: str, video_ids: Sequence[str]) -> None:
        current = self.seen.setdefault(channel_id, [])
        for video_id in video_ids:
            if video_id not in current:
                current.insert(0, video_id)
        del current[_SEEN_PER_CHANNEL:]

    def enqueue(self, entry: FeedEntry) -> None:
        self.mark(entry.channel_id, [entry.video_id])
        self.pending.append(entry)

    def subscriber_count(self, channel_id: str, now: datetime, ttl: timedelta) -> int | None:
        cached = self.subscribers.get(channel_id)
        if not cached:
            return None
        if now - datetime.fromisoformat(cached["fetched_at"]) > ttl:
            return None
        return int(cached["count"])

    def cached_subscribers(self, channel_id: str) -> int | None:
        cached = self.subscribers.get(channel_id)
        return int(cached["count"]) if cached else None

    def save(self) -> None:
        times = [*self.last_digests.values(), *([self._legacy_last] if self._legacy_last else [])]
        latest = max(times) if times else None
        data = {
            "seen": self.seen,
            "pending": [entry.to_json() for entry in self.pending],
            "subscribers": self.subscribers,
            "last_digests": {k: v.isoformat() for k, v in self.last_digests.items()},
            # The latest send overall: what code from before the split reads
            # after a rollback.
            "last_digest": latest.isoformat() if latest else None,
            "legacy_last_digest": self._legacy_last.isoformat() if self._legacy_last else None,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=self._path.name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=1)
            os.replace(tmp, self._path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def _link_text(text: str) -> str:
    # Square brackets would end the markdown link label early.
    return re.sub(r"\s+", " ", text).replace("[", "［").replace("]", "］").strip()


def _digest_line(item: DigestItem) -> str:
    parts = [item.channel.name]
    if item.subscribers is not None:
        parts.append(format_count_cn(item.subscribers))
    parts.append(format_beijing(item.entry.published, "%m-%d %H:%M"))
    if item.entry.is_short:
        parts.append("Shorts")
    title = _link_text(item.title or item.entry.title) or item.entry.video_id
    parts.append(f"[{title}]({item.entry.url})")
    return "- " + " · ".join(parts)


def _digest_sections(items: Sequence[DigestItem]) -> list[tuple[str, str]]:
    """Items arrive sorted by group order, so consecutive runs form a panel."""
    sections: list[tuple[str, list[str]]] = []
    for item in items:
        if not sections or sections[-1][0] != item.channel.group:
            sections.append((item.channel.group, []))
        sections[-1][1].append(_digest_line(item))
    return [(f"{group} · {len(lines)} 条", "\n".join(lines)) for group, lines in sections]


def build_digest_cards(
    items: Sequence[DigestItem], stamp: str, label: str = _DEFAULT_LABEL
) -> list[str]:
    """One card when it fits, otherwise consecutive parts that each fit."""
    total = len(items)
    # Measure with the longest title a part can get, so no final part overflows.
    widest_title = f"YouTube {label} {total} 条 · {stamp}（{total}/{total}）"
    chunks: list[list[DigestItem]] = []
    current: list[DigestItem] = []
    for item in items:
        candidate = [*current, item]
        card = build_panel_card(widest_title, _digest_sections(candidate))
        if current and card_message_wire_size(card) > _MAX_WIRE_BYTES:
            chunks.append(current)
            current = [item]
        else:
            current = candidate
    if current:
        chunks.append(current)

    cards: list[str] = []
    for index, chunk in enumerate(chunks, start=1):
        part = f"（{index}/{len(chunks)}）" if len(chunks) > 1 else ""
        title = f"YouTube {label} {total} 条 · {stamp}{part}"
        cards.append(build_panel_card(title, _digest_sections(chunk)))
    return cards


class YouTubeWatcher:
    def __init__(
        self,
        settings: Settings,
        preparer: CardPreparer,
        sender: CardSender,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._preparer = preparer
        self._sender = sender
        # A long-lived pool kept dead connections after a network blip and
        # failed every later poll with PoolTimeout (2026-12-06), so each round
        # gets a fresh client unless one is injected (tests).
        self._shared_client = client
        self._round_client: httpx.AsyncClient | None = None
        self._sleep = sleep
        self._failed_rounds = 0
        self._failing_since: datetime | None = None
        self._health_alerted = False
        self._round_errors: Counter[str] = Counter()

    @property
    def _client(self) -> httpx.AsyncClient:
        client = self._round_client or self._shared_client
        if client is None:
            raise RuntimeError("youtube watch HTTP client used outside a round")
        return client

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self._settings.youtube_watch_feed_timeout,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT, "Accept-Language": "en"},
        )

    def _chat_id(self) -> str:
        return self._settings.youtube_watch_chat_id or self._settings.report_chat_id

    async def run(self) -> None:
        logger.info(
            "youtube watch started: poll=%ss default_digest=%smin channels_file=%s chat_id=%s",
            self._settings.youtube_watch_interval_seconds,
            self._settings.youtube_watch_digest_interval_minutes,
            self._settings.youtube_watch_channels_file,
            self._chat_id(),
        )
        while True:
            try:
                await self.check_once()
            except Exception:
                logger.exception("youtube watch round failed")
            # Polls land lead seconds before each clock tick, so the one just
            # before the hour can prepare the digest and send it on the hour.
            await self._sleep(
                seconds_until_tick(
                    now_utc(),
                    self._settings.youtube_watch_interval_seconds,
                    self._settings.youtube_watch_digest_lead_seconds,
                )
            )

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
                self._round_errors[type(e).__name__] += 1
                logger.warning(
                    "youtube feed failed: channel=%s id=%s error=%s",
                    channel.name,
                    channel.channel_id,
                    str(e) or type(e).__name__,
                )
                return None

    async def _skip_reason(self, entry: FeedEntry, gate: asyncio.Semaphore) -> str | None:
        """'live', 'upcoming', '' to keep, None if unknown (retry next poll).
        Shorts are kept without a page fetch: they cannot be live streams."""
        if entry.is_short:
            return ""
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

    async def _refresh_subscribers(
        self, channel_id: str, state: WatchState, now: datetime, gate: asyncio.Semaphore
    ) -> None:
        ttl = timedelta(hours=self._settings.youtube_watch_subscriber_ttl_hours)
        if state.subscriber_count(channel_id, now, ttl) is not None:
            return
        async with gate:
            try:
                response = await self._client.get(_CHANNEL_URL.format(channel_id))
                response.raise_for_status()
            except httpx.HTTPError as e:
                logger.warning(
                    "youtube channel page failed: id=%s error=%s",
                    channel_id,
                    str(e) or type(e).__name__,
                )
                return
        count = parse_subscribers(response.text)
        if count is None:
            logger.warning("youtube subscriber count not found: id=%s", channel_id)
            return
        state.subscribers[channel_id] = {"count": count, "fetched_at": now.isoformat()}

    async def _poll(
        self, channels: list[WatchedChannel], state: WatchState, gate: asyncio.Semaphore
    ) -> int:
        """Poll every feed into state; return how many feeds failed."""
        feeds = await asyncio.gather(*(self._fetch_feed(c, gate) for c in channels))
        cutoff = now_utc() - timedelta(hours=self._settings.youtube_watch_max_age_hours)
        candidates: list[FeedEntry] = []
        seeded = failed = stale = 0
        for channel, entries in zip(channels, feeds, strict=True):
            if entries is None:
                failed += 1
                continue
            if not state.knows(channel.channel_id):
                state.mark(channel.channel_id, [e.video_id for e in entries])
                seeded += 1
                continue
            for entry in entries:
                if state.is_seen(channel.channel_id, entry.video_id):
                    continue
                if entry.published < cutoff:
                    state.mark(channel.channel_id, [entry.video_id])
                    stale += 1
                    continue
                candidates.append(entry)

        reasons = await asyncio.gather(*(self._skip_reason(e, gate) for e in candidates))
        queued = shorts = 0
        skipped: dict[str, int] = {}
        for entry, reason in zip(candidates, reasons, strict=True):
            if reason is None:
                continue
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
                state.mark(entry.channel_id, [entry.video_id])
                continue
            state.enqueue(entry)
            queued += 1
            shorts += entry.is_short
        logger.info(
            "youtube watch poll: channels=%d failed=%d seeded=%d stale=%d candidates=%d "
            "queued=%d shorts=%d skipped=%s pending=%d",
            len(channels),
            failed,
            seeded,
            stale,
            len(candidates),
            queued,
            shorts,
            skipped or "{}",
            len(state.pending),
        )
        return failed

    async def _send_digest(
        self,
        chat_id: str,
        digest: DigestSchedule,
        channels: list[WatchedChannel],
        state: WatchState,
        gate: asyncio.Semaphore,
        at: datetime | None = None,
    ) -> int:
        """Send one digest's share of the queue; channels are that digest's.
        With at, prepare everything first and hold the send until that moment
        (the slot boundary)."""
        by_id = {c.channel_id: c for c in channels}
        entries = [e for e in state.pending if e.channel_id in by_id]
        now = now_utc()
        if not entries:
            return 0

        channel_ids = sorted({e.channel_id for e in entries})
        await asyncio.gather(
            *(self._refresh_subscribers(cid, state, now, gate) for cid in channel_ids)
        )
        group_order: dict[str, int] = {}
        for channel in channels:
            group_order.setdefault(channel.group, len(group_order))
        entries.sort(key=lambda e: (group_order[by_id[e.channel_id].group], e.published))
        # Prepare every video card first: its translation gives the digest its
        # Chinese titles, and the cards are then ready to reply in the thread.
        prepared = await asyncio.gather(*(self._prepare(e, gate) for e in entries))
        items = [
            DigestItem(by_id[e.channel_id], e, state.cached_subscribers(e.channel_id), title)
            for e, (title, _) in zip(entries, prepared, strict=True)
        ]

        if at is not None:
            wait = (at - now_utc()).total_seconds()
            if wait > 0:
                await self._sleep(wait)
            now = at
        stamp = format_beijing(now, "%m-%d %H:%M")
        digest_ids: list[str] = []
        for card_json in build_digest_cards(items, stamp, digest.label):
            message_id = await self._sender.send_to_chat_returning_id(card_json, chat_id)
            if message_id is None:
                logger.error(
                    "youtube digest send failed; pending kept for next poll: digest=%s",
                    digest.label,
                )
                return 0
            digest_ids.append(message_id)
        # The digest is out: take its entries off the queue before the
        # per-video cards, so a crash below never repeats the digest.
        sent = {(e.channel_id, e.video_id) for e in entries}
        state.pending = [e for e in state.pending if (e.channel_id, e.video_id) not in sent]
        state.last_digests[digest.name] = now
        state.save()
        logger.info(
            "youtube digest sent: digest=%s videos=%d shorts=%d cards=%d chat_id=%s",
            digest.label,
            len(items),
            sum(1 for item in items if item.entry.is_short),
            len(digest_ids),
            chat_id,
        )

        root = digest_ids[0]
        failed = 0
        for item, (_, card_json) in zip(items, prepared, strict=True):
            if not card_json:
                failed += 1
                continue
            sent = (
                await self._sender.reply_in_thread(card_json, root)
                if root
                else await self._sender.send_to_chat(card_json, chat_id)
            )
            if not sent:
                failed += 1
                logger.error("youtube video card send failed: video=%s", item.entry.video_id)
        logger.info(
            "youtube video cards sent: ok=%d failed=%d root=%s", len(items) - failed, failed, root
        )
        return len(items)

    async def _prepare(self, entry: FeedEntry, gate: asyncio.Semaphore) -> tuple[str, str]:
        """(Chinese title or "", card JSON or "") for one video."""
        try:
            async with gate:
                meta, card_json, _ = await self._preparer.prepare_link_card(entry.url)
        except Exception:
            logger.exception("youtube card preparation failed: video=%s", entry.video_id)
            return "", ""
        return meta.translated_title.strip(), card_json

    async def _health(self, failed: int, total: int, timed_out: bool) -> None:
        """Alert once when most feeds keep failing round after round."""
        broken = timed_out or (total > 0 and failed * 10 >= total * 9)
        errors = dict(self._round_errors.most_common(3))
        self._round_errors.clear()
        if not broken:
            if self._health_alerted and self._failing_since is not None:
                await self._health_card(
                    "YouTube 提醒已恢复",
                    "**RSS 轮询已恢复正常，汇总会照常发出**\n"
                    f"**故障开始**\u3000{format_beijing(self._failing_since, '%m-%d %H:%M')}",
                    "green",
                )
            self._failed_rounds = 0
            self._failing_since = None
            self._health_alerted = False
            return
        self._failed_rounds += 1
        if self._failing_since is None:
            self._failing_since = now_utc()
        threshold = self._settings.youtube_watch_alert_after_rounds
        if self._health_alerted or self._failed_rounds < threshold:
            return
        detail = "轮询超时" if timed_out else f"{failed}/{total} 个频道失败"
        kinds = "、".join(f"{name} {count}" for name, count in errors.items()) or "无"
        self._health_alerted = await self._health_card(
            "YouTube 提醒轮询失败",
            "**连续多轮拉不到 RSS，汇总已暂停**\n"
            f"**最近一轮**\u3000{detail}\n"
            f"**连续失败**\u3000{self._failed_rounds} 轮\n"
            f"**首次失败**\u3000{format_beijing(self._failing_since, '%m-%d %H:%M')}\n"
            f"**错误类型**\u3000{kinds}\n"
            "**处理**\u3000查看远端日志 src.youtube_watch；每轮已重建连接，网络恢复后会自动恢复",
            "red",
        )

    async def _health_card(self, title: str, body: str, template: str) -> bool:
        chat_id = self._settings.effective_net_monitor_chat_id()
        if not chat_id:
            logger.warning("youtube watch health card skipped: no chat: %s", title)
            return False
        sent = await self._sender.send_to_chat(
            build_notice_card(title, body, template=template), chat_id
        )
        if sent:
            logger.info("youtube watch health card sent: %s chat_id=%s", title, chat_id)
        return sent

    async def check_once(self) -> int:
        """Poll once and, when a digest is due, send it. Return how many videos
        the digest announced (0 when none went out)."""
        if self._shared_client is not None:
            return await self._round()
        async with self._new_client() as client:
            self._round_client = client
            try:
                return await self._round()
            finally:
                self._round_client = None

    async def _round(self) -> int:
        chat_id = self._chat_id()
        if not chat_id:
            logger.warning("youtube watch skipped: no youtube_watch_chat_id or report_chat_id")
            return 0
        try:
            channels, digests = load_watch_list(
                self._settings.youtube_watch_channels_file,
                self._settings.youtube_watch_digest_interval_minutes,
            )
        except (OSError, yaml.YAMLError, ValueError, AttributeError) as e:
            logger.error("youtube watch list unreadable: %s", e)
            return 0
        state = WatchState(self._settings.youtube_watch_state_file)
        gate = asyncio.Semaphore(self._settings.youtube_watch_concurrency)
        timed_out = False
        failed = 0
        try:
            async with asyncio.timeout(self._settings.youtube_watch_poll_timeout_seconds):
                failed = await self._poll(channels, state, gate)
        except TimeoutError:
            timed_out = True
            logger.error(
                "youtube watch poll timed out after %ss",
                self._settings.youtube_watch_poll_timeout_seconds,
            )
        await self._health(failed, len(channels), timed_out)
        if timed_out:
            return 0
        known = {c.channel_id for c in channels}
        dropped = [e for e in state.pending if e.channel_id not in known]
        if dropped:
            logger.info("youtube watch dropped %d pending from removed channels", len(dropped))
            state.pending = [e for e in state.pending if e.channel_id in known]
        state.save()

        announced = 0
        for digest in digests:
            members = [c for c in channels if c.digest == digest.name]
            ids = {c.channel_id for c in members}
            if not any(e.channel_id in ids for e in state.pending):
                continue
            announced += await self._maybe_send(chat_id, digest, members, state, gate)
        return announced

    async def _maybe_send(
        self,
        chat_id: str,
        digest: DigestSchedule,
        channels: list[WatchedChannel],
        state: WatchState,
        gate: asyncio.Semaphore,
    ) -> int:
        """Send the digest when its slot is about to turn over (held until the
        boundary) or already has since its last send."""
        interval, offset = digest.interval_minutes, digest.offset_minutes
        now = now_utc()
        boundary = upcoming_boundary(
            now, interval, self._settings.youtube_watch_digest_lead_seconds, offset
        )
        last = state.last_for(digest.name)
        before_boundary = boundary is not None and (
            last is None or _slot(last, interval, offset) < _slot(boundary, interval, offset)
        )
        if before_boundary:
            announced = await self._send_digest(
                chat_id, digest, channels, state, gate, at=boundary
            )
        elif digest_due(now, last, interval, offset):
            announced = await self._send_digest(chat_id, digest, channels, state, gate)
        else:
            return 0
        state.save()
        return announced
