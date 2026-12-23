# Funny application for the discord bot 'PoopieDookie" 
# Purpose being that it takes music from SoundCloud and YouTube and plays it into the Discord server.

#########################################

# Import necessary libraries

#########################################

import asyncio
import logging
import os
import shlex
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from importlib.metadata import version
from urllib.parse import urlparse

# if sys.version_info < (3, 10):
#     raise RuntimeError("Python 3.10+ is required. Activate the Python 3.12 environment before starting the bot.")

import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from collections import defaultdict, deque
from autoplay import Autoplay
from music_cards import PAGE_SIZE, QueuePages, queue_card, track_card
from recommendations import is_music, track_record

import random

logger = logging.getLogger(__name__)

#########################################

# Load env stuff

#########################################

# Just loading the token
load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")

# Create the bot with command prefix and intents
intents = discord.Intents.default()
intents.voice_states = True
bot = commands.Bot(command_prefix="!", intents=intents)


#########################################

# Global Variables 

##########################################

IDLE_TIMEOUT_SECONDS = 90                   # 1m30s
track_queue = defaultdict(deque)            # bleh
current_tracks = {}                         # Store current track
repeat_modes = defaultdict(lambda: "off")   # Default repeat mode is 'off'
IDLE_DISCONNECT_TASKS = {}
notification_channels = {}
PLAY_LOCKS = defaultdict(asyncio.Lock)
SESSION_VERSIONS = defaultdict(int)


def guild_voice(guild_id):
    guild = bot.get_guild(guild_id)
    return guild.voice_client if guild else None


async def notify_suggestion(guild_id, track):
    channel = notification_channels.get(guild_id)
    if channel:
        try:
            if track is None:
                await channel.send(
                    "Autoplay couldn't find a suitable unplayed music match this time. "
                    "Add a song to continue; autoplay is still on.",
                )
                return
            await channel.send(
                embed=track_card(track, "✦  Autoplay queued"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.exception("Could not announce autoplay suggestion")


autoplay_manager = Autoplay(
    track_queue, current_tracks, repeat_modes, guild_voice, notify_suggestion,
)

#########################################

# Define options for yt-dlp and ffmpeg

#########################################

YTDLP_OPTIONS = {
    "format": "bestaudio/best",
    "quiet": True,
    "no_warnings": False,
    "noplaylist": True,
    "check_formats": True,
    "socket_timeout": 15,
}

FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}

#########################################

# Defined Functions / Helper Functions

#########################################

# Identify supported providers without accepting lookalike domains.
def get_source_name(url: str):
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            return None
        host = (parsed.hostname or "").lower()
        if host == "soundcloud.com" or host.endswith(".soundcloud.com"):
            return "SoundCloud"
        if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
            return "YouTube"
    except ValueError:
        pass
    return None


def is_valid_url(url: str) -> bool:
    return get_source_name(url) is not None

# A function to extract track information using yt-dlp
def extract_track(url: str) -> dict:
    options = dict(YTDLP_OPTIONS)
    if get_source_name(url) == "YouTube":
        # The actual download validates availability; probing first adds requests.
        options["check_formats"] = False
    with yt_dlp.YoutubeDL(options) as ytdlp:
        track = ytdlp.extract_info(url, download=False)
    if not track or "entries" in track:
        raise ValueError("Please provide a single track or video URL, not a playlist or channel.")
    if not track.get("url"):
        raise ValueError("No playable audio stream was available for that track.")
    return track


def prepare_playback(track):
    """Let yt-dlp fetch YouTube audio before FFmpeg opens a local file."""
    webpage_url = track.get("webpage_url", "")
    if get_source_name(webpage_url) != "YouTube":
        return track, None
    cache = tempfile.TemporaryDirectory(prefix="music-bot-")
    try:
        options = dict(YTDLP_OPTIONS)
        options.update({"outtmpl": str(Path(cache.name) / "audio.%(ext)s"), "check_formats": False})
        with yt_dlp.YoutubeDL(options) as ytdlp:
            # Download the already-selected stream without extracting it again.
            downloaded = deepcopy(track)
            try:
                ytdlp.process_info(downloaded)
                filename = ytdlp.prepare_filename(downloaded)
            except yt_dlp.utils.DownloadError:
                # A stream may expire or become unavailable; refresh once on failure.
                # A different filename prevents resuming a different stream's partial file.
                options["outtmpl"] = str(Path(cache.name) / "refreshed.%(ext)s")
                with yt_dlp.YoutubeDL(options) as refreshed:
                    downloaded = refreshed.extract_info(webpage_url, download=True)
                    filename = refreshed.prepare_filename(downloaded)
        if not Path(filename).is_file() or Path(filename).stat().st_size == 0:
            raise RuntimeError("YouTube audio download did not produce a playable file.")
        return {"url": filename}, cache
    except BaseException:
        cache.cleanup()
        raise


class PlaybackAudio(discord.AudioSource):
    """Pass only Opus audio packets to Discord and count playback frames."""

    def __init__(self, source, cache=None):
        self.source = source
        self.cache = cache
        self.cleaned = False
        self.frames = 0

    def read(self):
        while True:
            packet = self.source.read()
            if packet.startswith((b"OpusHead", b"OpusTags")):
                continue
            if packet:
                self.frames += 1
            elif self.frames == 0:
                raise RuntimeError("FFmpeg produced no audio frames.")
            return packet

    def is_opus(self):
        return True

    def cleanup(self):
        if self.cleaned:
            return
        self.cleaned = True
        try:
            self.source.cleanup()
        finally:
            if self.cache is not None:
                self.cache.cleanup()


def get_ffmpeg_options(track):
    options = dict(FFMPEG_OPTIONS)
    lines = []
    for name, value in (track.get("http_headers") or {}).items():
        name, value = str(name), str(value)
        if any(char in name + value for char in "\r\n\x00"):
            raise ValueError("Invalid stream request headers.")
        lines.append(f"{name}: {value}\r\n")
    if lines:
        options["before_options"] += " -headers " + shlex.quote("".join(lines))
    return options


async def wait_for_voice_ready(voice_client, timeout=10.0):
    """Wait for the library's negotiated voice session before sending audio."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if not voice_client.is_connected():
            raise RuntimeError("The bot is no longer connected to voice.")
        # These attributes belong to the pinned discord.py 2.7.1 integration.
        state = voice_client._connection
        if state.dave_protocol_version > 0 and state.can_encrypt:
            return
        if loop.time() >= deadline:
            raise RuntimeError(
                "Discord's voice session did not become ready. "
                "Install requirements.txt, restart the bot, and reconnect."
            )
        await asyncio.sleep(0.1)


def start_audio(voice_client, track, after, cache=None):
    # FFmpeg handles Opus encoding, so Python does not need a system libopus.
    options = get_ffmpeg_options(track) if cache is None else {"options": "-vn"}
    try:
        audio = PlaybackAudio(discord.FFmpegOpusAudio(track["url"], **options), cache)
    except BaseException:
        if cache is not None:
            cache.cleanup()
        raise

    def report_finished(error):
        print(f"Audio reader supplied {audio.frames} frames ({audio.frames * 0.02:.1f}s).")
        after(error)

    try:
        voice_client.play(audio, after=report_finished)
    except Exception:
        audio.cleanup()
        raise

# A function that cancels the idle disconnect if bot is not longer inactive
def cancel_idle_disconnect(guild_id: int): 
    task = IDLE_DISCONNECT_TASKS.pop(guild_id, None)

    if task and not task.done():
        task.cancel()

# A function ...
def clear_guild_state(guild_id: int):
    SESSION_VERSIONS[guild_id] += 1
    autoplay_manager.reset(guild_id)
    track_queue[guild_id].clear()
    current_tracks.pop(guild_id, None)
    repeat_modes[guild_id] = "off"

# A function ...
async def disconnect_after_idle(guild_id: int):
    try:
        await asyncio.sleep(IDLE_TIMEOUT_SECONDS)

        guild = bot.get_guild(guild_id)
        voice_client = guild.voice_client if guild else None
        if (
            voice_client
            and voice_client.is_connected()
            and not voice_client.is_playing()
            and not voice_client.is_paused()
            and not track_queue[guild_id]
        ):
            clear_guild_state(guild_id)
            await voice_client.disconnect()
            print(f"Disconnected from server {guild_id} after being idle for {IDLE_TIMEOUT_SECONDS} seconds")
    except asyncio.CancelledError:
        pass
    finally:
        current_task = asyncio.current_task()

        if IDLE_DISCONNECT_TASKS.get(guild_id) is current_task:
            IDLE_DISCONNECT_TASKS.pop(guild_id, None)

# A function ...
def schedule_idle_disconnect(guild_id: int):
    cancel_idle_disconnect(guild_id)

    IDLE_DISCONNECT_TASKS[guild_id] = asyncio.create_task(disconnect_after_idle(guild_id))


# A function to play the next track in the queue for a given guild (server)
# Lowkey the meats and potatoes
async def play_next(guild_id: int, voice_client: discord.VoiceClient):
    async with PLAY_LOCKS[guild_id]:
        await _play_next_locked(guild_id, voice_client)


async def _play_next_locked(guild_id, voice_client):
    if not voice_client.is_connected():
        return
    if voice_client.is_playing() or voice_client.is_paused():
        return

    queue = track_queue[guild_id]
    session = SESSION_VERSIONS[guild_id]

    while queue: 
        next_track = queue.popleft()
        revision = autoplay_manager.revision[guild_id]
        if next_track.get("autoplay") and (
            guild_id not in autoplay_manager.enabled or autoplay_manager.pending[guild_id]
        ):
            continue

        try:
            await wait_for_voice_ready(voice_client)
            track_info = await asyncio.to_thread(extract_track, next_track["source_url"])
            if next_track.get("autoplay") and not is_music(track_info):
                logger.info("Skipping autoplay result that no longer passes the music filter")
                continue
            next_track.update(track_record(track_info, next_track["source_url"]))
            loop = asyncio.get_running_loop()

            def after_playback(error):
                if error:
                    print(f"Playback error for {next_track['title']}: {error}")
                else: 
                    print(f"Playback ended: {next_track['title']}")

                future = asyncio.run_coroutine_threadsafe(
                    handle_track_finished(guild_id, voice_client, next_track, failed=error is not None),
                    loop
                    )

                future.add_done_callback(lambda task: task.exception())

            playback, cache = await asyncio.to_thread(prepare_playback, track_info)
            if SESSION_VERSIONS[guild_id] != session or not voice_client.is_connected():
                if cache:
                    cache.cleanup()
                return
            if next_track.get("autoplay") and revision != autoplay_manager.revision[guild_id]:
                if cache:
                    cache.cleanup()
                continue
            cancel_idle_disconnect(guild_id)
            start_audio(voice_client, playback, after_playback, cache)
            current_tracks[guild_id] = next_track
            autoplay_manager.started(guild_id, next_track)

            print(f"Now playing from queue: {next_track['title']}")

            return
        

        except Exception:
            logger.exception("Skipping track %s after extraction/playback failure", next_track['title'])

    current_tracks.pop(guild_id, None)
    print("Queue finished.")

    # Start da timer
    schedule_idle_disconnect(guild_id)

# Helper function that tracks the mode of /repeat
async def handle_track_finished(
    guild_id: int,
    voice_client: discord.VoiceClient,
    finished_track: dict,
    failed: bool = False,
):
    if current_tracks.get(guild_id) is not finished_track:
        return
    skipped = finished_track.pop("_skipped", False)
    await autoplay_manager.finished(guild_id, failed=failed, skipped=skipped)
    if current_tracks.get(guild_id) is not finished_track:
        return
    # Get mode for repeat
    mode = repeat_modes[guild_id]

    if failed:
        channel = notification_channels.get(guild_id)
        if channel is not None:
            try:
                await channel.send("Audio playback failed. Skipping this track; check the bot console for details.")
            except discord.HTTPException:
                logger.exception("Could not report playback failure")
    elif mode == "track" and not skipped:
        track_queue[guild_id].appendleft(finished_track)
    elif mode == "queue":
        track_queue[guild_id].append(finished_track)

    await play_next(guild_id, voice_client)

#########################################

# Define event handlers and commands for the bot

#########################################

@bot.event
async def on_ready():
    print(f"Bot file: {Path(__file__).resolve()} | Python: {sys.executable}")
    print(f"Voice dependencies: discord.py {discord.__version__}, davey {version('davey')}")
    synced = await bot.tree.sync()
    print(f"Synced {len(synced)} commands:")
    print([command.name for command in synced])
    print(f"Logged in as {bot.user}")

@bot.event
async def on_voice_state_update(
        member: discord.Member,
        before: discord.VoiceState,
        after:  discord.VoiceState
):
    # To prevent function to run twice (once the bot leaves)
    if member.bot:
        return

    # if bot.user is not None and member.id == bot.user.id:
    #     return
    
    voice_client = member.guild.voice_client

    if voice_client is None or voice_client.channel is None:
        return

    bot_channel = voice_client.channel

    # Ignore voice updates unrelated to the bot's channel and shi
    if before.channel != bot_channel and after.channel != bot_channel:
        return

    human_members = [
        channel_member
        for channel_member in bot_channel.members
        if not channel_member.bot
    ]

    if human_members: 
        return

    guild_id = member.guild.id
    notification_channel = notification_channels.get(guild_id)

    cancel_idle_disconnect(guild_id)
    clear_guild_state(guild_id)

    await voice_client.disconnect()

    if notification_channel is not None:
        try:
            await notification_channel.send(
                "I left because everyone ditched me :(("
            )
        except (discord.Forbidden, discord.HTTPException) as error:
            print (f"Couldn't send disconnect message {error}")

    print(f"Disconnected from the {member.guild.name}: voice channel is empty.")

#########################################

# Play Command

#########################################

# A command function to play a SoundCloud/YouTube track (/play)
@bot.tree.command(
    name="play",
    description="Play a public SoundCloud/YouTube track",
)
@app_commands.describe(url="SoundCloud/YouTube track URL")
async def play(interaction: discord.Interaction, url: str):

    url = url.strip()

    # Check if the command is used in a guild (server)
    # Base Case
    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used inside a server.",
            ephemeral=True,
        )
        return
    guild_id = interaction.guild.id
    notification_channels[guild_id] = interaction.channel

    # Check if the provided URL is a valid SoundCloud/YouTube URL
    # Error Handling
    if not is_valid_url(url):
        await interaction.response.send_message(
            "Please provide a valid SoundCloud/YouTube URL.",
            ephemeral=True,
        )
        return
    
    # Check if the user is a member of the guild
    # More error handling
    if not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "You must be a member of this server to use this command.",
            ephemeral=True,
        )
        return
    
    # Check if the user is in a voice channel
    voice_state = interaction.user.voice

    # If the user is not in a voice channel, send an error message
    if voice_state is None or voice_state.channel is None:
        await interaction.response.send_message(
            "Join a voice channel first.",
            ephemeral=True,
        )
        return
    
    # Cancel discovery before any network awaits: manual requests take priority.
    autoplay_manager.manual_requested(guild_id)
    try:
        await interaction.response.defer()
        async with PLAY_LOCKS[guild_id]:
            voice_client = interaction.guild.voice_client
            if voice_client and voice_client.channel != voice_state.channel:
                cancel_idle_disconnect(guild_id)
                clear_guild_state(guild_id)
                await voice_client.disconnect()
                voice_client = None
            session = SESSION_VERSIONS[guild_id]
            if voice_client is None:
                voice_client = await voice_state.channel.connect()
            cancel_idle_disconnect(guild_id)
            await wait_for_voice_ready(voice_client)
            track = await asyncio.to_thread(extract_track, url)
            if SESSION_VERSIONS[guild_id] != session or not voice_client.is_connected():
                await interaction.followup.send("Playback request cancelled because the voice session ended.")
                return
            track_data = track_record(track, url)
            title = track_data["title"]

            if voice_client.is_playing() or voice_client.is_paused() or track_queue[guild_id]:
                track_queue[guild_id].append(track_data)
                await interaction.followup.send(
                    embed=track_card(track_data, f"Added to queue  •  #{len(track_queue[guild_id])}")
                )
                if not voice_client.is_playing() and not voice_client.is_paused():
                    await _play_next_locked(guild_id, voice_client)
                return

            loop = asyncio.get_running_loop()

            def after_playback(error):
                if error:
                    print(f"Playback error: {error}")
                else:
                    print(f"Playback ended: {title}")
                asyncio.run_coroutine_threadsafe(
                    handle_track_finished(guild_id, voice_client, track_data, failed=error is not None), loop,
                )

            playback, cache = await asyncio.to_thread(prepare_playback, track)
            if SESSION_VERSIONS[guild_id] != session or not voice_client.is_connected():
                if cache:
                    cache.cleanup()
                await interaction.followup.send("Playback request cancelled because the voice session ended.")
                return
            start_audio(voice_client, playback, after_playback, cache)
            current_tracks[guild_id] = track_data
            autoplay_manager.started(guild_id, track_data)
            await interaction.followup.send(
                embed=track_card(track_data, "▶  Now playing")
            )
    except ValueError as error:
        await interaction.followup.send(str(error))
    except Exception as error:
        logger.exception("Track extraction or playback failed (%s)", type(error).__name__)
        await interaction.followup.send(
            "I couldn't play that track. It may be unavailable, or the bot's "
            f"audio setup may need attention. Error: {type(error).__name__}. "
            "Check the bot console for details."
        )
    finally:
        autoplay_manager.manual_finished(guild_id)
        voice = interaction.guild.voice_client
        if voice and not voice.is_playing() and not voice.is_paused() and not track_queue[guild_id]:
            schedule_idle_disconnect(guild_id)

#########################################

# Queue Command

#########################################

@bot.tree.command(name="queue", description="Show the current track queue")
async def queue(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used inside a server.",
            ephemeral=True,
        )
        return

    guild = interaction.guild
    tracks = list(track_queue[guild.id])
    current = current_tracks.get(guild.id)
    paused = bool(guild.voice_client and guild.voice_client.is_paused())
    if len(tracks) > PAGE_SIZE:
        view = QueuePages(interaction, tracks, current, paused)
        await interaction.response.send_message(embed=view.render(), view=view)
    else:
        await interaction.response.send_message(
            embed=queue_card(tracks, current, paused=paused), ephemeral=not tracks
        )


#########################################

# Skip Command

#########################################

@bot.tree.command(name="skip", description="Skip the current track")
async def skip(interaction: discord.Interaction):
    voice_client = (
        interaction.guild.voice_client
        if interaction.guild
        else None
    )

    if voice_client is None:
        await interaction.response.send_message(
            "I'm not currently in a voice channel.",
            ephemeral=True,
        )
        return

    if not voice_client.is_playing() and not voice_client.is_paused():
        await interaction.response.send_message(
            "No track is currently playing.",
            ephemeral=True,
        )
        return

    guild_id = interaction.guild.id
    if guild_id in current_tracks:
        current_tracks[guild_id]["_skipped"] = True
    voice_client.stop()
    await interaction.response.send_message("Skipped the current track.")

#########################################

# Pause Command

#########################################

@bot.tree.command(name='pause', description='Pause the current track')
async def pause(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client if interaction.guild else None

    if voice_client is None:
        await interaction.response.send_message(
            "I'm not currently in a voice channel.",
            ephemeral=True,
        )
        return

    if not voice_client.is_playing():
        await interaction.response.send_message(
            "No track is currently playing.",
            ephemeral=True,
        )
        return

    voice_client.pause()
    await interaction.response.send_message("Playback paused.")

#########################################

# Resume Command

#########################################

@bot.tree.command(name='resume', description='Resume the current track')
async def resume(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client if interaction.guild else None

    if voice_client is None:
        await interaction.response.send_message(
            "I'm not currently in a voice channel.",
            ephemeral=True,
        )
        return

    if not voice_client.is_paused():
        await interaction.response.send_message(
            "No track is currently paused.",
            ephemeral=True,
        )
        return

    voice_client.resume()
    await interaction.response.send_message("Playback resumed.")


#########################################

# Remove Command

#########################################

@bot.tree.command(name='remove', description='Remove a track from the queue')
async def remove(interaction: discord.Interaction, position: int):
    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used inside a server.",
            ephemeral=True,
        )
        return

    queue = track_queue[interaction.guild.id]

    if position < 1 or position > len(queue):
        await interaction.response.send_message(
            "Invalid position. Please provide a valid track number in the queue.",
            ephemeral=True,
        )
        return

    removed_track = queue[position - 1]
    del queue[position - 1]
    autoplay_manager.removed(interaction.guild.id, removed_track)

    await interaction.response.send_message(
        f"Removed from queue: **[{removed_track['title']}](<{removed_track['webpage_url']}>)**"
    )

#########################################

# Current Command

#########################################

@bot.tree.command(name='current', description='Show the currently playing track')
async def current(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client if interaction.guild else None

    if voice_client is None or (
        not voice_client.is_playing()
        and not voice_client.is_paused()
    ):
        await interaction.response.send_message(
            "No track is currently playing.",
            ephemeral=True,
        )
        return

    current_track = current_tracks.get(interaction.guild.id)

    if current_track:
        await interaction.response.send_message(
            embed=track_card(
                current_track, "Ⅱ  Paused" if voice_client.is_paused() else "▶  Now playing",
                elapsed=getattr(voice_client.source, "frames", 0) * 0.02,
            )
        )
    else:
        await interaction.response.send_message(
            "No track information available.",
            ephemeral=True,
        )

#########################################

# Repeat Command

#########################################

@bot.tree.command(name='repeat', description='Repeat the current track or queue')
@app_commands.choices(
    mode=[
        app_commands.Choice(name="Off", value = "off"),
        app_commands.Choice(name="Current Track", value="track"),
        app_commands.Choice(name="Entire Queue", value="queue"),
        ]
    )
async def repeat(interaction: discord.Interaction, mode: app_commands.Choice[str]):
    # Base case
    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used inside a server",
            ephemeral=True
        )
        return

    repeat_modes[interaction.guild.id] = mode.value
    if mode.value != "off":
        autoplay_manager.cancel(interaction.guild.id, remove_suggestion=True)
    else:
        autoplay_manager.attempted.pop(interaction.guild.id, None)
        autoplay_manager.arm(interaction.guild.id)

    # Define messages
    messages = {
        "off"   : "Repeat mode turned off",
        "track" : "Repeating the current track",
        "queue" : "Repeating the entire queue"
    }
    await interaction.response.send_message(messages[mode.value])

#########################################

# Shuffle Command

#########################################
@bot.tree.command(name="autoplay", description="Toggle related music when the queue runs out")
@app_commands.describe(
    enabled="Suggest related music when the queue runs out",
    preference="Limit automatic suggestions to one service or use both (default)",
)
@app_commands.choices(preference=[
    app_commands.Choice(name=name, value=name) for name in ("YouTube", "SoundCloud", "Both")
])
async def autoplay_command(interaction: discord.Interaction, enabled: bool, preference: str = "Both"):
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("Use this command in a server voice channel.", ephemeral=True)
        return
    voice_state = interaction.user.voice
    voice = interaction.guild.voice_client
    if not voice_state or not voice_state.channel or (voice and voice.channel != voice_state.channel):
        await interaction.response.send_message("Join my voice channel first.", ephemeral=True)
        return
    guild_id = interaction.guild.id
    notification_channels[guild_id] = interaction.channel
    autoplay_manager.set_enabled(guild_id, enabled, preference)
    message = (
        f"Autoplay is on ({preference}). I'll look for related music in the last 30 seconds of the final track. "
        "Adding a song cancels the suggestion. Repeat takes priority."
        if enabled else
        "Autoplay is off. I'll idle when the queue ends and leave after 90 seconds."
    )
    await interaction.response.send_message(message)


@bot.tree.command(name="shuffle", description="Shuffles the queue, duh!")
async def shuffle(interaction: discord.Interaction):
    # Base case 
    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used inside a server.",
            ephemeral=True
        )
        return

    # Get the queue 
    queue = track_queue[interaction.guild.id]

    # If queue is less than 2
    if len(queue) < 2:
        await interaction.response.send_message(
            "At least 2 queued tracks are needed to shuffle",
            ephemeral=True
        )
        return

    # Create var for shuffling the queue, then shuffle the queue
    shuffle_tracks = list(queue)
    random.shuffle(shuffle_tracks)

    # Clear the old queue and store the shuffled queue
    queue.clear()
    queue.extend(shuffle_tracks)

    # Print message
    await interaction.response.send_message(
        f"Shuffled {len(queue)} queued tracks"
    )
    

#########################################

# Leave Command

#########################################

@bot.tree.command(name="leave", description="Disconnect from voice")
async def leave(interaction: discord.Interaction):
    voice_client = (
        interaction.guild.voice_client
        if interaction.guild
        else None
    )

    if voice_client is None or interaction.guild is None:
        await interaction.response.send_message(
            "I'm not currently in a voice channel.",
            ephemeral=True,
        )
        return

    guild_id = interaction.guild.id

    # Cancel the automatic-disconnect timer
    cancel_idle_disconnect(guild_id)

    # Clear the queue, current track, and repeat setting
    clear_guild_state(guild_id)

    # Disconnect after cleaning up playback state
    await voice_client.disconnect()

    await interaction.response.send_message(
        "Disconnected from voice channel."
    )
 
#########################################

# Ping Command

#########################################

@bot.tree.command(name="ping", description="Check bot latency")
async def ping(interaction: discord.Interaction):
    latency_ms = round(bot.latency * 1000)
    await interaction.response.send_message(f"Pong! Latency: {latency_ms} ms")

##########################################

# Help Command

#########################################

@bot.tree.command(name="help", description="Show available commands")
async def help(interaction: discord.Interaction):
    help_message = (
        "**Available Commands:**\n"
        "/play <url> - Play a public SoundCloud track or YouTube video\n"
        "/skip - Skip the current track\n"
        "/leave - Disconnect from voice\n"
        "/ping - Check bot latency\n"
        "/help - Show this help message\n"
        "/queue - Show the current track queue\n"
        "/pause - Pause the current track\n"
        "/resume - Resume the paused track\n"
        "/remove <position> - Remove a track from the queue\n"
        "/current - Show the currently playing track\n"
        "Note: Use individual public SoundCloud or YouTube links. Private or restricted tracks may not work.\n"
        "For any issues, please contact the bot developer.\n"
        "/shuffle - Shuffle the current queue\n"
        "/repeat - Repeat the current track or queue\n"
        "/autoplay <enabled> [preference] - Suggest music from YouTube, SoundCloud or both\n"
        "**Future commands may include:**\n"
        "/clear - Clears the entire queue"
    )
    await interaction.response.send_message(help_message, ephemeral=True)

#########################################

# Voice diagnostic command

@bot.tree.command(name="soundcheck", description="Play a quiet three-second test tone in your voice channel")
async def soundcheck(interaction: discord.Interaction):
    guild = interaction.guild
    member = interaction.user
    if guild is None or not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
        await interaction.response.send_message("Join a server voice channel first.", ephemeral=True)
        return
    channel = member.voice.channel
    if isinstance(channel, discord.StageChannel):
        await interaction.response.send_message("Use a regular voice channel for this test.", ephemeral=True)
        return
    if guild.me is None or not channel.permissions_for(guild.me).speak or not channel.permissions_for(guild.me).connect:
        await interaction.response.send_message("I need Connect and Speak permissions in your channel.", ephemeral=True)
        return
    voice = guild.voice_client
    if voice and (voice.is_playing() or voice.is_paused() or track_queue[guild.id]):
        await interaction.response.send_message("Stop playback and empty the queue with /leave before testing.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    audio = None
    try:
        if voice is None:
            voice = await channel.connect()
        elif voice.channel != channel:
            await voice.move_to(channel)
        if guild.me.voice and (guild.me.voice.mute or guild.me.voice.suppress):
            await interaction.followup.send("Discord has muted or suppressed me. Unmute me before testing.", ephemeral=True)
            schedule_idle_disconnect(guild.id)
            return
        cancel_idle_disconnect(guild.id)
        await wait_for_voice_ready(voice)
        audio = PlaybackAudio(discord.FFmpegOpusAudio(
            "sine=frequency=440:duration=3", before_options="-f lavfi",
            options="-vn -af volume=0.2 -frame_duration 20",
        ))
        loop = asyncio.get_running_loop()

        async def report(error):
            message = f"Test source supplied {audio.frames} audio frames (about {audio.frames * 0.02:.1f}s). "
            if error:
                logger.error("Soundcheck failed: %r", error)
                message += f"Playback error: {type(error).__name__}."
            else:
                message += "If you heard no tone, the remaining issue is Discord voice delivery or your listening settings."
            try:
                await interaction.followup.send(message, ephemeral=True)
            finally:
                schedule_idle_disconnect(guild.id)

        def finished(error):
            asyncio.run_coroutine_threadsafe(report(error), loop)

        voice.play(audio, after=finished)
    except Exception:
        if audio is not None:
            audio.cleanup()
        logger.exception("Soundcheck failed to start")
        schedule_idle_disconnect(guild.id)
        await interaction.followup.send("The test could not start. Check the bot console for the traceback.", ephemeral=True)

# Test Command

#########################################
@bot.tree.command(name="test", description="Testing, nothing")
async def test(interaction:discord.Interaction):
    await interaction.response.send_message(
        f"Test 4"
    )
    print(f"Testing if update was validated aka this is debuging stuff")

# Check if the bot token is available, and raise an error if it's missing
if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing from .env")

# Run the bot with the provided token
bot.run(TOKEN)

