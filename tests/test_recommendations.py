import random
import unittest
from unittest.mock import patch

from recommendations import (
    discover, diversity_weight, identity, is_music, preferred_source, relevance,
    search_queries, select_candidate, song_key, track_record,
)


def video(**overrides):
    return {
        "webpage_url": "https://www.youtube.com/watch?v=next", "url": "https://example.test/audio",
        "title": "Artist - A Song (Official Music Video)", "duration": 180,
        "categories": ["Music"], "artists": ["Artist"], **overrides,
    }


class HighestWeight:
    def choices(self, population, weights, k):
        return [population[max(range(len(population)), key=lambda i: weights[i])]]

    def choice(self, population):
        return population[-1]


class RecommendationTests(unittest.TestCase):
    def test_official_music_video_and_topic_track_are_allowed(self):
        self.assertTrue(is_music(video()))
        self.assertTrue(is_music(video(title="Song", channel="Artist - Topic")))
        self.assertTrue(is_music(video(title="Song", track="Song")))
        self.assertTrue(is_music(video(title="Artist - Song (Official Animated Music Video)")))

    def test_normal_videos_and_misleading_music_titles_are_rejected(self):
        cases = [
            video(title="A day with Artist"),
            video(title="Reaction to Artist Official Music Video"),
            video(title="Artist guitar tutorial"),
            video(categories=["Entertainment"]),
            video(is_live=True), video(was_live=True), video(duration=3600),
            video(duration=20), video(availability="private"), video(duration=None),
        ]
        for item in cases:
            with self.subTest(item=item):
                self.assertFalse(is_music(item))

    def test_soundcloud_track_accepted_but_podcast_rejected(self):
        sc = video(webpage_url="https://soundcloud.com/artist/song", categories=[])
        self.assertTrue(is_music(sc))
        self.assertFalse(is_music({**sc, "genres": ["Podcast"]}))

    def test_youtube_url_variants_share_identity(self):
        self.assertEqual(identity("https://youtu.be/abc?t=10"), identity("https://music.youtube.com/watch?v=abc&list=123"))

    def test_duplicate_versions_of_a_song_share_key(self):
        one = track_record(video())
        two = track_record(video(title="Artist - A Song (Official Audio)"))
        self.assertEqual(song_key(one), song_key(two))

    def test_recent_artist_and_genre_match_outscore_unrelated_track(self):
        history = [track_record(video(genres=["Indie"]))]
        match = track_record(video(title="Artist - Different Song", genres=["Indie"]))
        unrelated = track_record(video(title="Unrelated - New", artists=["Unrelated"], genres=["Metal"]))
        self.assertGreater(relevance(match, history), relevance(unrelated, history))

    def test_discovery_searches_both_sources_and_validates_candidates(self):
        requests = []
        youtube = "https://www.youtube.com/watch?v=new"
        soundcloud = "https://soundcloud.com/artist/new"
        seed = track_record(video(webpage_url="https://youtu.be/original"))

        class Downloader:
            def __init__(self, options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def extract_info(self, url, download=False):
                requests.append(url)
                if url.startswith("ytsearch"):
                    return {"entries": [{"url": youtube}]}
                if url.startswith("scsearch"):
                    return {"entries": [{"url": soundcloud}]}
                if url == youtube:
                    return video(webpage_url=url, title="Artist reacts to something")
                return video(webpage_url=url, title="Artist - A Different Song")

        with patch("recommendations.yt_dlp.YoutubeDL", Downloader):
            result = discover([seed])
        self.assertEqual(result["source"], "SoundCloud")
        self.assertTrue(any(url.startswith("ytsearch") for url in requests))
        self.assertTrue(any(url.startswith("scsearch") for url in requests))

        with patch("recommendations.yt_dlp.YoutubeDL", Downloader):
            requests.clear()
            self.assertIsNone(discover([seed], preference="YouTube"))
            self.assertTrue(all(url.startswith("ytsearch") or url == youtube for url in requests))
            requests.clear()
            self.assertEqual(discover([seed], preference="SoundCloud")["source"], "SoundCloud")
            self.assertTrue(all(url.startswith("scsearch") or url == soundcloud for url in requests))
            self.assertIsNone(discover([dict(result, dismissed=True), seed], preference="SoundCloud"))

    def test_related_artist_gets_a_slot_even_when_one_artist_dominates(self):
        history = [track_record(video(genres=["Pop"]))]
        pool = [(15, track_record(video(title=f"Artist - Song{n}"))) for n in range(12)]
        other = track_record(video(title="Fresh - Song", artists=["Fresh"], genres=["Indie Pop"]))
        pool.append((relevance(other, history), other))
        rng = random.Random(42)
        self.assertIn(other, [select_candidate(pool, history, rng=rng) for _ in range(40)])

    def test_discovery_checks_beyond_the_old_six_candidate_limit(self):
        checked = []
        seed = track_record(video(webpage_url="https://youtu.be/original"))

        class Downloader:
            def __init__(self, options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def extract_info(self, url, download=False):
                if url.startswith("ytsearch"):
                    return {"entries": [{"url": f"https://youtu.be/candidate{n}"} for n in range(1, 10)]}
                if url.startswith("scsearch"):
                    return {"entries": []}
                checked.append(url)
                return video(
                    webpage_url=url, title="Artist - Different Song (Official Audio)",
                    categories=["Music"] if url.endswith("7") else ["Entertainment"],
                )

        with patch("recommendations.yt_dlp.YoutubeDL", Downloader):
            result = discover([seed])
        self.assertEqual(result["source_url"], "https://youtu.be/candidate7")
        self.assertIn("https://youtu.be/candidate7", checked)

    def test_falls_back_to_previous_artist_when_latest_query_runs_out(self):
        history = [
            track_record(video(webpage_url="https://youtu.be/first", artists=["Earlier"])),
            track_record(video(webpage_url="https://youtu.be/second", artists=["Latest"])),
        ]
        queries = []

        class Downloader:
            def __init__(self, options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def extract_info(self, url, download=False):
                if url.startswith(("ytsearch", "scsearch")):
                    queries.append(url)
                    return {"entries": [{"url": "https://youtu.be/fallback"}] if "Earlier music" in url else []}
                return video(webpage_url=url, title="Earlier - Another Song (Official Audio)", artists=["Earlier"])

        with patch("recommendations.yt_dlp.YoutubeDL", Downloader):
            result = discover(history)
        self.assertEqual(result["source_url"], "https://youtu.be/fallback")
        self.assertTrue(any("Latest music" in query for query in queries))
        self.assertTrue(any("Earlier music" in query for query in queries))

    def test_search_variants_include_genre_and_keep_request_count_bounded(self):
        history = [track_record(video(artists=[f"Artist{n}"], genres=["Indie"])) for n in range(5)]
        queries = search_queries(history)
        self.assertEqual(queries[0], "Artist4 music")
        self.assertIn("indie music", queries)
        self.assertEqual(len(queries), 3)

    def test_recent_songs_are_removed_before_candidate_validation(self):
        history = [track_record(video(webpage_url=f"https://youtu.be/old{n}")) for n in range(12)]
        validated = []

        class Downloader:
            def __init__(self, options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def extract_info(self, url, download=False):
                if url.startswith("ytsearch"):
                    return {"entries": [{"url": t["source_url"]} for t in history] + [{"url": "https://youtu.be/fresh"}]}
                if url.startswith("scsearch"):
                    return {"entries": []}
                validated.append(url)
                return video(webpage_url=url, title="Artist - Fresh Song (Official Music Video)")

        with patch("recommendations.yt_dlp.YoutubeDL", Downloader):
            result = discover(history)
        self.assertEqual(result["source_url"], "https://youtu.be/fresh")
        self.assertEqual(validated, ["https://youtu.be/fresh"])

    def test_less_used_source_is_preferred_when_it_has_a_related_match(self):
        history = [dict(track_record(video(webpage_url=f"https://soundcloud.com/artist/song{n}")), autoplay=True) for n in range(3)]
        youtube = track_record(video(webpage_url="https://youtu.be/yt"))
        soundcloud = track_record(video(webpage_url="https://soundcloud.com/artist/sc"))
        self.assertEqual(preferred_source(history), "YouTube")
        self.assertEqual(select_candidate([(12, soundcloud), (5, youtube)], history), youtube)

    def test_source_balance_works_both_ways_and_does_not_require_both_sources(self):
        history = [dict(track_record(video()), autoplay=True)]
        youtube = track_record(video(webpage_url="https://youtu.be/yt"))
        soundcloud = track_record(video(webpage_url="https://soundcloud.com/artist/sc"))
        self.assertEqual(preferred_source(history), "SoundCloud")
        self.assertEqual(select_candidate([(12, youtube), (5, soundcloud)], history), soundcloud)
        self.assertEqual(select_candidate([(12, youtube)], history), youtube)

    def test_source_balance_does_not_promote_a_weakly_related_candidate(self):
        history = [dict(track_record(video(webpage_url="https://soundcloud.com/artist/old")), autoplay=True)]
        youtube = track_record(video(webpage_url="https://youtu.be/yt"))
        soundcloud = track_record(video(webpage_url="https://soundcloud.com/artist/sc"))
        self.assertEqual(select_candidate([(12, soundcloud), (0.5, youtube)], history), soundcloud)

    def test_novel_related_artist_and_style_can_outweigh_a_repeated_artist(self):
        anchor = track_record(video(genres=["Pop"]))
        history = [anchor] + [dict(anchor, autoplay=True) for _ in range(4)]
        repeated = track_record(video(title="Artist - Same Style", genres=["Pop"]))
        fresh = track_record(video(title="New Artist - A Different Track", artists=["New Artist"], genres=["Indie Pop"]))
        repeated_score, fresh_score = relevance(repeated, history), relevance(fresh, history)
        self.assertGreater(fresh_score, 0)
        self.assertGreater(diversity_weight(fresh, history, fresh_score), diversity_weight(repeated, history, repeated_score))
        self.assertEqual(select_candidate([(repeated_score, repeated), (fresh_score, fresh)], history, rng=HighestWeight()), fresh)

    def test_similarly_ranked_songs_are_sampled_instead_of_always_picking_one(self):
        history = [track_record(video())]
        pool = [(12, track_record(video(title=f"Artist - Song{n}", webpage_url=f"https://youtu.be/song{n}"))) for n in range(4)]
        rng = random.Random(5)
        choices = {select_candidate(pool, history, rng=rng)["source_url"] for _ in range(20)}
        self.assertGreater(len(choices), 1)

    def test_queries_keep_manual_anchor_and_explore_less_repeated_styles(self):
        manual = track_record(video(artists=["UserChoice"], genres=["Pop"]))
        automatic = dict(track_record(video(artists=["AutoChoice"], genres=["Pop"])), autoplay=True)
        queries = search_queries([manual] + [automatic] * 4, rng=HighestWeight())
        self.assertEqual(queries[0], "UserChoice music")
        self.assertNotIn("AutoChoice music", queries)
        self.assertTrue(any(query in queries for query in ("indie pop music", "synthpop music", "r&b music")))

    def test_nightcore_label_is_not_treated_as_an_artist(self):
        info = video(title="Nightcore - Clouds - JVKE", artists=[])
        self.assertEqual(track_record(info)["artists"], ["JVKE"])

    def test_discovery_does_not_stop_after_the_first_soundcloud_match(self):
        history = [dict(track_record(video(webpage_url="https://soundcloud.com/artist/old")), autoplay=True)]
        checked = []
        diagnostics = []

        class Downloader:
            def __init__(self, options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def extract_info(self, url, download=False):
                if url.startswith("ytsearch"):
                    return {"entries": [{"url": f"https://youtu.be/candidate{n}"} for n in range(1, 7)]}
                if url.startswith("scsearch"):
                    return {"entries": [{"url": "https://soundcloud.com/artist/new"}]}
                checked.append(url)
                if url.endswith("6") or "soundcloud" in url:
                    return video(webpage_url=url, title="Artist - New Song (Official Audio)")
                return video(webpage_url=url, title="Artist talking", categories=["Entertainment"])

        with patch("recommendations.yt_dlp.YoutubeDL", Downloader):
            result = discover(history, diagnostics=lambda counts: diagnostics.append(counts))
        self.assertEqual(result["source"], "YouTube")
        self.assertIn("https://youtu.be/candidate6", checked)
        self.assertEqual(diagnostics[-1]["YouTube"]["verified"], 1)
        self.assertEqual(diagnostics[-1]["SoundCloud"]["verified"], 1)
