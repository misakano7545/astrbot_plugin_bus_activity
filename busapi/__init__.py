"""公交 API 稳定性小工具包：车来了 H5 + 掌上公交 H5（2026-12-24 实测基线）。

模块：
  common.py    统一传输层（超时 / 重试退避 / 限速 / 错误归类）与 TTL 缓存
  chelaile.py  车来了 H5 客户端（签名、AES-256-ECB 解密、新旧接口）
  mygolbs.py   掌上公交 H5 客户端（Origin 头、status 判定、错误归类）
  drift.py     客户端 JS 漂移探测（盐值/密钥/版本号/CMD 集合变了就告警）
  selfcheck.py 一键自检 CLI

仅用于个人低频查询，请勿高频打上游。
"""

__all__ = ["common", "chelaile", "mygolbs", "drift"]
