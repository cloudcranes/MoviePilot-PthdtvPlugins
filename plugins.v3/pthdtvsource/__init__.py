"""
MoviePilot v3 插件：高清剧集网（PTHDTV）与高清电影网资源源。

接入方式：通过 `get_module()` 暴露 `search_torrents` / `async_search_torrents`，
与 PT 站结果合并参与 MP 手动搜索与订阅搜索；MP 决定下载某条资源时，再回调插件
`get_api()` 暴露的接口，实时进帖子页取新鲜签名附件（.torrent）或磁力链接。
"""
from __future__ import annotations

import hashlib
import html
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urljoin, urlparse, parse_qsl

# ---------- 宿主运行时导入（带离线测试回退，不引入额外第三方依赖） ----------

try:
    from app.plugins import _PluginBase  # type: ignore
except Exception:  # pragma: no cover - 离线单测环境
    class _PluginBase:  # type: ignore[no-redef]
        """离线测试用最小基类桩。"""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def get_config(self) -> dict:
            return {}

        def update_config(self, config: dict) -> None:
            self._offline_config = config

try:
    from app.sdk.media import TorrentInfo  # type: ignore
except Exception:
    try:
        from app.domain.context import TorrentInfo  # type: ignore
    except Exception:  # pragma: no cover - 离线单测环境
        @dataclass
        class TorrentInfo:  # type: ignore[no-redef]
            """离线测试用 TorrentInfo 数据结构（字段与宿主一致）。"""

            site: Optional[int] = None
            site_name: Optional[str] = None
            site_cookie: Optional[str] = None
            site_ua: Optional[str] = None
            site_proxy: bool = False
            site_order: int = 0
            site_downloader: Optional[str] = None
            title: Optional[str] = None
            description: Optional[str] = None
            media_source: Any = None
            media_id: Optional[str] = None
            enclosure: Optional[str] = None
            page_url: Optional[str] = None
            size: float = 0.0
            seeders: int = 0
            peers: int = 0
            grabs: int = 0
            pubdate: Optional[str] = None
            date_elapsed: Optional[str] = None
            freedate: Optional[str] = None
            uploadvolumefactor: Optional[float] = None
            downloadvolumefactor: Optional[float] = None
            hit_and_run: bool = False
            labels: list = field(default_factory=list)
            pri_order: int = 0
            category: Optional[str] = None
            search_resource_id: Optional[str] = None

try:
    from fastapi import Response  # type: ignore
except Exception:  # pragma: no cover - 离线单测环境
    class Response:  # type: ignore[no-redef]
        """离线测试用最小 Response 对象。"""

        def __init__(self, content: bytes = b"", status_code: int = 200, media_type: str = "") -> None:
            self.body = content
            self.status_code = status_code
            self.media_type = media_type

try:
    from app.sdk.logging import logger  # type: ignore
except Exception:
    import logging

    logger = logging.getLogger("PthdtvSource")  # noqa: F401


# ---------- 站点常量与正则 ----------

PLUGIN_VERSION = "1.0.0"
PLUGIN_ID_DEFAULT = "PthdtvSource"

SITES: Dict[str, Dict[str, str]] = {
    "tv": {
        "label": "高清剧集网",
        "default_base": "https://10002.baidubaidu.win",
        "encoding": "utf-8",
        "category": "电视剧",
        "site_order": "10",
    },
    "movie": {
        "label": "高清电影网",
        "default_base": "https://10000.baidubaidu.win",
        "encoding": "gb18030",
        "category": "电影",
        "site_order": "11",
    },
}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_TRACKERS = [
    "http://tracker.opentrackr.org:1337/announce",
    "https://tracker.openbittorrent.com:443/announce",
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
]

# 大小在标题末尾，如 " 46.22GB"、" 4.09GB "、老帖的 " 9.21G"
_RE_SIZE_TAIL = re.compile(r"\s+(\d+(?:\.\d+)?)\s*(TB|GB|MB|KB|T|G|M|K)\s*$", re.I)
# 乱码特征：GBK 被误解码产生的私用区字符 U+E000..U+F8FF 或替换符 U+FFFD
_RE_MOJIBAKE = re.compile(r"[-�]")
# 正常发布标题至少要带年份或清晰度特征之一（乱码截断帖两者通常都没有）
_RE_QUALITY_HINT = re.compile(r"(?:19|20)\d{2}|2160p|1080p|720p|4K|8K|BluRay|WEB-DL", re.I)
_RE_TID_QS = re.compile(r"[?&]tid=(\d+)")
_RE_TID_HTML = re.compile(r"(?:^|/)(\d+)(?:_\d+)?\.html(?:[?#]|$)")
_RE_ATTACHMENT = re.compile(r"""href\s*=\s*["']([^"']*mod=attachment[^"']*)["']""", re.I)
_RE_TORRENT_AID = re.compile(r"torrent_info(?::|%3A)info[^\"'\s<>]*?aid=(\d+)", re.I)
_RE_MAGNET = re.compile(r"""magnet:\?[^\s"'<>\\]+""")
_RE_BT1_HASH = re.compile(r"^urn:btih:([0-9a-fA-F]{40})$", re.I)
_RE_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})")
_RE_DESC_TITLE = re.compile(r"◎\s*标\s*题\s*([^\n◎]+)")
_RE_DESC_ORIG = re.compile(r"◎\s*片\s*名\s*([^\n◎]+)")

_SIZE_MULT = {
    "K": 1024,
    "KB": 1024,
    "M": 1024 ** 2,
    "MB": 1024 ** 2,
    "G": 1024 ** 3,
    "GB": 1024 ** 3,
    "T": 1024 ** 4,
    "TB": 1024 ** 4,
}


# ---------- 纯函数：bencode（用于安全注入公共 tracker，不改 infohash） ----------

def bencode(obj: Any) -> bytes:
    """极简 bencode 编码（仅处理种子常见的整数、字节串、列表、字典）。"""
    if isinstance(obj, bool):
        raise TypeError("bencode 不支持 bool")
    if isinstance(obj, int):
        return b"i" + str(obj).encode("ascii") + b"e"
    if isinstance(obj, bytes):
        return str(len(obj)).encode("ascii") + b":" + obj
    if isinstance(obj, str):
        raw = obj.encode("utf-8")
        return str(len(raw)).encode("ascii") + b":" + raw
    if isinstance(obj, (list, tuple)):
        return b"l" + b"".join(bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        out = bytearray(b"d")
        for key in sorted(obj.keys()):
            kb = key.encode("utf-8") if isinstance(key, str) else bytes(key)
            out += str(len(kb)).encode("ascii") + b":" + kb
            out += bencode(obj[key])
        out += b"e"
        return bytes(out)
    raise TypeError(f"不支持的 bencode 类型：{type(obj)!r}")


def bdecode(data: bytes) -> Any:
    """极简 bencode 解码；格式不合法时抛 ValueError。"""
    pos = 0
    n = len(data)

    def _parse() -> Any:
        nonlocal pos
        if pos >= n:
            raise ValueError("bencode 数据提前结束")
        ch = data[pos:pos + 1]
        if ch == b"i":
            end = data.find(b"e", pos)
            if end < 0:
                raise ValueError("整数缺少结束符")
            raw = data[pos + 1:end]
            if not re.fullmatch(rb"-?\d+", raw):
                raise ValueError("非法整数")
            pos = end + 1
            return int(raw)
        if ch == b"l":
            pos += 1
            items = []
            while pos < n and data[pos:pos + 1] != b"e":
                items.append(_parse())
            if pos >= n:
                raise ValueError("列表缺少结束符")
            pos += 1
            return items
        if ch == b"d":
            pos += 1
            d: Dict[bytes, Any] = {}
            while pos < n and data[pos:pos + 1] != b"e":
                key = _parse()
                if not isinstance(key, bytes):
                    raise ValueError("字典键必须是字符串")
                d[key] = _parse()
            if pos >= n:
                raise ValueError("字典缺少结束符")
            pos += 1
            return d
        if b"0" <= ch <= b"9":
            colon = data.find(b":", pos)
            if colon < 0:
                raise ValueError("字节串缺少冒号")
            raw_len = data[pos:colon]
            if not raw_len.isdigit():
                raise ValueError("非法字节串长度")
            length = int(raw_len)
            start = colon + 1
            if start + length > n:
                raise ValueError("字节串长度越界")
            pos = start + length
            return data[start:pos]
        raise ValueError("无法识别的 bencode 标记")

    obj = _parse()
    if pos != n:
        raise ValueError("bencode 尾部存在多余字节")
    return obj


def is_valid_torrent_bytes(data: bytes) -> bool:
    """校验一段字节是否为含 info 字典的有效 .torrent。"""
    if not data or data[:1] != b"d":
        return False
    try:
        obj = bdecode(data)
    except Exception:
        return False
    return isinstance(obj, dict) and isinstance(obj.get(b"info"), dict)


def infohash_hex(torrent_bytes: bytes) -> str:
    """计算种子 info 字典的 SHA1（hex）。"""
    pos = 0
    n = len(torrent_bytes)

    def _raw() -> bytes:
        nonlocal pos
        ch = torrent_bytes[pos:pos + 1]
        if ch == b"i":
            end = torrent_bytes.index(b"e", pos) + 1
            raw = torrent_bytes[pos:end]
            pos = end
            return raw
        if ch in (b"l", b"d"):
            start = pos
            pos += 1
            while pos < n and torrent_bytes[pos:pos + 1] != b"e":
                _raw()
            pos += 1
            return torrent_bytes[start:pos]
        colon = torrent_bytes.index(b":", pos)
        length = int(torrent_bytes[pos:colon])
        end = colon + 1 + length
        raw = torrent_bytes[pos:end]
        pos = end
        return raw

    if torrent_bytes[:1] != b"d":
        raise ValueError("不是 bencode 字典")
    pos = 1
    info_raw = None
    while pos < n and torrent_bytes[pos:pos + 1] != b"e":
        key = bdecode(_raw())
        val_raw = _raw()
        if key == b"info":
            info_raw = val_raw
    if info_raw is None:
        raise ValueError("缺少 info 键")
    return hashlib.sha1(info_raw).hexdigest()


def inject_announce_list(torrent_bytes: bytes, extra_trackers: List[str]) -> bytes:
    """
    向种子顶层追加 `announce-list`（不影响 info 字典，因此 infohash 完全不变），
    绕开已挂掉的官方 tracker，让下载器直接走公共 tracker / DHT。
    """
    obj = bdecode(torrent_bytes)
    if not isinstance(obj, dict) or b"info" not in obj:
        raise ValueError("无效的 .torrent 内容")
    original_announce = obj.get(b"announce", b"")
    announce_str = original_announce.decode("utf-8", "ignore") if isinstance(original_announce, bytes) else ""
    # 去重并保序；官方失效 tracker 放最后当兜底，公共 tracker 放前面优先连
    tiers: List[bytes] = []
    for tr in list(extra_trackers or []) + ([announce_str] if announce_str else []):
        tr = (tr or "").strip()
        if tr and tr.encode("utf-8") not in tiers:
            tiers.append(tr.encode("utf-8"))
    if tiers:
        obj[b"announce-list"] = [[t] for t in tiers]
    return bencode(obj)


# ---------- 纯函数：URL / 标题 / 磁力解析 ----------

def encode_query(keyword: str, encoding: str) -> str:
    """按目标站点字符集对搜索词做百分号编码（电影站必须 GBK）。"""
    return quote((keyword or "").strip().encode(encoding, errors="ignore"))


def discuz_page(page: Any) -> int:
    """
    把 MP 的页码参数映射为 Discuz 的 1 起始页码。
    MP 首次请求传 page=0（部分场景从 page=1 开始），两者都对应第 1 页；page=2 对应第 2 页。
    """
    try:
        p = int(page or 0)
    except (TypeError, ValueError):
        p = 0
    return 1 if p <= 1 else p


def search_first_url(base_url: str, keyword: str, encoding: str) -> str:
    """首次搜索 URL（服务端会 302 到带 searchid 的地址，客户端需跟随重定向）。"""
    base = base_url.rstrip("/")
    return f"{base}/search.php?mod=forum&srchtxt={encode_query(keyword, encoding)}&searchsubmit=yes"


def search_page_url(base_url: str, searchid: str, page_num: int) -> str:
    """已拿到 searchid 后的分页 URL（分页参数拼在 searchsubmit=yes 之后）。"""
    base = base_url.rstrip("/")
    return (
        f"{base}/search.php?mod=forum&searchid={quote(str(searchid))}"
        f"&orderby=lastpost&ascdesc=desc&searchsubmit=yes&page={int(page_num)}"
    )


def extract_searchid(url: str) -> Optional[str]:
    """从重定向后的最终 URL 里提取 searchid。"""
    m = re.search(r"[?&]searchid=(\d+)", url or "")
    return m.group(1) if m else None


def extract_tid(href: str) -> Optional[str]:
    """同时支持 `forum.php?mod=viewthread&tid=123` 与伪静态 `123_11.html`。"""
    href = html.unescape(href or "").strip()
    if not href:
        return None
    m = _RE_TID_QS.search(href)
    if m:
        return m.group(1)
    path = urlparse(href).path
    m = _RE_TID_HTML.search(path)
    return m.group(1) if m else None


def parse_size_bytes(text: str) -> int:
    """把 `46.22GB` 换算为字节（与 MP size_tools.parse_size 一致的 1024 进制）。"""
    if not text:
        return 0
    m = _RE_SIZE_TAIL.search(text.strip())
    if not m:
        return 0
    val, unit = float(m.group(1)), m.group(2).upper()
    return round(val * _SIZE_MULT[unit])


def parse_pubdate(text: str) -> Optional[str]:
    """把 `2026-12-5 12:56` 规范成 MP 期望的 `YYYY-MM-DD HH:MM:SS`。"""
    m = _RE_DATE.search(text or "")
    if not m:
        return None
    y, mo, d, h, mi = (int(x) for x in m.groups())
    try:
        return datetime(y, mo, d, h, mi, 0).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def clean_subtitle(intro: str) -> str:
    """
    用简介里的中文标题和英文片名拼副标题，不含年份/分辨率/集数，
    避免 MP 把副标题当副标题规则误判；同时给 Metainfo 提供英文原名线索。
    """
    if not intro:
        return ""
    parts: List[str] = []
    m = _RE_DESC_TITLE.search(intro)
    if m:
        cn = " ".join(m.group(1).split()).strip(" |")
        if cn and len(cn) <= 60:
            parts.append(cn)
    m2 = _RE_DESC_ORIG.search(intro)
    if m2:
        en = " ".join(m2.group(1).split()).strip(" |")
        if en and en != (parts[0] if parts else "") and len(en) <= 80:
            parts.append(en)
    return " / ".join(parts) if parts else ""


class _ListItemParser(HTMLParser):
    """
    解析 Discuz 搜索结果 `<li class="pbw" id="<tid>">`：
    - 标题取 `h3 a` 的文本节点（自然忽略 `<strong><font>` 高亮标签）；
    - 简介取包含 `◎` 的 `<p>`；
    - 日期取最后一个 `<p>` 中的时间文本。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: List[Dict[str, Any]] = []
        self._cur: Optional[Dict[str, Any]] = None
        self._li_nest = 0
        self._in_h3 = False
        self._cur_href: Optional[str] = None
        self._cur_title: List[str] = []
        self._cur_p: Optional[List[str]] = None
        self._cur_p_skip = False
        self._intro: Optional[str] = None
        self._date_text: str = ""

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        ad = dict(attrs)
        if tag == "li":
            cls = (ad.get("class") or "").split()
            if self._cur is None and "pbw" in cls:
                self._cur = {
                    "id_attr": ad.get("id") or "",
                    "href": None,
                    "title_raw": "",
                    "intro": "",
                    "date_text": "",
                }
                self._li_nest = 0
                self._in_h3 = False
                self._cur_href = None
                self._cur_title = []
                self._cur_p = None
                self._intro = None
                self._date_text = ""
            elif self._cur is not None:
                self._li_nest += 1
            return
        if self._cur is None:
            return
        if tag == "h3":
            self._in_h3 = True
            self._cur_href = None
            self._cur_title = []
        elif tag == "a" and self._in_h3 and self._cur_href is None:
            self._cur_href = ad.get("href") or ""
        elif tag == "p":
            self._flush_p()
            cls = (ad.get("class") or "").split()
            self._cur_p = []
            self._cur_p_skip = "xg1" in cls

    def _flush_p(self) -> None:
        """收尾当前 <p>（兼容 HTML 中省略 </p> 的情况）。"""
        if self._cur is not None and self._cur_p is not None:
            txt = "".join(self._cur_p).strip()
            if not self._cur_p_skip and txt:
                if "◎" in txt and self._intro is None:
                    self._intro = txt
                if _RE_DATE.search(txt):
                    self._date_text = txt
        self._cur_p = None
        self._cur_p_skip = False

    def handle_endtag(self, tag: str) -> None:
        if self._cur is None:
            return
        if tag == "h3" and self._in_h3:
            self._in_h3 = False
            self._cur["href"] = self._cur_href
            self._cur["title_raw"] = "".join(self._cur_title).strip()
        elif tag == "p":
            self._flush_p()
        elif tag == "li":
            if self._li_nest > 0:
                self._li_nest -= 1
            else:
                self._flush_p()
                self._cur["intro"] = self._intro or ""
                self._cur["date_text"] = self._date_text
                self.items.append(self._cur)
                self._cur = None
                self._in_h3 = False

    def handle_data(self, data: str) -> None:
        if self._cur is None or not data:
            return
        if self._in_h3:
            self._cur_title.append(data)
        if self._cur_p is not None and not self._cur_p_skip:
            self._cur_p.append(data)


def parse_search_list(html_text: str, site_key: str, base_url: str) -> List[Dict[str, Any]]:
    """把搜索结果 HTML 解析为内部条目字典（含过滤乱码与广告帖）。"""
    meta = SITES[site_key]
    parser = _ListItemParser()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception as err:  # HTMLParser 遇到极端畸形结构时的兜底
        logger.debug("解析搜索结果异常：%s", err)

    results: List[Dict[str, Any]] = []
    seen_tids = set()
    for raw in parser.items:
        href = raw.get("href") or ""
        tid = (raw.get("id_attr") or "").strip()
        if not tid.isdigit():
            tid = extract_tid(href) or ""
        if not tid or tid in seen_tids:
            continue
        title_raw = " ".join((raw.get("title_raw") or "").split())
        if not title_raw:
            continue
        # 大小从标题尾部提取并剥离，保留纯发布名供 MP 元数据解析
        m_size = _RE_SIZE_TAIL.search(title_raw)
        size = parse_size_bytes(title_raw)
        title = title_raw[:m_size.start()].strip() if m_size else title_raw
        if size == 0 and m_size:
            size = round(float(m_size.group(1)) * _SIZE_MULT[m_size.group(2).upper()])

        # 过滤乱码帖与明显非影视标题（部分老帖标题被截断成乱码，但首楼正文正常，这里默认不选它）
        if _RE_MOJIBAKE.search(title):
            continue
        if not _RE_QUALITY_HINT.search(title):
            continue
        intro = " ".join((raw.get("intro") or "").split())
        if "VIP专属" in title or "VIP专属" in intro:
            vip_flag = True
        else:
            vip_flag = False

        page_url = urljoin(base_url.rstrip("/") + "/", html.unescape(href)) if href else (
            f"{base_url.rstrip('/')}/forum.php?mod=viewthread&tid={tid}"
        )
        seen_tids.add(tid)
        results.append({
            "tid": tid,
            "title": title,
            "raw_title": title_raw,
            "intro": raw.get("intro") or "",
            "description": clean_subtitle(raw.get("intro") or ""),
            "size": size,
            "pubdate": parse_pubdate(raw.get("date_text") or ""),
            "page_url": page_url,
            "site_key": site_key,
            "site_name": meta["label"],
            "category": meta["category"],
            "site_order": int(meta["site_order"]),
            "vip": vip_flag,
        })
    return results


def find_attachment_urls(thread_html: str, base_url: str) -> List[str]:
    """
    从帖子首楼提取新鲜签名的附件下载链接（已处理 `&amp;`）。
    Discuz 图片附件链接带 `nothumb=yes`，种子附件不带；把非图片链接排在前面优先下载。
    """
    preferred: List[str] = []
    others: List[str] = []
    seen = set()
    base = base_url.rstrip("/") + "/"
    for m in _RE_ATTACHMENT.finditer(thread_html or ""):
        u = html.unescape(m.group(1)).strip()
        full = urljoin(base, u)
        if full in seen:
            continue
        seen.add(full)
        if "nothumb=yes" in u.lower():
            others.append(full)
        else:
            preferred.append(full)
    return preferred + others


def find_torrent_info_aids(thread_html: str) -> List[str]:
    """从帖子页提取数字 aid 列表（用于 `torrent_info` 页磁力兜底）。"""
    out: List[str] = []
    for m in _RE_TORRENT_AID.finditer(html.unescape(thread_html or "")):
        aid = m.group(1)
        if aid not in out:
            out.append(aid)
    return out


def _clean_dn_from_raw(raw_dn: str) -> str:
    """去掉磁力 `dn=` 里的站点广告前缀（如 `【更多高清影视请访问 ...】`）。"""
    dn = re.sub(r"【[^】]*?(?:\.com|\.net|\.cc|\.org|访问|网址)[^】]*】", "", raw_dn or "").strip()
    return dn


def extract_clean_magnet(page_html: str, extra_trackers: Optional[List[str]] = None) -> Optional[str]:
    """
    从 `torrent_info` 页提取磁力并清洗：
    - `html.unescape` 还原 `&amp;`；
    - 保留 xt/xl，重写干净的 `dn=`（去广告）；
    - 附加可用公共 tracker（`&tr=`）帮助 DHT/公共 tracker 冷启动。
    """
    m = _RE_MAGNET.search(page_html or "")
    if not m:
        return None
    raw = html.unescape(m.group(0)).strip()
    if not raw.startswith("magnet:?"):
        return None
    pairs = parse_qsl(raw[len("magnet:?"):], keep_blank_values=True)
    xt = None
    xl = None
    clean_dn = ""
    trackers: List[str] = []
    for k, v in pairs:
        if k.lower() == "xt" and _RE_BT1_HASH.match(v):
            xt = v.lower() if v.lower().startswith("urn:btih:") else v
        elif k.lower() == "xl" and str(v).isdigit():
            xl = str(v)
        elif k.lower() == "dn" and not clean_dn:
            clean_dn = _clean_dn_from_raw(v)
        elif k.lower() == "tr" and v:
            if v not in trackers:
                trackers.append(v)

    if not xt:
        # 兜底：直接正则找 btih
        mb = re.search(r"urn:btih:([0-9a-fA-F]{40})", raw)
        if not mb:
            return None
        xt = "urn:btih:" + mb.group(1).lower()

    for tr in (extra_trackers or []):
        tr = (tr or "").strip()
        if tr and tr not in trackers:
            trackers.append(tr)

    parts = [f"xt={quote(xt, safe=':')}"]
    if clean_dn:
        parts.append(f"dn={quote(clean_dn, safe='')}")
    if xl:
        parts.append(f"xl={xl}")
    for tr in trackers[:8]:
        parts.append(f"tr={quote(tr, safe='')}")
    return "magnet:?" + "&".join(parts)


# ---------- 插件主类 ----------


class requests_temp_no_proxy:
    """临时清空该 Session 的 trust_env，使本次请求不受容器内 http_proxy 环境变量影响。"""

    def __init__(self, sess: Any) -> None:
        self._sess = sess
        self._prev = getattr(sess, "trust_env", True)

    def __enter__(self) -> Any:
        self._sess.trust_env = False
        return self._sess

    def __exit__(self, *exc: Any) -> None:
        self._sess.trust_env = self._prev


class PthdtvSource(_PluginBase):
    """高清剧集网 / 高清电影网资源源插件。"""

    plugin_name = "高清影视论坛源"
    plugin_desc = "接入高清剧集网（PTHDTV）与高清电影网，支持 MP 手动搜索与订阅按需取种。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/CustomIndexer.png"
    plugin_version = PLUGIN_VERSION
    plugin_author = "cloudcranes"
    plugin_label = "搜索,资源源,高清影视"
    plugin_config_prefix = "pthdtvsource_"
    plugin_order = 90
    auth_level = 1

    _enabled = False
    _cookie_tv = ""
    _cookie_movie = ""
    _tv_base = SITES["tv"]["default_base"]
    _movie_base = SITES["movie"]["default_base"]
    _prefer_torrent = True
    _exclude_vip = True
    _cache_minutes = 20
    _extra_trackers: List[str] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        try:
            super().__init__(*args, **kwargs)
        except Exception:
            # 离线单测环境下基类桩不需要初始化数据库对象
            pass
        self._cache_lock = threading.Lock()
        # key=(site_key, kw_casefold, page) -> (expire_ts, items, searchid)
        self._search_cache: Dict[Tuple[str, str, int], Tuple[float, List[Dict[str, Any]], Optional[str]]] = {}
        # 每个站点独立锁与最小请求间隔（≥1s），避免并发打论坛搜索接口
        self._rate_locks: Dict[str, threading.Lock] = {k: threading.Lock() for k in SITES}
        self._last_req_ts: Dict[str, float] = {k: 0.0 for k in SITES}
        # 每站独立持久 requests.Session（服务端增量 Set-Cookie 会自动更新 sid 等会话键）
        self._sessions: Dict[str, Any] = {}
        self._last_status: Dict[str, str] = {"tv": "未运行", "movie": "未运行"}

    # ---- 生命周期与配置 ----

    def init_plugin(self, config: dict = None) -> None:
        """加载插件配置并重置缓存与连接状态。"""
        cfg = dict(config or {})
        self._enabled = bool(cfg.get("enabled"))
        self._cookie_tv = str(cfg.get("cookie_tv") or "").strip()
        self._cookie_movie = str(cfg.get("cookie_movie") or "").strip()
        self._tv_base = (str(cfg.get("tv_base") or "").strip() or SITES["tv"]["default_base"]).rstrip("/")
        self._movie_base = (str(cfg.get("movie_base") or "").strip() or SITES["movie"]["default_base"]).rstrip("/")
        self._prefer_torrent = bool(cfg.get("prefer_torrent", True))
        self._exclude_vip = bool(cfg.get("exclude_vip", True))
        try:
            self._cache_minutes = max(1, min(120, int(cfg.get("cache_minutes") or 20)))
        except (TypeError, ValueError):
            self._cache_minutes = 20
        raw_tr = cfg.get("extra_trackers")
        if isinstance(raw_tr, str):
            self._extra_trackers = [x.strip() for x in re.split(r"[\r\n,]+", raw_tr) if x.strip()]
        elif isinstance(raw_tr, (list, tuple)):
            self._extra_trackers = [str(x).strip() for x in raw_tr if str(x).strip()]
        else:
            self._extra_trackers = list(DEFAULT_TRACKERS)
        self.stop_service()
        self._last_status = {
            "tv": "已启用，待搜索验证" if (self._enabled and self._cookie_tv) else ("已启用（未填 Cookie）" if self._enabled else "未启用"),
            "movie": "已启用，待搜索验证" if (self._enabled and self._cookie_movie) else ("已启用（未填 Cookie）" if self._enabled else "未启用"),
        }

    def get_state(self) -> bool:
        """获取插件启用状态。"""
        return bool(self._enabled)

    def stop_service(self) -> None:
        """清理搜索缓存并关闭持久会话。"""
        if hasattr(self, "_cache_lock"):
            with self._cache_lock:
                self._search_cache.clear()
        for sess in list(getattr(self, "_sessions", {}).values()):
            try:
                sess.close()
            except Exception:
                pass
        self._sessions = {}

    def _site_cfg(self, site_key: str) -> Tuple[str, str, str]:
        """返回指定站的 (base_url, cookie, encoding)。"""
        if site_key == "tv":
            return self._tv_base, self._cookie_tv, SITES["tv"]["encoding"]
        return self._movie_base, self._cookie_movie, SITES["movie"]["encoding"]

    def _plugin_id(self) -> str:
        """当前运行实例 ID（兼容插件分身）。"""
        return self.__class__.__name__

    def _callback_base_url(self) -> Tuple[str, str]:
        """计算 MP 容器内部回调本插件 API 的基础地址与 apikey。"""
        port = 3001
        api_token = ""
        try:
            from app.sdk.config import settings as _settings  # type: ignore

            port = int(getattr(_settings, "PORT", None) or 3001)
            api_token = str(getattr(_settings, "API_TOKEN", "") or "")
        except Exception:
            pass
        if not api_token:
            try:
                from app.application.configuration import get_runtime_setting  # type: ignore

                api_token = str(get_runtime_setting("API_TOKEN") or "")
            except Exception:
                pass
        if not api_token:
            # 老版本路径兜底
            try:
                from app.core.config import settings as _cs  # type: ignore

                api_token = str(getattr(_cs, "API_TOKEN", "") or "")
                port = int(getattr(_cs, "PORT", port) or port)
            except Exception:
                pass
        return f"http://127.0.0.1:{port}", api_token

    # ---- HTTP 层（带 Cookie 持久化 + 单站串行限速） ----

    def _get_session(self, site_key: str) -> Any:
        """按当前配置的 Cookie 串构建或复用该站的 requests.Session（Cookie 变更时自动重建）。"""
        import requests

        _, cookie, _ = self._site_cfg(site_key)
        sess = self._sessions.get(site_key)
        sig = hashlib.md5(cookie.encode("utf-8", "ignore")).hexdigest()
        if sess is not None and getattr(sess, "_pthdtv_cookie_sig", None) == sig:
            return sess
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
        sess = requests.Session()
        sess.headers.update({
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        # 把用户粘贴的 Cookie 字符串灌进 Session.cookies，由 requests 统一处理域名匹配与重定向
        base_url, _, _ = self._site_cfg(site_key)
        domain = urlparse(base_url).hostname or ""
        for part in cookie.split(";"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                k = k.strip()
                if k:
                    sess.cookies.set(k, v.strip(), domain=domain)
        sess._pthdtv_cookie_sig = sig  # type: ignore[attr-defined]
        self._sessions[site_key] = sess
        return sess

    def _http_get(self, site_key: str, url: str, referer: Optional[str] = None) -> Tuple[int, str, bytes]:
        """
        向目标论坛发起 GET 请求并返回 (status_code, final_url, raw_bytes)。
        独立方法便于离线单测直接替换；禁用环境代理避免论坛流量被意外转发。
        """
        sess = self._get_session(site_key)
        headers = {}
        if referer:
            headers["Referer"] = referer

        lock = self._rate_locks[site_key]
        with lock:
            wait = 1.0 - (time.monotonic() - self._last_req_ts[site_key])
            if wait > 0:
                time.sleep(wait)
            try:
                with requests_temp_no_proxy(sess):
                    resp = sess.get(url, headers=headers, timeout=20, allow_redirects=True, verify=False)
            finally:
                self._last_req_ts[site_key] = time.monotonic()

        try:
            resp.close()
        except Exception:
            pass
        return int(resp.status_code), str(resp.url), resp.content or b""


    @staticmethod
    def _decode_bytes(raw: bytes, encoding: str) -> str:
        """按站点编码解码响应字节，失败时退回 gb18030 防止 UTF-8/GBK 混杂崩溃。"""
        for enc in (encoding, "gb18030", "utf-8"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode(encoding, errors="ignore")

    # ---- 搜索模块实现 ----

    def get_module(self) -> Dict[str, Any]:
        """声明搜索模块入口，使结果进入 MP 原生搜索与订阅链。"""
        if not self._enabled:
            return {}
        return {
            "search_torrents": self.search_torrents,
            "async_search_torrents": self.async_search_torrents,
        }

    def search_torrents(
        self,
        site: Any = None,
        keyword: str = "",
        mtype: Any = None,
        page: Any = 0,
        **_: Any,
    ) -> List[Any]:
        """同步资源搜索：按媒体类型选择剧集站/电影站，返回合并后的 TorrentInfo 列表。"""
        del site
        kw = (keyword or "").strip()
        if not self._enabled or not kw:
            return []
        # 音乐类请求不属于两站影视范畴，直接跳过
        mtype_val = str(getattr(mtype, "value", mtype) or "").strip().lower()
        if mtype_val in {"音乐", "music"}:
            return []

        site_keys: List[str]
        if mtype_val in {"电影", "movie"}:
            site_keys = ["movie"]
        elif mtype_val in {"电视剧", "tv", "series"}:
            site_keys = ["tv"]
        else:
            site_keys = ["tv", "movie"]

        # 只查配置了 Cookie 的站点
        site_keys = [k for k in site_keys if self._site_cfg(k)[1]]
        if not site_keys:
            return []

        page_num = discuz_page(page)
        collected: List[Dict[str, Any]] = []
        if len(site_keys) == 1:
            try:
                collected = self._search_one_site(site_keys[0], kw, page_num)
            except Exception as err:
                logger.warning("%s 搜索失败：%s", SITES[site_keys[0]]["label"], err)
        else:
            # 两站各自有独立限速锁，并发跑可减半等待时间
            with ThreadPoolExecutor(max_workers=2) as ex:
                futures = {ex.submit(self._search_one_site, k, kw, page_num): k for k in site_keys}
                for fut, k in futures.items():
                    try:
                        collected.extend(fut.result())
                    except Exception as err:
                        logger.warning("%s 搜索失败：%s", SITES[k]["label"], err)

        # 跨站或分页重复 tid 去重
        dedup: List[Dict[str, Any]] = []
        seen_tids = set()
        for item in collected:
            if self._exclude_vip and item.get("vip"):
                continue
            uniq = (item["site_key"], item["tid"])
            if uniq in seen_tids:
                continue
            seen_tids.add(uniq)
            dedup.append(item)

        return [self._to_torrent_info(d) for d in dedup]

    async def async_search_torrents(self, **kwargs: Any) -> List[Any]:
        """异步搜索入口：与同步共用逻辑（宿主调度器会自动把同步函数放入线程池）。"""
        return self.search_torrents(**kwargs)

    def _search_one_site(self, site_key: str, keyword: str, page_num: int) -> List[Dict[str, Any]]:
        """搜索单个站点，带结果缓存与 Cookie 失效检测。"""
        cache_key = (site_key, keyword.casefold(), page_num)
        now = time.monotonic()
        with self._cache_lock:
            cached = self._search_cache.get(cache_key)
            if cached and cached[0] > now:
                return [dict(x) for x in cached[1]]

        base_url, _, encoding = self._site_cfg(site_key)
        searchid: Optional[str] = None

        if page_num == 1:
            url = search_first_url(base_url, keyword, encoding)
            status, final_url, raw = self._http_get(site_key, url)
            text = self._decode_bytes(raw, encoding)
            if self._is_login_redirect(final_url, text):
                self._last_status[site_key] = "Cookie 失效或未登录（被跳转登录/注册页）"
                logger.warning("%s 搜索被重定向到登录页，请更新插件里的 Cookie", SITES[site_key]["label"])
                return []
            searchid = extract_searchid(final_url) or extract_searchid(url)
            if not searchid:
                # 少数 Discuz 配置直接 200 渲染搜索页（URL 无 searchid），直接解析当前页
                items = parse_search_list(text, site_key, base_url)
                self._store_cache(cache_key, items, None)
                self._last_status[site_key] = f"搜索正常（无 searchid 直出 {len(items)} 条）"
                return [dict(x) for x in items]
            # 跟随 302 后可能停在分页中间页；若请求的就是第 1 页则直接用
            items = parse_search_list(text, site_key, base_url)
            self._store_cache(cache_key, items, searchid)
            self._last_status[site_key] = f"正常，本页 {len(items)} 条"
            return [dict(x) for x in items]

        # 请求第 2+ 页：需要同关键词第 1 页的 searchid
        first_key = (site_key, keyword.casefold(), 1)
        with self._cache_lock:
            first_cached = self._search_cache.get(first_key)
        if first_cached and first_cached[2]:
            searchid = first_cached[2]
        else:
            self._search_one_site(site_key, keyword, 1)
            with self._cache_lock:
                first_cached = self._search_cache.get(first_key)
                if first_cached:
                    searchid = first_cached[2]
        if not searchid:
            return []

        url = search_page_url(base_url, searchid, page_num)
        status, final_url, raw = self._http_get(site_key, url)
        text = self._decode_bytes(raw, encoding)
        if self._is_login_redirect(final_url, text):
            self._last_status[site_key] = "Cookie 失效或未登录"
            return []
        items = parse_search_list(text, site_key, base_url)
        self._store_cache(cache_key, items, searchid)
        return [dict(x) for x in items]

    def _store_cache(self, cache_key: Tuple[str, str, int], items: List[Dict[str, Any]], searchid: Optional[str]) -> None:
        """写入搜索缓存并顺手淘汰过期键，防止长期运行无限增长。"""
        now = time.monotonic()
        expire = now + self._cache_minutes * 60
        with self._cache_lock:
            expired_keys = [k for k, v in self._search_cache.items() if v[0] <= now]
            for k in expired_keys:
                self._search_cache.pop(k, None)
            # 上限保护：最多保留 300 个关键词分页
            if len(self._search_cache) >= 300:
                for k in sorted(self._search_cache.keys(), key=lambda x: self._search_cache[x][0])[:60]:
                    self._search_cache.pop(k, None)
            self._search_cache[cache_key] = (expire, [dict(x) for x in items], searchid)

    @staticmethod
    def _is_login_redirect(final_url: str, text: str) -> bool:
        """判断是否被 Discuz 踢到登录页或注册页。"""
        u = final_url or ""
        if "mod=logging" in u and "action=login" in u:
            return True
        if "mod=register" in u:
            return True
        head = text[:8000]
        if ("登录" in head and "search.php" not in u and "searchid" not in u and "member.php" in u):
            return True
        return False

    def _to_torrent_info(self, item: Dict[str, Any]) -> Any:
        """把内部条目转成宿主 TorrentInfo；enclosure 指向插件按需取种接口并带一次性 nonce。"""
        base, api_token = self._callback_base_url()
        site_key = item["site_key"]
        tid = item["tid"]
        nonce = uuid.uuid4().hex[:12]
        params = f"r={nonce}"
        if api_token:
            params += f"&apikey={quote(api_token, safe='')}"
        enclosure = (
            f"{base}/api/v1/plugin/{self._plugin_id()}/torrent/{site_key}/{tid}?{params}"
        )
        return TorrentInfo(
            site=None,
            site_name=item["site_name"],
            title=item["title"],
            description=item["description"] or None,
            enclosure=enclosure,
            page_url=item["page_url"],
            size=float(item["size"] or 0),
            seeders=1,  # 非公网站点无做种数统计，给非 0 值避免被前端按 0 做种降权
            pubdate=item["pubdate"],
            uploadvolumefactor=1.0,
            downloadvolumefactor=1.0,
            hit_and_run=False,
            labels=["PTHDTV" if site_key == "tv" else "电影网", "免积分"],
            category=item["category"],
            pri_order=item["site_order"],
        )

    # ---- 按需取种 API（MP 下载种子时才触发） ----

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件动态 HTTP 接口声明（宿主 projection.apis 会自动拼 `/{plugin_id}` 前缀）。"""
        return [
            {
                "path": "/torrent/{site_key}/{tid}",
                "endpoint": self.api_torrent,
                "methods": ["GET"],
                "summary": "按需获取高清影视论坛种子/磁力",
            },
            {
                "path": "/status",
                "endpoint": self.api_status,
                "methods": ["GET"],
                "summary": "查看插件两站 Cookie 与搜索状态",
            },
        ]

    def api_torrent(self, site_key: str, tid: str, r: str = "") -> Response:
        """实时抓取帖子页，优先返回注入公共 tracker 的 .torrent 字节，兜底返回磁力文本。"""
        del r
        if site_key not in SITES or not str(tid).isdigit():
            return Response(content=b"invalid site_key or tid".encode("utf-8"), status_code=400, media_type="text/plain; charset=utf-8")
        base_url, cookie, encoding = self._site_cfg(site_key)
        if not cookie:
            return Response(
                content=f"插件未配置 {SITES[site_key]['label']} Cookie".encode("utf-8"),
                status_code=503,
                media_type="text/plain; charset=utf-8",
            )

        thread_url = f"{base_url}/forum.php?mod=viewthread&tid={int(tid)}"
        try:
            status, final_url, raw = self._http_get(site_key, thread_url)
            text = self._decode_bytes(raw, encoding)
            if self._is_login_redirect(final_url, text):
                return Response(
                    content=f"{SITES[site_key]['label']} Cookie 已失效（帖子页跳转登录）".encode("utf-8"),
                    status_code=502,
                    media_type="text/plain; charset=utf-8",
                )
            if status != 200:
                return Response(
                    content=f"帖子页请求失败 HTTP {status}".encode("utf-8"),
                    status_code=502,
                    media_type="text/plain; charset=utf-8",
                )
        except Exception as err:
            return Response(content=f"读取帖子页异常：{err}".encode("utf-8"), status_code=502, media_type="text/plain; charset=utf-8")

        # 1) 优先下载 .torrent 附件（MP 可解析文件清单，便于订阅精确选集）
        if self._prefer_torrent:
            att_urls = find_attachment_urls(text, base_url)
            for att_url in att_urls[:6]:
                try:
                    a_status, _, a_raw = self._http_get(site_key, att_url, referer=thread_url)
                    if a_status == 200 and is_valid_torrent_bytes(a_raw):
                        try:
                            payload = inject_announce_list(a_raw, self._extra_trackers)
                            # 二次确认 infohash 未被改动
                            if infohash_hex(payload) != infohash_hex(a_raw):
                                payload = a_raw
                        except Exception as err:
                            logger.debug("注入 announce-list 失败，返回原种子：%s", err)
                            payload = a_raw
                        filename = f"{tid}.torrent"
                        return Response(
                            content=payload,
                            status_code=200,
                            media_type="application/x-bittorrent",
                        )
                except Exception as err:
                    logger.debug("下载附件异常 %s：%s", att_url[:80], err)
                    continue

        # 2) 磁力兜底（或用户配置了 prefer_torrent=False 时走这里）
        aids = find_torrent_info_aids(text)
        for aid in aids[:3]:
            ti_url = f"{base_url}/plugin.php?id=torrent_info:info&aid={aid}"
            try:
                t_status, _, t_raw = self._http_get(site_key, ti_url, referer=thread_url)
                if t_status != 200:
                    continue
                t_text = self._decode_bytes(t_raw, encoding)
                magnet = extract_clean_magnet(t_text, self._extra_trackers)
                if magnet and magnet.startswith("magnet:"):
                    # 注意：必须返回原始字节 Response，不能 return str（否则 FastAPI 会加 JSON 双引号）
                    return Response(
                        content=magnet.encode("utf-8"),
                        status_code=200,
                        media_type="text/plain; charset=utf-8",
                    )
            except Exception as err:
                logger.debug("读取 torrent_info 异常：%s", err)
                continue

        return Response(
            content=f"帖子 {tid} 未找到可用附件或磁力（可能已删帖或权限不足）".encode("utf-8"),
            status_code=502,
            media_type="text/plain; charset=utf-8",
        )

    def api_status(self) -> Dict[str, Any]:
        """返回插件运行与 Cookie 状态摘要（不包含 Cookie 原文）。"""
        return {
            "enabled": self._enabled,
            "version": self.plugin_version,
            "sites": {
                "tv": {
                    "base": self._tv_base,
                    "has_cookie": bool(self._cookie_tv),
                    "status": self._last_status.get("tv", ""),
                },
                "movie": {
                    "base": self._movie_base,
                    "has_cookie": bool(self._cookie_movie),
                    "status": self._last_status.get("movie", ""),
                },
            },
            "prefer_torrent": self._prefer_torrent,
            "cache_entries": len(self._search_cache),
        }

    # ---- 配置与页面 ----

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """拼装 Vuetify 配置表单与默认值。"""
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "enabled", "label": "启用插件"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "prefer_torrent",
                                        "label": "优先返回 .torrent 文件",
                                        "hint": "开启后可让 MP 解析文件清单精确选集并注入公共 Tracker；关闭则直接返回磁力",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "exclude_vip", "label": "过滤 VIP 专属帖"},
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VDivider",
                        "props": {"class": "my-2"},
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "tv_base",
                                        "label": "剧集站地址",
                                        "placeholder": SITES["tv"]["default_base"],
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 8},
                                "content": [{
                                    "component": "VTextarea",
                                    "props": {
                                        "model": "cookie_tv",
                                        "label": "剧集站完整 Cookie（必填）",
                                        "placeholder": "浏览器 F12 → Network → 任意请求 Request Headers 中的 Cookie 整串（需含 _auth）",
                                        "rows": 3,
                                        "auto-grow": True,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "movie_base",
                                        "label": "电影站地址",
                                        "placeholder": SITES["movie"]["default_base"],
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 8},
                                "content": [{
                                    "component": "VTextarea",
                                    "props": {
                                        "model": "cookie_movie",
                                        "label": "电影站完整 Cookie（必填）",
                                        "placeholder": "同上；两站账号 Cookie 不通用，需分别复制",
                                        "rows": 3,
                                        "auto-grow": True,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "cache_minutes",
                                        "label": "搜索结果缓存分钟数",
                                        "type": "number",
                                        "min": 1,
                                        "max": 120,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 8},
                                "content": [{
                                    "component": "VTextarea",
                                    "props": {
                                        "model": "extra_trackers",
                                        "label": "附加公共 Tracker（每行一个，官方 tracker 已挂时靠它找 peer）",
                                        "rows": 4,
                                        "auto-grow": True,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "text": (
                                "说明：1) 搜索与下载种子在本站不扣积分；插件只读访问，不点内购、不退出登录。"
                                "2) 域名经常变动，若搜索失败请先检查上方两个站点地址是否还能打开。"
                                "3) 订阅自动搜索只会调用一次插件源（取第 1 页），可在 MP 设置中开启手动搜索以翻更多页。"
                            ),
                        },
                    },
                ],
            },
        ], {
            "enabled": False,
            "prefer_torrent": True,
            "exclude_vip": True,
            "tv_base": SITES["tv"]["default_base"],
            "movie_base": SITES["movie"]["default_base"],
            "cookie_tv": "",
            "cookie_movie": "",
            "cache_minutes": 20,

            "extra_trackers": "\n".join(DEFAULT_TRACKERS),
        }

    def get_page(self) -> Optional[List[dict]]:
        """插件详情页显示两站状态摘要。"""
        st = self.api_status()
        rows = []
        for key in ("tv", "movie"):
            s = st["sites"][key]
            rows.append({
                "component": "VListItem",
                "props": {
                    "title": SITES[key]["label"],
                    "subtitle": f"{s['base']} · Cookie：{'已配置' if s['has_cookie'] else '未配置'} · {s['status']}",
                },
            })
        return [
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "ma-2"},
                "content": [
                    {
                        "component": "VCardTitle",
                        "text": f"高清影视论坛源 v{self.plugin_version} · {'已启用' if st['enabled'] else '未启用'}",
                    },
                    {"component": "VList", "props": {"lines": "two"}, "content": rows},
                ],
            }
        ]
