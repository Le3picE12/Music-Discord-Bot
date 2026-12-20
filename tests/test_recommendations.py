import unittest
from unittest.mock import patch

from recommendations import discover, identity, is_music, relevance, song_key, track_record


def video(**overrides):
    return {
        "webpage_url": "https://www.youtube.com/watch?v=next", "url": "https://example.test/audio",
        "title": "Artist - A Song (Official Music Video)", "duration": 180,
        "categories": ["Music"], "artists": ["Artist"], **overrides,
    }


class RecommendationTests(unittest.TestCase):
    def test_official_music_video_and_topic_track_are_allowed(self):
        self.assertTrue(is_music(video()))
        self.assertTrue(is_music(video(title="Song", channel="Artist - Topic")))
        self.assertTrue(is_music(video(title="Song", track="Song")))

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
