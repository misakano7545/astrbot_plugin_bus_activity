"""掌上公交（mygolbs）H5 接口客户端（2026-12-24 实测基线）。

协议要点：
  * POST https://h5.mygolbs.com/ApiData.do ，表单参数 CMD=xxx，裸 JSON、无签名、无 token
  * 三个头缺一不可：Origin: https://h5.mygolbs.com 、Referer: https://h5.mygolbs.com/ 、
    Content-Type: application/x-www-form-urlencoded
    缺 Origin 时上游 HTTP 200 回一个 47 字节占位串（不是 JSON）
  * 业务失败也是 HTTP 200：status 为字符串 "-1"/"-2"（数字 1 才是成功）
  * LINENAME 必须带「路」「专线」等原名；不存在的线路名 → HTTP 500 HTML 错误页
  * 每站最多回 2 辆车；runState=1 停运、hasReal=0 无实时；104 在非运营时段 tips="非运营时间"

本模块同时提供「老函数名」，可平替 astrbot 插件的 mygolbs.py。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse

from .common import BusApiError, Transport, TransportError, TTLCache

API = "https://h5.mygolbs.com/ApiData.do"
HEADERS = {
    "Origin": "https://h5.mygolbs.com",
    "Referer": "https://h5.mygolbs.com/",
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": "Mozilla/5.0 (Linux; Android 12) Mobile Safari/537.36",
}
CITY_TTL, CATALOG_TTL, LIVE_TTL = 6 * 3600, 3600, 20
STATION_TTL = 3600
ERR_TTL = 30

ALL_CMDS = ("101", "102", "103", "104", "105", "106", "110", "111", "112", "113", "114",
            "115", "116", "117", "118", "119", "120", "203", "204", "205", "207", "209")


class BusinessError(BusApiError):
    """status 非 1 的业务失败。"""

    def __init__(self, status, msg="", cmd=""):
        super().__init__(f"mygolbs status={status} msg={msg} cmd={cmd}")
        self.status = str(status)
        self.msg = msg
        self.cmd = cmd


class OriginChallenge(BusinessError):
    """缺 Origin 头时上游回的占位串（非 JSON）。"""


class HttpFailure(BusApiError):
    def __init__(self, code, body=""):
        super().__init__(f"mygolbs HTTP {code}: {body[:80]!r}")
        self.code = code


def classify(resp: dict) -> str:
    """把 post() 的返回归类：ok / transport / origin / http500 / not_found / business。"""
    st = resp.get("status")
    if str(st) == "1":
        return "ok"
    klass = resp.get("class")
    if klass:
        return klass
    return "business"


class Client:
    def __init__(self, transport: Transport | None = None, cache: TTLCache | None = None):
        self.t = transport or Transport(min_interval=0.6, timeout=8.0)
        self.cache = cache or TTLCache(default_ttl=CATALOG_TTL)
        self.last_fail = 0.0
        self._lock = threading.Lock()

    def _cmd(self, code, **kw):
        p = {"CMD": code}
        p.update({k: v for k, v in kw.items() if v is not None})
        return p

    def post(self, params: dict) -> dict:
        """POST 一条命令 → dict。永不抛异常（除了参数拼错）；失败带 error=True。

        返回形状尽量与 astrbot 旧实现一致：成功就是上游 JSON；
        失败至少含 status / msg / error / class，便于 categorize。
        """
        cmd = str(params.get("CMD", ""))
        body = urllib.parse.urlencode(params).encode()
        try:
            code, text = self.t.request(API, data=body, headers=HEADERS, method="POST",
                                        retry_5xx=False)
        except TransportError as e:
            self.last_fail = time.time()
            return {"status": -9, "msg": "上游这会儿连不上，过一会儿再问一句", "error": True,
                    "class": "transport", "detail": e.detail}
        if code != 200:
            # 线路名不存在时 104 回 HTTP 500
            return {"status": code, "msg": f"HTTP {code}", "error": True, "class": "http500",
                    "_body": text[:200]}
        t = text.lstrip()
        if not t.startswith("{"):
            if t.startswith("<"):
                return {"status": -9, "msg": "HTML 错误页，多半是参数不合法", "error": True,
                        "class": "http500"}
            # 47 字节左右的占位串 = Origin 头不对
            return {"status": -9, "msg": "非 JSON 响应，检查 Origin 头", "error": True,
                    "class": "origin"}
        try:
            data = json.loads(t)
        except ValueError as e:
            return {"status": -9, "msg": f"JSON 解析失败 {e}", "error": True, "class": "business"}
        if not isinstance(data, dict):
            return {"status": -9, "msg": "响应不是对象", "error": True, "class": "business"}
        if str(data.get("status")) != "1":
            msg = data.get("msg") or ""
            klass = "not_found" if ("暂无数据" in msg or "没有" in msg) else "business"
            return {"status": data.get("status"), "msg": msg, "error": True, "class": klass,
                    **{k: v for k, v in data.items() if k not in ("status", "msg", "error", "class")}}
        data["error"] = False
        data["class"] = "ok"
        return data

    def cached(self, kind, key, ttl, fn):
        hit = self.cache.get((kind, key))
        if hit is not None:
            return hit
        val = fn()
        if isinstance(val, dict) and val.get("error"):
            # 传输层失败不进缓存；业务失败只留 ERR_TTL，别让一次抖动顶一小时
            if val.get("class") == "transport":
                return val
            self.cache.put((kind, key), val, min(ttl, ERR_TTL))
            return val
        self.cache.put((kind, key), val, ttl)
        return val

    # ---------- 接口 ----------
    def city_names(self) -> list:
        def build():
            return [r.get("cityname") for r in self.post(self._cmd("101")).get("data") or []
                    if r.get("cityname")]
        return self.cached("cities-101", "", CITY_TTL, build)

    def catalog(self, city_name) -> dict:
        """119 整城线路目录。一个方向一条记录（buslines[].lineName/to/upperOrDown）。"""
        return self.cached("catalog", city_name, CATALOG_TTL,
                           lambda: self.post(self._cmd("119", CITYNAME=city_name)))

    def stops(self, city_name, keyword) -> list:
        """102 站点搜索 → busstations[]（含 lat/lng/relatedRoutes/address/sameName）。"""
        def ask():
            d = self.post(self._cmd("102", CITYNAME=city_name, KEYWORD=keyword))
            return d if d.get("error") else {"busstations": d.get("busstations") or [],
                                             "buslines": d.get("buslines") or []}
        return self.cached("stops", (city_name, keyword), CATALOG_TTL, ask)

    def seq_payload(self, city_name, line, direction) -> dict:
        """103 整包（站表 + 首末班 + commonts + hasReal + routeId）。"""
        return self.cached("seq", (city_name, line, str(direction)), CATALOG_TTL,
                           lambda: self.post(self._cmd("103", CITYNAME=city_name, LINENAME=line,
                                                        DIRECTION=str(direction))))

    def stations(self, city_name, line, direction) -> list:
        return self.seq_payload(city_name, line, direction).get("data") or []

    def first_last(self, city_name, line, direction):
        fl = self.seq_payload(city_name, line, direction).get("firstLast") or []
        return (min((x.get("first") or "" for x in fl), default=""),
                max((x.get("last") or "" for x in fl), default=""))

    def price(self, city_name, line):
        m = re.search(r"票价[:：]?\s*([^。\n；;]{1,30})",
                      self.seq_payload(city_name, line, "1").get("commonts") or "")
        v = re.split(r"[\s，,（(]", (m.group(1) if m else "").strip())[0]
        return v if "元" in v else ""

    def live(self, city_name, line, direction, order=1) -> dict:
        """104 实时整包。routeOnStationRTimeInfoList 是上游给自己的到站预测（每站最多 2 辆）。"""
        return self.cached("live", (city_name, line, str(direction), str(order)), LIVE_TTL,
                           lambda: self.post(self._cmd("104", CITYNAME=city_name, LINENAME=line,
                                                       DIRECTION=str(direction),
                                                       STATIONORDER=str(order))))

    def lines(self, city_name, keyword="") -> list:
        """114 线路搜索 buslines[]。KEYWORD 空 = 全目录。"""
        def ask():
            d = self.post(self._cmd("114", CITYNAME=city_name, KEYWORD=keyword))
            return d if d.get("error") else {"buslines": d.get("buslines") or []}
        return self.cached("lines-114", (city_name, keyword), CATALOG_TTL, ask)

    def transfer(self, city_name, a, b) -> list:
        """111 换乘方案（站名必须精确）。"""
        def ask():
            d = self.post(self._cmd("111", CITYNAME=city_name, STARTPOINTNAME=a,
                                    STARTPOINTLNG="", STARTPOINTLAT="", ENDPOINTNAME=b,
                                    ENDPOINTLNG="", ENDPOINTLAT=""))
            info = d.get("info") if isinstance(d, dict) else None
            return info if isinstance(info, list) else []
        return self.cached("plan", f"{city_name}|{a}|{b}", 60, ask)

    def route_vehicles(self, city_name, line, direction, route_id) -> dict:
        """207 车型/车辆分布（3 组，组内字段含 isNow/peak）。"""
        return self.cached("vehicles-207", (city_name, line, str(direction), str(route_id)),
                           CATALOG_TTL,
                           lambda: self.post(self._cmd("207", CITYNAME=city_name, LINENAME=line,
                                                        DIRECTION=str(direction),
                                                        ROUTEID=str(route_id))))

    def notices(self, city_name, city_key="") -> dict:
        """203 城市资讯。CITYKEY 用短名（如「玉林」）。"""
        return self.cached("notice-203", (city_name, city_key), CATALOG_TTL,
                           lambda: self.post(self._cmd("203", CITYNAME=city_name,
                                                       CITYKEY=city_key)))

    def nearby(self, city_name, lat, lng) -> dict:
        """106 周边站点。"""
        return self.cached("nearby-106", (city_name, lat, lng), CATALOG_TTL,
                           lambda: self.post(self._cmd("106", CITYNAME=city_name, MYLAT=str(lat),
                                                       MYLNG=str(lng))))


_default: Client | None = None


def default_client() -> Client:
    global _default
    if _default is None:
        _default = Client()
    return _default


# ---- 模块级便捷函数（与 astrbot/mygolbs.py 同名同形） ----
def city_names():
    return default_client().city_names()


def catalog(city_name):
    return default_client().catalog(city_name)


def stops(city_name, keyword):
    r = default_client().stops(city_name, keyword)
    return r if isinstance(r, list) else r.get("busstations") or []


def seq_payload(city_name, line, direction):
    return default_client().seq_payload(city_name, line, direction)


def stations(city_name, line, direction):
    return default_client().stations(city_name, line, direction)


def first_last(city_name, line, direction):
    return default_client().first_last(city_name, line, direction)


def price(city_name, line):
    return default_client().price(city_name, line)


def live(city_name, line, direction, order=1):
    return default_client().live(city_name, line, direction, order)


def lines(city_name, keyword=""):
    r = default_client().lines(city_name, keyword)
    return r if isinstance(r, list) else r.get("buslines") or []


def transfer(city_name, a, b):
    return default_client().transfer(city_name, a, b)
