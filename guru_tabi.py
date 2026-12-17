#!/usr/bin/env python3
"""Generate an RSS feed from Gurutabi article listings."""

import argparse
import csv
import math
import os
import re
import sys
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from email.utils import format_datetime
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import urlopen
from xml.etree import ElementTree as ET

SOURCE_URL = "https://gurutabi.gnavi.co.jp/a/"
FEED_HOME = "http://conao3.sakura.ne.jp/apps/tabi-bot/"
ARTICLE_ID = re.compile(r"(?:^|/)a_([0-9]+)(?:/|$)")
INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class Article:
    inx: int
    area: str
    author: str
    name: str
    url: str
    img_url: str

    @property
    def label(self):
        return f"{self.name}({self.author}) - {self.area} {self.url}"


FIELDS = tuple(field.name for field in fields(Article))


def resolve_url(value):
    """Return an absolute HTTP(S) URL, or an empty string for invalid input."""
    value = value.strip()
    if not value or any(ord(char) < 33 or ord(char) == 127 for char in value):
        return ""
    try:
        url = urljoin(SOURCE_URL, value)
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
        ):
            return ""
        return url
    except ValueError:
        return ""


class ArticleParser(HTMLParser):
    """Collect article cards without depending on the rest of the document."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.articles = {}
        self.card = {}
        self.depth = 0
        self.paragraph = ""

    def handle_starttag(self, tag, pairs):
        attrs = {key: value or "" for key, value in pairs}
        classes = attrs.get("class", "").split()
        if not self.depth:
            if tag == "li" and "col-4" in classes:
                self.card = {}
                self.depth = 1
            return
        if tag == "li":
            self.depth += 1
        elif tag == "a":
            url = resolve_url(attrs.get("href", ""))
            match = ARTICLE_ID.search(urlsplit(url).path) if url else None
            if match:
                try:
                    inx = int(match.group(1))
                except ValueError:
                    return
                self.card.setdefault("inx", inx)
                self.card.setdefault("url", url)
        elif tag == "img" and attrs.get("alt", "").strip():
            self.card.setdefault("name", attrs["alt"].strip())
            self.card.setdefault("img_url", resolve_url(attrs.get("src", "")))
        elif tag == "p":
            self.paragraph = ""
            for paragraph_class, field in (
                ("panel__layer-txt", "area"),
                ("panel__writer", "author"),
            ):
                if paragraph_class in classes:
                    self.paragraph = field
                    self.card.setdefault(field, "")
                    break

    def handle_data(self, text):
        if self.paragraph:
            self.card[self.paragraph] += text

    def handle_endtag(self, tag):
        if tag == "p":
            self.paragraph = ""
        if tag != "li" or not self.depth:
            return
        self.depth -= 1
        if self.depth:
            return
        self.paragraph = ""
        url = self.card.get("url")
        name = self.card.get("name")
        if url and name:
            article = Article(
                self.card["inx"],
                self.card.get("area", "").strip(),
                self.card.get("author", "").strip(),
                name,
                url,
                self.card.get("img_url", ""),
            )
            self.articles.setdefault(article.inx, article)


def parse_articles(html):
    parser = ArticleParser()
    parser.feed(html)
    parser.close()
    if not parser.articles:
        raise ValueError("Gurutabi returned no valid article cards")
    return list(parser.articles.values())


def fetch(url, timeout):
    """Read a bounded HTTP response. HTTP errors propagate to the CLI."""
    try:
        with urlopen(url, timeout=timeout) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        exc.close()
        raise ValueError(f"HTTP request failed with status {exc.code}") from exc
    if len(data) > MAX_RESPONSE_BYTES:
        raise ValueError("HTTP response exceeds the size limit")
    return data


def read_articles(path):
    if not path.exists():
        return {}
    articles = {}
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise ValueError("data.csv has an unexpected header")
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError(
                    f"data.csv has an invalid row at line {reader.line_num}"
                )
            row["inx"] = int(row["inx"])
            article = Article(**row)
            articles.setdefault(article.inx, article)
    return articles


def atomic_write(path, write, *, binary=False):
    mode = "wb" if binary else "w"
    options = {} if binary else {"encoding": "utf-8", "newline": ""}
    if path.is_symlink():
        raise ValueError(f"refusing to replace symbolic-link output: {path.name}")
    with TemporaryDirectory(dir=path.parent) as temporary:
        temp_path = Path(temporary) / path.name
        with temp_path.open(mode, **options) as output:
            write(output)
        if path.exists():
            temp_path.chmod(S_IMODE(path.stat().st_mode))
        temp_path.replace(path)


def save_articles(path, articles):
    def write(target):
        writer = csv.DictWriter(target, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(asdict(article) for article in articles.values())

    atomic_write(path, write)


def write_feed(path, articles, generated_at):
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    for name, value in (
        ("title", "tabi-bot"),
        ("link", FEED_HOME),
        ("description", "tabi-bot"),
        ("language", "ja"),
    ):
        ET.SubElement(channel, name).text = value
    ET.SubElement(
        channel,
        "{http://www.w3.org/2005/Atom}link",
        href=FEED_HOME + "feed.xml",
        rel="self",
        type="application/rss+xml",
    )
    ET.register_namespace("atom", "http://www.w3.org/2005/Atom")
    for article in articles.values():
        item = ET.SubElement(channel, "item")
        for name, value in (
            ("title", article.label),
            ("link", article.url),
            ("description", article.name),
            ("pubDate", format_datetime(generated_at, usegmt=True)),
        ):
            ET.SubElement(item, name).text = INVALID_XML.sub("\ufffd", value)
        ET.SubElement(item, "guid", isPermaLink="false").text = str(article.inx)

    def write(output):
        ET.ElementTree(root).write(output, encoding="utf-8", xml_declaration=True)

    atomic_write(path, write, binary=True)


def twitter_poster(*, timeout=15.0):
    """Load the optional legacy API client only for explicitly requested posts."""
    credential_names = (
        "TWITTER_ACCESS_TOKEN",
        "TWITTER_ACCESS_TOKEN_SECRET",
        "TWITTER_CONSUMER_KEY",
        "TWITTER_CONSUMER_SECRET",
    )
    credentials = [os.environ.get(name) for name in credential_names]
    if not all(credentials):
        raise ValueError("Twitter posting requires all four TWITTER_* variables")
    try:
        from twitter import OAuth, Twitter, TwitterError
    except ImportError as exc:
        raise ValueError(
            "Twitter posting requires the optional twitter package"
        ) from exc

    auth = OAuth(*credentials)
    client = Twitter(auth=auth)

    def post(label, image):
        params = {"status": label, "_timeout": timeout}
        try:
            if image is not None:
                upload = Twitter(domain="upload.twitter.com", auth=auth)
                media = upload.media.upload(media=image, _timeout=timeout)
                params["media_ids"] = media["media_id_string"]
            client.statuses.update(**params)
        except (TwitterError, OSError, KeyError) as exc:
            raise ValueError(
                "Twitter posting failed; review the account before retrying"
            ) from exc

    return post


def update(output_dir, timeout, *, download=fetch, post=None):
    if not output_dir.is_dir():
        raise ValueError("output directory does not exist")
    data_path = output_dir / "data.csv"
    articles = read_articles(data_path)
    incoming = parse_articles(download(SOURCE_URL, timeout).decode("utf-8", "replace"))
    new_articles = [article for article in incoming if article.inx not in articles]
    if not new_articles:
        write_feed(output_dir / "rss.xml", articles, datetime.now(UTC))
        return
    for article in new_articles:
        image = None
        if article.img_url:
            image = download(article.img_url, timeout)
            if not image:
                raise ValueError(f"article {article.inx} returned an empty image")
            image_dir = output_dir / "img"
            image_dir.mkdir(exist_ok=True)
            atomic_write(
                image_dir / f"{article.inx}.jpg",
                lambda out, payload=image: out.write(payload),
                binary=True,
            )
        if post:
            post(article.label, image)
        articles[article.inx] = article
        # Once posting is requested, persist each confirmed success before
        # another post is attempted, so later failures do not replay it.
        if post:
            save_articles(data_path, articles)
    if not post:
        save_articles(data_path, articles)
    write_feed(output_dir / "rss.xml", articles, datetime.now(UTC))


def positive_timeout(value):
    try:
        timeout = float(value)
    except ValueError:
        timeout = 0
    if not math.isfinite(timeout) or timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be a finite positive number")
    return timeout


def main(argv=None, *, download=fetch):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir", type=Path, default=Path("."), help="existing output directory"
    )
    parser.add_argument(
        "--timeout", type=positive_timeout, default=15.0, help="HTTP timeout in seconds"
    )
    parser.add_argument(
        "--post-twitter",
        action="store_true",
        help="explicitly enable legacy Twitter posting",
    )
    args = parser.parse_args(argv)
    try:
        post = twitter_poster(timeout=args.timeout) if args.post_twitter else None
        update(args.output_dir, args.timeout, download=download, post=post)
    except (HTTPException, OSError, ValueError, csv.Error) as exc:
        print(f"guru_tabi: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
