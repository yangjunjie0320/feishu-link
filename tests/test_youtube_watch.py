import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from src.card import card_message_wire_size
from src.config import Settings
from src.parsers.base import LinkMetadata
from src.time_utils import now_utc
from src.youtube_watch import (
    DigestItem,
    FeedEntry,
    SeenStore,
    WatchedChannel,
    YouTubeWatcher,
    build_digest_cards,
    live_flags,
    load_channels,
    parse_feed,
)

FEED = "https://www.youtube.com/feeds/videos.xml"
WATCH = "https://www.youtube.com/watch"
CH_A = "UCaaaaaaaaaaaaaaaaaaaaaa"
CH_B = "UCbbbbbbbbbbbbbbbbbbbbbb"


def feed_xml(channel_id: str, entries: list[tuple[str, str, float, bool]]) -> str:
    """entries: (video_id, title, hours_ago, is_short)."""
    parts = []
    for video_id, title, hours_ago, is_short in entries:
        published = (now_utc() - timedelta(hours=hours_ago)).isoformat()
        href = (
            f"https://www.youtube.com/shorts/{video_id}"
            if is_short
            else f"https://www.youtube.com/watch?v={video_id}"
        )
        parts.append(
            f"<entry><yt:videoId>{video_id}</yt:videoId><yt:channelId>{channel_id}</yt:channelId>"
            f'<title>{title}</title><link rel="alternate" href="{href}"/>'
            f"<published>{published}</published></entry>"
        )
    return (
        '<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
        'xmlns="http://www.w3.org/2005/Atom">' + "".join(parts) + "</feed>"
    )


def watch_page(video_id: str, *, live: bool = False, upcoming: bool = False) -> str:
    details = f'"videoDetails":{{"videoId":"{video_id}","isLiveContent":{str(live).lower()}'
    if upcoming:
        details += ',"isUpcoming":true'
    # A related video further down must not leak its flags into the result.
    return details + "}" + " " * 40_000 + '"isUpcoming":true,"isLiveContent":true'


def write_channels(path: Path) -> None:
    path.write_text(
        f"""
- desk: 思想与评论
  category: 商业与公司
  channels:
    - {{id: {CH_A}, name: Alpha}}
- desk: 汽车内容
  category: 泛汽车
  channels:
    - {{id: {CH_B}, name: Beta}}
    - {{id: {CH_A}, name: Alpha again}}
""",
        encoding="utf-8",
    )


class FakePreparer:
    def __init__(self) -> None:
        self.urls: list[str] = []

    async def prepare_link_card(self, url: str) -> tuple[LinkMetadata, str, bool]:
        self.urls.append(url)
        video_id = url.rsplit("=", 1)[-1]
        meta = LinkMetadata(
            source_url=url,
            title=f"title {video_id}",
            translated_title=f"标题 {video_id}",
            platform="youtube",
        )
        return meta, json.dumps({"card": video_id}), True


def make_sender(digest_id: str | None = "om_digest") -> AsyncMock:
    sender = AsyncMock()
    sender.send_to_chat_returning_id = AsyncMock(return_value=digest_id)
    sender.reply_in_thread = AsyncMock(return_value=True)
    sender.send_to_chat = AsyncMock(return_value=True)
    return sender


@pytest.fixture
def setup(tmp_path: Path):
    channels = tmp_path / "youtube_watch.yaml"
    write_channels(channels)
    settings = Settings(
        youtube_watch_enabled=True,
        report_chat_id="oc_report",
        youtube_watch_channels_file=str(channels),
        youtube_watch_state_file=str(tmp_path / "state" / "youtube_watch.json"),
    )
    preparer = FakePreparer()
    sender = make_sender()
    watcher = YouTubeWatcher(settings, preparer, sender, client=httpx.AsyncClient())
    return settings, watcher, preparer, sender


def mock_feeds(a: list[tuple[str, str, float, bool]], b: list[tuple[str, str, float, bool]]):
    respx.get(FEED, params={"channel_id": CH_A}).mock(
        return_value=httpx.Response(200, text=feed_xml(CH_A, a))
    )
    respx.get(FEED, params={"channel_id": CH_B}).mock(
        return_value=httpx.Response(200, text=feed_xml(CH_B, b))
    )


def test_parse_feed_reads_entries_and_marks_shorts() -> None:
    entries = parse_feed(feed_xml(CH_A, [("v1", "One", 1, False), ("s1", "Short", 2, True)]))

    assert [e.video_id for e in entries] == ["v1", "s1"]
    assert entries[0].url == "https://www.youtube.com/watch?v=v1"
    assert entries[0].channel_id == CH_A
    assert entries[0].title == "One"
    assert not entries[0].is_short
    assert entries[1].is_short


def test_load_channels_keeps_first_group_for_duplicates(tmp_path: Path) -> None:
    path = tmp_path / "list.yaml"
    write_channels(path)

    channels = load_channels(path)

    assert [(c.channel_id, c.name, c.category) for c in channels] == [
        (CH_A, "Alpha", "商业与公司"),
        (CH_B, "Beta", "泛汽车"),
    ]


def test_live_flags_only_read_the_pages_own_video() -> None:
    assert live_flags(watch_page("v1"), "v1") == (False, False)
    assert live_flags(watch_page("v1", live=True), "v1") == (True, False)
    assert live_flags(watch_page("v1", upcoming=True), "v1") == (False, True)
    assert live_flags("<html>consent</html>", "v1") is None


def test_seen_store_round_trips_and_caps(tmp_path: Path) -> None:
    path = tmp_path / "state" / "seen.json"
    store = SeenStore(path)
    store.mark(CH_A, [f"v{i}" for i in range(60)])
    store.save()

    reloaded = SeenStore(path)
    assert reloaded.knows(CH_A)
    assert reloaded.seen(CH_A, "v59")
    assert not reloaded.seen(CH_A, "v0")
    assert not reloaded.knows(CH_B)
    assert list(path.parent.glob("*.tmp")) == []


def test_digest_groups_by_desk_and_links_titles() -> None:
    a = WatchedChannel(CH_A, "Alpha", "思想与评论", "商业与公司")
    entry = FeedEntry("v1", CH_A, "One", "https://www.youtube.com/watch?v=v1", now_utc())

    cards = build_digest_cards([DigestItem(a, entry, "标题 [一]")], "12-05 21:40")

    card = json.loads(cards[0])
    assert card["header"]["title"]["content"] == "YouTube 更新 1 条 · 12-05 21:40"
    body = card["body"]["elements"][0]["content"]
    assert "**思想与评论 · 商业与公司**" in body
    assert "- Alpha · [标题 ［一］](https://www.youtube.com/watch?v=v1)" in body


def test_digest_splits_into_parts_that_fit() -> None:
    a = WatchedChannel(CH_A, "Alpha", "思想与评论", "商业与公司")
    items = [
        DigestItem(
            a,
            FeedEntry(f"v{i}", CH_A, "t", f"https://www.youtube.com/watch?v=v{i}", now_utc()),
            "很长的标题" * 20,
        )
        for i in range(120)
    ]

    cards = build_digest_cards(items, "12-05 21:40")

    assert len(cards) > 1
    assert all(card_message_wire_size(card) <= 24 * 1024 for card in cards)
    titles = [json.loads(card)["header"]["title"]["content"] for card in cards]
    assert titles[0] == f"YouTube 更新 120 条 · 12-05 21:40（1/{len(cards)}）"
    bodies = "".join(json.loads(card)["body"]["elements"][0]["content"] for card in cards)
    assert bodies.count("- Alpha · ") == 120


@respx.mock
async def test_first_round_seeds_without_sending(setup) -> None:
    _, watcher, preparer, sender = setup
    mock_feeds([("a1", "A1", 1, False)], [("b1", "B1", 1, False)])

    assert await watcher.check_once() == 0

    sender.send_to_chat_returning_id.assert_not_awaited()
    assert preparer.urls == []


@respx.mock
async def test_new_regular_video_sends_digest_then_thread_card(setup) -> None:
    settings, watcher, _preparer, sender = setup
    mock_feeds([("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    await watcher.check_once()

    mock_feeds([("a2", "A2", 0.1, False), ("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    respx.get(WATCH, params={"v": "a2"}).mock(
        return_value=httpx.Response(200, text=watch_page("a2"))
    )

    assert await watcher.check_once() == 1

    digest, chat_id = sender.send_to_chat_returning_id.await_args.args
    assert chat_id == "oc_report"
    body = json.loads(digest)["body"]["elements"][0]["content"]
    assert "- Alpha · [标题 a2](https://www.youtube.com/watch?v=a2)" in body
    sender.reply_in_thread.assert_awaited_once_with(json.dumps({"card": "a2"}), "om_digest")
    assert SeenStore(settings.youtube_watch_state_file).seen(CH_A, "a2")

    # Already announced: the next round stays quiet.
    sender.send_to_chat_returning_id.reset_mock()
    assert await watcher.check_once() == 0
    sender.send_to_chat_returning_id.assert_not_awaited()


@respx.mock
async def test_shorts_live_upcoming_and_stale_are_skipped(setup) -> None:
    settings, watcher, _preparer, sender = setup
    mock_feeds([("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    await watcher.check_once()

    mock_feeds(
        [("s1", "Short", 0.1, True), ("l1", "Live", 0.1, False), ("a1", "A1", 1, False)],
        [("u1", "Upcoming", 0.1, False), ("old", "Old", 48, False), ("b1", "B1", 1, False)],
    )
    respx.get(WATCH, params={"v": "l1"}).mock(
        return_value=httpx.Response(200, text=watch_page("l1", live=True))
    )
    respx.get(WATCH, params={"v": "u1"}).mock(
        return_value=httpx.Response(200, text=watch_page("u1", upcoming=True))
    )

    assert await watcher.check_once() == 0

    sender.send_to_chat_returning_id.assert_not_awaited()
    store = SeenStore(settings.youtube_watch_state_file)
    assert all(store.seen(CH_A, v) for v in ("s1", "l1"))
    assert all(store.seen(CH_B, v) for v in ("u1", "old"))


@respx.mock
async def test_unknown_live_status_is_retried_next_round(setup) -> None:
    settings, watcher, _, _sender = setup
    mock_feeds([("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    await watcher.check_once()

    mock_feeds([("a2", "A2", 0.1, False), ("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    route = respx.get(WATCH, params={"v": "a2"})
    route.mock(return_value=httpx.Response(500))

    assert await watcher.check_once() == 0
    assert not SeenStore(settings.youtube_watch_state_file).seen(CH_A, "a2")

    route.mock(return_value=httpx.Response(200, text=watch_page("a2")))
    assert await watcher.check_once() == 1


@respx.mock
async def test_failed_digest_is_retried_and_sends_no_cards(setup) -> None:
    settings, watcher, _, sender = setup
    mock_feeds([("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    await watcher.check_once()

    mock_feeds([("a2", "A2", 0.1, False), ("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    respx.get(WATCH, params={"v": "a2"}).mock(
        return_value=httpx.Response(200, text=watch_page("a2"))
    )
    sender.send_to_chat_returning_id.return_value = None

    assert await watcher.check_once() == 0
    sender.reply_in_thread.assert_not_awaited()
    assert not SeenStore(settings.youtube_watch_state_file).seen(CH_A, "a2")


@respx.mock
async def test_one_failing_feed_does_not_block_others(setup) -> None:
    _, watcher, _, sender = setup
    mock_feeds([("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    await watcher.check_once()

    respx.get(FEED, params={"channel_id": CH_A}).mock(return_value=httpx.Response(404))
    respx.get(FEED, params={"channel_id": CH_B}).mock(
        return_value=httpx.Response(
            200, text=feed_xml(CH_B, [("b2", "B2", 0.1, False), ("b1", "B1", 1, False)])
        )
    )
    respx.get(WATCH, params={"v": "b2"}).mock(
        return_value=httpx.Response(200, text=watch_page("b2"))
    )

    assert await watcher.check_once() == 1
    sender.reply_in_thread.assert_awaited_once()
