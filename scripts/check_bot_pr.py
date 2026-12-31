#!/usr/bin/env python3
"""Structure gate for bot PRs: required files, and a slim-m pin that covers the library features a bot uses."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQUIRED_FILES = ("test_bot.py", "README.md", "requirements.txt")

# Feature pattern in bot source -> first slim-m release that provides it (see slimbots/CHANGELOG.md).
FEATURES: tuple[tuple[str, str, tuple[int, ...]], ...] = (
    (r"(?s)\.(?:command|group)\(.{0,400}?\bdm\s*=|\.reply_to_id\b|\.is_dm\b|\.use_in_channel\(", "dm= commands, ctx.is_dm, ctx.reply_to_id and ctx.use_in_channel", (0, 33, 0)),
    (r"\.try_send\(|\bbot\.log\b|\bbot\.connected\b|\bone_channel\s*=|\bonce\s*=", "client.try_send, bot.log, bot.connected, one_channel= and once=", (0, 32, 0)),
    (r"\bsetting\([^)]*\b(?:minimum|maximum)\s*=", "limits on a setting (minimum=, maximum=)", (0, 32, 0)),
    (
        r"\.(?:send|end)_poll\(|\.(?:reaction_users|clear_reactions)\(|\bclient\.history\(|\bcanvas\.edit\(|\binteraction\.author_can\(",
        "polls, reactions, client.history, Canvas.edit and interaction.author_can",
        (0, 32, 0),
    ),
    (r"\bon_(?:voice_join|voice_leave|screen_share|canvas_object_edited)\b", "the call and canvas events", (0, 32, 0)),
    (r"\bctx\.(?:send|reply)\([^\n]*\bcomponents\s*=|\bpublic_fallback\s*=\s*(?!True\b|False\b)", "buttons on ctx.send and an own public_fallback sentence", (0, 32, 0)),
    (r"\bmentions\s*=|\.deliver\(|\b(?:delivery_id|is_refusal|limit_mentions|written_mentions)\b|\.reset_cooldown\(", "mentions=, client.deliver and reset_cooldown", (0, 30, 0)),
    (r"(?s)\bset_watch_session\(.{0,400}?\bplayer\s*=|\.seek_control\b", "set_watch_session player and bot.seek_control", (0, 28, 0)),
    (r"\.has_canvas\b|\.hosts_call\b|\.is_thread\b|\b(?:canvas|voice)_enabled\b", "Channel.has_canvas, hosts_call and the canvas and call flags", (0, 27, 0)),
    (r"\brepost_of_author_id\b", "send(repost_of_author_id=...)", (0, 26, 0)),
    (r"\.author_can\(|\.author_permissions\(|\.permissions_in\(|\bspeak_refusal\b|\.channel_permissions\(", "ctx.author_can, space.permissions_in and speak_refusal", (0, 25, 0)),
    (r"\.ladder_reach\(|\.outranks\(|\.refresh_rank\(", "Space.ladder_reach and Member.outranks", (0, 24, 0)),
    (r"\bmanifest_command\b|\bSLIMM_CONNECTOR\b|\bBot\([^)]*\bconnector\s*=", "connector mode and manifest_command", (0, 23, 0)),
    (r"(?s)\bpublish_microphone\(.{0,400}?\baudio_queue_ms\s*=", "publish_microphone audio_queue_ms", (0, 21, 0)),
    (r"(?s)\bset_watch_session\(.{0,400}?\bprovider\s*=", "set_watch_session provider", (0, 22, 0)),
    (r"\bordered_events\b", "Bot ordered_events", (0, 21, 0)),
    (r"\.peek\([^)\n]*\bsize\s*=|\b(?:ssl_context|total_timeout)\s*=", "JsonService.peek, total_timeout and ssl_context", (0, 21, 0)),
    (r"\.on_disconnect\(", "VoiceSession.on_disconnect", (0, 20, 0)),
    (r"\bmax_replay_age\b|\bctx\.replayed\b|\.is_replay\(", "max_replay_age, ctx.replayed and is_replay", (0, 19, 0)),
    (
        r"(?s)\.(?:command|group)\(.{0,400}?\bsuggest\s*=|\.place_many\(|\bBatchUnavailable\b",
        "suggest= on a command and Canvas.place_many",
        (0, 18, 0),
    ),
    (r"\bclient\.download\(|\bResponseTooLarge\b", "AsyncClient.download", (0, 17, 0)),
    (r"(?s)\bset_watch_session\(.{0,400}?\bdirect_play\s*=", "set_watch_session direct_play", (0, 16, 0)),
    (r"\bfrom slimbots import [^\n]*\bstyle\b|\bslimbots\.style\b|\bchoices=\{", "slimbots.style and command choices", (0, 15, 0)),
    (r"\.run_cli\(|\.every\(|\brequires_message=|\b(?:KeyValueTable|LedgerTable)\b", "run_cli, every, requires_message and the kv/ledger tables", (0, 13, 0)),
    (
        r"\bslimbots\.(?:web|urlpolicy|chooser|media|text|jellyfin)\b|\bJsonService\b|\bjoin_to_speak\b|\bwatch_empty\b|\.channel_label\(",
        "slimbots.web, urlpolicy, chooser, media, text and the shared voice helpers",
        (0, 13, 0),
    ),
    (r"\bupdate_call_control\b", "bot.update_call_control", (0, 12, 0)),
    (r"(?s)\bcall_control\(.{0,400}?\boptions\s*=", "call controls that open a choice (options=)", (0, 11, 0)),
    (r"\baudio_queue_ms\b|\bvideo_encoder=", "publish_screen_share audio_queue_ms, video_codec and video_encoder", (0, 9, 7)),
    (r"\bslimbots\.hidden_chars\b|\bis_hidden_char\b|\bhas_hidden_char\b", "slimbots.hidden_chars", (0, 9, 4)),
    (r"\b(?:set|tick|end)_watch_session\b", "AsyncClient watch-session routes", (0, 9, 4)),
    (
        r"(?s)\b(?:reply_ephemeral|send_ephemeral(?:_to_press)?)\(.{0,400}?\b(?:embeds?|attachment_ids)\s*=",
        "embeds and files on a private reply",
        (0, 9, 3),
    ),
    (r"\bmoderation_head\b", "Bot.moderation_head", (0, 9, 2)),
    (r"\.joined_at\b", "Member.joined_at", (0, 9, 1)),
    (r"\bget_message\b|\bMessage\.fetch\b|\.restricted\b", "AsyncClient.get_message and Channel.restricted", (0, 9, 0)),
    (r"\bspace\.find_member\b|\bsetting\([^)]*\btype=(?:bool|dict)\b", "space.find_member and bool/dict settings", (0, 8, 0)),
    (r"\bbot\.call_control\b|\bbot\.message_menu\b", "call controls and message menu entries", (0, 7, 0)),
    (r"\btime_out_member\b|\blift_member_timeout\b", "AsyncClient.time_out_member / lift_member_timeout", (0, 6, 0)),
    (r"\bbot\.button\b|\bedit_components\b|\back_interaction\b", "message buttons (@bot.button, Interaction)", (0, 6, 0)),
    (r"\breply_ephemeral\b|\bsend_ephemeral\b", "ctx.reply_ephemeral / AsyncClient.send_ephemeral", (0, 6, 0)),
    (r"\bunpublish_screen_share\b", "VoiceSession.unpublish_screen_share", (0, 5, 1)),
    (r"\blisten_voice_chats\b|\bmention_commands\b|\bSLIMM_PREFIX\b", "voice-chat listening / @name commands", (0, 5, 0)),
    (r"\b(video_max_bitrate|video_max_framerate|audio_max_bitrate)\b", "publish bitrate ceilings", (0, 4, 3)),
    (r"\.voice\.find_member\b", "bot.voice.find_member", (0, 4, 1)),
    (r"\bensure_columns\b|\bbot\.canvas\(|\bbot\.voice\.join\b", "ensure_columns / bot.canvas / bot.voice.join", (0, 4, 0)),
)

# A minor in slimbots/CHANGELOG.md with no row above, and why none applies.
RELEASES_WITHOUT_A_FEATURE: dict[tuple[int, int], str] = {
    (0, 2): "pre-framework, before any pin this gate reads",
    (0, 3): "the framework rewrite, which every bot here already runs on",
    (0, 10): "fixes and a breaking AuthorFilter change, nothing a bot opts into",
    (0, 14): "an error-reply behaviour change, nothing a bot opts into",
    (0, 31): "the icon.png upload happens by itself, nothing in a bot's source asks for it",
}

PIN = re.compile(r"^\s*slim-m\s*(?P<op>>=|==|~=|>|<=|<|!=)?\s*(?P<ver>\d[\d.a-z]*)?", re.IGNORECASE)


def parse_version(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", text)[:3])


def dotted(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


def pinned_floor(requirements: str) -> tuple[int, ...] | None:
    """The lowest slim-m version the file allows; None when slim-m is not listed at all."""
    for line in requirements.splitlines():
        m = PIN.match(line)
        if not m or line.lstrip().startswith("#"):
            continue
        if m["op"] in (">=", "==", "~=", ">") and m["ver"]:
            return parse_version(m["ver"])
        return (0,)
    return None


def strip_comments_and_strings(source: str) -> str:
    """Drops comments and string literals so a feature named in prose does not count as a use."""
    source = re.sub(r'"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'', "", source)
    source = re.sub(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'', '""', source)
    return re.sub(r"#.*", "", source)


def bot_code(bot_dir: Path) -> str:
    files = sorted(p for p in bot_dir.glob("*.py") if not p.name.startswith("test_"))
    return "\n".join(strip_comments_and_strings(p.read_text()) for p in files)


IMPORT = re.compile(r"^[ \t]*(?:from|import)[ \t]+(\w+)", re.MULTILINE)


def sibling_packages(bot_dir: Path, code: str) -> list[Path]:
    """Directories under bots/ that this bot's code imports by name, such as the shared arrkit; a file of its own by that name wins."""
    names = {m for m in IMPORT.findall(code) if m != bot_dir.name and not (bot_dir / f"{m}.py").exists()}
    return sorted(d for d in (bot_dir.parent / n for n in names) if d.is_dir())


def code_with_siblings(bot_dir: Path) -> str:
    """The bot's own code plus, transitively, the code of every sibling package it imports."""
    seen, queue, parts = {bot_dir}, [bot_dir], []
    while queue:
        current = queue.pop()
        code = bot_code(current)
        parts.append(code)
        for sibling in sibling_packages(current, code):
            if sibling not in seen:
                seen.add(sibling)
                queue.append(sibling)
    return "\n".join(parts)


def dependents(bots_dir: Path, changed: set[str]) -> list[str]:
    """`changed` plus every bot that imports one of them, so a shared package change re-checks its users."""
    out = set(changed)
    for bot_dir in (p for p in bots_dir.iterdir() if p.is_dir()):
        if {d.name for d in sibling_packages(bot_dir, code_with_siblings(bot_dir))} & changed:
            out.add(bot_dir.name)
    return sorted(out)


def check_bot(bot_dir: Path) -> list[str]:
    name = bot_dir.name
    problems = [
        f"bots/{name}/{f} is missing"
        for f in REQUIRED_FILES
        if not (bot_dir / f).is_file()
    ]
    req = bot_dir / "requirements.txt"
    if not req.is_file():
        return problems
    floor = pinned_floor(req.read_text())
    code = code_with_siblings(bot_dir)
    for pattern, label, needed in FEATURES:
        if not re.search(pattern, code):
            continue
        if floor is None:
            problems.append(f"bots/{name}/requirements.txt does not list slim-m but the bot uses {label} (needs >={dotted(needed)})")
        elif floor < needed:
            problems.append(f"bots/{name}/requirements.txt pins slim-m>={dotted(floor)} but {label} needs >={dotted(needed)}")
    return problems


SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def listed_remote_refs(root: Path = ROOT) -> list[str]:
    cmd = ["git", "for-each-ref", "--format=%(refname:short)", "refs/remotes/origin"]
    out = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=False).stdout
    return [line for line in out.splitlines() if line and not line.endswith("/HEAD")]


def resolve_base(base: str, root: Path = ROOT) -> str:
    """The commit SHA of the listed origin ref equal to `base`; the argument itself never reaches git."""
    ref = next((r for r in listed_remote_refs(root) if r == base), None)
    if ref is None:
        raise ValueError(f"refusing --base {base!r}: not a remote-tracking ref of origin")
    cmd = ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"]
    sha = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=True).stdout.strip()
    if SHA.fullmatch(sha) is None:
        raise ValueError(f"refusing --base {base!r}: did not resolve to a commit")
    return sha


def changed_bots(base: str, root: Path = ROOT) -> list[str]:
    sha = resolve_base(base, root)
    cmd = ["git", "diff", "--name-only", f"{sha}...HEAD", "--", "bots"]
    out = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=True).stdout
    return sorted({p.split("/")[1] for p in out.splitlines() if p.startswith("bots/") and p.count("/") >= 2})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", help="git ref; check only bots changed since it (default: every bot)")
    args = ap.parse_args(argv)
    try:
        names = dependents(ROOT / "bots", set(changed_bots(args.base))) if args.base else sorted(p.name for p in (ROOT / "bots").iterdir() if p.is_dir())
    except ValueError as err:
        ap.error(str(err))
    problems: list[str] = []
    for name in names:
        bot_dir = ROOT / "bots" / name
        if bot_dir.is_dir():
            problems += check_bot(bot_dir)
    for p in problems:
        print(f"FAIL: {p}")
    print(f"checked {len(names)} bot(s): {'ok' if not problems else f'{len(problems)} problem(s)'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
