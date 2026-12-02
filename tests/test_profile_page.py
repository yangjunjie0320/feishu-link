import json

import httpx
import pytest
import respx

from src.card import build_card
from src.config import Settings
from src.dispatch import Dispatcher
from src.parsers.base import CardStatus, LinkMetadata, MediaType
from src.parsers.profile_page import (
    ProfilePageParser,
    page_canonical_url,
    page_kind,
    parse_subscriber_count,
)
from src.platforms import detect_platform

# Every "暂不支持这种内容链接" link in production logs, 2026-09-08 to 2026-12-02.
NOW_SUPPORTED = {
    "https://www.youtube.com/@Moon-Real/videos": "profile",
    "https://youtube.com/@sid_sanchez?si=VdIKGBaR12cfoAS3": "profile",
    "https://www.youtube.com/@CheXiaoBai/shorts": "profile",
    "https://www.youtube.com/@tiffanyferg/videos": "profile",
    "https://www.youtube.com/@urchineseunc/shorts": "profile",
    "https://www.youtube.com/@Crayon_Capital": "profile",
    "https://www.youtube.com/@kiki-k1l7n": "profile",
    "https://www.youtube.com/@LexClips/videos": "profile",
    "https://www.youtube.com/channel/UCsD2ZAnMwn8Q0ON1n1vwwRQ": "profile",
    "https://www.youtube.com/@grandillusions": "profile",
    "https://www.youtube.com/@kimpro828/shorts": "profile",
    "https://www.youtube.com/@Mimi_Kuo": "profile",
    "https://www.youtube.com/@DarkSilkYT": "profile",
    "https://www.youtube.com/@TheEVExpert-s2v": "profile",
    "https://www.youtube.com/@PeterHarrisonUK": "profile",
    "https://www.youtube.com/@itsxiaolin666": "profile",
    "https://space.bilibili.com/3546858704079503?spm_id_from=333.788.upinfo.head.click": "profile",
    "https://space.bilibili.com/3706938688801275?spm_id_from=333.1007.tianma.1-1-1.click": "profile",  # noqa: E501
    "https://space.bilibili.com/3546923162143149?spm_id_from=333.337.0.0": "profile",
    "https://space.bilibili.com/539418077/upload/video": "profile",
    "https://space.bilibili.com/286619020/dynamic": "profile",
    "http://youtube.com/post/UgkxvAcTLezog1GglnxgNh19yMexx519rEyv?si=hNQsfNEKWocz0AX6": "post",
    "https://x.com/i/grok/share/c40501a647a44cb2b3162b679d569af6": "post",
    "https://x.com/i/grok/share/90753e7456aa48a89dca83219bf14b1a": "post",
}
BLACKLISTED = [
    "https://www.instagram.com/fuguball/reels/",
    "https://www.instagram.com/rod.jvd?stkn=enVranFoNXhyd284",
    "https://instagram.com/zuni.hr?exln=aXRvd2ZnMTE0bzVy",
    "https://www.instagram.com/beanbean2wheels/",
    "https://www.instagram.com/physicsfun/",
    "https://www.instagram.com/stories/aleksey_mercedes/4022574699716022961?utm_source=ig_story_item_share&vrfl=M2wxOXltb3RxMDY0",
    "https://www.tiktok.com/@raciety?_r=1&_t=ZS-9A40LR0GI1W",
    "https://www.tiktok.com/@beanbean2wheels",
    "https://www.bilibili.com/opus/1251529663083184129?spm_id_from=333.1365.0.0",
    "https://www.bilibili.com/opus/1257121302468100098?spm_id_from=333.1365.0.0",
    "https://www.youtube.com/",
    "https://x.com/",
]
# Links that must keep their current handling.
CONTENT = [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ",
    "https://www.bilibili.com/video/BV1xx411c7mD",
    "https://b23.tv/abc123",
    "https://www.instagram.com/p/DYkarnvCH-O/",
    "https://www.instagram.com/reel/abc123/",
    "https://www.instagram.com/reels/abc123/",
    "https://x.com/author/status/123",
    "https://www.tiktok.com/@author/video/7380000000000000000",
    "https://www.tiktok.com/@author/photo/7380000000000000000",
    "https://vt.tiktok.com/ZSVwnH2J2/",
]


@pytest.mark.parametrize(("url", "kind"), NOW_SUPPORTED.items())
def test_formerly_unsupported_pages_are_classified(url: str, kind: str) -> None:
    assert page_kind(url, detect_platform(url)) == kind


@pytest.mark.parametrize("url", [*BLACKLISTED, *CONTENT])
def test_other_links_stay_content(url: str) -> None:
    assert page_kind(url, detect_platform(url)) == "content"


@pytest.mark.parametrize(
    ("url", "canonical"),
    [
        ("https://www.youtube.com/@CheXiaoBai/shorts", "https://www.youtube.com/@CheXiaoBai"),
        (
            "https://youtube.com/@sid_sanchez?si=VdIKGBaR12cfoAS3",
            "https://www.youtube.com/@sid_sanchez",
        ),
        (
            "https://www.youtube.com/channel/UCsD2ZAnMwn8Q0ON1n1vwwRQ",
            "https://www.youtube.com/channel/UCsD2ZAnMwn8Q0ON1n1vwwRQ",
        ),
        ("http://youtube.com/post/Ugkx1?si=x", "https://www.youtube.com/post/Ugkx1"),
        (
            "https://space.bilibili.com/539418077/upload/video?spm=1",
            "https://space.bilibili.com/539418077",
        ),
        ("https://twitter.com/i/grok/share/abc123", "https://x.com/i/grok/share/abc123"),
    ],
)
def test_page_canonical_url_drops_sub_pages_and_tracking(url: str, canonical: str) -> None:
    assert page_canonical_url(url, detect_platform(url)) == canonical


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("11.2万位订阅者", 112_000),
        ('"content":"⁨113K 位訂閱者⁩"', 113_000),
        ("47.8K 位訂閱者", 47_800),
        ("1.2M subscribers", 1_200_000),
        ("1,234 subscribers", 1_234),
        ("1 subscriber", 1),
        ("3.4億位訂閱者", 340_000_000),
        ("no count here", None),
    ],
)
def test_parse_subscriber_count(text: str, count: int | None) -> None:
    assert parse_subscriber_count(text) == count


def _channel_html(title: str, description: str, image: str, extra: str = "") -> str:
    return (
        f'<html><head><meta property="og:title" content="{title}">'
        f'<meta property="og:description" content="{description}">'
        f'<meta property="og:image" content="{image}">'
        f'<meta property="og:type" content="profile"></head><body>{extra}</body></html>'
    )


@respx.mock
async def test_youtube_channel_reads_page_metadata_and_subscribers() -> None:
    url = "https://www.youtube.com/@CheXiaoBai/shorts"
    respx.get(url).mock(
        return_value=httpx.Response(
            200,
            text=_channel_html(
                "车小白",
                "汽车知识与实用干货",
                "https://yt3.example/avatar.jpg",
                extra='{"subtitle":{"content":"@chexiaobai • 11.2万位订阅者"}} later 9.9万位订阅者',
            ),
        )
    )
    async with httpx.AsyncClient() as client:
        meta = await ProfilePageParser(client).parse(url)

    assert meta.title == "车小白"
    assert meta.description == "汽车知识与实用干货"
    assert meta.cover_url == "https://yt3.example/avatar.jpg"
    assert meta.follower_count == 112_000
    assert meta.media_type == MediaType.ARTICLE
    assert meta.page_kind == "profile"
    assert meta.canonical_url == "https://www.youtube.com/@CheXiaoBai"
    assert meta.site_name == "YouTube 频道"


@respx.mock
async def test_grok_share_drops_the_generic_x_icon() -> None:
    url = "https://x.com/i/grok/share/c40501a647a44cb2b3162b679d569af6"
    respx.get(url).mock(
        return_value=httpx.Response(
            200,
            text=_channel_html(
                "大陆人民币通过香港银行卡买美股的可靠方式",
                "可以，而且这是相对更干净的一种方式",
                "https://abs.twimg.com/responsive-web/client-web/icon-ios.77d25eba.png",
            ),
        )
    )
    async with httpx.AsyncClient() as client:
        meta = await ProfilePageParser(client).parse(url)

    assert meta.title == "大陆人民币通过香港银行卡买美股的可靠方式"
    assert meta.cover_url == ""
    assert meta.has_visual is False
    assert meta.page_kind == "post"
    assert meta.site_name == "Grok"
    assert meta.follower_count is None


@respx.mock
async def test_page_with_only_placeholder_metadata_is_an_error() -> None:
    url = "https://www.youtube.com/@ghost"
    respx.get(url).mock(return_value=httpx.Response(200, text="<html><head></head></html>"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(Exception, match="no public metadata"):
            await ProfilePageParser(client).parse(url)


@respx.mock
async def test_bilibili_space_reads_the_public_card_api() -> None:
    route = respx.get("https://api.bilibili.com/x/web-interface/card").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "message": "0",
                "data": {
                    "card": {
                        "name": "车祸警示录",
                        "face": "https://i2.hdslb.com/face.jpg",
                        "sign": "生命无二，警钟长鸣",
                        "fans": 2076194,
                    },
                    "follower": 2076194,
                },
            },
        )
    )
    url = "https://space.bilibili.com/539418077/upload/video?spm_id_from=1"
    async with httpx.AsyncClient() as client:
        meta = await ProfilePageParser(client).parse(url)

    assert route.calls.last.request.url.params["mid"] == "539418077"
    assert meta.title == "车祸警示录"
    assert meta.description == "生命无二，警钟长鸣"
    assert meta.cover_url == "https://i2.hdslb.com/face.jpg"
    assert meta.follower_count == 2076194
    assert meta.canonical_url == "https://space.bilibili.com/539418077"
    assert meta.site_name == "Bilibili 空间"


@respx.mock
async def test_bilibili_space_api_error_is_reported() -> None:
    respx.get("https://api.bilibili.com/x/web-interface/card").mock(
        return_value=httpx.Response(200, json={"code": -404, "message": "啥都木有"})
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(Exception, match="-404"):
            await ProfilePageParser(client).parse("https://space.bilibili.com/1")


@respx.mock
async def test_dispatcher_cards_a_channel_from_the_page_alone() -> None:
    url = "https://www.youtube.com/@DarkSilkYT"
    respx.get(url).mock(
        return_value=httpx.Response(
            200,
            text=_channel_html(
                "Dark Silk",
                "True crime storytelling",
                "https://yt3.example/dark.jpg",
                extra="47.8K subscribers",
            ),
        )
    )
    async with httpx.AsyncClient() as client:
        dispatcher = Dispatcher(Settings(cookie_refresh_enabled=False), client)
        result = await dispatcher.parse_card(url)

    assert result.status == CardStatus.COMPLETE
    assert result.sources == ["profile_page"]
    assert result.metadata.media_type == MediaType.ARTICLE
    assert result.metadata.follower_count == 47_800
    assert result.metadata.canonical_url == "https://www.youtube.com/@DarkSilkYT"


async def test_dispatcher_still_rejects_blacklist_candidates_as_unsupported() -> None:
    async with httpx.AsyncClient() as client:
        dispatcher = Dispatcher(Settings(cookie_refresh_enabled=False), client)
        for url in BLACKLISTED:
            assert (await dispatcher.parse_card(url)).status == CardStatus.UNSUPPORTED, url


def _card_text(meta: LinkMetadata) -> tuple[str, list[dict[str, object]]]:
    card = json.loads(build_card(meta))
    elements = card["elements"]
    text = json.dumps(elements, ensure_ascii=False)
    actions = [e for e in elements if e.get("tag") == "action"]
    return text, actions


def test_channel_card_leads_with_name_and_shows_subscribers_without_actions() -> None:
    meta = LinkMetadata(
        source_url="https://www.youtube.com/@CheXiaoBai/shorts",
        title="车小白",
        description="汽车知识与实用干货",
        platform="youtube",
        site_name="YouTube 频道",
        canonical_url="https://www.youtube.com/@CheXiaoBai",
        media_type=MediaType.ARTICLE,
        follower_count=112_000,
        page_kind="profile",
    )

    text, actions = _card_text(meta)

    assert "**[车小白](https://www.youtube.com/@CheXiaoBai)**" in text
    assert "订阅 11.2万" in text
    assert "汽车知识与实用干货" in text
    assert actions == []


def test_bilibili_space_card_says_fans() -> None:
    meta = LinkMetadata(
        source_url="https://space.bilibili.com/539418077",
        title="车祸警示录",
        platform="bilibili",
        site_name="Bilibili 空间",
        media_type=MediaType.ARTICLE,
        follower_count=2_076_194,
        page_kind="profile",
    )

    text, actions = _card_text(meta)

    assert "粉丝 207.6万" in text
    assert actions == []


def test_post_card_has_no_comment_button() -> None:
    meta = LinkMetadata(
        source_url="http://youtube.com/post/Ugkx1",
        title="帖子正文",
        description="帖子正文",
        platform="youtube",
        site_name="YouTube 社区",
        media_type=MediaType.ARTICLE,
        page_kind="post",
    )

    _, actions = _card_text(meta)

    assert actions == []


def test_example_config_blacklist_hits_only_the_hard_cases() -> None:
    settings = Settings.from_yaml("config.example.yaml")

    for url in BLACKLISTED:
        assert settings.is_blacklisted(url), url
    for url in [*NOW_SUPPORTED, *CONTENT]:
        assert not settings.is_blacklisted(url), url
