"""Shared test fixtures.

Sets the credentials the API server requires at startup (fail-closed since
the critical-security fixes).  These are test-only values; real deployments
must set them via environment variables / .env (see .env.example).
"""

import os

os.environ.setdefault("API_USERNAME", "testuser")
os.environ.setdefault("API_PASSWORD", "testpass-for-tests-only")
os.environ.setdefault("API_SECRET_KEY", "test-secret-key-32-chars-minimum!!")

import pytest


@pytest.fixture(autouse=True)
def _isolate_news_feed_state(tmp_path, monkeypatch):
    """Keep tests away from the live Jin10 cursor and archive under data/.

    The bot runs from the same checkout (docker-compose mounts ./data), so a
    test that reaches ``_save_last_id`` with the real path would rewind the
    production news cursor. Tests that need a specific path still patch these
    attributes themselves; that patch takes precedence inside its block.
    """
    import bot.news_feed as news_feed

    monkeypatch.setattr(news_feed, "LAST_ID_FILE", str(tmp_path / "jin10_last_id.json"))
    monkeypatch.setattr(news_feed, "ARCHIVE_FILE", str(tmp_path / "jin10_archive.jsonl"))
