"""The dev-only reload_code action swaps in the Python files on disk."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntries, ConfigEntryState, OperationNotAllowed
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.strata.const import DOMAIN

from .conftest import mock_server

PKG = "custom_components.strata"


async def test_reload_code_replaces_the_modules(hass, aioclient_mock, entry) -> None:
    mock_server(aioclient_mock)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    old = {n: m for n, m in sys.modules.items() if n.startswith("custom_components.strata")}
    assert hass.services.has_service(DOMAIN, "reload_code")

    await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert sys.modules["custom_components.strata"] is not old["custom_components.strata"]
    assert (
        sys.modules["custom_components.strata.const"] is not old["custom_components.strata.const"]
    )
    assert hass.services.has_service(DOMAIN, "reload_code")


@pytest.mark.parametrize(
    ("target", "result"),
    [
        (ConfigEntries, "async_unload"),
        (importlib, "import_module"),
        (ConfigEntries, "async_setup"),
    ],
)
async def test_reload_code_reports_failures(hass, aioclient_mock, entry, target, result) -> None:
    mock_server(aioclient_mock)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    kwargs = {"return_value": False}
    if target is importlib:  # unload needs the old module; only the fresh import fails
        real = importlib.import_module

        def kwargs_wrapper(name, *a, **k):
            if name == "custom_components.strata" and name not in sys.modules:
                raise ImportError("boom")
            return real(name, *a, **k)

        kwargs = {"new": kwargs_wrapper}
    with patch.object(target, result, **kwargs), pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
    # the action survives a failed reload, so it can be called again once the code is fixed
    assert hass.services.has_service(DOMAIN, "reload_code")


def test_marketplace_restart_cleanup_matches_only_the_running_version(hass, monkeypatch):
    """Only Marketplace's restart repairs for this version of this integration are dropped."""
    from homeassistant.helpers import issue_registry as ir

    import custom_components.strata as integration

    monkeypatch.setattr(integration, "_CODE_VERSION", "1.2.3")
    kept = {
        ("marketplace", "restart_required_1_tags/1.2.4"),
        ("marketplace", "restart_required_2_tags/1.2.3"),
        ("marketplace", "critical_x"),
        ("strata", "restart_required_x"),
    }
    for domain, issue_id, issue_domain in (
        ("marketplace", "restart_required_1_tags/1.2.3", "strata"),
        ("marketplace", "restart_required_1_tags/v1.2.3", "strata"),
        ("marketplace", "restart_required_1_tags/1.2.4", "strata"),
        ("marketplace", "restart_required_2_tags/1.2.3", "ssh"),
        ("marketplace", "critical_x", "strata"),
        ("strata", "restart_required_x", "strata"),
    ):
        ir.async_create_issue(
            hass,
            domain,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="x",
            issue_domain=issue_domain,
        )
    hass.data[f"{DOMAIN}_hot_reload"] = {"requirements": integration._REQUIREMENTS}
    integration._clear_restart_repairs(hass)
    assert set(ir.async_get(hass).issues) == kept


def test_code_version_is_the_manifest_version():
    import json
    from pathlib import Path

    import custom_components.strata as integration

    manifest = Path(integration.__file__).parent / "manifest.json"
    assert json.loads(manifest.read_text())["version"] == integration._CODE_VERSION


@pytest.fixture
async def loaded_entry(hass, aioclient_mock, entry):
    mock_server(aioclient_mock)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


# reload_code: rollback, refusing overlaps, the restart guard (the behaviour of ha-hot-reload).


@pytest.fixture
def keep_code():
    """Put the original modules and config flow handler back after a test that swaps them."""
    saved = {n: m for n, m in sys.modules.items() if n.startswith(PKG)}
    flow = config_entries.HANDLERS.get(DOMAIN)
    yield
    for name in [n for n in sys.modules if n.startswith(PKG)]:
        del sys.modules[name]
    sys.modules.update(saved)
    setattr(sys.modules[PKG.rpartition(".")[0]], PKG.rpartition(".")[2], saved[PKG])
    config_entries.HANDLERS[DOMAIN] = flow


async def _call(hass) -> None:
    await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
    await hass.async_block_till_done()


def _events(hass) -> list[dict]:
    events: list[dict] = []
    hass.bus.async_listen("hot_reload", lambda e: events.append(e.data))
    return events


def _refuse_unload(hass, entry_id: str, when=lambda: True, failure=False):
    """Make async_unload return False (or raise `failure`) for one entry."""
    real = hass.config_entries.async_unload

    async def unload(eid, *args, **kwargs):
        if eid == entry_id and when():
            if isinstance(failure, Exception):
                raise failure
            return failure
        return await real(eid, *args, **kwargs)

    return patch.object(hass.config_entries, "async_unload", unload)


def _fail_setup_once(hass):
    """Make the first async_setup fail the way a new code's broken setup does."""
    real_setup = ConfigEntries.async_setup
    calls = []

    async def setup(self, entry_id, *args, **kwargs):
        calls.append(entry_id)
        if len(calls) == 1:
            self.async_get_entry(entry_id)._async_set_state(
                hass, ConfigEntryState.SETUP_ERROR, "boom"
            )
            return False
        return await real_setup(self, entry_id, *args, **kwargs)

    return patch.object(ConfigEntries, "async_setup", setup)


def _fail_import_after_flow(*_args) -> None:
    """A new code whose config_flow imports (and registers its handler) and then fails."""
    importlib.import_module(f"{PKG}.config_flow")
    raise ImportError("boom")


async def test_reload_code_fires_an_event_with_both_versions(hass, loaded_entry, keep_code):
    events = _events(hass)
    await _call(hass)
    version = sys.modules[PKG]._CODE_VERSION
    assert events == [
        {
            "domain": DOMAIN,
            "ok": True,
            "version": version,
            "previous_version": version,
            "error": None,
        }
    ]


async def test_an_import_error_puts_the_previous_code_back(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    old_flow = config_entries.HANDLERS[DOMAIN]
    events = _events(hass)
    with (
        patch.object(old, "_import_code", _fail_import_after_flow),
        pytest.raises(HomeAssistantError, match="previous code is running again"),
    ):
        await _call(hass)
    await hass.async_block_till_done()

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old
    assert config_entries.HANDLERS[DOMAIN] is old_flow  # the new flow class was swapped out again
    assert [(e["ok"], e["version"] == e["previous_version"]) for e in events] == [(False, True)]
    assert hass.services.has_service(DOMAIN, "reload_code")
    await _call(hass)  # not latched: the action works again


async def test_a_rollback_removes_a_handler_that_was_not_registered(hass, loaded_entry, keep_code):
    real_get = config_entries.HANDLERS.get
    with (  # the snapshot sees none, so the rollback removes the class the import registered
        patch.object(
            config_entries.HANDLERS,
            "get",
            lambda k, d=None: None if k == DOMAIN else real_get(k, d),
        ),
        patch.object(sys.modules[PKG], "_import_code", _fail_import_after_flow),
        pytest.raises(HomeAssistantError),
    ):
        await _call(hass)
    assert DOMAIN not in config_entries.HANDLERS


async def test_a_setup_error_puts_the_previous_code_back(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    with _fail_setup_once(hass), pytest.raises(HomeAssistantError, match="did not set up"):
        await _call(hass)

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old


def test_syntax_error_names_the_file_and_line(tmp_path):
    module = sys.modules[PKG]
    (tmp_path / "__init__.py").write_text("x = 1\n")
    with patch.object(module, "__file__", str(tmp_path / "__init__.py")):
        assert module._syntax_error() is None
        (tmp_path / "bad.py").write_text("x = 1\ndef (:\n")
        assert module._syntax_error().startswith("bad.py line 2: ")


async def test_a_syntax_error_unloads_nothing(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    events = _events(hass)
    with (
        patch.object(old, "_syntax_error", lambda: "x.py line 3: bad"),
        pytest.raises(HomeAssistantError, match=r"not reloaded: x.py line 3"),
    ):
        await _call(hass)
    await hass.async_block_till_done()

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old
    assert [e["ok"] for e in events] == [False]


async def test_overlapping_reloads_are_refused(hass, loaded_entry):
    hass.data[f"{DOMAIN}_reloading"] = True  # as while another call imports
    with pytest.raises(HomeAssistantError, match="already reloading"):
        await _call(hass)
    assert loaded_entry.state is ConfigEntryState.LOADED


async def test_a_refused_unload_sets_the_earlier_entries_up_again(hass, loaded_entry, keep_code):
    second = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    second.add_to_hass(hass)
    old = sys.modules[PKG]
    with (
        _refuse_unload(hass, second.entry_id),
        pytest.raises(HomeAssistantError, match="Second did not unload"),
    ):
        await _call(hass)

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old
    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)  # latched: the stuck entry may be partly torn down


async def test_a_refused_unload_names_entries_that_stay_down(hass, loaded_entry, keep_code):
    second = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    second.add_to_hass(hass)
    real_setup = hass.config_entries.async_setup

    async def setup(eid, *args, **kwargs):
        if eid == loaded_entry.entry_id:
            raise RuntimeError("boom")
        return await real_setup(eid, *args, **kwargs)

    with (
        _refuse_unload(hass, second.entry_id),
        patch.object(hass.config_entries, "async_setup", setup),
        pytest.raises(HomeAssistantError, match="did not set up again either"),
    ):
        await _call(hass)


async def test_entities_left_after_an_unload_block_the_swap(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    leftover = SimpleNamespace(config_entry=loaded_entry, entities={"sensor.x": object()})
    with (
        patch.object(old, "async_get_platforms", lambda *a: [leftover]),
        pytest.raises(HomeAssistantError, match="left entities behind"),
    ):
        await _call(hass)

    assert sys.modules[PKG] is old
    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)


@pytest.mark.parametrize("failure", [False, OperationNotAllowed("nope")])
async def test_a_refused_unload_in_the_rollback_keeps_the_new_code_and_guards(
    hass, loaded_entry, keep_code, failure
):
    old = sys.modules[PKG]
    swapped = []

    def fail(*_args) -> None:
        swapped.append(True)
        raise ImportError("boom")

    with (
        patch.object(old, "_import_code", fail),
        _refuse_unload(hass, loaded_entry.entry_id, lambda: bool(swapped), failure),
        pytest.raises(HomeAssistantError, match="did not unload, so the previous code was not"),
    ):
        await _call(hass)

    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)  # the guard replaced the candidate's handler


async def test_failed_platform_cleanup_in_the_rollback_keeps_the_new_code(
    hass, loaded_entry, keep_code
):
    old = sys.modules[PKG]
    leftover = SimpleNamespace(
        config_entry=loaded_entry, domain="sensor", entities={"sensor.x": object()}
    )

    real_unload = hass.config_entries.async_forward_entry_unload

    async def forward_unload(*args):
        if loaded_entry.state is ConfigEntryState.SETUP_ERROR:  # the rollback's own cleanup
            raise RuntimeError("cannot unload")
        return await real_unload(*args)

    def platforms(*_args):  # the new code's platform is up once its setup has failed
        return [leftover] if loaded_entry.state is ConfigEntryState.SETUP_ERROR else []

    with (
        _fail_setup_once(hass),
        patch.object(old, "async_get_platforms", platforms),
        patch.object(hass.config_entries, "async_forward_entry_unload", forward_unload),
        pytest.raises(HomeAssistantError, match="did not unload"),
    ):
        await _call(hass)

    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)


async def test_an_entry_removed_during_the_reload_is_skipped(hass, loaded_entry, keep_code):
    other = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    other.add_to_hass(hass)
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id, *args, **kwargs):
        if entry_id == loaded_entry.entry_id:  # first to be set up: the other goes away meanwhile
            await hass.config_entries.async_remove(other.entry_id)
        return await real_setup(entry_id, *args, **kwargs)

    with patch.object(hass.config_entries, "async_setup", setup):
        await _call(hass)

    assert hass.config_entries.async_get_entry(other.entry_id) is None
    assert loaded_entry.state is ConfigEntryState.LOADED


async def test_a_setup_that_raises_after_the_swap_puts_the_previous_code_back(
    hass, loaded_entry, keep_code
):
    old = sys.modules[PKG]
    real_setup = hass.config_entries.async_setup
    raised = []

    async def setup(entry_id, *args, **kwargs):
        if not raised:  # the new code's setup call
            raised.append(True)
            raise OperationNotAllowed("state changed")
        return await real_setup(entry_id, *args, **kwargs)

    with (
        patch.object(hass.config_entries, "async_setup", setup),
        pytest.raises(HomeAssistantError, match="previous code is running again"),
    ):
        await _call(hass)

    assert sys.modules[PKG] is old
    assert loaded_entry.state is ConfigEntryState.LOADED


# The Marketplace's "Restart required" repair.


def _repair(hass, version: str, issue_domain: str = DOMAIN) -> str:
    issue_id = f"restart_required_{issue_domain}/{version}"
    ir.async_create_issue(
        hass,
        "marketplace",
        issue_id,
        is_fixable=True,
        issue_domain=issue_domain,
        severity=ir.IssueSeverity.WARNING,
        translation_key="restart_required",
    )
    return issue_id


def _repairs(hass) -> set[str]:
    return {i for (d, i) in ir.async_get(hass).issues if d == "marketplace"}


async def test_an_update_with_no_python_change_clears_its_repair(hass, loaded_entry):
    other = _repair(hass, "9.9.9", issue_domain="someone_else")
    issue = _repair(hass, "9.9.9")
    await hass.async_block_till_done()
    assert _repairs(hass) == {other}  # another integration's repair is left alone
    assert issue not in _repairs(hass)


async def test_a_repair_for_changed_code_waits(hass, loaded_entry):
    with patch.object(sys.modules[PKG], "_RUNNING_CODE", "changed"):
        issue = _repair(hass, "9.9.9")
        await hass.async_block_till_done()
    assert issue in _repairs(hass)


async def test_a_repair_is_left_when_the_code_cannot_be_hashed(hass, loaded_entry):
    with patch.object(sys.modules[PKG], "_RUNNING_CODE", None):
        issue = _repair(hass, "9.9.9")
        await hass.async_block_till_done()
    assert issue in _repairs(hass)


def test_code_signature_is_none_when_a_file_cannot_be_read():
    with patch.object(Path, "read_bytes", side_effect=OSError):
        assert sys.modules[PKG]._code_signature() is None


async def test_one_listener_and_it_goes_with_the_last_entry(hass, loaded_entry):
    data = hass.data[f"{DOMAIN}_hot_reload"]
    assert "unsub" in data
    other = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    sys.modules[PKG]._unload_entry_done(hass, other)  # the loaded entry is still there
    assert "unsub" in data
    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    await hass.async_block_till_done()
    assert "unsub" not in data


async def test_a_second_entry_setup_keeps_the_one_listener(hass, loaded_entry):
    data = hass.data[f"{DOMAIN}_hot_reload"]
    unsub = data["unsub"]
    await sys.modules[PKG]._async_setup_entry_done(hass)
    assert data["unsub"] is unsub


async def test_a_failed_unload_keeps_listening(hass, loaded_entry):
    async def refuse(*_args):
        return False

    with patch.object(hass.config_entries, "async_unload_platforms", refuse):
        assert not await sys.modules[PKG].async_unload_entry(hass, loaded_entry)
    assert "unsub" in hass.data[f"{DOMAIN}_hot_reload"]


def _manifest(**changes):
    """Make the package's manifest.json read back with `changes`, as an update would leave it."""
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        text = real(self, *args, **kwargs)
        if self.name == "manifest.json" and self.parent.name == PKG.rpartition(".")[2]:
            return json.dumps(json.loads(text) | changes)
        return text

    return patch.object(Path, "read_text", read_text)


async def test_a_rollback_leaves_the_restart_repair(hass, loaded_entry, keep_code):
    MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id").add_to_hass(hass)
    with patch.object(sys.modules[PKG], "_RUNNING_CODE", "changed"):  # so it is not cleared at once
        waiting = _repair(hass, sys.modules[PKG]._CODE_VERSION)
        await hass.async_block_till_done()
    real_setup = ConfigEntries.async_setup

    async def setup(self, entry_id, *args, **kwargs):
        if entry_id == "second_entry_id":  # the second entry's setup fails on the new code
            self.async_get_entry(entry_id)._async_set_state(
                hass, ConfigEntryState.SETUP_ERROR, "boom"
            )
            return False
        return await real_setup(self, entry_id, *args, **kwargs)

    with (
        patch.object(ConfigEntries, "async_setup", setup),
        pytest.raises(HomeAssistantError),
    ):
        await _call(hass)
    assert waiting in _repairs(hass)


@pytest.mark.parametrize("text", ["{", "[]"])
def test_an_unreadable_manifest_gives_no_signature(text):
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        return text if self.name == "manifest.json" else real(self, *args, **kwargs)

    with patch.object(Path, "read_text", read_text):
        assert sys.modules[PKG]._code_signature() is None
        assert sys.modules[PKG]._requirements() is None


async def test_a_repair_raised_during_the_check_is_not_cleared(hass, loaded_entry):
    with patch.object(sys.modules[PKG], "_RUNNING_CODE", "changed"):
        first = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    late: list[str] = []
    real = hass.async_add_executor_job

    def job(func, *args):  # a future, as the real one returns
        return asyncio.ensure_future(run(func, *args))

    async def run(func, *args):
        result = await real(func, *args)
        late.append(_repair(hass, "9.9.9"))  # raised while the check ran
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await sys.modules[PKG]._async_clear_if_same_code(hass)

    assert _repairs(hass) == set(late)
    assert first not in _repairs(hass)


async def test_changed_requirements_leave_the_restart_repair(hass, loaded_entry):
    with patch.object(sys.modules[PKG], "_requirements", lambda: ["some-new-package==1.0"]):
        waiting = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    assert waiting in _repairs(hass)


async def test_a_reload_with_new_requirements_leaves_the_restart_repair(
    hass, loaded_entry, keep_code
):
    with _manifest(version="2.0.0", requirements=["some-new-package==1.0"]):
        with patch.object(sys.modules[PKG], "_RUNNING_CODE", "changed"):
            waiting = _repair(hass, "v2.0.0")
            await hass.async_block_till_done()
        await _call(hass)
        assert loaded_entry.state is ConfigEntryState.LOADED
        assert waiting in _repairs(hass)  # the new package is installed only by a restart
        # A later entry setup (a retrying one that finally loads) keeps it too.
        await sys.modules[PKG]._async_setup_entry_done(hass)
        assert waiting in _repairs(hass)


async def test_a_reload_sweeps_a_frontend_only_repair_raised_during_it(
    hass, loaded_entry, keep_code
):
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id, *args, **kwargs):
        _repair(hass, "1.0.1")  # raised while the new code is being set up
        return await real_setup(entry_id, *args, **kwargs)

    with patch.object(hass.config_entries, "async_setup", setup):
        await _call(hass)

    assert _repairs(hass) == set()


async def test_a_check_started_before_a_reload_does_not_clear_during_it(hass, loaded_entry):
    module = sys.modules[PKG]
    with patch.object(module, "_RUNNING_CODE", "changed"):
        waiting = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    real = hass.async_add_executor_job

    def job(func, *args):  # a future, as the real one returns
        return asyncio.ensure_future(run(func, *args))

    async def run(func, *args):
        result = await real(func, *args)
        hass.data[f"{DOMAIN}_reloading"] = True  # a reload begins while the check runs
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await module._async_clear_if_same_code(hass)
    hass.data.pop(f"{DOMAIN}_reloading", None)

    assert waiting in _repairs(hass)
    assert hass.data[f"{DOMAIN}_hot_reload"].pop("recheck")


async def test_a_repair_raised_during_the_reload_is_checked_again(hass, loaded_entry):
    hass.data[f"{DOMAIN}_reloading"] = True  # as while a reload runs
    waiting = _repair(hass, "1.0.1")
    await hass.async_block_till_done()
    assert waiting in _repairs(hass)  # left to the reload's own check
    hass.data.pop(f"{DOMAIN}_reloading")


async def test_a_repair_raised_during_the_final_check_is_checked_again(
    hass, loaded_entry, keep_code
):
    real = hass.async_add_executor_job
    late: list[str] = []

    def job(func, *args):  # a future, as the real one returns
        return asyncio.ensure_future(run(func, *args))

    async def run(func, *args):
        result = await real(func, *args)
        if getattr(func, "__name__", "") == "read" and not late:
            late.append(_repair(hass, "1.0.1"))  # during the reload's own check
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await _call(hass)

    assert _repairs(hass) == set()


async def test_a_reload_with_no_entries_to_set_up_still_succeeds(hass, loaded_entry, keep_code):
    await hass.config_entries.async_set_disabled_by(
        loaded_entry.entry_id, config_entries.ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    await _call(hass)
    assert loaded_entry.state is ConfigEntryState.NOT_LOADED


async def test_a_reload_replaces_the_integration_record(hass, loaded_entry, keep_code):
    from homeassistant.loader import DATA_INTEGRATIONS

    old = hass.data[DATA_INTEGRATIONS][DOMAIN]
    await _call(hass)
    new = hass.data[DATA_INTEGRATIONS][DOMAIN]
    assert new is not old  # a new platform file is listed only by a fresh record


async def test_a_rollback_restores_the_integration_record(hass, loaded_entry, keep_code):
    from homeassistant.loader import DATA_INTEGRATIONS

    old = hass.data[DATA_INTEGRATIONS][DOMAIN]
    with (
        patch.object(sys.modules[PKG], "_import_code", _fail_import_after_flow),
        pytest.raises(HomeAssistantError),
    ):
        await _call(hass)
    assert hass.data[DATA_INTEGRATIONS][DOMAIN] is old


async def test_a_domain_missing_from_the_rescan_keeps_the_old_code(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    with (
        patch("custom_components.strata.async_get_custom_components", return_value={}),
        pytest.raises(HomeAssistantError, match="does not accept"),
    ):
        await _call(hass)
    assert sys.modules[PKG] is old
    assert loaded_entry.state is ConfigEntryState.LOADED
