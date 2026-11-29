import unittest
from unittest.mock import patch

import cobalt


class VideoIdTests(unittest.TestCase):
    def test_watch_short_embed_live_and_short_url(self):
        for url in (
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ?t=10",
            "https://www.youtube.com/shorts/dQw4w9WgXcQ",
            "https://www.youtube.com/embed/dQw4w9WgXcQ",
            "https://www.youtube.com/live/dQw4w9WgXcQ",
        ):
            self.assertEqual(cobalt.video_id(url), "dQw4w9WgXcQ", url)

    def test_plain_query_is_not_a_video_id(self):
        self.assertIsNone(cobalt.video_id("believer imagine dragons"))


class SearchTests(unittest.TestCase):
    @patch("cobalt.YoutubeDL")
    def test_search_uses_flat_ytsearch1(self, youtube_dl):
        youtube_dl.return_value.__enter__.return_value.extract_info.return_value = {
            "entries": [{"id": "abc12345678", "title": "Song", "duration": 200}]
        }

        result = cobalt._flat_search("a song")

        self.assertEqual(result["id"], "abc12345678")
        self.assertEqual(result["title"], "Song")
        opts = youtube_dl.call_args.args[0]
        self.assertTrue(opts["extract_flat"])
        self.assertTrue(opts["quiet"])
        self.assertTrue(opts["noplaylist"])
        self.assertTrue(opts["skip_download"])
        youtube_dl.return_value.__enter__.return_value.extract_info.assert_called_once_with(
            "ytsearch1:a song", download=False
        )

    @patch("cobalt.YoutubeDL")
    def test_direct_link_uses_flat_metadata(self, youtube_dl):
        youtube_dl.return_value.__enter__.return_value.extract_info.return_value = {
            "id": "dQw4w9WgXcQ", "title": "Direct", "duration": 213
        }

        result = cobalt._direct_info("https://youtu.be/dQw4w9WgXcQ")

        self.assertEqual(result["id"], "dQw4w9WgXcQ")
        self.assertEqual(result["title"], "Direct")


class CobaltResponseTests(unittest.TestCase):
    def test_picks_direct_and_picker_urls(self):
        self.assertEqual(cobalt._pick_url({"url": "https://cdn/a"}), "https://cdn/a")
        self.assertEqual(
            cobalt._pick_url({"status": "picker", "picker": [{"url": "https://cdn/b"}]}),
            "https://cdn/b",
        )
        self.assertEqual(
            cobalt._pick_url({"status": "local-processing", "tunnel": ["https://cdn/c"]}),
            "https://cdn/c",
        )

    def test_rejects_non_url_response(self):
        self.assertIsNone(cobalt._pick_url({"status": "error", "error": "bad"}))


if __name__ == "__main__":
    unittest.main()
