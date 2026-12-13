# ltxlib Torznab 索引器适配服务 — 设计稿

状态：设计+代码完成，未部署。机主确认后部署（一步步确认规矩）。
日期：2026-12-13。依据探查：`~/workspace/projects/ltxlib-probe/`（README / ltx_client.py / ltx_full_verify.py / ltx_query_batch.py）。

## 1. 目标与形态

把 ltxlib（全 LTX 资源库，约 8401 部）包装成标准 Torznab 索引器，Prowlarr 以
Generic Torznab 接入；SakuraMedia 订阅选种时自动包含 LTX 源，现有选种策略
（必选 LTX、偏好 LTX-C、1–40 GiB、做种 ≥1）直接生效。存量手动批量提交与本服务无关、不受影响。

```
SakuraMedia ──Torznab──> Prowlarr ──Torznab──> ltxlib-torznab (NAS 新容器)
                                                    │  ① 过门委托
                                                    ├──> turnstile-solver (NAS Stack 207, 同出口)
                                                    │  ② 加密会话查番号 (经代理 7890)
                                                    └──> ltxlib.dpdns.org
```

## 2. Torznab 接口映射

单端点 `GET /api?t=...`（Prowlarr Generic Torznab 约定），可选 `apikey` 参数校验。

| t 值 | 行为 |
|---|---|
| `caps` | 返回能力 XML：search 可用、分类 6000（XXX）/ 6010 等、limits max=100 default=50 |
| `search` | `q` 提取番号 → 查 ltxlib → 有货返回 1 条 item，无货返回空 channel |
| `tvsearch`/`movie` | 同 search（Prowlarr 可能用 movie 模式带 imdbid，无 q 时返回空） |

番号提取：从 `q` 用正则 `[A-Za-z]{2,10}-?\d{2,6}` 及 FC2 形态提取并规范化为
`大写字母-数字`（如 `snos494`→`SNOS-494`）；提取不到返回空结果（不报错，避免 Prowlarr 标记索引器故障）。
注：SakuraMedia 经 Prowlarr 搜索时 q 一般就是番号，提取规则以此为准。

响应 item 字段（Torznab RSS 2.0 + torznab:attr）：

- `title`：改写规则见 §3
- `guid`：`ltxlib:<番号>`（稳定不变，Prowlarr/SakuraMedia 去重靠它）
- `link` / `enclosure url`：magnet 链接（ed2k 时 enclosure type 仍填 `application/x-bittorrent`？
  见 §4 风险；优先 magnet，探查实测 linkType 以 magnet 为主）
- `size` / `torznab:attr name="size"`：占位策略见 §4
- `torznab:attr name="seeders"` / `peers`：占位见 §4
- `torznab:attr name="category"`：6000
- `pubDate`：缓存写入时间（无则当前时间）
- `comments`：`https://ltxlib.dpdns.org/movie/<番号>`

## 3. 标题改写规则（关键）

ltxlib 原文件名不带 LTX 标记，SakuraMedia 选种按标题 LTX 关键字判定必选，
故适配器统一改写标题：

```
<番号>-LTX
```

例：`SNOS-494-LTX`。若 ltxlib 元数据能区分中字（metadata 字段待部署后实测确认），
中字版改写为 `<番号>-LTX-C` 以命中「偏好 LTX-C」；无法区分时一律不带 -C，
避免误标中字。改写只影响 Torznab 标题与最终下载任务名/入库文件名标记，不改资源本身。

## 4. 大小 / 做种占位策略

ltxlib 接口 size=0（未知）、无做种数。SakuraMedia 选种硬条件 1–40 GiB、做种 ≥1，
填 0 会被过滤掉，故必须占位：

- `size`：占位 `LTX_PLACEHOLDER_SIZE_GIB`，默认 **6 GiB**（LTX 实测多为 4–7 GiB，落在选种区间中部）
- `seeders`：占位 `LTX_PLACEHOLDER_SEEDERS`，默认 **10**；`peers`=seeders
  （不能填太高：与 sukebei/Nyaa 真实做种数同场排序时，虚高会让 ltxlib 永远压过真实源；
  10 是「可用但不碾压」的折中，LTX 必选规则本身已保证 LTX 优先于非 LTX）

风险明示：占位大小与真实文件不符，个别超大/超小文件入库后才知道；115 离线下载
对 magnet 实际大小无预筛，与存量手动提交同一口径，机主已知悉。
ed2k 链接经 Torznab/Prowlarr 转交 SakuraMedia 是否被接受未实测：策略为 magnet 优先，
只有 ed2k 时仍返回（enclosure type 填 `application/x-ed2k`），部署验证步实测一条。

## 5. 缓存策略：实时查 + 结果缓存（不做全目录同步）

- 搜索实时查 ltxlib（单番号一次 items/query），结果写本地缓存（具名卷 `/data/cache.json`，
  或 sqlite；首版 JSON 文件足够）。
- 命中缓存 TTL 默认 7 天（LTX 资源稳定）；未命中 TTL 默认 24 小时（新片可能后补）。
- 不做 8401 部全目录增量同步：订阅搜索是按番号点查，全目录同步增加过门频次与风控面，
  收益仅是省一次点查。后续若点查延迟/风控成问题再议。
- 缓存只存番号→{found, linkType, link, ts}，不存 cookie/token。

## 6. 过门与 cookie 续期（架构关键点）

探查实锤：Turnstile verify 必须在浏览器内 fetch 完成，纯 HTTP 带 token 恒 403；
token/cookie 绑出口 IP，求解与调用须同出口（NAS 经代理 10.10.10.250:7890）。

适配器本身是轻量 Python 服务、不带浏览器，过门委托给 NAS turnstile-solver（Stack 207）。
两种委托形态，部署前定一：

- **形态 A（推荐）**：给求解器 fork 加一个内部端点（如 `POST /ltx-gate`），
  浏览器内完成 verify 后返回 cookies+UA 给适配器。改动在 fork nj106/Turnstile-Solver，
  走 Actions 构建。适配器只存 cookie（内存+卷内文件，权限 600），过期/401/403 时重新委托。
- **形态 B**：适配器镜像自带 patchright+Chromium 自己过门。镜像大（~1.5GB）、
  与求解器功能重复、NAS 内存多一份浏览器。不推荐。

代码已按形态 A 的接口写（`GATE_URL` 环境变量指向求解器端点，
请求 `{base, sitekey, action}`，响应 `{cookies:[{name,value,domain,path}], user_agent, expires_at}`），
求解器端点未就绪前服务可启动、caps 正常、search 返回空并记日志（不崩）。
cookie 续期：查到 401/403 或 verify 过期时间临近（提前 10 分钟）时自动重新过门，
单飞锁防并发重复过门；过门失败退避（5 分钟）期间 search 返回缓存/空，不 hammer ltxlib。

加密会话（ECDH P-256 + HKDF + AES-256-GCM 解响应）照探查原型移植，
会话过期自动重建。请求带 Origin/Referer 与浏览器 UA，全程经代理 env。

## 7. 限流与风控

- 适配器对 ltxlib 点查串行化 + 最小间隔 `LTX_MIN_INTERVAL_S` 默认 2 秒
  （探查 2 秒间隔无风控；订阅搜索量低，够用）。
- 缓存命中不打 ltxlib。Prowlarr 侧给该索引器设合理的查询间隔（其默认即可）。
- 429/403 连续出现时熔断 30 分钟只回缓存，日志告警，不自动重试轰炸。

## 8. Prowlarr 接入参数（部署步执行，本步不改）

Prowlarr → Indexers → Add → Generic Torznab：

- Name：`ltxlib`
- URL：`http://10.10.10.50:<端口>/`（仅局域网，不开公网域名）
- API Key：与适配器 `TORZNAB_API_KEY` 一致（Stack 环境变量注入，不写仓库）
- Categories：6000
- 优先级：Prowlarr 索引器优先级数字越小越优先；ltxlib 设 **10**，
  sukebei/Nyaa 保持现状（通常 25）——LTX 源优先，但最终选种仍由 SakuraMedia 策略决定。

注意：Prowlarr 在 NAS（Stack 229），适配器同在 NAS，局域网直连不经代理；
适配器出网查 ltxlib 才走代理 env。

## 9. 部署形态（对照机主规矩）

- NAS 新 Stack（ep6），单容器，`network_mode: bridge`，不新建项目网络 ✔
- 具名卷顶层 `name: ltxlib_torznab_data` 固定卷名，挂 `/data`（缓存+cookie）✔
- Watchtower 标签 `com.centurylinklabs.watchtower.enable=true` ✔
- 代理走 Stack 环境变量插值，compose environment 显式引用 `${HTTP_PROXY}`/`${HTTPS_PROXY}`
  （NAS 值 http://10.10.10.250:7890）✔
- 端口：仅局域网发布（建议 9697，避开 Prowlarr 9696；部署前核对占用）——**待机主确认端口**
- mem_limit 256m（轻量服务，防异常膨胀；对照 NAS 内存紧张现状）——**例外/新增项，待确认**
- 密钥（TORZNAB_API_KEY）只放 Stack 环境变量，不进仓库 ✔
- 镜像：NAS 无 BuildKit，走 GitHub Actions 构建推 GHCR，compose 只写 image 拉取 ✔
  仓库选项（待机主选）：
  1. 新建公开仓 `nj106/ltxlib-torznab`（代码无密钥，公开无碍；GHCR 包默认公开可匿名拉）
  2. 放进现有 fork 仓子目录（构建 workflow 需单独配，耦合现有仓库）
  推荐 1，干净独立。
- 与求解器通信：局域网 `http://10.10.10.50:5077`（Stack 207 现端口）；
  求解器端点若需鉴权，密钥同样走 Stack 环境变量。

冲突项清单：无与已定规矩冲突项；新增常驻容器 1 个、mem_limit 与端口两项待确认（上）。

## 10. 代码结构

```
ltxlib-torznab/
├── DESIGN.md          本文件
├── app.py             单文件服务（stdlib http.server + cryptography）
├── requirements.txt   cryptography
├── Dockerfile         python:3.12-slim
└── docker-compose.yml 草案（部署时经 Portainer 建 Stack，env 占位）
```

app.py 要点：Torznab caps/search、番号提取、标题改写、占位大小/做种、
JSON 缓存 TTL、过门委托客户端、加密会话客户端、串行限流+熔断、/healthz。
全部参数走环境变量（见 app.py 头部注释），无硬编码密钥。

## 11. 分步实施（每步机主确认）

1. ✅ 设计稿+代码（本步）
2. 求解器 fork 加 /ltx-gate 端点（形态 A）+ Actions 构建；或机主改选形态 B
3. 建仓推代码、Actions 构建 GHCR 镜像
4. NAS 建 Stack 部署、健康检查、手动 Torznab 查询验证（caps/search 各一条，
   含 ed2k-only 与无货番号）
5. Prowlarr 加 Generic Torznab 索引器、测试搜索
6. SakuraMedia 订阅一部新片验证选种命中 ltxlib LTX 并下载入库
7. 观察一周（过门续期、风控、缓存命中）

## 12. 待机主确认项

1. 过门形态 A（改求解器 fork 加端点，推荐）还是 B（适配器自带浏览器）
2. 仓库方案 1（新建 nj106/ltxlib-torznab，推荐）还是 2
3. 端口 9697、mem_limit 256m 是否可
4. 占位值：size 6 GiB、seeders 10 是否可
5. Prowlarr 优先级 ltxlib=10 是否可

## 13. 部署实测修正（2026-12-13）

- 镜像 digest sha256:8414dd1a…，NAS Stack 232/ep6，Prowlarr 索引器 id 3（优先级 10），
  SakuraMedia 索引器条目 ltxlib（kind bt，挂 115 下载器 id 1）。
- **428 cryptoSession 根因**：crypto 会话响应设置的 cookie 必须由同一 CookieJar
  带到查询请求；app.py 原每请求新建 opener 丢失该 cookie，查询恒 428。
  修复：LtxClient 复用单一 opener，过门后重建；428 纳入重新过门分支。
- **Prowlarr 测试搜索不带 q**：空 q 返回缓存命中条目（无缓存时查 LTX_TEST_CODE
  默认 SNOS-494），否则 Prowlarr 判定索引器无结果拒绝创建。
- ed2k-only 实测：适配器 enclosure type=application/x-ed2k，Prowlarr 正常收录，
  SakuraMedia 候选 eligible=True（DASS-151）。
- 注意：修复版 app.py 已注入运行容器验证；仓库代码需同步推送重建镜像，
  否则容器重建/Watchtower 更新会回到旧代码。
