import json, math, os, re, sqlite3, sys
from urllib.parse import unquote

APP_RE = re.compile(r"/app/(\d+)(?:/([^/?#]*))?")
TAGS_RE = re.compile(r"Popular user-defined tags for this product:\s*(.{0,1000}?)\s*(?:\+|$)", re.S)
DEV_RE = re.compile(r"\bDevelopers?:?\s*(.{1,80}?)\s*(?=Publishers?:|Released|Release Date|Franchise|\n|$)", re.I)
PUB_RE = re.compile(r"\bPublishers?:?\s*(.{1,80}?)\s*(?=Released|Release Date|Franchise|Developers?:|\n|$)", re.I)
TAG_WORD_RE = re.compile(r"[A-Za-z0-9][\w'+-]*")
TAG_STOPWORDS = {"and", "of", "the", "a", "an", "to", "in", "on", "for", "with", "em"}


def open_db(path):
    if not os.path.isfile(path):
        sys.exit(f"Database not found: {os.path.abspath(path)}\nUsage: python3 {sys.argv[0]} path/to/crawl.db")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)


def wilson(pos, total, z=1.96):
    if total == 0:
        return 0.0
    p = pos / total
    return (p + z*z/(2*total) - z * math.sqrt(p*(1-p)/total + z*z/(4*total*total))) / (1 + z*z/total)


def tags_from_text(text):
    m = TAGS_RE.search(text or "")
    tags, seen = [], set()
    for w in TAG_WORD_RE.findall(m.group(1)) if m else []:
        if w.lower() not in seen and w.lower() not in TAG_STOPWORDS:
            seen.add(w.lower())
            tags.append(w)
    return tags


def find(regex, text):
    m = regex.search(text or "")
    return m.group(1).strip(" ,:") if m else ""


def bucket_stats(buckets, total):
    if not total:
        return 0.0, None
    count = lambda b: b.get("positive", 0) + b.get("negative", 0)
    engaged = sum(count(b) for b in buckets if (b.get("min_hours") or 0) >= 10)
    running = 0
    for b in buckets:
        running += count(b)
        if running * 2 >= total:
            return engaged / total, b.get("label")
    return engaged / total, None


def load_games(db):
    #best page per app (has text, then shortest url) and all its url ids
    best, page_ids = {}, {}
    for uid, url, text in db.execute("""SELECT u.id, u.url, p.text FROM urls u LEFT JOIN page_text p ON p.page_id = u.id
                                        WHERE u.url LIKE '%/app/%'"""):
        m = APP_RE.search(url)
        if not m:
            continue
        aid = int(m.group(1))
        page_ids.setdefault(aid, []).append(uid)
        old = best.get(aid)
        if old is None or (text is not None, -len(url)) > (old[1] is not None, -len(old[0])):
            best[aid] = (url, text)

    games = {}
    for aid, buckets_json in db.execute("SELECT app_id, buckets_json FROM reviews"):
        try:
            buckets = json.loads(buckets_json or "[]")
        except ValueError:
            buckets = []
        pos = [b.get("positive", 0) for b in buckets]
        neg = [b.get("negative", 0) for b in buckets]
        total = sum(pos) + sum(neg)
        url, text = best.get(aid, ("", None))
        slug = APP_RE.search(url).group(2) if url else ""
        tags = tags_from_text(text)
        engage, median = bucket_stats(buckets, total)
        games[aid] = {
            "id": aid, "title": unquote(slug or "").replace("_", " ").strip() or f"App {aid}", "tags": tags,
            "url": url, "total": total, "pct": sum(pos) / total if total else 0.0, "quality": wilson(sum(pos), total),
            "engage": engage, "median": median,
            "_pos": pos, "_neg": neg, "_labels": [b.get("label", "?") for b in buckets], "_buckets": buckets,
            "_text": text or "",
            "_share": [(p + n) / total for p, n in zip(pos, neg)] if total else [],
            "_bpct": [p / (p + n) if p + n >= 10 else None for p, n in zip(pos, neg)], #None = under 10 reviews
            "_tagset": {t.lower() for t in tags},
            "_company": (find(DEV_RE, text) + " / " + find(PUB_RE, text)).lower(),
        }
    return games, page_ids


def pagerank(db, games, page_ids, damping=0.85, max_rounds=100, tolerance=1e-8):
    node = {uid: i for i, (uid,) in enumerate(db.execute("SELECT id FROM urls"))}
    n = len(node)
    src, dst, out_links = [], [], [0] * n
    for s, t in db.execute("SELECT source_id, target_id FROM edges"):
        if s in node and t in node and s != t:
            src.append(node[s]); dst.append(node[t]); out_links[node[s]] += 1
    rank = [1 / n] * n if n else []
    for _ in range(max_rounds):
        dead_end_share = damping * sum(r for r, k in zip(rank, out_links) if k == 0) / n
        new = [(1 - damping) / n + dead_end_share] * n
        passed_on = [damping * r / k if k else 0 for r, k in zip(rank, out_links)]
        for s, t in zip(src, dst):
            new[t] += passed_on[s]
        change = sum(abs(a - b) for a, b in zip(new, rank))
        rank = new
        if change < tolerance:
            break
    game_rank = {aid: sum(rank[node[u]] for u in page_ids.get(aid, []) if u in node) for aid in games}
    #log scale since a few pages hold most of the rank
    found = [r for r in game_rank.values() if r > 0]
    lo, hi = (math.log(min(found)), math.log(max(found))) if found else (0, 0)
    return {aid: (math.log(r) - lo) / (hi - lo) if r > 0 and hi > lo else (1.0 if r > 0 else 0.0)
            for aid, r in game_rank.items()}