#!/usr/bin/env python3
"""Apple / AI / テック系の RSS をまとめて取得し、data.js と data.json を書き出す。

使い方: python3 fetch.py          （取得のみ）
        python3 fetch.py --open   （取得後にブラウザで開く）
フィードの追加・削除は feeds.txt を編集する。
"""
import html
import json
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
PER_FEED = 40      # 1 フィードあたりの最大件数
DESC_LEN = 220     # 概要の最大文字数

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "rss1": "http://purl.org/rss/1.0/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "media": "http://search.yahoo.com/mrss/",
    "content": "http://purl.org/rss/1.0/modules/content/",
}


# セール・値引き紹介（アフィリエイト目的）や PR 記事をタイトルで見分ける。
# 本文の購入リンクだけで判定すると、ふつうのレビューやニュースまで消えるのでタイトルで判定する。
# 英語の "deal" や "sale" は「契約」「販売開始」のニュースにも使われるので、値引き記事らしい形だけに絞る。
# 製品の価格。「Bitcoin drops to $80,000」のような相場ニュースを除くため、1 万ドル未満に限る
PRICE = r"\$(\d{1,4}|\d,\d{3})(\.\d\d)?(?![\d,])"
DEAL_RE = re.compile("|".join([
    # 日本語
    r"セール", r"特価", r"ブラックフライデー", r"サイバーマンデー", r"プライムデー", r"お買い得", r"お得",
    r"クーポン", r"ポイント\d+倍", r"\d+\s*[%％]\s*(オフ|OFF|off|割引)", r"安い[!！]", r"(【|\[)PR(】|\])", r"^PR[:：]",
    r"(?-i:SALE)", r"円オフ", r"割引価格", r"半額",
    # 英語
    r"\bdeals?:", r"\b(best|top|weekend|today's|daily)\b.{0,40}\bdeals\b", r"\bdeals? (on|of the)\b",
    r"\$[\d,.]+ off\b", r"\b\d+% off\b", r"\bsave (\$|up to|big)", r"\b(record|all-time)[- ]low\b",
    r"\blowest price\b", r"\bprice drop\b", r"\bfor just \$\d", r"\bcoupons?\b",
    r"\b(coupon|promo|discount) codes?\b",
    # 「Black Friday」だけだと売上などのニュースも含むので、セール記事らしい言葉が続くものに限る
    r"\b(black friday|cyber monday|prime day|holiday)\b.{0,30}\b(deals?|picks|sales?|pricing|discounts?|bargains?)\b",
    r"\bsponsored\b",
    # 製品の値下がり
    r"\b(drops?|dropped|dips?|dipped|plunges?|plunged) to (a )?(new )?(record|under " + PRICE + "|" + PRICE + ")",
    r"\bslash(es|ed)?\b.{0,60}" + PRICE,
    # 「$1,049 の … deal」のように価格と deal が並ぶもの（「$10B deal」のような契約ニュースは除く）
    PRICE + r"(?! ?(billion|million|trillion|bn\b|[mbk]\b)).{0,40}\bdeal\b",
]), re.I)


def is_deal(title):
    return bool(DEAL_RE.search(title))


# テック・Apple 系フィードの記事のうち、タイトルが AI の話題のものは AI タブにも出す。
# 日本語の文字も \w 扱いなので「OpenAIが」では \b が効かない。前後が英数字でないことで単語の切れ目とみなす
_W = r"(?<![A-Za-z0-9])(?:{})(?![A-Za-z])"
AI_RE = re.compile("|".join([
    _W.format(r"(?-i:AI|AGI|LLMs?)|GPT-?\d|GPTs|ChatGPT"),
    r"生成\s*AI", r"人工知能", r"機械学習", r"深層学習", r"大規模言語モデル",
    _W.format(r"OpenAI|Anthropic|Claude|Gemini|Copilot|Grok|DeepSeek|Llama|Mistral|Perplexity|Sora|Midjourney|Hugging ?Face|xAI"),
    _W.format(r"Apple Intelligence|machine learning|deep learning|neural networks?|chatbots?|large language models?"),
]), re.I)


def is_ai(title):
    return bool(AI_RE.search(title))


def load_feeds():
    feeds = []
    for line in (ROOT / "feeds.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|", 4)]
        if len(parts) != 5 or not all(parts):
            print(f"  ! feeds.txt の書式が正しくない行を飛ばしました: {line}")
            continue
        fid, cat, lang, name, url = parts
        feeds.append({"id": fid, "cat": cat, "lang": lang, "name": name, "url": url})
    return feeds


def text(el, path):
    if el is None:
        return ""
    found = el.find(path, NS)
    return (found.text or "").strip() if found is not None and found.text else ""


def strip_html(s):
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def first_img(s):
    m = re.search(r"<img[^>]+src=[\"']([^\"']+)[\"']", s or "", re.I)
    return html.unescape(m.group(1)) if m else ""


def parse_date(s):
    if not s:
        return 0
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        d = None
    if d is None:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return 0
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp())


def image_of(item, raw_html):
    for path in ("media:thumbnail", "media:content", "media:group/media:content",
                 "media:group/media:thumbnail"):
        el = item.find(path, NS)
        if el is not None and el.get("url"):
            if el.tag.endswith("content") and el.get("medium") not in (None, "image") \
                    and not re.search(r"\.(jpe?g|png|webp|gif)", el.get("url"), re.I):
                continue
            return el.get("url")
    enc = item.find("enclosure")
    if enc is not None and (enc.get("type") or "").startswith("image"):
        return enc.get("url")
    return first_img(raw_html)


def parse(xml_bytes):
    """記事の一覧と、サイトのトップページ URL（アイコン表示用）を返す。"""
    root = ET.fromstring(xml_bytes)
    out = []
    tag = root.tag.lower()
    if tag.endswith("feed"):  # Atom
        home = next((l.get("href", "") for l in root.findall("atom:link", NS)
                     if l.get("rel") in (None, "alternate")), "")
        for e in root.findall("atom:entry", NS):
            link = ""
            for l in e.findall("atom:link", NS):
                if l.get("rel") in (None, "alternate"):
                    link = l.get("href", "")
                    break
            raw = text(e, "atom:summary") or text(e, "atom:content")
            out.append({
                "t": strip_html(text(e, "atom:title")), "l": link, "raw": raw,
                "ts": parse_date(text(e, "atom:published") or text(e, "atom:updated")),
                "img": image_of(e, raw),
            })
    else:
        home = text(root, "channel/link") or text(root, "rss1:channel/rss1:link")
        items = root.findall("channel/item") or root.findall("rss1:item", NS)
        for it in items:
            raw = (text(it, "content:encoded") or text(it, "description")
                   or text(it, "rss1:description"))
            out.append({
                "t": strip_html(text(it, "title") or text(it, "rss1:title")),
                "l": text(it, "link") or text(it, "rss1:link") or text(it, "guid"),
                "raw": raw,
                "ts": parse_date(text(it, "pubDate") or text(it, "dc:date")),
                "img": image_of(it, raw),
            })
    return out, home


BSKY_API = "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"


def bsky_segments(record):
    """投稿本文を、リンク部分（facet）を完全な URL に置き換えた区切りの列にする。

    facet の位置は UTF-8 のバイト単位で指定されるので、バイト列で切り出す。
    戻り値: [[文字列, リンク先 or ""], ...]
    """
    text_ = record.get("text") or ""
    raw = text_.encode("utf-8", "replace")

    def snap(i):  # UTF-8 の文字の途中なら、その文字の先頭まで戻す
        while 0 < i < len(raw) and (raw[i] & 0xC0) == 0x80:
            i -= 1
        return i

    links = []
    for f in record.get("facets") or []:
        try:
            uri = next((x.get("uri") for x in f.get("features", [])
                        if x.get("$type") == "app.bsky.richtext.facet#link"), None)
            idx = f.get("index") or {}
            start, end = idx.get("byteStart"), idx.get("byteEnd")
        except AttributeError:
            continue
        if not (uri and isinstance(uri, str) and isinstance(start, int) and isinstance(end, int)):
            continue
        start, end = snap(start), snap(end) if end < len(raw) else end
        if 0 <= start < end <= len(raw):
            links.append((start, end, uri))
    segs, pos = [], 0
    for start, end, uri in sorted(links):
        if start < pos:
            continue
        if start > pos:
            segs.append([raw[pos:start].decode("utf-8", "ignore"), ""])
        segs.append([raw[start:end].decode("utf-8", "ignore"), uri])
        pos = end
    if pos < len(raw):
        segs.append([raw[pos:].decode("utf-8", "ignore"), ""])
    return segs


def bsky_embed(embed):
    """投稿に付いた画像やリンクカードから、サムネイルとリンク先を取り出す。"""
    out = {"img": "", "x": "", "xt": ""}
    if not embed:
        return out
    t = embed.get("$type", "")
    if t == "app.bsky.embed.recordWithMedia#view":
        return bsky_embed(embed.get("media"))
    if t == "app.bsky.embed.images#view" and embed.get("images"):
        out["img"] = embed["images"][0].get("thumb", "")
    elif t == "app.bsky.embed.external#view":
        ext = embed.get("external") or {}
        out.update(img=ext.get("thumb", ""), x=ext.get("uri", ""), xt=ext.get("title", ""))
    elif t == "app.bsky.embed.video#view":
        out["img"] = embed.get("thumbnail", "")
    return out


def fetch_bsky(handle):
    """Bluesky の公開 API から、リポストと返信を除いた本人の投稿を取得する。"""
    q = urllib.parse.urlencode({"actor": handle, "filter": "posts_no_replies", "limit": 40})
    data = json.loads(download(f"{BSKY_API}?{q}"))
    out, avatar = [], ""
    for row in data.get("feed", []):
        if row.get("reason"):  # リポスト
            continue
        post = row["post"]
        author = post.get("author", {})
        avatar = avatar or author.get("avatar", "")
        rec = post.get("record", {})
        rkey = post["uri"].rsplit("/", 1)[-1]
        segs = bsky_segments(rec)
        out.append({
            "t": "".join(s for s, _ in segs).strip(), "seg": segs,
            "l": f"https://bsky.app/profile/{author.get('handle', handle)}/post/{rkey}",
            "raw": "", "ts": parse_date(rec.get("createdAt", "")),
            "lk": post.get("likeCount", 0), "rp": post.get("repostCount", 0),
            **bsky_embed(post.get("embed")),
        })
    return out, f"https://bsky.app/profile/{handle}", avatar


def download(url):
    """URL の中身を取得する。

    curl は --max-time で「全体で 25 秒」と打ち切れるので、データを少しずつ
    送り続けて終わらないサイトがあっても、更新全体が止まらない。
    curl が無い環境だけ urllib を使う。
    """
    try:
        r = subprocess.run(["curl", "-sSfL", "-A", UA, "--max-time", "25", "--max-filesize", "20000000", url],
                           capture_output=True, timeout=40)
    except FileNotFoundError:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.read()
    if r.returncode != 0 or not r.stdout:
        msg = r.stderr.decode("utf-8", "replace").strip() or f"curl exit {r.returncode}"
        raise OSError(msg)
    return r.stdout


def fetch(feed):
    """戻り値: (feed, 記事の一覧, トップページ URL, アイコン URL, エラー)"""
    try:
        if feed["url"].startswith("bsky:"):
            entries, home, avatar = fetch_bsky(feed["url"][5:])
            return feed, entries, home, avatar, None
        try:
            entries, home = parse(download(feed["url"]))
        except ET.ParseError:
            # 転送が途中で切れて XML が壊れることがあるので 1 回だけ取り直す
            time.sleep(3)
            entries, home = parse(download(feed["url"]))
        for e in entries:
            e["l"] = urllib.parse.urljoin(feed["url"], e["l"]) if e["l"] else ""
            e["img"] = urllib.parse.urljoin(feed["url"], e["img"]) if e["img"] else ""
        home = urllib.parse.urljoin(feed["url"], home) if home else feed["url"]
        return feed, entries, home, "", None
    except Exception as e:  # noqa: BLE001 — 1 つの失敗で全体を止めない
        return feed, [], "", "", f"{type(e).__name__}: {e}"[:160]


def write_opml(feeds):
    """feeds.txt の内容を、他の RSS リーダーに読み込める OPML として書き出す。"""
    labels = {"apple": "Apple", "ai": "AI", "tech": "テック", "bsky": "Bluesky"}
    a = lambda v: html.escape(v, quote=True)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<opml version="2.0">',
             '  <head><title>Tech News RSS</title></head>', "  <body>"]
    for cat, label in labels.items():
        lines.append(f'    <outline text="{label}" title="{label}">')
        for f in feeds:
            if f["cat"] == cat:
                url = f["url"]
                if url.startswith("bsky:"):  # Bluesky はプロフィールごとに RSS がある
                    url = f"https://bsky.app/profile/{url[5:]}/rss"
                lines.append(f'      <outline type="rss" text="{a(f["name"])}" '
                             f'title="{a(f["name"])}" xmlUrl="{a(url)}"/>')
        lines.append("    </outline>")
    lines += ["  </body>", "</opml>", ""]
    (ROOT / "feeds.opml").write_text("\n".join(lines), encoding="utf-8")


def main():
    feeds = load_feeds()
    write_opml(feeds)
    now = int(datetime.now(timezone.utc).timestamp())
    items, meta = [], []
    skipped = 0
    print("フィードを取得中...")
    with ThreadPoolExecutor(max_workers=12) as ex:
        for feed, entries, home, avatar, err in ex.map(fetch, feeds):
            ok = err is None and len(entries) > 0
            meta.append({k: feed[k] for k in ("id", "cat", "lang", "name")} |
                        {"ok": ok, "n": len(entries), "err": err or "",
                         "home": home, "av": avatar})
            print(f"  {'✓' if ok else '✗'} {feed['name']} ({feed['cat']}) "
                  f"{len(entries) if ok else err or '0 件'}")
            entries.sort(key=lambda x: x["ts"], reverse=True)
            for e in entries[:PER_FEED]:
                media_only = "seg" in e and e.get("img")  # 本文のない Bluesky の画像投稿
                if not e["l"] or not (e["t"] or media_only):
                    continue
                if "seg" not in e and is_deal(e["t"]):  # セール・PR 記事は載せない
                    skipped += 1
                    continue
                desc = strip_html(e["raw"])
                if len(desc) > DESC_LEN:
                    desc = desc[:DESC_LEN].rstrip() + "…"
                ts = e["ts"] if 0 < e["ts"] <= now + 3600 else now
                item = {"f": feed["id"], "t": e["t"], "l": e["l"], "d": desc,
                        "img": e["img"] or "", "ts": ts}
                if feed["cat"] in ("apple", "tech") and is_ai(e["t"]):
                    item["ai"] = 1  # AI タブにも表示する
                for k in ("seg", "lk", "rp", "x", "xt"):  # Bluesky の投稿だけが持つ項目
                    if k in e:
                        item[k] = e[k]
                items.append(item)

    # 同じ URL の重複を除く（新しい方を残す）
    items.sort(key=lambda x: x["ts"], reverse=True)
    # AI フィードにも載っていた記事は、残した方が別カテゴリでも AI タブに出す
    cat_of = {m["id"]: m["cat"] for m in meta}
    seen, uniq = {}, []
    for it in items:
        if it["l"] in seen:
            kept = seen[it["l"]]
            if (cat_of[it["f"]] == "ai" or it.get("ai")) and cat_of[kept["f"]] in ("apple", "tech"):
                kept["ai"] = 1
            continue
        seen[it["l"]] = it
        uniq.append(it)

    data = {"generated": now, "feeds": meta, "items": uniq}
    js = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    js = js.encode("utf-8", "replace").decode("utf-8")
    (ROOT / "data.json").write_text(js, encoding="utf-8")
    (ROOT / "data.js").write_text(f"window.FEED_DATA={js};\n", encoding="utf-8")
    okn = sum(m["ok"] for m in meta)
    print(f"完了: {okn}/{len(meta)} フィード, {len(uniq)} 件（セール・PR 記事 {skipped} 件を除外）")

    if "--open" in sys.argv:
        import webbrowser
        webbrowser.open((ROOT / "index.html").as_uri())


if __name__ == "__main__":
    main()
