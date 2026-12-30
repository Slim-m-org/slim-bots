#!/usr/bin/env python3
"""Prints the `docker buildx bake` file that builds the bots' images from docker/bot.Dockerfile, or their names."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = "https://github.com/Slim-m-org/slim-bots"

# The stage of docker/bot.Dockerfile a bot is built on; every bot not named here needs only the library.
STAGES = {
    "draw": "pictures",
    "jellyfin": "film",
    "music": "film",
    "radarr": "arr",
    "seerr": "arr",
    "sonarr": "arr",
    "youtube": "call",
}

NO_IMAGE = {
    "_template": "a start for your own bot, not a bot to run",
    "arrkit": "the shared half of sonarr, radarr and seerr",
    "ping": "one file to read, written without the library on purpose",
}


def image_bots(root: Path = ROOT) -> list[str]:
    """Every bot folder that gets an image, so a new bot has one without being listed anywhere."""
    return sorted(p.parent.name for p in (root / "bots").glob("*/bot.py") if p.parent.name not in NO_IMAGE)


def stage_of(bot: str) -> str:
    return STAGES.get(bot, "plain")


def bake_file(bots: list[str], registry: str = "", version: str = "") -> dict:
    """With a registry each image is pushed there by digest, without a tag; without one bake tags them for this machine."""
    return {
        "group": {"default": {"targets": bots}},
        "target": {bot: _target(bot, registry, version) for bot in bots},
    }


def _target(bot: str, registry: str, version: str) -> dict:
    target = {
        "context": ".",
        "dockerfile": "docker/bot.Dockerfile",
        "args": {"BOT": bot, "STAGE": stage_of(bot)},
        "labels": {
            "org.opencontainers.image.source": SOURCE,
            "org.opencontainers.image.title": f"slim-m bot: {bot}",
            "org.opencontainers.image.documentation": f"{SOURCE}/blob/main/bots/{bot}/README.md",
            "org.opencontainers.image.licenses": "LicenseRef-PolyForm-Noncommercial-1.0.0",
        },
    }
    if version:
        target["labels"]["org.opencontainers.image.version"] = version
    if registry:
        target["output"] = [f"type=image,name={registry}/{bot},push-by-digest=true,name-canonical=true,push=true"]
        target["attest"] = ["type=provenance,mode=max", "type=sbom"]
    else:
        target["tags"] = [f"slim-bots/{bot}:dev"]
    return target


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--list", action="store_true", help="print the bots that get an image, one a line")
    ap.add_argument("--only", nargs="+", metavar="BOT", help="these bots instead of all of them")
    ap.add_argument("--registry", default="", help="push by digest to <registry>/<bot> instead of tagging slim-bots/<bot>:dev")
    ap.add_argument("--version", default="", help="the library version, written into the image as a label")
    args = ap.parse_args(argv)
    known = image_bots()
    unknown = sorted(set(args.only or []) - set(known))
    if unknown:
        ap.error(f"no image is built for: {', '.join(unknown)}")
    bots = args.only or known
    print("\n".join(bots) if args.list else json.dumps(bake_file(bots, args.registry, args.version), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
