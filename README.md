# Tech News RSS

Apple・AI・テクノロジー系ニュースをまとめて読む RSS リーダー。

- GitHub Actions が 30 分ごとにフィードを取得し、GitHub Pages に公開します。
- 既読状態やフィルタ設定は各端末のブラウザ（localStorage）に保存されます。
- サイトの追加・削除は `feeds.txt` を編集して push してください。
- テック・Apple 系サイトの記事でも、タイトルが AI の話題（生成AI・ChatGPT・Claude など）なら AI タブにも表示します。判定は `fetch.py` の `AI_RE` です。
- Bluesky のアカウントは、URL 欄を `bsky:ハンドル名`（例 `bsky:markgurman.bsky.social`）にして、カテゴリを `bsky` にすると追加できます。リポストと返信は除き、本人の投稿だけを表示します。

## ローカルで見る

```sh
python3 fetch.py --open
```
