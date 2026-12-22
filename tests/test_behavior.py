"""main() から通して、鍵の扱い・終了コード・部分失敗・出力を確認する（通信はしない）。"""
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import rakuichi_cli as rc

ENV1 = {"RAKUTEN_APPLICATION_ID": "app-id-0001", "RAKUTEN_ACCESS_KEY": "pk_secret_0001"}
ENV2 = {**{k + "_1": v for k, v in ENV1.items()},
        "RAKUTEN_APPLICATION_ID_2": "app-id-0002", "RAKUTEN_ACCESS_KEY_2": "pk_secret_0002"}


def item(n, **kw):
    return {"itemCode": f"shop:{n}", "itemName": f"item{n}", "itemPrice": 100, **kw}


def page(n, count=3, **kw):
    return (200, {}, {"count": count * 30, "page": n, "pageCount": count, "hits": 30,
                      "Items": [item(n)], **kw})


FORBIDDEN = (403, {}, {"errors": {"errorCode": 403, "errorMessage": "CLIENT_IP_NOT_ALLOWED"}})
NOT_FOUND = (404, {}, {"error": "not_found", "error_description": "not found"})
BUSY = (429, {}, {"error": "too_many_requests", "error_description": "slow down"})
BAD_PARAM = (400, {}, {"error": "wrong_parameter", "error_description": "keyword parameter is not valid"})


def run(argv, script=(), env=ENV1):
    """(終了コード, stdout, stderr, リクエスト, sleep した秒数) を返す。"""
    script, calls, sleeps = list(script), [], []

    def http(url, access_key, timeout, origin=None):
        calls.append({"url": url, "key": access_key, "origin": origin})
        status, headers, body = script.pop(0)
        return status, headers, body if isinstance(body, bytes) else json.dumps(body).encode()

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(rc, "http_get", http), \
            mock.patch.object(rc, "load_settings", lambda: dict(env)), \
            mock.patch.object(rc.time, "sleep", sleeps.append), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rc.main(["--cooldown", "0", *argv])
    return code, out.getvalue(), err.getvalue(), calls, sleeps


class TestSettings(unittest.TestCase):
    def load(self, text="", environ=None, encoding="utf-8"):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "settings.txt")
            with open(path, "w", encoding=encoding) as f:
                f.write(text)
            return rc.load_settings(path, environ or {})

    def test_file(self):
        env = self.load("RAKUTEN_APPLICATION_ID=a\nexport RAKUTEN_ACCESS_KEY='b'\n")
        self.assertEqual([(k["app_id"], k["access_key"]) for k in rc.load_keys(env)], [("a", "b")])

    def test_bom(self):
        env = self.load("RAKUTEN_APPLICATION_ID=a\nRAKUTEN_ACCESS_KEY=b\n", encoding="utf-8-sig")
        self.assertEqual(len(rc.load_keys(env)), 1)

    def test_empty_values_are_not_keys(self):
        self.assertEqual(rc.load_keys(self.load("RAKUTEN_APPLICATION_ID=\nRAKUTEN_ACCESS_KEY=\n")), [])

    def test_environment_wins_over_file(self):
        env = self.load("RAKUTEN_APPLICATION_ID=a\nRAKUTEN_ACCESS_KEY=b\n",
                        {"RAKUTEN_APPLICATION_ID": "x", "RAKUTEN_ACCESS_KEY": "y"})
        self.assertEqual([(k["app_id"], k["access_key"]) for k in rc.load_keys(env)], [("x", "y")])

    def test_environment_and_file_are_not_mixed_into_one_pair(self):
        env = self.load("RAKUTEN_APPLICATION_ID=a\nRAKUTEN_ACCESS_KEY=b\n",
                        {"RAKUTEN_APPLICATION_ID": "x"})
        self.assertEqual(rc.load_keys(env), [])

    def test_unprintable_key_is_reported_without_the_value(self):
        with self.assertRaises(rc.UsageError) as cm:
            rc.load_keys({"RAKUTEN_APPLICATION_ID": "a", "RAKUTEN_ACCESS_KEY": "秘密の値"})
        self.assertNotIn("秘密", str(cm.exception))


class TestExitCodes(unittest.TestCase):
    def test_success(self):
        self.assertEqual(run(["search", "x"], [page(1)])[0], 0)

    def test_no_keys(self):
        code, out, _, calls, _ = run(["--format", "json", "search", "x"], env={})
        self.assertEqual((code, json.loads(out)["error"], calls), (3, "no_keys", []))

    def test_auth(self):
        self.assertEqual(run(["search", "x"], [FORBIDDEN])[0], 3)

    def test_rate_limited(self):
        self.assertEqual(run(["--retries", "1", "search", "x"], [BUSY, BUSY])[0], 4)

    def test_bad_parameter(self):
        self.assertEqual(run(["search", "x"], [BAD_PARAM])[0], 1)

    def test_search_404_means_zero_items(self):
        code, out, _, _, _ = run(["--format", "json", "search", "x"], [NOT_FOUND])
        self.assertEqual((code, json.loads(out)["items"]), (6, []))

    def test_search_empty_items(self):
        empty = (200, {}, {"count": 0, "page": 1, "pageCount": 0, "Items": []})
        self.assertEqual(run(["search", "x"], [empty])[0], 6)

    def test_invalid_timeout(self):
        self.assertEqual(run(["--timeout", "0", "search", "x"])[0], 2)


class TestLookupExitCodes(unittest.TestCase):
    def test_all_missing(self):
        self.assertEqual(run(["lookup", "a:b", "a:c"], [NOT_FOUND, NOT_FOUND])[0], 6)

    def test_some_missing(self):
        code, out, err, _, _ = run(["lookup", "a:b", "a:c"], [page(1), NOT_FOUND])
        self.assertEqual(code, 5)
        self.assertIn("item1", out)
        self.assertIn("a:c", err)

    def test_auth_error_beats_missing(self):
        self.assertEqual(run(["lookup", "a:b", "a:c"], [NOT_FOUND, FORBIDDEN])[0], 3)

    def test_unconvertible_input(self):
        self.assertEqual(run(["lookup", "https://example.com/"])[0], 2)


class TestPartialPages(unittest.TestCase):
    def test_pages_before_an_error_are_kept(self):
        code, out, err, _, _ = run(["--format", "json", "search", "x", "--all"], [page(1), FORBIDDEN])
        doc = json.loads(out)
        self.assertEqual((code, doc["ok"], len(doc["items"])), (5, False, 1))
        self.assertEqual(doc["errors"][0]["error"], "auth")
        self.assertIn("auth", err)

    def test_not_found_on_a_later_page_is_the_end(self):
        code, out, _, _, _ = run(["--quiet", "search", "x", "--all"], [page(1), NOT_FOUND])
        self.assertEqual((code, len(out.splitlines())), (0, 1))


class TestKeySelection(unittest.TestCase):
    def test_no_rotation_by_default(self):
        code, _, _, calls, _ = run(["search", "x"], [FORBIDDEN], env=ENV2)
        self.assertEqual((code, len(calls)), (3, 1))

    def test_rotate_keys(self):
        code, _, _, calls, _ = run(["--rotate-keys", "search", "x"], [FORBIDDEN, page(1)], env=ENV2)
        self.assertEqual((code, [c["key"] for c in calls]), (0, ["pk_secret_0001", "pk_secret_0002"]))

    def test_key_option(self):
        _, _, _, calls, _ = run(["--key", "2", "search", "x"], [page(1)], env=ENV2)
        self.assertEqual(calls[0]["key"], "pk_secret_0002")


class TestErrorMessages(unittest.TestCase):
    def test_ip_restriction_is_explained(self):
        err = run(["search", "x"], [FORBIDDEN])[2]
        self.assertIn("CLIENT_IP_NOT_ALLOWED", err)
        self.assertIn("許可 IP", err)

    def test_referrer_restriction_is_explained(self):
        body = {"errors": {"errorCode": 403, "errorMessage": "REQUEST_CONTEXT_BODY_HTTP_REFERRER_MISSING"}}
        self.assertIn("--origin", run(["search", "x"], [(403, {}, body)])[2])

    def test_secrets_are_removed_from_messages_and_verbose(self):
        body = {"error": "wrong_parameter", "error_description": "bad app-id-0001 pk_secret_0001"}
        _, out, err, _, _ = run(["--verbose", "--format", "json", "search", "x"], [(400, {}, body)])
        for secret in ENV1.values():
            self.assertNotIn(secret, out + err)


class TestOrigin(unittest.TestCase):
    def test_option_and_setting(self):
        for argv, env in ((["--origin", "https://example.com/path"], ENV1),
                          ([], {**ENV1, "RAKUTEN_ORIGIN": "https://example.com"})):
            calls = run([*argv, "search", "x"], [page(1)], env=env)[3]
            self.assertEqual(calls[0]["origin"], "https://example.com")

    def test_invalid(self):
        self.assertEqual(run(["--origin", "example.com", "search", "x"])[0], 2)


class TestWaiting(unittest.TestCase):
    def test_backoff_without_retry_after(self):
        self.assertEqual(run(["search", "x"], [BUSY, BUSY, page(1)])[4], [1, 2])

    def test_very_long_retry_after_is_not_waited(self):
        code, _, _, calls, sleeps = run(["search", "x"], [(429, {"Retry-After": "3600"}, {})])
        self.assertEqual((code, len(calls), sleeps), (4, 1, []))


class TestOutput(unittest.TestCase):
    def test_extra_information_is_kept(self):
        body = page(1, GenreInformation=[{"g": 1}], attributes=[{"attributeId": 7}])
        doc = json.loads(run(["--format", "json", "search", "x"], [body])[1])
        self.assertEqual((doc["GenreInformation"], doc["attributes"]), ([{"g": 1}], [{"attributeId": 7}]))

    def test_one_line_per_item(self):
        body = page(1)
        body[2]["Items"][0]["itemName"] = "a\tb\nc"
        out = run(["--quiet", "search", "x"], [body])[1]
        self.assertEqual(out.rstrip("\n").split("\t")[-1], "a b c")
        self.assertEqual(len(out.splitlines()), 1)


class TestRanking(unittest.TestCase):
    def test_sorted_by_rank(self):
        """API は 30 位から 1 位の順で返す。"""
        body = {"title": "t", "Items": [item(n, rank=n) for n in (3, 2, 1)]}
        out = run(["--format", "jsonl", "ranking"], [(200, {}, body)])[1]
        self.assertEqual([json.loads(line)["rank"] for line in out.splitlines()], [1, 2, 3])

    def test_items_without_rank(self):
        body = {"title": "t", "Items": [item(1), item(2)]}
        self.assertEqual(run(["ranking", "--elements", "itemName"], [(200, {}, body)])[0], 0)


class TestRaw(unittest.TestCase):
    def test_git_bash_mangled_path_of_other_services(self):
        self.assertEqual(rc._normalize_api_path("C:/Program Files/Git/engine/api/Travel/GetAreaClass/20140210"),
                         "/engine/api/Travel/GetAreaClass/20140210")

    def test_query_in_path_and_credentials_are_rejected(self):
        for argv in (["raw", "/services/api/X/1?keyword=a"], ["raw", "/services/api/X/1", "AccessKey=x"]):
            self.assertEqual(run(argv)[0], 2)


class TestHttp(unittest.TestCase):
    """手元のサーバーに対して、実際の http_get を動かす。"""

    def serve(self, respond):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, dict(self.headers)))
                respond(self)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}", seen

    def test_headers(self):
        def ok(h):
            h.send_response(200)
            h.end_headers()
            h.wfile.write(b"{}")
        base, seen = self.serve(ok)
        self.assertEqual(rc.http_get(base + "/a", "pk_x", 5, "https://example.com")[0], 200)
        headers = {k.lower(): v for k, v in seen[0][1].items()}
        self.assertEqual((headers["accesskey"], headers["origin"], headers["referer"]),
                         ("pk_x", "https://example.com", "https://example.com/"))
        self.assertNotIn("pk_x", seen[0][0])

    def test_access_key_is_not_sent_to_a_redirect_target(self):
        def redirect(h):
            h.send_response(302)
            h.send_header("Location", "/elsewhere")
            h.end_headers()
        base, seen = self.serve(redirect)
        self.assertEqual(rc.http_get(base + "/a", "pk_x", 5)[0], 302)
        self.assertEqual(len(seen), 1)

    def test_broken_body_is_a_temporary_failure(self):
        def cut(h):
            h.send_response(500)
            h.send_header("Content-Length", "100")
            h.end_headers()
            h.wfile.write(b"x")
        base, _ = self.serve(cut)
        status, headers, data = rc.http_get(base + "/a", "pk_x", 5)
        self.assertEqual(rc.interpret(status, headers, data)["reason"], "upstream")


if __name__ == "__main__":
    unittest.main()
