#!/usr/bin/env python3
"""Boots one bot against a real slim-m server and runs its command manifest in a private channel; never CI."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
from slimbots.client import base_url_problem
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parent.parent
TRANSCRIPT_DIR = ROOT / "smoke-transcripts"
BOT_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
MAX_STEPS = 50
MAX_TIMEOUT = 120
MAX_READY = 60
MAX_PAUSE = 30
REGISTER_WAIT = 60  # how long to wait for a bot to register its commands before typing at it anyway
STOP_GRACE = 15  # how long a bot gets to exit on SIGTERM before it is killed
ENV_HELP = """Needs (all from env, none printed):
  SLIMM_URL                  server root
  SLIMM_BOT_TOKEN            the bot's token
  SLIMM_SMOKE_TESTER_TOKEN   a second account (user or bot) that types the commands
  SLIMM_SMOKE_CHANNEL        a private channel holding only those two accounts
  SLIMM_SMOKE_PRIVATE=1      your statement that the channel really is private
The transcript is written to smoke-transcripts/smoke-<bot>-<timestamp>.md for the PR as evidence."""
REQUIRED_ENV = ("SLIMM_URL", "SLIMM_BOT_TOKEN", "SLIMM_SMOKE_TESTER_TOKEN", "SLIMM_SMOKE_CHANNEL")


def confined(path: Path, parent: Path) -> Path:
    """The resolved path, refusing anything that lands outside `parent`."""
    resolved = path.resolve()
    if not resolved.is_relative_to(parent.resolve()):
        raise ValueError(f"{path} is outside {parent}")
    return resolved


def listed(directory: Path, wanted: str, *, suffix: str = "") -> Path:
    """The entry of `directory` named `wanted`, chosen from a listing so the argument never builds a path itself."""
    entries = sorted(directory.iterdir())
    match = next((e for e in entries if e.name == wanted and e.name.endswith(suffix)), None)
    if match is None:
        raise ValueError(f"{wanted!r} is not one of: {', '.join(e.name for e in entries)}")
    return confined(match, directory)


def bot_paths(bot: str, manifest: str | None = None, root: Path = ROOT) -> tuple[str, Path, Path]:
    """The listed bot name, its directory and its manifest, all derived from directory listings."""
    bot_dir = listed(root / "bots", bot)
    if not bot_dir.is_dir() or BOT_NAME.fullmatch(bot_dir.name) is None:
        raise ValueError(f"{bot!r} is not a bot directory")
    return bot_dir.name, bot_dir, listed(root / "scripts" / "smoke", manifest or f"{bot_dir.name}.json", suffix=".json")


def bounded_number(value: Any, label: str, maximum: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= maximum:
        raise ValueError(f"{label} must be a number in (0, {maximum}]")
    return value


def load_manifest(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text())
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError(f"{path.name}: 'steps' must be a non-empty list")
    if len(steps) > MAX_STEPS:
        raise ValueError(f"{path.name}: at most {MAX_STEPS} steps")
    if not isinstance(data.get("env", {}), dict) or not all(isinstance(v, str) for v in data.get("env", {}).values()):
        raise ValueError(f"{path.name}: 'env' must map names to strings")
    bounded_number(data.get("ready_seconds", 8), f"{path.name}: ready_seconds", MAX_READY)
    if "register_wait" in data and data["register_wait"] != 0:
        bounded_number(data["register_wait"], f"{path.name}: register_wait", REGISTER_WAIT)
    for i, step in enumerate(steps):
        bounded_number(step.get("timeout", 15), f"{path.name}: step {i} timeout", MAX_TIMEOUT)
        if "pause" in step:
            bounded_number(step["pause"], f"{path.name}: step {i} pause", MAX_PAUSE)
        if not isinstance(step.get("say"), str) or not step["say"]:
            raise ValueError(f"{path.name}: step {i} needs a 'say' string")
        if not all(isinstance(s, str) for s in step.get("expect_contains", [])):
            raise ValueError(f"{path.name}: step {i} 'expect_contains' must be strings")
    return data


def has_commands(body: Any) -> bool:
    """True when the commands route answered with a non-empty `commands` list; any other body means the bot is not up yet."""
    return isinstance(body, dict) and bool(body.get("commands"))


def wait_until_registered(
    registered: Callable[[], bool], limit: float, sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Polls until the bot has registered its commands, which is the first sign it is up and listening."""
    for _ in range(int(limit)):
        try:
            if registered():
                return True
        except (httpx.HTTPError, ValueError):
            pass
        sleep(1)
    return False


def missing_env(env: dict[str, str]) -> list[str]:
    missing = [k for k in REQUIRED_ENV if not env.get(k)]
    if env.get("SLIMM_SMOKE_PRIVATE") != "1":
        missing.append("SLIMM_SMOKE_PRIVATE=1")
    return missing


def bot_env(environ: dict[str, str], channel: str, manifest_env: dict[str, str]) -> dict[str, str]:
    """The bot's environment: the caller's, minus every SLIMM_SMOKE_* variable, so the code under test never holds the tester's token."""
    env = {**environ, "SLIMM_CHANNELS": channel, "SLIMM_BOT_AVATAR": "off", **manifest_env}
    return {k: v for k, v in env.items() if not k.startswith("SLIMM_SMOKE_")}


def replies_after(messages: list[dict[str, Any]], sent_id: str, tester_id: str) -> list[dict[str, Any]]:
    """Messages newer than ours that someone else wrote; `messages` is newest first."""
    out: list[dict[str, Any]] = []
    for m in messages:
        if m["id"] == sent_id:
            return list(reversed(out))
        if m.get("author_id") != tester_id:
            out.append(m)
    return []


class PrivateReplies:
    """The tester's own websocket, keeping the replies only it can see (they are never stored, so a fetch cannot find them)."""

    def __init__(self, base: str, token: str) -> None:
        self._items: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        ticket = httpx.post(f"{base}/auth/ws-ticket", headers={"authorization": f"Bearer {token}"}, timeout=20).raise_for_status().json()["ticket"]
        self._socket = connect(base.replace("http", "ws", 1) + "/ws", open_timeout=20)
        self._socket.send(json.dumps({"type": "hello", "ticket": ticket, "protocol": 1}))
        self._socket.recv(timeout=20)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        try:
            for raw in self._socket:
                frame = json.loads(raw)
                if frame.get("type") == "message.ephemeral":
                    with self._lock:
                        self._items.append(frame["message"])
        except Exception:
            return

    def replies_to(self, sent_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [m for m in self._items if m.get("in_reply_to_id") == sent_id]

    def close(self) -> None:
        self._socket.close()


def run_step(
    step: dict[str, Any], say: Callable[[str], str], fetch: Callable[[], list[dict[str, Any]]],
    tester_id: str, sleep: Callable[[float], None] = time.sleep, private: Callable[[str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    sleep(step.get("pause", 0))
    sent_id = say(step["say"])
    polls = min(int(step.get("timeout", 15)), MAX_TIMEOUT)
    wanted = step.get("expect_contains", [])
    replies: list[dict[str, Any]] = []
    for _ in range(polls):
        sleep(1)
        replies = replies_after(fetch(), sent_id, tester_id) + (private(sent_id) if private else [])
        text = "\n".join(r.get("content", "") for r in replies)
        if replies and all(w in text for w in wanted):
            break
    text = "\n".join(r.get("content", "") for r in replies)
    missing = [w for w in wanted if w not in text]
    return {"say": step["say"], "replies": [r.get("content", "") for r in replies], "missing": missing, "ok": bool(replies) and not missing}


def render(bot: str, results: list[dict[str, Any]]) -> str:
    lines = [f"# smoke transcript: {bot}", "", f"run at {datetime.now(timezone.utc).isoformat(timespec='seconds')}", ""]
    for r in results:
        lines += [f"## {'ok' if r['ok'] else 'FAIL'}: `{r['say']}`", ""]
        lines += [f"> {reply}" for reply in r["replies"]] or ["(no reply)"]
        lines += [f"missing: {', '.join(r['missing'])}"] if r["missing"] else []
        lines.append("")
    return "\n".join(lines)


def stop_bot(proc: subprocess.Popen[bytes], grace: float | None = None) -> None:
    """Asks the bot to exit and kills it when it does not, so a hung shutdown cannot strand the process."""
    limit = STOP_GRACE if grace is None else grace
    proc.terminate()
    try:
        proc.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=limit)


def write_transcript(name: str, results: list[dict[str, Any]]) -> Path:
    TRANSCRIPT_DIR.mkdir(exist_ok=True)
    out = TRANSCRIPT_DIR / f"smoke-{name}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.md"
    out.write_text(render(name, results))
    return out


def shut_down(proc: subprocess.Popen[bytes], private: PrivateReplies) -> None:
    try:
        stop_bot(proc)
    finally:
        private.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, epilog=ENV_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bot", help="directory name under bots/")
    ap.add_argument("--manifest", help="file name under scripts/smoke/, default <bot>.json")
    args = ap.parse_args(argv)
    missing = missing_env(dict(os.environ))
    if missing:
        print(f"refusing to run, set: {', '.join(missing)}", file=sys.stderr)
        return 2
    try:
        name, bot_dir, manifest_path = bot_paths(args.bot, args.manifest)
        manifest = load_manifest(manifest_path)
    except ValueError as err:
        print(f"refusing to run: {err}", file=sys.stderr)
        return 2
    base, channel = os.environ["SLIMM_URL"].rstrip("/"), os.environ["SLIMM_SMOKE_CHANNEL"]
    problem = base_url_problem(base)
    if problem:
        print(f"refusing to run: {problem}", file=sys.stderr)
        return 2
    http = httpx.Client(base_url=base, timeout=20, headers={"authorization": f"Bearer {os.environ['SLIMM_SMOKE_TESTER_TOKEN']}"})
    tester_id = http.get("/me").raise_for_status().json()["id"]

    def say(text: str) -> str:
        mid = str(uuid.uuid4())
        http.post(f"/channels/{channel}/messages", json={"id": mid, "content": text}).raise_for_status()
        return mid

    def fetch() -> list[dict[str, Any]]:
        return http.get(f"/channels/{channel}/messages", params={"limit": 50}).raise_for_status().json()

    private = PrivateReplies(base, os.environ["SLIMM_SMOKE_TESTER_TOKEN"])
    proc = subprocess.Popen([sys.executable, "bot.py"], cwd=bot_dir, env=bot_env(dict(os.environ), channel, manifest.get("env", {})))
    results: list[dict[str, Any]] = []
    try:
        bot_id = os.environ.get("SLIMM_SMOKE_BOT_ID")
        limit = manifest.get("register_wait", REGISTER_WAIT)
        if bot_id and limit:
            wait_until_registered(lambda: has_commands(http.get(f"/bots/{bot_id}/commands").json()), limit)
        time.sleep(manifest.get("ready_seconds", 8) if not bot_id or not limit else 2)
        for step in manifest["steps"]:
            results.append(run_step(step, say, fetch, tester_id, private=private.replies_to))
    finally:
        try:
            out = write_transcript(name, results)
        finally:
            shut_down(proc, private)
    failed = [r for r in results if not r["ok"]]
    print(f"{len(results) - len(failed)}/{len(results)} steps ok, transcript at {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
