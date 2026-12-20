import asyncio
from collections import defaultdict, deque
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from autoplay import Autoplay
from recommendations import find_recommendation


def track(title="Song", duration=120):
    return {"title": title, "duration": duration, "source_url": f"https://youtu.be/{title}"}


class AutoplayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.queues = defaultdict(deque)
        self.current = {1: track()}
        self.repeat = defaultdict(lambda: "off")
        self.voice = Mock()
        self.voice.source = SimpleNamespace(frames=4500)  # 90 seconds played.
        self.voice.is_playing.return_value = True
        self.voice.is_connected.return_value = True
        self.notify = AsyncMock()
        self.search = AsyncMock(return_value=track("Suggestion"))
        self.manager = Autoplay(self.queues, self.current, self.repeat, lambda _: self.voice, self.notify, self.search)
        self.manager.started(1, self.current[1])

    async def asyncTearDown(self):
        tasks = list(self.manager.tasks.values())
        for guild_id in list(self.manager.tasks):
            self.manager.cancel(guild_id)
        await asyncio.gather(*tasks, return_exceptions=True)

    async def spin(self):
        for _ in range(5):
            await asyncio.sleep(0)

    async def test_off_is_default(self):
        self.manager.arm(1)
        await self.spin()
        self.search.assert_not_called()
        self.assertFalse(self.manager.tasks)

    async def test_search_starts_in_last_thirty_seconds_and_adds_one(self):
        self.manager.set_enabled(1, True)
        await self.manager.tasks[1]
        self.assertEqual(len(self.queues[1]), 1)
        self.assertTrue(self.queues[1][0]["autoplay"])
        self.assertEqual(self.search.call_args.args[0][-1]["title"], "Song")
        self.manager.arm(1)
        await self.spin()
        self.search.assert_awaited_once()

    async def test_does_not_search_before_window_or_while_paused_or_with_queue(self):
        for condition in ("early", "paused", "queue", "repeat"):
            with self.subTest(condition=condition):
                self.voice.source.frames = 4400 if condition == "early" else 4500
                self.voice.is_playing.return_value = condition != "paused"
                self.repeat[1] = "track" if condition == "repeat" else "off"
                self.queues[1].clear()
                if condition == "queue":
                    self.queues[1].append(track("Manual"))
                self.manager.set_enabled(1, True)
                await self.spin()
                self.search.assert_not_called()
                task = self.manager.tasks[1]
                self.manager.set_enabled(1, False)
                await asyncio.gather(task, return_exceptions=True)

    async def test_resume_and_removing_last_queued_track_allow_search(self):
        self.voice.is_playing.return_value = False
        self.queues[1].append(track("Manual"))
        self.manager.set_enabled(1, True)
        await self.spin()
        self.search.assert_not_called()
        self.voice.is_playing.return_value = True
        self.queues[1].clear()
        await asyncio.wait_for(self.manager.tasks[1], timeout=1)
        self.search.assert_awaited_once()

    async def test_manual_request_discards_a_late_result_even_if_worker_ignores_cancel(self):
        entered = asyncio.Event()

        async def stubborn_search(_):
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return track("Late")

        self.manager.search = stubborn_search
        self.manager.set_enabled(1, True)
        task = self.manager.tasks[1]
        await entered.wait()
        self.manager.manual_requested(1)
        await task
        self.assertFalse(self.queues[1])
        self.notify.assert_not_called()

    async def test_manual_request_removes_queued_suggestion_but_keeps_user_tracks(self):
        self.queues[1].extend([dict(track("Auto"), autoplay=True), track("Manual")])
        self.manager.manual_requested(1)
        self.assertEqual([t["title"] for t in self.queues[1]], ["Manual"])

    async def test_off_cancels_pending_search(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def blocked(_):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        self.manager.search = blocked
        self.manager.set_enabled(1, True)
        task = self.manager.tasks[1]
        await entered.wait()
        self.manager.set_enabled(1, False)
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(cancelled.is_set())
        self.assertFalse(self.queues[1])

    async def test_natural_end_allows_already_running_search_to_finish(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(_):
            entered.set()
            await release.wait()
            return track("Next")

        self.manager.search = slow
        self.manager.set_enabled(1, True)
        await entered.wait()
        self.voice.is_playing.return_value = False
        end = asyncio.create_task(self.manager.finished(1))
        await self.spin()
        self.assertFalse(end.done())
        release.set()
        await end
        self.assertEqual(self.queues[1][0]["title"], "Next")

    async def test_failure_or_skip_removes_suggestion(self):
        self.manager.set_enabled(1, True)
        await self.manager.tasks[1]
        await self.manager.finished(1, failed=True)
        self.assertFalse(self.queues[1])

    async def test_no_result_is_only_attempted_once(self):
        self.search.return_value = None
        self.manager.set_enabled(1, True)
        await self.manager.tasks[1]
        self.manager.arm(1)
        self.search.assert_awaited_once()
        self.assertFalse(self.queues[1])

    async def test_unknown_duration_and_live_tracks_do_not_search(self):
        for duration in (None, 0):
            self.current[1] = track(duration=duration)
            self.manager.set_enabled(1, True)
            self.assertNotIn(1, self.manager.tasks)
        self.current[1] = dict(track(), is_live=True)
        self.manager.set_enabled(1, True)
        self.assertNotIn(1, self.manager.tasks)

    async def test_servers_are_independent_and_reset_clears_session(self):
        self.current[2] = track("Second")
        self.manager.started(2, self.current[2])
        self.manager.set_enabled(1, True)
        await self.manager.tasks[1]
        self.assertFalse(self.queues[2])
        self.manager.reset(1)
        self.assertNotIn(1, self.manager.enabled)
        self.assertNotIn(1, self.manager.history)
        self.assertEqual(self.manager.history[2][-1]["title"], "Second")


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_kills_and_reaps_worker(self):
        entered = asyncio.Event()
        process = Mock(returncode=None)

        async def communicate(_):
            entered.set()
            await asyncio.Future()

        process.communicate = communicate
        process.wait = AsyncMock(return_value=-9)
        with patch("recommendations.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            task = asyncio.create_task(find_recommendation([track()]))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()

    async def test_timeout_returns_no_suggestion_and_cleans_up(self):
        process = Mock(returncode=None)

        async def communicate(_):
            await asyncio.Future()

        process.communicate = communicate
        process.wait = AsyncMock(return_value=-9)
        with patch("recommendations.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            result = await find_recommendation([track()], timeout=0.01)
        self.assertIsNone(result)
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()
