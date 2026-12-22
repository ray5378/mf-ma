# mf-ma

MusicFlow 专用的 Music Assistant sidecar 镜像：**官方 MA 镜像原样不动**，只在 MA 启动前向进程内注入一层薄的兼容 shim。

独立成仓的原因：这层 shim 必须基于官方镜像（相同 Python 3.14 / Debian 13 / FFmpeg / aiosendspin），但入口和行为与官方镜像有差别，不能混在 MusicFlow 主镜像的构建流程里。MA 升级时只需要改一个 tag 重新构建本仓库，MusicFlow 镜像不用动。

## shim 做了什么

| 补丁 | 作用 | 原因 |
|---|---|---|
| ~~流直通~~ **已撤除（2026-12-10）** | ~~带 `musicflow_passthrough` 的 `PlayerMedia`，`resolve_stream_url` 直接返回原 URI~~ | B 迁移已完成：MF 只交原始字节（`/rest/membuf`），MA 必须走自己的 `/flow/` 出流，output plan（解码 → DSP → 编码）才生效。撤除前那两个代价（MA 侧 DSP 不生效、AirPlay 双层 EQ）随之消失。见 `SPEC.md` §2 |
| ~~DIDL MIME~~ **已撤除（2026-12-11）** | ~~修正 DLNA `protocolInfo` 的 MIME 并把 `DLNA.ORG_FLAGS=0150` 改为 `0170`~~ | 实测多余：MA 的 DIDL MIME 取自 `resolve_stream_url` 生成的 `/flow/.../<player>.<codec>` 扩展名，本身即正确；`0170`（connectionStall）当年是为 MF 直出流的时长不准加的，B 迁移后 MA 自己掌握时长，回官方默认标志 |
| ~~关闭 `_mass._tcp` 广告~~ **已撤除（2026-12-12）** | ~~`DiscoveryController._register_mass_service` 置空~~ | 越过「补丁只管自己的源与自己的播放链路」这条边界：关掉的是 MA 自身的服务广告，与 `/rest/membuf/` 无关。且 MF 与 MA 的服务类型（`_musicflow._tcp` / `_mass._tcp`）、实例名、mDNS 主机名三层互不重叠，共存不会产生记录冲突。MA 现按官方行为广播，HA 与第三方客户端可发现它 |
| ~~关闭 Sendspin 服务广告~~ **已撤除（2026-12-12）** | ~~`SendspinServer.start_server(advertise_addresses=[])`~~ | 同上。ESP32 是 sendspin 的 service 端、由 MA 主动拨号连它，MA 是否广告自身不影响我们的播放链路（`avahi-browse _sendspin._tcp` 实测仍是设备自己发的那条） |
| ~~Sendspin 强制 FLAC~~ **已撤除（2026-12-11）** | ~~覆盖 `PlayerV1Role._ensure_preferred_format` 优先选 FLAC~~ | 实测空操作：官方 `_ensure_preferred_format` 取 `filter_encodable_formats(client 支持格式)[0]`，而 ESP32 客户端把 `flac` 排在 `supported_formats` 首位，官方本身就选 FLAC（现网日志从未出现「固定 FLAC」那一行） |
| 组成员命令过滤 | 未认证且目标在组内的 `pause`/`stop` 一律忽略 | 成员切输入时设备侧发 STOP，MA 会重定向成停整组 |
| ~~组成员 `set_members`~~ **已撤除（2026-12-22）** | ~~给 Universal Player 补 `set_members` 转发~~ | MA 2.11.1 重写 Player/PlayerProtocol 模型并移除 `universal_player` provider：`sync_group` / `universal_group` 均原生实现 `set_members`，组内单台设备直投走新分组计划（`grouping.py`）调用协议自身的 `set_members`，缺口已不存在 |
| 死源归一 | `BuiltinProvider._get_media_info` 对 `/rest/membuf/` 源抛的 `InvalidDataError`（MF 5XX）改抛 `MediaNotFoundError` | MA 2.10.16 的 `load_next_queue_item` / 起播重试只 catch `(MediaNotFoundError, AudioError)`；漏网的 `InvalidDataError` 会冒到 sendspin `_produce_pending_chunks`（只有 try/finally）打死整个 playback 任务 —— 曲末静音到结束。归一后 MA 按官方语义标记 `available=False` 并跳到下一首 |
| 上一首缓冲延迟释放 | 切歌 N 秒（默认 45s，`MF_PREV_BUFFER_RELEASE_S` 可调）后把「上一首」从 `audio_in_scope` 放行（过期标记），再由官方 `release_unneeded_audio` → `release_if_unneeded` 安全释放其 PCM `AudioBuffer`；fire 前逐项复核（不是当前/下一首、非过渡中、会话仍活跃），`transitioning` 时有界重试；到期前点回上一首会自动重新纳入 scope | MA 2.11.1 的 `audio_in_scope` 仍把 `_played_before()` 的上一首（`index_in_buffer - 1`，eof 且无错）留在队列 scope 里，上一首 PCM 要一直留到再切下一首（一首 24bit 约 40~60MB）。投流队列未开 crossfade，这份上一首只是给「点上一首」秒切兜底：N 秒后释放，再点上一首回落 MF 冷路径回源；N 秒内点上一首不受影响。适用 MA `2.11.1` |
| 清空队列联动结束流会话 | `_clear` 之后若队列仍有 `session_id`，调 `_end_session` 结束旧流会话（旧 flow 立即 `_superseded`），并取消在途的起播/预灌/预缓冲定时器与上一首延迟释放任务 | 官方 `_clear` 只清 items 与缓冲、不动 `session_id`：MF 整队切换（新歌单/新队列）起播前会 `player_queues/clear(skip_stop)`，但旧 flow 流要等新 `play_index` 换 session 才退，旧 PCM 仍可能继续出声（2026-12-22 240 全屋：显示新队列首曲、出声旧曲，第一首播完切歌后才恢复）。不 stop 播放器，保证紧随的 `play_media` 仍能走 AirPlay 暖路径 |
| 版本信息页 | 给 MA webserver 挂免登录 `GET /mf/version`，展示 MF-MA 版本/commit/构建时间 + MA 上游版本 + 各补丁状态；加 `?format=json` 返回 JSON | 便于确认线上跑的是哪一版 |

启动日志会打印一行 `[MF_SHIM] version=... targets={...} mf_version=... mf_commit=...`。**任一核心补丁没命中都体现在 `targets` 里**，CI 的 Smoke 会拦。已撤除的项不会再出现在 `targets` 里：`passthrough`（2026-12-10）、`airplay_cold_lead`（2026-12-11）、`discovery` / `sendspin`（2026-12-12，服务广告回归 MA 官方行为）、`universal_set_members`（2026-12-22，MA 2.11.1 原生实现 `set_members`）。AirPlay 冷启动提前量回到 MA 官方的 `AIRPLAY_COLD_GROUP_START_LEAD_MS=2500`，**没有** `MF_AIRPLAY_COLD_LEAD_MS` 这个环境变量了 —— 时序口径是「MA 官方是多少就是多少」。目前验证到 MA `2.11.1`。

## 版本信息页

构建时由 Dockerfile 的 `version` 阶段从仓库 `.git` 读出 tag/commit，写入镜像内 `/etc/mf-ma-version.env`（不需要 CI 传 build-arg）。运行时 shim 在 MA webserver 上挂一个免登录路由：

- 浏览器：`http://<host>:8095/mf/version`
- JSON：`http://<host>:8095/mf/version?format=json`

页面显示：MF-MA 版本号（git tag）、commit（短/全长 + GitHub 链接）、构建时间（UTC）、MA 上游运行时版本（`importlib.metadata` 实测）、构建时基于的 MA 镜像 tag，以及各 shim 补丁是否命中。

> 该文件是**只读构建信息**，无需持久化。mf-ma 若有其他**自有配置**（非 MA 官方），必须写到 `/data/` 下（如 `/data/mf-shim/`）才能跨容器重建持久化 —— 见 MusicFlow 交接文档 §7.2 第 11 条。

## 镜像 tag

- `ghcr.io/ray5378/mf-ma:latest`：**默认**，基础镜像跟随官方 MA `latest`，每次构建自动刷新（不用改版本号）
- `ghcr.io/ray5378/mf-ma:sha-<commit>`：对应本仓库某次提交，便于追溯
- `ghcr.io/ray5378/mf-ma:<version>` / `:v<version>`（如 `0.2.0` / `v0.2.0`）：**发版标签**，由 `v*` tag 触发构建，内容固定 —— 生产钉版本用这个，`latest` 会随 main 前进
- 需要钉死上游版本时：手动 dispatch 时填 `ma_tag`（如 `2.10.15`），或本地 `--build-arg MA_IMAGE_TAG=2.10.15`

## 用法

```yaml
services:
  ma:
    image: ghcr.io/ray5378/mf-ma:0.4.4   # 本仓发版标签；上游 MA 版本在构建时由 ma_tag 决定
    restart: unless-stopped
    network_mode: host
    volumes:
      - ./ma-data:/data
```

- 端口：MA webserver `8095`，aiosendspin `8927`；MusicFlow 自己的 Sendspin 是 `38927`，两者刻意错开。
- 数据：MA 配置、provider、认证 token 都在 `/data`，务必挂持久卷。**不要**在镜像里写 token。
- MusicFlow 侧对应配置（容器内同机）：
  - `MF_MA_URL=http://127.0.0.1:8095`
  - `MF_MA_TOKEN=<在 MA 里生成>`
  - `MF_MA_CONTROL=on`
  - `MF_ADVERTISE=0`（MF 自身服务广告开关；MA 侧按官方行为广播 `_mass._tcp`，两者服务类型不同）
- 想升级 MA：改 `.github/workflows/build.yml` 的 `MA_IMAGE_TAG` 默认值（当前钉 `2.11.1`），重跑 workflow 即可；CI 的 Smoke 会校验核心补丁（`membuf_source_not_found/prev_buffer_release/clear_flow_reset`）是否都命中，并反向断言 `passthrough` / `airplay_cold_lead` / `didl` / `sendspin_flac` / `discovery` / `sendspin` / `universal_set_members` 不再出现（防止已撤除的补丁回潮），不中直接红。

## 构建

本仓库的 GitHub Actions（`.github/workflows/build.yml`）在 push `main`、打 `v*` tag 或手动 dispatch 时：

1. `docker buildx build` 以 `MA_IMAGE_TAG`（默认钉 `2.11.1`）为基础镜像；
2. 产出 `linux/amd64` + `linux/arm64` 多架构镜像；
3. 推到 `ghcr.io/<repo_owner>/mf-ma`，默认 tag 为 `latest` 与 `sha-<commit>`；**打 `v*` tag 时额外推 `:<version>` 与 `:v<version>`**（发版标签，内容固定）；
4. 拉回刚推送的镜像跑 `--help`，断言剩余核心补丁全部命中，且已撤除项不得回潮。

本地构建：

```bash
docker build --build-arg MA_IMAGE_TAG=2.10.15 -t mf-ma:2.10.15 .
docker run --rm --network host -v "$PWD/ma-data:/data" mf-ma:2.10.15
```

## 目录

```
Dockerfile            # 多阶段：version 阶段从 .git 生成 /etc/mf-ma-version.env；运行阶段 = 官方镜像 + shim
mf-entrypoint.sh      # jemalloc 预载后 exec shim
ma_host.py            # 兼容补丁 + 版本页 + runpy 启动 MA
compose.example.yml
.github/workflows/build.yml
```
