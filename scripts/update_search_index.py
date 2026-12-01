#!/usr/bin/env python3
"""Baut search-index.json aus den Live-Listen der Website.

Liest /artikel, /posts und /posts/archiv (HTML). Optionale Zusatz-Artikel
stehen in data/search-artikel-extra.txt (eine URL oder ein /artikel/x-…-Slug
pro Zeile), damit neue oder wieder aufgenommene Artikel schon im Index sind,
bevor sie in der Artikelliste stehen.

Posts ohne Nischenbegriff (Elon Musk, Tesla, SpaceX, xAI usw.) werden
weggelassen. Trifft der Filter auf den Kurztext nicht, holt das Skript den
Volltext einmal von fxtwitter (ohne X-API, ohne Token). Fehlt auch der,
bleibt der Post vorsichtshalber drin.

Schreibt search-index.json nur, wenn sich der Inhalt gegenüber der
vorherigen Datei geändert hat (generated_at zählt nicht).
Bei Fehlern bleibt die alte Datei stehen.
"""
from __future__ import annotations

import html
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from nischenfilter import ist_nischen_post  # noqa: E402

SITE = "https://cybergigafactory.grok.me"
UA = "Cybergiga-search-index/1.0 (https://github.com/cybergigafactory/Cybergiga-Tracker-data)"
ARTIKEL_LIST = f"{SITE}/artikel"
POST_LISTS = [f"{SITE}/posts", f"{SITE}/posts/archiv"]
OUT = ROOT / "search-index.json"
EXTRA = ROOT / "data" / "search-artikel-extra.txt"
SLEEP = 0.2
TIMEOUT = 30

LIST_CARD_RE = re.compile(
    r'<article class="flex flex-col gap-4 border-b[^"]*">(.*?)</article>',
    re.S,
)
DATE_RE = re.compile(
    r"(\d{1,2})\.\s*(Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember)\s*(\d{4})"
)
MONATE = {
    "Januar": "01", "Februar": "02", "März": "03", "April": "04",
    "Mai": "05", "Juni": "06", "Juli": "07", "August": "08",
    "September": "09", "Oktober": "10", "November": "11", "Dezember": "12",
}
POST_ID_RE = re.compile(r"https://x\.com/[^/]+/status/(\d+)")
# Karten im Stream: Datum, Titel, Teaser, Link
POST_CARD_RE = re.compile(
    r'<p class="font-display text-\[11px\] tracking-nav text-muted">([^<]+)</p>'
    r'\s*<h3[^>]*>(.*?)</h3>\s*<p class="mt-2 line-clamp-4[^"]*">([^<]*)</p>'
    r'.*?<a href="(https://x\.com/[^"]+/status/\d+)"',
    re.S,
)
SLUG_RE = re.compile(r"(?:/artikel/)?x-(\d+)")
TITLE_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S)
META_DATE_RE = re.compile(
    r'<p class="mt-3 font-display text-\[11px\] tracking-nav text-muted">([^<]+)</p>'
)
ARTICLE_BODY_RE = re.compile(
    r'<article class="prose[^"]*">(.*?)</article>',
    re.S,
)
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def log(msg: str) -> None:
    print(msg, flush=True)


def fetch(url: str, timeout: int = TIMEOUT) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return raw.decode("utf-8", errors="replace")


def strip_html(raw: str) -> str:
    t = re.sub(r"<br\s*/?>", "\n", raw, flags=re.I)
    t = re.sub(r"</p>", "\n", t, flags=re.I)
    t = TAG_RE.sub(" ", t)
    t = html.unescape(t)
    return WS_RE.sub(" ", t).strip()


def parse_de_date(s: str) -> str | None:
    m = DATE_RE.search(s or "")
    if not m:
        return None
    d, mon, y = m.group(1), m.group(2), m.group(3)
    return f"{y}-{MONATE[mon]}-{int(d):02d}"


def fingerprint(payload: dict) -> str:
    items = payload.get("items") or []
    slim = [
        {
            "id": it.get("id"),
            "typ": it.get("typ"),
            "title": it.get("title"),
            "date": it.get("date"),
            "teaser": it.get("teaser"),
            "url": it.get("url"),
            "body": it.get("body"),
        }
        for it in items
    ]
    return json.dumps({"items": slim}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def load_extra_slugs() -> list[str]:
    if not EXTRA.exists():
        return []
    slugs = []
    for line in EXTRA.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        m = SLUG_RE.search(line)
        if m:
            slugs.append(f"x-{m.group(1)}")
    return slugs


def extract_div_inner(html: str, class_name: str) -> str:
    needle = f'class="{class_name}"'
    at = html.find(needle)
    if at < 0:
        return ""
    open_tag = html.rfind("<div", 0, at)
    i = html.find(">", at) + 1
    depth = 1
    j = i
    while j < len(html) and depth:
        nxt_open = html.find("<div", j)
        nxt_close = html.find("</div>", j)
        if nxt_close < 0:
            return html[i:]
        if nxt_open != -1 and nxt_open < nxt_close:
            depth += 1
            j = nxt_open + 4
        else:
            depth -= 1
            if depth == 0:
                return html[i:nxt_close]
            j = nxt_close + 6
    return html[i:]


def parse_listed_artikel(html: str) -> list[dict]:
    out = []
    seen: set[str] = set()
    for block in LIST_CARD_RE.findall(html):
        href = re.search(r'href="(/artikel/[^"]+)"', block)
        if not href:
            continue
        path = href.group(1)
        slug = path.rstrip("/").split("/")[-1]
        if slug in seen:
            continue
        seen.add(slug)
        title_m = re.search(r'<h3[^>]*>\s*<a href="/artikel/[^"]+"[^>]*>(.*?)</a>', block, re.S)
        teaser_m = re.search(r'<p class="mt-1 line-clamp-2[^"]*">(.*?)</p>', block, re.S)
        out.append({
            "slug": slug,
            "path": path,
            "title": strip_html(title_m.group(1)) if title_m else slug,
            "date": parse_de_date(block) or "",
            "teaser": strip_html(teaser_m.group(1)) if teaser_m else "",
        })
    return out


def article_page(slug: str) -> dict:
    url = f"{SITE}/artikel/{slug}"
    html = fetch(url)
    title_m = TITLE_RE.search(html)
    title = strip_html(title_m.group(1)) if title_m else slug
    header = html[: html.find("<h1")] if "<h1" in html else html[:4000]
    date = parse_de_date(header) or parse_de_date(html) or ""
    teaser_m = re.search(
        r'<p class="mt-5 text-base leading-relaxed text-muted">(.*?)</p>',
        html,
        re.S,
    )
    body_html = extract_div_inner(html, "article-body")
    body = strip_html(body_html) if body_html else ""
    teaser = strip_html(teaser_m.group(1)) if teaser_m else ""
    if not teaser:
        teaser = body[:280]
    aid = slug[2:] if slug.startswith("x-") else ""
    if not aid:
        xm = POST_ID_RE.search(html)
        aid = xm.group(1) if xm else slug
    return {
        "id": aid,
        "typ": "artikel",
        "title": title,
        "date": date,
        "teaser": teaser,
        "body": body,
        "url": f"/artikel/{slug}",
    }


def parse_posts(html: str) -> list[dict]:
    items = []
    seen = set()
    for m in POST_CARD_RE.finditer(html):
        date_raw, title_html, teaser_html, href = m.groups()
        mid = POST_ID_RE.search(href)
        if not mid:
            continue
        pid = mid.group(1)
        if pid in seen:
            continue
        seen.add(pid)
        items.append({
            "id": pid,
            "typ": "post",
            "title": strip_html(title_html),
            "date": parse_de_date(date_raw) or "",
            "teaser": strip_html(teaser_html),
            "body": "",
            "url": href.split("?")[0],
        })
    return items


def fxtwitter_text(post_id: str) -> str:
    url = f"https://api.fxtwitter.com/cybergigafacto1/status/{post_id}"
    try:
        raw = fetch(url, timeout=20)
        data = json.loads(raw)
        tweet = (data.get("tweet") or data.get("status") or {})
        text = tweet.get("text") or tweet.get("full_text") or ""
        # quoted / note
        if isinstance(tweet.get("quote"), dict):
            text += "\n" + (tweet["quote"].get("text") or "")
        return text.strip()
    except Exception as exc:  # noqa: BLE001
        log(f"  fxtwitter {post_id}: {exc}")
        return ""


def filter_post(item: dict) -> tuple[bool, str]:
    ok, hits = ist_nischen_post(item.get("title"), item.get("teaser"), item.get("body"))
    if ok:
        return True, ",".join(hits[:4])
    extra = fxtwitter_text(item["id"])
    if extra:
        item["body"] = extra
        # besserer Titel, wenn der Listen-Titel abgeschnitten ist
        first = extra.splitlines()[0].strip() if extra else ""
        if first and 24 <= len(first) <= 100:
            item["title"] = first
        ok, hits = ist_nischen_post(item.get("title"), item.get("teaser"), extra)
        if ok:
            return True, "fxtwitter:" + ",".join(hits[:4])
        return False, "kein Nischenbegriff (Volltext)"
    # Kein Volltext: nicht still entfernen (Kurztexte sind oft abgeschnitten)
    log(f"  Post {item['id']}: Filter ohne Volltext unsicher, bleibt im Index")
    return True, "unsicher-ohne-volltext"


def content_equal(path: Path, payload: dict) -> bool:
    if not path.exists():
        return False
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    return fingerprint(old) == fingerprint(payload)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT), help="Pfad zur Indexdatei")
    return ap.parse_args()


def main() -> int:
    global OUT
    args = parse_args()
    OUT = Path(args.out)
    log(f"Lese Artikelliste {ARTIKEL_LIST}")
    try:
        list_html = fetch(ARTIKEL_LIST)
    except Exception as exc:
        log(f"FEHLER Artikelliste: {exc}")
        return 1
    listed = parse_listed_artikel(list_html)
    slugs = [it["slug"] for it in listed]
    extras = [s for s in load_extra_slugs() if s not in slugs]
    log(f"  {len(slugs)} in der Liste, {len(extras)} extra")

    items: list[dict] = []
    errors = 0
    for i, slug in enumerate(slugs + extras, 1):
        try:
            art = article_page(slug)
            items.append(art)
            log(f"  [{i}/{len(slugs)+len(extras)}] artikel {slug} {art['date']} {art['title'][:60]}")
        except Exception as exc:
            errors += 1
            log(f"  FEHLER {slug}: {exc}")
        time.sleep(SLEEP)
    if errors and errors > max(2, (len(slugs) + len(extras)) // 10):
        log(f"FEHLER: zu viele Artikel-Fehler ({errors}), alte Datei bleibt")
        return 1

    posts: list[dict] = []
    seen_posts: set[str] = set()
    for url in POST_LISTS:
        log(f"Lese {url}")
        try:
            html = fetch(url)
        except Exception as exc:
            log(f"FEHLER {url}: {exc}")
            return 1
        for p in parse_posts(html):
            if p["id"] in seen_posts:
                continue
            seen_posts.add(p["id"])
            posts.append(p)
        time.sleep(SLEEP)

    kept_posts = []
    dropped = []
    for p in posts:
        keep, reason = filter_post(p)
        if keep:
            kept_posts.append(p)
            log(f"  post {p['id']} behalten ({reason})")
        else:
            dropped.append((p, reason))
            log(f"  post {p['id']} entfernt: {p['title'][:70]} [{reason}]")

    items.extend(kept_posts)
    # neueste zuerst
    items.sort(key=lambda it: it.get("date") or "", reverse=True)

    payload = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "live-listen+extra-slugs",
        "counts": {
            "artikel": sum(1 for it in items if it["typ"] == "artikel"),
            "posts": sum(1 for it in items if it["typ"] == "post"),
            "posts_entfernt": len(dropped),
        },
        "items": items,
    }

    if content_equal(OUT, payload):
        log(f"Keine Änderung ({payload['counts']}), Datei bleibt")
        return 0
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log(f"Geschrieben {OUT}  artikel={payload['counts']['artikel']} posts={payload['counts']['posts']} entfernt={payload['counts']['posts_entfernt']}")
    for p, reason in dropped:
        log(f"  entfernt {p['date']} {p['id']}: {p['title'][:80]} ({reason})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
