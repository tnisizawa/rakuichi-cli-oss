#!/usr/bin/env python3
"""rakuichi-cli: 楽天市場の API を使う非公式のコマンドラインツール

使い方:
  python rakuichi_cli.py keys [--probe]                 # キー一覧 / 疎通確認
  python rakuichi_cli.py search [語|URL|shop:code ...]  # 商品検索
  python rakuichi_cli.py lookup <URL|shop:code> [...]   # 商品の単品照会
  python rakuichi_cli.py ranking [--genre-id N | --age N --sex male|female]
  python rakuichi_cli.py genre [genreId]                # ジャンル（既定 0=ルート）
  python rakuichi_cli.py raw <path> [k=v ...]           # 任意のエンドポイント

認証: 環境変数か .env の RAKUTEN_APPLICATION_ID / RAKUTEN_ACCESS_KEY。

Supported by Rakuten Developers (https://developers.rakuten.com/)
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = "https://openapi.rakuten.co.jp"
PATHS = {
    "search": "/ichibams/api/IchibaItem/Search/{ver}",
    "ranking": "/ichibaranking/api/IchibaItem/Ranking/{ver}",
    "genre": "/ichibagt/api/IchibaGenre/Search/{ver}",
}
DEFAULT_VERSIONS = {"search": "20260701", "ranking": "20220601", "genre": "20260401"}
UA = "rakuichi-cli"
MAX_WAIT = 60  # これより長い Retry-After は待たずに終了する

SORT_ALIASES = {
    "standard": "standard",
    "price": "+itemPrice", "price-desc": "-itemPrice",
    "review": "+reviewAverage", "review-desc": "-reviewAverage",
    "reviews": "+reviewCount", "reviews-desc": "-reviewCount",
    "updated": "+updateTimestamp", "updated-desc": "-updateTimestamp",
    "aff": "+affiliateRate", "aff-desc": "-affiliateRate",
}
CARRIERS = {"pc": "0", "mobile": "1", "smartphone": "2"}
PURCHASE_TYPES = {"normal": "0", "periodic": "1", "bundle": "2"}
SEXES = {"male": "0", "female": "1"}
FIELD_MODES = {"wide": "0", "strict": "1"}

# "keyword" のような語中の key に誤マッチしないよう単語境界を付ける
AUTH_HINT = re.compile(r"auth|application ?id|access ?key|api ?key|\bapp\b|\bkey\b", re.I)


class UsageError(Exception):
    """引数・指定の不備（終了コード 2）"""


EXIT_PARTIAL = 5
EXIT_NO_RESULTS = 6
EXIT_BY_REASON = {"auth": 3, "no_keys": 3, "rate_limited": 4, "upstream": 4,
                  "not_found": EXIT_NO_RESULTS, "no_hit": EXIT_NO_RESULTS, "convert": 2}


def exit_code(reason: str) -> int:
    return EXIT_BY_REASON.get(reason, 1)


class ApiError(Exception):
    def __init__(self, reason: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.retry_after = retry_after


# ---------------------------------------------------------------- .env / keys

CREDENTIAL = re.compile(r"RAKUTEN_(APPLICATION_ID|ACCESS_KEY)(?:_(\w+))?")


def load_env(path: str | None = None) -> dict[str, str]:
    path = path or os.path.join(HERE, ".env")
    env: dict[str, str] = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:].lstrip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def load_settings(path: str | None = None, environ=None) -> dict[str, str]:
    """.env に環境変数を重ねる。別々の ID とキーが組にならないよう、
    環境変数に ID かキーがあれば .env の ID とキーは使わない。"""
    environ = os.environ if environ is None else environ
    settings = load_env(path)
    found = {k: v.strip() for k, v in environ.items()
             if v.strip() and (CREDENTIAL.fullmatch(k)
                               or k in ("RAKUTEN_AFFILIATE_ID", "RAKUTEN_ORIGIN"))}
    if any(CREDENTIAL.fullmatch(k) for k in found):
        settings = {k: v for k, v in settings.items() if not CREDENTIAL.fullmatch(k)}
    return {**settings, **found}


def load_keys(env: dict[str, str] | None = None) -> list[dict]:
    """RAKUTEN_APPLICATION_ID[_<n>] / RAKUTEN_ACCESS_KEY[_<n>] の組を列挙。番号なしは 0。"""
    env = env if env is not None else load_settings()
    pairs: dict[str, dict[str, str]] = {}
    for name, value in env.items():
        m = CREDENTIAL.fullmatch(name)
        if not m or not value:
            continue
        if not (value.isascii() and value.isprintable()):
            raise UsageError(f"{name} に使えない文字が入っています")
        pairs.setdefault(m.group(2) or "0", {})[m.group(1)] = value
    keys = [{"n": n, "app_id": p["APPLICATION_ID"], "access_key": p["ACCESS_KEY"],
             "last": 0.0, "bad": None} for n, p in pairs.items() if len(p) == 2]

    def order(e):
        try:
            return (0, int(e["n"]), "")
        except ValueError:
            return (1, 0, e["n"])
    return sorted(keys, key=order)


def mask(s: str) -> str:
    if len(s) >= 9:
        return s[:4] + "…" + s[-4:]
    if len(s) >= 5:
        return s[:4] + "…"
    return f"…(len={len(s)})"


# ---------------------------------------------------------------- HTTP層

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """転送先へ accessKey ヘッダを送らないよう、リダイレクトには従わない。"""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_get(url: str, access_key: str, timeout: float, origin: str | None = None):
    headers = {"User-Agent": UA, "accessKey": access_key}
    if origin:
        headers.update({"Origin": origin, "Referer": origin + "/"})
    try:
        req = urllib.request.Request(url, headers=headers)
        try:
            with _OPENER.open(req, timeout=timeout) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers, e.read()
    except (OSError, http.client.HTTPException) as e:  # 接続失敗・切断・タイムアウト等
        return None, {}, str(e).encode("utf-8", "replace")


def explain(message: str) -> str:
    """アプリ側の設定が原因の 403 に、直し方を添える。"""
    if "IP_NOT_ALLOWED" in message:
        return message + "（アプリの設定で、いまの IP アドレスを許可 IP に追加してください）"
    if re.search(r"REFERR?ER", message):
        return message + "（アプリに登録した許可サイトを --origin か RAKUTEN_ORIGIN に指定してください）"
    return message


def interpret(status, headers, data) -> dict:
    """応答を ok / reason に分類する。HTTP 200 でも本文のエラーを見る。"""
    retry_after = None
    ra = headers.get("Retry-After") if headers else None
    if ra and str(ra).isdigit():
        retry_after = int(ra)
    body = None
    if data:
        try:
            body = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError):
            body = None
    err = msg = ""
    if isinstance(body, dict):
        msg = str(body.get("message") or "")
        m = re.search(r"try again in (\d+)", msg, re.I)
        if m and retry_after is None:
            retry_after = int(m.group(1))
        err = f"{body.get('error', '')} {body.get('error_description', '')}".strip()
        errors = body.get("errors")
        if not err and isinstance(errors, dict):
            err = str(errors.get("errorMessage") or errors.get("errorCode") or "")
    if status == 429:
        return {"ok": False, "reason": "rate_limited", "retry_after": retry_after,
                "message": err or msg or "rate limited"}
    if status is None:
        return {"ok": False, "reason": "upstream",
                "message": (data or b"").decode("utf-8", "replace")[:200]}
    if status in (401, 403):
        return {"ok": False, "reason": "auth", "message": explain(err or msg or f"HTTP {status}")}
    if status >= 500:
        return {"ok": False, "reason": "upstream", "retry_after": retry_after,
                "message": f"HTTP {status} {err or msg}".strip()}
    nf = isinstance(body, dict) and body.get("error") == "not_found"
    auth_hit = AUTH_HINT.search(f"{err} {msg}") is not None
    if status != 200:
        if status == 404 or nf:
            return {"ok": False, "reason": "not_found",
                    "message": err or msg or f"HTTP {status}"}
        return {"ok": False, "reason": "auth" if auth_hit else "format",
                "message": err or msg or f"HTTP {status}"}
    if body is None:
        return {"ok": False, "reason": "upstream", "message": "non-JSON response"}
    if err:
        if nf:
            return {"ok": False, "reason": "not_found", "message": err}
        return {"ok": False, "reason": "auth" if auth_hit else "format",
                "message": err}
    return {"ok": True, "body": body}


def hide_key(message: str, key: dict) -> str:
    for secret in (key["app_id"], key["access_key"]):
        message = message.replace(secret, "***")
    return message


def select_keys(keys: list[dict], key_sel) -> list[dict]:
    """--key 指定ならそのキーだけ、無指定なら全キーを返す。"""
    if not key_sel:
        return keys
    matched = [k for k in keys if k["n"] == str(key_sel)]
    if not matched:
        raise UsageError(f"--key {key_sel} は設定にありません")
    return matched


def call_api(path: str, params: dict, keys: list[dict], args) -> tuple[dict, dict]:
    """API を1回呼ぶ。429・上流障害は再試行し、--rotate-keys なら次のキーも試す。"""
    if args.retries < 0:
        raise UsageError("--retries は 0 以上で指定してください")
    order = select_keys(keys, args.key)
    if not args.key:
        # 最後に使った時刻が古い順 = 呼び出しごとに先頭が回る
        order = sorted(order, key=lambda k: k["last"]) if args.rotate_keys else order[:1]
    if all(k["bad"] for k in order):
        raise ApiError("auth", "使えるキーがありません（直前の呼び出しで認証エラーになりました）")
    last = ApiError("upstream", "no attempt")
    for rnd in range(args.retries + 1):
        temporary = False
        wait_s = 0.0
        for k in order:
            if k["bad"]:
                continue
            wait = k["last"] + args.cooldown - time.time()
            if wait > 0:
                time.sleep(wait)
            query = urllib.parse.urlencode(params)
            if args.verbose:
                print(f"> GET {BASE}{path}?applicationId={mask(k['app_id'])}&{query}"
                      f"  [key #{k['n']}]", file=sys.stderr)
            url = f"{BASE}{path}?{urllib.parse.urlencode({'applicationId': k['app_id']})}&{query}"
            v = interpret(*http_get(url, k["access_key"], args.timeout, args.origin))
            k["last"] = time.time()
            if v["ok"]:
                return v["body"], k
            last = ApiError(v["reason"], hide_key(v.get("message", ""), k), v.get("retry_after"))
            if v["reason"] in ("format", "not_found"):
                raise last  # 引数の不備と該当なしは、キーを変えても再試行しても同じ
            if v["reason"] == "auth":
                k["bad"] = v["reason"]
            else:
                temporary = True
                wait_s = max(wait_s, float(v.get("retry_after") or 2 ** rnd))
        if not temporary or rnd >= args.retries or wait_s > MAX_WAIT:
            break
        time.sleep(wait_s)
    raise last


NO_KEYS = "RAKUTEN_APPLICATION_ID と RAKUTEN_ACCESS_KEY の両方を、環境変数か .env に設定してください"


def require_keys(env: dict[str, str] | None = None) -> list[dict]:
    keys = load_keys(env)
    if not keys:
        raise ApiError("no_keys", NO_KEYS)
    return keys


# ---------------------------------------------------------------- 変換・組立

def url_to_itemcode(s: str) -> str | None:
    m = re.search(r"item\.rakuten\.co\.jp/([^/?#\s]+)/([^/?#\s]+)", s)
    if m:
        return f"{m.group(1)}:{m.group(2)}"
    if re.fullmatch(r"[^\s:/]+:[^\s:/]+", s):
        return s
    return None


def _flag(params: dict, name: str, on: bool):
    if on:
        params[name] = "1"


def build_search_params(a) -> dict:
    p: dict[str, str] = {"formatVersion": str(a.format_version)}
    # 検索指定: positional terms（URL/shop:code は itemCode へ、それ以外は keyword 語）
    terms: list[str] = []
    item_code = a.item_code
    for t in a.terms:
        ic = url_to_itemcode(t)
        if ic:
            if item_code:
                raise UsageError("itemCode（URL/shop:code）は1件だけ指定できます")
            item_code = ic
        elif "rakuten.co.jp" in t:
            raise UsageError(f"itemCode を抽出できない楽天 URL です: {t}")
        else:
            terms.append(t)
    if a.jan and not re.fullmatch(r"\d{8}|\d{13}", a.jan):
        raise UsageError("--jan は 8 桁か 13 桁の数字で指定してください")
    if a.jan_strict and not a.jan:
        raise UsageError("--jan-strict は --jan と併用してください")
    keyword = " ".join(x for x in [a.keyword or "", a.jan or "", *terms] if x).strip()
    if keyword:
        p["keyword"] = keyword
    if a.shop_code:
        p["shopCode"] = a.shop_code
    if item_code:
        p["itemCode"] = item_code
    if a.genre_id is not None:
        p["genreId"] = str(a.genre_id)
    if not any(k in p for k in ("keyword", "shopCode", "itemCode", "genreId")):
        raise UsageError("--keyword / --jan / --shop-code / --item-code / --genre-id / 位置引数 のどれかが必要です")
    # 絞り込み
    for v in (a.min_price, a.max_price):
        if v is not None and not 1 <= v <= 999_999_999:
            raise UsageError("--min/max-price は 1〜999999999 で指定してください")
    if a.min_price is not None:
        p["minPrice"] = str(a.min_price)
    if a.max_price is not None:
        p["maxPrice"] = str(a.max_price)
    if a.min_price is not None and a.max_price is not None and a.max_price < a.min_price:
        raise UsageError("--max-price は --min-price 以上にしてください")
    if "itemCode" not in p:
        # itemCode 指定では、品切れの商品も見つかるよう在庫で絞らない
        p["availability"] = "1" if a.stock == "instock" else "0"
    if a.field:
        p["field"] = FIELD_MODES[a.field]
    if a.carrier:
        p["carrier"] = CARRIERS[a.carrier]
    _flag(p, "imageFlag", a.image_only)
    _flag(p, "orFlag", a.or_flag)
    if a.ng_keyword:
        p["NGKeyword"] = a.ng_keyword
    if a.purchase_type:
        p["purchaseType"] = PURCHASE_TYPES[a.purchase_type]
    if a.ship_overseas is not None:
        if (a.ship_overseas != "ALL"
                and not re.fullmatch(r"[a-z]{2,3}", a.ship_overseas)):
            raise UsageError("--ship-overseas の AREA は小文字の地域コード（例: as, eu, na）で指定してください")
        p["shipOverseasFlag"] = "1"
        p["shipOverseasArea"] = a.ship_overseas
    if a.point_rate is not None:
        if not 2 <= a.point_rate <= 10:
            raise UsageError("--point-rate は 2〜10 で指定してください")
        p["pointRateFlag"] = "1"
        p["pointRate"] = str(a.point_rate)
    _flag(p, "postageFlag", a.postage_free)
    _flag(p, "creditCardFlag", a.credit_card)
    _flag(p, "giftFlag", a.gift)
    _flag(p, "hasReviewFlag", a.has_review)
    _flag(p, "hasMovieFlag", a.has_movie)
    _flag(p, "pamphletFlag", a.pamphlet)
    _flag(p, "appointDeliveryDateFlag", a.appoint_delivery_date)
    for r in (a.min_affiliate_rate, a.max_affiliate_rate):
        if r is not None and not 1.0 <= r <= 99.9:
            raise UsageError("--min/max-affiliate-rate は 1.0〜99.9 で指定してください")
    if (a.min_affiliate_rate is not None and a.max_affiliate_rate is not None
            and a.min_affiliate_rate > a.max_affiliate_rate):
        raise UsageError("--min-affiliate-rate は --max-affiliate-rate 以下にしてください")
    if a.min_affiliate_rate is not None:
        p["minAffiliateRate"] = str(a.min_affiliate_rate)
    if a.max_affiliate_rate is not None:
        p["maxAffiliateRate"] = str(a.max_affiliate_rate)
    # ページング・ソート
    if not 1 <= a.hits <= 30:
        raise UsageError("--hits は 1〜30 で指定してください")
    if not 1 <= a.page <= 100:
        raise UsageError("--page は 1〜100 で指定してください")
    if a.max_pages < 1:
        raise UsageError("--max-pages は 1 以上で指定してください")
    p["hits"] = str(a.hits)
    p["page"] = str(a.page)
    if a.sort:
        p["sort"] = SORT_ALIASES.get(a.sort, a.sort)
    # 出力制御
    if a.elements:
        p["elements"] = a.elements
    _flag(p, "genreInformationFlag", a.genre_information)
    if a.attributes:
        if not a.genre_id:
            raise UsageError("--attributes は --genre-id（0 以外）と併用してください")
        p["attributeFlag"] = "1"
    if a.affiliate_id:
        p["affiliateId"] = a.affiliate_id
    return p


# ---------------------------------------------------------------- 出力

def emit_error(e: ApiError, args) -> int:
    obj = {"ok": False, "error": e.reason, "message": e.message}
    if e.retry_after is not None:
        obj["retry_after"] = e.retry_after
    if args.output_format == "text":
        print(f"error[{e.reason}]: {e.message}", file=sys.stderr)
    else:
        print(json.dumps(obj, ensure_ascii=False))
    return exit_code(e.reason)


def _tsv(values) -> str:
    """値の中のタブ・改行を空白にして、1件1行に保つ。"""
    return "\t".join(" ".join(str(v).split()) for v in values)


def _fmt_item(it: dict) -> str:
    price = it.get("itemPrice", "")
    # 検索条件の postageFlag（1=送料込みのみ）とは意味が逆
    postage = {0: "送料込", 1: "送料別"}.get(it.get("postageFlag"), "")
    avail = it.get("availability")
    stock = "在庫" if avail == 1 else ("品切" if avail == 0 else f"avail={avail}")
    rev = it.get("reviewAverage")
    revs = f"★{rev}({it.get('reviewCount', 0)})" if rev not in (None, "") else ""
    return _tsv([
        it.get("itemCode", ""), price, postage, stock, revs,
        it.get("shopName", ""), it.get("itemName", "")])


def emit_raw(body):
    print(json.dumps(body, ensure_ascii=False, indent=2))


def _unwrap_items(items) -> list:
    """formatVersion=1 の {"Item": {...}} ラッパーも平坦な dict に揃える。"""
    return [it.get("Item", it) if isinstance(it, dict) else it for it in items]


PAGE_FIELDS = {"Items", "count", "page", "first", "last", "hits", "carrier", "pageCount"}


def emit_items(items: list, key: dict, args, bodies: list,
               start_page: int | None = None, filtered: int | None = None,
               error: ApiError | None = None):
    body = bodies[-1]
    # ジャンル別件数・属性など、ページ情報以外に返ってきたもの
    extras = {k: v for k, v in body.items() if k not in PAGE_FIELDS and v}
    pages = len(bodies)
    if args.raw:
        # --all では全ページの生応答を pages 配列で返す（最終ページだけだと欠落する）
        emit_raw(bodies[0] if len(bodies) == 1 else {"pages": bodies})
        return
    fmt = args.output_format
    if fmt == "json":
        obj = {
            "ok": error is None, "count": body.get("count"), "page": body.get("page"),
            "pageCount": body.get("pageCount"), "pages_fetched": pages,
            "key": f"#{key['n']}", "items": items}
        if filtered is not None:
            obj["filtered"] = filtered
        if error:
            obj["errors"] = [{"error": error.reason, "message": error.message}]
        obj.update({k: v for k, v in extras.items() if k not in obj})
        print(json.dumps(obj, ensure_ascii=False))
    elif fmt == "jsonl":
        for it in items:
            print(json.dumps(it, ensure_ascii=False))
    else:
        pc = body.get("pageCount")
        rng = (f"{start_page}-{body.get('page')}" if pages > 1 and start_page is not None
               else body.get("page"))
        if not args.quiet:
            head = (f"count={body.get('count')} page={rng}/{pc} "
                    f"hits={body.get('hits')} key=#{key['n']}")
            if filtered is not None:
                head += f" filtered={filtered}"
            print(head)
            for name, value in extras.items():
                print(f"{name}\t{json.dumps(value, ensure_ascii=False)}")
            if getattr(args, "elements", None) and items:
                need = {"itemCode", "itemName"}
                if not need.issubset(args.elements.split(",")):
                    print("warn: --elements で表示用フィールドが落ちているため空欄になります",
                          file=sys.stderr)
        for it in items:
            print(_fmt_item(it))


# ---------------------------------------------------------------- コマンド

def cmd_keys(a) -> int:
    keys = select_keys(load_keys(a.env), a.key)
    if not keys:
        raise ApiError("no_keys", NO_KEYS)
    if not a.probe:
        if a.output_format == "text":
            print(f"{len(keys)} keys")
            for k in keys:
                print(f"  #{k['n']}\tapp_id={mask(k['app_id'])}")
        else:
            print(json.dumps({"ok": True, "count": len(keys),
                              "keys": [{"n": k["n"], "app_id": mask(k["app_id"])}
                                       for k in keys]}, ensure_ascii=False))
        return 0
    ok, results = 0, []
    for k in keys:
        q = urllib.parse.urlencode({"applicationId": k["app_id"], "keyword": "test",
                                    "hits": "1", "formatVersion": "2"})
        url = BASE + PATHS["search"].format(ver=a.api_version) + "?" + q
        t0 = time.time()
        status, headers, data = http_get(url, k["access_key"], a.timeout, a.origin)
        v = interpret(status, headers, data)
        message = hide_key(v.get("message", ""), k)
        dt = time.time() - t0
        rec = {"key": k["n"], "app_id": mask(k["app_id"]), "ok": bool(v["ok"]),
               "seconds": round(dt, 2)}
        if not v["ok"]:
            rec["error"] = v["reason"]
            rec["message"] = message
        results.append(rec)
        if a.output_format == "text":
            if v["ok"]:
                print(f"  #{k['n']}\tapp_id={mask(k['app_id'])}\tok ({dt:.2f}s)")
            else:
                print(f"  #{k['n']}\tapp_id={mask(k['app_id'])}\t{v['reason']}: {message}")
        elif a.output_format == "jsonl":
            print(json.dumps(rec, ensure_ascii=False))
        if v["ok"]:
            ok += 1
    if (a.output_format == "text"
            and any(r.get("error") == "auth" for r in results)):
        print("hint: アプリケーション ID とアクセスキーが同じアプリのものか、値に余分な文字が無いか確認してください",
              file=sys.stderr)
    if a.output_format == "json":
        print(json.dumps({"ok": ok == len(keys), "results": results},
                         ensure_ascii=False))
    if ok == len(keys):
        return 0
    return EXIT_PARTIAL if ok else exit_code(results[0]["error"])


def cmd_search(a) -> int:
    if a.jan_strict and a.raw:
        raise UsageError("--jan-strict は --raw と併用できません（raw は生応答のため後処理しません）")
    keys = require_keys(a.env)
    params = build_search_params(a)
    path = PATHS["search"].format(ver=a.api_version)
    items: list = []
    bodies: list = []
    pages = 0
    page, key, error = a.page, {"n": "?"}, None
    while True:
        params["page"] = str(page)
        try:
            body, key = call_api(path, params, keys, a)
        except ApiError as e:
            if bodies:  # 取得済みのページは捨てずに出力する
                error = None if e.reason == "not_found" else e
                break
            if e.reason != "not_found" or a.raw:
                raise
            body = {"count": 0, "page": page, "pageCount": 0, "hits": 0, "Items": []}
        if not isinstance(body.get("Items"), list):
            raise ApiError("format", "レスポンスに Items 配列がありません")
        items.extend(_unwrap_items(body["Items"]))
        bodies.append(body)
        pages += 1
        page_count = body.get("pageCount") or 1
        if not a.all or page >= page_count or pages >= a.max_pages or page >= 100:
            break
        page += 1
    filtered = None
    if a.jan_strict:
        items = [it for it in items if a.jan in str(it.get("itemName", ""))]
        filtered = len(items)
    emit_items(items, key, a, bodies, start_page=a.page, filtered=filtered,
               error=error)
    if error:
        print(f"error[{error.reason}]: {error.message}（{pages} ページ分だけ取得）", file=sys.stderr)
        return EXIT_PARTIAL
    return 0 if items else EXIT_NO_RESULTS


def _lookup_fail(a, src: str, err: str, detail: str, results: list):
    rec = {"ok": False, "input": src, "error": err, "message": detail}
    if a.output_format == "text":
        # 失敗行は stderr へ。stdout には成功した商品行だけが残る
        print(f"{src}\t{detail}", file=sys.stderr)
    elif a.output_format == "jsonl":
        print(json.dumps(rec, ensure_ascii=False))
    else:
        results.append(rec)


def cmd_lookup(a) -> int:
    keys = require_keys(a.env)
    path = PATHS["search"].format(ver=a.api_version)
    failed: list[str] = []
    results: list = []
    for t in a.targets:
        code = url_to_itemcode(t)
        if not code:
            _lookup_fail(a, t, "convert", "商品コードを読み取れない指定です", results)
            failed.append("convert")
            continue
        params = {"itemCode": code, "hits": "1",
                  "formatVersion": str(a.format_version)}
        if a.affiliate_id:
            params["affiliateId"] = a.affiliate_id
        try:
            body, _ = call_api(path, params, keys, a)
        except ApiError as e:
            if e.reason == "not_found":
                _lookup_fail(a, code, "no_hit", "no_hit", results)
            else:
                _lookup_fail(a, code, e.reason, f"error[{e.reason}]: {e.message}",
                             results)
            failed.append(e.reason)
            continue
        items = _unwrap_items(body.get("Items") or [])
        if not items:
            _lookup_fail(a, code, "no_hit", "no_hit", results)
            failed.append("no_hit")
            continue
        if a.output_format == "json":
            results.append({"ok": True, "input": code, "items": items})
        elif a.output_format == "jsonl":
            for it in items:
                print(json.dumps(it, ensure_ascii=False))
        else:
            for it in items:
                print(_fmt_item(it))
    if a.output_format == "json":
        print(json.dumps({"ok": not failed, "results": results}, ensure_ascii=False))
    if not failed:
        return 0
    print(f"lookup: failed {len(failed)}/{len(a.targets)}", file=sys.stderr)
    if len(failed) < len(a.targets):
        return EXIT_PARTIAL
    codes = {exit_code(reason) for reason in failed}
    return next(c for c in (3, 4, 1, 2, EXIT_NO_RESULTS) if c in codes)


def cmd_ranking(a) -> int:
    if a.genre_id is not None and (a.age is not None or a.sex is not None):
        raise UsageError("--genre-id と --age/--sex は併用できません")
    keys = require_keys(a.env)
    p: dict[str, str] = {"formatVersion": str(a.format_version)}
    if a.genre_id is not None:
        p["genreId"] = str(a.genre_id)
    if a.age is not None:
        p["age"] = str(a.age)
    if a.sex:
        p["sex"] = SEXES[a.sex]
    if a.period:
        p["period"] = a.period
    if not 1 <= a.page <= 34:
        raise UsageError("--page は 1〜34 で指定してください")
    p["page"] = str(a.page)
    if a.carrier:
        p["carrier"] = CARRIERS[a.carrier]
    if a.elements:
        p["elements"] = a.elements
    if a.affiliate_id:
        p["affiliateId"] = a.affiliate_id
    body, key = call_api(PATHS["ranking"].format(ver=a.api_version), p, keys, a)
    items = body.get("Items")
    if not isinstance(items, list):
        raise ApiError("format", "レスポンスに Items 配列がありません")
    # API は 30 位から 1 位の順で返すので、順位の順に並べ直す
    items = sorted(_unwrap_items(items), key=lambda it: int(it.get("rank") or 0))
    if a.raw or a.output_format == "json":
        if a.raw:
            emit_raw(body)
        else:
            print(json.dumps({"ok": True, "title": body.get("title"),
                              "lastBuildDate": body.get("lastBuildDate"),
                              "key": f"#{key['n']}", "items": items},
                             ensure_ascii=False))
    elif a.output_format == "jsonl":
        for it in items:
            print(json.dumps(it, ensure_ascii=False))
    else:
        if not a.quiet:
            print(f"{body.get('title', '')}  build={body.get('lastBuildDate', '')}  key=#{key['n']}")
        for it in items:
            print(_tsv([it.get("rank", ""), it.get("itemPrice", ""),
                        it.get("shopName", ""), it.get("itemName", "")]))
    return 0 if items else EXIT_NO_RESULTS


def cmd_genre(a) -> int:
    keys = require_keys(a.env)
    p: dict[str, str] = {"genreId": str(a.genre_id),
                         "formatVersion": str(a.format_version)}
    if a.elements:
        p["elements"] = a.elements
    body, key = call_api(PATHS["genre"].format(ver=a.api_version), p, keys, a)
    if a.raw or a.output_format != "text":
        if a.raw:
            emit_raw(body)
        else:
            print(json.dumps({"ok": True, "key": f"#{key['n']}", "genre": body},
                             ensure_ascii=False))
        return 0

    def _g(g):
        g = g or {}
        return f"{g.get('genreId', '')}\t{g.get('nameJa', g.get('genreName', ''))}"

    print(f"genre\t{_g(body.get('genre'))}")
    for name in ("ancestors", "children", "siblings"):
        rows = body.get(name) or []
        if not rows:
            continue
        print(f"{name}:")
        for g in rows:
            cnt = g.get("itemCount")
            print(f"  {_g(g)}" + (f"\t({cnt} items)" if cnt is not None else ""))
    return 0


def _normalize_api_path(p: str) -> str:
    """Git Bash は先頭 "/" の引数を Windows パスに変換するため、サービス部から取り直す。"""
    m = re.search(r"(\w+/api/.+)$", p)
    return "/" + (m.group(1) if m else p.lstrip("/"))


def cmd_raw(a) -> int:
    keys = require_keys(a.env)
    if "?" in a.path:
        raise UsageError("パラメータは path に付けず、k=v 形式で並べてください")
    params: dict[str, str] = {}
    for pair in a.pairs:
        if "=" not in pair:
            raise UsageError(f"k=v 形式で指定してください: {pair!r}")
        k, v = pair.split("=", 1)
        if k.lower() in ("applicationid", "accesskey"):
            raise UsageError(f"{k} は CLI が管理します（accessKey はヘッダ送信で URL に載せません）")
        params[k] = v
    params.setdefault("formatVersion", "2")
    path = _normalize_api_path(a.path)
    body, _ = call_api(path, params, keys, a)
    emit_raw(body)
    return 0


# ---------------------------------------------------------------- argparse

def _add_common(p, suppress: bool):
    """共通オプション。suppress=True はサブコマンド側（未指定時はトップの値を潰さない）。"""
    d = argparse.SUPPRESS if suppress else None
    p.add_argument("--format", dest="output_format",
                   default="text" if not suppress else d,
                   choices=["text", "json", "jsonl"], help="出力形式（既定 text）")
    p.add_argument("--key", default=d,
                   help="使うキーの番号（RAKUTEN_ACCESS_KEY_<n> の <n>）。省略で先頭")
    p.add_argument("--rotate-keys", action="store_true", default=False if not suppress else d,
                   help="複数のキーを順番に使う")
    p.add_argument("--origin", default=d,
                   help="アプリに登録した許可サイト（Origin / Referer として送る）")
    p.add_argument("--timeout", type=float, default=15 if not suppress else d,
                   help="HTTP タイムアウト秒")
    p.add_argument("--cooldown", type=float, default=1.5 if not suppress else d,
                   help="キーごとの最小呼び出し間隔秒（既定 1.5）")
    p.add_argument("--retries", type=int, default=2 if not suppress else d,
                   help="429/上流障害時の追加再試行回数（既定 2）")
    p.add_argument("--quiet", action="store_true", default=False if not suppress else d,
                   help="ヘッダ行などを抑制")
    p.add_argument("--verbose", action="store_true", default=False if not suppress else d,
                   help="要求 URL と使用キーを stderr に表示")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    _add_common(common, suppress=True)

    parser = argparse.ArgumentParser(
        prog="rakuichi-cli",
        description="楽天市場 API CLI（IchibaItem/Search・Ranking・Genre）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    _add_common(parser, suppress=False)
    sub = parser.add_subparsers(dest="command", required=True)

    p_keys = sub.add_parser("keys", parents=[common],
                          help="キー一覧 / --probe で疎通テスト")
    p_keys.add_argument("--probe", action="store_true", help="各キーで hits=1 の疎通テスト")
    p_keys.add_argument("--api-version", default=DEFAULT_VERSIONS["search"])
    p_keys.set_defaults(func=cmd_keys)

    p_search = sub.add_parser("search", parents=[common],
                              help="IchibaItem/Search で商品検索")
    p_search.add_argument("terms", nargs="*",
                          help="キーワード語・商品URL・shop:code（混在可）")
    g = p_search.add_argument_group("検索指定（いずれか1つ必須）")
    g.add_argument("--keyword", help="検索キーワード（スペース区切り AND）")
    g.add_argument("--jan", help="JAN 8/13 桁（keyword に流す。部分一致ノイズあり）")
    g.add_argument("--jan-strict", action="store_true",
                   help="--jan 併用。itemName に JAN を含む件だけ残す")
    g.add_argument("--shop-code", help="ショップコード（ショップURLの末尾部分）")
    g.add_argument("--item-code", help="itemCode（shop:code 形式）")
    g.add_argument("--genre-id", type=int, help="ジャンル ID（genre コマンドで調査可）")
    g = p_search.add_argument_group("絞り込み")
    g.add_argument("--min-price", type=int)
    g.add_argument("--max-price", type=int)
    g.add_argument("--stock", choices=["instock", "all"], default="instock",
                   help="instock=在庫ありのみ（既定）/ all=全商品")
    g.add_argument("--field", choices=list(FIELD_MODES), help="wide=広域 / strict=限定")
    g.add_argument("--carrier", choices=list(CARRIERS), help="対象プラットフォーム")
    g.add_argument("--image-only", action="store_true", help="画像ありのみ")
    g.add_argument("--or", dest="or_flag", action="store_true", help="複数キーワードを OR 検索")
    g.add_argument("--ng-keyword", help="結果から除外するキーワード")
    g.add_argument("--purchase-type", choices=list(PURCHASE_TYPES),
                   help="normal=一般 / periodic=定期購入 / bundle=頒布会")
    g.add_argument("--ship-overseas", nargs="?", const="ALL", metavar="AREA",
                   help="海外発送可のみ。AREA=配送エリアコード（省略で ALL）")
    g.add_argument("--point-rate", type=int, help="ポイント倍率フィルタ（2〜10）")
    g.add_argument("--postage-free", action="store_true", help="送料込み・無料のみ")
    g.add_argument("--credit-card", action="store_true", help="クレカ可のみ")
    g.add_argument("--gift", action="store_true", help="ギフト対応のみ")
    g.add_argument("--has-review", action="store_true", help="レビューありのみ")
    g.add_argument("--has-movie", action="store_true", help="動画ありのみ")
    g.add_argument("--pamphlet", action="store_true", help="チラシありのみ")
    g.add_argument("--appoint-delivery-date", action="store_true", help="配送日指定可のみ")
    g.add_argument("--min-affiliate-rate", type=float, help="最小アフィリエイト率（1.0〜99.9）")
    g.add_argument("--max-affiliate-rate", type=float, help="最大アフィリエイト率（1.0〜99.9）")
    g = p_search.add_argument_group("ページング・ソート")
    g.add_argument("--hits", type=int, default=30, help="1ページ件数 1〜30（既定 30）")
    g.add_argument("--page", type=int, default=1, help="開始ページ 1〜100")
    g.add_argument("--all", action="store_true", help="複数ページを自動取得")
    g.add_argument("--max-pages", type=int, default=5, help="--all の取得上限ページ（既定 5）")
    g.add_argument("--sort", help=("ソート。省略形: " + "/".join(sorted(SORT_ALIASES)) +
                                  "。生値（+itemPrice 等）も可"))
    g = p_search.add_argument_group("出力制御")
    g.add_argument("--elements", help="出力フィールドをカンマ区切りで指定")
    g.add_argument("--format-version", type=int, choices=[1, 2], default=2)
    g.add_argument("--genre-information", action="store_true",
                   help="ジャンル別件数（GenreInformation）も取得")
    g.add_argument("--attributes", action="store_true",
                   help="属性情報も取得（要 --genre-id≠0）")
    g.add_argument("--affiliate-id", help="アフィリエイト ID（RAKUTEN_AFFILIATE_ID でも可）")
    g.add_argument("--raw", action="store_true", help="API 生 JSON をそのまま出力")
    g.add_argument("--api-version", default=DEFAULT_VERSIONS["search"],
                   help=f"エンドポイント版（既定 {DEFAULT_VERSIONS['search']}）")
    p_search.set_defaults(func=cmd_search)

    p_lookup = sub.add_parser("lookup", parents=[common],
                              help="商品 URL / itemCode で単品照会")
    p_lookup.add_argument("targets", nargs="+", help="item.rakuten.co.jp URL または shop:code")
    p_lookup.add_argument("--format-version", type=int, choices=[1, 2], default=2)
    p_lookup.add_argument("--affiliate-id")
    p_lookup.add_argument("--api-version", default=DEFAULT_VERSIONS["search"])
    p_lookup.set_defaults(func=cmd_lookup)

    p_rank = sub.add_parser("ranking", parents=[common],
                            help="IchibaItem/Ranking（売上ランキング）")
    p_rank.add_argument("--genre-id", type=int, help="ジャンル絞り（--age/--sex と排他）")
    p_rank.add_argument("--age", type=int, choices=[10, 20, 30, 40, 50], help="年代")
    p_rank.add_argument("--sex", choices=list(SEXES), help="性別（--age と併用可）")
    p_rank.add_argument("--period", choices=["realtime"], help="realtime=リアルタイム")
    p_rank.add_argument("--page", type=int, default=1, help="1〜34")
    p_rank.add_argument("--carrier", choices=["pc", "mobile"])
    p_rank.add_argument("--elements")
    p_rank.add_argument("--format-version", type=int, choices=[1, 2], default=2)
    p_rank.add_argument("--affiliate-id")
    p_rank.add_argument("--raw", action="store_true")
    p_rank.add_argument("--api-version", default=DEFAULT_VERSIONS["ranking"])
    p_rank.set_defaults(func=cmd_ranking)

    p_genre = sub.add_parser("genre", parents=[common],
                             help="IchibaGenre/Search（ジャンル木）")
    p_genre.add_argument("genre_id", nargs="?", type=int, default=0,
                         help="ジャンル ID（既定 0=ルート）")
    p_genre.add_argument("--elements")
    p_genre.add_argument("--format-version", type=int, choices=[1, 2], default=2)
    p_genre.add_argument("--raw", action="store_true")
    p_genre.add_argument("--api-version", default=DEFAULT_VERSIONS["genre"])
    p_genre.set_defaults(func=cmd_genre)

    p_raw = sub.add_parser("raw", parents=[common],
                           help="任意エンドポイントへ直通（raw /path key=value ...）")
    p_raw.add_argument("path", help="/ichibams/api/... 形式のパス")
    p_raw.add_argument("pairs", nargs="*", help="key=value 形式のクエリパラメータ")
    p_raw.set_defaults(func=cmd_raw)

    return parser


def normalize_origin(value: str | None) -> str | None:
    if not value:
        return None
    m = re.match(r"https?://[^/?#\s]+", value)
    if not m or not m.group(0).isascii():
        raise UsageError("--origin は https://example.com の形で指定してください")
    return m.group(0)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        if not args.timeout > 0:
            raise UsageError("--timeout は 0 より大きい値にしてください")
        if not args.cooldown >= 0:
            raise UsageError("--cooldown は 0 以上で指定してください")
        args.env = load_settings()
        args.origin = normalize_origin(args.origin or args.env.get("RAKUTEN_ORIGIN"))
        if (getattr(args, "affiliate_id", None) is None
                and args.command in ("search", "lookup", "ranking")):
            args.affiliate_id = args.env.get("RAKUTEN_AFFILIATE_ID") or None
        return args.func(args)
    except UsageError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except ApiError as e:
        return emit_error(e, args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
