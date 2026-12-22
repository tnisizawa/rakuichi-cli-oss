# rakuichi_cli のオフラインテスト（API は叩かない）
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rakuichi_cli as rc  # noqa: E402


class argparse_ns:
    def __init__(self, d):
        self.__dict__.update(d)


def _args(**kw):
    """build_search_params が読む属性を全部持つダミー args。"""
    defaults = dict(
        terms=[], keyword=None, jan=None, jan_strict=False, shop_code=None,
        item_code=None, genre_id=None, min_price=None, max_price=None,
        stock="instock", field=None, carrier=None, image_only=False,
        or_flag=False, ng_keyword=None, purchase_type=None,
        ship_overseas=None, point_rate=None, postage_free=False,
        credit_card=False, gift=False, has_review=False, has_movie=False,
        pamphlet=False, appoint_delivery_date=False,
        min_affiliate_rate=None, max_affiliate_rate=None,
        hits=30, page=1, all=False, max_pages=5, sort=None,
        elements=None, format_version=2, genre_information=False,
        attributes=False, affiliate_id=None, raw=False,
        api_version="20260701", key=None, timeout=15, cooldown=1.5,
        age=None, sex=None, period=None, env=None, probe=True,
        retries=2, rotate_keys=False, origin=None, quiet=False, verbose=False, output_format="text",
    )
    defaults.update(kw)
    return argparse_ns(defaults)


class TestUrlToItemCode(unittest.TestCase):
    def test_item_url(self):
        self.assertEqual(
            rc.url_to_itemcode("https://item.rakuten.co.jp/mishop/abc-123/"),
            "mishop:abc-123")
        self.assertEqual(
            rc.url_to_itemcode("https://item.rakuten.co.jp/mishop/abc-123/?s-id=xx"),
            "mishop:abc-123")

    def test_shop_colon_code(self):
        self.assertEqual(rc.url_to_itemcode("mishop:abc-123"), "mishop:abc-123")

    def test_not_itemcode(self):
        self.assertIsNone(rc.url_to_itemcode("福袋"))
        self.assertIsNone(rc.url_to_itemcode("https://www.rakuten.co.jp/mishop/"))


class TestLoadKeys(unittest.TestCase):
    def test_pairs_sorted(self):
        env = {"RAKUTEN_APPLICATION_ID_2": "id2", "RAKUTEN_ACCESS_KEY_2": "k2",
               "RAKUTEN_APPLICATION_ID_1": "id1", "RAKUTEN_ACCESS_KEY_1": "k1",
               "RAKUTEN_ACCESS_KEY_9": "k9"}  # ID 無しの孤児は拾わない
        keys = rc.load_keys(env)
        self.assertEqual([k["n"] for k in keys], ["1", "2"])
        self.assertEqual(keys[0]["app_id"], "id1")

    def test_single_key_fallback(self):
        env = {"RAKUTEN_APPLICATION_ID": "a", "RAKUTEN_ACCESS_KEY": "b"}
        keys = rc.load_keys(env)
        self.assertEqual(len(keys), 1)

    def test_load_env_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False,
                                         encoding="utf-8") as f:
            f.write("# comment\nRAKUTEN_APPLICATION_ID_1=x\n\nBAD LINE\n")
            path = f.name
        try:
            env = rc.load_env(path)
        finally:
            os.unlink(path)
        self.assertEqual(env, {"RAKUTEN_APPLICATION_ID_1": "x"})


class TestMask(unittest.TestCase):
    def test_mask(self):
        self.assertEqual(rc.mask("123456789"), "1234…6789")
        self.assertEqual(rc.mask("12345"), "1234…")
        self.assertEqual(rc.mask("1234"), "…(len=4)")


class TestInterpret(unittest.TestCase):
    def test_ok(self):
        body = json.dumps({"Items": []}).encode()
        self.assertTrue(rc.interpret(200, {}, body)["ok"])

    def test_body_auth_error(self):
        body = json.dumps({"error": "wrong_parameter",
                           "error_description": "invalid applicationId"}).encode()
        v = rc.interpret(200, {}, body)
        self.assertFalse(v["ok"])
        self.assertEqual(v["reason"], "auth")

    def test_body_format_error(self):
        body = json.dumps({"error": "wrong_parameter",
                           "error_description": "specify keyword"}).encode()
        v = rc.interpret(200, {}, body)
        self.assertEqual(v["reason"], "format")

    def test_429(self):
        body = b'{"statusCode":429,"message":"Rate limit is exceeded. Try again in 1 seconds."}'
        v = rc.interpret(429, {}, body)
        self.assertEqual(v["reason"], "rate_limited")
        self.assertEqual(v["retry_after"], 1)

    def test_retry_after_header(self):
        v = rc.interpret(429, {"Retry-After": "5"}, b"{}")
        self.assertEqual(v["retry_after"], 5)

    def test_403(self):
        self.assertEqual(rc.interpret(403, {}, b"{}")["reason"], "auth")

    def test_500(self):
        self.assertEqual(rc.interpret(503, {}, b"")["reason"], "upstream")

    def test_non_json(self):
        self.assertEqual(rc.interpret(200, {}, b"<html>")["reason"], "upstream")


class TestBuildSearchParams(unittest.TestCase):
    def test_requires_selector(self):
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args())

    def test_keyword_from_terms(self):
        p = rc.build_search_params(_args(terms=["福袋", "2026"]))
        self.assertEqual(p["keyword"], "福袋 2026")
        self.assertEqual(p["availability"], "1")

    def test_url_positional_to_itemcode(self):
        p = rc.build_search_params(
            _args(terms=["https://item.rakuten.co.jp/shopX/itemY/"]))
        self.assertEqual(p["itemCode"], "shopX:itemY")
        self.assertNotIn("keyword", p)

    def test_jan_validation(self):
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args(jan="123"))
        p = rc.build_search_params(_args(jan="4901234567890"))
        self.assertEqual(p["keyword"], "4901234567890")

    def test_jan_strict_requires_jan(self):
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args(keyword="x", jan_strict=True))

    def test_price_range(self):
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args(keyword="x", min_price=1000, max_price=500))
        p = rc.build_search_params(_args(keyword="x", min_price=100, max_price=500))
        self.assertEqual((p["minPrice"], p["maxPrice"]), ("100", "500"))

    def test_flags(self):
        p = rc.build_search_params(_args(
            keyword="x", image_only=True, or_flag=True, postage_free=True,
            credit_card=True, gift=True, has_review=True, has_movie=True,
            pamphlet=True, appoint_delivery_date=True, genre_information=True))
        for k in ("imageFlag", "orFlag", "postageFlag", "creditCardFlag",
                  "giftFlag", "hasReviewFlag", "hasMovieFlag", "pamphletFlag",
                  "appointDeliveryDateFlag", "genreInformationFlag"):
            self.assertEqual(p[k], "1", k)

    def test_point_rate(self):
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args(keyword="x", point_rate=1))
        p = rc.build_search_params(_args(keyword="x", point_rate=5))
        self.assertEqual((p["pointRateFlag"], p["pointRate"]), ("1", "5"))

    def test_ship_overseas(self):
        p = rc.build_search_params(_args(keyword="x", ship_overseas="ALL"))
        self.assertEqual((p["shipOverseasFlag"], p["shipOverseasArea"]), ("1", "ALL"))
        p = rc.build_search_params(_args(keyword="x", ship_overseas="na"))
        self.assertEqual(p["shipOverseasArea"], "na")
        # 日本語など地域コードでない値は位置引数の誤吸収を防ぐため弾く
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args(keyword="x", ship_overseas="福袋"))

    def test_sort_alias_and_raw(self):
        self.assertEqual(
            rc.build_search_params(_args(keyword="x", sort="price-desc"))["sort"],
            "-itemPrice")
        self.assertEqual(
            rc.build_search_params(_args(keyword="x", sort="+itemPrice"))["sort"],
            "+itemPrice")

    def test_attributes_requires_genre(self):
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args(keyword="x", attributes=True))
        p = rc.build_search_params(_args(genre_id=100316, attributes=True))
        self.assertEqual(p["attributeFlag"], "1")

    def test_hits_page_range(self):
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args(keyword="x", hits=31))
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args(keyword="x", page=0))

    def test_affiliate_rate(self):
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args(keyword="x", min_affiliate_rate=0.5))
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args(keyword="x", min_affiliate_rate=5,
                                         max_affiliate_rate=3))

    def test_price_range_bounds(self):
        for bad in (0, -100, 1_000_000_000):
            with self.assertRaises(rc.UsageError, msg=f"min_price={bad}"):
                rc.build_search_params(_args(keyword="x", min_price=bad))
        p = rc.build_search_params(_args(keyword="x", min_price=1,
                                         max_price=999_999_999))
        self.assertEqual((p["minPrice"], p["maxPrice"]), ("1", "999999999"))

    def test_max_pages_lower_bound(self):
        with self.assertRaises(rc.UsageError):
            rc.build_search_params(_args(keyword="x", all=True, max_pages=0))


class TestParser(unittest.TestCase):
    def test_commands_exist(self):
        p = rc.build_parser()
        for cmd in ("keys", "search", "lookup", "ranking", "genre", "raw"):
            a = p.parse_args([cmd] + (["x"] if cmd in ("lookup", "raw") else []))
            self.assertEqual(a.command, cmd)

    def test_parser_to_build_search_params_contract(self):
        """パーサ実体の出力が build_search_params の契約と一致することを固定。"""
        a = rc.build_parser().parse_args(
            ["search", "x", "--genre-id", "100316", "--min-price", "100"])
        p = rc.build_search_params(a)
        self.assertEqual(p["genreId"], "100316")
        self.assertEqual(p["minPrice"], "100")


def _keys(n=2):
    return [{"n": str(i), "app_id": f"id{i}", "access_key": f"k{i}",
             "last": 0, "bad": None} for i in range(1, n + 1)]


class _FakeHttp:
    """http_get の差し替え。script は (status, headers, body) のリスト。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, url, access_key, timeout, origin=None):
        self.calls.append(access_key)
        s, h, b = self.script.pop(0)
        return s, h, b


class TestCallApi(unittest.TestCase):
    def test_format_error_no_failover(self):
        """format（パラメータ不備）はキーに依存しないので即座に失敗。次キーを試さない。"""
        body = b'{"error":"wrong_parameter","error_description":"specify keyword"}'
        fake = _FakeHttp([(200, {}, body)])
        with mock.patch.object(rc, "http_get", fake):
            with self.assertRaises(rc.ApiError) as cm:
                rc.call_api("/x", {"keyword": ""}, _keys(2), _args(cooldown=0))
        self.assertEqual(cm.exception.reason, "format")
        self.assertEqual(len(fake.calls), 1)

    def test_auth_failover_to_next_key(self):
        fake = _FakeHttp([(403, {}, b'{"error":"invalid_application_id"}'),
                          (200, {}, b'{"Items":[]}')])
        keys = _keys(2)
        with mock.patch.object(rc, "http_get", fake):
            body, used = rc.call_api("/x", {}, keys, _args(cooldown=0, rotate_keys=True))
        self.assertEqual(body, {"Items": []})
        self.assertEqual(used["n"], "2")
        self.assertTrue(keys[0]["bad"])

    def test_all_keys_auth_bad_returns_auth_not_no_attempt(self):
        body = b'{"error":"invalid_application_id","error_description":"bad id"}'
        fake = _FakeHttp([(403, {}, body)])
        with mock.patch.object(rc, "http_get", fake):
            with self.assertRaises(rc.ApiError) as cm:
                rc.call_api("/x", {}, _keys(1), _args(cooldown=0))
        self.assertEqual(cm.exception.reason, "auth")
        self.assertNotEqual(cm.exception.message, "no attempt")

    def test_second_call_after_all_bad_is_auth(self):
        """1回目で全キー bad になったあとの2回目も auth として返る（no attempt に化けない）。"""
        body = b'{"error":"invalid_application_id","error_description":"bad id"}'
        keys = _keys(1)
        fake = _FakeHttp([(403, {}, body)])
        with mock.patch.object(rc, "http_get", fake):
            with self.assertRaises(rc.ApiError) as cm1:
                rc.call_api("/x", {}, keys, _args(cooldown=0))
            with self.assertRaises(rc.ApiError) as cm2:
                rc.call_api("/x", {}, keys, _args(cooldown=0))
        self.assertEqual(cm1.exception.reason, "auth")
        self.assertEqual(cm2.exception.reason, "auth")

    def test_negative_retries_is_usage_error(self):
        with self.assertRaises(rc.UsageError):
            rc.call_api("/x", {}, _keys(1), _args(cooldown=0, retries=-1))

    def test_round_robin_uses_least_recently_used_key(self):
        """連続呼出しで最後に使った時刻が古いキーから使う（#1 だけに偏らない）。"""
        keys = _keys(2)
        fake = _FakeHttp([(200, {}, b'{"Items":[]}')] * 2)
        with mock.patch.object(rc, "http_get", fake):
            rc.call_api("/x", {}, keys, _args(cooldown=0, rotate_keys=True))
            rc.call_api("/x", {}, keys, _args(cooldown=0, rotate_keys=True))
        self.assertEqual(fake.calls, ["k1", "k2"])

    def test_429_waits_retry_after_then_succeeds(self):
        fake = _FakeHttp([
            (429, {}, b'{"statusCode":429,"message":"Rate limit is exceeded. Try again in 7 seconds."}'),
            (200, {}, b'{"Items":[]}')])
        with mock.patch.object(rc, "http_get", fake), \
                mock.patch.object(rc.time, "sleep") as sleep_mock:
            body, _ = rc.call_api("/x", {}, _keys(1), _args(cooldown=0))
        self.assertEqual(body, {"Items": []})
        sleep_mock.assert_called_once_with(7)


class TestFmtItem(unittest.TestCase):
    def test_postage_flag(self):
        self.assertIn("送料込", rc._fmt_item({"postageFlag": 0}))
        self.assertIn("送料別", rc._fmt_item({"postageFlag": 1}))


class TestCmdKeys(unittest.TestCase):
    def test_probe_auth_hint_on_stderr(self):
        """probe が auth 失敗したとき .env 記法ヒントが stderr に出る。"""
        a = _args(env={"RAKUTEN_APPLICATION_ID_1": "x",
                       "RAKUTEN_ACCESS_KEY_1": "pk_x"},
                  api_version="20260701", cooldown=0)
        fake = _FakeHttp([(403, {}, b'{"error":"invalid_application_id"}')])
        err = io.StringIO()
        with mock.patch.object(rc, "http_get", fake), \
                contextlib.redirect_stderr(err):
            rc_ = rc.cmd_keys(a)
        self.assertEqual(rc_, 3)
        self.assertIn("hint:", err.getvalue())


class TestNormalizeApiPath(unittest.TestCase):
    def test_plain_path(self):
        self.assertEqual(rc._normalize_api_path("/ichibams/api/X/1"),
                         "/ichibams/api/X/1")

    def test_git_bash_mangled_path(self):
        mangled = "C:/Program Files/Git/ichibams/api/IchibaItem/Search/20260701"
        self.assertEqual(rc._normalize_api_path(mangled),
                         "/ichibams/api/IchibaItem/Search/20260701")


class TestCmdRankingGenre(unittest.TestCase):
    def test_ranking_text(self):
        body = {"title": "t", "lastBuildDate": "2026",
                "Items": [{"rank": 1, "itemPrice": 100, "shopName": "s",
                           "itemName": "n"}]}
        fake = _FakeHttp([(200, {}, json.dumps(body).encode())])
        with mock.patch.object(rc, "http_get", fake), \
                mock.patch.object(rc, "require_keys", return_value=_keys(1)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_ = rc.cmd_ranking(_args(cooldown=0))
        self.assertEqual(rc_, 0)
        self.assertIn("n", buf.getvalue())

    def test_genre_text(self):
        body = {"genre": {"genreId": 100316, "nameJa": "レディース"},
                "children": [{"genreId": 1, "nameJa": "子"}]}
        fake = _FakeHttp([(200, {}, json.dumps(body).encode())])
        with mock.patch.object(rc, "http_get", fake), \
                mock.patch.object(rc, "require_keys", return_value=_keys(1)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_ = rc.cmd_genre(_args(genre_id=0, cooldown=0))
        self.assertEqual(rc_, 0)
        self.assertIn("レディース", buf.getvalue())


class TestEmitItemsHeader(unittest.TestCase):
    def test_all_pages_range(self):
        """--all 複数ページ時は 開始ページ-最終ページ を表示する。"""
        bodies = [{"count": 100, "page": i, "pageCount": 5, "hits": 30,
                   "Items": []} for i in (1, 2, 3)]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc.emit_items([], {"n": "1"}, _args(), bodies, start_page=1)
        self.assertIn("page=1-3/5", buf.getvalue().splitlines()[0])

    def test_single_page(self):
        bodies = [{"count": 5, "page": 2, "pageCount": 5, "hits": 30,
                   "Items": []}]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc.emit_items([], {"n": "1"}, _args(), bodies, start_page=2)
        self.assertIn("page=2/5", buf.getvalue().splitlines()[0])

    def test_raw_all_pages_emits_all_bodies(self):
        bodies = [{"count": 90, "page": 1, "Items": []},
                  {"count": 90, "page": 2, "Items": []}]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc.emit_items([], {"n": "1"}, _args(raw=True), bodies)
        obj = json.loads(buf.getvalue())
        self.assertEqual(len(obj["pages"]), 2)


class TestLookup(unittest.TestCase):
    def test_fail_line_jsonl(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc._lookup_fail(_args(output_format="jsonl"), "x",
                            "no_hit", "no_hit", [])
        obj = json.loads(buf.getvalue())
        self.assertFalse(obj["ok"])
        self.assertEqual(obj["input"], "x")
        self.assertEqual(obj["error"], "no_hit")

    def test_fail_json_appends_to_results(self):
        results = []
        rc._lookup_fail(_args(output_format="json"), "x", "no_hit", "no_hit",
                        results)
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["ok"])

    def test_not_found_maps_to_no_hit(self):
        fake = _FakeHttp([(404, {}, b'{"error":"not_found"}')])
        with mock.patch.object(rc, "http_get", fake), \
                mock.patch.object(rc, "require_keys", return_value=_keys(1)):
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_ = rc.cmd_lookup(_args(targets=["a:b"], cooldown=0))
        self.assertEqual(rc_, 6)
        self.assertIn("no_hit", err_buf.getvalue())


class TestCmdSearch(unittest.TestCase):
    def _bodies(self, n, page_count=3):
        return [({"count": 90, "page": i, "pageCount": page_count, "hits": 30,
                  "Items": [{"itemName": f"item{i}"}]}, {"n": "1"})
                for i in range(1, n + 1)]

    def _run(self, side_effect, **kw):
        with mock.patch.object(rc, "require_keys", return_value=_keys(1)), \
                mock.patch.object(rc, "call_api", side_effect=side_effect) as m:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc.cmd_search(_args(keyword="x", **kw))
        return buf.getvalue(), m.call_count

    def test_all_fetches_until_page_count(self):
        out, calls = self._run(self._bodies(3), all=True, max_pages=5)
        self.assertEqual(calls, 3)
        self.assertIn("page=1-3/3", out.splitlines()[0])
        self.assertEqual(len(out.splitlines()) - 1, 3)

    def test_max_pages_caps(self):
        out, calls = self._run(self._bodies(2), all=True, max_pages=2)
        self.assertEqual(calls, 2)
        self.assertIn("page=1-2/3", out.splitlines()[0])

    def test_jan_strict_filters(self):
        bodies = [({"count": 2, "page": 1, "pageCount": 1, "hits": 30,
                    "Items": [{"itemName": "abc 4901234567890"},
                              {"itemName": "nojan"}]}, {"n": "1"})]
        out, _ = self._run(bodies, jan="4901234567890", jan_strict=True)
        self.assertIn("4901234567890", out)
        self.assertNotIn("nojan", out)

    def test_unwrap_v1_items(self):
        bodies = [({"count": 1, "page": 1, "pageCount": 1, "hits": 30,
                    "Items": [{"Item": {"itemName": "v1item",
                                        "itemPrice": 100}}]}, {"n": "1"})]
        out, _ = self._run(bodies, format_version=1)
        self.assertIn("v1item", out)


class TestInterpretNotFound(unittest.TestCase):
    def test_404(self):
        v = rc.interpret(404, {}, b'{"error":"not_found"}')
        self.assertEqual(v["reason"], "not_found")

    def test_body_not_found_200(self):
        v = rc.interpret(200, {}, b'{"error":"not_found","error_description":"x"}')
        self.assertEqual(v["reason"], "not_found")


if __name__ == "__main__":
    unittest.main()
