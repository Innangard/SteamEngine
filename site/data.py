import json
import math
import os
import re
import sqlite3
import sys
from urllib.parse import unquote

# Patterns for reading the crawled store pages
APP_RE        = re.compile(r"/app/(\d+)(?:/([^/?#]*))?")
TAGS_RE       = re.compile(r"Popular user-defined tags for this product:\s*(.{0,1000}?)\s*(?:\+|$)", re.S)
DEV_RE        = re.compile(r"\bDevelopers?:?\s*(.{1,80}?)\s*(?=Publishers?:|Released|Release Date|Franchise|Popular user-defined|\n|$)", re.I)
PUB_RE        = re.compile(r"\bPublishers?:?\s*(.{1,80}?)\s*(?=Released|Release Date|Franchise|Developers?:|Popular user-defined|\n|$)", re.I)
TAG_WORD_RE   = re.compile(r"2\.5D|[A-Za-z0-9][\w'+-]*")    # 2.5D is the only tag with a dot
TAG_STOPWORDS = {"and", "of", "the", "a", "an", "to", "in", "on", "for", "with", "em"}

# Folder this file lives in, so paths work no matter where the server is started from
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# Where to look for the database, first one found is used
DB_PATHS = (os.path.join(SCRIPT_DIR, "crawl.db"),
            os.path.join(SCRIPT_DIR, "..", "crawler", "crawl_data", "crawl.db"))

#  HELPER FUNCTIONS
# Open the crawl database read only, or stop with a clear message if it's missing
def open_db(path):
    if not os.path.isfile(path):
        sys.exit(f"Database not found: {os.path.abspath(path)}\nUsage: python3 {sys.argv[0]} path/to/crawl.db")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)

# Wilson lower bound: a % positive score that doesn't trust games with only a few reviews
def wilson(pos, total, z=1.96):
    if total == 0:
        return 0.0
    p      = pos / total
    centre = p + z * z / (2 * total)
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return (centre - spread) / (1 + z * z / total)

# Pull the tag words out of a store page, e.g. "Open World Survival" -> Open, World, Survival
def tags_from_text(text):
    match = TAGS_RE.search(text or "")
    if not match:
        return []
    tags = []
    seen = set()
    for word in TAG_WORD_RE.findall(match.group(1)):
        lower = word.lower()
        if lower not in seen and lower not in TAG_STOPWORDS:
            seen.add(lower)
            tags.append(word)
    return tags

# Developer and publisher from a store page, e.g. "valve / valve"
def company_from_text(text):
    found = []
    for regex in (DEV_RE, PUB_RE):
        match = regex.search(text or "")
        found.append(match.group(1).strip(" ,:") if match else "")
    return " / ".join(found).lower()

# Share of reviews from people with 10h+, and the playtime bucket the middle review falls in
def bucket_stats(buckets, total):
    if not total:
        return 0.0, None

    def count(bucket):
        return bucket.get("positive", 0) + bucket.get("negative", 0)

    engaged = sum(count(b) for b in buckets if (b.get("min_hours") or 0) >= 10)
    running = 0
    for b in buckets:
        running += count(b)
        if running * 2 >= total:
            return engaged / total, b.get("label")
    return engaged / total, None

# The first database path that exists, or the one given on the command line
def find_db():
    if len(sys.argv) > 1:
        return sys.argv[1]
    for path in DB_PATHS:
        if os.path.isfile(path):
            return path
    return DB_PATHS[-1]     # not found, so open_db's error names the usual spot

#  LOAD THE GAMES
# Every game with reviews, plus the url ids that belong to each game. Tags and company are added from the index later
def load_games(db):
    # pick one page per game: one the crawler saved first, then the shortest url
    best     = {}
    page_ids = {}
    rows = db.execute("""SELECT u.id, u.url, p.page_id IS NOT NULL
                         FROM urls u LEFT JOIN page_text p ON p.page_id = u.id
                         WHERE u.url LIKE '%/app/%'""")
    for uid, url, saved in rows:
        match = APP_RE.search(url)
        if not match:
            continue
        aid = int(match.group(1))
        page_ids.setdefault(aid, []).append(uid)

        old = best.get(aid)
        if old is None or (saved, -len(url)) > (old[1], -len(old[0])):
            best[aid] = (url, saved)

    games = {}
    for aid, buckets_json in db.execute("SELECT app_id, buckets_json FROM reviews"):
        try:
            buckets = json.loads(buckets_json or "[]")
        except ValueError:
            buckets = []

        pos       = [b.get("positive", 0) for b in buckets]
        neg       = [b.get("negative", 0) for b in buckets]
        total     = sum(pos) + sum(neg)
        url, _    = best.get(aid, ("", False))
        slug      = APP_RE.search(url).group(2) if url else ""
        title     = unquote(slug or "").replace("_", " ").strip() or f"App {aid}"
        engage, median = bucket_stats(buckets, total)

        # keys starting with _ are only used by the server, never sent to the page
        games[aid] = {
            "kind":     "game",
            "id":       aid,
            "title":    title,
            "tags":     [],
            "url":      url,
            "total":    total,
            "pct":      sum(pos) / total if total else 0.0,
            "quality":  wilson(sum(pos), total),
            "engage":   engage,
            "median":   median,
            "_pos":     pos,
            "_neg":     neg,
            "_labels":  [b.get("label", "?") for b in buckets],
            "_buckets": buckets,
            "_share":   [(p + n) / total for p, n in zip(pos, neg)] if total else [],
            "_bpct":    [p / (p + n) if p + n >= 10 else None for p, n in zip(pos, neg)],   # None = under 10 reviews
            "_tagset":  set(),
            "_company": "",
        }
    return games, page_ids

#  PAGERANK
# PageRank over every crawled url, returns 0..1 scores for games and for pages
def pagerank(db, games, page_ids, damping=0.85, max_rounds=100, tolerance=1e-8):
    # give every url a number 0..n-1
    node = {}
    for i, (uid,) in enumerate(db.execute("SELECT id FROM urls")):
        node[uid] = i
    n = len(node)

    src       = []
    dst       = []
    out_links = [0] * n
    for s, t in db.execute("SELECT source_id, target_id FROM edges"):
        if s in node and t in node and s != t:
            src.append(node[s])
            dst.append(node[t])
            out_links[node[s]] += 1

    rank = [1 / n] * n if n else []
    for _ in range(max_rounds):
        # pages with no links share their rank with everyone
        dead_end_share = damping * sum(r for r, k in zip(rank, out_links) if k == 0) / n
        new_rank       = [(1 - damping) / n + dead_end_share] * n
        passed_on      = [damping * r / k if k else 0 for r, k in zip(rank, out_links)]
        for s, t in zip(src, dst):
            new_rank[t] += passed_on[s]

        change = sum(abs(a - b) for a, b in zip(new_rank, rank))
        rank   = new_rank
        if change < tolerance:
            break

    # a game's rank is the total of all its urls
    game_rank = {}
    for aid in games:
        game_rank[aid] = sum(rank[node[u]] for u in page_ids.get(aid, []) if u in node)
    page_rank = {}
    for (uid,) in db.execute("SELECT page_id FROM page_text"):
        if uid in node:
            page_rank[uid] = rank[node[uid]]

    # log scale, since a few pages hold most of the rank. Games and pages share one scale
    found = [r for r in list(game_rank.values()) + list(page_rank.values()) if r > 0]
    lo    = math.log(min(found)) if found else 0
    hi    = math.log(max(found)) if found else 0

    def scale(r):
        if r <= 0:
            return 0.0
        if hi <= lo:
            return 1.0
        return (math.log(r) - lo) / (hi - lo)

    return {
        "games": {aid: scale(r) for aid, r in game_rank.items()},
        "pages": {uid: scale(r) for uid, r in page_rank.items()},
    }