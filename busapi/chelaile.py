"""车来了 H5 接口客户端（2026-12-24 实测基线，v9.1.2）。

协议要点：
  * 入口 https://web.chelaile.net.cn/api/ ，GET，必须带 UA + Referer 和公共参数
    s=h5 & v=9.1.2 & vc=1 & sign=1 & userId= & h5Id= & cityId & src=app
  * 响应是 **YGKJ{...}YGKJ## 包装，取里面的 jsonr，status=="00" 才算成功
  * 加密接口（encryptedLineDetail / busList / encryptedNearlines / encryptedStnDetail /
    encryptedTsfRealInfos）带 cryptoSign，返回 data.encryptResult 为
    AES-256-ECB + PKCS7，密钥是 32 个 ASCII 字节 "422556651C7F7B2B5C266EED06068230"
  * cryptoSign = md5(JSON.stringify(业务参数)[1:-1] 的 ':'→'=' ','→'&' + 盐 "qwihrnbtmj")
  * lineId 与 cityId 必须配对，错配回 status=0002；旧接口 line!lineDetail.action 回 12009

本模块同时提供「老函数名」（lines / hours / stations / live），可平替 astrbot 插件的 chelaile.py。
"""
from __future__ import annotations

import base64
import hashlib
import json
import math

from .common import BusApiError, SchemaError, Transport, TTLCache, UpstreamError

BASE = "https://web.chelaile.net.cn/api/"
UA = "Mozilla/5.0 (Linux; Android 13) Mobile MicroMessenger/8.0"
REFERER = "https://web.chelaile.net.cn/customer_ch5/"
KEY = b"422556651C7F7B2B5C266EED06068230"
SALT = "qwihrnbtmj"
VERSION = "9.1.2"     # H5 客户端版本；上游升级后改这里（drift.py 会告警）
SRC = "app"           # 跨城统一用 app；填别城渠道会静默返「等待发车」

TTL_CATALOG = 3600
TTL_ROUTE = 12 * 3600
TTL_LIVE = 20
TTL_STATION = 300
TTL_SEARCH = 3600

STATUS_DEPRECATED = "12009"
STATUS_MISMATCH = "0002"   # lineId 与 cityId 不配对 / 参数非法


class ChelaileError(BusApiError):
    pass


def sign(biz_params: dict) -> str:
    """cryptoSign：与 H5 的 CryptoJS.MD5(JSON.stringify(d)[1:-1]...) 等价。"""
    t = json.dumps(biz_params, ensure_ascii=False, separators=(",", ":"))
    return hashlib.md5((t[1:-1].replace(":", "=").replace(",", "&") + SALT).encode()).hexdigest()


def decrypt(blob: str) -> dict:
    """AES-256-ECB + PKCS7 解密 encryptResult。密钥按 ASCII 字节用，不是 hex。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    dec = Cipher(algorithms.AES(KEY), modes.ECB()).decryptor()
    raw = dec.update(base64.b64decode(blob)) + dec.finalize()
    pad = raw[-1] if raw else 0
    if not 0 < pad <= 16:
        raise SchemaError(f"PKCS7 填充非法: {pad}")
    try:
        return json.loads(raw[:-pad].decode("utf-8"))
    except ValueError as e:
        raise SchemaError(f"解密结果不是 JSON: {e}")


def unwrap(text: str) -> dict:
    """拆 **YGKJ{...}YGKJ## 包装，返回 jsonr.data；status 非 00 抛 UpstreamError。"""
    if not text:
        raise SchemaError("响应为空，多半缺 s 参数")
    i, j = text.find("**YGKJ"), text.rfind("YGKJ##")
    if i < 0 or j <= i:
        raise SchemaError(f"响应不是 YGKJ 包装: {text[:120]!r}")
    try:
        jr = json.loads(text[i + 6:j]).get("jsonr") or {}
    except ValueError as e:
        raise SchemaError(f"jsonr 解析失败: {e}")
    status = str(jr.get("status"))
    if status != "00":
        raise UpstreamError(status, jr.get("errmsg") or "", handler="")
    return jr.get("data") or {}


class Client:
    def __init__(self, transport: Transport | None = None, cache: TTLCache | None = None,
                 city_id="440", src=SRC, version=VERSION):
        self.t = transport or Transport(min_interval=0.6)
        self.cache = cache or TTLCache()
        self.city_id = str(city_id)
        self.src = src
        self.version = version

    # ---------- 低层 ----------
    def params(self, city_id=None, **extra) -> dict:
        p = {"s": "h5", "v": self.version, "vc": 1, "sign": 1, "userId": "", "h5Id": "",
             "cityId": self.city_id if city_id is None else str(city_id), "src": self.src}
        p.update({k: v for k, v in extra.items() if v is not None})
        return p

    def call(self, handler: str, params: dict, signed: dict | None = None,
             decrypt_result: bool = False) -> dict:
        """GET 一个 handler。signed 非空时自动补 cryptoSign；decrypt_result 时解密 encryptResult。"""
        p = dict(params)
        if signed is not None:
            p["cryptoSign"] = sign(signed)
        code, text = self.t.request(BASE + handler, p,
                                    headers={"User-Agent": UA, "Referer": REFERER})
        if code != 200:
            if code == 500 and handler == "bus/line!lineDetail.action":
                raise UpstreamError(STATUS_DEPRECATED, "旧接口已停用", handler)
            raise SchemaError(f"HTTP {code}: {text[:120]!r}")
        try:
            data = unwrap(text)
        except UpstreamError as e:
            e.handler = handler
            raise
        if decrypt_result:
            if "encryptResult" not in data:
                raise SchemaError(f"{handler} 缺少 encryptResult: keys={list(data)}")
            return decrypt(data["encryptResult"])
        return data

    # ---------- 接口 ----------
    def city_lines(self, city_id=None) -> list:
        """bus/cityLineList → 方向级记录列表（同名线路双向各一条）。"""
        cid = self.city_id if city_id is None else str(city_id)
        hit = self.cache.get(("city_lines", cid))
        if hit is not None:
            return hit
        data = self.call("bus/cityLineList", self.params(cid))
        rows = (data.get("allLines") or {}).get("all") or []
        self.cache.put(("city_lines", cid), rows, TTL_CATALOG)
        return rows

    def line_route(self, line_id, city_id=None) -> dict:
        """bus/line!lineRoute.action → {route, line, stations, gpstype}。"""
        hit = self.cache.get(("route", str(line_id)))
        if hit is not None:
            return hit
        data = self.call("bus/line!lineRoute.action", self.params(city_id, lineId=line_id))
        self.cache.put(("route", str(line_id)), data, TTL_ROUTE)
        return data

    def line_detail(self, line_id, city_id=None, target_order=None, *, signed=True) -> dict:
        """bus/line!encryptedLineDetail.action → 解密后的整包（line/buses/stations/targetStation…）。

        signed=False 也能过（2026-12-24 实测），但保持签名以防上游某天开始校验。
        """
        biz = {"lineId": str(line_id)}
        if target_order is not None:
            biz["targetOrder"] = str(target_order)
        data = self.call("bus/line!encryptedLineDetail.action",
                         self.params(city_id, lineId=str(line_id), targetOrder=target_order),
                         signed=biz if signed else None, decrypt_result=True)
        return data

    def live(self, line_id, city_id=None, target_order=None) -> dict:
        key = ("live", str(city_id), str(line_id), str(target_order))
        hit = self.cache.get(key)
        if hit is not None:
            return hit
        d = self.line_detail(line_id, city_id, target_order)
        rt = self._shape_realtime(d)
        self.cache.put(key, rt, TTL_LIVE)
        return rt

    # ---------- 新增接口（2026-12-24 实测可用） ----------
    def near_stations(self, lat, lng, city_id=None, gpstype="wgs") -> list:
        """bus/stop!nearPhysicalStns.action → nearStations[]（含 sId/sn/lat/lng/distance）。"""
        data = self.call("bus/stop!nearPhysicalStns.action",
                         self.params(city_id, lat=str(lat), lng=str(lng), geo_lat=str(lat),
                                     geo_lng=str(lng), gpstype=gpstype, cityState="2"))
        return data.get("nearStations") or []

    def near_lines(self, lat, lng, city_id=None, gpstype="wgs") -> list:
        """bus/stop!encryptedNearlines.action → 附近站点 + 每条线路的 targetStation/nextStation。"""
        data = self.call("bus/stop!encryptedNearlines.action",
                         self.params(city_id, lat=str(lat), lng=str(lng), geo_lat=str(lat),
                                     geo_lng=str(lng), gpstype=gpstype, cityState="2"),
                         signed={"cityState": "2"}, decrypt_result=True)
        return data.get("nearLines") or []

    def station_detail(self, station_id, city_id=None) -> dict:
        """bus/stop!encryptedStnDetail.action → 该站所有线路方向 + targetStation/nextStation。"""
        key = ("stn", str(station_id))
        hit = self.cache.get(key)
        if hit is not None:
            return hit
        data = self.call("bus/stop!encryptedStnDetail.action",
                         self.params(city_id, stationId=str(station_id), destSId="-1"),
                         signed={"stationId": str(station_id), "destSId": "-1"},
                         decrypt_result=True)
        self.cache.put(key, data, TTL_STATION)
        return data

    def search(self, keyword, city_id=None, count=5) -> dict:
        """basesearch/client/clientSearch.action → {lines, stations, pois}。"""
        data = self.call("basesearch/client/clientSearch.action",
                         self.params(city_id, key=keyword, count=str(count)))
        return {k: data.get(k) or [] for k in ("lines", "stations", "pois")}

    def bus_list(self, line_id, target_order, station_name="", next_station_name="",
                 city_id=None, station_name_required=True) -> dict:
        """bus/line!busList.action → 解密后 {targetOrder, buses, line}。

        注意 stationName 必须锚到一个真实站点的名称，否则 buses 为空。
        """
        if station_name_required and not station_name:
            raise ValueError("stationName 必填")
        data = self.call("bus/line!busList.action",
                         self.params(city_id, lineId=str(line_id), targetOrder=str(target_order),
                                     stationName=station_name, nextStationName=next_station_name),
                         signed=None, decrypt_result=True)
        return data

    def timetable(self, line_id, city_id=None) -> dict:
        """bus/line!depTimeTable.action → 首站发车时刻表（timetable[]，含 depInterval/times）。"""
        return self.call("bus/line!depTimeTable.action",
                         self.params(city_id, lineId=str(line_id), isNewLineDetail="1"))

    def notices(self, city_id=None, page_size=3) -> list:
        """notice/list.action → 城市公告（线路临时调整等）。"""
        data = self.call("notice/list.action",
                         self.params(city_id, pnum="1", psize=str(page_size)))
        return (data.get("notice") or {}).get("rows") or []

    def bus_detail(self, line_id, bus_id, target_order, line_name="", direction="0",
                   station_name="", next_station_name="", city_id=None) -> dict:
        """bus/line!busDetailByBusId.action → 单辆车详情（明文）。"""
        return self.call("bus/line!busDetailByBusId.action",
                         self.params(city_id, lineId=str(line_id), lineName=line_name,
                                     direction=str(direction), stationName=station_name,
                                     nextStationName=next_station_name,
                                     waitOrder=str(target_order), busId=str(bus_id)))

    def transfer(self, origin, dest, city_id=None, gpstype="gcj", strategy="0") -> dict:
        """transfer/transit!integrate.action → 公交地铁路线规划（明文）。

        origin/dest: (lng, lat, 名称, sid) 元组，sid 可给空串。
        """
        olng, olat, oname, osid = origin
        dlng, dlat, dname, dsid = dest
        return self.call("transfer/transit!integrate.action",
                         self.params(city_id, origin_lng=olng, origin_lat=olat,
                                     dest_lng=dlng, dest_lat=dlat, origin_stn=oname,
                                     origin_sid=osid or "", dest_stn=dname, dest_sid=dsid or "",
                                     gpstype=gpstype, strategy=strategy, s="h5"))

    # ---------- 老函数名（平替 astrbot chelaile.py） ----------
    def lines(self, city_id):
        """[(lineName, lineId)] 方向级，同名线路会有多个 lineId。"""
        seen = {}
        for row in self.city_lines(city_id):
            seen.setdefault(row["lineName"], []).append(row["lineId"])
        return [(name, lid) for name, lids in seen.items() for lid in lids]

    def hours(self, city_id):
        """{lineName: [(首班, 末班)]}"""
        out = {}
        for row in self.city_lines(city_id):
            f, l = row.get("firstTime"), row.get("lastTime")
            if f and l:
                out.setdefault(row.get("lineName") or "", []).append((f, l))
        return out

    def stations(self, city_id, line_id):
        """站名列表（明文 lineRoute）。"""
        return [s.get("sn") or "" for s in self.line_route(line_id, city_id).get("stations") or []]

    @staticmethod
    def _shape_realtime(d: dict) -> dict:
        line = d.get("line") or {}
        stops = d.get("stations") or []
        buses, pos = [], {}
        for b in d.get("buses") or []:
            order = b.get("order")
            station = stops[order - 1]["sn"] if isinstance(order, int) and 0 < order <= len(stops) else "途中"
            plate = (b.get("licence") or "").split("_")[0] or str(b.get("busId") or "?").split("_")[0]
            dist = None
            try:
                if (isinstance(order, int) and 0 < order <= len(stops)
                        and b.get("lat") and b.get("lng")
                        and stops[order - 1].get("lat") and stops[order - 1].get("lng")):
                    dist = _away(b["lat"], b["lng"], stops[order - 1]["lat"], stops[order - 1]["lng"])
            except (TypeError, ValueError):
                dist = None
            buses.append((plate, station, dist))
            if b.get("lat") and b.get("lng"):
                pos[plate] = {"lat": b["lat"], "lng": b["lng"]}
        # 线路级预告：state 取值含义见文档（-3 末班已过 / -2 未首班或停运 / 0 正常 / 1 即将到站）
        return {"state": line.get("state"), "desc": line.get("desc") or "",
                "to": line.get("endSn") or "", "buses": buses, "pos": pos}


def _away(a_lat, a_lng, b_lat, b_lng):
    r = 6371000.0
    p1, p2 = math.radians(float(a_lat)), math.radians(float(b_lat))
    dp, dl = p2 - p1, math.radians(float(b_lng) - float(a_lng))
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


_default: Client | None = None


def default_client() -> Client:
    global _default
    if _default is None:
        _default = Client()
    return _default


# ---- 模块级便捷函数（与 astrbot/chelaile.py 同名同形） ----
def lines(city_id):
    return default_client().lines(city_id)


def hours(city_id):
    return default_client().hours(city_id)


def stations(city_id, line_id):
    return default_client().stations(city_id, line_id)


def live(city_id, line_id):
    return default_client().live(line_id, city_id)
