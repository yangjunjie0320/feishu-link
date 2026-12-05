import json
from datetime import UTC, datetime, timedelta

import pytest

import src.cookie_alert as cookie_alert
from src.config import Settings
from src.cookie_alert import CookieAlerter
from src.cookie_refresh import RefreshOutcome

START = datetime(2026, 12, 6, 1, 0, tzinfo=UTC)  # 09:00 Beijing


class FakeSender:
    def __init__(self) -> None:
        self.cards: list[tuple[dict, str]] = []
        self.fail = False

    async def send_to_chat(self, card_json: str, chat_id: str) -> bool:
        if self.fail:
            return False
        self.cards.append((json.loads(card_json), chat_id))
        return True

    def titles(self) -> list[str]:
        return [card["header"]["title"]["content"] for card, _ in self.cards]

    def templates(self) -> list[str]:
        return [card["header"]["template"] for card, _ in self.cards]

    def body(self, index: int = -1) -> str:
        return self.cards[index][0]["body"]["elements"][0]["content"]


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


def make(**settings) -> tuple[CookieAlerter, FakeSender, Clock]:
    sender = FakeSender()
    clock = Clock()
    base = {"cookie_alert_enabled": True, "net_monitor_chat_id": "oc_monitor"}
    alerter = CookieAlerter(Settings(**{**base, **settings}), sender, clock)  # type: ignore[arg-type]
    return alerter, sender, clock


def logged_out(platform: str = "x") -> RefreshOutcome:
    return RefreshOutcome(
        platform,
        ok=False,
        reason="Chrome 里没有登录态（缺少 auth_token、ct0）",
        login_missing=True,
        site_url="https://x.com/home",
    )


def flaky(platform: str = "x") -> RefreshOutcome:
    return RefreshOutcome(platform, ok=False, reason="刷新超时")


def ok(platform: str = "x") -> RefreshOutcome:
    return RefreshOutcome(platform, ok=True)


async def test_missing_login_alerts_at_once_with_remedy() -> None:
    alerter, sender, _ = make()

    await alerter.handle(logged_out())

    assert sender.titles() == ["Cookie 刷新失败：X"]
    assert sender.templates() == ["red"]
    assert sender.cards[0][1] == "oc_monitor"
    body = sender.body()
    assert "**原因**　Chrome 里没有登录态（缺少 auth_token、ct0）" in body
    assert "**首次失败**　12-06 09:00" in body
    assert "在 mac mini 的 Chrome 里登录 https://x.com/home" in body


async def test_one_alert_per_outage_then_a_reminder_after_repeat_hours() -> None:
    alerter, sender, clock = make(cookie_alert_repeat_hours=24)

    await alerter.handle(logged_out())
    clock.now += timedelta(hours=5)
    await alerter.handle(logged_out())
    assert len(sender.cards) == 1

    clock.now += timedelta(hours=20)
    await alerter.handle(logged_out())

    assert sender.titles() == ["Cookie 刷新失败：X", "Cookie 仍未恢复：X"]
    assert sender.templates()[-1] == "orange"
    assert "已经 25 小时无法刷新" in sender.body()
    assert "**连续失败**　3 次" in sender.body()


async def test_recovery_card_only_after_an_alert() -> None:
    alerter, sender, clock = make()

    await alerter.handle(logged_out())
    clock.now += timedelta(hours=3)
    await alerter.handle(ok())

    assert sender.titles() == ["Cookie 刷新失败：X", "Cookie 已恢复：X"]
    assert sender.templates()[-1] == "green"
    assert "**持续**　3 小时" in sender.body()

    # A fresh failure afterwards is a new outage.
    await alerter.handle(logged_out())
    assert len(sender.cards) == 3


async def test_transient_failures_need_consecutive_threshold() -> None:
    alerter, sender, _ = make(cookie_alert_after_failures=3)

    await alerter.handle(flaky())
    await alerter.handle(flaky())
    assert sender.cards == []
    await alerter.handle(flaky())
    assert sender.titles() == ["Cookie 刷新失败：X"]
    assert "查看远端日志" in sender.body()


async def test_success_resets_transient_failures_silently() -> None:
    alerter, sender, _ = make(cookie_alert_after_failures=2)

    await alerter.handle(flaky())
    await alerter.handle(ok())
    await alerter.handle(flaky())

    assert sender.cards == []


async def test_keychain_failure_points_at_keychain_fix() -> None:
    alerter, sender, _ = make(cookie_alert_after_failures=1)

    await alerter.handle(
        RefreshOutcome("youtube", ok=False, reason="读取 Chrome cookie 失败：keychain locked")
    )

    assert sender.titles() == ["Cookie 刷新失败：YouTube"]
    assert "钥匙串" in sender.body()


async def test_platforms_are_tracked_independently() -> None:
    alerter, sender, _ = make()

    await alerter.handle(logged_out("x"))
    await alerter.handle(logged_out("instagram"))
    await alerter.handle(ok("x"))

    assert sender.titles() == [
        "Cookie 刷新失败：X",
        "Cookie 刷新失败：Instagram",
        "Cookie 已恢复：X",
    ]


async def test_failed_alert_send_is_retried_on_next_failure() -> None:
    alerter, sender, _ = make()
    sender.fail = True
    await alerter.handle(logged_out())
    sender.fail = False

    await alerter.handle(logged_out())

    assert sender.titles() == ["Cookie 刷新失败：X"]


async def test_dedicated_chat_overrides_monitor_chat() -> None:
    alerter, sender, _ = make(cookie_alert_chat_id="oc_cookie")

    await alerter.handle(logged_out())

    assert sender.cards[0][1] == "oc_cookie"


async def test_check_all_forces_each_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    alerter, _, _ = make(cookie_refresh_platforms=["bilibili", "x", "instagram"])
    called: list[str] = []

    async def fake_force(platform, settings):
        called.append(platform)
        return platform != "x"

    monkeypatch.setattr(cookie_alert.cookie_refresh, "force_refresh", fake_force)

    await alerter.check_all()

    assert called == ["bilibili", "x", "instagram"]
