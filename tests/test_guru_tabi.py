"""Offline checks for the feed generator and optional Twitter adapter."""

import csv
import io
import os
import sys
import unittest
from contextlib import redirect_stderr
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from xml.etree import ElementTree as ET

import guru_tabi as bot


def card(article_id, *, name="京都 &amp; 奈良", image="//example.test/image.jpg"):
    return f"""<li class="featured col-4">
  <a href="/a/a_{article_id}/"><img src="{image}" alt="{name}"/></a>
  <p class="panel__layer-txt"><strong>関西</strong> 地方</p>
  <p class="details panel__writer">著者</p>
</li>"""


class ParsingTests(unittest.TestCase):
    def test_nested_content_relative_links_and_malformed_cards(self):
        html = (
            '<li class="col-4"><p>Missing link</p></li>'
            + card(71)
            + card(71, name="Duplicate")
            + card(72, image="javascript:invalid")
        )
        articles = bot.parse_articles(html)
        self.assertEqual([article.inx for article in articles], [71, 72])
        article = articles[0]
        self.assertEqual(article.area, "関西 地方")
        self.assertEqual(article.author, "著者")
        self.assertEqual(article.name, "京都 & 奈良")
        self.assertEqual(article.url, "https://gurutabi.gnavi.co.jp/a/a_71/")
        self.assertEqual(article.img_url, "https://example.test/image.jpg")
        self.assertEqual(articles[1].img_url, "")

    def test_no_articles_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "no valid article"):
            bot.parse_articles("<html><li>Not an article</li></html>")

    def test_preserves_absolute_urls_and_rejects_invalid_schemes_and_authority(self):
        for value in ("https://example.test/a", "http://example.test/a"):
            self.assertEqual(bot.resolve_url(value), value)
        for value in (
            " ",
            "data:foo",
            "https://user@example.test/",
            "https://[bad/",
            "https://example.test/a\nb",
        ):
            with self.subTest(value=value):
                self.assertEqual(bot.resolve_url(value), "")

    def test_fetch_uses_timeout_and_rejects_oversize_response(self):
        with (
            patch.object(bot, "urlopen") as open_url,
            patch.object(bot, "MAX_RESPONSE_BYTES", 4),
        ):
            response = open_url.return_value.__enter__.return_value
            response.read.return_value = b"1234"
            self.assertEqual(bot.fetch(bot.SOURCE_URL, 2), b"1234")
            open_url.assert_called_with(bot.SOURCE_URL, timeout=2)
            response.read.assert_called_with(5)
            response.read.return_value = b"12345"
            with self.assertRaisesRegex(ValueError, "size limit"):
                bot.fetch(bot.SOURCE_URL, 2)


class OutputTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name)

    def test_defaults_write_images_feed_and_legacy_csv_without_posting(self):
        fetch = Mock(side_effect=[card(1).encode(), b"image-bytes"])
        with patch.object(bot, "twitter_poster") as setup:
            status = bot.main(
                ["--output-dir", str(self.output), "--timeout", "2"], download=fetch
            )
        setup.assert_not_called()
        self.assertEqual(status, 0)
        self.assertEqual(
            fetch.call_args_list[1].args, ("https://example.test/image.jpg", 2.0)
        )
        self.assertEqual((self.output / "img" / "1.jpg").read_bytes(), b"image-bytes")
        with (self.output / "data.csv").open(encoding="utf-8") as source:
            reader = csv.DictReader(source)
            self.assertEqual(tuple(reader.fieldnames), bot.FIELDS)
            self.assertEqual(next(reader)["name"], "京都 & 奈良")
        root = ET.parse(self.output / "rss.xml")
        self.assertEqual(root.findtext(".//guid"), "1")
        self.assertEqual(root.findtext(".//item/description"), "京都 & 奈良")

    def test_does_not_repost_or_redownload_an_existing_article(self):
        article = bot.parse_articles(card(72))[0]
        bot.save_articles(self.output / "data.csv", {article.inx: article})
        post = Mock()
        download = Mock(return_value=card(72).encode())
        bot.update(self.output, 1, download=download, post=post)
        download.assert_called_once_with(bot.SOURCE_URL, 1)
        post.assert_not_called()
        self.assertEqual(bot.read_articles(self.output / "data.csv"), {72: article})

    def test_atomic_write_does_not_replace_old_output_on_error(self):
        path = self.output / "data.csv"
        path.write_text("old")

        def fail(output):
            output.write("partial")
            raise OSError("simulated write failure")

        with self.assertRaisesRegex(OSError, "simulated write failure"):
            bot.atomic_write(path, fail)
        self.assertEqual(path.read_text(), "old")
        self.assertEqual(list(self.output.iterdir()), [path])

    def test_confirmed_post_is_recorded_before_later_failure(self):
        post = Mock(side_effect=[None, ValueError("mock failure")])
        download = Mock(side_effect=[(card(1) + card(2)).encode(), b"one", b"two"])
        with self.assertRaisesRegex(ValueError, "mock failure"):
            bot.update(self.output, 1, download=download, post=post)
        self.assertEqual(list(bot.read_articles(self.output / "data.csv")), [1])
        first, second = post.call_args_list
        self.assertTrue(first.args[0].endswith("/a_1/"))
        self.assertEqual(first.args[1], b"one")
        self.assertEqual(second.args[1], b"two")

    def test_http_error_leaves_prior_feed_and_history_alone(self):
        bot.save_articles(self.output / "data.csv", {})
        csv_before = (self.output / "data.csv").read_bytes()
        (self.output / "rss.xml").write_text("old", encoding="utf-8")
        error_response = HTTPError(bot.SOURCE_URL, 503, "Unavailable", None, None)
        error = io.StringIO()
        with (
            patch.object(bot, "urlopen", side_effect=error_response),
            redirect_stderr(error),
        ):
            status = bot.main(["--output-dir", str(self.output)])
        self.assertEqual(status, 1)
        self.assertIn("503", error.getvalue())
        self.assertEqual((self.output / "rss.xml").read_text(), "old")
        self.assertEqual((self.output / "data.csv").read_bytes(), csv_before)

    def test_malformed_history_is_not_overwritten(self):
        (self.output / "data.csv").write_text("unexpected,header\n1,2\n")
        fetch = Mock()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(
                bot.main(["--output-dir", str(self.output)], download=fetch), 1
            )
        fetch.assert_not_called()
        self.assertEqual(
            (self.output / "data.csv").read_text(), "unexpected,header\n1,2\n"
        )

    def test_feed_replaces_illegal_xml_characters_and_preserves_mode(self):
        path = self.output / "rss.xml"
        path.touch(mode=0o640)
        article = bot.Article(9, "area", "", "A\x01&B", "https://example.test", "")
        bot.write_feed(path, {9: article}, datetime(2025, 1, 2, tzinfo=UTC))
        self.assertEqual(ET.parse(path).findtext(".//item/description"), "A\ufffd&B")
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_timeout_validation_runs_before_network(self):
        fetch = Mock()
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    bot.main(["--timeout", value], download=fetch)
                self.assertEqual(raised.exception.code, 2)
        fetch.assert_not_called()


class TwitterAdapterTests(unittest.TestCase):
    def test_explicit_posting_checks_credentials_before_loading_client(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaisesRegex(ValueError, "all four"),
        ):
            bot.twitter_poster()

    def test_text_and_image_posts_use_only_mock_clients(self):
        oauth = Mock()
        client = Mock()
        upload = Mock()
        upload.media.upload.return_value = {"media_id_string": "mock-id"}
        fake_twitter = SimpleNamespace(
            OAuth=oauth,
            Twitter=Mock(side_effect=[client, upload]),
            TwitterError=RuntimeError,
        )
        env = {
            "TWITTER_ACCESS_TOKEN": "fixture-token",
            "TWITTER_ACCESS_TOKEN_SECRET": "fixture-token-secret",
            "TWITTER_CONSUMER_KEY": "fixture-key",
            "TWITTER_CONSUMER_SECRET": "fixture-key-secret",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.dict(sys.modules, {"twitter": fake_twitter}),
        ):
            post = bot.twitter_poster()
            post("plain", None)
            post("photo", b"fixture")
            client.statuses.update.side_effect = RuntimeError(
                "message-is-not-for-diagnostics"
            )
            with self.assertRaisesRegex(ValueError, "review the account") as raised:
                post("failed", None)
        self.assertNotIn("message-is-not-for-diagnostics", str(raised.exception))
        upload.media.upload.assert_called_once_with(media=b"fixture", _timeout=15.0)
        self.assertEqual(
            client.statuses.update.call_args_list[0].kwargs,
            {"status": "plain", "_timeout": 15.0},
        )
        self.assertEqual(
            client.statuses.update.call_args_list[1].kwargs,
            {"status": "photo", "_timeout": 15.0, "media_ids": "mock-id"},
        )
