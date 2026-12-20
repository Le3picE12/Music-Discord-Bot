# Discord SoundCloud Music Bot

A simple Discord music bot written in Python using `discord.py`, `yt-dlp`, and FFmpeg. The bot plays public SoundCloud tracks in voice channels and provides slash commands for managing playback.

Users can play and queue tracks, pause or resume playback, skip or remove songs, view the current track, repeat tracks or the queue, and disconnect the bot from voice. The bot also refreshes queued SoundCloud stream URLs before playback to reduce errors caused by expired links.

> The bot supports public SoundCloud tracks. Private, restricted, or region-blocked tracks may not be available for playback.

Planning the potential of adding AWS to the discord bot to have the bot run on cloud.
