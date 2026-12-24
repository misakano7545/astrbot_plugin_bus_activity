"""一键自检：车来了 H5 + 掌上公交 H5 + 客户端 JS 漂移。

用法：
    python -m busapi.selfcheck            # 表格
    python -m busapi.selfcheck --json     # JSON（给定时任务/监控用）
    python -m busapi.selfcheck --only chelaile

退出码：0 全部通过（含预期的「旧接口已停用」）；1 有核心接口失败；2 只有漂移告警。
所有请求共用 0.6s 最小间隔的 Transport，一轮 20 来个请求，请勿调小间隔。
"""
from __future__ import annotations

import json
import sys
import time

from . import drift
from .chelaile import Client as CLClient, ChelaileError
from .common import BusApiError, Transport
from .mygolbs import Client as MGClient

YL = "440"          # 车来了：玉林 cityId
YL_CITY = "玉林市"   # 掌上公交：城市名


def _safe(fn):
    try:
        return True, fn()
    except BusApiError as e:
        return False, f"{type(e).__name__}: {e}"


def check_chelaile(t: Transport) -> list:
    c = CLClient(t, city_id=YL)
    res = []

    def add(name, expect, fn, judge):
        ok, val = _safe(fn)
        if not ok:
            res.append({"api": "chelaile", "name": name, "expect": expect, "verdict": "FAIL",
                        "detail": str(val)})
            return None
        passed, detail = judge(val)
        res.append({"api": "chelaile", "name": name, "expect": expect,
                    "verdict": "PASS" if passed else "FAIL", "detail": detail})
        return val

    add("bus/cityLineList", "status=00 且有线路", lambda: c.city_lines(),
        lambda v: (len(v) > 0, f"{len(v)} 条方向记录"))
    add("bus/line!lineRoute.action", "status=00 且有站", lambda: c.line_route("775200849296"),
        lambda v: (len(v.get("stations") or []) > 0,
                   f"{len(v.get('stations') or [])} 站 / {len(v.get('route') or [])} 轨迹点"))
    add("bus/line!encryptedLineDetail.action (签名)", "解密成功且含 line",
        lambda: c.line_detail("775200849296", signed=True),
        lambda v: ("line" in v, f"keys={len(v)} state={(v.get('line') or {}).get('state')}"))
    add("bus/line!encryptedLineDetail.action (无签名)", "解密成功（容忍项）",
        lambda: c.line_detail("775200849296", signed=False),
        lambda v: ("line" in v, f"keys={len(v)}"))

    # 旧接口：应当回 12009，回别的是变化
    try:
        c.call("bus/line!lineDetail.action", c.params(lineId="775200849296", targetOrder="1"))
        res.append({"api": "chelaile", "name": "bus/line!lineDetail.action (旧)", "expect": "12009",
                    "verdict": "CHANGED", "detail": "居然成功了，旧接口可能复活"})
    except ChelaileError as e:
        res.append({"api": "chelaile", "name": "bus/line!lineDetail.action (旧)", "expect": "12009",
                    "verdict": "FAIL", "detail": repr(e)})
    except BusApiError as e:
        ok = getattr(e, "status", "") == "12009"
        res.append({"api": "chelaile", "name": "bus/line!lineDetail.action (旧)",
                    "expect": "12009", "verdict": "PASS" if ok else "CHANGED",
                    "detail": f"status={getattr(e, 'status', '?')} msg={getattr(e, 'message', '')}"})

    ns = add("bus/stop!nearPhysicalStns.action", "status=00 且 nearby 非空",
             lambda: c.near_stations(22.6293, 110.1512, YL),
             lambda v: (len(v) > 0, f"{len(v)} 条 nearStations"))
    if ns:
        sid = ns[0]["sId"]
        add("bus/stop!encryptedStnDetail.action", "解密成功且 lines 非空",
            lambda: c.station_detail(sid, YL),
            lambda v: (len(v.get("lines") or []) > 0, f"sId={sid} lines={len(v.get('lines') or [])}"))
    add("basesearch/client/clientSearch.action", "status=00 且 stations/pois 非空",
        lambda: c.search("十字街", YL),
        lambda v: (len(v.get("stations") or []) + len(v.get("pois") or []) > 0,
                   f"lines={len(v.get('lines') or [])} stations={len(v.get('stations') or [])} "
                   f"pois={len(v.get('pois') or [])}"))
    add("bus/line!depTimeTable.action", "status=00 且有 timetable",
        lambda: c.timetable("775200849296", YL),
        lambda v: (len(v.get("timetable") or []) > 0, f"timetable={len(v.get('timetable') or [])}"))
    add("notice/list.action", "status=00（内容可为空）",
        lambda: c.notices(YL, 2),
        lambda v: (True, f"{len(v)} 条公告"))
    return res


def check_mygolbs(t: Transport) -> list:
    c = MGClient(t)
    res = []

    def run(name, expect, fn, judge):
        val = fn()
        if isinstance(val, dict) and val.get("error"):
            res.append({"api": "mygolbs", "name": name, "expect": expect, "verdict": "FAIL",
                        "detail": f"class={val.get('class')} status={val.get('status')} "
                                  f"msg={val.get('msg')}"})
            return None
        passed, detail = judge(val)
        res.append({"api": "mygolbs", "name": name, "expect": expect,
                    "verdict": "PASS" if passed else "FAIL", "detail": detail})
        return val

    run("101 城市表", "status=1 且城市数~579",
        lambda: c.post(c._cmd("101")),
        lambda v: (len(v.get("data") or []) > 500, f"{len(v.get('data') or [])} 城"))
    run("119 玉林市目录", "status=1 且 buslines 非空",
        lambda: c.post(c._cmd("119", CITYNAME=YL_CITY)),
        lambda v: (len(v.get("buslines") or []) > 0, f"{len(v.get('buslines') or [])} 条方向记录"))
    run("103 玉林市 9路 方向1", "status=1 且站序非空",
        lambda: c.post(c._cmd("103", CITYNAME=YL_CITY, LINENAME="9路", DIRECTION="1")),
        lambda v: (len(v.get("data") or []) > 0, f"{len(v.get('data') or [])} 站"))
    run("104 玉林市 6路夜班 方向1 站序3", "status=1 且 ETA 结构在",
        lambda: c.post(c._cmd("104", CITYNAME=YL_CITY, LINENAME="6路夜班", DIRECTION="1",
                              STATIONORDER="3")),
        lambda v: ("list" in v or "data" in v,
                   f"hasReal={v.get('hasReal')} tips={v.get('busToStationTips')}"))
    run("102 玉林市 十字街", "status=1 且 busstations 非空",
        lambda: c.post(c._cmd("102", CITYNAME=YL_CITY, KEYWORD="十字街")),
        lambda v: (len(v.get("busstations") or []) > 0, f"{len(v.get('busstations') or [])} 站"))
    return res


def run_all(only=None, drift_check=True) -> dict:
    t = Transport(min_interval=0.6, timeout=10, retries=2)
    out = {"time": time.strftime("%Y-%m-%d %H:%M:%S %z"), "checks": []}
    if only in (None, "chelaile"):
        out["checks"] += check_chelaile(t)
    if only in (None, "mygolbs"):
        out["checks"] += check_mygolbs(t)
    if drift_check:
        d1, d2 = drift.check_chelaile(t), drift.check_mygolbs(t)
        for name, d in (("chelaile JS 漂移", d1), ("mygolbs JS 漂移", d2)):
            verdict = "PASS" if d["ok"] else "DRIFT"
            out["checks"].append({"api": "drift", "name": name, "expect": "与 2026-12-24 基线一致",
                                  "verdict": verdict,
                                  "detail": "; ".join(d["changes"]) or
                                            f"script={d.get('script') or d.get('js_version')}"})
    fails = [c for c in out["checks"] if c["verdict"] in ("FAIL", "CHANGED")]
    drifts = [c for c in out["checks"] if c["verdict"] == "DRIFT"]
    out["summary"] = {"pass": sum(1 for c in out["checks"] if c["verdict"] == "PASS"),
                      "fail": len(fails), "drift": len(drifts)}
    out["exit_code"] = 1 if fails else (2 if drifts else 0)
    return out


def main(argv):
    only = None
    if "--only" in argv:
        only = argv[argv.index("--only") + 1]
    res = run_all(only=only, drift_check="--no-drift" not in argv)
    if "--json" in argv:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        for c in res["checks"]:
            print(f"[{c['verdict']:5}] {c['api']:8} {c['name']:<44} {c['detail']}")
        print(f"汇总: {res['summary']}  exit={res['exit_code']}")
    return res["exit_code"]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
