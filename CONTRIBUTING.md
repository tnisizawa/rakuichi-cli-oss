# 開発とリリースの手順

rakuichi-cli の変更・リリースの進め方です。使い方は [README](README.md) を見てください。

## 変更の進め方

main には直接 push せず、ブランチを切って Pull Request を出します。

1. ブランチを作って変更する
2. テストを実行する（手順は [README のテスト](README.md#テスト)。アプリケーション ID も外部との通信も不要です）
3. Pull Request を作る。GitHub Actions が Python 3.10 / 3.12 でテストを実行します
4. チェックが通ったら main にマージする

Issue や Pull Request に、アプリケーション ID やアクセスキーを含む URL やログを貼らないでください。

## バージョン

バージョンは `pyproject.toml` の `version` だけに書きます。

| 変更の内容 | 上げる桁 | 例 |
| --- | --- | --- |
| バグ修正・文書の修正 | 3桁目 | 0.1.0 → 0.1.1 |
| コマンドやオプションの追加・変更 | 2桁目 | 0.1.1 → 0.2.0 |

1.0.0 になるまでは、2桁目を上げる変更でコマンドの使い方が変わることがあります。変わる場合は Release のノートに書いてください。

## リリース手順

1. `pyproject.toml` の `version` を上げる Pull Request を作る
2. チェックが通ったらマージする
3. main を最新にして、タグと GitHub Release を作る

   ```bash
   git switch main && git pull --ff-only
   gh release create vX.Y.Z --target main --title "vX.Y.Z" --notes-file release-notes.md
   ```

   `release-notes.md` には、変わったことと、既存の使い方に影響があるかを書きます。

タグ名は `v` + `pyproject.toml` の version です。タグを先に打たず、必ずバージョンを上げるマージの後で作ります。
