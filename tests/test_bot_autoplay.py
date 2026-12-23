import asyncio
import os
from pathlib import Path
import runpy
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch


class BotAutoplayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(os.environ, {"DISCORD_TOKEN": "test-only"}), patch("dotenv.load_dotenv"), patch("discord.ext.commands.Bot.run"):
            loaded = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bot.py"))
        self.ns = loaded["play_next"].__globals__
        self.manager = self.ns["autoplay_manager"]
        self.voice = Mock()
        self.voice.is_connected.return_value = True
        self.voice.is_playing.return_value = False
        self.voice.is_paused.return_value = False
        self.voice.source = SimpleNamespace(frames=0)
        self.manager.get_voice = lambda _: self.voice
        self.info = {
            "webpage_url": "https://www.youtube.com/watch?v=test", "url": "stream",
            "title": "Artist - Song (Official Music Video)", "duration": 180,
            "artists": ["Artist"], "categories": ["Music"],
        }
        self.start = Mock()
        self.idle = Mock()
        self.patch = patch.dict(self.ns, {
            "wait_for_voice_ready": AsyncMock(), "start_audio": self.start,
            "schedule_idle_disconnect": self.idle, "extract_track": Mock(return_value=self.info),
        })
        self.patch.start()

    async def asyncTearDown(self):
        tasks = list(self.manager.tasks.values())
        for guild_id in list(self.manager.tasks):
            self.manager.cancel(guild_id)
        await asyncio.gather(*tasks, return_exceptions=True)
        self.patch.stop()

    async def test_empty_queue_keeps_existing_idle_behavior(self):
        self.ns["current_tracks"][1] = {"title": "Old"}
        await self.ns["play_next"](1, self.voice)
        self.idle.assert_called_once_with(1)
        self.assertNotIn(1, self.ns["current_tracks"])
        self.start.assert_not_called()

    async def test_manual_request_wins_while_autoplay_download_is_preparing(self):
        await self.check_preparation_race(manual=True)

    async def test_disconnect_during_preparation_cannot_restart_playback(self):
        await self.check_preparation_race(manual=False)

    async def check_preparation_race(self, manual):
        self.manager.enabled.add(1)
        track = self.ns["track_record"](self.info)
        track["autoplay"] = manual
        self.ns["track_queue"][1].append(track)
        entered, release = threading.Event(), threading.Event()
        cache = Mock()

        def prepare(_):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("Test synchronization timed out")
            return {"url": "local-file"}, cache

        with patch.dict(self.ns, {"prepare_playback": prepare}):
            task = asyncio.create_task(self.ns["play_next"](1, self.voice))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                if manual:
                    self.manager.manual_requested(1)
                else:
                    self.ns["clear_guild_state"](1)
                    self.voice.is_connected.return_value = False
            finally:
                release.set()
            await task
        self.start.assert_not_called()
        cache.cleanup.assert_called_once()

    async def test_revalidates_auto_music_before_playback(self):
        self.manager.enabled.add(1)
        self.ns["track_queue"][1].append(dict(self.ns["track_record"](self.info), autoplay=True))
        self.info["categories"] = ["Gaming"]
        await self.ns["play_next"](1, self.voice)
        self.start.assert_not_called()
        self.idle.assert_called_once()

    async def test_started_track_retains_duration_and_history(self):
        self.ns["track_queue"][1].append(self.ns["track_record"](self.info))
        with patch.dict(self.ns, {"prepare_playback": Mock(return_value=({"url": "local"}, None))}):
            await self.ns["play_next"](1, self.voice)
        self.start.assert_called_once()
        self.assertEqual(self.ns["current_tracks"][1]["duration"], 180)
        self.assertEqual(self.manager.history[1][-1]["artists"], ["Artist"])

    async def test_skip_does_not_repeat_current_track(self):
        track = {"title": "Skipped", "_skipped": True}
        self.ns["current_tracks"][1] = track
        self.ns["repeat_modes"][1] = "track"
        with patch.dict(self.ns, {"play_next": AsyncMock()}):
            await self.ns["handle_track_finished"](1, self.voice, track)
        self.assertFalse(self.ns["track_queue"][1])

    async def test_old_callback_after_disconnect_is_ignored(self):
        old = {"title": "Old"}
        self.ns["current_tracks"][1] = {"title": "New"}
        next_track = AsyncMock()
        with patch.dict(self.ns, {"play_next": next_track}):
            await self.ns["handle_track_finished"](1, self.voice, old)
        next_track.assert_not_called()

    async def test_autoplay_command_registered(self):
        command = self.ns["bot"].tree.get_command("autoplay")
        self.assertIsNotNone(command)
        self.assertEqual(command.parameters[0].name, "enabled")
        preference = command.parameters[1]
        self.assertEqual(preference.name, "preference")
        self.assertFalse(preference.required)
        self.assertEqual(preference.default, "Both")
        self.assertEqual([c.value for c in preference.choices], ["YouTube", "SoundCloud", "Both"])
