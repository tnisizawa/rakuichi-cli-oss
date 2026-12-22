# rakuichi-cli

rakuichi-cli は、楽天市場の API（楽天ウェブサービス）を使って、商品やランキング、ジャンルを調べる非公式のコマンドラインツールです。楽天グループ株式会社とは関係ありません。

利用には Python 3.10 以上と、ご自身で取得した楽天ウェブサービスのアプリケーション ID とアクセスキー（`pk_` で始まる文字列）が必要です。依存ライブラリはありません。

できるのは公開情報の検索だけです。注文や商品登録など、店舗運営用の API（RMS）には対応していません。

## セットアップ

[楽天ウェブサービス](https://webservice.rakuten.co.jp/)でアプリを登録し、アプリケーション ID とアクセスキーを取得します。

次に、リポジトリを取得して設定ファイルを作ります。

```bash
git clone https://github.com/tnisizawa/rakuichi-cli-oss.git
cd rakuichi-cli-oss
cp .env.example .env
```

PowerShell では `cp` の代わりに `Copy-Item .env.example .env` を実行します。

`.env` の 2 つの値を設定し、次のコマンドで `ok` と表示されれば使えます。

```text
python rakuichi_cli.py keys --probe
```

### 設定項目

環境変数でも設定できます。環境変数にアプリケーション ID かアクセスキーがあれば、`.env` の ID とキーは使いません。

| 名前 | 必須 | 内容 |
| --- | --- | --- |
| `RAKUTEN_APPLICATION_ID` | 必須 | アプリケーション ID |
| `RAKUTEN_ACCESS_KEY` | 必須 | アクセスキー |
| `RAKUTEN_ORIGIN` | | アプリに登録した許可サイト（例 `https://example.com`）。許可サイトの確認で 403 になるときに設定する |
| `RAKUTEN_AFFILIATE_ID` | | アフィリエイト ID。設定すると、結果の URL がアフィリエイトリンクになる |

アプリに許可 IP を設定している場合は、実行する PC の IP アドレスも登録してください。登録が無いと `CLIENT_IP_NOT_ALLOWED` の認証エラーになります。

### パッケージとしてインストールする場合

インストールすると、どこからでも `rakuichi-cli` コマンドで実行できます。

```bash
pipx install git+https://github.com/tnisizawa/rakuichi-cli-oss.git
```

この場合、設定は環境変数で行ってください（作業フォルダの `.env` は読みません）。以降の例の `python rakuichi_cli.py` は `rakuichi-cli` に読み替えられます。

## コマンド一覧

| コマンド | 内容 | API |
| --- | --- | --- |
| `search` | 商品検索。キーワード、JAN コード、価格、送料などで絞り込む | IchibaItem/Search `20260701` |
| `lookup` | 商品ページの URL または `shop:code` から商品を取得（複数指定可） | 同上 |
| `ranking` | 売上ランキング（総合、ジャンル別、年代・性別） | IchibaItem/Ranking `20220601` |
| `genre` | ジャンルの親子関係（省略するとルート） | IchibaGenre/Search `20260401` |
| `raw` | 任意のエンドポイントを呼び、JSON をそのまま出力 | - |
| `keys` | 設定したキーの一覧。`--probe` で疎通確認 | - |

各コマンドのオプションは `python rakuichi_cli.py search --help` のように確認できます。API の版は `--api-version` で変えられます。

## 使い方

```bash
# 商品検索
python rakuichi_cli.py search 洗濯洗剤 詰め替え --max-price 3000 --postage-free
python rakuichi_cli.py search コーヒー --sort review-desc --hits 10

# JAN コードで検索（商品名に JAN が入っている商品だけに絞る）
python rakuichi_cli.py search --jan 4902102072625 --jan-strict

# 商品の単品照会（URL か shop:code を、実際の商品に置き換えてください）
python rakuichi_cli.py lookup "https://item.rakuten.co.jp/shop/code/" shop:code

# ランキング
python rakuichi_cli.py ranking --genre-id 100316
python rakuichi_cli.py ranking --age 30 --sex female

# JSON で受け取る
python rakuichi_cli.py --format json search コーヒー | jq '.items[].itemName'

# 複数ページをまとめて取得
python rakuichi_cli.py --format jsonl search マグカップ --all --max-pages 3

# 専用コマンドのない API を呼ぶ
python rakuichi_cli.py raw /ichibagt/api/IchibaAttribute/Search/20260401 genreId=201351
```

- API に JAN コード専用の検索はなく、`--jan` は JAN をキーワードとして検索します。商品名や説明文に JAN がない商品は見つかりません。
- `--sort` は `price` / `price-desc` / `review-desc` / `reviews-desc` / `updated-desc` などの短い名前で指定できます。`-itemPrice` のような API の値をそのまま使う場合は、`--sort=-itemPrice` のように `=` でつないでください。

## 共通オプション

コマンド名の前後どちらにも書けます。

| オプション | 内容 |
| --- | --- |
| `--format text\|json\|jsonl` | 出力形式（既定 `text`） |
| `--cooldown SEC` | リクエストの間隔（既定 1.5 秒） |
| `--timeout SEC` / `--retries N` | タイムアウト（既定 15 秒）/ 再試行の回数（既定 2 回） |
| `--origin URL` | 許可サイトを指定（`RAKUTEN_ORIGIN` より優先） |
| `--key N` / `--rotate-keys` | `RAKUTEN_ACCESS_KEY_1` のように番号を付けて複数のキーを設定したとき、N 番を使う / 順番に使う |
| `--quiet` / `--verbose` | 件数などの見出しを出さない / リクエスト URL を標準エラー出力に出す |

## 利用制限

短時間に多くのリクエストを送ると、API が 429 を返します。

- 既定では、同じキーのリクエストの間を 1.5 秒以上空けます。
- この間隔は 1 回のコマンド実行の中だけで守られます。複数を並行して動かす場合は、`--cooldown` を長くしてください。
- 429 や 5xx のときは、API が指定した秒数（指定がなければ 1 秒、2 秒…）だけ待って再試行します。60 秒を超える待ち時間を指定された場合は、待たずに終了します。

## 出力

`text` はタブ区切りで、`search` と `lookup` は次の順に 1 件 1 行で出ます。

```text
商品コード  価格  送料込/送料別  在庫/品切  ★評価(件数)  ショップ名  商品名
```

プログラムから使う場合は `--format json` を付けてください。`search` の出力は次の形です。

```json
{
  "ok": true,
  "count": 1234,
  "page": 1,
  "pageCount": 42,
  "pages_fetched": 1,
  "key": "#0",
  "items": [{"itemCode": "shop:code", "itemName": "...", "itemPrice": 980}]
}
```

- `items` の各項目は API の応答そのままです（`ranking` は順位の順に並べ直します）。応答の `postageFlag` は `0` が送料込み、`1` が送料別です。
- `--all` の途中でエラーになった場合も、取得済みの分は出力します。このとき `ok` は `false`、終了コードは 5 で、理由が `errors` に入ります。
- 何も取得できなかったエラーは `{"ok": false, "error": "auth", "message": "..."}` の形で出ます。引数エラーは標準エラー出力だけに出ます。
- アクセスキーはヘッダーで送り、URL には含めません。`keys` や `--verbose` では、アプリケーション ID の一部を伏せて表示します。
- API が返す `itemUrl` と `shopUrl` には、アプリケーション ID がそのまま含まれます（`?rafcid=` の部分）。結果を人に渡すときは注意してください。

## 終了コード

| 終了コード | 意味 |
| --- | --- |
| 0 | 正常終了 |
| 1 | API エラー（パラメータの誤りなど） |
| 2 | 引数エラー |
| 3 | 認証エラー（ID・キーが未設定または無効、許可 IP・許可サイトの制限） |
| 4 | 一時的な失敗（429 や 5xx、通信エラーで再試行しても成功しなかった） |
| 5 | 一部だけ取得できた |
| 6 | 結果が 0 件 |
| 130 | Ctrl-C で中断 |

## 構成

| パス | 役割 |
| --- | --- |
| `rakuichi_cli.py` | CLI 本体 |
| `tests/` | ユニットテスト |
| `pyproject.toml` | パッケージ定義（`rakuichi-cli` コマンドとバージョン） |
| `.github/workflows/test.yml` | GitHub Actions のユニットテスト（Python 3.10 / 3.12） |

## テスト

アプリケーション ID も外部との通信も不要です。

```bash
python -m pip install pytest
python -m pytest tests -q
```

## 開発・リリース

変更の進め方とリリース手順は [CONTRIBUTING.md](CONTRIBUTING.md) にまとめています。

## ライセンス

この CLI のソースコードと付属文書は [MIT License](LICENSE) で公開しています。

API と取得したデータの利用条件は、[楽天ウェブサービスの規約](https://webservice.rakuten.co.jp/guide/rule)を確認してください。この CLI を組み込んだサイトやアプリを公開する場合は、[クレジット表示](https://webservice.rakuten.co.jp/guide/credit)も必要です。

[Supported by Rakuten Developers](https://developers.rakuten.com/)
