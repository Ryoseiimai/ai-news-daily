#!/usr/bin/env python3
"""AIニュースを毎日集めて静的ページを作る。標準ライブラリだけで動く。

使い方: python3 build.py
  ANTHROPIC_API_KEY があれば、その日の「3行まとめ」を Claude で作る（無ければ見出しだけ）。
出力: site/index.html（最新の日）, site/YYYY-MM-DD.html（日ごと）, data/YYYY-MM-DD.json
"""
import html
import json
import os
import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
SITE, DATA = ROOT / "site", ROOT / "data"
WINDOW_HOURS = 36  # 前回の取得と少し重ねて、取りこぼしを減らす

FEEDS = [
    ("ITmedia AI+", "https://rss.itmedia.co.jp/rss/2.0/aiplus.xml", "ja"),
    ("Publickey", "https://www.publickey1.jp/atom.xml", "ja"),
    ("OpenAI", "https://openai.com/news/rss.xml", "en"),
    ("Google AI", "https://blog.google/technology/ai/rss/", "en"),
    ("Hugging Face", "https://huggingface.co/blog/feed.xml", "en"),
    ("TechCrunch AI", "https://techcrunch.com/category/artificial-intelligence/feed/", "en"),
    ("The Verge AI", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", "en"),
]
# Publickey はAI以外も多いので、この語を含む記事だけ残す
AI_WORDS = re.compile(r"AI|生成|LLM|GPT|Claude|Gemini|機械学習|エージェント|Copilot", re.I)
ATOM = "{http://www.w3.org/2005/Atom}"


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "ai-news-daily/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        return parsedate_to_datetime(s)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def strip_tags(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(s or ""))).strip()


def parse_feed(raw):
    root = ET.fromstring(raw)
    items = []
    for it in root.iter("item"):  # RSS 2.0
        items.append({
            "title": strip_tags(it.findtext("title")),
            "url": (it.findtext("link") or "").strip(),
            "date": parse_date(it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date")),
            "desc": strip_tags(it.findtext("description"))[:160],
        })
    for e in root.iter(f"{ATOM}entry"):  # Atom
        link = e.find(f"{ATOM}link[@rel='alternate']")
        if link is None:
            link = e.find(f"{ATOM}link")
        items.append({
            "title": strip_tags(e.findtext(f"{ATOM}title")),
            "url": link.get("href", "") if link is not None else "",
            "date": parse_date(e.findtext(f"{ATOM}published") or e.findtext(f"{ATOM}updated")),
            "desc": strip_tags(e.findtext(f"{ATOM}summary") or e.findtext(f"{ATOM}content"))[:160],
        })
    return items


def collect(now):
    since = now - timedelta(hours=WINDOW_HOURS)
    articles, errors = [], []
    for name, url, lang in FEEDS:
        try:
            items = parse_feed(fetch(url))
        except Exception as ex:  # 1つの取得元が落ちても全体は止めない
            errors.append(f"{name}: {type(ex).__name__}")
            continue
        for a in items:
            if not a["title"] or not a["url"] or a["date"] is None:
                continue
            if a["date"].tzinfo is None:
                a["date"] = a["date"].replace(tzinfo=timezone.utc)
            if a["date"] < since:
                continue
            if name == "Publickey" and not AI_WORDS.search(a["title"]):
                continue
            a.update(source=name, lang=lang, date=a["date"].astimezone(JST).isoformat())
            articles.append(a)
    seen, uniq = set(), []
    for a in sorted(articles, key=lambda x: x["date"], reverse=True):
        if a["url"] not in seen:
            seen.add(a["url"])
            uniq.append(a)
    return uniq, errors


def summarize(articles):
    """ANTHROPIC_API_KEY があるときだけ、日本語の3行まとめを作る。"""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key or not articles:
        return None
    lines = "\n".join(f"- [{a['source']}] {a['title']}" for a in articles[:60])
    body = json.dumps({
        "model": os.environ.get("SUMMARY_MODEL", "claude-sonnet-5-5"),
        "max_tokens": 600,
        "messages": [{"role": "user", "content":
            "次は今日のAI関連ニュースの見出しです。いちばん大事な動きを、日本語で3つ、"
            "1つ40字前後の箇条書きで書いてください。見出しに無いことは足さないでください。"
            "箇条書きの3行だけを返してください。\n\n" + lines}],
    }).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            text = json.load(r)["content"][0]["text"]
    except Exception as ex:
        print("まとめの作成に失敗:", type(ex).__name__)
        return None
    return [l.lstrip("-・* ").strip() for l in text.splitlines() if l.strip()][:3]


CSS = """
:root{--bg:#0f1115;--card:#171a21;--line:#262b36;--text:#e8eaf0;--sub:#9aa3b2;--accent:#7aa2ff}
@media (prefers-color-scheme: light){:root{--bg:#f6f7f9;--card:#fff;--line:#e3e6ec;--text:#16181d;--sub:#5b6472;--accent:#2f5fd0}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:16px/1.7 -apple-system,"Hiragino Sans","Noto Sans JP",sans-serif}
.wrap{max-width:820px;margin:0 auto;padding:32px 20px 64px}
header h1{font-size:28px;margin:0}header p{color:var(--sub);margin:4px 0 0}
.summary{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--accent);
border-radius:10px;padding:16px 20px;margin:24px 0}
.summary h2{font-size:15px;margin:0 0 8px;color:var(--accent)}.summary ol{margin:0;padding-left:20px}
.stats{display:flex;gap:8px;flex-wrap:wrap;margin:16px 0}
.chip{font-size:13px;border:1px solid var(--line);border-radius:999px;padding:2px 10px;color:var(--sub)}
.item{display:block;background:var(--card);border:1px solid var(--line);border-radius:10px;
padding:14px 18px;margin:10px 0;color:inherit;text-decoration:none}
.item:hover{border-color:var(--accent)}.item h3{font-size:17px;margin:0 0 4px;line-height:1.5}
.meta{font-size:13px;color:var(--sub)}.desc{font-size:14px;color:var(--sub);margin-top:4px}
.tag{font-size:11px;border:1px solid var(--accent);color:var(--accent);border-radius:4px;padding:0 5px;margin-right:6px}
nav{margin-top:40px;border-top:1px solid var(--line);padding-top:16px}nav a{color:var(--accent);margin-right:12px}
"""


def render(day, articles, summary, errors, all_days):
    e = html.escape
    counts = {}
    for a in articles:
        counts[a["source"]] = counts.get(a["source"], 0) + 1
    parts = [f"<!DOCTYPE html><html lang='ja'><head><meta charset='utf-8'>"
             f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
             f"<title>AIニュース {day}</title><style>{CSS}</style></head><body><div class='wrap'>",
             f"<header><h1>今日のAIニュース</h1><p>{day}（日本時間）・{len(articles)}本</p></header>"]
    if summary:
        parts.append("<section class='summary'><h2>3行まとめ</h2><ol>"
                     + "".join(f"<li>{e(s)}</li>" for s in summary) + "</ol></section>")
    parts.append("<div class='stats'>" + "".join(
        f"<span class='chip'>{e(k)} {v}</span>" for k, v in counts.items()) + "</div>")
    for a in articles:
        t = datetime.fromisoformat(a["date"]).strftime("%m/%d %H:%M")
        tag = "<span class='tag'>英語</span>" if a["lang"] == "en" else ""
        parts.append(f"<a class='item' href='{e(a['url'])}' target='_blank' rel='noopener'>"
                     f"<h3>{e(a['title'])}</h3><div class='meta'>{tag}{e(a['source'])}・{t}</div>"
                     + (f"<div class='desc'>{e(a['desc'])}</div>" if a["desc"] else "") + "</a>")
    if not articles:
        parts.append("<p>この期間の記事はありませんでした。</p>")
    if errors:
        parts.append(f"<p class='meta'>取得できなかった所: {e('、'.join(errors))}</p>")
    parts.append("<nav>過去の日: " + "".join(
        f"<a href='{d}.html'>{d}</a>" for d in all_days[:30]) + "</nav></div></body></html>")
    return "".join(parts)


def main():
    now = datetime.now(JST)
    day = now.strftime("%Y-%m-%d")
    articles, errors = collect(now)
    summary = summarize(articles)
    SITE.mkdir(exist_ok=True)
    DATA.mkdir(exist_ok=True)
    (DATA / f"{day}.json").write_text(json.dumps(
        {"day": day, "summary": summary, "errors": errors, "articles": articles},
        ensure_ascii=False, indent=1))
    days = sorted((p.stem for p in DATA.glob("*.json")), reverse=True)
    for d in days:  # 過去の日のページも、日付の一覧を新しくするため作り直す
        rec = json.loads((DATA / f"{d}.json").read_text())
        page = render(d, rec["articles"], rec["summary"], rec["errors"], days)
        (SITE / f"{d}.html").write_text(page)
        if d == days[0]:
            (SITE / "index.html").write_text(page)
    print(f"{day}: {len(articles)}本, 取得失敗 {errors or 'なし'}, まとめ {'あり' if summary else 'なし'}")


if __name__ == "__main__":
    main()
