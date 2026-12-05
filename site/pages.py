import html
import math
import os
import re
from urllib.parse import quote, urlencode

RANK_NAMES = {"pagerank": "PageRank", "bm25": "BM25", "both": "PageRank + BM25"}
HLTB_NAMES = {"main": "Main Story", "extra": "Extras", "complete": "Completionist"}
THEMES     = ("light", "dim", "dark")
PAGE_FILE  = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")

# Advanced Search fields and their default values, used to fill in the form
ADV_DEFAULTS = {
    "allw": "", "phrase": "", "anyw": "", "nonew": "",
    "match": "any", "fields": "all", "company": "", "tags": "",
    "min_reviews": "0", "min_pct": "0", "min_engage": "0",
    "w": "40", "t": "90", "s": "20", "sort": "score",
}

#  HELPER FUNCTIONS
# Make text safe to put inside HTML
def esc(text):
    return html.escape(str(text if text is not None else ""))

# 12345 -> "12,345"
def fmt(n):
    return f"{n:,}"

# 0.87 -> "87%"
def pct(x):
    return f"{round(x * 100)}%"

# 0.4567 -> "0.46", or "–" when there's no number (a search with no words has no text score)
def two_places(x):
    if x is None:
        return "–"
    return f"{x:.2f}"

# A link to the search page with these parameters, leaving out empty ones.
# "adv" is dropped so the link closes Advanced Search, unless it's passed in changes
def search_url(p, **changes):
    params = dict(p)
    params.pop("adv", None)
    params.update(changes)
    params = {k: v for k, v in params.items() if v not in ("", None)}
    return "/search?" + urlencode(params)

# The parameter as a whole number, or the default if it's missing or not a number
def to_int(p, key, default):
    try:
        return int(float(p.get(key) or default))
    except ValueError:
        return default

#  BUILD THE SEARCH
# Turn the search box plus the Advanced Search fields into one query, parts joined with AND
def build_query(p):
    main   = p.get("q", "").strip()
    all_w  = p.get("allw", "").split()
    any_w  = p.get("anyw", "").split()
    phrase = p.get("phrase", "").replace('"', "").strip()
    none_w = ["-" + (w[1:] if w.startswith("-") else w) for w in p.get("nonew", "").split()]

    parts = []
    if len(all_w) > 1:
        parts.append("(" + " AND ".join(all_w) + ")")
    elif all_w:
        parts.append(all_w[0])
    if phrase:
        parts.append('"' + phrase + '"')
    if len(any_w) > 1:
        parts.append("(" + " OR ".join(any_w) + ")")
    elif any_w:
        parts.append(any_w[0])

    if main and parts:
        parts.insert(0, "(" + main + ")")
    elif main:
        parts.insert(0, main)

    return " ".join(x for x in [" AND ".join(parts)] + none_w if x)

# Words from the query, used to highlight matching tags
def search_words(q):
    found = re.findall(r"(?<![\w-])\w[\w'+-]*", q.lower())
    return [w for w in found if w not in ("and", "or", "not")]

#  FILLING IN index.html
# Replace each {name} in the text with its value, in one pass so typed text is never filled in twice
def fill(text, values):
    return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), m.group(0))), text)

# index.html split into the page itself and its repeated pieces. Read again only when the file changes
saved = {"changed": None}

def read_page():
    changed = os.path.getmtime(PAGE_FILE)
    if saved["changed"] != changed:
        with open(PAGE_FILE, encoding="utf-8") as f:
            text = f.read()
        start = text.index("<!--  REPEATED PIECES  -->")
        end   = text.index("<!-- END PIECES -->") + len("<!-- END PIECES -->")
        saved["page"]    = text[:start] + text[end:]
        saved["pieces"]  = dict(re.findall(r"<!-- piece: (\w+) -->\n(.*?)\n<!-- end -->", text, re.S))
        saved["changed"] = changed
    return saved["page"], saved["pieces"]

def piece(piece_name, **values):
    return fill(read_page()[1][piece_name], values)

# Mark the chosen <option> of one <select>, e.g. rank = bm25
def mark_selected(text, name, value):
    start = text.index(f'name="{name}"')
    end   = text.index("</select>", start)
    part  = text[start:end]
    if f'value="{value}"' in part:
        part = part.replace(f'value="{value}">', f'value="{value}" selected>')
    else:
        part = part.replace(f"<option>{value}</option>", f"<option selected>{value}</option>")
    return text[:start] + part + text[end:]

# The whole page. "page" picks what shows: home, results, chart or message
def render(page, title, theme, back="/", **values):
    # anything a page doesn't fill in is left empty, the sliders get their defaults
    filled = {
        "q": "", "boost": "", "case": "", "adv_open": "",
        "allw": "", "phrase": "", "anyw": "", "nonew": "", "company": "",
        "tags": "", "chosen_tags": "", "tag_prompt": "+ Add tag…", "tag_options": "",
        "w": "40", "t": "90", "s": "20",
        "chart": "", "count": "", "results": "", "pager": "",
    }
    filled.update(values)
    filled.update(page=page, title=esc(title), theme=theme, back=quote(back, safe=""))
    for t in THEMES:
        filled[t] = ' aria-current="true"' if t == theme else ""
    return fill(read_page()[0], filled)

def home_page(theme):
    return render("home", "Steam Engine", theme)

#  RESULTS PAGE
def results_page(p, d, all_tags, theme, back):
    words = search_words(d["query"])

    if d["total"]:
        first = (d["page"] - 1) * d["per_page"] + 1
        last  = min(d["page"] * d["per_page"], d["total"])
        plural = "" if d["total"] == 1 else "s"
        count = (f"Showing {fmt(first)}–{fmt(last)} of {fmt(d['total'])} result{plural}, "
                 f"ranked by {RANK_NAMES[d['rank']]} · {d['took_ms'] / 1000:.3f} s")
    else:
        count = "Nothing matches. Try fewer words or filters."

    # every mini graph on the page uses the same scale
    average = d["spark"]["average"]
    scale = 0.01
    for g in d["results"]:
        for v, a in zip(g["bars"], average):
            if v is not None and a is not None:
                scale = max(scale, abs(v - a))

    rows = []
    for g in d["results"]:
        if g["kind"] == "page":
            rows.append(page_row(g))
        else:
            rows.append(game_row(g, p, words, d["spark"], scale, back))

    # chosen tags: each one links to this search without it
    chosen = [t for t in p.get("tags", "").split(",") if t]
    chips  = []
    for t in chosen:
        rest = ",".join(x for x in chosen if x != t)
        chips.append(piece("chosen_tag", href=esc(search_url(p, tags=rest, page="", adv="1")), tag=esc(t)))
    picked  = {t.lower() for t in chosen}
    options = [piece("tag_option", tag=esc(t), count=fmt(n)) for t, n in all_tags if t.lower() not in picked]

    def value(name):
        return esc(p.get(name, ADV_DEFAULTS.get(name, "")))

    def checked(name):
        return " checked" if p.get(name) == "1" else ""

    # only the Advanced Search button (and removing a chosen tag) opens the panel, every other search closes it
    is_open = p.get("adv") == "1"

    text = render("results", (p.get("q", "").strip() or "All games") + " - Steam Engine", theme, back,
                  q=esc(p.get("q", "")), boost=checked("boost"), case=checked("case"),
                  adv_open=" open" if is_open else "",
                  allw=value("allw"), phrase=value("phrase"), anyw=value("anyw"), nonew=value("nonew"),
                  company=value("company"), tags=esc(",".join(chosen)), chosen_tags="".join(chips),
                  tag_prompt="+ and…" if chosen else "+ Add tag…", tag_options="".join(options),
                  w=value("w"), t=value("t"), s=value("s"),
                  count=count, results="".join(rows), pager=pager(p, d["page"], d["pages"]))

    for name in ("rank", "match", "fields", "min_reviews", "min_pct", "min_engage", "sort"):
        text = mark_selected(text, name, p.get(name, ADV_DEFAULTS.get(name, "pagerank")))
    return mark_selected(text, "per_page", str(d["per_page"]))

# The original page, or a page explaining why there isn't one
def link(g):
    if g.get("url"):
        return g["url"]
    if g["kind"] == "game":
        reason = "We have reviews for this game, but the crawler never visited its store page, so there is no saved address."
        app = g["id"]
    else:
        reason = "The crawler saved this page without a web address."
        app = ""
    return "/unavailable?" + urlencode({"reason": reason, "title": g["title"], "app": app})

# One result row for a game. The whole row links to its review chart
def game_row(g, p, words, spark, scale, back):
    return piece("game_row",
                 chart_link=esc("/game/" + str(g["id"]) + "?" + urlencode({"back": back})),
                 link=esc(link(g)), title=esc(g["title"]), boosted="⬆" if g["boosted"] else "",
                 tags=tag_chips(g["tags"], p, words),
                 total=fmt(g["total"]), pct=pct(g["pct"]), engage=pct(g["engage"]),
                 median=f" · median {esc(g['median'])}" if g.get("median") else "",
                 spark=sparkline(g["bars"], spark, scale),
                 text=two_places(g["text"]), pagerank=f"{g['pagerank']:.2f}", quality=f"{g['quality']:.2f}", score=f"{g['score']:.2f}")

# One result row for a page that isn't a game. The whole row links to the page
def page_row(g):
    return piece("page_row", link=esc(link(g)), title=esc(g["title"]), url=esc(g.get("url") or "no web address"),
                 text=two_places(g["text"]), pagerank=f"{g['pagerank']:.2f}", score=f"{g['score']:.2f}")

# Tag links for a game: 5 shown, matching tags first, the rest behind "+N more"
def tag_chips(tags, p, words):
    chosen = [t for t in p.get("tags", "").split(",") if t]
    picked = {t.lower() for t in chosen}

    def matches(t):
        return t.lower() in picked or any(t.lower().startswith(w) for w in words)

    ordered = [t for t in tags if matches(t)] + [t for t in tags if not matches(t)]

    def chip(t):
        if t.lower() in picked:
            href = search_url(p, page="")
        else:
            href = search_url(p, tags=",".join(chosen + [t]), page="")
        return piece("tag", match=" match" if matches(t) else "", href=esc(href), tag=esc(t))

    shown = "".join(chip(t) for t in ordered[:5])
    if len(ordered) > 5:
        shown += piece("more_tags", count=len(ordered) - 5, tags="".join(chip(t) for t in ordered[5:]))
    return shown

# Mini graph in each row, bars go up or down from the average (dashed line)
def sparkline(bars, spark, scale):
    W, H    = 170, 44
    mid     = H / 2
    bar_w   = W / (len(spark["average"]) or 1)
    quality = spark["mode"] == "quality"
    labels  = spark["labels"]

    rects = []
    for i, avg in enumerate(spark["average"]):
        v = bars[i] if i < len(bars) else None
        if v is None or avg is None:
            continue
        gap = v - avg
        h   = max(abs(gap) / scale * (mid - 1), 0.5)
        y   = mid - h if gap > 0 else mid
        if quality:
            tip = f"{labels[i]}: {pct(v)} positive (matching games average {pct(avg)})"
        else:
            tip = f"{labels[i]}: {pct(v)} of its reviews (average game {pct(avg)})"
        rects.append(piece("spark_bar", x=f"{i * bar_w + 0.5:.2f}", y=f"{y:.2f}", width=f"{bar_w - 1:.2f}",
                           height=f"{h:.2f}", tip=esc(tip)))

    if quality:
        what    = "% positive by hours played vs. the average of matching games"
        caption = ("▲ higher / ▼ lower % positive", "than other matches")
    else:
        what    = "Reviews by hours played vs. the average game"
        caption = ("▲ more / ▼ fewer reviews", "than the average game")
    first = re.sub(r"-.*", "h", labels[0]) if labels else "0h"
    last  = labels[-1] if labels else ""

    return piece("spark", what=what, bars="".join(rects), first=esc(first), last=esc(last),
                 caption1=caption[0], caption2=caption[1])

# Page links like: « Prev 1 … 4 5 [6] 7 8 … 31 Next »
def pager(p, cur, last):
    if last <= 1:
        return ""
    nums = sorted({n for n in (1, cur - 2, cur - 1, cur, cur + 1, cur + 2, last) if 1 <= n <= last})

    def page_link(n, label=None, off=False):
        if off:
            return piece("no_page", label=label)
        if n == cur and label is None:
            return piece("current_page", label=n)
        return piece("page_link", href=esc(search_url(p, page=n)), label=label or n)

    parts = [page_link(cur - 1, "« Prev", cur == 1)]
    for i, n in enumerate(nums):
        if i > 0 and n - nums[i - 1] > 1:
            parts.append(piece("page_gap"))
        parts.append(page_link(n))
    parts.append(page_link(cur + 1, "Next »", cur == last))
    return "".join(parts)

#  GAME PAGE (big review chart)
def game_page(aid, d, theme, back):
    times = d.get("times") or {}
    marks = d.get("marks") or {}

    # key for the HowLongToBeat lines
    key = [piece("hltb_time", name=name, label=label, hours=times[name]) for name, label in HLTB_NAMES.items() if name in marks]
    hltb = piece("hltb_times", times=" ".join(key)) if key else ""

    grid, bars, lines = bihistogram(d)
    chart = piece("chart", back=esc(back), steam=f"https://store.steampowered.com/app/{aid}/", title=esc(d["title"]),
                  hltb=hltb, grid=grid, bars=bars, lines=lines)
    here = "/game/" + str(aid) + "?" + urlencode({"back": back})
    return render("chart", d["title"] + " - Steam Engine", theme, here, chart=chart)

# Reviews by hours played: recommended bars go up, not recommended go down.
# Square root scale so small counts stay visible. The sizes match the chart piece in index.html
def bihistogram(d):
    W, H   = 900, 430
    left   = 70
    right  = 20
    top    = 50
    bottom = 70
    plot_w = W - left - right
    plot_h = H - top - bottom
    mid    = top + plot_h / 2
    n      = len(d["labels"]) or 1
    bin_w  = plot_w / n
    max_sq = math.sqrt(max(d["pos"] + d["neg"] + [1]))

    def height(v):
        return math.sqrt(v) / max_sq * (plot_h / 2)

    def round2(v):
        return int(float(f"{v:.2g}"))

    # grid lines and y axis labels, the same on both sides of the middle
    grid = []
    for k in (1, 2, 3):
        y_off = plot_h / 2 * k / 3
        label = fmt(round2((max_sq * k / 3) ** 2))
        for y in (mid - y_off, mid + y_off):
            grid.append(piece("chart_grid", y=f"{y:.1f}", label_y=f"{y + 4:.1f}", label=label))

    # the bars
    bars = []
    for i, label in enumerate(d["labels"]):
        x  = left + i * bin_w + 1
        hp = height(d["pos"][i])
        bars.append(piece("chart_bar", x=f"{x:.1f}", width=f"{bin_w - 2:.1f}", label=esc(label),
                          up_y=f"{mid - hp:.1f}", up_h=f"{hp:.1f}", down_h=f"{height(d['neg'][i]):.1f}",
                          pos=fmt(d["pos"][i]), neg=fmt(d["neg"][i]), label_x=f"{x + bin_w / 2 - 1:.1f}"))

    # HowLongToBeat lines. Lines at the same spot take turns in one dashed line
    marks  = d.get("marks") or {}
    times  = d.get("times") or {}
    groups = []
    for name in marks:
        group = next((g for g in groups if abs(marks[g[0]] - marks[name]) < 0.01), None)
        if group:
            group.append(name)
        else:
            groups.append([name])
    lines = []
    for group in groups:
        count = len(group)
        for i, name in enumerate(group):
            lines.append(piece("hltb_line", name=name, x=f"{left + (marks[name] + 0.5) * bin_w:.1f}",
                               dash=f"6 {6 * max(count - 1, 1)}", offset=((count - i) % count) * 6,
                               label=HLTB_NAMES[name], hours=times[name]))

    return "".join(grid), "".join(bars), "".join(lines)

#  OTHER PAGES
# "Page not available", "Page not found" and search errors
def message_page(heading, text, theme, extra=""):
    message = piece("message", heading=esc(heading), text=esc(text), extra=extra)
    return render("message", heading + " - Steam Engine", theme, results=message)

def unavailable_page(title, reason, app, theme):
    text  = f'"{title}" has no page to show. ' if title else "This result has no page to show. "
    text += reason or "The crawler did not save a web address for it."
    extra = piece("steam_link", app=app) if app.isdigit() else ""
    return message_page("Page not available", text, theme, extra)

def not_found_page(theme):
    return message_page("Page not found", "There's no page at this address.", theme)