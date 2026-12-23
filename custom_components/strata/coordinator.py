"""Data update coordinator for Strata."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .client import StrataAuthError, StrataClient, StrataConnectionError, StrataError
from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

type StrataConfigEntry = ConfigEntry[StrataCoordinator]

CHAT_STATES = ("idle", "reading", "generating", "loading", "asleep", "unloaded")
IMAGE_STATES = (
    "generating_image",
    "generating_video",
    "image_model_loaded",
    "video_model_loaded",
)
ENGINE_STATES = CHAT_STATES + IMAGE_STATES
MAX_GPUS = 64  # more is a malformed payload


@dataclass(slots=True, frozen=True)
class GpuData:
    """One card from /metrics hardware.gpus (Basalt/Lapilli). None when unknown."""

    index: int
    power: float | None = None
    utilization: float | None = None
    temperature: float | None = None
    memory_used: float | None = None
    memory_total: float | None = None


@dataclass(slots=True)
class StrataData:
    """Snapshot of the server state. All fields are None when unknown."""

    reachable: bool = False
    loaded: bool | None = None
    busy: bool | None = None
    model: str | None = None
    context_size: int | None = None
    kv_type: str | None = None
    engine_version: str | None = None
    started: datetime | None = None
    prompt_tokens: int | None = None
    queued: int | None = None
    requests_total: int | None = None
    generation_speed: float | None = None
    prompt_speed: float | None = None
    cache_hit_ratio: float | None = None
    draft_acceptance: float | None = None
    gpu_temperature: float | None = None
    gpu_utilization: float | None = None
    gpu_memory_used: float | None = None
    engine_state: str | None = None
    cpu_usage: float | None = None
    ram_used: float | None = None
    ram_total: float | None = None
    gpus: tuple[GpuData, ...] = field(default_factory=tuple)

    def gpu(self, index: int) -> GpuData | None:
        """Return the card with this index, if the server reported it."""
        return next((g for g in self.gpus if g.index == index), None)


def _dig(data: Any, *keys: str) -> Any:
    """Safely walk nested dicts."""
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


MAX_STATE_LENGTH = 255  # Home Assistant rejects longer states
MAX_NUMBER = 1e15  # far beyond any real count, speed or MiB figure


def _num(value: Any) -> int | float | None:
    """Return a finite number (not a bool), else None. Safe for huge integers."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        if not math.isfinite(value) or abs(value) > MAX_NUMBER:
            return None
    except OverflowError:
        return None
    return value


def _count(value: Any) -> int | float | None:
    """Return a finite, non-negative number, else None."""
    number = _num(value)
    if number is None or number < 0:
        return None
    return number


def _text(value: Any) -> str | None:
    """Return a non-empty string, else None."""
    return value if isinstance(value, str) and 0 < len(value) <= MAX_STATE_LENGTH else None


def _timestamp(value: Any) -> datetime | None:
    """Convert a POSIX timestamp, tolerating out-of-range values."""
    number = _num(value)
    if number is None:
        return None
    try:
        return datetime.fromtimestamp(number, tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _ratio(part: Any, whole: Any) -> float | None:
    """Return part/whole as a percentage (never above 100), or None."""
    part, whole = _count(part), _count(whole)
    if part is None or whole is None or whole <= 0 or part > whole:
        return None
    result = 100 * part / whole  # both are bounded, so this cannot raise
    return round(result, 1) if math.isfinite(result) else None


def _total(values: Any) -> int | float | None:
    """Sum the valid counts, or None when there is none."""
    counts = [n for n in map(_count, values) if n is not None]
    return sum(counts) if counts else None


def _percent(value: Any) -> int | float | None:
    """Return a count that is a valid percentage, else None."""
    number = _count(value)
    return number if number is not None and number <= 100 else None


def _parse_gpus(metrics: Any) -> tuple[GpuData, ...]:
    """Read the per-card list, skipping malformed and duplicate entries."""
    cards = _dig(metrics, "hardware", "gpus")
    if not isinstance(cards, list):
        return ()
    gpus: dict[int, GpuData] = {}
    for card in cards[:MAX_GPUS]:
        index = _dig(card, "index")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < MAX_GPUS:
            continue
        gpus.setdefault(
            index,
            GpuData(
                index=index,
                power=_count(card.get("power")),
                utilization=_percent(card.get("util")),
                temperature=_num(card.get("temp")),
                memory_used=_count(card.get("mem_used")),
                memory_total=_count(card.get("mem_total")),
            ),
        )
    return tuple(gpus.values())


def _apply_images(data: StrataData, images: Any) -> None:
    """Add what Lapilli's image server does: it takes the cards from the chat model."""
    data.queued = _total((data.queued, _dig(images, "queued")))
    job = _dig(images, "job")
    job = job if isinstance(job, dict) else None
    if job:
        data.busy = True
    if data.engine_state in ("reading", "generating", "loading"):
        return  # the chat model still has the cards; an image job can only be waiting
    if job and job.get("state") != "generating":
        data.engine_state = "loading"
    elif job:
        data.engine_state = "generating_video" if job.get("kind") == "video" else "generating_image"
        data.loaded = True
        data.model = _text(job.get("model"))
    elif (kind := _dig(images, "loaded")) in ("image", "video"):
        data.engine_state = f"{kind}_model_loaded"  # the server does not say which model
        data.loaded = True


def parse_data(status: dict[str, Any], slots: Any, metrics: Any) -> StrataData:
    """Build a StrataData from the raw endpoint payloads.

    Every field is validated on its own: anything malformed becomes None (unknown)
    and never an idle/unloaded state or an exception that would blank the other fields.
    """
    slot_list = [s for s in slots if isinstance(s, dict)] if isinstance(slots, list) else []
    in_flight = _count(_dig(status, "activity", "in_flight"))
    busy: bool | None
    slots_known = (
        isinstance(slots, list)
        and bool(slots)
        and all(isinstance(s, dict) and isinstance(s.get("is_processing"), bool) for s in slots)
    )
    if any(s.get("is_processing") is True for s in slot_list) or (in_flight or 0) > 0:
        busy = True
    elif slots_known or in_flight is not None:
        busy = False
    else:
        busy = None  # no explicit activity evidence: unknown, not idle

    timings = _dig(status, "last_timings")
    cache_n = _count(_dig(timings, "cache_n"))
    prompt_n = _count(_dig(timings, "prompt_n"))
    whole = None if cache_n is None or prompt_n is None else float(cache_n) + float(prompt_n)

    loaded = status.get("loaded")
    loaded = loaded if isinstance(loaded, bool) else None

    data = StrataData(
        reachable=True,
        loaded=loaded,
        busy=busy,
        model=_text(status.get("model")) if loaded else None,
        context_size=_count(_dig(status, "context", "native")),
        kv_type=_text(_dig(metrics, "engine", "kv")),
        engine_version=_text(status.get("engine")) or _text(_dig(metrics, "engine", "version")),
        started=_timestamp(_dig(status, "started")),
        prompt_tokens=_total(s.get("n_prompt_tokens") for s in slot_list),
        queued=_count(_dig(metrics, "live", "queued")),
        requests_total=_count(_dig(status, "activity", "requests")),
        generation_speed=_count(_dig(timings, "predicted_per_second")),
        prompt_speed=_count(_dig(timings, "prompt_per_second")),
        cache_hit_ratio=_ratio(cache_n, whole),
        draft_acceptance=_ratio(_dig(timings, "draft_n_accepted"), _dig(timings, "draft_n")),
        gpu_temperature=_num(_dig(status, "machine", "gpu", "temp_c")),
        gpu_utilization=_count(_dig(status, "machine", "gpu", "util_pct")),
        gpu_memory_used=_count(_dig(status, "machine", "gpu", "used_mib")),
        engine_state=state if (state := _dig(metrics, "live", "state")) in CHAT_STATES else None,
        cpu_usage=_percent(_dig(metrics, "hardware", "cpu")),
        ram_used=_count(_dig(metrics, "hardware", "ram_used")),
        ram_total=_count(_dig(metrics, "hardware", "ram_total")),
        gpus=_parse_gpus(metrics),
    )
    _apply_images(data, _dig(metrics, "images"))
    return data


class StrataCoordinator(DataUpdateCoordinator[StrataData]):
    """Poll the Strata status endpoints together."""

    config_entry: StrataConfigEntry

    def __init__(self, hass: HomeAssistant, entry: StrataConfigEntry, client: StrataClient) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=min(
                    max(
                        entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                        MIN_SCAN_INTERVAL,
                    ),
                    MAX_SCAN_INTERVAL,
                )
            ),
        )
        self.client = client
        self._was_reachable: bool | None = None

    async def _optional(self, call: Any) -> Any:
        """Fetch a secondary endpoint, tolerating failure."""
        try:
            return await call()
        except StrataError:
            return None

    async def _async_update_data(self) -> StrataData:
        """Fetch data. An offline server is a normal state, not an error."""
        try:
            status = await self.client.status()
        except StrataAuthError as err:
            raise ConfigEntryAuthFailed("Strata API key rejected") from err
        except StrataConnectionError:
            self._note_reachable(False)
            return StrataData(reachable=False)
        if not isinstance(status, dict):
            self._note_reachable(False)
            return StrataData(reachable=False)

        slots = await self._optional(self.client.slots)
        metrics = await self._optional(self.client.metrics)
        try:
            data = parse_data(status, slots, metrics)
        except (TypeError, ValueError, ArithmeticError):  # defence in depth; fields are validated
            _LOGGER.debug("Unparseable Strata status payload", exc_info=True)
            self._note_reachable(False)
            return StrataData(reachable=False)
        self._note_reachable(True)
        return data

    def _note_reachable(self, reachable: bool) -> None:
        """Log reachability changes once instead of every poll."""
        if reachable != self._was_reachable and (self._was_reachable is not None or not reachable):
            if reachable:
                _LOGGER.info("Strata server is reachable again")
            else:
                _LOGGER.info("Strata server is not reachable")
        self._was_reachable = reachable
