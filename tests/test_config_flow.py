"""Config, reauth and options flow tests."""

from __future__ import annotations

from unittest.mock import patch

import aiohttp
import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.strata.const import DOMAIN

from .conftest import API_KEY, BASE, HEALTH, HOST, PORT, mock_server

USER_INPUT = {
    "host": HOST,
    "port": PORT,
    "api_key": API_KEY,
    "ssl": False,
    "verify_ssl": False,
}


async def _start(hass):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def test_user_success(hass: HomeAssistant, aioclient_mock) -> None:
    mock_server(aioclient_mock)
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    with patch("custom_components.strata.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["host"] == HOST
    assert result["result"].unique_id == f"{HOST}:{PORT}"


async def test_cannot_connect(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(f"{BASE}/health", exc=aiohttp.ClientError)
    result = await hass.config_entries.flow.async_configure(
        (await _start(hass))["flow_id"], USER_INPUT
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_basalt_server_accepted(hass: HomeAssistant, aioclient_mock) -> None:
    mock_server(aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{BASE}/health", json={"status": "ok", "service": "basalt"})
    mock_server(aioclient_mock)
    result = await _start(hass)
    with patch("custom_components.strata.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_not_strata(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(f"{BASE}/health", json={"status": "ok"})
    result = await hass.config_entries.flow.async_configure(
        (await _start(hass))["flow_id"], USER_INPUT
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_invalid_auth_then_recover(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(f"{BASE}/health", json=HEALTH)
    aioclient_mock.get(f"{BASE}/v1/status", status=401)
    result = await hass.config_entries.flow.async_configure(
        (await _start(hass))["flow_id"], USER_INPUT
    )
    assert result["errors"] == {"base": "invalid_auth"}
    mock_server(aioclient_mock)
    with patch("custom_components.strata.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_duplicate(hass: HomeAssistant, aioclient_mock, entry) -> None:
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_configure(
        (await _start(hass))["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth(hass: HomeAssistant, aioclient_mock, entry) -> None:
    entry.add_to_hass(hass)
    mock_server(aioclient_mock)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{BASE}/health", json=HEALTH)
    aioclient_mock.get(f"{BASE}/v1/status", status=401)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "bad"})
    assert result["errors"] == {"base": "invalid_auth"}

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{BASE}/health", exc=aiohttp.ClientError)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "x"})
    assert result["errors"] == {"base": "cannot_connect"}

    mock_server(aioclient_mock)
    with patch("custom_components.strata.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"api_key": "new-key"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["api_key"] == "new-key"


async def test_reauth_unloaded_entry_set_up_with_new_key(
    hass: HomeAssistant, aioclient_mock, entry
) -> None:
    mock_server(aioclient_mock)
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    keys = []

    async def setup(hass, entry):
        keys.append(entry.data["api_key"])
        return True

    with patch("custom_components.strata.async_setup_entry", side_effect=setup):
        await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "new-key"})
        await hass.async_block_till_done()
    assert keys == ["new-key"]


async def test_reauth_loaded_entry_reloads_once(hass: HomeAssistant, aioclient_mock, entry) -> None:
    mock_server(aioclient_mock)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await entry.start_reauth_flow(hass)
    reload_fn = hass.config_entries.async_reload
    with patch.object(hass.config_entries, "async_reload", wraps=reload_fn) as reload:
        await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "new-key"})
        await hass.async_block_till_done()
    assert reload.call_count == 1


async def test_options(hass: HomeAssistant, aioclient_mock, entry) -> None:
    entry.add_to_hass(hass)
    mock_server(aioclient_mock)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"scan_interval": 30}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["scan_interval"] == 30
    assert entry.runtime_data.update_interval.total_seconds() == 30


async def test_form_defaults_verify_ssl_on(hass: HomeAssistant) -> None:
    """HTTPS certificates are verified unless the user explicitly opts out."""
    result = await _start(hass)
    schema = result["data_schema"].schema
    key = next(k for k in schema if k == "verify_ssl")
    assert key.default() is True


async def test_default_session_verifies_certificates(hass: HomeAssistant, aioclient_mock) -> None:
    """Setup asks Home Assistant for a certificate-verifying session when the box is left on."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    mock_server(aioclient_mock)
    user_input = USER_INPUT | {"verify_ssl": True}
    with (
        patch(
            "custom_components.strata.config_flow.async_get_clientsession",
            wraps=async_get_clientsession,
        ) as getter,
        patch("custom_components.strata.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            (await _start(hass))["flow_id"], user_input
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    getter.assert_called_with(hass, verify_ssl=True)


async def test_invalid_host_rejected(hass: HomeAssistant, aioclient_mock) -> None:
    mock_server(aioclient_mock)
    for bad in ("http://10.0.0.5", "10.0.0.5/path", "", "a b"):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**USER_INPUT, "host": bad}
        )
        assert result["errors"] == {"host": "invalid_host"}


async def test_port_out_of_range_rejected(hass: HomeAssistant) -> None:
    import voluptuous as vol

    result = await _start(hass)
    for bad in (0, 70000):
        with pytest.raises(vol.Invalid):
            result["data_schema"]({**USER_INPUT, "port": bad})


async def test_host_case_is_one_server(hass: HomeAssistant, aioclient_mock, entry) -> None:
    mock_server(aioclient_mock)
    entry.add_to_hass(hass)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, "host": HOST.upper()}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
