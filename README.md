# Discord SoundCloud and YouTube Music Bot

A simple Discord music bot written in Python using `discord.py`, `yt-dlp`, and FFmpeg. The bot plays public SoundCloud tracks and YouTube videos in voice channels and provides slash commands for managing playback.

Users can play and queue tracks from either source, pause or resume playback, skip or remove songs, view the current track, repeat tracks or the queue, and disconnect the bot from voice. The bot refreshes queued stream URLs before playback to reduce errors caused by expired links.

> Use individual public track or video links. Playlist and channel imports are not supported. Private, restricted, or region-blocked tracks may not be available for playback.

## Setup

Install FFmpeg and Deno and make sure both are on your PATH. On macOS with Homebrew:

```sh
brew install ffmpeg deno
```

Use Python 3.10 or newer (3.12 recommended). An existing Python 3.9 virtual environment must be replaced, not just reactivated. Create a separate environment so the old one stays intact:

```sh
python3.12 -m venv .venv312
source .venv312/bin/activate
python --version
```

If you use pyenv and already have Python 3.12.9 installed, you can create it with `~/.pyenv/versions/3.12.9/bin/python3.12 -m venv .venv312` instead.

Install or update the Python dependencies in the new virtual environment:

```sh
python -m pip install -U -r requirements.txt
```

Voice dependencies are pinned together: `discord.py 2.7.1` uses `davey 0.1.7`. Davey 0.2 introduced a different session-transition API that this discord.py version does not call. Keep these pins together until upgrading to a discord.py version supporting that API. The bot waits for the voice session to become ready before playback and logs both installed versions on startup.

The `yt-dlp[default]` dependency includes the components needed for YouTube support. Deno is the recommended JavaScript runtime and is enabled automatically by yt-dlp. See the [upstream setup guide](https://github.com/yt-dlp/yt-dlp/wiki/EJS).

Set `DISCORD_TOKEN` in `.env` (see `.env.example`), then start or restart the bot:

```sh
python bot.py
```

Always activate the new environment in a new terminal before running the bot. Alternatively, run `.venv312/bin/python bot.py` directly. Playback uses FFmpeg's Opus encoder, avoiding the need for Python to locate a separate system Opus library. Extraction and playback failures include tracebacks in the console.

Join a voice channel and use `/play` with a SoundCloud track URL, a YouTube video URL, or a `https://youtu.be/...` link. YouTube Shorts and `music.youtube.com` video links also use the YouTube extractor. Both services share the same queue. A video URL containing a playlist parameter plays only that video.

YouTube availability can change; keep yt-dlp and its dependencies updated if extraction starts failing. Personal use does not override [YouTube's terms](https://www.youtube.com/static?template=terms) or content permissions.

YouTube audio is downloaded by yt-dlp into a temporary directory before playback, so FFmpeg reads a local file instead of opening a signed YouTube URL itself. To reduce startup time, the downloader reuses the extracted track information and skips preliminary format probes. If that download fails, it refreshes the track information once and retries using a separate file. Playback still waits for the download and requires disk space for one playing track per server. The temporary file is removed when playback ends, is stopped, or fails. SoundCloud keeps its format checks and streams through FFmpeg with its HTTP headers. Playback failures are reported in Discord and skipped even when repeat is enabled.

SoundCloud's warning about the original download format does not necessarily prevent playback: public streaming formats can still work. If the bot reports playback but stays silent, check that it is not server-muted, that its user volume is turned up in Discord, and that it has permission to speak in the voice channel.

To isolate silence, run `/leave`, then `/soundcheck` in a regular voice channel. This plays a quiet three-second tone without using either streaming service. About 150 reported frames confirms the local source produced audio; it does not confirm that Discord delivered it to listeners. The playback adapter filters Ogg metadata packets before handing Opus audio frames to Discord.

## Playback cards

Give the bot **Embed Links** permission in the text channel. Use `/current` for a snapshot of playback progress, artist, source, and artwork when available. Run it again to refresh the time. `/queue` shows the current song separately from numbered upcoming tracks. The numbers match `/remove`. Queues over eight songs have Previous and Next buttons for two minutes after the last interaction. Run `/queue` again after changes to see the latest list.

## Related-song autoplay

Join the bot's voice channel and use `/autoplay enabled:True` to enable suggestions, or `/autoplay enabled:False` to turn them off. Autoplay is off by default, is separate for each server, and resets on disconnect or bot restart.

The optional `preference` menu offers **YouTube**, **SoundCloud**, and **Both** (default). For example, `/autoplay enabled:True preference:YouTube` limits suggestions to YouTube. Run the command again to change sources. Choosing one service disables fallback to the other. Manual links from either service still work.

When only the current track remains, the bot starts searching in its final 30 seconds. Timing follows played audio frames, so pausing also pauses the countdown. The search uses artists, genres, tags, and titles to rank public YouTube and SoundCloud results. It keeps the last 12 played tracks plus up to six recent manual choices in memory. Manual choices remain stronger anchors than autoplay's own picks, even after a long automatic run. No API key or additional service is needed.

For variety, searches combine a manual artist, a less-repeated or neighboring style when genre metadata is available, and another earlier artist or alternative query. The bot keeps some top search results and samples deeper results when there are more candidates than it can check. It gives other related performers space in the shortlist and reduces the odds of repeated artists and styles. Suggestions can still repeat across sessions. In **Both** mode, YouTube and SoundCloud receive equal candidate-validation budgets. When both have suitable results, the service used less often in the last six automatic picks is preferred; if only one service has a suitable result, playback can continue from it. This is a preference, not a guaranteed 50/50 split.

YouTube suggestions must have the Music category plus track/artist metadata, Topic-channel evidence, or a music-video/audio/lyrics label. Official music videos are included. The filter rejects obvious reactions, tutorials, podcasts, live streams, and tracks outside 45 seconds–12 minutes. These are conservative metadata checks, not a guarantee about a video's actual content; ambiguous results are skipped. Manually requested links keep their existing behavior.

At most one suggestion is added, marked **Autoplay** in `/queue`. A manual `/play` request immediately cancels the search and removes any unplayed suggestion. Turning autoplay off or disconnecting cancels discovery. Repeat modes take priority over autoplay.

With autoplay enabled, `/skip` plays the next queued track. If the queue is empty, the bot finishes any active search or starts one immediately, even if the skipped track had more than 30 seconds left. Removing an upcoming suggestion with `/remove` asks for a replacement in the final 30 seconds. The bot excludes up to 12 recently removed suggestions for the current session.

Searches have a 25-second limit and run in a worker process that is terminated on cancellation. Up to three queries look through 20 results per service, with up to 12 candidates validated per service across those queries. The search compares a broader pool rather than stopping after the first successful batch. Already verified results are retained if a slower lookup reaches the deadline. A console summary shows how many YouTube/SoundCloud candidates matched, how many were checked, and any lookup errors. There is no song-count limit on autoplay.

If the song ends during a search, the bot lets that bounded search finish. If nothing suitable is found, it says so in Discord, stays idle, and disconnects after the usual 90 seconds. Live streams and tracks with unknown duration have no automatic countdown, but skipping can still trigger a search. YouTube suggestions still need their normal preparation/download time before playback, so transitions are not guaranteed to be gapless.

Run the regression checks locally with:

```sh
.venv312/bin/python -m unittest discover -s tests -v
```

Planning the potential of adding AWS to the discord bot to have the bot run on cloud.
