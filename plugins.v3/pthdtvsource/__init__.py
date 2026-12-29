"""
MoviePilot v3 插件：高清剧集网（PTHDTV）与高清电影网资源源。

支持两种接入方式（插件配置 `site_mode` 切换）：
1. 站点管理模式（默认）：在 MP「站点管理」中生成「高清剧集网」「高清电影网」两个可勾选站点，
   搜索与订阅通过宿主专站爬虫接口（`SPIDER_PARSER_CLASSES["PthdtvSpider"]`）走插件解析逻辑，
   关闭插件自身的 `search_torrents` 模块入口以避免重复结果。
2. 插件源模式（`site_mode=False`）：通过 `get_module()` 暴露 `search_torrents` / `async_search_torrents`
   参与全局搜索与订阅（不支持按站点勾选隔离）。

两种模式下，MP 决定下载某条资源时都回调插件 `get_api()` 暴露的接口，实时进帖子页取新鲜签名
附件（.torrent）或磁力链接。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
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
from urllib.parse import quote, urljoin, urlparse, urlsplit, parse_qsl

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

try:
    from app.sdk.events import Event, eventmanager  # type: ignore
    from app.schemas.types import ChainEventType  # type: ignore
except Exception:  # pragma: no cover - 离线单测环境
    class Event:  # type: ignore[no-redef]
        def __init__(self, event_data: Any = None) -> None:
            self.event_data = event_data

    class ChainEventType:  # type: ignore[no-redef]
        ResourceDownload = "resource.download"

    class _OfflineEventManager:
        @staticmethod
        def register(_etype: Any, **_: Any) -> Any:
            return lambda fn: fn

    eventmanager = _OfflineEventManager()  # type: ignore


# ---------- 站点常量与正则 ----------

PLUGIN_VERSION = "1.2.4"
PLUGIN_ID_DEFAULT = "PthdtvSource"
SPIDER_PARSER_NAME = "PthdtvSpider"
# 宿主 SearchScan 通过 classmethod get_search_page_size 取单页容量（拿不到站点信息），
# 两站单页容量分别为 50/30，只能返回较小值 30：返回 50 会让电影站 30 条的页永远被判为末页。
SPIDER_PAGE_SIZE = 30

# 两站为公共 BT（非 PT 私有种子），默认走 BT 下载器（8079）与独立下载目录根
BT_DOWNLOADER = "bt"
BT_SAVE_PATH = "/downloads/qb2"
# 8079 未挂载 /downloads/qb1（该目录归 8081 目录监控），交给 8079 的任务必须改写掉这些默认根路径
BT_LEGACY_SAVE_ROOTS = ("/downloads/qb1",)
# 取种链接 HMAC 签名有效期（秒）：enclosure 不再拼全局 API_TOKEN，改带 exp+sig 短时签名
ENCLOSURE_SIG_TTL = 7 * 24 * 3600
# 瞬态错误重试：每次请求最多 3 次尝试（间隔 ≥1s，遵守 Retry-After 但封顶 5s）
HTTP_RETRY_STATUSES = (429, 500, 502, 503, 504)
# 附件探测流式读取上限：超过即中止，避免把图片/压缩包整包读入
ATTACHMENT_MAX_BYTES = 8 * 1024 * 1024

SITES: Dict[str, Dict[str, Any]] = {
    "tv": {
        "label": "高清剧集网",
        "default_base": "https://10002.baidubaidu.win",
        "encoding": "utf-8",
        "category": "电视剧",
        "site_order": 10,
        "page_size": 50,
        "category_rule": {"tv": [{"id": 2, "cat": "电视剧"}]},
    },
    "movie": {
        "label": "高清电影网",
        "default_base": "https://10000.baidubaidu.win",
        "encoding": "gb18030",
        "category": "电影",
        "site_order": 11,
        "page_size": 30,
        "category_rule": {"movie": [{"id": 1, "cat": "电影"}]},
    },
}
SITE_LABELS = frozenset(meta["label"] for meta in SITES.values())


class SiteSearchError(RuntimeError):
    """站点搜索失败（HTTP 非 200 / Cookie 失效跳转登录页）：抛给 PthdtvSpider 作为 error_flag，禁止写缓存。"""

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# HTTP/HTTPS + 已验证公共 UDP tracker（网关 192.168.1.2 OpenClash fake-IP UDP 放行后实测）：
# 14 个 HTTP/HTTPS 与 5 个 UDP（stealth.si / demonii / tracker.cl / opentrackr / dler.org）在 qB 8079 独立 tier 下均实测出非自身 peer；
# tracker1.itzmx.com、openbittorrent:443、explodie.org、52ywp.com、exodus.desync.com 等实测失效或全超时，不放默认列表。
DEFAULT_TRACKERS = [
    "http://tracker.opentrackr.org:1337/announce",
    "http://tracker.23794.top:6969/announce",
    "https://tracker.7471.top/announce",
    "http://tracker.qu.ax:6969/announce",
    "http://tracker.dler.com:6969/announce",
    "http://tracker.dler.org:6969/announce",
    "http://tracker.renfei.net:8080/announce",
    "https://tracker.pmman.tech/announce",
    "http://tracker.edkj.club:6969/announce",
    "https://tracker.jdx3.org/announce",
    "https://tracker.nekomi.cn/announce",
    "http://opentracker.lain.moscow:6969/announce",
    "https://tracker.gcrenwp.top/announce",
    "https://tracker.aburaya.live/announce",
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.tracker.cl:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://tracker2.dler.org:80/announce",
]

# 已知失效、直接剔除的 tracker 主机名（小写）
DEAD_TRACKER_HOSTS = frozenset({"tracker1.itzmx.com"})

# 大小在标题末尾，如 " 46.22GB"、" 4.09GB "、老帖的 " 9.21G"；单字母 K 不收（避免把标题末尾 4K/8K 当 4KB/8KB）
_RE_SIZE_TAIL = re.compile(r"\s+(\d+(?:\.\d+)?)\s*(TB|GB|MB|KB|T|G|M)\s*$", re.I)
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


def _norm_tracker_key(url: str) -> str:
    """归一化 tracker URL 用于去重与输出：协议与主机名转小写、去掉 http:80 / https:443 默认端口。"""
    raw = (url or "").strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.lower()
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if not host:
        return raw.lower()
    try:
        port = parts.port
    except ValueError:
        return raw.lower()
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"{host}:{port}" if port else host
    query = f"?{parts.query}" if parts.query else ""
    return f"{scheme}://{netloc}{parts.path or ''}{query}"


def _is_usable_tracker(url: str) -> bool:
    """过滤空值与已失效主机名的 tracker（其它协议原样保留由下载器自行处理）。"""
    s = (url or "").strip()
    if not s:
        return False
    try:
        host = (urlsplit(s).hostname or "").lower()
    except ValueError:
        return False
    return bool(host) and host not in DEAD_TRACKER_HOSTS


def _collect_unique_trackers(candidates: List[Any], limit: Optional[int] = None) -> List[str]:
    """归一化并去重保序，剔除失效 tracker。"""
    out: List[str] = []
    seen = set()
    for item in candidates or []:
        s = str(item or "").strip()
        if not _is_usable_tracker(s):
            continue
        k = _norm_tracker_key(s)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(k)
        if limit is not None and len(out) >= limit:
            break
    return out


def enclosure_signature(secret: str, site_key: str, tid: str, exp: int) -> str:
    """取种链接 HMAC-SHA256 签名：绑定 site_key|tid|exp，密钥为宿主 API_TOKEN（只作 HMAC 密钥，不进 URL）。"""
    msg = f"{site_key}|{tid}|{int(exp)}".encode("utf-8")
    return hmac.new(str(secret or "").encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]


def _align_bt_save_path(cur_save: str) -> str:
    """
    把交给 `bt`（8079）的任务保存路径对齐到 `/downloads/qb2`：
    - 空值 -> `/downloads/qb2`（由 MP 追加媒体分类子目录）；
    - `/downloads/qb1` 或其子目录（8079 未挂载 qb1）-> 等价平移到 `/downloads/qb2` 对应子路径；
      （平移后目录行匹配与媒体库入库路径均与原 qb1 规则等价，已实测验证）
    - 其它自定义路径（含远端存储 URI）保持原样，避免越权改写。
    """
    s = str(cur_save or "").strip()
    if not s:
        return BT_SAVE_PATH
    # 带存储前缀（如 smb:/...）或非本地路径不动
    if ":/" in s and not s.startswith("/"):
        return s
    norm = s.rstrip("/")
    for root in BT_LEGACY_SAVE_ROOTS:
        r = root.rstrip("/")
        if norm == r:
            return BT_SAVE_PATH
        if norm.startswith(r + "/"):
            return BT_SAVE_PATH + norm[len(r):]
    return s


def inject_announce_list(torrent_bytes: bytes, extra_trackers: List[str]) -> bytes:
    """
    向种子顶层追加 `announce-list`（不影响 info 字典，因此 infohash 完全不变）。
    公共有效 tracker 放前面优先连；合并原 announce-list 与顶层 announce，
    剔除已失效的 tracker1.itzmx.com，每个 tracker 独立成一个 tier（配合 announce_to_all_tiers=True 并行 announce）。
    """
    obj = bdecode(torrent_bytes)
    if not isinstance(obj, dict) or b"info" not in obj:
        raise ValueError("无效的 .torrent 内容")

    def _as_str(v: Any) -> str:
        if isinstance(v, bytes):
            return v.decode("utf-8", "ignore")
        return str(v) if v else ""

    candidates: List[Any] = list(extra_trackers or [])
    orig_announce = _as_str(obj.get(b"announce", b""))
    if orig_announce:
        candidates.append(orig_announce)
    for tier in obj.get(b"announce-list") or []:
        if isinstance(tier, (list, tuple)):
            for tr in tier:
                candidates.append(_as_str(tr))
        else:
            candidates.append(_as_str(tier))

    trackers = _collect_unique_trackers(candidates)
    if trackers:
        obj[b"announce"] = trackers[0].encode("utf-8")
        obj[b"announce-list"] = [[t.encode("utf-8")] for t in trackers]
    return bencode(obj)


# ---------- 纯函数：URL / 标题 / 磁力解析 ----------

def encode_query(keyword: str, encoding: str) -> str:
    """按目标站点字符集对搜索词做百分号编码（电影站必须 GBK）。"""
    return quote((keyword or "").strip().encode(encoding, errors="ignore"))


def discuz_page(page: Any) -> int:
    """
    把 MP 的 0 起始页码参数映射为 Discuz 的 1 起始页码（page=0 -> 1，page=1 -> 2）。
    """
    try:
        p = int(page or 0)
    except (TypeError, ValueError):
        p = 0
    return max(0, p) + 1


def parse_has_more(html_text: str, current_page: int) -> Optional[bool]:
    """
    根据 Discuz 搜索结果分页栏判断是否存在下一页。
    无分页栏返回 None（由调用方结合本页原始条数判断）。
    """
    m = re.search(r'class=["\'][^"\']*\bpg\b[^"\']*["\']', html_text or "")
    if not m:
        return None
    chunk = html.unescape(html_text[m.start():m.start() + 6000])
    pages = [int(p) for p in re.findall(r"[?&]page=(\d+)", chunk)]
    if not pages:
        return False
    return max(pages) > int(current_page)


def parse_page_meta(html_text: str, page_num: int, page_size: int) -> Tuple[int, bool]:
    """返回 (过滤前原始条数, 是否还有下一页)，供宿主分页控制器判断停页。"""
    raw_count = len(re.findall(r'<li\b[^>]*\bclass=["\'][^"\']*\bpbw\b[^"\']*["\']', html_text or ""))
    hm = parse_has_more(html_text, page_num)
    if hm is None:
        hm = raw_count >= int(page_size) and raw_count > 0
    return raw_count, bool(hm)


def build_indexer_config(site_key: str, base_url: str) -> Dict[str, Any]:
    """构造交给 `SitesHelper().add_indexer` 的站点资源声明（规则由 PthdtvSpider 接管）。"""
    meta = SITES[site_key]
    url = base_url.rstrip("/") + "/"
    return {
        "name": meta["label"],
        "domain": url,
        "encoding": meta["encoding"],
        "public": False,
        "parser": SPIDER_PARSER_NAME,
        "pthdtv_site_key": site_key,
        "result_num": int(meta["page_size"]),
        "timeout": 30,
        "category": meta["category_rule"],
        "search": {
            "paths": [
                {
                    "path": "search.php?mod=forum&srchtxt={keyword}&searchsubmit=yes",
                    "method": "get",
                    "type": "all",
                }
            ]
        },
    }


def _extract_hostname(url_or_domain: Any) -> str:
    """从 URL、域名或 Cookie Domain 中提取小写 hostname（兼容裸域名）。"""
    raw = str(url_or_domain or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith(("http://", "https://")):
        netloc = urlparse(raw).netloc
    else:
        netloc = raw.split("/", 1)[0]
    netloc = netloc.lstrip(".")
    return (urlsplit("//" + netloc).hostname or "").lower()


def _cookie_digest(cookie: str) -> str:
    """插件配置 Cookie 摘要（只存哈希，用于判断配置是否变更，不落 Cookie 原文）。"""
    return hashlib.md5(str(cookie or "").encode("utf-8", "ignore")).hexdigest()


def _url_origin(url_or_domain: Any) -> Optional[Tuple[str, str, int]]:
    """归一化 http(s) URL 的同源标识 (scheme, hostname, 端口)；非 http(s)、含 userinfo 或端口非法返回 None。"""
    try:
        parts = urlsplit(str(url_or_domain or "").strip())
        scheme = (parts.scheme or "").lower()
        if scheme not in ("http", "https"):
            return None
        host = (parts.hostname or "").lower()
        if not host or parts.username is not None or parts.password is not None:
            return None
        port = parts.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, int(port)


def _is_retryable_error(err: BaseException) -> bool:
    """判断异常是否属于可重试的传输层错误（requests 异常或 OSError/TimeoutError）。"""
    if isinstance(err, (OSError, TimeoutError)):
        return True
    try:
        import requests

        return isinstance(err, requests.exceptions.RequestException)
    except Exception:
        return False


# ---- 站点管理模式运行时钩子（模块级单份，幂等装卸） ----

_ACTIVE_PLUGIN: Optional["PthdtvSource"] = None
_ORIG_GET_SITE_DOMAIN: Optional[Any] = None
_PATCHED_DOMAIN_OWNER: Optional[Any] = None
_EXTRA_DOMAIN_HOSTS: set = set()


def _wrapped_get_site_domain(url: Any) -> str:
    """把 baidubaidu.win 的三级子域精确解析为独立站点域名，其余域名沿用宿主原逻辑。"""
    hn = _extract_hostname(url)
    if hn and (hn in _EXTRA_DOMAIN_HOSTS or (hn.endswith(".baidubaidu.win") and hn.count(".") == 2)):
        return hn
    orig = _ORIG_GET_SITE_DOMAIN
    return str(orig(url)) if orig is not None else hn


def _install_domain_hook(indexer_cls: Any) -> None:
    global _ORIG_GET_SITE_DOMAIN, _PATCHED_DOMAIN_OWNER
    current = getattr(indexer_cls, "get_site_domain", None)
    if current is _wrapped_get_site_domain:
        return
    # 重载后旧模块的 wrapper 可能仍挂在宿主类上：沿 _pthdtv_orig 解包到真正的原函数，避免每次重载叠一层
    orig = getattr(current, "_pthdtv_orig", None) or current
    _ORIG_GET_SITE_DOMAIN = orig
    try:
        setattr(_wrapped_get_site_domain, "_pthdtv_orig", orig)
    except Exception:
        pass
    indexer_cls.get_site_domain = staticmethod(_wrapped_get_site_domain)
    _PATCHED_DOMAIN_OWNER = indexer_cls


def _restore_domain_hook() -> None:
    global _ORIG_GET_SITE_DOMAIN, _PATCHED_DOMAIN_OWNER
    if _PATCHED_DOMAIN_OWNER is not None and getattr(_PATCHED_DOMAIN_OWNER, "get_site_domain", None) is _wrapped_get_site_domain:
        _PATCHED_DOMAIN_OWNER.get_site_domain = staticmethod(_ORIG_GET_SITE_DOMAIN)
    _PATCHED_DOMAIN_OWNER = None
    _ORIG_GET_SITE_DOMAIN = None


def _resolve_site_domain_key(base_url: str) -> str:
    try:
        from app.application.site.protocol import site_domain  # type: ignore

        return str(site_domain(base_url.rstrip("/") + "/") or _extract_hostname(base_url))
    except Exception:
        return _extract_hostname(base_url)


def _report_page_meta(raw_count: int, has_more: bool) -> None:
    try:
        from app.application.site.observation import report_site_search_page  # type: ignore

        report_site_search_page(raw_count=int(raw_count), has_more=bool(has_more))
    except Exception:
        pass


class PthdtvSpider:
    """
    挂载到 MP `IndexerModule` 的专站解析器（`parser="PthdtvSpider"`）。

    宿主每次搜索实例化本类并传入合并后的站点配置（含 DB id/name/cookie/pri 与 add_indexer 的
    parser/pthdtv_site_key），实际请求委托给当前运行中的插件实例，复用其 Cookie、Session、
    每站 >=1s 限速锁、searchid 缓存与附件回调接口。
    """

    test_connection_verifies_cookie = True
    # 限速由插件 _http_get 的每站串行锁保证，避免宿主默认 SiteSpider 再重复等待额度
    manages_request_throttle = True

    def __init__(self, indexer: dict) -> None:
        self._indexer = dict(indexer or {})
        self.error_detail: Optional[str] = None

    @classmethod
    def get_search_page_size(cls, keyword: Optional[str] = None) -> Optional[int]:
        """声明支持分页（非 None 才会进入 SearchScan 的逐页抓取）；返回两站较小单页容量 30（见 SPIDER_PAGE_SIZE）。"""
        del keyword
        return SPIDER_PAGE_SIZE

    def _site_key(self) -> Optional[str]:
        sk = self._indexer.get("pthdtv_site_key")
        if sk in SITES:
            return sk
        plugin = _ACTIVE_PLUGIN
        hn = _extract_hostname(self._indexer.get("domain") or self._indexer.get("url"))
        for k in ("tv", "movie"):
            base = plugin._site_cfg(k)[0] if plugin is not None else SITES[k]["default_base"]
            if hn and hn in {_extract_hostname(base), _extract_hostname(SITES[k]["default_base"])}:
                return k
        return None

    def _resolve_plugin(self) -> Optional["PthdtvSource"]:
        plugin = _ACTIVE_PLUGIN
        if plugin is not None and plugin.get_state():
            return plugin
        return None

    def search(
        self,
        keyword: Optional[str] = None,
        mtype: Any = None,
        page: Any = 0,
        **_: Any,
    ) -> Tuple[bool, List[Dict[str, Any]]]:
        """同步搜索入口：返回 (error_flag, 干净 TorrentInfo 字段字典列表)。"""
        self.error_detail = None
        kw = (keyword or "").strip()
        page_num = discuz_page(page)
        mtype_val = str(getattr(mtype, "value", mtype) or "").strip().lower()
        if mtype_val in {"音乐", "music"}:
            _report_page_meta(0, False)
            return False, []

        site_key = self._site_key()
        if not site_key:
            self.error_detail = "无法识别站点属于剧集网还是电影网"
            _report_page_meta(0, False)
            return True, []
        # 与插件源模式一致：按 mtype 只查对应站，避免电视剧搜索去打电影站（反之亦然）
        if (site_key == "tv" and mtype_val in {"电影", "movie"}) or (
            site_key == "movie" and mtype_val in {"电视剧", "tv", "series"}
        ):
            _report_page_meta(0, False)
            return False, []
        if not kw:
            # 站点浏览/后台 RSS 刷新传空关键词：不抓论坛列表页，避免意外流量
            _report_page_meta(0, False)
            return False, []

        plugin = self._resolve_plugin()
        if plugin is None or not getattr(plugin, "_site_mode", False):
            self.error_detail = "高清影视论坛源插件未在站点管理模式下启用"
            _report_page_meta(0, False)
            return True, []

        try:
            items = plugin._search_one_site(site_key, kw, page_num)
            raw_count, has_more = plugin._get_page_meta(site_key, kw, page_num, len(items))
            filtered = [it for it in items if not (plugin._exclude_vip and it.get("vip"))]
            _report_page_meta(raw_count, has_more)
            return False, [plugin._to_spider_result(it) for it in filtered]
        except Exception as err:
            self.error_detail = str(err)
            logger.warning("%s 站点搜索异常：%s", SITES[site_key]["label"], err)
            _report_page_meta(0, False)
            return True, []

    async def async_search(
        self,
        keyword: Optional[str] = None,
        mtype: Any = None,
        page: Any = 0,
        **kwargs: Any,
    ) -> Tuple[bool, List[Dict[str, Any]]]:
        """异步搜索入口：放入线程池执行，避免同步 requests + 限速 sleep 阻塞事件循环。"""
        return await asyncio.to_thread(self.search, keyword=keyword, mtype=mtype, page=page, **kwargs)

    def test_connection(self) -> Tuple[bool, str]:
        """站点管理「测试」按钮回调：请求 forum.php 校验 HTTP 可达与登录态（不请求退出链接）。"""
        site_key = self._site_key() or "tv"
        label = SITES[site_key]["label"]
        plugin = self._resolve_plugin()
        if plugin is None:
            return False, "请先在插件配置中启用「高清影视论坛源」插件"
        base_url, plugin_cookie, encoding = plugin._site_cfg(site_key)
        cookie = str(self._indexer.get("cookie") or plugin._effective_cookie(site_key) or plugin_cookie or "").strip()
        if not cookie:
            return False, f"{label} 未配置 Cookie（可在插件配置中填写后保存自动同步）"
        try:
            status, final_url, raw = plugin._http_get(site_key, base_url.rstrip("/") + "/forum.php")
            text = plugin._decode_bytes(raw, encoding)
            if plugin._is_login_redirect(final_url, text):
                return False, f"{label} Cookie 已失效（跳转登录页）"
            if status != 200:
                return False, f"{label} 访问失败 HTTP {status}"
            if "action=logout" in text:
                return True, f"{label} 连接正常，Cookie 登录态有效"
            return False, f"{label} 页面未检测到登录态，请检查 Cookie 是否完整（需包含 _auth 等登录字段）"
        except Exception as err:
            return False, f"{label} 连接异常：{err}"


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
    try:
        path = urlparse(href).path
    except ValueError:
        return None
    m = _RE_TID_HTML.search(path)
    return m.group(1) if m else None


def parse_size_bytes(text: str) -> int:
    """把 `46.22GB` 换算为字节（与 MP size_tools.parse_size 一致的 1024 进制）。"""
    if not text:
        return 0
    m = _RE_SIZE_TAIL.search(text.strip())
    if not m:
        return 0
    try:
        val = float(m.group(1))
    except ValueError:
        return 0
    if val != val or val > 1e15:  # NaN 或溢出（超长数字串转 float 为 inf）直接放弃
        return 0
    return round(val * _SIZE_MULT[m.group(2).upper()])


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
        if not (tid.isascii() and tid.isdigit()):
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
    仅接受与站点同源的 http(s) 附件链接（scheme、主机名、有效端口三者均一致），
    丢弃帖子正文里的站外 URL 与降级链接（避免 Cookie 被带到非预期端口/协议或 SSRF）。
    """
    preferred: List[str] = []
    others: List[str] = []
    seen = set()
    base = base_url.rstrip("/") + "/"
    base_origin = _url_origin(base_url)
    if base_origin is None:
        return []
    for m in _RE_ATTACHMENT.finditer(thread_html or ""):
        u = html.unescape(m.group(1)).strip()
        try:
            full = urljoin(base, u)
        except ValueError:
            continue
        if _url_origin(full) != base_origin:
            continue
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
    从 `torrent_info` 页提取磁力并清洗（公共 UDP 已含在 extra_trackers/DEFAULT_TRACKERS 中时一并写入 tr=）：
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
            trackers.append(v)

    if not xt:
        # 兜底：直接正则找 btih
        mb = re.search(r"urn:btih:([0-9a-fA-F]{40})", raw)
        if not mb:
            return None
        xt = "urn:btih:" + mb.group(1).lower()

    # 有效公共 tracker 放前面优先连，原页面 tr 作为补充；统一去重并剔除失效地址
    ordered_trackers = _collect_unique_trackers(list(extra_trackers or []) + trackers, limit=24)

    parts = [f"xt={quote(xt, safe=':')}"]
    if clean_dn:
        parts.append(f"dn={quote(clean_dn, safe='')}")
    if xl:
        parts.append(f"xl={xl}")
    for tr in ordered_trackers:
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
    _site_mode = True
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
        # key=(site_key, kw_casefold, page_num) -> (raw_count, has_more)，与搜索缓存同生命周期
        self._page_meta: Dict[Tuple[str, str, int], Tuple[int, bool]] = {}
        # 每个站点独立锁与最小请求间隔（≥1s），避免并发打论坛搜索接口
        self._rate_locks: Dict[str, threading.Lock] = {k: threading.Lock() for k in SITES}
        self._last_req_ts: Dict[str, float] = {k: 0.0 for k in SITES}
        # 每站 TLS 证书校验开关：默认开启（verify=True），仅站点证书异常时可在配置按站关闭
        self._insecure_tls: Dict[str, bool] = {k: False for k in SITES}
        # 每站独立持久 requests.Session（服务端增量 Set-Cookie 会自动更新 sid 等会话键）
        self._sessions: Dict[str, Any] = {}
        self._site_ids: Dict[str, Optional[int]] = {"tv": None, "movie": None}
        # 由插件自身停用而取消勾选的 domain_key（区别于用户在站点管理里手动取消的）
        self._deactivated_by_us: set = set()
        try:
            saved = self.get_data("_pthdtv_deactivated")
            if isinstance(saved, list):
                self._deactivated_by_us = {str(x) for x in saved}
        except Exception:
            pass
        # 上次同步到站点行的插件配置 Cookie 摘要：区分「插件配置改了要同步」与「站点行被手改要保留」
        self._cookie_hashes: Dict[str, str] = {}
        try:
            saved_hashes = self.get_data("_pthdtv_cookie_hashes")
            if isinstance(saved_hashes, dict):
                self._cookie_hashes = {str(k): str(v) for k, v in saved_hashes.items()}
        except Exception:
            pass
        self._is_clone_instance = bool(getattr(self, "is_clone", False))
        self._last_status: Dict[str, str] = {"tv": "未运行", "movie": "未运行"}

    # ---- 生命周期与配置 ----

    def init_plugin(self, config: dict = None) -> None:
        """加载插件配置并重置缓存与连接状态，按需挂载/卸载站点管理模式钩子。"""
        cfg = dict(config or {})
        self._enabled = bool(cfg.get("enabled"))
        self._is_clone_instance = bool(getattr(self, "is_clone", False))
        self._site_mode = bool(cfg.get("site_mode", True))
        if self._is_clone_instance and self._site_mode:
            # 分身与本体共用固定 parser 键、两条站点行与模块级域名钩子：分身强制走插件源模式，避免互摘钩子
            logger.warning("PthdtvSource 插件分身不支持「显示在站点管理」模式，已按插件全局源模式运行")
            self._site_mode = False
        self._cookie_tv = str(cfg.get("cookie_tv") or "").strip()
        self._cookie_movie = str(cfg.get("cookie_movie") or "").strip()
        self._tv_base = (str(cfg.get("tv_base") or "").strip() or SITES["tv"]["default_base"]).rstrip("/")
        self._movie_base = (str(cfg.get("movie_base") or "").strip() or SITES["movie"]["default_base"]).rstrip("/")
        self._prefer_torrent = bool(cfg.get("prefer_torrent", True))
        self._exclude_vip = bool(cfg.get("exclude_vip", True))
        self._insecure_tls = {
            "tv": bool(cfg.get("tv_insecure_tls")),
            "movie": bool(cfg.get("movie_insecure_tls")),
        }
        try:
            self._cache_minutes = max(1, min(120, int(cfg.get("cache_minutes") or 20)))
        except (TypeError, ValueError):
            self._cache_minutes = 20
        raw_tr = cfg.get("extra_trackers")
        user_trackers: List[str] = []
        if isinstance(raw_tr, str):
            user_trackers = [x.strip() for x in re.split(r"[\r\n,]+", raw_tr) if x.strip()]
        elif isinstance(raw_tr, (list, tuple)):
            user_trackers = [str(x).strip() for x in raw_tr if str(x).strip()]
        # 「附加」语义：用户填写的 tracker 追加在默认列表之后；缺省或清空仍保留默认 19 条
        self._extra_trackers = _collect_unique_trackers(list(DEFAULT_TRACKERS) + user_trackers)
        self._reset_caches_and_sessions()
        self._last_status = {
            "tv": "已启用，待搜索验证" if (self._enabled and self._cookie_tv) else ("已启用（未填 Cookie）" if self._enabled else "未启用"),
            "movie": "已启用，待搜索验证" if (self._enabled and self._cookie_movie) else ("已启用（未填 Cookie）" if self._enabled else "未启用"),
        }
        self._refresh_hooks_and_sites()

    def _refresh_hooks_and_sites(self) -> None:
        """根据 enabled/site_mode 同步宿主钩子与 MP 站点表；异常只记日志不影响插件主流程。"""
        global _ACTIVE_PLUGIN, _EXTRA_DOMAIN_HOSTS
        if getattr(self, "_is_clone_instance", False):
            # 分身不注册/不摘除全局钩子，也不读写共享站点行
            return
        try:
            if self._enabled and self._site_mode:
                _ACTIVE_PLUGIN = self
                _EXTRA_DOMAIN_HOSTS = {
                    h for h in (_extract_hostname(self._tv_base), _extract_hostname(self._movie_base)) if h
                }
                self._setup_site_mode()
            else:
                if _ACTIVE_PLUGIN is self:
                    _ACTIVE_PLUGIN = None
                self._teardown_site_mode()
        except Exception as err:
            logger.error("同步站点管理配置失败（不影响插件接口取种）：%s", err)

    def get_state(self) -> bool:
        """获取插件启用状态。"""
        return bool(self._enabled)

    def _is_own_torrent(self, torrent: Any) -> bool:
        """判断一条资源是否来自本插件接入的两站（按站点名或回调 enclosure URL 识别）。"""
        if torrent is None:
            return False
        site_name = str(getattr(torrent, "site_name", "") or "")
        if site_name in SITE_LABELS:
            return True
        enc = str(getattr(torrent, "enclosure", "") or "")
        pid = self._plugin_id()
        if pid and f"/plugin/{pid}/torrent/" in enc:
            return True
        return f"/plugin/{PLUGIN_ID_DEFAULT}/torrent/" in enc

    def _lookup_site_downloader(self, site_id: Any) -> str:
        """按 DB 站点 ID 查询站点管理里配置的下载器名称（查不到或离线环境返回空串）。"""
        if site_id is None:
            return ""
        try:
            _, _, site_oper_cls = self._site_mode_parts()
            row = site_oper_cls().get(int(site_id))
            return str(getattr(row, "downloader", None) or "").strip() if row is not None else ""
        except Exception:
            return ""

    @eventmanager.register(ChainEventType.ResourceDownload, priority=5)
    def on_resource_download(self, event: Any = None) -> None:
        """
        下载前兜底 BT 任务路由到 BT 下载器（8079），并把目录对齐到 8079 可写且 MP 可读的 `/downloads/qb2`：
        - 本插件两站：默认交 `bt`（修复手动弹窗把 `site_downloader` 清空的问题）；
        - 其它站点：若 `torrent.site_downloader` 或站点管理配置为 `bt`，也走 `bt`；
          （修复 `/api/v1/download/` 无条件把 `site_downloader` 覆写为 `downloader` 参数导致回退默认 `pt` 的问题）
        - 保存目录：当最终交给 `bt` 且 `save_path` 为空时改为 `/downloads/qb2`（MP 自动追加媒体分类子目录）；
          若指向 `/downloads/qb1` 或其子目录（8079 未挂载 qb1），平移为 `/downloads/qb2` 对应子路径；其它目录不改动；
        - 用户显式手选了非 `bt` 的下载器（`data.downloader`，或 v3.4 手动弹窗 / 站点管理写在
          `torrent.site_downloader` 的选择）时尊重手选、不改动；弹窗清空 `site_downloader` 时
          按 `torrent.site` 回查站点管理行，行内仍为非 bt 下载器则写回该值并保持目录不变。
        """
        if not self._enabled or event is None or getattr(event, "event_data", None) is None:
            return
        data = event.event_data
        if getattr(data, "cancel", False):
            return
        context = getattr(data, "context", None)
        torrent = getattr(context, "torrent_info", None) if context is not None else None
        if torrent is None:
            return
        options = getattr(data, "options", None)
        cur_save = str((options or {}).get("save_path") or "").strip() if isinstance(options, dict) else ""
        explicit_dl = str(getattr(data, "downloader", None) or "").strip()
        if not explicit_dl:
            # MP v3.4 手动弹窗（POST /api/v1/download/）与站点管理行的下载器选择写在
            # torrent.site_downloader（此时事件的 data.downloader 恒为 None），同样视为显式选择
            explicit_dl = str(getattr(torrent, "site_downloader", None) or "").strip()
        if not explicit_dl and self._is_own_torrent(torrent):
            # 手动下载接口会用弹窗的 downloader 覆盖 torrent.site_downloader（未选即为空）：
            # 回查站点管理行（torrent.site = 站点行 id）仍保留的下载器，避免丢掉站点管理的选择
            row_dl = self._lookup_site_downloader(getattr(torrent, "site", None))
            if row_dl and row_dl != BT_DOWNLOADER:
                # 站点行明确配置了非 bt 下载器：写回 site_downloader（接口已清空）并尊重，不改目录
                torrent.site_downloader = row_dl
                return
            explicit_dl = row_dl

        if explicit_dl and explicit_dl != BT_DOWNLOADER:
            # 用户显式手选了其它下载器（弹窗/接口/站点管理/订阅）：不覆盖下载器与目录
            return

        if self._is_own_torrent(torrent) or explicit_dl == BT_DOWNLOADER:
            target_dl = BT_DOWNLOADER
        else:
            site_dl = self._lookup_site_downloader(getattr(torrent, "site", None))
            if site_dl != BT_DOWNLOADER:
                return
            target_dl = BT_DOWNLOADER

        torrent.site_downloader = target_dl
        if isinstance(options, dict):
            new_save = _align_bt_save_path(cur_save)
            if new_save and options.get("save_path") != new_save:
                options["save_path"] = new_save

    def stop_service(self) -> None:
        """
        宿主停用/卸载/重载/关闭前调用：清理会话与搜索缓存并释放当前实例引用，绝不在关闭流程里改 DB
        （避免重启后丢失用户勾选）。不摘 SPIDER_PARSER_CLASSES 注册：停用路径下两条站点行仍为 active，
        保留 PthdtvSpider 注册可让宿主查表命中它并由 _ACTIVE_PLUGIN 为空返回明确错误，而不是落到通用
        SiteSpider 去抓论坛页面；真正摘钩子由 enabled=False/关闭站点模式触发的 _teardown_site_mode 负责。
        """
        global _ACTIVE_PLUGIN
        self._reset_caches_and_sessions()
        if _ACTIVE_PLUGIN is self:
            _ACTIVE_PLUGIN = None

    def _save_deactivated_set(self) -> None:
        """把由插件停用的 domain_key 集合持久化到插件 KV，使 MP 重启后仍能精确恢复。"""
        try:
            self.save_data("_pthdtv_deactivated", sorted(self._deactivated_by_us))
        except Exception:
            pass

    def _save_cookie_hashes(self) -> None:
        """持久化插件配置 Cookie 的摘要（仅 MD5，不存原文），供下次同步判断是否变更。"""
        try:
            self.save_data("_pthdtv_cookie_hashes", dict(self._cookie_hashes))
        except Exception:
            pass

    def _reset_caches_and_sessions(self) -> None:
        """清空搜索/分页元数据缓存并关闭持久 requests 会话。"""
        if hasattr(self, "_cache_lock"):
            with self._cache_lock:
                self._search_cache.clear()
                self._page_meta.clear()
        for sess in list(getattr(self, "_sessions", {}).values()):
            try:
                sess.close()
            except Exception:
                pass
        self._sessions = {}

    # ---- 站点管理模式（宿主站点表 + 自定义 Spider） ----

    def _site_mode_parts(self):
        """延迟导入宿主站点模式依赖，离线单测或宿主差异场景下可明确失败并被上层捕获。"""
        from app.db.oper.site import SiteOper  # type: ignore
        from app.application.site.sites import SitesHelper  # type: ignore
        from app.modules import indexer as indexer_module  # type: ignore

        return indexer_module, SitesHelper, SiteOper

    def _target_base_urls(self) -> Dict[str, str]:
        return {"tv": self._tv_base, "movie": self._movie_base}

    def _known_domain_keys(self) -> List[Tuple[str, str, str]]:
        """返回 [(site_key, domain_key, base_url)]（domain_key 按当前包装后的 site_domain 计算）。"""
        bases = self._target_base_urls()
        out = []
        for sk in ("tv", "movie"):
            base_url = bases[sk].rstrip("/")
            dk = _resolve_site_domain_key(base_url)
            if dk:
                out.append((sk, dk, base_url))
        return out

    def _setup_site_mode(self) -> None:
        """挂载三级域名解析与 Spider，并把两个站同步到 MP 站点管理（幂等）。"""
        indexer_module, SitesHelper, SiteOper = self._site_mode_parts()
        _install_domain_hook(indexer_module.IndexerModule)
        indexer_module.SPIDER_PARSER_CLASSES[SPIDER_PARSER_NAME] = PthdtvSpider
        indexer_module._SPECIALIZED_SEARCH_ARGUMENTS[SPIDER_PARSER_NAME] = ("keyword", "mtype", "page")
        try:
            indexer_module._pthdtv_spider_owner = self  # 记录当前注册者，避免旧实例/分身误摘共享注册
        except Exception:
            pass

        helper = SitesHelper()
        op = SiteOper()
        site_ids, created_ids = self._sync_site_rows(helper, op, create_active=True)
        self._site_ids = site_ids
        # 只在首次建站点行时把 ID 加入默认搜索/订阅列表；用户后续在 MP 设置里取消勾选不会被反复加回
        self._append_site_ids_to_default_config(created_ids)

    def _sync_site_rows(self, helper: Any, op: Any, create_active: bool = True) -> Tuple[Dict[str, Optional[int]], List[int]]:
        """
        同步两个站点的 add_indexer 声明与 DB 站点行。
        返回 (各站 DB id, 本次新建行的 id 列表)。
        已存在的行只同步 cookie/url/domain，绝不覆盖用户在站点管理里的 is_active、pri、ua；
        例外是上次由插件自身停用（而非用户手动取消）的行，在重新启用时自动恢复勾选。
        站点域名变更时按站点名复用旧行并更新 domain/url（不再新建第二条），历史同名残留行会被停用。
        """
        site_ids: Dict[str, Optional[int]] = {"tv": None, "movie": None}
        created_ids: List[int] = []
        rows = list(op.list() or [])
        current_dks = set()
        for sk, dk, base_url in self._known_domain_keys():
            current_dks.add(dk)
            url = base_url + "/"
            plugin_cookie = self._site_cfg(sk)[1]
            helper.add_indexer(domain=dk, indexer=build_indexer_config(sk, base_url))
            row = op.get_by_domain(dk)
            if row is None:
                # 域名变了：按站点名找原行复用，避免每次改域名都新增第二条同名站点。
                # 历史库可能有同名重复行：优先 active 行、排除已被插件停用的残留行，再取 id 最大者，
                # 避免选中旧的残留行（其 Cookie/下载器可能早已过期）而把真正在用的行误停用。
                name_rows = [r for r in rows if str(getattr(r, "name", "") or "") == SITES[sk]["label"]]
                if name_rows:
                    active_rows = [r for r in name_rows if getattr(r, "is_active", False)]
                    pool = [
                        r for r in (active_rows or name_rows)
                        if str(getattr(r, "domain", "") or "") not in self._deactivated_by_us
                    ]
                    if not pool:
                        pool = active_rows or name_rows
                    row = max(pool, key=lambda r: int(getattr(r, "id", 0) or 0))
            if row is None:
                ok, msg = op.add(
                    name=SITES[sk]["label"],
                    domain=dk,
                    url=url,
                    pri=int(SITES[sk]["site_order"]),
                    is_active=bool(create_active),
                    public=0,
                    cookie=plugin_cookie,
                    ua=UA,
                    proxy=0,
                    render=0,
                    timeout=30,
                    limit_interval=0,
                    limit_count=0,
                    limit_seconds=0,
                    downloader=BT_DOWNLOADER,
                )
                row = op.get_by_domain(dk)
                if not ok:
                    logger.warning("新增站点 %s 失败：%s", SITES[sk]["label"], msg)
                elif row is not None and getattr(row, "id", None):
                    created_ids.append(int(row.id))
            else:
                old_domain = str(getattr(row, "domain", "") or "")
                patch: Dict[str, Any] = {}
                if old_domain != dk:
                    patch["domain"] = dk
                if url and getattr(row, "url", None) != url:
                    patch["url"] = url
                # 插件配置 Cookie 变更（或行内尚无 Cookie）时同步到行；用户只在站点管理手改的行 Cookie 保留
                row_cookie = str(getattr(row, "cookie", "") or "").strip()
                if plugin_cookie and (not row_cookie or _cookie_digest(plugin_cookie) != self._cookie_hashes.get(sk)):
                    patch["cookie"] = plugin_cookie
                # 只在原下载器为空时补默认 bt，不覆盖用户在站点管理里的显式选择
                if not str(getattr(row, "downloader", None) or "").strip():
                    patch["downloader"] = BT_DOWNLOADER
                if dk in self._deactivated_by_us or (old_domain and old_domain in self._deactivated_by_us):
                    self._deactivated_by_us.discard(old_domain)
                    self._deactivated_by_us.discard(dk)
                    if not getattr(row, "is_active", False):
                        patch["is_active"] = True
                if patch:
                    row = op.update(row.id, patch) or row
            if plugin_cookie:
                self._cookie_hashes[sk] = _cookie_digest(plugin_cookie)
            site_ids[sk] = int(row.id) if row is not None and getattr(row, "id", None) else None
        # 清理历史残留：同名但不在当前域名集合里的行（旧域名/旧版本重复创建）停用，避免一条资源被重复搜到
        for r in list(op.list() or []):
            rname = str(getattr(r, "name", "") or "")
            rdomain = str(getattr(r, "domain", "") or "")
            if rname in SITE_LABELS and rdomain not in current_dks and getattr(r, "is_active", False):
                op.update(r.id, {"is_active": False})
                self._deactivated_by_us.add(rdomain)
        self._save_deactivated_set()
        self._save_cookie_hashes()
        return site_ids, created_ids

    def _append_site_ids_to_default_config(self, new_ids: List[Optional[int]]) -> None:
        """把两站 DB id 追加进默认搜索/订阅站点列表（保留已有项原样，含历史重复项）。"""
        valid = [i for i in new_ids if isinstance(i, int)]
        if not valid:
            return
        try:
            from app.application.configuration import get_configured_system_config  # type: ignore

            getter = setter = get_configured_system_config()
        except Exception:
            try:
                from app.db.oper.systemconfig import SystemConfigOper  # type: ignore

                getter = setter = SystemConfigOper()
            except Exception:
                return
        for key in ("IndexerSites", "RssSites"):
            try:
                cur = getter.get(key)
                cur_list = list(cur) if isinstance(cur, (list, tuple)) else []
                merged = cur_list + [i for i in valid if i not in cur_list]
                if merged != cur_list:
                    setter.set(key, merged)
            except Exception as err:
                logger.warning("更新系统默认站点配置 %s 失败：%s", key, err)

    def _uninstall_site_hooks(self) -> None:
        """摘除站点模式运行时钩子（不写 DB）；已被新实例或插件分身接管时不动共享注册。"""
        if getattr(self, "_is_clone_instance", False):
            return
        if _ACTIVE_PLUGIN is not None and _ACTIVE_PLUGIN is not self:
            return
        try:
            indexer_module, _, _ = self._site_mode_parts()
        except Exception:
            return
        owner = getattr(indexer_module, "_pthdtv_spider_owner", None)
        if owner is not None and owner is not self:
            return
        try:
            indexer_module.SPIDER_PARSER_CLASSES.pop(SPIDER_PARSER_NAME, None)
            indexer_module._SPECIALIZED_SEARCH_ARGUMENTS.pop(SPIDER_PARSER_NAME, None)
            indexer_module._pthdtv_spider_owner = None
        except Exception:
            pass
        _restore_domain_hook()

    def _teardown_site_mode(self) -> None:
        """
        停用插件或关闭站点模式时的清理：
        1) 把本插件对应的两条 DB 站点置为 is_active=False 并记入 _deactivated_by_us；
        2) 摘除 SPIDER_PARSER_CLASSES 注册并恢复原生 get_site_domain。
        """
        if getattr(self, "_is_clone_instance", False):
            return
        indexer_module = None
        try:
            indexer_module, SitesHelper, SiteOper = self._site_mode_parts()
        except Exception:
            indexer_module = None

        if indexer_module is not None:
            try:
                op = SiteOper()
                rows = list(op.list() or [])
                # 按站点名 / 当前域名 key / 主机名三路匹配：域名改过的旧行也能停用
                for sk in ("tv", "movie"):
                    candidates = {self._target_base_urls()[sk], SITES[sk]["default_base"]}
                    cand_hosts = {_extract_hostname(b) for b in candidates}
                    cand_domains = {_resolve_site_domain_key(b) for b in candidates}
                    for row in rows:
                        row_domain = str(getattr(row, "domain", "") or "")
                        row_url = str(getattr(row, "url", "") or "")
                        row_name = str(getattr(row, "name", "") or "")
                        if (
                            row_name in SITE_LABELS
                            or row_domain in cand_domains
                            or _extract_hostname(row_url) in cand_hosts
                        ) and getattr(row, "is_active", False):
                            op.update(row.id, {"is_active": False})
                            self._deactivated_by_us.add(row_domain)
            except Exception as err:
                logger.debug("停用本插件站点行跳过：%s", err)
            self._save_deactivated_set()
            self._uninstall_site_hooks()
        else:
            _restore_domain_hook()

    def _site_cfg(self, site_key: str) -> Tuple[str, str, str]:
        """返回指定站的 (base_url, cookie, encoding)；cookie 为插件配置值。"""
        if site_key == "tv":
            return self._tv_base, self._cookie_tv, SITES["tv"]["encoding"]
        return self._movie_base, self._cookie_movie, SITES["movie"]["encoding"]

    def _site_row(self, site_key: str) -> Any:
        """取站点管理里对应的 DB 行（未启用站点模式、分身或离线环境返回 None）。"""
        if not self._site_mode or getattr(self, "_is_clone_instance", False):
            return None
        try:
            _, _, SiteOper = self._site_mode_parts()
            op = SiteOper()
            sid = self._site_ids.get(site_key)
            row = op.get(int(sid)) if sid else None
            if row is None:
                row = op.get_by_domain(_resolve_site_domain_key(self._site_cfg(site_key)[0]))
            return row
        except Exception:
            return None

    def _effective_cookie(self, site_key: str) -> str:
        """当前生效 Cookie：站点管理行里手改的值优先（与 test_connection 一致），其次插件配置。"""
        row = self._site_row(site_key)
        row_cookie = str(getattr(row, "cookie", "") or "").strip() if row is not None else ""
        if row_cookie:
            return row_cookie
        return self._site_cfg(site_key)[1]

    def _plugin_id(self) -> str:
        """当前运行实例 ID（兼容插件分身）。"""
        return self.__class__.__name__

    def _callback_base_url(self) -> Tuple[str, str]:
        """计算 MP 容器内部回调本插件 API 的基础地址与 API_TOKEN（API_TOKEN 仅作 enclosure 签名密钥，不再拼进 URL）。"""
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
                from app.runtime.settings import get_runtime_setting  # type: ignore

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

    def _api_prefix(self) -> str:
        """宿主 API 版本前缀（通常 /api/v1），优先运行配置，失败回退默认值。"""
        prefix = ""
        try:
            from app.sdk.config import settings as _settings  # type: ignore

            prefix = str(getattr(_settings, "API_V1_STR", "") or "")
        except Exception:
            pass
        if not prefix:
            try:
                from app.runtime.settings import get_runtime_setting  # type: ignore

                prefix = str(get_runtime_setting("API_V1_STR") or "")
            except Exception:
                pass
        normalized = prefix.strip().strip("/")
        return "/" + normalized if normalized else "/api/v1"

    def _enclosure_secret(self) -> str:
        """enclosure 签名密钥：宿主 API_TOKEN 仅作 HMAC 密钥，不再拼进 URL。"""
        try:
            return str(self._callback_base_url()[1] or "")
        except Exception:
            return ""

    def _verify_enclosure_access(self, site_key: str, tid: str, exp: str, sig: str, apikey: str) -> bool:
        """校验取种接口访问权：HMAC 签名（exp+sig）为主，兼容 1.2.2 及更早版本已流出的 apikey 旧链接。"""
        secret = self._enclosure_secret()
        if not secret:
            return False
        if apikey and hmac.compare_digest(str(apikey).encode("utf-8"), secret.encode("utf-8")):
            return True
        if not sig or not exp:
            return False
        try:
            exp_ts = int(exp)
        except (TypeError, ValueError):
            return False
        if exp_ts < int(time.time()):
            return False
        expect = enclosure_signature(secret, site_key, str(tid), exp_ts)
        return hmac.compare_digest(expect.encode("utf-8"), str(sig).encode("utf-8"))

    # ---- HTTP 层（带 Cookie 持久化 + 单站串行限速） ----

    def _get_session(self, site_key: str) -> Any:
        """按当前配置的 Cookie 串构建或复用该站的 requests.Session（Cookie 变更时自动重建）。"""
        import requests

        cookie = self._effective_cookie(site_key)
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

    def _http_get(
        self,
        site_key: str,
        url: str,
        referer: Optional[str] = None,
        max_bytes: int = 0,
        same_origin: Optional[Tuple[str, str, int]] = None,
    ) -> Tuple[int, str, bytes]:
        """
        向目标论坛发起 GET 请求并返回 (status_code, final_url, raw_bytes)。
        独立方法便于离线单测直接替换；禁用环境代理避免论坛流量被意外转发；默认校验 TLS 证书。
        对 429/5xx 与网络错误（含流式读取响应体时的传输异常）最多尝试 3 次（间隔 >=1s，遵守 Retry-After 但封顶 5s）。
        max_bytes>0 时流式读取，仅接受 bencode 字典开头且不超限的种子附件。
        same_origin 不为 None（附件下载）时：禁用自动重定向，手动逐跳校验 scheme+hostname+端口与给定
        origin 一致；站外跳转不发请求，直接返回该 3xx 状态与站外目标地址，由调用方丢弃。
        """
        import requests

        if same_origin is not None and _url_origin(url) != same_origin:
            return 0, url, b""

        sess = self._get_session(site_key)
        headers = {}
        if referer:
            headers["Referer"] = referer

        lock = self._rate_locks[site_key]
        verify_tls = not self._insecure_tls.get(site_key, False)
        try:
            retryable_errors: Tuple[type, ...] = (requests.exceptions.RequestException, OSError, TimeoutError)
        except AttributeError:
            retryable_errors = (OSError, TimeoutError)
        redirect_statuses = (301, 302, 303, 307, 308)
        attempts = 3
        last_status = 0
        last_url = url
        last_raw = b""
        last_err: Optional[Exception] = None
        for attempt in range(attempts):
            resp = None
            offsite_status = 0
            offsite_target = ""
            with lock:
                wait = 1.0 - (time.monotonic() - self._last_req_ts[site_key])
                if wait > 0:
                    time.sleep(wait)
                try:
                    with requests_temp_no_proxy(sess):
                        if same_origin is None:
                            resp = sess.get(
                                url,
                                headers=headers,
                                timeout=(5, 20),
                                allow_redirects=True,
                                verify=verify_tls,
                                stream=bool(max_bytes),
                            )
                        else:
                            cur = url
                            for _hop in range(5):
                                resp = sess.get(
                                    cur,
                                    headers=headers,
                                    timeout=(5, 20),
                                    allow_redirects=False,
                                    verify=verify_tls,
                                    stream=bool(max_bytes),
                                )
                                code = int(getattr(resp, "status_code", 0) or 0)
                                loc = ""
                                if code in redirect_statuses:
                                    hdrs = getattr(resp, "headers", None) or {}
                                    loc = str(hdrs.get("Location") or hdrs.get("location") or "").strip()
                                if not loc:
                                    break
                                nxt = urljoin(cur, loc)
                                if _url_origin(nxt) != same_origin:
                                    offsite_status = code
                                    offsite_target = nxt
                                    break
                                try:
                                    resp.close()
                                except Exception:
                                    pass
                                resp = None
                                cur = nxt
                            else:
                                # 同源重定向超过 5 跳：放弃本次响应并走重试/失败分支
                                resp = None
                except retryable_errors as err:
                    last_err = err
                    resp = None
                finally:
                    self._last_req_ts[site_key] = time.monotonic()
            if offsite_status and offsite_target:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                return offsite_status, offsite_target, b""
            if resp is None:
                if attempt + 1 < attempts:
                    time.sleep(min(5.0, 1.0 + attempt))
                    continue
                raise last_err if last_err is not None else RuntimeError("request failed")
            try:
                last_status = int(resp.status_code)
                last_url = str(resp.url)
                try:
                    last_raw = self._read_bounded(resp, max_bytes) if max_bytes else (resp.content or b"")
                    retry_delay = self._retry_delay(resp, attempt) if last_status in HTTP_RETRY_STATUSES else 0.0
                except retryable_errors as err:
                    last_err = err
                    if attempt + 1 < attempts:
                        time.sleep(min(5.0, 1.0 + attempt))
                        continue
                    raise
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
            if last_status not in HTTP_RETRY_STATUSES:
                return last_status, last_url, last_raw
            if attempt + 1 < attempts and retry_delay > 0:
                time.sleep(retry_delay)
        return last_status, last_url, last_raw

    @staticmethod
    def _retry_delay(resp: Any, attempt: int) -> float:
        """计算重试等待秒数：优先 Retry-After（封顶 5 秒），否则 1+attempt 秒。"""
        delay = 1.0 + max(0, int(attempt))
        try:
            ra = str((getattr(resp, "headers", None) or {}).get("Retry-After") or "").strip()
            if ra:
                parsed = float(ra)
                if parsed >= 0:
                    delay = parsed
        except Exception:
            pass
        return min(5.0, delay)

    @staticmethod
    def _read_bounded(resp: Any, max_bytes: int) -> bytes:
        """
        流式读取种子附件：首字节必须是 d（bencode 字典），超过 max_bytes 即中止并返回空字节。
        传输层异常（连接重置/读超时等）向上抛出，交给 _http_get 的重试循环；其它异常按无效内容返回空字节。
        """
        if max_bytes <= 0:
            return resp.content or b""
        buf = bytearray()
        try:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                if not buf:
                    if chunk[:1] != b"d":
                        return b""
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    return b""
        except Exception as err:
            if _is_retryable_error(err):
                raise
            return b""
        return bytes(buf)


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
        """
        声明插件源搜索模块入口。
        站点管理模式（site_mode=True）下返回空字典，统一走站点管理里的 PthdtvSpider 通道，
        既避免「站点搜索 + 插件全局源」双通道重复抓取，也让勾选/取消勾选站点立即生效。
        """
        if not self._enabled or self._site_mode:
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

        # 只查有生效 Cookie 的站点（站点管理行手改值优先于插件配置）
        site_keys = [k for k in site_keys if self._effective_cookie(k)]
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

        # 跨站或分页重复 tid 去重（_search_one_site 内部已按 exclude_vip 过滤）
        dedup: List[Dict[str, Any]] = []
        seen_tids = set()
        for item in collected:
            uniq = (item["site_key"], item["tid"])
            if uniq in seen_tids:
                continue
            seen_tids.add(uniq)
            dedup.append(item)

        return [self._to_torrent_info(d) for d in dedup]

    async def async_search_torrents(self, **kwargs: Any) -> List[Any]:
        """异步搜索入口：把同步搜索放入线程池执行，避免阻塞宿主事件循环。"""
        return await asyncio.to_thread(self.search_torrents, **kwargs)

    def _raise_on_failed_page(self, site_key: str, status: int, final_url: str, text: str) -> None:
        """校验搜索响应：登录跳转或 HTTP 非 200 时记录状态并抛 SiteSearchError（不写缓存/分页元数据）。"""
        label = SITES[site_key]["label"]
        if self._is_login_redirect(final_url, text):
            self._last_status[site_key] = "Cookie 失效或未登录（被跳转登录/注册页）"
            logger.warning("%s 搜索被重定向到登录页，请更新 Cookie", label)
            raise SiteSearchError("Cookie 失效或未登录（被跳转登录/注册页）")
        if status != 200:
            self._last_status[site_key] = f"搜索请求失败 HTTP {status}"
            logger.warning("%s 搜索请求失败 HTTP %s", label, status)
            raise SiteSearchError(f"搜索请求失败 HTTP {status}")

    def _search_one_site(self, site_key: str, keyword: str, page_num: int) -> List[Dict[str, Any]]:
        """搜索单个站点（page_num 为 Discuz 1 起始页码），带结果缓存、分页元数据与 Cookie 失效检测。

        失败时抛 SiteSearchError（由调用方记 warning 并跳过），不写缓存与分页元数据，
        避免把失败页缓存成空结果或误标「无下一页」导致翻页提前终止。
        """
        cache_key = (site_key, keyword.casefold(), page_num)
        meta_key = cache_key
        now = time.monotonic()
        with self._cache_lock:
            cached = self._search_cache.get(cache_key)
            if cached and cached[0] > now:
                return [dict(x) for x in self._apply_vip_filter(cached[1])]

        base_url, _, encoding = self._site_cfg(site_key)
        page_size = int(SITES[site_key]["page_size"])
        searchid: Optional[str] = None
        raw_count = 0
        has_more = False

        if page_num == 1:
            url = search_first_url(base_url, keyword, encoding)
            status, final_url, raw = self._http_get(site_key, url)
            text = self._decode_bytes(raw, encoding)
            self._raise_on_failed_page(site_key, status, final_url, text)
            searchid = extract_searchid(final_url) or extract_searchid(url)
            raw_count, has_more = parse_page_meta(text, page_num, page_size)
            if not searchid:
                # 少数 Discuz 配置直接 200 渲染搜索页（URL 无 searchid），直接解析当前页
                items = parse_search_list(text, site_key, base_url)
                self._store_cache(cache_key, items, None, meta=(raw_count, has_more if raw_count else False))
                self._last_status[site_key] = f"搜索正常（无 searchid 直出 {len(items)} 条）"
                return [dict(x) for x in self._apply_vip_filter(items)]
            items = parse_search_list(text, site_key, base_url)
            self._store_cache(cache_key, items, searchid, meta=(raw_count, has_more))
            self._last_status[site_key] = f"正常，本页 {len(items)} 条（原始 {raw_count} 条，{'有' if has_more else '无'}下一页）"
            return [dict(x) for x in self._apply_vip_filter(items)]

        # 请求第 2+ 页：需要同关键词第 1 页的 searchid（过期缓存视为不存在，先刷新第 1 页）
        first_key = (site_key, keyword.casefold(), 1)
        with self._cache_lock:
            first_cached = self._search_cache.get(first_key)
            if first_cached and first_cached[0] <= now:
                self._search_cache.pop(first_key, None)
                self._page_meta.pop(first_key, None)
                first_cached = None
        if first_cached and first_cached[2]:
            searchid = first_cached[2]
        else:
            self._search_one_site(site_key, keyword, 1)
            with self._cache_lock:
                first_cached = self._search_cache.get(first_key)
                if first_cached:
                    searchid = first_cached[2]
        if not searchid:
            # 第 1 页本身无 searchid 直出且确实有第 2 页时，退回带 &page=N 的首搜 URL 尝试
            if first_cached and first_cached[1]:
                url = search_first_url(base_url, keyword, encoding) + f"&page={page_num}"
                status, final_url, raw = self._http_get(site_key, url)
                text = self._decode_bytes(raw, encoding)
                self._raise_on_failed_page(site_key, status, final_url, text)
                raw_count, has_more = parse_page_meta(text, page_num, page_size)
                items = parse_search_list(text, site_key, base_url)
                self._store_cache(cache_key, items, None, meta=(raw_count, has_more))
                self._last_status[site_key] = f"正常，第 {page_num} 页 {len(items)} 条（原始 {raw_count} 条）"
                return [dict(x) for x in self._apply_vip_filter(items)]
            self._set_page_meta(meta_key, 0, False)
            return []

        url = search_page_url(base_url, searchid, page_num)
        status, final_url, raw = self._http_get(site_key, url)
        text = self._decode_bytes(raw, encoding)
        self._raise_on_failed_page(site_key, status, final_url, text)
        raw_count, has_more = parse_page_meta(text, page_num, page_size)
        items = parse_search_list(text, site_key, base_url)
        self._store_cache(cache_key, items, searchid, meta=(raw_count, has_more))
        self._last_status[site_key] = f"正常，第 {page_num} 页 {len(items)} 条（原始 {raw_count} 条，{'有' if has_more else '无'}下一页）"
        return [dict(x) for x in self._apply_vip_filter(items)]

    def _apply_vip_filter(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not self._exclude_vip:
            return [dict(x) for x in items]
        return [dict(x) for x in items if not x.get("vip")]

    def _set_page_meta(self, meta_key: Tuple[str, str, int], raw_count: int, has_more: bool) -> None:
        with self._cache_lock:
            self._page_meta[meta_key] = (int(raw_count), bool(has_more))
            if len(self._page_meta) > 300:
                # 先清掉没有对应搜索缓存的孤立元数据，再按插入顺序裁到 300 条
                for k in [k for k in self._page_meta if k not in self._search_cache and k != meta_key]:
                    self._page_meta.pop(k, None)
                if len(self._page_meta) > 300:
                    # 超限裁剪时同步删除成对的搜索缓存，保持「meta ⊆ cache」不变量，避免缓存命中却丢分页信息
                    for k in list(self._page_meta.keys())[: len(self._page_meta) - 300]:
                        self._page_meta.pop(k, None)
                        self._search_cache.pop(k, None)

    def _get_page_meta(self, site_key: str, keyword: str, page_num: int, filtered_count: int) -> Tuple[int, bool]:
        """读取某次搜索缓存对应的过滤前条数与 has_more；无记录时保守退回按过滤后条数判断。"""
        meta_key = (site_key, keyword.casefold(), page_num)
        with self._cache_lock:
            meta = self._page_meta.get(meta_key)
        if meta is not None:
            return meta
        return filtered_count, False

    def _store_cache(
        self,
        cache_key: Tuple[str, str, int],
        items: List[Dict[str, Any]],
        searchid: Optional[str],
        meta: Optional[Tuple[int, bool]] = None,
    ) -> None:
        """写入搜索缓存并顺手淘汰过期键，防止长期运行无限增长。"""
        now = time.monotonic()
        expire = now + self._cache_minutes * 60
        with self._cache_lock:
            expired_keys = [k for k, v in self._search_cache.items() if v[0] <= now]
            for k in expired_keys:
                self._search_cache.pop(k, None)
                self._page_meta.pop(k, None)
            # 上限保护：最多保留 300 个关键词分页
            if len(self._search_cache) >= 300:
                for k in sorted(self._search_cache.keys(), key=lambda x: self._search_cache[x][0])[:60]:
                    self._search_cache.pop(k, None)
                    self._page_meta.pop(k, None)
            self._search_cache[cache_key] = (expire, [dict(x) for x in items], searchid)
            if meta is not None:
                self._page_meta[cache_key] = (int(meta[0]), bool(meta[1]))
            for k in [k for k in self._page_meta if k not in self._search_cache]:
                self._page_meta.pop(k, None)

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

    def _build_enclosure(self, site_key: str, tid: Any) -> str:
        """构造指向插件按需取种接口的下载 URL（HMAC 短时签名 + 随机 nonce；不再携带全局 API Token）。"""
        base, secret = self._callback_base_url()
        exp = int(time.time()) + ENCLOSURE_SIG_TTL
        sig = enclosure_signature(secret, site_key, str(tid), exp)
        nonce = uuid.uuid4().hex[:12]
        params = f"r={nonce}&exp={exp}&sig={sig}"
        return f"{base}{self._api_prefix()}/plugin/{self._plugin_id()}/torrent/{site_key}/{tid}?{params}"

    def _to_spider_result(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """
        转成 PthdtvSpider 返回给 IndexerModule 的字典。
        只允许包含 TorrentInfo 业务字段（site/cookie/site_order 由 IndexerModule.__parse_result 统一注入）。
        """
        return {
            "title": item["title"],
            "description": item.get("description") or None,
            "enclosure": self._build_enclosure(item["site_key"], item["tid"]),
            "page_url": item["page_url"],
            "size": float(item["size"] or 0),
            "seeders": 1,
            "pubdate": item.get("pubdate"),
            "uploadvolumefactor": 1.0,
            "downloadvolumefactor": 1.0,
            "hit_and_run": False,
            "labels": ["PTHDTV" if item["site_key"] == "tv" else "电影网", "免积分"],
            "pri_order": int(item.get("site_order") or 0),
            "category": item.get("category"),
        }

    def _to_torrent_info(self, item: Dict[str, Any]) -> Any:
        """把内部条目转成宿主 TorrentInfo（供插件源模式 search_torrents 返回）。"""
        site_key = item["site_key"]
        return TorrentInfo(
            site=None,
            site_name=item["site_name"],
            site_downloader=BT_DOWNLOADER,
            title=item["title"],
            description=item["description"] or None,
            enclosure=self._build_enclosure(site_key, item["tid"]),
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
                # 取种链接自带 HMAC 签名（exp+sig），不再在 URL 里携带全局 API Token
                "allow_anonymous": True,
                "summary": "按需获取高清影视论坛种子/磁力",
            },
            {
                "path": "/status",
                "endpoint": self.api_status,
                "methods": ["GET"],
                "summary": "查看插件两站 Cookie 与搜索状态",
            },
        ]

    def api_torrent(
        self,
        site_key: str,
        tid: str,
        r: str = "",
        exp: str = "",
        sig: str = "",
        apikey: str = "",
    ) -> Response:
        """
        实时抓取帖子页，优先返回注入公共 tracker 的 .torrent 字节，兜底返回磁力文本。
        访问控制：HMAC 签名（exp+sig，由 _build_enclosure 生成），兼容旧链接的 apikey 参数。
        """
        del r
        tid_s = str(tid or "").strip()
        if site_key not in SITES or not (tid_s.isascii() and tid_s.isdigit()) or len(tid_s) > 20:
            return Response(content=b"invalid site_key or tid", status_code=400, media_type="text/plain; charset=utf-8")
        if not self._enabled:
            return Response(content=b"plugin disabled", status_code=503, media_type="text/plain; charset=utf-8")
        if not self._verify_enclosure_access(site_key, tid_s, exp, sig, apikey):
            return Response(content=b"invalid or expired signature", status_code=403, media_type="text/plain; charset=utf-8")
        base_url, _, encoding = self._site_cfg(site_key)
        if not self._effective_cookie(site_key):
            return Response(
                content=f"插件未配置 {SITES[site_key]['label']} Cookie".encode("utf-8"),
                status_code=503,
                media_type="text/plain; charset=utf-8",
            )

        thread_url = f"{base_url}/forum.php?mod=viewthread&tid={int(tid_s)}"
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

        # 1) 优先下载 .torrent 附件（MP 可解析文件清单，便于订阅精确选集；
        #    剧集站恒优先种子：MP v3.4 整季/多集订阅只认种子文件清单，磁力拿不到集数）
        if self._prefer_torrent or site_key == "tv":
            att_urls = find_attachment_urls(text, base_url)
            # 非图片附件（无 nothumb=yes）优先，去重后最多探测 3 个，避免对图片附件白跑请求
            seeds = [u for u in att_urls if "nothumb=yes" not in u.lower()]
            cand_urls: List[str] = []
            seen_att = set()
            for u in seeds or att_urls:
                dedup_key = re.sub(r"(?i)[?&]nothumb=yes", "", u)
                if dedup_key in seen_att:
                    continue
                seen_att.add(dedup_key)
                cand_urls.append(u)
                if len(cand_urls) >= 3:
                    break
            base_origin = _url_origin(base_url)
            if base_origin is None:
                logger.debug("站点 base_url 非 http(s)，跳过附件下载：%s", str(base_url)[:120])
                cand_urls = []
            for att_url in cand_urls:
                try:
                    a_status, a_final, a_raw = self._http_get(
                        site_key,
                        att_url,
                        referer=thread_url,
                        max_bytes=ATTACHMENT_MAX_BYTES,
                        same_origin=base_origin,
                    )
                    if _url_origin(a_final) != base_origin:
                        logger.debug("附件重定向到站外，跳过：%s", str(a_final)[:120])
                        continue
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
            content=f"帖子 {tid_s} 未找到可用附件或磁力（可能已删帖或权限不足）".encode("utf-8"),
            status_code=502,
            media_type="text/plain; charset=utf-8",
        )

    def api_status(self) -> Dict[str, Any]:
        """返回插件运行与 Cookie 状态摘要（不包含 Cookie 原文）。"""
        return {
            "enabled": self._enabled,
            "site_mode": self._site_mode,
            "site_ids": dict(self._site_ids),
            "version": self.plugin_version,
            "sites": {
                "tv": {
                    "base": self._tv_base,
                    "has_cookie": bool(self._effective_cookie("tv")),
                    "status": self._last_status.get("tv", ""),
                },
                "movie": {
                    "base": self._movie_base,
                    "has_cookie": bool(self._effective_cookie("movie")),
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
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "enabled", "label": "启用插件"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "site_mode",
                                        "label": "显示在站点管理",
                                        "hint": "在「站点管理」生成两个可勾选站点；关闭则退回插件全局源模式（不可按站勾选）",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "prefer_torrent",
                                        "label": "优先返回 .torrent 文件",
                                        "hint": "开启后可让 MP 解析文件清单精确选集并注入公共 Tracker；关闭时电影站返回磁力，剧集站仍优先返回 .torrent（MP v3.4 整季/多集订阅需种子文件清单）",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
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
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "tv_insecure_tls",
                                        "label": "剧集站跳过 TLS 证书校验",
                                        "hint": "默认校验证书；仅当该站证书异常（自签/过期）导致请求失败时开启",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "movie_insecure_tls",
                                        "label": "电影站跳过 TLS 证书校验",
                                        "hint": "同上；两站分别控制",
                                        "persistent-hint": True,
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
                                        "label": "附加公共 Tracker（每行一个，追加在默认 19 条之后；清空仍用默认；已剔除失效与默认端口重复项）",
                                        "rows": 6,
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
                                "2) 「显示在站点管理」开启时：两站以「高清剧集网 / 高清电影网」出现在站点管理，默认启用并加入默认搜索/订阅站点列表；"
                                "在站点管理里勾选或取消勾选即可精确控制搜索哪一站；Cookie 以站点管理行内值为准（站点管理里直接改立即生效），"
                                "在本插件保存配置时若插件 Cookie 有变化才会同步覆盖站点行，未变化则保留站点行的手改值。"
                                "3) 下载器分流：PT 站走 pt（8081），BT 站（含本插件两站及动漫花园、MiKan、Nyaa 等配置为 bt 的站点）走 bt（8079），"
                                "交给 bt 的任务若未指定保存目录或落在 /downloads/qb1 会自动改到 /downloads/qb2（需配置对应下载器监控目录与容器挂载）；"
                                "4) 域名经常变动，若搜索失败请先检查上方两个站点地址是否还能打开；"
                                "5) 请勿在站点管理里删除这两个站点，删除后下次保存本插件配置会按插件配置重新创建。"
                            ),
                        },
                    },
                ],
            },
        ], {
            "enabled": False,
            "site_mode": True,
            "prefer_torrent": True,
            "exclude_vip": True,
            "tv_base": SITES["tv"]["default_base"],
            "movie_base": SITES["movie"]["default_base"],
            "cookie_tv": "",
            "cookie_movie": "",
            "cache_minutes": 20,
            "tv_insecure_tls": False,
            "movie_insecure_tls": False,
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
                    {
                        "component": "VCardSubtitle",
                        "text": (
                            f"模式：{'站点管理模式（可在站点管理勾选，DB ID：' + ', '.join(str(i) for i in st['site_ids'].values() if i) + '）' if st['site_mode'] and st['enabled'] else ('插件全局源模式（site_mode=False）' if st['enabled'] else '未启用')}"
                        ),
                    },
                    {"component": "VList", "props": {"lines": "two"}, "content": rows},
                ],
            }
        ]
