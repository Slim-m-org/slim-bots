"""The picture sent into the call while there is no film frame to show: the title, what is being waited for, and signs of life."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import glob
import io
import logging
import time

import jellyfin_core
from slimbots.media import format_hms
from slimbots.web import ServiceError

try:
    from PIL import Image, ImageDraw, ImageEnhance, ImageFont
except ImportError:  # the party runs without the picture; only this screen needs Pillow
    Image = None

PATIENCE_SECONDS = 1.0  # a wait shorter than this shows nothing, so a quick start never flashes the screen
FILM_PATIENCE_SECONDS = 4.0  # over a film frame the wait is kinder than a flash: a seek in a 4K film takes up to 2 s
FRAMES_PER_SECOND = 10
SWEEP_SECONDS = 2.4
GROUND = (27, 33, 48)  # clearly lit, so it cannot be taken for a stalled black picture
INK = (242, 244, 248)
MUTED = (176, 186, 204)
TRACK = (70, 80, 104)

log = logging.getLogger("jellyfin")
# Heights as shares of the frame: a title line, the space under the title, the heading down to the bar, and the bar with its time.
LINE, UNDER_TITLE, HEADING, UNDER_BAR = 0.11, 0.04, 0.13, 0.10
FONT_DIRS = ("/usr/share/fonts", "/usr/local/share/fonts")
PREFERRED_FONTS = ("DejaVuSans.ttf", "NotoSans-Regular.ttf", "NotoSans[wght].ttf", "LiberationSans-Regular.ttf", "NotoSansCJK")


@functools.lru_cache(maxsize=1)
def _font_files():
    found = [p for d in FONT_DIRS for ext in ("ttf", "ttc", "otf") for p in glob.glob(f"{d}/**/*.{ext}", recursive=True)]

    def rank(path):
        name = path.rsplit("/", 1)[-1]
        preferred = next((i for i, want in enumerate(PREFERRED_FONTS) if name.startswith(want)), len(PREFERRED_FONTS))
        return preferred, "Sans" not in name, "Regular" not in name, path

    return sorted(found, key=rank)


def _glyph(font, char):
    mask = font.getmask(char)
    return mask.size, bytes(mask)


@functools.lru_cache(maxsize=32)
def _font_for(text):
    """The first installed font that has every character of `text`, or None: a row of empty boxes is worse than no title."""
    wanted = {c for c in text if c.isprintable() and not c.isspace()}
    for path in _font_files():
        with contextlib.suppress(OSError):
            font = ImageFont.truetype(path, 40)
            missing = _glyph(font, "\U000fffff")
            if all(_glyph(font, c) != missing for c in wanted):
                return path
    return None


def _font(text, size):
    path = _font_for(text)
    if path is None:
        return ImageFont.load_default(size)
    font = ImageFont.truetype(path, size)
    with contextlib.suppress(OSError, ValueError):
        font.set_variation_by_name("Regular")  # a variable font opens at its first weight, which for CJK is hairline
    return font


def _lines(text, font, room, most=2):
    """`text` wrapped by words, or by characters where a script has no spaces, ending in an ellipsis when it does not fit."""
    lines, line = [], ""
    for word in text.split():
        joined = f"{line} {word}" if line else word
        if font.getlength(joined) <= room:
            line = joined
            continue
        if line:
            lines.append(line)
        line = ""
        for char in word:
            if font.getlength(line + char) > room:
                lines.append(line)
                line = ""
            line += char
    lines.append(line)
    if len(lines) > most:
        lines = lines[:most]
        while lines[-1] and font.getlength(lines[-1] + "\u2026") > room:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip() + "\u2026"
    return lines


def _ground(width, height, artwork):
    if artwork:
        with contextlib.suppress(Exception):
            art = Image.open(io.BytesIO(artwork)).convert("RGB")
            scale = max(width / art.width, height / art.height)
            art = art.resize((max(width, round(art.width * scale)), max(height, round(art.height * scale))))
            left, top = (art.width - width) // 2, (art.height - height) // 2
            art = ImageEnhance.Brightness(art.crop((left, top, left + width, top + height))).enhance(0.45)
            return Image.blend(art, Image.new("RGB", (width, height), GROUND), 0.45)
    return Image.new("RGB", (width, height), GROUND)


def _planes(image):
    """I420 planes of `image` in the limited range a decoded film frame uses."""
    luma, blue, red = image.convert("YCbCr").split()
    half = (image.width + 1) // 2, (image.height + 1) // 2
    chroma = [p.resize(half, Image.BOX).point(lambda v: round(128 + (v - 128) * 224 / 255)) for p in (blue, red)]
    return [luma.point(lambda v: round(16 + v * 219 / 255)), *chroma]


class Screen:
    """One size's loading picture, drawn once; only the band with the bar and the elapsed time changes between frames."""

    def __init__(self, width, height, title, heading, artwork=None):
        title = " ".join("".join(c for c in title if c.isprintable()).split())
        if not title.isascii() and _font_for(title) is None:
            title = ""
        base = _ground(width, height, artwork)
        draw = ImageDraw.Draw(base)
        title_font, heading_font = _font(title, round(height * 0.085)), _font(heading, round(height * 0.06))
        lines = _lines(title, title_font, width * 0.84) if title else []
        above = len(lines) * LINE + (UNDER_TITLE if lines else 0)
        y = height * (1 - above - HEADING - UNDER_BAR) / 2
        for line in lines:
            draw.text((width / 2, y), line, font=title_font, fill=INK, anchor="ma")
            y += height * LINE
        y += height * UNDER_TITLE if lines else 0
        draw.text((width / 2, y), heading, font=heading_font, fill=MUTED, anchor="ma")
        self._top = (round(y + height * HEADING) // 2) * 2
        self._band = base.crop((0, self._top, width, self._top + (round(height * 0.14) // 2) * 2))
        self._time_font = _font("0:00", round(height * 0.045))
        self._planes = _planes(base)

    def image(self, elapsed):
        """The band as it is `elapsed` seconds in."""
        band = self._band.copy()
        draw = ImageDraw.Draw(band)
        width, height = band.size
        left, right, thick = width * 0.35, width * 0.65, max(4, round(height * 0.07))
        draw.rounded_rectangle((left, 0, right, thick), radius=thick / 2, fill=TRACK)
        piece = (right - left) * 0.3
        travel = (elapsed / SWEEP_SECONDS) % 2
        at = left + (right - left - piece) * (travel if travel <= 1 else 2 - travel)
        draw.rounded_rectangle((at, 0, at + piece, thick), radius=thick / 2, fill=INK)
        draw.text((width / 2, height * 0.35), format_hms(elapsed), font=self._time_font, fill=MUTED, anchor="ma")
        return band

    def frame(self, elapsed):
        for plane, part, scale in zip(self._planes, _planes(self.image(elapsed)), (1, 2, 2)):
            plane.paste(part, (0, self._top // scale))
        return b"".join(plane.tobytes() for plane in self._planes)


async def _fetch_artwork(item):
    """The backdrop of the title or its series, else its poster; None where Jellyfin has neither."""
    why = "none listed"
    for path in (f"/Items/{item.get('SeriesId') or item['Id']}/Images/Backdrop/0", f"/Items/{item['Id']}/Images/Primary"):
        try:
            found = await jellyfin_core.service().get_bytes(path)
            if found:
                return found
        except (ServiceError, OSError) as err:
            why = type(err).__name__
    log.info("no artwork for the loading screen (%s)", why)
    return None


def artwork_for(session):
    """This title's artwork, fetched once however often its screen comes up."""
    task = session.artwork.get(session.item_id)
    if task is None:
        task = session.artwork[session.item_id] = asyncio.ensure_future(_fetch_artwork(session.item))
    return asyncio.shield(task)


async def show(session, heading):
    """Sends the screen until cancelled; a failure to draw costs the picture, never the party or the bot."""
    if Image is None:
        return
    try:
        await _show(session, heading)
    except Exception as err:
        log.error("the loading screen could not be drawn", exc_info=err)


async def _show(session, heading):
    """The artwork joins when it arrives, and a new quality gets a screen of its own size."""
    since = time.monotonic()
    art = artwork_for(session)
    screen = made_for = None
    try:
        while True:
            key = session.quality.frame_size, art.done()
            if key != made_for:
                artwork = art.result() if art.done() and not art.exception() else None
                screen = await asyncio.to_thread(Screen, *key[0], session.title, heading, artwork)
                made_for = key
            width, height = key[0]
            rtc = session.voice_session.rtc
            data = screen.frame(time.monotonic() - since)
            # A quality change or direct play replaces or removes the source under this.
            with contextlib.suppress(Exception):
                session._show(rtc.VideoFrame(width, height, rtc.VideoBufferType.I420, data))
                session.film_on_screen = False
            await asyncio.sleep(1 / FRAMES_PER_SECOND)
    finally:
        art.cancel()
