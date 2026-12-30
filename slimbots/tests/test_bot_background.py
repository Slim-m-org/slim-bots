import asyncio
import os
import signal

import pytest

from slimbots import Bot
from slimbots.http import ApiError


async def test_background_task_is_held_strongly_while_pending():
    bot = Bot()
    started = asyncio.Event()

    async def slow():
        started.set()
        await asyncio.sleep(0.05)

    task = bot.background(slow())
    await started.wait()
    assert task in bot._background_tasks
    await task
    assert task not in bot._background_tasks


async def test_background_exception_cancels_start_and_records_the_error(monkeypatch):
    monkeypatch.setenv("SLIMM_URL", "https://fake.invalid")
    monkeypatch.setenv("SLIMM_BOT_TOKEN", "slimbot_fake")
    bot = Bot()

    async def boom():
        await asyncio.sleep(0.01)
        raise RuntimeError("kaboom")

    async def fake_run_forever():
        bot.background(boom(), name="boom")
        await asyncio.sleep(10)
        return 0

    monkeypatch.setattr(bot, "_run_forever", fake_run_forever)
    with pytest.raises(asyncio.CancelledError):
        await bot.start()
    assert isinstance(bot._fatal_error, RuntimeError)


async def test_a_401_in_a_background_task_stays_terminal(monkeypatch):
    monkeypatch.setenv("SLIMM_URL", "https://fake.invalid")
    monkeypatch.setenv("SLIMM_BOT_TOKEN", "slimbot_fake")
    bot = Bot()

    async def revoked():
        raise ApiError(401, {"error": "revoked"})

    async def fake_run_forever():
        bot.background(revoked())
        await asyncio.sleep(10)
        return 0

    monkeypatch.setattr(bot, "_run_forever", fake_run_forever)
    with pytest.raises(asyncio.CancelledError):
        await bot.start()
    assert isinstance(bot._fatal_error, ApiError)


async def test_shutdown_cancels_a_still_running_background_task(monkeypatch):
    monkeypatch.setenv("SLIMM_URL", "https://fake.invalid")
    monkeypatch.setenv("SLIMM_BOT_TOKEN", "slimbot_fake")
    bot = Bot()
    cancelled = []

    async def long_runner():
        try:
            await asyncio.sleep(100)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def fake_run_forever():
        bot.background(long_runner())
        await asyncio.sleep(100)
        return 0

    monkeypatch.setattr(bot, "_run_forever", fake_run_forever)
    task = asyncio.ensure_future(bot.start())
    await asyncio.sleep(0.05)
    os.kill(os.getpid(), signal.SIGTERM)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert cancelled == [True]
    assert bot._background_tasks == set()
    assert bot._fatal_error is None


def test_run_converts_a_clean_shutdown_cancellation_to_exit_0(monkeypatch):
    bot = Bot()

    async def fake_start(*, url=None, token=None):
        raise asyncio.CancelledError()

    monkeypatch.setattr(bot, "start", fake_start)
    assert bot.run() == 0


def test_run_converts_a_fatal_background_cancellation_to_exit_1(monkeypatch):
    bot = Bot()
    bot._fatal_error = RuntimeError("boom")

    async def fake_start(*, url=None, token=None):
        raise asyncio.CancelledError()

    monkeypatch.setattr(bot, "start", fake_start)
    assert bot.run() == 1


async def test_once_keeps_the_task_of_that_name_that_still_runs():
    bot = Bot()
    starts = []

    async def loop():
        starts.append(1)
        await asyncio.sleep(30)

    first = bot.background(loop(), name="poll", once=True)
    await asyncio.sleep(0)
    assert bot.background(loop(), name="poll", once=True) is first
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    again = bot.background(loop(), name="poll", once=True)
    await asyncio.sleep(0)
    again.cancel()
    assert again is not first and starts == [1, 1]


async def test_once_without_a_name_is_refused_since_nothing_could_be_kept():
    bot = Bot()
    with pytest.raises(ValueError, match="name="):
        bot.background(asyncio.sleep(30), once=True)
    assert not bot._background_tasks


async def test_two_tasks_may_share_a_name_without_once():
    bot = Bot()
    tasks = [bot.background(asyncio.sleep(30), name="timer") for _ in range(2)]
    assert tasks[0] is not tasks[1]
    for task in tasks:
        task.cancel()


def test_a_refused_token_has_its_own_exit_code(monkeypatch):
    bot = Bot()

    async def stopped(**_):
        bot._fatal_error = ApiError(401, {"error": "revoked"})
        raise asyncio.CancelledError

    monkeypatch.setattr(bot, "start", stopped)
    assert bot.run() == 77
