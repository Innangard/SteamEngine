import json, math, os, re, sqlite3, sys, threading, time
from collections import Counter
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from whoosh import index, scoring
from whoosh.qparser import MultifieldParser, PlusMinusPlugin, FuzzyTermPlugin, OrGroup, AndGroup
from data import open_db, load_games, pagerank, APP_RE

PORT = 8000
PER_PAGE, MAX_PER_PAGE = 10, 100

DB_PATH = sys.argv[1] if len(sys.argv) > 1 else next(
    (p for p in ("crawl.db", "crawl_data/crawl.db", "crawler/crawl_data/crawl.db") if os.path.isfile(p)), "crawl.db")
INDEX_DIR = "../crawler/index_dir"


t0 = time.time()
db = open_db(DB_PATH)
GAMES, page_ids = load_games(db)

#first folder with a Whoosh index
SEARCH_DIRS = ("index_dir", "crawler/index_dir", "indexdir", "index", ".")
INDEX_DIR = INDEX_DIR or next((d for d in SEARCH_DIRS if os.path.isdir(d) and index.exists_in(d)), None)
if not INDEX_DIR:
    sys.exit(f"No Whoosh index found in {', '.join(SEARCH_DIRS)}. Set INDEX_DIR in mock_server.py.")
ix = index.open_dir(INDEX_DIR)

#match each Whoosh doc to a game by url, app id or page id
app_of_page = {uid: aid for aid, uids in page_ids.items() for uid in uids}
def app_id_of(fields):
    for value in fields.values():
        m = APP_RE.search(str(value))
        if m and int(m.group(1)) in GAMES:
            return int(m.group(1))
    for name, value in fields.items():
        if str(value).isdigit():
            if "page" not in name and int(value) in GAMES:
                return int(value)
            if int(value) in app_of_page:
                return app_of_page[int(value)]
    return None

with ix.reader() as reader:
    APP_ID = {docnum: aid for docnum, fields in reader.iter_docs() if (aid := app_id_of(fields)) is not None}

#search every text field, title/tags fields for Search in
text_fields = [name for name, f in ix.schema.items() if f.format and f.scorable]
title = [f for f in text_fields if "title" in f.lower() or f.lower() == "name"]
tags = [f for f in text_fields if "tag" in f.lower()]
FIELDS = {"all": text_fields, "title_tags": (title + tags) or text_fields, "title": title or text_fields}

#compute PageRank once, then load it from disk
if not os.path.isfile("pagerank.json"):
    print("Computing PageRank from the edges table (first start only)...")
    with open("pagerank.json", "w") as f:
        json.dump({str(a): v for a, v in pagerank(db, GAMES, page_ids).items()}, f)
saved = json.load(open("pagerank.json"))
PAGERANK = {int(a): v for a, v in saved.get("scaled", saved).items()}
for g in GAMES.values():
    g["pagerank"] = PAGERANK.get(g["id"], 0.0)
PR_BY_DOC = {docnum: PAGERANK.get(aid, 0.0) for docnum, aid in APP_ID.items()}

#average share of reviews per playtime bucket
def bucket_average(lists):
    out = []
    for i in range(max((len(x) for x in lists), default=0)):
        vals = [x[i] for x in lists if i < len(x) and x[i] is not None]
        out.append(sum(vals) / len(vals) if vals else None)
    return out


AVG_SHARE = bucket_average([g["_share"] for g in GAMES.values()])
BUCKET_LABELS = max((g["_labels"] for g in GAMES.values()), key=len, default=[])

#all reviews by playtime, for the front page chart
OVERVIEW = {"games": len(GAMES), "labels": BUCKET_LABELS,
            "pos": [sum(g["_pos"][i] for g in GAMES.values() if i < len(g["_pos"])) for i in range(len(BUCKET_LABELS))],
            "neg": [sum(g["_neg"][i] for g in GAMES.values() if i < len(g["_neg"])) for i in range(len(BUCKET_LABELS))]}

#200 most common tags, alphanumeric
spelling = {t.lower(): t for g in GAMES.values() for t in g["tags"]}
natural = lambda t: [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", t)]
TAG_COUNTS = sorted(([spelling[k], n] for k, n in Counter(k for g in GAMES.values() for k in g["_tagset"]).most_common(200)),
                    key=lambda tn: natural(tn[0]))

print(f"Loaded {len(GAMES)} games ({sum(aid in page_ids for aid in GAMES)} with pages) in {time.time() - t0:.1f}s")
print(f"Whoosh index in {os.path.abspath(INDEX_DIR)}: {ix.doc_count()} documents, {len(APP_ID)} matched to games; "
      f"searching {', '.join(FIELDS['all'])}")


class PageRankWeighting(scoring.BM25F):
    use_final = True

    def __init__(self, mode):
        super().__init__()
        self.mode = mode

    def final(self, searcher, docnum, score):
        pagerank = PR_BY_DOC.get(docnum, 0.0)
        return pagerank if self.mode == "pagerank" else score * (1 + pagerank)


def outside_quotes(q, change):
    parts = re.split(r'("[^"]*")', q)
    return "".join(p if p.startswith('"') else change(p) for p in parts)


def to_whoosh(q, fields, match):
    q = outside_quotes(q, lambda p: re.sub(r"\b(and|or|not)\b", lambda m: m.group(1).upper(), p, flags=re.I))
    group = AndGroup if match == "all" else OrGroup.factory(0.9)
    parser = MultifieldParser(FIELDS[fields], ix.schema, group=group)
    parser.add_plugin(PlusMinusPlugin())
    parser.add_plugin(FuzzyTermPlugin())
    return parser.parse(q)


def typed_words(q):
    terms = [re.findall(r"\w+", p) for p in re.findall(r'"([^"]*)"', q)]
    skip_next = False
    for tok in re.findall(r"(?<![\w-])-?\w+", re.sub(r'"[^"]*"', " ", q)):
        if tok.upper() in ("AND", "OR", "NOT"):
            skip_next = tok.upper() == "NOT"
        elif not tok.startswith("-") and not skip_next:
            terms.append([tok])
        else:
            skip_next = False
    return [t for t in terms if t], bool(re.search(r"\bOR\b", q, re.I))


def text_scores(q, fields, case, rank, match):
    weighting = scoring.BM25F() if rank == "bm25" else PageRankWeighting(rank)
    with ix.searcher(weighting=weighting) as searcher:
        results = searcher.search(to_whoosh(q, fields, match), limit=None)
        best_hit = {} #keep each game's best doc
        for h in results:
            aid = APP_ID.get(h.docnum)
            if aid is not None and h.score > best_hit.get(aid, -1):
                best_hit[aid] = h.score
        hits = list(best_hit.items())
    if case: #Whoosh ignores case, so check the raw text
        terms, has_or = typed_words(q)
        regexes = [re.compile(r"(?<!\w)" + r"\W+".join(map(re.escape, words))) for words in terms]
        need = all if match == "all" and not has_or else any
        where = lambda g: g["title"] + "\n" + " ".join(g["tags"]) + ("\n" + g["_text"] if fields == "all" else "")
        hits = [(aid, sc) for aid, sc in hits if not regexes or need(r.search(where(GAMES[aid])) for r in regexes)]
    best = max((sc for _, sc in hits), default=0) or 1
    return {aid: sc / best for aid, sc in hits}


#results are (game, text score, score, boosted)
SORTS = {
    "score":   lambda r: -r[2],
    "pct":     lambda r: (-r[0]["pct"], -r[0]["total"]),
    "reviews": lambda r: -r[0]["total"],
    "engage":  lambda r: (-r[0]["engage"], -r[0]["total"]),
    "title":   lambda r: r[0]["title"].lower(),
}


def search(p):
    t0 = time.time()
    num = lambda key, default: float(p.get(key) or default)
    q = p.get("q", "")
    w, t, s = num("w", 0), num("t", 0.9), num("s", 0.2)
    boost = p.get("boost") == "1"
    want_tags = {x.lower() for x in p.get("tags", "").split(",") if x}
    company = p.get("company", "").strip().lower()
    min_reviews, min_pct, min_engage = num("min_reviews", 0), num("min_pct", 0), num("min_engage", 0)
    per_page = max(1, min(int(num("per_page", PER_PAGE)), MAX_PER_PAGE))

    rank = p.get("rank") if p.get("rank") in ("pagerank", "bm25", "both") else "pagerank"
    fields = p.get("fields") if p.get("fields") in FIELDS else "all"
    has_query = bool(q.strip())
    match = "all" if p.get("match") == "all" else "any"
    scores = text_scores(q, fields, p.get("case") == "1", rank, match) if has_query else {}
    results = []
    for g in (GAMES[i] for i in scores) if has_query else GAMES.values():
        if (g["total"] < min_reviews or g["pct"] < min_pct or g["engage"] < min_engage
                or not want_tags <= g["_tagset"] #tags are ANDed
                or company not in g["_company"]):
            continue
        #no search words = rank by PageRank
        text = scores.get(g["id"], 0.0) if has_query else g["pagerank"]
        score = (1 - w) * text + w * g["quality"]
        boosted = boost and g["pct"] >= t
        results.append((g, text, score * (1 + s) if boosted else score, boosted))
    results.sort(key=SORTS.get(p.get("sort"), SORTS["score"]))

    pages_n = max(1, math.ceil(len(results) / per_page))
    page = max(1, min(int(num("page", 1)), pages_n))
    shown = results[(page - 1) * per_page: page * per_page]

    #mini graphs: % positive vs matches when searching, review share vs average otherwise
    if has_query:
        mode, key = "quality", "_bpct"
        average = bucket_average([r[0]["_bpct"] for r in results])
    else:
        mode, key, average = "playtime", "_share", AVG_SHARE
    rows = [{k: v for k, v in g.items() if not k.startswith("_")} | {"text": tx, "score": sc, "boosted": b, "bars": g[key]}
            for g, tx, sc, b in shown]
    return {"total": len(results), "page": page, "per_page": per_page, "pages": pages_n,
            "took_ms": round((time.time() - t0) * 1000, 1), "results": rows,
            "rank": rank if has_query else "pagerank",
            "spark": {"mode": mode, "labels": BUCKET_LABELS, "average": average}}


try:
    from howlongtobeatpy import HowLongToBeat
except ImportError:
    HowLongToBeat = None
try:
    HLTB = json.load(open("hltb_cache.json"))
except (OSError, ValueError):
    HLTB = {}
hltb_lock = threading.Lock()


def hltb_times(aid):
    key = str(aid)
    cached = key in HLTB and (HLTB[key] is None or isinstance(HLTB[key], dict))
    if not cached and HowLongToBeat:
        try:
            results = HowLongToBeat().search(GAMES[aid]["title"]) or []
        except Exception:
            return None #network error, retry next time
        r = max(results, key=lambda e: e.similarity, default=None)
        hrs = lambda x: round(x, 1) if x else None
        with hltb_lock:
            HLTB[key] = ({"main": hrs(r.main_story), "extra": hrs(r.main_extra), "complete": hrs(r.completionist)}
                         if r and r.similarity >= 0.6 else None)
            with open("hltb_cache.json", "w") as f:
                json.dump(HLTB, f)
    t = HLTB.get(key)
    return t if isinstance(t, dict) and any(t.values()) else None


def histogram(aid):
    g = GAMES[aid]
    d = {"title": g["title"], "labels": g["_labels"], "pos": g["_pos"], "neg": g["_neg"]}
    times = hltb_times(aid)
    if times:
        d["times"], d["marks"] = times, {}
        for k, h in times.items():
            for i, b in enumerate(g["_buckets"] if h else []):
                lo, hi = b.get("min_hours") or 0, b.get("max_hours")
                if hi is None or lo <= h < hi: #500h+ has no top, use its centre
                    d["marks"][k] = round(i if hi is None else i - 0.5 + (h - lo) / (hi - lo), 3)
                    break
    return d


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        try:
            if u.path == "/api/search":
                return self.send_json(search({k: v[0] for k, v in parse_qs(u.query).items()}))
            if u.path == "/api/tags":
                return self.send_json(TAG_COUNTS)
            if u.path == "/api/overview":
                return self.send_json(OVERVIEW)
            if u.path.startswith("/api/histogram/"):
                aid = int(u.path.rsplit("/", 1)[1])
                return self.send_json(histogram(aid) if aid in GAMES else {"error": "unknown app_id"},
                                      200 if aid in GAMES else 404)
        except (ValueError, sqlite3.Error) as e:
            return self.send_json({"error": str(e)}, 400)
        if u.path == "/":
            self.path = "/index.html"
        super().do_GET()

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print(f"Open http://localhost:{PORT}")
    try:
        ThreadingHTTPServer(("", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")