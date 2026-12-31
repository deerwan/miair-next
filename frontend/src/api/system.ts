import http from './http'

export interface DlnaVideoDependencies {
  ready: boolean
  error: string
  libmp3lame: boolean
  mov_demuxer: boolean
  adts_muxer: boolean
  mp3_muxer: boolean
  wav_muxer: boolean
}

export interface SpeakerSetting {
  did: string
  name: string
  dlna_name: string
  hardware: string
  enabled: boolean
  compatibility_mode: boolean
}

export interface Settings {
  version: string
  engine_version: string
  hostname: string
  dlna_port: number
  airplay_mode: 'airplay1' | 'airplay2'
  airplay_stream_format: 'auto' | 'wav' | 'mp3'
  airplay2_target_did: string
  airplay2_port: number
  airplay2_output_latency_ms: number
  airplay2_available: boolean
  airplay2_running: boolean
  airplay2_error: string
  auto_play_on_set_uri: boolean
  mi_did: string
  has_account: boolean
  cookie: string
  dlna_running: boolean
  renderers_count: number
  auto_resume_on_interrupt: boolean
  resume_delay_seconds: number
  default_volume: number
  follow_device_volume: boolean
  spotify_volume_control: boolean
  auto_restart: boolean
  default_cover_url: string
  default_audio_id: string
  touchscreen_lyrics: boolean
  notify_type: string
  notify_feishu_webhook: string
  notify_feishu_secret: string
  notify_wxpusher_spt: string
  notify_tg_api_base: string
  notify_tg_bot_token: string
  notify_tg_chat_id: string
  spotify_enabled: boolean
  spotify_device_name: string
  spotify_did: string
  spotify_api_key: string
  /** Soloist 代理（支持 http / socks5 / socks5h）；读取时口令脱敏，原样回传由后端还原 */
  spotify_proxy: string
  /** 视频投放时仅播放音频（旧版本后端可能不返回这些字段） */
  dlna_video_audio_enabled?: boolean
  dlna_video_advertise?: boolean
  dlna_video_audio_mode?: 'mp3' | 'auto' | 'aac_adts' | 'mp3_copy' | 'wav_file'
  dlna_video_language?: string
  dlna_video_max_sessions?: number
  dlna_video_lan_sources?: string[]
  dlna_video_dependencies?: DlnaVideoDependencies
  speakers: Record<string, SpeakerSetting>
  need_use_play_music_api: string[]
  device_list?: { miotDID: string; hardware: string; name: string }[]
}

export async function fetchSettings(needDeviceList = false, refreshVideoDependencies = false): Promise<Settings> {
  const { data } = await http.get('/settings', {
    params: { need_device_list: needDeviceList, refresh_video_dependencies: refreshVideoDependencies },
  })
  return data
}

export async function saveSettings(payload: Partial<Settings> & { password?: string; account?: string }) {
  const { data } = await http.post('/settings', payload)
  return data
}

export interface SpotifyProxyTestResult {
  ok: boolean
  ip: string | null
  elapsed_ms: number
  via: 'proxy' | 'direct'
  error: string | null
}

/** 测试 Spotify 代理连通性并获取出口 IP */
export async function testSpotifyProxy(proxy: string | null): Promise<SpotifyProxyTestResult> {
  const { data } = await http.post('/settings/spotify/proxy-test', { proxy })
  return data
}

export interface SystemStatus {
  version: string
  dlna_running: boolean
  renderers_count: number
  hostname: string
  dlna_port: number
  airplay_mode: 'airplay1' | 'airplay2'
  airplay2_available: boolean
  airplay2_running: boolean
  airplay2_error: string
  has_account: boolean
  logged_in: boolean
  /** serviceToken 剩余有效期 (小时), 负数=已过期; null=未知 */
  service_token_remaining_hours?: number | null
  uptime_seconds: number
  memory_mb: number | null
  /** 内存口径: cgroup=容器(与 docker stats 一致) / pss / rss / peak */
  memory_source?: 'cgroup' | 'pss' | 'rss' | 'peak' | 'unknown'
  /** 进程 CPU 占用率 (%), 轮询窗口均值; 首次调用无基线为 null */
  cpu_percent?: number | null
  /** 数据目录所在文件系统剩余空间 (GB) */
  disk_free_gb?: number | null
  python_version?: string
  arch?: string
}

export async function fetchStatus(): Promise<SystemStatus> {
  const { data } = await http.get('/status')
  return data
}

export async function fetchLogs(limit = 200): Promise<{ lines: string[] }> {
  const { data } = await http.get('/logs', { params: { limit } })
  return data
}

export type LogLevel = 'debug' | 'info' | 'warning' | 'error'

export async function fetchLogLevel(): Promise<{ level: LogLevel }> {
  const { data } = await http.get('/logs/level')
  return data
}

export async function setLogLevel(level: LogLevel) {
  const { data } = await http.post('/logs/level', { level })
  return data
}

/** 下载日志文件 (服务端写入时已脱敏; 带鉴权头, 以 blob 取回后浏览器另存) */
export async function downloadLogs(): Promise<void> {
  const resp = await http.get('/logs/download', { responseType: 'blob' })
  const url = URL.createObjectURL(resp.data)
  const a = document.createElement('a')
  a.href = url
  a.download = 'miair.log'
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
}

export interface UpdateInfo {
  current: string
  latest: string | null
  update_available: boolean
  release_url?: string
  release_name?: string
  published_at?: string
  notes?: string
  error?: string
}

export async function checkUpdate(): Promise<UpdateInfo> {
  const { data } = await http.get('/system/check_update')
  return data
}

export async function restartServices() {
  const { data } = await http.post('/system/restart_services')
  return data
}

export async function restartProcess() {
  const { data } = await http.post('/system/restart_process')
  return data
}

export interface NotifyTestResult {
  ok: boolean
  results: { feishu?: boolean; wxpusher?: boolean }
}

export async function testNotify(): Promise<NotifyTestResult> {
  const { data } = await http.post('/system/notify/test')
  return data
}
