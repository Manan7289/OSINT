"""backend/routers/common.py - Parameter parsing shared by the routers."""

from __future__ import annotations

import datetime
import json
import re
from typing import Any, List, Optional, Tuple

from fastapi import HTTPException, Request
from fastapi.responses import Response


def parse_timestamp(value: str) -> datetime.datetime:
    try:
        # A "+" that was not URL-encoded arrives as a space
        value = re.sub(r" (\d\d:?\d\d)$", r"+\1", value.strip()) if "T" in value else value.strip()
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)).astimezone(datetime.timezone.utc)
    except (ValueError, OverflowError):
        raise HTTPException(status_code=422, detail="Expected an ISO 8601 timestamp") from None


def parse_bbox(value: Optional[str]) -> Optional[Tuple[float, float, float, float]]:
    """west,south,east,north. West may be greater than east: the box then crosses the antimeridian."""
    if not value:
        return None
    try:
        west, south, east, north = (float(v) for v in value.split(","))
    except ValueError:
        raise HTTPException(status_code=422, detail="bbox must be west,south,east,north") from None
    if not (-180 <= west <= 180 and -180 <= east <= 180 and -90 <= south < north <= 90):
        raise HTTPException(status_code=422, detail="bbox is out of range")
    return west, south, east, north


def split_list(value: Optional[str]) -> Optional[List[str]]:
    return [part.strip() for part in value.split(",") if part.strip()] if value else None


def fast_json(content: Any, request: Optional[Request] = None, etag: Optional[str] = None) -> Response:
    """Serialises plain data directly. FastAPI's own encoder takes several times longer on large answers."""
    headers = {"Cache-Control": "no-cache"}
    if etag:
        headers["ETag"] = f'"{etag}"'
        if request is not None and request.headers.get("if-none-match") == headers["ETag"]:
            return Response(status_code=304, headers=headers)
    return Response(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), media_type="application/json", headers=headers)
