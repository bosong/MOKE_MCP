"""client.py 单元测试:URL 解析 / slice manifest / cookie 状态 / 缓存回退。"""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import client  # noqa: E402


class TestParseUrl(unittest.TestCase):
    def test_full_url_with_target(self):
        self.assertEqual(
            client.parse_url_or_short(
                "https://app.mockplus.cn/app/yd2hUtESwQ5/develop/design/ltRDYTciO6"),
            ("yd2hUtESwQ5", "ltRDYTciO6"))

    def test_design_url_no_target(self):
        """`/app/{APP}/design` 尾段是路径,不应误判为 target(回归:曾返回 'design')。"""
        self.assertEqual(
            client.parse_url_or_short("https://app.mockplus.cn/app/yd2hUtESwQ5/design"),
            ("yd2hUtESwQ5", None))

    def test_develop_path_no_target(self):
        self.assertEqual(
            client.parse_url_or_short("https://app.mockplus.cn/app/yd2hUtESwQ5/develop/design"),
            ("yd2hUtESwQ5", None))

    def test_short_form(self):
        self.assertEqual(client.parse_url_or_short("app1:page1"), ("app1", "page1"))
        self.assertEqual(client.parse_url_or_short("app1:"), ("app1", None))
        self.assertEqual(client.parse_url_or_short("app1"), ("app1", None))

    def test_bad_url(self):
        with self.assertRaises(ValueError):
            client.parse_url_or_short("https://example.com/x/y")


class TestSliceManifest(unittest.TestCase):
    def test_url_hash(self):
        u = "https://img02.mockplus.cn/idoc/sketch/wbyrvwvvlh/icon.png"
        self.assertEqual(client.url_hash(u), "wbyrvwvvlh")
        self.assertIsNone(client.url_hash(None))

    def test_url_hash_figma(self):
        u = "https://img02hw.mockplus.cn/idoc/figma/b6cb63f59b84b6abf481dc763675530b/fgapoykfxf.png"
        self.assertEqual(client.url_hash(u), "b6cb63f59b84b6abf481dc763675530b")

    def test_extract_slices_figma(self):
        data = {"layers": {"children": [
            {"basic": {"name": "f", "sourceID": "src-f"},
             "slice": {"svgURL": "",
                       "bitmapURL": "https://img02.mockplus.cn/idoc/figma/fh01/fgapoykfxf.png"}},
        ]}}
        self.assertEqual([s["hash"] for s in client.extract_slices(data)], ["fh01"])

    def test_bitmap_str(self):
        self.assertEqual(
            client._slice_bitmap_url({"bitmapURL": "https://img02.mockplus.cn/x/y.png"}),
            "https://img02.mockplus.cn/x/y.png")

    def test_bitmap_dict_best_scale(self):
        """dict 形态选最大倍率 URL。"""
        s = {"bitmapURL": {
            "1": {"url": "https://img01.mockplus.cn/idoc/sketch/abc/img.png"},
            "2": {"url": "https://img01.mockplus.cn/idoc/sketch/abc/img@2x.png"},
        }}
        self.assertEqual(
            client._slice_bitmap_url(s),
            "https://img01.mockplus.cn/idoc/sketch/abc/img@2x.png")

    def test_bitmap_empty(self):
        self.assertIsNone(client._slice_bitmap_url({}))
        self.assertIsNone(client._slice_bitmap_url({"bitmapURL": ""}))

    def test_extract_slices_dedup_and_filter(self):
        data = {"layers": {"children": [
            {"basic": {"name": "a", "sourceID": "src-1"},
             "bounds": {"width": 100, "height": 50},
             "slice": {"bitmapURL": "https://img02.mockplus.cn/idoc/sketch/abc123/a.png"}},
            {"basic": {"name": "b", "sourceID": "src-2"},
             "slice": {"bitmapURL": {"2": {"url": "https://img01.mockplus.cn/idoc/sketch/xyz789/b@2x.png"}}}},
            {"basic": {"name": "a-dup", "sourceID": "src-3"},
             "slice": {"bitmapURL": "https://img02.mockplus.cn/idoc/sketch/abc123/a-dup.png"}},
            {"basic": {"name": "no-slice"}},
        ]}}
        all_slices = client.extract_slices(data)
        self.assertEqual([s["hash"] for s in all_slices], ["abc123", "xyz789"])
        self.assertEqual(all_slices[0]["width"], 100)
        wanted = client.extract_slices(data, wanted={"xyz789"})
        self.assertEqual([s["hash"] for s in wanted], ["xyz789"])


class TestCookieStatus(unittest.TestCase):
    def test_missing_cookie(self):
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "cookie"
            with mock.patch.dict(os.environ, {"MOCKPLUS_COOKIE_FILE": str(fp)}):
                st = client.cookie_status()
                self.assertFalse(st["exists"])
                self.assertEqual(st["path"], str(fp))

    def test_cookie_with_dates(self):
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "cookie"
            now = int(time.time())
            fp.write_text(
                f"# set_at: {now}\n"
                f"# expires_at: {now + 30 * 86400}\n"
                "abc=123;\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"MOCKPLUS_COOKIE_FILE": str(fp)}):
                st = client.cookie_status()
                self.assertTrue(st["exists"])
                self.assertEqual(st["set_at"], now)
                self.assertEqual(st["days_left"], 30)


class TestStaleFallback(unittest.TestCase):
    def test_fetch_index_cached_hit(self):
        """24h 内缓存命中直接返回,不触网。"""
        with tempfile.TemporaryDirectory() as td:
            idx = {"code": 0, "payload": {"pages": []}}
            app = "app-cache-1"
            cache_dir = Path(td) / app
            cache_dir.mkdir(parents=True)
            (cache_dir / "_index.json").write_text(json.dumps(idx), encoding="utf-8")
            with mock.patch.dict(os.environ, {"MOCKPLUS_CACHE_DIR": td}):
                got = client.fetch_index(app)
                self.assertEqual(got, idx)

    def test_fetch_index_stale_fallback_on_network_fail(self):
        """网络失败 + 缓存 3 天前(>TTL,<7 天上限)→ 回退过期缓存。"""
        with tempfile.TemporaryDirectory() as td:
            idx = {"code": 0, "payload": {"pages": [{"_id": "p1", "name": "P", "dataURL": "x"}]}}
            app = "app-stale-1"
            cache_dir = Path(td) / app
            cache_dir.mkdir(parents=True)
            fp = cache_dir / "_index.json"
            fp.write_text(json.dumps(idx), encoding="utf-8")
            old = time.time() - 3 * 86400
            os.utime(fp, (old, old))
            with mock.patch.dict(os.environ, {"MOCKPLUS_CACHE_DIR": td}):
                with mock.patch.object(client, "_get", side_effect=OSError("offline")):
                    got = client.fetch_index(app)
                    self.assertEqual(got, idx)

    def test_flatten_pages(self):
        index = {"payload": {"pages": [
            {"_id": "g1", "name": "Group", "isGroup": True,
             "children": [{"_id": "p1", "name": "Page", "dataURL": "https://cdn/x",
                           "size": {"width": 375}}]},
        ]}}
        pages, groups = client.flatten_pages(index)
        self.assertEqual([p["id"] for p in pages], ["p1"])
        self.assertEqual(pages[0]["path"], "Group / Page")
        self.assertEqual([g["id"] for g in groups], ["g1"])


class TestTreeFlat(unittest.TestCase):
    def test_action_tree_flat_outputs_pages_and_groups(self):
        """tree --flat 输出扁平 {pages, groups}(MCP get_metadata 契约)。"""
        import argparse
        import contextlib
        import cli
        index = {"payload": {"pages": [
            {"_id": "g1", "name": "组", "isGroup": True, "parentID": "",
             "children": [{"_id": "p1", "name": "页", "parentID": "g1",
                           "dataURL": "https://cdn/x"}]},
        ]}}
        args = argparse.Namespace(app_id="app1", refresh=False, format="json", flat=True)
        buf = io.StringIO()
        with mock.patch.object(client, "fetch_index", return_value=index), \
                contextlib.redirect_stdout(buf):
            self.assertEqual(cli.action_tree(args), 0)
        out = json.loads(buf.getvalue())
        self.assertEqual([(g["id"], g["parentID"]) for g in out["groups"]], [("g1", "")])
        self.assertEqual([(p["id"], p["parentID"]) for p in out["pages"]], [("p1", "g1")])



class TestAssetRefresh(unittest.TestCase):
    def test_refresh_overwrites_existing_assets(self):
        import cli
        from mockplus import build_parser

        index = {"payload": {"pages": [
            {"_id": "p1", "dataURL": "https://cdn.example/data.json",
             "imageURL": "https://cdn.example/design.png"},
        ]}}
        data = {"layers": {"children": [
            {"slice": {"bitmapURL": "https://cdn.example/idoc/sketch/hash1/icon.png"}},
        ]}}
        for command in ("all", "download"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                if command == "all":
                    argv = ["all", "app1:p1", td]
                    slice_path = root / "assets" / "hash1.png"
                else:
                    argv = ["download", "app1:p1", "--out", td, "--include-design"]
                    slice_path = root / "hash1.png"
                screenshot = root / "design.png"
                slice_path.parent.mkdir(parents=True, exist_ok=True)
                slice_path.write_bytes(b"old slice")
                screenshot.write_bytes(b"old screenshot")

                action = cli.action_all if command == "all" else cli.action_download
                open_asset = mock.patch.object(client.urllib.request, "urlopen",
                                               side_effect=lambda *a, **kw: io.BytesIO(b"new"))
                with mock.patch.object(client, "fetch_index", return_value=index) as fetch_index, \
                        mock.patch.object(client, "get_page_data_cached", return_value=data) as fetch_data, \
                        mock.patch.object(cli, "_write_data", return_value=0), open_asset as urlopen:
                    self.assertEqual(action(build_parser().parse_args(argv)), 0)
                    urlopen.assert_not_called()
                    self.assertEqual(slice_path.read_bytes(), b"old slice")
                    self.assertEqual(screenshot.read_bytes(), b"old screenshot")

                    fetch_index.reset_mock()
                    fetch_data.reset_mock()
                    self.assertEqual(action(build_parser().parse_args([*argv, "--refresh"])), 0)
                    fetch_index.assert_called_once_with("app1", refresh=True)
                    page_meta = client.flatten_pages(index)[0][0]
                    fetch_data.assert_called_once_with("app1", page_meta, refresh=True)
                    self.assertEqual(urlopen.call_count, 2)
                    self.assertEqual(slice_path.read_bytes(), b"new")
                    self.assertEqual(screenshot.read_bytes(), b"new")


if __name__ == "__main__":
    unittest.main()
