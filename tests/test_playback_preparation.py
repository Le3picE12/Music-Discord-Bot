import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

import yt_dlp


ROOT = Path(__file__).resolve().parents[1]
with patch.dict(os.environ, {"DISCORD_TOKEN": "test-only"}), patch("dotenv.load_dotenv"), patch("discord.ext.commands.Bot.run"):
    bot = runpy.run_path(str(ROOT / "bot.py"))


class FakeDownloader:
    instances = []
    fail_reuse = False
    fail_refresh = False

    def __init__(self, options):
        self.options = dict(options)
        self.extractions = []
        self.downloads = 0
        self.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def prepare_filename(self, track):
        return self.options["outtmpl"].replace("%(ext)s", "webm")

    def extract_info(self, url, download=False):
        self.extractions.append((url, download))
        if download and self.fail_refresh:
            raise yt_dlp.utils.DownloadError("refresh failed")
        track = {"webpage_url": url, "url": "https://example.test/audio", "ext": "webm"}
        if download:
            Path(self.prepare_filename(track)).write_bytes(b"downloaded audio")
        return track

    def process_info(self, track):
        self.downloads += 1
        track["mutated_by_downloader"] = True
        if self.fail_reuse:
            Path(self.prepare_filename(track) + ".part").write_bytes(b"old stream")
            raise yt_dlp.utils.DownloadError("stream unavailable")
        Path(self.prepare_filename(track)).write_bytes(b"downloaded audio")


class PlaybackPreparationTests(unittest.TestCase):
    def setUp(self):
        FakeDownloader.instances = []
        FakeDownloader.fail_reuse = False
        FakeDownloader.fail_refresh = False
        self.patch = patch.object(yt_dlp, "YoutubeDL", FakeDownloader)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_youtube_extracts_once_and_reuses_info_without_mutating_it(self):
        track = bot["extract_track"]("https://youtu.be/example")
        playback, cache = bot["prepare_playback"](track)
        try:
            self.assertTrue(Path(playback["url"]).is_file())
            self.assertEqual(sum(len(d.extractions) for d in FakeDownloader.instances), 1)
            self.assertEqual(sum(d.downloads for d in FakeDownloader.instances), 1)
            self.assertFalse(FakeDownloader.instances[0].options["check_formats"])
            self.assertNotIn("mutated_by_downloader", track)
        finally:
            cache.cleanup()
        self.assertFalse(Path(playback["url"]).exists())

    def test_failed_reuse_refreshes_once_into_a_separate_file(self):
        track = bot["extract_track"]("https://youtu.be/example")
        FakeDownloader.fail_reuse = True
        playback, cache = bot["prepare_playback"](track)
        try:
            self.assertEqual(Path(playback["url"]).name, "refreshed.webm")
            self.assertEqual(Path(playback["url"]).read_bytes(), b"downloaded audio")
            self.assertEqual(sum(len(d.extractions) for d in FakeDownloader.instances), 2)
        finally:
            cache.cleanup()

    def test_failed_refresh_cleans_up_partial_download(self):
        track = bot["extract_track"]("https://youtu.be/example")
        FakeDownloader.fail_reuse = FakeDownloader.fail_refresh = True
        with self.assertRaises(yt_dlp.utils.DownloadError):
            bot["prepare_playback"](track)
        folder = Path(FakeDownloader.instances[-1].options["outtmpl"]).parent
        self.assertFalse(folder.exists())

    def test_soundcloud_keeps_streaming_without_downloading(self):
        track = bot["extract_track"]("https://soundcloud.com/artist/track")
        self.assertEqual(bot["prepare_playback"](track), (track, None))
        self.assertEqual(len(FakeDownloader.instances), 1)
        self.assertTrue(FakeDownloader.instances[0].options["check_formats"])


if __name__ == "__main__":
    unittest.main()
