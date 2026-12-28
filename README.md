# PthdtvSource · 高清影视论坛源（MoviePilot v3 插件）

把 **高清剧集网（PTHDTV）** 与 **高清电影网** 的影视种子接入 MoviePilot v3 原生搜索与订阅链。

> 插件代码中**不包含任何 Cookie、密码或 API Token**；两站登录 Cookie 只在 MoviePilot 插件配置里填写。

## 支持的功能

- 作为 MP 插件资源源（`search_torrents` / `async_search_torrents`）参与**手动搜索**与**订阅搜索**，与 PT 站点结果合并、走 MP 原生媒体识别与过滤规则。
- 按 `mtype` 分流：电影只搜电影站，剧集只搜剧集站，未指定类型时两站并发搜（各自独立串行限速 ≥1 秒）。
- 自动处理两站编码差异：剧集站 UTF-8、电影站 **GBK 搜索与 GB18030 解码**。
- 自动过滤乱码截断标题、无影视规格的公告帖与（可选）VIP 专属帖。
- 搜索结果缓存（默认 20 分钟），不重复轰炸论坛搜索接口。
- **按需取种**：搜索阶段只解析列表；只有 MP 决定下载某条资源时，插件才回调自身接口（带一次性 nonce 避免 MP 本地 FileCache 旧缓存干扰）：
  1. 进帖子页实时提取新鲜时间戳签名的附件链接，下载 `.torrent` 二进制；
  2. 向种子顶层注入公共 Tracker（`announce-list`），**不改变 `info` 字典与 `infohash`**，绕过已失效的官方 `tracker1.itzmx.com`；
  3. 优先返回 `.torrent` 二进制（MP 可解析文件清单用于订阅精确选集），取不到附件时自动回退到 `torrent_info` 页磁力（去 `dn` 广告前缀、附公共 tracker）。
- 插件配置页可改两站当前可用域名（这两站落地域名变动频繁）。

## 安装方式（MoviePilot v3）

### 方式 A：从 GitHub 仓库安装（默认推荐）

1. 将本目录作为插件仓库放到 GitHub（公开仓库即可，代码无秘密）。
   目录结构：
   ```
   package.v3.json
   plugins.v3/pthdtvsource/__init__.py
   ```
2. 在 MP「设置 → 系统 → 插件市场」中把该仓库地址加入 `PLUGIN_MARKET`，或直接调用 MP 接口按仓库 URL 安装：
   ```
   POST /api/v1/plugin/source/PthdtvSource
   {"repo_url": "https://github.com/<你的账号>/<仓库名>"}
   ```
   本仓库 `release: false`，MP 会直接按 `plugins.v3/pthdtvsource/` 文件列表安装，无需打 Release 包。

### 方式 B：本地插件目录（无需 GitHub）

把 `plugins.v3/pthdtvsource/` 放到本地插件目录下的 `pthdtvsource/`，并在 MP 容器环境变量中配置：
```
PLUGIN_LOCAL_REPO_PATHS=/path/to/local-plugin-repo
```
然后在 MP 插件市场中从本地源安装 `PthdtvSource`。

## 配置说明

| 配置项 | 说明 |
| --- | --- |
| `enabled` | 启用插件 |
| `cookie_tv` | **剧集站完整 Cookie**（浏览器 F12 → Network → 任意请求 → Request Headers 的 `Cookie` 整串，需包含 HttpOnly 的 `*_auth`） |
| `cookie_movie` | **电影站完整 Cookie**（同上，两站 Cookie 不通用） |
| `tv_base` / `movie_base` | 两站当前可访问域名，默认 `https://10002.baidubaidu.win` / `https://10000.baidubaidu.win` |
| `prefer_torrent` | 默认 `true`：优先返回注入公共 tracker 的 `.torrent`；`false`：直接返回清洗后的磁力链接 |
| `exclude_vip` | 默认 `true`：过滤标题或简介带 `VIP专属` 的帖子 |
| `cache_minutes` | 搜索结果缓存分钟数（默认 20） |
| `extra_trackers` | 附加公共 Tracker 列表（换行分隔） |

### 查看插件运行状态

```bash
curl "http://<MP地址>:3000/api/v1/plugin/PthdtvSource/status?apikey=<你的MP_API_TOKEN>"
```

返回各站 Cookie 是否已填、最近一次搜索状态（例如是否被重定向到登录页）。**不会返回 Cookie 内容**。

## 本地离线测试

无需 MoviePilot 运行环境、无需联网：

```bash
python -I tests/test_pthdtvsource.py
```

## 已知边界与注意事项

1. **下载链是否真能拉到数据取决于做种者**：这两站官方 tracker 源站当前不可用，种子靠 DHT / 公共 tracker 找 peer。做种 peer 主要是国内宽带 IP，热门资源较易连上，冷门资源可能无速度。
2. **MP 订阅对插件源的调用次数**：按 MoviePilot 当前实现，订阅链的插件源查询固定只取一次（不翻页），手动搜索可翻页。因此建议配合关键词（如片名+4K）使用。
3. **与默认下载器的关系**：插件不接管下载器，资源统一走 MP 默认下载器（qBittorrent）并按 MP 下载目录与整理规则入库。
4. **只读纪律**：插件不自动回帖、不点内购下单、不请求退出登录链接；下载附件实测不消耗积分。
