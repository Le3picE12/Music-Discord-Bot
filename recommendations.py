"""Bounded, metadata-based music discovery using the existing yt-dlp dependency."""

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs, urlparse

import yt_dlp


NON_MUSIC = re.compile(
    r"\b(reaction|reacts|tutorial|podcast|interview|review|explained|documentary|"
    r"walkthrough|gameplay|vlog|compilation|full album|dj set|hour mix)\b", re.I
)
MUSIC_LABEL = re.compile(r"\b(official (music )?video|official audio|lyric(s| video)?|visualizer)\b", re.I)


def provider(url):
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            return None
        if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
            return "YouTube"
        if host == "soundcloud.com" or host.endswith(".soundcloud.com"):
            return "SoundCloud"
    except ValueError:
        pass
    return None


def identity(url):
    parsed = urlparse(url)
    if provider(url) == "YouTube":
        video_id = parse_qs(parsed.query).get("v", [None])[0]
        if not video_id:
            video_id = parsed.path.rstrip("/").split("/")[-1]
        return f"youtube:{video_id}"
    return f"{parsed.hostname}{parsed.path.rstrip('/')}".casefold()


def words(text):
    return set(re.findall(r"\w+", (text or "").casefold())) - {
        "official", "video", "audio", "music", "lyrics", "lyric", "topic", "the", "and", "feat", "ft",
    }


def track_record(info, fallback_url=""):
    url = info.get("webpage_url") or info.get("source_url") or fallback_url
    artists = info.get("artists") or ([info["artist"]] if info.get("artist") else [])
    genres = info.get("genres") or ([info["genre"]] if info.get("genre") else [])
    title = info.get("title") or "Unknown track"
    # Many public uploads only identify the performer in "Artist - Track".
    if not artists and " - " in title:
        artists = [title.split(" - ", 1)[0]]
    if not artists and (info.get("channel") or "").endswith(" - Topic"):
        artists = [info["channel"].removesuffix(" - Topic")]
    return {
        "title": title, "webpage_url": url, "source_url": url,
        "source": provider(url), "duration": info.get("duration"),
        "artists": artists, "genres": genres, "tags": (info.get("tags") or [])[:12],
        "uploader": info.get("uploader") or info.get("channel") or "",
        "track": info.get("track") or "", "is_live": bool(info.get("is_live")),
    }


def song_key(track):
    title = track.get("track") or track.get("title", "")
    title = re.sub(r"\([^)]*\)|\[[^]]*\]", "", title)
    if " - " in title:
        title = title.split(" - ", 1)[1]
    return frozenset(words(title)), frozenset(words(" ".join(track.get("artists") or [])))


def is_music(info):
    """Conservative evidence filter, not an audio-content classifier."""
    url = info.get("webpage_url", "")
    source = provider(url)
    duration = info.get("duration")
    if source is None or not isinstance(duration, (int, float)) or not 45 <= duration <= 720:
        return False
    if info.get("is_live") or info.get("was_live") or info.get("live_status") in {"is_live", "is_upcoming", "post_live", "was_live"}:
        return False
    if info.get("availability") not in (None, "public", "unlisted") or NON_MUSIC.search(info.get("title", "")):
        return False
    genres = " ".join(info.get("genres") or [info.get("genre") or ""])
    if NON_MUSIC.search(genres) or "speech" in genres.lower() or "audiobook" in genres.lower():
        return False
    if source == "SoundCloud":
        return True
    if "Music" not in (info.get("categories") or []):
        return False
    structured = bool(info.get("track") and (info.get("artists") or info.get("artist")))
    topic = (info.get("channel") or info.get("uploader") or "").endswith(" - Topic")
    generated = "Provided to YouTube by" in (info.get("description") or "")
    official = bool(MUSIC_LABEL.search(info.get("title", "")))
    return structured or topic or generated or official


def relevance(candidate, history):
    score = 0.0
    candidate_artists = words(" ".join(candidate.get("artists") or []))
    candidate_genres = words(" ".join(candidate.get("genres") or []))
    candidate_tags = words(" ".join(candidate.get("tags") or []))
    candidate_text = words(candidate.get("title", "") + " " + candidate.get("uploader", ""))
    for index, seed in enumerate(reversed(history[-5:])):
        weight = 1 / (index + 1)
        artists = words(" ".join(seed.get("artists") or []))
        genres = words(" ".join(seed.get("genres") or []))
        tags = words(" ".join(seed.get("tags") or []))
        score += weight * (
            8 * bool(artists & candidate_artists)
            + 4 * bool(artists & candidate_text)
            + 5 * bool(genres & candidate_genres)
            + min(3, len(tags & candidate_tags))
            + bool(words(seed.get("uploader", "")) & candidate_text)
        )
    return score


def search_query(history):
    seeds = history[-5:]
    latest = seeds[-1]
    artists = latest.get("artists") or []
    genres = Counter(g for seed in seeds for g in seed.get("genres", []))
    if artists:
        return f"{artists[0]} music"
    if genres:
        return f"{genres.most_common(1)[0][0]} music"
    return f"{latest.get('uploader') or latest['title']} music"


class QuietLogger:
    def debug(self, message):
        pass

    warning = debug
    error = debug


def discover(history):
    if not history:
        return None
    options = {
        "quiet": True, "no_warnings": True, "logger": QuietLogger(),
        "skip_download": True, "check_formats": False, "socket_timeout": 6,
        "retries": 0, "extractor_retries": 0, "noplaylist": True,
        "format": "bestaudio/best",
    }
    query = search_query(history)
    excluded = {identity(t["source_url"]) for t in history}
    previous_songs = {song_key(t) for t in history}

    def search(prefix):
        try:
            with yt_dlp.YoutubeDL({**options, "extract_flat": True, "playlistend": 5}) as ydl:
                result = ydl.extract_info(f"{prefix}5:{query}", download=False)
            return (result or {}).get("entries") or []
        except Exception:
            return []

    with ThreadPoolExecutor(max_workers=2) as pool:
        youtube, soundcloud = list(pool.map(search, ("ytsearch", "scsearch")))
    # Alternate providers so neither monopolizes the small validation budget.
    candidates = []
    seen = set(excluded)
    for index in range(max(len(youtube), len(soundcloud))):
        for results in (youtube, soundcloud):
            if index >= len(results) or not results[index]:
                continue
            entry = results[index]
            url = entry.get("webpage_url") or entry.get("url") or ""
            if provider(url) is None or identity(url) in seen:
                continue
            seen.add(identity(url))
            candidates.append(url)

    def validate(url):
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=False)
            if not info or "entries" in info or not info.get("url") or not is_music(info):
                return None
            track = track_record(info)
            if identity(track["source_url"]) in excluded or song_key(track) in previous_songs:
                return None
            score = relevance(track, history)
            return (score, track) if score > 0 else None
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        ranked = [result for result in pool.map(validate, candidates[:6]) if result]
    return max(ranked, key=lambda result: result[0])[1] if ranked else None


async def find_recommendation(history, timeout=25):
    """Use a killable worker so manual /play cancels network work immediately."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).resolve()),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(
            process.communicate(json.dumps(history).encode()), timeout=timeout,
        )
        if process.returncode:
            return None
        return json.loads(stdout)
    except (asyncio.TimeoutError, json.JSONDecodeError):
        return None
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()


if __name__ == "__main__":
    print(json.dumps(discover(json.load(sys.stdin))))
