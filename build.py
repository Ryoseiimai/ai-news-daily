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
import time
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


def llm(prompt, max_tokens=4000):
    """文章を作るAIを呼ぶ。鍵のある物を Claude → Gemini → GitHub Models の順に使う（2026-12 時点で GitHub Models は応答が "OK" だけで使えなかった）。"""
    if os.environ.get("ANTHROPIC_API_KEY"):
        url = "https://api.anthropic.com/v1/messages"
        body = {"model": os.environ.get("SUMMARY_MODEL", "claude-sonnet-5-5"), "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}]}
        headers = {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"}
        pick = lambda r: r["content"][0]["text"]
    elif os.environ.get("GEMINI_API_KEY"):
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               + os.environ.get("GEMINI_MODEL", "gemini-flash-latest") + ":generateContent")
        body = {"contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"maxOutputTokens": max_tokens}}
        headers = {"x-goog-api-key": os.environ["GEMINI_API_KEY"]}
        pick = lambda r: r["candidates"][0]["content"]["parts"][0]["text"]
    elif os.environ.get("GITHUB_TOKEN"):
        url = "https://models.github.ai/inference/chat/completions"
        body = {"model": os.environ.get("GH_MODEL", "openai/gpt-4.1-mini"), "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}]}
        headers = {"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"]}
        pick = lambda r: r["choices"][0]["message"]["content"]
    else:
        return None
    headers["content-type"] = "application/json"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    for attempt in range(4):  # 503・429 など混雑のときは間をあけて最大4回
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return pick(json.load(r))
        except Exception as ex:
            print("AIの呼び出しに失敗:", type(ex).__name__, getattr(ex, "code", ""), f"({attempt + 1}回目)")
            time.sleep(10 * (attempt + 1))
    return None


def parse_json(text):
    m = re.search(r"\[.*\]", text or "", re.S)
    try:
        return json.loads(m.group(0)) if m else None
    except ValueError:
        return None


def translate(articles):
    """英語の記事の見出しと説明を日本語にする。元の見出しは title_en に残す。"""
    en = [a for a in articles if a["lang"] == "en" and "title_en" not in a]
    if not en:
        return
    src = [{"i": i, "title": a["title"], "desc": a["desc"]} for i, a in enumerate(en)]
    out = parse_json(llm(
        "次のJSON配列は英語のニュース記事の見出し(title)と説明(desc)です。"
        "報道機関の見出しとして自然な日本語に訳し、同じ形のJSON配列だけを返してください。"
        "固有名詞(会社名・製品名・人名)は原語のまま残してください。説明は80字以内にまとめてください。\n\n"
        + json.dumps(src, ensure_ascii=False)))
    if not out:
        return
    for row in out:
        try:
            a = en[int(row["i"])]
        except (KeyError, ValueError, IndexError, TypeError):
            continue
        if row.get("title"):
            a["title_en"], a["title"] = a["title"], row["title"]
            a["desc"] = row.get("desc") or a["desc"]


def summarize(articles):
    if not articles:
        return None
    lines = "\n".join(f"- [{a['source']}] {a['title']}" for a in articles[:60])
    text = llm("次は本日のAI関連ニュースの見出しです。最も重要な動きを3つ、日本語の常体で、"
               "1つ40字前後で書いてください。見出しに無いことは足さないでください。"
               "JSONの文字列配列(3要素)だけを返してください。\n\n" + lines, 4000)
    out = parse_json(text)
    return [str(x) for x in out][:3] if out else None


CATEGORIES = [  # 上から順に当てはめる。絵は site/img/<キー>.jpg（Codex で作ったオリジナル）
    ("policy", "規制・安全", r"規制|法案|法律|安全|リスク|議員|政府|当局|訴訟|著作権|regulat|law|safety|risk|court|lawsuit|ban"),
    ("business", "企業・資金", r"資金|調達|買収|提携|売上|収益|株|投資|新興|revenue|funding|raise|acqui|deal|startup|IPO|invest"),
    ("model", "モデル・製品", r"発表|リリース|公開|提供開始|新機能|モデル|launch|release|model|GPT|Gemini|Claude|Llama|update"),
    ("research", "研究", r"研究|論文|研究者|実験|research|paper|study|scientist"),
]


def categorize(a):
    text = a["title"] + " " + a.get("title_en", "")
    for key, label, pat in CATEGORIES:
        if re.search(pat, text, re.I):
            return key, label
    return "general", "話題"


SITE_NAME = "濱野AIニュース"
WEEK = "月火水木金土日"

CSS = """
:root{--paper:#fbfaf7;--ink:#14171c;--sub:#5d636d;--rule:#d9d5cc;--navy:#1b2a44;--gold:#9a7b3f}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);
font:16px/1.85 "Hiragino Mincho ProN","Yu Mincho","Noto Serif JP",serif}
.wrap{max-width:860px;margin:0 auto;padding:40px 24px 72px}
.mast{text-align:center;border-top:3px double var(--navy);border-bottom:1px solid var(--navy);padding:22px 0 14px}
.mast .kicker{font:600 12px/1 "Hiragino Sans","Noto Sans JP",sans-serif;letter-spacing:.35em;color:var(--gold)}
.mast h1{font-size:44px;letter-spacing:.12em;margin:10px 0 6px;color:var(--navy);font-weight:700}
.dateline{display:flex;justify-content:space-between;font:13px/1.6 "Hiragino Sans","Noto Sans JP",sans-serif;
color:var(--sub);border-bottom:1px solid var(--rule);padding:8px 2px;margin-bottom:28px}
.brief{border:1px solid var(--navy);padding:18px 24px 14px;margin-bottom:36px;background:#fff}
.brief h2,.sec{font:700 13px/1 "Hiragino Sans","Noto Sans JP",sans-serif;letter-spacing:.3em;color:var(--navy);margin:0 0 12px}
.brief ol{margin:0;padding-left:1.4em}.brief li{margin:4px 0;font-size:17px}
.sec{border-bottom:2px solid var(--navy);padding-bottom:10px;margin:0 0 4px}
.item{display:block;padding:18px 0;border-bottom:1px solid var(--rule);color:inherit;text-decoration:none}
.item:hover h3{color:var(--navy);text-decoration:underline;text-underline-offset:4px}
.item h3{font-size:20px;line-height:1.55;margin:0 0 6px;font-weight:700}
.meta{font:12.5px/1.6 "Hiragino Sans","Noto Sans JP",sans-serif;color:var(--sub);letter-spacing:.04em}
.meta b{color:var(--navy);font-weight:600}
.desc{font-size:15px;color:#3a3f47;margin-top:6px}
.orig{font:italic 13px/1.5 Georgia,"Times New Roman",serif;color:var(--sub);margin-top:4px}
.note{font:12.5px/1.6 "Hiragino Sans","Noto Sans JP",sans-serif;color:var(--sub);margin-top:20px}
nav{margin-top:44px;border-top:3px double var(--navy);padding-top:14px;
font:13px/2 "Hiragino Sans","Noto Sans JP",sans-serif;color:var(--sub)}
nav a{color:var(--navy);margin-right:14px}
footer{margin-top:24px;text-align:center;font:12px/1.6 "Hiragino Sans","Noto Sans JP",sans-serif;color:var(--sub)}
@media (max-width:600px){.mast h1{font-size:32px}.item h3{font-size:18px}.dateline{flex-direction:column}}
.hero{display:block;color:inherit;text-decoration:none;margin:0 0 30px}
.hero img{width:100%;height:320px;object-fit:contain;background:#f8f6f1;border:1px solid var(--rule);display:block}
.hero h3{font-size:27px;line-height:1.5;margin:14px 0 6px}
.item{display:flex;gap:20px;align-items:flex-start}.item .txt{flex:1;min-width:0}
.thumb{width:150px;aspect-ratio:3/2;object-fit:cover;border:1px solid var(--rule);flex:none;margin-top:4px}
.cat{display:inline-block;font:600 11px/1 "Hiragino Sans","Noto Sans JP",sans-serif;letter-spacing:.15em;
color:var(--paper);background:var(--navy);padding:4px 8px;margin-right:8px;vertical-align:1px}
@media (max-width:600px){.thumb{width:96px}.hero h3{font-size:21px}}
"""


def render(day, articles, summary, errors, all_days):
    e = html.escape
    d = datetime.strptime(day, "%Y-%m-%d")
    jday = f"{d.year}年{d.month}月{d.day}日（{WEEK[d.weekday()]}）"
    srcs = sorted({a["source"] for a in articles})
    parts = [f"<!DOCTYPE html><html lang='ja'><head><meta charset='utf-8'>"
             f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
             f"<title>{SITE_NAME}　{jday}</title><style>{CSS}</style></head><body><div class='wrap'>",
             f"<header class='mast'><div class='kicker'>DAILY AI BRIEFING</div><h1>{SITE_NAME}</h1></header>",
             f"<div class='dateline'><span>{jday}　朝刊</span><span>掲載 {len(articles)} 本・{len(srcs)} 媒体</span></div>"]
    if summary:
        parts.append("<section class='brief'><h2>本日の要点</h2><ol>"
                     + "".join(f"<li>{e(s)}</li>" for s in summary) + "</ol></section>")
    def card(a, hero=False):
        t = datetime.fromisoformat(a["date"]).strftime("%-m月%-d日 %H:%M")
        key, label = categorize(a)
        lang = "（英語記事・訳）" if a.get("title_en") else ("（英語記事）" if a["lang"] == "en" else "")
        img = f"<img class='{'' if hero else 'thumb'}' src='img/{key}.jpg' alt='' loading='lazy'>"
        txt = (f"<h3>{e(a['title'])}</h3><div class='meta'><span class='cat'>{label}</span>"
               f"<b>{e(a['source'])}</b>　{t}　{lang}</div>"
               + (f"<div class='desc'>{e(a['desc'])}</div>" if a["desc"] else "")
               + (f"<div class='orig'>{e(a['title_en'])}</div>" if a.get("title_en") else ""))
        if hero:
            return f"<a class='hero' href='{e(a['url'])}' target='_blank' rel='noopener'>{img}{txt}</a>"
        return f"<a class='item' href='{e(a['url'])}' target='_blank' rel='noopener'><div class='txt'>{txt}</div>{img}</a>"

    if articles:
        parts.append("<h2 class='sec'>本日の主な記事</h2>")
        parts.append(card(articles[0], hero=True))
        parts.append("<h2 class='sec'>記事一覧</h2>")
        parts.extend(card(a) for a in articles[1:])
    if not articles:
        parts.append("<p>本日の掲載記事はありません。</p>")
    if errors:
        parts.append(f"<p class='note'>取得できなかった媒体: {e('、'.join(errors))}</p>")
    parts.append("<nav>バックナンバー　" + "".join(
        f"<a href='{x}.html'>{x}</a>" for x in all_days[:30]) + "</nav>"
        "<footer>英語記事の見出しと説明はAIによる翻訳です。挿絵は分野を表すイメージです。正確な内容は各記事の原文をご確認ください。</footer>"
        "</div></body></html>")
    return "".join(parts)


def main():
    now = datetime.now(JST)
    day = now.strftime("%Y-%m-%d")
    articles, errors = collect(now)
    translate(articles)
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
