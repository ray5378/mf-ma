"""MA sidecar 兼容 shim（在 MA 进程内、MA 启动前执行）。

职责（迁移方案 D1 / 4.1）：
1. passthrough：带 `musicflow_passthrough` 的 PlayerMedia 直接返回原 URI，
   不让 MA 改写为 `/flow/...` / `/single/...`；
2. DIDL MIME：修正 DLNA `protocolInfo`，保留 MusicFlow 的 `audio/flac` /
   `audio/mpeg` 与 0170 flags；
3. 广告抑制：关闭 MA `_mass._tcp`、DACP/Sendspin 服务广告；MusicFlow 是唯一广告方；
4. 版本探针：打印 MA 版本与 shim 目标是否命中，供 MusicFlow 契约测试读取。

启动方式：官方镜像 ENTRYPOINT 替换为 `python /ma_host.py`，脚本最后 `runpy`
启动 MA 自身入口。
"""

from __future__ import annotations

import importlib
import logging
import os
import re
import runpy
import sys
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
    return any(
        marker in lowered
        for marker in ("/rest/airplay/stream/", "/rest/dlna/stream/", "/rest/sendspin/")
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


def _patch_streams() -> bool:
    for module_name in (
        "music_assistant.controllers.streams",
        "music_assistant.controllers.streams.controller",
    ):
        try:
            module = importlib.import_module(module_name)
        except Exception:  # noqa: BLE001
            continue
        controller = getattr(module, "StreamsController", None)
        if controller is None or not hasattr(controller, "resolve_stream_url"):
            continue
        original = controller.resolve_stream_url

        async def resolve_stream_url(self: Any, *args: Any, **kwargs: Any) -> str:
            media = kwargs.get("media")
            if media is None and len(args) >= 2:
                media = args[1]
            elif media is None and args:
                media = args[0]
            if _is_musicflow_media(media):
                return str(getattr(media, "uri", "") or "")
            return await original(self, *args, **kwargs)

        resolve_stream_url._mf_shim = True  # type: ignore[attr-defined]
        controller.resolve_stream_url = resolve_stream_url
        log.info("shim: passthrough 已安装 (%s)", module_name)
        return True
    log.error("shim: 未找到 StreamsController.resolve_stream_url")
    return False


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
        setattr(PlayerController, name, _wrap(original, label))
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


def _probe_version() -> str:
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


def main() -> None:
    version = _probe_version()
    results = {
        "passthrough": _patch_streams(),
        "didl": _patch_didl(),
        "discovery": _patch_discovery(),
        "sendspin": _patch_sendspin(),
        "sendspin_flac": _patch_sendspin_codec(),
        "group_device_commands": _patch_group_device_commands(),
        "airplay_cold_lead": _patch_airplay_cold_lead(),
    }
    print(
        f"[MF_SHIM] version={version} targets={results} "
        f"api_min={os.environ.get('MF_MA_API_MIN', '')} "
        f"api_max={os.environ.get('MF_MA_API_MAX', '')}",
        flush=True,
    )
    if not results["passthrough"]:
        # fail-fast：不允许「看似启动成功但流被 MA 改写」。
        print("[MF_SHIM] passthrough patch failed, aborting", file=sys.stderr, flush=True)
        raise SystemExit(2)
    runpy.run_module("music_assistant", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
