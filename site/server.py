import json
import math
import os
import re
import sys
import threading
import time
from collections import Counter
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from whoosh import index, scoring
from whoosh.qparser import MultifieldParser, PlusMinusPlugin, FuzzyTermPlugin, OrGroup, AndGroup

from data import open_db, load_games, pagerank, find_db, tags_from_text, company_from_text, APP_RE
import pages

PORT         = 8000
PER_PAGE     = 10
MAX_PER_PAGE = 100

# Folder this file lives in, so the server can be started from SteamEngine/ or site/
SCRIPT_DIR    = os.path.dirname(os.path.abspath(__file__))
# The Whoosh index built by crawler/build_index.py
INDEX_DIR     = os.path.normpath(os.path.join(SCRIPT_DIR, "..", "crawler", "index_dir"))
PAGERANK_FILE = os.path.join(SCRIPT_DIR, "pagerank.json")
HLTB_FILE     = os.path.join(SCRIPT_DIR, "hltb_cache.json")

#  LOAD THE DATA
start_time = time.time()

db = open_db(find_db())
GAMES, page_ids = load_games(db)
if not (os.path.isdir(INDEX_DIR) and index.exists_in(INDEX_DIR)):
    sys.exit(f"No Whoosh index in {INDEX_DIR}. Set INDEX_DIR in server.py.")
ix = index.open_dir(INDEX_DIR)

#  SORT THE INDEX DOCUMENTS
# Sort every document into a game (APP_ID) or a plain page (PAGES), both keyed by Whoosh doc number
APP_ID = {}
PAGES  = {}
with ix.reader() as reader:
    for docnum, fields in reader.iter_docs():
        # a store page address like /app/620/ says which game it belongs to
        match = APP_RE.search(fields.get("url", ""))
        if match and int(match.group(1)) in GAMES:
            g = GAMES[int(match.group(1))]
            # tags and developer / publisher come from the page text, from the page with the most tags
            text = fields.get("content", "")
            tags = tags_from_text(text)
            if len(tags) > len(g["tags"]) or not g["_company"]:
                g["_company"] = company_from_text(text)
            if len(tags) > len(g["tags"]):
                g["tags"]    = tags
                g["_tagset"] = {t.lower() for t in tags}
            APP_ID[docnum] = g["id"]
            continue
        PAGES[docnum] = {
            "kind":    "page",
            "id":      f"p{docnum}",
            "title":   (fields.get("title") or fields["url"])[:120],
            "url":     fields["url"],
            "_uid":    int(fields["page_id"]),     # page_id is the page's id in crawl.db
            "total":   0,
            "pct":     0.0,
            "quality": 0.0,
            "engage":  0.0,
        }

# Which index fields each "Search in" choice uses
FIELDS = {
    "all":        ["title", "content"],
    "title_tags": ["title"],     # the index has no tags field, so this searches titles
    "title":      ["title"],
}

#  PAGERANK
# Worked out once on the first start, then read back from pagerank.json
saved = {}
if os.path.isfile(PAGERANK_FILE):
    with open(PAGERANK_FILE) as f:
        saved = json.load(f)
if "pages" not in saved:
    print("Computing PageRank from the edges table (first start only)...")
    ranks = pagerank(db, GAMES, page_ids)
    saved = {
        "games": {str(aid): r for aid, r in ranks["games"].items()},
        "pages": {str(uid): r for uid, r in ranks["pages"].items()},
    }
    with open(PAGERANK_FILE, "w") as f:
        json.dump(saved, f)

GAME_RANK = {int(aid): r for aid, r in saved["games"].items()}
PAGE_RANK = {int(uid): r for uid, r in saved["pages"].items()}

for g in GAMES.values():
    g["pagerank"] = GAME_RANK.get(g["id"], 0.0)
for item in PAGES.values():
    item["pagerank"] = PAGE_RANK.get(item["_uid"], 0.0)

#  TOTALS FOR THE MINI GRAPHS AND TAG LIST
# Average of each position across many lists, skipping None
def bucket_average(lists):
    longest = max((len(x) for x in lists), default=0)
    out = []
    for i in range(longest):
        values = [x[i] for x in lists if i < len(x) and x[i] is not None]
        out.append(sum(values) / len(values) if values else None)
    return out

AVG_SHARE     = bucket_average([g["_share"] for g in GAMES.values()])
BUCKET_LABELS = max((g["_labels"] for g in GAMES.values()), key=len, default=[])

# Sort "4X" and "2D" like a person would, numbers by value
def natural(text):
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", text)]

# The 200 most common tags as [tag, count], in A-Z order
spelling = {}          # lowercase tag -> how the store spells it
counts   = Counter()   # lowercase tag -> number of games with it
for g in GAMES.values():
    for t in g["tags"]:
        spelling[t.lower()] = t
    for t in g["_tagset"]:
        counts[t] += 1

TAG_COUNTS = []
for t, n in counts.most_common(200):
    TAG_COUNTS.append([spelling[t], n])
TAG_COUNTS.sort(key=lambda pair: natural(pair[0]))

with_pages = sum(aid in page_ids for aid in GAMES)
print(f"Loaded {len(GAMES)} games ({with_pages} with pages) in {time.time() - start_time:.1f}s")
print(f"Whoosh index in {os.path.abspath(INDEX_DIR)}: {ix.doc_count()} documents, {len(APP_ID)} matched to games, "
      f"{len(PAGES)} other pages; searching {', '.join(FIELDS['all'])}")

#  SEARCH
# Apply change() to the parts of the query that aren't inside "quotes"
def outside_quotes(q, change):
    parts = re.split(r'("[^"]*")', q)
    return "".join(part if part.startswith('"') else change(part) for part in parts)

# Whoosh only knows AND / OR / NOT in capitals, so "horror and puzzle" -> "horror AND puzzle"
def capitalize_operators(part):
    for word in ("and", "or", "not"):
        part = re.sub(r"\b" + word + r"\b", word.upper(), part, flags=re.I)
    return part

# Hyphenated words like sci-fi become "sci-fi", otherwise the minus would mean "not fi"
def quote_hyphenated(part):
    return re.sub(r"(?<![\w-])(\w+(?:-\w+)+)", r'"\1"', part)

# Turn the typed query into a Whoosh query. "any" = range (OR), "all" = point (AND)
def to_whoosh(q, fields, match):
    q = outside_quotes(q, capitalize_operators)
    q = outside_quotes(q, quote_hyphenated)

    group  = AndGroup if match == "all" else OrGroup.factory(0.9)
    parser = MultifieldParser(FIELDS[fields], ix.schema, group=group)
    parser.add_plugin(PlusMinusPlugin())
    parser.add_plugin(FuzzyTermPlugin())
    return parser.parse(q)

# The words and phrases the user wants (not the -excluded ones), and whether they used OR
def typed_words(q):
    terms     = [re.findall(r"\w+", phrase) for phrase in re.findall(r'"([^"]*)"', q)]
    skip_next = False
    for word in re.findall(r"(?<![\w-])-?\w+", re.sub(r'"[^"]*"', " ", q)):
        if word.upper() in ("AND", "OR", "NOT"):
            skip_next = word.upper() == "NOT"
        elif not word.startswith("-") and not skip_next:
            terms.append([word])
        else:
            skip_next = False
    used_or = bool(re.search(r"\bOR\b", q, re.I))
    return [t for t in terms if t], used_or

# The game or page a search key belongs to. Games use their app id as the key, other pages use "p<docnum>"
def item_of(key):
    if isinstance(key, int):
        return GAMES[key]
    return PAGES[int(key[1:])]

# Search Whoosh and return {key: 0..1 BM25 text relevance}, the best match scores 1
def text_scores(q, fields, case, match):
    with ix.searcher(weighting=scoring.BM25F()) as searcher:
        best_score = {}
        best_doc   = {}
        # a game can have several documents, keep its best one
        for hit in searcher.search(to_whoosh(q, fields, match), limit=None):
            key = APP_ID.get(hit.docnum, f"p{hit.docnum}")
            if hit.score > best_score.get(key, -1):
                best_score[key] = hit.score
                best_doc[key]   = hit.docnum

        # Whoosh ignores case, so Match case checks the raw text again
        if case:
            terms, used_or = typed_words(q)
            regexes = [re.compile(r"(?<!\w)" + r"\W+".join(map(re.escape, words))) for words in terms]
            need    = all if match == "all" and not used_or else any

            def text_of(key):
                stored = searcher.stored_fields(best_doc[key])
                return " ".join(str(v) for name, v in stored.items() if name in FIELDS[fields])

            best_score = {key: score for key, score in best_score.items()
                          if not regexes or need(r.search(text_of(key)) for r in regexes)}

    top = max(best_score.values(), default=0) or 1
    return {key: score / top for key, score in best_score.items()}

# Mix text relevance with PageRank the way "Rank by" asks, scaled so the best match scores 1
#   bm25     = text relevance only
#   pagerank = PageRank only (the search words just decide what matches)
#   both     = text relevance, nudged up by PageRank
def rank_scores(relevance, rank):
    ranked = {}
    for key, text in relevance.items():
        pagerank = item_of(key)["pagerank"]
        if rank == "bm25":
            ranked[key] = text
        elif rank == "pagerank":
            ranked[key] = pagerank
        else:
            ranked[key] = text * (1 + pagerank)

    top = max(ranked.values(), default=0) or 1
    for key in ranked:
        ranked[key] = ranked[key] / top
    return ranked

# Sort options, each result is (item, text score, final score, boosted)
SORTS = {
    "score":   lambda r: -r[2],
    "pct":     lambda r: (-r[0]["pct"], -r[0]["total"]),
    "reviews": lambda r: -r[0]["total"],
    "engage":  lambda r: (-r[0]["engage"], -r[0]["total"]),
    "title":   lambda r: r[0]["title"].lower(),
}

# Answer /api/search. p holds the URL parameters
def search(p):
    started = time.time()

    def number(key, default):
        return float(p.get(key) or default)

    q           = p.get("q", "")
    has_query   = bool(q.strip())
    w           = number("w", 0)
    t           = number("t", 0.9)
    s           = number("s", 0.2)
    boost       = p.get("boost") == "1"
    case        = p.get("case") == "1"
    want_tags   = {x.lower() for x in p.get("tags", "").split(",") if x}
    company     = p.get("company", "").strip().lower()
    min_reviews = number("min_reviews", 0)
    min_pct     = number("min_pct", 0)
    min_engage  = number("min_engage", 0)
    per_page    = max(1, min(int(number("per_page", PER_PAGE)), MAX_PER_PAGE))
    rank        = p.get("rank") if p.get("rank") in ("pagerank", "bm25", "both") else "pagerank"
    fields      = p.get("fields") if p.get("fields") in FIELDS else "all"
    match       = "all" if p.get("match") == "all" else "any"

    # these filters only make sense for games, so they hide plain pages
    games_only = bool(want_tags or company or min_reviews or min_pct or min_engage)

    # with search words, look at what Whoosh found. Without, list every game
    if has_query:
        relevance  = text_scores(q, fields, case, match)
        ranked     = rank_scores(relevance, rank)
        candidates = []
        for key in relevance:
            candidates.append(item_of(key))
    else:
        relevance  = {}
        ranked     = {}
        candidates = GAMES.values()

    results = []
    for g in candidates:
        if g["kind"] == "page":
            if games_only:
                continue
        elif (g["total"] < min_reviews
              or g["pct"] < min_pct
              or g["engage"] < min_engage
              or not want_tags <= g["_tagset"]     # every chosen tag is needed
              or company not in g["_company"]):
            continue

        # text is only for showing, the score uses the "Rank by" mix.
        # With no search words there's no text relevance, so PageRank alone ranks the games
        if has_query:
            text = relevance[g["id"]]
            base = ranked[g["id"]]
        else:
            text = None
            base = g["pagerank"]
        score   = (1 - w) * base + w * g["quality"]
        boosted = boost and g["pct"] >= t
        if boosted:
            score = score * (1 + s)
        results.append((g, text, score, boosted))

    results.sort(key=SORTS.get(p.get("sort"), SORTS["score"]))

    page_count = max(1, math.ceil(len(results) / per_page))
    page       = max(1, min(int(number("page", 1)), page_count))
    shown = results[(page - 1) * per_page: page * per_page]

    # mini graphs: % positive vs other matches when searching, share of reviews vs the average game otherwise
    if has_query:
        mode    = "quality"
        key     = "_bpct"
        average = bucket_average([r[0]["_bpct"] for r in results if r[0]["kind"] == "game"])
    else:
        mode    = "playtime"
        key     = "_share"
        average = AVG_SHARE

    rows = []
    for g, text, score, boosted in shown:
        row = {k: v for k, v in g.items() if not k.startswith("_")}
        row.update({"text": text, "score": score, "boosted": boosted, "bars": g.get(key, [])})
        rows.append(row)

    return {
        "total":    len(results),
        "page":     page,
        "per_page": per_page,
        "pages":    page_count,
        "took_ms":  round((time.time() - started) * 1000, 1),
        "results":  rows,
        "rank":     rank if has_query else "pagerank",
        "spark":    {"mode": mode, "labels": BUCKET_LABELS, "average": average},
    }

#  HOWLONGTOBEAT TIMES FOR THE BIG CHART
try:
    from howlongtobeatpy import HowLongToBeat
except ImportError:
    HowLongToBeat = None

try:
    with open(HLTB_FILE) as f:
        HLTB = json.load(f)
except (OSError, ValueError):
    HLTB = {}
hltb_lock = threading.Lock()

# Main / extras / completionist hours for a game, looked up once and saved in hltb_cache.json
def hltb_times(aid):
    key    = str(aid)
    cached = key in HLTB and (HLTB[key] is None or isinstance(HLTB[key], dict))

    if not cached and HowLongToBeat:
        try:
            found = HowLongToBeat().search(GAMES[aid]["title"]) or []
        except Exception:
            return None     # network error, try again next time
        best = max(found, key=lambda e: e.similarity, default=None)

        def hours(x):
            return round(x, 1) if x else None

        with hltb_lock:
            if best and best.similarity >= 0.6:
                HLTB[key] = {"main": hours(best.main_story), "extra": hours(best.main_extra), "complete": hours(best.completionist)}
            else:
                HLTB[key] = None     # no good match, don't ask again
            with open(HLTB_FILE, "w") as f:
                json.dump(HLTB, f)

    times = HLTB.get(key)
    if isinstance(times, dict) and any(times.values()):
        return times
    return None

# Data for one game's big chart, plus where each HowLongToBeat line sits on the x axis
def histogram(aid):
    g = GAMES[aid]
    d = {"title": g["title"], "labels": g["_labels"], "pos": g["_pos"], "neg": g["_neg"]}

    times = hltb_times(aid)
    if not times:
        return d

    d["times"] = times
    d["marks"] = {}
    for name, h in times.items():
        if not h:
            continue
        for i, b in enumerate(g["_buckets"]):
            lo = b.get("min_hours") or 0
            hi = b.get("max_hours")
            # the last bucket (500h+) has no top, so use its centre
            if hi is None:
                d["marks"][name] = round(i, 3)
                break
            if lo <= h < hi:
                d["marks"][name] = round(i - 0.5 + (h - lo) / (hi - lo), 3)
                break
    return d

#  WEB SERVER
# Run a search from the form's fields and return the results page
def results(p, theme, back):
    # the search box and Advanced Search fields become one query
    query = pages.build_query(p)

    # a tag picked from the dropdown joins the chosen tags
    chosen = [t for t in p.get("tags", "").split(",") if t]
    added  = p.pop("addtag", "")
    if added and added.lower() not in {t.lower() for t in chosen}:
        chosen.append(added)
    if chosen:
        p["tags"] = ",".join(chosen)

    # the form shows percents, search() wants 0..1
    params = dict(p, q=query)
    for key, default in (("w", 40), ("t", 90), ("s", 20)):
        params[key] = pages.to_int(p, key, default) / 100

    d = search(params)
    d["query"] = query
    return pages.results_page(p, d, TAG_COUNTS, theme, back)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url   = urlparse(self.path)
        p     = {k: v[0] for k, v in parse_qs(url.query).items()}
        theme = self.theme()

        if url.path == "/":
            return self.send_page(pages.home_page(theme))

        if url.path == "/search":
            try:
                return self.send_page(results(p, theme, self.path))
            except ValueError as e:
                return self.send_page(pages.message_page("Search error", str(e), theme), 400)

        if url.path.startswith("/game/"):
            aid = url.path.rsplit("/", 1)[1]
            if aid.isdigit() and int(aid) in GAMES:
                back = self.safe_back(p.get("back"))
                return self.send_page(pages.game_page(int(aid), histogram(int(aid)), theme, back))

        if url.path == "/unavailable":
            return self.send_page(pages.unavailable_page(p.get("title", ""), p.get("reason", ""), p.get("app", ""), theme))

        # Light / Dim / Dark: remember the choice in a cookie and go back to the same page
        if url.path == "/theme":
            new_theme = p.get("t") if p.get("t") in pages.THEMES else "dark"
            self.send_response(303)
            self.send_header("Location", self.safe_back(p.get("back")))
            self.send_header("Set-Cookie", f"theme={new_theme}; Path=/; Max-Age=31536000; SameSite=Lax")
            self.end_headers()
            return

        if url.path == "/style.css":
            with open(os.path.join(SCRIPT_DIR, "style.css"), "rb") as f:
                return self.send_bytes(f.read(), "text/css")

        self.send_page(pages.not_found_page(theme), 404)

    # The theme saved in the cookie, dark if there isn't one
    def theme(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        if "theme" in cookie and cookie["theme"].value in pages.THEMES:
            return cookie["theme"].value
        return "dark"

    # Only go back to pages on this site
    def safe_back(self, back):
        if back and back.startswith("/") and not back.startswith("//"):
            return back
        return "/"

    def send_page(self, text, status=200):
        self.send_bytes(text.encode(), "text/html; charset=utf-8", status)

    def send_bytes(self, body, kind, status=200):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        # always fetch fresh, so edits show up on reload
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # Keep the terminal quiet
    def log_message(self, *args):
        pass

if __name__ == "__main__":
    print(f"Open http://localhost:{PORT}")
    try:
        ThreadingHTTPServer(("", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")