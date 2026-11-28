#!/usr/bin/env python3
"""Build a compact XMLTV guide from publicly authorized source listings."""
import collections
import datetime as dt
import gzip
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

PAGE = os.getenv('EPG_PAGE', 'https://txtfn.github.io/my-iptv-epg/')
M3U = os.getenv('M3U_URL', 'https://iptv-org.github.io/iptv/index.m3u')
HOURS = int(os.getenv('GUIDE_HOURS', '48'))
MAX_BYTES = int(os.getenv('MAX_XML_MIB', '32')) * 1024**2
MAX_FAILURE_PERCENT = int(os.getenv('MAX_FAILURE_PERCENT', '10'))


def fetch(url):
    return urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'XMLTV-Guide-Builder/1.0'}), timeout=90)


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = set()

    def handle_starttag(self, tag, attrs):
        if tag != 'a':
            return
        url = urllib.parse.urljoin(PAGE, dict(attrs).get('href') or '')
        u, base = urllib.parse.urlsplit(url), urllib.parse.urlsplit(PAGE)
        if (u.scheme, u.netloc) == (base.scheme, base.netloc) and u.path.startswith(base.path) and u.path.lower().endswith(('.xml.gz', '.xml')):
            self.urls.add(urllib.parse.urldefrag(url)[0])


def get_ids():
    with fetch(M3U) as f:
        data = f.read(64 * 1024**2 + 1)
    if len(data) > 64 * 1024**2:
        raise ValueError('M3U exceeds size limit')
    text = data.decode('utf-8-sig')
    if not text.startswith('#EXTM3U'):
        raise ValueError('Not an M3U playlist')
    ids = {m.group(1) for line in text.splitlines() if line.startswith('#EXTINF:') for m in re.finditer(r'\btvg-id="([^"]+)"', line)}
    if not ids:
        raise ValueError('No M3U TVG IDs found')
    return ids


def make_matcher(ids):
    bases = collections.defaultdict(set)
    for cid in ids:
        bases[cid.split('@', 1)[0]].add(cid)
    def match(cid):
        if cid in ids:
            return cid, 2
        # Never equate two different explicit regional/feed suffixes.
        if '@' not in cid and len(bases[cid]) == 1:
            return next(iter(bases[cid])), 1
        return None
    return match


def timestamp(s):
    if not s:
        return None
    m = re.fullmatch(r'(\d{14})(?:\s+([+-]\d{4}|Z|UTC|GMT))?', s.strip())
    if not m:
        return None
    try:
        zone = m.group(2) or '+0000'  # XMLTV defaults to UTC
        if zone in ('Z', 'UTC', 'GMT'):
            zone = '+0000'
        return int(dt.datetime.strptime(m.group(1) + zone, '%Y%m%d%H%M%S%z').timestamp())
    except ValueError:
        return None


def items(stream):
    context = ET.iterparse(stream, events=('start', 'end'))
    event, root = next(context)
    if root.tag != 'tv':
        raise ValueError('Not an XMLTV document')
    depth = 1
    for event, elem in context:
        if event == 'start':
            depth += 1
        else:
            if depth == 2:
                yield elem
                root.remove(elem)
            depth -= 1


def ingest(db, stream, match, now, horizon):
    for elem in items(stream):
        if elem.tag == 'channel':
            found = match(elem.get('id', ''))
            if not found:
                continue
            cid, rank = found
            elem.set('id', cid)
            db.execute('INSERT OR IGNORE INTO channels VALUES (?,?,?)', (cid, rank, ET.tostring(elem, encoding='utf-8')))
        elif elem.tag == 'programme':
            found = match(elem.get('channel', ''))
            if not found:
                continue
            cid, rank = found
            start, stop = timestamp(elem.get('start')), timestamp(elem.get('stop'))
            if start is None or start >= horizon or (stop if stop is not None else start) <= now:
                continue
            if stop is not None and stop <= start:
                continue
            if not elem.findtext('title', '').strip():
                continue
            elem.set('channel', cid)
            # Keep essential programme information; omit lengthy descriptions/images.
            for child in list(elem):
                if child.tag not in {'title', 'sub-title', 'category', 'episode-num', 'rating', 'previously-shown', 'new', 'live'}:
                    elem.remove(child)
            db.execute('INSERT OR IGNORE INTO programmes VALUES (?,?,?,?)', (cid, rank, start, ET.tostring(elem, encoding='utf-8')))


def init_db(db):
    db.executescript('''
    CREATE TABLE channels(cid TEXT, rank INTEGER, xml BLOB, PRIMARY KEY(cid, rank));
    CREATE TABLE programmes(cid TEXT, rank INTEGER, start INTEGER, xml BLOB, PRIMARY KEY(cid, rank, start));
    ''')


class GuideTooLarge(ValueError):
    pass


def write_guide(db, path):
    db.execute('DROP TABLE IF EXISTS temp.selected')
    # Use only the highest-ranked available feed per channel with programme data.
    db.execute('''CREATE TEMP TABLE selected AS SELECT p.cid, MAX(p.rank) AS rank FROM programmes p JOIN channels c USING(cid,rank) GROUP BY p.cid''')
    db.execute('CREATE UNIQUE INDEX selected_id ON selected(cid)')
    counts = dict(db.execute('SELECT rank,COUNT(*) FROM selected GROUP BY rank'))
    if not counts:
        raise ValueError('No matching channels with current programmes')
    size = count = 0
    tmp = path.with_suffix('.tmp')
    try:
        with gzip.open(tmp, 'wb', compresslevel=6) as f:
            def emit(chunk):
                nonlocal size
                size += len(chunk)
                if size > MAX_BYTES:
                    raise GuideTooLarge('Uncompressed guide exceeds configured size limit')
                f.write(chunk)
            emit(b'<?xml version="1.0" encoding="UTF-8"?>\n<tv>\n')
            for (xml,) in db.execute('SELECT c.xml FROM channels c JOIN selected s USING(cid,rank) ORDER BY c.cid'):
                emit(xml + b'\n')
            for (xml,) in db.execute('SELECT p.xml FROM programmes p JOIN selected s USING(cid,rank) ORDER BY p.cid,p.start'):
                emit(xml + b'\n')
                count += 1
            emit(b'</tv>\n')
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return {'exact_channels': counts.get(2, 0), 'fallback_channels': counts.get(1, 0), 'matched_channels': sum(counts.values()), 'programmes': count, 'xml_bytes': size, 'gzip_bytes': path.stat().st_size}


def main():
    ids = get_ids()
    with fetch(PAGE) as f:
        page = f.read(8 * 1024**2 + 1)
    if len(page) > 8 * 1024**2:
        raise ValueError('EPG index too large')
    parser = Links()
    parser.feed(page.decode('utf-8', errors='replace'))
    urls = sorted(parser.urls)
    if not urls:
        raise ValueError('No EPG sources found')
    print(f'Playlist IDs: {len(ids)}; sources: {len(urls)}', flush=True)
    now = int(dt.datetime.now(dt.timezone.utc).timestamp())
    failures = []
    out = Path('public')
    out.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as temp:
        db = sqlite3.connect(Path(temp) / 'guide.sqlite')
        init_db(db)
        match = make_matcher(ids)
        for i, url in enumerate(urls, 1):
            try:
                with db, fetch(url) as response:
                    if urllib.parse.urlsplit(url).path.endswith('.gz'):
                        with gzip.GzipFile(fileobj=response) as stream:
                            ingest(db, stream, match, now, now + HOURS * 3600)
                    else:
                        ingest(db, response, match, now, now + HOURS * 3600)
                print(f'[{i}/{len(urls)}] OK {url}', flush=True)
            except Exception as exc:
                failures.append(url)
                print(f'[{i}/{len(urls)}] FAILED {url}: {type(exc).__name__}', flush=True)
        if len(failures) * 100 > len(urls) * MAX_FAILURE_PERCENT:
            raise RuntimeError(f'Too many failed sources: {len(failures)}/{len(urls)}; refusing to publish')
        effective_hours = HOURS

        while True:
            print(f'Building {effective_hours}-hour guide', flush=True)

            try:
                stats = write_guide(
                    db, out / 'guide-filtered.xml.gz'
                )
                break

            except GuideTooLarge:
                if effective_hours <= 6:
                    raise

                effective_hours = max(6, effective_hours // 2)

                print(
                    f'Size limit reached. Retrying with '
                    f'{effective_hours} hours.',
                    flush=True
                )

                db.execute(
                    'DELETE FROM programmes WHERE start >= ?',
                    (now + effective_hours * 3600,)
                )
                db.commit()

        print(
            f'Guide successfully built: {effective_hours} hours',
            flush=True
        )
        db.close()
    stats.update(playlist_ids=len(ids), sources=len(urls), failed_sources=failures, guide_hours=effective_hours, generated_utc=dt.datetime.now(dt.timezone.utc).isoformat())
    (out / 'report.json').write_text(json.dumps(stats, indent=2) + '\n')
    (out / 'index.html').write_text('<!doctype html><meta charset="utf-8"><title>Filtered XMLTV</title><h1>Filtered XMLTV</h1><p><a href="guide-filtered.xml.gz">Download guide</a> · <a href="report.json">Build report</a></p>\n')
    print(json.dumps(stats, indent=2), flush=True)


if __name__ == '__main__':
    main()
