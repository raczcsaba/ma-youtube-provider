"""YouTube (videos) - custom Music Assistant music provider.

Searches ALL of YouTube (not just the YouTube Music catalog), so video-only
uploads show up in the normal MA search. Audio is streamed directly from
YouTube via yt-dlp (no download). Stream URLs for the top search results are
resolved in the background, so clicking a result starts almost instantly.

Pasting a YouTube link (watch / youtu.be / shorts / music.youtube.com) into
the MA search returns exactly that video.

Unofficial: not part of, or endorsed by, Music Assistant, YouTube or Google.
Modified in this fork for audio selection, caching, prefetch, diagnostics and provider settings.
https://github.com/raczcsaba/ma-youtube-provider (Apache-2.0)
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from io import StringIO
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    MediaNotFoundError,
    SetupFailedError,
    UnplayableMediaError,
)
from music_assistant_models.media_items import (
    Artist,
    AudioFormat,
    ItemMapping,
    MediaItemImage,
    ProviderMapping,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.helpers.util import install_package
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

CONF_USE_PO_TOKEN = "use_po_token_server"
CONF_PO_TOKEN_SERVER_URL = "po_token_server_url"
CONF_COOKIE = "cookie"
DEFAULT_PO_TOKEN_SERVER_URL = "http://127.0.0.1:4416"
PO_TOKEN_PLUGIN = "bgutil-ytdlp-pot-provider"

CONF_FORMAT = "audio_preference"
CONF_PREFETCH = "prefetch_count"
CONF_DIAGNOSTICS = "youtube_diagnostics"
CONF_TTL = "stream_cache_minutes"
SELECTORS = {
    "auto": "bestaudio",
    "opus": "bestaudio[acodec=opus]/bestaudio",
    "aac": "bestaudio[acodec^=mp4a.40.]/bestaudio[acodec=aac]/bestaudio",
}
MAX_STREAMS = 128
MAX_METADATA = 1024
_EVENT_IDS = count(1)

PREFETCH_COUNT = 3  # resolve stream urls for this many top search results
PREFETCH_CONCURRENCY = 2
PREFETCH_DELAY = 1.0
STREAM_MIN_REMAINING = 600  # re-resolve if a cached url expires within 10 min
DEFAULT_STREAM_URL_EXPIRATION = 3600

SUPPORTED_FEATURES = {
    ProviderFeature.SEARCH,
    ProviderFeature.ARTIST_TOPTRACKS,
}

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
_CHANNEL_SUFFIX_RE =re.compile(r"(?:\s*-\s*Topic|VEVO|\s+Official)$", re.IGNORECASE)


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    # Bind-mounted providers miss the translation build step for bundled providers.
    await mass.translations.load_provider_strings(manifest.domain, str(Path(__file__).parent))
    return YouTubeVideoProvider(mass, manifest, config, SUPPORTED_FEATURES)


def _remember(cache: dict, key: str, value: Any, limit: int) -> None:
    """Bound each instance's cache, evicting the oldest write first."""
    cache.pop(key, None)
    if len(cache) >= limit:
        del cache[next(iter(cache))]
    cache[key] = value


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


def to_netscape(cookie: str) -> str:
    """Convert a raw 'a=b; c=d' cookie header to netscape format for yt-dlp."""
    lines = ["# Netscape HTTP Cookie File"]
    for part in cookie.split(";"):
        if "=" not in part:
            continue
        name, value = part.strip().split("=", 1)
        lines.append(f".youtube.com\tTRUE\t/\tTRUE\t2000000000\t{name}\t{value}")
    return "\n".join(lines) + "\n"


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


class YouTubeVideoProvider(MusicProvider):
    """Music provider that searches and streams any YouTube video."""

    _yt_dlp: Any = None
    _pot_url: str | None
    _netscape_cookie: str | None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """MA 2.11 reads these options before initializing the instance."""
        # MA resolves labels, help and option titles by key for each client's locale.
        return (
            ConfigEntry(
                key=CONF_FORMAT, type=ConfigEntryType.STRING, default_value="auto",
                options=[ConfigValueOption(value) for value in SELECTORS],
                requires_reload=True,
            ),
            ConfigEntry(
                key=CONF_PREFETCH, type=ConfigEntryType.INTEGER, default_value=PREFETCH_COUNT,
                range=(0, 5), requires_reload=True,
            ),
            ConfigEntry(
                key=CONF_TTL, type=ConfigEntryType.INTEGER, default_value=0,
                range=(0, 360), advanced=True, requires_reload=True,
            ),
            ConfigEntry(
                key=CONF_DIAGNOSTICS, type=ConfigEntryType.BOOLEAN, default_value=False,
                advanced=True, requires_reload=True,
            ),
            ConfigEntry(
                key=CONF_USE_PO_TOKEN, type=ConfigEntryType.BOOLEAN, default_value=False,
                advanced=True, requires_reload=True,
            ),
            ConfigEntry(
                key=CONF_PO_TOKEN_SERVER_URL, type=ConfigEntryType.STRING,
                depends_on=CONF_USE_PO_TOKEN, depends_on_value=True,
                default_value=DEFAULT_PO_TOKEN_SERVER_URL,
                required=False, advanced=True, requires_reload=True,
            ),
            ConfigEntry(
                key=CONF_COOKIE, type=ConfigEntryType.SECURE_STRING,
                required=False, advanced=True, requires_reload=True,
            ),
        )

    async def handle_async_init(self) -> None:
        """Set up the provider."""
        logging.getLogger("yt_dlp").setLevel(self.logger.level + 10)
        await install_package("yt-dlp[default]")
        self._pot_url = None
        if self.config.get_value(CONF_USE_PO_TOKEN, False):
            await install_package(PO_TOKEN_PLUGIN)
            url = str(self.config.get_value(CONF_PO_TOKEN_SERVER_URL) or "").strip()
            self._pot_url = (url or DEFAULT_PO_TOKEN_SERVER_URL).rstrip("/")
        try:
            self._yt_dlp = await asyncio.to_thread(importlib.import_module, "yt_dlp")
        except ImportError as err:
            raise SetupFailedError("Package yt_dlp failed to install") from err
        self._selector = SELECTORS.get(self.config.get_value(CONF_FORMAT), "bestaudio")
        self._prefetch_count = int(self.config.get_value(CONF_PREFETCH, PREFETCH_COUNT))
        self._max_age = int(self.config.get_value(CONF_TTL, 0)) * 60
        self._diagnostics = (
            bool(self.config.get_value(CONF_DIAGNOSTICS, False))
            and os.getenv("MA_YOUTUBE_DIAGNOSTICS") != "0"
        )
        cookie = self.config.get_value(CONF_COOKIE)
        self._netscape_cookie = to_netscape(str(cookie)) if cookie else None
        # video_id -> metadata dict (title, channel, channel_id, duration)
        self._meta: dict[str, dict[str, Any]] = {}
        # video_id -> (format dict, expires_at)
        self._streams: dict[str, tuple[dict[str, Any], float]] = {}
        self._inflight: dict[str, asyncio.Task[tuple[dict, float, dict]]] = {}
        self._artist_names: dict[str, str] = {}
        self._prefetch_sem = asyncio.Semaphore(PREFETCH_CONCURRENCY)
        self._search_gen = 0
        if self._pot_url is None:
            return
        try:
            async with self.mass.http_session.get(f"{self._pot_url}/ping", timeout=5) as resp:
                if resp.status != 200:
                    self.logger.warning("PO token server returned %s", resp.status)
        except Exception as err:
            self.logger.warning(
                "PO token server not reachable (%s); playback may fail", type(err).__name__
            )

    # ------------------------------------------------------------------ search

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """Search YouTube videos (returned as tracks)."""
        result = SearchResults()
        if MediaType.TRACK not in media_types:
            return result
        query = search_query.strip()
        self._search_gen += 1
        generation = self._search_gen
        if not query or limit <= 0:
            return result
        if video_id := extract_video_id(query):
            try:
                result.tracks = [await self.get_track(video_id)]
            except (MediaNotFoundError, UnplayableMediaError) as err:
                self.logger.warning("Could not load %s: %s", video_id, type(err).__name__)
            return result
        size = min(limit, 20)
        entries = await asyncio.to_thread(self._flat_extract, f"ytsearch{size}:{query}", size)
        tracks = self._tracks_from_entries(entries[:size])
        result.tracks = tracks
        if self._prefetch_count and generation == self._search_gen:
            self._schedule_prefetch([t.item_id for t in tracks[:self._prefetch_count]], generation)
        return result

    # ------------------------------------------------------------- items

    async def get_track(self, prov_track_id: str) -> Track:
        """Get track details by video id."""
        meta = self._meta.get(prov_track_id)
        if meta is None:
            _, _, meta = await self._resolve(prov_track_id)
        return self._track_from_meta(meta)

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get (minimal) artist details: a channel or a parsed artist name."""
        name = self._artist_names.get(prov_artist_id)
        if not name and prov_artist_id.startswith("name:"):
            name = prov_artist_id[5:]
        if not name:
            info = await asyncio.to_thread(
                self._flat_extract,
                f"https://www.youtube.com/channel/{prov_artist_id}/videos",
                1,
                True,
            )
            name = clean_channel(info.get("channel") or info.get("title") or prov_artist_id)
            _remember(self._artist_names, prov_artist_id, name, MAX_METADATA)
        url = (
            f"https://www.youtube.com/results?search_query={name}"
            if prov_artist_id.startswith("name:")
            else f"https://www.youtube.com/channel/{prov_artist_id}"
        )
        return Artist(
            item_id=prov_artist_id,
            provider=self.instance_id,
            name=name,
            provider_mappings={
                ProviderMapping(
                    item_id=prov_artist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=url,
                )
            },
        )

    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Channel uploads, or a search for the artist name."""
        if prov_artist_id.startswith("name:"):
            src = f"ytsearch20:{prov_artist_id[5:]}"
        else:
            src = f"https://www.youtube.com/channel/{prov_artist_id}/videos"
        entries = await asyncio.to_thread(self._flat_extract, src, 25)
        return self._tracks_from_entries(entries)

    # ------------------------------------------------------------- streaming

    @contextmanager
    def _timed(self, operation: str, video_id: str, **fields: Any) -> Iterator[dict[str, Any]]:
        """Log correlated timings without recording search text, URLs or credentials."""
        if not self._diagnostics or not self.logger.isEnabledFor(logging.INFO):
            yield fields
            return
        safe_id = video_id if re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id) else "-"
        tag = f"YTDIAG id={next(_EVENT_IDS)} op={operation} video={safe_id}"
        details = " ".join(f"{key}={value}" for key, value in fields.items())
        self.logger.info("%s start %s", tag, details)
        status = "ok"
        start = time.perf_counter()
        try:
            yield fields
        except (Exception, asyncio.CancelledError) as err:
            status = type(err).__name__
            raise
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            details = " ".join(f"{key}={value}" for key, value in fields.items())
            self.logger.info("%s end status=%s ms=%.1f %s", tag, status, elapsed_ms, details)

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return stream details (direct googlevideo url) for a video."""
        cached = self._streams.get(item_id)
        remaining = cached[1] - time.time() if cached else 0
        state = "miss" if not cached else "hit" if remaining > 0 else "stale"
        with self._timed("stream", item_id, cache=state, ttl_s=int(remaining)) as event:
            if cached and state == "hit":
                fmt, expires_at = cached
            else:
                fmt, expires_at, _ = await self._resolve(item_id, origin="playback")
            event["format"] = fmt.get("format_id")
            return StreamDetails(
                provider=self.instance_id,
                item_id=item_id,
                audio_format=audio_format_from_stream(fmt),
                stream_type=StreamType.HTTP,
                path=fmt["url"],
                can_seek=True,
                allow_seek=True,
                expiration=max(1, int(expires_at - time.time())),
            )

    async def _resolve(
        self, video_id: str, *, origin: str = "metadata"
    ) -> tuple[dict, float, dict]:
        """A cancelled search must not cancel a concurrent playback request."""
        if task := self._inflight.get(video_id):
            with self._timed("join", video_id, origin=origin):
                return await asyncio.shield(task)

        def finished(task: asyncio.Task) -> None:
            self._inflight.pop(video_id, None)
            if not task.cancelled():
                task.exception()  # observe failures even if every waiter cancelled

        task = asyncio.create_task(self._do_resolve(video_id, origin))
        self._inflight[video_id] = task
        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def _do_resolve(self, video_id: str, origin: str) -> tuple[dict, float, dict]:
        with self._timed("resolve", video_id, origin=origin) as event:
            info, fmt = await asyncio.to_thread(self._full_extract, video_id, origin)
            event["format"] = fmt.get("format_id")
        now = time.time()
        # Apply the safety margin to YouTube's deadline, never to the user's shorter TTL.
        expiry = parse_qs(urlparse(fmt["url"]).query).get("expire", [""])[0]
        expires_at = now + DEFAULT_STREAM_URL_EXPIRATION
        if expiry.isdecimal():
            expires_at = int(expiry) - STREAM_MIN_REMAINING
        if self._max_age:
            expires_at = min(expires_at, now + self._max_age)
        _remember(self._streams, video_id, (fmt, expires_at), MAX_STREAMS)
        meta = {
            "id": video_id,
            "title": info.get("title") or video_id,
            "channel": info.get("channel") or info.get("uploader") or "YouTube",
            "channel_id": info.get("channel_id"),
            "duration": info.get("duration"),
        }
        _remember(self._meta, video_id, meta, MAX_METADATA)
        return fmt, expires_at, meta

    def _schedule_prefetch(self, video_ids: list[str], gen: int) -> None:
        # MA searches while you type: only prefetch for the search that is
        # still the latest after PREFETCH_DELAY seconds.

        async def _prefetch(video_id: str) -> None:
            await asyncio.sleep(PREFETCH_DELAY)
            if gen != self._search_gen:
                return
            async with self._prefetch_sem:
                if gen != self._search_gen:
                    return
                cached = self._streams.get(video_id)
                if cached and cached[1] - time.time() > 0:
                    return
                try:
                    await self._resolve(video_id, origin="prefetch")
                except Exception as err:
                    self.logger.debug("Prefetch of %s failed: %s", video_id, type(err).__name__)

        for video_id in video_ids:
            self.mass.create_task(_prefetch(video_id))

    # ------------------------------------------------------------- yt-dlp (threads)

    def _base_opts(self) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "extractor_args": {
                "youtube": {"skip": ["translated_subs", "dash"]},
            },
        }
        if self._pot_url is not None:
            opts["extractor_args"]["youtubepot-bgutilhttp"] = {"base_url": [self._pot_url]}
        else:
            # An already installed plugin can otherwise probe its default localhost URL.
            opts["extractor_args"]["youtube"]["fetch_pot"] = ["never"]
        if self._netscape_cookie:
            opts["cookiefile"] = StringIO(self._netscape_cookie)
        return opts

    def _flat_extract(self, src: str, max_items: int = 20, whole: bool = False) -> Any:
        opts = self._base_opts()
        opts.update({"extract_flat": "in_playlist", "skip_download": True, "playlistend": max_items})
        opts.pop("noplaylist")
        with self._yt_dlp.YoutubeDL(opts) as ydl:
            origin = "search" if src.startswith("ytsearch") else "channel"
            try:
                with self._timed("yt-dlp.flat", "-", origin=origin):
                    info = ydl.extract_info(src, download=False) or {}
            except self._yt_dlp.utils.DownloadError as err:
                self.logger.warning("YouTube %s failed (%s)", origin, type(err).__name__)
                return {} if whole else []
        if whole:
            return info
        return info.get("entries") or []

    def _full_extract(self, video_id: str, origin: str) -> tuple[dict[str, Any], dict[str, Any]]:
        url = f"https://www.youtube.com/watch?v={video_id}"
        with self._yt_dlp.YoutubeDL(self._base_opts()) as ydl:
            try:
                with self._timed("yt-dlp.full", video_id, origin=origin):
                    info = ydl.extract_info(url, download=False)
            except self._yt_dlp.utils.DownloadError as err:
                msg = str(err)
                if "unavailable" in msg.lower() or "private" in msg.lower():
                    raise MediaNotFoundError(f"Video {video_id} is unavailable") from None
                raise UnplayableMediaError(f"Could not resolve audio for {video_id}") from None
            if not info or info.get("live_status") in ("is_upcoming", "is_live"):
                raise UnplayableMediaError(f"Video {video_id} is not available on demand")
            selector = ydl.build_format_selector(self._selector)
            fmt = next(selector({"formats": info.get("formats") or []}), None)
        if not fmt or not fmt.get("url"):
            raise UnplayableMediaError(f"No audio stream found for {video_id}")
        return info, fmt

    # ------------------------------------------------------------- parsing

    def _tracks_from_entries(self, entries: list[dict[str, Any]]) -> list[Track]:
        tracks: list[Track] = []
        for entry in entries:
            if not entry:
                continue
            video_id = entry.get("id")
            if not video_id or len(video_id) != 11:
                continue  # channel / playlist result
            if entry.get("live_status") in ("is_upcoming", "is_live"):
                continue
            meta = self._meta.get(video_id) or {
                "id": video_id,
                "title": entry.get("title") or video_id,
                "channel": entry.get("channel") or entry.get("uploader") or "YouTube",
                "channel_id": entry.get("channel_id"),
                "duration": entry.get("duration"),
            }
            _remember(self._meta, video_id, meta, MAX_METADATA)
            tracks.append(self._track_from_meta(meta))
        return tracks

    def _track_from_meta(self, meta: dict[str, Any]) -> Track:
        video_id = meta["id"]
        channel = clean_channel(meta["channel"])
        parsed_artist, title = split_artist_title(meta["title"], channel)
        if parsed_artist and parsed_artist.lower() != channel.lower():
            artist_id = "name:" + parsed_artist.replace("/", " ")
            artist_name = parsed_artist
        else:
            artist_id = meta.get("channel_id") or "name:" + channel.replace("/", " ")
            artist_name = channel
        _remember(self._artist_names, artist_id, artist_name, MAX_METADATA)
        cached = self._streams.get(video_id)
        audio_format = (
            audio_format_from_stream(cached[0])
            if cached and cached[1] - time.time() > 0
            else AudioFormat()
        )
        track = Track(
            item_id=video_id,
            provider=self.instance_id,
            name=title,
            provider_mappings={
                ProviderMapping(
                    item_id=video_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=True,
                    url=f"https://www.youtube.com/watch?v={video_id}",
                    audio_format=audio_format,
                )
            },
            disc_number=1,
            track_number=0,
        )
        track.artists = UniqueList(
            [
                ItemMapping(
                    media_type=MediaType.ARTIST,
                    item_id=artist_id,
                    provider=self.instance_id,
                    name=artist_name,
                )
            ]
        )
        if (duration := meta.get("duration")) is not None:
            track.duration = int(duration)
        track.metadata.images = UniqueList(
            [
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
                    provider=self.instance_id,
                    remotely_accessible=True,
                )
            ]
        )
        return track
