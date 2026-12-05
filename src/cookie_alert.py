"""Alert a chat when a platform's cookie refresh keeps failing.

Cookie refresh only logs a WARNING when, say, the host's Chrome has been
logged out of X; nobody reads it and the stale cookie silently ages out.
CookieAlerter listens to refresh outcomes (cookie_refresh.set_refresh_listener)
and sends one red card per outage, a reminder while it lasts, and a green card
on recovery. Because refresh is lazy, run() also checks every platform once on
start and then periodically. See DESIGN.md (2026-12-06).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import cookie_refresh
from .card import build_notice_card
from .config import Settings
from .cookie_refresh import RefreshOutcome
from .sender import CardSender
from .time_utils import format_beijing, now_utc

logger = logging.getLogger(__name__)

_FIELD_GAP = "　"
_NAMES = {
    "x": "X",
    "instagram": "Instagram",
    "youtube": "YouTube",
    "bilibili": "B站",
    "tiktok": "TikTok",
    "douyin": "抖音",
}
# Let the service settle (listener connected, first requests done) before the
# start-up check hits Chrome for every platform.
_START_DELAY_SECONDS = 60.0


@dataclass
class _Outage:
    since: datetime
    failures: int = 0
    reason: str = ""
    alerted_at: datetime | None = None


def _name(platform: str) -> str:
    return _NAMES.get(platform, platform)


def _when(moment: datetime) -> str:
    return format_beijing(moment, "%m-%d %H:%M")


def _fields(*pairs: tuple[str, str]) -> str:
    return "\n".join(f"**{label}**{_FIELD_GAP}{value}" for label, value in pairs)


def _hours(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    return f"{hours:.0f} 小时" if hours >= 1 else f"{delta.total_seconds() / 60:.0f} 分钟"


class CookieAlerter:
    def __init__(
        self,
        settings: Settings,
        sender: CardSender,
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        self._settings = settings
        self._sender = sender
        self._clock = clock
        self._outages: dict[str, _Outage] = {}

    def _chat_id(self) -> str:
        return (
            self._settings.cookie_alert_chat_id.strip()
            or self._settings.effective_net_monitor_chat_id()
        )

    async def _send(self, title: str, body: str, template: str) -> bool:
        chat_id = self._chat_id()
        if not chat_id:
            logger.warning("cookie alert skipped: no chat configured: %s", title)
            return False
        sent = await self._sender.send_to_chat(
            build_notice_card(title, body, template=template), chat_id
        )
        if sent:
            logger.info("cookie alert sent: %s chat_id=%s", title, chat_id)
        return sent

    def _remedy(self, outcome: RefreshOutcome) -> str:
        if outcome.login_missing:
            site = outcome.site_url or "该平台"
            return f"在 mac mini 的 Chrome 里登录 {site}，下次使用时会自动刷新"
        if "Chrome cookie" in outcome.reason:
            return (
                "多半是部署后钥匙串授权失效，需要在 mac mini 图形终端重新授权 Chrome Safe Storage"
            )
        return "查看远端日志 src.cookie_refresh 的 WARNING"

    async def handle(self, outcome: RefreshOutcome) -> None:
        now = self._clock()
        platform = outcome.platform
        outage = self._outages.get(platform)

        if outcome.ok:
            if outage is None:
                return
            del self._outages[platform]
            if outage.alerted_at is None:
                return
            await self._send(
                f"Cookie 已恢复：{_name(platform)}",
                f"**{_name(platform)} 的 cookie 已从 Chrome 刷新成功**\n"
                + _fields(("故障开始", _when(outage.since)), ("持续", _hours(now - outage.since))),
                "green",
            )
            return

        if outage is None:
            outage = self._outages[platform] = _Outage(since=now)
        outage.failures += 1
        outage.reason = outcome.reason
        threshold = 1 if outcome.login_missing else self._settings.cookie_alert_after_failures

        if outage.alerted_at is None:
            if outage.failures < threshold:
                return
            title = f"Cookie 刷新失败：{_name(platform)}"
            lead = f"**{_name(platform)} 的 cookie 无法刷新，正在使用旧 cookie，过期后会开始失败**"
            template = "red"
        else:
            repeat = timedelta(hours=self._settings.cookie_alert_repeat_hours)
            if now - outage.alerted_at < repeat:
                return
            title = f"Cookie 仍未恢复：{_name(platform)}"
            lead = f"**{_name(platform)} 的 cookie 已经 {_hours(now - outage.since)}无法刷新**"
            template = "orange"

        body = (
            lead
            + "\n"
            + _fields(
                ("原因", outcome.reason or "未知"),
                ("首次失败", _when(outage.since)),
                ("连续失败", f"{outage.failures} 次"),
                ("处理", self._remedy(outcome)),
            )
        )
        if await self._send(title, body, template):
            outage.alerted_at = now

    async def check_all(self) -> None:
        """Force a refresh of every configured platform so outcomes reach handle()."""
        for platform in self._settings.cookie_refresh_platforms:
            try:
                ok = await cookie_refresh.force_refresh(platform, self._settings)
                logger.info("cookie check: platform=%s ok=%s", platform, ok)
            except Exception:
                logger.exception("cookie check failed: platform=%s", platform)

    async def run(self) -> None:
        interval = self._settings.cookie_alert_check_interval_hours * 3600
        logger.info(
            "cookie alerter started: chat_id=%s platforms=%s check_every=%sh",
            self._chat_id(),
            self._settings.cookie_refresh_platforms,
            self._settings.cookie_alert_check_interval_hours,
        )
        if interval <= 0:
            return
        await asyncio.sleep(_START_DELAY_SECONDS)
        while True:
            await self.check_all()
            await asyncio.sleep(interval)
