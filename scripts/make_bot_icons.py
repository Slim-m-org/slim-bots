#!/usr/bin/env python3
"""Draws some of the bots/*/icon.png files; needs ImageMagick with librsvg.
Run: npm install --no-save lucide-static && python scripts/make_bot_icons.py"""

from __future__ import annotations

import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GLYPHS = ROOT / "node_modules" / "lucide-static" / "icons"
SIDE = 512
# Lucide draws on a 24 unit grid with a 2 unit stroke; 12 px a unit leaves an even margin.
SCALE = 12
OFFSET = (SIDE - 24 * SCALE) // 2

ICONS = {
    "_template": ("bot", "#64748b"),
    "cs2": ("crosshair", "#9b6a2f"),
    "cs2-1v1": ("swords", "#963c22"),
    "draw": ("brush", "#a8479c"),
    "events": ("calendar-days", "#4f56c4"),
    "homelab": ("house", "#1f6f54"),
    "jellyfin": ("circle-play", "#5b3f8c"),
    "memories": ("history", "#8c5a66"),
    "minecraft": ("pickaxe", "#4a7c24"),
    "pelican": ("server", "#2f4c70"),
    "ping": ("arrow-left-right", "#0f8aa8"),
    "radarr": ("clapperboard", "#7a5a12"),
    "seerr": ("message-square-plus", "#8a6fd1"),
    "sonarr": ("tv", "#3d7fd6"),
    "warns": ("triangle-alert", "#d9480f"),
    "youtube": ("popcorn", "#d13f4f"),
}


def svg_for(glyph: str, colour: str) -> str:
    """The whole picture as one svg, the glyph's own shapes inside a scaled group."""
    shapes = "".join(
        ET.tostring(shape, encoding="unicode").replace(' xmlns="http://www.w3.org/2000/svg"', "")
        for shape in ET.fromstring(glyph)
    ).replace("ns0:", "").replace(' xmlns:ns0="http://www.w3.org/2000/svg"', "")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{SIDE}" height="{SIDE}">'
        f'<rect width="{SIDE}" height="{SIDE}" fill="{colour}"/>'
        f'<g transform="translate({OFFSET} {OFFSET}) scale({SCALE})" fill="none" stroke="#ffffff" '
        f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">{shapes}</g></svg>'
    )


def draw(svg: str, target: Path) -> None:
    command = ["magick", "rsvg:-", "-alpha", "off", "-depth", "8", "-strip", f"png24:{target}"]
    subprocess.run(command, input=svg.encode(), check=True)


def main() -> int:
    if not GLYPHS.is_dir():
        print(__doc__, file=sys.stderr)
        return 2
    for bot, (name, colour) in ICONS.items():
        draw(svg_for((GLYPHS / f"{name}.svg").read_text(encoding="utf-8"), colour), ROOT / "bots" / bot / "icon.png")
    return 0


if __name__ == "__main__":
    sys.exit(main())
