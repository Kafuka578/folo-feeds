"""Unit tests for scripts/generate_feeds.py and scripts/validate_feeds.py."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import generate_feeds as gf  # noqa: E402
import validate_feeds as vf  # noqa: E402


class TestSignXiaoheiheUrl(unittest.TestCase):
    def test_appends_expected_signature_with_existing_query(self) -> None:
        url = "https://api.xiaoheihe.cn/bbs/app/feeds?pull=1&offset=0&limit=20"
        signed = gf.sign_xiaoheihe_url(url, timestamp=1700000000, nonce="ABCDEF1234567890")
        parsed = urlparse(signed)
        qs = parse_qs(parsed.query)
        self.assertEqual(qs["pull"], ["1"])
        self.assertEqual(qs["_time"], ["1700000000"])
        self.assertEqual(qs["nonce"], ["ABCDEF1234567890"])
        self.assertRegex(qs["hkey"][0], r"^[JKMNPQRTX1234OABCDFG56789H]{5}\d{2}$")
        # Deterministic check matching RSSHub util.ts algorithm
        signed_again = gf.sign_xiaoheihe_url(url, timestamp=1700000000, nonce="ABCDEF1234567890")
        self.assertEqual(signed, signed_again)
        # Path sensitivity: changing path must change hkey
        other = gf.sign_xiaoheihe_url(
            "https://api.xiaoheihe.cn/bbs/app/feeds/news?pull=1&offset=0&limit=20",
            timestamp=1700000000,
            nonce="ABCDEF1234567890",
        )
        self.assertNotEqual(parse_qs(urlparse(other).query)["hkey"][0], qs["hkey"][0])

    def test_handles_url_without_existing_query(self) -> None:
        url = "https://api.xiaoheihe.cn/bbs/app/feeds/news"
        signed = gf.sign_xiaoheihe_url(url, timestamp=1700000123, nonce="0011223344556677")
        self.assertIn("?hkey=", signed)
        qs = parse_qs(urlparse(signed).query)
        self.assertEqual(qs["_time"], ["1700000123"])
        self.assertEqual(qs["nonce"], ["0011223344556677"])


class TestParseXiaoheiheFeeds(unittest.TestCase):
    def test_deduplicates_skips_missing_linkid_and_embeds_media(self) -> None:
        payloads = [
            {
                "status": "ok",
                "result": {
                    "links": [
                        {"title": "banner without id"},
                        {
                            "linkid": 1001,
                            "title": "测试帖子标题",
                            "description": "第一行\n第二行",
                            "create_at": 1700000100,
                            "comment_num": 12,
                            "link_award_num": 34,
                            "user": {"username": "玩家A"},
                            "topics": [{"name": "CS2"}, {"name": "Steam"}],
                            "thumbs": ["https://img.example.com/1.jpg"],
                            "imgs": ["https://img.example.com/1.jpg", "https://img.example.com/2.jpg"],
                        },
                    ]
                },
            },
            {
                "status": "ok",
                "result": {
                    "links": [
                        {
                            "linkid": 1001,
                            "title": "重复帖子",
                            "create_at": 1700000100,
                        },
                        {
                            "linkid": 1002,
                            "title": "",
                            "description": "无标题正文<br/>换行测试",
                            "modify_at": 1700000200,
                        },
                    ]
                },
            },
        ]
        spec = gf.parse_xiaoheihe_feeds(payloads)
        self.assertEqual(spec.slug, "xiaoheihe-bbs")
        self.assertEqual(len(spec.items), 2)
        # Sorted newest first: 1002 (1700000200) before 1001 (1700000100)
        self.assertEqual(spec.items[0].guid, "xiaoheihe-link-1002")
        self.assertEqual(spec.items[0].title, "无标题正文 换行测试")
        self.assertEqual(spec.items[1].guid, "xiaoheihe-link-1001")
        self.assertEqual(spec.items[1].author, "玩家A")
        self.assertEqual(spec.items[1].categories, ["CS2", "Steam"])
        self.assertIn("评论 12 · 推荐 34", spec.items[1].description_html)
        self.assertEqual(spec.items[1].description_html.count("<img "), 2)

    def test_raises_on_failed_status_or_empty_links(self) -> None:
        with self.assertRaises(ValueError):
            gf.parse_xiaoheihe_feeds([{"status": "failed", "msg": "bad signature", "result": {}}])
        with self.assertRaises(ValueError):
            gf.parse_xiaoheihe_feeds([{"status": "ok", "result": {"links": [{"title": "no id"}]}}])


class TestParseNmbxdTimeline(unittest.TestCase):
    def test_maps_forums_parses_china_time_and_uses_latest_reply_pubdate(self) -> None:
        forums = [
            {"id": "1", "forums": [{"id": "4", "showName": "综合版1"}, {"id": "20", "name": "欢乐恶搞"}]}
        ]
        threads = [
            {
                "id": 70000001,
                "fid": 4,
                "now": "2026-12-30(三)09:00:00",
                "title": "无标题",
                "name": "无名氏",
                "user_hash": "AbCd123",
                "ReplyCount": 5,
                "img": "2026-12-30/abc",
                "ext": ".jpg",
                "content": "主串内容<br />第二行",
                "Replies": [
                    {
                        "id": 70000005,
                        "now": "2026-12-30(三)10:30:00",
                        "user_hash": "XyZ9876",
                        "content": "最新回复",
                    }
                ],
            }
        ]
        spec = gf.parse_nmbxd_timeline(forums, threads)
        self.assertEqual(len(spec.items), 1)
        item = spec.items[0]
        self.assertEqual(item.guid, "nmbxd-t-70000001")
        self.assertEqual(item.title, "[综合版1] 主串内容 第二行")
        self.assertEqual(item.author, "AbCd123")
        self.assertEqual(item.categories, ["综合版1"])
        self.assertEqual(item.link, "https://www.nmbxd1.com/t/70000001")
        self.assertEqual(
            item.pub_date.astimezone(timezone.utc),
            datetime(2026, 12, 30, 2, 30, 0, tzinfo=timezone.utc),
        )
        self.assertIn("https://image.nmb.best/image/2026-12-30/abc.jpg", item.description_html)
        self.assertIn("最新回复", item.description_html)

    def test_raises_on_empty_threads_or_bad_timestamp(self) -> None:
        forums = [{"id": "1", "forums": [{"id": "4", "showName": "综合版1"}]}]
        with self.assertRaises(ValueError):
            gf.parse_nmbxd_timeline(forums, [])
        with self.assertRaises(ValueError):
            gf.parse_nmb_time("not-a-timestamp")


class TestParseAweidaoHtml(unittest.TestCase):
    def test_parses_multichunk_rsc_with_literal_newline_before_props(self) -> None:
        props = {
            "initialConfig": {
                "result": {
                    "cdnPathV1": [{"url": "https://image1.aweidao1.com/", "rate": 1}],
                    "forumListV1": [
                        {
                            "id": 1,
                            "forums": [{"id": 134, "name": "综合", "showName": "综合"}],
                        }
                    ],
                }
            },
            "initialPageData": {
                "data": {
                    "result": [
                        {
                            "id": 51417805,
                            "fid": 134,
                            "createAt": "2026-12-30T04:00:00.000Z",
                            "userid": "wJ3PXAj",
                            "name": None,
                            "title": None,
                            "content": "<font>跨年夜去哪玩？</font>",
                            "replyCount": 2,
                            "img": "2026-12-30/pic123",
                            "ext": ".png",
                            "replys": [
                                {
                                    "id": 51417900,
                                    "createAt": "2026-12-30T05:15:00.61859Z",
                                    "now": "2026-12-30(三)13:15:00",
                                    "userid": "abcDEF1",
                                    "content": "在家睡觉",
                                }
                            ],
                        }
                    ]
                }
            },
        }
        t_body = "长文本测试🎉<br/>[s]<br/>SetMenu({a:1})<br/>[/s]"
        t_bytes = t_body.encode("utf-8")
        t_row = f"26:T{len(t_bytes):x},{t_body}"
        t_body2 = "第二条引用内容"
        t_bytes2 = t_body2.encode("utf-8")
        t_row2 = f"27:T{len(t_bytes2):x},{t_body2}"
        props["initialPageData"]["data"]["result"].append(
            {
                "id": 51417999,
                "fid": 134,
                "createAt": "2026-12-30T06:00:00.000Z",
                "userid": "refUser",
                "name": None,
                "title": None,
                "content": "$26",
                "replyCount": 1,
                "img": None,
                "ext": None,
                "replys": [
                    {
                        "id": 51418000,
                        "createAt": "2026-12-30T06:10:00.000Z",
                        "now": "2026-12-30(三)14:10:00",
                        "userid": "rUser2",
                        "content": "$27",
                    }
                ],
            }
        )
        chunk1 = json.dumps('1:"$Sreact.fragment"\n')
        rsc_line = (
            t_row
            + t_row2
            + '11:["$","$L1e",null,'
            + json.dumps(props, ensure_ascii=False)
            + "]"
        )
        chunk2 = json.dumps(rsc_line, ensure_ascii=False)
        html_text = (
            f"<script>self.__next_f.push([1,{chunk1}])</script>"
            f"<script>self.__next_f.push([1,{chunk2}])</script>"
        )

        spec = gf.parse_aweidao_html(html_text)
        self.assertEqual(len(spec.items), 2)
        ref_item = spec.items[0]
        self.assertEqual(ref_item.guid, "aweidao-t-51417999")
        self.assertEqual(ref_item.title, "[综合] 长文本测试🎉")
        self.assertIn("长文本测试🎉", ref_item.description_html)
        self.assertIn("互动菜单", ref_item.description_html)
        self.assertNotIn("SetMenu", ref_item.description_html)
        self.assertIn("第二条引用内容", ref_item.description_html)

        item = spec.items[1]
        self.assertEqual(item.guid, "aweidao-t-51417805")
        self.assertEqual(item.title, "[综合] 跨年夜去哪玩？")
        self.assertEqual(item.author, "wJ3PXAj")
        self.assertEqual(item.categories, ["综合"])
        self.assertEqual(item.pub_date, datetime(2026, 12, 30, 5, 15, 0, 618590, tzinfo=timezone.utc))
        self.assertIn("https://image1.aweidao1.com/image/2026-12-30/pic123.png", item.description_html)
        self.assertIn("在家睡觉", item.description_html)

    def test_raises_when_initial_page_data_missing(self) -> None:
        chunk = json.dumps('1:"no props here"')
        html_text = f"<script>self.__next_f.push([1,{chunk}])</script>"
        with self.assertRaises(ValueError):
            gf.parse_aweidao_html(html_text)


class TestRenderAndValidate(unittest.TestCase):
    def test_render_rss_strips_xml_control_chars_and_validates(self) -> None:
        build_time = datetime(2026, 12, 30, 8, 0, 0, tzinfo=timezone.utc)
        feed = gf.FeedSpec(
            slug="sample",
            title="测试\x00源",
            link="https://example.com",
            description="desc\x0btext",
            items=[
                gf.FeedItem(
                    guid="g-1",
                    title="标题\x1f含控制符",
                    link="https://example.com/1",
                    pub_date=build_time,
                    description_html="<p>正文\x00\x0b\x1f结束</p>",
                    author="作者A",
                    categories=["分类1"],
                )
            ],
        )
        xml_text = gf.render_rss(feed, "https://example.com/sample.xml", build_time)
        root = ET.fromstring(xml_text)
        self.assertEqual(root.findtext("channel/title"), "测试源")
        item = root.find("channel/item")
        assert item is not None
        self.assertEqual(item.findtext("title"), "标题含控制符")
        self.assertEqual(item.findtext("guid"), "g-1")
        self.assertEqual(item.findtext("{http://purl.org/dc/elements/1.1/}creator"), "作者A")
        self.assertEqual(item.findtext("description"), "<p>正文结束</p>")
        atom_link = root.find("channel/{http://www.w3.org/2005/Atom}link")
        assert atom_link is not None
        self.assertEqual(atom_link.attrib["href"], "https://example.com/sample.xml")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sample.xml"
            p.write_text(xml_text, encoding="utf-8")
            summary = vf.validate_rss_file(p, min_items=1)
            self.assertIn("1 items", summary)
            with self.assertRaises(ValueError):
                vf.validate_rss_file(p, min_items=2)

    def test_render_opml_has_all_four_feeds(self) -> None:
        opml_text = gf.render_opml("https://kafuka578.github.io/folo-feeds")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "folo-feeds.opml"
            p.write_text(opml_text, encoding="utf-8")
            summary = vf.validate_opml_file(p, expected_count=4)
            self.assertIn("rsshub://xiaoheihe/news", summary)
            self.assertIn("xiaoheihe-bbs.xml", summary)
            self.assertIn("aweidao-timeline.xml", summary)
            self.assertIn("nmbxd-timeline.xml", summary)


if __name__ == "__main__":
    unittest.main()
