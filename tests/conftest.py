"""Shared pytest fixtures for the NPCG test package."""

import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as npcg  # noqa: E402


@pytest.fixture()
def client():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    os.unlink(tmp.name)
    application = npcg.create_app(tmp.name)
    application.config.update(TESTING=True)
    yield application.test_client()
    try:
        os.unlink(tmp.name)
    except OSError:
        pass


def api(client, method, path, **json_body):
    r = getattr(client, method)(path, json=json_body or None)
    return r.status_code, r.get_json()
