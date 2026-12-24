# busapi 工具包（车来了 H5 + 掌上公交 H5）

2026-12-24 实测基线的 Python 参考实现：签名/AES 封装、重试退避、限速、TTL 缓存、错误归类、
JS 漂移探测、一键自检。零第三方依赖（仅 AES 需要 `cryptography`，系统已装），Python ≥3.8。

## 文件

```
busapi/
  common.py   BusApiError / TransportError / UpstreamError / SchemaError
              Transport（超时、重试退避、全局限速、统计）  TTLCache
  chelaile.py 车来了：sign() / decrypt() / unwrap() / Client / 兼容旧函数名
  mygolbs.py  掌上公交：Client / classify() / 模块级兼容函数
  drift.py    JS 漂移探测：对比 2026-12-24 基线（script、sha256、盐、密钥、版本、CMD 集合）
  selfcheck.py 一键自检（17 项）：python3 -m busapi.selfcheck [--json] [--only chelaile|mygolbs] [--no-drift]
tests/
  test_offline.py  18 个离线单测（不联网）：python3 -m unittest discover -s busapi/tests -v
```

## 用法

```python
from busapi import chelaile, mygolbs

cl = chelaile.Client(city_id="440")                 # 玉林
cl.city_lines()                                     # 目录（缓存 1h）
cl.line_detail("775200849296")                      # encryptedLineDetail，自动签名+解密（缓存 15s）
cl.live("775200849296")                             # 整理后的实时（车牌/站序/到站分钟）
cl.stations("440", "775200849296")                  # lineRoute 站表
cl.near_lines(22.6293, 110.1512)                   # 附近站 + 各线到站
cl.station_detail("440-212")                        # 站详情
cl.search("十字街"); cl.timetable("775200849296"); cl.notices()

mg = mygolbs.Client()                               # 默认 Transport 已关 500 重试、限速 0.6s
mg.city_names()                                     # 101
mg.catalog("玉林市")                                 # 119
mg.stations("玉林市", "9路", "1")                    # 103
mg.live("玉林市", "6路夜班", "1", 3)                 # 104，返回 dict（同 astrbot 习惯，error=True 时带 class/status/msg）
mg.stops("玉林市", "十字街")                         # 102
mg.route_vehicles("玉林市", "9路", "1", "9")        # 207
mg.transfer("玉林市", "十字街（盛世百汇）", "玉林火车站")  # 118
```

兼容 astrbot 插件现有函数名（`chelaile.lines/hours/stations/live`、`mygolbs.catalog/stops/stations/live/...`），
替换 `import` 后行为不变，但错误不再靠抛 `RuntimeError` 碰运气。

## 行为约定（实测依据见两份 API 文档）

| 场景 | 行为 |
|---|---|
| 车来了 `status=12009` / `0002` | 不重试，抛 `UpstreamError(status)`，`.handler` 指出接口 |
| 车来了 body 空 / 非 `**YGKJ` | `SchemaError`（典型=缺 `s`） |
| 车来了 `state=-1` | 正常返回（可能 src 错，调用方 decides） |
| 掌上公交 缺 Origin → 47 字节占位串 | `class="origin"`, `error=True` |
| 掌上公交 HTTP 500 | 不重试，`class="http500"`, `status=500` |
| 掌上公交 `status=-1/-2` | `class="not_found"/"business"`，缓存 30s（避免反复打） |
| 网络超时/URLError | 退避重试 2 次；耗尽 `class="transport"`，不缓存 |
| 掌上公交 `runState=1` / `hasReal=0` / `非运营时间` | 正常返回，调用方按字段解释 |

限速：`Transport(min_interval=0.6)` 进程内全局锁，多线程共享；自检一轮 ~20 请求耗时 ~11s。
自检请别把间隔调到 0.5 以下，更别并发。

## 自检与漂移

```console
$ python3 -m busapi.selfcheck
[PASS ] bus/cityLineList                                  48 条方向记录
...
[PASS ] chelaile JS 漂移                                   script=scripts-44d6163d80.js
[PASS ] mygolbs JS 漂移                                    script=1.2.3
汇总: {'pass': 17, 'fail': 0, 'drift': 0}  exit=0
```

退出码 0 全过 / 1 核心接口失败 / 2 仅漂移。`--json` 输出给监控（字段 `time, checks[], summary, exit_code`）。
建议每天 1–2 次（例如 09:00、21:00 各一次），**不要**分钟级轮询。

漂移基线（`drift.py: BASELINE`）：
- 车来了 `scripts-44d6163d80.js`（sha256 `e0cd63e5…`）、salt `qwihrnbtmj`、key `422556651C7F7B2B5C266EED06068230`、version `9.1.2`
- 掌上公交 `mybus.js?version=1.2.3`（sha256 `391e82c5…`）、22 个 CMD 集合

出现 `DRIFT` 时：按 API 文档 §「怎么保持更新」重读 JS，改 `VERSION/SALT/KEY` 或 `BASELINE`，再跑单测 + 自检。

## 测试

```console
$ python3 -m unittest discover -s busapi/tests -v
Ran 18 tests in 0.02s
OK
```
覆盖：签名固定向量、AES 往返/坏填充、`unwrap` 空 body、签名参数注入、20s 缓存、`12009` 抛出、
掌上公交占位串/500 不重试/错误短 TTL/`STATIONORDER` 透传/Origin 头、Transport 重试次数与耗尽行为。

## 与根目录 chelaile.py / mygolbs.py 的关系

本包是**独立的参考实现 + 自检工具**，尚未替换插件根目录的 `chelaile.py` / `mygolbs.py` ——
那两份带着 `query.py` 需要的输出形状，且 `selftest.py` 有桩直接改 `mygolbs.post` /
`mygolbs.cached` / `mygolbs.cache` 的内部结构，整包替换会破测试。迁移路径见 `docs/API可用性核查与更新-2026-12-24.md` §8.2。

## roadmap

- [ ] 车来了 `encryptedTsfRealInfos`（`lineStn/limit/reqSrc/sign`）语义逆清后接入
- [ ] 掌上公交 `117`（站牌）、`209` 语义逆清；`112` 新参数（若能找到）
- [ ] Go 侧（yulin-bus-activity）对接本包返回结构：`Client` 的 `live()` 输出加 `state/desc`
- [ ] 真正线上 CI 定时跑 selfcheck（GitHub Actions，每天一次，失败开 issue）
- [ ] 真机抓包交叉验证（mitmproxy + 官方 APK，本环境不可行，见报告）
