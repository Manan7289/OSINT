"""backend/intel/claims.py - Fact-checked claims and the regional misinformation measure.

A claim is only as false as an independent fact-checker says it is. Nothing here reads sentiment,
politics, keywords or article counts, and nothing is rated automatically.

Three places are kept apart: ORIGIN (where a claim started), CIRCULATION (where it spread) and
SUBJECT (what it is about). Only CIRCULATION counts towards a region, and it is only recorded when
a person or an imported record states it with an address that supports it.
"""

from __future__ import annotations

import datetime
import math
import re
import urllib.parse
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence

from backend.core.database import DatabaseManager, NotFoundError, db
from backend.intel.geography import geography
from backend.intel.model import parse_time, short_hash, to_iso, utcnow
from backend.intel.news import words

VERDICTS = ("TRUE", "FALSE", "MISLEADING", "DISPUTED", "UNVERIFIED", "INSUFFICIENT_EVIDENCE")
ROLES = ("ORIGIN", "CIRCULATION", "SUBJECT")

WINDOW_DAYS = 28
BASELINE_WINDOWS = 6
MIN_CLAIMS = 5  # rated false or misleading, in the current window
MIN_PUBLISHERS = 2
MIN_BASELINE_REVIEWS = 10  # reviews of any verdict in the region over the baseline
SIGNIFICANCE = 0.01

# Rating phrases used by fact-checkers. Checked in order: the hedged forms contain the plain ones.
_RATINGS = [
    ("MISLEADING", r"mislead|missing context|lacks? context|out of context|partly false|partially false|half[- ]?true|half[- ]?false|mixture|mostly false|distort|exaggerat|cherry|"
                   r"enga[nñ]os|trompeur|irref[uü]hrend|parcialmente|partiellement|teilweise|falta contexto|barely true|not (?:entirely|completely|quite|fully|wholly) (?:true|correct|accurate)|fuorviante|enganos|भ्रामक|вводит в заблуждение|مضلل"),
    ("FALSE", r"^\W*(?:false|fake|falso|falsa|faux|falsch)\b"),
    ("UNVERIFIED", r"unproven|unverified|unsupported|no evidence|not enough|research in progress|unconfirmed|sin pruebas|non prouv|unbelegt|inconclusive|недоказан"),
    ("FALSE", r"\bfalse\b|\bfake\b|pants on fire|incorrect|inaccurate|\bwrong\b|\bhoax\b|\bscam\b|fabricat|doctored|altered|debunk|not (?:true|correct|accurate)|untrue|"
              r"\bfals[oa]s?\b|\bfaux\b|\bfausse?\b|\bfalsch\b|gef[aä]lscht|\bbulo\b|गलत|फर्जी|झूठ|ложь|неправда|фейк|كاذب|زائف|خاطئ|虚假|假的|錯誤|错误"),
    ("TRUE", r"\btrue\b|\bcorrect\b|accurate|verdader|\bvrai\b|\brichtig\b|\bwahr\b|\bcierto\b|सही|правда|صحيح|属实"),
]
_NEGATION = re.compile(r"\b(?:not|no|never|nicht|kein\w*|pas|non|n[aã]o|nunca|jamais|не|नहीं|غير|ليس|ليست)\b|n't\b|नहीं|不|没|沒")


def classify_rating(text: str) -> str:
    """Maps a fact-checker's own wording to a verdict. Unknown wording is never guessed."""
    lowered = " ".join((text or "").lower().split())
    verdict = next((verdict for verdict, pattern in _RATINGS if re.search(pattern, lowered)), "INSUFFICIENT_EVIDENCE")
    if verdict == "TRUE" and _NEGATION.search(lowered):
        return "INSUFFICIENT_EVIDENCE"  # "no es cierto" contains the word for true
    return verdict


def combined_verdict(reviews: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """One verdict per claim, from the newest review of each independent publisher."""
    newest: Dict[str, Dict[str, Any]] = {}
    for review in sorted(reviews, key=lambda r: r["review_date"]):
        newest[review["publisher_site"]] = review
    rated = {r["verdict"] for r in newest.values()} - {"INSUFFICIENT_EVIDENCE"}
    names = ", ".join(sorted(r["publisher"] for r in newest.values()))
    if not newest:
        return {"verdict": "UNVERIFIED", "publishers": 0, "explanation": "No fact-check is known for this claim."}
    if not rated:
        verdict, why = "INSUFFICIENT_EVIDENCE", f"{names} reviewed it, but the rating could not be mapped to a verdict. Read the review."
    elif rated == {"UNVERIFIED"}:
        verdict, why = "UNVERIFIED", f"{names} found no sufficient evidence either way."
    elif "TRUE" in rated and rated & {"FALSE", "MISLEADING"}:
        verdict, why = "DISPUTED", f"Independent fact-checkers disagree: {names}."
    elif "MISLEADING" in rated:
        verdict, why = "MISLEADING", f"Rated misleading or partly false by {names}."
    elif "FALSE" in rated:
        verdict, why = "FALSE", f"Rated false by {names}."
    else:
        verdict, why = "TRUE", f"Rated true by {names}."
    return {"verdict": verdict, "publishers": len(newest), "explanation": why}


def poisson_tail(observed: int, expected: float) -> float:
    """Probability of at least `observed` events when `expected` are usual."""
    term, total = math.exp(-expected), 0.0
    for k in range(observed):
        total += term
        term *= expected / (k + 1)
    return max(0.0, 1.0 - total)


def review_volume(claims: Sequence[Dict[str, Any]], at: datetime.datetime) -> List[int]:
    """Claims first checked per window, newest first. Shows how busy the fact-checkers were."""
    volume = [0] * (BASELINE_WINDOWS + 1)
    for claim in claims:
        slot = int((at - min(parse_time(r["review_date"]) for r in claim["reviews"])) / datetime.timedelta(days=WINDOW_DAYS))
        if 0 <= slot <= BASELINE_WINDOWS:
            volume[slot] += 1
    return volume


def assess_region(claims: Sequence[Dict[str, Any]], at: datetime.datetime, volume: Optional[Sequence[int]] = None, half_life_days: float = 14.0) -> Dict[str, Any]:
    """Is there more fact-checked false information circulating in a region than usual?

    `claims` are the claims with recorded circulation there, `volume` is the review_volume of all
    known claims. The answer is ELEVATED only if every requirement is met. Otherwise the result
    names what is missing.
    """
    window = datetime.timedelta(days=WINDOW_DAYS)
    counts, reviews = [0] * (BASELINE_WINDOWS + 1), [0] * (BASELINE_WINDOWS + 1)
    current: List[Dict[str, Any]] = []
    publishers: set = set()
    for claim in claims:
        known = [r for r in claim["reviews"] if parse_time(r["review_date"]) <= at]
        if not known:
            continue
        first = min(parse_time(r["review_date"]) for r in known)
        slot = int((at - first) / window)
        if slot > BASELINE_WINDOWS:
            continue
        reviews[slot] += 1
        if combined_verdict(known)["verdict"] in ("FALSE", "MISLEADING"):
            counts[slot] += 1
            if slot == 0:
                current.append(claim)
                publishers |= {r["publisher_site"] for r in known if r["verdict"] in ("FALSE", "MISLEADING")}
    baseline, checked = sum(counts[1:]), sum(reviews[1:])
    # Busier fact-checkers alone find more false claims, so the baseline grows with their output everywhere
    usual = sum(volume[1:]) / BASELINE_WINDOWS if volume else 0.0
    scale = max(1.0, volume[0] / usual) if volume and usual else 1.0
    expected = (baseline + 0.5) / BASELINE_WINDOWS * scale
    checks = [
        {"name": "Claims rated false or misleading", "value": counts[0], "required": MIN_CLAIMS, "met": counts[0] >= MIN_CLAIMS},
        {"name": "Independent fact-checkers", "value": len(publishers), "required": MIN_PUBLISHERS, "met": len(publishers) >= MIN_PUBLISHERS},
        {"name": "Earlier reviews to compare with", "value": checked, "required": MIN_BASELINE_REVIEWS, "met": checked >= MIN_BASELINE_REVIEWS},
    ]
    p = poisson_tail(counts[0], expected)
    enough = all(c["met"] for c in checks)
    status = "INSUFFICIENT_EVIDENCE" if not enough else "ELEVATED" if p < SIGNIFICANCE else "WITHIN_BASELINE"
    weight = sum(0.5 ** ((at - min(parse_time(r["review_date"]) for r in c["reviews"])).days / half_life_days) for c in current)
    explanation = {
        "INSUFFICIENT_EVIDENCE": "Not enough comparable fact-checks with documented circulation here: "
                                 + "; ".join(f"{c['name'].lower()} {c['value']} of {c['required']}" for c in checks if not c["met"]) + ".",
        "ELEVATED": f"{counts[0]} claims in {WINDOW_DAYS} days against {expected:.1f} expected from the {BASELINE_WINDOWS * WINDOW_DAYS} days before. A gap this large has a chance of {p:.2%} under the baseline.",
        "WITHIN_BASELINE": f"{counts[0]} claims in {WINDOW_DAYS} days against {expected:.1f} expected. That is within normal variation.",
    }[status]
    return {
        "status": status, "claims": counts[0], "reviews": reviews[0], "volume_factor": round(scale, 2), "publishers": len(publishers), "expected": round(expected, 2),
        "p_value": round(p, 5) if enough else None, "window_days": WINDOW_DAYS, "history": counts[::-1], "review_history": reviews[::-1],
        "activity": round(1 - math.exp(-weight / 5), 3) if status == "ELEVATED" else None, "requirements": checks, "explanation": explanation,
        "claim_ids": [c["claim_id"] for c in current],
    }


def from_google(claim: Dict[str, Any]) -> Dict[str, Any]:
    """Converts a claim of the Google Fact Check Tools API."""
    return {
        "text": claim["text"], "claimant": claim.get("claimant") or "", "claim_date": claim.get("claimDate"), "language": "",
        "reviews": [{
            "publisher": (r.get("publisher") or {}).get("name") or (r.get("publisher") or {}).get("site") or "", "publisher_site": (r.get("publisher") or {}).get("site") or "",
            "url": r.get("url") or "", "title": r.get("title") or "", "rating_text": r.get("textualRating") or "",
            "review_date": r.get("reviewDate"), "language": r.get("languageCode") or "",
        } for r in claim.get("claimReview") or []],
    }


def from_claimreview(node: Dict[str, Any]) -> Dict[str, Any]:
    """Converts one schema.org ClaimReview object, as published by fact-checkers in their pages."""
    kind = node.get("@type")
    if "ClaimReview" not in (kind if isinstance(kind, list) else [kind]):
        raise ValueError("not a ClaimReview object")
    author, item, rating = node.get("author") or {}, node.get("itemReviewed") or {}, node.get("reviewRating") or {}
    author = author[0] if isinstance(author, list) else author
    speaker = item.get("author") or {}
    return {
        "text": node["claimReviewed"], "claimant": speaker.get("name", "") if isinstance(speaker, dict) else str(speaker),
        "claim_date": item.get("datePublished"), "language": node.get("inLanguage") or "",
        "reviews": [{
            "publisher": author.get("name") or "", "publisher_site": urllib.parse.urlsplit(author.get("url") or node.get("url") or "").hostname or "",
            "url": node.get("url") or "", "title": node.get("name") or "", "rating_text": str(rating.get("alternateName") or rating.get("name") or ""),
            "review_date": node.get("datePublished"), "language": node.get("inLanguage") or "",
        }],
    }


class ClaimDesk:
    def __init__(self, database: DatabaseManager = db) -> None:
        self.db = database

    def ingest(self, claims: Iterable[Dict[str, Any]], now: Optional[datetime.datetime] = None) -> Dict[str, int]:
        """Stores claims and reviews. The same claim checked by several publishers stays one claim."""
        stamp, created, reviewed, rejected = to_iso(now or utcnow()), 0, 0, 0
        with self.db.get_connection() as conn:
            known = {r["normalized"]: r["claim_id"] for r in conn.execute("SELECT claim_id, normalized FROM intel_claims;")}
            bags = {claim_id: set(text.split()) for text, claim_id in known.items()}
            for claim in claims:
                reviews = [r for r in claim.get("reviews") or []
                           if parse_time(r.get("review_date")) and r.get("publisher_site") and str(r.get("url", "")).startswith(("http://", "https://"))]
                normalized = " ".join(words(claim.get("text") or ""))
                if not normalized or not reviews:
                    rejected += 1  # without a dated, linked review there is nothing to show as evidence
                    continue
                claim_id = known.get(normalized)
                if claim_id is None:
                    bag = set(normalized.split())
                    if len(bag) >= 5:
                        claim_id = next((cid for cid, other in bags.items() if len(bag & other) / len(bag | other) >= 0.8), None)
                if claim_id is None:
                    claim_id = "clm_" + short_hash(normalized)
                    date = parse_time(claim.get("claim_date"))
                    conn.execute("INSERT INTO intel_claims VALUES (?, ?, ?, ?, ?, ?, ?);",
                                 (claim_id, claim["text"].strip()[:1000], normalized, (claim.get("claimant") or "")[:200],
                                  to_iso(date) if date else None, claim.get("language") or "", stamp))
                    known[normalized], bags[claim_id] = claim_id, set(normalized.split())
                    created += 1
                    # Naming a country makes it the subject. It says nothing about where the claim spread.
                    for country in geography.country_in_text(claim["text"])[:5]:
                        conn.execute("INSERT OR IGNORE INTO intel_claim_regions VALUES (?, ?, 'SUBJECT', 'Named in the text of the claim', '', ?);", (claim_id, country, stamp))
                for r in reviews:
                    reviewed += conn.execute(
                        "INSERT OR REPLACE INTO intel_claim_reviews VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
                        ("rev_" + short_hash(r["url"], claim_id), claim_id, (r.get("publisher") or r["publisher_site"])[:200], r["publisher_site"].removeprefix("www.").lower(),
                         r["url"][:2000], (r.get("title") or "")[:400], (r.get("rating_text") or "")[:300], classify_rating(r.get("rating_text") or ""),
                         to_iso(parse_time(r["review_date"])), r.get("language") or "", stamp),
                    ).rowcount
        return {"created": created, "reviews": reviewed, "rejected": rejected}

    def set_region(self, claim_id: str, region_id: str, role: str, basis: str, evidence_url: str, now: Optional[datetime.datetime] = None) -> None:
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        if not geography.region(region_id):
            raise ValueError(f"Unknown region {region_id}")
        if len(basis.strip()) < 5 or not evidence_url.startswith(("https://", "http://")):
            raise ValueError("Say what shows this, and link to it")
        with self.db.get_connection() as conn:
            if not conn.execute("SELECT 1 FROM intel_claims WHERE claim_id = ?;", (claim_id,)).fetchone():
                raise NotFoundError("Claim not found")
            conn.execute("INSERT OR REPLACE INTO intel_claim_regions VALUES (?, ?, ?, ?, ?, ?);",
                         (claim_id, region_id, role, basis.strip()[:500], evidence_url[:2000], to_iso(now or utcnow())))

    def list(self, at: Optional[datetime.datetime] = None, region: Optional[str] = None, role: Optional[str] = None,
             verdict: Optional[str] = None, text: str = "", limit: int = 200) -> List[Dict[str, Any]]:
        """Claims as they were rated at `at`. Later reviews are left out."""
        stamp = to_iso(at or utcnow())
        with self.db.get_connection() as conn:
            claims = {r["claim_id"]: {**dict(r), "reviews": [], "regions": []} for r in conn.execute("SELECT * FROM intel_claims;")}
            for r in conn.execute("SELECT * FROM intel_claim_reviews WHERE review_date <= ? ORDER BY review_date;", (stamp,)):
                if r["claim_id"] in claims:
                    claims[r["claim_id"]]["reviews"].append(dict(r))
            # The subject follows from the text itself. Where a claim started or spread counts from the day it was recorded.
            for r in conn.execute("SELECT * FROM intel_claim_regions WHERE role = 'SUBJECT' OR created_at <= ?;", (stamp,)):
                if r["claim_id"] in claims:
                    claims[r["claim_id"]]["regions"].append({k: r[k] for k in ("region_id", "role", "basis", "evidence_url")})
        needle, result = text.lower().strip(), []
        for claim in claims.values():
            if not claim["reviews"]:
                continue  # nothing was published about it yet
            if region and not any((r["region_id"] == region or r["region_id"].startswith((f"{region}-", f"{region}/"))) and (role is None or r["role"] == role) for r in claim["regions"]):
                continue
            if needle and needle not in claim["text"].lower():
                continue
            claim.update(combined_verdict(claim["reviews"]))
            claim.pop("normalized")
            if verdict and claim["verdict"] != verdict:
                continue
            result.append(claim)
        result.sort(key=lambda c: c["reviews"][-1]["review_date"], reverse=True)
        return result[:limit]

    def assessments(self, at: Optional[datetime.datetime] = None) -> Dict[str, Dict[str, Any]]:
        """The misinformation measure for every country with documented circulation."""
        moment = at or utcnow()
        grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        claims = self.list(at=moment, limit=100_000)
        for claim in claims:
            for country in {r["region_id"].split("-")[0] for r in claim["regions"] if r["role"] == "CIRCULATION"}:
                grouped[country].append(claim)
        volume = review_volume(claims, moment)
        return {country: assess_region(items, moment, volume) for country, items in grouped.items()}


claim_desk = ClaimDesk()
