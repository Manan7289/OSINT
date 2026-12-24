"""Regression tests for entity upserts, merge reversal, the audit log and the vault."""

from __future__ import annotations

import os
import stat

import pytest

from backend.core.config import CryptoVault, load_dotenv
from backend.core.ontology import canonicalize_entity
from backend.core.database import ConflictError, DatabaseManager, NotFoundError
from backend.core.entity_resolution import EntityResolutionEngine


@pytest.fixture
def store(tmp_path):
    return DatabaseManager(db_path=tmp_path / "integrity.db")


@pytest.fixture
def ws(store):
    return store.create_workspace(name="Integrity")["id"]


def _searchable(store, ws, term):
    return {r["record_id"] for r in store.search_fts(ws, term)}


def test_reobservation_keeps_known_properties_and_label(store, ws):
    first = store.upsert_entity(
        ws, "Domain", "example.org", display_label="Primary site",
        properties={"registrar": "R1"}, aliases=["old"], is_staged=1,
    )
    again = store.upsert_entity(ws, "Domain", "example.org", properties={"country": "FI"}, latitude=60.1, longitude=24.9)

    assert again["id"] == first["id"]
    assert again["display_label"] == "Primary site"
    assert again["properties"] == {"registrar": "R1", "country": "FI"}
    assert again["aliases"] == ["old"]
    assert (again["latitude"], again["longitude"]) == (60.1, 24.9)
    assert again["geohash_8"]
    assert again["is_staged"] == 0, "an unstaged observation promotes the entity"


def test_reobservation_updates_the_search_index(store, ws):
    ent = store.upsert_entity(ws, "Domain", "example.org")
    store.upsert_entity(ws, "Domain", "example.org", display_label="Zanzibar portal")
    assert _searchable(store, ws, "Zanzibar") == {ent["id"]}


def test_natural_language_search_falls_back_to_partial_matches(store, ws):
    ent = store.upsert_entity(ws, "Domain", "example.org", display_label="Harbour authority portal")
    assert ent["id"] in _searchable(store, ws, "what do we know about the harbour?")
    assert _searchable(store, ws, '" OR * NEAR(') == set()


def test_claims_cannot_cross_workspaces(store, ws):
    other = store.create_workspace(name="Other")["id"]
    a = store.upsert_entity(ws, "Domain", "a.org")
    b = store.upsert_entity(other, "Domain", "b.org")
    with pytest.raises(NotFoundError):
        store.add_claim(ws, a["id"], "LINKED_TO", b["id"])


def _companies(store, ws):
    pri = store.upsert_entity(ws, "Company", "Northwind Holdings", properties={"hq": "Oslo"})
    dup = store.upsert_entity(ws, "Company", "Northwind Trading", properties={"hq": "Bergen", "lei": "X1"}, tags=["dup"])
    return pri, dup


def test_unmerge_restores_primary_blocking_keys_and_search(store, ws):
    er = EntityResolutionEngine(store)
    pri, dup = _companies(store, ws)
    merge = er.merge_entities(ws, pri["id"], dup["id"])

    merged = merge["primary_entity"]
    assert merged["properties"] == {"hq": "Oslo", "lei": "X1"}, "the primary wins on conflicting properties"
    assert dup["id"] not in _searchable(store, ws, "Northwind")

    er.unmerge_entity(ws, merge["merge_id"])
    ignore = {"last_seen_at"}
    after = store.get_entity(pri["id"])
    assert {k: v for k, v in after.items() if k not in ignore} == {k: v for k, v in pri.items() if k not in ignore}
    assert store.get_entity(dup["id"]) == dup
    assert _searchable(store, ws, "Northwind") == {pri["id"], dup["id"]}
    with store.get_connection() as conn:
        count = conn.execute("SELECT COUNT(*) FROM entity_blocking_keys WHERE entity_id = ?;", (dup["id"],)).fetchone()[0]
    assert count > 0


def test_unmerge_keeps_facts_learned_after_the_merge(store, ws):
    er = EntityResolutionEngine(store)
    pri, dup = _companies(store, ws)
    merge = er.merge_entities(ws, pri["id"], dup["id"])
    store.upsert_entity(ws, "Company", "Northwind Holdings", properties={"phone": "555"})
    er.unmerge_entity(ws, merge["merge_id"])
    assert store.get_entity(pri["id"])["properties"] == {"hq": "Oslo", "phone": "555"}


def test_chained_merges_stay_reversible(store, ws):
    er = EntityResolutionEngine(store)
    a, b = _companies(store, ws)
    c = store.upsert_entity(ws, "Company", "Southwind Group")
    first = er.merge_entities(ws, a["id"], b["id"])["merge_id"]
    second = er.merge_entities(ws, c["id"], a["id"])["merge_id"]

    with pytest.raises(ConflictError):
        er.unmerge_entity(ws, first)
    er.unmerge_entity(ws, second)
    er.unmerge_entity(ws, first)
    for ent in (a, b, c):
        assert store.get_entity(ent["id"])["properties"] == ent["properties"]


def test_unmerge_conflicts_when_the_entity_was_observed_again(store, ws):
    er = EntityResolutionEngine(store)
    pri, dup = _companies(store, ws)
    merge_id = er.merge_entities(ws, pri["id"], dup["id"])["merge_id"]
    store.upsert_entity(ws, "Company", "Northwind Trading")
    with pytest.raises(ConflictError):
        er.unmerge_entity(ws, merge_id)


def test_merge_rejects_entities_from_another_workspace(store, ws):
    other = store.create_workspace(name="Other")["id"]
    a = store.upsert_entity(ws, "Company", "Alpha")
    b = store.upsert_entity(other, "Company", "Beta")
    with pytest.raises(NotFoundError):
        EntityResolutionEngine(store).merge_entities(ws, a["id"], b["id"])


def test_audit_log_detects_tampering_beyond_the_first_thousand_entries(store):
    for i in range(1010):
        store.append_audit_log("TEST", f"entry {i}")
    assert store.verify_audit_log() == (True, 1010)
    newest = store.get_audit_logs(limit=2)
    assert [e["seq_no"] for e in newest] == [1009, 1010]

    with store.get_connection() as conn:
        conn.execute("UPDATE audit_logs SET details = 'edited' WHERE seq_no = 1005;")
    valid, count, message = store.audit_log_status()
    assert not valid and count == 1004 and "1005" in message


def test_new_connectors_are_added_without_resetting_existing_ones(tmp_path):
    path = tmp_path / "upgrade.db"
    old = DatabaseManager(db_path=path)
    old.update_connector("dns_doh", enabled=False)
    with old.get_connection() as conn:
        conn.execute("DELETE FROM connector_configs WHERE connector_id = 'web_document_osint';")
        conn.execute("ALTER TABLE entity_merge_ledger DROP COLUMN merge_context_json;")
    upgraded = DatabaseManager(db_path=path)
    assert upgraded.get_connector("web_document_osint")["enabled"] == 0
    assert upgraded.get_connector("dns_doh")["enabled"] == 0


def test_latest_only_returns_one_row_per_asset_and_pruning_is_opt_in(store):
    base = {"entity_id": "aircraft:abc", "layer_type": "AIRCRAFT", "lat": 1.0, "lon": 2.0, "velocity_mps": 100.0}
    store.insert_geo_tracks_batch([
        {**base, "track_id": "t1", "observed_at": "2020-01-01T00:00:00+00:00", "display_label": "OLD1"},
        {**base, "track_id": "t2", "observed_at": "2020-01-01T01:00:00+00:00", "display_label": "NEW1"},
    ])
    latest = store.query_geo_tracks(latest_only=True)
    assert [t["track_id"] for t in latest] == ["t2"]
    assert latest[0]["display_label"] == "NEW1" and latest[0]["speed_kts"] == 194.4
    assert store.prune_geo_tracks(0) == 0 and len(store.query_geo_tracks()) == 2
    assert store.prune_geo_tracks(7) == 2


def test_expired_biometric_templates_are_deleted(store):
    for name, expiry in (("gone", "2020-01-01T00:00:00+00:00"), ("kept", "2999-01-01T00:00:00+00:00")):
        store.enroll_consented_face(name, "test", True, b"\0" * 8, "sha", 100.0, expiry)
    assert store.purge_expired_faces() == 1
    assert [f["subject_name"] for f in store.list_consented_faces(non_expired_only=False)] == ["kept"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_vault_key_file_is_private(tmp_path):
    path = tmp_path / "vault" / "key"
    CryptoVault(key_path=path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_malformed_vault_key_is_not_overwritten(tmp_path):
    path = tmp_path / "key"
    path.write_text("truncated")
    with pytest.raises(RuntimeError):
        CryptoVault(key_path=path)
    assert path.read_text() == "truncated"


def test_any_passphrase_length_is_accepted(tmp_path):
    vault = CryptoVault(key_path=tmp_path / "unused", explicit_key="!" * 44)
    assert vault.decrypt(vault.encrypt("value")) == "value"


def test_dotenv_does_not_override_the_shell(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('# comment\nLO_TEST_A="from file"\nLO_TEST_B=from file\nLO_TEST_EMPTY=\n')
    monkeypatch.setenv("LO_TEST_B", "from shell")
    monkeypatch.setenv("LO_TEST_A", "placeholder")
    monkeypatch.delenv("LO_TEST_A")
    load_dotenv(env)
    assert os.environ["LO_TEST_A"] == "from file"
    assert os.environ["LO_TEST_B"] == "from shell"
    assert "LO_TEST_EMPTY" not in os.environ
    monkeypatch.delenv("LO_TEST_A")


def test_urls_on_one_site_stay_separate():
    first = canonicalize_entity("URL", "HTTPS://Example.org/Login?a=1")[0]
    assert first == "https://example.org/Login?a=1"
    assert canonicalize_entity("URL", "https://example.org/other")[0] != first
