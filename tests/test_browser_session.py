from __future__ import annotations

import asyncio
import gc
import signal
import subprocess
from pathlib import Path

import pytest

from src import browser_session


def _ps_line(pid: int, ppid: int, etime: str, command: str) -> str:
    return f"{pid:>5} {ppid:>5} {etime:>12} {command}"


def _fake_ps(monkeypatch: pytest.MonkeyPatch, lines: list[str]) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["ps"], returncode=0, stdout="\n".join(lines))

    monkeypatch.setattr(browser_session.subprocess, "run", fake_run)


def _record_kills(monkeypatch: pytest.MonkeyPatch, alive: set[int]) -> list[tuple[int, int]]:
    """Record os.kill calls; signal 0 probes report pids in `alive` as running."""
    calls: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        calls.append((pid, sig))
        if sig == 0 and pid not in alive:
            raise ProcessLookupError(pid)
        if sig == signal.SIGTERM:
            alive.discard(pid)

    monkeypatch.setattr(browser_session.os, "kill", fake_kill)
    return calls


def test_orphan_pids_matches_only_adopted_processes_for_this_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = Path("browser-data/tiktok")
    _fake_ps(
        monkeypatch,
        [
            _ps_line(101, 1, "21-10:45", "/chrome --user-data-dir=browser-data/tiktok --headless"),
            # live parent: another instance or a probe may still be using it
            _ps_line(102, 900, "01:00", "/chrome --user-data-dir=browser-data/tiktok"),
            # different profile that shares the prefix
            _ps_line(103, 1, "05:00", "/chrome --user-data-dir=browser-data/tiktok-probe"),
            # unrelated profile
            _ps_line(104, 1, "05:00", "/chrome --user-data-dir=browser-data/bibigpt"),
        ],
    )

    assert browser_session._orphan_pids(profile) == [(101, "21-10:45")]


def test_orphan_pids_matches_resolved_absolute_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile = tmp_path / "profile"
    _fake_ps(
        monkeypatch, [_ps_line(201, 1, "03:00", f"/chrome --user-data-dir={profile.resolve()}")]
    )

    assert browser_session._orphan_pids(profile) == [(201, "03:00")]


def test_orphan_pids_survives_ps_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("ps unavailable")

    monkeypatch.setattr(browser_session.subprocess, "run", fake_run)

    with caplog.at_level("WARNING"):
        assert browser_session._orphan_pids(Path("browser-data/tiktok")) == []
    assert "Failed to list processes" in caplog.text


async def test_reap_orphans_escalates_to_sigkill_when_sigterm_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = Path("browser-data/tiktok")
    _fake_ps(
        monkeypatch,
        [
            _ps_line(301, 1, "10:00", "/chrome --user-data-dir=browser-data/tiktok"),
            _ps_line(302, 1, "10:00", "/chrome --user-data-dir=browser-data/tiktok"),
        ],
    )
    # 301 dies on SIGTERM; 302 ignores it and must be killed.
    alive = {301, 302}
    calls: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        calls.append((pid, sig))
        if sig == 0 and pid not in alive:
            raise ProcessLookupError(pid)
        if sig == signal.SIGTERM and pid == 301:
            alive.discard(pid)

    monkeypatch.setattr(browser_session.os, "kill", fake_kill)
    monkeypatch.setattr(browser_session, "_ORPHAN_TERM_GRACE_SECONDS", 0)

    await browser_session._reap_orphans(profile)

    assert (301, signal.SIGTERM) in calls
    assert (302, signal.SIGTERM) in calls
    assert (302, signal.SIGKILL) in calls
    assert (301, signal.SIGKILL) not in calls


async def test_reap_orphans_is_noop_without_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_ps(monkeypatch, [_ps_line(401, 1, "10:00", "/chrome --user-data-dir=other")])
    calls = _record_kills(monkeypatch, set())

    await browser_session._reap_orphans(Path("browser-data/tiktok"))

    assert calls == []


async def test_reap_orphans_ignores_kill_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_ps(
        monkeypatch, [_ps_line(501, 1, "10:00", "/chrome --user-data-dir=browser-data/tiktok")]
    )

    def fake_kill(pid: int, sig: int) -> None:
        raise PermissionError("not permitted")

    monkeypatch.setattr(browser_session.os, "kill", fake_kill)
    monkeypatch.setattr(browser_session, "_ORPHAN_TERM_GRACE_SECONDS", 0)

    await browser_session._reap_orphans(Path("browser-data/tiktok"))


class _PlaywrightLikePage:
    """Mimics Playwright's goto: the result future is awaited through
    asyncio.wait, so cancelling the caller leaves that future pending."""

    def __init__(self) -> None:
        self.result: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def goto(self, url: str, **kwargs: object) -> str:
        await asyncio.wait({self.result})
        return self.result.result()


async def _orphaned_exceptions(navigate: object) -> list[dict[str, object]]:
    seen: list[dict[str, object]] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: seen.append(context))
    try:
        page = _PlaywrightLikePage()
        caller = asyncio.create_task(navigate(page))  # type: ignore[operator]
        await asyncio.sleep(0)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        # The context closes after the caller is gone.
        page.result.set_exception(RuntimeError("Target page, context or browser has been closed"))
        del page, caller
        for _ in range(3):
            await asyncio.sleep(0)
            gc.collect()
    finally:
        loop.set_exception_handler(previous)
    return seen


async def test_plain_goto_orphans_the_close_error_when_cancelled() -> None:
    # Documents the Playwright behaviour goto_settled exists to contain.
    seen = await _orphaned_exceptions(lambda page: page.goto("https://example.com"))

    assert [context["message"] for context in seen] == ["Future exception was never retrieved"]


async def test_goto_settled_collects_the_close_error_when_cancelled() -> None:
    seen = await _orphaned_exceptions(
        lambda page: browser_session.goto_settled(page, "https://example.com")
    )

    assert seen == []


async def test_goto_settled_returns_result_and_propagates_errors() -> None:
    page = _PlaywrightLikePage()
    page.result.set_result("response")
    assert await browser_session.goto_settled(page, "https://example.com") == "response"

    failing = _PlaywrightLikePage()
    failing.result.set_exception(RuntimeError("net::ERR_FAILED"))
    with pytest.raises(RuntimeError, match="ERR_FAILED"):
        await browser_session.goto_settled(failing, "https://example.com")
