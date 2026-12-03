"""
Assignment 4 - Whoosh Search Engine (Index Builder)
CS 454
Reads crawled Steam store pages from the page_text table in
  crawl_data/crawl.db and builds a Whoosh full-text index in index_dir/.
For game pages it also pulls out the app ID, the user tags and the
  developer/publisher so they can be searched on their own, like
  tags:"open world" or company:valve or appid:730

Usage:
    python build_index.py
"""

import os
import re
import sqlite3
from urllib.parse import unquote

from whoosh import index
from whoosh.fields import Schema, TEXT, ID

# folder this script lives in, so the DB path works no matter
# where the script is run from
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# the crawler's database (page text is in the page_text table)
DB_PATH = os.path.join(SCRIPT_DIR, 'crawl_data', 'crawl.db')
# where to put the whoosh index
INDEX_DIR = 'index_dir'


# try to get a readable title from the URL
# steam app pages have a slug like /app/12345/Game_Name/
# so we grab that slug and swap underscores for spaces
# for non-app pages just use the first chunk of text
def get_title(url, body):
    match = re.search(r'/app/\d+/([^/?]+)', url)
    if match:
        slug = match.group(1)
        return slug.replace('_', ' ')

    # fallback: first line of body text that has some content
    for line in body.split('\n'):
        line = line.strip()
        if len(line) > 5:
            return line[:120]
    return 'Untitled'


# Labels that show up in a game page's text. A developer or publisher
# name ends where the next one of these starts.
STOP_LABELS = [
    'Developer:', 'Publisher:', 'Franchise:', 'Release Date:',
    'Popular user-defined tags', 'Genre:', 'Title:', 'Languages:',
    'All Reviews:', 'Recent Reviews:', 'VR Support:', 'Early Access',
]

# Text right before a game's tags on its store page
TAGS_LABEL = 'Popular user-defined tags for this product:'

# Longest tag name we try to match, in words ("Great Soundtrack" is 2)
MAX_TAG_WORDS = 5


# get the app ID out of a URL like /app/730/Counter_Strike_2/
# returns '' if it isn't a game page
def get_app_id(url):
    match = re.search(r'/app/(\d+)', url)
    if match:
        return match.group(1)
    return ''


# build a list of every Steam tag name from the tag page URLs the
# crawler found, like /tags/en/Open%20World/ -> "Open World"
# returns a dict of lowercase name -> proper name, for matching
def load_tag_names(conn):
    names = {}
    for row in conn.execute("SELECT url FROM urls WHERE url LIKE '%/tags/en/%'"):
        match = re.search(r'/tags/en/([^/?]+)', row[0])
        if not match:
            continue
        # unquote twice: the crawler encoded some URLs a second time,
        # so a space can be stored as %2520 instead of %20
        name = unquote(unquote(match.group(1))).replace('+', ' ').strip()
        if name:
            names[name.lower()] = name
    return names


# find the names after a label like "Developer:"
# a page can list the developer twice (top of the page and the details
# box), and a game can have several, separated by commas
def get_names(body, label):
    found = []
    start = body.find(label)
    while start != -1:
        after = body[start + len(label):]

        # cut it off at whichever label comes next
        end = len(after)
        for stop in STOP_LABELS:
            pos = after.find(stop)
            if pos != -1 and pos < end:
                end = pos
        # a real name list is never this long, so this guards
        # against grabbing a whole paragraph
        chunk = after[:end]
        if len(chunk) <= 150:
            for name in chunk.split(','):
                name = name.strip()
                if name and name not in found:
                    found.append(name)

        start = body.find(label, start + len(label))
    return found


# find a game's tags after "Popular user-defined tags for this product:"
# the page text has the tags joined by spaces ("Open World Survival
# Crafting RPG +"), so we can't just split on spaces. Instead we match
# against the known tag names, trying the longest name first.
def get_tags(body, tag_names):
    start = body.find(TAGS_LABEL)
    if start == -1:
        return []
    words = body[start + len(TAGS_LABEL):].split()

    tags = []
    i = 0
    while i < len(words) and len(tags) < 20:
        # Steam ends the tag list with a "+" button
        if words[i] == '+':
            break
        matched = False
        size = MAX_TAG_WORDS
        while size >= 1:
            guess = ' '.join(words[i:i + size]).lower()
            if guess in tag_names:
                if tag_names[guess] not in tags:
                    tags.append(tag_names[guess])
                i += size
                matched = True
                break
            size -= 1
        if not matched:
            # not a known tag, so we've run past the end of the list
            break
    return tags


# turn one row from the page_text table into a dict for whoosh
# returns None if the page has no text
def parse_row(page_id, url, text, tag_names):
    if not text or not text.strip():
        return None

    # collapse whitespace so it stores cleanly
    body = re.sub(r'\s+', ' ', text).strip()
    title = get_title(url, body)

    doc = {
        # zero-padded like the old file names ("00001") so
        # search results look the same as before
        'page_id': '{:05d}'.format(page_id),
        'url': url,
        'title': title,
        'content': body,
    }

    # Only game pages get the extra fields. Other pages (search, tag
    # and news pages) mention developers and tags for lots of games,
    # so pulling them out there would give wrong results.
    app_id = get_app_id(url)
    if app_id:
        doc['appid'] = app_id

        tags = get_tags(body, tag_names)
        if tags:
            doc['tags'] = ', '.join(tags)

        companies = get_names(body, 'Developer:')
        for name in get_names(body, 'Publisher:'):
            if name not in companies:
                companies.append(name)
        if companies:
            doc['company'] = ', '.join(companies)

    return doc


# create a fresh whoosh index with our schema
# page_id: unique file number like "00001"
# url: the page URL, stored but not full-text searched
# title: short name for the page, searchable
# content: full page text, searchable
# appid: Steam app ID like "730", exact match only (game pages only)
# tags: user tags like "Open World, Survival, RPG", searchable
# company: developers and publishers like "Valve, Hidden Path", searchable
def create_index(index_dir):
    if not os.path.exists(index_dir):
        os.makedirs(index_dir)

    schema = Schema(
        page_id=ID(stored=True, unique=True),
        url=ID(stored=True),
        title=TEXT(stored=True),
        content=TEXT(stored=True),
        appid=ID(stored=True),
        tags=TEXT(stored=True),
        company=TEXT(stored=True),
    )
    return index.create_in(index_dir, schema)


# read every page from the database and add it to the index
def build_index(db_path, index_dir):
    if not os.path.exists(db_path):
        print(f'No database found at {db_path}')
        return 0

    ix = create_index(index_dir)
    writer = ix.writer()

    conn = sqlite3.connect(db_path)

    tag_names = load_tag_names(conn)
    print(f'  found {len(tag_names)} tag names to match against')

    # loop over the cursor directly so we only hold one page
    # in memory at a time instead of all 100k+
    rows = conn.execute('SELECT page_id, url, text FROM page_text ORDER BY page_id')
    added = 0
    games = 0
    with_tags = 0
    with_company = 0

    for page_id, url, text in rows:
        doc = parse_row(page_id, url, text, tag_names)
        if doc is None:
            continue
        writer.add_document(**doc)
        added += 1

        # counts so we can see how well the extraction worked
        if 'appid' in doc:
            games += 1
        if 'tags' in doc:
            with_tags += 1
        if 'company' in doc:
            with_company += 1

        if added % 500 == 0:
            print(f'  indexed {added} pages ...')

    conn.close()
    writer.commit()
    print(f'  {games} game pages: {with_tags} with tags, {with_company} with developer/publisher')
    return added


if __name__ == '__main__':
    print(f'Building index from {DB_PATH} ...')
    count = build_index(DB_PATH, INDEX_DIR)
    print(f'Done. {count} documents indexed in {INDEX_DIR}/')

    # verify
    ix = index.open_dir(INDEX_DIR)
    print(f'Verification: {ix.doc_count()} documents in index.')