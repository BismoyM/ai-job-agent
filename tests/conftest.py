"""Pytest fixtures — isolate the DB into a project-local artifact file per test.

We intentionally avoid the system temp dir and keep all scratch files under
tests/.artifacts/ inside the project.
"""

import os
import uuid
import pytest

TESTS_DIR = os.path.dirname(__file__)
ARTIFACT_DIR = os.path.join(TESTS_DIR, ".artifacts")


@pytest.fixture
def store():
    """Return a freshly-initialized db.store pointed at an isolated DB file."""
    import db.store as store_mod
    os.makedirs(ARTIFACT_DIR, exist_ok=True)
    db_file = os.path.join(ARTIFACT_DIR, f"test_{uuid.uuid4().hex}.db")
    original = store_mod.DB_PATH
    store_mod.DB_PATH = db_file
    store_mod.init_db()
    yield store_mod
    store_mod.DB_PATH = original
    for suffix in ("", "-wal", "-shm"):
        p = db_file + suffix
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass
