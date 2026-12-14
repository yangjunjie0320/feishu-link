import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from src.card import card_message_wire_size
from src.config import Settings
from src.parsers.base import LinkMetadata
from src.time_utils import format_beijing, now_utc
from src.youtube_watch import (
    DigestItem,
    DigestSchedule,
    FeedEntry,
    WatchedChannel,
    WatchState,
    YouTubeWatcher,
    build_digest_cards,
    digest_due,
    format_count_cn,
    live_flags,
    load_channels,
    load_watch_list,
    parse_feed,
    parse_subscribers,
    seconds_until_tick,
    upcoming_boundary,
)

FEED = "https://www.youtube.com/feeds/videos.xml"
WATCH = "https://www.youtube.com/watch"
CH_A = "UCaaaaaaaaaaaaaaaaaaaaaa"
CH_B = "UCbbbbbbbbbbbbbbbbbbbbbb"
CHANNEL_PAGE = "https://www.youtube.com/channel/{}"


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


_WORDS = {"K": "thousand", "M": "million", "B": "billion"}


def channel_page(subscribers: str) -> str:
    """A featured channel's count comes first; the channel's own header, the
    last pageHeaderViewModel, carries the spelled-out accessibility label."""
    number, suffix = (subscribers[:-1], subscribers[-1]) if subscribers[-1] in _WORDS else (
        subscribers, ""
    )
    label = f"{number} {_WORDS[suffix]}" if suffix else number
    featured = '"subtitle":{"content":"@other • 99M subscribers"},"label":"999 million subscribers"'
    return (
        f'"pageHeaderViewModel":{{}}...{featured}...'
        '"pageHeaderViewModel":{"metadata":{'
        f'"accessibilityLabel":"{label} subscribers, 12 videos"'
    )


def write_channels(path: Path) -> None:
    path.write_text(
        f"""
- group: 中国汽车
  channels:
    - {{id: {CH_A}, name: Alpha}}
- group: 电车科技
  channels:
    - {{id: {CH_B}, name: Beta}}
    - {{id: {CH_A}, name: Alpha again}}
""",
        encoding="utf-8",
    )


class FakePreparer:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.translations: dict[str, str] = {}
        self.broken: set[str] = set()

    async def prepare_link_card(self, url: str) -> tuple[LinkMetadata, str, bool]:
        self.urls.append(url)
        video_id = url.rstrip("/").rsplit("/", 1)[-1].rsplit("=", 1)[-1]
        if video_id in self.broken:
            raise RuntimeError("parse failed")
        meta = LinkMetadata(
            source_url=url,
            title=f"title {video_id}",
            translated_title=self.translations.get(video_id, ""),
            platform="youtube",
        )
        return meta, json.dumps({"card": video_id}), True


class FakeSender:
    def __init__(self, digest_id: str | None = "om_digest") -> None:
        self.digest_id = digest_id
        self.digests: list[str] = []
        self.replies: list[tuple[str, str]] = []
        self.notices: list[tuple[dict, str]] = []

    async def send_to_chat_returning_id(self, card_json: str, chat_id: str) -> str | None:
        assert chat_id == "oc_watch"
        if self.digest_id is not None:
            self.digests.append(card_json)
        return self.digest_id

    async def reply_in_thread(self, card_json: str, message_id: str) -> bool:
        self.replies.append((card_json, message_id))
        return True

    async def send_to_chat(self, card_json: str, chat_id: str) -> bool:
        self.notices.append((json.loads(card_json), chat_id))
        return True

    def notice_titles(self) -> list[str]:
        return [card["header"]["title"]["content"] for card, _ in self.notices]


@pytest.fixture
def setup(tmp_path: Path):
    channels = tmp_path / "youtube_watch.yaml"
    write_channels(channels)
    settings = Settings(
        youtube_watch_enabled=True,
        youtube_watch_chat_id="oc_watch",
        report_chat_id="oc_report",
        youtube_watch_channels_file=str(channels),
        youtube_watch_state_file=str(tmp_path / "state" / "youtube_watch.json"),
        # No pre-boundary hold here: tests run at any wall-clock time.
        youtube_watch_digest_lead_seconds=0,
    )
    preparer = FakePreparer()
    sender = FakeSender()
    watcher = YouTubeWatcher(
        settings, preparer, sender, client=httpx.AsyncClient(), sleep=no_sleep  # type: ignore[arg-type]
    )
    return settings, watcher, preparer, sender


async def no_sleep(_: float) -> None:
    return None


def mock_feeds(a: list[tuple[str, str, float, bool]], b: list[tuple[str, str, float, bool]]):
    respx.get(FEED, params={"channel_id": CH_A}).mock(
        return_value=httpx.Response(200, text=feed_xml(CH_A, a))
    )
    respx.get(FEED, params={"channel_id": CH_B}).mock(
        return_value=httpx.Response(200, text=feed_xml(CH_B, b))
    )


def mock_watch(video_id: str, **flags: bool) -> respx.Route:
    return respx.get(WATCH, params={"v": video_id}).mock(
        return_value=httpx.Response(200, text=watch_page(video_id, **flags))
    )


def mock_subscribers(a: str = "8.03M", b: str = "3.45K") -> tuple[respx.Route, respx.Route]:
    return (
        respx.get(CHANNEL_PAGE.format(CH_A)).mock(
            return_value=httpx.Response(200, text=channel_page(a))
        ),
        respx.get(CHANNEL_PAGE.format(CH_B)).mock(
            return_value=httpx.Response(200, text=channel_page(b))
        ),
    )


def set_last_digest(settings: Settings, when: datetime | None) -> None:
    path = Path(settings.youtube_watch_state_file)
    data = json.loads(path.read_text(encoding="utf-8"))
    # Written as a file from before digests were split: one time for all.
    data["last_digest"] = when.isoformat() if when else None
    data.pop("last_digests", None)
    data.pop("legacy_last_digest", None)
    path.write_text(json.dumps(data), encoding="utf-8")


def digest_lines(card_json: str) -> dict[str, list[str]]:
    card = json.loads(card_json)
    return {
        panel["header"]["title"]["content"].strip("*"): panel["elements"][0]["content"].split("\n")
        for panel in card["body"]["elements"]
    }


async def seed(watcher: YouTubeWatcher) -> None:
    mock_feeds([("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    await watcher.check_once()


# --- parsing and formatting -------------------------------------------------


def test_parse_feed_reads_entries_and_marks_shorts() -> None:
    entries = parse_feed(feed_xml(CH_A, [("v1", "One", 1, False), ("s1", "Short", 2, True)]))

    assert [e.video_id for e in entries] == ["v1", "s1"]
    assert entries[0].url == "https://www.youtube.com/watch?v=v1"
    assert entries[0].channel_id == CH_A
    assert entries[0].title == "One"
    assert not entries[0].is_short
    assert entries[1].is_short


def test_load_channels_reads_groups_and_keeps_first_for_duplicates(tmp_path: Path) -> None:
    path = tmp_path / "list.yaml"
    write_channels(path)

    channels = load_channels(path)

    assert [(c.channel_id, c.name, c.group) for c in channels] == [
        (CH_A, "Alpha", "中国汽车"),
        (CH_B, "Beta", "电车科技"),
    ]


def test_live_flags_only_read_the_pages_own_video() -> None:
    assert live_flags(watch_page("v1"), "v1") == (False, False)
    assert live_flags(watch_page("v1", live=True), "v1") == (True, False)
    assert live_flags(watch_page("v1", upcoming=True), "v1") == (False, True)
    assert live_flags("<html>consent</html>", "v1") is None


@pytest.mark.parametrize(
    ("text", "count"),
    [("8.03M", 8_030_000), ("3.45K", 3_450), ("960", 960), ("1.2B", 1_200_000_000)],
)
def test_parse_subscribers(text: str, count: int) -> None:
    assert parse_subscribers(channel_page(text)) == count


def test_parse_subscribers_missing() -> None:
    assert parse_subscribers("<html></html>") is None
    assert parse_subscribers('"content":"8.03M subscribers"') is None  # no header


def test_parse_subscribers_falls_back_to_short_form_in_header() -> None:
    page = '"pageHeaderViewModel":{"metadataParts":[{"text":{"content":"8.03M subscribers"}}]}'
    assert parse_subscribers(page) == 8_030_000


def test_parse_subscribers_ignores_channels_listed_before_the_header() -> None:
    assert parse_subscribers(channel_page("38K")) == 38_000


@pytest.mark.parametrize(
    ("count", "text"),
    [
        (8_030_000, "803万"),
        (32_000, "3.2万"),
        (60_700, "6.1万"),
        (10_000, "1万"),
        (3_450, "3450"),
        (125_000_000, "1.2亿"),
        (100_000_000, "1亿"),
    ],
)
def test_format_count_cn(count: int, text: str) -> None:
    assert format_count_cn(count) == text


def test_digest_due_turns_over_on_the_hour() -> None:
    last = datetime(2026, 12, 5, 14, 5, tzinfo=UTC)  # 22:05 Beijing

    assert digest_due(last, None, 60)
    assert not digest_due(last + timedelta(minutes=50), last, 60)  # 22:55
    assert digest_due(last + timedelta(minutes=56), last, 60)  # 23:01
    assert digest_due(last + timedelta(minutes=26), last, 30)  # 22:31


# --- state -------------------------------------------------------------------


def test_state_round_trips_and_caps(tmp_path: Path) -> None:
    path = tmp_path / "state" / "seen.json"
    state = WatchState(path)
    state.mark(CH_A, [f"v{i}" for i in range(60)])
    entry = FeedEntry("p1", CH_B, "Pending", "https://www.youtube.com/shorts/p1", now_utc())
    state.enqueue(entry)
    state.subscribers[CH_A] = {"count": 5, "fetched_at": now_utc().isoformat()}
    state.last_digest = now_utc()
    state.save()

    reloaded = WatchState(path)
    assert reloaded.is_seen(CH_A, "v59")
    assert not reloaded.is_seen(CH_A, "v0")
    assert reloaded.is_seen(CH_B, "p1")
    assert reloaded.pending == [entry]
    assert reloaded.cached_subscribers(CH_A) == 5
    assert reloaded.last_digest == state.last_digest
    assert list(path.parent.glob("*.tmp")) == []


def test_state_migrates_first_version_file(tmp_path: Path) -> None:
    path = tmp_path / "seen.json"
    path.write_text(json.dumps({CH_A: ["a1", "a2"]}), encoding="utf-8")

    state = WatchState(path)

    assert state.is_seen(CH_A, "a2")
    assert state.pending == []
    assert state.last_digest is None


def test_subscriber_cache_expires(tmp_path: Path) -> None:
    state = WatchState(tmp_path / "s.json")
    now = now_utc()
    state.subscribers[CH_A] = {"count": 7, "fetched_at": (now - timedelta(hours=25)).isoformat()}

    assert state.subscriber_count(CH_A, now, timedelta(hours=24)) is None
    assert state.subscriber_count(CH_A, now, timedelta(hours=26)) == 7
    assert state.cached_subscribers(CH_A) == 7


# --- digest card ---------------------------------------------------------------


def _item(
    channel: WatchedChannel,
    video_id: str,
    title: str,
    *,
    short: bool = False,
    subscribers: int | None = 32_000,
) -> DigestItem:
    url = (
        f"https://www.youtube.com/shorts/{video_id}"
        if short
        else f"https://www.youtube.com/watch?v={video_id}"
    )
    published = datetime(2026, 12, 5, 14, 41, tzinfo=UTC)  # 22:41 Beijing
    return DigestItem(
        channel, FeedEntry(video_id, channel.channel_id, title, url, published), subscribers
    )


def test_digest_card_folds_each_group_with_line_format() -> None:
    a = WatchedChannel(CH_A, "Kim Java", "电车科技")
    b = WatchedChannel(CH_B, "DPCcars", "新车速报")
    items = [
        _item(a, "v1", "Tesla Just Dropped a [BOMBSHELL]"),
        _item(a, "s1", "Short one", short=True, subscribers=None),
        _item(b, "v2", "Cybertruck", subscribers=440_000),
    ]

    (card_json,) = build_digest_cards(items, "12-05 23:00")

    card = json.loads(card_json)
    assert card["header"]["title"]["content"] == "YouTube 更新 3 条 · 12-05 23:00"
    assert all(p["expanded"] is False for p in card["body"]["elements"])
    assert digest_lines(card_json) == {
        "电车科技 · 2 条": [
            "- Kim Java · 3.2万 · 12-05 22:41 · "
            "[Tesla Just Dropped a ［BOMBSHELL］](https://www.youtube.com/watch?v=v1)",
            "- Kim Java · 12-05 22:41 · Shorts · [Short one](https://www.youtube.com/shorts/s1)",
        ],
        "新车速报 · 1 条": [
            "- DPCcars · 44万 · 12-05 22:41 · [Cybertruck](https://www.youtube.com/watch?v=v2)",
        ],
    }


def test_digest_splits_into_parts_that_fit() -> None:
    a = WatchedChannel(CH_A, "Alpha", "中国汽车")
    items = [_item(a, f"v{i}", "Very long title " * 12) for i in range(150)]

    cards = build_digest_cards(items, "12-05 23:00")

    assert len(cards) > 1
    assert all(card_message_wire_size(card) <= 24 * 1024 for card in cards)
    titles = [json.loads(card)["header"]["title"]["content"] for card in cards]
    assert titles[0] == f"YouTube 更新 150 条 · 12-05 23:00（1/{len(cards)}）"
    assert sum(len(lines) for card in cards for lines in digest_lines(card).values()) == 150


# --- watcher -------------------------------------------------------------------


@respx.mock
async def test_first_poll_seeds_without_queueing(setup) -> None:
    settings, watcher, preparer, sender = setup

    await seed(watcher)

    assert sender.digests == []
    assert preparer.urls == []
    assert WatchState(settings.youtube_watch_state_file).pending == []


@respx.mock
async def test_new_videos_and_shorts_go_out_in_one_digest_with_thread_cards(setup) -> None:
    settings, watcher, _preparer, sender = setup
    await seed(watcher)

    mock_feeds(
        [("a2", "Regular A2", 0.5, False), ("a1", "A1", 1, False)],
        [("bs", "Short B", 0.2, True), ("b1", "B1", 1, False)],
    )
    mock_watch("a2")
    mock_subscribers()

    assert await watcher.check_once() == 2

    (digest,) = sender.digests
    lines = digest_lines(digest)
    assert list(lines) == ["中国汽车 · 1 条", "电车科技 · 1 条"]
    assert lines["中国汽车 · 1 条"][0].startswith("- Alpha · 803万 · ")
    assert lines["中国汽车 · 1 条"][0].endswith("[Regular A2](https://www.youtube.com/watch?v=a2)")
    assert " · Shorts · [Short B](https://www.youtube.com/shorts/bs)" in lines["电车科技 · 1 条"][0]
    assert lines["电车科技 · 1 条"][0].startswith("- Beta · 3450 · ")
    assert sender.replies == [
        (json.dumps({"card": "a2"}), "om_digest"),
        (json.dumps({"card": "bs"}), "om_digest"),
    ]
    state = WatchState(settings.youtube_watch_state_file)
    assert state.pending == []
    assert state.last_digest is not None
    assert state.is_seen(CH_A, "a2")


@respx.mock
async def test_polls_only_queue_until_the_next_slot(setup) -> None:
    settings, watcher, _, sender = setup
    await seed(watcher)
    set_last_digest(settings, now_utc())

    mock_feeds([("a2", "A2", 0.1, False), ("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    mock_watch("a2")
    mock_subscribers()

    assert await watcher.check_once() == 0
    assert sender.digests == []
    assert [e.video_id for e in WatchState(settings.youtube_watch_state_file).pending] == ["a2"]

    # Restarted process, same queue: once the slot turns over the digest goes out.
    set_last_digest(settings, now_utc() - timedelta(hours=2))
    watcher2 = YouTubeWatcher(settings, FakePreparer(), sender, client=httpx.AsyncClient())  # type: ignore[arg-type]
    assert await watcher2.check_once() == 1
    assert len(sender.digests) == 1


@respx.mock
async def test_live_and_upcoming_are_skipped_and_stale_is_ignored(setup) -> None:
    settings, watcher, _, sender = setup
    await seed(watcher)

    mock_feeds(
        [("l1", "Live", 0.1, False), ("a1", "A1", 1, False)],
        [("u1", "Upcoming", 0.1, False), ("old", "Old", 48, False), ("b1", "B1", 1, False)],
    )
    mock_watch("l1", live=True)
    mock_watch("u1", upcoming=True)

    assert await watcher.check_once() == 0

    assert sender.digests == []
    state = WatchState(settings.youtube_watch_state_file)
    assert state.pending == []
    assert state.is_seen(CH_A, "l1")
    assert state.is_seen(CH_B, "u1")
    assert state.is_seen(CH_B, "old")


@respx.mock
async def test_unknown_live_status_is_retried_next_poll(setup) -> None:
    settings, watcher, _, _ = setup
    await seed(watcher)

    mock_feeds([("a2", "A2", 0.1, False), ("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    route = respx.get(WATCH, params={"v": "a2"}).mock(return_value=httpx.Response(500))
    mock_subscribers()

    assert await watcher.check_once() == 0
    assert not WatchState(settings.youtube_watch_state_file).is_seen(CH_A, "a2")

    route.mock(return_value=httpx.Response(200, text=watch_page("a2")))
    assert await watcher.check_once() == 1


@respx.mock
async def test_failed_digest_keeps_the_queue(setup) -> None:
    settings, watcher, _, sender = setup
    await seed(watcher)
    sender.digest_id = None

    mock_feeds([("a2", "A2", 0.1, False), ("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    mock_watch("a2")
    mock_subscribers()

    assert await watcher.check_once() == 0
    assert sender.replies == []
    state = WatchState(settings.youtube_watch_state_file)
    assert [e.video_id for e in state.pending] == ["a2"]
    assert state.last_digest is None

    sender.digest_id = "om_retry"
    assert await watcher.check_once() == 1
    assert sender.replies == [(json.dumps({"card": "a2"}), "om_retry")]


@respx.mock
async def test_subscriber_cache_skips_fresh_channels_and_tolerates_failures(setup) -> None:
    settings, watcher, _, sender = setup
    await seed(watcher)
    state = WatchState(settings.youtube_watch_state_file)
    state.subscribers[CH_A] = {"count": 1_500_000, "fetched_at": now_utc().isoformat()}
    state.save()

    mock_feeds(
        [("a2", "A2", 0.1, False), ("a1", "A1", 1, False)],
        [("b2", "B2", 0.1, False), ("b1", "B1", 1, False)],
    )
    mock_watch("a2")
    mock_watch("b2")
    page_a = respx.get(CHANNEL_PAGE.format(CH_A)).mock(return_value=httpx.Response(200))
    respx.get(CHANNEL_PAGE.format(CH_B)).mock(return_value=httpx.Response(503))

    assert await watcher.check_once() == 2

    assert not page_a.called
    lines = digest_lines(sender.digests[0])
    assert lines["中国汽车 · 1 条"][0].startswith("- Alpha · 150万 · ")
    assert lines["电车科技 · 1 条"][0].startswith("- Beta · 12-")


@respx.mock
async def test_pending_from_removed_channel_is_dropped(setup) -> None:
    settings, watcher, _, sender = setup
    await seed(watcher)
    state = WatchState(settings.youtube_watch_state_file)
    gone = "UCgggggggggggggggggggggg"
    state.mark(gone, ["g0"])
    state.enqueue(FeedEntry("g1", gone, "Gone", "https://www.youtube.com/watch?v=g1", now_utc()))
    state.save()

    mock_feeds([("a1", "A1", 1, False)], [("b1", "B1", 1, False)])

    assert await watcher.check_once() == 0
    assert sender.digests == []
    assert WatchState(settings.youtube_watch_state_file).pending == []


@respx.mock
async def test_one_failing_feed_does_not_block_others(setup) -> None:
    _, watcher, _, sender = setup
    await seed(watcher)

    respx.get(FEED, params={"channel_id": CH_A}).mock(return_value=httpx.Response(404))
    respx.get(FEED, params={"channel_id": CH_B}).mock(
        return_value=httpx.Response(
            200, text=feed_xml(CH_B, [("b2", "B2", 0.1, False), ("b1", "B1", 1, False)])
        )
    )
    mock_watch("b2")
    mock_subscribers()

    assert await watcher.check_once() == 1
    assert len(sender.replies) == 1


@respx.mock
async def test_digest_uses_chinese_titles_and_falls_back_to_original(setup) -> None:
    _, watcher, preparer, sender = setup
    await seed(watcher)
    preparer.translations = {"a2": "这辆 400 马力的电动拖车"}
    preparer.broken = {"b2"}

    mock_feeds(
        [("a2", "This 400 HP Electric Trailer", 0.5, False), ("a1", "A1", 1, False)],
        [("b2", "Kilowatt Half Hour", 0.2, False), ("b1", "B1", 1, False)],
    )
    mock_watch("a2")
    mock_watch("b2")
    mock_subscribers()

    assert await watcher.check_once() == 2

    lines = digest_lines(sender.digests[0])
    assert lines["中国汽车 · 1 条"][0].endswith(
        "[这辆 400 马力的电动拖车](https://www.youtube.com/watch?v=a2)"
    )
    assert "This 400 HP" not in sender.digests[0]
    # Preparation failed: still listed under its original title, but no card.
    assert lines["电车科技 · 1 条"][0].endswith(
        "[Kilowatt Half Hour](https://www.youtube.com/watch?v=b2)"
    )
    assert sender.replies == [(json.dumps({"card": "a2"}), "om_digest")]


# --- clock alignment -----------------------------------------------------------


def test_seconds_until_tick_lands_lead_seconds_before_each_tick() -> None:
    at = datetime(2026, 12, 6, 16, 56, 30, tzinfo=UTC)  # 00:56:30 Beijing
    assert seconds_until_tick(at, 600, 180) == 30  # next poll 00:57:00
    assert seconds_until_tick(at.replace(minute=57, second=0), 600, 180) == 600
    assert seconds_until_tick(at, 600) == 210  # unshifted: 01:00:00


def test_upcoming_boundary_only_inside_the_lead_window() -> None:
    hour = datetime(2026, 12, 6, 17, 0, tzinfo=UTC)
    assert upcoming_boundary(hour - timedelta(seconds=130), 60, 180) == hour
    assert upcoming_boundary(hour - timedelta(minutes=10), 60, 180) is None
    assert upcoming_boundary(hour - timedelta(seconds=130), 60, 0) is None


@respx.mock
async def test_poll_before_the_hour_holds_the_digest_until_the_hour(
    setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, watcher, _, sender = setup
    await seed(watcher)
    settings.youtube_watch_digest_lead_seconds = 180
    hour = datetime.fromtimestamp((now_utc().timestamp() // 3600 + 1) * 3600, tz=UTC)
    fake_now = hour - timedelta(seconds=120)
    monkeypatch.setattr("src.youtube_watch.now_utc", lambda: fake_now)
    set_last_digest(settings, hour - timedelta(minutes=30))
    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    watcher._sleep = record
    mock_feeds([("a2", "A2", 0.1, False), ("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    mock_watch("a2")
    mock_subscribers()

    assert await watcher.check_once() == 1

    assert waits == [120.0]
    title = json.loads(sender.digests[0])["header"]["title"]["content"]
    assert title.endswith(format_beijing(hour, "%m-%d %H:%M"))
    assert WatchState(settings.youtube_watch_state_file).last_digest == hour


# --- round health --------------------------------------------------------------


@respx.mock
async def test_alerts_after_three_broken_rounds_then_recovers(setup) -> None:
    _, watcher, _, sender = setup
    await seed(watcher)

    respx.get(FEED, params={"channel_id": CH_A}).mock(side_effect=httpx.PoolTimeout("pool"))
    respx.get(FEED, params={"channel_id": CH_B}).mock(side_effect=httpx.ConnectError("down"))
    for _ in range(2):
        await watcher.check_once()
    assert sender.notices == []
    await watcher.check_once()
    await watcher.check_once()

    assert sender.notice_titles() == ["YouTube 提醒轮询失败"]
    card, chat_id = sender.notices[0]
    assert chat_id == "oc_report"
    body = card["body"]["elements"][0]["content"]
    assert "2/2 个频道失败" in body
    assert "PoolTimeout 1" in body and "ConnectError 1" in body
    assert "**连续失败**\u30003 轮" in body

    mock_feeds([("a1", "A1", 1, False)], [("b1", "B1", 1, False)])
    await watcher.check_once()
    assert sender.notice_titles() == ["YouTube 提醒轮询失败", "YouTube 提醒已恢复"]


async def test_hung_poll_times_out_and_counts_as_broken(setup) -> None:
    settings, watcher, _, sender = setup
    settings.youtube_watch_poll_timeout_seconds = 0.01
    settings.youtube_watch_alert_after_rounds = 1

    async def hang(*args, **kwargs) -> int:
        await asyncio.sleep(5)
        return 0

    watcher._poll = hang
    assert await watcher.check_once() == 0
    assert "轮询超时" in sender.notices[0][0]["body"]["elements"][0]["content"]


@respx.mock
async def test_each_round_uses_and_closes_a_fresh_client(setup) -> None:
    settings, _, preparer, sender = setup
    watcher = YouTubeWatcher(settings, preparer, sender, sleep=no_sleep)  # type: ignore[arg-type]
    made: list[httpx.AsyncClient] = []
    original = watcher._new_client

    def tracking() -> httpx.AsyncClient:
        client = original()
        made.append(client)
        return client

    watcher._new_client = tracking
    mock_feeds([("a1", "A1", 1, False)], [("b1", "B1", 1, False)])

    await watcher.check_once()
    await watcher.check_once()

    assert len(made) == 2
    assert made[0] is not made[1]
    assert all(client.is_closed for client in made)


# --- digests split by category ---------------------------------------------------


def write_digests(path: Path) -> None:
    path.write_text(
        f"""
- digest: 汽车相关
  every_hours: 3
  offset_hours: 0
  groups:
    - group: 中国汽车
      channels:
        - {{id: {CH_A}, name: Alpha}}
- digest: 思想商业
  every_hours: 3
  offset_hours: 2
  groups:
    - group: 思想商业
      channels:
        - {{id: {CH_B}, name: Beta}}
        - {{id: {CH_A}, name: Alpha again}}
""",
        encoding="utf-8",
    )


def test_load_watch_list_reads_digests_and_keeps_first_channel(tmp_path: Path) -> None:
    path = tmp_path / "watch.yaml"
    write_digests(path)

    channels, digests = load_watch_list(path)

    assert digests == [DigestSchedule("汽车相关", 180, 0), DigestSchedule("思想商业", 180, 120)]
    assert [(c.channel_id, c.group, c.digest) for c in channels] == [
        (CH_A, "中国汽车", "汽车相关"),
        (CH_B, "思想商业", "思想商业"),
    ]


def test_load_watch_list_bare_groups_form_the_default_digest(tmp_path: Path) -> None:
    path = tmp_path / "watch.yaml"
    write_channels(path)

    channels, digests = load_watch_list(path, 60)

    assert digests == [DigestSchedule("", 60, 0)]
    assert {c.digest for c in channels} == {""}
    assert digests[0].label == "更新"


@pytest.mark.parametrize(
    ("schedule", "message"),
    [
        ("every_hours: 5", "divide 24"),
        ("every_hours: 3\n  offset_hours: 3", "offset_hours"),
        ("every_hours: x", "integers"),
    ],
)
def test_load_watch_list_rejects_bad_schedules(
    tmp_path: Path, schedule: str, message: str
) -> None:
    path = tmp_path / "watch.yaml"
    path.write_text(f"- digest: X\n  {schedule}\n  groups: []\n", encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        load_watch_list(path)


def test_digest_slots_follow_the_beijing_clock_with_offset() -> None:
    # every 3 hours, offset 1: turns over at Beijing 01:00, 04:00, ... 13:00
    last = datetime(2026, 12, 14, 2, 5, tzinfo=UTC)  # 10:05 Beijing
    assert not digest_due(datetime(2026, 12, 14, 4, 59, tzinfo=UTC), last, 180, 60)  # 12:59
    assert digest_due(datetime(2026, 12, 14, 5, 1, tzinfo=UTC), last, 180, 60)  # 13:01

    lead = timedelta(seconds=120)
    ten = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)  # 10:00 Beijing
    assert upcoming_boundary(ten - lead, 180, 180, 60) == ten
    assert upcoming_boundary(ten - lead, 180, 180, 0) is None
    noon = datetime(2026, 12, 14, 4, 0, tzinfo=UTC)  # 12:00 Beijing
    assert upcoming_boundary(noon - lead, 180, 180, 0) == noon
    assert upcoming_boundary(noon - lead, 180, 180, 60) is None


def test_state_keeps_a_time_per_digest_and_falls_back_to_the_old_one(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    old = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)
    path.write_text(json.dumps({"seen": {}, "last_digest": old.isoformat()}), encoding="utf-8")

    state = WatchState(path)
    assert state.last_for("汽车相关") == old
    newer = old + timedelta(hours=1)
    state.last_digests["汽车相关"] = newer
    state.save()

    reloaded = WatchState(path)
    assert reloaded.last_for("汽车相关") == newer
    assert reloaded.last_for("思想商业") == old
    # Code from before the split reads the latest send after a rollback.
    assert json.loads(path.read_text(encoding="utf-8"))["last_digest"] == newer.isoformat()


@respx.mock
async def test_each_digest_goes_out_in_its_own_slot(
    setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, watcher, _, sender = setup
    write_digests(Path(settings.youtube_watch_channels_file))
    await seed(watcher)

    # The next Beijing 00:00/03:00/... boundary: the car digest's slot turns over.
    shift = 8 * 3600
    car_hour = datetime.fromtimestamp(
        ((now_utc().timestamp() + shift) // 10800 + 1) * 10800 - shift, tz=UTC
    )
    fake_now = car_hour + timedelta(seconds=60)
    monkeypatch.setattr("src.youtube_watch.now_utc", lambda: fake_now)
    set_last_digest(settings, car_hour - timedelta(minutes=10))
    mock_feeds([("a2", "A2", 0.1, False), ("a1", "A1", 1, False)], [("bs", "BS", 0.1, True)])
    mock_watch("a2")
    mock_subscribers()

    assert await watcher.check_once() == 1

    (car,) = sender.digests
    assert json.loads(car)["header"]["title"]["content"].startswith("YouTube 汽车相关 1 条 · ")
    assert list(digest_lines(car)) == ["中国汽车 · 1 条"]
    state = WatchState(settings.youtube_watch_state_file)
    assert [e.video_id for e in state.pending] == ["bs"]
    assert state.last_for("汽车相关") == fake_now

    # An hour later nothing turns over; two hours later the 思想商业 slot does.
    fake_now = car_hour + timedelta(hours=1, seconds=60)
    assert await watcher.check_once() == 0
    fake_now = car_hour + timedelta(hours=2, seconds=60)
    assert await watcher.check_once() == 1

    thought = sender.digests[1]
    assert json.loads(thought)["header"]["title"]["content"].startswith("YouTube 思想商业 1 条")
    assert list(digest_lines(thought)) == ["思想商业 · 1 条"]
    assert WatchState(settings.youtube_watch_state_file).pending == []


@respx.mock
async def test_digests_sharing_a_boundary_all_go_out_after_migration(
    setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, watcher, _, sender = setup
    path = Path(settings.youtube_watch_channels_file)
    write_digests(path)
    path.write_text(path.read_text(encoding="utf-8").replace("offset_hours: 2", "offset_hours: 0"))
    await seed(watcher)

    shift = 8 * 3600
    hour = datetime.fromtimestamp(
        ((now_utc().timestamp() + shift) // 10800 + 1) * 10800 - shift, tz=UTC
    )
    fake_now = hour + timedelta(seconds=60)
    monkeypatch.setattr("src.youtube_watch.now_utc", lambda: fake_now)
    set_last_digest(settings, hour - timedelta(minutes=10))
    mock_feeds([("a2", "A2", 0.1, False), ("a1", "A1", 1, False)], [("bs", "BS", 0.1, True)])
    mock_watch("a2")
    mock_subscribers()

    assert await watcher.check_once() == 2

    titles = [json.loads(card)["header"]["title"]["content"] for card in sender.digests]
    assert [t.split(" · ")[0] for t in titles] == ["YouTube 汽车相关 1 条", "YouTube 思想商业 1 条"]
