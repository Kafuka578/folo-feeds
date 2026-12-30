#!/usr/bin/env python3
"""Strictly validate generated RSS 2.0 feeds and OPML bundle."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from xml.etree import ElementTree as ET

ATOM_NS = "{http://www.w3.org/2005/Atom}"
EXPECTED_RSS_FILES = (
    "xiaoheihe-bbs.xml",
    "aweidao-timeline.xml",
    "nmbxd-timeline.xml",
)
EXPECTED_OPML_FILE = "folo-feeds.opml"


def validate_rss_file(path: Path, min_items: int = 5) -> str:
    """Validate one RSS 2.0 XML file and return a short summary line."""
    if not path.is_file():
        raise FileNotFoundError(f"Missing RSS file: {path}")

    tree = ET.parse(path)
    root = tree.getroot()
    if root.tag != "rss":
        raise ValueError(f"{path.name}: expected root <rss>, got <{root.tag}>")

    channel = root.find("channel")
    if channel is None:
        raise ValueError(f"{path.name}: missing <channel>")

    channel_title = (channel.findtext("title") or "").strip()
    if not channel_title:
        raise ValueError(f"{path.name}: missing or empty <channel><title>")

    atom_self = channel.find(f"{ATOM_NS}link[@rel='self']")
    if atom_self is None or not (atom_self.attrib.get("href") or "").strip():
        raise ValueError(f"{path.name}: missing <atom:link rel='self' href='...'>")

    items = channel.findall("item")
    if len(items) < min_items:
        raise ValueError(f"{path.name}: expected >= {min_items} items, got {len(items)}")

    required_fields = ("title", "link", "guid", "pubDate", "description")
    for idx, item in enumerate(items):
        for field in required_fields:
            text = (item.findtext(field) or "").strip()
            if not text:
                raise ValueError(f"{path.name}: item #{idx} missing or empty <{field}>")

    newest_title = (items[0].findtext("title") or "").strip()
    return f"OK {path.name}: {len(items)} items | newest={newest_title[:60]}"


def validate_opml_file(path: Path, expected_count: int = 4) -> str:
    """Validate OPML 2.0 bundle contains the expected number of RSS outlines."""
    if not path.is_file():
        raise FileNotFoundError(f"Missing OPML file: {path}")

    tree = ET.parse(path)
    root = tree.getroot()
    if root.tag != "opml":
        raise ValueError(f"{path.name}: expected root <opml>, got <{root.tag}>")

    rss_outlines = [
        el for el in root.findall(".//outline") if (el.attrib.get("xmlUrl") or "").strip()
    ]
    if len(rss_outlines) != expected_count:
        raise ValueError(
            f"{path.name}: expected {expected_count} outlines with xmlUrl, got {len(rss_outlines)}"
        )

    urls = [el.attrib["xmlUrl"] for el in rss_outlines]
    return f"OK {path.name}: {len(rss_outlines)} feeds | {', '.join(urls)}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate generated RSS XML and OPML files.")
    parser.add_argument("directory", help="Directory containing generated XML/OPML files")
    parser.add_argument(
        "--prefix",
        default="",
        help="Optional filename prefix (e.g. 'check_' when validating downloaded files)",
    )
    parser.add_argument(
        "--min-items",
        type=int,
        default=5,
        help="Minimum required items per RSS feed (default: 5)",
    )
    args = parser.parse_args(argv)

    target_dir = Path(args.directory)
    summaries: list[str] = []
    for name in EXPECTED_RSS_FILES:
        summaries.append(validate_rss_file(target_dir / f"{args.prefix}{name}", args.min_items))
    summaries.append(validate_opml_file(target_dir / f"{args.prefix}{EXPECTED_OPML_FILE}"))

    for line in summaries:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
