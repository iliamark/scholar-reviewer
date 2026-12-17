#!/usr/bin/env python3
"""Scholar Research Reviewer — local version.

Imports papers from Google Scholar alert emails (Gmail over IMAP with an app password, read-only)
and from researchers you follow on OpenAlex, stores them in a local SQLite database, and serves a
small reviewer page on http://127.0.0.1:8766 (settings at /settings).

Commands:
  python3 scholar.py review      start the reviewer and open it in your browser
  python3 scholar.py scan        import new Scholar alert emails (never changes Gmail)
  python3 scholar.py follows     import papers by / citing the researchers chosen in Settings
  python3 scholar.py abstracts   fetch missing abstracts (arXiv / OpenAlex)
  python3 scholar.py train       retrain the interest model on your decisions
  python3 scholar.py status      show database counts

Standard library only (Python 3.9+). Linux, macOS and Windows (there: `py scholar.py ...`).
"""
import argparse
import collections
import configparser
import email
import email.policy
import email.utils
try:
    import fcntl  # Linux / macOS
except ImportError:  # Windows
    fcntl = None
    import msvcrt
import html
import imaplib
import json
import math
import os
import random
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get('SCHOLAR_DB') or os.path.join(HERE, 'scholar.db')
CONFIG_PATH = os.environ.get('SCHOLAR_CONFIG') or os.path.join(HERE, 'config.ini')
REVIEWER_PATH = os.path.join(HERE, 'reviewer.html')
SETTINGS_PATH = os.path.join(HERE, 'settings.html')
LOCK_PATH = DB_PATH + '.lock'

STATUSES = ('Interested', 'Maybe', 'Not interested')


# ───────────────────────── config ─────────────────────────

def load_config():
    cp = configparser.ConfigParser()
    cp.read_dict({
        'gmail': {'user': '', 'app_password': '', 'host': 'imap.gmail.com'},
        'scan': {'sender': 'scholaralerts-noreply@google.com', 'archive': 'true', 'auto': 'true',
                 'daily_time': '07:00'},
        'abstracts': {'contact_email': '', 'openalex_api_key': ''},
        'review': {'port': '8766'},
    })
    cp.read(CONFIG_PATH, encoding='utf-8-sig')  # utf-8-sig: Windows Notepad may add a BOM
    return {
        'user': os.environ.get('SCHOLAR_GMAIL_USER') or cp['gmail']['user'].strip(),
        # Gmail app password (myaccount.google.com/apppasswords): read mail over IMAP, no weekly re-login.
        'app_password': re.sub(r'\s+', '', os.environ.get('SCHOLAR_APP_PASSWORD') or cp['gmail']['app_password']),
        'host': cp['gmail']['host'].strip(),
        'sender': cp['scan']['sender'].strip().lower(),
        'archive': False,
        'auto': cp['scan'].getboolean('auto'),
        'daily_time': cp['scan']['daily_time'].strip(),
        'contact_email': cp['abstracts']['contact_email'].strip(),
        'openalex_key': os.environ.get('SCHOLAR_OPENALEX_KEY') or cp['abstracts']['openalex_api_key'].strip(),
        'port': cp['review'].getint('port'),
    }


def gmail_ready(cfg):
    """Gmail can be read: an app password (IMAP), or a Google sign-in (token.json from gmail_client.py)."""
    return bool(cfg.get('app_password') and cfg.get('user')) or os.path.isfile(os.path.join(HERE, 'token.json'))


def require_gmail(cfg):
    if not gmail_ready(cfg):
        raise RuntimeError('Gmail is not set up: put your Gmail address and an app password under [gmail] in config.ini.')


# ───────────────────────── small helpers ─────────────────────────

def utcnow():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def norm(s):
    s = unicodedata.normalize('NFKD', str(s or '').lower())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]', '', s)


def plain(s):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]*>', ' ', s or ''))).strip()


def query_param(url, name):
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(str(url or '')).query, keep_blank_values=True)
    except ValueError:
        return ''
    v = q.get(name)
    return v[0] if v else ''


def arxiv_id(s):
    m = re.search(r'(?:arxiv:|arxiv\.org/(?:abs|pdf|html)/)(\d{4}\.\d{4,5})', str(s or ''), re.I)
    return m.group(1) if m else ''


def doi_of(s):
    m = re.search(r'10\.\d{4,9}/[^\s?#<>"\']+', str(s or ''), re.I)
    return re.sub(r'[.,;)\]]+$', '', m.group(0)).lower() if m else ''


def paper_keys(p):
    keys = []
    joined = ' '.join(str(p.get(k) or '') for k in ('id', 'url', 'publication'))
    a, d = arxiv_id(joined), doi_of(joined)
    g = query_param(p.get('scholar_url'), 'd')
    if a:
        keys.append('arxiv:' + a)
    if d:
        keys.append('doi:' + d)
    if re.fullmatch(r'\d+', g or ''):
        keys.append('scholar:' + g)
    if p.get('title') and norm(p['title']):
        keys.append('title:' + norm(p['title']))
    if p.get('id'):
        keys.append(str(p['id']))
    keys += p.get('extra_keys') or []
    return list(dict.fromkeys(keys))


def add_unique(a, b):
    items = []
    for x in (a, b):
        items += [y.strip() for y in str(x or '').split(' | ')]
    return ' | '.join(dict.fromkeys(y for y in items if y))


def min_date(a, b):
    return b if not a else a if not b else min(a, b)


def max_date(a, b):
    return b if not a else a if not b else max(a, b)


def alert_type(subject):
    s = str(subject or '').lower()
    if 'citation' in s:
        return 'Citation'
    if 'related research' in s:
        return 'Related research'
    if 'new articles' in s:
        return 'New articles'
    if 'new results' in s:
        return 'Search alert'
    return 'Other'


# ───────────────────────── Scholar email parser ─────────────────────────

A_RE = re.compile(r'<a\b([^>]*)>(.*?)</a>', re.I | re.S)
HREF_RE = re.compile(r'''\bhref\s*=\s*["']([^"']+)["']''', re.I)
# Scholar puts "Authors - Venue, Year" (or just "Authors") in a green div right after the title link.
AUTHORS_RE = re.compile(r'<div[^>]*color\s*:\s*#006621[^>]*>(.*?)</div>', re.I | re.S)
SNIPPET_RE = re.compile(r'<div[^>]*class=["\'][^"\']*gse_alrt_sni[^"\']*["\'][^>]*>(.*?)</div>', re.I | re.S)
FOOTER_RE = re.compile(r'This message was sent by Google Scholar|See all recommendations|Cancel alert|<hr\b', re.I)
SKIP_LINE_RE = re.compile(r'^(?:Save|Quick read|Cites:|Twitter|LinkedIn|Facebook)\b', re.I)


def parse_scholar(h):
    """Extract papers from the HTML body of one Scholar alert email."""
    links = []
    for m in A_RE.finditer(h):
        hm = HREF_RE.search(m.group(1))
        if not hm:
            continue
        u = html.unescape(hm.group(1))
        if not re.search(r'scholar\.google\.[a-z.]+/scholar_url\?', u, re.I):
            continue
        if query_param(u, 'oi') != 'scholaralrt' or not re.fullmatch(r'\d+', query_param(u, 'pos')):
            continue
        title = re.sub(r'^\[(?:PDF|HTML|CITATION|BOOK|B)\]\s*', '', plain(m.group(2)), flags=re.I)
        if len(title) < 8:
            continue
        links.append({'title': title, 'url': u, 'start': m.start(), 'end': m.end()})

    seen, out = set(), []
    for i, l in enumerate(links):
        section = h[l['end']:links[i + 1]['start'] if i + 1 < len(links) else len(h)]
        if i + 1 == len(links):
            f = FOOTER_RE.search(section)
            if f:
                section = section[:f.start()]
        t = re.sub(r'<br\s*/?>', '\n', section, flags=re.I)
        t = re.sub(r'</(?:div|p|tr|td|table|h3|li)>', '\n', t, flags=re.I)
        t = html.unescape(re.sub(r'<[^>]+>', ' ', t))
        lines = [x for x in (re.sub(r'\s+', ' ', y).strip() for y in t.split('\n')) if x]
        am = AUTHORS_RE.search(section)
        if am:
            meta = re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', am.group(1)))).strip()
        else:  # older/other layouts: first line before the snippet that looks like "Authors - Venue"
            sn0 = SNIPPET_RE.search(section)
            head = plain(section[:sn0.start()]) if sn0 else None
            meta = next((x for x in lines if re.search(r'\s[-–]\s', x) and (head is None or x in head)), '')
        parts = re.split(r'\s[-–]\s', meta) if meta else ['']
        years = re.findall(r'\b(?:19|20)\d{2}\b', meta)
        cite = re.search(r'Cites:\s*(.*?)(?:\s+Save\b|\s+Quick read\b|$)', plain(section), re.I)
        sn = SNIPPET_RE.search(section)
        if sn:
            snippet = plain(sn.group(1))
        else:
            start = lines.index(meta) + 1 if meta in lines else 0
            snippet = ' '.join([x for x in lines[start:] if not SKIP_LINE_RE.match(x)][:10])
        p = {
            'title': l['title'],
            'authors': parts[0].strip(),
            'publication': ' - '.join(parts[1:]).strip(),
            'year': years[-1] if years else '',
            'url': query_param(l['url'], 'url') or l['url'],
            'scholar_url': l['url'],
            'snippet': snippet[:2000],
            'cited_work': cite.group(1).strip()[:500] if cite else '',
        }
        p['id'] = (paper_keys(p) or ['title:' + norm(p['title'])])[0]
        k = norm(p['title'])
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


# ───────────────────────── database ─────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers(
  paper_id INTEGER PRIMARY KEY,
  canonical_key TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  title_key TEXT NOT NULL,
  authors TEXT NOT NULL DEFAULT '',
  year TEXT NOT NULL DEFAULT '',
  publication TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',
  scholar_url TEXT NOT NULL DEFAULT '',
  snippet TEXT NOT NULL DEFAULT '',
  first_seen TEXT,
  last_seen TEXT,
  alert_types TEXT NOT NULL DEFAULT '',
  alert_subjects TEXT NOT NULL DEFAULT '',
  cited_works TEXT NOT NULL DEFAULT '',
  abstract TEXT NOT NULL DEFAULT '',
  abstract_source TEXT NOT NULL DEFAULT '',
  abstract_status TEXT NOT NULL DEFAULT 'Pending',
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS aliases(
  alias TEXT PRIMARY KEY,
  paper_id INTEGER NOT NULL REFERENCES papers(paper_id)
);
CREATE TABLE IF NOT EXISTS mentions(
  mention_id INTEGER PRIMARY KEY,
  paper_id INTEGER NOT NULL REFERENCES papers(paper_id),
  email_id TEXT NOT NULL,
  email_date TEXT,
  subject TEXT,
  alert_type TEXT,
  cited_work TEXT,
  paper_title TEXT,
  title_key TEXT NOT NULL,
  UNIQUE(email_id, title_key)
);
CREATE INDEX IF NOT EXISTS mentions_paper ON mentions(paper_id);
CREATE TABLE IF NOT EXISTS emails(
  email_id TEXT PRIMARY KEY,
  email_date TEXT,
  subject TEXT,
  papers_found INTEGER,
  processed_at TEXT
);
CREATE TABLE IF NOT EXISTS decisions(
  paper_id INTEGER PRIMARY KEY REFERENCES papers(paper_id),
  status TEXT NOT NULL CHECK(status IN ('Interested','Maybe','Not interested')),
  priority TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '',
  reviewed_at TEXT
);
CREATE TABLE IF NOT EXISTS errors(
  error_id INTEGER PRIMARY KEY,
  ref TEXT,
  kind TEXT,
  error TEXT,
  at TEXT
);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS cited_titles(  -- full titles for "Cites: ..." titles that Scholar cut off with "…"
  short TEXT PRIMARY KEY,
  full TEXT NOT NULL DEFAULT '',          -- '' = looked up, not found
  checked_at TEXT
);
CREATE TABLE IF NOT EXISTS follows(
  author_id TEXT PRIMARY KEY,          -- OpenAlex author id, e.g. A5020769134
  name TEXT NOT NULL,
  institution TEXT NOT NULL DEFAULT '',
  papers INTEGER NOT NULL DEFAULT 1,   -- import papers they wrote
  citations INTEGER NOT NULL DEFAULT 0,-- import papers that cite their work
  since TEXT NOT NULL,                 -- only papers published on/after this date (YYYY-MM-DD)
  added_at TEXT,
  last_import TEXT,
  last_result TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS paper_scores(  -- interest model: how well each paper matches your past "Interested" choices
  paper_id INTEGER PRIMARY KEY REFERENCES papers(paper_id) ON DELETE CASCADE,
  score REAL NOT NULL,
  top_pct REAL NOT NULL                -- 1 = in the best-matching 1% of all papers
);
"""


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=30000')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.executescript(SCHEMA)
    return conn


def get_meta(conn, key):
    r = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return r[0] if r else None


def set_meta(conn, key, value):
    with conn:
        conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (key, value))


def log_error(conn, ref, kind, err):
    with conn:
        conn.execute('INSERT INTO errors(ref,kind,error,at) VALUES(?,?,?,?)', (str(ref), kind, str(err)[:2000], utcnow()))


class Busy(Exception):
    pass


class JobLock:
    """Cross-process lock so `scan`, `abstracts` and `init` never run at the same time."""

    def __enter__(self):
        self.f = open(LOCK_PATH, 'a+')
        try:
            if fcntl:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)  # lock the first byte, fail at once if taken
        except OSError:  # BlockingIOError on Linux/macOS, PermissionError on Windows
            self.f.close()
            raise Busy('Another scan / abstracts job is already running')
        return self

    def __exit__(self, *exc):
        if fcntl:
            fcntl.flock(self.f, fcntl.LOCK_UN)
        else:
            self.f.seek(0)
            msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
        self.f.close()


# ───────────────────────── importing one email ─────────────────────────

class NotScholar(Exception):
    pass


class NoPapers(Exception):
    pass


def email_date_iso(msg):
    try:
        d = email.utils.parsedate_to_datetime(str(msg.get('Date')))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except Exception:
        return utcnow()


def store_paper(conn, p, source_id, date, subject, atype):
    """Save one paper sighting (from an alert email or an OpenAlex follow), merging with known papers.
    Call inside a transaction. Returns (new_paper, new_mention) as 0/1. Re-storing the same sighting changes nothing."""
    keys = paper_keys(p)
    pid = None
    for k in keys:
        r = conn.execute('SELECT paper_id FROM aliases WHERE alias=?', (k,)).fetchone()
        if r:
            pid = r[0]
            break
    new_paper = 0
    if pid is None:
        cur = conn.execute(
            'INSERT INTO papers(canonical_key,title,title_key,authors,year,publication,url,scholar_url,'
            'snippet,first_seen,last_seen,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (p['id'], p['title'], norm(p['title']), p['authors'], p['year'], p['publication'], p['url'],
             p['scholar_url'], p['snippet'], date, date, utcnow()))
        pid = cur.lastrowid
        new_paper = 1
    else:
        # Fill in anything the first sighting was missing.
        conn.execute(
            "UPDATE papers SET authors=CASE WHEN authors='' THEN ? ELSE authors END,"
            " year=CASE WHEN year='' THEN ? ELSE year END,"
            " publication=CASE WHEN publication='' THEN ? ELSE publication END,"
            " url=CASE WHEN url='' THEN ? ELSE url END,"
            " snippet=CASE WHEN length(snippet)<length(?) THEN ? ELSE snippet END"
            " WHERE paper_id=?",
            (p['authors'], p['year'], p['publication'], p['url'], p['snippet'], p['snippet'], pid))
    if p.get('abstract'):  # OpenAlex results come with the full abstract
        conn.execute("UPDATE papers SET abstract=?,abstract_source=?,abstract_status='Complete' "
                     "WHERE paper_id=? AND abstract_status!='Complete'", (p['abstract'], p['abstract_source'], pid))
    conn.executemany('INSERT OR IGNORE INTO aliases(alias,paper_id) VALUES(?,?)', [(k, pid) for k in keys])
    cur = conn.execute(
        'INSERT OR IGNORE INTO mentions(paper_id,email_id,email_date,subject,alert_type,cited_work,'
        'paper_title,title_key) VALUES(?,?,?,?,?,?,?,?)',
        (pid, source_id, date, subject, atype, p['cited_work'], p['title'], norm(p['title'])))
    new_mention = cur.rowcount
    if not new_mention:  # already recorded (e.g. a daily follow import finding the same paper again): nothing changes
        return new_paper, new_mention
    r = conn.execute('SELECT first_seen,last_seen,alert_types,alert_subjects,cited_works FROM papers '
                     'WHERE paper_id=?', (pid,)).fetchone()
    conn.execute('UPDATE papers SET first_seen=?,last_seen=?,alert_types=?,alert_subjects=?,cited_works=? '
                 'WHERE paper_id=?',
                 (min_date(r[0], date), max_date(r[1], date), add_unique(r[2], atype),
                  add_unique(r[3], subject), add_unique(r[4], p['cited_work']), pid))
    return new_paper, new_mention


def process_message(conn, email_id, raw, sender):
    """Store all papers from one raw email. Idempotent: re-importing the same email changes nothing."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    frm = email.utils.parseaddr(str(msg.get('From', '')))[1].lower()
    if frm != sender:
        raise NotScholar('Not from %s (from %s)' % (sender, frm))
    subject = str(msg.get('Subject', '') or '')
    date = email_date_iso(msg)
    body = msg.get_body(preferencelist=('html',))
    if body is None:
        raise NoPapers('No HTML body')
    found = parse_scholar(body.get_content())
    if not found:
        raise NoPapers('No papers extracted')
    atype = alert_type(subject)
    new_papers = new_mentions = 0
    with conn:
        for p in found:
            np, nm = store_paper(conn, p, email_id, date, subject, atype)
            new_papers += np
            new_mentions += nm
        conn.execute('INSERT INTO emails(email_id,email_date,subject,papers_found,processed_at) VALUES(?,?,?,?,?) '
                     'ON CONFLICT(email_id) DO UPDATE SET papers_found=excluded.papers_found,'
                     'processed_at=excluded.processed_at',
                     (email_id, date, subject, len(found), utcnow()))
    return {'found': len(found), 'new_papers': new_papers, 'new_mentions': new_mentions}


# ───────────────────────── Gmail over IMAP ─────────────────────────

def run_init(cfg, force=False, confirm=None, gmail_factory=None):
    return run_scan(cfg, gmail_factory=gmail_factory)


GMAIL_RATE_WAITS = (60, 60, 90, 120, 180)  # seconds; Gmail's limit is per minute, so wait a full window


def gmail_rate_limited(e):
    """True for Gmail's short-term rate limits (worth waiting out), not daily quotas or other errors."""
    status = getattr(getattr(e, 'resp', None), 'status', None)
    if status == 429:
        return True
    content = getattr(e, 'content', b'') or b''
    if isinstance(content, bytes):
        content = content.decode('utf-8', 'replace')
    return status == 403 and ('rateLimitExceeded' in content or 'userRateLimitExceeded' in content)


def gmail_execute(make_request, sleep=time.sleep, waits=GMAIL_RATE_WAITS):
    """Run a Gmail API request, waiting out per-minute rate limits instead of failing the whole scan."""
    from googleapiclient.errors import HttpError
    for attempt in range(len(waits) + 1):
        try:
            return make_request().execute(num_retries=3)
        except HttpError as e:
            if not gmail_rate_limited(e) or attempt == len(waits):
                raise
            sleep(waits[attempt])


IMAP_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) "(?:[^"]*)" (?P<name>.+)$')
IMAP_MSGID_RE = re.compile(rb'X-GM-MSGID (\d+)')
IMAP_UID_RE = re.compile(rb'UID (\d+)')


def imap_all_mail(M):
    """Gmail's "All Mail" folder (its name depends on the account language), so archived alerts count too."""
    typ, boxes = M.list()
    for b in boxes or []:
        m = IMAP_LIST_RE.match(b or b'')
        if m and b'\\All' in m.group('flags'):
            return m.group('name').decode()
    return '"[Gmail]/All Mail"'


def run_scan_imap(cfg, progress=None, imap_factory=None):
    """Same as run_scan, reading Gmail over IMAP with an app password. Read-only: the folder is opened
    read-only and bodies are fetched with BODY.PEEK, so nothing is marked read or moved."""
    user, account = cfg['user'], cfg['user'].lower()
    with JobLock():
        M = (imap_factory or (lambda: imaplib.IMAP4_SSL(cfg.get('host') or 'imap.gmail.com', timeout=60)))()
        try:
            try:
                M.login(user, cfg['app_password'])
            except imaplib.IMAP4.error as e:
                raise RuntimeError('Gmail did not accept the app password for %s (%s). Check [gmail] user and '
                                   'app_password in config.ini, or create a new one at '
                                   'myaccount.google.com/apppasswords.' % (user, e))
            typ, _ = M.select(imap_all_mail(M), readonly=True)
            if typ != 'OK':
                raise RuntimeError('Could not open the Gmail "All Mail" folder')
            conn = db()
            try:
                previous = get_meta(conn, 'gmail_account')
                if previous and previous.lower() != account:
                    raise RuntimeError('Gmail account differs from database account')
                set_meta(conn, 'gmail_account', user)
                typ, data = M.uid('SEARCH', 'X-GM-RAW', '"from:%s"' % cfg['sender'])
                uids = (data[0] or b'').split() if typ == 'OK' else []
                # Gmail's X-GM-MSGID is the same number the API version stored, so nothing is imported twice.
                ids = []
                for i in range(0, len(uids), 500):
                    typ, rows = M.uid('FETCH', b','.join(uids[i:i + 500]).decode(), '(X-GM-MSGID)')
                    for row in rows or []:
                        line = row[0] if isinstance(row, tuple) else row
                        mm, mu = IMAP_MSGID_RE.search(line or b''), IMAP_UID_RE.search(line or b'')
                        if mm and mu:
                            ids.append((mm.group(1).decode(), mu.group(1).decode()))
                known = {r[0] for r in conn.execute('SELECT email_id FROM emails')}
                ids = [(eid, uid) for eid, uid in dict(ids).items() if eid not in known]
                st = dict(total=len(ids), done=0, emails=0, papers=0, mentions=0, archived=0, errors=0, skipped=0)
                if progress: progress(st)
                for eid, uid in ids:
                    try:
                        typ, data = M.uid('FETCH', uid, '(BODY.PEEK[])')
                        raw = next((d[1] for d in data or [] if isinstance(d, tuple)), None)
                        if typ != 'OK' or raw is None:
                            raise RuntimeError('Could not read message %s' % eid)
                        res = process_message(conn, eid, raw, cfg['sender'])
                        st['emails'] += 1
                        st['papers'] += res['new_papers']
                        st['mentions'] += res['new_mentions']
                    except NotScholar:
                        st['skipped'] += 1
                    except (imaplib.IMAP4.abort, OSError):
                        raise
                    except Exception as e:
                        log_error(conn, eid, 'scan', e)
                        st['errors'] += 1
                    st['done'] += 1
                    if progress: progress(st)
                set_meta(conn, 'init_done', utcnow())
                set_meta(conn, 'last_scan', utcnow())
                set_meta(conn, 'last_scan_summary', json.dumps(st))
                return st
            finally:
                conn.close()
        finally:
            try:
                M.logout()
            except Exception:
                pass


def run_scan(cfg, progress=None, gmail_factory=None, sleep=time.sleep):
    if cfg.get('app_password') and not gmail_factory:
        return run_scan_imap(cfg, progress)
    require_gmail(cfg)
    import base64
    if gmail_factory is None:
        try:  # older Google sign-in method (token.json); not needed with an app password
            from gmail_client import get_gmail_service
        except ImportError:
            raise RuntimeError('Gmail is not set up: put your Gmail address and an app password under [gmail] in config.ini.')
    with JobLock():
        service = (gmail_factory or get_gmail_service)()
        users = service.users()
        account = users.getProfile(userId='me').execute()['emailAddress']
        conn = db()
        try:
            previous = get_meta(conn, 'gmail_account')
            if previous and previous.lower() != account.lower():
                raise RuntimeError('Gmail account differs from database account')
            if cfg['user'] and cfg['user'].lower() != account.lower():
                raise RuntimeError('Gmail account differs from configured account')
            set_meta(conn, 'gmail_account', account)
            ids = []
            page = None
            while True:
                r = gmail_execute(lambda: users.messages().list(
                    userId='me', q='from:' + cfg['sender'], maxResults=500, pageToken=page), sleep)
                ids.extend(m['id'] for m in r.get('messages', []))
                page = r.get('nextPageToken')
                if not page:
                    break
            known = {r[0] for r in conn.execute('SELECT email_id FROM emails')}
            ids = [i for i in dict.fromkeys(ids) if str(int(i, 16)) not in known]
            st = dict(total=len(ids), done=0, emails=0, papers=0, mentions=0, archived=0, errors=0, skipped=0)
            if progress: progress(st)
            for mid in ids:
                eid = str(int(mid, 16))
                try:
                    r = gmail_execute(lambda: users.messages().get(userId='me', id=mid, format='raw'), sleep)
                    raw = base64.urlsafe_b64decode(r['raw'] + '=' * (-len(r['raw']) % 4))
                    res = process_message(conn, eid, raw, cfg['sender'])
                    st['emails'] += 1
                    st['papers'] += res['new_papers']
                    st['mentions'] += res['new_mentions']
                except NotScholar:
                    st['skipped'] += 1
                except Exception as e:
                    from googleapiclient.errors import HttpError
                    if isinstance(e, HttpError): raise
                    log_error(conn, eid, 'scan', e)
                    st['errors'] += 1
                st['done'] += 1
                if progress: progress(st)
            set_meta(conn, 'init_done', utcnow())
            set_meta(conn, 'last_scan', utcnow())
            set_meta(conn, 'last_scan_summary', json.dumps(st))
            return st
        finally:
            conn.close()


class RateLimited(RuntimeError):
    """A source keeps refusing requests (HTTP 429/503); stop and try again on a later run."""


HTTP_RATE_WAITS = (5, 20, 60, 120)  # seconds between retries when no Retry-After is given
HTTP_MAX_WAIT = 300                 # a longer Retry-After means a daily limit: give up for this run


def retry_after_seconds(value):
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def http_get(url, accept='application/json', contact='', sleep=time.sleep, waits=HTTP_RATE_WAITS, headers=None):
    ua = 'scholar-reviewer/1.0' + (' (mailto:%s)' % contact if contact else '')
    req = urllib.request.Request(url, headers=dict({'User-Agent': ua, 'Accept': accept}, **(headers or {})))
    for attempt in range(len(waits) + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503):
                return e.code, ''
            wait = retry_after_seconds(e.headers.get('Retry-After') if e.headers else None)
            if attempt == len(waits) or (wait is not None and wait > HTTP_MAX_WAIT):
                raise RateLimited('%s HTTP %s (rate limited)' % (urllib.parse.urlsplit(url).hostname, e.code))
            sleep(wait if wait is not None else waits[attempt])


def clean_abstract(s):
    s = re.sub(r'^\s*(?:abstract)[\s:.]*', '', plain(s), flags=re.I)
    return s


def fetch_arxiv(aid, contact=''):
    code, body = http_get('https://export.arxiv.org/api/query?id_list=' + urllib.parse.quote(aid),
                          'application/atom+xml', contact)
    if code != 200:
        raise RuntimeError('arXiv HTTP %s' % code)
    ns = {'a': 'http://www.w3.org/2005/Atom'}
    for entry in ET.fromstring(body).findall('a:entry', ns):
        s = entry.find('a:summary', ns)
        if s is not None and s.text:
            text = clean_abstract(s.text)
            if len(text) > 80:
                return {'abstract': text, 'source': 'arXiv'}
    return None


def openalex_abstract(work):
    idx = work.get('abstract_inverted_index')
    if not idx:
        return ''
    words = {}
    for word, positions in idx.items():
        for pos in positions:
            if isinstance(pos, int) and 0 <= pos < 20000:
                words[pos] = word
    return clean_abstract(' '.join(words[k] for k in sorted(words)))


def openalex_headers(key):
    # Without a key, OpenAlex only allows a small free daily budget shared by everyone on this IP address.
    return {'Authorization': 'Bearer ' + key} if key else {}


def fetch_openalex_doi(doi, contact='', key=''):
    url = 'https://api.openalex.org/works/https://doi.org/' + urllib.parse.quote(doi, safe='/')
    if contact:
        url += '?mailto=' + urllib.parse.quote(contact)
    code, body = http_get(url, contact=contact, headers=openalex_headers(key))
    if code == 404:
        return None
    if code != 200:
        raise RuntimeError('OpenAlex HTTP %s' % code)
    text = openalex_abstract(json.loads(body))
    return {'abstract': text, 'source': 'OpenAlex (DOI)'} if len(text) > 80 else None


def fetch_openalex_title(title, contact='', key=''):
    url = 'https://api.openalex.org/works?search=' + urllib.parse.quote(title) + '&per-page=5'
    if contact:
        url += '&mailto=' + urllib.parse.quote(contact)
    code, body = http_get(url, contact=contact, headers=openalex_headers(key))
    if code != 200:
        raise RuntimeError('OpenAlex HTTP %s' % code)
    for w in json.loads(body).get('results') or []:
        if norm(w.get('display_name') or w.get('title')) != norm(title):
            continue
        text = openalex_abstract(w)
        if len(text) > 80:
            return {'abstract': text, 'source': 'OpenAlex'}
    return None


def run_abstracts(cfg, progress=None, include_unavailable=False):
    """Fetch abstracts for papers that are Pending (or Retry later). arXiv first, then OpenAlex by DOI, then by title."""
    with JobLock():
        conn = db()
        statuses = ['Pending', 'Retry later'] + (['Not available'] if include_unavailable else [])
        rows = conn.execute('SELECT paper_id,canonical_key,title,url,publication FROM papers WHERE abstract_status '
                            'IN (%s) ORDER BY paper_id' % ','.join('?' * len(statuses)), statuses).fetchall()
        st = {'total': len(rows), 'done': 0, 'completed': 0, 'unavailable': 0, 'errors': 0}
        try:
            st['fullTitles'] = resolve_cited_titles(cfg, conn)
        except Exception as e:  # e.g. OpenAlex limit reached: titles stay short until next time
            log_error(conn, 'cited_titles', 'abstract', e)
        if progress:
            progress(st)
        contact = cfg['contact_email']
        key = cfg.get('openalex_key', '')
        for r in rows:
            joined = ' '.join([r['canonical_key'], r['url'], r['publication']])
            try:
                result = None
                aid, d = arxiv_id(joined), doi_of(joined)
                if aid:
                    time.sleep(3)  # arXiv asks for ≥3 s between API calls
                    result = fetch_arxiv(aid, contact)
                if not result and d:
                    time.sleep(0.2)
                    result = fetch_openalex_doi(d, contact, key)
                if not result:
                    time.sleep(0.2)
                    result = fetch_openalex_title(r['title'], contact, key)
                with conn:
                    if result:
                        conn.execute("UPDATE papers SET abstract=?,abstract_source=?,abstract_status='Complete' "
                                     "WHERE paper_id=?", (result['abstract'], result['source'], r['paper_id']))
                        st['completed'] += 1
                    else:
                        conn.execute("UPDATE papers SET abstract_status='Not available' WHERE paper_id=?",
                                     (r['paper_id'],))
                        st['unavailable'] += 1
            except RateLimited as e:
                # The source is still refusing after waiting (or asked us to come back much later).
                # Leave this and the remaining papers as they are, so the next run picks them up.
                log_error(conn, r['paper_id'], 'abstract', e)
                st['stopped'] = str(e)
                if 'openalex' in st['stopped'] and not key:
                    st['stopped'] += ('. OpenAlex needs a free API key (https://help.openalex.org/api/authentication): '
                                      'add openalex_api_key = YOUR_KEY under [abstracts] in config.ini')
                if progress:
                    progress(st)
                break
            except Exception as e:
                with conn:
                    conn.execute("UPDATE papers SET abstract_status='Retry later' WHERE paper_id=?", (r['paper_id'],))
                log_error(conn, r['paper_id'], 'abstract', e)
                st['errors'] += 1
            st['done'] += 1
            if progress:
                progress(st)
        return st


# ───────────────────────── followed researchers (OpenAlex) ─────────────────────────

FOLLOW_CAP = 1000          # most papers imported per researcher and kind in one run (newest first)
CITES_CHUNK = 50           # OpenAlex allows up to 100 OR-ed ids per filter; 50 keeps URLs short
WORK_FIELDS = 'id,doi,display_name,publication_date,authorships,primary_location,abstract_inverted_index,ids,referenced_works'
AUTHOR_ID_RE = re.compile(r'A\d{4,12}')
DATE_RE = re.compile(r'\d{4}-\d{2}-\d{2}')


def openalex_get(cfg, path, params):
    """GET an OpenAlex API path and return the JSON. Raises RateLimited / RuntimeError like the abstract lookups."""
    qs = urllib.parse.urlencode(dict(params, **({'mailto': cfg['contact_email']} if cfg.get('contact_email') else {})),
                                safe=':,|*')
    code, body = http_get('https://api.openalex.org' + path + '?' + qs, contact=cfg.get('contact_email', ''),
                          headers=openalex_headers(cfg.get('openalex_key', '')))
    if code != 200:
        raise RuntimeError('OpenAlex HTTP %s' % code)
    return json.loads(body)


def short_id(openalex_url):
    return str(openalex_url or '').rsplit('/', 1)[-1]


def search_authors(cfg, q):
    q = str(q or '').strip()
    if len(q) < 2:
        raise ValueError('Type at least 2 letters of the name')
    d = openalex_get(cfg, '/authors', {'search': q, 'per-page': 12,
                                       'select': 'id,display_name,works_count,cited_by_count,last_known_institutions,topics'})
    out = []
    for a in d.get('results') or []:
        inst = [i.get('display_name') for i in (a.get('last_known_institutions') or []) if i.get('display_name')]
        out.append({'id': short_id(a['id']), 'name': a.get('display_name') or '', 'institution': ', '.join(inst[:2]),
                    'works': a.get('works_count') or 0, 'citedBy': a.get('cited_by_count') or 0,
                    'topics': [t.get('display_name') for t in (a.get('topics') or [])[:3] if t.get('display_name')]})
    return out


def clean_follow(data):
    aid = str(data.get('author_id') or '').strip()
    if not AUTHOR_ID_RE.fullmatch(aid):
        raise ValueError('Invalid OpenAlex author id')
    since = str(data.get('since') or '').strip()
    if not DATE_RE.fullmatch(since):
        raise ValueError('Date must look like 2025-01-01')
    return {'author_id': aid, 'name': str(data.get('name') or aid)[:200], 'institution': str(data.get('institution') or '')[:300],
            'papers': 1 if data.get('papers') else 0, 'citations': 1 if data.get('citations') else 0, 'since': since}


# Keyboard shortcuts for the review page, edited on the Settings page. Keys are KeyboardEvent.code values
# (physical keys, so they work with any keyboard layout, e.g. Hebrew). Several keys per action.
SHORTCUT_ACTIONS = [
    ('interested', 'Interested', ['Digit1', 'Numpad1']),
    ('maybe', 'Maybe', ['Digit2', 'Numpad2']),
    ('reject', 'Reject', ['Digit3', 'Numpad3']),
    ('back', 'Back (previous paper)', ['KeyR', 'ArrowLeft']),
    ('forward', 'Forward (next paper)', ['KeyF', 'ArrowRight']),
    ('open', 'Open the paper', ['KeyE', 'KeyO']),
    ('abstract', 'Show / hide the full abstract', ['KeyA']),
    ('mentions', 'Show / hide Scholar mentions', ['KeyM']),
    ('theme', 'Dark / light mode', ['KeyL']),
]
KEY_CODE_RE = re.compile(r'^[A-Za-z][A-Za-z0-9]{0,24}$')
RESERVED_KEYS = {'Escape', 'Tab', 'Enter', 'NumpadEnter', 'Space'}


def get_shortcuts(conn):
    row = conn.execute("SELECT value FROM meta WHERE key='shortcuts'").fetchone()
    try:
        saved = json.loads(row[0]) if row else {}
    except ValueError:
        saved = {}
    return {'actions': [{'id': a, 'label': label, 'keys': saved.get(a, keys) if isinstance(saved.get(a, keys), list) else keys,
                         'defaults': keys} for a, label, keys in SHORTCUT_ACTIONS]}


def save_shortcuts(conn, data):
    if data.get('reset'):
        conn.execute("DELETE FROM meta WHERE key='shortcuts'")
        conn.commit()
        return get_shortcuts(conn)
    keys = data.get('keys')
    if not isinstance(keys, dict):
        raise ValueError('keys must be an object')
    clean, used = {}, {}
    for a, label, _ in SHORTCUT_ACTIONS:
        lst = keys.get(a, [])
        if not isinstance(lst, list) or len(lst) > 8:
            raise ValueError('Bad key list for ' + label)
        out = []
        for k in lst:
            if not isinstance(k, str) or not KEY_CODE_RE.match(k) or k in RESERVED_KEYS:
                raise ValueError('Key not allowed: %s' % k)
            if k in used and used[k] != a:
                raise ValueError('%s is used twice' % k)
            if k not in out:
                out.append(k)
                used[k] = a
        clean[a] = out
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('shortcuts', ?)", (json.dumps(clean),))
    conn.commit()
    return get_shortcuts(conn)


def list_follows(conn):
    return [dict(r) for r in conn.execute('SELECT * FROM follows ORDER BY name COLLATE NOCASE')]


def save_follow(conn, data):
    f = clean_follow(data)
    with conn:
        conn.execute('INSERT INTO follows(author_id,name,institution,papers,citations,since,added_at) VALUES(?,?,?,?,?,?,?) '
                     'ON CONFLICT(author_id) DO UPDATE SET name=excluded.name,institution=excluded.institution,'
                     'papers=excluded.papers,citations=excluded.citations,since=excluded.since',
                     (f['author_id'], f['name'], f['institution'], f['papers'], f['citations'], f['since'], utcnow()))
    return {'ok': True}


def follow_only_papers(conn, aid):
    """Papers that are in the list only because of this follow (no Scholar alert, no other followed researcher),
    with their decision: [(paper_id, status)]."""
    return conn.execute("""
        SELECT p.paper_id, coalesce(d.status, '') FROM papers p LEFT JOIN decisions d USING(paper_id)
        WHERE EXISTS (SELECT 1 FROM mentions m WHERE m.paper_id=p.paper_id AND m.email_id LIKE ?)
          AND NOT EXISTS (SELECT 1 FROM mentions m WHERE m.paper_id=p.paper_id AND m.email_id NOT LIKE ?)""",
        ('openalex:%s:%%' % aid, 'openalex:%s:%%' % aid)).fetchall()


def follow_impact(conn, data):
    """What unfollowing would leave behind: papers only this follow brought in, and how many of them you kept."""
    rows = follow_only_papers(conn, str(data.get('author_id') or ''))
    kept = sum(1 for _, st in rows if st in ('Interested', 'Maybe'))
    return {'papers': len(rows), 'kept': kept, 'deletable': len(rows) - kept}


def delete_follow(conn, data):
    """Stop following. With delete_papers, also delete the papers only this follow brought in,
    except ones you marked Interested or Maybe."""
    aid = str(data.get('author_id') or '')
    deleted = 0
    with conn:
        if data.get('delete_papers'):
            ids = [(pid,) for pid, st in follow_only_papers(conn, aid) if st not in ('Interested', 'Maybe')]
            for table in ('paper_scores', 'decisions', 'aliases', 'mentions'):
                conn.executemany('DELETE FROM %s WHERE paper_id=?' % table, ids)
            conn.executemany('DELETE FROM papers WHERE paper_id=?', ids)
            deleted = len(ids)
        conn.execute('DELETE FROM follows WHERE author_id=?', (aid,))
    return {'ok': True, 'deleted': deleted}


def author_work_titles(cfg, aid):
    """{work id: title} for everything the author wrote (needed to find papers that cite them)."""
    titles, cursor = {}, '*'
    while cursor:
        d = openalex_get(cfg, '/works', {'filter': 'author.id:' + aid, 'per-page': 200, 'cursor': cursor,
                                         'select': 'id,display_name'})
        for w in d.get('results') or []:
            titles[short_id(w['id'])] = w.get('display_name') or ''
        cursor = (d.get('meta') or {}).get('next_cursor') if d.get('results') else None
        if len(titles) > 5000:
            break
    return titles


def follow_counts(cfg, data):
    """How many papers an import would bring (for the settings page). Citing counts are an upper estimate:
    a paper citing several of their works in different batches is counted once per batch."""
    f = clean_follow(dict(data, papers=1, citations=1))
    since = 'from_publication_date:' + f['since']
    out = {'papers': openalex_get(cfg, '/works', {'filter': 'author.id:%s,%s' % (f['author_id'], since),
                                                  'per-page': 1, 'select': 'id'})['meta']['count']}
    ids = list(author_work_titles(cfg, f['author_id']))
    citing = 0
    for i in range(0, len(ids), CITES_CHUNK):
        citing += openalex_get(cfg, '/works', {'filter': 'cites:%s,%s' % ('|'.join(ids[i:i + CITES_CHUNK]), since),
                                               'per-page': 1, 'select': 'id'})['meta']['count']
    out['citing'] = citing
    out['cap'] = FOLLOW_CAP
    return out


def work_to_paper(w, cited_work=''):
    authors = [((a.get('author') or {}).get('display_name') or '') for a in (w.get('authorships') or [])]
    authors = [a for a in authors if a]
    loc = w.get('primary_location') or {}
    venue = (loc.get('source') or {}).get('display_name') or ''
    year = (w.get('publication_date') or '')[:4]
    arx = arxiv_id(json.dumps(w.get('ids') or {}) + ' ' + (loc.get('landing_page_url') or ''))
    url = w.get('doi') or loc.get('landing_page_url') or ('https://arxiv.org/abs/' + arx if arx else '') or w.get('id') or ''
    abstract = openalex_abstract(w)
    return {
        'id': 'openalex:' + short_id(w.get('id')),
        'title': plain(w.get('display_name') or ''),
        'authors': ', '.join(authors[:8]) + (', …' if len(authors) > 8 else ''),
        'year': year,
        'publication': ', '.join(x for x in (venue, year) if x),
        'url': url,
        'scholar_url': '',
        'snippet': '',
        'cited_work': cited_work,
        'abstract': abstract if len(abstract) > 80 else '',
        'abstract_source': 'OpenAlex',
        'extra_keys': ['arxiv:' + arx] if arx else [],  # match the same paper seen in a Scholar alert as an arXiv link
    }


def store_work(conn, w, source_id, subject, atype, cited_work=''):
    p = work_to_paper(w, cited_work)
    if not p['title'] or len(p['title']) < 4:
        return 0, 0
    with conn:  # "seen" = when it reached your list (today), not OpenAlex's publication date of its latest version
        return store_paper(conn, p, source_id, utcnow(), subject, atype)


def run_follows(cfg, progress=None, only=None):
    """Import papers by, and papers citing, the researchers on the settings page."""
    with JobLock():
        conn = db()
        try:
            follows = [f for f in list_follows(conn) if (f['papers'] or f['citations']) and (not only or f['author_id'] == only)]
            st = {'total': len(follows), 'done': 0, 'fetched': 0, 'papers': 0, 'mentions': 0, 'errors': 0}
            if progress:
                progress(st)
            for f in follows:
                aid, since, res = f['author_id'], 'from_publication_date:' + f['since'], {}
                try:
                    if f['papers']:
                        n, cursor = 0, '*'
                        while cursor and n < FOLLOW_CAP:
                            d = openalex_get(cfg, '/works', {'filter': 'author.id:%s,%s' % (aid, since), 'per-page': 200,
                                                             'cursor': cursor, 'sort': 'publication_date:desc',
                                                             'select': WORK_FIELDS})
                            for w in d.get('results') or []:
                                a, b = store_work(conn, w, 'openalex:%s:papers' % aid, 'New paper by %s (OpenAlex)' % f['name'],
                                                  'Author paper')
                                n += 1; st['fetched'] += 1; st['papers'] += a; st['mentions'] += b
                            cursor = (d.get('meta') or {}).get('next_cursor') if d.get('results') else None
                            if progress:
                                progress(st)
                        res['papers'] = n
                    if f['citations']:
                        titles = author_work_titles(cfg, aid)
                        ids, n, seen = list(titles), 0, set()
                        for i in range(0, len(ids), CITES_CHUNK):
                            chunk, cursor = ids[i:i + CITES_CHUNK], '*'
                            while cursor and n < FOLLOW_CAP:
                                d = openalex_get(cfg, '/works', {'filter': 'cites:%s,%s' % ('|'.join(chunk), since),
                                                                 'per-page': 200, 'cursor': cursor,
                                                                 'sort': 'publication_date:desc', 'select': WORK_FIELDS})
                                for w in d.get('results') or []:
                                    wid = short_id(w.get('id'))
                                    if wid in seen:
                                        continue
                                    seen.add(wid)
                                    cited = [titles[x] for x in map(short_id, w.get('referenced_works') or []) if x in titles]
                                    a, b = store_work(conn, w, 'openalex:%s:cites' % aid, 'Cites %s (OpenAlex)' % f['name'],
                                                      'Citation', cited[0] if cited else '')
                                    n += 1; st['fetched'] += 1; st['papers'] += a; st['mentions'] += b
                                cursor = (d.get('meta') or {}).get('next_cursor') if d.get('results') else None
                                if progress:
                                    progress(st)
                        res['citing'] = n
                    if any(v >= FOLLOW_CAP for v in res.values()):
                        res['capped'] = FOLLOW_CAP
                except RateLimited as e:
                    log_error(conn, aid, 'follows', e)
                    st['stopped'] = str(e)
                    if 'openalex' in st['stopped'] and not cfg.get('openalex_key'):
                        st['stopped'] += '. OpenAlex needs a free API key: add openalex_api_key under [abstracts] in config.ini'
                    res['error'] = str(e)
                except Exception as e:
                    log_error(conn, aid, 'follows', e)
                    st['errors'] += 1
                    res['error'] = str(e)
                with conn:
                    conn.execute('UPDATE follows SET last_import=?,last_result=? WHERE author_id=?',
                                 (utcnow(), json.dumps(res), aid))
                st['done'] += 1
                if progress:
                    progress(st)
                if st.get('stopped'):
                    break
            return st
        finally:
            conn.close()


# ───────────────────────── reviewer API ─────────────────────────

REASON_PATTERNS = [  # (pattern on the alert subject, kind); the group is the researcher (or search words)
    (re.compile(r'new citations? to articles by (.+)$', re.I), 'cites'),
    (re.compile(r'^Cites (.+) \(OpenAlex\)$'), 'cites'),
    (re.compile(r'^(.+?) - new articles$', re.I), 'paper'),
    (re.compile(r'^New paper by (.+) \(OpenAlex\)$'), 'paper'),
    (re.compile(r'^(.+?) - new related research$', re.I), 'related'),
    (re.compile(r'^(.+?) - new results$', re.I), 'search'),
]


def mention_reason(subject, cited_work):
    """Why a paper is in the list, from one sighting: {kind, person, citedWork}."""
    subject = str(subject or '').strip()
    cited = re.sub(r'[\u200e\u200f\u202a-\u202e]', '', str(cited_work or '')).strip()  # Scholar wraps titles in bidi marks
    cited = re.sub(r'\s*\[(?:PDF|HTML|CITATION|BOOK|B|TXT|DOC|DOCX|PS|RTF)\]\s*$', '', cited, flags=re.I)  # "Title [PDF]" -> "Title"
    for rx, kind in REASON_PATTERNS:
        m = rx.search(subject)
        if m:
            return {'kind': kind, 'person': m.group(1).strip(), 'citedWork': cited if kind == 'cites' else ''}
    return {'kind': 'other', 'person': '', 'citedWork': cited, 'subject': subject}


def is_cut_off(title):
    return str(title or '').rstrip().endswith(('…', '...'))


def find_full_title(cfg, short, person):
    """Full title of a work Scholar cut off, via OpenAlex: same start, and the researcher among its authors."""
    prefix = re.sub(r'\s*(…|\.\.\.)\s*$', '', short).strip()
    if len(norm(prefix)) < 12:
        return ''
    query = re.sub(r'[,:|()"]', ' ', re.sub(r"\\['`^\"~]\{?([A-Za-z])\}?", r'\1', prefix))  # R\'enyi -> Renyi
    d = openalex_get(cfg, '/works', {'filter': 'title.search:' + query, 'per-page': 25,
                                     'select': 'display_name,authorships'})
    surname = norm(str(person or '').split()[-1]) if person else ''
    for w in d.get('results') or []:
        t = plain(w.get('display_name') or '')
        names = ' '.join(norm((a.get('author') or {}).get('display_name')) for a in (w.get('authorships') or []))
        if norm(t).startswith(norm(prefix)) and (not surname or surname in names):
            return t
    return ''


def resolve_cited_titles(cfg, conn, progress=None):
    """Look up full titles for cut-off "Cites" titles not tried yet. Returns how many were found."""
    tried = {r[0] for r in conn.execute('SELECT short FROM cited_titles')}
    todo = {}
    for subject, cited in conn.execute('SELECT subject, cited_work FROM mentions'):
        r = mention_reason(subject, cited)
        if r['kind'] == 'cites' and is_cut_off(r['citedWork']) and r['citedWork'] not in tried:
            todo.setdefault(r['citedWork'], r['person'])
    found = 0
    for i, (short, person) in enumerate(todo.items()):
        full = find_full_title(cfg, short, person)   # RateLimited stops the loop; the rest wait for next time
        found += bool(full)
        with conn:
            conn.execute('INSERT OR REPLACE INTO cited_titles(short,full,checked_at) VALUES(?,?,?)', (short, full, utcnow()))
        if progress:
            progress({'total': len(todo), 'done': i + 1, 'found': found})
    return found


def paper_reasons(conn):
    """{paper_id: [reasons]}, each distinct reason once, in the order first seen."""
    out = {}
    full = dict(conn.execute("SELECT short, full FROM cited_titles WHERE full!=''"))
    for pid, subject, cited in conn.execute('SELECT paper_id, subject, cited_work FROM mentions ORDER BY email_date'):
        r = mention_reason(subject, cited)
        r['citedWork'] = full.get(r['citedWork'], r['citedWork'])
        lst = out.setdefault(pid, [])
        if r not in lst:
            lst.append(r)
    return out


# ---------------------------------------------------------------------------------------------------------------
# Interest model: learns from your decisions which papers you mark Interested, and scores every paper.
# Logistic regression on title/abstract words, author surnames and the "Why it's here" reasons. Standard library
# only; everything stays on this computer. Retrained in the background after imports and every few decisions.
MODEL_MIN_YES, MODEL_MIN_NO, MODEL_RETRAIN_EVERY = 5, 20, 5
MODEL_STOP = set('the of and a an in to for on with by is are we this that from as be at or our it its can which '
                 'via using these their into than has have been also both such two one new show how not'.split())
_model_lock = threading.Lock()


def model_features(title, abstract, authors, reasons):
    f = collections.Counter()
    for w in re.findall(r'[a-z][a-z-]{2,}', ('%s %s %s' % (title, title, abstract)).lower()):
        if w not in MODEL_STOP:
            f['w:' + w] += 1
    for a in (authors or '').split(','):
        a = a.strip().rstrip('…').split()
        if a:
            f['au:' + a[-1].lower()] = 1
    for r in reasons:
        who = (r.get('person') or '').lower()
        f['why:' + r['kind']] = 1
        f['who:' + who] = 1
        f['whykind:%s:%s' % (r['kind'], who)] = 1
    return f


def train_model(conn):
    """Train on all decisions and store a score for every paper. Returns a short summary."""
    reasons = paper_reasons(conn)
    rows = conn.execute("""SELECT p.paper_id, p.title, coalesce(p.abstract, p.snippet, ''), p.authors, d.status
                           FROM papers p LEFT JOIN decisions d USING(paper_id)""").fetchall()
    feats = {r[0]: model_features(r[1], r[2], r[3], reasons.get(r[0], [])) for r in rows}
    train = [(feats[r[0]], 1 if r[4] == 'Interested' else 0) for r in rows if r[4]]
    yes = sum(y for _, y in train)
    if yes < MODEL_MIN_YES or len(train) - yes < MODEL_MIN_NO:
        conn.execute('DELETE FROM paper_scores')
        conn.commit()
        return {'trained': False, 'reason': 'needs at least %d Interested and %d other decisions' % (MODEL_MIN_YES, MODEL_MIN_NO)}
    df = collections.Counter(w for f, _ in train for w in f)
    idf = {w: math.log(len(train) / c) for w, c in df.items() if c >= 2}

    def vec(f):
        v = {w: (1 + math.log(c)) * idf[w] for w, c in f.items() if w in idf}
        n = math.sqrt(sum(x * x for x in v.values())) or 1
        return {w: x / n for w, x in v.items()}
    data = [(vec(f), y) for f, y in train]
    wpos = (len(data) - yes) / yes  # the rare "Interested" class counts as much as all the rest together
    rnd = random.Random(1)
    W, b, lr, lam = collections.defaultdict(float), 0.0, 0.5, 1e-4
    for _ in range(30):
        rnd.shuffle(data)
        for v, y in data:
            z = b + sum(W[w] * x for w, x in v.items())
            p = 1 / (1 + math.exp(-max(-30.0, min(30.0, z))))
            g = (p - y) * (wpos if y else 1)
            b -= lr * g * 0.1
            for w, x in v.items():
                W[w] -= lr * (g * x + lam * W[w])
    scores = sorted(((b + sum(W.get(w, 0) * x for w, x in vec(f).items()), pid) for pid, f in feats.items()), reverse=True)
    n = len(scores)
    with conn:
        conn.execute('DELETE FROM paper_scores')
        conn.executemany('INSERT INTO paper_scores(paper_id, score, top_pct) VALUES(?,?,?)',
                         [(pid, sc, max(1, math.ceil(100 * (i + 1) / n))) for i, (sc, pid) in enumerate(scores)])
    set_meta(conn, 'model_decisions', str(len(train)))
    set_meta(conn, 'model_trained_at', utcnow())
    return {'trained': True, 'decisions': len(train), 'interested': yes, 'papers': n}


def retrain_model_async(force=False):
    """Retrain in a background thread if there are new papers or MODEL_RETRAIN_EVERY new decisions (or force)."""
    def run():
        if not _model_lock.acquire(blocking=False):
            return
        try:
            conn = db()
            try:
                decided = conn.execute("SELECT COUNT(*) FROM decisions WHERE status!=''").fetchone()[0]
                last = int(get_meta(conn, 'model_decisions') or 0)
                unscored = conn.execute('SELECT COUNT(*) FROM papers WHERE paper_id NOT IN (SELECT paper_id FROM paper_scores)').fetchone()[0]
                if force or unscored or decided - last >= MODEL_RETRAIN_EVERY or decided < last:
                    train_model(conn)
            finally:
                conn.close()
        except Exception as e:
            print('interest model: %s' % e, file=sys.stderr)
        finally:
            _model_lock.release()
    threading.Thread(target=run, daemon=True).start()


ARXIV_NEW_RE = re.compile(r'^arxiv:(\d{2})(\d{2})\.\d{4,5}')        # 2410.23064 = October 2024
ARXIV_OLD_RE = re.compile(r'^arxiv:[a-z.-]+/(\d{2})(\d{2})\d{3}')     # quant-ph/0101001 = January 2001


def first_posted(conn):
    """{paper_id: 'YYYY-MM'} of the earliest arXiv version, read from the arXiv number."""
    out = {}
    for alias, pid in conn.execute("SELECT alias, paper_id FROM aliases WHERE alias LIKE 'arxiv:%'"):
        m = ARXIV_NEW_RE.match(alias) or ARXIV_OLD_RE.match(alias)
        if not m or not 1 <= int(m.group(2)) <= 12:
            continue
        yy = int(m.group(1))
        ym = '%d-%s' % (2000 + yy if m.re is ARXIV_NEW_RE or yy < 91 else 1900 + yy, m.group(2))
        if pid not in out or ym < out[pid]:
            out[pid] = ym
    return out


def review_data(conn):
    rows = conn.execute("""
        SELECT p.*, d.status, d.priority, d.notes,
               (SELECT COUNT(*) FROM mentions m WHERE m.paper_id=p.paper_id) AS n_mentions
        FROM papers p LEFT JOIN decisions d ON d.paper_id=p.paper_id
        ORDER BY p.paper_id""").fetchall()
    reasons = paper_reasons(conn)
    match = dict(conn.execute('SELECT paper_id, top_pct FROM paper_scores'))
    posted = first_posted(conn)
    # When each paper reached your list: its first alert email, or the import day for OpenAlex follows.
    arrived = dict(conn.execute("SELECT paper_id, MIN(email_date) FROM mentions WHERE email_id NOT LIKE 'openalex:%' "
                                "GROUP BY paper_id"))
    papers = [{
        'key': str(r['paper_id']),
        'id': r['canonical_key'],
        'title': r['title'],
        'authors': r['authors'],
        'year': r['year'],
        'publication': r['publication'],
        'url': r['url'],
        'scholarUrl': r['scholar_url'],
        'abstract': r['abstract'] or r['snippet'],
        'abstractStatus': r['abstract_status'],
        'abstractSource': r['abstract_source'] or 'Google Scholar snippet',
        'mentions': r['n_mentions'],
        'alertTypes': r['alert_types'],
        'citedWorks': r['cited_works'],
        'reasons': reasons.get(r['paper_id'], []),
        'firstSeen': r['first_seen'] or '',
        'arrived': arrived.get(r['paper_id']) or r['created_at'] or r['first_seen'] or '',
        'lastSeen': r['last_seen'] or '',
        'status': r['status'] or '',
        'priority': r['priority'] or '',
        'notes': r['notes'] or '',
        'match': match.get(r['paper_id']),  # 1..100: in the top N% of papers by the interest model (None: no model yet)
        'firstPosted': posted.get(r['paper_id'], ''),  # YYYY-MM of the first arXiv version, from its arXiv number
    } for r in rows]
    # Everyone you follow (Scholar alerts for a researcher, or the Follow list): their names light up in any author line.
    followed = {}
    for rs in reasons.values():
        for x in rs:
            if x['kind'] in ('paper', 'cites', 'related') and x['person']:
                followed.setdefault(x['person'].lower(), x['person'])
    for (name,) in conn.execute('SELECT name FROM follows'):
        if name:
            followed.setdefault(name.lower(), name)
    return {'papers': papers, 'followed': sorted(followed.values()), 'initDone': bool(get_meta(conn, 'init_done')), 'lastScan': get_meta(conn, 'last_scan')}


def save_decision(conn, data):
    try:
        pid = int(data.get('key'))
    except (TypeError, ValueError):
        raise ValueError('Invalid paper')
    if not conn.execute('SELECT 1 FROM papers WHERE paper_id=?', (pid,)).fetchone():
        raise ValueError('Unknown paper')
    status = data.get('status') or ''
    with conn:
        if status == '':
            conn.execute('DELETE FROM decisions WHERE paper_id=?', (pid,))
        elif status in STATUSES:
            conn.execute('INSERT INTO decisions(paper_id,status,priority,notes,reviewed_at) VALUES(?,?,?,?,?) '
                         'ON CONFLICT(paper_id) DO UPDATE SET status=excluded.status,priority=excluded.priority,'
                         'notes=excluded.notes,reviewed_at=excluded.reviewed_at',
                         (pid, status, str(data.get('priority') or ''), str(data.get('notes') or ''), utcnow()))
        else:
            raise ValueError('Invalid status')
    return {'ok': True}


def paper_mentions(conn, pid):
    rows = conn.execute('SELECT email_date,subject,alert_type,cited_work FROM mentions WHERE paper_id=? '
                        'ORDER BY email_date DESC', (pid,)).fetchall()
    return [{'date': r[0] or '', 'subject': r[1] or '', 'type': r[2] or '', 'citedWork': r[3] or ''} for r in rows]


class JobRunner:
    """One background job (scan or abstracts) at a time, with progress the page can poll."""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = {'name': None, 'running': False, 'progress': {}, 'error': None}

    def start(self, name, fn):
        with self.lock:
            if self.state['running']:
                return False
            self.state = {'name': name, 'running': True, 'progress': {}, 'error': None, 'startedAt': utcnow()}

        def update(p):
            with self.lock:
                self.state['progress'] = dict(p)

        def run():
            try:
                res = fn(update)
                with self.lock:
                    self.state['progress'] = dict(res or {})
            except BaseException as e:  # SystemExit from config errors included
                with self.lock:
                    self.state['error'] = str(e)
            finally:
                with self.lock:
                    self.state['running'] = False
                    self.state['finishedAt'] = utcnow()

        threading.Thread(target=run, daemon=True).start()
        return True

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.state))


class Handler(BaseHTTPRequestHandler):
    cfg = None
    jobs = None
    server_version = 'ScholarReviewer'

    def log_message(self, *args):
        pass

    def _host_ok(self):
        host = (self.headers.get('Host') or '').rsplit(':', 1)[0]
        return host in ('127.0.0.1', 'localhost')

    def _send(self, code, body, ctype='application/json; charset=utf-8'):
        data = body if isinstance(body, bytes) else json.dumps(body).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {'error': 'Forbidden host'})
        path, _, qs = self.path.partition('?')
        try:
            if path in ('/', '/index.html'):
                with open(REVIEWER_PATH, 'rb') as f:
                    return self._send(200, f.read(), 'text/html; charset=utf-8')
            if path == '/api/papers':
                conn = db()
                try:
                    return self._send(200, review_data(conn))
                finally:
                    conn.close()
            if path == '/api/mentions':
                pid = int(urllib.parse.parse_qs(qs).get('key', ['0'])[0])
                conn = db()
                try:
                    return self._send(200, paper_mentions(conn, pid))
                finally:
                    conn.close()
            if path in ('/settings', '/settings.html'):
                with open(SETTINGS_PATH, 'rb') as f:
                    return self._send(200, f.read(), 'text/html; charset=utf-8')
            if path == '/api/follows':
                conn = db()
                try:
                    return self._send(200, {'follows': list_follows(conn), 'hasKey': bool(load_config().get('openalex_key'))})
                finally:
                    conn.close()
            if path == '/api/shortcuts':
                conn = db()
                try:
                    return self._send(200, get_shortcuts(conn))
                finally:
                    conn.close()
            if path == '/api/authors':
                return self._send(200, search_authors(load_config(), urllib.parse.parse_qs(qs).get('q', [''])[0]))
            if path == '/api/jobs':
                return self._send(200, self.jobs.snapshot())
            if path == '/api/config':
                cfg = load_config()
                return self._send(200, {'configured': gmail_ready(cfg), 'user': cfg['user'],
                                        'auto': cfg['auto'], 'dailyTime': cfg['daily_time'],
                                        'archive': cfg['archive']})
            return self._send(404, {'error': 'Not found'})
        except ValueError as e:
            return self._send(400, {'error': str(e)})
        except Exception as e:
            return self._send(500, {'error': str(e)})

    def do_POST(self):
        if not self._host_ok() or self.headers.get('X-Scholar') != '1':
            return self._send(403, {'error': 'Forbidden'})
        try:
            n = int(self.headers.get('Content-Length') or 0)
            data = json.loads(self.rfile.read(n) or b'{}') if n else {}
            if self.path == '/api/decision':
                conn = db()
                try:
                    out = save_decision(conn, data)
                    retrain_model_async()  # retrains only every MODEL_RETRAIN_EVERY new decisions
                    return self._send(200, out)
                finally:
                    conn.close()
            if self.path in ('/api/follows/save', '/api/follows/delete', '/api/follows/impact'):
                conn = db()
                try:
                    fn = {'save': save_follow, 'delete': delete_follow, 'impact': follow_impact}[self.path.rsplit('/', 1)[1]]
                    return self._send(200, fn(conn, data))
                finally:
                    conn.close()
            if self.path == '/api/shortcuts':
                conn = db()
                try:
                    return self._send(200, save_shortcuts(conn, data))
                finally:
                    conn.close()
            if self.path == '/api/follows/counts':
                return self._send(200, follow_counts(load_config(), data))
            jobs = {'scan': scan_job, 'abstracts': abstracts_job, 'init': init_job, 'daily': daily_job,
                    'follows': follows_job}
            name = self.path.rsplit('/', 1)[-1]
            if self.path.startswith('/api/jobs/') and name in jobs:
                ok = self.jobs.start(name, jobs[name])
                return self._send(200 if ok else 409, {'ok': ok} if ok else {'error': 'A job is already running'})
            return self._send(404, {'error': 'Not found'})
        except ValueError as e:
            return self._send(400, {'error': str(e)})
        except Exception as e:
            return self._send(500, {'error': str(e)})


def phased(cb, phase):
    return lambda p: cb(dict(p, phase=phase))


def scan_job(cb):
    try:
        return dict(run_scan(load_config(), phased(cb, 'scan')), phase='scan')
    finally:
        retrain_model_async()


def abstracts_job(cb):
    try:
        return dict(run_abstracts(load_config(), phased(cb, 'abstracts')), phase='abstracts')
    finally:
        retrain_model_async(force=True)


def follows_job(cb):
    """Settings page "Import now": followed researchers, then abstracts for anything still missing one."""
    cfg = load_config()
    f = run_follows(cfg, phased(cb, 'follows'))
    a = run_abstracts(cfg, phased(cb, 'abstracts')) if not f.get('stopped') else {}
    retrain_model_async(force=True)  # abstracts changed: rescore
    return dict(f, abstracts=a, phase='follows-done')


def init_job(cb):
    """Button on the page: mark all Scholar alerts unread once, then import them all, then fetch abstracts."""
    cb({'phase': 'init'})
    return scan_job(cb)


def daily_job(cb):
    cfg = load_config()
    conn = db()
    try:
        set_meta(conn, 'last_auto_run', datetime.now().date().isoformat())
    finally:
        conn.close()
    scan_error = None
    if gmail_ready(cfg):
        try:
            run_scan(cfg, phased(cb, 'scan'))
        except Exception as e:  # e.g. Gmail login expired: still import followed researchers and abstracts
            scan_error = e
    f = run_follows(cfg, phased(cb, 'follows'))
    a = run_abstracts(cfg, phased(cb, 'abstracts'))
    retrain_model_async(force=True)
    if scan_error:
        raise scan_error
    return dict(run_scan_summary(), follows=f, abstracts=a, phase='done')


def run_scan_summary():
    conn = db()
    try:
        return json.loads(get_meta(conn, 'last_scan_summary') or '{}')
    finally:
        conn.close()


def scheduler(jobs):
    """While the reviewer is running, scan + fetch abstracts once a day after daily_time (local time)."""
    while True:
        time.sleep(30)
        try:
            cfg = load_config()
            if not cfg['auto']:
                continue
            conn = db()
            try:
                gmail_on = gmail_ready(cfg) and get_meta(conn, 'init_done')
                has_follows = conn.execute('SELECT 1 FROM follows WHERE papers=1 OR citations=1 LIMIT 1').fetchone()
                if not (gmail_on or has_follows):
                    continue
                now = datetime.now()
                today = now.date().isoformat()
                if now.strftime('%H:%M') >= cfg['daily_time'] and get_meta(conn, 'last_auto_run') != today:
                    if jobs.start('daily', daily_job):
                        set_meta(conn, 'last_auto_run', today)
            finally:
                conn.close()
        except Exception as e:
            print('scheduler: %s' % e, file=sys.stderr)


def serve(cfg, port, open_browser=True):
    db().close()
    Handler.cfg = cfg
    Handler.jobs = JobRunner()
    try:
        httpd = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    except OSError:
        print('Port %d is busy — the reviewer is probably already running at http://127.0.0.1:%d/' % (port, port))
        if open_browser:
            webbrowser.open('http://127.0.0.1:%d/' % port)
        return
    threading.Thread(target=scheduler, args=(Handler.jobs,), daemon=True).start()
    retrain_model_async()
    url = 'http://127.0.0.1:%d/' % port
    print('Reviewer running at %s  (Ctrl+C to stop)' % url)
    if open_browser:
        threading.Timer(0.6, webbrowser.open, [url]).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('\nStopped.')
    finally:
        httpd.server_close()


# ───────────────────────── CLI ─────────────────────────

def print_progress(prefix):
    def cb(st):
        total = st.get('total') or 0
        extra = ', '.join('%s %s' % (v, k) for k, v in st.items() if k not in ('total', 'done'))
        sys.stdout.write('\r%s %d/%d  (%s)   ' % (prefix, st.get('done', 0), total, extra))
        sys.stdout.flush()
    return cb


def cmd_status():
    conn = db()
    q = lambda sql: conn.execute(sql).fetchone()[0]
    print('Database:        %s' % DB_PATH)
    print('Init done:       %s' % (get_meta(conn, 'init_done') or 'no — click IMPORT ALL SCHOLAR ALERTS, or run `python3 scholar.py scan`'))
    print('Last scan:       %s' % (get_meta(conn, 'last_scan') or 'never'))
    print('Emails imported: %d' % q('SELECT COUNT(*) FROM emails'))
    print('Papers:          %d' % q('SELECT COUNT(*) FROM papers'))
    print('Mentions:        %d' % q('SELECT COUNT(*) FROM mentions'))
    for s in STATUSES:
        print('  %-15s %d' % (s + ':', conn.execute('SELECT COUNT(*) FROM decisions WHERE status=?', (s,)).fetchone()[0]))
    print('  %-15s %d' % ('Unreviewed:', q('SELECT COUNT(*) FROM papers WHERE paper_id NOT IN (SELECT paper_id FROM decisions)')))
    for r in conn.execute('SELECT abstract_status, COUNT(*) FROM papers GROUP BY abstract_status'):
        print('Abstracts %-13s %d' % (r[0] + ':', r[1]))
    print('Errors logged:   %d' % q('SELECT COUNT(*) FROM errors'))


def main(argv=None):
    if sys.stdout is None:  # started without a console (Windows pythonw / pyw): log to server.log instead
        sys.stdout = sys.stderr = open(os.path.join(HERE, 'server.log'), 'a', encoding='utf-8', buffering=1)
    for stream in (sys.stdout, sys.stderr):  # never crash on "—" or "…" in a console that can't show them
        try:
            stream.reconfigure(errors='replace')
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description='Local Google Scholar alert reviewer')
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('init', help='one-time: import Scholar alert history')
    p.add_argument('--force', action='store_true', help='run again even if init already ran')
    p.add_argument('--yes', action='store_true', help='do not ask for confirmation')
    sub.add_parser('scan', help='import unread Scholar alerts, without changing Gmail')
    p = sub.add_parser('abstracts', help='fetch full abstracts from arXiv / OpenAlex')
    p.add_argument('--include-unavailable', action='store_true', help='also retry papers marked "Not available"')
    p = sub.add_parser('review', help='open the reviewer page')
    p.add_argument('--port', type=int)
    p.add_argument('--no-browser', action='store_true')
    sub.add_parser('follows', help='import papers by / citing the researchers on the settings page')
    sub.add_parser('status', help='show database counts')
    sub.add_parser('train', help='retrain the interest model on your decisions now')
    args = ap.parse_args(argv)
    cfg = load_config()

    try:
        if args.cmd == 'init':
            print(run_init(cfg))
        elif args.cmd == 'scan':
            st = run_scan(cfg, print_progress('Emails'))
            print('\nDone: %(emails)d emails imported, %(papers)d new papers, %(mentions)d new mentions, '
                  '%(errors)d errors (retry on next scan).' % st)
            if st['errors']:
                print('See errors with: sqlite3 scholar.db "SELECT * FROM errors ORDER BY error_id DESC LIMIT 20"')
        elif args.cmd == 'abstracts':
            st = run_abstracts(cfg, print_progress('Papers'), args.include_unavailable)
            print('\nDone: %(completed)d abstracts retrieved, %(unavailable)d not available, %(errors)d errors.' % st)
            if st.get('stopped'):
                print('Stopped early: %s. %d papers left for the next run.' % (st['stopped'], st['total'] - st['done']))
        elif args.cmd == 'review':
            serve(cfg, args.port or cfg['port'], not args.no_browser)
        elif args.cmd == 'follows':
            st = run_follows(cfg, print_progress('Researchers'))
            print('\nDone: %(fetched)d papers checked, %(papers)d new, %(mentions)d new mentions, %(errors)d errors.' % st)
            if st.get('stopped'):
                print('Stopped early: %s' % st['stopped'])
        elif args.cmd == 'status':
            cmd_status()
        elif args.cmd == 'train':
            conn = db()
            try:
                t0 = time.time()
                st = train_model(conn)
            finally:
                conn.close()
            print(('Trained on %(decisions)d decisions (%(interested)d Interested); scored %(papers)d papers' % st
                   if st['trained'] else 'Not trained: ' + st['reason']) + ' in %.0f s.' % (time.time() - t0))
    except (Busy, RuntimeError) as e:  # setup problems (Gmail, OpenAlex limits): show the message, not a traceback
        raise SystemExit('Error: %s' % e)
    except KeyboardInterrupt:
        print('\nInterrupted. Everything imported so far is saved; run the command again to continue.')


if __name__ == '__main__':
    main()
