"""The health file: touched while connected, not touched while away, and `python -m slimbots.health` answers 0 or 1."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from slimbots import Bot, health
from slimbots.testing import FakeAsyncClient, wire_bot


@pytest.fixture
def file(tmp_path, monkeypatch):
    path = tmp_path / "health"
    monkeypatch.setenv("SLIMM_HEALTH_FILE", str(path))
    return path


def ask(env):
    root = Path(__file__).resolve().parent.parent
    run = subprocess.run(
        [sys.executable, "-m", "slimbots.health"], env={**os.environ, "PYTHONPATH": str(root), **env}, capture_output=True, text=True,
    )
    assert run.stderr == ""
    return run.returncode, run.stdout.strip()


def test_the_command_answers_0_for_a_fresh_file_and_1_for_an_old_or_missing_one(tmp_path):
    path = tmp_path / "health"
    env = {"SLIMM_HEALTH_FILE": str(path)}
    assert ask(env) == (1, "the bot has not connected yet")
    path.touch()
    assert ask(env) == (0, "healthy")
    old = time.time() - 600
    os.utime(path, (old, old))
    code, text = ask(env)
    assert code == 1 and text.startswith("the bot was last connected 60")


def test_without_a_health_file_nothing_is_wrong():
    assert ask({"SLIMM_HEALTH_FILE": ""})[0] == 0


async def test_nothing_is_written_when_it_is_off(monkeypatch):
    monkeypatch.delenv("SLIMM_HEALTH_FILE", raising=False)
    await asyncio.wait_for(health.keep_touching(), 1)


async def test_it_is_touched_again_and_again(file, monkeypatch):
    monkeypatch.setattr(health, "TOUCH_SECONDS", 0.01)
    beat = asyncio.create_task(health.keep_touching())
    try:
        async with asyncio.timeout(5):
            while not file.exists():
                await asyncio.sleep(0.005)
            file.unlink()
            while not file.exists():
                await asyncio.sleep(0.005)
    finally:
        beat.cancel()


async def test_a_file_that_cannot_be_written_is_logged_once(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("SLIMM_HEALTH_FILE", str(tmp_path / "missing" / "health"))
    monkeypatch.setattr(health, "TOUCH_SECONDS", 0.001)
    beat = asyncio.create_task(health.keep_touching())
    await asyncio.sleep(0.1)
    beat.cancel()
    assert len([r for r in caplog.records if "health file" in r.getMessage()]) == 1


class Gateway:
    """An open connection with no frames that ends when `drop` is set."""

    def __init__(self):
        self.drop = asyncio.Event()

    async def frames(self):
        await self.drop.wait()
        return
        yield


async def test_a_bot_touches_it_only_while_connected(file, monkeypatch):
    monkeypatch.setattr(health, "TOUCH_SECONDS", 0.01)
    bot = Bot()
    wire_bot(bot, FakeAsyncClient())
    gateway = Gateway()
    served = asyncio.create_task(bot._serve(gateway, lambda: None))
    async with asyncio.timeout(5):
        while not file.exists():
            await asyncio.sleep(0.005)
    gateway.drop.set()
    await served
    file.unlink()
    await asyncio.sleep(0.1)
    assert not file.exists()
