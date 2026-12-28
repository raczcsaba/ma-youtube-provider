"""Parse YouTube links, display names and audio format metadata."""

from __future__ import annotations

import re
from typing import Any

from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

# MA replaces "/" with " " in the query before calling providers, so accept both
_VIDEO_ID_RE = re.compile(
    r"(?:youtube\.com[/\s]+(?:watch\?(?:\S*&)?v=|shorts[/\s]+|live[/\s]+|embed[/\s]+|v[/\s]+)"
    r"|youtu\.be[/\s]+)([A-Za-z0-9_-]{11})"
)
_JUNK_RE = re.compile(
    r"\s*[\(\[【]\s*(?:official\s*)?(?:hd\s*|hq\s*|4k\s*)?(?:music\s*)?"
    r"(?:video|audio|lyrics?(?:\s*video)?|videoclip|video\s*clip|clip|hd|hq|4k|"
    r"full\s*hd|visuali[sz]er|audio\s*only|official)[^\)\]】]*[\)\]】]",
    re.IGNORECASE,
)
# leading tags like "|[FULL VERSION]|", "【MV】", "[4K]" before the real title
_LEADING_TAG_RE = re.compile(r"^(?:\s*[|│]?\s*[\[【\(][^\]】\)]{0,30}[\]】\)]\s*[|│]?\s*)+")
MAX_ARTIST_LEN = 40
_CHANNEL_SUFFIX_RE = re.compile(r"(?:\s*-\s*Topic|VEVO|\s+Official)$", re.IGNORECASE)


def extract_video_id(text: str) -> str | None:
    """Return the video id if text is a YouTube link."""
    if match := _VIDEO_ID_RE.search(text):
        return match.group(1)
    return None


def clean_channel(name: str) -> str:
    """Strip ' - Topic' / 'VEVO' style suffixes from a channel name."""
    return _CHANNEL_SUFFIX_RE.sub("", name or "").strip() or (name or "Unknown")


def split_artist_title(raw_title: str, channel: str) -> tuple[str | None, str]:
    """Split 'Artist - Title (Official Video)' into (artist, title).

    Returns artist None when the title has no artist part (use the channel).
    """
    title = _JUNK_RE.sub("", raw_title).strip() or raw_title
    title = _LEADING_TAG_RE.sub("", title).strip() or title
    for sep in (" - ", " – ", " — ", " | "):
        if sep in title:
            artist, name = title.split(sep, 1)
            artist, name = artist.strip(), name.strip()
            if artist and name and sep != " | ":
                if len(artist) > MAX_ARTIST_LEN or "|" in artist:
                    # not a real artist name -> keep full title, use the channel
                    return None, title
                return artist, name
            if sep == " | " and artist:
                # 'Title | Channel stuff' -> keep the first part as title
                return None, artist
    return None, title


def audio_format_from_stream(fmt: dict[str, Any]) -> AudioFormat:
    """Map the selected yt-dlp audio format to MA, without guessing a codec."""
    container = ContentType.try_parse(fmt.get("audio_ext") or fmt.get("ext") or "?")
    codec_name = (fmt.get("acodec") or "?").lower()
    codec = (
        ContentType.AAC if codec_name.startswith("mp4a.40.") else ContentType.try_parse(codec_name)
    )
    # MA 2.11 has no WebM content type. Use the actual audio codec in that case.
    audio = AudioFormat(
        content_type=codec if container == ContentType.UNKNOWN else container,
        codec_type=codec,
    )
    if str(fmt.get("audio_channels")).isdigit():
        audio.channels = int(fmt["audio_channels"])
    if fmt.get("asr"):
        audio.sample_rate = int(fmt["asr"])
    if fmt.get("abr"):
        audio.bit_rate = round(fmt["abr"])
    return audio
