"""通过真实 SOAP 路由发送控制指令 (标准库同步客户端)。"""

from __future__ import annotations

from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from xml.etree import ElementTree as ET

UDN = "10000000-0000-4000-8000-000000000001"
ROOT = f"http://127.0.0.1:18200/device/{UDN}"
ENV = "http://schemas.xmlsoap.org/soap/envelope/"
SOURCE = "http://fixture.invalid/upgcxcode/00/00/100/100-1-16.mp4?part=1&lab=1"
NO_AUDIO_SOURCE = "http://fixture.invalid/upgcxcode/00/00/101/101-1-16.mp4?part=1&lab=1"
opener = build_opener(ProxyHandler({}))


def soap(action, service="AVTransport", root=None, **params):
    if root is None:
        root = ROOT
    urn = f"urn:schemas-upnp-org:service:{service}:1"
    root_el = ET.Element(f"{{{ENV}}}Envelope")
    body = ET.SubElement(root_el, f"{{{ENV}}}Body")
    call = ET.SubElement(body, f"{{{urn}}}{action}")
    if service == "AVTransport":
        ET.SubElement(call, "InstanceID").text = str(params.pop("InstanceID", "0"))
    for key, value in params.items():
        ET.SubElement(call, key).text = str(value)
    headers = {
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPAction": f'"{urn}#{action}"',
    }
    request = Request(
        f"{root}/{service}/control",
        ET.tostring(root_el, encoding="utf-8"),
        headers,
    )
    try:
        with opener.open(request, timeout=8) as response:
            status, xml = response.status, response.read(262144)
    except HTTPError as error:
        with error:
            status, xml = error.code, error.read(262144)
    parsed = ET.fromstring(xml)
    values = {
        n.tag.split("}")[-1]: n.text or ""
        for n in parsed.iter()
        if len(n) == 0
    }
    return status, values


def ok(action, root=None, **kwargs):
    code, result = soap(action, root=root, **kwargs)
    assert code == 200, (action, code, result.get("errorCode"))
    return result


def fault_code(action, root=None, **kwargs):
    code, result = soap(action, root=root, **kwargs)
    return code, result.get("errorCode")


def wait_state(want, limit=22, root=None):
    if root is None:
        root = ROOT
    end = monotonic() + limit
    while monotonic() < end:
        item = ok("GetTransportInfo", root=root)
        assert item["CurrentTransportStatus"] != "ERROR_OCCURRED"
        if item["CurrentTransportState"] == want:
            return
        sleep(0.15)
    raise TimeoutError(want)


def run_smoke(source: str = SOURCE) -> None:
    sink = ok("GetProtocolInfo", service="ConnectionManager")["Sink"]
    assert "audio/mpeg" in sink and "video/mp4" not in sink  # 声明开关关闭
    ok("SetAVTransportURI", CurrentURI=source, CurrentURIMetaData="")
    try:
        ok("Play", Speed=1)
        wait_state("PLAYING")
        sleep(2.2)
        assert ok("GetPositionInfo")["TrackURI"] == source
        ok("Pause")
        wait_state("PAUSED_PLAYBACK")
        ok("Seek", Unit="REL_TIME", Target="00:00:07")
        assert ok("GetPositionInfo")["RelTime"] == "00:00:07"
        ok("Play", Speed=1)
        wait_state("PLAYING")
        sleep(2.2)
    finally:
        ok("Stop")
    wait_state("STOPPED")


if __name__ == "__main__":
    run_smoke()
