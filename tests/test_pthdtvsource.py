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

        def fake_get(site_key, url, referer=None):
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

        def fake_get_magnet(site_key, url, referer=None):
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

        with patch.object(p, "_http_get", side_effect=fake_get), \
             patch.object(p, "_callback_base_url", return_value=("http://127.0.0.1:3001", "TOKEN")):
            resp = p.api_torrent("movie", "79129", **_signed_api_args(p, "movie", "79129"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.media_type, "application/x-bittorrent")
        self.assertTrue(m.is_valid_torrent_bytes(resp.body))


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
