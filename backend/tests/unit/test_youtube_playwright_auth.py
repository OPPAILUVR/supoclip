"""Unit tests for Playwright YouTube auth cookie normalization and lock cleanup."""

import asyncio
import json

from src.services.youtube_headless_uploader import (
    HeadlessYouTubeUploader,
    _clear_stale_profile_locks,
    normalize_playwright_cookies,
)


def test_normalize_playwright_cookies_handles_chrome_export_variants():
    raw = [
        {"name": "SID", "value": "abc", "domain": ".google.com", "sameSite": "no_restriction"},
        {"name": "SAPISID", "value": "xyz", "domain": ".youtube.com", "sameSite": "unspecified", "expirationDate": 1893456000},
        {"name": "BAD", "value": None, "domain": ".youtube.com"},
    ]
    out = normalize_playwright_cookies(raw)
    assert len(out) == 2
    assert out[0]["sameSite"] == "None" and out[0]["secure"] is True
    assert out[1]["sameSite"] == "Lax" and out[1]["expires"] == 1893456000.0


def test_clear_stale_profile_locks_removes_singleton_files(tmp_path):
    profile = tmp_path / "youtube_profile"
    profile.mkdir()
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        (profile / name).write_text("stale")
    _clear_stale_profile_locks(profile)
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        assert not (profile / name).exists()


def test_save_session_state_does_not_overwrite_without_auth_cookies(tmp_path):
    profile = tmp_path / "youtube_profile"
    cookies_file = tmp_path / "youtube_cookies.json"
    existing = [{"name": "SID", "value": "keep-me", "domain": ".youtube.com", "path": "/"}]
    cookies_file.write_text(json.dumps(existing))

    class _FakeCtx:
        async def cookies(self):
            return [{"name": "VISITOR_INFO1_LIVE", "value": "unauth", "domain": ".youtube.com", "path": "/"}]

        async def storage_state(self, path):
            raise AssertionError("Should not overwrite storage_state without auth cookies")

    uploader = HeadlessYouTubeUploader(profile_dir=profile, cookies_file=cookies_file)
    asyncio.run(uploader.save_session_state(_FakeCtx()))
    assert json.loads(cookies_file.read_text())[0]["name"] == "SID"
