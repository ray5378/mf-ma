"""MA sidecar 兼容 shim（在 MA 进程内、MA 启动前执行）。

职责（迁移方案 D1 / 4.1）：
1. passthrough：**已撤除（B 方案 2026-12-10）**。原先是让带 `musicflow_passthrough`
   的 PlayerMedia 原样返回 URI、跳过 MA 的 `/flow/...` / `/single/...`。但 `/flow/`
   正是 MA 应用 output plan（解码 → DSP → 编码）的地方，跳过它等于把音色等处理
   废掉。现在 MF 只交原始字节，MA 走自己的标准播放通路。
2. DIDL MIME：修正 DLNA `protocolInfo`，保留 MusicFlow 的 `audio/flac` /
   `audio/mpeg` 与 0170 flags；
3. 广告抑制：关闭 MA `_mass._tcp`、DACP/Sendspin 服务广告；MusicFlow 是唯一广告方；
4. 唤醒窗口：注册 `musicflow/wake`，MF 通知后按协议重拨/立即发现一次，5s 节拍、
   上线即停、最长 180s；
5. 版本探针：打印 MA 版本与 shim 目标是否命中，供 MusicFlow 契约测试读取；
6. 组长探针：只记日志不改行为——换主两个入口、移除受理、桥起流放弃各埋一条，
   用来判定「组长断电」走的是无缝换主还是能力表校验循环（见 `_patch_leader_probe`）；
7. UniversalPlayer.set_members 转发：MA 的 universal player 聚合了 set_members 能力
   却没实现 ⇒ 组内单台设备直投时整条 play_media 失败；补丁把成员 id 映射到同协议
   子播放器后转交其 set_members（见 `_patch_universal_set_members`）。

启动方式：官方镜像 ENTRYPOINT 替换为 `python /ma_host.py`，脚本最后 `runpy`
启动 MA 自身入口。
"""

from __future__ import annotations

import html
import importlib
import importlib.metadata as importlib_metadata
import logging
import os
import re
import runpy
import sys
import time
from functools import wraps
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

PASSTHROUGH_KEY = "musicflow_passthrough"
DLNA_MIME_KEY = "musicflow_dlna_mime"

log = logging.getLogger("musicflow.ma_shim")
logging.basicConfig(level=os.environ.get("MF_SHIM_LOG_LEVEL", "INFO"))


def _media_custom(media: Any) -> Mapping[str, Any]:
    data = getattr(media, "custom_data", None) or {}
    return data if isinstance(data, Mapping) else {}


def _media_uri(media: Any) -> str:
    return str(getattr(media, "uri", "") or "")


def _is_musicflow_url(uri: str) -> bool:
    if not uri:
        return False
    parts = urlsplit(uri)
    if PASSTHROUGH_KEY in parse_qs(parts.query):
        return True
    lowered = parts.path.lower()
    # `/rest/membuf/`：B 方案（2026-12-10）后三条协议的统一出流地址（原始字节）。
    # 它仍是 MF 的流，DIDL MIME / flags 修正照样要套上。
    return any(
        marker in lowered
        for marker in (
            "/rest/membuf/",
            "/rest/airplay/stream/",
            "/rest/dlna/stream/",
            "/rest/sendspin/",
        )
    )


def _is_musicflow_media(media: Any) -> bool:
    """direct PlayerMedia 走 custom_data；MA 队列路径只有 URI，从 path/query 识别。"""
    if _media_custom(media).get(PASSTHROUGH_KEY):
        return True
    return _is_musicflow_url(_media_uri(media))


def _dlna_mime(media: Any, url: str | None = None) -> str:
    mime = _media_custom(media).get(DLNA_MIME_KEY)
    if mime:
        return str(mime)
    for candidate in (_media_uri(media), url or ""):
        if not candidate:
            continue
        values = parse_qs(urlsplit(candidate).query).get("musicflow_dlna_mime")
        if values:
            return values[0]
    return ""


def _patch_didl() -> bool:
    try:
        upnp = importlib.import_module("music_assistant.helpers.upnp")
    except Exception:  # noqa: BLE001
        log.error("shim: 未找到 music_assistant.helpers.upnp")
        return False
    original = getattr(upnp, "create_didl_metadata", None)
    if original is None:
        log.error("shim: 未找到 create_didl_metadata")
        return False

    def create_didl_metadata(media: Any, url: str | None = None) -> str:
        didl = original(media, url)
        if _is_musicflow_media(media) or _is_musicflow_url(url or ""):
            mime = _dlna_mime(media, url)
            if mime:
                didl = re.sub(
                    r"(http-get:\*:).*?(:DLNA\.ORG_OP=|\")",
                    lambda m: f"{m.group(1)}{mime}{m.group(2)}",
                    didl,
                    count=1,
                )
            didl = re.sub("DLNA.ORG_FLAGS=0150", "DLNA.ORG_FLAGS=0170", didl, count=1)
        return didl

    for module_name in (
        "music_assistant.helpers.upnp",
        "music_assistant.providers.dlna.player",
    ):
        try:
            module = importlib.import_module(module_name)
        except Exception:  # noqa: BLE001
            continue
        if getattr(module, "create_didl_metadata", None) is not None:
            module.create_didl_metadata = create_didl_metadata
    log.info("shim: DIDL MIME 已安装")
    return True


def _patch_discovery() -> bool:
    try:
        from music_assistant.controllers.discovery import DiscoveryController
    except Exception:  # noqa: BLE001
        log.error("shim: 未找到 DiscoveryController")
        return False

    async def _register_mass_service(self: Any) -> None:
        return None

    DiscoveryController._register_mass_service = _register_mass_service
    log.info("shim: MA _mass._tcp 广告已关闭")
    return True


def _patch_sendspin() -> bool:
    try:
        from aiosendspin.server import SendspinServer
    except Exception:  # noqa: BLE001
        log.info("shim: 未安装 aiosendspin，跳过 Sendspin 广告补丁")
        return False
    original = SendspinServer.start_server

    async def start_server(
        self: Any,
        port: int = 8927,
        host: str = "0.0.0.0",
        advertise_addresses: list[str] | None = None,
        *,
        discover_clients: bool = True,
    ) -> None:
        return await original(
            self,
            port=port,
            host=host,
            advertise_addresses=[],
            discover_clients=discover_clients,
        )

    SendspinServer.start_server = start_server
    log.info("shim: Sendspin 服务广告已关闭（保留客户端发现）")
    return True


def _patch_sendspin_codec() -> bool:
    """强制 Sendspin 输出 FLAC，而不是 MA 默认的 32-bit float PCM。

    240 实测：ESP32 sendspin 客户端声明支持 flac/opus/pcm，但 MA 默认协商成
    PCM_F32LE/48k，3.1Mbps 的裸 PCM 让设备端 TCP 背压（`Slow send_bytes` 半秒级），
    数秒后 WebSocket 1006 断开，听感是「偶尔响一声」。旧栈一直用 FLAC（约 1Mbps）。
    """
    try:
        from aiosendspin.server.roles.player import v1 as player_v1
    except Exception as exc:  # noqa: BLE001
        log.info("shim: 未找到 sendspin player role，跳过编解码器补丁: %s", exc)
        return False
    original = player_v1.PlayerV1Role._ensure_preferred_format
    if getattr(original, "_mf_flac_patched", False):
        return True

    def _ensure_preferred_format(self: Any) -> None:
        original(self)
        try:
            support = getattr(getattr(self._client, "info", None), "player_support", None)
            if support is None:
                return
            compatible = player_v1.filter_encodable_formats(support.supported_formats)
            log.info(
                "shim: sendspin 客户端格式=%s",
                [
                    (getattr(fmt.codec, "value", fmt.codec), fmt.sample_rate, fmt.bit_depth, fmt.channels)
                    for fmt in compatible
                ],
            )
            flac = next(
                (fmt for fmt in compatible if fmt.codec == player_v1.AudioCodec.FLAC), None
            )
            if flac is None or self._preferred_codec == player_v1.AudioCodec.FLAC:
                return
            previous = getattr(self._preferred_codec, "value", self._preferred_codec)
            self._preferred_format = player_v1.AudioFormat(
                sample_rate=flac.sample_rate,
                bit_depth=flac.bit_depth,
                channels=flac.channels,
            )
            self._preferred_codec = player_v1.AudioCodec.FLAC
            log.info(
                "shim: sendspin 固定 FLAC %sHz/%sbit/%sch（原协商 %s）",
                flac.sample_rate,
                flac.bit_depth,
                flac.channels,
                previous,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("shim: 固定 sendspin FLAC 失败: %s", exc)

    _ensure_preferred_format._mf_flac_patched = True  # type: ignore[attr-defined]
    player_v1.PlayerV1Role._ensure_preferred_format = _ensure_preferred_format
    log.info("shim: Sendspin 输出编解码器强制 FLAC 已安装")
    return True


def _patch_group_device_commands() -> bool:
    """组成员设备自己发的 pause/stop 一律忽略。

    240 实测：HiVi/MUZO 切 AUX 输入时，设备侧 AirPlay 会向 MA 发 STOP/PAUSE
    （日志里是 `cmd_pause for player MUZO (unauthenticated)`），MA 以「未认证
    命令 + 该播放器在组内」重定向成「停整组」，把三台设备的活动协议全部清掉，
    组播中断数秒。用户口径：只有用户操作能改变组，成员自身状态一律无视。

    这里拦「未认证 + 目标在组内（含协议子播放器）」的 pause/stop：组继续推进，
    掉线/切输入的成员不影响其它在线成员；成员回来自动重新入组。
    认证过的命令（MusicFlow/Web 用户）不受影响。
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


def _patch_airplay_cold_lead() -> bool:
    """缩短 AirPlay「冷启动组播」提前量，减少换歌空档。

    MA 默认 AIRPLAY_COLD_GROUP_START_LEAD_MS=2500ms：每次整组起播/换曲，桥接层
    都把音频起点排在 2.5 秒之后，实测换歌空档 ≈2.5s（240 日志 start_unix_ms
    与 play_media 时间差正好 2500ms）。MF 的曲目都在本地 membuf 里、网络稳定，
    这个保守值可以降下来；用 env MF_AIRPLAY_COLD_LEAD_MS 覆盖（默认 1000ms）。
    """
    try:
        raw = int(os.environ.get("MF_AIRPLAY_COLD_LEAD_MS", "1000"))
    except ValueError:
        raw = 1000
    lead = max(300, min(raw, 2500))
    try:
        from music_assistant.providers.airplay import constants, stream_session
    except Exception as exc:  # noqa: BLE001
        log.warning("shim: AirPlay 提前量补丁跳过: %s", exc)
        return False
    # stream_session 是 `from .constants import ...` 导入的，必须改它自己的模块属性。
    setattr(constants, "AIRPLAY_COLD_GROUP_START_LEAD_MS", lead)
    setattr(stream_session, "AIRPLAY_COLD_GROUP_START_LEAD_MS", lead)
    log.info("shim: AirPlay 冷启动提前量 = %dms", lead)
    return True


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
    """埋点：换主两个入口 + 移除受理 + 桥起流放弃。**只加日志，不改行为。**"""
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


def _patch_wake_api() -> bool:
    """注册 `musicflow/wake`。用 MA 官方扩展点，不包装任何业务逻辑。

    `MusicAssistant.__init__` 里已经建好 `command_handlers`（mass.py:236），
    所以在这里注册是安全的；比在 `Webserver.setup` 里挂更早，且能拿到 mass。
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
    version = _probe_version()
    results = {
        "didl": _patch_didl(),
        "discovery": _patch_discovery(),
        "sendspin": _patch_sendspin(),
        "sendspin_flac": _patch_sendspin_codec(),
        "group_device_commands": _patch_group_device_commands(),
        "airplay_cold_lead": _patch_airplay_cold_lead(),
        "universal_set_members": _patch_universal_set_members(),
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
