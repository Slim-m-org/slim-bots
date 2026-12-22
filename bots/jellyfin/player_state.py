"""What the call's player shows for this title: its own tracks, which are on, and that it can be seeked (slim-m decision 0050); see README.md."""

from __future__ import annotations

import collections
import re

from slimbots.hidden_chars import is_hidden_char

import languages
import quality
import tracks

SEEK_CONTROL_ID = "jf-seek"
# A client with the seek bar draws its own back and forward buttons, which add up without a request each.
SKIP_CONTROL_IDS = ("jf-back", "jf-forward")
QUALITY_CONTROL_ID = "jf-quality"
CAPTIONS_CONTROL_ID = "jf-captions"
AUDIO_CONTROL_ID = "jf-audio"
MAX_OPTIONS = 64  # the server's cap on one control's live options
MAX_LABEL_CHARS = 64
PICTURE_CODECS = ("pgssub", "dvdsub", "dvbsub", "xsub", "hdmv_pgs_subtitle", "dvd_subtitle")
FORMAT_WORDS = re.compile(r"\b(srt|subrip|ass|ssa|pgs|pgssub|vobsub|webvtt|vtt|sdh|cc|forced|subtitles?|full|dialogue)\b", re.IGNORECASE)


def _language(stream):
    key = tracks.stream_language(stream)
    return languages.language_name(key) if key else None


def _detail(stream, language):
    """What a track's own title says beyond its language and file format, such as `Simplified` or `Commentary by the director`."""
    title = FORMAT_WORDS.sub(" ", "".join(c for c in stream.get("Title") or "" if not is_hidden_char(c)))
    if language:
        title = re.sub(rf"\b{re.escape(language)}\b", " ", title, flags=re.IGNORECASE)
    return " ".join(re.sub(r"[\[\](){}/|_,-]+", " ", title).split())


def _clip(text, room=MAX_LABEL_CHARS):
    return text if len(text) <= room else text[: room - 1].rstrip() + "\u2026"


def _named(language, notes):
    """`English (SDH)`; a track with no language is named by what its title says."""
    if language is None:
        return notes[0] if len(notes) == 1 else f"{notes[0]} ({', '.join(notes[1:])})" if notes else "Unknown"
    return f"{language} ({', '.join(notes)})" if notes else language


def _unique(names):
    """Numbers names that are still the same, so no two choices read alike."""
    seen, counts = collections.Counter(), collections.Counter(names)
    out = []
    for name in names:
        seen[name] += 1
        out.append(f"{_clip(name, MAX_LABEL_CHARS - 4)} {seen[name]}" if counts[name] > 1 else _clip(name))
    return out


def caption_labels(item):
    """One short name per subtitle track, in file order."""
    subs = tracks.streams(item, "Subtitle")
    base = []
    for stream in subs:
        language = _language(stream)
        notes = [n for n in (
            _detail(stream, language), "SDH" if tracks.is_hearing_impaired(stream) else "", "forced" if stream.get("IsForced") else "",
        ) if n]
        base.append((language, notes))
    names = [_named(*b) for b in base]
    counts = collections.Counter(names)
    for at, stream in enumerate(subs):
        # A picture track looks different from a text one, and is the only difference when a file carries both.
        if counts[names[at]] > 1 and (stream.get("Codec") or "").lower() in PICTURE_CODECS:
            language, notes = base[at]
            names[at] = _named(language, [*notes, "picture"])
    return _unique(names)


def audio_labels(item):
    """One short name per audio track; the title's detail shows only where the language alone would not tell tracks apart."""
    audios = tracks.streams(item, "Audio")
    plain = [_named(_language(a), ["commentary"] if tracks.COMMENTARY.search(tracks.text_of(a)) else []) for a in audios]
    counts = collections.Counter(plain)
    names = []
    for name, stream in zip(plain, audios):
        detail = _detail(stream, _language(stream))
        names.append(_named(_language(stream), [detail]) if counts[name] > 1 and detail else name)
    return _unique(names)


def _choice(control_id, options, selected_id):
    options = options[:MAX_OPTIONS]
    choice = {"control_id": control_id, "options": [{"id": i, "label": label} for i, label in options]}
    if any(i == selected_id for i, _ in options):
        choice["selected_id"] = selected_id
    return choice


def track_option(kind, index):
    """`tracks.NAMED_TRACK` reads these back."""
    return f"{kind}{index}"


def player(session):
    """The `player` part of the watch session: a choice with nothing to choose is hidden rather than shown empty."""
    subs, audios = tracks.streams(session.item, "Subtitle"), tracks.streams(session.item, "Audio")
    audio_shown, subtitle_shown = session.tracks_shown or (session.audio_stream_index, session.subtitle_stream_index)
    hidden, choices = list(SKIP_CONTROL_IDS), []
    if subs:
        failed = session.captions.failed_name()
        off = _clip(f"Off, {failed} could not be loaded") if failed else "Off"
        names = caption_labels(session.item)
        if session.captions.preparing():
            subtitle_shown = session.subtitle_stream_index
            names = [_clip(f"{n} (loading)") if s["Index"] == subtitle_shown else n for s, n in zip(subs, names)]
        options = [(tracks.OFF, off), *((track_option("s", s["Index"]), name) for s, name in zip(subs, names))]
        choices.append(_choice(CAPTIONS_CONTROL_ID, options, tracks.OFF if subtitle_shown is None else track_option("s", subtitle_shown)))
    else:
        hidden.append(CAPTIONS_CONTROL_ID)
    if len(audios) > 1:
        heard = tracks.playing_audio(session.item, audio_shown)
        options = [(track_option("a", a["Index"]), name) for a, name in zip(audios, audio_labels(session.item))]
        choices.append(_choice(AUDIO_CONTROL_ID, options, track_option("a", heard["Index"])))
    else:
        hidden.append(AUDIO_CONTROL_ID)
    choices.append(_choice(QUALITY_CONTROL_ID, quality.options(), quality.preset_name(session.quality)))
    state = {"hidden_control_ids": hidden, "choices": choices}
    if session.duration_seconds:
        state["seek_control_id"] = SEEK_CONTROL_ID
    return state
