# Funny application for the discord bot 'PoopieDookie" 
# Purpose being that it takes music from soundcloud and plays it into the discord server.

#########################################

# Import necessary libraries

#########################################

import asyncio
import os
from urllib.parse import urlparse

import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from collections import defaultdict, deque

import random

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

#########################################

# Define options for yt-dlp and ffmpeg

#########################################

YTDLP_OPTIONS = {
    "format": "bestaudio/best",
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
}

FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}

#########################################

# Defined Functions / Helper Functions

#########################################

# A function to check if a URL is a valid SoundCloud URL
def is_soundcloud_url(url: str) -> bool:
    try:
        host = urlparse(url).hostname or ""
        host = host.lower()
        return host == "soundcloud.com" or host.endswith(".soundcloud.com")
    except ValueError:
        return False

# A function to extract track information using yt-dlp
def extract_track(url: str) -> dict:
    with yt_dlp.YoutubeDL(YTDLP_OPTIONS) as ytdlp:
        return ytdlp.extract_info(url, download=False)

# A function that cancels the idle disconnect if bot is not longer inactive
def cancel_idle_disconnect(guild_id: int): 
    task = IDLE_DISCONNECT_TASKS.pop(guild_id, None)

    if task and not task.done():
        task.cancel()

# A function ...
def clear_guild_state(guild_id: int):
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
    if not voice_client.is_connected():
        return

    queue = track_queue[guild_id]

    while queue: 
        next_track = queue.popleft()

        try:
            track_info = await asyncio.to_thread(extract_track, next_track["source_url"])
            stream_url = track_info["url"]
            audio = discord.FFmpegPCMAudio(
            stream_url,
            **FFMPEG_OPTIONS,
        )
            loop = asyncio.get_running_loop()

            def after_playback(error):
                if error:
                    print(f"Playback error for {next_track['title']}: {error}")
                else: 
                    print(f"Finished playing: {next_track['title']}")

                future = asyncio.run_coroutine_threadsafe(
                    handle_track_finished(guild_id, voice_client, next_track),
                    loop
                    )

                future.add_done_callback(lambda task: task.exception())

            current_tracks[guild_id] = next_track
            voice_client.play(audio, after=after_playback)

            print(f"Now playing from queue: {next_track['title']}")

            return
        

        except Exception as error:
            print (f"Skipping track {next_track['title']} due to error: {error}")

    current_tracks.pop(guild_id, None)
    print("Queue finished.")

    # Start da timer
    schedule_idle_disconnect(guild_id)

# Helper function that tracks the mode of /repeat
async def handle_track_finished(
    guild_id: int,
    voice_client: discord.VoiceClient,
    finished_track: dict,
):
    # Get mode for repeat
    mode = repeat_modes[guild_id]

    if mode == "track":
        track_queue[guild_id].appendleft(finished_track)
    elif mode == "queue":
        track_queue[guild_id].append(finished_track)

    await play_next(guild_id, voice_client)

#########################################

# Define event handlers and commands for the bot

#########################################

@bot.event
async def on_ready():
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

# A command function to play a SoundCloud track (/play)
@bot.tree.command(
    name="play",
    description="Play a public SoundCloud track",
)
@app_commands.describe(url="SoundCloud track URL")
async def play(interaction: discord.Interaction, url: str):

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

    # Check if the provided URL is a valid SoundCloud URL
    # Error Handling
    if not is_soundcloud_url(url):
        await interaction.response.send_message(
            "Please provide a valid SoundCloud URL.",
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
    
    # If user leaves the voice channel while bot is in voice, bot will leave the channel and send a message to the user
    # still needa work on this
    if interaction.guild.voice_client is not None and interaction.guild.voice_client.channel != voice_state.channel:
        await interaction.guild.voice_client.disconnect() 

    # Defer the response to give the bot time to process the command
    await interaction.response.defer()

    # Get the voice client for the guild (server)
    voice_client = interaction.guild.voice_client

    # If the bot is not connected to a voice channel, connect to the user's voice channel
    if voice_client is None:
        voice_client = await voice_state.channel.connect()
    elif voice_client.channel != voice_state.channel:
        await voice_client.move_to(voice_state.channel)

    # Try to extract the track information and play it in the voice channel
    try:
        track = await asyncio.to_thread(extract_track, url)
        stream_url = track["url"]
        title = track.get("title", "Unknown track")
        webpage_url = track.get("webpage_url", url)

        # Create a dictionary to hold the track information
        track_data = {
            "title": title,
            "webpage_url": webpage_url,
            "source_url": webpage_url,
        }

        # Queue the track if something is already playing
        if voice_client.is_playing() or voice_client.is_paused():
            track_queue[interaction.guild.id].append(track_data)

            await interaction.followup.send(
                f"Added to queue: **[{title}](<{webpage_url}>)**"
            )
            return

        # Create an audio source using FFmpeg and play it in the voice channel
        audio = discord.FFmpegPCMAudio(
            stream_url,
            **FFMPEG_OPTIONS,
        )

        # Play the audio and handle any playback errors + cancel idle timer
        loop = asyncio.get_running_loop()
        cancel_idle_disconnect(guild_id)

        def after_playback(error):
            if error:
                print(f"Playback error: {error}")
            else:
                print(f"Finished playing: {title}")

            asyncio.run_coroutine_threadsafe(
                handle_track_finished(guild_id, voice_client, track_data),
                loop,
            )

        # Get current track b4 playing it
        current_tracks[interaction.guild.id] = track_data

        # Play track
        voice_client.play(
            audio,
            after=after_playback,
        )

        # Send a message to the user indicating that the track is now playing
        await interaction.followup.send(
            f"Now playing: **[{title}](<{webpage_url}>)**\n"
            f"Source: SoundCloud"
        )

    # Handle any exceptions that occur during track extraction or playback
    except Exception as error:
        print(f"Track extraction failed: {error}")
        await interaction.followup.send(
            "I couldn't play that track. It may be private, restricted, "
            "region-blocked, or unavailable for external playback."
        )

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

    tracks = track_queue[interaction.guild.id]

    if not tracks: 
        await interaction.response.send_message(
            "The track queue is currently empty.",
            ephemeral=True,
        )
        return
    
    track_list = "\n".join(
        f"{position}. [{track['title']}](<{track['webpage_url']}>)"
        for position, track in enumerate(tracks, start=1)
    )

    await interaction.response.send_message(
        f"**Upcoming tracks:**\n{track_list}"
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
            f"Currently playing: **[{current_track['title']}](<{current_track['webpage_url']}>)**"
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
        "/play <url> - Play a public SoundCloud track\n"
        "/skip - Skip the current track\n"
        "/leave - Disconnect from voice\n"
        "/ping - Check bot latency\n"
        "/help - Show this help message\n"
        "/queue - Show the current track queue\n"
        "/pause - Pause the current track\n"
        "/resume - Resume the paused track\n"
        "/remove <position> - Remove a track from the queue\n"
        "/current - Show the currently playing track\n"
        "Note: The bot can only play public SoundCloud tracks and may not work with private or restricted tracks.\n"
        "For any issues, please contact the bot developer.\n"
        "/shuffle - Shuffle the current queue\n"
        "/repeat - Repeat the current track or queue\n"
        "**Future commands may include:**\n"
        "/clear - Clears the entire queue"
    )
    await interaction.response.send_message(help_message, ephemeral=True)

#########################################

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
    raise RuntimeError("DISCORD_BOT_TOKEN is missing from .env")

# Run the bot with the provided token
bot.run(TOKEN)

