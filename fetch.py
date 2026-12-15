"""発表依存度：各省庁の報道発表（RSSと本文）と、各報道機関のRSS（見出し・要約）を毎日集め、
記事の要約の8文字の並びが発表本文にどれだけ含まれるか（一致率）を測る。
- 記事の本文は取得しない。公開するのは見出し・一致率・リンク・取得時刻・指紋（SHA-256）・Wayback Machine の保存先だけ。
- 毎日の結果は docs/data/store.json.gz に積み上げる。"""
import datetime as dt
import gzip
import hashlib
import html as H
import json
import re
import time
import unicodedata
from collections import defaultdict
from urllib.parse import urljoin

from lib import oc

GOV = [("首相官邸", "https://www.kantei.go.jp/"), ("内閣府", "https://www.cao.go.jp/"), ("総務省", "https://www.soumu.go.jp/"),
       ("法務省", "https://www.moj.go.jp/"), ("外務省", "https://www.mofa.go.jp/mofaj/"), ("財務省", "https://www.mof.go.jp/"),
       ("文部科学省", "https://www.mext.go.jp/"), ("厚生労働省", "https://www.mhlw.go.jp/"), ("農林水産省", "https://www.maff.go.jp/"),
       ("経済産業省", "https://www.meti.go.jp/"), ("国土交通省", "https://www.mlit.go.jp/"), ("環境省", "https://www.env.go.jp/"),
       ("防衛省", "https://www.mod.go.jp/"), ("金融庁", "https://www.fsa.go.jp/"), ("消費者庁", "https://www.caa.go.jp/"),
       ("警察庁", "https://www.npa.go.jp/"), ("デジタル庁", "https://www.digital.go.jp/"), ("こども家庭庁", "https://www.cfa.go.jp/"),
       ("復興庁", "https://www.reconstruction.go.jp/"), ("気象庁", "https://www.jma.go.jp/"), ("国税庁", "https://www.nta.go.jp/")]
GOV_FEEDS = {"厚生労働省": ["https://www.mhlw.go.jp/stf/news.rdf"], "経済産業省": ["https://www.meti.go.jp/ml_index_release_atom.xml"],
             "総務省": ["https://www.soumu.go.jp/news.rdf"], "金融庁": ["https://www.fsa.go.jp/fsaNewsListAll_rss2.xml"]}
NEWS = [("NHK", "https://www3.nhk.or.jp/news/"), ("朝日新聞", "https://www.asahi.com/"), ("毎日新聞", "https://mainichi.jp/"),
        ("読売新聞", "https://www.yomiuri.co.jp/"), ("産経新聞", "https://www.sankei.com/"), ("日本経済新聞", "https://www.nikkei.com/"),
        ("東京新聞", "https://www.tokyo-np.co.jp/"), ("時事通信", "https://www.jiji.com/"), ("共同通信", "https://www.47news.jp/"),
        ("北海道新聞", "https://www.hokkaido-np.co.jp/"), ("西日本新聞", "https://www.nishinippon.co.jp/"), ("中日新聞", "https://www.chunichi.co.jp/"),
        ("TBS", "https://newsdig.tbs.co.jp/"), ("日本テレビ", "https://news.ntv.co.jp/"), ("テレビ朝日", "https://news.tv-asahi.co.jp/"),
        ("フジテレビ", "https://www.fnn.jp/"), ("ITmedia", "https://www.itmedia.co.jp/")]
NEWS_FEEDS = {"NHK": ["https://www.nhk.or.jp/rss/news/cat0.xml", "https://www.nhk.or.jp/rss/news/cat1.xml", "https://www.nhk.or.jp/rss/news/cat3.xml",
                      "https://www.nhk.or.jp/rss/news/cat4.xml", "https://www.nhk.or.jp/rss/news/cat5.xml"],
              "朝日新聞": ["https://www.asahi.com/rss/asahi/newsheadlines.rdf"], "毎日新聞": ["https://mainichi.jp/rss/etc/mainichi-flash.rss"]}
STORE = oc.OUT / "store.json.gz"
RECENT = oc.RAW / "cache" / "recent.json.gz"
KEEP_DAYS = 7
N = 8
HIGH = 0.5
MATCH = 0.15


def gz_load(p):
    if p.exists():
        try:
            with gzip.open(p, "rt", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:  # noqa
            oc.log("読めません", p, e)
    return {}


def gz_save(p, o):
    p.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(p, "wt", encoding="utf-8") as f:
        json.dump(o, f, ensure_ascii=False, separators=(",", ":"))


def clean(s):
    s = H.unescape(re.sub(r"(?s)<!\[CDATA\[(.*?)\]\]>", r"\1", s or ""))
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s)).strip()


def discover(home, known):
    feeds = list(known)
    try:
        html = oc.decode(oc.get(home, retries=1, timeout=30))
        for m in re.finditer(r"<link\b[^>]*>", html, re.I):
            t = m.group(0)
            if re.search(r"application/(rss|atom|rdf)\+xml", t, re.I):
                hm = re.search(r'href\s*=\s*["\']([^"\']+)', t, re.I)
                if hm:
                    u = urljoin(home, hm.group(1))
                    if u not in feeds:
                        feeds.append(u)
    except oc.DataError as e:
        oc.log("トップページを取得できません", home, e)
    return feeds


def date_of(s):
    s = (s or "").strip()
    for f in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M%z", "%Y-%m-%d"):
        try:
            d = dt.datetime.strptime(s.replace("Z", "+0000").replace("+09:00", "+0900"), f)
            if d.tzinfo:
                d = d.astimezone(dt.timezone(dt.timedelta(hours=9)))
            return d.date().isoformat()
        except ValueError:
            continue
    m = re.search(r"(20\d\d)[-/.](\d\d?)[-/.](\d\d?)", s)
    return "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3))) if m else ""


def items_of(feed_url):
    try:
        x = oc.decode(oc.get(feed_url, retries=1, timeout=30))
    except oc.DataError as e:
        oc.log("RSSを取得できません", feed_url, e)
        return []
    out = []
    for blk in re.findall(r"(?is)<(?:item|entry)\b.*?</(?:item|entry)>", x):
        def tag(*names):
            for n in names:
                m = re.search(r"(?is)<%s\b[^>]*>(.*?)</%s>" % (n, n), blk)
                if m:
                    return m.group(1)
            return ""
        link = clean(tag("link"))
        if not link:
            m = re.search(r'(?is)<link\b[^>]*href\s*=\s*["\']([^"\']+)', blk)
            link = m.group(1) if m else ""
        if not link:
            m = re.search(r'rdf:about\s*=\s*["\']([^"\']+)', blk)
            link = m.group(1) if m else ""
        out.append({"title": clean(tag("title")), "desc": clean(tag("description", "summary", "content", "content:encoded")),
                    "url": link.strip(), "date": date_of(clean(tag("pubDate", "dc:date", "updated", "published")))})
    return [o for o in out if o["url"].startswith("http") and o["title"]]


def grams(s):
    s = re.sub(r"[\s、。，．・「」『』（）()【】\[\]〈〉《》\"'：:；;!！?？…―ー−\-]", "", s)
    return {s[i:i + N] for i in range(max(0, len(s) - N + 1))}


def release_text(url):
    try:
        html = oc.decode(oc.get(url, retries=1, timeout=40))
    except oc.DataError:
        return ""
    html = re.sub(r"(?is)<(script|style|nav|header|footer|aside)\b.*?</\1>", " ", html)
    m = re.search(r"(?is)<main\b.*?</main>", html) or re.search(r'(?is)<div[^>]+(?:id|class)\s*=\s*["\'][^"\']*(?:contents|content|main)[^"\']*["\'].*', html)
    return clean(m.group(0) if m else html)[:30000]


def archive(url):
    """Wayback Machine に保存を依頼し、保存先URLを返す（失敗したら空）。"""
    try:
        r = oc._session.get("https://web.archive.org/save/" + url, timeout=90, allow_redirects=True)
        loc = r.headers.get("Content-Location") or ""
        if loc.startswith("/web/"):
            return "https://web.archive.org" + loc
        if "/web/" in r.url and r.status_code < 400:
            return r.url
    except Exception as e:  # noqa
        oc.log("保存依頼に失敗", url, e)
    return ""


def run():
    today = dt.date.today()
    cutoff = (today - dt.timedelta(days=KEEP_DAYS)).isoformat()
    recent = gz_load(RECENT) or {"rel": {}, "art": {}}
    store = gz_load(STORE)
    got_gov = got_news = 0
    for name, home in GOV:
        n0 = len(recent["rel"])
        for f in discover(home, GOV_FEEDS.get(name, [])):
            for it in items_of(f):
                d = it["date"] or today.isoformat()
                if d < cutoff or it["url"] in recent["rel"]:
                    continue
                txt = release_text(it["url"]) if not it["url"].lower().endswith(".pdf") else ""
                recent["rel"][it["url"]] = {"min": name, "title": it["title"], "date": d, "text": (it["title"] + " " + it["desc"] + " " + txt)[:30000]}
        got_gov += 1 if len(recent["rel"]) > n0 else 0
    for name, home in NEWS:
        n0 = len(recent["art"])
        for f in discover(home, NEWS_FEEDS.get(name, [])):
            for it in items_of(f):
                d = it["date"] or today.isoformat()
                if d < cutoff or it["url"] in recent["art"]:
                    continue
                raw = it["title"] + "\n" + it["desc"]
                recent["art"][it["url"]] = {"out": name, "title": it["title"], "desc": it["desc"], "date": d,
                                            "got": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                                            "sha": hashlib.sha256(raw.encode("utf-8")).hexdigest()}
        got_news += 1 if len(recent["art"]) > n0 else 0
    oc.log("新しく取れた省庁", got_gov, "報道機関", got_news, "発表", len(recent["rel"]), "記事", len(recent["art"]))
    recent["rel"] = {k: v for k, v in recent["rel"].items() if v["date"] >= cutoff}
    recent["art"] = {k: v for k, v in recent["art"].items() if v["date"] >= cutoff}
    gz_save(RECENT, recent)
    oc.check(len(recent["rel"]) > 20, "省庁の報道発表がほとんど取れていません(%d)" % len(recent["rel"]))

    rel_g = {u: (v, grams(v["text"])) for u, v in recent["rel"].items()}
    for u, a in recent["art"].items():
        ag = grams(a["title"] + a["desc"])
        if len(ag) < 15:
            continue
        ad = dt.date.fromisoformat(a["date"])
        best, bu = 0.0, None
        for ru, (rv, rg) in rel_g.items():
            if abs((dt.date.fromisoformat(rv["date"]) - ad).days) > 2:
                continue
            c = len(ag & rg) / len(ag)
            if c > best:
                best, bu = c, ru
        old = store.get(u, {})
        rec = {"out": a["out"], "title": a["title"], "date": a["date"], "got": a["got"], "sha": a["sha"], "score": round(best, 3),
               "has_desc": bool(a["desc"]), "arc": old.get("arc", "")}
        if bu and best >= MATCH:
            rv = recent["rel"][bu]
            rec.update({"rel": bu, "min": rv["min"], "rtitle": rv["title"]})
        store[u] = rec
    n_arc = 0
    for u, r in sorted(store.items(), key=lambda x: -x[1]["score"]):
        if n_arc >= 30 or r["score"] < HIGH:
            break
        if not r.get("arc"):
            r["arc"] = archive(u); n_arc += 1; time.sleep(10)
    gz_save(STORE, store)

    items = [dict(v, url=k) for k, v in store.items() if v.get("has_desc")]
    matched = [r for r in items if r.get("rel")]
    by = defaultdict(lambda: {"n": 0, "m": 0, "hi": 0, "s": 0.0})
    for r in items:
        x = by[r["out"]]; x["n"] += 1
        if r.get("rel"):
            x["m"] += 1; x["s"] += r["score"]; x["hi"] += 1 if r["score"] >= HIGH else 0
    orows = sorted(({"out": k, "avg": v["s"] / v["m"], "hi": v["hi"], "hirate": v["hi"] / v["n"], "m": v["m"], "n": v["n"]}
                    for k, v in by.items() if v["m"] >= 5), key=lambda r: -r["avg"])
    mm = defaultdict(lambda: {"hi": 0, "m": 0})
    for r in matched:
        x = mm[r["min"]]; x["m"] += 1; x["hi"] += 1 if r["score"] >= HIGH else 0
    mrows = sorted(({"min": k, "hi": v["hi"], "m": v["m"]} for k, v in mm.items()), key=lambda r: (-r["hi"], -r["m"]))
    top = sorted(matched, key=lambda r: -r["score"])[:1000]
    trows = [{"title": r["title"], "title_url": r["url"], "out": r["out"], "score": r["score"], "min": r["min"], "rtitle": r["rtitle"], "rtitle_url": r["rel"],
              "date": r["date"], "arc": "保存" if r.get("arc") else "", "arc_url": r.get("arc", ""), "sha": r["sha"][:16]} for r in top]
    days = sorted({r["date"] for r in items})
    meth = ("%s〜%s に各報道機関のRSSで配信された記事 %d 件（要約つき）と、各省庁の報道発表。記事の見出しと要約の8文字の並びのうち、"
            "前後2日以内の発表本文に含まれる割合（一致率）を測り、一致率%.0f%%以上を発表と対応する記事としました。") % (days[0] if days else "", days[-1] if days else "", len(items), MATCH * 100)
    meth_en = "News RSS items with summaries vs ministry press releases within 2 days; share of the item's 8-character sequences found in the release."
    ph = [{"out": "（集計中）"}]
    R = [
        {"id": "outlet", "tab": "報道機関別", "tab_en": "By outlet", "title": "発表と対応する記事の平均一致率（報道機関別）", "title_en": "Average overlap with press releases, by outlet",
         "rows": orows or ph, "share_label": "out", "share_value": "avg", "method": meth, "method_en": meth_en,
         "columns": [{"key": "out", "label": "報道機関", "label_en": "Outlet"}, {"key": "avg", "label": "平均一致率", "label_en": "Avg overlap", "type": "num", "fmt": "pct", "bar": True},
                     {"key": "hi", "label": "一致率50%以上の記事", "label_en": "Items 50%+", "type": "num"}, {"key": "hirate", "label": "全記事に占める割合", "label_en": "Share of all items", "type": "num", "fmt": "pct"},
                     {"key": "m", "label": "発表と対応した記事", "label_en": "Matched", "type": "num"}, {"key": "n", "label": "全記事", "label_en": "All items", "type": "num"}]},
        {"id": "items", "tab": "ほぼ発表どおりの記事", "tab_en": "Near-verbatim items", "title": "要約が発表と最も一致していた記事", "title_en": "Items whose summary most closely matches a release",
         "rows": trows or [{"title": "（集計中）"}], "share_label": "out", "share_value": "score", "method": meth + "要約の全文は掲載していません。指紋は取得時の見出しと要約のSHA-256（先頭16桁）です。",
         "method_en": meth_en, "chart": False,
         "columns": [{"key": "title", "label": "記事の見出し", "label_en": "Headline", "type": "link"}, {"key": "out", "label": "報道機関", "label_en": "Outlet"},
                     {"key": "score", "label": "一致率", "label_en": "Overlap", "type": "num", "fmt": "pct", "bar": True},
                     {"key": "rtitle", "label": "対応する発表", "label_en": "Press release", "type": "link"}, {"key": "min", "label": "省庁", "label_en": "Ministry"},
                     {"key": "date", "label": "日付", "label_en": "Date"}, {"key": "arc", "label": "保存", "label_en": "Archive", "type": "link"},
                     {"key": "sha", "label": "指紋", "label_en": "SHA-256"}]},
        {"id": "ministry", "tab": "省庁別", "tab_en": "By ministry", "title": "発表がほぼそのまま記事になった件数（省庁別）", "title_en": "Releases repeated near-verbatim, by ministry",
         "rows": mrows or [{"min": "（集計中）"}], "share_label": "min", "share_value": "hi", "method": meth, "method_en": meth_en,
         "columns": [{"key": "min", "label": "省庁", "label_en": "Ministry"}, {"key": "hi", "label": "一致率50%以上の記事", "label_en": "Items 50%+", "type": "num", "bar": True},
                     {"key": "m", "label": "対応した記事", "label_en": "Matched", "type": "num"}]},
    ]
    top_o = orows[0] if orows else None
    meta = {"data_period": "%s〜%s（毎日更新）" % (days[0], days[-1]) if days else "集計中",
            "headline": ("発表と対応する記事の平均一致率が最も高いのは%s（%.0f%%）。要約が発表と5割以上同じ記事は計%d件。" % (top_o["out"], top_o["avg"] * 100, sum(r["hi"] for r in orows)))
                        if top_o else "データを集めています（毎日更新）。",
            "headline_en": ("Highest average overlap: %s (%.0f%%)." % (top_o["out"], top_o["avg"] * 100)) if top_o else "Collecting data (updated daily).",
            "stats": [{"label": "集めた記事", "label_en": "Items", "value": len(items), "unit": "件"},
                      {"label": "発表と対応した記事", "label_en": "Matched", "value": len(matched), "unit": "件"},
                      {"label": "Wayback保存", "label_en": "Archived", "value": sum(1 for r in items if r.get("arc")), "unit": "件"}],
            "sources": [{"name": "各省庁の報道発表（RSS・本文）", "org": "各府省庁", "url": "https://www.e-gov.go.jp/", "license": "政府標準利用規約（第2.0版）等"},
                        {"name": "各報道機関が公開しているRSS（見出し・要約）", "org": "各報道機関", "url": "", "license": "見出し・リンクと一致率のみ掲載（要約本文は掲載しない）"},
                        {"name": "Wayback Machine", "org": "Internet Archive", "url": "https://web.archive.org/", "license": "記事の保存先"}]}
    search = [{"n": r["title"], "s": r["out"], "k": [["日付", r["date"]], ["一致率", "%.0f%%" % (r["score"] * 100)], ["省庁", r.get("min", "—")]]}
              for r in sorted(items, key=lambda r: -r["score"])[:20000]]
    oc.write(meta, R, search=search)


if __name__ == "__main__":
    oc.main(run)
