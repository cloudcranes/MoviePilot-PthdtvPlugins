"""
PthdtvSource 插件离线可运行检查。

运行方式（仓库根目录）：
    python -I tests/test_pthdtvsource.py
或：
    python -m unittest discover -s tests -p "test_*.py"

测试覆盖：
1. 真实两站 li.pbw DOM 解析（高亮标签剥离、大小剥离换算、简介与日期、GBK 解码）；
2. 乱码标题 / 无规格广告帖过滤，tid 两种链接格式提取；
3. GBK / UTF-8 查询词编码与 Discuz 分页 URL（page=2 拼在 searchsubmit=yes 后）；
4. bencode 编解码往返、注入公共 tracker 前后 infohash 不变；
5. 磁力 HTML unescape、广告 dn 清洗与公共 tracker 追加；
6. get_module / get_api 宿主契约兼容（site 参数、path 前缀由宿主拼接、Response 原始字节无引号）。
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_FILE = ROOT / "plugins.v3" / "pthdtvsource" / "__init__.py"


def _load_plugin_module():
    """以包模块形式加载插件，避免相对导入或同名包冲突。"""
    pkg_dir = PLUGIN_FILE.parent
    pkg_name = "pthdtvsource_under_test"
    spec = importlib.util.spec_from_file_location(
        f"{pkg_name}.__init__", str(PLUGIN_FILE),
        submodule_search_locations=[str(pkg_dir)],
    )
    mod = importlib.util.module_from_spec(spec)
    # 让 __package__ 指向 pkg_name，使类名与目录名映射时行为一致
    mod.__package__ = pkg_name
    sys.modules[pkg_name] = mod
    spec.loader.exec_module(mod)
    return mod


m = _load_plugin_module()


# ---- 真实页面片段（2026-12-28 抓取自 10002 / 10000） ----

LI_TV_MULTI = (
    '<li class="pbw" id="247524">\n'
    '<h3 class="xs3"><a href="forum.php?mod=viewthread&amp;tid=247524&amp;highlight=%E6%9C%AB%E6%97%A5" target="_blank" style="font-weight: bold;color: #EE1B2E">'
    '<strong><font color="#ff0000">末日地堡</font></strong>.第三季[第01-06集][简繁英字幕].Silo.S03.2026.2160p.ATVP.WEB-DL.DDP5.1.Atmos.H265-ZeroTV 46.22GB</a></h3>\n'
    '<p class="xg1">0 个回复 - 544 次查看</p>\n'
    '<p>◎标　　题　末日地堡 第三季\n◎译　　名　羊毛战记 / 羊毛记\n◎片　　名　末日地堡 第三季 Silo Season 3\n◎年　　代　2026</p>\n'
    '<p><span>2026-12-28 11:51</span> - <span><a href="home.php?mod=space&amp;uid=100084">HDTV</a></span> - <span><a href="forum.php?mod=forumdisplay&amp;fid=2" class="xi1">高清剧集网</a></span></p>\n'
    '</li>'
)

LI_MOVIE_NORMAL = (
    '<li class="pbw" id="368404">\n'
    '<h3 class="xs3"><a href="forum.php?mod=viewthread&amp;tid=368404&amp;highlight=BluRay" target="_blank">'
    '生化危机：爆发夜[简繁英字幕].Resident.Evil.2026.2160p.<strong><font color="#ff0000">BluRay</font></strong>.DoVi.x265.10bit.Atmos.TrueHD7.1-CTRLHD 35.86GB</a></h3>\n'
    '<p class="xg1">0 个回复 - 0 次查看</p>\n'
    '<p>◎标　　题　生化危机：爆发夜\n◎译　　名　Resident Evil\n◎片　　名　Resident Evil 0\n◎年　　代　2026</p>\n'
    '<p>\n<span>2026-12-28 17:55</span>\n - \n<span><a href="home.php?mod=space&amp;uid=44806">不是管理员</a></span>\n</p>\n'
    '</li>'
)

# 伪静态链接 + 私用区乱码标题（电影站部分老帖标题截断成乱码，应被过滤）
LI_MOVIE_PUA = (
    '<li class="pbw" id="331200">'
    '<h3 class="xs3"><a href="331200_11.html" title="Trustor涓戦椈"><strong>Trustor涓戦椈锛</strong>：瑞典金融... 2</a></h3>'
    '<p class="xg1">0 个回复</p><p>◎标 题 ...</p><p><span>2026-11-1 08:00</span></p>'
    '</li>'
)

# 非影视公告帖（无年份/清晰度特征，应被过滤）
LI_NOTICE = (
    '<li class="pbw" id="331699">'
    '<h3 class="xs3"><a href="331699_11.html">内部活动：购买本公司电视剧站点，可获得直减优惠</a></h3>'
    '<p><span>2026-10-01 12:00</span></p>'
    '</li>'
)


def _make_sample_torrent() -> bytes:
    """构造含 1 个视频与 3 张广告 PNG 的合法多文件种子字节。"""
    info = {
        "name": "Silo.S03.2026.2160p-ZeroTV".encode("utf-8"),
        "piece length": 4194304,
        "pieces": b"\x11" * 20 * 3,
        "files": [
            {"length": 7800000000, "path": ["Silo.S03E01.mkv".encode()]},
            {"length": 1439651, "path": ["DDHDTV.com.png".encode()]},
            {"length": 1380000, "path": ["BPHDTV.com.png".encode()]},
        ],
    }
    return m.bencode({
        "announce": b"http://tracker1.itzmx.com:8080/announce",
        "creation date": 1798451684,
        "info": info,
    })


class TestParsers(unittest.TestCase):
    """纯函数解析与编码测试。"""

    def test_tv_list_parsing(self):
        items = m.parse_search_list(f"<ul>{LI_TV_MULTI}</ul>", "tv", "https://10002.baidubaidu.win")
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["tid"], "247524")
        self.assertNotIn("font", it["title"])
        self.assertFalse(it["title"].endswith("GB"))
        self.assertEqual(
            it["title"],
            "末日地堡.第三季[第01-06集][简繁英字幕].Silo.S03.2026.2160p.ATVP.WEB-DL.DDP5.1.Atmos.H265-ZeroTV",
        )
        self.assertAlmostEqual(it["size"] / (1024 ** 3), 46.22, places=4)
        self.assertEqual(it["pubdate"], "2026-12-28 11:51:00")
        self.assertIn("tid=247524", it["page_url"])
        self.assertIn("&highlight=", it["page_url"])
        self.assertNotIn("&amp;", it["page_url"])
        self.assertIn("末日地堡 第三季", it["description"])

    def test_movie_gbk_list_and_tid_formats(self):
        raw = f"<ul>{LI_MOVIE_NORMAL}{LI_MOVIE_PUA}{LI_NOTICE}</ul>".encode("gb18030")
        text = raw.decode("gb18030")
        items = m.parse_search_list(text, "movie", "https://10000.baidubaidu.win")
        # PUA 乱码与无规格公告都被过滤，仅剩正常片名
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["tid"], "368404")
        self.assertEqual(items[0]["title"], "生化危机：爆发夜[简繁英字幕].Resident.Evil.2026.2160p.BluRay.DoVi.x265.10bit.Atmos.TrueHD7.1-CTRLHD")
        self.assertEqual(items[0]["category"], "电影")

        # 单独验证伪静态 tid 提取能力
        self.assertEqual(m.extract_tid("368404_11.html"), "368404")
        self.assertEqual(m.extract_tid("forum.php?mod=viewthread&tid=247524&amp;extra=x"), "247524")

    def test_query_encoding_and_page_urls(self):
        # 电影站 GBK 编码实测：生化危机 -> %C9%FA%BB%AF%CE%A3%BB%FA
        self.assertEqual(m.encode_query("生化危机", "gb18030"), "%C9%FA%BB%AF%CE%A3%BB%FA")
        u_tv = m.search_first_url("https://10002.baidubaidu.win/", "末日地堡", "utf-8")
        self.assertEqual(u_tv, "https://10002.baidubaidu.win/search.php?mod=forum&srchtxt=%E6%9C%AB%E6%97%A5%E5%9C%B0%E5%A0%A1&searchsubmit=yes")
        self.assertEqual(m.discuz_page(0), 1)
        self.assertEqual(m.discuz_page(1), 1)
        self.assertEqual(m.discuz_page(2), 2)
        u2 = m.search_page_url("https://10000.baidubaidu.win", "3349", 2)
        self.assertEqual(
            u2,
            "https://10000.baidubaidu.win/search.php?mod=forum&searchid=3349&orderby=lastpost&ascdesc=desc&searchsubmit=yes&page=2",
        )
        self.assertEqual(
            m.extract_searchid("https://10000.baidubaidu.win/search.php?mod=forum&searchid=3349&orderby=lastpost&kw=x"),
            "3349",
        )

    def test_bencode_roundtrip_and_infohash_preservation(self):
        raw = _make_sample_torrent()
        self.assertTrue(m.is_valid_torrent_bytes(raw))
        h_before = m.infohash_hex(raw)
        # 非 torrent 数据必须被识别出来（防止把论坛 HTML 错误页当种子返回给 MP）
        self.assertFalse(m.is_valid_torrent_bytes(b"<html>error</html>"))

        new_raw = m.inject_announce_list(raw, ["http://tracker.opentrackr.org:1337/announce", "udp://open.stealth.si:80/announce"])
        self.assertTrue(m.is_valid_torrent_bytes(new_raw))
        self.assertEqual(m.infohash_hex(new_raw), h_before, "注入 tracker 后 infohash 不能改变！")
        obj = m.bdecode(new_raw)
        tiers_flat = [u.decode() for tier in obj[b"announce-list"] for u in tier]
        self.assertIn("http://tracker.opentrackr.org:1337/announce", tiers_flat)
        self.assertIn("http://tracker1.itzmx.com:8080/announce", tiers_flat)

    def test_magnet_cleaning(self):
        page = (
            '链接：<a href="...">magnet:?xt=urn:btih:27ddb62f5d57aec5bc98ab5bb1f2acb30a80fb24&amp;dn='
            '%E3%80%90%E6%9B%B4%E5%A4%9A%E9%AB%98%E6%B8%85%E5%BD%B1%E8%A7%86%E8%AF%B7%E8%AE%BF%E9%97%AE+www.8BT9.com%E3%80%91'
            '%E6%9C%AB%E6%97%A5%E5%9C%B0%E5%A0%A1.S03&amp;xl=49630524164</a>'
        )
        mg = m.extract_clean_magnet(page, ["http://tracker.opentrackr.org:1337/announce"])
        self.assertIsNotNone(mg)
        self.assertNotIn("&amp;", mg)
        self.assertNotIn("8BT9", mg)
        self.assertIn("xt=urn:btih:27ddb62f5d57aec5bc98ab5bb1f2acb30a80fb24", mg)
        self.assertIn("xl=49630524164", mg)
        self.assertIn("dn=%E6%9C%AB%E6%97%A5%E5%9C%B0%E5%A0%A1.S03", mg)
        self.assertIn("tr=http%3A%2F%2Ftracker.opentrackr.org%3A1337%2Fannounce", mg)

    def test_attachment_and_torrent_info_extraction(self):
        thtml = (
            '<div class="t_f"><a href="forum.php?mod=attachment&amp;aid=MjQ4MjQ3fDRlNjZjODBl%3D%3D">'
            '<img src="static/image/filetype/torrent.gif"><br>下载种子</a> '
            '<a href="plugin.php?id=torrent_info:info&amp;aid=248247">种子详情</a></div>'
        )
        atts = m.find_attachment_urls(thtml, "https://10002.baidubaidu.win")
        self.assertEqual(atts, ["https://10002.baidubaidu.win/forum.php?mod=attachment&aid=MjQ4MjQ3fDRlNjZjODBl%3D%3D"])
        self.assertEqual(m.find_torrent_info_aids(thtml), ["248247"])


class TestPluginContract(unittest.TestCase):
    """宿主接口契约与端到端模拟（Mock 网络层）。"""

    def _plugin(self):
        p = m.PthdtvSource()
        p.init_plugin({
            "enabled": True,
            "cookie_tv": "abc_auth=xxx; abc_sid=111",
            "cookie_movie": "def_auth=yyy; def_sid=222",
            "prefer_torrent": True,
            "cache_minutes": 20,
            "extra_trackers": ["http://tracker.opentrackr.org:1337/announce"],
        })
        return p

    def test_module_signature_and_type_routing(self):
        p = self._plugin()
        methods = p.get_module()
        self.assertIn("search_torrents", methods)
        self.assertIn("async_search_torrents", methods)

        calls = []

        def fake_http(site_key, url, referer=None):
            calls.append((site_key, url))
            if site_key == "tv":
                body = f'<html><body><ul>{LI_TV_MULTI}</ul></body></html>'.encode("utf-8")
                return 200, "https://10002.baidubaidu.win/search.php?mod=forum&searchid=14927&searchsubmit=yes", body
            body = f'<html><body><ul>{LI_MOVIE_NORMAL}</ul></body></html>'.encode("gb18030")
            return 200, "https://10000.baidubaidu.win/search.php?mod=forum&searchid=3347&searchsubmit=yes", body

        class FakeMtype:
            def __init__(self, v):
                self.value = v

        with patch.object(p, "_http_get", side_effect=fake_http), \
             patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            # 必须能接收宿主传入的 site={} 关键字参数
            res_tv = p.search_torrents(site={}, keyword="末日地堡", mtype=FakeMtype("电视剧"), page=0)
            self.assertEqual(len(res_tv), 1)
            self.assertTrue(all(k == "tv" for k, _ in calls), "电视剧类型不应调用电影站")

            calls.clear()
            res_movie = asyncio.run(p.async_search_torrents(site={}, keyword="生化危机", mtype="电影", page=0))
            self.assertEqual(len(res_movie), 1)
            self.assertTrue(all(k == "movie" for k, _ in calls), "电影类型不应调用剧集站")

            # mtype=None 时两站都搜
            calls.clear()
            res_all = p.search_torrents(site={}, keyword="测试", mtype=None, page=0)
            self.assertEqual(len(res_all), 2)
            self.assertEqual({k for k, _ in calls}, {"tv", "movie"})

            # enclosure 指向插件动态路由，且使用容器内部端口与 apikey
            t = res_tv[0]
            self.assertIsNone(t.site)
            self.assertEqual(t.site_name, "高清剧集网")
            self.assertTrue(
                t.enclosure.startswith("http://127.0.0.1:3001/api/v1/plugin/PthdtvSource/torrent/tv/247524?"),
                t.enclosure,
            )
            self.assertIn("apikey=TOKEN", t.enclosure)

            # 缓存生效：同关键词同页二次搜索不再发 HTTP
            calls.clear()
            p.search_torrents(site={}, keyword="末日地堡", mtype="电视剧", page=0)
            self.assertEqual(calls, [])

            # 同一插件实例第二次生成结果的 URL 带不同 nonce，避免 MP 本地 FileCache 串缓存
            t2 = p.search_torrents(site={}, keyword="末日地堡", mtype="电视剧", page=0)[0]
            self.assertNotEqual(t.enclosure, t2.enclosure)

    def test_api_paths_and_torrent_response(self):
        p = self._plugin()
        apis = p.get_api()
        # 宿主 projection.apis 会自动在前面拼 /{plugin_id}，因此声明 path 不能自带 plugin_id
        for a in apis:
            self.assertTrue(a["path"].startswith("/"))
            self.assertFalse(a["path"].startswith(f"/{p._plugin_id()}/"))
            self.assertIn("endpoint", a)

        sample = _make_sample_torrent()
        att_html = '<a href="forum.php?mod=attachment&amp;aid=MjQ4MjQ3fDRl%3D%3D">种子</a>'

        def fake_get(site_key, url, referer=None):
            if "mod=attachment" in url:
                return 200, url, sample
            return 200, "https://10002.baidubaidu.win/forum.php?mod=viewthread&tid=247524", att_html.encode("utf-8")

        with patch.object(p, "_http_get", side_effect=fake_get):
            resp = p.api_torrent("tv", "247524")
            self.assertEqual(resp.status_code, 200)
            body = getattr(resp, "body", None)
            self.assertIsNotNone(body)
            self.assertTrue(m.is_valid_torrent_bytes(body), "api_torrent 必须返回合法 .torrent 二进制")
            self.assertEqual(m.infohash_hex(body), m.infohash_hex(sample))

        # 磁力兜底模式：Response 原始字节以 b'magnet:' 开头、无 JSON 引号
        p_prefer_off = self._plugin()
        p_prefer_off.init_plugin({
            "enabled": True, "cookie_tv": "a=b", "prefer_torrent": False,
        })
        ti_html = 'magnet:?xt=urn:btih:27ddb62f5d57aec5bc98ab5bb1f2acb30a80fb24&amp;dn=hello&amp;xl=123'

        def fake_get_magnet(site_key, url, referer=None):
            if "torrent_info" in url:
                return 200, url, ti_html.encode("utf-8")
            return 200, url, '<a href="plugin.php?id=torrent_info:info&amp;aid=248247">ti</a>'.encode("utf-8")

        with patch.object(p_prefer_off, "_http_get", side_effect=fake_get_magnet):
            resp2 = p_prefer_off.api_torrent("tv", "247524")
            self.assertEqual(resp2.status_code, 200)
            body2 = getattr(resp2, "body", None)
            self.assertTrue(body2.startswith(b"magnet:"), f"磁力响应首字节必须以 magnet: 开头，实际：{body2[:20]!r}")
            self.assertFalse(body2.startswith(b'"'))

    def test_cookie_expiry_detection(self):
        p = self._plugin()

        def fake_login(site_key, url, referer=None):
            return 200, "https://10002.baidubaidu.win/member.php?mod=register", "<html>注册</html>".encode("utf-8")

        with patch.object(p, "_http_get", side_effect=fake_login):
            self.assertEqual(p.search_torrents(site={}, keyword="末日地堡", mtype="电视剧", page=0), [])
            self.assertIn("Cookie", p.api_status()["sites"]["tv"]["status"])

        resp = p.api_torrent("tv", "247524")
        self.assertEqual(resp.status_code, 502)

    def test_package_metadata_consistent(self):
        import json

        pkg = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"))
        self.assertIn("PthdtvSource", pkg)
        entry = pkg["PthdtvSource"]
        p = m.PthdtvSource()
        self.assertEqual(entry["version"], p.plugin_version)
        self.assertEqual(entry["name"], p.plugin_name)
        self.assertEqual(entry["level"], p.auth_level)
        self.assertFalse(entry["release"])

    def test_size_suffix_g_unit_and_image_attach_priority(self):
        self.assertEqual(m.parse_size_bytes("Zootopia 9.21G"), round(9.21 * 1024 ** 3))
        items = m.parse_search_list(
            '<li class="pbw" id="79129"><h3 class="xs3"><a href="thread-79129-1-1.html">疯狂动物城 国粤英台四语 内封中字 Zootopia.2016.1080p.BluRay.x264.DTS-WiKi 9.21G</a></h3><p><span>2016-3-5 12:00</span></p></li>',
            "movie",
            "https://10000.baidubaidu.win",
        )
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["title"].endswith("DTS-WiKi"))
        self.assertEqual(items[0]["size"], round(9.21 * 1024 ** 3))

        html = (
            '<a href="forum.php?mod=attachment&amp;aid=img1&amp;nothumb=yes">下载附件</a>'
            '<a href="forum.php?mod=attachment&amp;aid=img2&amp;nothumb=yes">下载附件</a>'
            '<a href="forum.php?mod=attachment&amp;aid=img3&amp;nothumb=yes">下载附件</a>'
            '<a href="forum.php?mod=attachment&amp;aid=tor1">种子</a>'
        )
        urls = m.find_attachment_urls(html, "https://10000.baidubaidu.win")
        self.assertTrue(urls[0].endswith("aid=tor1"))
        self.assertEqual(len(urls), 4)

        # api_torrent skips image attachments and returns the .torrent (4th link in raw HTML)
        p = self._plugin()
        sample = _make_sample_torrent()
        thread_html = html.replace("aid=tor1", "aid=tor1&nothumb=yes")

        def fake_get(site_key, url, referer=None):
            if "viewthread" in url:
                return 200, url, thread_html.encode("utf-8")
            if "aid=img" in url:
                return 200, url, b"\xff\xd8\xff\xe0fake-jpeg-bytes"
            if "aid=tor1" in url:
                return 200, url, sample
            return 404, url, b""

        with patch.object(p, "_http_get", side_effect=fake_get):
            resp = p.api_torrent("movie", "79129")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.media_type, "application/x-bittorrent")
        self.assertTrue(m.is_valid_torrent_bytes(resp.body))


if __name__ == "__main__":
    unittest.main(verbosity=2)
