"""AirPlay 接收服务 - 将 iPhone/iPad/Mac 的 AirPlay 音频转发到小米音箱"""

__all__ = ["AirPlayServer"]


def __getattr__(name: str):
    # audio_stream 引用 airplay.timed_audio，不能在包初始化时反向导入 server。
    if name == "AirPlayServer":
        from .server import AirPlayServer
        return AirPlayServer
    raise AttributeError(name)
