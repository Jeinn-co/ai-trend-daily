"""Offline check of the Pages baseline (no network, standard library only): python tests/test_baseline.py"""

import atexit
import json
import os
import shutil
import sys
import tempfile
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pipeline.baseline import BaselineError, restore  # noqa: E402

LATEST = json.dumps({"updated_at": "2026-12-04T00:00:00+00:00", "all": [{"id": "a"}]}).encode()
EDITIONS = ["2026-12-04-00", "2026-12-03-12", "2026-12-03-00"]
INDEX = json.dumps(EDITIONS).encode()
CHECKOUT_LATEST = b'{"all": [{"id": "old"}]}'


def pages(files=None, down=()):
    """Fake Pages: serves `files` (rel -> bytes); missing files are 404, rels in `down` are unreachable."""
    files = {"latest.json": LATEST, "archive/index.json": INDEX,
             **{f"archive/{e}.json": json.dumps({"edition": e}).encode() for e in EDITIONS}} if files is None else files
    requested = []

    def fetch(rel):
        requested.append(rel)
        if rel in down:
            raise URLError("network unreachable")
        if rel not in files:
            raise HTTPError(rel, 404, "not found", None, None)
        return files[rel]
    fetch.requested = requested
    return fetch


def checkout():
    """A stale checkout: an old latest.json and one edition already on disk."""
    out = Path(tempfile.mkdtemp())
    atexit.register(shutil.rmtree, out, True)
    (out / "archive").mkdir()
    (out / "latest.json").write_bytes(CHECKOUT_LATEST)
    (out / "archive" / "2026-12-03-00.json").write_bytes(b'{"edition": "2026-12-03-00"}')
    (out / "archive" / "index.json").write_bytes(b'["2026-12-03-00"]')
    return out


def expect_error(message, out, fetch, **kwargs):
    try:
        restore(out, fetch, **kwargs)
        raise AssertionError(f"expected BaselineError containing {message!r}")
    except BaselineError as error:
        assert message in str(error), error
    assert (out / "latest.json").read_bytes() == CHECKOUT_LATEST, "a failed baseline must not touch the checkout"
    assert (out / "archive" / "index.json").read_bytes() == b'["2026-12-03-00"]'


# the live data replaces the stale checkout, and only the missing editions are downloaded
out = checkout()
fetch = pages()
assert restore(out, fetch) == 2
assert (out / "latest.json").read_bytes() == LATEST
assert json.loads((out / "archive" / "index.json").read_text()) == EDITIONS
assert all((out / "archive" / f"{e}.json").exists() for e in EDITIONS)
assert "archive/2026-12-03-00.json" not in fetch.requested

# Pages unreachable: stop instead of rolling the site back to the checkout
expect_error("cannot read published latest.json", checkout(), pages(down=("latest.json",)))
expect_error("cannot read published archive/index.json", checkout(), pages(down=("archive/index.json",)))

# an edition the index lists but Pages can't serve would vanish from the archive for good
expect_error("cannot read published archive/2026-12-03-12.json", checkout(), pages(down=("archive/2026-12-03-12.json",)))

# nothing published yet: only a bootstrap run may build on the checkout
expect_error("cannot read published latest.json", checkout(), pages({}))
out = checkout()
assert restore(out, pages({}), bootstrap=True) is None
assert (out / "latest.json").read_bytes() == CHECKOUT_LATEST
# bootstrap only covers an empty Pages site, not an outage
expect_error("cannot read published latest.json", checkout(), pages(down=("latest.json",)), bootstrap=True)

# an error page or a broken file is not data
expect_error("latest.json is not valid JSON", checkout(), pages({"latest.json": b"<html>", "archive/index.json": INDEX}))
expect_error("latest.json has no stories", checkout(), pages({"latest.json": b'{"all": []}', "archive/index.json": INDEX}))
expect_error("lists no editions", checkout(), pages({"latest.json": LATEST, "archive/index.json": b"[]"}))

# edition names become file paths, so anything but YYYY-MM-DD-HH is refused
expect_error("invalid edition", checkout(), pages({"latest.json": LATEST, "archive/index.json": b'["../../etc/x"]'}))

# truncated HTTP responses (HTTPException, not OSError) still fail cleanly as BaselineError
def truncated(_rel):
    raise IncompleteRead(b'{"all":')

expect_error("cannot read published latest.json", checkout(), truncated)

print("ok")
