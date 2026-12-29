# PthdtvSource · 高清影视论坛源（MoviePilot v3 插件）

把 **高清剧集网（PTHDTV，`10002.baidubaidu.win`）** 与 **高清电影网（`10000.baidubaidu.win`）** 接入 MoviePilot v3 **站点管理**，作为**可勾选的独立站点**参与手动搜索与订阅，同时保留原生插件全局源模式作为备选。

> 插件代码中**不包含任何 Cookie、密码或 API Token**；两站登录 Cookie 只在 MoviePilot 插件配置（或站点管理对应站点）里填写。

## 支持的功能

### 站点管理模式（`site_mode=True`，默认开启）
- 启用插件后自动在 MP「站点管理」创建/更新两条站点：
  - **高清剧集网** — domain `10002.baidubaidu.win`，优先级 `10`，电影/剧集类型声明为剧集（TV）
  - **高清电影网** — domain `10000.baidubaidu.win`，优先级 `11`，媒体类型声明为电影（Movie）
- **域名解析精确到三级子域**：包装宿主 `IndexerModule.get_site_domain`，仅对 `*.baidubaidu.win` 三级域名（以及插件配置里自定义的两站主机名）返回完整三级域名，其余站点完全沿用宿主原解析规则（不会把 `m-team.cc` 等现有站点混成同一个域名）。停用插件或关闭站点模式时还原钩子，插件重载时自动解包旧包装（v1.2.4）。
- **自定义专站解析器 `PthdtvSpider`**：注册进宿主 `SPIDER_PARSER_CLASSES`，处理剧集站 UTF-8 / 电影站 GBK 编码、`searchid` 提取与翻页、分页栏 `has_more` 上报（供订阅搜索判断停页），并支持站点管理里的「测试」按钮（`test_connection` 校验 Cookie 登录态）。
- **默认启用、参与全局搜索与订阅**：
  - 新建站点时 `is_active=True`，并把两站 DB `id` **追加**到 `IndexerSites`（默认搜索站点）与 `RssSites`（默认订阅站点），**保留已有配置项原样**（不删改其他站点，也不去重历史配置）。
  - 只在首次创建 DB 行时追加一次；之后你在 MP 站点管理里取消某站 `is_active`、或在设置里从默认站点列表移除某站，插件再次保存配置都**不会强行改回你的选择**。
  - **Cookie 与域名变更（v1.2.4）**：运行时以站点管理行里的 Cookie 为优先（行内手改立即生效）；插件保存配置时只在插件 Cookie 的 MD5 摘要发生变化时才覆盖同步站点行，未变化则保留行内手改值。修改两站域名时按站点名称优先复用 active 旧站点行并更新 domain/url（不再新增第二条同名站点，也不拾取历史残留旧行），历史残留的同名旧行会自动停用。
  - **插件分身**：MP 多实例（分身）强制回退到插件全局源模式，不注册/摘除共享钩子、不读写共享站点行，避免与本体互摘注册。
  - 配置里停用插件（`enabled=False` 触发 `init_plugin`）时，自动把这两站设为 `is_active=False` 并摘除 `PthdtvSpider` 与域名钩子，防止残留站点触发通用爬虫报错；重新启用时自动恢复此前由插件停用的站点（你在站点管理手动取消的不会被恢复）。站点管理里直接停用插件只走 `stop_service`（不改 DB），此时保留 `PthdtvSpider` 注册，由空活动实例直接返回「未启用」错误，不会误抓论坛。
- **无重复搜索**：站点管理模式下 `get_module()` 返回 `{}`，所有搜索都通过宿主 `IndexerModule` 走站点目录。勾选哪个站就只搜哪个站；两站都启用时自然都参与全局搜索。站点搜索按媒体类型分流（剧集站只查电视剧、电影站只查电影，音乐类型直接跳过）。

### 插件源模式（`site_mode=False`）
- 关闭「显示在站点管理」开关后，插件回到通过 `get_module()` 暴露 `search_torrents` / `async_search_torrents` 的传统插件源模式（不支持按站点勾选隔离，全局搜索时两站都查）。

### 两种模式共用能力
- 自动处理编码差异与列表过滤：GBK / UTF-8 查询编码、GB18030 解码回退、自动过滤乱码截断标题与无影视规格的广告帖、可选过滤 VIP 专属帖。
- 每站独立串行限速（≥1 秒）与搜索结果缓存（默认 20 分钟）；对 429/5xx 与网络瞬态错误最多重试 3 次（遵守 `Retry-After` 但封顶 5 秒）。搜索失败（登录跳转 / HTTP 非 200）不写缓存、不误报「无下一页」，而是返回错误状态供宿主重试或展示（v1.2.4）。
- **按需取种**：搜索阶段只解析列表；只有 MP 决定下载某条资源时，才回调插件 HTTP 接口（URL 带随机 nonce 避免 MP FileCache 旧文件缓存干扰；v1.2.3 起改用 `exp`+`sig` 的 HMAC 短时签名（7 天有效、绑定站点与 tid），不再把 MP 全局 `API_TOKEN` 拼进 URL；取种路由 `allow_anonymous`，由插件自行验签，旧版 `apikey=` 链接仍兼容）：
  1. 进帖子页实时提取新鲜时间戳签名的附件链接，下载 `.torrent` 二进制（仅接受与站点同源——scheme/主机/端口三者一致——的附件链接，重定向逐跳校验且站外跳转不发请求，防 SSRF 与 Cookie 外泄；非图片附件（不带 `nothumb=yes`）优先，去重后最多探测 3 个；流式读取上限 8 MB 并要求 bencode 字典开头，读取阶段的传输异常同样纳入重试，v1.2.4）；
  2. 向种子顶层注入公共 Tracker（`announce-list`），**不改变 `info` 字典与 `infohash`**，绕过已失效的官方 `tracker1.itzmx.com`：
     - 默认内置 **19 个实测可在家庭网络出 peer 的公共 Tracker（14 个 HTTP/HTTPS + 5 个实测 Working 的 UDP；v1.2.2 起在网关清除残留 nftables 阻断 fake-IP UDP 后重新纳入验证通过的 UDP）**；
     - 自动合并原种子的 `announce-list` 与 `announce`，按归一化 URL（小写协议/主机、去默认端口 `:80`/`:443`）去重，每个 tracker 独立一个 tier（配合 qB `announce_to_all_tiers=True` 并行汇报）；
     - 强制剔除已知失效的 `tracker1.itzmx.com`；
  3. 优先返回 `.torrent` 二进制（MP 可解析文件清单用于订阅精确选集），取不到附件时自动回退到 `torrent_info` 页磁力（去 `dn` 广告前缀、公共 Tracker 优先、上限 24 条）。**剧集站无论 `prefer_torrent` 开关如何都优先返回种子**（MP v3.4 整季/多集订阅只认种子文件清单，磁力拿不到集数），电影站在 `prefer_torrent=False` 时直接返回磁力（v1.2.4）。
- 插件配置页可改两站当前可用域名（这两站落地域名变动频繁，改后保存会自动同步到站点管理对应行）。

### 下载器分流与目录配套（v1.2.0+，v1.2.1 完善）
- 两站本质为公共 BT（种子 `private=False`），默认路由到名为 **`bt`** 的下载器（如 `192.168.1.170:8079`）；PT 站点（馒头等）走名为 **`pt`** 的下载器（如 `:8081`）。在 MP「站点管理」里给每个站点选择下载器即可（两站新建行默认填 `bt`；已有非空值不覆盖；为空时保存插件自动补 `bt`）。
- **手动弹窗与目录兜底（`ResourceDownload` 事件，v1.2.1 起；v1.2.3 修正手选尊重）**：
  - MP 下载接口 `/api/v1/download/` 与 `/api/v1/download/add` 在弹窗未选下载器时会提交 `downloader=None` 并覆盖站点的 `site_downloader`；插件在下载前事件中重新判定：
    - 用户显式手选的非 `bt` 下载器一律尊重：`data.downloader` 为空时，v3.4 手动弹窗 / 站点管理写入 `torrent.site_downloader` 的选择视为显式选择（v1.2.3 修复此前本插件两站会被强制改回 `bt` 的问题）；若手动下载接口把 `site_downloader` 清空（弹窗未选），本插件两站会按 `torrent.site` 回查站点管理行，行内仍为非 `bt` 下载器时写回该值并保持目录不变（v1.2.3 复审补充）；
    - 本插件两站：未显式手选其它下载器时默认交 `bt`；
    - 其它站点：`torrent.site_downloader`（或按 `torrent.site` 查站点管理配置）为 `bt` 时同样交 `bt`，避免动漫花园、MiKan、Nyaa 等在手动弹窗里误落回默认 `pt`；用户显式手选 `bt` 时也强制对齐目录。
  - **保存目录对齐**：交给 `bt` 的任务，若 `save_path` 为空则设为 `/downloads/qb2`（MP 按目录配置自动追加 `外语电影`、`国漫` 等分类子目录）；若指向 `/downloads/qb1` 或其子目录（8079 未挂载 `qb1`，MP 默认可选目录却常落在 `qb1`），等价平移到 `/downloads/qb2` 对应子路径（实测入库媒体库路径与原 `qb1` 规则完全一致）；其它自定义路径不动。
- **8079 下载器与目录必须满足的条件**（否则文件下在 MP 容器看不到的地方、无法自动整理）：
  1. 在 MP 下载器 `bt` 设置中关闭「自动分类/自动管理目录」（`config.category=false`），`path_mapping` 保持 `[]`，使 qB 严格使用 MP 传入的 `save_path`（`/downloads/qb2/<分类>`），而不是 qB 全局 TMM 目录；
  2. 8079 容器挂载 `/vol2/1000/data/movie_pilot_downloads/qb2` 到 `/downloads/qb2`（MP 容器挂载 `/vol2/1000/data/movie_pilot_downloads` 到 `/downloads` 后，两侧路径字符串与物理文件完全一致；切勿把 8079 的 `/downloads` 根目录暴露给 MP 目录监控，以免误扫 SubHub 遗留文件）；
  3. 在 MP「目录设置」中**保留原有两条 `/downloads/qb1/` 目录不变**，按现有「电影」「电视剧」两条各镜像新增一条（共 4 条），新行的 `download_path` 设为 `/downloads/qb2/`、`monitor_type` 设为 `downloader`（下载器监控）、`priority` 设为 `10`/`11`（大于原 0/1，不影响 PT 默认目录选择），其余 `library_path`、`media_type`、`library_category_folder` 等字段与原行保持一致（这样剧集仍入 `/media/<分类>`、电影仍入 `/media/电影/<分类>`，互不串库，也不会误处理 `/downloads/qb1` 下的 PT 任务）；
  4. 建议在 8079 qB WebUI 关闭「自动从 URL 添加 tracker」（`add_trackers_from_url_enabled=false`），避免把订阅源列表里大量已超时的 UDP tracker 塞进每个种子；同时可在 8079 开启 `add_trackers_enabled` 并填入同样的 19 个公共 tracker（14 个 HTTP/HTTPS + 5 个实测 Working 的 UDP），使不经过本插件接口的磁力/种子（如动漫花园磁力）也能自动补齐有效公共 tracker。注意两点：
     - 若网关为 OpenClash fake-IP 模式，须确保没有第三方 nftables 规则拦截转发链到 `198.18.0.0/15` 的 UDP（例如旧 Open-Box 停用后残留的 `table inet openbox` 中匹配 `openbox-tun` 的丢弃规则，OpenClash 的 TUN 设备名为 `utun`）；同时建议在 OpenClash 自定义规则中将这些 tracker 域名置顶设为 `DIRECT`，防止代理机场节点丢弃 BT UDP 流量。
     - 通过 Web API `addTrackers` 手动给**已存在**的种子追加 tracker 会全部落进 `tier 0`（在 `announce_to_all_trackers=false` 时按 BEP-12 被当作首个成功者的备胎而不再汇报），且不要在一次运行会话中高频批量调用 `editTracker` 或把 `max_concurrent_http_announces` 调得太小（保持 `50` 左右）；新增 tracker 应交给全局 `add_trackers` 或插件注入的 `announce-list`（天然每个独立 tier），必要时重启一次下载器使配置干净加载。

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
   POST /api/v1/plugin/source/PthdtvSource/install
   {"repo_url": "https://github.com/<你的账号>/<仓库名>", "force": true}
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
| `enabled` | 启用插件（默认 `false`） |
| `site_mode` | **显示在站点管理**（默认 `true`）：生成「高清剧集网」「高清电影网」两个可勾选站点；`false` 为传统插件全局源模式 |
| `cookie_tv` | **剧集站完整 Cookie**（浏览器 F12 → Network → 任意请求 → Request Headers 的 `Cookie` 整串，需包含 HttpOnly 的 `*_auth`）。站点管理模式下运行时以站点管理行内 Cookie 为准；插件保存配置时仅在插件 Cookie 变化时覆盖同步到「高清剧集网」行（v1.2.4） |
| `cookie_movie` | **电影站完整 Cookie**（同上，两站 Cookie 不通用）。同步规则同 `cookie_tv`（对应「高清电影网」行） |
| `tv_base` / `movie_base` | 两站当前可访问域名，默认 `https://10002.baidubaidu.win` / `https://10000.baidubaidu.win` |
| `tv_insecure_tls` / `movie_insecure_tls` | 默认 `false`（校验证书）：仅当该站证书异常（自签/过期）导致请求失败时，按站开启跳过 TLS 证书校验（v1.2.3 起默认由 `verify=False` 改为校验证书） |
| `prefer_torrent` | 默认 `true`：优先返回注入公共 tracker 的 `.torrent`；`false`：电影站直接返回清洗后的磁力链接，剧集站仍优先 `.torrent`（整季订阅需文件清单，v1.2.4） |
| `exclude_vip` | 默认 `true`：过滤标题或简介带 `VIP专属` 的帖子 |
| `cache_minutes` | 搜索结果缓存分钟数（默认 20） |
| `extra_trackers` | 附加公共 Tracker 列表（换行分隔；始终**追加**在默认 19 条（14 个 HTTP/HTTPS + 5 个 UDP）之后，清空仍使用默认列表；自动剔除 `tracker1.itzmx.com` 并归一化去重，v1.2.4 起不再因清空而丢失默认 Tracker） |

### 查看插件运行状态

```bash
curl "http://<MP地址>:3000/api/v1/plugin/PthdtvSource/status?apikey=<你的MP_API_TOKEN>"
```

返回 `site_mode`、两站在 MP 站点管理里的数据库 `site_ids`、各站 Cookie 是否已填与最近搜索状态。**不会返回 Cookie 内容**。

## 本地离线测试

无需 MoviePilot 运行环境、无需联网（站点管理测试用内存假 `SiteOper`/`SitesHelper`/`IndexerModule`）：

```bash
python -I tests/test_pthdtvsource.py
```

## 已知边界与注意事项

1. **下载链是否真能拉到数据取决于做种者**：这两站官方 tracker 源站当前不可用，种子靠 DHT / 公共 tracker 找 peer。做种 peer 主要是国内宽带 IP，热门资源较易连上，冷门资源可能无速度。
2. **订阅分页**：站点管理模式下支持通过 `searchid` 翻页，并受 MP `SEARCH_RESOURCE_PAGES`（默认 1，可在 MP 设置调大）与 `MAX_SEARCH_PAGES` 约束；宿主通过 classmethod `get_search_page_size()` 统一取单页容量（拿不到站点信息），插件固定返回两站较小值 30（剧集站实际 50、电影站 30），因此以每页返回条数判定末页时可能较保守；第 1 页缓存过期会自动重搜刷新 `searchid`（v1.2.4）。**插件源模式（关闭站点管理）下宿主对插件源不启用 SearchScan 翻页，只能取第 1 页**；需要多页订阅请使用站点管理模式。
3. **删除站点行**：若手动在站点管理里删除这两行，下次保存插件配置时会按插件配置重新创建并追加回默认站点列表；若希望彻底移除，请先关闭插件或关闭 `site_mode`。
4. **下载器与目录**：两站默认走 `bt` 下载器（8079）与 `/downloads/qb2/` 目录（需按上文「下载器分流与目录配套」配置目录监控与 `category=false`）；未配置 `bt` 下载器前请勿启用路由，否则 MP 会报「未找到指定的下载器实例」。
5. **只读纪律**：插件不自动回帖、不点内购下单、不请求退出登录链接；下载附件实测不消耗积分。
6. **TLS 与取种链接**：v1.2.3 起默认校验 TLS 证书（两站 2026-12 实测证书有效）；取种 enclosure 链接带 7 天有效的 HMAC 签名并绑定站点与 tid，旧链接（`apikey=`）仍可用；签名密钥为 MP 全局 `API_TOKEN`，更换 `API_TOKEN` 后尚未下载的旧 enclosure 链接会失效（重新搜索即可）。v1.2.4 起链接中的 API 前缀读取宿主 `API_V1_STR`（默认 `/api/v1`），取种接口在插件禁用时返回 503、拒绝非 ASCII 数字 tid。
7. **站点行保护与清理**：`stop_service`（宿主停用/卸载/重载/关闭插件时调用）只清理会话与缓存并释放当前实例引用，不写数据库，也不摘 `PthdtvSpider` 注册（停用路径下站点行仍 active，保留注册可让宿主查表命中它并由空活动实例返回明确错误，而非落到通用 `SiteSpider` 抓论坛页面；真正摘钩子由 `enabled=False`/关闭站点模式时的 teardown 负责）；站点行 `is_active` 由「用户手选」与「插件停用记录（`_pthdtv_deactivated`）」区分，重启后仍能精确恢复插件停用的站点而不干扰用户手动取消的站点。
