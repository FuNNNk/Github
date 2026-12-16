import ipaddress
import json
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
 
import feedparser
import requests
from flask import Flask, abort, jsonify, render_template, send_from_directory
 
app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False
 
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
 
# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #
with open(os.path.join(BASE_DIR, "data", "publication.json"), "r", encoding="utf-8") as f:
    publications_data = json.load(f)
 
# Optional manual overrides: county -> publication url -> {"rss_url": ...}
with open(os.path.join(BASE_DIR, "data", "rss_feeds.json"), "r", encoding="utf-8") as f:
    rss_feeds_data = json.load(f)
 
# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
USER_AGENT = "Mozilla/5.0 (compatible; JournalsSiteBot/1.0)"
CONNECT_TIMEOUT = 3          # seconds
READ_TIMEOUT = 5             # seconds
MAX_HTML_BYTES = 512 * 1024  # only the <head> matters for discovery
MAX_FEED_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
STORIES_PER_FEED = 5
MAX_TITLE_LEN = 220
 
FRESH_TTL = 600              # a good result is served as-is for 10 min
STALE_TTL = 6 * 3600         # ...then served stale while refreshing in the background
FAILURE_TTL = 3600           # "no feed found" is remembered for 1 h (avoids re-crawling)
 
COMMON_FEED_PATHS = ["feed/", "rss", "rss.xml", "feed.xml", "index.xml"]
FEED_TYPES = ("application/rss+xml", "application/atom+xml", "application/xml", "text/xml")
 
# Set ALLOW_PRIVATE_HOSTS=1 only for local testing against localhost servers.
ALLOW_PRIVATE_HOSTS = os.environ.get("ALLOW_PRIVATE_HOSTS") == "1"
 
CACHE_FILE = os.path.join(BASE_DIR, "cache", "feeds.json")
 
# --------------------------------------------------------------------------- #
# Safe outbound HTTP (SSRF protection)
# --------------------------------------------------------------------------- #
_session = requests.Session()
_session.headers.update({"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"})
_adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32)
_session.mount("http://", _adapter)
_session.mount("https://", _adapter)
 
 
class UnsafeURL(Exception):
    pass
 
 
def _check_url(url):
    """Allow only http(s) URLs that resolve exclusively to public IP addresses."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise UnsafeURL("bad scheme")
    if ALLOW_PRIVATE_HOSTS:
        return
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise UnsafeURL("dns") from exc
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise UnsafeURL("non-public address")
 
 
def _safe_get(url, max_bytes):
    """GET with per-hop URL validation, a size cap and short timeouts.
    Returns (final_url, body_bytes, encoding) or raises."""
    for _ in range(MAX_REDIRECTS + 1):
        _check_url(url)
        resp = _session.get(
            url,
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            allow_redirects=False,
            stream=True,
        )
        try:
            if resp.is_redirect and resp.headers.get("Location"):
                url = urljoin(url, resp.headers["Location"])
                continue
            resp.raise_for_status()
            body = bytearray()
            for chunk in resp.iter_content(16384):
                body += chunk
                if len(body) > max_bytes:
                    break  # truncated: enough for <head> / feed items
            return url, bytes(body), resp.encoding or "utf-8"
        finally:
            resp.close()
    raise UnsafeURL("too many redirects")
 
 
# --------------------------------------------------------------------------- #
# Feed discovery and parsing
# --------------------------------------------------------------------------- #
class _FeedLinkParser(HTMLParser):
    """Collects <link rel="alternate" type="application/rss+xml" href="..."> tags."""
 
    def __init__(self):
        super().__init__()
        self.links = []
        self.done = False
 
    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.done = True
        if tag != "link":
            return
        a = dict(attrs)
        rel = (a.get("rel") or "").lower()
        typ = (a.get("type") or "").lower()
        if "alternate" in rel and typ in FEED_TYPES and a.get("href"):
            self.links.append(a["href"])
 
 
def _http_url_or_none(url, base=None):
    """Only http(s) links may reach the page (blocks javascript:/data: URLs)."""
    if not url:
        return None
    url = urljoin(base, url.strip()) if base else url.strip()
    return url if urlparse(url).scheme in ("http", "https") else None
 
 
def _iso_date(entry):
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", parsed)
 
 
def _parse_feed(url):
    """Return a list of stories, or None if `url` is not a usable feed."""
    try:
        final_url, body, _ = _safe_get(url, MAX_FEED_BYTES)
    except (requests.RequestException, UnsafeURL):
        return None
    feed = feedparser.parse(body)
    stories = []
    for e in feed.entries:
        title = " ".join((e.get("title") or "").split())[:MAX_TITLE_LEN]
        link = _http_url_or_none(e.get("link"), final_url)
        if title and link:
            stories.append({"title": title, "link": link, "published": _iso_date(e)})
        if len(stories) >= STORIES_PER_FEED:
            break
    return stories or None
 
 
def _discover_candidates(pub_url):
    """Feed URLs advertised by the homepage first, then common default paths."""
    candidates, base = [], pub_url
    try:
        base, body, enc = _safe_get(pub_url, MAX_HTML_BYTES)
        parser = _FeedLinkParser()
        parser.feed(body.decode(enc, errors="replace"))
        candidates += [u for u in (_http_url_or_none(h, base) for h in parser.links) if u]
    except (requests.RequestException, UnsafeURL):
        pass
    candidates += [urljoin(base, p) for p in COMMON_FEED_PATHS]
    return list(dict.fromkeys(candidates))
 
 
def _build_result(county, pub_url, known_rss=None):
    manual = (rss_feeds_data.get(county, {}).get(pub_url) or {}).get("rss_url")
    first = [u for u in (known_rss, manual) if u]
    tried = set()
    # Known feed URLs are tried first; discovery runs only if they fail.
    for stage in (first, None):
        for url in (stage if stage is not None else _discover_candidates(pub_url)):
            if url in tried:
                continue
            tried.add(url)
            stories = _parse_feed(url)
            if stories:
                return {"rss_url": url, "stories": stories}
    return {"rss_url": None, "stories": []}
 
 
# --------------------------------------------------------------------------- #
# Cache: in-memory, stale-while-revalidate, de-duplicated, feed URLs persisted
# --------------------------------------------------------------------------- #
_cache = {}        # pub_url -> {"time": float, "data": {...}}
_inflight = {}     # pub_url -> Future
_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=16)
_known_feeds = {}  # pub_url -> rss_url (persisted so cold starts skip discovery)
 
 
def _load_known_feeds():
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _known_feeds.update({k: v for k, v in data.items() if isinstance(v, str)})
    except (OSError, ValueError):
        pass
 
 
def _save_known_feeds():
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        tmp = CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_known_feeds, f, ensure_ascii=False, indent=1)
        os.replace(tmp, CACHE_FILE)
    except OSError:
        pass
 
 
_load_known_feeds()
 
 
def _refresh(county, pub_url):
    try:
        data = _build_result(county, pub_url, _known_feeds.get(pub_url))
    except Exception:  # never leave a publication stuck "in flight"
        data = {"rss_url": None, "stories": []}
    with _lock:
        _cache[pub_url] = {"time": time.time(), "data": data}
        _inflight.pop(pub_url, None)
        if data["rss_url"] and _known_feeds.get(pub_url) != data["rss_url"]:
            _known_feeds[pub_url] = data["rss_url"]
            _save_known_feeds()
    return data
 
 
def _start_refresh(county, pub_url):
    """Start (or join) a background refresh. Caller must hold _lock."""
    fut = _inflight.get(pub_url)
    if fut is None:
        fut = _pool.submit(_refresh, county, pub_url)
        _inflight[pub_url] = fut
    return fut
 
 
def get_publication(county, pub_url):
    now = time.time()
    with _lock:
        entry = _cache.get(pub_url)
        if entry:
            age = now - entry["time"]
            ttl = FRESH_TTL if entry["data"]["rss_url"] else FAILURE_TTL
            if age < ttl:
                return entry["data"]
            if entry["data"]["rss_url"] and age < STALE_TTL:
                _start_refresh(county, pub_url)  # serve stale, refresh behind the scenes
                return entry["data"]
        fut = _start_refresh(county, pub_url)
    return fut.result()
 
 
# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(), camera=(), microphone=()")
    return resp
 
 
COUNTY_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
 
 
@app.route("/")
def index():
    return render_template("romania_map.html")
 
 
@app.route("/publications/<county>")
def county_publications(county):
    publications = publications_data.get(county)
    if publications is None:
        abort(404)
    # Page shell renders instantly; each feed is loaded in parallel via /api/feed.
    resp = app.make_response(render_template("county_publications.html", county=county, publications=publications))
    resp.headers["Content-Security-Policy"] = COUNTY_CSP
    return resp
 
 
@app.route("/api/feed/<county>/<int:index>")
def api_feed(county, index):
    """Feed data for one publication. Addressed by index, never by URL, so the
    server only ever fetches addresses listed in publication.json."""
    publications = publications_data.get(county)
    if publications is None or not 0 <= index < len(publications):
        abort(404)
    resp = jsonify(get_publication(county, publications[index]))
    resp.headers["Cache-Control"] = "public, max-age=60"
    return resp
 
 
@app.route("/static/romania_counties.json")
def serve_geojson():
    resp = send_from_directory("static", "romania_counties.json")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp
 
 
if __name__ == "__main__":
    # debug=True exposes an interactive console; keep it off unless FLASK_DEBUG=1.
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", port=5000)
 