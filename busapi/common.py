"""统一传输层：限速、超时、重试退避、错误归类、TTL 缓存。

两个上游都是 HTTP 200 里套业务状态，所以「网络层失败」和「业务层失败」必须分开：
  TransportError  网络不通 / 超时 / 429 / 5xx（自动重试后仍失败）
  UpstreamError   上游明确回了业务失败（不该重试，重试也没用）
  SchemaError     响应结构和预期不符（多半是上游改版）
"""

from __future__ import annotations

import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


class BusApiError(Exception):
    """所有错误的基类。"""


class TransportError(BusApiError):
    """网络层失败：重试耗尽后抛出。retryable 恒为 True。"""

    def __init__(self, msg, detail="", attempts=0):
        super().__init__(msg)
        self.detail = detail
        self.attempts = attempts


class UpstreamError(BusApiError):
    """上游业务失败（如 status=0002、status=-1）。"""

    def __init__(self, status, message="", handler=""):
        super().__init__(f"upstream status={status} msg={message} handler={handler}")
        self.status = str(status)
        self.message = message
        self.handler = handler


class SchemaError(BusApiError):
    """响应结构不符（缺包装、空 body、JSON 坏了）。"""


def _is_transient_status(code):
    return code in (408, 425, 429, 500, 502, 503, 504) or code >= 500


class Transport:
    """带限速 + 重试退避的 urllib 传输层。线程安全，可多线程共用。"""

    def __init__(self, min_interval=0.6, timeout=10.0, retries=2,
                 backoff=0.8, max_backoff=8.0, jitter=0.25):
        self.min_interval = min_interval
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.max_backoff = max_backoff
        self.jitter = jitter
        self._lock = threading.Lock()
        self._last = 0.0
        self.stats = {"requests": 0, "retries": 0, "errors": 0}

    def _wait_turn(self):
        with self._lock:
            now = time.monotonic()
            wait = self._last + self.min_interval - now
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    def request(self, url, params=None, data=None, headers=None, method=None, retry_5xx=True):
        """返回 (http_status, body_text)。4xx 不重试，原样返回给上层判断。

        retry_5xx=False：掌上公交拿 HTTP 500 当「线路不存在」用，别把它当抖动去重试。
        """
        if params:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        method = method or ("POST" if data is not None else "GET")
        last_err, last_http = None, None
        for attempt in range(self.retries + 1):
            self._wait_turn()
            self.stats["requests"] += 1
            req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return r.status, r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                body = ""
                try:
                    body = e.read().decode("utf-8", "replace")
                except Exception:
                    pass
                if not _is_transient_status(e.code) or (e.code == 500 and not retry_5xx):
                    return e.code, body
                last_err, last_http = f"HTTP {e.code}", (e.code, body)
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = repr(e)
            if attempt < self.retries:
                self.stats["retries"] += 1
                delay = min(self.max_backoff, self.backoff * (2 ** attempt))
                time.sleep(delay + random.uniform(0, self.jitter))
        if last_http is not None:
            # 重试耗尽但上游确实回了 HTTP 状态码：交回上层按业务错处理
            return last_http
        self.stats["errors"] += 1
        raise TransportError("上游这会儿连不上，稍后再试", detail=last_err, attempts=self.retries + 1)


class TTLCache:
    """极简 TTL 缓存：过期键顺手清，超过上限整体淘汰。线程安全。"""

    def __init__(self, max_size=2048, default_ttl=3600):
        self.max_size = max_size
        self.default_ttl = default_ttl
        self._d = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            hit = self._d.get(key)
            if not hit or time.time() - hit[0] >= hit[2]:
                return None
            return hit[1]

    def put(self, key, value, ttl=None):
        ttl = self.default_ttl if ttl is None else ttl
        with self._lock:
            if len(self._d) >= self.max_size:
                now = time.time()
                for k in [k for k, (t, _, e) in list(self._d.items()) if now - t >= e]:
                    self._d.pop(k, None)
                if len(self._d) >= self.max_size:
                    self._d.clear()
            self._d[key] = (time.time(), value, ttl)

    def clear(self):
        with self._lock:
            self._d.clear()
