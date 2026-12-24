"""客户端 JS 漂移探测：上游改版时先于接口失效告警。

思路：两份 H5 站点的 JS 都是公开可下的。把 2026-12-24 的基线（脚本名 / sha256 /
盐值 / 密钥 / 版本号 / CMD 集合）记下来，之后定时拉一遍对比，任何一项变了就告警，
提醒去重新读 JS 或更新 VERSION/SALT/KEY，而不是等用户反馈「查不到车」。

也可单跑：python -m busapi.drift
"""
from __future__ import annotations

import hashlib
import json
import re

from .common import Transport

CHELAILE_H5 = "https://web.chelaile.net.cn/customer_ch5/"
CHELAILE_JS_BASE = "https://web.chelaile.net.cn/customer_ch5/"
MYGOLBS_INDEX = "https://h5.mygolbs.com/index.html"
MYGOLBS_JS_BASE = "https://h5.mygolbs.com/js/"
UA = "Mozilla/5.0 (Linux; Android 13) Mobile MicroMessenger/8.0"

BASELINE = {
    "date": "2026-12-24",
    "chelaile": {
        "script": "scripts-44d6163d80.js",
        "sha256": "e0cd63e535e07e48965472d539002da7192154976580c33ed48f824454b3e331",
        "salt": "qwihrnbtmj",
        "key": "422556651C7F7B2B5C266EED06068230",
        "version": "9.1.2",
    },
    "mygolbs": {
        "js_version": "1.2.3",
        "sha256": "391e82c5caa1d4cc3ac25b63e0b94367e2fe1241011b75f4013c375028f35ccc",
        "cmds": ["101", "102", "103", "104", "105", "106", "110", "111", "112", "113", "114",
                 "115", "116", "117", "118", "119", "120", "203", "204", "205", "207", "209"],
    },
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def check_chelaile(t: Transport | None = None, baseline=None) -> dict:
    """拉当前 H5 主脚本，比对脚本名、sha256、盐值、密钥、版本号。"""
    t = t or Transport(min_interval=0.6)
    base = baseline or BASELINE["chelaile"]
    out = {"ok": True, "changes": []}
    try:
        _, html = t.request(CHELAILE_H5, headers={"User-Agent": UA})
        m = re.search(r"src=scripts/(scripts-[0-9a-f]+\.js)", html)
        if not m:
            out.update(ok=False, changes=["index 页找不到 scripts-*.js"])
            return out
        script = m.group(1)
        _, js = t.request(CHELAILE_JS_BASE + "scripts/" + script, headers={"User-Agent": UA})
    except Exception as e:  # 网络失败不抛，标注即可
        out.update(ok=False, changes=[f"拉取失败: {e!r}"])
        return out
    out["script"] = script
    out["sha256"] = _sha(js)
    if script != base["script"]:
        out["changes"].append(f"脚本变了: {base['script']} → {script}")
    if out["sha256"] != base["sha256"]:
        out["changes"].append("脚本内容 sha256 变了")
    for name, needle in (("salt", base["salt"]), ("key", base["key"])):
        present = needle in js
        out[f"{name}_ok"] = present
        if not present:
            out["changes"].append(f"{name} 不再出现，签名/解密可能已改")
    mv = re.search(r'version\s*[:=]\s*["\']([0-9]+\.[0-9]+\.[0-9]+)["\']', js)
    out["version"] = mv.group(1) if mv else None
    if mv and mv.group(1) != base["version"]:
        out["changes"].append(f"版本号变了: {base['version']} → {mv.group(1)}")
    out["ok"] = not out["changes"]
    return out


def check_mygolbs(t: Transport | None = None, baseline=None) -> dict:
    """拉 mybus.js，比对 version 参数、sha256、CMD 集合（多了/少了都报）。"""
    t = t or Transport(min_interval=0.6)
    base = baseline or BASELINE["mygolbs"]
    out = {"ok": True, "changes": []}
    try:
        _, html = t.request(MYGOLBS_INDEX, headers={"User-Agent": UA})
        m = re.search(r"mybus\.js\?version=([0-9.]+)", html) or re.search(r"mybus\.js\?version=([0-9.]+)", html)
        ver = m.group(1) if m else None
        url = f"{MYGOLBS_JS_BASE}mybus.js?version={ver or base['js_version']}"
        _, js = t.request(url, headers={"User-Agent": UA})
    except Exception as e:
        out.update(ok=False, changes=[f"拉取失败: {e!r}"])
        return out
    out["js_version"] = ver
    out["sha256"] = _sha(js)
    if ver and ver != base["js_version"]:
        out["changes"].append(f"mybus.js version 变了: {base['js_version']} → {ver}")
    if out["sha256"] != base["sha256"]:
        out["changes"].append("mybus.js 内容 sha256 变了")
    cmds = sorted(set(re.findall(r'CMD"?\s*:\s*"(\d+)"', js)))
    out["cmds"] = cmds
    added = [c for c in cmds if c not in base["cmds"]]
    removed = [c for c in base["cmds"] if c not in cmds]
    if added:
        out["changes"].append(f"新 CMD: {added}")
    if removed:
        out["changes"].append(f"CMD 消失: {removed}")
    out["ok"] = not out["changes"]
    return out


if __name__ == "__main__":
    print(json.dumps({"chelaile": check_chelaile(), "mygolbs": check_mygolbs()},
                     ensure_ascii=False, indent=1))
