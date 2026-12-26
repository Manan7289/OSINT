"""backend/intel/news.py - Headlines from public feeds: reading, syndication, stories and corrections.

A story is a group of articles about the same thing. Its independent source count is the number of
different original sources, not the number of articles. An article's original source is:
  1. the news agency it credits,
  2. otherwise the earlier article it repeats almost word for word,
  3. otherwise its own outlet.
Stories are grouped within one language. Translated reports of one event form separate stories.
"""

from __future__ import annotations

import datetime
import html
import json
import logging
import re
import unicodedata
import urllib.parse
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from xml.parsers import expat

from defusedxml import ElementTree

from backend.core.config import BASE_DIR
from backend.core.database import DatabaseManager, db
from backend.intel.geography import geography
from backend.intel.model import parse_time, short_hash, to_iso, utcnow

logger = logging.getLogger(__name__)

FEED_FILE = BASE_DIR / "data" / "config" / "news_feeds.json"
FEED_FILE_LOCAL = BASE_DIR / "data" / "config" / "news_feeds.local.json"
STORY_WINDOW_HOURS = 72
STORY_SIMILARITY = 0.45  # mean word overlap of titles and of texts that puts two articles in one story
COPY_SIMILARITY = 0.75  # word sequence overlap that marks a republished text
BREAKING_WINDOW_HOURS = 6

AGENCIES = {
    "reuters": r"\breuters\b", "ap": r"\(ap\)|\bassociated press\b", "afp": r"\bafp\b|agence france[- ]presse",
    "dpa": r"\bdpa\b", "efe": r"\bagencia efe\b|\(efe\)", "ansa": r"\(ansa\)", "xinhua": r"\bxinhua\b", "tass": r"\btass\b",
    "pti": r"\bpti\b|press trust of india", "ani": r"\(ani\)", "kyodo": r"\bkyodo\b", "yonhap": r"\byonhap\b", "anadolu": r"\banadolu\b",
}
_AGENCY = {name: re.compile(pattern, re.IGNORECASE) for name, pattern in AGENCIES.items()}
_CORRECTION = re.compile(r"^\W*(correction|corrected|clarification|retraction|update[d]?|fe de errores|rectificatif)\b", re.IGNORECASE)
_STOPWORDS = set("""a an the of to in on at for by with from and or but as is are was were be been has have had it its this that these those
after before over under into than then says say said will would could may might not no new more amid about against between during up out
le la les des du de un une et en au aux pour sur dans par que qui est sont el los las y del al para con por una su se der die das und ist
im den dem ein eine mit von auf zu""".split())


def configured_feeds() -> List[Dict[str, Any]]:
    path = FEED_FILE_LOCAL if FEED_FILE_LOCAL.exists() else FEED_FILE
    try:
        feeds = json.loads(path.read_text("utf-8"))["feeds"]
    except (OSError, ValueError, KeyError):
        logger.error("The feed list %s cannot be read", path)
        return []
    return [f for f in feeds if f.get("id") and str(f.get("url", "")).startswith("https://")]


def _clean(text: Optional[str], limit: int) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", html.unescape(text or ""))).split())[:limit]


def _tag(element: Any) -> str:
    return element.tag.rsplit("}", 1)[-1].lower()


_UNBOUND_PREFIX = expat.errors.codes[expat.errors.XML_ERROR_UNBOUND_PREFIX]


def _read_xml(data: bytes) -> Any:
    """Parses a feed. One fault is repaired: prefixes such as `dc:` that the feed uses without declaring them."""
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        if exc.code != _UNBOUND_PREFIX:
            raise
        try:
            repaired = _declare_prefixes(data)
        except expat.ExpatError:
            raise exc from None  # broken in other ways too
        return ElementTree.fromstring(repaired)


def _declare_prefixes(data: bytes) -> bytes:
    """Declares every undeclared prefix on the root element. The names are only labels here: the reader ignores namespaces."""
    parser = expat.ParserCreate()  # without namespaces, so it reads past the fault
    root: List[Any] = []
    used: Set[str] = set()

    def start(name: str, attributes: Dict[str, str]) -> None:
        if not root:
            root.extend([parser.CurrentByteIndex + 1 + len(name.encode("utf-8")), attributes])
        used.update(n.split(":", 1)[0] for n in (name, *attributes) if ":" in n)

    def refuse(*_: Any) -> None:
        raise ValueError("Entities are not allowed")

    parser.StartElementHandler, parser.EntityDeclHandler = start, refuse
    parser.Parse(data, True)
    position, attributes = root
    missing = sorted(p for p in used - {"xml", "xmlns"} if f"xmlns:{p}" not in attributes)
    return data[:position] + "".join(f' xmlns:{p}="urn:undeclared:{p}"' for p in missing).encode("utf-8") + data[position:]


def parse_feed(data: bytes, feed: Dict[str, Any], now: Optional[datetime.datetime] = None) -> List[Dict[str, Any]]:
    """Reads RSS 2.0, RSS 1.0 (RDF) and Atom. Entries without a date are skipped: they cannot be placed in time."""
    now = now or utcnow()
    articles = []
    for item in _read_xml(data).iter():
        if _tag(item) not in ("item", "entry"):
            continue
        fields: Dict[str, str] = {}
        for child in item:
            name = _tag(child)
            if name == "link" and child.get("href") and child.get("rel", "alternate") == "alternate":
                fields["link"] = child.get("href")
            elif (child.text or "").strip():
                fields.setdefault(name, child.text)
        title = _clean(fields.get("title"), 400)
        link = (fields.get("link") or fields.get("guid") or fields.get("id") or "").strip()
        published = parse_time((fields.get("pubdate") or fields.get("published") or fields.get("date") or fields.get("updated") or "").strip())
        if not title or not published or urllib.parse.urlsplit(link).scheme not in ("http", "https"):
            continue
        articles.append({
            "url": canonical_url(link), "source_id": feed["id"], "source_name": feed["name"], "title": title,
            "summary": _clean(fields.get("description") or fields.get("summary"), 700), "language": feed.get("language", ""),
            "published_at": min(published, now), "credit": _clean(fields.get("creator") or fields.get("author"), 200),
            "kind": feed.get("kind", "NEWS"),
        })
    return articles


def canonical_url(url: str) -> str:
    """Drops tracking parameters and fragments, so one article has one address."""
    parts = urllib.parse.urlsplit(url.strip())
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query) if not re.match(r"(?i)utm_|at_|fbclid|gclid|cmp$|ref$|ns_", k)]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc.lower(), parts.path, urllib.parse.urlencode(query), ""))


def words(text: str) -> List[str]:
    """Lower-case words. Scripts without spaces are cut into pairs of characters."""
    text = unicodedata.normalize("NFKC", text).lower()
    found = []
    for token in re.findall(r"[^\W_]+", text):
        if re.search(r"[\u3040-\u30ff\u3400-\u9fff\u0e00-\u0e7f]", token):
            found += [token[i:i + 2] for i in range(max(1, len(token) - 1))]
        elif token not in _STOPWORDS and (len(token) > 2 or token.isdigit()):
            found.append(token[:-1] if len(token) > 4 and token.endswith("s") and token.isascii() else token)
    return found


def _shingles(text: str) -> Set[Tuple[str, ...]]:
    tokens = words(text)
    return {tuple(tokens[i:i + 3]) for i in range(max(1, len(tokens) - 2))} if tokens else set()


def _copy_score(a: Dict[str, Any], b: Dict[str, Any]) -> float:
    """How far two articles share their word sequences. Outlets often keep the text and change the headline."""
    whole = _overlap(_shingles(f"{a['title']} {a['summary']}"), _shingles(f"{b['title']} {b['summary']}"))
    texts = _shingles(a["summary"]), _shingles(b["summary"])
    return max(whole, _overlap(*texts)) if min(len(t) for t in texts) >= 10 else whole


def _dice(a: Set[str], b: Set[str]) -> float:
    return 2 * len(a & b) / (len(a) + len(b)) if a and b else 0.0


def _overlap(a: Set[Any], b: Set[Any]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def credited_agency(article: Dict[str, Any]) -> Optional[str]:
    """The agency named as author, or in a dateline or credit at the edges of the summary."""
    summary = article["summary"]
    for text in (article.get("credit", ""), summary[:80], summary[-60:]):
        for name, pattern in _AGENCY.items():
            if pattern.search(text):
                return name
    return None


class NewsDesk:
    def __init__(self, database: DatabaseManager = db) -> None:
        self.db = database

    def ingest(self, articles: Iterable[Dict[str, Any]], now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
        """Stores articles, joins them to stories and records changed headlines. Repeating it changes nothing."""
        now = now or utcnow()
        stamp = to_iso(now)
        batch = sorted({a["url"]: a for a in articles}.values(), key=lambda a: a["published_at"])
        created, revised = 0, 0
        with self.db.get_connection() as conn:
            if not batch:
                return {"created": 0, "revised": 0}
            since = to_iso(batch[0]["published_at"] - datetime.timedelta(hours=STORY_WINDOW_HOURS))
            known = [dict(r) for r in conn.execute("SELECT * FROM intel_articles WHERE published_at >= ? ORDER BY published_at;", (since,))]
            index: Dict[str, Set[int]] = defaultdict(set)
            prepared: List[Tuple[Dict[str, Any], Set[str]]] = []

            def remember(article: Dict[str, Any]) -> None:
                bag = set(words(f"{article['title']} {article['summary'][:240]}"))
                prepared.append((article, bag))
                for token in bag:
                    index[token].add(len(prepared) - 1)

            for article in known:
                remember(article)
            for article in batch:
                article_id = "art_" + short_hash(article["url"])
                row = conn.execute("SELECT title, summary FROM intel_articles WHERE article_id = ?;", (article_id,)).fetchone()
                if row:
                    if row["title"] != article["title"]:
                        conn.execute("INSERT OR REPLACE INTO intel_article_revisions VALUES (?, ?, ?, ?);", (article_id, stamp, row["title"], row["summary"]))
                        conn.execute("UPDATE intel_articles SET title = ?, summary = ? WHERE article_id = ?;", (article["title"], article["summary"], article_id))
                        revised += 1
                    continue
                story_id, original = self._place(article, prepared, index)
                agency = credited_agency(article)
                if agency:
                    lineage, basis = f"agency:{agency}", f"Credits the news agency {agency.upper()}"
                elif original:
                    lineage, basis = original["lineage"], f"Nearly identical to an earlier text from {original['source_name']}"
                else:
                    lineage, basis = f"outlet:{article['source_id']}", "Own reporting: no agency credit and no earlier copy found"
                stored = {
                    "article_id": article_id, "url": article["url"], "source_id": article["source_id"], "source_name": article["source_name"],
                    "title": article["title"], "summary": article["summary"], "language": article["language"],
                    "published_at": to_iso(article["published_at"]), "ingested_at": stamp, "lineage": lineage, "lineage_basis": basis,
                    "story_id": story_id or "sty_" + short_hash(article_id), "regions_json": json.dumps(geography.country_in_text(f"{article['title']} {article['summary']}")[:8]),
                    "kind": article["kind"],
                }
                conn.execute(f"INSERT INTO intel_articles ({', '.join(stored)}) VALUES ({', '.join('?' for _ in stored)});", tuple(stored.values()))
                remember(stored)
                created += 1
        return {"created": created, "revised": revised}

    @staticmethod
    def _place(article: Dict[str, Any], prepared: Sequence[Any], index: Dict[str, Set[int]]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """The story an article belongs to, and the earlier article it copies, if any."""
        bag = set(words(f"{article['title']} {article['summary'][:240]}"))
        if not bag:
            return None, None
        title, countries = set(words(article["title"])), set(geography.country_in_text(f"{article['title']} {article['summary']}"))
        shared: Dict[int, int] = defaultdict(int)
        for token in bag:
            for position in index.get(token, ()):
                shared[position] += 1
        best, story, copied, original = 0.0, None, 0.0, None
        for position, count in shared.items():
            other, other_bag = prepared[position]
            if count < 3 or other["language"] != article["language"] or other["kind"] != article["kind"]:
                continue
            gap = abs((article["published_at"] - parse_time(other["published_at"])).total_seconds())
            if gap > STORY_WINDOW_HOURS * 3600:
                continue
            elsewhere = set(json.loads(other["regions_json"]))
            if countries and elsewhere and not countries & elsewhere:
                continue  # "Earthquake hits Japan" and "Earthquake hits Chile" are two stories
            score = (_dice(title, set(words(other["title"]))) + _dice(bag, other_bag)) / 2
            if score > best:
                best, story = score, other["story_id"]
            if len(bag & other_bag) < 0.4 * len(bag) or parse_time(other["published_at"]) > article["published_at"]:
                continue
            same = _copy_score(article, other)
            if same > copied:
                copied, original = same, other
        if copied >= COPY_SIMILARITY and original is not None:
            return original["story_id"], original if original["source_id"] != article["source_id"] else None
        return (story if best >= STORY_SIMILARITY else None), None

    # ------------------------------------------------------------------ queries

    def stories(self, at: Optional[datetime.datetime] = None, hours: float = 72, region: Optional[str] = None,
                text: str = "", kind: str = "NEWS", limit: int = 60) -> List[Dict[str, Any]]:
        moment = at or utcnow()
        params: List[Any] = [to_iso(moment), to_iso(moment - datetime.timedelta(hours=hours)), kind]
        with self.db.get_connection() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM intel_articles WHERE published_at <= ? AND published_at >= ? AND kind = ? ORDER BY published_at;", params)]
            revisions = defaultdict(list)
            for r in conn.execute("SELECT * FROM intel_article_revisions WHERE seen_at <= ? ORDER BY seen_at;", (params[0],)):
                revisions[r["article_id"]].append({"until": r["seen_at"], "title": r["title"]})
            later = {}
            if at is not None:
                # A headline changed after the replayed moment must not show its new wording
                for r in conn.execute("SELECT article_id, title, summary, MIN(seen_at) FROM intel_article_revisions WHERE seen_at > ? GROUP BY article_id;", (params[0],)):
                    later[r["article_id"]] = r
        groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for row in rows:
            if row["article_id"] in later:
                row["title"], row["summary"] = later[row["article_id"]]["title"], later[row["article_id"]]["summary"]
            row["regions"] = json.loads(row.pop("regions_json"))
            row["earlier_titles"] = revisions.get(row["article_id"], [])
            row["is_correction"] = bool(_CORRECTION.match(row["title"]))
            groups[row["story_id"]].append(row)
        needle = text.lower().strip()
        result = []
        for story_id, articles in groups.items():
            regions = list(dict.fromkeys(r for a in articles for r in a["regions"]))
            if region and region.split("-")[0] not in regions:
                continue
            if needle and not any(needle in f"{a['title']} {a['summary']}".lower() for a in articles):
                continue
            result.append(self._story(story_id, articles, regions, moment))
        result.sort(key=lambda s: (s["breaking"], s["latest_at"]), reverse=True)
        return result[:limit]

    @staticmethod
    def _story(story_id: str, articles: List[Dict[str, Any]], regions: List[str], moment: datetime.datetime) -> Dict[str, Any]:
        lineages = list(dict.fromkeys(a["lineage"] for a in articles))
        first, latest = articles[0], articles[-1]
        age = (moment - parse_time(first["published_at"])).total_seconds() / 3600
        return {
            "story_id": story_id, "title": latest["title"], "language": latest["language"], "first_at": first["published_at"],
            "latest_at": latest["published_at"], "article_count": len(articles), "independent_sources": len(lineages),
            "lineages": lineages, "regions": regions,
            # Breaking means new and confirmed by a second original source, not merely repeated
            "breaking": age <= BREAKING_WINDOW_HOURS and len(lineages) >= 2,
            "corroboration": "CORROBORATED" if len(lineages) >= 2 else "SINGLE_SOURCE",
            "corrections": sum(a["is_correction"] or bool(a["earlier_titles"]) for a in articles),
            "articles": articles,
        }


news_desk = NewsDesk()
