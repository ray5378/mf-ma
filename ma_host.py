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

import html
import importlib
import importlib.metadata as importlib_metadata
import logging
import os
import re
import runpy
import sys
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
    results["version_page"] = _patch_version_page(version, results)
    print(
        f"[MF_SHIM] version={version} targets={results} "
        f"mf_version={_read_build_info().get('MF_MA_VERSION', 'dev')} "
        f"mf_commit={_read_build_info().get('MF_MA_COMMIT_SHORT', 'unknown')} "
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
