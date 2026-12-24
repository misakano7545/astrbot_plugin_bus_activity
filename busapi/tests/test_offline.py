"""离线单测：固定向量 + 假传输层。不碰真实上游。

跑法：python3 -m unittest discover -s busapi/tests -v
"""
import base64
import json
import os
import sys
import unittest
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from busapi import chelaile, mygolbs  # noqa: E402
from busapi.common import Transport, TransportError, TTLCache, UpstreamError  # noqa: E402


def _aes_encrypt(obj):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    raw = json.dumps(obj, ensure_ascii=False).encode()
    pad = 16 - len(raw) % 16
    raw += bytes([pad]) * pad
    enc = Cipher(algorithms.AES(chelaile.KEY), modes.ECB()).encryptor()
    return base64.b64encode(enc.update(raw) + enc.finalize()).decode()


class FakeTransport:
    """按顺序吐预设响应；记录每次调用。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, url, params=None, data=None, headers=None, method=None, retry_5xx=True):
        self.calls.append({"url": url, "params": params, "data": data, "headers": headers})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def wrap(data, status="00", errmsg=""):
    body = {"jsonr": {"status": status, "errmsg": errmsg, "data": data}}
    return 200, "**YGKJ" + json.dumps(body, ensure_ascii=False) + "YGKJ##"


class ChelaileCryptoTest(unittest.TestCase):
    def test_sign_vector(self):
        # 2026-12-24 从 H5 bundle 实测的固定向量
        self.assertEqual(chelaile.sign({"lineId": "775200849296"}),
                         "3f2031d13050245b1d39d5e90a824eca")

    def test_sign_order_matters(self):
        a = chelaile.sign({"a": "1", "b": "2"})
        b = chelaile.sign({"b": "2", "a": "1"})
        self.assertNotEqual(a, b)

    def test_decrypt_roundtrip(self):
        payload = {"line": {"state": 0, "lineId": "775200849296"}, "buses": []}
        self.assertEqual(chelaile.decrypt(_aes_encrypt(payload)), payload)

    def test_decrypt_bad_padding(self):
        blob = base64.b64encode(b"x" * 16).decode()
        with self.assertRaises(chelaile.SchemaError):
            chelaile.decrypt(blob)

    def test_unwrap(self):
        self.assertEqual(chelaile.unwrap(wrap({"a": 1})[1]), {"a": 1})
        with self.assertRaises(UpstreamError) as cm:
            chelaile.unwrap(wrap({}, status="0002", errmsg="参数错误")[1])
        self.assertEqual(cm.exception.status, "0002")
        with self.assertRaises(chelaile.SchemaError):
            chelaile.unwrap("")
        with self.assertRaises(chelaile.SchemaError):
            chelaile.unwrap("<html>oops</html>")


class ChelaileClientTest(unittest.TestCase):
    def test_call_adds_sign_and_decrypts(self):
        inner = {"line": {"state": -3, "desc": "末班已过", "endSn": "汽车总站"}, "stations": [],
                 "buses": []}
        ft = FakeTransport([wrap({"encryptResult": _aes_encrypt(inner)})])
        c = chelaile.Client(ft, TTLCache(), city_id="440")
        d = c.line_detail("775200849296")
        self.assertEqual(d, inner)
        p = ft.calls[0]["params"]
        self.assertEqual(p["cryptoSign"], chelaile.sign({"lineId": "775200849296"}))
        self.assertEqual((p["s"], p["v"], p["cityId"], p["src"]), ("h5", "9.1.2", "440", "app"))
        self.assertEqual(ft.calls[0]["headers"]["Referer"], chelaile.REFERER)

    def test_live_caches(self):
        ft = FakeTransport([wrap({"encryptResult": _aes_encrypt({"line": {"state": 0}, "stations": [],
                                                                 "buses": [{"order": 1, "lat": 1.0,
                                                                            "lng": 2.0,
                                                                            "licence": "桂K1"}]})})])
        c = chelaile.Client(ft, TTLCache(), city_id="440")
        a = c.live("775200849296")
        b = c.live("775200849296")
        self.assertEqual(len(ft.calls), 1)       # 第二次命中 20s 缓存
        self.assertEqual(a, b)
        self.assertEqual(a["buses"][0][0], "桂K1")

    def test_deprecated_status_surfaces(self):
        ft = FakeTransport([wrap({}, status="12009", errmsg="该版本已不提供服务")])
        c = chelaile.Client(ft, TTLCache(), city_id="440")
        with self.assertRaises(UpstreamError) as cm:
            c.line_route("775200849296")
        self.assertEqual(cm.exception.status, "12009")
        self.assertEqual(cm.exception.handler, "bus/line!lineRoute.action")


class MygolbsTest(unittest.TestCase):
    def _c(self, responses):
        return mygolbs.Client(FakeTransport(responses), TTLCache())

    def test_ok(self):
        r = self._c([(200, json.dumps({"status": 1, "data": [{"cityname": "玉林市"}]}))]).post({"CMD": "101"})
        self.assertFalse(r["error"])
        self.assertEqual(r["class"], "ok")
        self.assertEqual(r["data"][0]["cityname"], "玉林市")

    def test_origin_placeholder(self):
        r = self._c([(200, "0vx0czK73ykwCHaLBTiKh0iCXQINzRvSZw4+b/H8FgE52U=")]).post({"CMD": "104"})
        self.assertTrue(r["error"])
        self.assertEqual(r["class"], "origin")

    def test_http_500_bad_linename(self):
        r = self._c([(500, "<html>500</html>")]).post({"CMD": "104", "LINENAME": "不存在"})
        self.assertEqual(r["class"], "http500")
        self.assertEqual(r["status"], 500)

    def test_business_not_found(self):
        r = self._c([(200, json.dumps({"status": -1, "msg": "暂无数据信息！"}))]).post({"CMD": "103"})
        self.assertEqual(r["class"], "not_found")
        self.assertTrue(r["error"])

    def test_stationorder_sent_and_cache(self):
        ok = (200, json.dumps({"status": 1, "data": [1], "list": [], "hasReal": 1, "tips": "非运营时间"}))
        c = self._c([ok])
        a = c.live("玉林市", "6路夜班", "1", 3)
        b = c.live("玉林市", "6路夜班", "1", 3)
        self.assertFalse(a["error"])
        self.assertEqual(len(c.t.calls), 1)
        self.assertIn(b"STATIONORDER=3", c.t.calls[0]["data"])
        self.assertIn(b"CMD=104", c.t.calls[0]["data"])
        self.assertEqual(c.t.calls[0]["headers"]["Origin"], "https://h5.mygolbs.com")

    def test_transport_error_not_cached(self):
        c = self._c([TransportError("boom", detail="x"),
                     (200, json.dumps({"status": 1, "data": [{"cityname": "玉林市"}]}))])
        r1 = c.city_names()
        self.assertEqual(r1, [])                   # 101 的 build 把异常吞成 []
        # 直接看 post 的归类
        c2 = self._c([TransportError("boom", detail="x")])
        r2 = c2.post({"CMD": "101"})
        self.assertEqual(r2["class"], "transport")
        self.assertTrue(r2["error"])

    def test_business_error_short_ttl(self):
        c = self._c([(200, json.dumps({"status": -1, "msg": "当前城市暂无法提供公交查询"})),
                     (200, json.dumps({"status": 1, "buslines": [{"lineName": "9路"}]}))])
        first = c.lines("玉林市", "9")
        self.assertTrue(first["error"])
        second = c.lines("玉林市", "9")             # 30s 内仍命中缓存（错误短 TTL）
        self.assertTrue(second["error"])
        self.assertEqual(len(c.t.calls), 1)


class TransportRetryTest(unittest.TestCase):
    def test_retry_then_success(self):
        import busapi.common as common

        calls = {"n": 0}

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"ok"

        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            if calls["n"] < 3:
                raise urllib.error.URLError("timeout")
            return Resp()

        orig = common.urllib.request.urlopen
        common.urllib.request.urlopen = fake_urlopen
        try:
            t = Transport(min_interval=0, retries=2, backoff=0, jitter=0)
            self.assertEqual(t.request("http://example.invalid/"), (200, "ok"))
            self.assertEqual(calls["n"], 3)
            self.assertEqual(t.stats["retries"], 2)
        finally:
            common.urllib.request.urlopen = orig

    def test_give_up_after_retries(self):
        import busapi.common as common

        def fake_urlopen(req, timeout=None):
            raise urllib.error.URLError("down")

        orig = common.urllib.request.urlopen
        common.urllib.request.urlopen = fake_urlopen
        try:
            t = Transport(min_interval=0, retries=2, backoff=0, jitter=0)
            with self.assertRaises(TransportError) as cm:
                t.request("http://example.invalid/", retry_5xx=False)
            self.assertEqual(cm.exception.attempts, 3)
        finally:
            common.urllib.request.urlopen = orig

    def test_http500_not_retried_when_disabled(self):
        import busapi.common as common

        calls = {"n": 0}

        class Err(urllib.error.HTTPError):
            def __init__(self):
                super().__init__("http://x", 500, "err", {}, None)

            def read(self):
                return b"<html>500</html>"

        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            raise Err()

        orig = common.urllib.request.urlopen
        common.urllib.request.urlopen = fake_urlopen
        try:
            t = Transport(min_interval=0, retries=2, backoff=0, jitter=0)
            code, body = t.request("http://example.invalid/", retry_5xx=False)
            self.assertEqual(code, 500)
            self.assertEqual(calls["n"], 1)
            code2, _ = t.request("http://example.invalid/", retry_5xx=True)
            self.assertEqual(code2, 500)
            self.assertEqual(calls["n"], 4)       # 重试 2 次 + 原本 1 次
        finally:
            common.urllib.request.urlopen = orig


if __name__ == "__main__":
    unittest.main()
