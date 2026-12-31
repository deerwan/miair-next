"""AirPlay mDNS 广播服务

使用 zeroconf 发布 AirPlay 服务，让 iOS 设备可以发现并连接。
注册 AirPlay 音频服务，让 iOS 将本设备识别为音频接收器。
"""

import logging
import socket
import threading
import time

from zeroconf import ServiceInfo, Zeroconf, IPVersion
from zeroconf._exceptions import ServiceNameAlreadyRegistered, NonUniqueNameException

from app.engine.config import ipv6_enabled

log = logging.getLogger("miair")


def _is_ip_address(value: str) -> bool:
    """判断字符串是否为 IPv4 地址"""
    try:
        socket.inet_aton(value)
        return True
    except (OSError, ValueError):
        return False


class AirPlayMDNS:
    """AirPlay mDNS 广播器"""

    def __init__(self, hostname: str, device_name: str, device_id: str, rtsp_port: int, shared_zeroconf: Zeroconf | None = None):
        self.hostname = hostname
        self.device_name = device_name
        self.device_id = device_id
        self.rtsp_port = rtsp_port
        self.shared_zeroconf = shared_zeroconf
        self.zeroconf: Zeroconf | None = None
        self.airplay_info: ServiceInfo | None = None
        self.raop_info: ServiceInfo | None = None
        self._thread: threading.Thread | None = None
        self._running = False

    def start(self):
        """启动 mDNS 广播 - 在线程中运行 zeroconf"""
        self._running = True
        self._thread = threading.Thread(target=self._run_mdns, daemon=True)
        self._thread.start()

    def _get_server_name(self) -> str:
        """生成本机合法的 mDNS server 主机名。

        注意：mDNS 的 server 字段必须是合法主机名，不能包含 IP 地址。
        若直接用 IP 拼接成 "192.168.1.10.local." 会被 iOS 判定为非法而无法连接。
        """
        if self.hostname and self.hostname not in ("0.0.0.0", "127.0.0.1") and not _is_ip_address(self.hostname):
            base = self.hostname
        else:
            base = f"miair-{self.device_id.replace(':', '')}"
        return f"{base}.local."

    def _run_mdns(self):
        """在独立线程中运行 mDNS"""
        try:
            # 获取本机 IP 地址 - 优先使用配置的 hostname，避免多网卡时选错
            ip = self.hostname if self.hostname and self.hostname not in ("0.0.0.0", "127.0.0.1") else self._get_ip()
            ip_bytes = socket.inet_aton(ip)

            log.info(f"AirPlay mDNS 启动中，IP: {ip}:{self.rtsp_port}")

            # 使用共享的 zeroconf 或创建新的
            if self.shared_zeroconf:
                self.zeroconf = self.shared_zeroconf
                log.info("使用共享 Zeroconf 实例")
            else:
                self.zeroconf = Zeroconf(
                    ip_version=IPVersion.All if ipv6_enabled() else IPVersion.V4Only
                )
                log.info("创建新的 Zeroconf 实例")

            # 生成合法 mDNS server 主机名（不得为 IP）
            server_name = self._get_server_name()

            # 构建设备 ID (去掉冒号的 MAC 地址格式，用于 RAOP 服务名)
            device_id_clean = self.device_id.replace(":", "")

            # ===== AirPlay 服务 (_airplay._tcp) =====
            # 这是 AirPlay 主服务，iOS 首先会查找这个服务
            # AirPlay 1 features for audio only (AirPort Express)
            # Ft09=AirPlayAudio, Ft14=MFiSoft, Ft18=PCM, Ft19=ALAC, Ft20=AAC, Ft22=Unencrypted
            # Ft23=RSA_Auth, Ft27=LegacyPairing
            features = (1 << 9) | (1 << 14) | (1 << 18) | (1 << 19) | (1 << 20) | (1 << 22) | (1 << 23) | (1 << 27)
            # iOS 期望 features 为 "0xLOW,0xHIGH" 格式（高低 32 位分开）
            features_lo = features & 0xFFFFFFFF
            features_hi = (features >> 32) & 0xFFFFFFFF
            if features_hi > 0:
                features_str = f"0x{features_lo:X},0x{features_hi:X}"
            else:
                features_str = f"0x{features_lo:X}"

            airplay_properties = {
                # _airplay._tcp 的 deviceid 必须使用带冒号的 MAC 地址格式
                b"deviceid": self.device_id.encode(),
                b"features": features_str.encode(),
                b"flags": b"0x4",
                b"model": b"AirPort4,107",
                b"name": self.device_name.encode(),
                b"protovers": b"1.1",
                b"srcvers": b"105.1",
                b"pi": b"aa5cb8df-7f14-4249-901a-5e748ce57a93",
                b"pk": b"b077f0e1e2e4f5d6c7b8a90123456789abcdef0123456789abcdef0123456789",
                b"gcgl": b"0",
                b"gid": b"5dccfd20-b166-49cc-a593-6abd5f724ddb",
            }

            self.airplay_info = ServiceInfo(
                type_="_airplay._tcp.local.",
                name=f"{self.device_name}._airplay._tcp.local.",
                addresses=[ip_bytes],
                port=self.rtsp_port,
                properties=airplay_properties,
                server=server_name,
            )

            # ===== RAOP 服务 (_raop._tcp) =====
            # 这是纯音频 AirPlay (AirPort Express) 的服务类型
            raop_properties = {
                b"ch": b"2",
                b"cn": b"0,1,2,3",  # 支持 PCM, ALAC, AAC, AAC-ELD
                b"et": b"0,1",       # 加密类型: none, RSA
                b"sv": b"false",
                b"da": b"true",
                b"sr": b"44100",
                b"ss": b"16",
                b"vn": b"65537",
                b"tp": b"UDP",
                b"vs": b"105.1",
                b"am": b"AirPort4,107",
                b"sf": b"0x4",
                b"ft": features_str.encode(),  # RAOP 也需要 features
                b"md": b"0,1,2",
                b"pw": b"false",
                b"fn": self.device_name.encode(),
            }

            self.raop_info = ServiceInfo(
                type_="_raop._tcp.local.",
                name=f"{device_id_clean}@{self.device_name}._raop._tcp.local.",
                addresses=[ip_bytes],
                port=self.rtsp_port,
                properties=raop_properties,
                server=server_name,
            )

            # 同时注册 _airplay._tcp 与 _raop._tcp 两个服务。
            # 仅注册 RAOP 时，较新版本 iOS 的 Apple Music 会直接跳过连接
            # （表现为设备可见但点击后无 RTSP 连接）。两个服务都注册可提高兼容性，
            # 二者共用同一 RTSP 端口和 server 名，iOS 仍可走 AirPlay 1 (RAOP) 音频流。
            registered = False
            for attempt in range(3):
                if not self._running:
                    return
                try:
                    self.zeroconf.register_service(self.airplay_info, allow_name_change=True)
                    if not self._running:
                        self._unregister_infos()
                        return
                    log.info(f"AirPlay 服务已注册: {self.device_name}._airplay._tcp.local.")
                    self.zeroconf.register_service(self.raop_info, allow_name_change=True)
                    if not self._running:
                        self._unregister_infos()
                        return
                    log.info(f"RAOP 服务已注册: {device_id_clean}@{self.device_name}._raop._tcp.local.")
                    registered = True
                    break
                except (ServiceNameAlreadyRegistered, NonUniqueNameException) as e:
                    if attempt < 2:
                        log.warning(f"mDNS 服务名冲突 ({type(e).__name__})，等待 2 秒后重试 ({attempt+1}/3)...")
                        # 旧进程重启时 zeroconf 可能还未清理，等待旧服务超时
                        try:
                            self.zeroconf.unregister_all_services()
                        except Exception:
                            pass
                        time.sleep(2)
                    else:
                        raise
            if not registered:
                log.error(f"mDNS 服务注册失败: {self.device_name}")
                return
            if not self._running:
                self._unregister_infos()
                return

            log.info("AirPlay 音频接收器 mDNS 广播已启动")
            log.info(f"  设备名称: {self.device_name}")
            log.info(f"  设备 ID: {self.device_id}")
            log.info(f"  RTSP 端口: {self.rtsp_port}")

            # 保持线程运行
            while self._running:
                time.sleep(1)

        except Exception as e:
            log.error(f"启动 AirPlay mDNS 失败: {e}")
            import traceback
            log.error(traceback.format_exc())

    def _unregister_infos(self):
        """注销 mDNS 广播服务记录"""
        if not self.zeroconf:
            return
        for info in (self.airplay_info, self.raop_info):
            if not info:
                continue
            try:
                if not self.zeroconf.loop.is_closed():
                    self.zeroconf.unregister_service(info)
            except Exception as e:  # noqa: BLE001
                log.debug(f"注销 mDNS 服务失败: {e}")

    def stop(self):
        """停止 mDNS 广播"""
        self._running = False
        if self._thread:
            self._thread.join(timeout=3)
        self._unregister_infos()
        if self.zeroconf:
            log.info(f"AirPlay 服务已注销: {self.device_name}")
        # 注意：不关闭共享的 zeroconf，只关闭自己创建的
        if self.zeroconf and not self.shared_zeroconf:
            try:
                self.zeroconf.close()
            except Exception:
                pass

    def _get_ip(self) -> str:
        """获取本机 IP 地址"""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "127.0.0.1"

    def update_port(self, port: int):
        """更新 RTSP 端口（动态分配后调用）"""
        self.rtsp_port = port
