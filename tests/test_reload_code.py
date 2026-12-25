"""The shared hot_reload helper is wired in: reload_code leaves the entry loaded."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.config_entries import ConfigEntries, ConfigEntryState

from custom_components.strata.const import DOMAIN

from .conftest import mock_server


async def test_reload_code_keeps_the_entry_loaded(hass, aioclient_mock, entry) -> None:
    mock_server(aioclient_mock)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.services.has_service(DOMAIN, "reload_code")

    await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED


async def test_failed_unload_is_reported(hass, aioclient_mock, entry) -> None:
    mock_server(aioclient_mock)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    with patch.object(ConfigEntries, "async_unload_platforms", return_value=False):
        assert not await hass.config_entries.async_unload(entry.entry_id)
