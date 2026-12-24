"""backend/collectors/sanctions_loader.py - US Treasury OFAC SDN Sanctions Loader & Indexer.

Cross-references vessels and aircraft against the OFAC SDN list. The live CSV is refreshed
daily. Until it has been downloaded once, a small bundled sample is used instead.
"""

from __future__ import annotations

import csv
import datetime
import io
import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.collectors.feed_client import fetch_text, is_offline
from backend.core.database import DatabaseManager, db
from backend.core.security import CircuitBreaker

logger = logging.getLogger(__name__)

BOOTSTRAP_SDN_FILE = Path(__file__).resolve().parent.parent.parent / "data" / "bootstrap" / "ofac_sdn_sample.json"
LIVE_OFAC_SDN_CSV = "https://www.treasury.gov/ofac/downloads/sdn.csv"
REFRESH_INTERVAL = datetime.timedelta(hours=24)


class SanctionsLoader:
    """Loads, parses, and indexes OFAC SDN sanctioned entities, vessels, and aircraft."""

    def __init__(self, database: DatabaseManager = db) -> None:
        self.db = database
        self.circuit_breaker = CircuitBreaker(failure_threshold=3, cooldown_seconds=120.0)
        self._memory_index: Dict[str, Dict[str, Any]] = {}
        self._refresh_lock = threading.Lock()
        self.load_local()

    @property
    def source(self) -> str:
        """LIVE if the index holds the downloaded OFAC list, SAMPLE if it holds the bundled one."""
        return self.db.get_settings().get("sanctions_source", "SAMPLE")

    def count(self) -> int:
        """Returns the number of indexed sanction keys."""
        return len(self._memory_index)

    def load_local(self) -> int:
        """Loads the stored list, or the bundled sample. Never touches the network."""
        cached = self._load_from_db()
        if cached or not BOOTSTRAP_SDN_FILE.exists():
            return cached
        try:
            records = json.loads(BOOTSTRAP_SDN_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            logger.error(f"Error reading OFAC bootstrap sample: {e}")
            return 0
        self.db.replace_sanctions(records)
        self.db.set_setting("sanctions_source", "SAMPLE")
        self._build_memory_cache(records)
        return len(records)

    def load_sanctions(self, force_refresh: bool = False) -> int:
        """Refreshes the list from OFAC when it is due, and returns the number of records in use."""
        with self._refresh_lock:
            if not self._memory_index:
                self.load_local()
            if (force_refresh or self._is_stale()) and not is_offline(self.db) and self.circuit_breaker.allow_request("ofac_sdn"):
                try:
                    records = self._parse_ofac_csv(fetch_text(LIVE_OFAC_SDN_CSV, timeout=20.0))
                    if not records:
                        raise ValueError("no records in the response")
                    self.db.replace_sanctions(records)
                    self.db.set_setting("sanctions_source", "LIVE")
                    self.db.set_setting("sanctions_fetched_at", datetime.datetime.now(datetime.timezone.utc).isoformat())
                    self._build_memory_cache(records)
                    self.circuit_breaker.record_success("ofac_sdn")
                    logger.info(f"Loaded {len(records)} sanctions records from OFAC")
                except Exception as e:
                    logger.warning(f"Could not refresh the OFAC SDN list: {e}; keeping the stored copy")
                    self.circuit_breaker.record_failure("ofac_sdn")
            return self.db.count_sanctions()

    def _is_stale(self) -> bool:
        settings = self.db.get_settings()
        if settings.get("sanctions_source") != "LIVE":
            return True
        try:
            fetched = datetime.datetime.fromisoformat(settings.get("sanctions_fetched_at", ""))
        except ValueError:
            return True
        return datetime.datetime.now(datetime.timezone.utc) - fetched > REFRESH_INTERVAL

    def _load_from_db(self) -> int:
        records = []
        with self.db.get_connection() as conn:
            cur = conn.execute("SELECT * FROM sanctions_index;")
            for row in cur.fetchall():
                records.append(dict(row))
        if records:
            self._build_memory_cache(records)
            return len(records)
        return 0

    def _parse_ofac_csv(self, csv_text: str) -> List[Dict[str, Any]]:
        """Parses the OFAC SDN CSV format into structured vessel and aircraft records."""
        records = []
        reader = csv.reader(io.StringIO(csv_text))
        for row in reader:
            if len(row) < 12:
                continue
            ent_num = row[0].strip()
            sdn_name = row[1].strip()
            sdn_type = row[2].strip().upper()
            program = row[3].strip()
            remarks = row[11].strip() if len(row) > 11 else ""

            def find(pattern: str) -> Optional[str]:
                match = re.search(pattern, remarks, re.IGNORECASE)
                return match.group(1).strip() if match else None

            # e.g. "Vessel Registration Identification IMO 1234567; MMSI 123456789"
            imo = find(r"\bIMO\s+(\d{7})\b")
            mmsi = find(r"\bMMSI\s+(\d{9})\b")
            tail = find(r"\bAircraft Tail Number\s+([A-Z0-9-]+)")
            icao24 = find(r"\bAircraft Mode S Transponder Code\s+([0-9A-F]{6})\b")
            flag = row[9].strip() if row[9].strip() not in ("", "-0-") else None

            rec = {
                "sanction_id": f"sdn_{ent_num}",
                "sdn_name": sdn_name,
                "sdn_type": sdn_type if sdn_type in ("VESSEL", "AIRCRAFT") else "ENTITY",
                "program": program,
                "mmsi": mmsi,
                "imo": imo,
                "icao24": icao24,
                "tail_number": tail,
                "flag_country": flag,
                "remarks": remarks[:500],
            }
            records.append(rec)
        return records

    def _build_memory_cache(self, records: List[Dict[str, Any]]) -> None:
        index: Dict[str, Dict[str, Any]] = {}
        for r in records:
            if r.get("mmsi"):
                index[f"mmsi:{str(r['mmsi']).strip()}"] = r
            if r.get("imo"):
                index[f"imo:{str(r['imo']).strip()}"] = r
            if r.get("icao24"):
                index[f"icao:{str(r['icao24']).strip().lower()}"] = r
            if r.get("tail_number"):
                index[f"tail:{self._tail_key(r['tail_number'])}"] = r
            if r.get("sdn_name"):
                index[f"name:{str(r['sdn_name']).strip().lower()}"] = r
        self._memory_index = index

    def match_asset(
        self,
        mmsi: Optional[str] = None,
        imo: Optional[str] = None,
        icao24: Optional[str] = None,
        tail_number: Optional[str] = None,
        name: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Looks an asset up in the in-memory index."""
        if mmsi and f"mmsi:{str(mmsi).strip()}" in self._memory_index:
            return self._memory_index[f"mmsi:{str(mmsi).strip()}"]
        if imo and f"imo:{str(imo).strip()}" in self._memory_index:
            return self._memory_index[f"imo:{str(imo).strip()}"]
        if icao24 and f"icao:{str(icao24).strip().lower()}" in self._memory_index:
            return self._memory_index[f"icao:{str(icao24).strip().lower()}"]
        if tail_number and f"tail:{self._tail_key(tail_number)}" in self._memory_index:
            return self._memory_index[f"tail:{self._tail_key(tail_number)}"]
        if name and f"name:{str(name).strip().lower()}" in self._memory_index:
            return self._memory_index[f"name:{str(name).strip().lower()}"]

        return None

    @staticmethod
    def _tail_key(tail: str) -> str:
        """Transponders broadcast registrations without the hyphen (EP-ABC becomes EPABC)."""
        return str(tail).strip().upper().replace("-", "")


# Singleton
sanctions_loader = SanctionsLoader()
