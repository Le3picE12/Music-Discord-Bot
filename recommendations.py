"""Bounded, metadata-based music discovery using the existing yt-dlp dependency."""

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
from pathlib import Path
import random
import re
import sys
from urllib.parse import parse_qs, urlparse

import yt_dlp

logger = logging.getLogger(__name__)
SEARCH_RESULTS = 20
VALIDATIONS_PER_PROVIDER = 12

NON_MUSIC = re.compile(
    r"\b(reaction|reacts|tutorial|podcast|interview|review|explained|documentary|"
    r"walkthrough|gameplay|vlog|compilation|full album|dj set|hour mix)\b", re.I
)
MUSIC_LABEL = re.compile(r"\b(official (animated |performance )?(music )?video|official audio|lyric(s| video)?|visualizer)\b", re.I)

# Modest exploration within related styles, based on metadata rather than guesses
# about an artist's genre. Unknown styles still use the user's earlier artists.
STYLE_NEIGHBORS = {
    "pop": ("indie pop", "synthpop", "r&b"),
    "indie pop": ("dream pop", "indie rock", "synthpop"),
    "synthpop": ("electropop", "indie pop", "new wave"),
    "r&b": ("neo soul", "soul", "alternative hip hop"),
    "hip hop": ("r&b", "alternative hip hop", "funk"),
    "electronic": ("house", "electropop", "synthpop"),
    "house": ("disco", "electronic", "funk"),
    "rock": ("indie rock", "alternative rock", "pop rock"),
    "indie rock": ("indie pop", "alternative rock", "dream pop"),
    "jazz": ("neo soul", "jazz funk", "bossa nova"),
    "classical": ("piano", "ambient", "film score"),
    "ambient": ("piano", "downtempo", "classical"),
    "folk": ("indie folk", "acoustic", "singer songwriter"),
    "country": ("americana", "folk", "country pop"),
}
STYLE_ALIASES = {
    "hip-hop & rap": "hip hop", "hip-hop": "hip hop", "rap": "hip hop",
    "r&b & soul": "r&b", "rnb": "r&b", "dance & edm": "electronic", "edm": "electronic",
}
KNOWN_STYLES = set(STYLE_NEIGHBORS) | {style for group in STYLE_NEIGHBORS.values() for style in group}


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
        parts = title.split(" - ")
        # "Nightcore - Track - Artist" names a treatment, not an artist.
        if parts[0].casefold() in {"nightcore", "slowed", "sped up", "lyrics", "bass boosted"}:
            artists = [parts[-1]] if len(parts) >= 3 else []
        else:
            artists = [parts[0]]
    channel = info.get("channel") or info.get("uploader") or ""
    if not artists and channel.endswith(" - Topic"):
        artists = [channel.removesuffix(" - Topic")]
    thumbnail = info.get("thumbnail") or next(
        (item["url"] for item in reversed(info.get("thumbnails") or []) if item.get("url")), None
    )
    return {
        "thumbnail": thumbnail,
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


def styles(track):
    explicit = {STYLE_ALIASES.get(g.casefold(), g.casefold()) for g in track.get("genres", [])}
    tagged = {STYLE_ALIASES.get(t.casefold(), t.casefold()) for t in track.get("tags", [])}
    return explicit | (tagged & KNOWN_STYLES)


def artist_words(track):
    return words(" ".join(track.get("artists") or []))


def musical_context(history):
    # User selections remain the anchor; autoplay does not recursively train itself
    # on only its own last few choices.
    manual = [track for track in history if not track.get("autoplay")][-6:]
    automatic = [track for track in history if track.get("autoplay")][-3:]
    return manual, automatic


def relevance(candidate, history):
    candidate_artists = artist_words(candidate)
    candidate_styles = styles(candidate)
    candidate_tags = words(" ".join(candidate.get("tags") or []))
    candidate_text = words(candidate.get("title", "") + " " + candidate.get("uploader", ""))
    manual, automatic = musical_context(history)

    def similarity(seed):
        artists = artist_words(seed)
        seed_styles = styles(seed)
        neighbors = {style for genre in seed_styles for style in STYLE_NEIGHBORS.get(genre, ())}
        tags = words(" ".join(seed.get("tags") or []))
        return (
            8 * bool(artists & candidate_artists)
            + 4 * bool(artists & candidate_text)
            + 5 * bool(seed_styles & candidate_styles)
            + 3 * bool(neighbors & candidate_styles)
            + min(3, len(tags & candidate_tags))
            + bool(words(seed.get("uploader", "")) & candidate_text)
        )

    # Maxima prevent a run of similar automatic songs from multiplying their influence.
    anchor_score = max((similarity(seed) for seed in manual), default=0)
    recent_score = max((similarity(seed) for seed in automatic), default=0)
    return anchor_score + (0.4 if manual else 1.0) * recent_score


def preferred_source(history):
    recent = [track for track in history if track.get("autoplay")][-6:]
    counts = Counter(track.get("source") or provider(track.get("source_url", "")) for track in recent)
    if counts["YouTube"] != counts["SoundCloud"]:
        return "YouTube" if counts["YouTube"] < counts["SoundCloud"] else "SoundCloud"
    if recent:
        return "SoundCloud" if (recent[-1].get("source") or provider(recent[-1]["source_url"])) == "YouTube" else "YouTube"
    return None


def diversity_weight(candidate, history, score):
    recent = history[-4:]
    artists = artist_words(candidate)
    genre = styles(candidate)
    artist_repeats = sum(bool(artists & artist_words(track)) for track in recent)
    genre_repeats = sum(bool(genre & styles(track)) for track in recent)
    weight = score * max(0.15, 0.55 ** artist_repeats) * max(0.4, 0.8 ** genre_repeats)
    if artists and not artist_repeats:
        weight *= 1.5
    return weight


def select_candidate(ranked, history, rng=None):
    if not ranked:
        return None
    rng = rng or random
    # Source balance and variety never promote an unrelated or unverified result.
    threshold = max(1.0, max(score for score, _ in ranked) * 0.15)
    pool = [(score, track) for score, track in ranked if score >= threshold]
    preferred = preferred_source(history)
    preferred_pool = [(score, track) for score, track in pool if track["source"] == preferred]
    if preferred_pool:
        pool = preferred_pool
    weighted = sorted(
        [(diversity_weight(track, history, score), track) for score, track in pool],
        key=lambda pair: pair[0], reverse=True,
    )
    # Reserve room for other performers even if one artist fills the top ranks.
    artists = Counter()
    shortlist, overflow = [], []
    for pair in weighted:
        artist = tuple(a.casefold() for a in pair[1].get("artists", []))
        artists[artist] += 1
        if artists[artist] <= 2:
            shortlist.append(pair)
        else:
            overflow.append((pair[0] / artists[artist], pair[1]))
    weighted = (shortlist + overflow)[:8]
    if not weighted:
        return None
    return rng.choices([track for _, track in weighted], weights=[weight for weight, _ in weighted], k=1)[0]


def search_query(history):
    manual, _ = musical_context(history)
    seed = manual[-1] if manual else history[-1]
    if seed.get("artists"):
        return f"{seed['artists'][0]} music"
    genre = sorted(styles(seed))
    if genre:
        return f"{genre[0]} music"
    return f"{seed.get('uploader') or seed['title']} music"


def search_queries(history, rng=None):
    rng = rng or random
    manual, _ = musical_context(history)
    queries = [search_query(history)]
    context = manual or history[-5:]
    genre_pool = {genre for seed in context for genre in styles(seed)}
    if not genre_pool:
        genre_pool = {genre for seed in history[-5:] for genre in styles(seed)}
    exploration = genre_pool | {genre for base in genre_pool for genre in STYLE_NEIGHBORS.get(base, ())}
    if exploration:
        recent = Counter(genre for track in history[-4:] for genre in styles(track))
        choices = sorted(exploration)
        genre = rng.choices(choices, weights=[1 / (1 + recent[g]) ** 2 for g in choices], k=1)[0]
        queries.append(f"{genre} music")
    other_artists = list(dict.fromkeys(
        artist for seed in reversed(context) for artist in seed.get("artists", [])
        if f"{artist} music".casefold() != queries[0].casefold()
    ))
    if other_artists:
        queries.append(f"{rng.choice(other_artists)} music")
    elif genre_pool:
        base = rng.choice(sorted(genre_pool))
        queries.append(f"{base} {rng.choice(['songs', 'new releases', 'independent artists'])}")
    else:
        artist = queries[0].removesuffix(" music")
        queries.extend([f"songs like {artist}", f"{artist} songs official audio"])
    return list(dict.fromkeys(queries))[:3]


class QuietLogger:
    def debug(self, message):
        pass

    warning = debug
    error = debug


def discover(history, publish=None, diagnostics=None, rng=None, preference="Both"):
    if not history:
        return None
    rng = rng or random
    options = {
        "quiet": True, "no_warnings": True, "logger": QuietLogger(),
        "skip_download": True, "check_formats": False, "socket_timeout": 6,
        "retries": 0, "extractor_retries": 0, "noplaylist": True,
        "format": "bestaudio/best",
    }
    excluded = {identity(t["source_url"]) for t in history}
    previous_songs = {song_key(t) for t in history}
    # Removed suggestions count only as exclusions, never as listening history.
    history = [track for track in history if not track.get("dismissed")]
    if not history:
        return None
    queries = search_queries(history, rng=rng)
    sources = {"YouTube": "ytsearch", "SoundCloud": "scsearch"}
    if preference != "Both":
        sources = {preference: sources[preference]}
    stats = {source: {"checked": 0, "verified": 0, "errors": 0, "not_music": 0} for source in sources}

    def search(source, query):
        # Ask YouTube for individual music uploads instead of generic artist mixes.
        if source == "YouTube" and "official" not in query.casefold():
            query += " official audio"
        try:
            with yt_dlp.YoutubeDL({**options, "extract_flat": True, "playlistend": SEARCH_RESULTS}) as ydl:
                result = ydl.extract_info(f"{sources[source]}{SEARCH_RESULTS}:{query}", download=False)
            return (result or {}).get("entries") or []
        except Exception:
            return []

    groups = {source: {} for source in sources}
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {pool.submit(search, source, query): (source, index)
                for source in sources for index, query in enumerate(queries)}
        for future in as_completed(jobs):
            source, index = jobs[future]
            groups[source][index] = future.result()

    candidates = {source: [] for source in sources}
    seen = set(excluded)
    for source in sources:
        results = [groups[source][index] for index in range(len(queries))]
        for position in range(max((len(group) for group in results), default=0)):
            for group in results:
                if position >= len(group) or not group[position]:
                    continue
                entry = group[position]
                url = entry.get("webpage_url") or entry.get("url") or ""
                if provider(url) != source or identity(url) in seen:
                    continue
                seen.add(identity(url))
                flat = track_record(entry, url)
                duration = flat.get("duration")
                if (NON_MUSIC.search(flat["title"]) or song_key(flat) in previous_songs
                        or flat["is_live"] or isinstance(duration, (int, float)) and not 45 <= duration <= 720):
                    continue
                candidates[source].append(url)
        # Keep the strongest hits and rotate some deeper results into validation.
        urls = candidates[source]
        if len(urls) > VALIDATIONS_PER_PROVIDER:
            keep = VALIDATIONS_PER_PROVIDER // 2
            candidates[source] = urls[:keep] + rng.sample(urls[keep:], VALIDATIONS_PER_PROVIDER - keep)

    def validate(url):
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=False)
            if not info or "entries" in info or not info.get("url"):
                return "errors", None
            if not is_music(info) or provider(info["webpage_url"]) not in sources:
                return "not_music", None
            track = track_record(info)
            if identity(track["source_url"]) in excluded or song_key(track) in previous_songs:
                return "duplicate", None
            score = relevance(track, history)
            return ("verified", (score, track)) if score > 0 else ("unrelated", None)
        except Exception:
            return "errors", None

    # Equal per-provider budgets and interleaved work prevent fast SoundCloud
    # results from ending the search before YouTube or exploration queries finish.
    jobs_to_submit = []
    for index in range(max((len(group) for group in candidates.values()), default=0)):
        for source in sources:
            if index < len(candidates[source]):
                jobs_to_submit.append((source, candidates[source][index]))
    ranked = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {pool.submit(validate, url): source for source, url in jobs_to_submit}
        for future in as_completed(jobs):
            source = jobs[future]
            reason, result = future.result()
            stats[source]["checked"] += 1
            stats[source][reason] = stats[source].get(reason, 0) + 1
            if result:
                ranked.append(result)
                if publish:
                    publish(select_candidate(ranked, history, rng=rng))
            if diagnostics:
                diagnostics(stats)
    return select_candidate(ranked, history, rng=rng)


async def find_recommendation(history, timeout=25, preference="Both"):
    """Use a killable worker so manual /play cancels network work immediately."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).resolve()), preference,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    best = None
    stats = None

    async def collect():
        nonlocal best, stats
        while line := await process.stdout.readline():
            try:
                candidate = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and "_discovery" in candidate:
                stats = candidate["_discovery"]
            elif isinstance(candidate, dict) and provider(candidate.get("source_url", "")) and candidate.get("title"):
                best = candidate
        await process.wait()

    try:
        process.stdin.write(json.dumps(history).encode())
        await process.stdin.drain()
        process.stdin.close()
        await asyncio.wait_for(collect(), timeout=timeout)
        if process.returncode and best is None:
            logger.warning("Autoplay discovery worker exited with code %s", process.returncode)
    except asyncio.TimeoutError:
        if best is None:
            logger.warning("Autoplay search timed out without a verified music match")
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
    if stats:
        summary = "; ".join(
            f"{source}: {counts.get('verified', 0)} matched/{counts.get('checked', 0)} checked, "
            f"{counts.get('errors', 0)} lookup errors"
            for source, counts in stats.items()
        )
        print(f"Autoplay discovery — {summary}; selected {best.get('source') if best else 'none'}.")
    return best


if __name__ == "__main__":
    def publish(candidate):
        print(json.dumps(candidate), flush=True)

    publish(discover(
        json.load(sys.stdin), publish=publish, preference=sys.argv[1] if len(sys.argv) > 1 else "Both",
        diagnostics=lambda stats: publish({"_discovery": stats}),
    ))
