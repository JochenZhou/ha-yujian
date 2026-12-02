"""Regression tests for background playlist sync and TV availability.

Run in the same Home Assistant environment as the other integration tests.
"""

import importlib
import importlib.util
import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Initialise HA before loading __init__, which imports voluptuous first. New HA
# versions install their validation compatibility layer during this import.
importlib.import_module("homeassistant")

PACKAGE_NAME = "yujian_playlist_sync_test"
INTEGRATION_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "yujian"
spec = importlib.util.spec_from_file_location(
    PACKAGE_NAME,
    INTEGRATION_DIR / "__init__.py",
    submodule_search_locations=[str(INTEGRATION_DIR)],
)
assert spec is not None and spec.loader is not None
integration = importlib.util.module_from_spec(spec)
sys.modules[PACKAGE_NAME] = integration
spec.loader.exec_module(integration)
client_mod = importlib.import_module(f"{PACKAGE_NAME}.client")


class PlaylistSyncTests(unittest.IsolatedAsyncioTestCase):
    client: SimpleNamespace
    coordinator: SimpleNamespace
    runtime: dict
    hass: SimpleNamespace
    entry: SimpleNamespace
    callback: dict
    items: list
    payload: dict
    find_browse_player: MagicMock
    async_list_playlists: AsyncMock
    fetch_covers: AsyncMock
    fit_payload: MagicMock

    async def asyncSetUp(self):
        self.client = SimpleNamespace(async_send_library=AsyncMock())
        self.coordinator = SimpleNamespace(
            last_update_success=True, data={"ok": True}
        )
        self.runtime = {
            "client": self.client,
            "coordinator": self.coordinator,
            "target_entity_id": "media_player.tv",
        }
        self.hass = SimpleNamespace(data={"yujian": {"entry_1": self.runtime}})
        self.entry = SimpleNamespace(
            entry_id="entry_1", options={"sync_playlists": True}, data={"model": "tv"}
        )
        self.callback = {"url": "http://127.0.0.1/play", "token": "test-callback"}
        self.items = [{"id": "library://playlist/1", "name": "Playlist"}]
        self.payload = {"playlists": self.items, "callback": self.callback}
        mocks = {
            "find_browse_player": {"return_value": "media_player.library"},
            "async_list_playlists": {"new": AsyncMock(return_value=self.items)},
            "fetch_covers": {"new": AsyncMock(return_value=self.items)},
            "fit_payload": {"return_value": self.payload},
        }
        for name, kwargs in mocks.items():
            mock = self.enterContext(patch.object(integration, name, **kwargs))
            setattr(self, name, mock)

    def assert_no_sync(self):
        self.find_browse_player.assert_not_called()
        self.async_list_playlists.assert_not_awaited()
        self.fetch_covers.assert_not_awaited()
        self.fit_payload.assert_not_called()
        self.client.async_send_library.assert_not_awaited()

    async def test_does_not_browse_or_push_when_tv_health_check_failed(self):
        self.coordinator.last_update_success = False
        for data in (None, {"ok": True}):
            with self.subTest(cached_health=data):
                self.coordinator.data = data
                await integration._async_push_playlists(
                    self.hass, self.entry, self.callback
                )
                self.assert_no_sync()

    async def test_connection_drop_during_push_is_not_a_warning(self):
        self.client.async_send_library.side_effect = client_mod.YujianConnectionError(
            "Unable to connect to the device"
        )
        logger = self.enterContext(patch.object(integration, "_LOGGER"))
        await integration._async_push_playlists(self.hass, self.entry, self.callback)
        self.client.async_send_library.assert_awaited_once()
        logger.warning.assert_not_called()
        logger.debug.assert_called()

    async def test_other_push_error_is_still_a_warning(self):
        self.client.async_send_library.side_effect = client_mod.YujianError("HTTP 500")
        logger = self.enterContext(patch.object(integration, "_LOGGER"))
        await integration._async_push_playlists(self.hass, self.entry, self.callback)
        logger.warning.assert_called_once()
        self.assertIn("推送歌单到电视失败", logger.warning.call_args.args[0])

    async def test_pushes_normal_playlist_when_tv_is_online(self):
        logger = self.enterContext(patch.object(integration, "_LOGGER"))
        await integration._async_push_playlists(self.hass, self.entry, self.callback)
        self.client.async_send_library.assert_awaited_once_with(self.payload)
        logger.warning.assert_not_called()
        self.assertEqual(self.runtime["playlist_count"], len(self.items))
