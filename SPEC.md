# mf-ma 技术契约规范（SPEC）

> 本仓库是 MusicFlow 与 Music Assistant 之间的兼容层（shim），也是**唯一**允许修改 MA 运行行为的地方。
> 本文件定义 shim 的职责边界与补丁准入规则，与 MusicFlow 主仓 `SPEC.md` §1.9 配套阅读。

## 0. 架构前提

**MF 管源，MA 管播。**

- MusicFlow 负责：媒体库、队列权威、组定义与编排、元数据，并只向 MA 提供**原始媒体字节**（`/rest/membuf/<stableToken>`）；
- Music Assistant 负责：解码、DSP（音色 / 响度 / 采样率）、按协议编码、推流（AirPlay / DLNA / Sendspin）、设备发现与组内同步。

因此 **shim 不得把音频处理搬回 MusicFlow**，也不得替代 MA 做解码 / 编码 / 滤镜。

## 1. shim 的定位

shim 是「让 MA 能正确接管 MF 的三协议播放」的**兼容补丁集合**，不是第二个播放引擎。

### 1.1 允许的补丁类型

| 类型 | 说明 | 现有实例 |
| --- | --- | --- |
| 协议兼容 | 修正 MA 对 MF 源的 MIME / DIDL / 格式协商 | **无**（`_patch_didl` / `_patch_sendspin_codec` 已于 2026-12-11 撤除：MIME 由 MA 从流 URL 扩展名推导，Sendspin 客户端把 flac 排首位、官方即选 FLAC —— 两者都不再需要偏离官方） |
| 队列语义 | MF 源不可达时把 MA 的异常归一成它自己的「不可播」语义 | `_patch_membuf_source_not_found`（`/rest/membuf/` 源的 `InvalidDataError` → `MediaNotFoundError`，使队列的 skip 分支生效，而不是打死 sendspin playback 任务） |
| 队列语义 | 清空队列（MF 整队切换前）时官方 `_clear` 只清 items 与缓冲、不动 `session_id`，旧 flow 流仍有效；补丁在 `_clear` 之后调 `_end_session` 结束旧流会话，并取消在途的起播/预灌/预缓冲定时器，保证「先清空 → 再出流」 | `_patch_clear_flow_reset`（2026-12-22 新增；退场条件：MA 官方 `_clear` 自带结束会话，或 MF 改用 `REPLACE` 做整队切换） |
| 内存回收 | MA 2.11.1 的 `audio_in_scope` 仍把上一首（`_played_before`，eof 且无错）留在队列 scope 里，上一首 PCM（一首 30~60MB）要留到再切下一首。切歌后延迟 N 秒（默认 45s，env `MF_PREV_BUFFER_RELEASE_S`，须大于交叉淡入重叠时长；仅 >0 生效）后让上一首脱离 scope，由官方 `release_unneeded_audio` → `release_if_unneeded` 释放。非常驻定时器：每队列至多一个待执行任务，切歌/回退即取消或到点复核跳过；到期前点回上一首自动重新纳入 scope；不动下一首预缓冲。适用 MA 2.11.1（240 实测） | `_patch_prev_buffer_release`（2026-12-16 新增，2026-12-22 适配 MA 2.11.1；退场条件：MA 官方提供上一首缓冲延迟释放/按需淘汰） |
| 发现边界 | 避免 MA 与 MF 抢发现入口 | `_patch_discovery`、`_patch_sendspin`（广告抑制） |
| 设备命令语义 | 组成员误发命令的过滤 | `_patch_group_device_commands` |
| 设备命令语义 | ~~MA 自身缺口：Universal Player 声明了 `set_members` 但未实现~~ **已撤除（2026-12-22）**：MA 2.11.1 重写 Player/PlayerProtocol 模型，`sync_group` / `universal_group` 均原生实现 `set_members` | **无**（`_patch_universal_set_members` 已随升级 MA 2.11.1 撤除） |
| 时序观测 | 只记日志、不改行为的换主路径探针 | `_patch_leader_probe` |
| 时序调参 | 冷启动提前量等经验值 | **无**（`_patch_airplay_cold_lead` 已于 2026-12-11 撤除：AirPlay 冷启动提前量回 MA 官方 `AIRPLAY_COLD_GROUP_START_LEAD_MS=2500`，不再有 `MF_AIRPLAY_COLD_LEAD_MS`） |
| 可观测性 | 版本信息页 | `_patch_version_page` |
| 过渡补丁 | 迁移期临时存在，必须写明退场条件 | **无**（`_patch_streams` 已于 2026-12-10 撤除，见 §2） |

### 1.2 禁止的补丁类型

1. **禁止**在 shim 里实现 DSP、响度归一化、EQ、重采样或编码 —— 这些归 MA 自己的 `config/players/dsp/*` 与 output plan。
2. **禁止**让 MA 绕过自己的 `get_player_output_plan` 出流，即不得用 passthrough 把一个「已经过 MF 处理的音频流」直接塞给设备。
3. **禁止**修改 MF 的队列、组定义或媒体库数据。
4. **禁止**在 shim 内引入常驻后台任务、定时器或无界缓存（内存红线）。

## 2. passthrough 补丁的退场（B 迁移）—— **已完成 2026-12-10**

**现状**：`_patch_streams` 已从 `ma_host.py` 删除，`[MF_SHIM] targets` 里不再有 `passthrough`；
MF 侧 AirPlay / DLNA / Sendspin 的 mint 全部指向 `/rest/membuf/<稳定签名>`（原始字节），
`decorateUri` 也不再盖 `musicflow_passthrough=1`。240 真机验证：MA 日志出现
`Start Queue Flow stream for Queue ...`，即 output plan 通路已生效。

以下是当初的退场设计记录，保留作背景。

`_patch_streams` 让带 `musicflow_passthrough` 的 `PlayerMedia` 直接返回原 URI，使 MA 不改写为 `/flow/` 或 `/single/`。这是**过渡手段**，代价是：

- MA 的 per-player DSP 对 DLNA 完全不生效（设备直拉 MF 的流，不经 MA 出流）；
- AirPlay 上 MF 与 MA 双层 EQ，重采样后曲线漂移；
- 音色配置在两个系统里各存一套，互不同步。

**B 迁移完成后**：

1. MF 三协议 mint 统一指向 `/rest/membuf`（原始字节 + Range + 稳定签名）；
2. shim **移除** passthrough，或使其永不命中；
3. MA 对每一路播放都走自己的 `resolve_stream_url` → `/single/` → `get_player_output_plan` → 按协议编码。

**退场条件**（四项同时满足才可删）—— 2026-12-10 已全部满足并执行：

- MF 侧 `/rest/airplay/stream`、`/rest/dlna/stream` 在 MA 日志里无拉取记录；
- DLNA 真机播放通过，且 `config/players/dsp/get` 能读到该 player 的配置并实际生效；
- AirPlay 真机播放通过，无重复 EQ；
- Sendspin 真机播放通过（它已是目标形态，作为回归基线）。

## 3. 改动纪律

- 每个补丁必须：`_patch_xxx()` 幂等、失败可观测（返回 bool 并汇总到启动日志 `[MF_SHIM] targets={...}`）、单独可关。
- ~~「passthrough 失败直接退出（exit 2）」的规则在 B 迁移期间保持，退场时一并删除。~~ **已随补丁一并删除**，同时 CI Smoke 增加了「`passthrough` 不得回潮」的反向断言。
- 新增补丁必须在本文件 §1.1 登记类型与理由。
- **参数默认值口径（2026-12-11 定）**：凡 MA 官方已有同名常量/默认值的行为参数，shim **不得**私有覆盖，也**不得**为此另设 `MF_*` 环境变量。想偏离必须先在 §1.1 登记 deviation（写明 MA 出处行号、偏离幅度、退场条件），否则一律按官方值跑。`MF_AIRPLAY_COLD_LEAD_MS` 就是违反这条的反面例子：默认压到 1000ms、生产却用 env 顶回 2500ms，等于多一个变量换来零收益。
- 修改 MA 内部 API 时，必须记录**适用的 MA 版本范围**（当前验证到 `2.11.1`），并在版本页显示命中状态。
- 自有配置只能写 `/data/mf-shim/`，不得写镜像内路径（容器重建即丢）。

## 4. 与 MF 主仓的对应

| mf-ma 关注点 | MF 主仓位置 |
| --- | --- |
| 架构职责边界 | `SPEC.md` §1.9 |
| 原始源端点 | `backend/src/routes/rest/index.ts` → `/rest/membuf/:token` |
| MA 客户端封装 | `backend/src/services/ma/` |
| 音色下发 | `backend/src/services/ma/dsp.ts`（B 迁移新增） |
| 迁移方案 | `docs/MA渲染器复用-最终迁移方案.md` |
