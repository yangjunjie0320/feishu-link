from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from src.config import Settings
from src.net_monitor import (
    ControllerUnavailableError,
    MihomoController,
    NetMonitor,
    ProbeResult,
    ProbeRound,
)

REQUIRED = "https://www.google.com/generate_204"
OPTIONAL = ["https://www.youtube.com/generate_204", "https://www.instagram.com/", "https://x.com/"]
FEISHU = "https://open.feishu.cn"
DEEP = [
    "https://www.instagram.com/reel/DeHVj_Lhxjy/",
    "https://www.instagram.com/api/v1/media/",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://x.com/i/status/1",
]


class FakeController:
    def __init__(self, now: str, delays: dict[str, int]) -> None:
        self.now = now
        self.delays = delays
        self.selected: list[str] = []
        self.unavailable = False
        self.current_mode = "rule"
        self.mode_sticks = False  # True: PATCH is accepted but the mode does not change
        self.mode_patches: list[str] = []
        self.delay_error = False  # True: the delay test answers 504 like mihomo does

    async def resolve_node(self, group: str) -> str:
        if self.unavailable:
            raise ControllerUnavailableError("controller down")
        return self.now

    async def group(self, name: str) -> dict[str, Any]:
        return {"now": self.now, "all": list(self.delays)}

    async def mode(self) -> str:
        return self.current_mode

    async def set_mode(self, mode: str) -> None:
        self.mode_patches.append(mode)
        if not self.mode_sticks:
            self.current_mode = mode

    async def select(self, group: str, node: str) -> None:
        self.selected.append(node)
        self.now = node

    async def group_delays(self, group: str) -> dict[str, int]:
        if self.delay_error:
            raise ControllerUnavailableError("controller GET /group/x/delay failed: 504")
        return dict(self.delays)


class Network:
    """Which nodes carry traffic, and whether Feishu answers directly."""

    def __init__(self, controller: FakeController, good_nodes: set[str]) -> None:
        self.controller = controller
        self.good_nodes = good_nodes
        self.feishu_up = True
        self.calls = 0
        self.urls: list[str] = []
        self.dead_urls: set[str] = set()  # time out even on a good node

    async def probe(self, url: str, via_proxy: bool) -> ProbeResult:
        self.calls += 1
        self.urls.append(url)
        if url in self.dead_urls:
            return ProbeResult(url, None, "ConnectTimeout", 10000)
        if not via_proxy:
            return ProbeResult(url, 200 if self.feishu_up else None, "ConnectTimeout", 5)
        if self.controller.current_mode == "direct":
            return ProbeResult(url, None, "ConnectTimeout", 10000)
        if self.controller.now in self.good_nodes:
            return ProbeResult(url, 200, "", 100)
        return ProbeResult(url, None, "ConnectTimeout", 10000)


def settings() -> Settings:
    return Settings(
        net_monitor_enabled=True,
        net_monitor_chat_id="oc_monitor",
        net_monitor_required_urls=[REQUIRED],
        net_monitor_optional_urls=OPTIONAL,
        net_monitor_deep_urls=DEEP,
        net_monitor_feishu_url=FEISHU,
    )


def build(
    now: str, delays: dict[str, int], good: set[str],
) -> tuple[NetMonitor, Network, AsyncMock]:
    controller = FakeController(now, delays)
    network = Network(controller, good)
    sender = AsyncMock()
    sender.send_to_chat = AsyncMock(return_value=True)
    monitor = NetMonitor(
        settings(), sender, controller=controller, probe=network.probe, sleep=AsyncMock(),
    )
    return monitor, network, sender


def sent_titles(sender: AsyncMock) -> list[str]:
    titles = []
    for call in sender.send_to_chat.await_args_list:
        card = json.loads(call.args[0])
        titles.append(card["header"]["title"]["content"])
    return titles


DELAYS = {"台湾 01": 107, "新加坡 01": 117, "香港 02": 90, "泰国02 家宽": 80, "日本 01": 150}


async def test_healthy_allowed_node_is_left_alone() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, {"台湾 01"})

    await monitor.check_once()

    assert network.controller.selected == []
    sender.send_to_chat.assert_not_awaited()


async def test_healthy_node_outside_allowlist_moves_to_fastest_allowed() -> None:
    monitor, network, sender = build("泰国02 家宽", DELAYS, {"泰国02 家宽", "台湾 01"})

    await monitor.check_once()

    # 香港 is faster but not allowlisted.
    assert network.controller.selected == ["台湾 01"]
    assert sent_titles(sender) == ["网络监控：已切换节点"]
    assert sender.send_to_chat.await_args.args[1] == "oc_monitor"


def sent_cards(sender: AsyncMock) -> list[dict[str, Any]]:
    return [json.loads(call.args[0]) for call in sender.send_to_chat.await_args_list]


async def test_switch_card_is_orange_with_before_after_table() -> None:
    monitor, _, sender = build("台湾 01", DELAYS, {"日本 01"})

    await monitor.check_once()

    card = sent_cards(sender)[0]
    assert card["header"]["template"] == "orange"
    body, panel = card["body"]["elements"]
    content = body["content"]
    assert content.startswith("**出口已从「台湾 01」切换到「日本 01」**")
    assert "**原因**\u3000www.google.com 不通（超时）" in content
    assert "**已跳过**\u3000新加坡 01" in content
    assert "| 目标 | 切换前 | 切换后 |" in content
    assert "| www.google.com | 失败 超时 | 正常 100ms |" in content
    assert "www.instagram.com" not in content
    assert panel["tag"] == "collapsible_panel"
    assert panel["expanded"] is False
    assert "www.instagram.com" in panel["elements"][0]["content"]


async def test_outage_and_recovery_cards_are_red_then_green() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, set())

    await monitor.check_once()
    network.good_nodes.add("台湾 01")
    await monitor.check_once()

    outage, recovered = sent_cards(sender)
    assert outage["header"]["template"] == "red"
    content = outage["body"]["elements"][0]["content"]
    assert content.startswith("**所有候选节点都不通，已恢复原选择「台湾 01」**")
    assert "**已尝试**\u3000新加坡 01、日本 01" in content
    assert recovered["header"]["template"] == "green"


def test_probe_cells_use_short_names_and_status_words() -> None:
    probes = ProbeRound(
        [ProbeResult(REQUIRED, None, "ConnectTimeout", 10000)],
        [
            ProbeResult(OPTIONAL[0], 204, "", 455),
            ProbeResult(OPTIONAL[1], None, "ReadTimeout", 10000),
            ProbeResult(OPTIONAL[2], 200, "", 701),
        ],
    )

    assert probes.cells() == [
        ("www.google.com", "失败 超时"),
        ("YouTube", "正常 455ms"),
        ("Instagram", "失败 超时"),
        ("X", "正常 701ms"),
    ]
    assert probes.failure_reason() == "www.google.com 不通（超时）"


async def test_failed_node_is_rechecked_then_switched_past_bad_candidates() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, {"日本 01"})

    await monitor.check_once()

    monitor._sleep.assert_any_await(60.0)
    assert network.controller.selected == ["新加坡 01", "日本 01"]
    assert sent_titles(sender) == ["网络监控：已切换节点"]


async def test_blip_that_recovers_on_recheck_does_not_switch() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, set())

    async def recover(_: float) -> None:
        network.good_nodes.add("台湾 01")

    monitor._sleep = AsyncMock(side_effect=recover)

    await monitor.check_once()

    assert network.controller.selected == []
    sender.send_to_chat.assert_not_awaited()


async def test_all_candidates_failing_restores_selection_and_alerts_once() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, set())

    await monitor.check_once()
    await monitor.check_once()

    assert network.controller.selected[-1] == "台湾 01"
    assert sent_titles(sender) == ["网络监控：没有可用节点"]

    network.good_nodes.add("台湾 01")
    await monitor.check_once()

    assert sent_titles(sender) == ["网络监控：没有可用节点", "网络监控：代理已恢复"]


async def test_no_allowed_node_in_delay_test_alerts_directly() -> None:
    monitor, network, sender = build("台湾 01", {"香港 02": 90}, set())

    await monitor.check_once()

    assert network.controller.selected == []
    assert sent_titles(sender) == ["网络监控：没有可用节点"]


async def test_delay_test_failure_alerts_once_and_keeps_the_node() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, set())
    network.controller.delay_error = True

    await monitor.check_once()
    await monitor.check_once()

    assert network.controller.selected == []
    assert sent_titles(sender) == ["网络监控：没有可用节点"]
    content = sent_cards(sender)[0]["body"]["elements"][0]["content"]
    assert "节点测速失败" in content

    network.good_nodes.add("台湾 01")
    await monitor.check_once()

    assert sent_titles(sender) == ["网络监控：没有可用节点", "网络监控：代理已恢复"]


async def test_feishu_outage_is_logged_and_reported_on_first_reconnect() -> None:
    monitor, network, sender = build("泰国02 家宽", DELAYS, {"泰国02 家宽", "台湾 01"})
    network.feishu_up = False

    await monitor.check_once()

    assert network.controller.selected == ["台湾 01"]
    sender.send_to_chat.assert_not_awaited()

    network.feishu_up = True
    await monitor.check_once()

    assert sent_titles(sender) == ["网络监控：飞书曾不可达", "网络监控：已切换节点"]


async def test_failed_send_is_kept_for_the_next_reconnect() -> None:
    monitor, _, sender = build("泰国02 家宽", DELAYS, {"泰国02 家宽", "台湾 01"})
    sender.send_to_chat = AsyncMock(side_effect=[False, True, True])

    await monitor.check_once()
    await monitor.check_once()

    assert sent_titles(sender) == [
        "网络监控：已切换节点",
        "网络监控：飞书曾不可达",
        "网络监控：已切换节点",
    ]


async def test_controller_down_and_probes_failing_alerts() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, set())
    network.controller.unavailable = True

    await monitor.check_once()

    assert sent_titles(sender) == ["网络监控：没有可用节点"]


def test_probe_round_rules() -> None:
    ok = ProbeResult(REQUIRED, 401, "", 1)
    blocked = ProbeResult(REQUIRED, None, "ConnectTimeout", 1)
    up = ProbeResult(OPTIONAL[0], 204, "", 1)
    down = ProbeResult(OPTIONAL[1], None, "ConnectTimeout", 1)

    assert ProbeRound([ok], [up, up, down]).healthy()
    assert not ProbeRound([blocked], [up, up, up]).healthy()
    assert not ProbeRound([ok], [up, down, down]).healthy()


def test_empty_required_judges_by_optional_majority() -> None:
    up = ProbeResult(OPTIONAL[0], 204, "", 1)
    down = ProbeResult(OPTIONAL[1], None, "ConnectTimeout", 1)

    assert Settings().net_monitor_required_urls == []
    assert ProbeRound([], [up, up, down]).healthy()
    assert not ProbeRound([], [up, down, down]).healthy()
    assert ProbeRound([], [up, down, down]).failure_reason().endswith("不通")


@respx.mock
async def test_mihomo_controller_encodes_group_names_and_follows_nested_groups() -> None:
    controller = MihomoController(Settings(net_monitor_controller_url="http://127.0.0.1:9"))
    base = "http://127.0.0.1:9"
    respx.get(f"{base}/proxies/TgfishAPP").mock(
        return_value=httpx.Response(200, json={"type": "Selector", "now": "自动选择", "all": ["a"]})
    )
    respx.get(f"{base}/proxies/%E8%87%AA%E5%8A%A8%E9%80%89%E6%8B%A9").mock(
        return_value=httpx.Response(200, json={"type": "URLTest", "now": "台湾 01", "all": ["a"]})
    )
    respx.get(f"{base}/proxies/%E5%8F%B0%E6%B9%BE%2001").mock(
        return_value=httpx.Response(200, json={"type": "Vless", "name": "台湾 01"})
    )
    put = respx.put(f"{base}/proxies/TgfishAPP").mock(return_value=httpx.Response(204))
    respx.get(f"{base}/group/%E8%87%AA%E5%8A%A8%E9%80%89%E6%8B%A9/delay").mock(
        return_value=httpx.Response(200, json={"台湾 01": 107, "bad": "x"})
    )

    assert await controller.resolve_node("TgfishAPP") == "台湾 01"
    await controller.select("TgfishAPP", "日本 01")
    assert json.loads(put.calls.last.request.content) == {"name": "日本 01"}
    assert await controller.group_delays("自动选择") == {"台湾 01": 107}


@respx.mock
async def test_mihomo_controller_error_is_wrapped() -> None:
    controller = MihomoController(Settings(net_monitor_controller_url="http://127.0.0.1:9"))
    respx.get("http://127.0.0.1:9/proxies/TgfishAPP").mock(return_value=httpx.Response(500))

    with pytest.raises(ControllerUnavailableError):
        await controller.resolve_node("TgfishAPP")


async def test_mihomo_controller_discovers_ext_ctl(monkeypatch: pytest.MonkeyPatch) -> None:
    class Process:
        async def communicate(self) -> tuple[bytes, bytes]:
            return (
                b"/usr/bin/foo\n/Users/x/.config/com.vortex.helper/com.vortex.helper -d /a "
                b"-f /a/config.yaml -ext-ctl 127.0.0.1:39798\n",
                b"",
            )

    monkeypatch.setattr(
        "src.net_monitor.asyncio.create_subprocess_exec", AsyncMock(return_value=Process())
    )
    controller = MihomoController(Settings())

    assert await controller._discover() == "http://127.0.0.1:39798"


async def test_direct_mode_is_patched_back_to_rule_without_switching_nodes() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, {"台湾 01"})
    network.controller.current_mode = "direct"

    await monitor.check_once()

    assert network.controller.mode_patches == ["rule"]
    assert network.controller.current_mode == "rule"
    assert network.controller.selected == []
    card = sent_cards(sender)[0]
    assert card["header"]["title"]["content"] == "网络监控：代理模式已纠正"
    assert card["header"]["template"] == "orange"
    assert "代理内核处于「direct」模式，已切回「rule」" in card["body"]["elements"][0]["content"]


async def test_direct_mode_that_cannot_be_fixed_alerts_once_and_skips_node_switch() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, {"台湾 01"})
    network.controller.current_mode = "direct"
    network.controller.mode_sticks = True

    await monitor.check_once()
    await monitor.check_once()

    assert network.controller.selected == []
    assert sent_titles(sender) == ["网络监控：代理处于直连模式"]
    assert sent_cards(sender)[0]["header"]["template"] == "red"

    network.controller.mode_sticks = False
    await monitor.check_once()

    assert sent_titles(sender)[-2:] == ["网络监控：代理模式已纠正", "网络监控：代理已恢复"]


async def test_mode_guard_can_be_disabled() -> None:
    monitor, network, _ = build("台湾 01", DELAYS, {"台湾 01"})
    monitor._settings = monitor._settings.model_copy(update={"net_monitor_expected_mode": ""})
    network.controller.current_mode = "global"

    await monitor.check_once()

    assert network.controller.mode_patches == []


@respx.mock
async def test_mihomo_controller_reads_and_patches_mode() -> None:
    controller = MihomoController(Settings(net_monitor_controller_url="http://127.0.0.1:9"))
    respx.get("http://127.0.0.1:9/configs").mock(
        return_value=httpx.Response(200, json={"mode": "direct", "mixed-port": 7897})
    )
    patch = respx.patch("http://127.0.0.1:9/configs").mock(return_value=httpx.Response(204))

    assert await controller.mode() == "direct"
    await controller.set_mode("rule")
    assert json.loads(patch.calls.last.request.content) == {"mode": "rule"}


def deep_calls(network: Network) -> list[str]:
    return [url for url in network.urls if url in DEEP]


async def test_deep_probes_probe_all_each_round() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, {"台湾 01"})

    for _ in range(5):
        await monitor.check_once()

    assert deep_calls(network) == DEEP * 5
    # feishu + required + 3 optional + 4 deep per round.
    assert network.calls == 5 * 9
    sender.send_to_chat.assert_not_awaited()


async def test_deep_probe_timeout_is_diagnostic_only(caplog: pytest.LogCaptureFixture) -> None:
    monitor, network, sender = build("台湾 01", DELAYS, {"台湾 01"})
    network.dead_urls = set(DEEP)
    caplog.set_level("INFO", logger="src.net_monitor")

    await monitor.check_once()

    assert network.controller.selected == []
    sender.send_to_chat.assert_not_awaited()
    ok = next(r.getMessage() for r in caplog.records if "net monitor ok" in r.getMessage())
    assert "深探测 Instagram reel 不通（ConnectTimeout）" in ok
    assert any("deep probe unreachable" in r.getMessage() for r in caplog.records)


async def test_switch_attempts_probe_all_deep_urls() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, {"日本 01"})

    await monitor.check_once()

    # Every round, including each switch attempt, probes all deep URLs.
    # First check, recheck, then candidates 新加坡 01 and 日本 01.
    assert deep_calls(network) == DEEP * 4
    content = sent_cards(sender)[0]["body"]["elements"][0]["content"]
    assert "| 深探测·Instagram reel | 失败 超时 | 可达 200 100ms |" in content


def test_deep_results_any_http_status_is_reachable() -> None:
    probes = ProbeRound(
        [ProbeResult(REQUIRED, 401, "", 800)],
        [],
        [ProbeResult(DEEP[1], 404, "", 300)],
    )

    assert probes.healthy()
    assert probes.cells()[-1] == ("深探测·Instagram API", "可达 404 300ms")
    assert probes.summary().endswith("；深探测 Instagram API HTTP 404 300ms")
    assert ProbeResult(DEEP[2], 200, "", 1).deep_label() == "YouTube watch"
    assert ProbeResult(DEEP[3], 200, "", 1).deep_label() == "X status"
    feed = "https://www.youtube.com/feeds/videos.xml?channel_id=UCvJJ_dzjViJCoLf5uKUTwoA"
    assert ProbeResult(feed, 200, "", 1).deep_label() == "YouTube RSS"
    cover = ProbeResult("https://i.ytimg.com/vi/x/hqdefault.jpg", None, "ConnectError", 1)
    assert cover.label() == "YouTube 封面"
    assert not ProbeRound([cover], [], []).healthy()
    timed_out = ProbeResult(DEEP[0], None, "ReadTimeout", 1)
    assert ProbeRound([ProbeResult(REQUIRED, 401, "", 1)], [], [timed_out]).deep_down() == [
        timed_out
    ]


EXCLUDED_NODE_PATTERNS = [
    '(?i)香港|🇭🇰|\\b(?:HK|HKG|Hong[\\s-]*Kong)\\b',
    '家宽.*(?<![\\d.])5\\s*倍率|(?<![\\d.])5\\s*倍率.*家宽',
]


@pytest.mark.parametrize(
    ("name", "allowed"),
    [
        ("香港 01", False),
        ("🇭🇰 官网:shangwang.app", False),
        ("HK 01", False),
        ("Hong Kong 01", False),
        ("日本 03 家宽 5倍率", False),
        ("美国 04 家宽 5 倍率", False),
        ("日本 03 5倍率 家宽", False),
        ("日本 01", True),
        ("台湾 02 家宽", True),
        ("马来西亚 02 家宽 3倍率", True),
        ("日本 家宽 15倍率", True),
        ("日本 家宽 1.5倍率", True),
    ],
)
def test_node_exclusions_override_region_allowlist(name: str, allowed: bool) -> None:
    monitor, _, _ = build("台湾 01", DELAYS, {"台湾 01"})
    monitor._settings = monitor._settings.model_copy(update={
        "net_monitor_allowed_node_keywords": [""],
        "net_monitor_excluded_node_patterns": EXCLUDED_NODE_PATTERNS,
    })

    assert monitor._allowed(name) is allowed


async def test_switch_skips_fast_excluded_nodes() -> None:
    delays = {"香港 01": 1, "日本 03 家宽 5倍率": 2, "日本 01": 100}
    monitor, network, _ = build("台湾 01", delays, set(delays))
    monitor._settings = monitor._settings.model_copy(update={
        "net_monitor_allowed_node_keywords": ["香港", "日本", "台湾"],
        "net_monitor_excluded_node_patterns": EXCLUDED_NODE_PATTERNS,
    })

    await monitor.check_once()

    assert network.controller.selected == ["日本 01"]


async def test_healthy_excluded_current_node_moves_to_allowed_node() -> None:
    current = "日本 03 家宽 5倍率"
    monitor, network, _ = build(current, {current: 1, "日本 01": 100}, {current, "日本 01"})
    monitor._settings = monitor._settings.model_copy(update={
        "net_monitor_excluded_node_patterns": EXCLUDED_NODE_PATTERNS,
    })

    await monitor.check_once()

    assert network.controller.selected == ["日本 01"]


def prefer_residential(monitor: NetMonitor, **extra: Any) -> None:
    monitor._settings = monitor._settings.model_copy(update={
        "net_monitor_allowed_node_keywords": ["台湾", "日本"],
        "net_monitor_preferred_node_patterns": ["家宽"],
        **extra,
    })


async def test_healthy_non_preferred_node_migrates_to_preferred_node() -> None:
    delays = {"台湾 01": 100, "日本 02 家宽": 200}
    monitor, network, sender = build("台湾 01", delays, set(delays))
    prefer_residential(monitor)

    await monitor.check_once()

    assert network.controller.selected == ["日本 02 家宽"]
    sender.send_to_chat.assert_not_awaited()


async def test_healthy_preferred_node_is_left_alone() -> None:
    delays = {"台湾 01": 100, "日本 02 家宽": 200}
    monitor, network, _ = build("日本 02 家宽", delays, set(delays))
    prefer_residential(monitor)

    await monitor.check_once()

    assert network.controller.selected == []


async def test_failed_preferred_migration_restores_the_current_node() -> None:
    delays = {"台湾 01": 100, "日本 02 家宽": 200, "台湾 03 家宽": 300}
    monitor, network, sender = build("台湾 01", delays, {"台湾 01"})
    prefer_residential(monitor)

    await monitor.check_once()

    assert network.controller.selected == ["日本 02 家宽", "台湾 03 家宽", "台湾 01"]
    sender.send_to_chat.assert_not_awaited()


async def test_preferred_migration_skips_excluded_and_disallowed_nodes() -> None:
    delays = {"台湾 01": 100, "日本 03 家宽 5倍率": 50, "泰国02 家宽": 60}
    monitor, network, _ = build("台湾 01", delays, set(delays))
    prefer_residential(monitor, net_monitor_excluded_node_patterns=EXCLUDED_NODE_PATTERNS)

    await monitor.check_once()

    assert network.controller.selected == []


async def test_preferred_migration_is_skipped_when_the_group_cannot_be_read() -> None:
    delays = {"台湾 01": 100, "日本 02 家宽": 200}
    monitor, network, sender = build("台湾 01", delays, set(delays))
    prefer_residential(monitor)
    network.controller.group = AsyncMock(  # type: ignore[method-assign]
        side_effect=ControllerUnavailableError("controller down")
    )

    await monitor.check_once()

    assert network.controller.selected == []
    sender.send_to_chat.assert_not_awaited()


async def test_switch_tries_preferred_nodes_before_faster_ones() -> None:
    delays = {"台湾 01": 10, "日本 01": 50, "日本 02 家宽": 200}
    monitor, network, sender = build("台湾 01", delays, {"日本 01", "日本 02 家宽"})
    prefer_residential(monitor)

    await monitor.check_once()

    assert network.controller.selected == ["日本 02 家宽"]
    assert sent_titles(sender) == ["网络监控：已切换节点"]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


RESIDENTIAL = {"日本 01 家宽": 10, "台湾 02 家宽": 50, "台湾 03 家宽": 70}


async def test_recently_failed_fast_node_is_tried_last() -> None:
    monitor, network, _ = build("日本 01 家宽", RESIDENTIAL, {"台湾 02 家宽", "台湾 03 家宽"})
    prefer_residential(monitor)
    monitor._clock = Clock()

    await monitor.check_once()
    # The fast node comes back, but it failed minutes ago.
    network.good_nodes = {"日本 01 家宽", "台湾 03 家宽"}
    await monitor.check_once()

    assert network.controller.selected == ["台湾 02 家宽", "台湾 03 家宽"]


@pytest.mark.parametrize(("cooldown", "advance"), [(10800.0, 10801.0), (0.0, 0.0)])
async def test_cooldown_expires_and_can_be_disabled(cooldown: float, advance: float) -> None:
    monitor, network, _ = build("日本 01 家宽", RESIDENTIAL, {"台湾 02 家宽", "台湾 03 家宽"})
    prefer_residential(monitor, net_monitor_node_cooldown_seconds=cooldown)
    clock = Clock()
    monitor._clock = clock

    await monitor.check_once()
    clock.now += advance
    network.good_nodes = {"日本 01 家宽", "台湾 03 家宽"}
    await monitor.check_once()

    assert network.controller.selected == ["台湾 02 家宽", "日本 01 家宽"]


async def test_preferred_migration_waits_out_the_cooldown() -> None:
    delays = {"台湾 01": 100, "日本 02 家宽": 200}
    monitor, network, _ = build("日本 02 家宽", delays, {"台湾 01"})
    prefer_residential(monitor)
    clock = Clock()
    monitor._clock = clock

    await monitor.check_once()
    network.good_nodes = set(delays)
    await monitor.check_once()

    assert network.controller.selected == ["台湾 01"]

    clock.now += 10801.0
    await monitor.check_once()

    assert network.controller.selected == ["台湾 01", "日本 02 家宽"]


OPENAI_DEEP = [
    "https://chatgpt.com/backend-api/codex/responses",
    "https://auth.openai.com/",
    "https://api.openai.com/v1/models",
]


def test_openai_deep_labels() -> None:
    labels = [ProbeResult(url, 200, "", 1).deep_label() for url in OPENAI_DEEP]

    assert labels == ["ChatGPT Codex", "OpenAI 登录", "OpenAI API"]


async def test_configured_refusal_status_is_unreachable_and_diagnostic_in_deep() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, {"台湾 01"})
    monitor._settings = monitor._settings.model_copy(update={
        "net_monitor_deep_urls": OPENAI_DEEP,
    })
    plain = network.probe

    async def region_blocked(url: str, via_proxy: bool) -> ProbeResult:
        if url == OPENAI_DEEP[2]:
            return ProbeResult(url, 403, "", 300)
        if url == OPENAI_DEEP[0]:
            return ProbeResult(url, 405, "", 200)
        return await plain(url, via_proxy)

    monitor._probe = region_blocked

    probes = await monitor._probe_round()
    await monitor.check_once()

    assert probes.healthy()
    assert [r.reachable() for r in probes.deep] == [True, True, False]
    assert probes.deep_down()[0].rejected
    assert dict(probes.cells())["深探测·OpenAI API"] == "失败 被拒 403"
    assert dict(probes.cells())["深探测·ChatGPT Codex"] == "可达 405 200ms"
    assert "深探测 OpenAI API 被拒 HTTP 403" in probes.summary()
    assert network.controller.selected == []
    sender.send_to_chat.assert_not_awaited()


async def test_refused_required_target_switches_node() -> None:
    monitor, network, sender = build("台湾 01", DELAYS, set(DELAYS))
    monitor._settings = monitor._settings.model_copy(update={
        "net_monitor_required_urls": [OPENAI_DEEP[2]],
        "net_monitor_deep_urls": [],
    })
    plain = network.probe

    async def blocked_on_taiwan(url: str, via_proxy: bool) -> ProbeResult:
        if url == OPENAI_DEEP[2]:
            status = 403 if network.controller.now == "台湾 01" else 401
            return ProbeResult(url, status, "", 100)
        return await plain(url, via_proxy)

    monitor._probe = blocked_on_taiwan

    await monitor.check_once()

    assert network.controller.selected == ["新加坡 01"]
    content = sent_cards(sender)[0]["body"]["elements"][0]["content"]
    assert "OpenAI 被拒（HTTP 403）" in content


def test_403_without_a_configured_refusal_still_counts_as_reachable() -> None:
    result = ProbeResult("https://www.instagram.com/reel/x/", 403, "", 1)

    assert result.reachable()
    assert result.deep_cell() == "可达 403 1ms"
