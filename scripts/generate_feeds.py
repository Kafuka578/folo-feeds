#!/usr/bin/env python3
"""Fetch public feeds from Xiaoheihe BBS, Aweidao, and NMBXD and render RSS 2.0 + OPML."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import gzip
import hashlib
import html
import json
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

DEFAULT_BASE_URL = "https://kafuka578.github.io/folo-feeds"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

XIAOHEIHE_DICT = "JKMNPQRTX1234OABCDFG56789H"
XIAOHEIHE_BASE_QUERY = (
    "os_type=web&app=heybox&client_type=mobile&version=999.0.3"
    "&x_client_type=web&x_os_type=Mac&x_app=heybox&heybox_id=-1"
)
XIAOHEIHE_HOME_URL = "https://www.xiaoheihe.cn/app/bbs/home"
XIAOHEIHE_NEWS_RSSHUB_URL = "rsshub://xiaoheihe/news"

NMBXD_FORUM_LIST_URL = "https://api.nmb.best/Api/getForumList"
NMBXD_TIMELINE_API_URL = "https://api.nmb.best/Api/timeline?id=1&page=1"
NMBXD_TIMELINE_URL = "https://www.nmbxd1.com/Forum/timeline/id/1"
NMBXD_IMAGE_BASE = "https://image.nmb.best/image/"

AWEIDAO_TIMELINE_URL = "https://aweidao1.com/f/%E6%97%B6%E9%97%B4%E7%BA%BF"

CHINA_TZ = timezone(timedelta(hours=8))
XML_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
HTML_BREAK_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
HTML_TAG_RE = re.compile(r"<[^>]+>")
MULTISPACE_RE = re.compile(r"\s+")
NMB_TIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\([^)]+\)(\d{2}:\d{2}:\d{2})$")
NEXT_F_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')
FLIGHT_T_HEADER_RE = re.compile(rb"([0-9a-f]+):T([0-9a-f]+),")
RSC_REF_RE = re.compile(r"^\$([0-9a-f]+)$")
AWEIDAO_SCRIPT_BLOCK_RE = re.compile(r"\[s\].*?\[/s\]", re.DOTALL | re.IGNORECASE)

ATOM_NS = "http://www.w3.org/2005/Atom"
DC_NS = "http://purl.org/dc/elements/1.1/"
ET.register_namespace("atom", ATOM_NS)
ET.register_namespace("dc", DC_NS)


@dataclass(frozen=True)
class FeedItem:
    guid: str
    title: str
    link: str
    pub_date: datetime
    description_html: str
    author: str = ""
    categories: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FeedSpec:
    slug: str
    title: str
    link: str
    description: str
    items: list[FeedItem]


def strip_xml_control_chars(text: str) -> str:
    """Remove characters disallowed in XML 1.0."""
    return XML_CONTROL_CHAR_RE.sub("", text)


def html_to_plain_snippet(raw_html: str, max_len: int = 48) -> str:
    """Convert an HTML fragment into a single-line plain-text snippet."""
    text = HTML_BREAK_RE.sub(" ", raw_html)
    text = HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    text = strip_xml_control_chars(text)
    text = MULTISPACE_RE.sub(" ", text).strip()
    if len(text) > max_len:
        return text[:max_len].rstrip() + "…"
    return text


def http_get_text(url: str, timeout: int = 20) -> str:
    """Fetch a UTF-8 text response, transparently decompressing gzip."""
    req = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/json,application/xhtml+xml,*/*;q=0.8",
            "Accept-Encoding": "gzip",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        encoding = (resp.headers.get("Content-Encoding") or "").lower()
        if "gzip" in encoding:
            raw = gzip.decompress(raw)
        charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")


def _hb_convert_byte(v: int) -> int:
    return (0xFF & ((v << 1) ^ 0x1B)) if (v & 0x80) else (v << 1)


def _hb_c3(v: int) -> int:
    return _hb_convert_byte(v) ^ v


def _hb_c2(v: int) -> int:
    return _hb_c3(_hb_convert_byte(v))


def _hb_c1(v: int) -> int:
    return _hb_c2(_hb_c3(_hb_convert_byte(v)))


def _hb_c0(v: int) -> int:
    return _hb_c1(v) ^ _hb_c2(v) ^ _hb_c3(v)


def _hb_checksum(data: list[int]) -> int:
    if len(data) != 4:
        raise ValueError(f"Expected 4 code points for Xiaoheihe checksum, got {len(data)}")
    return (
        (_hb_c0(data[0]) ^ _hb_c1(data[1]) ^ _hb_c2(data[2]) ^ _hb_c3(data[3]))
        + (_hb_c3(data[0]) ^ _hb_c0(data[1]) ^ _hb_c1(data[2]) ^ _hb_c2(data[3]))
        + (_hb_c2(data[0]) ^ _hb_c3(data[1]) ^ _hb_c0(data[2]) ^ _hb_c1(data[3]))
        + (_hb_c1(data[0]) ^ _hb_c2(data[1]) ^ _hb_c3(data[2]) ^ _hb_c0(data[3]))
    ) % 100


def sign_xiaoheihe_url(
    url: str,
    timestamp: int | None = None,
    nonce: str | None = None,
) -> str:
    """Append Xiaoheihe hkey/_time/nonce query parameters (ported from RSSHub util.ts)."""
    ts_val = int(time.time()) if timestamp is None else timestamp
    nonce_val = (
        hashlib.md5(f"{ts_val}-{time.time_ns()}".encode("utf-8")).hexdigest().upper()
        if nonce is None
        else nonce
    )

    parsed = urlparse(url)
    normalized_path = "/" + "/".join(p for p in parsed.path.split("/") if p) + "/"
    nonce_digits = "".join(ch for ch in (nonce_val + XIAOHEIHE_DICT) if ch.isdigit())
    nonce_hash = hashlib.md5(nonce_digits.encode("utf-8")).hexdigest().lower()

    digest = hashlib.md5(f"{ts_val + 1}{normalized_path}{nonce_hash}".encode("utf-8")).hexdigest()
    rnd = "".join(ch for ch in digest if ch.isdigit())[:9].ljust(9, "0")

    c = int(rnd)
    chars: list[str] = []
    for _ in range(5):
        chars.append(XIAOHEIHE_DICT[c % len(XIAOHEIHE_DICT)])
        c //= len(XIAOHEIHE_DICT)
    key = "".join(chars)

    suffix = f"{_hb_checksum([ord(ch) for ch in key[-4:]]):02d}"
    params = parse_qsl(parsed.query, keep_blank_values=True)
    params.extend(
        [
            ("hkey", f"{key}{suffix}"),
            ("_time", str(ts_val)),
            ("nonce", nonce_val),
        ]
    )
    return urlunparse(parsed._replace(query=urlencode(params)))


def _extract_image_urls(raw_images: Any) -> list[str]:
    urls: list[str] = []
    if not isinstance(raw_images, list):
        return urls
    for entry in raw_images:
        candidate = ""
        if isinstance(entry, str):
            candidate = entry.strip()
        elif isinstance(entry, dict) and isinstance(entry.get("url"), str):
            candidate = entry["url"].strip()
        if candidate.startswith(("http://", "https://")) and candidate not in urls:
            urls.append(candidate)
    return urls


def parse_xiaoheihe_feeds(payloads: list[dict[str, Any]]) -> FeedSpec:
    """Parse one or more Xiaoheihe /bbs/app/feeds JSON responses into a FeedSpec."""
    if not payloads:
        raise ValueError("Xiaoheihe payloads list must not be empty")

    seen_ids: set[str] = set()
    items: list[FeedItem] = []

    for idx, payload in enumerate(payloads):
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            msg = payload.get("msg") if isinstance(payload, dict) else repr(payload)
            raise ValueError(f"Xiaoheihe payload #{idx} returned non-ok status: {msg}")
        result = payload.get("result")
        links = result.get("links") if isinstance(result, dict) else None
        if not isinstance(links, list):
            raise ValueError(f"Xiaoheihe payload #{idx} is missing result.links list")

        for raw in links:
            if not isinstance(raw, dict):
                continue
            linkid = raw.get("linkid")
            if not linkid:
                continue
            linkid_str = str(linkid)
            if linkid_str in seen_ids:
                continue
            seen_ids.add(linkid_str)

            raw_ts = raw.get("create_at") or raw.get("modify_at")
            if raw_ts is None:
                raise ValueError(f"Xiaoheihe link {linkid_str} is missing create_at and modify_at")
            pub_date = datetime.fromtimestamp(int(raw_ts), tz=timezone.utc)

            raw_desc = str(raw.get("description") or "").strip()
            raw_title = str(raw.get("title") or "").strip()
            title = raw_title or html_to_plain_snippet(raw_desc) or f"小黑盒帖子 {linkid_str}"

            user_obj = raw.get("user")
            author = (
                str(user_obj.get("username") or "").strip()
                if isinstance(user_obj, dict)
                else ""
            )

            topics_raw = raw.get("topics")
            categories = [
                str(t["name"]).strip()
                for t in (topics_raw if isinstance(topics_raw, list) else [])
                if isinstance(t, dict) and str(t.get("name") or "").strip()
            ]

            parts: list[str] = []
            if raw_desc:
                escaped_desc = html.escape(strip_xml_control_chars(raw_desc)).replace("\n", "<br/>")
                parts.append(f"<p>{escaped_desc}</p>")

            meta_bits: list[str] = []
            if categories:
                meta_bits.append(f"话题：{html.escape(' / '.join(categories))}")
            if raw.get("comment_num") is not None:
                meta_bits.append(f"评论 {raw['comment_num']}")
            if raw.get("link_award_num") is not None:
                meta_bits.append(f"推荐 {raw['link_award_num']}")
            if meta_bits:
                parts.append(f"<p><small>{' · '.join(meta_bits)}</small></p>")

            img_urls = _extract_image_urls(raw.get("thumbs"))
            if not img_urls:
                img_urls = _extract_image_urls(raw.get("imgs"))
            else:
                for u in _extract_image_urls(raw.get("imgs")):
                    if u not in img_urls:
                        img_urls.append(u)
            for img_url in img_urls[:9]:
                parts.append(f'<p><img src="{html.escape(img_url, quote=True)}"/></p>')

            description_html = "\n".join(parts) or f"<p>{html.escape(title)}</p>"

            items.append(
                FeedItem(
                    guid=f"xiaoheihe-link-{linkid_str}",
                    title=strip_xml_control_chars(title),
                    link=f"https://www.xiaoheihe.cn/app/bbs/link/{linkid_str}",
                    pub_date=pub_date,
                    description_html=description_html,
                    author=strip_xml_control_chars(author),
                    categories=[strip_xml_control_chars(c) for c in categories],
                )
            )

    if not items:
        raise ValueError("Xiaoheihe feed produced 0 valid items")

    items.sort(key=lambda item: item.pub_date, reverse=True)
    return FeedSpec(
        slug="xiaoheihe-bbs",
        title="小黑盒 · 社区首页",
        link=XIAOHEIHE_HOME_URL,
        description="小黑盒社区首页推荐帖（由 GitHub Actions 定时抓取生成）",
        items=items,
    )


def fetch_xiaoheihe_bbs() -> FeedSpec:
    """Fetch two recommendation pages from Xiaoheihe BBS home API."""
    endpoints = [
        f"https://api.xiaoheihe.cn/bbs/app/feeds?{XIAOHEIHE_BASE_QUERY}&pull=1&offset=0&limit=20",
        f"https://api.xiaoheihe.cn/bbs/app/feeds?{XIAOHEIHE_BASE_QUERY}&pull=0&offset=10&limit=20",
    ]
    payloads = [json.loads(http_get_text(sign_xiaoheihe_url(ep))) for ep in endpoints]
    return parse_xiaoheihe_feeds(payloads)


def parse_nmb_time(now_str: str) -> datetime:
    """Parse NMBXD timestamp like '2026-12-30(三)09:41:59' as Asia/Shanghai."""
    match = NMB_TIME_RE.match(now_str.strip())
    if not match:
        raise ValueError(f"Unrecognized NMBXD timestamp format: {now_str!r}")
    date_part, time_part = match.groups()
    return datetime.strptime(f"{date_part} {time_part}", "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=CHINA_TZ
    )


def _clean_forum_name(raw_name: str) -> str:
    return strip_xml_control_chars(
        MULTISPACE_RE.sub(" ", html.unescape(HTML_TAG_RE.sub("", raw_name))).strip()
    )


def _build_forum_map(forum_groups: Any, source_name: str) -> dict[str, str]:
    if not isinstance(forum_groups, list) or not forum_groups:
        raise ValueError(f"{source_name} forum groups must be a non-empty list")
    fid_map: dict[str, str] = {}
    for group in forum_groups:
        if not isinstance(group, dict):
            continue
        forums = group.get("forums")
        if not isinstance(forums, list):
            continue
        for forum in forums:
            if not isinstance(forum, dict) or forum.get("id") is None:
                continue
            raw_label = str(forum.get("showName") or forum.get("name") or "").strip()
            if raw_label:
                fid_map[str(forum["id"])] = _clean_forum_name(raw_label)
    if not fid_map:
        raise ValueError(f"{source_name} forum groups yielded no forum mappings")
    return fid_map


def _render_reply_preview_html(
    replies: list[dict[str, Any]],
    image_base: str,
    user_field: str,
    time_field: str,
) -> str:
    if not replies:
        return ""
    blocks: list[str] = ["<hr/><p><strong>最近回复</strong></p><blockquote>"]
    for reply in replies[-5:]:
        rid = reply.get("id")
        ruser = html.escape(strip_xml_control_chars(str(reply.get(user_field) or "")))
        rtime = html.escape(strip_xml_control_chars(str(reply.get(time_field) or "")))
        rcontent = strip_xml_control_chars(str(reply.get("content") or ""))
        img = str(reply.get("img") or "").strip()
        ext = str(reply.get("ext") or "").strip()
        line = f"<p><small>No.{html.escape(str(rid))} · {ruser} · {rtime}</small><br/>{rcontent}"
        if img:
            img_url = f"{image_base}{img}{ext}"
            line += f'<br/><img src="{html.escape(img_url, quote=True)}"/>'
        line += "</p>"
        blocks.append(line)
    blocks.append("</blockquote>")
    return "\n".join(blocks)


def parse_nmbxd_timeline(
    forum_groups: list[dict[str, Any]],
    threads: list[dict[str, Any]],
) -> FeedSpec:
    """Parse NMBXD getForumList + timeline API responses into a FeedSpec."""
    fid_map = _build_forum_map(forum_groups, "NMBXD")
    if not isinstance(threads, list) or not threads:
        raise ValueError("NMBXD timeline threads must be a non-empty list")

    items: list[FeedItem] = []
    for thread in threads:
        if not isinstance(thread, dict):
            continue
        tid = thread.get("id")
        now_str = thread.get("now")
        if tid is None or not now_str:
            raise ValueError(f"NMBXD thread missing required id or now: {thread!r}")

        tid_str = str(tid)
        fid_str = str(thread.get("fid") if thread.get("fid") is not None else "")
        forum_name = fid_map.get(fid_str, f"板块{fid_str}")

        replies = [r for r in (thread.get("Replies") or []) if isinstance(r, dict)]
        timestamps = [parse_nmb_time(str(now_str))]
        for reply in replies:
            if reply.get("now"):
                timestamps.append(parse_nmb_time(str(reply["now"])))
        pub_date = max(timestamps)

        raw_content = strip_xml_control_chars(str(thread.get("content") or ""))
        raw_title = str(thread.get("title") or "").strip()
        if raw_title and raw_title != "无标题":
            base_title = strip_xml_control_chars(raw_title)
        else:
            base_title = html_to_plain_snippet(raw_content) or f"No.{tid_str}"
        title = f"[{forum_name}] {base_title}"

        user_hash = str(thread.get("user_hash") or "").strip()
        name = str(thread.get("name") or "").strip()
        if name and name != "无名氏":
            author = f"{name} ({user_hash})" if user_hash else name
        else:
            author = user_hash

        reply_count = thread.get("ReplyCount")
        meta = f"No.{tid_str} · {html.escape(forum_name)}"
        if reply_count is not None:
            meta += f" · 回复 {reply_count}"
        if user_hash:
            meta += f" · 饼干 {html.escape(user_hash)}"

        parts = [f"<p><small>{meta}</small></p>"]
        if raw_content:
            parts.append(f"<div>{raw_content}</div>")

        img = str(thread.get("img") or "").strip()
        ext = str(thread.get("ext") or "").strip()
        if img:
            img_url = f"{NMBXD_IMAGE_BASE}{img}{ext}"
            parts.append(f'<p><img src="{html.escape(img_url, quote=True)}"/></p>')

        reply_html = _render_reply_preview_html(replies, NMBXD_IMAGE_BASE, "user_hash", "now")
        if reply_html:
            parts.append(reply_html)

        items.append(
            FeedItem(
                guid=f"nmbxd-t-{tid_str}",
                title=title,
                link=f"https://www.nmbxd1.com/t/{tid_str}",
                pub_date=pub_date,
                description_html="\n".join(parts),
                author=strip_xml_control_chars(author),
                categories=[forum_name],
            )
        )

    if not items:
        raise ValueError("NMBXD timeline produced 0 valid items")

    items.sort(key=lambda item: item.pub_date, reverse=True)
    return FeedSpec(
        slug="nmbxd-timeline",
        title="X岛揭示板 · 综合线",
        link=NMBXD_TIMELINE_URL,
        description="X岛揭示板综合线（由 GitHub Actions 定时抓取生成）",
        items=items,
    )


def fetch_nmbxd_timeline() -> FeedSpec:
    """Fetch forum list and timeline page 1 from NMBXD API."""
    forum_groups = json.loads(http_get_text(NMBXD_FORUM_LIST_URL))
    threads = json.loads(http_get_text(NMBXD_TIMELINE_API_URL))
    return parse_nmbxd_timeline(forum_groups, threads)


def _parse_iso_utc(value: str) -> datetime:
    normalized = value.strip().replace("Z", "+00:00")
    normalized = re.sub(
        r"\.(\d+)(?=(?:[+-]\d{2}:\d{2})?$)",
        lambda m: "." + m.group(1)[:6].ljust(6, "0"),
        normalized,
    )
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_rsc_text_refs(decoded_rsc: str) -> dict[str, str]:
    """Parse Next.js Flight '<id>:T<hex_byte_len>,<utf8_bytes>' text rows."""
    raw = decoded_rsc.encode("utf-8")
    refs: dict[str, str] = {}
    pos = 0
    while pos < len(raw):
        match = FLIGHT_T_HEADER_RE.search(raw, pos)
        if not match:
            break
        byte_len = int(match.group(2), 16)
        start = match.end()
        end = start + byte_len
        if end > len(raw):
            pos = start
            continue
        prev = raw[match.start() - 1 : match.start()] if match.start() > 0 else b"\n"
        if match.start() == pos or prev in (b"\n", b"]", b"}", b'"'):
            refs[match.group(1).decode("ascii")] = raw[start:end].decode("utf-8", errors="replace")
            pos = end
        else:
            pos = start
    return refs


def _resolve_rsc_refs(obj: Any, text_refs: dict[str, str]) -> Any:
    """Recursively replace Next.js Flight '$<hex_id>' string references."""
    if isinstance(obj, str):
        match = RSC_REF_RE.match(obj)
        if match:
            ref_id = match.group(1)
            if ref_id not in text_refs:
                raise ValueError(f"Unresolved Aweidao RSC text reference: {obj}")
            return text_refs[ref_id]
        return obj
    if isinstance(obj, list):
        return [_resolve_rsc_refs(item, text_refs) for item in obj]
    if isinstance(obj, dict):
        return {key: _resolve_rsc_refs(val, text_refs) for key, val in obj.items()}
    return obj


def _sanitize_aweidao_content(raw: str) -> str:
    """Remove giant inline [s]...[/s] menu scripts while preserving readable text."""
    return AWEIDAO_SCRIPT_BLOCK_RE.sub(
        "<em>[互动菜单代码，请点开原串操作]</em>",
        strip_xml_control_chars(raw),
    )


def extract_aweidao_rsc_props(html_text: str) -> dict[str, Any]:
    """Extract the Next.js RSC props object containing initialConfig and initialPageData."""
    raw_chunks = NEXT_F_PUSH_RE.findall(html_text)
    if not raw_chunks:
        raise ValueError("Aweidao HTML contains no self.__next_f.push chunks")

    decoded = "".join(json.loads(f'"{chunk}"') for chunk in raw_chunks)
    page_data_idx = decoded.find('"initialPageData":')
    if page_data_idx == -1:
        raise ValueError("Aweidao RSC payload is missing initialPageData")

    config_idx = decoded.rfind('"initialConfig":', 0, page_data_idx)
    if config_idx == -1:
        raise ValueError("Aweidao RSC payload is missing initialConfig before initialPageData")

    obj_start = decoded.rfind("{", 0, config_idx)
    if obj_start == -1:
        raise ValueError("Could not locate opening brace for Aweidao RSC props object")

    props, _ = json.JSONDecoder().raw_decode(decoded, obj_start)
    if not isinstance(props, dict):
        raise ValueError("Decoded Aweidao RSC props is not a JSON object")

    initial_config = props.get("initialConfig")
    initial_page_data = props.get("initialPageData")
    if (
        not isinstance(initial_config, dict)
        or not isinstance(initial_config.get("result"), dict)
        or not isinstance(initial_config["result"].get("forumListV1"), list)
    ):
        raise ValueError("Aweidao RSC props missing initialConfig.result.forumListV1")
    if (
        not isinstance(initial_page_data, dict)
        or not isinstance(initial_page_data.get("data"), dict)
        or not isinstance(initial_page_data["data"].get("result"), list)
    ):
        raise ValueError("Aweidao RSC props missing initialPageData.data.result")

    text_refs = _parse_rsc_text_refs(decoded[:obj_start])
    props["initialPageData"] = _resolve_rsc_refs(initial_page_data, text_refs)
    return props


def parse_aweidao_html(html_text: str) -> FeedSpec:
    """Parse Aweidao SSR timeline HTML into a FeedSpec."""
    props = extract_aweidao_rsc_props(html_text)
    config_result = props["initialConfig"]["result"]
    fid_map = _build_forum_map(config_result["forumListV1"], "Aweidao")

    cdn_list = config_result.get("cdnPathV1")
    if not isinstance(cdn_list, list) or not cdn_list or not isinstance(cdn_list[0], dict):
        raise ValueError("Aweidao initialConfig.result.cdnPathV1 is missing or empty")
    cdn_root = str(cdn_list[0].get("url") or "").strip()
    if not cdn_root.startswith(("http://", "https://")):
        raise ValueError(f"Invalid Aweidao cdnPathV1 url: {cdn_root!r}")
    image_base = cdn_root.rstrip("/") + "/image/"

    threads = props["initialPageData"]["data"]["result"]
    if not threads:
        raise ValueError("Aweidao timeline threads list is empty")

    items: list[FeedItem] = []
    for thread in threads:
        if not isinstance(thread, dict):
            continue
        tid = thread.get("id")
        create_at = thread.get("createAt")
        if tid is None or not create_at:
            raise ValueError(f"Aweidao thread missing required id or createAt: {thread!r}")

        tid_str = str(tid)
        fid_str = str(thread.get("fid") if thread.get("fid") is not None else "")
        forum_name = fid_map.get(fid_str, f"板块{fid_str}")

        replies = [r for r in (thread.get("replys") or []) if isinstance(r, dict)]
        timestamps = [_parse_iso_utc(str(create_at))]
        for reply in replies:
            if reply.get("createAt"):
                timestamps.append(_parse_iso_utc(str(reply["createAt"])))
        pub_date = max(timestamps)

        raw_content_unfiltered = strip_xml_control_chars(str(thread.get("content") or ""))
        snippet_source = AWEIDAO_SCRIPT_BLOCK_RE.sub("", raw_content_unfiltered)
        raw_content = _sanitize_aweidao_content(raw_content_unfiltered)
        raw_title = str(thread.get("title") or "").strip()
        if raw_title and raw_title != "无标题":
            base_title = strip_xml_control_chars(raw_title)
        else:
            base_title = html_to_plain_snippet(snippet_source) or f"No.{tid_str}"
        title = f"[{forum_name}] {base_title}"

        userid = str(thread.get("userid") or "").strip()
        name = str(thread.get("name") or "").strip()
        if name and name != "无名氏":
            author = f"{name} ({userid})" if userid else name
        else:
            author = userid

        reply_count = thread.get("replyCount")
        meta = f"No.{tid_str} · {html.escape(forum_name)}"
        if reply_count is not None:
            meta += f" · 回复 {reply_count}"
        if userid:
            meta += f" · 饼干 {html.escape(userid)}"

        parts = [f"<p><small>{meta}</small></p>"]
        if raw_content:
            parts.append(f"<div>{raw_content}</div>")

        img = str(thread.get("img") or "").strip()
        ext = str(thread.get("ext") or "").strip()
        if img:
            img_url = f"{image_base}{img}{ext}"
            parts.append(f'<p><img src="{html.escape(img_url, quote=True)}"/></p>')

        reply_html = _render_reply_preview_html(replies, image_base, "userid", "now")
        if reply_html:
            parts.append(reply_html)

        items.append(
            FeedItem(
                guid=f"aweidao-t-{tid_str}",
                title=title,
                link=f"https://aweidao1.com/t/{tid_str}",
                pub_date=pub_date,
                description_html="\n".join(parts),
                author=strip_xml_control_chars(author),
                categories=[forum_name],
            )
        )

    if not items:
        raise ValueError("Aweidao timeline produced 0 valid items")

    items.sort(key=lambda item: item.pub_date, reverse=True)
    return FeedSpec(
        slug="aweidao-timeline",
        title="阿苇岛 · 时间线",
        link=AWEIDAO_TIMELINE_URL,
        description="阿苇岛匿名版时间线（由 GitHub Actions 定时抓取生成）",
        items=items,
    )


def fetch_aweidao_timeline() -> FeedSpec:
    """Fetch Aweidao timeline SSR page."""
    html_text = http_get_text(AWEIDAO_TIMELINE_URL)
    return parse_aweidao_html(html_text)


def render_rss(feed: FeedSpec, self_url: str, build_time: datetime) -> str:
    """Render a FeedSpec as a standards-compliant UTF-8 RSS 2.0 XML document."""
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")

    ET.SubElement(channel, "title").text = strip_xml_control_chars(feed.title)
    ET.SubElement(channel, "link").text = feed.link
    ET.SubElement(channel, "description").text = strip_xml_control_chars(feed.description)
    ET.SubElement(channel, "language").text = "zh-CN"
    ET.SubElement(channel, "lastBuildDate").text = format_datetime(build_time.astimezone(timezone.utc))
    ET.SubElement(
        channel,
        f"{{{ATOM_NS}}}link",
        {"href": self_url, "rel": "self", "type": "application/rss+xml"},
    )

    for item in feed.items:
        el = ET.SubElement(channel, "item")
        ET.SubElement(el, "title").text = strip_xml_control_chars(item.title)
        ET.SubElement(el, "link").text = item.link
        ET.SubElement(el, "guid", {"isPermaLink": "false"}).text = item.guid
        ET.SubElement(el, "pubDate").text = format_datetime(item.pub_date.astimezone(timezone.utc))
        if item.author:
            ET.SubElement(el, f"{{{DC_NS}}}creator").text = strip_xml_control_chars(item.author)
        for cat in item.categories:
            ET.SubElement(el, "category").text = strip_xml_control_chars(cat)
        ET.SubElement(el, "description").text = strip_xml_control_chars(item.description_html)

    ET.indent(rss, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="unicode") + "\n"


def render_opml(base_url: str) -> str:
    """Render an OPML 2.0 subscription bundle containing all 4 feeds."""
    base = base_url.rstrip("/")
    opml = ET.Element("opml", {"version": "2.0"})
    head = ET.SubElement(opml, "head")
    ET.SubElement(head, "title").text = "Folo Custom Feeds (小黑盒 / 阿苇岛 / X岛)"
    body = ET.SubElement(opml, "body")
    folder = ET.SubElement(body, "outline", {"text": "社区聚合", "title": "社区聚合"})

    entries = [
        ("小黑盒 · 社区首页", f"{base}/xiaoheihe-bbs.xml", XIAOHEIHE_HOME_URL),
        ("小黑盒 · 游戏新闻", XIAOHEIHE_NEWS_RSSHUB_URL, XIAOHEIHE_HOME_URL),
        ("阿苇岛 · 时间线", f"{base}/aweidao-timeline.xml", AWEIDAO_TIMELINE_URL),
        ("X岛揭示板 · 综合线", f"{base}/nmbxd-timeline.xml", NMBXD_TIMELINE_URL),
    ]
    for title, xml_url, html_url in entries:
        ET.SubElement(
            folder,
            "outline",
            {
                "type": "rss",
                "text": title,
                "title": title,
                "xmlUrl": xml_url,
                "htmlUrl": html_url,
            },
        )

    ET.indent(opml, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(opml, encoding="unicode") + "\n"


def render_index_html(feeds: list[FeedSpec], base_url: str, build_time: datetime) -> str:
    """Render a minimal static index page listing all feed URLs and OPML bundle."""
    base = base_url.rstrip("/")
    built_str = build_time.astimezone(CHINA_TZ).strftime("%Y-%m-%d %H:%M:%S +08:00")
    rows: list[str] = []
    for feed in feeds:
        xml_url = f"{base}/{feed.slug}.xml"
        rows.append(
            f"<li><strong>{html.escape(feed.title)}</strong> ({len(feed.items)} items) — "
            f'<a href="{html.escape(feed.slug + ".xml", quote=True)}">{html.escape(xml_url)}</a></li>'
        )
    rows.append(
        "<li><strong>小黑盒 · 游戏新闻</strong> (Folo 内置 RSSHub) — "
        f"<code>{html.escape(XIAOHEIHE_NEWS_RSSHUB_URL)}</code></li>"
    )
    items_html = "\n    ".join(rows)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <title>Folo Custom Feeds</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; max-width: 780px; margin: 40px auto; padding: 0 16px; line-height: 1.6; }}
    code {{ background: #f2f4f7; padding: 2px 6px; border-radius: 4px; }}
    li {{ margin: 8px 0; }}
  </style>
</head>
<body>
  <h1>Folo Custom Feeds</h1>
  <p>最近更新：{html.escape(built_str)}</p>
  <p><a href="folo-feeds.opml">下载 OPML 订阅包 (folo-feeds.opml)</a></p>
  <ul>
    {items_html}
  </ul>
</body>
</html>
"""


def build_all(output_dir: Path, base_url: str) -> list[FeedSpec]:
    """Fetch all three sources and write RSS XML, OPML, index.html, and .nojekyll."""
    base = base_url.rstrip("/")
    build_time = datetime.now(timezone.utc)
    feeds = [
        fetch_xiaoheihe_bbs(),
        fetch_aweidao_timeline(),
        fetch_nmbxd_timeline(),
    ]

    output_dir.mkdir(parents=True, exist_ok=True)
    for feed in feeds:
        xml_text = render_rss(feed, f"{base}/{feed.slug}.xml", build_time)
        (output_dir / f"{feed.slug}.xml").write_text(xml_text, encoding="utf-8")

    opml_text = render_opml(base)
    (output_dir / "folo-feeds.opml").write_text(opml_text, encoding="utf-8")
    (output_dir / "index.html").write_text(
        render_index_html(feeds, base, build_time), encoding="utf-8"
    )
    (output_dir / ".nojekyll").write_text("", encoding="utf-8")
    return feeds


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate RSS 2.0 feeds and OPML for Folo.")
    parser.add_argument("--output", default="dist", help="Output directory (default: dist)")
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Public Pages base URL (default: {DEFAULT_BASE_URL})",
    )
    args = parser.parse_args(argv)

    feeds = build_all(Path(args.output), args.base_url)
    for feed in feeds:
        print(f"Generated {feed.slug}.xml ({len(feed.items)} items)")
    print("Generated folo-feeds.opml and index.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
