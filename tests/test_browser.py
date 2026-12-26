"""Checks in a real browser. They need Node.js and Playwright and are skipped without them."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest

HERE = Path(__file__).parent
CHECKS = re.findall(r"^  async (\w+)\(\{", (HERE / "browser" / "checks.mjs").read_text("utf-8"), re.M)


def _playwright() -> bool:
    if not shutil.which("node") or not shutil.which("npm"):
        return False
    script = "try{require('playwright')}catch{require(require('child_process').execSync('npm root -g').toString().trim()+'/playwright')}"
    return subprocess.run(["node", "-e", script], cwd=HERE, capture_output=True).returncode == 0


@pytest.fixture(scope="module")
def results():
    if not _playwright():
        pytest.skip("Node.js with Playwright is not installed")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="localosint-browser-") as data:
        env = {**os.environ, "LOCALOSINT_DATA_DIR": data, "LOCALOSINT_DB_PATH": f"{data}/localosint.db", "LOCALOSINT_SKIP_DOTENV": "1", "OFFLINE_MODE": "true"}
        env.pop("LOCALOSINT_ALLOWED_HOSTS", None)
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "backend.main:app", "--port", str(port), "--log-level", "warning"], cwd=HERE.parent, env=env)
        try:
            for _ in range(100):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1)
                    break
                except OSError:
                    time.sleep(0.15)
            done = subprocess.run(["node", str(HERE / "browser" / "run.mjs"), f"http://127.0.0.1:{port}/"], capture_output=True, text=True, timeout=240)
        finally:
            server.terminate()
            server.wait(10)
    found = {r["name"]: r for r in map(json.loads, filter(None, done.stdout.splitlines()))}
    assert found, done.stderr
    return found


@pytest.mark.parametrize("name", CHECKS)
def test_browser(results, name):
    assert name in results, "The check did not run"
    assert results[name]["ok"], results[name].get("error")
