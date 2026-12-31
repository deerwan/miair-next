"""系统设置

改进: 保存设置后不再重启整个进程, 而是热重启 DLNA/AirPlay 子服务。
"""

import asyncio
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException

from app import __version__
from app.api.deps import get_engine_config, get_orchestrator
from app.core.masking import (
    ProxyIdentityChangedError,
    mask_cookie,
    mask_devices,
    mask_proxy_url,
    mask_secret,
    unmask_cookie,
    unmask_proxy_url,
    unmask_secret,
)
from app.engine.const import NEED_USE_PLAY_MUSIC_API
from app.engine.const import VERSION as ENGINE_VERSION
from app.engine.dlna.video_audio.profiles import detect_dependencies
from app.engine.spotify.soloist import (
    ProxyConfigError,
    normalize_spotify_proxy,
    probe_proxy_exit_ip,
)
from app.models.schemas import SettingsPayload, SpotifyProxyTestPayload
from app.services.orchestrator import Orchestrator

log = logging.getLogger("miair")

router = APIRouter()


@router.get("/settings")
async def get_settings_api(
    need_device_list: bool = False,
    orch: Orchestrator = Depends(get_orchestrator),
    config=Depends(get_engine_config),
    refresh_video_dependencies: bool = False,
):
    """获取当前设置和设备列表"""
    data = {
        "version": __version__,
        "engine_version": ENGINE_VERSION,
        "hostname": config.hostname,
        "dlna_port": config.dlna_port,
        "airplay_mode": config.airplay_mode,
        "airplay_stream_format": config.airplay_stream_format,
        "airplay2_target_did": config.airplay2_target_did
        or (orch.airplay_manager.airplay2_target_did if orch.airplay_manager else ""),
        "airplay2_port": config.airplay2_port,
        "airplay2_output_latency_ms": config.airplay2_output_latency_ms,
        "airplay2_available": orch.airplay2_available,
        "airplay2_running": orch.airplay2_running,
        "airplay2_error": orch.airplay2_error,
        "auto_play_on_set_uri": config.auto_play_on_set_uri,
        "mi_did": config.mi_did,
        "has_account": bool(config.account or config.cookie),
        "cookie": mask_cookie(config.cookie),
        "dlna_running": orch.dlna_running,
        "renderers_count": len(orch.renderers),
        "auto_resume_on_interrupt": config.auto_resume_on_interrupt,
        "resume_delay_seconds": config.resume_delay_seconds,
        "default_volume": config.default_volume,
        "follow_device_volume": config.follow_device_volume,
        "spotify_volume_control": config.spotify_volume_control,
        "auto_restart": config.auto_restart,
        "notify_type": config.notify_type,
        "notify_feishu_webhook": mask_secret(config.notify_feishu_webhook),
        "notify_feishu_secret": mask_secret(config.notify_feishu_secret),
        "notify_wxpusher_spt": mask_secret(config.notify_wxpusher_spt),
        "notify_tg_api_base": config.notify_tg_api_base,
        "notify_tg_bot_token": mask_secret(config.notify_tg_bot_token),
        "notify_tg_chat_id": config.notify_tg_chat_id,
        "need_use_play_music_api": NEED_USE_PLAY_MUSIC_API,
        "default_audio_id": config.default_audio_id,
        "touchscreen_lyrics": config.touchscreen_lyrics,
        "default_cover_url": config.default_cover_url,
        "spotify_enabled": config.spotify_enabled,
        "spotify_device_name": config.spotify_device_name,
        "spotify_did": config.spotify_did,
        "spotify_api_key": mask_secret(config.spotify_api_key),
        # 仅脱敏代理 URL 中的口令，保留 scheme/host/port 以便前端编辑与回传还原
        "spotify_proxy": mask_proxy_url(config.spotify_proxy),
        "dlna_video_audio_enabled": bool(
            getattr(config, "dlna_video_audio_enabled", False)
        ),
        "dlna_video_advertise": bool(
            getattr(config, "dlna_video_advertise", False)
        ),
        "dlna_video_audio_mode": getattr(config, "dlna_video_audio_mode", "mp3"),
        "dlna_video_language": getattr(config, "dlna_video_language", ""),
        "dlna_video_max_sessions": getattr(config, "dlna_video_max_sessions", 1),
        "dlna_video_lan_sources": list(
            getattr(config, "dlna_video_lan_sources", []) or []
        ),
    }
    deps = await asyncio.to_thread(detect_dependencies, refresh=refresh_video_dependencies)
    data["dlna_video_dependencies"] = {
        "ready": bool(deps.get("ready")),
        "error": deps.get("error", ""),
        "libmp3lame": bool(deps.get("libmp3lame")),
        "mov_demuxer": bool(deps.get("mov_demuxer")),
        "adts_muxer": bool(deps.get("adts_muxer")),
        "mp3_muxer": bool(deps.get("mp3_muxer")),
        "wav_muxer": bool(deps.get("wav_muxer")),
    }

    speakers_info = {}
    for did in config.get_did_list():
        speaker = config.get_speaker(did)
        speakers_info[did] = {
            "did": did,
            "name": speaker.name,
            "dlna_name": speaker.get_dlna_name(),
            "hardware": speaker.hardware,
            "enabled": speaker.enabled,
            "compatibility_mode": speaker.is_compatibility_mode(),
        }
    data["speakers"] = speakers_info

    if need_device_list:
        device_list = await orch.get_all_devices()
        data["device_list"] = mask_devices(device_list)

    return data


@router.post("/settings")
async def save_settings_api(
    payload: SettingsPayload,
    background: BackgroundTasks,
    orch: Orchestrator = Depends(get_orchestrator),
    config=Depends(get_engine_config),
):
    """保存设置并热重启 DLNA/AirPlay 服务"""
    # 自建tg反代地址格式校验 (在任何配置变更前完成, 校验失败不落任何变更)
    if payload.notify_tg_api_base is not None:
        api_base = payload.notify_tg_api_base.strip()
        if api_base and not api_base.startswith(("http://", "https://")):
            raise HTTPException(
                status_code=400,
                detail="自建tg反代地址必须以 http:// 或 https:// 开头",
            )
    # 校验并规范化代理配置
    spotify_proxy: str | None = None
    if payload.spotify_proxy is not None:
        try:
            # 先还原脱敏口令再规范化；空串表示清空（直连）
            spotify_proxy = normalize_spotify_proxy(
                unmask_proxy_url(payload.spotify_proxy, config.spotify_proxy)
            )
        except (ProxyConfigError, ProxyIdentityChangedError, ValueError) as e:
            raise HTTPException(
                status_code=400,
                detail=f"Spotify 代理地址无效: {e}",
            ) from e
    if payload.account is not None:
        config.account = payload.account
    if payload.password is not None:
        config.password = payload.password
    if payload.cookie is not None:
        # 若前端回写的是脱敏占位符 (未修改 passToken 等), 还原为已存储的真实值
        config.cookie = unmask_cookie(payload.cookie, config.cookie)
    if payload.mi_did is not None:
        config.mi_did = payload.mi_did
    if payload.dlna_port is not None:
        config.dlna_port = payload.dlna_port
    if payload.airplay_mode is not None:
        config.airplay_mode = payload.airplay_mode
    if payload.airplay_stream_format is not None:
        config.airplay_stream_format = payload.airplay_stream_format
    if payload.airplay2_target_did is not None:
        config.airplay2_target_did = payload.airplay2_target_did.strip()
    if payload.airplay2_port is not None:
        config.airplay2_port = payload.airplay2_port
    if payload.airplay2_output_latency_ms is not None:
        config.airplay2_output_latency_ms = payload.airplay2_output_latency_ms
    if payload.auto_play_on_set_uri is not None:
        config.auto_play_on_set_uri = payload.auto_play_on_set_uri
    if payload.auto_resume_on_interrupt is not None:
        config.auto_resume_on_interrupt = payload.auto_resume_on_interrupt
    if payload.resume_delay_seconds is not None:
        config.resume_delay_seconds = payload.resume_delay_seconds
    if payload.default_volume is not None:
        config.default_volume = payload.default_volume
    if payload.follow_device_volume is not None:
        config.follow_device_volume = payload.follow_device_volume
    if payload.spotify_volume_control is not None:
        config.spotify_volume_control = payload.spotify_volume_control
    if payload.auto_restart is not None:
        config.auto_restart = payload.auto_restart
    if payload.default_cover_url is not None:
        config.default_cover_url = payload.default_cover_url.strip()
    if payload.default_audio_id is not None:
        config.default_audio_id = payload.default_audio_id.strip()
    if payload.touchscreen_lyrics is not None:
        config.touchscreen_lyrics = payload.touchscreen_lyrics
    if payload.notify_type is not None:
        config.notify_type = payload.notify_type.strip()
    if payload.notify_feishu_webhook is not None:
        config.notify_feishu_webhook = unmask_secret(
            payload.notify_feishu_webhook.strip(), config.notify_feishu_webhook
        )
    if payload.notify_feishu_secret is not None:
        # 回写的是脱敏占位符 (未修改) 时保留已存储的真实密钥
        config.notify_feishu_secret = unmask_secret(
            payload.notify_feishu_secret.strip(), config.notify_feishu_secret
        )
    if payload.notify_wxpusher_spt is not None:
        # 回写的是脱敏占位符 (未修改) 时保留已存储的真实 SPT
        config.notify_wxpusher_spt = unmask_secret(
            payload.notify_wxpusher_spt.strip(), config.notify_wxpusher_spt
        )
    if payload.notify_tg_api_base is not None:
        config.notify_tg_api_base = payload.notify_tg_api_base.strip().rstrip("/")
    if payload.notify_tg_bot_token is not None:
        # 回写的是脱敏占位符 (未修改) 时保留已存储的真实 Token
        config.notify_tg_bot_token = unmask_secret(
            payload.notify_tg_bot_token.strip(), config.notify_tg_bot_token
        )
    if payload.notify_tg_chat_id is not None:
        config.notify_tg_chat_id = payload.notify_tg_chat_id.strip()
    if payload.spotify_enabled is not None:
        config.spotify_enabled = payload.spotify_enabled
    if payload.spotify_device_name is not None:
        config.spotify_device_name = payload.spotify_device_name.strip()
    if payload.spotify_did is not None:
        config.spotify_did = payload.spotify_did.strip()
    if payload.spotify_api_key is not None:
        # 回写脱敏占位符时保留原密钥
        config.spotify_api_key = unmask_secret(
            payload.spotify_api_key.strip(), config.spotify_api_key
        )
    if spotify_proxy is not None:
        config.spotify_proxy = spotify_proxy
    if payload.dlna_video_audio_enabled is not None:
        config.dlna_video_audio_enabled = payload.dlna_video_audio_enabled
    if payload.dlna_video_advertise is not None:
        config.dlna_video_advertise = payload.dlna_video_advertise
    if payload.dlna_video_audio_mode is not None:
        config.dlna_video_audio_mode = payload.dlna_video_audio_mode
    if payload.dlna_video_language is not None:
        config.dlna_video_language = payload.dlna_video_language.strip().lower()
    if payload.dlna_video_max_sessions is not None:
        config.dlna_video_max_sessions = max(1, min(4, payload.dlna_video_max_sessions))
    if payload.dlna_video_lan_sources is not None:
        config.dlna_video_lan_sources = list(payload.dlna_video_lan_sources)

    if payload.speakers:
        for did, speaker_data in payload.speakers.items():
            speaker = config.get_speaker(did)
            if speaker_data.dlna_name is not None:
                speaker.dlna_name = speaker_data.dlna_name
            if speaker_data.compatibility_mode is not None:
                speaker.compatibility_mode = speaker_data.compatibility_mode

    config.save()

    # 响应返回后在后台热重启子服务 (无需重启进程)
    log.info("配置已保存, 正在热重启 DLNA/AirPlay 服务...")
    background.add_task(orch.restart_dlna_services)
    return {"ok": True, "message": "配置已保存, 服务正在重启"}


@router.post("/settings/spotify/proxy-test")
async def test_spotify_proxy_api(
    payload: SpotifyProxyTestPayload,
    config=Depends(get_engine_config),
):
    """测试 Spotify 代理连通性并探测出口 IP。"""
    raw = payload.proxy if payload.proxy is not None else getattr(config, "spotify_proxy", "")
    # 还原前端回传的脱敏口令，避免使用占位符发起探测
    try:
        raw = unmask_proxy_url(raw, getattr(config, "spotify_proxy", ""))
        proxy = normalize_spotify_proxy(raw)
    except (ProxyConfigError, ProxyIdentityChangedError, ValueError) as e:
        raise HTTPException(
            status_code=400,
            detail=f"Spotify 代理地址无效: {e}",
        ) from e
    result = await probe_proxy_exit_ip(proxy)
    log.info(
        f"Spotify 代理测试: via={result['via']} ok={result['ok']} "
        f"ip={result['ip'] or '-'} elapsed={result['elapsed_ms']}ms"
    )
    return result
