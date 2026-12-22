"""MA sidecar 兼容 shim（在 MA 进程内、MA 启动前执行）。

职责（迁移方案 D1 / 4.1）：
1. passthrough：**已撤除（B 方案 2026-12-10）**。原先是让带 `musicflow_passthrough`
   的 PlayerMedia 原样返回 URI、跳过 MA 的 `/flow/...` / `/single/...`。但 `/flow/`
   正是 MA 应用 output plan（解码 → DSP → 编码）的地方，跳过它等于把音色等处理
   废掉。现在 MF 只交原始字节，MA 走自己的标准播放通路。
2. DIDL / 格式协商：**已撤除（2026-12-11）**。原先覆盖 DLNA `protocolInfo`
   的 MIME 并把 `DLNA.ORG_FLAGS=0150` 改成 `0170`，同时强制 Sendspin 输出 FLAC。
   实测两者都不再必要：MA 的 DIDL MIME 由 `resolve_stream_url` 生成的
   `/flow/.../<player>.<codec>` 扩展名推导，本身即正确；Sendspin 客户端把 flac
   排在 supported_formats 首位，官方 `_ensure_preferred_format` 取
   `filter_encodable_formats(...)[0]` 已选 FLAC。现全部回到 MA 官方行为；
3. 广告抑制：**已撤除（2026-12-12）**。原先是关闭 MA `_mass._tcp` 与 Sendspin
   服务的 mDNS 广告，让 MusicFlow 当唯一广告方。撤除理由：这两条削减的是 MA 自身
   的正常产品行为，与我们的 `/rest/membuf/` 源无关，越过了「补丁只管自己的源与
   自己的播放链路」这条边界；且 MF 与 MA 的服务类型、实例名、mDNS 主机名三层
   互不重叠，共存不会产生记录冲突。MA 现按官方行为广播，HA 与第三方客户端可发现它；
4. 唤醒窗口：注册 `musicflow/wake`，MF 通知后按协议重拨/立即发现一次，5s 节拍、
   上线即停、最长 180s；
5. 版本探针：打印 MA 版本与 shim 目标是否命中，供 MusicFlow 契约测试读取；
6. 组长探针：只记日志不改行为——换主两个入口、移除受理、桥起流放弃各埋一条，
   用来判定「组长断电」走的是无缝换主还是能力表校验循环（见 `_patch_leader_probe`）；
7. UniversalPlayer.set_members 转发：MA 的 universal player 聚合了 set_members 能力
   却没实现 ⇒ 组内单台设备直投时整条 play_media 失败；补丁把成员 id 映射到同协议
   子播放器后转交其 set_members（见 `_patch_universal_set_members`）；
8. membuf 死源归一：MF 的 `/rest/membuf/` 源返 5XX 时 MA 抛 `InvalidDataError`，
   而队列的跳过分支只 catch `(MediaNotFoundError, AudioError)` ⇒ 异常冒到 sendspin
   producer 打死整个 playback 任务（表现为曲末静音到结束）。补丁把「仅 MF membuf
   源不可达」这一类归一为 `MediaNotFoundError`，交给 MA 既有的「标不可播 + 跳过」
   机制（见 `_patch_membuf_source_not_found`）；
9. 上一首 PCM 缓冲延迟释放：MA 会把切走的那一首 PCM 一直留到再切下一首，投流
   （crossfade 关闭）下只是给「点上一首」兜底，却常驻 30~60MB。补丁在切歌 N 秒
   （默认 45s）后释放上一首缓冲，见 `_patch_prev_buffer_release`（方案 A，
   2026-12-16）。
10. 清空队列联动结束流会话：官方 `_clear` 只清 items 与缓冲、不动 `session_id`，
    旧 flow 流在切换队列时仍有效；补丁让 `_clear` 顺带 `_end_session` 并取消在途
    起播/预灌任务，配合 MF 整队切换起播前的 `player_queues/clear`（见
    `_patch_clear_flow_reset`，2026-12-22）。

启动方式：官方镜像 ENTRYPOINT 替换为 `python /ma_host.py`，脚本最后 `runpy`
启动 MA 自身入口。

===========================================================================
升级 MA 版本时的对账规程（每次抬 MA_IMAGE_TAG 必须逐条走完）
===========================================================================
本文件每个补丁都是对 MA 内部实现的**外部覆盖**。MA 重构后补丁可能静默失配 ——
轻则 `targets` 里出现 False，重则补丁"命中但语义已变"（最危险：不报错，行为回退）。

0. 先读 README 的补丁清单，确认本次要抬到的 MA tag，并在 `ma-ref` 里
   `git log --oneline <旧tag>..<新tag>` 过一遍改动，重点看下列被 patch 的文件。

1. 跑 smoke：`docker run --rm <img> --help`（等价于 main() 只打印不打补丁之后的
   `[MF_SHIM] ... targets={...}`）。判据：
   - 期望**全部为 True**（`leader_probe` 与 `version_page` 也不例外）。
   - 任一 False ⇒ 该补丁的锚点符号已消失/改名。必须按该补丁 docstring 的
     「依赖锚点」重新定位后重写，**不允许带着 False 上线**：缺失的补丁不会报错，
     只会让 MA 悄悄回到原生行为（历史表现为组播中断、组内直投整条失败、
     曲末静音、设备掉线后 4~6 分钟不回来）。

2. 逐条补丁核对「依赖锚点」小节。核对手段（容器内实跑，别只读源码）：
   `docker exec mass python -c "import inspect,music_assistant.X as m; \
        print(inspect.signature(m.Y))"`
   以及 `grep -rn '<符号>' /app/venv/lib/python3.14/site-packages/music_assistant/`。

3. 逐条补丁读「撤除条件」小节：**上游已经自己修好的补丁要删掉**，不要留「双重
   保险」——留着会掩盖 MA 的分类/时序，日后排查会误判。删补丁时同步：
   - README 的补丁清单 → CI smoke 正向断言 → CI smoke 的**反向断言**
     （确保被撤的补丁不会回潮）→ 本文件 docstring 的职责清单。

4. `membuf_source_not_found` 需要额外功能验证（其余补丁看日志即可）：找一个已判死
   的 membuf 地址构造 Range 请求，确认抛 `MediaNotFoundError`（被跳过）而不是
   `InvalidDataError`（打死 playback）。反向断言：非 membuf URL 的 InvalidDataError
   必须**仍按原样抛出**。

补丁分两类，处置口径不同：
- **兼容补丁**（group_device_commands / universal_set_members /
  membuf_source_not_found / wake_api、wake 相关私有属性
  适配）：改变 MA 行为。每条都必须写清「为什么不能沿用 MA 原生行为」。上游修好后
  尽快撤除，撤除优先级高于「保持稳定」。
- **观测补丁**（leader_probe）：只加日志不改行为，可长期保留。但它依赖的内部方法名
  一旦消失就会**静默失效**（targets 为 False 时不再埋点，日志里看不到 PROBE 行）。

一个易错判据：**补丁命中（True）≠ 补丁还有必要**。例如 MA 若不再在切曲时重解析
标签，`membuf_source_not_found` 仍会显示 True（方法还在），但实际不再触发 ——
这时应看日志有无命中，无命中即按撤除条件删。
"""

from __future__ import annotations

import html
import importlib
import importlib.metadata as importlib_metadata
import logging
import os
import runpy
import sys
import time
from functools import wraps
from typing import Any, Mapping

log = logging.getLogger("musicflow.ma_shim")
logging.basicConfig(level=os.environ.get("MF_SHIM_LOG_LEVEL", "INFO"))


def _patch_group_device_commands() -> bool:
    """组成员设备自己发的 pause/stop 一律忽略。

    240 实测：HiVi/MUZO 切 AUX 输入时，设备侧 AirPlay 会向 MA 发 STOP/PAUSE
    （日志里是 `cmd_pause for player MUZO (unauthenticated)`），MA 以「未认证
    命令 + 该播放器在组内」重定向成「停整组」，把三台设备的活动协议全部清掉，
    组播中断数秒。用户口径：只有用户操作能改变组，成员自身状态一律无视。

    这里拦「未认证 + 目标在组内（含协议子播放器）」的 pause/stop：组继续推进，
    掉线/切输入的成员不影响其它在线成员；成员回来自动重新入组。
    认证过的命令（MusicFlow/Web 用户）不受影响。

    依赖锚点（MA 内部实现，升级必查）
      - `music_assistant.controllers.players.controller.PlayerController.cmd_pause`
        / `.cmd_stop`：两者都带 `@api_command` 装饰器（写入 `api_cmd` /
        `api_required_scope` 属性，MA 靠扫描这些属性注册 WS/HTTP api 命令）。
      - `music_assistant.controllers.webserver.helpers.auth_middleware.get_current_user`：
        请求上下文里取当前认证用户，无上下文/未认证返回 None。
      - `PlayerState.active_group` / `.synced_to`（判「在组内」）
      - `player.protocol_parent_id`（协议子播放器 → 父 Universal Player 的上溯链）
        核对：`grep -rEn "def cmd_pause|def cmd_stop" music_assistant/controllers/players/controller.py`

    不能动（改这里会静默坏掉）
      - **`@wraps(original)` 必须保留**。裸函数替换会丢掉 `@api_command` 写下的
        `api_cmd` / `api_required_scope`，MA 的 `_register_api_commands` 扫描时
        直接判为「未注册」⇒ 所有 stop/pause 返回 `code=12 Invalid command`。
        2026-12-08 240 真机事故：MF 清了队列，MA 因 stop 无效把歌播完。
        下面还有一道 `hasattr(wrapped, "api_cmd")` 的护栏，**不要因为有护栏就
        去掉 @wraps**（护栏只是防上线，元数据丢了功能就是坏的）。
      - **必须先判 `get_current_user() is None`**：认证过的命令（MF/Web 用户）
        是要真的停组的，不能拦。顺序写反 = 用户点暂停无效。
      - `_in_group()` 必须**沿 `protocol_parent_id` 上溯**：设备侧命令的
        player_id 常常是协议子播放器（`ap...` / `spb_...` / `uuid:...`），
        它自己 `active_group` 为空，只有父 Universal Player 上才有组信息。
        只查一层会漏判 ⇒ 补丁形同虚设。
      - 拦下后 `return None`：与 MA 原方法成功时的返回值一致，调用方按「已处理」
        继续，不会二次下发。
      - `_wrap` 里不能吞掉 `original()` 的异常（除外面那层 try 只包「判定」段，
        不包转发）：真异常要照常冒出去，否则 MA 侧状态与设备不一致且无日志。

    撤除条件 / 替代方案
      - 上游一旦按「命令来源」区分（设备侧 pause/stop 不影响组），删本补丁。
      - 若 `cmd_pause` / `cmd_stop` 被合并/改名（如统一成 `cmd_playback_state`）：
        把 `_wrap` 挂到新入口，并同样校验 `api_cmd` 元数据；判定逻辑
        （未认证 + 在组内）可直接复用。
      - 若 MA 把「组内成员」语义改成显式 API（如 `is_grouped(player)`），
        用官方 API 替换 `_in_group()` 的手写上溯。
    """
    try:
        from music_assistant.controllers.players.controller import PlayerController
        from music_assistant.controllers.webserver.helpers.auth_middleware import (
            get_current_user,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("shim: 组成员命令过滤补丁跳过: %s", exc)
        return False

    def _in_group(controller: Any, player: Any) -> bool:
        seen: set[str] = set()
        current = player
        while current is not None and current.player_id not in seen:
            seen.add(current.player_id)
            state = getattr(current, "state", None)
            if getattr(state, "active_group", None) or getattr(state, "synced_to", None):
                return True
            parent_id = getattr(current, "protocol_parent_id", None)
            current = controller._players.get(parent_id) if parent_id else None
        return False

    def _wrap(original: Any, label: str) -> Any:
        # ⚠️ 必须 @wraps：MA 的 `_register_api_commands` 靠 `hasattr(obj,'api_cmd')`
        # 扫描注册 api 命令；裸函数替换会丢掉 `@api_command` 写入的 api_cmd /
        # api_required_scope 等元数据 ⇒ players/cmd/stop、pause 直接「未注册」，
        # 所有 stop/pause 返回 code=12 Invalid command（2026-12-08 240 真机：
        # 流转到客户端后 MF 清了队列，MA 却因为 stop 无效把歌播完）。
        @wraps(original)
        async def wrapper(
            self: Any, player_id: str | None = None, *args: Any, **kwargs: Any
        ) -> Any:
            pid = player_id or kwargs.get("player_id")
            try:
                player = self._players.get(pid) if pid else None
                if (
                    player is not None
                    and get_current_user() is None
                    and _in_group(self, player)
                ):
                    self.logger.info(
                        "MF: ignore device-originated %s for grouped player %s "
                        "(group keeps playing)",
                        label,
                        getattr(player, "display_name", pid),
                    )
                    return None
            except Exception:  # noqa: BLE001
                pass
            return await original(self, pid, *args, **kwargs)

        wrapper._mf_group_filter = True  # type: ignore[attr-defined]
        return wrapper

    patched = 0
    for name, label in (("cmd_pause", "pause"), ("cmd_stop", "stop")):
        original = getattr(PlayerController, name, None)
        if original is None or getattr(original, "_mf_group_filter", False):
            continue
        wrapped = _wrap(original, label)
        # 防回归护栏：MA 靠 `api_cmd` 属性扫描注册 api 命令；替换后必须仍在，
        # 否则该命令会静默「未注册」（历史事故见 _wrap 注释）。
        if not hasattr(wrapped, "api_cmd"):
            log.error("shim: %s 替换后丢失 api_cmd 元数据，放弃该补丁", name)
            continue
        setattr(PlayerController, name, wrapped)
        patched += 1
    log.info("shim: 组成员设备侧 pause/stop 过滤已安装 (%d)", patched)
    return patched > 0


# [2026-12-11 撤除] 这里曾有 _patch_airplay_cold_lead：把 AirPlay 冷启动组播提前量
# 从 MA 官方的 2500ms 压到 1000ms（env MF_AIRPLAY_COLD_LEAD_MS 可调），目的是缩短
# 换歌空档。实际用下来 1000ms 太激进（冷启动时设备侧 PTP 锁定/解码器填充还没就绪），
# 240 一直是靠 env 顶回官方值 2500ms 在跑 —— 那等于「没打补丁 + 一个多余的环境变量」。
# 按「MA 官方是什么就保持什么」的口径直接撤除补丁：MA constants.py 的
# AIRPLAY_COLD_GROUP_START_LEAD_MS=2500 原样生效，shim 不再插手这个时序。
# 要再调提前量，应先在 MA 上游讨论，而不是在 shim 里做私有旋钮。


# ---------------------------------------------------------------------------
# 组长/换主行为探针（只观测，不改行为）
#
# 2026-12-09 两次断电实测说明：同一个「组长断电」，MA 有两条后果完全不同的路径，
# 区别只在于 cliairplay 进程当时在不在跑：
#   A 进程在跑 → 它不是正常停止 → stream.py:1541 打 `process stopped unexpectedly`
#     → cmd_ungroup(player) → cmd_set_members(移除组长) → `_handle_set_members` 里
#     `leader_removed and was_playing and domain in PROVIDERS_WITH_DYNAMIC_LEADER_SWITCH`
#     → `_dynamic_leader_switch`（01:41 实测 1ms 完成，会话 transfer，声音没断）。
#   B 进程本来就在重连（设备已断电）→ `_start_protocol_from_chunk` 抛错
#     → 只打 `Failed to start AirPlay protocol`（sendspin_bridge.py:762）
#     → `_abandon_streaming()`，**这一路没有任何换主入口** ⇒ 组长留在原位，
#     `_form_syncgroup` 继续拿它的能力表校验全体成员，掉进 can_group_with 循环
#     （22:37 事故：16 分钟 689 条，dissolve 10 次）。
# 这条假设无法靠读代码定论（要证明「没被调用」必须看运行时），所以在两个换主
# 入口、一次移除受理、一次桥放弃处各埋一条日志。下次断电看日志就能判定走 A 还是 B。
# ---------------------------------------------------------------------------

_PROBE_FAILS: dict[str, tuple[int, float]] = {}


def _probe_caller(depth: int = 5) -> str:
    """最近 depth 层调用栈（最内层在前），形如 `stream.py:1541:_read_stderr <- ...`。"""
    import traceback

    frames = traceback.extract_stack()[:-2][-depth:]
    return " <- ".join(
        f"{os.path.basename(fr.filename)}:{fr.lineno}:{fr.name}" for fr in reversed(frames)
    )


def _probe_player_line(player: Any) -> str:
    """播放器一行的现场快照：身份 + 可用性 + 协议 + 所属组里是什么角色。"""
    try:
        pid = str(getattr(player, "player_id", "?"))
        state = getattr(player, "state", None)
        proto = getattr(player, "active_output_protocol", None) or getattr(
            state, "active_output_protocol", None
        )
        bits = [
            f"pid={pid}",
            f"name={getattr(player, 'display_name', '?')}",
            f"avail={getattr(player, 'available', '?')}",
            f"synced_to={getattr(player, 'synced_to', None)}",
            f"proto={proto}",
        ]
        parent = getattr(player, "protocol_parent_id", None)
        if parent:
            bits.append(f"parent={parent}")
        mass = getattr(player, "mass", None)
        if mass is not None:
            for grp in mass.players.all_players(
                return_unavailable=True, return_protocol_players=True
            ):
                leader = getattr(grp, "sync_leader", None)
                members = list(getattr(getattr(grp, "state", None), "group_members", None) or [])
                is_leader = leader is not None and getattr(leader, "player_id", None) == pid
                if is_leader or pid in members or (parent and parent in members):
                    role = "LEADER" if is_leader else "member"
                    bits.append(
                        f"group={getattr(grp, 'display_name', '?')}"
                        f"[{role}] gstate={getattr(getattr(grp, 'state', None), 'playback_state', '?')}"
                        f" members={members}"
                    )
        return " ".join(bits)
    except Exception as exc:  # noqa: BLE001 - 探针绝不影响主流程
        return f"<probe error: {exc}>"


def _probe_wrap_async(original: Any, label: str) -> Any:
    if getattr(original, "_mf_probe", False):
        return original

    @wraps(original)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        target = args[1] if len(args) > 1 else kwargs.get("old_leader_id", "")
        log.info("[PROBE] %s 进入 target=%s | %s", label, target, _probe_caller())
        result = await original(*args, **kwargs)
        log.info("[PROBE] %s 完成 target=%s", label, target)
        return result

    wrapper._mf_probe = True  # type: ignore[attr-defined]
    return wrapper


def _patch_leader_probe() -> bool:
    """埋点：换主两个入口 + 移除受理 + 桥起流放弃。**只加日志，不改行为。**

    依赖锚点（MA 内部实现，升级必查）
      - `music_assistant.providers.sync_group.player.SyncGroupPlayer`：
        `_dynamic_leader_switch`、`_dissolve_and_reform`、
        `set_members(player_ids_to_add, player_ids_to_remove)`（探针读 args[2]）
      - `music_assistant.providers.airplay.sendspin_bridge.SendspinAirPlayBridge`
        `._abandon_streaming(self)`（B 路径落点）
      - `music_assistant.controllers.players.controller.PlayerController.cmd_ungroup`
        （A 路径发起者）
        核对：`grep -rEn "_dynamic_leader_switch|_dissolve_and_reform" \
               music_assistant/providers/sync_group/`

    不能动（改这里会静默坏掉）
      - **只加日志，绝不改返回值/参数/调用次数**。这是本文件里唯一允许长期保留的
        观测补丁；一旦开始改行为，组长断电的判定证据就不可信了。
      - `_probe_caller()` 记录的是**栈帧文件名:行号:函数名**。升级后行号必然漂
        （MA 自己也在改），判读时**按函数名识别**，不要按行号比对历史记录。
      - `_PROBE_FAILS` 的连续失败计数按 player_id 累加、进程内不重置：进程重启后
        从 1 重新计，跨「重启前后」比较累计秒数无意义。
      - `set_members` 探针从 `args[2]` 取 to_remove，是**位置参数**假设
        （`(self, to_add, to_remove)`）。上游若改成 keyword-only，这里会取到 None
        而静默不打印 —— 排查时若发现「有摘成员但没 PROBE 行」，先查这个签名。

    撤除条件 / 替代方案
      - 组长断电「走 A 还是走 B」已定性后即可删（当前结论：cliairplay 进程在跑 →
        A 无缝换主；进程本就在重连 → B 无换主入口）。
      - 上游修掉 B 路径（起流失败也走换主/解散）后删。
      - 若方法改名：targets 里 leader_probe 会变 False（patched == 0）。此时按上面
        「依赖锚点」重新定位；确认 A/B 两条路径已不存在时可直接弃用本补丁。
    """
    try:
        sync_group = importlib.import_module("music_assistant.providers.sync_group.player")
        bridge_mod = importlib.import_module(
            "music_assistant.providers.airplay.sendspin_bridge"
        )
        controller_mod = importlib.import_module(
            "music_assistant.controllers.players.controller"
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("shim: 组长探针跳过: %s", exc)
        return False

    SyncGroupPlayer = sync_group.SyncGroupPlayer
    patched = 0

    for name, label in (
        ("_dynamic_leader_switch", "换主[无缝]"),
        ("_dissolve_and_reform", "换主[解散重组]"),
    ):
        original = getattr(SyncGroupPlayer, name, None)
        if original is None or getattr(original, "_mf_probe", False):
            continue
        setattr(SyncGroupPlayer, name, _probe_wrap_async(original, label))
        patched += 1

    # 移除受理：`SyncGroupPlayer.set_members(self, to_add=None, to_remove=None)`。
    # 只在真的带 remove 时打日志——这是「有没有人请求摘组长」的唯一证据。
    original_set_members = getattr(SyncGroupPlayer, "set_members", None)
    if original_set_members is not None and not getattr(
        original_set_members, "_mf_probe", False
    ):

        @wraps(original_set_members)
        async def _probe_set_members(*args: Any, **kwargs: Any) -> Any:
            to_remove = kwargs.get("player_ids_to_remove")
            if to_remove is None and len(args) > 2:
                to_remove = args[2]
            if to_remove:
                self_obj = args[0]
                log.info(
                    "[PROBE] 移除受理 group=%s remove=%s was_playing=%s | %s",
                    getattr(self_obj, "display_name", "?"),
                    list(to_remove),
                    getattr(self_obj, "playback_state", "?"),
                    _probe_caller(),
                )
            return await original_set_members(*args, **kwargs)

        _probe_set_members._mf_probe = True  # type: ignore[attr-defined]
        setattr(SyncGroupPlayer, "set_members", _probe_set_members)
        patched += 1

    # 桥起流放弃：这是 B 路径的落点。打现场快照 + 连续失败计数，用来证明
    # 「起流一直失败但换主从未发生」。
    Bridge = getattr(bridge_mod, "SendspinAirPlayBridge", None)
    original_abandon = getattr(Bridge, "_abandon_streaming", None) if Bridge else None
    if original_abandon is not None and not getattr(original_abandon, "_mf_probe", False):

        @wraps(original_abandon)
        def _probe_abandon(self: Any) -> Any:  # noqa: ANN001
            player = getattr(self, "airplay_player", None)
            line = _probe_player_line(player) if player is not None else "player=?"
            pid = str(getattr(player, "player_id", "?"))
            count, first_at = _PROBE_FAILS.get(pid, (0, time.time()))
            count += 1
            _PROBE_FAILS[pid] = (count, first_at)
            log.info(
                "[PROBE] 桥起流放弃 #%d 连续失败(累计%.0fs) %s | %s",
                count,
                time.time() - first_at,
                line,
                _probe_caller(6),
            )
            return original_abandon(self)

        _probe_abandon._mf_probe = True  # type: ignore[attr-defined]
        setattr(Bridge, "_abandon_streaming", _probe_abandon)
        patched += 1

    # 换主路径 A 的发起者：cmd_ungroup。空参也打，它只在成员掉线时被调。
    Controller = getattr(controller_mod, "PlayerController", None)
    original_ungroup = getattr(Controller, "cmd_ungroup", None) if Controller else None
    if original_ungroup is not None and not getattr(original_ungroup, "_mf_probe", False):
        original_ungroup = _probe_wrap_async(original_ungroup, "cmd_ungroup")
        setattr(Controller, "cmd_ungroup", original_ungroup)
        patched += 1

    log.info("shim: 组长探针已安装 (%d 处)", patched)
    return patched > 0


def _read_build_info() -> dict[str, str]:
    """读取构建时注入的版本信息（`/etc/mf-ma-version.env`，KEY=VALUE 每行一条）。

    优先级：镜像内文件 > 环境变量 > 空串。文件由 Dockerfile 的 version 阶段写入，
    环境变量兜底方便本地 `docker run -e` 调试。
    """
    info: dict[str, str] = {}
    try:
        with open("/etc/mf-ma-version.env", "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                info[key.strip()] = value.strip()
    except OSError:
        pass
    for key in ("MF_MA_VERSION", "MF_MA_COMMIT", "MF_MA_COMMIT_SHORT", "MF_MA_BUILD_DATE", "MF_MA_MA_TAG"):
        if not info.get(key) and os.environ.get(key):
            info[key] = os.environ[key].strip()
    return info


def _probe_version() -> str:
    """MA 上游版本：优先包元数据（真实 2.10.15），退化为模块常量。"""
    try:
        return importlib_metadata.version("music-assistant")
    except Exception:  # noqa: BLE001
        pass
    for module_name in ("music_assistant.constants", "music_assistant"):
        try:
            module = importlib.import_module(module_name)
        except Exception:  # noqa: BLE001
            continue
        for attr in ("MA_VERSION", "VERSION", "__version__"):
            value = getattr(module, attr, None)
            if value:
                return str(value)
    return "unknown"


def _version_page_html(ma_version: str, targets: Mapping[str, bool]) -> str:
    """渲染版本信息页（纯内联 CSS，暗色友好，无外部依赖/无 JS 请求）。"""
    info = _read_build_info()
    mf_version = info.get("MF_MA_VERSION") or "dev"
    commit = info.get("MF_MA_COMMIT") or "unknown"
    commit_short = info.get("MF_MA_COMMIT_SHORT") or (commit[:7] if commit != "unknown" else "unknown")
    build_date = info.get("MF_MA_BUILD_DATE") or "unknown"
    ma_tag = info.get("MF_MA_MA_TAG") or "latest"

    def esc(v: str) -> str:
        return html.escape(str(v))

    rows = [
        ("MF-MA 版本", esc(mf_version), "本镜像（mf-ma shim）的版本号，取自构建时的 git tag"),
        (
            "Commit",
            f'<a href="https://github.com/ray5378/mf-ma/commit/{esc(commit)}" target="_blank" '
            f'rel="noopener">{esc(commit_short)}</a>'
            + (f' <span class="muted">({esc(commit)})</span>' if len(commit) > 7 else ""),
            "本镜像对应的 mf-ma 仓库提交",
        ),
        ("构建时间", esc(build_date), "镜像构建时间（UTC）"),
        ("MA 上游版本", esc(ma_version), "官方 Music Assistant 运行时版本（实际探测）"),
        ("MA 基线 tag", esc(ma_tag), "构建时基于的官方 MA 镜像 tag"),
    ]

    row_html = "".join(
        f'<tr><th>{esc(label)}<span class="hint">{esc(hint)}</span></th><td>{value}</td></tr>'
        for label, value, hint in rows
    )

    patch_rows = "".join(
        f'<li><span class="dot {"ok" if ok else "bad"}"></span>'
        f'<span class="pname">{esc(name)}</span>'
        f'<span class="pstate">{"已生效" if ok else "未命中"}</span></li>'
        for name, ok in targets.items()
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MF-MA 版本信息</title>
<style>
  :root {{
    color-scheme: light dark;
    --bg: #f6f7f9; --card: #ffffff; --fg: #1c1f23; --muted: #6b7280;
    --line: #e5e7eb; --ok: #16a34a; --bad: #dc2626; --accent: #2563eb;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg:#0f1115; --card:#171a21; --fg:#e6e8eb; --muted:#9aa3ad;
             --line:#2a2f3a; --ok:#22c55e; --bad:#ef4444; --accent:#60a5fa; }}
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; padding:32px 16px; background:var(--bg); color:var(--fg);
          font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",
          "PingFang SC","Microsoft YaHei",sans-serif; }}
  .wrap {{ max-width:720px; margin:0 auto; }}
  h1 {{ font-size:20px; margin:0 0 4px; display:flex; align-items:center; gap:10px; }}
  .badge {{ font-size:12px; font-weight:600; padding:2px 9px; border-radius:999px;
            background:color-mix(in srgb, var(--accent) 14%, transparent); color:var(--accent); }}
  .sub {{ color:var(--muted); font-size:13px; margin:0 0 20px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
           padding:6px 18px; margin-bottom:18px; }}
  table {{ width:100%; border-collapse:collapse; }}
  tr + tr {{ border-top:1px solid var(--line); }}
  th, td {{ text-align:left; padding:12px 0; vertical-align:top; font-weight:400; }}
  th {{ width:44%; color:var(--muted); font-size:13px; }}
  th .hint {{ display:block; font-size:11px; opacity:.75; margin-top:2px; }}
  td {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:14px;
        word-break:break-all; }}
  a {{ color:var(--accent); text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
  .muted {{ color:var(--muted); font-size:12px; }}
  h2 {{ font-size:14px; color:var(--muted); font-weight:600; margin:0 0 6px; }}
  ul {{ list-style:none; margin:0; padding:2px 0; }}
  li {{ display:flex; align-items:center; gap:9px; padding:7px 0; font-size:13px; }}
  li + li {{ border-top:1px solid var(--line); }}
  .dot {{ width:8px; height:8px; border-radius:50%; flex:none; }}
  .dot.ok {{ background:var(--ok); }} .dot.bad {{ background:var(--bad); }}
  .pname {{ flex:1; font-family:ui-monospace,Menlo,monospace; }}
  .pstate {{ color:var(--muted); font-size:12px; }}
  footer {{ color:var(--muted); font-size:12px; text-align:center; margin-top:8px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>MF-MA <span class="badge">{esc(mf_version)}</span></h1>
  <p class="sub">MusicFlow 专用的 Music Assistant sidecar —— 版本与构建信息</p>

  <div class="card">
    <table>{row_html}</table>
  </div>

  <div class="card">
    <h2>shim 补丁状态</h2>
    <ul>{patch_rows}</ul>
  </div>

  <footer>此页面由 mf-ma shim 注入 · <code>/mf/version</code></footer>
</div>
</body>
</html>
"""


def _patch_version_page(ma_version: str, targets: Mapping[str, bool]) -> bool:
    """给 MA webserver 挂一个免登录的 `/mf/version` 版本信息页。

    MA 的 static routes（`/setup`、`/auth/login` 等）不经 auth middleware，直接
    `router.add_route`；这里在 `Webserver.setup` 装静态路由时把我们的 handler 追加
    进去，于是页面天然免登录、且注册在 catch-all 之前不会被吞。

    依赖锚点（MA 内部实现，升级必查）
      - `music_assistant.helpers.webserver.Webserver.setup`：第三个位置参数
        （或 `static_routes` 关键字）是 `list[tuple[str, str, handler]]`，
        元素形如 `("GET", "/setup", handler)`。
        核对：`grep -rn "static_routes" music_assistant/helpers/webserver.py`

    不能动（改这里会静默坏掉）
      - `static_routes.append(("GET", "/mf/version", handle_version))` 的
        **三元组顺序不能变**（method, path, handler）。顺序错会被 aiohttp 当
        非法路由，且注册是延迟的（在 setup 里），失败表现是「页面 404」而不是报错。
      - 必须**容忍 `static_routes` 取不到**（`if static_routes is not None` +
        `try/except`）：MA 调 `setup()` 的方式若变成没有 static routes，这里要
        安静跳过，绝不能抛 —— 抛了会连带 MA 的 webserver 起不来，整个 MA 不可用。
      - 位置兜底 `len(args) >= 3` 是为了「kwargs 与位置参数两种调用形状」都能命中；
        上游若把 `static_routes` 挪到别的位置，只能靠 kwargs 命中 —— 因此这里
        **不要**删掉 kwargs 分支。
      - `/mf/version` 路径本身是 MF 契约（客户端/CI 读它取版本与 targets），
        改路径等于改对外接口。

    撤除条件 / 替代方案
      - MA 若提供官方的自定义路由/插件注册点，改用它（更正统，且不依赖 setup 形状）。
      - 只是「版本页失踪」而不影响播放，属低危；若 `static_routes` 结构变了，
        宁可暂时让 targets 里 version_page 为 False 并尽快跟进，也不要为此改动
        MA 的 webserver 内部。
    """
    try:
        from music_assistant.helpers.webserver import Webserver
    except Exception as exc:  # noqa: BLE001
        log.info("shim: 未找到 Webserver，跳过版本页: %s", exc)
        return False
    original = Webserver.setup
    if getattr(original, "_mf_version_page_patched", False):
        return True

    async def handle_version(request: Any) -> Any:
        from aiohttp import web as _web

        body = _version_page_html(ma_version, targets)
        if str(request.query.get("format", "")).lower() == "json":
            from json import dumps

            info = _read_build_info()
            return _web.json_response(
                {
                    "mf_ma_version": info.get("MF_MA_VERSION") or "dev",
                    "mf_ma_commit": info.get("MF_MA_COMMIT") or "unknown",
                    "mf_ma_commit_short": info.get("MF_MA_COMMIT_SHORT") or "",
                    "mf_ma_build_date": info.get("MF_MA_BUILD_DATE") or "",
                    "ma_version": ma_version,
                    "ma_image_tag": info.get("MF_MA_MA_TAG") or "latest",
                    "shim_targets": dict(targets),
                }
            )
        return _web.Response(text=body, content_type="text/html", charset="utf-8")

    handle_version._mf_version_handler = True  # type: ignore[attr-defined]

    async def setup(self: Any, *args: Any, **kwargs: Any) -> Any:
        static_routes = kwargs.get("static_routes")
        if static_routes is None and len(args) >= 3:
            static_routes = args[2]
        if static_routes is not None:
            try:
                static_routes.append(("GET", "/mf/version", handle_version))
            except Exception:  # noqa: BLE001
                pass
        return await original(self, *args, **kwargs)

    setup._mf_version_page_patched = True  # type: ignore[attr-defined]
    Webserver.setup = setup
    log.info("shim: 版本信息页已安装 (/mf/version)")
    return True


# ---------------------------------------------------------------------------
# 唤醒窗口（`musicflow/wake`）：MF 通知 → shim 每 5s 拉一次，设备上线即停，
# 硬上限 3 分钟，到点回归原链路。
#
# 为什么需要它（2026-12-08 240 真机实测，三个协议各测一遍）：
#   sendspin  设备 mDNS 播报比 TCP 就绪早（esp32-player-meet 实测早 55s）。
#             aiosendspin `_handle_service_added` → `_dial(url)`，而 `_dial` 的
#             `retry_initial_connection` 默认 False（server.py:695/1669）⇒ 首连
#             失败直接 return，拨号任务结束；同时 URL 已写进 `_mdns_client_urls`、
#             `_mdns_missing_clients` 已 pop，`_mdns_requery` 的守卫
#             （server.py:1597）当场失效 ⇒ 重扫也永久停摆。实测 6 分钟零动作。
#   dlna       `DLNAPlayer.poll()` 在 `device is None` 且 `force_poll=False` 时
#             直接 return（player.py:366-370），available 只能靠 SSDP 的
#             `UPNP_DISCOVERY_INTERVAL = 300`（controller.py:46）救回。
#             实测 MUZO 上电 → 3 分 52 秒后 DLNA 才翻 true，且全程零日志。
#   airplay    AirPlay 协议输出的 available 恒为 true（掉电不翻转）。掉电时
#             mDNS `Removed` 走的是 `players.unregister(ap...)`（provider.py
#             :308-316 附近），而 Universal Player 下协议子播放器不是独立
#             player，unregister 是空操作 ⇒ MA 不知道它掉过线，也不会重连。
#             实测上电 3 分钟内 MA 除了我们自己那条 WS 之外零日志。
#
# 结论：缺的不是「重扫」，是「重拨 / 立即发现一次」。所以三条链路各用各的：
#   sendspin  `connect_to_client(url, retry_initial_connection=True)`（公开
#             API，docstring 明写用于「mDNS 不可得时持续重试」）。重复调用同一
#             URL 会 set 掉 `_retry_events[url]`，等于把 backoff 睡眠打断 ⇒
#             天然就是 5s 一次，不需要改 `MAX_RECONNECT_BACKOFF_S` 全局常量。
#   dlna      `DiscoveryController.run_provider_discovery(dlna_provider)`，即
#             把 300s 的 SSDP 周期按需提前跑一轮（走的是 normal 的
#             `_device_discovered` → `setup()` 路径，只有它能正确翻 available）。
#   airplay   定向查询该设备已知的 mDNS 记录（`AsyncServiceInfo.async_request`
#             —— 注意 `async_find_mdns_service` 只查缓存不发查询，不能用），
#             再用 TCP 探活确认设备真的起来了，然后喂给 provider 的
#             `on_mdns_service_state_change(Added, info)` 刷新地址。
#
# 依赖锚点（MA / aiosendspin 内部实现，升级必查）
#   MA 侧：
#     - `MusicAssistant.__init__`（`command_handlers` 在这一层建好，mass.py）
#     - `mass.register_api_command(cmd, handler, required_scope=None)`
#     - `mass._providers`（dict，**不是** `get_providers()`，见下）
#     - `mass.discovery.run_provider_discovery(provider)`（DLNA / AirPlay replay）
#       ⚠️ 同名陷阱：`mass.run_provider_discovery(instance_id)` 是**另一个**方法
#       （mass.py:1116，收 instance_id 字符串）。本块要的是 controller 层那个
#       （收 provider 对象，controller.py:141）。拿错会 TypeError 或静默无效。
#     - `mass.discovery.aiozc.zeroconf`（zeroconf 实例）
#     - `provider.on_mdns_service_state_change(name, ServiceStateChange, info)`
#     - `player.protocol_parent_id` / `state.active_group` / `available` / `device`
#     核对：`grep -rEn "def run_provider_discovery|def on_mdns_service_state_change|def register_api_command" \
#             /app/venv/lib/python3.14/site-packages/music_assistant/`
#   aiosendspin 侧（**全是私有属性，最容易随版本失配**）：
#     - `SendspinServer.connect_to_client(url, connection_reason=..., retry_initial_connection=True)`
#     - `server.get_client_url(id)` / `get_client_id_for_url(url)` / `get_client(cid)`
#     - `server._connection_options`（dict[url -> options]）、`server._connection_tasks`
#     核对：`python -c "import inspect;from aiosendspin.server import SendspinServer; \
#             print([n for n in dir(SendspinServer) if 'connection' in n or 'client_url' in n])"`
#
# 不能动（改这里会静默坏掉）
#   1. `_wake_find_provider` 必须遍历 `mass._providers`。用 `mass.get_providers()`
#      会经 `get_current_user()`（mass.py:524）——唤醒 tick 跑在后台任务里、没有
#      请求上下文 ⇒ 直接取不到 / 抛异常，且**只在 tick 时暴露**（起播看不出问题）。
#   2. `_wake_loop` 的节拍必须以**计划时刻**推进（`next_at`），不能写成
#      「tick 完再 sleep(5)」。DLNA 一轮 SSDP 约 4s，后者实际周期会漂成 9~10s
#      （240 抓包：23:23:25.192 → 23:23:34.195）。改回朴素 sleep 等于悄悄降频。
#   3. AirPlay 刷新必须用 `AsyncServiceInfo.async_request(...)` 发**真实查询**。
#      `async_find_mdns_service` 只查本地缓存、不发查询 —— 设备换 IP 后永远拿到
#      旧地址，且没有任何报错（表现为「唤醒永远不成功但不报错」）。
#   4. AirPlay 必须**先 TCP 探活再喂 Added**：mDNS 缓存 TTL 有 4500s，只信记录
#      会把「已断电但记录还在」的设备当成在线，反复刷新一个死地址。
#   5. sendspin 到点收回必须同时做两件事：从 `_connection_options` 里 `pop(url)`
#      **且** cancel `_connection_tasks[url]`。`retry_initial_connection` 在
#      aiosendspin 里是「只升不降」（`_set_connection_options` 用 `or` 合并），
#      只 cancel 不清选项 ⇒ 下次该 URL 重连自动带重试，窗口语义被永久改变。
#   6. sendspin 的「成功」判据是 `client.is_connected`，不是「拨号任务存在」：
#      拨号任务在重连期间一直存在，用它判成功会让窗口永不关闭。
#   7. DLNA 必须走 `run_provider_discovery`（经 `_device_discovered` → `setup()`）。
#      直接 `force_poll + poll()` 只能把 device 连上，`available` 仍是 false。
#
# 撤除条件 / 替代方案
#   - 上游修掉三协议的「掉线后不自动回来」后，整块（`_patch_wake_api` + wake_*
#     + MF 侧调用点）一起删；删时同步删 MF 侧的 wake 调用与 README 说明。
#   - 若 MA 提供官方「唤醒/立即发现」API（例如 provider 上的 `wake()` 或
#     `force_discovery`），改用官方 API，本块只保留 `_wake_loop` 的调度。
#   - aiosendspin 私有属性（`_connection_options` / `_connection_tasks`）改名时：
#     窗口过期后的「收回」会失效（表现：过期后仍在后台重连，多耗流量但不影响
#     播放正确性）。此时降级为「只 cancel 能找到的 task」，并在日志里显式告警，
#     不要为了收回去改 aiosendspin 内部结构。
#   - `register_api_command` 签名若变化（变成装饰器或改名）：只改 `_patch_wake_api`
#     的注册写法，`mf_wake` 本体与调度逻辑与本项无关。
# ---------------------------------------------------------------------------

WAKE_COMMAND = "musicflow/wake"
WAKE_TICK_S = 5.0
WAKE_MAX_TTL_S = 180.0
WAKE_REPLAY_MIN_S = 15.0
_WAKE_MASS: Any = None
_WAKE_JOBS: dict[str, dict[str, Any]] = {}
_WAKE_REPLAY_AT: dict[str, float] = {}


def _wake_player_domain(player: Any) -> str:
    domain = getattr(getattr(player, "provider", None), "domain", None)
    if domain:
        return str(domain)
    provider_id = str(getattr(player, "provider_id", "") or "")
    return provider_id.split("--", 1)[0]


def _wake_find_provider(mass: Any, domain: str) -> Any:
    # 用 `_providers` 而不是 `get_providers()`：后者会读 `get_current_user()`
    # （mass.py:524），而唤醒 tick 跑在后台任务里、没有请求上下文。
    for provider in list(getattr(mass, "_providers", {}).values()):
        if str(getattr(provider, "domain", "")) == domain:
            return provider
    return None


def _wake_find_player(mass: Any, player_id: str, domain: str) -> Any:
    """按 MA player_id 找目标协议的播放器对象。

    MF 通常只知道设备级 player_id（例如 Universal Player `upa5b26934`），真正
    要唤醒的是挂在它下面的协议子播放器（`protocol_parent_id` 指向它）。
    """
    players = getattr(getattr(mass, "players", None), "_players", {}) or {}
    direct = players.get(player_id)
    if direct is not None and _wake_player_domain(direct) == domain:
        return direct
    for child in players.values():
        if getattr(child, "protocol_parent_id", None) != player_id:
            continue
        if _wake_player_domain(child) == domain:
            return child
    return None


async def _wake_tcp_reachable(addresses: Any, port: Any) -> bool:
    """TCP 探活：mDNS 缓存有 4500s TTL，光看记录会误判「设备还在」。"""
    import asyncio as _asyncio

    if not addresses or not port:
        return False
    for address in addresses:
        writer = None
        try:
            _, writer = await _asyncio.wait_for(
                _asyncio.open_connection(str(address), int(port)), timeout=1.2
            )
        except Exception:  # noqa: BLE001
            continue
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:  # noqa: BLE001
                    pass
        return True
    return False


async def _wake_sendspin(mass: Any, target: str) -> bool:
    provider = _wake_find_provider(mass, "sendspin")
    server = getattr(provider, "server_api", None) if provider is not None else None
    if server is None:
        return True  # 没装 sendspin provider，窗口无事可做
    url = target if target.startswith(("ws://", "wss://")) else (server.get_client_url(target) or "")
    if not url:
        log.warning("shim: 唤醒目标无法解析（sendspin）%s，跳过", target)
        return True
    client_id = server.get_client_id_for_url(url)
    if client_id:
        client = server.get_client(client_id)
        if client is not None and getattr(client, "is_connected", False):
            return True
    from aiosendspin.models.types import ConnectionReason

    server.connect_to_client(
        url,
        connection_reason=ConnectionReason.PLAYBACK,
        # 关键：首连失败不再直接 return，而是走 capped backoff 重连
        # （server.py:658-666 的官方文档写法）；重复调用会打断 backoff 睡眠。
        retry_initial_connection=True,
    )
    return False


async def _wake_dlna(mass: Any, target: str) -> bool:
    player = _wake_find_player(mass, target, "dlna")
    if player is not None and getattr(player, "available", False) and getattr(player, "device", None) is not None:
        return True
    provider = _wake_find_provider(mass, "dlna")
    if provider is None:
        log.warning("shim: 唤醒目标无法解析（dlna provider 不存在）%s，跳过", target)
        return True
    # 走 300s 的那个 SSDP 周期（controller.py:46），按需提前跑一轮。
    # 只有这条路径会经 `_device_discovered` → `setup()` 正确翻 available；
    # 直接 force_poll + poll() 只会把 device 连上，available 仍是 false。
    # 目标 player 对象还没注册时（设备从未成功 setup 过）也只能靠它建出来。
    try:
        await mass.discovery.run_provider_discovery(provider)
    except Exception as exc:  # noqa: BLE001
        log.debug("shim: wake dlna 发现失败: %s", exc)
        return False
    if player is None:
        player = _wake_find_player(mass, target, "dlna")
    available = bool(player is not None and getattr(player, "available", False))
    if available:
        log.info("shim: dlna 定向发现已恢复 %s", target)
    return available


async def _wake_airplay(mass: Any, target: str) -> bool:
    player = _wake_find_player(mass, target, "airplay")
    provider = _wake_find_provider(mass, "airplay")
    if provider is None:
        log.warning("shim: 唤醒目标无法解析（airplay provider 不存在）%s，跳过", target)
        return True
    cached = None
    for attr in ("airplay_discovery_info", "raop_discovery_info"):
        candidate = getattr(player, attr, None)
        if candidate is not None and getattr(candidate, "name", None):
            cached = candidate
            break
    if cached is None:
        # 没有 mDNS 记录（player 还没注册，或注册时没留记录）就没法定向查询，
        # 只能退回 provider 级 replay —— 它是串行的（每台 3s），所以 15s 才
        # 放一次，避免 5s 节拍把 replay 堆起来。
        now = time.monotonic()
        if now - _WAKE_REPLAY_AT.get(target, 0.0) >= WAKE_REPLAY_MIN_S:
            _WAKE_REPLAY_AT[target] = now
            log.info("shim: 唤醒 %s 无 mDNS 缓存，改走 provider 级 replay", target)
            try:
                await mass.discovery.run_provider_discovery(provider)
            except Exception as exc:  # noqa: BLE001
                log.debug("shim: wake airplay replay 失败: %s", exc)
        return False
    try:
        from zeroconf import ServiceStateChange
        from zeroconf.asyncio import AsyncServiceInfo

        zeroconf = mass.discovery.aiozc.zeroconf
        fresh = AsyncServiceInfo(cached.type, cached.name)
        # async_request 会真的发查询（`async_find_mdns_service` 只查缓存不发），
        # 设备换 IP 时靠它拿到新的 A 记录。
        if not await fresh.async_request(zeroconf, 1500):
            fresh = cached
        if not await _wake_tcp_reachable(fresh.parsed_addresses(), fresh.port):
            return False
        await provider.on_mdns_service_state_change(
            cached.name, ServiceStateChange.Added, fresh
        )
        log.info(
            "shim: airplay 定向刷新 %s -> %s:%s",
            target,
            ",".join(fresh.parsed_addresses()),
            fresh.port,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        log.debug("shim: wake airplay 失败: %s", exc)
        return False


async def _wake_tick(mass: Any, proto: str, target: str) -> bool:
    if proto == "sendspin":
        return await _wake_sendspin(mass, target)
    if proto == "dlna":
        return await _wake_dlna(mass, target)
    if proto == "airplay":
        return await _wake_airplay(mass, target)
    return True


async def _wake_expire(job: dict[str, Any]) -> None:
    """窗口到点仍未上线：把 sendspin 的拨号任务收掉，回归原生行为。

    `retry_initial_connection` 在 aiosendspin 里是「只升不降」的
    （`_set_connection_options` 用 `or` 合并），所以只能取消任务 + 清掉该 URL
    的连接选项，才能真的回到「首连失败即放弃」的原链路。
    """
    if job["proto"] != "sendspin":
        log.info("shim: 唤醒窗口到点 %s/%s（未上线，放弃）", job["proto"], job["target"])
        return
    log.info("shim: 唤醒窗口到点 %s/%s（未上线，收回拨号任务）", job["proto"], job["target"])
    mass = _WAKE_MASS
    provider = _wake_find_provider(mass, "sendspin") if mass is not None else None
    server = getattr(provider, "server_api", None) if provider is not None else None
    if server is None:
        return
    url = job["target"]
    if not url.startswith(("ws://", "wss://")):
        url = server.get_client_url(url) or ""
    if not url:
        return
    try:
        options = getattr(server, "_connection_options", None)
        if options is not None:
            options.pop(url, None)
        task = (getattr(server, "_connection_tasks", {}) or {}).get(url)
        if task is not None and not task.done():
            task.cancel()
        log.info("shim: 唤醒窗口到点，sendspin 拨号任务已收回 %s", url)
    except Exception as exc:  # noqa: BLE001
        log.debug("shim: 收回 sendspin 拨号任务失败: %s", exc)


async def _wake_loop(job: dict[str, Any]) -> None:
    import asyncio as _asyncio

    loop = _asyncio.get_running_loop()
    # 固定节拍：以计划时刻为基准推进，而不是「tick 耗时 + 5s」。
    # 实测 DLNA 一轮 SSDP 本身约 4s，若把 sleep 放在 tick 之后，实际周期会变成
    # 9s（240 抓包：23:23:25.192 → 23:23:34.195）。这里对齐到整 5s。
    next_at = loop.time()
    try:
        while True:
            now = loop.time()
            if now >= job["deadline"]:
                break
            if now < next_at:
                await _asyncio.sleep(min(next_at - now, job["deadline"] - now))
                continue
            done = False
            try:
                done = await _wake_tick(_WAKE_MASS, job["proto"], job["target"])
            except Exception as exc:  # noqa: BLE001
                log.warning("shim: 唤醒轮询失败 %s/%s: %s", job["proto"], job["target"], exc)
            if done:
                job["done"] = True
                log.info("shim: 唤醒成功 proto=%s target=%s", job["proto"], job["target"])
                break
            # 落后于计划就立即对齐到当前时刻，避免补跑堆积
            next_at = max(next_at + WAKE_TICK_S, loop.time())
    finally:
        if not job["done"]:
            await _wake_expire(job)
        _WAKE_JOBS.pop(job["key"], None)


async def mf_wake(proto: str, target: str, ttl_s: int = 180) -> dict[str, Any]:
    """MA 官方扩展命令 `musicflow/wake`（`mass.register_api_command`）。

    :param proto: `sendspin` / `dlna` / `airplay`
    :param target: sendspin 传 `ws://host:port/path`（客户端 id 只有在该 URL 已知
        时才能反查出来，所以建议直接给地址）；dlna / airplay 传 MA 的 player_id，
        设备级（`up...`）与协议子播放器（`uuid:...` / `ap...`）都认
    :param ttl_s: 窗口长度（上限 180s）；传 0 表示「设备已上线，立即关窗」
    """
    import asyncio as _asyncio

    mass = _WAKE_MASS
    if mass is None:
        return {"ok": False, "error": "mass not ready"}
    proto = str(proto or "").strip().lower()
    target = str(target or "").strip()
    if proto not in ("sendspin", "dlna", "airplay"):
        return {"ok": False, "error": f"unsupported proto: {proto}"}
    if not target:
        return {"ok": False, "error": "empty target"}
    key = f"{proto}:{target}"
    loop = _asyncio.get_running_loop()
    job = _WAKE_JOBS.get(key)
    if int(ttl_s) <= 0:
        if job is None:
            return {"ok": True, "active": False}
        job["deadline"] = loop.time()
        task = job.get("task")
        if task is not None and not task.done():
            task.cancel()
        _WAKE_JOBS.pop(key, None)
        log.info("shim: 唤醒窗口关闭 %s/%s", proto, target)
        return {"ok": True, "active": False}
    ttl = min(float(ttl_s), WAKE_MAX_TTL_S)
    if job is not None:
        job["deadline"] = loop.time() + ttl
        return {"ok": True, "active": True, "refreshed": True, "ttl_s": ttl}
    job = {
        "key": key,
        "proto": proto,
        "target": target,
        "deadline": loop.time() + ttl,
        "done": False,
    }
    job["task"] = _asyncio.create_task(_wake_loop(job))
    _WAKE_JOBS[key] = job
    log.info("shim: 唤醒窗口开启 %s/%s ttl=%.0fs", proto, target, ttl)
    return {"ok": True, "active": True, "ttl_s": ttl}


def _patch_universal_set_members() -> bool:
    """给 UniversalPlayer 补上 set_members 转发（组内单台设备直投的必要条件）。

    背景（240 实测 2026-12-11）：
    对「已在组内」的单台设备直接 play_media 时，MA 的
    `_release_player_for_play_media` 走 `cmd_ungroup`（该设备 state.synced_to =
    组长），组长是 UniversalPlayer，于是 `_handle_set_members` 把它当 native parent
    调 `set_members`。问题在于 UniversalPlayer 的 `supported_features` 是**从活动
    输出协议播放器聚合**来的（所以对外声明有 set_members），但它自己没实现 ——
    落到 `Player.set_members` 的 NotImplementedError：

        Calling set_members on native player esp32-player2 with add=[], remove=['upf61d7e4a']
        WARNING player_queues/play_media: set_members needs to be implemented when
                PlayerFeature.SET_MEMBERS is set

    MA 2.10.15 的 `ProtocolBackedPlayer` 只转发 play/pause/seek/shuffle/repeat，
    没有 set_members —— 这是 MA 对「universal player 当同步组长」这一组合的缺口。

    shim 的做法：把 add/remove 的成员 id 映射成**与活动输出协议同域**的协议子播放器
    id（Universal Player 的 output protocol 就是同域子播放器，如 HiVi 的
    `spb_00226cffa0c0`），再交给该协议播放器自己的 set_members 执行。协议播放器
    不认识 universal 层的 id（`sendspin` provider 里直接 `cast(SendspinPlayer)`），
    所以这层映射是必须的，不能把 id 原样传下去。

    失败/无法映射时只记日志、**不抛异常**：让 outer 的 play_media 继续（宁可留在组内
    响，也不要把整条起播打断 —— MA 里 5s 的 wait_for_player_update 超时会连带失败）。

    依赖锚点（MA 内部实现，升级必查）
      - `music_assistant.models.player.PlayerFeature.SET_MEMBERS`（枚举成员名）
      - `music_assistant.providers.universal_player.player.UniversalPlayer.set_members`
        （原本继承 `Player.set_members` → NotImplementedError，这是缺口本身）
      - `UniversalPlayer._get_active_output_protocol_player()`（当前承载音频的协议播放器）
      - `UniversalPlayer._backing_protocol_player_ids()` / `_protocol_player_ids`
      - `player.state.active_group` / `.synced_to`、`player.protocol_parent_id`
      - `player.active_output_protocol`（Universal 包装层上的当前输出协议 id）
      - `player.provider.domain`（判「同协议域」）
        核对：`python -c "from music_assistant.providers.universal_player.player import \
               UniversalPlayer as U; print([n for n in dir(U) if 'protocol' in n])"`

    不能动（改这里会静默坏掉）
      - **成员 id 必须映射到与 delegate 同协议域**，不能原样下传：协议 provider 内部
        是 `cast(SendspinPlayer)` / `cast(AirPlayPlayer)` 取的，拿到 universal 层的
        `up...` id 会 cast 失败（或静默对错误对象操作）。`_map_member` 是必需的，不是优化。
      - `_map_member` 里 `member.player_id == delegate.player_id` 要返回 None：
        把 delegate 自己加进自己的组会立刻下标越界/自引用。
      - **任何异常都要吞掉**（`except Exception` + finally 复位）：外层
        `wait_for_player_update` 5s 超时会把整条起播判失败。宁可「组没摘成但声音照响」。
      - `_mf_set_members_busy` 防重入**必须在**：delegate 的 set_members 有可能
        反向回到本对象（组结构复杂时），没有这个标志会死循环直到栈溢出。
      - 兜底 delegate 选择（无活动输出协议时遍历 `_backing_protocol_player_ids()`）
        要保留：刚重建/未起播时 `_get_active_output_protocol_player()` 返回 None，
        直接放弃会丢掉组的重建能力。

    撤除条件 / 替代方案
      - 上游 `ProtocolBackedPlayer` 开始转发 `set_members`，或 MA 不再让 universal
        player 充当 sync_group 组长 —— 那时删本补丁。
      - 若 `_protocol_player_ids` / `_backing_protocol_player_ids` 改名：改用
        `mass.players.all_players(return_protocol_players=True)` 按
        `protocol_parent_id` 反查同域子播放器（公开 API，更稳，优先选这条替代）。
      - 若 `_get_active_output_protocol_player()` 改名：用 `player.active_output_protocol`
        （字段）→ `mass.players.get_player(id)` 自行解析。
    """
    try:
        from music_assistant.models.player import PlayerFeature
        from music_assistant.providers.universal_player.player import UniversalPlayer
    except Exception as exc:  # noqa: BLE001
        log.warning("shim: UniversalPlayer set_members 补丁跳过: %s", exc)
        return False
    if getattr(UniversalPlayer, "_mf_universal_set_members", False):
        return True

    def _domain(player: Any) -> str | None:
        return getattr(getattr(player, "provider", None), "domain", None)

    def _features(player: Any) -> set[Any]:
        feats = getattr(player, "supported_features", None)
        if not feats:
            feats = getattr(getattr(player, "state", None), "supported_features", None)
        return set(feats or ())

    def _protocol_ids(player: Any) -> list[str]:
        return list(getattr(player, "_protocol_player_ids", None) or ())

    def _pick_delegate(outer: Any) -> Any:
        """本机当前承载音频的协议播放器（组同步的真正执行者）。"""
        delegate = outer._get_active_output_protocol_player()
        if delegate is not None:
            return delegate
        # 没有显式活动输出协议时（未起播/刚重建），退化成「第一个能 set_members 的协议子播放器」
        for pid in outer._backing_protocol_player_ids():
            proto = outer.mass.players.get_player(pid)
            if proto is not None and PlayerFeature.SET_MEMBERS in _features(proto):
                return proto
        return None

    def _map_member(mass: Any, delegate: Any, member_id: str) -> str | None:
        """成员 id → 与 delegate 同协议域的播放器 id。"""
        member = mass.players.get_player(member_id)
        if member is None or member.player_id == delegate.player_id:
            return None
        domain = _domain(delegate)
        if domain is not None and _domain(member) == domain:
            return member.player_id
        # Universal Player 包装层：优先用它当前的活动输出协议，再退回同域协议子播放器
        out = getattr(member, "active_output_protocol", None)
        if out and out != "native":
            proto = mass.players.get_player(out)
            if proto is not None and _domain(proto) == domain:
                return proto.player_id
        for pid in _protocol_ids(member):
            proto = mass.players.get_player(pid)
            if proto is not None and _domain(proto) == domain:
                return proto.player_id
        return None

    async def set_members(
        self: Any,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        if getattr(self, "_mf_set_members_busy", False):
            # 防重入：delegate 若又回头调到本对象，直接放弃（绝不死循环）
            return
        self._mf_set_members_busy = True
        try:
            delegate = _pick_delegate(self)
            if delegate is None or PlayerFeature.SET_MEMBERS not in _features(delegate):
                self.logger.debug(
                    "MF: universal %s 没有可用的协议播放器执行 set_members，忽略 add=%s remove=%s",
                    self.player_id,
                    player_ids_to_add,
                    player_ids_to_remove,
                )
                return
            add = [pid for pid in (_map_member(self.mass, delegate, m) for m in (player_ids_to_add or ())) if pid]
            remove = [
                pid for pid in (_map_member(self.mass, delegate, m) for m in (player_ids_to_remove or ())) if pid
            ]
            if not add and not remove:
                self.logger.warning(
                    "MF: universal %s set_members 无可映射成员，ignored add=%s remove=%s",
                    self.player_id,
                    player_ids_to_add,
                    player_ids_to_remove,
                )
                return
            self.logger.info(
                "MF: universal %s 转发 set_members → %s add=%s remove=%s",
                self.player_id,
                delegate.player_id,
                add,
                remove,
            )
            await delegate.set_members(
                player_ids_to_add=add or None,
                player_ids_to_remove=remove or None,
            )
        except Exception as exc:  # noqa: BLE001
            # 绝不让这个补丁把起播打断：记录后放行（设备可能仍在组内，但声音照响）
            self.logger.warning("MF: universal set_members 转发失败: %s", exc)
        finally:
            self._mf_set_members_busy = False

    set_members._mf_universal_set_members = True  # type: ignore[attr-defined]
    UniversalPlayer.set_members = set_members  # type: ignore[method-assign]
    UniversalPlayer._mf_universal_set_members = True  # type: ignore[attr-defined]
    log.info("shim: UniversalPlayer.set_members 转发补丁已安装")
    return True


def _patch_membuf_source_not_found() -> bool:
    """MF membuf 源不可达时归一成 MediaNotFoundError（MA 的「不可播」语义）。

    MA 2.10.16 实测（2026-12-12）：`builtin.parse_item` 每切一次曲都会对
    queue item 的 URI 跑 `async_parse_tags` 重新解析标签，而 MF 的 URI 是
    `/rest/membuf/<stable token>`。死源上 MF 返 5XX，这条路径抛
    `InvalidDataError`；MA 队列的两条跳过分支却只 catch
    `(MediaNotFoundError, AudioError)`：

      - `PlayerQueuesController.load_next_queue_item`（flow 流曲末预取，实测崩点）
      - 起播路径 `_play_index` 的重试循环

    InvalidDataError 漏网后一路冒到 sendspin 的 `_produce_pending_chunks`
    （该函数只有 try/finally），整个 playback 任务被打死，当前曲尾部不再
    推送 —— 表现为曲末静音到结束、下一首才恢复。

    MA 官方语义里 `MediaNotFoundError` 正是「item unreachable」：队列会标记
    `available = False` 并跳到下一首（controller.py 的两条 skip 分支）。因此
    这里只把「MF membuf 源不可达」这一类归一，其它 InvalidDataError（真正的
    数据非法）原样抛出，不改 MA 的既有分类。

    上游对照：MA `af5c0614`（2026-11-24，PR #8082「Play Sendspin queues
    track by track」）之后把 producer 拆成 `_produce_item_chunks` 并加了
    `except MusicAssistantError` 的跳过；2.10.16 早于该改写，producer 没有
    这层兜底。本补丁在旧结构上是承重的（去掉就复发曲末静音）。

    依赖锚点（MA 内部实现，升级必查）
      - `music_assistant.providers.builtin.BuiltinProvider._get_media_info`
        （`parse_item` → `_get_media_info` → `async_parse_tags(url)` 这条链上）
      - `music_assistant_models.errors.InvalidDataError` / `MediaNotFoundError`
        （后者是 MA 队列「不可播 + 跳过」的语义载体）
      - MA 的两条跳过分支，本补丁依赖它们的行为约定：
        `PlayerQueuesController.load_next_queue_item`（flow 流曲末预取）
        与起播重试循环 `_play_index`
      - MF 的出流地址形态：**必须含 `/rest/membuf/`**（见下，这是唯一判据）
        核对：`grep -rEn "async def _get_media_info|_get_media_info" \
               /app/venv/lib/python3.14/site-packages/music_assistant/providers/builtin/`

    不能动（改这里会静默坏掉）
      - **判据只能是 `"/rest/membuf/" in url`**。不能放宽成「所有 InvalidDataError」：
        真正的数据非法（坏文件、非法标签）必须保持 MA 原分类，否则会被误标不可播、
        整首歌被跳过，且日志里看不出是被谁改的。
      - 不能收窄成「只看 5XX」：`_get_media_info` 抛 `InvalidDataError` 时并不带
        HTTP 状态码（异常消息是 `Unable to retrieve info ... (5XX)` 文本），
        解析文本判断状态码是脆的（上游改文案即失效）。
      - 必须 `raise ... from err` 保留因果链：`from err` 丢了以后 traceback 里
        看不到原始 `InvalidDataError`，排查时会误认为 MA 真的返回 404。
      - 必须幂等（`_mf_membuf_patched` 标记）：shim 若被重复执行，二次包装会让
        异常类型被转换两层，`from err` 链变长但行为不变 —— 标记是防脏不是防错。
      - 不能改 MA 队列那两条 `except` 元组（那是 MA 自己的代码，改了等于 fork）：
        本补丁的原则是**把异常改成 MA 已认识的类型**，而不是让 MA 认识新类型。

    撤除条件 / 替代方案
      - **升到含 `af5c0614` 的正式版（2.11.x 起）后，本补丁应删除**，不留双重保险：
        新版 producer 已 `except MusicAssistantError` 跳过，本补丁只会让
        「MF 源不可达」在跨域语义上被伪装成 404（虽然行为一致，但掩盖真实分类）。
        删除时同步：README 补丁清单 → CI smoke 正向断言 → smoke 反向断言。
      - 若只想先观察不删：设 `targets` 仍为 True，但需确认日志里
        `MF membuf 源不可达` 的命中次数；**长期 0 命中 = 该补丁已无实际作用**，
        按上一条删掉。
      - 若 `_get_media_info` 改名或 `parse_item` 不再重解析标签：本补丁 targets
        仍可能是 True（方法还在）但永不触发。此时改挂到新的解析入口，或直接删。
      - 若未来 MA 把「item 不可达」统一成新异常（如 `MediaUnavailableError`）：
        归一到那个类型，而不是继续用 `MediaNotFoundError`。
    """
    try:
        from music_assistant.providers.builtin import BuiltinProvider
        from music_assistant_models.errors import InvalidDataError, MediaNotFoundError
    except Exception as exc:  # noqa: BLE001
        log.error("shim: 未找到 builtin provider / errors: %s", exc)
        return False

    original = BuiltinProvider._get_media_info
    if getattr(original, "_mf_membuf_patched", False):
        return True

    async def _get_media_info(self: Any, url: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return await original(self, url, *args, **kwargs)
        except InvalidDataError as err:
            # 只归一 MF 的原始字节出流地址，别的 URL 保持 MA 原有语义。
            if "/rest/membuf/" not in str(url):
                raise
            raise MediaNotFoundError(f"MusicFlow source unavailable: {url}") from err

    _get_media_info._mf_membuf_patched = True  # type: ignore[attr-defined]
    BuiltinProvider._get_media_info = _get_media_info
    log.info("shim: MF membuf 源不可达已归一为 MediaNotFoundError（不再打死 playback）")
    return True


# ---------------------------------------------------------------------------
# 上一首 PCM 缓冲延迟释放（方案 A，2026-12-16）
#
# 240 实测（2026-12-16）：MF 侧只留歌曲压缩源（FLAC/MP3 十几 MB，且 MF 切歌 15s
# 后就放掉上一首）；MF-MA 侧留的是解码后的 PCM（一首 24bit 约 40~60MB），并且
# MA 的 `_cleanup_stale_queue_buffers` 只清 `idx <= current_index - 2`，上一首
# （`current_index - 1`）要一路留到再切下一首 —— 算上「下一首预缓冲」，MA 同时
# 驻留 2~3 首 PCM（约 100~180MB）。投流队列当前 crossfade 关闭（日志
# `crossfade: disabled`），这份上一首 PCM 只是让「点上一首」不回落 MF 冷路径。
#
# 方案 A：切歌 N 秒（默认 45s，远大于交叉淡入重叠；此时过渡早已结束）后，主动
# 释放上一首的 PCM 缓冲。代价只有一个：N 秒后再点「上一首」会回落 MF 冷路径
# 重新回源（与从更早曲目重播的路径一致，非新增故障面）；N 秒内点上一首不受影响。
# ---------------------------------------------------------------------------

DEFAULT_PREV_BUFFER_RELEASE_S = 45.0
PREV_BUFFER_RELEASE_RETRY_S = 2.0
_PREV_RELEASE_TASKS: dict[str, dict[str, Any]] = {}


def _prev_buffer_release_delay() -> float:
    """延迟秒数：默认 45s；env `MF_PREV_BUFFER_RELEASE_S`（>0）可调。"""
    raw = os.environ.get("MF_PREV_BUFFER_RELEASE_S", "").strip()
    if not raw:
        return DEFAULT_PREV_BUFFER_RELEASE_S
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if value > 0:
        return value
    log.warning(
        "shim: MF_PREV_BUFFER_RELEASE_S=%r 非法（需 >0），回退默认 %.0fs",
        raw,
        DEFAULT_PREV_BUFFER_RELEASE_S,
    )
    return DEFAULT_PREV_BUFFER_RELEASE_S


def _patch_prev_buffer_release() -> bool:
    """切歌 N 秒（默认 45s）后释放「上一首」的 PCM 缓冲（省 30~60MB/首）。

    依赖锚点（MA 内部实现，升级必查）
      - `music_assistant.controllers.player_queues.stream_feeder.StreamFeederMixin
        ._cleanup_stale_queue_buffers(queue_id, current_index)`：由
        `PlayerQueuesController.track_loaded_in_buffer` 在每首第一个 chunk 时调用；
        补丁在它 `await` 完成后给 `current_index - 1` 排延迟释放。
      - `PlayerQueuesController._queue_data[queue_id]`（`PlayerQueueData`：`items` /
        `session_id` / `transitioning` / `next_item_id_preparing` /
        `next_item_id_enqueued`）
      - `PlayerQueue.current_index` / `.current_item` / `.index_in_buffer`
      - `QueueItem.streamdetails.buffer`（`AudioBuffer`），与官方清理同序：
        先 `streamdetails.buffer = None` 再 `await buffer.clear()`
      - `AudioBuffer.size_seconds` / `.chunk_size_bytes`（仅用于日志估算释放量）
        核对：`grep -rn "def _cleanup_stale_queue_buffers" \
               /app/venv/lib/python3.14/site-packages/music_assistant/controllers/player_queues/`

    不能动（改这里会静默坏掉）
      - **只能在 `_cleanup_stale_queue_buffers` 的 wrapper 里、`await original(...)`
        之后排程**：此时官方已清掉 `<= current_index - 2`，我们再管
        `current_index - 1`；反过来先排程会拿到切歌前的旧索引。
      - **同一队列同一首已有待执行的释放任务时不要重置计时**：session 重建会让
        `track_loaded_in_buffer` 对同一首再调一次，重置会把释放无限推迟。
      - **fire 时必须逐项复核，任一不满足就放弃 clear**：队列/条目还在、`session_id`
        仍非空、`current_index` 有值且目标 `idx < current_index`、目标不是
        `queue.current_item`、不是 `next_item_id_preparing` / `next_item_id_enqueued`、
        不在 `transitioning`（为 True 时最多重试 5 次×2s）、buffer 还在。少一条都可能
        清掉正在播/正要播的曲目（断音/无声）。
      - **必须先摘引用再 `await clear()`**（与官方 `_cleanup_queue_audio_data` 同序）：
        反序会在生产者取消的等待窗口里被新会话重新 attach 到已清空的 buffer。
      - **一切异常吞掉只记 debug**，不能把队列主流程带崩；任务只做一次性释放
        （buffer 已被官方清理时幂等跳过），不常驻、每队列至多一个待执行任务。
      - 默认 45s 必须大于 MA 交叉淡入重叠时长（默认 8s，配置项
        `crossfade_duration`）；若日后开启 crossfade 且调大重叠，须同步调大
        `MF_PREV_BUFFER_RELEASE_S`。
      - 只释放 `AudioBuffer`（PCM），不碰 `streamdetails` 其它字段，也不碰下一首
        预缓冲（`current_index + 1` 由 MA 的 `prepare_next_audio_buffer` 管）。
      - `targets` 的 key 固定为 `prev_buffer_release`（CI smoke 正向断言依赖它）。

    撤除条件 / 替代方案
      - MA 官方若自带「上一首缓冲延迟释放 / 按需淘汰」，删本补丁。
      - `_cleanup_stale_queue_buffers` 改名或不再由 `track_loaded_in_buffer` 触发：
        `targets` 变 False，按上面锚点重挂或撤除。
      - `PlayerQueueData` 字段改名时：守卫会因取不到属性偏保守（跳过释放，内存
        收益回退但无害）；升级后核对字段名并确认 240 出现释放日志即可。
    """
    try:
        from music_assistant.controllers.player_queues.stream_feeder import (
            StreamFeederMixin,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("shim: 上一首缓冲延迟释放补丁跳过: %s", exc)
        return False

    original = getattr(StreamFeederMixin, "_cleanup_stale_queue_buffers", None)
    if original is None:
        log.warning("shim: 未找到 _cleanup_stale_queue_buffers，上一首延迟释放跳过")
        return False
    if getattr(original, "_mf_prev_buffer_release", False):
        return True

    import asyncio as _asyncio

    delay = _prev_buffer_release_delay()

    def _cancel_pending(queue_id: str) -> None:
        entry = _PREV_RELEASE_TASKS.pop(queue_id, None)
        task = entry.get("task") if entry else None
        if task is not None and not task.done():
            task.cancel()

    async def _release_later(
        self_obj: Any, queue_id: str, item_id: str, wait_s: float
    ) -> None:
        try:
            await _asyncio.sleep(wait_s)
            queue_data = getattr(self_obj, "_queue_data", {}).get(queue_id)
            if queue_data is None:
                return
            # 交叉淡入 / 会话切换在途：有界等待，仍为 True 则本轮放弃（下次切歌再来）
            for _ in range(5):
                if not getattr(queue_data, "transitioning", False):
                    break
                await _asyncio.sleep(PREV_BUFFER_RELEASE_RETRY_S)
            if getattr(queue_data, "transitioning", False):
                log.debug(
                    "shim: 上一首延迟释放跳过（队列仍在过渡）queue=%s item=%s",
                    queue_id,
                    item_id,
                )
                return
            if getattr(queue_data, "session_id", None) is None:
                # 没有活跃会话：停止/清空路径的官方清理会兜底释放
                return
            items = list(getattr(queue_data, "items", None) or [])
            idx = next(
                (
                    i
                    for i, it in enumerate(items)
                    if getattr(it, "queue_item_id", None) == item_id
                ),
                None,
            )
            if idx is None:
                return
            queue = None
            try:
                queue = self_obj.get(queue_id)
            except Exception:  # noqa: BLE001
                queue = None
            cur_index = getattr(queue, "current_index", None)
            if cur_index is None:
                cur_index = getattr(queue, "index_in_buffer", None)
            if cur_index is None:
                return
            current_item = getattr(queue, "current_item", None)
            if (
                current_item is not None
                and getattr(current_item, "queue_item_id", None) == item_id
            ):
                return  # 用户点回上一首：已重新成为当前曲，保留
            if idx >= cur_index:
                return  # 已成为当前/后续曲
            if item_id in (
                getattr(queue_data, "next_item_id_preparing", None),
                getattr(queue_data, "next_item_id_enqueued", None),
            ):
                return
            item = items[idx]
            streamdetails = getattr(item, "streamdetails", None)
            buffer = (
                getattr(streamdetails, "buffer", None)
                if streamdetails is not None
                else None
            )
            if buffer is None:
                return
            try:
                freed_mb = (
                    buffer.size_seconds * buffer.chunk_size_bytes
                ) / (1024.0 * 1024.0)
            except Exception:  # noqa: BLE001
                freed_mb = 0.0
            # 与 MA 官方清理同序：先摘掉引用再清空
            streamdetails.buffer = None
            await buffer.clear()
            log.info(
                "shim: 延迟释放上一首 PCM 缓冲 queue=%s item=%s ~%.1fMB（切歌后 %gs）",
                queue_id,
                item_id,
                freed_mb,
                wait_s,
            )
        except _asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.debug(
                "shim: 上一首延迟释放失败 queue=%s item=%s: %s",
                queue_id,
                item_id,
                exc,
            )
        finally:
            entry = _PREV_RELEASE_TASKS.get(queue_id)
            task = entry.get("task") if entry else None
            if task is _asyncio.current_task():
                _PREV_RELEASE_TASKS.pop(queue_id, None)

    def _schedule(self_obj: Any, queue_id: str, current_index: int) -> None:
        queue_data = getattr(self_obj, "_queue_data", {}).get(queue_id)
        items = list(getattr(queue_data, "items", None) or [])
        prev_index = current_index - 1
        if prev_index < 0 or prev_index >= len(items):
            _cancel_pending(queue_id)
            return
        item = items[prev_index]
        item_id = str(getattr(item, "queue_item_id", "") or "")
        if not item_id:
            return
        streamdetails = getattr(item, "streamdetails", None)
        if streamdetails is None or getattr(streamdetails, "buffer", None) is None:
            return
        entry = _PREV_RELEASE_TASKS.get(queue_id)
        if entry is not None and entry.get("item_id") == item_id:
            task = entry.get("task")
            if task is not None and not task.done():
                return  # 同一首已有待执行任务：不重置计时
        _cancel_pending(queue_id)
        task = _asyncio.create_task(
            _release_later(self_obj, queue_id, item_id, delay),
            name=f"mf_prev_buffer_release_{queue_id}",
        )
        _PREV_RELEASE_TASKS[queue_id] = {"task": task, "item_id": item_id}

    @wraps(original)
    async def _cleanup_with_prev_release(
        self_obj: Any, queue_id: str, current_index: int, *args: Any, **kwargs: Any
    ) -> Any:
        result = await original(self_obj, queue_id, current_index, *args, **kwargs)
        try:
            _schedule(self_obj, queue_id, current_index)
        except Exception as exc:  # noqa: BLE001
            log.debug("shim: 上一首延迟释放排程失败 queue=%s: %s", queue_id, exc)
        return result

    _cleanup_with_prev_release._mf_prev_buffer_release = True  # type: ignore[attr-defined]
    StreamFeederMixin._cleanup_stale_queue_buffers = _cleanup_with_prev_release  # type: ignore[method-assign]
    log.info("shim: 上一首缓冲延迟释放已安装（切歌后 %gs 释放）", delay)
    return True


# ---------------------------------------------------------------------------
# 清空队列联动结束流会话（2026-12-22）
#
# 240 实测（2026-12-22）：MF 切换播放队列（POST /v1/play 整队替换）时 MA 队列里
# 还留着旧队列的项与 PCM 缓冲（syncgroup 队列累计 109 项旧项）。MF 的 play 语义
# 只是插到 committed_index + 1 并播放新项，旧项/旧缓冲不动 —— 切换瞬间旧 flow
# 会话仍在把旧曲的 PCM 送往设备，表现为「显示新队列首曲、出声旧曲」，等旧曲播完
# 切歌才恢复。MF 侧在整队切换起播前会先发 `player_queues/clear(skip_stop)`；
# 但官方 `_clear` 只清 items 与缓冲，**不动 session_id**，旧 flow 流的
# `_superseded()` 仍为 False（它只比较 `pq_data.session_id`），旧流要等新
# `play_index` 换 session 才退。本补丁让 `_clear` 顺带结束该队列的流会话
# （`_end_session`），并取消在途的起播/预灌/预缓冲定时器，保证「先清空 → 再出流」
# 之间旧流立刻作废、旧缓冲立即释放。
# ---------------------------------------------------------------------------


def _patch_clear_flow_reset() -> bool:
    """队列清空时一并结束流会话并取消在途任务（配合 MF 整队切换先清缓存）。

    依赖锚点（MA 内部实现，升级必查）
      - `music_assistant.controllers.player_queues.controller.PlayerQueuesController._clear`
        （`clear` 命令与 `_enqueue_with_option` 的 ended 清空都走它）
      - `PlayerQueuesController._end_session(queue_data, session_id)`
        （把 `queue_data.session_id` 置 None 并释放该会话音频）
      - `PlayerQueuesController._set_transitioning(queue_id, False)`
      - `mass.cancel_timer` / `mass.cancel_task`（与 `stop()` 同一组任务 id：
        `queue_play_index_{queue_id}` / `preload_next_item_{queue_id}` /
        `enqueue_next_item_{queue_id}` / `prepare_next_audio_buffer_{queue_id}`）
      - 模块级 `_PREV_RELEASE_TASKS`（本文件上一首延迟释放的待执行任务表）

    不能动（改这里会静默坏掉）
      - 必须在 `original(...)` **之后**做清理：`_clear` 里已经同步把
        `current_index` / `current_item` / `index_in_buffer` 置 None 并清空 items，
        提前结束会话会让 `_clear` 的 `store_sources` / `audio_processing.clear`
        与队列状态对不上。
      - 只在 `session_id is not None` 时调 `_end_session`：`_clear(skip_stop=True)`
        在 `_enqueue_with_option`（ended 队列）也会被调用，此时可能本来就没有会话。
      - 失败一律吞掉只记 debug：清空是主流程，补丁不能把 `_clear` 带崩。
      - 不 stop 播放器：整队切换后紧接的 `play_media` 需要复用正在运行的输出流
        （MA 的 AirPlay 暖路径 `stream.session.replace` 才不会走 11s 冷启动）。
        这里只结束会话/清缓冲，不动 player。

    撤除条件 / 替代方案
      - MA 官方若在 `_clear` 里自己结束会话/取消这些任务，删本补丁。
      - `_clear` / `_end_session` 改名或签名变化：`targets` 变 False，按锚点重挂或撤除。
      - 若未来 MF 改用 MA 官方 `REPLACE` 语义做整队切换（不经过 `_clear`），
        本补丁不再被触发，可随 MF 侧一起删。
    """
    try:
        from music_assistant.controllers.player_queues.controller import (
            PlayerQueuesController,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("shim: 清空队列结束会话补丁跳过: %s", exc)
        return False

    original = getattr(PlayerQueuesController, "_clear", None)
    if original is None:
        log.warning("shim: 未找到 PlayerQueuesController._clear，清空队列结束会话跳过")
        return False
    if getattr(original, "_mf_clear_flow_reset", False):
        return True

    @wraps(original)
    def _clear_with_flow_reset(
        self_obj: Any, queue_id: str, skip_stop: bool = False, *args: Any, **kwargs: Any
    ) -> Any:
        result = original(self_obj, queue_id, skip_stop, *args, **kwargs)
        try:
            queue_data = getattr(self_obj, "_queue_data", {}).get(queue_id)
            if queue_data is None:
                return result
            mass = getattr(self_obj, "mass", None)
            if mass is not None:
                for task_id in (
                    f"queue_play_index_{queue_id}",
                    f"enqueue_next_item_{queue_id}",
                ):
                    try:
                        mass.cancel_timer(task_id)
                    except Exception:  # noqa: BLE001
                        pass
                for task_id in (
                    f"preload_next_item_{queue_id}",
                    f"enqueue_next_item_{queue_id}",
                    f"prepare_next_audio_buffer_{queue_id}",
                ):
                    try:
                        mass.cancel_task(task_id)
                    except Exception:  # noqa: BLE001
                        pass
            try:
                self_obj._set_transitioning(queue_id, False)
            except Exception:  # noqa: BLE001
                pass
            session_id = getattr(queue_data, "session_id", None)
            if session_id is not None:
                self_obj._end_session(queue_data, session_id)
                log.info(
                    "shim: 清空队列同时结束流会话 queue=%s session=%s",
                    queue_id,
                    session_id,
                )
            entry = _PREV_RELEASE_TASKS.pop(queue_id, None)
            task = entry.get("task") if entry else None
            if task is not None and not task.done():
                task.cancel()
        except Exception as exc:  # noqa: BLE001
            log.debug("shim: 清空队列清理失败 queue=%s: %s", queue_id, exc)
        return result

    _clear_with_flow_reset._mf_clear_flow_reset = True  # type: ignore[attr-defined]
    PlayerQueuesController._clear = _clear_with_flow_reset  # type: ignore[method-assign]
    log.info("shim: 清空队列联动结束流会话已安装")
    return True


def _patch_wake_api() -> bool:
    """注册 `musicflow/wake`。用 MA 官方扩展点，不包装任何业务逻辑。

    `MusicAssistant.__init__` 里已经建好 `command_handlers`（mass.py:236），
    所以在这里注册是安全的；比在 `Webserver.setup` 里挂更早，且能拿到 mass。

    依赖锚点（MA 内部实现，升级必查）
      - `music_assistant.mass.MusicAssistant.__init__`
        （`command_handlers` 必须在这一层已建立；注册晚于 original 才能用）
      - `mass.register_api_command(cmd, handler, required_scope=None)`
        核对：`grep -rn "def register_api_command" /app/venv/lib/python3.14/site-packages/music_assistant/mass.py`
      - `_WAKE_MASS` 全局持有 mass 实例（tick 在后台任务里，拿不到请求上下文）

    不能动（改这里会静默坏掉）
      - 必须在 `original(self, ...)` **之后**注册：构造还没跑完时
        `command_handlers` 不存在，注册会抛 AttributeError（外面 try 会吞成一条
        error 日志，表现是「MA 起来了但唤醒命令不存在」，极难发现）。
      - `required_scope=None` 不能改：MF 用 service token 调这个命令，走的是
        服务端到服务端；加 scope 会让 MF 侧 401。**但也别把 None 理解成「对外
        开放」**——该命令只在 MA 的 WS/内部 API 上，外部仍需 token 才能连。
      - `_WAKE_MASS` 只在 `__init__` 里赋值一次；重启后由下一次 `__init__` 覆盖。
        不要改成在别处（如 webserver setup）赋值，那会让 tick 拿到 None。
      - 注册失败只记 error 不抛：唤醒是**增强**能力，缺了 MA 仍应正常起播。

    撤除条件 / 替代方案
      - 随上面的唤醒整块一起撤（上游修掉三协议重连缺陷后）。
      - `register_api_command` 若改成装饰器形式：把 `mf_wake` 改成
        `@mass.api_command("musicflow/wake", required_scope=None)` 之类，并把
        注册从 `__init__` 包装里移到模块导入期（此时就不需要包 `__init__` 了，
        但要注意模块导入早于 mass 建立，需保留 `_WAKE_MASS` 的延迟绑定）。
      - 若 MA 提供「provider 自定义命令」扩展点，改用 provider 侧注册。
    """
    try:
        from music_assistant.mass import MusicAssistant
    except Exception as exc:  # noqa: BLE001
        log.warning("shim: 唤醒 API 补丁跳过: %s", exc)
        return False
    original = MusicAssistant.__init__
    if getattr(original, "_mf_wake_patched", False):
        return True

    def __init__(self: Any, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        global _WAKE_MASS
        _WAKE_MASS = self
        try:
            self.register_api_command(WAKE_COMMAND, mf_wake, required_scope=None)
            log.info("shim: 唤醒 API 已注册 (%s)", WAKE_COMMAND)
        except Exception as exc:  # noqa: BLE001
            log.error("shim: 唤醒 API 注册失败: %s", exc)

    __init__._mf_wake_patched = True  # type: ignore[attr-defined]
    MusicAssistant.__init__ = __init__
    return True


def main() -> None:
    """按固定顺序安装补丁，打印 targets 汇总，然后把控制权交回 MA 自身入口。

    **这里的 `results` 字典就是「能力清单」**：新增补丁必须同时进这里
    （否则 `targets` 里看不到、CI smoke 与 `/mf/version` 页都不会反映），
    而撤除补丁必须**同步删掉这一行**（留空壳会让页面显示一个永远为 False 的项）。
    字典顺序 = 安装顺序，`version_page` 特意放最后：它要把前面的 results 渲染出来。

    安装顺序本身有意义，不要随意重排：
      - `wake_api` 必须在 `version_page` 之前（后者要 targets 快照）；
      - `leader_probe` 放最后：它是唯一「失败也不影响可用性」的观测补丁，
        放在兼容补丁之后便于日志判读（同一次启动里前面的都是硬依赖）。
    """
    version = _probe_version()
    results = {
        "group_device_commands": _patch_group_device_commands(),
        "universal_set_members": _patch_universal_set_members(),
        # MA 队列只 catch (MediaNotFoundError, AudioError)；MF 死源抛的
        # InvalidDataError 会把 sendspin playback 任务打死（曲末静音）。
        "membuf_source_not_found": _patch_membuf_source_not_found(),
        # 切歌 N 秒后释放上一首 PCM 缓冲（默认 45s，方案 A）
        "prev_buffer_release": _patch_prev_buffer_release(),
        # 清空队列（MF 整队切换前）联动结束流会话 + 取消在途任务
        "clear_flow_reset": _patch_clear_flow_reset(),
        "wake_api": _patch_wake_api(),
        # 只观测不改行为；命中与否不影响 fail-fast（见下）。
        "leader_probe": _patch_leader_probe(),
    }
    results["version_page"] = _patch_version_page(version, results)
    print(
        f"[MF_SHIM] version={version} targets={results} "
        f"mf_version={_read_build_info().get('MF_MA_VERSION', 'dev')} "
        f"mf_commit={_read_build_info().get('MF_MA_COMMIT_SHORT', 'unknown')} "
        f"api_min={os.environ.get('MF_MA_API_MIN', '')} "
        f"api_max={os.environ.get('MF_MA_API_MAX', '')}",
        flush=True,
    )
    # [B 方案 2026-12-10] 这里原先有一条 passthrough 的 fail-fast（patch 没装上就退出）。
    # 该 patch 已撤除：它把 MA 的 `/flow/` 通路整个跳过，连带跳过了 output plan
    # （解码 → DSP → 编码）—— 音色在 MA 侧永远是死的。撤掉之后 MA 走标准播放通路。
    runpy.run_module("music_assistant", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
