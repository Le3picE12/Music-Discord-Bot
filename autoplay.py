"""Per-server autoplay scheduling; manual requests always take priority."""

import asyncio
from collections import defaultdict, deque
import logging

from recommendations import find_recommendation, identity

logger = logging.getLogger(__name__)


class Autoplay:
    def __init__(self, queues, current, repeat, get_voice, notify, search=find_recommendation):
        self.queues, self.current, self.repeat = queues, current, repeat
        self.get_voice, self.notify, self.search = get_voice, notify, search
        self.enabled = set()
        self.preferences = {}
        self.dismissed = defaultdict(lambda: deque(maxlen=12))
        self.tasks = {}
        self.searching = set()
        self.attempted = {}
        self.history = defaultdict(lambda: deque(maxlen=12))
        self.anchors = defaultdict(lambda: deque(maxlen=6))
        self.pending = defaultdict(int)
        self.revision = defaultdict(int)

    def cancel(self, guild_id, remove_suggestion=False):
        self.revision[guild_id] += 1
        task = self.tasks.pop(guild_id, None)
        if task:
            task.cancel()
        self.searching.discard(guild_id)
        if remove_suggestion:
            queue = self.queues[guild_id]
            kept = [track for track in queue if not track.get("autoplay")]
            queue.clear()
            queue.extend(kept)

    def set_enabled(self, guild_id, enabled, preference="Both"):
        self.cancel(guild_id, remove_suggestion=True)
        self.attempted.pop(guild_id, None)
        if enabled:
            self.preferences[guild_id] = preference
            self.enabled.add(guild_id)
            self.arm(guild_id)
        else:
            self.preferences.pop(guild_id, None)
            self.enabled.discard(guild_id)

    def reset(self, guild_id):
        self.set_enabled(guild_id, False)
        self.dismissed.pop(guild_id, None)
        self.history.pop(guild_id, None)
        self.anchors.pop(guild_id, None)

    def manual_requested(self, guild_id):
        self.pending[guild_id] += 1
        self.cancel(guild_id, remove_suggestion=True)
        self.attempted.pop(guild_id, None)

    def manual_finished(self, guild_id):
        self.pending[guild_id] = max(0, self.pending[guild_id] - 1)
        self.arm(guild_id)

    def started(self, guild_id, track):
        self.cancel(guild_id)
        self.attempted.pop(guild_id, None)
        self.history[guild_id].append(dict(track))
        if not track.get("autoplay"):
            self.anchors[guild_id].append(dict(track))
        self.arm(guild_id)

    def removed(self, guild_id, track):
        if track.get("autoplay"):
            self.dismissed[guild_id].append(dict(track, dismissed=True))
            self.cancel(guild_id)
            self.attempted.pop(guild_id, None)
        self.arm(guild_id)

    def context(self, guild_id):
        recent = list(self.history[guild_id])
        seen = {identity(track["source_url"]) for track in recent}
        anchors = []
        for track in self.anchors[guild_id]:
            key = identity(track["source_url"])
            if key not in seen:
                anchors.append(track)
                seen.add(key)
        return list(self.dismissed[guild_id]) + anchors + recent

    def eligible(self, guild_id, track, revision):
        voice = self.get_voice(guild_id)
        return (
            guild_id in self.enabled and self.revision[guild_id] == revision
            and self.current.get(guild_id) is track and not self.queues[guild_id]
            and not self.pending[guild_id] and self.repeat[guild_id] == "off"
            and voice is not None and voice.is_connected()
        )

    def arm(self, guild_id):
        track = self.current.get(guild_id)
        if (guild_id not in self.enabled or not track or self.pending[guild_id]
                or guild_id in self.tasks or self.attempted.get(guild_id) is track):
            return
        duration = track.get("duration")
        if track.get("is_live") or not isinstance(duration, (int, float)) or duration <= 0:
            return
        self.tasks[guild_id] = asyncio.create_task(self.watch(guild_id, track))

    async def watch(self, guild_id, track, immediate=False):
        revision = self.revision[guild_id]
        try:
            while self.current.get(guild_id) is track:
                voice = self.get_voice(guild_id)
                if immediate:
                    if not self.eligible(guild_id, track, revision):
                        return
                    break
                if voice is None or not voice.is_connected():
                    return
                elapsed = getattr(voice.source, "frames", 0) * 0.02
                if (self.eligible(guild_id, track, revision) and voice.is_playing()
                        and track["duration"] - elapsed <= 30):
                    break
                await asyncio.sleep(0.5)
            else:
                return
            self.attempted[guild_id] = track
            self.searching.add(guild_id)
            preference = self.preferences.get(guild_id, "Both")
            options = {} if preference == "Both" else {"preference": preference}
            candidate = await self.search(self.context(guild_id), **options)
            if self.eligible(guild_id, track, revision):
                if candidate:
                    candidate["autoplay"] = True
                    self.queues[guild_id].append(candidate)
                else:
                    logger.warning("Autoplay found no suitable unplayed music for server %s", guild_id)
                await self.notify(guild_id, candidate)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Autoplay search failed for server %s", guild_id)
        finally:
            if self.tasks.get(guild_id) is asyncio.current_task():
                self.tasks.pop(guild_id, None)
                self.searching.discard(guild_id)

    async def finished(self, guild_id, failed=False, skipped=False):
        track = self.current.get(guild_id)
        if (skipped and not failed and track and guild_id not in self.searching
                and self.eligible(guild_id, track, self.revision[guild_id])):
            # Replace the countdown with one cancellable lookup after an early skip.
            self.cancel(guild_id)
            self.tasks[guild_id] = asyncio.create_task(self.watch(guild_id, track, immediate=True))
            self.searching.add(guild_id)
        task = self.tasks.get(guild_id)
        if failed or guild_id not in self.searching:
            self.cancel(guild_id, remove_suggestion=failed)
        elif task:
            # Let the already-bounded search finish if the song ended first.
            try:
                await task
            except asyncio.CancelledError:
                pass
