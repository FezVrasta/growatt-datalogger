"""Ties the protocol server to Home Assistant's device and entity model.

Dataloggers announce themselves; there is no list to configure up front. So devices and
entities are created as records arrive, and persisted so that a restart at night does not
empty every solar dashboard until sunrise.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from growatt_protocol import (
    CommandTimeout,
    GrowattServer,
    Record,
    RelayConfig,
    ServerConfig,
    Session,
    settings,
)
from growatt_protocol.registers import OFFGRID, RegisterSpace, decode_registers, resolve_profile
from growatt_protocol.registers.writable import for_profile
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    BUFFERED_IGNORE,
    CONF_BUFFERED_POLICY,
    CONF_INCLUDE_UNKNOWN,
    CONF_PROFILE_OVERRIDES,
    CONF_RELAY_ENABLED,
    CONF_RELAY_HOST,
    CONF_RELAY_PORT,
    CONF_SETTINGS_INTERVAL,
    DEFAULT_BUFFERED_POLICY,
    DEFAULT_INCLUDE_UNKNOWN,
    DEFAULT_RELAY_HOST,
    DEFAULT_RELAY_PORT,
    DEFAULT_SETTINGS_INTERVAL,
    DOMAIN,
    EVENT_BUFFERED_RECORD,
    ISSUE_ENCRYPTED_SESSION,
    ISSUE_UNCONFIDENT_PROFILE,
    KIND_DATALOGGER,
    KIND_INVERTER,
    LEARN_MORE_URL,
    SETTINGS_MISSES,
    SIGNAL_NEW_DEVICE,
    STORAGE_KEY,
    STORAGE_SAVE_DELAY,
    STORAGE_VERSION,
    VALUE_BUFFERED_RECORDS,
    VALUE_CRC_MISMATCHES,
    VALUE_DECODE_ERRORS,
    VALUE_HOLDING,
    VALUE_HOLDING_AT,
    VALUE_LAST_RECORD,
    VALUE_PROFILE,
    VALUE_RECORDS,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class GrowattDevice:
    """One device -- a datalogger or an inverter -- and the values it reports."""

    key: str
    kind: str
    serial: str
    parent: str | None = None
    profile: str | None = None
    profile_confident: bool = True
    fields: set[str] = field(default_factory=set)
    #: Whether a TCP session is open right now. Diagnostic only -- this flaps
    #: constantly on real hardware, so it is not the connectivity signal.
    connected: bool = False
    #: When this device last delivered a record. The basis of connectivity.
    last_record: datetime | None = None

    @property
    def name(self) -> str:
        label = "Datalogger" if self.kind == KIND_DATALOGGER else "Inverter"
        return f"Growatt {label} {self.serial}"


def device_key(kind: str, serial: str) -> str:
    return f"{kind}:{serial}"


class GrowattCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Push coordinator for one device.

    ``update_interval`` is left unset, so Home Assistant never polls: the socket handler
    calls :meth:`async_set_updated_data` when a record lands. Using a coordinator anyway
    -- rather than a bespoke dispatcher -- gets listener management, per-device isolation
    and the standard entity base class for free.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, device: GrowattDevice) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {device.key}",
            always_update=False,
        )
        self.device = device
        self.data = {}


class GrowattHub:
    """Owns the server, the device registry contents, and the coordinators."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, port: int) -> None:
        self.hass = hass
        self.entry = entry
        self.devices: dict[str, GrowattDevice] = {}
        self.coordinators: dict[str, GrowattCoordinator] = {}
        #: Repair state we have already applied, by issue id. Records arrive every few
        #: seconds; without this the issue registry would be rewritten on every one.
        self._issues: dict[str, bool] = {}
        #: The settings refresh in flight per inverter, so a refresh slower than the
        #: interval cannot stack up behind itself.
        self._settings_tasks: dict[str, asyncio.Task[None]] = {}
        #: Consecutive refreshes a register has gone unanswered in, per inverter. See
        #: :data:`~.const.SETTINGS_MISSES`.
        self._settings_misses: dict[str, dict[int, int]] = {}
        #: Inverters the initial refresh has already been started for. The periodic one
        #: covers everything afterwards; this is only about not waiting a whole interval
        #: for the registers an announce does not carry.
        self._settings_started: set[str] = set()
        self._settings_unsub: Callable[[], None] | None = None
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry.entry_id}"
        )
        options = {**entry.data, **entry.options}
        relay = (
            RelayConfig(
                host=options.get(CONF_RELAY_HOST, DEFAULT_RELAY_HOST),
                port=options.get(CONF_RELAY_PORT, DEFAULT_RELAY_PORT),
            )
            if options.get(CONF_RELAY_ENABLED)
            else None
        )
        self._server = GrowattServer(
            ServerConfig(port=port, relay=relay),
            on_record=self._handle_record,
            on_connection_change=self._handle_connection_change,
        )

    # ------------------------------------------------------------------
    # Options
    # ------------------------------------------------------------------

    @property
    def _options(self) -> dict[str, Any]:
        return {**self.entry.data, **self.entry.options}

    @property
    def include_unknown(self) -> bool:
        return bool(self._options.get(CONF_INCLUDE_UNKNOWN, DEFAULT_INCLUDE_UNKNOWN))

    @property
    def buffered_policy(self) -> str:
        return str(self._options.get(CONF_BUFFERED_POLICY, DEFAULT_BUFFERED_POLICY))

    @property
    def settings_interval(self) -> timedelta | None:
        """How often to re-read the settings registers, or None if that is turned off."""
        minutes = self._options.get(CONF_SETTINGS_INTERVAL, DEFAULT_SETTINGS_INTERVAL)
        try:
            minutes = int(minutes)
        except (TypeError, ValueError):
            minutes = DEFAULT_SETTINGS_INTERVAL
        return timedelta(minutes=minutes) if minutes > 0 else None

    def _profile_override(self, serial: str) -> str | None:
        overrides = self._options.get(CONF_PROFILE_OVERRIDES) or {}
        return overrides.get(serial)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @property
    def port(self) -> int:
        return self._server.port

    @property
    def sessions(self) -> list[Session]:
        """Live connections, for diagnostics."""
        return list(self._server.sessions.values())

    def session_for(self, serial: str) -> Session | None:
        """The connection to talk to a datalogger on.

        A datalogger can hold more than one connection open at a time -- it opens a new
        one before the old has been reaped -- and the older one may be dead in the sense
        that matters here: it still accepts writes but nothing answers on it. Commands
        sent there simply time out. Pick the most recently active connection instead of
        whichever happens to come first.
        """
        candidates = [
            session
            for session in self._server.sessions.values()
            if session.datalogger_serial == serial and not session.closed
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda s: (s.last_seen is not None, s.last_seen))

    def session_for_device(self, device: GrowattDevice) -> Session | None:
        """The connection to talk to ``device`` on, which is its datalogger's.

        An inverter has no connection of its own -- it is behind a datalogger on a serial
        bus -- so every command addressed to one goes out on its parent's session.
        """
        if device.kind == KIND_DATALOGGER:
            return self.session_for(device.serial)
        parent = self.devices.get(device.parent) if device.parent else None
        return None if parent is None else self.session_for(parent.serial)

    async def async_start(self) -> None:
        """Restore known devices, then bind. Raises OSError if the port is taken."""
        await self._async_restore()
        await self._server.start()

        if (interval := self.settings_interval) is not None:
            self._settings_unsub = async_track_time_interval(
                self.hass,
                self._async_refresh_every_inverter,
                interval,
                name=f"{DOMAIN} settings refresh",
            )

    async def async_stop(self) -> None:
        if self._settings_unsub is not None:
            self._settings_unsub()
            self._settings_unsub = None
        for task in self._settings_tasks.values():
            task.cancel()
        self._settings_tasks.clear()
        await self._server.stop()

    async def _async_restore(self) -> None:
        """Recreate devices seen previously, before any packet arrives.

        Without this, restarting after sunset leaves every entity missing until the
        inverter wakes up, which breaks dashboards and any automation that reads them.
        """
        stored = await self._store.async_load()
        if not stored:
            return

        for raw in stored.get("devices", []):
            device = GrowattDevice(
                key=raw["key"],
                kind=raw["kind"],
                serial=raw["serial"],
                parent=raw.get("parent"),
                profile=raw.get("profile"),
                profile_confident=raw.get("profile_confident", True),
                fields=set(raw.get("fields", [])),
            )
            self.devices[device.key] = device
            self.coordinators[device.key] = GrowattCoordinator(self.hass, self.entry, device)
        _LOGGER.debug("restored %s device(s) from storage", len(self.devices))

    @callback
    def _schedule_save(self) -> None:
        self._store.async_delay_save(self._save_data, STORAGE_SAVE_DELAY)

    async def async_flush_storage(self) -> None:
        """Write pending device state immediately rather than on the debounce.

        Saves are normally delayed, since the device and field set changes rarely and
        every record would otherwise touch the disk. This forces it out when the delay
        is not acceptable -- shutting down, or a test that reloads straight away.
        """
        await self._store.async_save(self._save_data())

    @callback
    def _save_data(self) -> dict[str, Any]:
        return {
            "devices": [
                {
                    "key": device.key,
                    "kind": device.kind,
                    "serial": device.serial,
                    "parent": device.parent,
                    "profile": device.profile,
                    "profile_confident": device.profile_confident,
                    "fields": sorted(device.fields),
                }
                for device in self.devices.values()
            ]
        }

    # ------------------------------------------------------------------
    # Records
    # ------------------------------------------------------------------

    @callback
    def _handle_record(self, record: Record) -> None:
        """Turn one decoded record into entity state. Runs on the event loop."""
        payload = record.payload
        logger_key = device_key(KIND_DATALOGGER, payload.datalogger_serial)
        logger_device = self._ensure_device(logger_key, KIND_DATALOGGER, payload.datalogger_serial)
        logger_device.connected = True
        # Any record we could decode -- telemetry, announce, even a buffered catch-up --
        # is proof the datalogger is alive and talking, so it counts towards liveness
        # regardless of what happens to the values below.
        logger_device.last_record = dt_util.utcnow()

        if record.buffered and self.buffered_policy == BUFFERED_IGNORE:
            return

        match = resolve_profile(
            record.ranges, override=self._profile_override(payload.inverter_serial)
        )
        space = RegisterSpace.HOLDING if record.frame.function == 0x03 else RegisterSpace.INPUT
        decoded = decode_registers(match.profile, payload.registers, space)

        if record.buffered:
            # These carry a past timestamp. Writing them to live state would invent
            # power spikes and corrupt long-term statistics, so they are surfaced as an
            # event for anyone who wants them and counted, but never merged with live
            # telemetry.
            self._bump(logger_key, VALUE_BUFFERED_RECORDS)
            self.hass.bus.async_fire(
                EVENT_BUFFERED_RECORD,
                {
                    "datalogger": payload.datalogger_serial,
                    "inverter": payload.inverter_serial,
                    "recorded_at": payload.timestamp.isoformat() if payload.timestamp else None,
                    "values": decoded.values,
                },
            )
            return

        values: dict[str, Any] = dict(decoded.values)
        if match.profile is OFFGRID and space is RegisterSpace.INPUT:
            # SPF 5000 ES: AC bypass and AC charging are separate counters. Never
            # mix records across a daily reset or treat a missing counter as zero.
            for period in ("today", "total"):
                bypass = values.get(f"ac_discharge_energy_{period}")
                charge = values.get(f"charge_energy_{period}")
                if bypass is not None and charge is not None and min(bypass, charge) >= 0:
                    values[f"energy_to_user_{period}"] = round(bypass + charge, 1)
        if self.include_unknown:
            # Prefixed by space, not just by number. These are two separate address
            # files -- holding 1080 is a discharge window's start time on an SPH while
            # input 1080 is telemetry -- so a single ``register_1080`` name is fed by
            # both and shows whichever record arrived last. Silent, and it makes a
            # diagnostics dump actively misleading: the same register in two dumps from
            # the same device disagreeing is what sent
            # https://github.com/FezVrasta/growatt-datalogger/issues/2 down a blind
            # alley.
            prefix = "holding" if space is RegisterSpace.HOLDING else "register"
            values.update({f"{prefix}_{number}": word for number, word in decoded.unknown.items()})
        values[VALUE_LAST_RECORD] = dt_util.utcnow()
        values[VALUE_PROFILE] = match.profile.key

        inverter_serial = payload.inverter_serial or payload.datalogger_serial
        inverter_key = device_key(KIND_INVERTER, inverter_serial)
        inverter = self._ensure_device(
            inverter_key, KIND_INVERTER, inverter_serial, parent=logger_key
        )

        if space is RegisterSpace.HOLDING:
            # Every settings register, raw, for the write entities to read themselves
            # out of. This is the only unsolicited report of the holding space there
            # is, and it costs nothing: the device sends it on every connection.
            #
            # Merged with what a previous announce carried rather than replacing it, so
            # a device that splits its holding space across several records does not
            # lose the groups it is not sending this time.
            previous = (self.coordinators[inverter_key].data or {}).get(VALUE_HOLDING) or {}
            values[VALUE_HOLDING] = {**previous, **payload.registers}
            values[VALUE_HOLDING_AT] = values[VALUE_LAST_RECORD]
            # A fresh connection, and a fresh chance for a register that went quiet. The
            # silence a refresh gives up on is usually the datalogger hanging up mid-read,
            # not the model lacking the register, and that is exactly what a reconnect
            # clears.
            self._settings_misses.pop(inverter_key, None)

        _LOGGER.debug(
            "record fn=%#04x space=%s profile=%s: %d named values, %d unnamed registers",
            record.frame.function,
            space.value,
            match.profile.key,
            len(decoded.values),
            len(decoded.unknown),
        )

        # Only telemetry gets a vote on the profile. A profile says what the *input*
        # registers mean, and an announce carries holding registers whose ranges are not
        # comparable: on a string inverter the announce includes a 3125+ group, which
        # makes the record look like a hybrid's. Letting it vote flips the profile on
        # every announce, which churns the stored value and creates battery entities for
        # a device that has no battery.
        if space is RegisterSpace.INPUT:
            # Confidence is compared as well as the key. Pinning a profile that inference
            # had already guessed changes only the confidence, and if that did not count
            # as a change the repair issue would never clear.
            if (
                inverter.profile != match.profile.key
                or inverter.profile_confident != match.confident
            ):
                _LOGGER.info(
                    "%s: using profile %s (%s)",
                    inverter_serial,
                    match.profile.key,
                    match.reason,
                )
                inverter.profile = match.profile.key
                inverter.profile_confident = match.confident
                self._schedule_save()
            self._sync_profile_issue(inverter)

        # Parent first. Publishing the inverter's values creates its entities, and
        # creating those registers the inverter device with a via_device pointing at
        # the datalogger -- which Home Assistant rejects if that device does not exist
        # yet. The datalogger's own stats entities are what bring it into being.
        self._publish_logger_stats(logger_key)
        self._publish(inverter_key, values)

        # The first record is the first moment a command can be sent -- entities are
        # created during setup, when no datalogger has connected yet -- and an announce
        # does not carry every register a profile makes writable. Without this the ones it
        # misses would sit unknown until the first timer tick.
        if inverter_key not in self._settings_started:
            self.async_refresh_settings(inverter_key)

    @callback
    def _sync_profile_issue(self, device: GrowattDevice) -> None:
        """Tell the user when we could not identify an inverter, and stop when we can.

        An unconfident profile still produces entities and still produces numbers, so
        there is nothing on a dashboard to indicate a problem until one of those numbers
        is absurd. This surfaces it as a repair instead, pointing at the profile picker.
        """
        issue_id = ISSUE_UNCONFIDENT_PROFILE.format(serial=device.serial)
        wanted = not device.profile_confident
        if self._issues.get(issue_id) == wanted:
            return
        self._issues[issue_id] = wanted

        if not wanted:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return

        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="unconfident_profile",
            translation_placeholders={
                "serial": device.serial,
                "profile": device.profile or "",
            },
            learn_more_url=LEARN_MORE_URL,
        )

    @callback
    def _sync_encryption_issue(self, session: Session) -> None:
        """Say so when a datalogger is talking to us in a cipher we cannot read.

        This is the one failure with nothing to show for itself: the connection is
        healthy, records arrive, and not a single device or entity is created, because
        decoding never gets far enough to learn a serial. Without a repair the
        integration simply appears not to work.

        Never withdrawn once raised. Every other repair here tracks a condition that can
        resolve itself; this one is a property of the datalogger's firmware, and a device
        that reconnects unencrypted would create its devices and speak for itself.
        """
        if not session.encrypted or self._issues.get(ISSUE_ENCRYPTED_SESSION):
            return
        self._issues[ISSUE_ENCRYPTED_SESSION] = True
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_ENCRYPTED_SESSION,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="encrypted_session",
            learn_more_url="https://github.com/FezVrasta/growatt-datalogger/issues/3",
        )

    @callback
    def _handle_connection_change(self, session: Session, connected: bool) -> None:
        self._sync_encryption_issue(session)
        serial = session.datalogger_serial
        if serial is None:
            return
        key = device_key(KIND_DATALOGGER, serial)
        if (device := self.devices.get(key)) is not None:
            device.connected = connected
            self._publish_logger_stats(key)

    def _publish_logger_stats(self, key: str) -> None:
        totals = {
            VALUE_RECORDS: 0,
            VALUE_DECODE_ERRORS: 0,
            VALUE_CRC_MISMATCHES: 0,
        }
        for session in self._server.sessions.values():
            if session.datalogger_serial != self.devices[key].serial:
                continue
            totals[VALUE_RECORDS] += session.stats.records
            totals[VALUE_DECODE_ERRORS] += session.stats.decode_errors
            totals[VALUE_CRC_MISMATCHES] += session.stats.crc_mismatches

        # Deliberately the stored time rather than "now": this also runs when a session
        # merely opens or closes, and stamping those would report a fresh record for a
        # datalogger that had connected and then said nothing.
        stamp = self.devices[key].last_record
        extra = {VALUE_LAST_RECORD: stamp} if stamp is not None else {}
        self._publish(key, {**totals, **extra})

    def _bump(self, key: str, name: str) -> None:
        current = (self.coordinators[key].data or {}).get(name, 0)
        self._publish(key, {name: current + 1})

    # ------------------------------------------------------------------
    # Settings refresh
    # ------------------------------------------------------------------
    #
    # An announce carries the holding space, so for a long time it was the only refresh
    # these settings had -- and it only happens when the datalogger reconnects. Anything
    # that changes a setting elsewhere therefore went unnoticed for as long as the
    # connection lasted: someone editing a charge window in ShinePhone, or firmware
    # accepting a change and then discarding it, leaves Home Assistant showing a value the
    # inverter is not acting on with nothing to correct it. "Reload the integration and
    # the values are right" is what that looks like from outside, and it is what the
    # reporter of https://github.com/FezVrasta/growatt-datalogger/issues/2 was doing by
    # hand. So the same registers are asked for on a timer as well.
    #
    # Reading, not writing: a refresh never pushes Home Assistant's idea of a setting back
    # onto the inverter. Where the two disagree the inverter is right by definition, and a
    # loop that "corrected" the device would fight the app rather than reflect it.

    @property
    def settings_misses(self) -> dict[str, dict[int, int]]:
        """Registers each inverter has left unanswered, and how many times running.

        Exposed for diagnostics: a setting that never updates looks the same whether the
        register is being asked for and ignored or has stopped being asked for at all,
        and those have different causes.
        """
        return {key: dict(misses) for key, misses in self._settings_misses.items() if misses}

    @callback
    def _async_refresh_every_inverter(self, _now: datetime) -> None:
        """Timer tick: refresh each inverter that is in a state to be asked."""
        for key in list(self.devices):
            self.async_refresh_settings(key)

    @callback
    def async_refresh_settings(self, key: str) -> None:
        """Start a refresh of one inverter's settings registers, if one is possible.

        Silent about every reason not to. A device with no profile, no connection or a
        refresh already in flight is the ordinary state of things on a timer that runs
        whether or not the sun is up, and a warning for each would say nothing.
        """
        device = self.devices.get(key)
        if device is None or device.kind != KIND_INVERTER or device.profile is None:
            return
        task = self._settings_tasks.get(key)
        if task is not None and not task.done():
            return
        session = self.session_for_device(device)
        if session is None:
            return

        self._settings_started.add(key)
        self._settings_tasks[key] = self.hass.async_create_background_task(
            self.async_refresh_settings_now(device, session),
            name=f"growatt settings refresh {device.serial}",
        )

    def _settings_registers(self, device: GrowattDevice) -> set[int]:
        """Which registers to ask for, minus the ones this device does not answer."""
        misses = self._settings_misses.get(device.key, {})
        return {
            spec.register
            for spec in for_profile(device.profile or "", include_unverified=True)
            if misses.get(spec.register, 0) < SETTINGS_MISSES
        }

    async def async_refresh_settings_now(self, device: GrowattDevice, session: Session) -> None:
        """Read a device's settings registers and publish them as the device's own.

        Awaitable, unlike :meth:`async_refresh_settings`, so that a button press finishes
        when the refresh does rather than when it has been scheduled.
        """
        wanted = self._settings_registers(device)
        if not wanted:
            return

        # Stamped before the reads rather than after them. See VALUE_HOLDING_AT: commands
        # are serialised, so a write made while this is in flight lands after every read
        # here, and dating these words to when they arrived would make them look newer
        # than the write and undo it on screen.
        at = dt_util.utcnow()
        try:
            words = await settings.read_registers(session, wanted)
        except (CommandTimeout, ConnectionError, ValueError) as error:
            _LOGGER.debug("could not refresh %s settings: %s", device.serial, error)
            return

        misses = self._settings_misses.setdefault(device.key, {})
        for register in wanted:
            if register in words:
                misses.pop(register, None)
            else:
                misses[register] = misses.get(register, 0) + 1
                if misses[register] == SETTINGS_MISSES:
                    _LOGGER.debug(
                        "%s has not answered holding register %s in %s refreshes; "
                        "leaving it out until the device reconnects",
                        device.serial,
                        register,
                        SETTINGS_MISSES,
                    )

        if not words:
            return
        _LOGGER.debug("refreshed %s of %s settings registers", len(words), len(wanted))
        previous = (self.coordinators[device.key].data or {}).get(VALUE_HOLDING) or {}
        self._publish(device.key, {VALUE_HOLDING: {**previous, **words}, VALUE_HOLDING_AT: at})

    # ------------------------------------------------------------------
    # Devices and entities
    # ------------------------------------------------------------------

    def _ensure_device(
        self, key: str, kind: str, serial: str, parent: str | None = None
    ) -> GrowattDevice:
        if (device := self.devices.get(key)) is not None:
            if parent and device.parent != parent:
                device.parent = parent
                self._schedule_save()
            return device

        device = GrowattDevice(key=key, kind=kind, serial=serial, parent=parent)
        self.devices[key] = device
        self.coordinators[key] = GrowattCoordinator(self.hass, self.entry, device)
        self._schedule_save()
        _LOGGER.info("discovered %s", device.name)
        return device

    def _publish(self, key: str, values: dict[str, Any]) -> None:
        """Merge values into a device's coordinator, announcing any new field names.

        Merged rather than replaced, because one device is fed from more than one kind
        of record and they carry different things. An announce carries holding
        registers -- firmware, serial number, power limit -- while a telemetry record
        carries input registers. Replacing the dataset each time means every announce
        wipes the telemetry and every telemetry record wipes the identity, leaving
        whichever arrived last readable and everything else 'unknown'.
        """
        device = self.devices[key]
        new_fields = set(values) - device.fields
        if new_fields:
            device.fields |= new_fields
            self._schedule_save()

        coordinator = self.coordinators[key]
        coordinator.async_set_updated_data({**(coordinator.data or {}), **values})

        if new_fields:
            # Announce after the data is in place so a newly created entity's first
            # read already has a value.
            async_dispatcher_send(
                self.hass,
                SIGNAL_NEW_DEVICE.format(entry_id=self.entry.entry_id),
                key,
                sorted(new_fields),
            )

    @callback
    def async_replay(self, add: Any) -> None:
        """Give a platform the devices and fields that already exist.

        Covers both restored-from-storage devices and the window between the hub
        starting and a platform finishing setup.
        """
        for key, device in self.devices.items():
            if device.fields:
                add(key, sorted(device.fields))
