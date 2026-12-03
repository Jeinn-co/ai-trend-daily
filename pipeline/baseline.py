"""Restore the published data from GitHub Pages before a run: python -m pipeline.baseline [--out DIR] [--bootstrap]

Since 2026-12-02 the data is deployed to Pages without being committed, so the checkout's data/ is stale.
A run that cannot read the live data must stop before deploying: building on the checkout would roll latest.json
back, and an archive index rebuilt from it would drop every edition published since, for good, because the next
run reads its baseline from Pages again.
Only a manual first deployment (--bootstrap) may build on the checkout, and only when Pages has nothing yet.

Standard library only: code pushes deploy without installing requirements.txt.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError

PUBLISHED = "https://jeinn-co.github.io/ai-trend-daily/data"
EDITION = re.compile(r"\d{4}-\d{2}-\d{2}-\d{2}")  # archive/YYYY-MM-DD-HH.json, UTC
TIMEOUT = 20


class BaselineError(Exception):
    pass


def _read(fetch: Callable[[str], bytes], rel: str, *, missing_ok: bool = False) -> bytes | None:
    try:
        return fetch(rel)
    except (OSError, HTTPException) as error:  # HTTPError and URLError are OSErrors
        if missing_ok and isinstance(error, HTTPError) and error.code == 404:
            return None
        raise BaselineError(f"cannot read published {rel}: {error}") from error


def _json(content: bytes, rel: str):
    try:
        return json.loads(content)
    except ValueError as error:
        raise BaselineError(f"published {rel} is not valid JSON") from error


def write_bytes(path: Path, content: bytes) -> None:
    """Write atomically so a crash mid-write never leaves a broken file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(content)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def restore(out: Path, fetch: Callable[[str], bytes], *, bootstrap: bool = False) -> int | None:
    """Copy the live latest.json, archive index and every edition missing from `out` into it.

    `fetch(rel)` returns the bytes of PUBLISHED/rel and raises OSError/HTTPException when it can't.
    Nothing is written unless everything arrived and parsed. Returns the number of editions downloaded,
    or None when a bootstrap run finds nothing published.
    """
    latest = _read(fetch, "latest.json", missing_ok=bootstrap)
    if latest is None:
        return None  # first deployment: Pages has nothing yet, so the run builds on the checkout
    payload = _json(latest, "latest.json")
    if not isinstance(payload, dict) or not isinstance(payload.get("all"), list) or not payload["all"]:
        raise BaselineError("published latest.json has no stories")

    index = _read(fetch, "archive/index.json")
    editions = _json(index, "archive/index.json")
    if not isinstance(editions, list) or not editions:
        raise BaselineError("published archive/index.json lists no editions")
    for edition in editions:
        if not isinstance(edition, str) or not EDITION.fullmatch(edition):  # the name becomes a file path
            raise BaselineError(f"published archive/index.json has an invalid edition: {edition!r}")

    archive = out / "archive"
    missing = [e for e in editions if not (archive / f"{e}.json").exists()]
    with ThreadPoolExecutor(max_workers=8) as pool:
        downloaded = dict(zip(missing, pool.map(lambda e: _read(fetch, f"archive/{e}.json"), missing)))
    for edition, content in downloaded.items():
        if not isinstance(_json(content, f"archive/{edition}.json"), dict):
            raise BaselineError(f"published archive/{edition}.json has an invalid structure")

    for edition, content in downloaded.items():
        write_bytes(archive / f"{edition}.json", content)
    write_bytes(archive / "index.json", index)
    write_bytes(out / "latest.json", latest)
    return len(downloaded)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Restore the published data from GitHub Pages")
    ap.add_argument("--out", default="data")
    ap.add_argument("--bootstrap", action="store_true",
                    help="first deployment: allow building on the checkout when Pages has no data yet")
    args = ap.parse_args(argv)

    stamp = int(time.time())  # skip the Pages CDN cache

    def fetch(rel: str) -> bytes:
        with urllib.request.urlopen(f"{PUBLISHED}/{rel}?t={stamp}", timeout=TIMEOUT) as response:
            return response.read()

    try:
        count = restore(Path(args.out), fetch, bootstrap=args.bootstrap)
    except BaselineError as error:
        print(f"baseline failed, nothing is deployed: {error}", file=sys.stderr)
        return 1
    if count is None:
        print("Pages has no data yet; first deployment builds on the checkout")
    else:
        print(f"baseline restored from Pages ({count} editions downloaded)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
