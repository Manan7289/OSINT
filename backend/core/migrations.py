"""backend/core/migrations.py - Numbered, additive schema migrations.

Each step runs once, inside one transaction, and only adds tables, columns, indexes or triggers.
`PRAGMA user_version` records the last step that ran. Version 2 is the schema in database.py.
A database written by a newer version of the application is left as it is.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Callable, List, Tuple

logger = logging.getLogger(__name__)

BASE_VERSION = 2

LATEST_POSITIONS = """
-- The newest report of every asset, so the live map never sorts the whole position history.
-- Bundled sample rows have their own key, so they can never stand in for a real report.
CREATE TABLE IF NOT EXISTS geo_latest (
    asset_key TEXT PRIMARY KEY,
    track_id TEXT NOT NULL,
    layer_type TEXT NOT NULL,
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_geo_latest_track ON geo_latest(track_id);
CREATE INDEX IF NOT EXISTS idx_geo_latest_layer ON geo_latest(layer_type, observed_at);

CREATE TRIGGER IF NOT EXISTS trg_geo_tracks_latest AFTER INSERT ON geo_tracks BEGIN
    INSERT INTO geo_latest (asset_key, track_id, layer_type, observed_at)
    VALUES (
        CASE WHEN NEW.telemetry_status = 'OFFLINE_BOOTSTRAP' THEN 'sample|' ELSE '' END || COALESCE(NEW.entity_id, NEW.track_id),
        NEW.track_id, NEW.layer_type, NEW.observed_at
    )
    ON CONFLICT(asset_key) DO UPDATE SET
        track_id = excluded.track_id, layer_type = excluded.layer_type, observed_at = excluded.observed_at
    WHERE excluded.observed_at >= geo_latest.observed_at OR excluded.track_id = geo_latest.track_id;
END;

INSERT OR REPLACE INTO geo_latest (asset_key, track_id, layer_type, observed_at)
SELECT asset_key, track_id, layer_type, observed_at FROM (
    SELECT asset_key, track_id, layer_type, observed_at,
           ROW_NUMBER() OVER (PARTITION BY asset_key ORDER BY observed_at DESC) AS recency
    FROM (
        SELECT CASE WHEN telemetry_status = 'OFFLINE_BOOTSTRAP' THEN 'sample|' ELSE '' END || COALESCE(entity_id, track_id) AS asset_key,
               track_id, layer_type, observed_at
        FROM geo_tracks
    )
) WHERE recency = 1;
"""

INTELLIGENCE = """
-- One row per reported event. known_at is when the first evidence became public. current_until is
-- the last moment the event is documented for: its end, or its latest update while it goes on.
CREATE TABLE IF NOT EXISTS intel_events (
    id INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL,
    category TEXT NOT NULL,
    country TEXT,
    admin1 TEXT,
    event_time TEXT NOT NULL,
    known_at TEXT NOT NULL,
    current_until TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    payload_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_intel_events_window ON intel_events(current_until, known_at);
CREATE INDEX IF NOT EXISTS idx_intel_events_country ON intel_events(country, event_time);
CREATE INDEX IF NOT EXISTS idx_intel_events_correlation ON intel_events(correlation_id);
CREATE VIRTUAL TABLE IF NOT EXISTS intel_events_rtree USING rtree(id, min_lon, max_lon, min_lat, max_lat);

-- What a provider said at each moment, so a replay never shows a later correction
CREATE TABLE IF NOT EXISTS intel_event_revisions (
    event_id TEXT NOT NULL,
    known_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (event_id, known_at)
);

CREATE TABLE IF NOT EXISTS intel_evidence (
    evidence_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    lineage TEXT NOT NULL,
    reliability TEXT NOT NULL,
    stance TEXT NOT NULL DEFAULT 'SUPPORTS',
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_intel_evidence_event ON intel_evidence(event_id, published_at);

CREATE TABLE IF NOT EXISTS intel_provider_runs (
    id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    status TEXT NOT NULL,
    records INTEGER NOT NULL DEFAULT 0,
    rejected INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    covers_from TEXT,
    message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_intel_runs_provider ON intel_provider_runs(provider, finished_at);

-- News
CREATE TABLE IF NOT EXISTS intel_articles (
    article_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    lineage TEXT NOT NULL,
    lineage_basis TEXT NOT NULL,
    story_id TEXT NOT NULL,
    regions_json TEXT NOT NULL DEFAULT '[]',
    kind TEXT NOT NULL DEFAULT 'NEWS'
);
CREATE INDEX IF NOT EXISTS idx_intel_articles_time ON intel_articles(published_at);
CREATE INDEX IF NOT EXISTS idx_intel_articles_story ON intel_articles(story_id, published_at);
CREATE TABLE IF NOT EXISTS intel_article_revisions (
    article_id TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    PRIMARY KEY (article_id, seen_at)
);

-- Claims and the fact-checks that rate them
CREATE TABLE IF NOT EXISTS intel_claims (
    claim_id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    normalized TEXT NOT NULL,
    claimant TEXT NOT NULL DEFAULT '',
    claim_date TEXT,
    language TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intel_claim_reviews (
    review_id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL,
    publisher TEXT NOT NULL,
    publisher_site TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    rating_text TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL,
    review_date TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT '',
    ingested_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_intel_reviews_claim ON intel_claim_reviews(claim_id, review_date);
CREATE INDEX IF NOT EXISTS idx_intel_reviews_date ON intel_claim_reviews(review_date);
CREATE TABLE IF NOT EXISTS intel_claim_regions (
    claim_id TEXT NOT NULL,
    region_id TEXT NOT NULL,
    role TEXT NOT NULL,
    basis TEXT NOT NULL,
    evidence_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (claim_id, region_id, role)
);
CREATE INDEX IF NOT EXISTS idx_intel_claim_regions ON intel_claim_regions(region_id, role);

-- Watchlists and personal items
CREATE TABLE IF NOT EXISTS intel_watchlists (
    watchlist_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intel_notifications (
    id INTEGER PRIMARY KEY,
    watchlist_id TEXT NOT NULL REFERENCES intel_watchlists(watchlist_id) ON DELETE CASCADE,
    event_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    read_at TEXT,
    UNIQUE (watchlist_id, event_id)
);
CREATE TABLE IF NOT EXISTS saved_items (
    item_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_saved_items_kind ON saved_items(kind, updated_at);
"""


def _add_admin1_index(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intel_events_admin1 ON intel_events(admin1, event_time);")
    # Finds a repeated claim without reading every claim of the predicate
    conn.execute("CREATE INDEX IF NOT EXISTS idx_claims_literal ON claims(workspace_id, subject_entity_id, predicate, object_literal);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_claims_object ON claims(workspace_id, object_entity_id);")


# (version, description, SQL script or function)
MIGRATIONS: List[Tuple[int, str, str | Callable[[sqlite3.Connection], None]]] = [
    (3, "Latest position per asset", LATEST_POSITIONS),
    (4, "Intelligence events, news, claims and watchlists", INTELLIGENCE),
    (5, "Lookup indexes", _add_admin1_index),
]


def _statements(script: str) -> List[str]:
    """Splits a script on complete statements, so trigger bodies stay in one piece."""
    statements, current = [], ""
    for line in script.splitlines(keepends=True):
        if not current and (not line.strip() or line.lstrip().startswith("--")):
            continue
        current += line
        if sqlite3.complete_statement(current):
            statements.append(current)
            current = ""
    return statements


def migrate(conn: sqlite3.Connection) -> int:
    """Runs the pending migrations and returns the resulting version."""
    version = conn.execute("PRAGMA user_version;").fetchone()[0]
    if version < BASE_VERSION:
        conn.execute(f"PRAGMA user_version = {BASE_VERSION};")
        version = BASE_VERSION
    for target, description, step in MIGRATIONS:
        if target <= version:
            continue
        conn.commit()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            # Another process may have finished this step while we waited for the lock
            if conn.execute("PRAGMA user_version;").fetchone()[0] < target:
                if callable(step):
                    step(conn)
                else:
                    for statement in _statements(step):
                        conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {target};")
                logger.info("Database migrated to version %s: %s", target, description)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        version = target
    return version
