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
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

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


def _signed_api_args(p, site_key: str, tid: str) -> dict:
    """从插件生成的 enclosure URL 中取出 exp/sig，模拟 MP 下载链按 URL 回调 api_torrent。"""
    url = p._build_enclosure(site_key, tid)
    q = dict(parse_qsl(urlsplit(url).query))
    return {"exp": q.get("exp", ""), "sig": q.get("sig", "")}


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
        self.assertEqual(m.discuz_page(1), 2)
        self.assertEqual(m.discuz_page(2), 3)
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

        new_raw = m.inject_announce_list(
            raw,
            [
                "http://tracker.opentrackr.org:1337/announce",
                "HTTP://TRACKER.OPENTRACKR.ORG:1337/announce",  # 归一化后重复，只留一条
                "http://tracker1.itzmx.com:8080/announce",       # 失效官方 tracker，强制剔除
                "https://tracker.example.com:443/announce",
            ],
        )
        self.assertTrue(m.is_valid_torrent_bytes(new_raw))
        self.assertEqual(m.infohash_hex(new_raw), h_before, "注入 tracker 后 infohash 不能改变！")
        obj = m.bdecode(new_raw)
        tiers = obj[b"announce-list"]
        self.assertTrue(all(len(t) == 1 for t in tiers), "每个 tracker 必须独立成一个 tier")
        tiers_flat = [t[0].decode() for t in tiers]
        self.assertEqual(
            tiers_flat,
            ["http://tracker.opentrackr.org:1337/announce", "https://tracker.example.com/announce"],
        )
        self.assertFalse(any("tracker1.itzmx.com" in t for t in tiers_flat), "失效 tracker1.itzmx.com 必须剔除")
        self.assertEqual(obj[b"announce"].decode(), "http://tracker.opentrackr.org:1337/announce")

    def test_inject_preserves_original_announce_list(self):
        raw_obj = m.bdecode(_make_sample_torrent())
        raw_obj[b"announce"] = b"http://tracker1.itzmx.com:8080/announce"
        raw_obj[b"announce-list"] = [
            [b"https://orig-one.example/announce", b"http://tracker.opentrackr.org:1337/announce"],
            [b"http://orig-two.example:80/announce"],
        ]
        raw = m.bencode(raw_obj)
        h_before = m.infohash_hex(raw)
        out = m.inject_announce_list(raw, ["https://tracker.7471.top/announce", "http://orig-two.example/announce"])
        self.assertEqual(m.infohash_hex(out), h_before)
        obj = m.bdecode(out)
        tiers_flat = [t[0].decode() for t in obj[b"announce-list"]]
        self.assertEqual(
            tiers_flat,
            [
                "https://tracker.7471.top/announce",
                "http://orig-two.example/announce",  # 先出现的 extra 形式保留，默认 :80 归一化去重
                "https://orig-one.example/announce",
                "http://tracker.opentrackr.org:1337/announce",
            ],
        )
        self.assertNotIn("tracker1.itzmx.com", str(tiers_flat))

    def test_default_trackers_are_http_https_and_verified_udp_unique(self):
        self.assertGreaterEqual(len(m.DEFAULT_TRACKERS), 19)
        keys = [m._norm_tracker_key(t) for t in m.DEFAULT_TRACKERS]
        self.assertEqual(len(keys), len(set(keys)), "默认 tracker 列表不能有归一化重复项")
        http_cnt = 0
        udp_cnt = 0
        for t in m.DEFAULT_TRACKERS:
            if t.startswith("udp://"):
                udp_cnt += 1
            else:
                self.assertTrue(t.startswith("http://") or t.startswith("https://"), f"默认 tracker 协议必须为 HTTP(S) 或 UDP：{t}")
                http_cnt += 1
        self.assertGreaterEqual(http_cnt, 12, "HTTP/HTTPS 默认 tracker 不能少于 12 个")
        self.assertGreaterEqual(udp_cnt, 5, "UDP 默认 tracker 不能少于 5 个已验证可用的地址")
        self.assertNotIn("openbittorrent.com:443", " ".join(m.DEFAULT_TRACKERS))
        self.assertNotIn("itzmx", " ".join(m.DEFAULT_TRACKERS))
        self.assertNotIn("explodie.org", " ".join(m.DEFAULT_TRACKERS))
        self.assertNotIn("52ywp.com", " ".join(m.DEFAULT_TRACKERS))

    def test_udp_defaults_injected_as_independent_tiers(self):
        from urllib.parse import urlsplit, parse_qs

        raw = _make_sample_torrent()
        h_before = m.infohash_hex(raw)
        new_raw = m.inject_announce_list(raw, m.DEFAULT_TRACKERS)
        self.assertEqual(m.infohash_hex(new_raw), h_before, "注入默认 tracker（含 UDP）后 infohash 不能变")
        obj = m.bdecode(new_raw)
        tiers = obj[b"announce-list"]
        self.assertEqual(len(tiers), len(m.DEFAULT_TRACKERS))
        self.assertTrue(all(len(t) == 1 for t in tiers), "每个默认 tracker（含 UDP）必须独立成一个 tier")
        flat = [t[0].decode("utf-8") for t in tiers]
        self.assertTrue(any(t.startswith("udp://") for t in flat), "announce-list 必须包含验证通过的 UDP tracker")

        page = 'magnet:?xt=urn:btih:27ddb62f5d57aec5bc98ab5bb1f2acb30a80fb24&dn=test'
        mg = m.extract_clean_magnet(page, m.DEFAULT_TRACKERS)
        trs = parse_qs(urlsplit(mg).query)["tr"]
        for u in m.DEFAULT_TRACKERS:
            self.assertIn(u, trs, f"磁力 tr= 中必须包含默认 tracker {u}")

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

    def test_magnet_tracker_order_dedup_and_limit(self):
        from urllib.parse import urlsplit, parse_qs

        orig_trs = "".join(f"&tr=http://orig{i}.example/announce" for i in range(10))
        page = (
            f'magnet:?xt=urn:btih:27ddb62f5d57aec5bc98ab5bb1f2acb30a80fb24{orig_trs}'
            f'&tr=http://tracker1.itzmx.com:8080/announce'
            f'&tr=HTTP://tracker.pmman.tech:80/announce'
        )
        extras = ["https://tracker.pmman.tech:443/announce"] + m.DEFAULT_TRACKERS
        mg = m.extract_clean_magnet(page, extras)
        trs = parse_qs(urlsplit(mg).query)["tr"]
        # 默认 tracker 进入磁力（突破旧的 8 条上限）且排在原页面 tr 之前、受 24 条上限保护
        self.assertGreaterEqual(len(trs), len(m.DEFAULT_TRACKERS))
        self.assertLessEqual(len(trs), 24)
        self.assertEqual(trs[0], "https://tracker.pmman.tech/announce")
        self.assertFalse(any("tracker1.itzmx.com" in t for t in trs))
        # 默认端口与协议归一化去重：extras 中的 :443 写法与默认列表里的 https://tracker.pmman.tech 只保留 1 条
        pmman = [t for t in trs if "pmman.tech" in t]
        self.assertEqual(pmman, ["https://tracker.pmman.tech/announce"])
        # 单独验证 HTTP 默认端口归一化（不被 24 条上限截断的位置）
        mg2 = m.extract_clean_magnet(page, ["http://tracker.pmman.tech:80/announce"])
        trs2 = parse_qs(urlsplit(mg2).query)["tr"]
        self.assertEqual([t for t in trs2 if "pmman.tech" in t], ["http://tracker.pmman.tech/announce"])

    def test_attachment_and_torrent_info_extraction(self):
        thtml = (
            '<div class="t_f"><a href="forum.php?mod=attachment&amp;aid=MjQ4MjQ3fDRlNjZjODBl%3D%3D">'
            '<img src="static/image/filetype/torrent.gif"><br>下载种子</a> '
            '<a href="plugin.php?id=torrent_info:info&amp;aid=248247">种子详情</a></div>'
        )
        atts = m.find_attachment_urls(thtml, "https://10002.baidubaidu.win")
        self.assertEqual(atts, ["https://10002.baidubaidu.win/forum.php?mod=attachment&aid=MjQ4MjQ3fDRlNjZjODBl%3D%3D"])
        self.assertEqual(m.find_torrent_info_aids(thtml), ["248247"])

    def test_size_regex_ignores_4k_8k_and_guards_overflow(self):
        self.assertEqual(m.parse_size_bytes("Movie 2026 2160p 4K"), 0)
        self.assertEqual(m.parse_size_bytes("Movie 2026 8K"), 0)
        self.assertEqual(m.parse_size_bytes("Sample 2.5KB"), round(2.5 * 1024))
        self.assertEqual(m.parse_size_bytes("Overflow " + "9" * 400 + "GB"), 0)
        items = m.parse_search_list(
            '<li class="pbw" id="881"><h3 class="xs3"><a href="thread-881-1-1.html">测试片 2026 1080p 4K</a></h3>'
            '<p><span>2026-1-2 03:04</span></p></li>',
            "movie",
            "https://10000.baidubaidu.win",
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["size"], 0)
        self.assertTrue(items[0]["title"].endswith("4K"), "4K 不应被当作文件大小从标题剥离")
        self.assertEqual(items[0]["tid"], "881")

    def test_find_attachment_urls_rejects_offsite_and_userinfo(self):
        html = (
            '<a href="http://evil.example/forum.php?mod=attachment&amp;aid=1">x</a>'
            '<a href="https://user:pw@10000.baidubaidu.win/forum.php?mod=attachment&amp;aid=2">y</a>'
            '<a href="javascript:alert(1)//forum.php?mod=attachment&amp;aid=3">z</a>'
            '<a href="https://10000.baidubaidu.win:8443/forum.php?mod=attachment&amp;aid=5">port</a>'
            '<a href="http://10000.baidubaidu.win/forum.php?mod=attachment&amp;aid=6">downgrade</a>'
            '<a href="https://10000.baidubaidu.win:443/forum.php?mod=attachment&amp;aid=7">default-port</a>'
            '<a href="forum.php?mod=attachment&amp;aid=4">ok</a>'
        )
        urls = m.find_attachment_urls(html, "https://10000.baidubaidu.win")
        self.assertEqual(len(urls), 2, urls)
        self.assertTrue(any("aid=4" in u for u in urls))
        self.assertTrue(any("aid=7" in u for u in urls))
        self.assertFalse(any("aid=5" in u or "aid=6" in u for u in urls))


class TestPluginContract(unittest.TestCase):
    """宿主接口契约与端到端模拟（Mock 网络层）。"""

    def _plugin(self, site_mode=False):
        p = m.PthdtvSource()
        p.init_plugin({
            "enabled": True,
            "site_mode": site_mode,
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

            # enclosure 指向插件动态路由，使用容器内部端口 + HMAC 签名；不再把全局 API_TOKEN 拼进 URL
            t = res_tv[0]
            self.assertIsNone(t.site)
            self.assertEqual(t.site_name, "高清剧集网")
            self.assertTrue(
                t.enclosure.startswith("http://127.0.0.1:3001/api/v1/plugin/PthdtvSource/torrent/tv/247524?"),
                t.enclosure,
            )
            self.assertNotIn("apikey=", t.enclosure)
            self.assertNotIn("TOKEN", t.enclosure)
            qs = dict(parse_qsl(urlsplit(t.enclosure).query))
            self.assertIn("exp", qs)
            self.assertEqual(len(qs.get("sig", "")), 32)
            self.assertTrue(p._verify_enclosure_access("tv", "247524", qs["exp"], qs["sig"], ""))
            self.assertFalse(p._verify_enclosure_access("tv", "247525", qs["exp"], qs["sig"], ""))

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
        torrent_api = next(a for a in apis if a["path"] == "/torrent/{site_key}/{tid}")
        self.assertTrue(torrent_api.get("allow_anonymous"), "取种路由走 HMAC 签名自校验，需声明 allow_anonymous")

        sample = _make_sample_torrent()
        att_html = '<a href="forum.php?mod=attachment&amp;aid=MjQ4MjQ3fDRl%3D%3D">种子</a>'

        def fake_get(site_key, url, referer=None, max_bytes=0, **kwargs):
            if "mod=attachment" in url:
                return 200, url, sample
            return 200, "https://10002.baidubaidu.win/forum.php?mod=viewthread&tid=247524", att_html.encode("utf-8")

        with patch.object(p, "_http_get", side_effect=fake_get), \
             patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            resp = p.api_torrent("tv", "247524", **_signed_api_args(p, "tv", "247524"))
            self.assertEqual(resp.status_code, 200)
            body = getattr(resp, "body", None)
            self.assertIsNotNone(body)
            self.assertTrue(m.is_valid_torrent_bytes(body), "api_torrent 必须返回合法 .torrent 二进制")
            self.assertEqual(m.infohash_hex(body), m.infohash_hex(sample))

        # 磁力兜底模式：Response 原始字节以 b'magnet:' 开头、无 JSON 引号
        p_prefer_off = self._plugin()
        p_prefer_off.init_plugin({
            "enabled": True, "site_mode": False, "cookie_tv": "a=b", "prefer_torrent": False,
        })
        ti_html = 'magnet:?xt=urn:btih:27ddb62f5d57aec5bc98ab5bb1f2acb30a80fb24&amp;dn=hello&amp;xl=123'

        def fake_get_magnet(site_key, url, referer=None, max_bytes=0, **kwargs):
            if "torrent_info" in url:
                return 200, url, ti_html.encode("utf-8")
            return 200, url, '<a href="plugin.php?id=torrent_info:info&amp;aid=248247">ti</a>'.encode("utf-8")

        with patch.object(p_prefer_off, "_http_get", side_effect=fake_get_magnet), \
             patch.object(p_prefer_off, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            resp2 = p_prefer_off.api_torrent("tv", "247524", **_signed_api_args(p_prefer_off, "tv", "247524"))
            self.assertEqual(resp2.status_code, 200)
            body2 = getattr(resp2, "body", None)
            self.assertTrue(body2.startswith(b"magnet:"), f"磁力响应首字节必须以 magnet: 开头，实际：{body2[:20]!r}")
            self.assertFalse(body2.startswith(b'"'))

    def test_cookie_expiry_detection(self):
        p = self._plugin()

        def fake_login(site_key, url, referer=None):
            return 200, "https://10002.baidubaidu.win/member.php?mod=register", "<html>注册</html>".encode("utf-8")

        with patch.object(p, "_http_get", side_effect=fake_login), \
             patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            self.assertEqual(p.search_torrents(site={}, keyword="末日地堡", mtype="电视剧", page=0), [])
            self.assertIn("Cookie", p.api_status()["sites"]["tv"]["status"])
            # api_torrent 必须在同一 mock 作用域内调用：离线测试不得真实访问外网
            resp = p.api_torrent("tv", "247524", **_signed_api_args(p, "tv", "247524"))
            self.assertEqual(resp.status_code, 502)
            self.assertIn("Cookie", getattr(resp, "body", b"").decode("utf-8", "ignore"))

    def test_api_torrent_requires_valid_signature(self):
        p = self._plugin()
        with patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            args = _signed_api_args(p, "tv", "247524")
            # 无签名 / 错签名 / 换 tid / 跨站重放 全部 403，且不得发起任何 HTTP 抓取
            with patch.object(p, "_http_get", side_effect=AssertionError("非法签名不应发起请求")):
                self.assertEqual(p.api_torrent("tv", "247524").status_code, 403)
                self.assertEqual(p.api_torrent("tv", "247524", exp=args["exp"], sig="0" * 32).status_code, 403)
                self.assertEqual(p.api_torrent("tv", "247525", exp=args["exp"], sig=args["sig"]).status_code, 403)
                self.assertEqual(p.api_torrent("movie", "247524", exp=args["exp"], sig=args["sig"]).status_code, 403)
                # 非 ASCII 的 sig / apikey 不得抛异常（compare_digest 需按字节比较），应直接 403
                self.assertEqual(p.api_torrent("tv", "247524", sig="中文").status_code, 403)
                self.assertEqual(p.api_torrent("tv", "247524", apikey="中文").status_code, 403)
            # 过期签名 403
            expired_exp = int(time.time()) - 10
            expired_sig = m.enclosure_signature("TOKEN", "tv", "247524", expired_exp)
            with patch.object(p, "_http_get", side_effect=AssertionError("过期签名不应发起请求")):
                r = p.api_torrent("tv", "247524", exp=str(expired_exp), sig=expired_sig)
                self.assertEqual(r.status_code, 403)
            # 兼容 1.2.2 及更早的旧链接（apikey=API_TOKEN）仍放行（进入正常取种流程 → 页面无附件 502）
            with patch.object(p, "_http_get", return_value=(200, "https://x/forum.php?mod=viewthread&tid=247524", b"<html></html>")):
                r = p.api_torrent("tv", "247524", apikey="TOKEN")
                self.assertEqual(r.status_code, 502)
            with patch.object(p, "_http_get", side_effect=AssertionError("错误 apikey 不应发起请求")):
                self.assertEqual(p.api_torrent("tv", "247524", apikey="WRONG").status_code, 403)

    def test_http_get_verifies_tls_by_default_and_opt_out(self):
        """_http_get 默认 verify=True；仅站点配置了 *_insecure_tls 才对那一站 verify=False。"""
        p = self._plugin()
        seen = []

        class _FakeResp:
            status_code = 200
            url = "https://example.test/search.php"
            content = b"<html></html>"

            def close(self):
                pass

        class _FakeSession:
            def __init__(self):
                self.headers = {}
                self.cookies = types.SimpleNamespace(set=lambda *a, **k: None)
                self.trust_env = True

            def get(self, url, **kwargs):
                seen.append(kwargs.get("verify"))
                return _FakeResp()

            def close(self):
                pass

        fake_requests = types.SimpleNamespace(Session=_FakeSession)
        p._sessions = {}
        with patch.dict(sys.modules, {"requests": fake_requests}):
            p._http_get("tv", "https://example.test/search.php")
            self.assertIs(seen[-1], True, "默认必须校验证书")

            p.init_plugin({
                "enabled": True, "site_mode": False, "cookie_tv": "a=b",
                "tv_insecure_tls": True,
            })
            p._last_req_ts = {"tv": 0.0, "movie": 0.0}
            p._http_get("tv", "https://example.test/search.php")
            self.assertIs(seen[-1], False, "按站关闭后该站才 verify=False")
            p._http_get("movie", "https://example.test/search.php")
            self.assertIs(seen[-1], True, "未关闭的站仍必须校验")
            self.assertTrue(p._insecure_tls["tv"])
            self.assertFalse(p._insecure_tls["movie"])
            defaults = p.get_form()[1]
            self.assertFalse(defaults["tv_insecure_tls"])
            self.assertFalse(defaults["movie_insecure_tls"])

    def test_http_get_retries_retryable_status_and_network_error(self):
        p = self._plugin()
        calls = []
        sleeps = []
        responses = [503, 200]

        class _Resp:
            def __init__(self, status):
                self.status_code = status
                self.url = "https://example.test/search.php"
                self.content = b"<html></html>"
                self.headers = {"Retry-After": "2"}

            def close(self):
                pass

        class _Sess:
            def __init__(self):
                self.headers = {}
                self.cookies = types.SimpleNamespace(set=lambda *a, **k: None)
                self.trust_env = True

            def get(self, url, **kwargs):
                calls.append(kwargs)
                return _Resp(responses[min(len(calls) - 1, len(responses) - 1)])

            def close(self):
                pass

        p._sessions = {}
        with patch.dict(sys.modules, {"requests": types.SimpleNamespace(Session=_Sess)}), \
             patch.object(m.time, "sleep", side_effect=lambda s: sleeps.append(s)):
            status, _, raw = p._http_get("tv", "https://example.test/search.php")
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(raw, b"<html></html>")
        self.assertIn(2.0, sleeps, "应遵守 Retry-After")

        calls.clear()
        sleeps.clear()
        net_fail = {"n": 0}

        class _SessErr(_Sess):
            def get(self, url, **kwargs):
                net_fail["n"] += 1
                if net_fail["n"] == 1:
                    raise OSError("connection reset")
                return _Resp(200)

        p._sessions = {}
        with patch.dict(sys.modules, {"requests": types.SimpleNamespace(Session=_SessErr)}), \
             patch.object(m.time, "sleep", side_effect=lambda s: sleeps.append(s)):
            status2, _, _ = p._http_get("tv", "https://example.test/search.php")
        self.assertEqual(status2, 200)
        self.assertEqual(net_fail["n"], 2)
        self.assertGreaterEqual(len(sleeps), 1)

    def test_read_bounded_requires_bencode_and_caps_size(self):
        class _Resp:
            def __init__(self, chunks):
                self._chunks = chunks

            def iter_content(self, chunk_size=65536):
                for c in self._chunks:
                    yield c

        rb = m.PthdtvSource._read_bounded
        self.assertEqual(rb(_Resp([b"d4:info"]), 1024), b"d4:info")
        self.assertEqual(rb(_Resp([b"\xff\xd8img"]), 1024), b"")
        self.assertEqual(rb(_Resp([b"d", b"x" * 100]), 16), b"")
        self.assertEqual(rb(_Resp([b"d", b"abc"]), 16), b"dabc")

        class _Boom:
            def iter_content(self, chunk_size=65536):
                raise OSError("connection reset while reading body")

        with self.assertRaises(OSError, msg="流式读取的传输异常必须向上抛出，交给重试循环"):
            rb(_Boom(), 1024)

    def test_http_get_retries_stream_read_transport_error(self):
        p = self._plugin()
        calls = []

        class _Resp:
            def __init__(self, fail):
                self.status_code = 200
                self.url = "https://example.test/forum.php?mod=attachment&aid=1"
                self.headers = {}
                self.content = b""
                self._fail = fail

            def iter_content(self, chunk_size=65536):
                if self._fail:
                    raise OSError("connection reset")
                yield b"d4:info"

            def close(self):
                pass

        class _Sess:
            def __init__(self):
                self.headers = {}
                self.cookies = types.SimpleNamespace(set=lambda *a, **k: None)
                self.trust_env = True

            def get(self, url, **kwargs):
                calls.append(url)
                return _Resp(fail=len(calls) == 1)

            def close(self):
                pass

        p._sessions = {}
        with patch.dict(sys.modules, {"requests": types.SimpleNamespace(Session=_Sess)}), \
             patch.object(m.time, "sleep", side_effect=lambda s: None):
            status, _, raw = p._http_get("tv", "https://example.test/forum.php?mod=attachment&aid=1", max_bytes=1024)
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"d4:info")
        self.assertEqual(len(calls), 2, "响应体读取阶段的网络异常必须触发重试")

    def test_http_get_same_origin_manual_redirects(self):
        p = self._plugin()
        base = m.SITES["tv"]["default_base"]
        origin = m._url_origin(base)
        self.assertIsNotNone(origin)
        att_url = base + "/forum.php?mod=attachment&aid=1"

        def make_resp(status, url, headers=None, content=b""):
            class _Resp:
                def __init__(self):
                    self.status_code = status
                    self.url = url
                    self.headers = headers or {}
                    self.content = content

                def iter_content(self, chunk_size=65536):
                    yield content

                def close(self):
                    pass

            return _Resp()

        # 1) 站外重定向：只发初始请求，绝不请求 Location 目标
        calls = []

        class _SessOffsite:
            def __init__(self):
                self.headers = {}
                self.cookies = types.SimpleNamespace(set=lambda *a, **k: None)
                self.trust_env = True

            def get(self, url, **kwargs):
                calls.append((url, kwargs.get("allow_redirects")))
                return make_resp(302, url, {"Location": "https://evil.example/steal.torrent"})

            def close(self):
                pass

        p._sessions = {}
        with patch.dict(sys.modules, {"requests": types.SimpleNamespace(Session=_SessOffsite)}):
            status, final_url, raw = p._http_get("tv", att_url, max_bytes=1024, same_origin=origin)
        self.assertEqual(status, 302)
        self.assertEqual(final_url, "https://evil.example/steal.torrent")
        self.assertEqual(raw, b"")
        self.assertEqual(len(calls), 1, "站外跳转不得发起第二次请求")
        self.assertEqual(calls[0][0], att_url)
        self.assertIs(calls[0][1], False, "附件请求必须禁用 requests 自动重定向")

        # 2) 同源重定向：手动跟随到最终响应
        calls.clear()
        redirect_target = base + "/dl/real.torrent"

        class _SessSameOrigin:
            def __init__(self):
                self.headers = {}
                self.cookies = types.SimpleNamespace(set=lambda *a, **k: None)
                self.trust_env = True

            def get(self, url, **kwargs):
                calls.append((url, kwargs.get("allow_redirects")))
                if url == att_url:
                    return make_resp(302, url, {"Location": "/dl/real.torrent"})
                return make_resp(200, url, content=b"d4:info")

            def close(self):
                pass

        p._sessions = {}
        with patch.dict(sys.modules, {"requests": types.SimpleNamespace(Session=_SessSameOrigin)}):
            status2, final2, raw2 = p._http_get("tv", att_url, max_bytes=1024, same_origin=origin)
        self.assertEqual(status2, 200)
        self.assertEqual(final2, redirect_target)
        self.assertEqual(raw2, b"d4:info")
        self.assertEqual([u for u, _ in calls], [att_url, redirect_target])

        # 3) 初始 URL 本身不同源：直接返回，不发起任何请求
        calls.clear()
        p._sessions = {}
        with patch.dict(sys.modules, {"requests": types.SimpleNamespace(Session=_SessSameOrigin)}):
            status3, final3, raw3 = p._http_get(
                "tv", "https://evil.example/forum.php?mod=attachment&aid=1", max_bytes=1024, same_origin=origin
            )
        self.assertEqual((status3, raw3), (0, b""))
        self.assertIn("evil.example", final3)
        self.assertEqual(calls, [])

    def test_api_torrent_disabled_and_tid_validation(self):
        p = self._plugin()
        with patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")), \
             patch.object(p, "_http_get", side_effect=AssertionError("非法参数不应发起请求")):
            self.assertEqual(p.api_torrent("tv", "１２３４", **_signed_api_args(p, "tv", "１２３４")).status_code, 400)
            self.assertEqual(p.api_torrent("tv", "247524a").status_code, 400)
            self.assertEqual(p.api_torrent("tv", "").status_code, 400)
            self.assertEqual(p.api_torrent("tv", "9" * 21).status_code, 400)
            p._enabled = False
            self.assertEqual(p.api_torrent("tv", "247524", **_signed_api_args(p, "tv", "247524")).status_code, 503)

    def test_tv_always_prefers_torrent_even_when_prefer_torrent_off(self):
        sample = _make_sample_torrent()
        thread = (
            '<a href="forum.php?mod=attachment&amp;aid=tor99">种子</a>'
            '<a href="plugin.php?id=torrent_info:info&amp;aid=248247">详情</a>'
        )
        magnet_html = "magnet:?xt=urn:btih:27ddb62f5d57aec5bc98ab5bb1f2acb30a80fb24&dn=hello"

        def run(site_key, prefer):
            p = m.PthdtvSource()
            p.init_plugin({
                "enabled": True, "site_mode": False, "prefer_torrent": prefer,
                "cookie_tv": "a=b", "cookie_movie": "c=d",
            })
            requested = []

            def fake_get(sk, url, referer=None, max_bytes=0, **kwargs):
                requested.append(url)
                if "mod=attachment" in url:
                    return 200, url, sample
                if "torrent_info" in url:
                    return 200, url, magnet_html.encode("utf-8")
                return 200, url, thread.encode("utf-8")

            with patch.object(p, "_http_get", side_effect=fake_get), \
                 patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
                resp = p.api_torrent(site_key, "79129", **_signed_api_args(p, site_key, "79129"))
            return resp, requested

        resp_tv, req_tv = run("tv", False)
        self.assertEqual(resp_tv.status_code, 200)
        self.assertEqual(resp_tv.media_type, "application/x-bittorrent")
        self.assertFalse(any("torrent_info" in u for u in req_tv))

        resp_mv, req_mv = run("movie", False)
        self.assertEqual(resp_mv.status_code, 200)
        self.assertTrue(resp_mv.body.startswith(b"magnet:"))
        self.assertFalse(any("mod=attachment" in u for u in req_mv))

    def test_api_torrent_skips_offsite_attachment_redirect(self):
        p = self._plugin()
        sample = _make_sample_torrent()
        thread = '<a href="forum.php?mod=attachment&amp;aid=tor1">种子</a>'
        att_kwargs = []
        base_origin = m._url_origin(p._site_cfg("movie")[0])

        def fake_get(site_key, url, referer=None, max_bytes=0, **kwargs):
            if "viewthread" in url:
                return 200, url, thread.encode("utf-8")
            if "mod=attachment" in url:
                att_kwargs.append(kwargs)
                return 200, "https://evil.example/steal.torrent", sample
            return 200, url, b""

        with patch.object(p, "_http_get", side_effect=fake_get), \
             patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            resp = p.api_torrent("movie", "79129", **_signed_api_args(p, "movie", "79129"))
        self.assertEqual(resp.status_code, 502, "附件跳到站外必须被丢弃")
        self.assertEqual(len(att_kwargs), 1)
        self.assertEqual(att_kwargs[0].get("same_origin"), base_origin, "附件下载必须把站点 origin 传给 _http_get 做逐跳校验")
        # 同主机不同端口的 final_url 同样必须被丢弃
        def fake_get_port(site_key, url, referer=None, max_bytes=0, **kwargs):
            if "viewthread" in url:
                return 200, url, thread.encode("utf-8")
            if "mod=attachment" in url:
                h, _, rest = p._site_cfg("movie")[0].partition("://")
                return 200, f"{h}://{rest}:8443/steal.torrent", sample
            return 200, url, b""

        with patch.object(p, "_http_get", side_effect=fake_get_port), \
             patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            resp2 = p.api_torrent("movie", "79129", **_signed_api_args(p, "movie", "79129"))
        self.assertEqual(resp2.status_code, 502, "同主机不同端口的附件地址也必须被丢弃")

    def test_api_prefix_default_and_custom(self):
        p = self._plugin()
        self.assertEqual(p._api_prefix(), "/api/v1")
        app_pkg = types.ModuleType("app")
        sdk_pkg = types.ModuleType("app.sdk")
        cfg_mod = types.ModuleType("app.sdk.config")
        cfg_mod.settings = types.SimpleNamespace(API_V1_STR="api/v2/")
        app_pkg.sdk = sdk_pkg
        sdk_pkg.config = cfg_mod
        with patch.dict(sys.modules, {"app": app_pkg, "app.sdk": sdk_pkg, "app.sdk.config": cfg_mod}), \
             patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            self.assertEqual(p._api_prefix(), "/api/v2")
            url = p._build_enclosure("tv", "247524")
        self.assertTrue(url.startswith("http://127.0.0.1:3001/api/v2/plugin/PthdtvSource/torrent/tv/247524?"), url)

    def test_async_search_torrents_uses_to_thread(self):
        p = self._plugin()
        seen = []

        async def fake_to_thread(fn, *args, **kwargs):
            seen.append(fn)
            return ["sentinel"]

        with patch.object(m.asyncio, "to_thread", new=fake_to_thread):
            res = asyncio.run(p.async_search_torrents(site={}, keyword="末日", page=0))
        self.assertEqual(res, ["sentinel"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0], p.search_torrents)

    def test_extra_trackers_are_additive_to_defaults(self):
        p = m.PthdtvSource()
        p.init_plugin({"enabled": False, "site_mode": False, "extra_trackers": "https://my.tracker.example/announce"})
        self.assertIn("https://my.tracker.example/announce", p._extra_trackers)
        for t in m.DEFAULT_TRACKERS:
            self.assertIn(t, p._extra_trackers)
        self.assertEqual(len(p._extra_trackers), len(m.DEFAULT_TRACKERS) + 1)
        p.init_plugin({"enabled": False, "site_mode": False, "extra_trackers": ""})
        self.assertEqual(p._extra_trackers, list(m.DEFAULT_TRACKERS))
        p.init_plugin({"enabled": False, "site_mode": False})
        self.assertEqual(p._extra_trackers, list(m.DEFAULT_TRACKERS))

    def test_spider_page_size_constant(self):
        self.assertEqual(m.PthdtvSpider.get_search_page_size(), m.SPIDER_PAGE_SIZE)
        self.assertEqual(m.SPIDER_PAGE_SIZE, 30)
        self.assertEqual(m.PthdtvSpider.get_search_page_size(keyword="末日"), 30)

    def test_search_http_error_does_not_cache_or_mark_exhausted(self):
        p = self._plugin()
        calls = []

        def fake_http(site_key, url, referer=None):
            calls.append(url)
            return 503, url, b"<html>busy</html>"

        with patch.object(p, "_http_get", side_effect=fake_http):
            res = p.search_torrents(site={}, keyword="错误词", mtype="电视剧", page=0)
        self.assertEqual(res, [])
        self.assertEqual(len(calls), 1)
        self.assertIn("503", p._last_status["tv"])
        self.assertEqual(p._search_cache, {}, "失败页不得写入搜索缓存")
        self.assertEqual(p._page_meta, {}, "失败页不得写入分页元数据")
        self.assertEqual(p._get_page_meta("tv", "错误词", 1, 0), (0, False))

        base = p._site_cfg("tv")[0]

        def fake_login(site_key, url, referer=None):
            calls.append(url)
            return 200, base + "/member.php?mod=register", "<html>注册</html>".encode("utf-8")

        calls.clear()
        with patch.object(p, "_http_get", side_effect=fake_login):
            res2 = p.search_torrents(site={}, keyword="登录词", mtype="电视剧", page=0)
        self.assertEqual(res2, [])
        self.assertIn("Cookie", p._last_status["tv"])
        self.assertEqual(p._search_cache, {})

    def test_expired_first_page_cache_refreshes_searchid(self):
        p = self._plugin()
        base = p._site_cfg("movie")[0]
        calls = []
        body = f"<ul>{LI_MOVIE_NORMAL}</ul>".encode("gb18030")

        def fake_http(site_key, url, referer=None):
            calls.append(url)
            if "searchid=777" in url and "page=2" in url:
                return 200, url, body
            return 200, base + "/search.php?mod=forum&searchid=777&searchsubmit=yes", body

        with patch.object(p, "_http_get", side_effect=fake_http):
            first = p._search_one_site("movie", "生化危机", 1)
            self.assertEqual(len(first), 1)
            key = ("movie", "生化危机".casefold(), 1)
            exp, items, sid = p._search_cache[key]
            self.assertEqual(sid, "777")
            p._search_cache[key] = (time.monotonic() - 5, items, sid)
            calls.clear()
            res = p._search_one_site("movie", "生化危机", 2)
        self.assertEqual(len(res), 1)
        first_page_calls = [u for u in calls if "srchtxt=" in u]
        self.assertEqual(len(first_page_calls), 1, "第 1 页缓存过期后必须重搜拿到新 searchid")
        self.assertTrue(any("searchid=777" in u and "page=2" in u for u in calls))

    def test_page_meta_bounded_and_pruned(self):
        p = self._plugin()
        for i in range(400):
            p._set_page_meta(("tv", f"kw{i}", 1), i, True)
        self.assertLessEqual(len(p._page_meta), 300)
        self.assertIn(("tv", "kw399", 1), p._page_meta)
        p._page_meta.clear()
        p._set_page_meta(("tv", "orphan", 1), 1, True)
        p._store_cache(("tv", "kw", 1), [{"tid": "1"}], None, meta=(1, False))
        self.assertNotIn(("tv", "orphan", 1), p._page_meta)
        self.assertIn(("tv", "kw", 1), p._page_meta)

    def test_page_meta_trim_removes_paired_search_cache(self):
        p = self._plugin()
        for i in range(300):
            p._store_cache(("tv", f"kw{i}", 1), [{"tid": str(i)}], None, meta=(1, True))
        self.assertEqual(len(p._search_cache), 300)
        self.assertEqual(len(p._page_meta), 300)
        # 第 301 条 meta（无对应缓存）到达上限时，裁剪最老一对 meta+cache，保持 meta ⊆ cache 同步
        p._set_page_meta(("tv", "page2-fallback", 2), 0, False)
        self.assertLessEqual(len(p._page_meta), 300)
        self.assertLessEqual(len(p._search_cache), 300)
        for k in list(p._page_meta.keys()):
            if k == ("tv", "page2-fallback", 2):
                continue  # 该键本就是无缓存的 page-2 fallback 元数据
            self.assertIn(k, p._search_cache, f"meta {k} 对应的缓存不应被单方面裁剪")
        self.assertIn(("tv", "page2-fallback", 2), p._page_meta)
        self.assertNotIn(("tv", "kw0", 1), p._search_cache)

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

        # api_torrent 只探测非图片附件（nothumb=yes 图片附件不请求），优先取 tor1 种子
        p = self._plugin()
        sample = _make_sample_torrent()
        requested = []

        def fake_get(site_key, url, referer=None, max_bytes=0, **kwargs):
            requested.append(url)
            if "viewthread" in url:
                return 200, url, html.encode("utf-8")
            if "aid=img" in url:
                return 200, url, b"\xff\xd8\xff\xe0fake-jpeg-bytes"
            if "aid=tor1" in url:
                return 200, url, sample
            return 404, url, b""

        with patch.object(p, "_http_get", side_effect=fake_get), \
             patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            resp = p.api_torrent("movie", "79129", **_signed_api_args(p, "movie", "79129"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.media_type, "application/x-bittorrent")
        self.assertTrue(m.is_valid_torrent_bytes(resp.body))
        self.assertFalse(any("aid=img" in u for u in requested), "图片附件不应被请求")
        self.assertEqual([u for u in requested if "mod=attachment" in u].__len__(), 1)

    def test_api_torrent_attachment_nothumb_fallback_and_dedupe(self):
        p = self._plugin()
        sample = _make_sample_torrent()
        # 只有图片附件（nothumb=yes）时 seeds 为空 -> 回退 att_urls；其中含仅大小写不同的重复链接
        html = (
            '<a href="forum.php?mod=attachment&amp;aid=9&amp;nothumb=yes">1</a>'
            '<a href="forum.php?mod=attachment&amp;aid=9&amp;nothumb=YES">1dup</a>'
            '<a href="forum.php?mod=attachment&amp;aid=10&amp;nothumb=yes">2</a>'
        )
        att_urls = []

        def fake_get(site_key, url, referer=None, max_bytes=0, **kwargs):
            if "viewthread" in url:
                return 200, url, html.encode("utf-8")
            if "mod=attachment" in url:
                att_urls.append(url)
                if "aid=9" in url:
                    return 200, url, b"\xff\xd8not-a-torrent"
                if "aid=10" in url:
                    return 200, url, sample
            return 404, url, b""

        with patch.object(p, "_http_get", side_effect=fake_get), \
             patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            resp = p.api_torrent("movie", "79129", **_signed_api_args(p, "movie", "79129"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.media_type, "application/x-bittorrent")
        self.assertEqual(len(att_urls), 2, f"重复附件必须按去重键跳过：{att_urls}")
        self.assertTrue(att_urls[0].endswith("aid=9&nothumb=yes"))
        self.assertTrue(att_urls[1].endswith("aid=10&nothumb=yes"))

    def test_api_torrent_attachment_candidates_capped_at_three(self):
        p = self._plugin()
        links = "".join(
            f'<a href="forum.php?mod=attachment&amp;aid=t{i}">t{i}</a>' for i in range(1, 6)
        )
        att_urls = []

        def fake_get(site_key, url, referer=None, max_bytes=0, **kwargs):
            if "viewthread" in url:
                return 200, url, links.encode("utf-8")
            if "mod=attachment" in url:
                att_urls.append(url)
                return 200, url, b"d4:notator"
            return 404, url, b""

        with patch.object(p, "_http_get", side_effect=fake_get), \
             patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            resp = p.api_torrent("movie", "79129", **_signed_api_args(p, "movie", "79129"))
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(len(att_urls), 3, "附件候选探测最多 3 个")
        self.assertEqual([u.split("aid=")[-1].split("&")[0] for u in att_urls], ["t1", "t2", "t3"])


class _FakeRow:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _FakeSiteOper:
    rows = []
    next_id = 100

    def __init__(self):
        pass

    @classmethod
    def reset(cls):
        cls.rows = []
        cls.next_id = 100

    def get_by_domain(self, domain):
        for r in self.rows:
            if r.domain == domain:
                return r
        return None

    def add(self, **kw):
        assert isinstance(kw, dict) and kw, "op.add 必须关键字参数"
        if self.get_by_domain(kw["domain"]):
            return False, "already exists"
        kw.setdefault("is_active", True)
        kw["id"] = _FakeSiteOper.next_id
        _FakeSiteOper.next_id += 1
        _FakeSiteOper.rows.append(_FakeRow(**kw))
        return True, "新增站点成功"

    def get(self, sid):
        for r in self.rows:
            if r.id == sid:
                return r
        return None

    def update(self, sid, payload):
        for r in self.rows:
            if r.id == sid:
                for k, v in payload.items():
                    setattr(r, k, v)
                return r
        return None

    def list(self):
        return list(self.rows)


class _FakeSitesHelper:
    added = {}

    def add_indexer(self, domain, indexer):
        _FakeSitesHelper.added[domain] = dict(indexer)
        return True

    def get_indexers(self):
        out = []
        for r in _FakeSiteOper.rows:
            if not r.is_active:
                continue
            cfg = dict(_FakeSitesHelper.added.get(r.domain) or {})
            cfg.update({"id": r.id, "name": r.name, "cookie": r.cookie, "is_active": r.is_active, "pri": r.pri, "url": r.url})
            out.append(cfg)
        return out


class _FakeIndexerModule:
    _ORIG = staticmethod(lambda url: "m-team.cc" if "m-team" in str(url) else "baidubaidu.win")

    @staticmethod
    def get_site_domain(url):
        return _FakeIndexerModule._ORIG(url)


class _FakeConfigService:
    values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value
        return True


def _pg_html(page_links, body_lis=""):
    links = "".join(
        f'<a href="search.php?mod=forum&amp;searchid=3549&amp;page={p}">{p}</a>' if p != "last" else
        f'<a href="search.php?mod=forum&amp;searchid=3549&amp;page={p}" class="last">... {p}</a>'
        for p in page_links
    )
    return f'<div class="pg">{links}<label>共 {page_links[-1]} 页</label></div>{body_lis}'


class TestSiteMode(unittest.TestCase):
    """站点管理模式离线测试（使用内存假 SiteOper / SitesHelper / IndexerModule）。"""

    def setUp(self):
        m._ACTIVE_PLUGIN = None
        m._EXTRA_DOMAIN_HOSTS.clear()
        m._restore_domain_hook()
        _FakeSiteOper.reset()
        _FakeSitesHelper.added = {}
        _FakeConfigService.values = {"IndexerSites": [1, 5, 6, 7, 8, 7, 3, 91001, 91002], "RssSites": [1, 5, 6, 7, 8, 7, 3]}
        _FakeIndexerModule.get_site_domain = staticmethod(_FakeIndexerModule._ORIG)

        idx_pkg = types.ModuleType("app.modules")
        idx_mod = types.ModuleType("app.modules.indexer")
        idx_mod.IndexerModule = _FakeIndexerModule
        idx_mod.SPIDER_PARSER_CLASSES = {}
        idx_mod._SPECIALIZED_SEARCH_ARGUMENTS = {}
        idx_pkg.indexer = idx_mod

        app_pkg = types.ModuleType("app")
        db_pkg = types.ModuleType("app.db")
        db_oper_pkg = types.ModuleType("app.db.oper")
        db_site_mod = types.ModuleType("app.db.oper.site")
        db_site_mod.SiteOper = _FakeSiteOper
        app_pkg.db = db_pkg
        db_pkg.oper = db_oper_pkg
        db_oper_pkg.site = db_site_mod

        app_app_pkg = types.ModuleType("app.application")
        site_pkg = types.ModuleType("app.application.site")
        sites_mod = types.ModuleType("app.application.site.sites")
        sites_mod.SitesHelper = _FakeSitesHelper
        proto_mod = types.ModuleType("app.application.site.protocol")
        proto_mod.site_domain = lambda u: _FakeIndexerModule.get_site_domain(u)
        obs_mod = types.ModuleType("app.application.site.observation")
        self.observed = []
        obs_mod.report_site_search_page = lambda **kw: self.observed.append(kw)
        cfg_mod = types.ModuleType("app.application.configuration")
        cfg_mod.get_configured_system_config = lambda: _FakeConfigService()
        app_app_pkg.site = site_pkg
        site_pkg.sites = sites_mod
        site_pkg.protocol = proto_mod
        site_pkg.observation = obs_mod
        app_app_pkg.configuration = cfg_mod

        self._mods = {
            "app": app_pkg,
            "app.db": db_pkg,
            "app.db.oper": db_oper_pkg,
            "app.db.oper.site": db_site_mod,
            "app.application": app_app_pkg,
            "app.application.site": site_pkg,
            "app.application.site.sites": sites_mod,
            "app.application.site.protocol": proto_mod,
            "app.application.site.observation": obs_mod,
            "app.application.configuration": cfg_mod,
            "app.modules": idx_pkg,
            "app.modules.indexer": idx_mod,
        }
        self._patcher = patch.dict(sys.modules, self._mods)
        self._patcher.start()
        self.idx_mod = idx_mod

    def tearDown(self):
        self._patcher.stop()
        m._ACTIVE_PLUGIN = None
        m._EXTRA_DOMAIN_HOSTS.clear()
        m._restore_domain_hook()

    def _enable(self):
        p = m.PthdtvSource()
        p.init_plugin({
            "enabled": True,
            "site_mode": True,
            "cookie_tv": "tv_auth=111; tv_sid=a",
            "cookie_movie": "mv_auth=222; mv_sid=b",
        })
        return p

    def test_domain_hook_only_affects_baidubaidu_subdomains(self):
        self.assertEqual(self.idx_mod.IndexerModule.get_site_domain("https://10002.baidubaidu.win/"), "baidubaidu.win")
        p = self._enable()
        self.assertEqual(self.idx_mod.IndexerModule.get_site_domain("https://10002.baidubaidu.win/"), "10002.baidubaidu.win")
        self.assertEqual(self.idx_mod.IndexerModule.get_site_domain("10000.baidubaidu.win"), "10000.baidubaidu.win")
        self.assertEqual(self.idx_mod.IndexerModule.get_site_domain("https://foo.baidubaidu.win/x"), "foo.baidubaidu.win")
        self.assertEqual(self.idx_mod.IndexerModule.get_site_domain("https://m-team.cc/"), "m-team.cc")
        # 幂等重入不套娃
        m._install_domain_hook(self.idx_mod.IndexerModule)
        p.init_plugin({"enabled": True, "site_mode": True, "cookie_tv": "tv_auth=111", "cookie_movie": "mv_auth=222"})
        self.assertEqual(len(_FakeSiteOper.rows), 2)
        self.assertEqual(self.idx_mod.IndexerModule.get_site_domain("https://m-team.cc/"), "m-team.cc")

    def test_get_module_switches_with_site_mode(self):
        p = self._enable()
        self.assertEqual(p.get_module(), {})
        self.assertIn("PthdtvSpider", self.idx_mod.SPIDER_PARSER_CLASSES)
        self.assertEqual(self.idx_mod._SPECIALIZED_SEARCH_ARGUMENTS["PthdtvSpider"], ("keyword", "mtype", "page"))

        p.init_plugin({"enabled": True, "site_mode": False, "cookie_tv": "a=b", "cookie_movie": "c=d"})
        self.assertIn("search_torrents", p.get_module())
        self.assertNotIn("PthdtvSpider", self.idx_mod.SPIDER_PARSER_CLASSES)
        self.assertEqual(self.idx_mod.IndexerModule.get_site_domain("https://10002.baidubaidu.win/"), "baidubaidu.win")

    def test_db_sync_default_active_and_preserves_user_toggle(self):
        p = self._enable()
        tv_row = next(r for r in _FakeSiteOper.rows if r.domain == "10002.baidubaidu.win")
        mv_row = next(r for r in _FakeSiteOper.rows if r.domain == "10000.baidubaidu.win")
        self.assertTrue(tv_row.is_active)
        self.assertTrue(mv_row.is_active)
        self.assertEqual(tv_row.name, "高清剧集网")
        self.assertEqual(mv_row.name, "高清电影网")

        # 已有默认列表原样保留，只追加新 ID
        self.assertEqual(_FakeConfigService.values["IndexerSites"], [1, 5, 6, 7, 8, 7, 3, 91001, 91002, tv_row.id, mv_row.id])
        self.assertEqual(_FakeConfigService.values["RssSites"], [1, 5, 6, 7, 8, 7, 3, tv_row.id, mv_row.id])

        # 用户在「站点管理」手动取消勾选：再次保存插件配置不应覆盖用户的 is_active，但 cookie 同步更新
        _FakeSiteOper().update(tv_row.id, {"is_active": False, "pri": 99})
        p.init_plugin({"enabled": True, "site_mode": True, "cookie_tv": "NEW_CK=1", "cookie_movie": "mv_auth=222"})
        updated = _FakeSiteOper().get_by_domain("10002.baidubaidu.win")
        self.assertFalse(updated.is_active)
        self.assertEqual(updated.pri, 99)
        self.assertEqual(updated.cookie, "NEW_CK=1")
        self.assertEqual(p.get_module(), {})

        # 停用插件：仍处于 active 的 mv 被插件置为 False；用户早已手动取消的 tv 保持 False。
        # 再次启用时只恢复“由插件停用”的 mv，不打扰用户手动取消的 tv。
        p.init_plugin({"enabled": False, "site_mode": True, "cookie_tv": "NEW_CK=1"})
        self.assertFalse(_FakeSiteOper().get_by_domain("10002.baidubaidu.win").is_active)
        self.assertFalse(_FakeSiteOper().get_by_domain("10000.baidubaidu.win").is_active)

        p.init_plugin({"enabled": True, "site_mode": True, "cookie_tv": "NEW_CK=1", "cookie_movie": "mv_auth=222"})
        self.assertFalse(_FakeSiteOper().get_by_domain("10002.baidubaidu.win").is_active)
        self.assertTrue(_FakeSiteOper().get_by_domain("10000.baidubaidu.win").is_active)

        # 用户在站点管理手动取消的，在停用再启用插件后保持取消状态
        _FakeSiteOper().update(tv_row.id, {"is_active": False})
        p.init_plugin({"enabled": False, "site_mode": True})
        p.init_plugin({"enabled": True, "site_mode": True, "cookie_tv": "NEW_CK=1", "cookie_movie": "mv_auth=222"})
        self.assertFalse(_FakeSiteOper().get_by_domain("10002.baidubaidu.win").is_active)
        self.assertTrue(_FakeSiteOper().get_by_domain("10000.baidubaidu.win").is_active)

    def test_spider_search_pagination_filter_and_clean_fields(self):
        p = self._enable()
        calls = []

        def fake_http(site_key, url, referer=None):
            calls.append((site_key, url))
            self.assertNotIn("action=logout", url)
            if site_key == "tv":
                body = (
                    f'<ul>{LI_TV_MULTI}</ul>'
                    '<div class="pg"><strong>1</strong><a href="search.php?mod=forum&amp;searchid=16039&amp;page=2">2</a>'
                    '<a href="search.php?mod=forum&amp;searchid=16039&amp;page=3" class="last">... 3</a></div>'
                ).encode("utf-8")
                return 200, "https://10002.baidubaidu.win/search.php?mod=forum&searchid=16039&searchsubmit=yes", body
            if "page=2" in url:
                body = f"<ul>{LI_MOVIE_NORMAL}{LI_MOVIE_PUA}{LI_NOTICE}</ul>".encode("gb18030")
                return 200, "https://10000.baidubaidu.win/search.php?mod=forum&searchid=3549&page=2", body
            body = f"<ul>{LI_MOVIE_NORMAL}{LI_MOVIE_PUA}{LI_NOTICE}</ul>".encode("gb18030")
            return 200, "https://10000.baidubaidu.win/search.php?mod=forum&searchid=3549&searchsubmit=yes", body

        with patch.object(p, "_http_get", side_effect=fake_http), \
             patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOK")):
            merged = {it["domain"]: it for it in _FakeSitesHelper().get_indexers()}
            # 按勾选站合并后的 site 字典（DB id 对应 10002）传给 IndexerModule 时的形态
            tv_site = next(v for v in merged.values() if v["pthdtv_site_key"] == "tv")
            sp_tv = m.PthdtvSpider(tv_site)
            err1, res1 = sp_tv.search(keyword="末日", mtype=None, page=0)
            self.assertFalse(err1)
            self.assertEqual(len(res1), 1)
            self.assertEqual(self.observed[-1], {"raw_count": 1, "has_more": True})
            # Spider 结果绝不携带 site/site_name/cookie 等字段（由 IndexerModule.__parse_result 注入）
            for k in ("site", "site_name", "site_cookie", "site_ua", "site_proxy", "site_order", "site_downloader", "media_source", "media_id", "tid", "vip"):
                self.assertNotIn(k, res1[0])
            self.assertTrue(res1[0]["enclosure"].startswith("http://127.0.0.1:3001/api/v1/plugin/PthdtvSource/torrent/tv/247524?"))

            # 音乐类型直接跳过
            calls.clear()
            err_m, res_m = sp_tv.search(keyword="歌", mtype="音乐", page=0)
            self.assertEqual((err_m, res_m), (False, []))
            self.assertEqual(calls, [])

            # 空关键词（站点浏览）不发请求
            err_b, res_b = sp_tv.search(keyword=None, page=0)
            self.assertEqual((err_b, res_b), (False, []))
            self.assertEqual(calls, [])

            # 电影站翻页：MP page=1 -> Discuz page=2，复用第 1 页 searchid=3549
            mv_site = next(v for v in merged.values() if v["pthdtv_site_key"] == "movie")
            sp_mv = m.PthdtvSpider(mv_site)
            err2, res2 = sp_mv.search(keyword="生化危机", page=1)
            self.assertFalse(err2)
            self.assertEqual(len(res2), 1)
            self.assertIn("Resident.Evil.2026", res2[0]["title"])
            self.assertTrue(any("searchid=3549" in u and "page=2" in u and "srchtxt=" not in u for _, u in calls), calls)

            # 异步入口走线程池且结果一致
            res_async = asyncio.run(sp_mv.async_search(keyword="生化危机", page=1))
            self.assertEqual(res_async[1][0]["title"], res2[0]["title"])

    def test_parse_has_more_and_page_meta(self):
        h = '<div class="pg"><strong>1</strong><a href="?page=2">2</a><a href="?page=20" class="last">末页</a></div>'
        self.assertTrue(m.parse_has_more(h, 1))
        self.assertFalse(m.parse_has_more(h, 20))
        self.assertIsNone(m.parse_has_more("<html></html>", 1))
        raw, hm = m.parse_page_meta(h + LI_TV_MULTI, 1, 50)
        self.assertEqual(raw, 1)
        self.assertTrue(hm)
        # 无分页栏且满页时保守认为可能有下一页
        many = "".join(LI_TV_MULTI.replace('id="247524"', f'id="{i}"') for i in range(30))
        raw2, hm2 = m.parse_page_meta(many, 1, 30)
        self.assertEqual(raw2, 30)
        self.assertTrue(hm2)

    def test_deactivated_state_survives_restart_and_stop_service_keeps_db(self):
        kv = {}
        with patch.object(m._PluginBase, "get_data", lambda self, key, **kw: kv.get(key), create=True), \
             patch.object(m._PluginBase, "save_data", lambda self, key, value, **kw: kv.__setitem__(key, value), create=True):
            p1 = self._enable()
            # 用户在站点管理里手动勾掉 tv 站
            tv_id = _FakeSiteOper().get_by_domain("10002.baidubaidu.win").id
            _FakeSiteOper().update(tv_id, {"is_active": False})

            # 插件被配置停用 -> 只有仍处于 active 的 movie 站被插件记入停用集
            p1.init_plugin({"enabled": False, "site_mode": True, "cookie_tv": "a=b", "cookie_movie": "c=d"})
            self.assertFalse(_FakeSiteOper().get_by_domain("10000.baidubaidu.win").is_active)

            # 模拟 MP 进程重启（新实例内存为空，但 KV 与 DB 保留）
            p2 = m.PthdtvSource()
            p2.init_plugin({"enabled": True, "site_mode": True, "cookie_tv": "a=b", "cookie_movie": "c=d"})
            self.assertFalse(_FakeSiteOper().get_by_domain("10002.baidubaidu.win").is_active, "用户手动取消的站重启后不应被恢复")
            self.assertTrue(_FakeSiteOper().get_by_domain("10000.baidubaidu.win").is_active, "插件停用的站重启后应自动恢复")

            # stop_service 只清缓存，绝不改数据库 is_active
            rows_before = [(r.domain, r.is_active) for r in _FakeSiteOper.rows]
            p2.stop_service()
            self.assertEqual([(r.domain, r.is_active) for r in _FakeSiteOper.rows], rows_before)

    def test_spider_test_connection(self):
        p = self._enable()
        merged = _FakeSitesHelper().get_indexers()
        tv_site = next(v for v in merged if v["pthdtv_site_key"] == "tv")
        seen = []

        def ok_http(site_key, url, referer=None):
            seen.append(url)
            return 200, url, '<html><body><a href="member.php?mod=logging&amp;action=logout">退出</a></body></html>'.encode("utf-8")

        with patch.object(p, "_http_get", side_effect=ok_http):
            ok, msg = m.PthdtvSpider(tv_site).test_connection()
            self.assertTrue(ok, msg)
            self.assertTrue(seen[0].endswith("forum.php"))

        def bad_http(site_key, url, referer=None):
            return 200, "https://10002.baidubaidu.win/member.php?mod=logging&action=login", "<html>登录</html>".encode("utf-8")

        with patch.object(p, "_http_get", side_effect=bad_http):
            ok2, msg2 = m.PthdtvSpider(tv_site).test_connection()
            self.assertFalse(ok2)
            self.assertIn("Cookie", msg2)

    def test_site_rows_downloader_bt_default_and_user_override_preserved(self):
        p = self._enable()
        rows = list(_FakeSiteOper.rows)
        self.assertTrue(rows)
        self.assertTrue(all(r.downloader == "bt" for r in rows))

        # 用户在站点管理手动把某站改成其它下载器：插件保存配置不能覆盖
        _FakeSiteOper().update(rows[0].id, {"downloader": "custom-dl"})
        # 老版本已存在的行 downloader 为 NULL/空：补默认 bt
        _FakeSiteOper().update(rows[1].id, {"downloader": None})
        p.init_plugin({"enabled": True, "site_mode": True, "cookie_tv": "a=b", "cookie_movie": "c=d"})
        self.assertEqual(_FakeSiteOper.rows[0].downloader, "custom-dl")
        self.assertEqual(_FakeSiteOper.rows[1].downloader, "bt")

    def test_resource_download_event_routes_own_sites_to_bt(self):
        p = self._enable()

        def make_event(site_name, enclosure="", explicit_dl=None, site_dl="bt", save_path=None):
            torrent = types.SimpleNamespace(site_name=site_name, enclosure=enclosure, site_downloader=site_dl)
            ctx = types.SimpleNamespace(torrent_info=torrent)
            data = types.SimpleNamespace(
                context=ctx,
                downloader=explicit_dl,
                options={"save_path": save_path, "userid": "u"},
                cancel=False,
            )
            return m.Event(event_data=data), data

        # 1) 手动弹窗把 site_downloader 置 None、data.downloader=None -> 兜底为 bt，save_path 指向 /downloads/qb2
        ev, data = make_event("高清剧集网", site_dl=None)
        p.on_resource_download(ev)
        self.assertEqual(data.context.torrent_info.site_downloader, "bt")
        self.assertEqual(data.options["save_path"], "/downloads/qb2")

        # 2) 用户在弹窗手选了非 bt 的下载器 -> 尊重手选，不改下载器与目录
        ev2, data2 = make_event("高清电影网", explicit_dl="pt", site_dl=None)
        p.on_resource_download(ev2)
        self.assertIsNone(data2.context.torrent_info.site_downloader)
        self.assertIsNone(data2.options["save_path"])

        # 3) 订阅 / 其它站点（如馒头 PT）不受影响
        ev3, data3 = make_event("馒头", explicit_dl=None, site_dl="pt")
        p.on_resource_download(ev3)
        self.assertEqual(data3.context.torrent_info.site_downloader, "pt")
        self.assertIsNone(data3.options["save_path"])

        # 4) 插件源模式 enclosure 匹配本插件回调 URL，也兜底；已落在 /downloads/qb2 子目录的自定义路径不改
        ev4, data4 = make_event("自定义名字", enclosure="http://127.0.0.1:3001/api/v1/plugin/PthdtvSource/torrent/tv/1?r=x", site_dl=None, save_path="/downloads/qb2/国漫")
        p.on_resource_download(ev4)
        self.assertEqual(data4.context.torrent_info.site_downloader, "bt")
        self.assertEqual(data4.options["save_path"], "/downloads/qb2/国漫")

        # 5) 插件未启用时不处理
        p._enabled = False
        ev5, data5 = make_event("高清剧集网", site_dl=None)
        p.on_resource_download(ev5)
        self.assertIsNone(data5.context.torrent_info.site_downloader)
        p._enabled = True

        # 6) 非本插件 BT 站（动漫花园 site_downloader='bt'）订阅/全局搜索 save_path=None -> 改到 /downloads/qb2
        ev6, data6 = make_event("动漫花园", site_dl="bt", save_path=None)
        p.on_resource_download(ev6)
        self.assertEqual(data6.context.torrent_info.site_downloader, "bt")
        self.assertEqual(data6.options["save_path"], "/downloads/qb2")

        # 7) 非本插件 BT 站默认 save_path 指向 /downloads/qb1/动画电影（8079 未挂载 qb1）-> 等价平移到 /downloads/qb2/动画电影
        ev7, data7 = make_event("动漫花园", site_dl="bt", save_path="/downloads/qb1/动画电影")
        p.on_resource_download(ev7)
        self.assertEqual(data7.context.torrent_info.site_downloader, "bt")
        self.assertEqual(data7.options["save_path"], "/downloads/qb2/动画电影")

        # 7b) 精确指向 /downloads/qb1 根目录 -> /downloads/qb2
        ev7b, data7b = make_event("动漫花园", site_dl="bt", save_path="/downloads/qb1/")
        p.on_resource_download(ev7b)
        self.assertEqual(data7b.options["save_path"], "/downloads/qb2")

        # 8) 非本插件 PT 站 save_path=/downloads/qb1/外语电影 -> 保持 qb1 不动
        ev8, data8 = make_event("馒头", site_dl="pt", save_path="/downloads/qb1/外语电影")
        p.on_resource_download(ev8)
        self.assertEqual(data8.context.torrent_info.site_downloader, "pt")
        self.assertEqual(data8.options["save_path"], "/downloads/qb1/外语电影")

        # 9) 手动下载 /api/v1/download/ 把 site_downloader 清空且 downloader=None：
        #    通过 torrent.site（站点 ID）查 DB 站点配置回捞 bt（针对非本插件 BT 站）
        _FakeSiteOper.reset()
        row = _FakeRow(id=55, name="MiKan", domain="mikan.test", downloader="bt")
        _FakeSiteOper.rows.append(row)
        p._site_mode_parts = lambda: (None, None, _FakeSiteOper)
        ev9, data9 = make_event("MiKan", site_dl=None, save_path=None)
        data9.context.torrent_info.site = 55
        p.on_resource_download(ev9)
        self.assertEqual(data9.context.torrent_info.site_downloader, "bt")
        self.assertEqual(data9.options["save_path"], "/downloads/qb2")

        # 10) 用户在弹窗显式手选 downloader='bt'，即便站点是 PT 站也改写到 /downloads/qb2
        ev10, data10 = make_event("馒头", explicit_dl="bt", site_dl=None, save_path=None)
        p.on_resource_download(ev10)
        self.assertEqual(data10.context.torrent_info.site_downloader, "bt")
        self.assertEqual(data10.options["save_path"], "/downloads/qb2")

        # 11) 显式指定的自定义保存子目录（非 qb1 根）不被覆盖
        ev11, data11 = make_event("动漫花园", site_dl="bt", save_path="/downloads/custom_keep")
        p.on_resource_download(ev11)
        self.assertEqual(data11.context.torrent_info.site_downloader, "bt")
        self.assertEqual(data11.options["save_path"], "/downloads/custom_keep")

        # 12) MP v3.4 手动弹窗把用户手选的下载器写进 torrent.site_downloader（data.downloader=None）：
        #     本插件站点也必须尊重手选，不改回 bt、不改目录
        ev12, data12 = make_event("高清剧集网", explicit_dl=None, site_dl="pt", save_path="/downloads/qb1/剧集")
        p.on_resource_download(ev12)
        self.assertEqual(data12.context.torrent_info.site_downloader, "pt")
        self.assertEqual(data12.options["save_path"], "/downloads/qb1/剧集")

        # 13) 手选/站点默认 bt 时保持 bt，并按 bt 规则把 qb1 路径平移到 qb2
        ev13, data13 = make_event("高清电影网", explicit_dl=None, site_dl="bt", save_path="/downloads/qb1/电影")
        p.on_resource_download(ev13)
        self.assertEqual(data13.context.torrent_info.site_downloader, "bt")
        self.assertEqual(data13.options["save_path"], "/downloads/qb2/电影")

        # 14) 弹窗把 site_downloader 清空（None）但站点管理行仍配置非 bt 下载器：
        #     按 torrent.site 回查站点行并写回该下载器，不改目录
        _FakeSiteOper.reset()
        row14 = _FakeRow(id=56, name="高清剧集网", domain="tv.test", downloader="custom-dl")
        _FakeSiteOper.rows.append(row14)
        p._site_mode_parts = lambda: (None, None, _FakeSiteOper)
        ev14, data14 = make_event("高清剧集网", explicit_dl=None, site_dl=None, save_path="/downloads/qb1/剧集")
        data14.context.torrent_info.site = 56
        p.on_resource_download(ev14)
        self.assertEqual(data14.context.torrent_info.site_downloader, "custom-dl")
        self.assertEqual(data14.options["save_path"], "/downloads/qb1/剧集")

        # 15) 同上但站点行仍为 bt：保持默认 bt 路由，并把 qb1 路径平移到 qb2
        _FakeSiteOper.reset()
        row15 = _FakeRow(id=57, name="高清电影网", domain="movie.test", downloader="bt")
        _FakeSiteOper.rows.append(row15)
        ev15, data15 = make_event("高清电影网", explicit_dl=None, site_dl=None, save_path="/downloads/qb1/电影")
        data15.context.torrent_info.site = 57
        p.on_resource_download(ev15)
        self.assertEqual(data15.context.torrent_info.site_downloader, "bt")
        self.assertEqual(data15.options["save_path"], "/downloads/qb2/电影")


    def test_cookie_source_prefers_site_row_and_syncs_on_digest_change(self):
        kv = {}
        with patch.object(m._PluginBase, "get_data", lambda self, key, **kw: kv.get(key), create=True), \
             patch.object(m._PluginBase, "save_data", lambda self, key, value, **kw: kv.__setitem__(key, value), create=True):
            p = self._enable()
            tv_row = next(r for r in _FakeSiteOper.rows if r.name == "高清剧集网")
            plugin_cookie = tv_row.cookie
            self.assertTrue(plugin_cookie)
            self.assertEqual(p._effective_cookie("tv"), plugin_cookie)
            self.assertEqual(p._cookie_hashes.get("tv"), m._cookie_digest(plugin_cookie))

            # 用户在站点管理里手改 Cookie：插件 Cookie 未变时再次保存配置不得覆盖
            _FakeSiteOper().update(tv_row.id, {"cookie": "row_tv=9; row_sid=8"})
            p2 = m.PthdtvSource()
            p2.init_plugin({"enabled": True, "site_mode": True, "cookie_tv": plugin_cookie, "cookie_movie": "c=d"})
            self.assertEqual(tv_row.cookie, "row_tv=9; row_sid=8")
            self.assertEqual(p2._effective_cookie("tv"), "row_tv=9; row_sid=8")

            # 插件 Cookie 变了：覆盖同步站点行并更新摘要
            p3 = m.PthdtvSource()
            p3.init_plugin({"enabled": True, "site_mode": True, "cookie_tv": "plugin_tv=3; tv_sid=b", "cookie_movie": "c=d"})
            self.assertEqual(tv_row.cookie, "plugin_tv=3; tv_sid=b")
            self.assertEqual(p3._cookie_hashes.get("tv"), m._cookie_digest("plugin_tv=3; tv_sid=b"))

            # 运行时 _get_session 使用生效 Cookie（站点行值优先）
            _FakeSiteOper().update(tv_row.id, {"cookie": "row_tv=9; row_sid=8"})

            class _CookieJar:
                def __init__(self):
                    self.calls = []

                def set(self, k, v, domain=None):
                    self.calls.append((k, v, domain))

            class _Sess:
                def __init__(self):
                    self.headers = {}
                    self.cookies = _CookieJar()

                def close(self):
                    pass

            with patch.dict(sys.modules, {"requests": types.SimpleNamespace(Session=_Sess)}):
                sess = p3._get_session("tv")
            self.assertEqual(sess.cookies.calls[0][:2], ("row_tv", "9"))

    def test_domain_change_reuses_row_and_deactivates_stale(self):
        kv = {}
        with patch.object(m._PluginBase, "get_data", lambda self, key, **kw: kv.get(key), create=True), \
             patch.object(m._PluginBase, "save_data", lambda self, key, value, **kw: kv.__setitem__(key, value), create=True):
            p = self._enable()
            tv_row = next(r for r in _FakeSiteOper.rows if r.name == "高清剧集网")
            old_id = tv_row.id
            old_domain = tv_row.domain
            new_base = "https://newtv.baidubaidu.win"
            p.init_plugin({"enabled": True, "site_mode": True, "tv_base": new_base,
                           "cookie_tv": tv_row.cookie, "cookie_movie": "c=d"})
            self.assertEqual(len([r for r in _FakeSiteOper.rows if r.name == "高清剧集网"]), 1, "改域名不应新增第二条同名站点")
            self.assertEqual(tv_row.id, old_id)
            self.assertEqual(tv_row.domain, "newtv.baidubaidu.win")
            self.assertEqual(tv_row.url, new_base + "/")
            self.assertTrue(tv_row.is_active)

            stale = _FakeRow(id=777, name="高清剧集网", domain=old_domain, url="https://" + old_domain + "/",
                             is_active=True, pri=10, cookie="", downloader="bt")
            _FakeSiteOper.rows.append(stale)
            p.init_plugin({"enabled": True, "site_mode": True, "tv_base": new_base,
                           "cookie_tv": tv_row.cookie, "cookie_movie": "c=d"})
            self.assertFalse(stale.is_active)
            self.assertIn(old_domain, p._deactivated_by_us)

    def test_domain_change_reuse_prefers_active_row_over_stale_duplicate(self):
        kv = {}
        with patch.object(m._PluginBase, "get_data", lambda self, key, **kw: kv.get(key), create=True), \
             patch.object(m._PluginBase, "save_data", lambda self, key, value, **kw: kv.__setitem__(key, value), create=True):
            p0 = self._enable()
            tv0 = next(r for r in _FakeSiteOper.rows if r.name == "高清剧集网")
            default_tv_domain = tv0.domain
            default_tv_base = m.SITES["tv"]["default_base"]
            # 历史库里的同名重复行：id=50 旧域名（排在前面），id=100 当前域名 active
            _FakeSiteOper.reset()
            _FakeSiteOper.next_id = 200
            _FakeSiteOper.rows.append(_FakeRow(
                id=50, name="高清剧集网", domain="oldtv.baidubaidu.win",
                url="https://oldtv.baidubaidu.win/", is_active=True, pri=3,
                cookie="stale_cookie=1", downloader="bt",
            ))
            _FakeSiteOper.rows.append(_FakeRow(
                id=100, name="高清剧集网", domain=default_tv_domain,
                url=default_tv_base + "/", is_active=True, pri=10,
                cookie="old_plugin_cookie=1", downloader="bt",
            ))
            plugin_cookie = "plugin_tv=1"
            p1 = m.PthdtvSource()
            p1.init_plugin({"enabled": True, "site_mode": True, "cookie_tv": plugin_cookie, "cookie_movie": "mv_cookie=1"})
            active_row = _FakeSiteOper().get(100)
            self.assertEqual(active_row.cookie, plugin_cookie)
            self.assertEqual(active_row.domain, default_tv_domain)
            self.assertFalse(_FakeSiteOper().get(50).is_active, "首次同步应停用同名残留 id=50")
            self.assertIn("oldtv.baidubaidu.win", p1._deactivated_by_us)

            # 改 tv_base：按名称复用行必须选 active 的 id=100，不能选到历史残留 id=50（否则 cookie 会沿用过期值）
            new_base = "https://newtv.baidubaidu.win"
            p2 = m.PthdtvSource()
            p2.init_plugin({"enabled": True, "site_mode": True, "tv_base": new_base,
                            "cookie_tv": plugin_cookie, "cookie_movie": "mv_cookie=1"})
            self.assertEqual(p2._site_ids.get("tv"), 100, "应复用 active 的现存行")
            self.assertEqual(active_row.domain, "newtv.baidubaidu.win")
            self.assertEqual(active_row.url, new_base + "/")
            self.assertTrue(active_row.is_active)
            stale_row = _FakeSiteOper().get(50)
            self.assertFalse(stale_row.is_active)
            self.assertEqual(stale_row.domain, "oldtv.baidubaidu.win")
            self.assertEqual(p2._effective_cookie("tv"), plugin_cookie, "生效 Cookie 不能是残留行的过期值")

    def test_teardown_deactivates_rows_matched_by_hostname(self):
        kv = {}
        with patch.object(m._PluginBase, "get_data", lambda self, key, **kw: kv.get(key), create=True), \
             patch.object(m._PluginBase, "save_data", lambda self, key, value, **kw: kv.__setitem__(key, value), create=True):
            p = self._enable()
            tv_row = next(r for r in _FakeSiteOper.rows if r.name == "高清剧集网")
            _FakeSiteOper().update(tv_row.id, {"name": "自定义剧集", "domain": "weird.example"})
            p.init_plugin({"enabled": False, "site_mode": True, "cookie_tv": tv_row.cookie, "cookie_movie": "c=d"})
            self.assertFalse(tv_row.is_active)
            self.assertIn("weird.example", p._deactivated_by_us)

    def test_stop_service_keeps_parser_without_db_change(self):
        p = self._enable()
        self.assertIn("PthdtvSpider", self.idx_mod.SPIDER_PARSER_CLASSES)
        self.assertIs(m._ACTIVE_PLUGIN, p)
        rows_before = [(r.domain, r.is_active) for r in _FakeSiteOper.rows]
        p.stop_service()
        # 停用路径（remove_plugin）下站点行仍 active：保留 parser 注册，避免宿主落到通用 SiteSpider；
        # 活动实例已置空，PthdtvSpider.search 会明确报错且不发请求。
        self.assertIn("PthdtvSpider", self.idx_mod.SPIDER_PARSER_CLASSES)
        self.assertIn("PthdtvSpider", self.idx_mod._SPECIALIZED_SEARCH_ARGUMENTS)
        self.assertIsNone(m._ACTIVE_PLUGIN)
        self.assertEqual([(r.domain, r.is_active) for r in _FakeSiteOper.rows], rows_before)
        merged = _FakeSitesHelper().get_indexers()
        tv_site = next(v for v in merged if v["pthdtv_site_key"] == "tv")
        with patch.object(p, "_http_get", side_effect=AssertionError("停用后不得发请求")):
            sp = m.PthdtvSpider(tv_site)
            err, res = sp.search(keyword="末日", page=0)
        self.assertTrue(err)
        self.assertEqual(res, [])
        self.assertIn("未在站点管理模式下启用", sp.error_detail or "")

    def test_teardown_deactivates_rows_matched_by_name_or_domain_only(self):
        kv = {}
        with patch.object(m._PluginBase, "get_data", lambda self, key, **kw: kv.get(key), create=True), \
             patch.object(m._PluginBase, "save_data", lambda self, key, value, **kw: kv.__setitem__(key, value), create=True):
            p = self._enable()
            tv_row = next(r for r in _FakeSiteOper.rows if r.name == "高清剧集网")
            mv_row = next(r for r in _FakeSiteOper.rows if r.name == "高清电影网")
            # 仅站点名命中：domain 与 url 都改成无关域名，只能靠 name 分支停用
            _FakeSiteOper().update(tv_row.id, {
                "name": "高清剧集网",
                "domain": "weird-name.example",
                "url": "https://weird-name.example/",
            })
            # 仅 domain 命中：name 改掉、url 指向无关主机，但 domain 仍是当前站点的 domain key
            mv_key = m._resolve_site_domain_key(m.SITES["movie"]["default_base"])
            _FakeSiteOper().update(mv_row.id, {
                "name": "自定义电影",
                "domain": mv_key,
                "url": "https://unrelated-host.example/",
            })
            p.init_plugin({"enabled": False, "site_mode": True, "cookie_tv": tv_row.cookie, "cookie_movie": mv_row.cookie})
            self.assertFalse(tv_row.is_active, "站名命中（名在 SITE_LABELS）应被停用")
            self.assertFalse(mv_row.is_active, "domain key 命中应被停用")
            self.assertIn("weird-name.example", p._deactivated_by_us)
            self.assertIn(mv_key, p._deactivated_by_us)

    def test_reload_domain_hook_unwraps_old_wrapper(self):
        def real_orig(url):
            return "orig:" + m._extract_hostname(url)

        def old_wrapper(url):
            return "old:" + m._extract_hostname(url)

        old_wrapper._pthdtv_orig = real_orig
        m._PATCHED_DOMAIN_OWNER = None
        m._ORIG_GET_SITE_DOMAIN = None
        self.idx_mod.IndexerModule.get_site_domain = staticmethod(old_wrapper)
        m._install_domain_hook(self.idx_mod.IndexerModule)
        self.assertIs(m._ORIG_GET_SITE_DOMAIN, real_orig, "重载后必须解包到真正的原函数")
        self.assertEqual(self.idx_mod.IndexerModule.get_site_domain("https://m-team.cc/"), "orig:m-team.cc")
        m._EXTRA_DOMAIN_HOSTS.add("foo.baidubaidu.win")
        self.assertEqual(self.idx_mod.IndexerModule.get_site_domain("https://foo.baidubaidu.win/"), "foo.baidubaidu.win")

    def test_clone_instance_falls_back_to_plugin_source_mode(self):
        p = self._enable()
        tv_row = next(r for r in _FakeSiteOper.rows if r.name == "高清剧集网")
        rows_before = [(r.domain, r.is_active, r.cookie) for r in _FakeSiteOper.rows]
        c = m.PthdtvSource()
        c.is_clone = True
        c.init_plugin({"enabled": True, "site_mode": True, "cookie_tv": "clone=1", "cookie_movie": "clone=2"})
        self.assertFalse(c._site_mode)
        self.assertIn("search_torrents", c.get_module())
        self.assertIs(m._ACTIVE_PLUGIN, p)
        self.assertIn("PthdtvSpider", self.idx_mod.SPIDER_PARSER_CLASSES)
        self.assertEqual(self.idx_mod.IndexerModule.get_site_domain(m.SITES["tv"]["default_base"] + "/"), tv_row.domain)
        self.assertEqual([(r.domain, r.is_active, r.cookie) for r in _FakeSiteOper.rows], rows_before)
        c.stop_service()
        self.assertIs(m._ACTIVE_PLUGIN, p, "分身停止不得摘掉本体的注册")
        self.assertIn("PthdtvSpider", self.idx_mod.SPIDER_PARSER_CLASSES)
        self.assertEqual([(r.domain, r.is_active, r.cookie) for r in _FakeSiteOper.rows], rows_before)

    def test_spider_mtype_routing_and_http_error_not_cached(self):
        p = self._enable()
        merged = _FakeSitesHelper().get_indexers()
        tv_site = next(v for v in merged if v["pthdtv_site_key"] == "tv")
        mv_site = next(v for v in merged if v["pthdtv_site_key"] == "movie")
        with patch.object(p, "_http_get", side_effect=AssertionError("类型不匹配不应发起请求")):
            self.assertEqual(m.PthdtvSpider(tv_site).search(keyword="片", mtype="电影", page=0), (False, []))
            self.assertEqual(m.PthdtvSpider(mv_site).search(keyword="片", mtype="电视剧", page=0), (False, []))

        with patch.object(p, "_http_get", return_value=(503, "https://x/search.php", b"busy")):
            sp = m.PthdtvSpider(tv_site)
            err, res = sp.search(keyword="末日", page=0)
        self.assertTrue(err)
        self.assertEqual(res, [])
        self.assertIn("503", sp.error_detail or "")
        self.assertEqual(p._search_cache, {})

        base = m.SITES["tv"]["default_base"]
        with patch.object(p, "_http_get", return_value=(200, base + "/member.php?mod=register", b"<html>reg</html>")):
            sp2 = m.PthdtvSpider(tv_site)
            err2, res2 = sp2.search(keyword="末日", page=0)
        self.assertTrue(err2)
        self.assertIn("Cookie", sp2.error_detail or "")
        self.assertEqual(p._search_cache, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
