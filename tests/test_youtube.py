"""Offline provider tests with MA models and yt-dlp, without running a server."""

import asyncio
import logging
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import yt_dlp
from music_assistant_models.enums import ContentType, MediaType

with patch.dict("sys.modules", {
    "music_assistant.helpers.util": SimpleNamespace(install_package=AsyncMock()),
    "music_assistant.models.music_provider": SimpleNamespace(MusicProvider=object),
}):
    import youtube as yt

VIDEO = "0tB5QLoSePo"


async def inline(fn, *args):
    return fn(*args)


def audio_format(num, ext, codec, bitrate, rate):
    return dict(format_id=num, ext=ext, acodec=codec, abr=bitrate, asr=rate,
                audio_channels=2, vcodec="none", protocol="https",
                url=f"https://example.org/{num}?expire={int(time.time()) + 7200}")


AAC = audio_format("140", "m4a", "mp4a.40.2", 129.472, 44100)
OPUS = audio_format("251", "webm", "opus", 125.826, 48000)


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(asyncio, "to_thread", inline))
        self.extract = self.enterContext(patch.object(
            yt_dlp.YoutubeDL, "extract_info", return_value={"formats": [AAC, OPUS]}
        ))
        self.player = await self.provider()

    async def provider(self, **options):
        p = yt.YouTubeVideoProvider()
        p.instance_id = p.domain = "youtube"
        p.logger = logging.getLogger("test.youtube")
        p.mass = Mock()
        p.mass.http_session.get.return_value = unittest.mock.MagicMock()
        p.mass.http_session.get.return_value.__aenter__.return_value.status = 200
        p.config = Mock()
        p.config.get_value.side_effect = options.get
        await p.handle_async_init()
        return p

    async def test_url_expiration_and_diagnostics(self):
        with patch.dict("os.environ", {"MA_YOUTUBE_DIAGNOSTICS": "1"}):
            p = await self.provider()
        with self.assertLogs(p.logger, "INFO") as logs:
            for _ in range(2):
                stream = await p.get_stream_details(VIDEO, MediaType.TRACK)
            self.assertEqual(stream.audio_format.codec_type, ContentType.OPUS)
            self.assertEqual(stream.audio_format.bit_rate, 126)
            self.assertLessEqual(stream.expiration, 7200 - yt.STREAM_MIN_REMAINING)
            self.assertGreater(stream.expiration, 6500)
            self.assertEqual(self.extract.call_count, 1)
            p._streams[VIDEO] = OPUS, time.time() - 1
            await p.get_stream_details(VIDEO, MediaType.TRACK)
            self.assertEqual(self.extract.call_count, 2)
        text = str(logs.output)
        self.assertIn("cache=hit", text)
        self.assertIn("cache=stale", text)
        self.assertNotIn("example.org", text)

    async def test_limit_no_prefetch_and_errors(self):
        p = self.player
        self.enterContext(patch.object(yt, "PREFETCH_COUNT", 0))
        self.extract.return_value = {"entries": [{"id": VIDEO}, {"id": "abcdefghijk"}]}
        result = await p.search("test", [MediaType.TRACK], 1)
        self.assertEqual(len(result.tracks), 1)
        p.mass.create_task.assert_not_called()
        self.extract.side_effect = yt_dlp.utils.DownloadError("private query")
        with self.assertLogs(p.logger, "WARNING") as logs:
            self.assertFalse((await p.search("test", [MediaType.TRACK])).tracks)
        self.assertNotIn("private query", str(logs.output))

    async def test_failed_extraction_can_be_retried(self):
        self.extract.side_effect = yt_dlp.utils.DownloadError("temporary failure")
        with self.assertRaises(yt.UnplayableMediaError):
            await self.player.get_stream_details(VIDEO, MediaType.TRACK)
        self.assertFalse(self.player._inflight)
        self.assertNotIn(VIDEO, self.player._streams)
        self.extract.side_effect = None
        stream = await self.player.get_stream_details(VIDEO, MediaType.TRACK)
        self.assertEqual(stream.path, OPUS["url"])
        self.assertEqual(self.extract.call_count, 2)

    async def test_eviction(self):
        with patch.object(yt, "MAX_STREAMS", 1), patch.object(yt, "MAX_METADATA", 1):
            await self.player.get_track(VIDEO)
            await self.player.get_track("abcdefghijk")
            self.assertNotIn(VIDEO, self.player._streams)
            self.assertNotIn(VIDEO, self.player._meta)

    async def test_cancelled_search_does_not_cancel_playback(self):
        p = self.player
        gate = asyncio.Event()
        async def delayed(fn, *args):
            await gate.wait()
            return fn(*args)
        with patch.object(asyncio, "to_thread", delayed):
            search = asyncio.create_task(p.get_track(VIDEO))
            await asyncio.sleep(0)
            play = asyncio.create_task(p.get_stream_details(VIDEO, MediaType.TRACK))
            await asyncio.sleep(0)
            search.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await search
            gate.set()
            await play
            self.assertEqual(self.extract.call_count, 1)
            self.assertFalse(p._inflight)

    async def test_old_search_cannot_override_new_prefetch(self):
        p = self.player
        gate = asyncio.Event()
        async def search_results(fn, src, limit):
            if src.endswith(":old"):
                await gate.wait()
            return [{"id": VIDEO}]
        with patch.object(asyncio, "to_thread", search_results), patch.object(
            p, "_schedule_prefetch"
        ) as schedule:
            older = asyncio.create_task(p.search("old", [MediaType.TRACK]))
            await asyncio.sleep(0)
            await p.search("new", [MediaType.TRACK])
            gate.set()
            await older
            schedule.assert_called_once_with([VIDEO], 2)

    async def test_prefetch_respects_count_and_cached_url(self):
        p = self.player
        self.enterContext(patch.object(yt, "PREFETCH_COUNT", 1))
        p._streams[VIDEO] = OPUS, time.time() + 1800
        self.extract.return_value = {"entries": [{"id": VIDEO}, {"id": "abcdefghijk"}]}
        tasks = []
        p.mass.create_task.side_effect = lambda coro: tasks.append(asyncio.create_task(coro))
        with patch.object(yt, "PREFETCH_DELAY", 0):
            await p.search("test", [MediaType.TRACK])
            await asyncio.gather(*tasks)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(self.extract.call_count, 1)
