"""Data acquisition: timer-driven, GATT-polling coordinator for ASF02 feeders.

Built on core's ``ActiveBluetoothDataUpdateCoordinator``: the feeder's
advertisements carry no payload and are treated only as a liveness signal —
they mark the device available, and mark it unavailable when ads stop.

The poll itself is driven by a wall-clock timer (``poll_interval_seconds``),
not by the arrival of an advertisement: this device is always in range, and
gating the poll on advertisement arrival starves the sensors whenever the
advertisements go sparse (observed: HA received the feeder's ads only a
handful of times over five hours, so ad-gated polls fired once or twice an
hour). The timer schedules a poll using the last known device; an
advertisement, when it does arrive, simply accelerates the next due poll.
Each poll is one transient GATT session: connect → unlock → time sync →
info/status/schedule → disconnect.

All GATT sessions (polls and service calls) are serialized through
``session_lock``; the feeder is single-connection and re-locks on every
reconnect, so every session re-unlocks.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import zlib
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

from bleak import BleakError
from homeassistant.components.bluetooth import BluetoothScanningMode
from homeassistant.components.bluetooth.active_update_coordinator import (
    ActiveBluetoothDataUpdateCoordinator,
)
from homeassistant.components.bluetooth.models import BluetoothServiceInfoBleak
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import storage as store_helper
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from asf02 import (
    ASF02Client,
    ASF02Error,
    ASF02LockedError,
)
from asf02.protocol import PlanEntry, decode_plan_slot

from .const import (
    BATTERY_LOW_THRESHOLD,
    DEFAULT_POLL_MINUTES,
    EVENT_FEED,
    FEED_SECONDS_PER_PORTION,
    FEED_WAIT_MARGIN,
    FEED_WAIT_POLL_INTERVAL,
    FEED_WAIT_TIMEOUT,
    OPTION_POLL_MINUTES,
    SCHEDULE_PORTION_MAX,
    SCHEDULE_PORTION_MIN,
    SCHEDULE_SLOTS,
    SCHEDULE_STORE_VERSION,
)
from .managed_client import ManagedClientError, make_client_factory

_LOGGER = logging.getLogger(__name__)


class TimeDraft(Protocol):
    """A slot's time-draft entity: expose its in-memory value and accept a
    synced value (pushed by the coordinator when the model changes)."""

    def draft_value(self) -> datetime.time: ...
    def sync_draft(self, value: datetime.time) -> None: ...


class PortionDraft(Protocol):
    """A slot's portion-draft entity: expose its in-memory value and accept a
    synced value (pushed by the coordinator when the model changes)."""

    def draft_value(self) -> int: ...
    def sync_draft(self, value: int) -> None: ...


# Default poll interval: 15 minutes (see const.OPTION_POLL_MINUTES /
# coordinator.poll_interval_seconds; options-adjustable 1 min – 1 h). A
# session is ~10 s of GATT, so per feeder that is well under 10% slot
# duty-cycle.
# Stagger each feeder's first poll so several feeders don't all connect at
# once (protects 3-slot ESPHome proxies). crc32 instead of hash(): str
# hashing is salted per process and would re-shuffle the stagger on every
# HA restart.
POLL_STAGGER_MAX_SECONDS = 300.0


@dataclass(frozen=True)
class FeederSnapshot:
    """One full read of the feeder."""

    firmware: str
    hw_version: str
    model: str
    serial: str
    state: int
    feed_count: int
    feed_count_mirror: int
    battery_raw: int
    uptime_raw: int
    schedule: tuple[PlanEntry, ...]
    device_time: datetime.datetime | None
    fetched_at: datetime.datetime
    source: str | None = None
    battery_low: bool = False


class ASF02Coordinator(ActiveBluetoothDataUpdateCoordinator[FeederSnapshot]):
    """Poll the feeder with transient GATT sessions on an interval timer.

    Advertisements mark availability and can accelerate a poll, but the poll
    cadence is set by the wall-clock timer, not by ad arrival.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        *,
        address: str,
        token: str,
        title: str,
        config_entry: Any,
    ) -> None:
        super().__init__(
            hass,
            logger,
            address=address,
            mode=BluetoothScanningMode.ACTIVE,
            connectable=True,
            needs_poll_method=self._needs_poll,
            poll_method=self._do_poll,
        )
        self.config_entry = config_entry
        self.token = token
        self.title = title
        self._session_lock = asyncio.Lock()
        self._last_feed_count: int | None = None
        self._last_feed_at: datetime.datetime | None = None
        self._first_poll_at: float | None = None
        self._shutdown_requested = False
        # Number of feeds in flight (or queued behind the session lock) — a
        # counter, not a bool, so overlapping async_feed calls can't clear it
        # early: the first feed's finally runs while the second is still
        # pending, which would let the poll guard / refresh check misfire.
        self._feed_in_progress = 0
        self._last_ad_log_at: float | None = None
        # Local schedule model (Option A): schedule reads only answer over a
        # link with the data-length extension, so HA keeps this copy as the
        # source of truth for the Schedule sensor and for writes. It is positional
        # — a fixed 10-slot list (index 0 = slot 1), one {hour, minute,
        # portion, enabled} dict per slot — so a slot's value can be looked
        # up by position. See async_save_schedule / async_setup_schedule.
        self._local_schedule: list[dict[str, Any]] = [
            self._empty_slot() for _ in range(SCHEDULE_SLOTS)
        ]
        self._schedule_source: str | None = None
        self._schedule_store: store_helper.Store | None = None
        # Draft entities: each slot's time/portion entity registers itself
        # here (via the time/number platforms) so the Save button can read a
        # slot's draft from the entity object (in memory) rather than the
        # state machine, where a transiently unavailable state would silently
        # default the slot to disabled on save.
        self._slot_draft_time: dict[int, TimeDraft] = {}
        self._slot_draft_portion: dict[int, PortionDraft] = {}

    @property
    def last_feed_at(self) -> datetime.datetime | None:
        """When the feed counter last increased (drives fed_recently)."""
        return self._last_feed_at

    @property
    def session_lock(self) -> asyncio.Lock:
        return self._session_lock

    @property
    def tz_offset_seconds(self) -> int:
        """HA's configured UTC offset in seconds, DST included.

        Matches the vendor app, which sends (rawOffset + dstSavings)/1000.
        """
        zone = dt_util.get_time_zone(self.hass.config.time_zone)
        offset = dt_util.now(zone).utcoffset()
        return int(offset.total_seconds()) if offset else 0

    @property
    def poll_interval_seconds(self) -> float:
        """Poll cadence from the options flow (1 min – 1 h, default 15 min).

        Read live on every ad event so an options change takes effect at the
        next poll without a reload.
        """
        minutes = self.config_entry.options.get(OPTION_POLL_MINUTES, DEFAULT_POLL_MINUTES)
        return float(minutes) * 60.0

    # ------------------------------------------------------------------
    # Ad handling (availability only — the timer drives the poll)
    # ------------------------------------------------------------------
    @callback
    def _needs_poll(
        self,
        service_info: BluetoothServiceInfoBleak,
        seconds_since_last_poll: float | None,
    ) -> bool:
        """Ad events never schedule a poll — the timer is the sole trigger.

        Returning False stops the base class from firing the debounced poll
        on an advertisement. The ad's only jobs here are marking the device
        available and storing its BLEDevice (handled by the base before this
        is called), which the timer then uses to connect. A throttled
        diagnostic confirms ads are still reaching the coordinator.
        """
        now = self.hass.loop.time()
        if self._last_ad_log_at is None or now - self._last_ad_log_at >= 30.0:
            self._last_ad_log_at = now
            _LOGGER.debug(
                "%s: ad received (source=%s); availability only, poll is timer-driven",
                self.address,
                getattr(service_info, "source", None),
            )
        return False

    async def _do_poll(self, service_info: BluetoothServiceInfoBleak) -> FeederSnapshot:
        source = getattr(service_info, "source", None)
        _LOGGER.debug("%s: poll attempt starting (source=%s)", self.address, source)
        async with self._session_lock:
            try:
                snapshot = await self._session_read(service_info)
                _LOGGER.debug("%s: poll succeeded (source=%s)", self.address, source)
                return snapshot
            except ManagedClientError as err:
                raise UpdateFailed(f"no connectable Bluetooth path via {source}: {err}") from err
            except ASF02LockedError as err:
                # Token problem (e.g. device rebound via the vendor app).
                # The base poll path swallows ConfigEntryError, so this
                # surfaces as a persistent UpdateFailed with the remediation
                # in the message; re-configuring the entry (generated-token
                # path) re-pairs the feeder.
                raise UpdateFailed(
                    f"feeder rejected the stored token via {source} ({err}); "
                    "re-configure the entry — the 'generate a new token' path re-pairs it"
                ) from err
            except (TimeoutError, BleakError, ASF02Error) as err:
                _LOGGER.debug("%s: poll session error (source=%s): %s", self.address, source, err)
                raise UpdateFailed(f"feeder session failed via {source}: {err}") from err

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    def _session_client(self) -> ASF02Client:
        return ASF02Client(
            self.address,
            self.token,
            client_factory=make_client_factory(self.hass, self.address, self.title),
        )

    def _device_time(self, unlock_result: Any) -> datetime.datetime | None:
        """Device clock from the unlock response (epoch seconds).

        Converted with ``dt_util.as_local`` so it follows HA's configured
        timezone, matching the rest of the coordinator (``fetched_at``,
        ``last_feed_at``). The old ``.astimezone()`` used the host's local
        timezone, which diverges from HA's whenever the two differ.
        """
        if not isinstance(unlock_result, dict):
            return None
        value = unlock_result.get("t")
        if not isinstance(value, (int, float)):
            return None
        return dt_util.as_local(datetime.datetime.fromtimestamp(int(value), tz=datetime.UTC))

    async def _session_read(self, service_info: BluetoothServiceInfoBleak) -> FeederSnapshot:
        """One full poll: unlock → time sync → info/status/schedule."""
        async with self._session_client() as client:
            unlock_result = await client.unlock()
            await client.sync_time(self.tz_offset_seconds)
            info = await client.info()
            status = await client.status()
            schedule = await client.get_schedule()
            if schedule:
                # A non-empty read is authoritative device truth; refresh the
                # local model (positional) and sync the slot drafts. A
                # silent/empty read (no answer, e.g. a link without the
                # data-length extension) leaves the model (and drafts) alone.
                new_model = self._positional_model(schedule)
                if new_model != self._local_schedule:
                    self._local_schedule = new_model
                    self._schedule_source = "device_read"
                    self._sync_slot_drafts()

        battery_raw = int(status.get("b", 0))
        snapshot = FeederSnapshot(
            firmware=str(info.get("f", "")),
            hw_version=str(info.get("h", "")),
            model=str(info.get("m", "")),
            serial=str(info.get("s", "")),
            state=int(status.get("s", 0)),
            feed_count=int(status.get("n", 0)),
            feed_count_mirror=int(status.get("t", 0)),
            battery_raw=battery_raw,
            uptime_raw=int(status.get("u", 0)),
            schedule=tuple(schedule) if schedule is not None else tuple(self._local_schedule),
            device_time=self._device_time(unlock_result),
            fetched_at=dt_util.now(dt_util.get_time_zone(self.hass.config.time_zone)),
            source=getattr(service_info, "source", None),
            battery_low=battery_raw <= BATTERY_LOW_THRESHOLD,
        )
        self._maybe_fire_feed_event(snapshot)
        return snapshot

    def _maybe_fire_feed_event(self, snapshot: FeederSnapshot) -> None:
        prev = self._last_feed_count
        self._last_feed_count = snapshot.feed_count
        if prev is not None and snapshot.feed_count > prev:
            self._last_feed_at = snapshot.fetched_at
            self._fire_feed_event(snapshot.feed_count, snapshot.fetched_at)

    def _fire_feed_event(self, new_count: int, detected_at: datetime.datetime) -> None:
        self.hass.bus.async_fire(
            EVENT_FEED,
            {
                "address": self.address,
                "new_count": new_count,
                "detected_at": detected_at.isoformat(),
            },
        )

    # ------------------------------------------------------------------
    # Service sessions
    # ------------------------------------------------------------------
    async def async_feed(self, portions: int, *, wait: bool = False) -> dict:
        """Dispense portions; ``wait`` blocks until the dispense completes."""
        if not isinstance(portions, int) or not 1 <= portions <= 99:
            raise ValueError("portions must be an integer 1..99")
        self._feed_in_progress += 1
        try:
            async with self._session_lock, self._session_client() as client:
                await client.unlock()
                ack = await client.feed(portions)
                status = await client.status()
                if wait:
                    status = await self._await_completion(client, portions, status)
        finally:
            self._feed_in_progress -= 1
        feed_count = int(status.get("n", 0))
        self._maybe_fire_feed_event_from_count(feed_count)
        return {"fed": bool(ack), "portions": portions, "feed_count": feed_count}

    def _maybe_fire_feed_event_from_count(self, feed_count: int) -> None:
        prev = self._last_feed_count
        self._last_feed_count = feed_count
        if prev is not None and feed_count > prev:
            self._last_feed_at = dt_util.now(dt_util.get_time_zone(self.hass.config.time_zone))
            self._fire_feed_event(feed_count, self._last_feed_at)

    async def _await_completion(self, client: ASF02Client, portions: int, status: dict) -> dict:
        """Poll status() until s==0 (mid-feed polling, verified reliable).

        Fallback if the link drops mid-feed (observed once pre-2026-09-18,
        never in the dedicated probes): wait out the remaining estimate,
        reconnect, re-read once.
        """
        deadline = self.hass.loop.time() + FEED_WAIT_TIMEOUT
        while int(status.get("s", 0)) == 1:
            remaining = deadline - self.hass.loop.time()
            if remaining <= 0:
                raise UpdateFailed("timed out waiting for feed to finish")
            try:
                await asyncio.sleep(min(FEED_WAIT_POLL_INTERVAL, remaining))
                status = await client.status()
            except TimeoutError, BleakError, ASF02Error:
                estimated = max(0.0, portions * FEED_SECONDS_PER_PORTION - FEED_WAIT_POLL_INTERVAL)
                await asyncio.sleep(min(remaining, estimated + FEED_WAIT_MARGIN))
                async with self._session_client() as retry_client:
                    await retry_client.unlock()
                    status = await retry_client.status()
                break
        return status

    async def async_stop(self) -> dict:
        async with self._session_lock, self._session_client() as client:
            await client.unlock()
            result = await client.stop()
        return {"ok": bool(result)}

    async def async_set_schedule(self, entries: list[tuple[int, int, int, bool]]) -> list:
        """Replace the schedule (partial list; the client pads to 10 slots).

        Updates the local model from the device's confirmed array so the slot
        entities reflect the new schedule now, not on the next poll.
        """
        async with self._session_lock, self._session_client() as client:
            await client.unlock()
            confirmation = list(await client.set_schedule(entries))
        await self._apply_schedule_confirmation(confirmation)
        return confirmation

    async def async_clear_schedule(self) -> list:
        async with self._session_lock, self._session_client() as client:
            await client.unlock()
            confirmation = list(await client.set_schedule([], clear=True))
        self._local_schedule = []
        self._schedule_source = "last_write"
        await self._persist_schedule()
        self.async_update_listeners()
        return confirmation

    # ------------------------------------------------------------------
    # Local schedule model (Option A)
    # ------------------------------------------------------------------
    @property
    def local_schedule(self) -> list[dict[str, Any]]:
        """The firing slots as a front-packed list of slot dicts.

        Each entry is ``{"hour", "minute", "portion", "enabled"}``. Derived
        from the positional model: only the slots that actually fire (enabled
        with a positive portion) are included, in slot order. Schedule reads
        only answer over a link with the data-length extension, so this model
        is the source of truth for schedule writes; it is refreshed from the
        device's write-confirmation array after each save and from any
        non-empty schedule read.
        """
        return [e for e in self._local_schedule if e["enabled"] and e["portion"] > 0]

    @property
    def schedule_source(self) -> str | None:
        """Where local_schedule last came from: device_read / last_write / local."""
        return self._schedule_source

    def register_slot_time_draft(self, slot: int, time_entity: TimeDraft) -> None:
        """Register a slot's time-draft entity (called by the time platform)."""
        self._slot_draft_time[slot] = time_entity

    def register_slot_portion_draft(self, slot: int, portion_entity: PortionDraft) -> None:
        """Register a slot's portion-draft entity (called by the number platform)."""
        self._slot_draft_portion[slot] = portion_entity

    def deregister_slot_time_draft(self, slot: int) -> None:
        """Remove a slot's time-draft entity (called on entity removal)."""
        self._slot_draft_time.pop(slot, None)

    def deregister_slot_portion_draft(self, slot: int) -> None:
        """Remove a slot's portion-draft entity (called on entity removal)."""
        self._slot_draft_portion.pop(slot, None)

    def draft_slot(self, slot: int) -> tuple[int, int, int] | None:
        """(hour, minute, portion) for a slot's draft, or None if the slot's
        draft entities are not present.

        Reads the slot's draft entities from the entity objects (in memory),
        not the state machine, so a transiently unavailable state can't
        silently zero a slot on save. Returns None when the drafts were never
        registered (platform setup incomplete) or were deregistered (the user
        removed the entities); a save then writes an empty slot rather than an
        arbitrary default.
        """
        time_entity = self._slot_draft_time.get(slot)
        portion_entity = self._slot_draft_portion.get(slot)
        if time_entity is None or portion_entity is None:
            return None
        value = time_entity.draft_value()
        portion = int(portion_entity.draft_value())
        return value.hour, value.minute, portion

    def _sync_slot_drafts(self) -> None:
        """Push the positional model into the slot draft entities.

        Keeps the drafts in sync when the model changes outside a save (a
        service write or a device read), so a later Save — which reads the
        drafts — doesn't revert the change. Only registered drafts are
        updated; a missing draft is left for the draft_slot fallback.
        """
        for i, entry in enumerate(self._local_schedule):
            slot = i + 1
            time_entity = self._slot_draft_time.get(slot)
            if time_entity is not None:
                time_entity.sync_draft(datetime.time(entry["hour"], entry["minute"]))
            portion_entity = self._slot_draft_portion.get(slot)
            if portion_entity is not None:
                portion_entity.sync_draft(entry["portion"])

    def _schedule_store_key(self) -> str:
        return f"asf02_{self.address.lower().replace(':', '')}"

    async def async_setup_schedule(self) -> None:
        """Load the persisted local schedule model (call before platform setup)."""
        self._schedule_store = store_helper.Store(
            self.hass, SCHEDULE_STORE_VERSION, self._schedule_store_key()
        )
        try:
            data = await self._schedule_store.async_load()
        except Exception:  # noqa: BLE001 - a corrupt store means: start fresh
            _LOGGER.debug(
                "%s: schedule store unreadable; starting with an empty model",
                self.address,
            )
            return
        if not isinstance(data, dict):
            return
        # The model is a positional 10-slot list; reject anything else (e.g.,
        # the pre-positional front-packed store) and keep the empty model.
        schedule = data.get("schedule")
        if isinstance(schedule, list) and self._is_positional_model(schedule):
            self._local_schedule = schedule
        source = data.get("source")
        if source in ("device_read", "last_write", "local"):
            self._schedule_source = source

    async def _persist_schedule(self) -> None:
        """Persist the local schedule model to the per-entry store."""
        if self._schedule_store is None:
            return
        await self._schedule_store.async_save(
            {"schedule": self._local_schedule, "source": self._schedule_source}
        )

    @staticmethod
    def _empty_slot() -> dict[str, Any]:
        """A canonical empty/disabled slot (08:00, 0 portions, disabled)."""
        return {"hour": 8, "minute": 0, "portion": 0, "enabled": False}

    @staticmethod
    def _plan_entry_dict(entry: PlanEntry) -> dict[str, Any]:
        """Normalize a PlanEntry (from get_schedule) into a model entry."""
        return {
            "hour": entry.hour,
            "minute": entry.minute,
            "portion": entry.portion,
            "enabled": entry.enabled,
        }

    @staticmethod
    def _decode_one_slot(raw: Any) -> PlanEntry | None:
        """Decode one positional slot into a PlanEntry.

        A PlanEntry (from a device read) passes through; a hex string (from a
        write confirmation) is decoded; anything else (None, a clear marker)
        is empty.
        """
        if isinstance(raw, PlanEntry):
            return raw
        if isinstance(raw, str):
            return decode_plan_slot(raw)
        return None

    def _positional_model(self, slots: list) -> list[dict[str, Any]]:
        """Build the positional 10-slot model from a positional slot list.

        ``slots`` has one entry per slot (index 0 = slot 1): a PlanEntry (from
        a device read) or a hex string (from a write confirmation). Each slot
        keeps its actual values; a missing/None slot becomes the canonical
        empty slot. The result always has exactly SCHEDULE_SLOTS entries, so
        a slot's value can be looked up by position.
        """
        model: list[dict[str, Any]] = []
        for i in range(SCHEDULE_SLOTS):
            raw = slots[i] if i < len(slots) else None
            entry = self._decode_one_slot(raw)
            if entry is None:
                model.append(self._empty_slot())
            else:
                model.append(self._plan_entry_dict(entry))
        return model

    @staticmethod
    def _is_positional_model(schedule: Any) -> bool:
        """True if ``schedule`` is a valid positional 10-slot model.

        Used to reject the pre-positional (front-packed) stores on load.
        """
        return (
            isinstance(schedule, list)
            and len(schedule) == SCHEDULE_SLOTS
            and all(
                isinstance(e, dict)
                and isinstance(e.get("hour"), int)
                and isinstance(e.get("minute"), int)
                and isinstance(e.get("portion"), int)
                and isinstance(e.get("enabled"), bool)
                for e in schedule
            )
        )

    async def _apply_schedule_confirmation(self, confirmation: list) -> None:
        """Refresh the local model from a device-confirmed slot array.

        Shared by async_set_schedule and async_save_schedule: decode the
        confirmed array into the local model, mark it last_write, persist it,
        and refresh the entities that read it (the Schedule sensor) so the new
        schedule shows up now instead of on the next poll.
        """
        self._local_schedule = self._positional_model(confirmation)
        self._schedule_source = "last_write"
        await self._persist_schedule()
        # The model changed outside a poll: refresh the entities that read
        # it (the Schedule sensor) so the new schedule shows up now, and sync
        # the slot drafts so a later Save doesn't revert the change.
        self.async_update_listeners()
        self._sync_slot_drafts()

    async def async_save_schedule(self, entries: list[tuple[int, int, int, bool]]) -> list:
        """Write the full 10-slot schedule (positional) to the feeder.

        ``entries`` has one ``(hour, minute, portion, enabled)`` tuple per
        slot, in slot order (index 0 = slot 1). A slot with a portion count
        of 0 is disabled (written but never fires).

        One GATT session: unlock → set_schedule (full positional array) →
        refresh the model from the device's confirmed array → persist.

        Returns the device-confirmed slot array.
        """
        if len(entries) != SCHEDULE_SLOTS:
            raise ValueError(f"expected {SCHEDULE_SLOTS} schedule entries, got {len(entries)}")
        for i, (hour, minute, portion, _enabled) in enumerate(entries, start=1):
            if not 0 <= hour <= 23 or not 0 <= minute <= 59:
                raise ValueError(f"slot {i}: invalid time {hour:02d}:{minute:02d}")
            if not SCHEDULE_PORTION_MIN <= portion <= SCHEDULE_PORTION_MAX:
                raise ValueError(
                    f"slot {i}: portion must be {SCHEDULE_PORTION_MIN}..{SCHEDULE_PORTION_MAX}"
                )

        async with self._session_lock, self._session_client() as client:
            await client.unlock()
            confirmation = list(await client.set_schedule(entries))

        # The write response is the authoritative confirmation.
        await self._apply_schedule_confirmation(confirmation)
        return confirmation

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    @callback
    def _async_start(self) -> None:
        """Start ad tracking and the interval poll timer."""
        super()._async_start()
        # Wall-clock poll driver: fires every 60 s and schedules a poll when
        # the configured interval has elapsed. The minimum poll interval is
        # 1 min, so a 60 s tick keeps a poll within a minute of being due.
        self._on_stop.append(
            async_track_time_interval(
                self.hass,
                self._interval_poll_check,
                timedelta(seconds=60),
            )
        )

    @callback
    def _interval_poll_check(self, _utc_now: datetime.datetime) -> None:
        """Timer-driven poll: the sole poll trigger.

        Called by the wall-clock timer (``async_track_time_interval``), which
        passes the fire time in UTC (unused here; the monotonic clock below is
        the reference). Independent of advertisement arrival — the device is
        always in range, so the cadence is the timer's, not the ad stream's.
        Connects using the last known service info (the BLEDevice, learned
        from the first ad). The first poll is staggered per-address (protects
        3-slot proxies); subsequent polls run on the configured interval.
        """
        if self._shutdown_requested or self._feed_in_progress:
            return
        if self._last_service_info is None:
            # No advertisement has been seen yet — nothing to connect to.
            return
        now = self.hass.loop.time()
        if self._last_poll is None:
            # First poll: stagger per-address.
            if self._first_poll_at is None:
                self._first_poll_at = now + _first_poll_stagger(self.address)
            if now < self._first_poll_at:
                return
        elif now - self._last_poll < self.poll_interval_seconds:
            # Not due yet.
            return
        self._debounced_poll.async_schedule_call()

    async def async_refresh_now(self) -> None:
        """Trigger a poll immediately (e.g. via the refresh service).

        Awaits the GATT session (serialized through ``session_lock``),
        updates the cached snapshot and listeners, and raises
        ``UpdateFailed`` on failure so the caller can surface it. Bypasses
        the timer and the debouncer's exception-swallowing on purpose: a
        user-pressed refresh should block until the feeder answers and tell
        the user if it didn't.
        """
        if self._feed_in_progress:
            raise UpdateFailed("feeder is mid-feed; try again once it finishes")
        if self._last_service_info is None:
            raise UpdateFailed("no advertisement seen yet — nothing to connect to; wait for one")
        snapshot = await self._do_poll(self._last_service_info)
        self.data = snapshot
        self._last_poll = self.hass.loop.time()
        self._async_handle_bluetooth_poll()

    @callback
    def async_mark_shutdown(self) -> None:
        """Stop scheduling new polls (called from entry unload)."""
        self._shutdown_requested = True


def _first_poll_stagger(address: str) -> float:
    """Deterministic per-address first-poll offset (0..300 s)."""
    return zlib.crc32(address.encode("ascii")) % int(POLL_STAGGER_MAX_SECONDS)
