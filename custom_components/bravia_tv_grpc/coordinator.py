"""State coordinator for the Bravia TV (gRPC) integration.

Owns the gRPC client, seeds an initial snapshot with a bulk GetStatesWithAuth
read (the StartNotifyStates stream only emits on change, not on subscribe;
the Sony cloud snapshot is the fallback), and turns push deltas into Home
Assistant state updates. It also owns the Sony cloud command channel for the
cloud-only capabilities: their states live under ``cloud.*`` in the same data
dict, seeded from the cloud snapshot, updated from the TV's report after each
command and refreshed by a slow poll. All blocking gRPC work is run in the
executor; the notify worker is a background thread that hands values back to
the event loop thread-safely.

The entry stays loaded while the TV cannot be reached (standby, unplugged,
rebooting onto another port): the coordinator goes ``offline``, the TV reads
as off, and a background loop reconnects. What the TV last said about itself
(its capability schema, and the cloud's) is kept in a small store, so Home
Assistant can also start while the TV is off.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
import logging
import time
from typing import Any

import aiohttp
from awesomeversion import AwesomeVersion, AwesomeVersionException
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from . import dashboard as dashboards
from . import picture_profiles, storage
from .bravia_tv_client import (
    BraviaTvAuthError,
    BraviaTvConnectionError,
    BraviaTvError,
    BraviaTvGrpcClient,
)
from .const import (
    AGENT_CLIENT_NAME,
    AGENT_MIN_VERSION,
    AGENT_VERSION,
    CONF_AGENT_CERT,
    CONF_AGENT_FINGERPRINT,
    CONF_AGENT_MANIFEST_URL,
    CONF_AGENT_TOKEN,
    CONF_AGENT_UPDATE_CHECKS,
    CONF_FW_PENDING,
    CONF_GRPC_DEVICE_ID,
    CONF_GRPC_KEYS,
    CONF_GRPC_PORT,
    CONF_MODEL,
    CONF_MODEL_ID,
    CONF_PICTURE_EVENT_REFRESH,
    CONF_PICTURE_POLL_S,
    CONF_PROFILE_SLUG,
    CONF_REST_PSK,
    DEFAULT_AGENT_MANIFEST_URL,
    DEFAULT_AGENT_UPDATE_CHECKS,
    DEFAULT_PICTURE_EVENT_REFRESH,
    DEFAULT_PICTURE_POLL_S,
    DOMAIN,
    MAX_PICTURE_POLL_S,
    MIN_PICTURE_POLL_S,
)
from .grpc import agent as agentmod
from .grpc import cloud_commands as cloud
from .grpc import credentials as cred
from .grpc.application_list import APPLICATION_LIST_PATH
from .grpc_discovery import async_resolve_port
from .util import friendly_enum_label, parse_json_value

_LOGGER = logging.getLogger(__name__)
# A token answer covers the agent's token_needed for this long.
_DASHBOARD_TOKEN_RESEND_S = 10.0

# Push (StartNotifyStates) is primary; this periodic GetStates is a safety net
# to reconcile missed deltas and to detect (and recover from) a dead connection
# even if the push worker fails to notice — e.g. a stream that hangs on an
# unreachable host after a reboot instead of erroring.
_REFRESH_INTERVAL = timedelta(seconds=60)

# Reportable Sony IoT cloud state name -> gRPC field path, for seeding the
# initial snapshot. Only clean, unambiguous mappings; everything else becomes
# known on the first push delta.
_CLOUD_TO_GRPC_PATH = {
    "power": "power",
    "volume": "volume",
    "brightness": "display_setting.brightness",
    "picture_mode": "display_setting.picture_mode",
    # Cloud reports the current input as a clean label string; the gRPC push
    # (system_setting.tvapp.input) later refreshes it as JSON. The media_player
    # source property accepts either form.
    "input": "system_setting.tvapp.input",
}

# Cloud-only capabilities (no local gRPC path) are kept in the same state dict
# under this prefix, e.g. ``cloud.sleep_timer``. They are seeded from the Sony
# cloud snapshot at startup and refreshed from the TV's report after each cloud
# command; there is no push for them.
CLOUD_PREFIX = "cloud."
# Overall budget for the best-effort cloud load at startup; the TV is already
# fully usable from the local plane before this runs.
_CLOUD_LOAD_TIMEOUT = 15
# Upper bound on one cloud command, token refresh and result wait included
# (the result wait alone is 25 s). Commands run one at a time, so a request
# that hangs must not hold up the next for minutes.
_CLOUD_COMMAND_TIMEOUT = 45
# Cloud-only states have no push. The TV uploads its cloud snapshot on its own
# (debounced) schedule, so a slow poll catches changes made with the TV remote
# (e.g. a sleep timer set on the TV) within a few minutes.
_CLOUD_POLL_INTERVAL = timedelta(minutes=5)
# How often to re-scan the picture-profile folder for files added or edited
# outside HA (gated on a cheap signature, so an unchanged folder is near-free).
PROFILE_SCAN_INTERVAL = timedelta(seconds=60)
# Cloud snapshot names mirrored into ``cloud.*`` by the poll: the ones with no
# local path (everything else is already push-updated locally).
_CLOUD_POLLED_NAMES = ("sleep_timer", "picture", "playback", "speaker_type")


def cloud_path(name: str) -> str:
    """State-dict key for a cloud capability name."""
    return f"{CLOUD_PREFIX}{name}"


def _snake_to_camel(value: str) -> str:
    """`custom_for_pro1` -> `customForPro1` (cloud enum -> gRPC enum vocab)."""
    head, *rest = value.split("_")
    return head + "".join(w[:1].upper() + w[1:] for w in rest)


# Built-in TV inputs aren't installed apps, so they never appear in the fetched
# application_list and would otherwise surface as a raw package id. The DVB tuner
# input hosts live broadcast, Freeview Play and HbbTV apps (e.g. BBC iPlayer runs
# under it even for on-demand content), so the label reflects all of those.
_SYSTEM_APP_LABELS = {
    "com.sony.dtv.tvinput.dvbtuner": "DVB Tuner / HbbTV",
}


def _icon_uri(app: dict) -> str | None:
    """The app-icon resource URI for an app_list entry, if it has one.

    Prefers a resource explicitly typed ``app-icon``; falls back to the first
    resource carrying a URI.
    """
    resources = app.get("resources")
    if not isinstance(resources, list):
        return None
    typed = next(
        (r for r in resources if isinstance(r, dict) and r.get("type") == "app-icon"),
        None,
    )
    chosen = typed or next(
        (r for r in resources if isinstance(r, dict) and r.get("uri")), None
    )
    uri = chosen.get("uri") if chosen else None
    return uri if isinstance(uri, str) and uri else None


# Agent (companion app on the TV) state lives under ``agent.<block>``; the
# ``agent.online`` flag gates the agent-backed entities.
AGENT_ONLINE = "agent.online"
_AGENT_APP_PATH = "system_setting.application"
_AGENT_DEEP_LINK = "application.deep_link"
_AGENT_PAIR_WINDOW = 60
# How often the token is asked for while a pairing waits on the TV, and how
# long after the agent's own deadline for the request it is still tried.
_AGENT_PAIR_POLL = 0.5
# How long a pairing by code may take in all: the agent gives a request 30 s
# to reach the viewer and the viewer two minutes to answer.
_AGENT_PAIR_PATIENCE = 200
_AGENT_PAIR_RETRY = timedelta(minutes=10)
# While the agent's port presents a certificate other than the pinned one:
# how often to look whether the agent we know is back.
_AGENT_IDENTITY_RECHECK = 60
_AGENT_MANIFEST_INTERVAL = timedelta(hours=6)
_AGENT_BACKOFF_MAX = 60
# Session keys last 24 h and the TV forgets the session when they lapse.
# They only come from Sony's cloud, so they are renewed at half their life, in
# place: local control then rides out a cloud outage of up to half a day
# instead of an hour. (When a bundle does not say when its keys were issued,
# renew this long before expiry.) Retry this often on failure.
_KEY_RENEWAL_LEAD = timedelta(hours=1)
_KEY_RENEWAL_RETRY = timedelta(minutes=10)
# The TV refuses a key for a moment after Sony has issued it (measured: it
# took about two seconds), so the first handshake with new keys is given this
# many tries, this far apart, before it counts as refused.
_NEW_KEY_ATTEMPTS = 5
# While the agent reports a permission as missing, how often its news may
# prompt another look at /v1/info.
_AGENT_PERMISSION_RECHECK = 20
_NEW_KEY_WAIT = 1.5
_KEY_RENEWAL_FALLBACK = timedelta(hours=12)
# While reconnecting, fetch fresh keys for a TV that rejects ours at most
# this often: each fetch is a round trip to Sony.
_KEY_REFRESH_MIN_INTERVAL = 300.0
# Reconnect attempts while the TV is unreachable: first after this long, then
# doubling up to the cap. mDNS seeing the TV, or a cloud power-on, retries at
# once.
_RECONNECT_MIN = 5.0
_RECONNECT_MAX = 60.0
# How long an mDNS announcement seen while connected stays worth trying first
# once the connection drops.
_ANNOUNCEMENT_FRESH = 300.0
_CACHE_VERSION = 1
# gRPC paths whose change switches the TV to another set of picture values
# (they are stored per picture mode, input, content mode and SDR/HDR), so the
# agent re-reads its REST picture settings when one of them changes.
_PICTURE_TRIGGERS = (
    "display_setting.picture_mode",
    "system_setting.input",
    "display_and_sound_setting.content_mode",
)
_SIGNAL_VIDEO = "playback_control.signal_info.video"
_PICTURE_REFRESH_DEBOUNCE = 1.0
# The TV reports an HDR signal ~2 s before it applies its HDR picture values
# (measured live: HDR10 at t, values switched at t+1.7…2.1 s); wait past that.
_HDR_REFRESH_DELAY = 3.0
# A profile is captured from what the agent last read. Before a capture the
# agent is asked to read again; it answers at once and sends a state event
# only if something changed, so this is how long to wait for one.
_PICTURE_FRESH_WAIT = 3.0
# hass.data key: the profile chosen on each TV's device page, kept across a
# reload of the entry (never across a restart: nothing is chosen then).
_DATA_PROFILE_CHOICE = f"{DOMAIN}_profile_choice"
# IP control can lag the panel after wake; only report it unreachable after this.
_REST_UNAVAILABLE_GRACE = timedelta(minutes=3)
# How often to look for an agent that was not there at startup (installed or
# first opened later), so it is picked up without a reload.
_AGENT_PROBE_INTERVAL = 300


def schema_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Where a TV's last served capability schema (and cloud capabilities)
    is kept."""
    return Store(hass, _CACHE_VERSION, f"{DOMAIN}.{entry_id}.schema")


class BraviaTvReauthRequired(Exception):
    """Sony no longer accepts the stored refresh token: only the user can
    recover, by signing in again."""


def needs_reauth(err: Exception) -> bool:
    """Whether a key-refresh failure means the user must re-authenticate.

    Only a Sony cloud rejection of the refresh token (or a missing token) is
    unrecoverable without the user; network resets, 5xx and TV-side handshake
    errors are transient and should be retried instead.
    """
    if isinstance(err, cred.GrpcCredentialsError):
        return True
    if isinstance(err, cred.GrpcCredentialsRefreshError):
        return err.status in (400, 401, 403)
    return False


def agent_path(block: str) -> str:
    """Coordinator data key of an agent state block."""
    return f"agent.{block}"


def rest_options(options: Any) -> tuple[str, int, bool]:
    """(IP-control key, poll interval in s, refresh on TV events) from options."""
    psk = str(options.get(CONF_REST_PSK) or "").strip()
    try:
        poll_s = int(options.get(CONF_PICTURE_POLL_S) or DEFAULT_PICTURE_POLL_S)
    except (TypeError, ValueError):
        poll_s = DEFAULT_PICTURE_POLL_S
    poll_s = max(MIN_PICTURE_POLL_S, min(MAX_PICTURE_POLL_S, poll_s))
    event_refresh = bool(
        options.get(CONF_PICTURE_EVENT_REFRESH, DEFAULT_PICTURE_EVENT_REFRESH)
    )
    return psk, poll_s, event_refresh


def _hdr_type(value: Any) -> Any:
    """``hdr_type`` of a ``signal_info.video`` value. The TV sends it as a
    JSON-encoded list (``'[{"hdr_type": "hdr10", ...}]'``); parse it the same
    way the video signal sensor does."""
    data = parse_json_value(value)
    entry = data[0] if isinstance(data, list) and data else data
    return entry.get("hdr_type") if isinstance(entry, dict) else None


def _picture_set_changed(path: str, previous: Any, value: Any) -> bool:
    """Whether a gRPC change of picture mode, input or content mode switches
    the TV to another set of picture values (the video's dynamic range is
    tracked separately, see ``_hdr_changed``)."""
    if path in _PICTURE_TRIGGERS:
        return previous is not None and previous != value
    return False


class BraviaTvCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Push-driven coordinator; data is a ``{grpc_path: value}`` dict."""

    # Always created for a config entry (the base class allows none).
    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: BraviaTvGrpcClient,
    ) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=entry)
        self.client = client
        self._entry = entry
        # The TV cannot be reached right now (standby, unplugged, rebooting):
        # the entry stays loaded, the TV reads as off, and a background loop
        # reconnects. See the "connection" section below.
        self.offline = False
        self._shutting_down = False
        self._reconnect_task: asyncio.Task | None = None
        self._reconnect_kick = asyncio.Event()
        # An address mDNS reported for this TV while it was unreachable. It is
        # tried, and only kept once that address proved to be the TV.
        self._address_hint: tuple[str, int] | None = None
        self._reconnect_seeded = False
        # The last mDNS announcement, kept while connected: if the connection
        # then drops (a reboot onto another port), it is where to look first.
        self._announced: tuple[str, int, float] | None = None
        self._last_key_refresh = 0.0
        # What the TV last said about itself, kept across restarts: its
        # capability schema (entities are built from it when Home Assistant
        # starts while the TV is off) and its cloud capabilities (so they do
        # not vanish when Sony is unreachable at start-up).
        self._cache = schema_store(hass, entry.entry_id)
        self._cache_data: dict[str, Any] | None = None
        # The schema and cloud capabilities the entities were built from; a
        # different set after a reconnect means the entry is set up afresh.
        self._entity_schema: frozenset = frozenset()
        self._entity_cloud: dict[str, tuple[str, ...]] = {}
        self._cloud_loaded = False
        self._state: dict[str, Any] = {}
        self._cancel_refresh: Any = None
        self._refresh_failures = 0
        self._app_list: list[dict] = []
        self._app_list_refreshing = False
        # The manual gRPC port applied at setup; the update listener compares it
        # so runtime data writes (e.g. the firmware-pending flag) don't reload.
        self.applied_manual_port: int | None = None
        # Decrypted app icons, keyed by their content-addressed resource URI (the
        # hash changes when an app's icon changes, so entries never go stale).
        self._icon_cache: dict[str, bytes] = {}
        # Sony cloud command channel: the TV's advertised cloud capabilities
        # (``{name: command words}``, from its GET /devices entry), their enum
        # values, and a cached OAuth access token for the IoT API. Empty when
        # the cloud is unreachable at startup, in which case no cloud-backed
        # entities are created.
        self.cloud_capabilities: dict[str, tuple[str, ...]] = {}
        self.cloud_values: dict[str, tuple[str, ...]] = {}
        self._cloud_token: str | None = None
        self._cloud_token_expires_at = 0.0
        self._cloud_lock = asyncio.Lock()
        self._cancel_cloud_poll: Any = None
        # HA TV Agent (companion app): client once discovered on the TV's
        # host, its /v1/info document, the background task that keeps its
        # event stream open, and the last pairing attempt (rate limit for
        # re-pairing after a 401).
        self.agent: agentmod.AgentClient | None = None
        self.agent_info: dict[str, Any] = {}
        self._agent_task: asyncio.Task | None = None
        self._agent_last_pair: datetime | None = None
        # Wakes the agent loop early (the user accepted a new certificate).
        self._agent_wake = asyncio.Event()
        # The certificate last reported in the "agent identity changed" repair.
        self._agent_identity_reported: str | None = None
        self._agent_pairing_reported = False
        self._agent_permissions_checked = 0.0
        self._agent_pair_task: asyncio.Task | None = None
        self._agent_pair_outcome: str | None = None
        # Answers the agent's token_needed while a dashboard is showing: only
        # for a dashboard this integration opened (the session), never just
        # because the other end of the link says it wants a token.
        self._dashboard_session: dict[str, Any] | None = None
        self._dashboard_refusal_logged = False
        self._dashboard_token_task: asyncio.Task | None = None
        self._dashboard_token_sent = 0.0
        self._cancel_key_renewal: Any = None
        # Latest agent release per the manifest (version/url/sha256/notes).
        self.agent_latest: dict[str, Any] | None = None
        # The agent-update-checks option as applied at setup (a change reloads).
        self.applied_agent_update_checks: bool = True
        self._cancel_agent_manifest: Any = None
        # Picture settings over REST (relayed by the agent): the options this
        # coordinator was built with (a key change reloads the entry), whether
        # the key was handed to the agent yet in this lifetime, the debounced
        # gRPC-triggered refresh, and since when IP control is unreachable.
        self.applied_rest_options = rest_options(entry.options)
        # Profiles live as files under <config>/bravia_picture_profiles/<tv>/.
        # The folder name (a persisted, collision-free slug) is resolved and the
        # store built when the TV is linked (async_start).
        self._profile_store: picture_profiles.PictureProfileStore | None = None
        # A folder re-scan picks up files added/edited outside HA; gated on a
        # cheap signature so unchanged folders cost one scandir.
        self._cancel_profile_scan: Any = None
        self._profiles_signature: tuple = ()
        self._profile_names: list[str] = []
        # Lightweight metadata per profile (no settings) for the select's
        # attributes: {name: {picture_mode, dynamic_range, settings, created}}.
        self._profile_meta: dict[str, dict[str, Any]] = {}
        # Nothing is chosen until the user chooses: Restore and Delete act on
        # this, so it must never be a guess (it used to default to the first
        # profile, also after every reload).
        self._selected_profile: str | None = None
        # Set whenever an agent state document arrives.
        self._agent_document_event = asyncio.Event()
        # The picture mode a restore goes into: None = "From saved profile".
        # Reset to the chosen profile's own mode whenever a profile is chosen;
        # picking another target is a deliberate per-restore override.
        self._restore_target: str | None = None
        # Name typed in the "New profile name" text box, consumed by the Save
        # picture profile button (so the whole save flow lives on the device
        # page, no Developer Tools).
        self._profile_name_input: str = ""
        # Whether setup created the agent entities (see agent_expected).
        self.agent_entities_created = False
        self._rest_psk_sent = False
        self._cancel_picture_refresh: Any = None
        self._rest_unavailable_since: datetime | None = None
        self._cancel_rest_recheck: Any = None
        # Dynamic range class of the video signal (hdr_type, "sdr" when there
        # is no video): the TV keeps separate picture values per class.
        self._last_hdr_type: str | None = None

    @property
    def _picture_profiles(self) -> picture_profiles.PictureProfileStore:
        """The profile folder's store (it exists once the TV was linked)."""
        if self._profile_store is None:
            raise HomeAssistantError("picture profiles are not ready yet")
        return self._profile_store

    @_picture_profiles.setter
    def _picture_profiles(self, store: picture_profiles.PictureProfileStore) -> None:
        self._profile_store = store

    async def async_start(self, *, verify: bool = False) -> None:
        """Connect, fetch schema, seed initial state, and start the push stream.

        Raises BraviaTvConnectionError (or BraviaTvReauthRequired) when the TV
        cannot be reached now; nothing has been started then, so the caller
        may try another address or fall back to ``async_start_offline``.
        ``verify`` also requires the address to prove it is this TV."""
        await self.async_load_cache()
        # Prefer a full on-demand snapshot straight from the TV (GetStates).
        # The Sony cloud is then consulted (best effort) for the TV's cloud
        # capability list and the cloud-only states, and as a fallback seed for
        # the local paths if the device read failed.
        seeded = await self.async_connect(verify=verify)
        # Before anything else is built on the address (the agent link is).
        self._persist_address()
        await self._async_finish_start(seeded)

    async def async_start_offline(self) -> None:
        """Start without the TV, from the schema it served last time.

        The entities exist, the TV reads as off, and the reconnect loop takes
        it from there. Raises BraviaTvConnectionError when no schema is stored
        (the TV has never been reached from this install)."""
        await self.async_load_cache()
        if not self._restore_schema():
            raise BraviaTvConnectionError("no stored capability schema")
        self._set_offline(True)
        await self._async_finish_start(False)
        self._start_reconnect_loop()

    async def _async_finish_start(self, seeded: bool) -> None:
        await self._async_load_cloud(seed_local=not seeded and not self.offline)
        # Resolve the (persisted, collision-free) profile folder and create it
        # now the TV is linked, then load it.
        self._picture_profiles = picture_profiles.PictureProfileStore(
            self.hass,
            self.hass.config.path(
                "bravia_picture_profiles", self._resolve_profile_slug()
            ),
        )
        await self._picture_profiles.async_ensure_dir()
        await self._load_profiles()
        chosen = self.hass.data.get(_DATA_PROFILE_CHOICE, {}).get(self._entry.entry_id)
        self._selected_profile = chosen if chosen in self._profile_names else None
        self._profiles_signature = await self._picture_profiles.async_signature()
        self._cancel_profile_scan = async_track_time_interval(
            self.hass, self._async_scan_profiles, PROFILE_SCAN_INTERVAL
        )
        self._dashboard_session = await dashboards.async_get_session(
            self.hass, self._entry.entry_id
        )
        self._entity_schema = self._schema_signature()
        self._entity_cloud = dict(self.cloud_capabilities)
        if not self.offline:
            self._start_push()
        self.async_set_updated_data(dict(self._state))
        # Always-on safety net: notices a connection that died without the
        # push worker seeing an error (a stream that hangs on an unreachable
        # host), and hands over to the reconnect loop.
        self._cancel_refresh = async_track_time_interval(
            self.hass, self._async_periodic_refresh, _REFRESH_INTERVAL
        )
        if self.cloud_capabilities or (
            not self._cloud_loaded and self._cloud_credentials()
        ):
            # Also retries the capability load when Sony was unreachable.
            self._cancel_cloud_poll = async_track_time_interval(
                self.hass, self._async_cloud_poll, _CLOUD_POLL_INTERVAL
            )
        if not self.offline:
            await self._async_refresh_app_list()
        self._schedule_key_renewal()
        await self.async_start_agent()

    # -- connection: schema cache, connect, offline, reconnect ---------------
    async def async_load_cache(self) -> bool:
        """Read the stored schema; True when one is there to start from."""
        if self._cache_data is None:
            data = await self._cache.async_load()
            self._cache_data = data if isinstance(data, dict) else {}
        text = self._cache_data.get("capabilities")
        return isinstance(text, str) and bool(text)

    def _restore_schema(self) -> bool:
        """Give the client the stored schema; False when there is none."""
        text = (self._cache_data or {}).get("capabilities")
        if not isinstance(text, str) or not text:
            return False
        try:
            return bool(self.client.load_capabilities(text))
        except (TypeError, ValueError, RecursionError):
            return False

    async def _async_remember_schema(self) -> None:
        """Keep the schema the TV just served, for a start without the TV."""
        text = self.client.capabilities_json
        if not isinstance(text, str) or not text or self._cache_data is None:
            return
        if self._cache_data.get("capabilities") != text:
            self._cache_data["capabilities"] = text
            await storage.async_save(self._cache, self._cache_data)

    def _schema_signature(self) -> frozenset:
        """What entity creation depends on: every path and its type."""
        caps = self.client.capabilities
        if not isinstance(caps, dict):
            return frozenset()
        return frozenset(
            (path, getattr(meta, "type", None)) for path, meta in caps.items()
        )

    async def _async_with_new_keys(self, handshake: Callable[[], Any]) -> None:
        """Run a handshake that uses keys Sony has only just issued, again
        for a few seconds while the TV refuses them: it takes the TV a moment
        to learn a new key."""
        for attempt in range(1, _NEW_KEY_ATTEMPTS + 1):
            try:
                await self.hass.async_add_executor_job(handshake)
                return
            except BraviaTvAuthError:
                if attempt == _NEW_KEY_ATTEMPTS:
                    raise
                await asyncio.sleep(_NEW_KEY_WAIT)

    async def async_connect(self, *, verify: bool = False) -> bool:
        """Open the channel, authenticate, read the schema and seed the state.

        If the TV rejects the stored keys (a reboot invalidates them), fresh
        ones are fetched from Sony once and the handshake is repeated. Returns
        whether the state seed worked. Raises BraviaTvConnectionError when the
        TV does not answer or will not have us right now, and
        BraviaTvReauthRequired when only the user can fix it; the client is
        left closed in both cases."""
        client = self.client
        run = self.hass.async_add_executor_job
        try:
            try:
                await run(client.connect)
            except BraviaTvAuthError as err:
                _LOGGER.info("gRPC auth failed (%s); refreshing Sony session keys", err)
                creds = await self._async_refresh_keys_for_connect()
                await run(
                    client.rekey,
                    creds.get("hmac_key") or "",
                    creds.get("key_id"),
                    creds.get("session_key"),
                )
                try:
                    await self._async_with_new_keys(client.connect)
                except BraviaTvError as err2:
                    # Fresh, valid cloud keys were still rejected after a few
                    # seconds: the TV is almost certainly still settling after
                    # a reboot. Signing in again would only yield equivalent
                    # keys, so retry.
                    raise BraviaTvConnectionError(
                        f"TV rejected refreshed credentials, will retry: {err2}"
                    ) from err2
            await run(client.get_capabilities)
            if verify and not await self._async_verify_tv():
                raise BraviaTvConnectionError(
                    f"{client.host} did not prove to be this TV"
                )
        except (BraviaTvError, BraviaTvReauthRequired):
            await run(client.close)
            raise
        await self._async_remember_schema()
        return await self._seed_from_device()

    async def _async_refresh_keys_for_connect(self) -> dict[str, Any]:
        """Fresh Sony session keys for a TV that rejected ours, persisted."""
        creds = self._cloud_credentials()
        device_id = self._cloud_device_id(creds) if creds else None
        if not creds or not device_id:
            raise BraviaTvReauthRequired("no Sony credentials stored")
        now = time.monotonic()
        if (
            self._last_key_refresh
            and now - self._last_key_refresh < _KEY_REFRESH_MIN_INTERVAL
        ):
            raise BraviaTvConnectionError(
                "TV rejected the keys; new ones were just fetched"
            )
        self._last_key_refresh = now
        try:
            new_creds = await cred.async_refresh_credentials(
                async_get_clientsession(self.hass), creds, device_id
            )
        except Exception as err:  # noqa: BLE001
            if needs_reauth(err):
                # The refresh token itself is no longer usable — only the user
                # can recover, by re-logging in.
                raise BraviaTvReauthRequired(str(err)) from err
            # A transient cloud/network error (e.g. a reset connection while
            # the TV is still booting): retry, do NOT force a re-login.
            raise BraviaTvConnectionError(
                f"Sony key refresh temporarily failed: {err}"
            ) from err
        self.hass.config_entries.async_update_entry(
            self._entry,
            data={
                **self._entry.data,
                CONF_GRPC_KEYS: cred.credentials_to_json(new_creds),
            },
        )
        return new_creds

    async def _async_verify_tv(self) -> bool:
        """Whether the connected peer is this TV, not merely something that
        speaks its protocol.

        The handshake proves nothing about the far end, so an address learnt
        from mDNS is only kept once it passes this: the encrypted app-list
        read, whose reply only a holder of the session key (the TV, by way of
        Sony) can produce. A relay to the real TV passes too, but gains
        nothing by it; an impostor does not."""
        if not getattr(self.client, "has_session_key", True):
            _LOGGER.debug("no session key stored; cannot verify the TV's identity")
            return True
        try:
            await self.hass.async_add_executor_job(self.client.read_application_list)
        except Exception as err:  # noqa: BLE001 - any failure is "not proven"
            _LOGGER.warning(
                "%s:%s answers like a BRAVIA TV but could not prove it is %s (%s)",
                self.client.host,
                self.client.port,
                self._entry.title,
                err,
            )
            return False
        return True

    def _start_push(self) -> None:
        # Deltas arrive on a worker thread; marshal them onto the loop.
        self.client.start_notify(
            self._on_delta_threadsafe,
            on_connection_lost=self._on_connection_lost,
            on_reconnect=self._on_reconnect,
        )

    def _set_offline(self, offline: bool) -> None:
        self.offline = offline
        if offline:
            # An unreachable TV is off as far as anything here can tell; the
            # next seed says otherwise. Everything keyed on power (agent and
            # cloud entities, now-playing) follows.
            self._state["power"] = False
            self._state[AGENT_ONLINE] = False
            if cloud_path("sleep_timer") in self._state:
                self._state[cloud_path("sleep_timer")] = "off"

    @callback
    def _async_connection_lost(self, reason: str) -> None:
        """The TV stopped answering: go offline and reconnect in the
        background. The entry and its entities stay."""
        if self.offline or self._shutting_down:
            return
        _LOGGER.info(
            "%s is unreachable (%s); reconnecting in the background",
            self.device_name,
            reason,
        )
        self._set_offline(True)
        self.async_set_updated_data(dict(self._state))
        announced = self._announced
        if (
            announced is not None
            and time.monotonic() - announced[2] < _ANNOUNCEMENT_FRESH
        ):
            self._address_hint = announced[:2]
        self._start_reconnect_loop()

    def _start_reconnect_loop(self) -> None:
        task = self._reconnect_task
        if task is not None and not task.done():
            return
        self._reconnect_task = self._entry.async_create_background_task(
            self.hass, self._async_reconnect_loop(), name="bravia_tv_reconnect"
        )

    @callback
    def async_request_reconnect(self) -> None:
        """Try to reconnect now instead of at the next interval."""
        self._reconnect_kick.set()

    @callback
    def async_note_discovery(self, host: str, port: int | None) -> None:
        """mDNS announced this TV at ``host:port``.

        While the TV is connected that is no news, and an announcement naming
        another address is not acted on: the connection we hold is the proof
        of where the TV is. (It is remembered for a few minutes, as the place
        to look first should that connection drop: a TV announces itself when
        it comes back from a reboot, before the old connection is seen to be
        dead.) While it is unreachable the address is tried at once, and kept
        only if it proves to be the TV."""
        if host and port:
            self._announced = (host, int(port), time.monotonic())
        if not self.offline:
            return
        if host and port:
            self._address_hint = (host, int(port))
        self.async_request_reconnect()

    async def _async_reconnect_loop(self) -> None:
        delay = _RECONNECT_MIN
        await self.hass.async_add_executor_job(self.client.close)
        while self.offline and not self._shutting_down:
            try:
                if await self._async_reconnect_once():
                    return
            except BraviaTvReauthRequired as err:
                _LOGGER.warning(
                    "Sony no longer accepts the stored sign-in for %s (%s); "
                    "sign in again to reconnect",
                    self._entry.title,
                    err,
                )
                self._entry.async_start_reauth(self.hass)
                return
            except Exception:  # noqa: BLE001 - keep trying whatever happens
                _LOGGER.exception("reconnecting to %s failed", self._entry.title)
            self._reconnect_kick.clear()
            try:
                async with asyncio.timeout(delay):
                    await self._reconnect_kick.wait()
            except TimeoutError:
                delay = min(delay * 2, _RECONNECT_MAX)
            else:
                delay = _RECONNECT_MIN

    async def _async_try_address(self, host: str, port: int, *, verify: bool) -> bool:
        self.client.host, self.client.port = host, port
        try:
            self._reconnect_seeded = await self.async_connect(verify=verify)
        except BraviaTvConnectionError as err:
            _LOGGER.debug("%s:%s: %s", host, port, err)
            return False
        return True

    async def _async_reconnect_once(self) -> bool:
        """One attempt to reach the TV again; True when it is back (or the
        entry is being set up afresh)."""
        data = self._entry.data
        host = data[CONF_HOST]
        hint, self._address_hint = self._address_hint, None
        if hint is not None and hint[0] != host:
            # mDNS says the TV moved. Believe it only if that address proves
            # to be the TV; our stored address is not touched otherwise.
            if await self._async_try_address(hint[0], hint[1], verify=True):
                return await self._async_reconnected()
            hint = None
        port = await async_resolve_port(
            self.hass,
            host,
            data.get(CONF_GRPC_PORT),
            self._entry.options.get(CONF_GRPC_PORT) or None,
            hint=hint[1] if hint is not None else None,
            scan_key=self._entry.entry_id,
        )
        if not port or not await self._async_try_address(host, port, verify=False):
            return False
        return await self._async_reconnected()

    def _persist_address(self) -> set[str]:
        """Store the address the client is connected to, if it is not the
        stored one (a new port after a reboot, an address that proved to be
        the TV). Returns the keys that changed."""
        host, port = self.client.host, self.client.port
        if not isinstance(host, str) or not isinstance(port, int) or port <= 0:
            return set()
        data = self._entry.data
        updates: dict[str, Any] = {}
        if host != data.get(CONF_HOST):
            updates[CONF_HOST] = host
        if port != data.get(CONF_GRPC_PORT):
            updates[CONF_GRPC_PORT] = port
        if updates:
            self.hass.config_entries.async_update_entry(
                self._entry, data={**data, **updates}
            )
        return set(updates)

    async def _async_reconnected(self) -> bool:
        updates = self._persist_address()
        if CONF_HOST in updates or self._schema_signature() != self._entity_schema:
            # Another address (the agent link is bound to the old one), or the
            # TV now advertises other controls (a firmware update): the
            # entities no longer fit, so set the entry up afresh.
            _LOGGER.info("%s is back with changes; reloading", self._entry.title)
            self.hass.config_entries.async_schedule_reload(self._entry.entry_id)
            return True
        self._set_offline(False)
        self._refresh_failures = 0
        if not self._reconnect_seeded:
            # Connected, but the state could not be read (as can happen at
            # start-up too): "off" was only what unreachable meant. Leave the
            # power unknown until the TV pushes it, and take what the cloud
            # knows meanwhile.
            self._state.pop("power", None)
            await self._async_load_cloud(seed_local=True)
        self._start_push()
        self.async_set_updated_data(dict(self._state))
        _LOGGER.info("%s is reachable again", self.device_name)
        await self._async_refresh_app_list()
        return True

    # -- session key renewal ------------------------------------------------
    def _schedule_key_renewal(self, delay: timedelta | None = None) -> None:
        """Renew the Sony session keys at half their life, so the TV's session
        never lapses underneath a working connection and a cloud outage has
        half a day to pass before it could."""
        if self._cancel_key_renewal is not None:
            self._cancel_key_renewal()
            self._cancel_key_renewal = None
        if delay is None:
            creds = self._cloud_credentials() or {}
            expires_at = creds.get("session_keys_expires_at")
            fetched_at = creds.get("session_keys_fetched_at")
            if isinstance(expires_at, int | float):
                if isinstance(fetched_at, int | float) and expires_at > fetched_at:
                    renew_at = fetched_at + (expires_at - fetched_at) / 2
                else:
                    renew_at = expires_at - _KEY_RENEWAL_LEAD.total_seconds()
                delay = timedelta(seconds=max(60.0, renew_at - time.time()))
            else:
                delay = _KEY_RENEWAL_FALLBACK
        _LOGGER.debug("Sony session key renewal in %s", delay)
        self._cancel_key_renewal = async_call_later(
            self.hass, delay, self._async_renew_keys
        )

    async def _async_renew_keys(self, _now: Any = None) -> None:
        self._cancel_key_renewal = None
        creds = self._cloud_credentials()
        device_id = self._cloud_device_id(creds) if creds else None
        if not creds or not device_id:
            return
        try:
            new_creds = await cred.async_refresh_credentials(
                async_get_clientsession(self.hass), creds, device_id
            )
            self.hass.config_entries.async_update_entry(
                self._entry,
                data={
                    **self._entry.data,
                    CONF_GRPC_KEYS: cred.credentials_to_json(new_creds),
                },
            )
            # The keys in use stay good meanwhile: a refused handshake puts
            # them back (see the client's rekey).
            await self._async_with_new_keys(
                partial(
                    self.client.rekey,
                    new_creds["hmac_key"],
                    new_creds.get("key_id"),
                    new_creds.get("session_key"),
                )
            )
        except Exception as err:  # noqa: BLE001 - transient cloud/TV errors
            _LOGGER.warning("Sony session key renewal failed, retrying later: %s", err)
            self._schedule_key_renewal(_KEY_RENEWAL_RETRY)
            return
        _LOGGER.info("Sony session keys renewed in place")
        self._schedule_key_renewal()

    # -- HA TV Agent (companion app) ---------------------------------
    @property
    def agent_online(self) -> bool:
        return bool(self._state.get(AGENT_ONLINE))

    def agent_value(self, block: str, *keys: str) -> Any:
        """A value from an agent block, following ``keys`` into nested dicts."""
        value: Any = self._state.get(agent_path(block))
        for key in keys:
            if not isinstance(value, dict):
                return None
            value = value.get(key)
        return value

    def _stored_agent_fingerprint(self) -> str | None:
        """SHA-256 of the agent certificate this entry is paired with."""
        data = self._entry.data
        fingerprint = agentmod.normalize_fingerprint(data.get(CONF_AGENT_FINGERPRINT))
        if fingerprint is None:
            # Entries from before only the fingerprint was kept.
            cert = agentmod.decode_cert(data.get(CONF_AGENT_CERT))
            fingerprint = agentmod.fingerprint_of(cert) if cert else None
        return fingerprint

    async def async_start_agent(self) -> None:
        """Discover the agent on the TV's host and start following it.

        Best effort and never raises: without an agent the integration is
        unchanged. With one, the entry's stored token is tried first; if there
        is none or it is rejected, pairing runs (local app launch + pairing
        window) as soon as the TV is on. A certificate other than the pinned
        one is never paired with on its own: that takes the user's say-so
        (the "agent identity changed" repair).
        """
        host = self._entry.data.get("host")
        if not host or self._agent_task is not None:
            return
        try:
            client = agentmod.AgentClient(
                async_get_clientsession(self.hass),
                host,
                token=self._entry.data.get(CONF_AGENT_TOKEN),
                fingerprint=self._stored_agent_fingerprint(),
            )
            self.agent_info = await client.async_info()
        except agentmod.AgentFingerprintMismatch as err:
            # Not the agent this entry is paired with: the app was reinstalled
            # (new key pair), or something else answers on its port. Hand it
            # nothing; keep checking whether the agent we know comes back.
            _LOGGER.warning(
                "The HA TV Agent on %s presents a different certificate; "
                "waiting for confirmation before pairing with it",
                host,
            )
            self.agent = client
            self._raise_agent_identity_issue(err.got)
            self._start_agent_loop()
            return
        except Exception as err:  # noqa: BLE001 - absence must never break setup
            _LOGGER.debug("no HA TV Agent on %s: %s", host, err)
            self._schedule_agent_probe()
            return
        self.agent = client
        if client.token and not (self.agent_info.get("pairing") or {}).get(
            "paired", True
        ):
            # An unpaired agent (reinstalled, or unpaired from its screen)
            # takes no token at all, ours included: pair again.
            _LOGGER.info("HA TV Agent on %s is unpaired; pairing", host)
            client.token = None
        info = self.agent_info.get("agent") or {}
        _LOGGER.info(
            "HA TV Agent %s found on %s (contract %s)",
            info.get("version"),
            host,
            info.get("contract"),
        )
        self._start_agent_loop()
        self._update_agent_version_issue()
        if self.agent_update_checks:
            await self.async_check_agent_update()
            self._cancel_agent_manifest = async_track_time_interval(
                self.hass, self.async_check_agent_update, _AGENT_MANIFEST_INTERVAL
            )

    def _start_agent_loop(self) -> None:
        self._agent_task = self._entry.async_create_background_task(
            self.hass, self._async_agent_loop(), name="bravia_tv_agent"
        )

    def _schedule_agent_probe(self) -> None:
        """Keep looking for an agent that is not (yet) answering."""
        if self._agent_task is not None:
            return

        async def probe_later() -> None:
            await asyncio.sleep(_AGENT_PROBE_INTERVAL)
            self._agent_task = None
            await self.async_start_agent()

        self._agent_task = self._entry.async_create_background_task(
            self.hass, probe_later(), name="bravia_tv_agent_probe"
        )

    @callback
    def _update_agent_permission_issue(self) -> None:
        """Raise a repair while the agent lacks a grant; clear it once granted."""
        issue_id = f"agent_permissions_{self._entry.entry_id}"
        missing = agentmod.missing_permissions(self.agent_info)
        if missing:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="agent_permissions",
                translation_placeholders={
                    "name": self.device_name,
                    "missing": ", ".join(missing),
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    @callback
    def _maybe_recheck_agent_permissions(self) -> None:
        """Look at /v1/info again when the agent sends news while one of its
        permissions is reported missing.

        A grant on the TV shows in the agent's state (the reader that needed
        it starts), but /v1/info is otherwise read only when the link
        connects, so the repair would outlive the grant until the next
        reconnect."""
        if self.agent is None or not agentmod.missing_permissions(self.agent_info):
            return
        now = time.monotonic()
        if now - self._agent_permissions_checked < _AGENT_PERMISSION_RECHECK:
            return
        self._agent_permissions_checked = now
        self._entry.async_create_background_task(
            self.hass, self.async_agent_refresh_info(), name="bravia_tv_agent_info"
        )

    async def async_agent_refresh_info(self) -> None:
        """Re-read /v1/info (permissions, pairing) and update the repair."""
        if self.agent is None:
            return
        try:
            self.agent_info = await self.agent.async_info()
        except agentmod.AgentError:
            return
        self._update_agent_permission_issue()
        self._update_agent_version_issue()

    @property
    def agent_update_checks(self) -> bool:
        """Whether the user lets the integration check for agent updates."""
        return bool(
            self._entry.options.get(
                CONF_AGENT_UPDATE_CHECKS, DEFAULT_AGENT_UPDATE_CHECKS
            )
        )

    @callback
    def _update_agent_version_issue(self) -> None:
        """Raise a repair while the agent is older than this integration needs."""
        issue_id = f"agent_outdated_{self._entry.entry_id}"
        installed = self.agent_version
        outdated = False
        if installed:
            try:
                outdated = AwesomeVersion(installed) < AwesomeVersion(AGENT_MIN_VERSION)
            except AwesomeVersionException:
                outdated = False
        if outdated:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="agent_outdated",
                translation_placeholders={
                    "name": self.device_name,
                    "installed": str(installed),
                    "required": AGENT_MIN_VERSION,
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        # An agent speaking a later contract than this integration knows.
        contract_id = f"agent_contract_{self._entry.entry_id}"
        contract = agentmod.contract_of(self.agent_info)
        if contract is not None and contract > agentmod.CONTRACT:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                contract_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="agent_contract",
                translation_placeholders={
                    "name": self.device_name,
                    "contract": str(contract),
                    "supported": str(agentmod.CONTRACT),
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, contract_id)

    @property
    def agent_version(self) -> str | None:
        version = (self.agent_info.get("agent") or {}).get("version")
        return version if isinstance(version, str) else None

    async def async_check_agent_update(self, _now: Any = None) -> None:
        """Read the paired release's manifest; never raises. Does nothing when
        the user turned agent update checks off."""
        if not self.agent_update_checks:
            self.agent_latest = None
            return
        url = (
            self._entry.options.get(CONF_AGENT_MANIFEST_URL)
            or DEFAULT_AGENT_MANIFEST_URL
        )
        try:
            self.agent_latest = await agentmod.async_fetch_manifest(
                async_get_clientsession(self.hass), url
            )
        except agentmod.AgentError as err:
            _LOGGER.debug("agent release manifest unavailable: %s", err)
            return
        self.async_set_updated_data(dict(self._state))

    async def async_agent_install_update(self) -> None:
        """Stage the manifest's APK on the agent and open its updater on the TV,
        which downloads, verifies and asks for the on-screen confirmation."""
        if self.agent is None or not self.agent_latest:
            raise HomeAssistantError("No agent update available")
        latest = self.agent_latest
        try:
            await self.agent.async_stage_update(
                str(latest["url"]),
                str(latest.get("sha256") or ""),
                str(latest.get("version") or ""),
            )
        except agentmod.AgentError as err:
            raise HomeAssistantError(
                f"Could not stage the agent update: {err}"
            ) from err
        if self.cloud_supports(_AGENT_DEEP_LINK, "post"):
            await self.async_cloud_command(
                _AGENT_DEEP_LINK,
                [
                    cloud.post_command(
                        _AGENT_DEEP_LINK,
                        {
                            "package_name": agentmod.AGENT_PACKAGE,
                            "uri": agentmod.UPDATE_DEEP_LINK,
                        },
                    )
                ],
            )
        else:
            await self.async_set_field(_AGENT_APP_PATH, agentmod.AGENT_PACKAGE)

    @property
    def agent_expected(self) -> bool:
        """Whether this TV has an agent: one answered, or one was paired before
        (a token is stored). Agent entities exist whenever this holds, so a
        setup while the TV is in standby (agent unreachable) keeps them; they
        are unavailable until the agent's stream is up."""
        return self.agent is not None or bool(self._entry.data.get(CONF_AGENT_TOKEN))

    # -- picture settings over REST (relayed by the agent) -------------------
    @property
    def rest_writable(self) -> bool:
        """Picture settings are writable when the IP-control key is set."""
        return bool(self.applied_rest_options[0])

    def picture_watch(self) -> list[str]:
        """Targets with an enabled picture entity: what the agent polls at
        short intervals."""
        registry = er.async_get(self.hass)
        root = self._entry.unique_id or self._entry.entry_id
        prefix = f"{root}_agent_picture_"
        return sorted(
            e.unique_id[len(prefix) :]
            for e in er.async_entries_for_config_entry(registry, self._entry.entry_id)
            if e.unique_id.startswith(prefix) and e.disabled_by is None
        )

    async def _async_agent_sync_rest(self) -> None:
        """Bring the agent in line with the options: refresh settings and the
        IP-control key. Called on every agent connection; never raises."""
        if self.agent is None:
            return
        psk, poll_s, event_refresh = rest_options(self._entry.options)
        try:
            await self.agent.async_picture_config(
                poll_s, event_refresh, self.picture_watch()
            )
            auth = self.agent_value("rest", "auth")
            if psk and (not self._rest_psk_sent or auth != "psk"):
                accepted = await self.agent.async_set_psk(psk)
                self._rest_psk_sent = True
                if not accepted:
                    _LOGGER.warning(
                        "the TV rejected the IP control key for %s", self.device_name
                    )
            elif not psk and auth not in (None, "none"):
                await self.agent.async_forget_rest_auth()
        except agentmod.AgentUnauthorized:
            raise
        except agentmod.AgentError as err:
            # Older agents (no REST endpoints) answer 404: nothing to sync.
            _LOGGER.debug("agent REST sync: %s", err)
        except Exception:  # noqa: BLE001 - never let the sync end the stream
            _LOGGER.exception("agent REST sync failed")
        await self._async_send_ambient_signal()

    async def async_agent_resync_rest(self) -> None:
        """Re-send the refresh settings (options changed in place)."""
        if self.agent is not None and self.agent_online:
            try:
                await self._async_agent_sync_rest()
            except agentmod.AgentError as err:
                _LOGGER.debug("agent REST resync: %s", err)

    async def async_set_picture(self, target: str, value: str) -> None:
        """Write a picture target through the agent; raises a translated error."""
        await self._async_rest_write(
            self._require_agent().async_set_picture(target, value)
        )

    async def async_set_power_saving(self, mode: str) -> None:
        await self._async_rest_write(self._require_agent().async_set_power_saving(mode))

    def _require_agent(self) -> agentmod.AgentClient:
        if self.agent is None or not self.agent_online:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="agent_offline",
                translation_placeholders={"name": self.device_name},
            )
        return self.agent

    async def _async_rest_write(self, request: Any) -> None:
        try:
            await request
        except agentmod.AgentRequestError as err:
            key = {
                "rest_unauthorized": "rest_key_rejected",
                "rest_unavailable": "rest_unavailable",
            }.get(err.code, "picture_write_refused")
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=key,
                translation_placeholders={"name": self.device_name, "code": err.code},
            ) from err
        except agentmod.AgentError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="agent_offline",
                translation_placeholders={"name": self.device_name},
            ) from err

    async def async_notify(
        self,
        message: str,
        title: str | None = None,
        icon: str | None = None,
        duration: int | None = None,
    ) -> None:
        """Show a message on the TV through the agent; raises a translated error."""
        agent = self._require_agent()
        try:
            result = await agent.async_notify(
                message, title, duration_s=duration, icon=icon
            )
        except agentmod.AgentRequestError as err:
            if err.status == 404:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="notify_needs_agent_update",
                    translation_placeholders={
                        "name": self.device_name,
                        "required": AGENT_VERSION,
                    },
                ) from err
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="agent_offline",
                translation_placeholders={"name": self.device_name},
            ) from err
        except agentmod.AgentError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="agent_offline",
                translation_placeholders={"name": self.device_name},
            ) from err
        if result.get("state") == "notification":
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="notify_no_overlay",
                translation_placeholders={"name": self.device_name},
            )

    # ---- dashboards on the TV ----------------------------------------------

    def _dashboard_error(self, key: str, **placeholders: str) -> HomeAssistantError:
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={"name": self.device_name, **placeholders},
        )

    async def async_show_dashboard(
        self,
        path: str,
        *,
        mode: str = "full",
        position: str | None = None,
        size: int | None = None,
        duration: int | None = None,
        kiosk: bool | None = None,
    ) -> None:
        """Show a Home Assistant dashboard on the TV through the agent."""
        agent = self._require_agent()
        try:
            url = dashboards.dashboard_url(self.hass, path)
        except dashboards.DashboardPathError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="dashboard_invalid_path",
                translation_placeholders={"path": path},
            ) from err
        except dashboards.NoURLAvailableError as err:
            raise self._dashboard_error("dashboard_no_url") from err
        token, expires_in = await dashboards.async_access_token(
            self.hass, interactive=dashboards.interactive_mode(mode)
        )
        try:
            result = await agent.async_dashboard_open(
                url,
                token,
                expires_in,
                mode=mode,
                position=position if mode == "overlay" else None,
                size=size if mode == "overlay" else None,
                duration_s=duration,
                kiosk=kiosk,
            )
        except agentmod.AgentRequestError as err:
            if err.status == 404:
                raise self._dashboard_error(
                    "dashboard_needs_agent_update", required=AGENT_VERSION
                ) from err
            raise self._dashboard_error("dashboard_failed") from err
        except agentmod.AgentError as err:
            raise self._dashboard_error("agent_offline") from err
        state = result.get("state")
        if state == "no_permission":
            raise self._dashboard_error("dashboard_no_overlay")
        if state != "shown":
            raise self._dashboard_error("dashboard_failed")
        # From here until it closes or times out, the page may be handed
        # fresh tokens.
        self._dashboard_session = await dashboards.async_open_session(
            self.hass, self._entry.entry_id, mode, duration
        )
        self._dashboard_refusal_logged = False

    async def async_close_dashboard(self) -> None:
        """Close the dashboard showing on the TV, if any."""
        agent = self._require_agent()
        try:
            await agent.async_dashboard_close()
        except agentmod.AgentRequestError as err:
            if err.status == 404:
                raise self._dashboard_error(
                    "dashboard_needs_agent_update", required=AGENT_VERSION
                ) from err
            raise self._dashboard_error("dashboard_failed") from err
        except agentmod.AgentError as err:
            raise self._dashboard_error("agent_offline") from err
        await self._async_end_dashboard_session()

    async def _async_end_dashboard_session(self) -> None:
        self._dashboard_session = None
        await dashboards.async_close_session(self.hass, self._entry.entry_id)

    @callback
    def _dashboard_session_current(
        self, block: dict[str, Any]
    ) -> dict[str, Any] | None:
        """The session of the dashboard this integration opened, while it is
        still showing; ends it once it ran out or the TV reports it closed."""
        session = self._dashboard_session
        if session is None:
            return None
        opened = session.get("opened")
        settled = (
            isinstance(opened, int | float)
            and time.time() - opened > dashboards.SESSION_SETTLE_S
        )
        if dashboards.session_alive(session) and not (
            block.get("showing") is False and settled
        ):
            return session
        self._dashboard_session = None
        self.hass.async_create_task(
            dashboards.async_close_session(self.hass, self._entry.entry_id),
            name="bravia_tv_dashboard_session_end",
        )
        return None

    @callback
    def _maybe_send_dashboard_token(self) -> None:
        """The dashboard page asked for a token: send a fresh one (once).

        Only for a dashboard this integration opened and that is still
        showing. The request arrives from the far end of the agent link; a
        token is a Home Assistant credential, so the link asking is not
        enough to get one."""
        block = self._state.get(agent_path("dashboard"))
        if not isinstance(block, dict):
            return
        session = self._dashboard_session_current(block)
        if not block.get("token_needed"):
            return
        if session is None:
            if not self._dashboard_refusal_logged:
                self._dashboard_refusal_logged = True
                _LOGGER.warning(
                    "The HA TV Agent on %s asked for a dashboard token, but no "
                    "dashboard opened from Home Assistant is showing; none sent",
                    self.device_name,
                )
            return
        task = self._dashboard_token_task
        if (task is not None and not task.done()) or self.agent is None:
            return
        # The flag stays up until the agent's next state event after it got
        # the token; don't answer the same request twice.
        if time.monotonic() - self._dashboard_token_sent < _DASHBOARD_TOKEN_RESEND_S:
            return
        self._dashboard_token_task = self.hass.async_create_background_task(
            self._async_send_dashboard_token(session),
            "bravia_tv_grpc dashboard token",
        )

    async def _async_send_dashboard_token(self, session: dict[str, Any]) -> None:
        try:
            token, expires_in = await dashboards.async_access_token(
                self.hass,
                interactive=dashboards.interactive_mode(session.get("mode")),
            )
            if self.agent is not None:
                await self.agent.async_dashboard_token(token, expires_in)
                self._dashboard_token_sent = time.monotonic()
        except (agentmod.AgentError, HomeAssistantError) as err:
            _LOGGER.debug("Could not send a dashboard token to the agent: %s", err)

    # ---- picture profiles (backup/restore for manual calibration) ----------

    def _current_picture_targets(self) -> dict:
        targets = self.agent_value("picture", "targets")
        return targets if isinstance(targets, dict) else {}

    def _current_hdr_class(self) -> str:
        """The video's current dynamic-range class ("sdr", "hdr10", "dolby_vision"
        …); no signal counts as "sdr". The TV keeps separate picture values per
        class, so a profile is tied to the class it was captured in."""
        return str(_hdr_type(self._state.get(_SIGNAL_VIDEO)) or "sdr").lower()

    def _grpc_brightness(self) -> str | None:
        """Current brightness from the authoritative gRPC state, as a string.

        Brightness is a gRPC-owned setting (live-pushed); its REST mirror lags,
        so a profile must take it from here, not from the REST targets."""
        value = self._state.get(picture_profiles.GRPC_BRIGHTNESS_PATH)
        if value is None:
            return None
        try:
            return str(int(float(value)))
        except (TypeError, ValueError):
            return None

    def _capture_current_picture(self) -> tuple[str | None, dict[str, str]]:
        """Capture the picture state for a profile: REST targets from the agent,
        with the gRPC-owned mode and brightness taken from the live gRPC state
        (whose REST mirror lags behind remote/menu changes)."""
        mode, settings = picture_profiles.capture(self._current_picture_targets())
        grpc_mode = self._state.get(picture_profiles.GRPC_MODE_PATH)
        if isinstance(grpc_mode, str) and grpc_mode:
            mode = grpc_mode
        brightness = self._grpc_brightness()
        if brightness is not None:
            settings["brightness"] = brightness
        return mode, settings

    def _profile_fits_range(self, name: str) -> bool:
        """Whether a saved profile belongs to the dynamic range playing now
        (SDR / HDR10 / Dolby Vision); profiles from before the range stamp fit
        every range."""
        saved = (self._profile_meta.get(name) or {}).get("dynamic_range")
        return not saved or saved == self._current_hdr_class()

    @property
    def picture_profile_names(self) -> list[str]:
        """The profiles for the current dynamic range (the dropdown's options;
        rebuilt as the range changes)."""
        return [n for n in self._profile_names if self._profile_fits_range(n)]

    @property
    def selected_picture_profile(self) -> str | None:
        """The chosen profile, while it fits the current range (it comes back
        when the range does)."""
        name = self._selected_profile
        return name if name and self._profile_fits_range(name) else None

    def _choose_profile(self, name: str | None) -> None:
        self._selected_profile = name
        choices = self.hass.data.setdefault(_DATA_PROFILE_CHOICE, {})
        if name is None:
            choices.pop(self._entry.entry_id, None)
        else:
            choices[self._entry.entry_id] = name
        self._reset_restore_target()

    async def async_select_picture_profile(self, name: str) -> None:
        self._choose_profile(name)
        self.async_set_updated_data(dict(self._state))

    # The restore target ("Restore to picture mode")

    def restore_mode_candidates(self) -> list[str]:
        """The picture modes the TV offers right now (REST pictureMode)."""
        info = self._current_picture_targets().get(picture_profiles.MODE_TARGET)
        if not isinstance(info, dict):
            return []
        return [
            str(c["value"])
            for c in info.get("candidates") or []
            if isinstance(c, dict) and c.get("value")
        ]

    def _reset_restore_target(self) -> None:
        """Point the restore target at the chosen profile's own picture mode,
        or "From saved profile" when it has none or the TV doesn't offer it."""
        name = self._selected_profile
        mode = (
            (self._profile_meta.get(name) or {}).get("picture_mode") if name else None
        )
        self._restore_target = mode if mode in self.restore_mode_candidates() else None

    @property
    def restore_target(self) -> str | None:
        """The effective target: a mode the TV offers now, else None ("From
        saved profile")."""
        target = self._restore_target
        return target if target in self.restore_mode_candidates() else None

    async def async_set_restore_target(self, mode: str | None) -> None:
        self._restore_target = mode
        self.async_set_updated_data(dict(self._state))

    def _resolve_picture_mode(self, value: str) -> str:
        """A picture mode the TV offers now, given as its value
        (``customForPro2``) or label ("Custom for Pro 2")."""
        wanted = value.strip()
        for mode in self.restore_mode_candidates():
            if (
                wanted == mode
                or wanted.casefold() == friendly_enum_label(mode).casefold()
            ):
                return mode
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="picture_mode_unavailable",
            translation_placeholders={"name": self.device_name, "mode": value},
        )

    @property
    def profile_name_input(self) -> str:
        return self._profile_name_input

    async def async_set_profile_name_input(self, value: str) -> None:
        """Hold the name typed in the New profile name text box."""
        self._profile_name_input = value.strip()
        self.async_set_updated_data(dict(self._state))

    async def async_save_picture_profile_from_input(self) -> dict:
        """Save the current settings under the typed name (the Save button)."""
        name = self._profile_name_input.strip()
        if not name:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_profile_name_required",
            )
        result = await self.async_save_picture_profile(name)
        # Clear the box so the next save starts fresh; the saved name is now
        # selected in the dropdown.
        self._profile_name_input = ""
        self.async_set_updated_data(dict(self._state))
        return result

    async def async_delete_selected_picture_profile(self) -> dict:
        """Delete the profile chosen in the select (the Delete button)."""
        if not self.selected_picture_profile:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_profile_none_selected",
                translation_placeholders={"name": self.device_name},
            )
        return await self.async_delete_picture_profile(self.selected_picture_profile)

    def _resolve_profile_slug(self) -> str:
        """The persisted name of this TV's profile folder, or a fresh one.

        Seeded from the TV's friendly name and disambiguated against the other
        config entries' folders (so two same-named TVs get e.g. ``base`` and
        ``base-2``), then persisted so it never drifts with an IP or name change."""
        existing = self.config_entry.data.get(CONF_PROFILE_SLUG)
        if existing:
            return existing
        base = slugify(self.device_name) or (
            self.config_entry.unique_id or self.config_entry.entry_id
        )
        taken = {
            entry.data.get(CONF_PROFILE_SLUG)
            for entry in self.hass.config_entries.async_entries(DOMAIN)
            if entry.entry_id != self.config_entry.entry_id
        }
        slug, suffix = base, 2
        while slug in taken:
            slug = f"{base}-{suffix}"
            suffix += 1
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_PROFILE_SLUG: slug},
        )
        return slug

    async def _load_profiles(self) -> None:
        """Refresh the cached profile names and per-profile metadata."""
        data = await self._picture_profiles.all()
        self._profile_names = sorted(data)
        self._profile_meta = {
            name: {
                "picture_mode": profile.get("picture_mode"),
                "dynamic_range": profile.get("hdr_class"),
                "model": profile.get("model"),
                "settings": len(profile.get("settings", {})),
                "created": profile.get("created"),
            }
            for name, profile in data.items()
        }

    async def _refresh_profile_names(self) -> None:
        await self._load_profiles()
        if self._selected_profile not in self._profile_names:
            # The chosen profile is gone (deleted, or its file removed): no
            # other one takes its place on its own.
            self._choose_profile(None)
        # Keep the signature current so our own write doesn't look like an
        # external change on the next scan tick.
        self._profiles_signature = await self._picture_profiles.async_signature()
        self.async_set_updated_data(dict(self._state))

    async def _async_scan_profiles(self, _now: datetime | None = None) -> None:
        """Re-read the profile folder if it changed on disk (external edits)."""
        signature = await self._picture_profiles.async_signature()
        if signature == self._profiles_signature:
            return
        self._profiles_signature = signature
        await self._refresh_profile_names()

    @property
    def selected_picture_profile_details(self) -> dict[str, Any] | None:
        """Metadata of the selected profile (for the select's attributes):
        the one the select shows, so none while it is hidden by the range."""
        name = self.selected_picture_profile
        return self._profile_meta.get(name) if name else None

    async def _async_fresh_picture_targets(self) -> None:
        """Have the agent read the picture settings again before they are
        captured.

        What Home Assistant holds is the agent's last read, up to a poll
        interval old: a backup taken right after adjusting the picture with
        the remote would otherwise store the values from before. Best effort:
        if the agent cannot be asked, the last read is used."""
        agent = self.agent
        if agent is None:
            return
        self._agent_document_event.clear()
        try:
            await agent.async_picture_refresh()
        except agentmod.AgentError as err:
            _LOGGER.debug("picture refresh before a capture: %s", err)
            return
        try:
            async with asyncio.timeout(_PICTURE_FRESH_WAIT):
                await self._agent_document_event.wait()
        except TimeoutError:
            pass  # no event: nothing changed since the last read

    def _snapshot_profile(self) -> dict[str, Any] | None:
        """The TV's current picture settings as a profile document, or None
        when there are none to capture."""
        mode, settings = self._capture_current_picture()
        if not settings:
            return None
        return {
            "created": dt_util.utcnow().isoformat(),
            "picture_mode": mode,
            "hdr_class": self._current_hdr_class(),
            # Recorded so a shared profile says which TV model it came from.
            "model": self.config_entry.data.get(CONF_MODEL),
            "model_id": self.config_entry.data.get(CONF_MODEL_ID),
            "settings": settings,
        }

    async def async_save_picture_profile(self, name: str) -> dict:
        """Snapshot the current picture settings as a named profile."""
        name = name.strip()
        if not picture_profiles.is_valid_profile_name(name):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_profile_invalid_name",
                translation_placeholders={"name": name},
            )
        if self.agent is None or not self.agent_value("rest", "available"):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_rest_unavailable",
                translation_placeholders={"name": self.device_name},
            )
        await self._async_fresh_picture_targets()
        profile = self._snapshot_profile()
        if profile is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_rest_unavailable",
                translation_placeholders={"name": self.device_name},
            )
        mode, hdr_class = profile["picture_mode"], profile["hdr_class"]
        model, settings = profile["model"], profile["settings"]
        await self._picture_profiles.put(name, profile)
        await self._refresh_profile_names()
        self._choose_profile(name)
        self.async_set_updated_data(dict(self._state))
        return {
            "name": name,
            "picture_mode": mode,
            "hdr_class": hdr_class,
            "model": model,
            "count": len(settings),
        }

    async def async_restore_picture_profile(
        self, name: str, force: bool = False, picture_mode: str | None = None
    ) -> dict:
        """Write a saved profile back to the TV; returns applied/failed.

        ``picture_mode`` restores into that mode (value or label, one the TV
        offers now) instead of the profile's own, e.g. a calibration saved in
        Custom for Pro 1 into Custom for Pro 2. Settings the target mode
        doesn't have come back in ``failed``.

        Refuses if the profile's dynamic-range class (SDR/HDR/Dolby Vision) does
        not match what is playing now, since the TV keeps separate picture values
        per class — restoring across classes would write the wrong set. Pass
        ``force`` to do it anyway (e.g. to copy a calibration across classes)."""
        profile = await self._picture_profiles.get(name)
        if profile is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_profile_unknown",
                translation_placeholders={"name": name},
            )
        agent = self._require_agent()
        target_mode = self._resolve_picture_mode(picture_mode) if picture_mode else None
        if not self.agent_value("rest", "write_authorized"):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_write_unauthorized",
                translation_placeholders={"name": self.device_name},
            )
        saved_class = profile.get("hdr_class")
        current_class = self._current_hdr_class()
        if not force and saved_class and saved_class != current_class:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_profile_range_mismatch",
                translation_placeholders={
                    "name": name,
                    "saved": saved_class,
                    "current": current_class,
                },
            )
        targets = self._current_picture_targets()
        auto_lum = targets.get(picture_profiles.AUTO_LUMINANCE_TARGET, {})
        auto_on = isinstance(auto_lum, dict) and auto_lum.get("value") not in (
            None,
            "off",
        )
        saved_mode = profile.get("picture_mode")
        mode = target_mode or saved_mode
        offered = self.restore_mode_candidates()
        if mode and offered and mode not in offered:
            # Say so before anything is written, not as a failed write after.
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_mode_unavailable",
                translation_placeholders={"name": self.device_name, "mode": mode},
            )
        stored = profile.get("settings", {})
        backup: str | None = None
        try:
            if mode:
                await agent.async_set_picture(picture_profiles.MODE_TARGET, mode)
            # A restore overwrites the mode's settings for good. Keep what
            # was there, so one press of Restore can be taken back: the
            # values of the mode about to be written, read afresh now that
            # the TV is in it.
            backup = await self._async_backup_before_restore(name)
            # Brightness is gRPC-owned: write it over gRPC, not the REST batch
            # (the REST brightness mirror is unreliable). Everything else is a
            # REST target.
            settings = [
                {"target": t, "value": v}
                for t, v in stored.items()
                if t not in picture_profiles.GRPC_OWNED_REST_TARGETS
                and t not in picture_profiles.PROFILE_EXCLUDED
            ]
            result = await self._restore_write(agent, settings)
        except agentmod.AgentRequestError as err:
            # The agent answered, with a refusal: say which, instead of
            # calling it offline.
            key = {
                "rest_unauthorized": "rest_key_rejected",
                "rest_unavailable": "rest_unavailable",
            }.get(err.code, "picture_write_refused")
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=key,
                translation_placeholders={"name": self.device_name, "code": err.code},
            ) from err
        except agentmod.AgentError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="agent_offline",
                translation_placeholders={"name": self.device_name},
            ) from err
        applied = result.get("applied") or 0
        failed = result.get("failed") or 0
        if "brightness" in stored:
            try:
                brightness = int(float(stored["brightness"]))
                await self.async_set_field(
                    picture_profiles.GRPC_BRIGHTNESS_PATH, brightness
                )
                applied += 1
            except (HomeAssistantError, TypeError, ValueError):
                failed += 1
        # Ambient-brightness clash (Option A): a restore sets a new brightness
        # baseline, so any lux->brightness curve the learner has learnt for this
        # picture mode is now stale. If the learner is enabled, reset that mode's
        # curve so it relearns from the restored baseline. We pass the restored
        # mode explicitly (``{"mode": ...}``): the agent otherwise falls back to
        # its own cached current mode, which may still lag the just-written mode,
        # so being explicit targets the right curve deterministically. When the
        # profile carries no mode (a subset profile), the mode was not switched,
        # so an empty body correctly resets whatever mode is current. Best effort:
        # never fail the restore over it. Nothing ambient is stored in the
        # profile. False when the learner is off or the agent lacks it.
        ambient_reset = False
        if self.agent_value("ambient", "enabled") is True:
            try:
                await self.async_ambient("reset", {"mode": mode} if mode else {})
                ambient_reset = True
            except HomeAssistantError:
                ambient_reset = False
        profile_model = profile.get("model")
        return {
            "name": name,
            "picture_mode": mode,
            "saved_picture_mode": saved_mode,
            "hdr_class": current_class,
            "model": profile_model,
            # Soft signal (not a block): the profile was made on another model,
            # so some targets may not apply (they come back in `failed`).
            "model_mismatch": bool(
                profile_model
                and profile_model != self.config_entry.data.get(CONF_MODEL)
            ),
            "applied": applied,
            "failed": failed,
            "auto_luminance_on": auto_on,
            "ambient_reset": ambient_reset,
            # The profile holding what the restore overwrote (None when the
            # previous settings could not be read).
            "backup": backup,
            "results": result.get("results"),
        }

    async def _async_backup_before_restore(self, restoring: str) -> str | None:
        """Save the settings a restore is about to overwrite as the "Before
        last restore" profile; returns its name, or None if they could not be
        read. Restoring that profile swaps the two, so it undoes and redoes.
        Never fails the restore."""
        await self._async_fresh_picture_targets()
        profile = self._snapshot_profile()
        if profile is None:
            _LOGGER.warning(
                "Could not read %s's current picture settings to back them up "
                "before restoring %s",
                self.device_name,
                restoring,
            )
            return None
        try:
            await self._picture_profiles.put(picture_profiles.BACKUP_NAME, profile)
        except OSError as err:
            _LOGGER.warning("Could not write the pre-restore backup: %s", err)
            return None
        await self._refresh_profile_names()
        return picture_profiles.BACKUP_NAME

    async def _restore_write(self, agent, settings: list[dict]) -> dict:
        """Write a profile's REST settings, preferring the agent's batch endpoint
        and falling back to per-setting writes on an older agent (one without
        ``/v1/picture/batch``, which answers 404). Keeps restore working across
        the window where the integration is updated before the agent."""
        try:
            return await agent.async_picture_batch(settings)
        except agentmod.AgentRequestError as err:
            if err.status != 404:
                raise
        applied = 0
        failed = 0
        results: list[dict] = []
        for item in settings:
            try:
                await agent.async_set_picture(item["target"], item["value"])
                applied += 1
                results.append({"target": item["target"], "ok": True})
            except agentmod.AgentError:
                failed += 1
                results.append({"target": item["target"], "ok": False})
        return {"applied": applied, "failed": failed, "results": results}

    async def async_restore_selected_picture_profile(self) -> dict:
        """Restore the profile chosen in the select entity (the restore button),
        into the picture mode chosen in "Restore to picture mode"."""
        name = self.selected_picture_profile
        if not name:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_profile_none_selected",
                translation_placeholders={"name": self.device_name},
            )
        return await self.async_restore_picture_profile(
            name, picture_mode=self.restore_target
        )

    async def async_delete_picture_profile(self, name: str) -> dict:
        removed = await self._picture_profiles.delete(name)
        if not removed:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_profile_unknown",
                translation_placeholders={"name": name},
            )
        await self._refresh_profile_names()
        return {"name": name, "removed": True}

    async def async_list_picture_profiles(self) -> dict:
        data = await self._picture_profiles.all()
        return {
            "profiles": {
                n: {
                    "created": p.get("created"),
                    "picture_mode": p.get("picture_mode"),
                    "count": len(p.get("settings", {})),
                }
                for n, p in data.items()
            }
        }

    async def async_compare_picture_profile(
        self, name: str, other: str | None = None
    ) -> dict:
        """Diff a profile against another profile, or against the current TV."""
        profile = await self._picture_profiles.get(name)
        if profile is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picture_profile_unknown",
                translation_placeholders={"name": name},
            )
        a = profile.get("settings", {})
        if other is None:
            await self._async_fresh_picture_targets()
            _, b = self._capture_current_picture()
            other_label = "current"
        else:
            op = await self._picture_profiles.get(other)
            if op is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="picture_profile_unknown",
                    translation_placeholders={"name": other},
                )
            b = op.get("settings", {})
            other_label = other
        return {"a": name, "b": other_label, "differences": picture_profiles.diff(a, b)}

    async def async_agent_media_command(
        self, action: str, position_ms: int | None = None
    ) -> bool:
        """Try the agent's local media-session transport; True if it handled it.

        Returns False -- so the caller falls back to the Sony cloud -- when the
        agent is offline, has no controllable session (e.g. live TV), or errors
        (including an older agent without the endpoint)."""
        if self.agent is None or not self.agent_online:
            return False
        # Only control the session that belongs to the foreground app: a stale
        # background session (e.g. a paused app left behind) must not be hit.
        # The TV reports the foreground package in system_setting.application.
        foreground = self._state.get("system_setting.application")
        session_app = self.agent_value("media", "app")
        if foreground and session_app and foreground != session_app:
            return False
        try:
            result = await self.agent.async_media_command(action, position_ms)
        except agentmod.AgentError:
            return False
        return bool(result and result.get("ok"))

    async def async_find_remote(self) -> None:
        """Make the remote beep through the agent; raises a translated error."""
        agent = self._require_agent()
        try:
            state = await agent.async_find_remote()
        except agentmod.AgentRequestError as err:
            if err.status != 404:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="remote_finder_failed",
                    translation_placeholders={"name": self.device_name},
                ) from err
            # An agent from before Find remote: it doesn't know the endpoint.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="remote_finder_needs_agent_update",
                translation_placeholders={
                    "name": self.device_name,
                    "required": AGENT_VERSION,
                },
            ) from err
        except agentmod.AgentError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="agent_offline",
                translation_placeholders={"name": self.device_name},
            ) from err
        if state in ("ringing", "found"):
            return
        key = {
            "unsupported": "remote_finder_unsupported",
            "no_remote": "remote_finder_no_remote",
            "no_permission": "remote_finder_no_permission",
        }.get(state, "remote_finder_failed")
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={"name": self.device_name},
        )

    async def async_ambient(self, sub: str, body: dict[str, Any]) -> None:
        """Ambient brightness change on the agent; raises a translated error.
        The new status is applied at once (it also arrives on the stream)."""
        agent = self._require_agent()
        try:
            status = await agent.async_ambient(sub, body)
        except agentmod.AgentRequestError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ambient_refused",
                translation_placeholders={"name": self.device_name, "code": err.code},
            ) from err
        except agentmod.AgentError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="agent_offline",
                translation_placeholders={"name": self.device_name},
            ) from err
        if isinstance(status, dict):
            self._state[agent_path("ambient")] = status
            self.async_set_updated_data(dict(self._state))

    async def _async_send_ambient_signal(self) -> None:
        """Tell the agent the video's dynamic range class, so ambient
        brightness only runs on SDR. Older agents answer 404; never raises."""
        if self.agent is None or not self.agent_online:
            return
        try:
            await self.agent.async_ambient(
                "context", {"signal": self._last_hdr_type or "sdr"}
            )
        except agentmod.AgentUnauthorized:
            raise
        except agentmod.AgentError as err:
            _LOGGER.debug("ambient signal hint: %s", err)
        except Exception:  # noqa: BLE001 - a hint must never end the stream
            _LOGGER.exception("ambient signal hint failed")

    def _hdr_changed(self, value: Any) -> bool:
        """True when the video's dynamic range class changes (SDR ↔ HDR10 ↔
        Dolby Vision …). No video signal counts as SDR: the TV uses its SDR
        picture values whenever nothing HDR is playing (verified live: HDR10 →
        no signal switched gamma back to the SDR value). So HDR → none and
        none → HDR count, SDR → none → SDR does not, and resolution or
        frame-rate changes alone never do."""
        cls = str(_hdr_type(value) or "sdr").lower()
        changed = cls != self._last_hdr_type
        self._last_hdr_type = cls
        return changed

    @callback
    def _schedule_picture_refresh(
        self, delay: float = _PICTURE_REFRESH_DEBOUNCE
    ) -> None:
        """Debounced re-read after a picture-set change seen on gRPC."""
        if not self.applied_rest_options[2] or self.agent is None:
            return
        if self._cancel_picture_refresh is not None:
            self._cancel_picture_refresh()

        @callback
        def _fire(_now: Any) -> None:
            self._cancel_picture_refresh = None
            if self.agent is not None and self.agent_online:
                self.hass.async_create_task(
                    self._async_picture_refresh(), name="bravia_tv_picture_refresh"
                )

        self._cancel_picture_refresh = async_call_later(self.hass, delay, _fire)

    async def _async_picture_refresh(self) -> None:
        try:
            if self.agent is not None:
                await self.agent.async_picture_refresh()
        except agentmod.AgentError as err:
            _LOGGER.debug("agent picture refresh: %s", err)

    @callback
    def _update_rest_issues(self) -> None:
        """Repairs for the picture channel: a key the TV refuses, and IP
        control that stays unreachable."""
        rest = self.agent_value("rest")
        if not isinstance(rest, dict):
            return
        rejected_id = f"rest_key_rejected_{self._entry.entry_id}"
        if (
            self.applied_rest_options[0]
            and rest.get("auth") == "psk"
            and rest.get("write_authorized") is False
        ):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                rejected_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="rest_key_rejected",
                translation_placeholders={"name": self.device_name},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, rejected_id)
        unavailable_id = f"rest_unavailable_{self._entry.entry_id}"
        if rest.get("available") is False:
            now = dt_util.utcnow()
            if self._rest_unavailable_since is None:
                self._rest_unavailable_since = now
                # The agent only sends state when something changes, so do
                # not wait for the next document to notice the grace is over.
                if self._cancel_rest_recheck is not None:
                    self._cancel_rest_recheck()

                @callback
                def _recheck(_now: Any) -> None:
                    self._cancel_rest_recheck = None
                    self._update_rest_issues()

                self._cancel_rest_recheck = async_call_later(
                    self.hass, _REST_UNAVAILABLE_GRACE.total_seconds() + 1, _recheck
                )
            if now - self._rest_unavailable_since >= _REST_UNAVAILABLE_GRACE:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    unavailable_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="rest_unavailable",
                    translation_placeholders={"name": self.device_name},
                )
        else:
            self._rest_unavailable_since = None
            if self._cancel_rest_recheck is not None:
                self._cancel_rest_recheck()
                self._cancel_rest_recheck = None
            ir.async_delete_issue(self.hass, DOMAIN, unavailable_id)

    async def async_agent_setup(self) -> None:
        """Open the agent's permission screens on the TV: through the cloud
        deep link when available, else by launching the app locally. Does
        nothing on the TV when the agent reports every grant already."""
        if self.agent is not None and self._state.get(AGENT_ONLINE):
            await self.async_agent_refresh_info()
            if agentmod.setup_complete(self.agent_info):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="agent_setup_complete",
                    translation_placeholders={"name": self.device_name},
                )
        if self.cloud_supports(_AGENT_DEEP_LINK, "post"):
            await self.async_cloud_command(
                _AGENT_DEEP_LINK,
                [
                    cloud.post_command(
                        _AGENT_DEEP_LINK,
                        {
                            "package_name": agentmod.AGENT_PACKAGE,
                            "uri": agentmod.SETUP_DEEP_LINK,
                        },
                    )
                ],
            )
        else:
            # Without the cloud link the app is launched bare. An agent
            # from 0.10 on opens its permission screens for a bare launch
            # only when it was told just before that this is what the launch
            # is for; otherwise the launch shows nothing. Telling it takes
            # the pairing, so without one there is no point in launching.
            if (self.agent_info.get("pairing") or {}).get("method") == "compare":
                if self.agent is None or not self._state.get(AGENT_ONLINE):
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="agent_offline",
                        translation_placeholders={"name": self.device_name},
                    )
                try:
                    await self.agent.async_arm_setup()
                except agentmod.AgentError as err:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="agent_offline",
                        translation_placeholders={"name": self.device_name},
                    ) from err
            await self.async_set_field(_AGENT_APP_PATH, agentmod.AGENT_PACKAGE)

    def _set_agent_online(self, online: bool) -> None:
        if self._state.get(AGENT_ONLINE) == online:
            return
        self._state[AGENT_ONLINE] = online
        if not online:
            self._state[agent_path("media")] = None
        self.async_set_updated_data(dict(self._state))

    @callback
    def _apply_agent_document(self, document: dict[str, Any]) -> None:
        """Store an agent state document (full or SSE ``state`` event)."""
        for block, value in agentmod.state_blocks(document).items():
            self._state[agent_path(block)] = value
        self._state[agent_path("updated_at")] = dt_util.utcnow()
        self._state[AGENT_ONLINE] = True
        self._agent_document_event.set()
        self._maybe_recheck_agent_permissions()
        self._update_rest_issues()
        self._maybe_send_dashboard_token()
        self.async_set_updated_data(dict(self._state))

    async def _async_agent_loop(self) -> None:
        """Keep the agent's event stream open; poll, pair and back off as needed.

        Runs for the life of the entry: whatever goes wrong inside is logged
        and retried, so the link can never end quietly and leave the agent's
        entities frozen on their last values."""
        assert self.agent is not None
        client = self.agent
        backoff = 5
        while True:
            if self.offline or self._state.get("power") is False:
                # The TV drops off the LAN in standby; nothing to read.
                self._set_agent_online(False)
                await asyncio.sleep(15)
                continue
            try:
                if not client.pinned:
                    # First contact (or a pairing the user just confirmed):
                    # learn the certificate and hold the agent to it before
                    # anything that matters is sent.
                    await self._async_agent_learn_certificate(
                        client, persist=bool(client.token)
                    )
                if not client.token and not await self._async_agent_pair():
                    # Until the user pairs it (which wakes this), or to try
                    # an older agent again.
                    await self._async_agent_wait(60)
                    continue
                self._apply_agent_document(await client.async_state())
                self._clear_agent_identity_issue()
                self._clear_agent_pairing_issue()
                await self.async_agent_refresh_info()
                await self._async_agent_sync_rest()
                backoff = 5
                async for event, payload in client.async_events():
                    if event == "state":
                        self._apply_agent_document(payload)
            except agentmod.AgentUnauthorized:
                _LOGGER.info("HA TV Agent rejected the stored token; re-pairing")
                self._set_agent_online(False)
                client.token = None
                await asyncio.sleep(5)
            except agentmod.AgentFingerprintMismatch as err:
                # A different certificate on the agent's port. Pairing with it
                # is the user's decision, never ours: until they confirm, it
                # gets no token, no IP-control key and no dashboard token.
                self._set_agent_online(False)
                self._raise_agent_identity_issue(err.got)
                await self._async_agent_wait(_AGENT_IDENTITY_RECHECK)
            except agentmod.AgentError as err:
                _LOGGER.debug("HA TV Agent link lost: %s", err)
                self._set_agent_online(False)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _AGENT_BACKOFF_MAX)
            except Exception:  # noqa: BLE001 - the loop must outlive any error
                _LOGGER.exception("HA TV Agent link failed unexpectedly; retrying")
                self._set_agent_online(False)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _AGENT_BACKOFF_MAX)

    async def _async_agent_wait(self, seconds: float) -> None:
        """Sleep, unless woken early (the user confirmed a new certificate)."""
        try:
            async with asyncio.timeout(seconds):
                await self._agent_wake.wait()
        except TimeoutError:
            pass
        self._agent_wake.clear()

    async def _async_agent_learn_certificate(
        self, client: agentmod.AgentClient, *, persist: bool
    ) -> None:
        """Read the certificate the agent presents and pin it.

        Trust on first use: this runs only while no certificate is pinned, at
        first contact or after the user confirmed a changed one. From then on
        the TLS handshake itself refuses any other certificate. ``persist``
        stores the pin at once (a token from before pins existed); a first
        pairing stores it together with the token it obtains."""
        fingerprint = await client.async_fetch_fingerprint()
        client.pin(fingerprint)
        _LOGGER.info("pinned the HA TV Agent certificate %s…", fingerprint[:16])
        if persist:
            self._async_store_agent_pairing(client.token, fingerprint)

    @callback
    def _async_store_agent_pairing(self, token: str | None, fingerprint: str) -> None:
        data = {k: v for k, v in self._entry.data.items() if k != CONF_AGENT_CERT}
        data[CONF_AGENT_FINGERPRINT] = fingerprint
        if token:
            data[CONF_AGENT_TOKEN] = token
        self.hass.config_entries.async_update_entry(self._entry, data=data)

    async def _async_agent_pair(self) -> bool:
        """Get paired, if that can happen without the user; else ask for them.

        An agent from 0.10 on pairs only with someone at the TV, who compares
        a code and allows the request with the remote. That cannot be started
        behind the user's back, so it is a repair they run when they are at
        the TV (:meth:`async_agent_pair_start`). Agents before that are paired
        with as they always were: launch the app, take the token.

        (Pairing through the Sony cloud deep link was removed long ago: it
        sent the token through Sony's service and into the TV's system log.)
        """
        assert self.agent is not None
        client = self.agent
        method = ((await client.async_info()).get("pairing") or {}).get("method")
        if method == "compare":
            self._raise_agent_pairing_issue()
            return False
        if method is not None:
            _LOGGER.warning(
                "The HA TV Agent on %s pairs in a way this version of the "
                "integration does not know (%s); update the integration",
                client.host,
                method,
            )
            return False
        # Rate-limited so a broken agent cannot keep launching itself on the TV.
        now = dt_util.utcnow()
        if self._agent_last_pair and now - self._agent_last_pair < _AGENT_PAIR_RETRY:
            return False
        self._agent_last_pair = now
        token = await self._async_agent_pair_window(client)
        if token is None or not client.fingerprint:
            client.token = None
            return False
        self._async_agent_paired(token, client.fingerprint)
        return True

    @callback
    def _async_agent_paired(self, token: str, fingerprint: str) -> None:
        self._async_store_agent_pairing(token, fingerprint)
        self._clear_agent_pairing_issue()
        _LOGGER.info("paired with the HA TV Agent")
        self._agent_wake.set()

    async def _async_agent_launch(self) -> bool:
        try:
            await self.async_set_field(_AGENT_APP_PATH, agentmod.AGENT_PACKAGE)
        except HomeAssistantError as err:
            _LOGGER.warning("could not launch the HA TV Agent for pairing: %s", err)
            return False
        return True

    async def _async_agent_pair_window(
        self, client: agentmod.AgentClient
    ) -> str | None:
        """Pairing with an agent from before 0.10: launching it opens a 60 s
        window in which the first request gets the token. Ask at once and
        often, so that nothing else gets in first."""
        try:
            asked = await client.async_pair_request(AGENT_CLIENT_NAME)
        except agentmod.AgentPairingClosed:
            asked = None
        if isinstance(asked, str):
            return asked  # its window happened to be open
        if asked is not None:
            # It took a request after all: it pairs by code.
            self._raise_agent_pairing_issue()
            return None
        if not await self._async_agent_launch():
            return None
        deadline = self.hass.loop.time() + _AGENT_PAIR_WINDOW
        while self.hass.loop.time() < deadline:
            try:
                asked = await client.async_pair_request(AGENT_CLIENT_NAME)
            except agentmod.AgentPairingClosed:
                asked = None
            except agentmod.AgentFingerprintMismatch:
                raise
            except agentmod.AgentError as err:
                _LOGGER.debug("agent pair attempt failed: %s", err)
                asked = None
            if isinstance(asked, str):
                return asked
            await asyncio.sleep(_AGENT_PAIR_POLL)
        _LOGGER.warning("HA TV Agent pairing window closed without a token")
        return None

    # -- pairing by code: the user runs it from the Repairs page ---------------

    @property
    def _agent_pairing_issue_id(self) -> str:
        return f"agent_pairing_{self._entry.entry_id}"

    @callback
    def _raise_agent_pairing_issue(self) -> None:
        """A repair that walks the user through pairing: it needs them at the
        TV, so it waits until they start it."""
        if self._agent_pairing_reported:
            return
        self._agent_pairing_reported = True
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._agent_pairing_issue_id,
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="agent_pairing",
            translation_placeholders={"name": self.device_name},
            data={"entry_id": self._entry.entry_id, "name": self.device_name},
        )

    @callback
    def _clear_agent_pairing_issue(self) -> None:
        if not self._agent_pairing_reported:
            return
        self._agent_pairing_reported = False
        ir.async_delete_issue(self.hass, DOMAIN, self._agent_pairing_issue_id)

    async def async_agent_pairs_by_code(self) -> bool:
        """Whether the agent pairs by a code the user compares (0.10 and
        later). False when it cannot be asked."""
        if self.agent is None:
            return False
        try:
            info = await self.agent.async_info()
        except agentmod.AgentError:
            return False
        return (info.get("pairing") or {}).get("method") == "compare"

    async def async_agent_pair_start(self) -> str:
        """Ask the agent to pair and bring its question up on the TV. Returns
        the code the TV must be showing for the user to allow it there.

        The token is collected in the background as soon as the viewer has
        allowed the request (:meth:`async_agent_pair_outcome` tells how it
        went). Raises :class:`agentmod.AgentPairingBusy` when the agent is
        not taking a request right now, and :class:`agentmod.AgentError` when
        it cannot be reached.
        """
        client = self.agent
        if client is None or self.offline or self._state.get("power") is False:
            raise agentmod.AgentError("the TV is off, or its agent was not found")
        self._async_agent_pair_stop()
        if not client.pinned:
            await self._async_agent_learn_certificate(client, persist=False)
        asked = await client.async_pair_request(AGENT_CLIENT_NAME)
        if isinstance(asked, str):
            # An agent from before 0.10 whose window was open: paired.
            if client.fingerprint:
                self._async_agent_paired(asked, client.fingerprint)
            self._agent_pair_outcome = "paired"
            return ""
        code = await client.async_pair_reveal(asked)
        self._agent_pair_outcome = None
        self._agent_pair_task = self._entry.async_create_background_task(
            self.hass,
            self._async_agent_pair_collect(client, asked),
            name="bravia_tv_agent_pair",
        )
        # The agent asks the viewer whenever its screen is open. Opening it
        # is a convenience: if it fails, the user can open the app by hand.
        await self._async_agent_launch()
        return code

    async def _async_agent_pair_collect(
        self, client: agentmod.AgentClient, asked: agentmod.AgentPairRequest
    ) -> None:
        """Wait for the viewer's answer; store the token when it is yes."""
        outcome = "lapsed"
        deadline = self.hass.loop.time() + _AGENT_PAIR_PATIENCE
        try:
            while self.hass.loop.time() < deadline:
                try:
                    token = await client.async_pair_collect(asked.request_id)
                except agentmod.AgentPairingDenied:
                    outcome = "denied"
                    break
                except agentmod.AgentPairingClosed:
                    break
                except agentmod.AgentFingerprintMismatch:
                    outcome = "failed"
                    break
                except agentmod.AgentError as err:
                    _LOGGER.debug("agent pair attempt failed: %s", err)
                    token = None
                if token is not None:
                    if client.fingerprint:
                        self._async_agent_paired(token, client.fingerprint)
                        outcome = "paired"
                    else:
                        client.token = None
                        outcome = "failed"
                    break
                await asyncio.sleep(_AGENT_PAIR_POLL)
        finally:
            self._agent_pair_outcome = outcome
        if outcome != "paired":
            _LOGGER.warning(
                "Pairing with the HA TV Agent on %s did not complete: %s",
                client.host,
                outcome,
            )

    async def async_agent_pair_outcome(self, wait: float = 0) -> str | None:
        """How the pairing started last went: ``paired``, ``denied``,
        ``lapsed`` or ``failed``; None while the viewer has not answered
        (after waiting up to ``wait`` seconds for it)."""
        task = self._agent_pair_task
        if task is not None and not task.done() and wait > 0:
            await asyncio.wait({task}, timeout=wait)
        return self._agent_pair_outcome

    @callback
    def _async_agent_pair_stop(self) -> None:
        task, self._agent_pair_task = self._agent_pair_task, None
        if task is not None and not task.done():
            task.cancel()

    # -- a changed agent certificate: the user decides -------------------------

    @property
    def _agent_identity_issue_id(self) -> str:
        return f"agent_identity_changed_{self._entry.entry_id}"

    @callback
    def _raise_agent_identity_issue(self, got: str | None) -> None:
        """A repair the user confirms before the integration pairs with an
        agent that presents another certificate than the pinned one."""
        shown = " ".join(got[i : i + 4] for i in range(0, 16, 4)) if got else "unknown"
        if self._agent_identity_reported == shown:
            return
        self._agent_identity_reported = shown
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._agent_identity_issue_id,
            is_fixable=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="agent_identity_changed",
            translation_placeholders={
                "name": self.device_name,
                "fingerprint": shown,
            },
            data={
                "entry_id": self._entry.entry_id,
                "name": self.device_name,
                "fingerprint": shown,
            },
        )

    @callback
    def _clear_agent_identity_issue(self) -> None:
        if self._agent_identity_reported is None:
            return
        self._agent_identity_reported = None
        ir.async_delete_issue(self.hass, DOMAIN, self._agent_identity_issue_id)

    async def async_agent_accept_new_identity(self) -> None:
        """The user confirmed that the agent was reinstalled: forget the old
        certificate and token, and pair afresh with the one presented now."""
        client = self.agent
        if client is None:
            return
        _LOGGER.info("Pairing again with the HA TV Agent, as confirmed by the user")
        client.token = None
        client.pin(None)
        self._agent_last_pair = None
        self._rest_psk_sent = False
        data = {
            k: v
            for k, v in self._entry.data.items()
            if k not in (CONF_AGENT_TOKEN, CONF_AGENT_CERT, CONF_AGENT_FINGERPRINT)
        }
        self.hass.config_entries.async_update_entry(self._entry, data=data)
        self._clear_agent_identity_issue()
        self._agent_wake.set()

    async def async_get_agent_artwork(self) -> bytes | None:
        """Now-playing artwork from the agent, or None."""
        if self.agent is None or not self.agent_online:
            return None
        try:
            return await self.agent.async_artwork()
        except agentmod.AgentError:
            return None

    async def _async_refresh_app_list(self) -> None:
        """Fetch + cache the installed-app list (best-effort).

        Triggered on (re)connect of the push stream and by a push on the
        application_list path (an app was installed/removed). No periodic poll:
        each read is a full list, so any missed change self-heals on the next
        reconnect or app change.
        """
        if self._app_list_refreshing:
            return
        self._app_list_refreshing = True
        try:
            apps = await self.hass.async_add_executor_job(
                self.client.read_application_list
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("application_list read failed", exc_info=True)
            return
        finally:
            self._app_list_refreshing = False
        apps = [app for app in apps or [] if isinstance(app, dict)]
        if apps and apps != self._app_list:
            self._app_list = apps
            # Drop cached icons for apps/URIs no longer present (uninstalled or
            # icon changed) so the cache tracks the live list.
            live_uris = {uri for app in apps if (uri := _icon_uri(app))}
            self._icon_cache = {
                uri: data for uri, data in self._icon_cache.items() if uri in live_uris
            }
            _LOGGER.debug("app list: %d installed apps", len(apps))
            self.async_update_listeners()

    def app_icon_uri(self, package: str | None) -> str | None:
        """The content-addressed icon URI for an installed app package, or None.

        Used as the media_player's ``media_image_url`` so the artwork hash tracks
        the foreground app (and busts when its icon changes)."""
        if not package:
            return None
        for app in self._app_list:
            if app.get("id") == package:
                return _icon_uri(app)
        return None

    async def async_get_app_icon(self, package: str | None) -> bytes | None:
        """Return the decrypted icon bytes for an app package, or None.

        Cached by content-addressed URI, so each icon is fetched from the TV at
        most once (until the app's icon changes). Fetched lazily when Home
        Assistant first renders the app's browse thumbnail.
        """
        if not package:
            return None
        uri = next(
            (_icon_uri(app) for app in self._app_list if app.get("id") == package), None
        )
        if not uri:
            return None
        cached = self._icon_cache.get(uri)
        if cached is not None:
            return cached
        try:
            data = await self.hass.async_add_executor_job(
                self.client.read_resource, uri
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("icon fetch failed for %s", package, exc_info=True)
            return None
        if data:
            self._icon_cache[uri] = data
        return data

    @property
    def app_list(self) -> list[dict]:
        """Installed apps: ``[{"id": package, "label": name, ...}, ...]``."""
        return self._app_list

    @property
    def device_name(self) -> str:
        """Device display name: the TV's own friendly name, else the entry title.

        Read at entity setup, so it tracks a rename on the next reload; a user's
        Home Assistant rename (name_by_user) still takes precedence."""
        name = self._state.get("system_setting.friendly_name")
        return name if isinstance(name, str) and name else self._entry.title

    def app_label(self, package: str | None) -> str | None:
        """Friendly label for an app package: the live app list first, then known
        built-in inputs (never in that list), else the raw package id."""
        if not package:
            return None
        for app in self._app_list:
            if app.get("id") == package and app.get("label"):
                return app["label"]
        return _SYSTEM_APP_LABELS.get(package, package)

    def _on_connection_lost(self) -> None:
        """Notify-thread entrypoint: the stream died and could not be
        re-established (the TV went to standby, or rebooted onto a new port)."""
        self.hass.loop.call_soon_threadsafe(
            self._async_connection_lost, "push stream lost"
        )

    def _on_reconnect(self) -> None:
        """Notify-thread entrypoint: the push stream re-subscribed after a drop.
        Reconcile anything that changed while we were disconnected."""
        self.hass.loop.call_soon_threadsafe(self._schedule_reconnect_resync)

    @callback
    def _schedule_reconnect_resync(self) -> None:
        self.hass.async_create_task(
            self._async_reconnect_resync(), name="bravia_tv_reconnect_resync"
        )

    async def _async_reconnect_resync(self) -> None:
        """Full re-read after a push reconnect: reconciles any deltas missed
        while disconnected (all state + the installed-app list). gRPC streams are
        reliable in-flight, so a drop is the only time a delta can be missed —
        which is exactly here."""
        if await self._seed_from_device():
            self.async_set_updated_data(dict(self._state))
        await self._async_refresh_app_list()

    async def _async_periodic_refresh(self, _now: Any) -> None:
        """Lightweight liveness probe (single-path read).

        Push keeps state current and a reconnect reconciles it, so this does
        not re-read the full state — it just confirms the connection is alive.
        Two failures in a row mean it is not (a stream can hang on an
        unreachable host without ever erroring): the coordinator goes offline
        and the reconnect loop takes over.
        """
        if self.offline:
            return
        if await self._async_liveness():
            self._refresh_failures = 0
            # A failure recorded by an earlier refresh no longer holds.
            if not self.last_update_success:
                self.async_set_updated_data(dict(self._state))
            return
        self._refresh_failures += 1
        if self._refresh_failures >= 2:
            self._refresh_failures = 0
            self._async_connection_lost("liveness probe failed")

    async def _async_update_data(self) -> dict[str, Any]:
        """On-demand refresh (``homeassistant.update_entity``, "Check for updates").

        State arrives by push and the liveness timer watches the connection, so
        a manual refresh reads nothing from the TV. It must not hide a dead
        connection either: a recorded failure stays a failure.
        """
        if not self.last_update_success:
            raise UpdateFailed("Bravia TV liveness probe failed")
        return dict(self._state)

    async def _async_liveness(self) -> bool:
        """Cheap single-path GetStates to confirm the connection is alive.

        Alive means the TV answered. What it answered is not judged: a reply
        this client cannot decode is a decoding problem, and tearing the
        connection down over it would only loop."""
        try:
            await self.hass.async_add_executor_job(self.client.get_states, ["power"])
        except Exception:  # noqa: BLE001
            _LOGGER.debug("liveness probe failed", exc_info=True)
            return False
        return True

    async def _seed_from_device(self) -> bool:
        """Seed all fields from a single bulk GetStates read. True on success."""
        try:
            states = await self.hass.async_add_executor_job(self.client.get_states)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("device GetStates seed failed", exc_info=True)
            return False
        if not states:
            return False
        self._state.update(states)
        _LOGGER.debug("seeded %d fields from device GetStates", len(states))
        return True

    # -- Sony cloud -----------------------------------------------------------
    def _cloud_credentials(self) -> dict[str, Any] | None:
        keys = self._entry.data.get(CONF_GRPC_KEYS)
        if not keys:
            return None
        try:
            return cred.parse_credentials_json(keys)
        except (TypeError, ValueError):
            return None

    def _cloud_device_id(self, creds: dict[str, Any]) -> str | None:
        return self._entry.data.get(CONF_GRPC_DEVICE_ID) or creds.get("device_id")

    async def _async_cloud_token(self, *, force: bool = False) -> str:
        """A valid Sony IoT access token: cached, else from the stored bundle,
        else refreshed with the refresh token."""
        now = time.time()
        if not force and self._cloud_token and now < self._cloud_token_expires_at - 60:
            return self._cloud_token
        creds = self._cloud_credentials()
        if not creds:
            raise cred.GrpcCredentialsError("No Sony credentials stored")
        token = creds.get("access_token")
        expires_at = creds.get("access_token_expires_at")
        if (
            not force
            and isinstance(token, str)
            and token
            and isinstance(expires_at, int | float)
            and now < float(expires_at) - 60
        ):
            self._cloud_token, self._cloud_token_expires_at = token, float(expires_at)
            return token
        refresh_token = creds.get("refresh_token")
        if not refresh_token:
            raise cred.GrpcCredentialsError("No Sony refresh token stored")
        session = async_get_clientsession(self.hass)
        response = await cred.async_refresh_access_token(session, refresh_token)
        self._cloud_token = response["access_token"]
        self._cloud_token_expires_at = now + int(response.get("expires_in") or 3600)
        rotated = response.get("refresh_token")
        if isinstance(rotated, str) and rotated and rotated != refresh_token:
            # Sony issued a new refresh token with this one: the old one may
            # stop working, so the new one must be what is stored.
            self.hass.config_entries.async_update_entry(
                self._entry,
                data={
                    **self._entry.data,
                    CONF_GRPC_KEYS: cred.credentials_to_json(
                        {**creds, "refresh_token": rotated}
                    ),
                },
            )
        return self._cloud_token

    async def _async_load_cloud(self, *, seed_local: bool) -> None:
        """Best-effort load of the TV's cloud capabilities and state snapshot.

        Fills ``cloud_capabilities`` (which gates the cloud-backed entities),
        seeds the ``cloud.*`` states and, when ``seed_local`` is set, the local
        paths the cloud also reports. Never raises: the local plane is fully
        usable without the cloud. When Sony cannot be reached the capabilities
        seen last time are used, so the cloud-backed entities stay, and the
        load is repeated by the cloud poll until it works.
        """
        creds = self._cloud_credentials()
        if not creds:
            return
        device_id = self._cloud_device_id(creds)
        if not device_id:
            return
        try:
            async with asyncio.timeout(_CLOUD_LOAD_TIMEOUT):
                token = await self._async_cloud_token()
                session = async_get_clientsession(self.hass)
                devices = (await cred.async_get_devices(session, token)).get(
                    "devices", []
                )
                device = next(
                    (d for d in devices if d.get("device_id") == device_id), None
                )
                snapshot = await cred.async_get_device_states(session, device_id, token)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Sony cloud unavailable at startup", exc_info=True)
            self._cloud_loaded = False
            self._restore_cloud_capabilities()
            return
        self._cloud_loaded = True
        if device is not None:
            self.cloud_capabilities = cloud.capabilities_from_device(device)
            self.cloud_values = {
                name: cloud.capability_values(device, name)
                for name in self.cloud_capabilities
            }
            await self._async_remember_cloud_capabilities()
        caps = self.client.capabilities
        for item in snapshot.get("states", []):
            name = item.get("name")
            if not isinstance(name, str):
                continue
            value = item.get("value")
            self._state[cloud_path(name)] = value
            path = _CLOUD_TO_GRPC_PATH.get(name)
            if not seed_local or not path:
                continue
            if item.get("type") == "enum" and isinstance(value, str):
                camel = _snake_to_camel(value)
                meta = caps.get(path)
                # The cloud enum vocabulary is not always a clean snake_case of
                # the gRPC one (e.g. fps_game vs gameFps). Only trust the seed
                # when it lands in the advertised enum; otherwise leave the path
                # unknown and let the first push delta set the real value.
                if meta is not None and meta.values and camel not in meta.values:
                    continue
                value = camel
            self._state[path] = value
        _LOGGER.debug(
            "cloud: %d capabilities, %d states",
            len(self.cloud_capabilities),
            len(snapshot.get("states", [])),
        )

    def _restore_cloud_capabilities(self) -> None:
        """Use the cloud capabilities stored at the last successful load."""
        stored = (self._cache_data or {}).get("cloud")
        if not isinstance(stored, dict):
            return
        caps, values = stored.get("capabilities"), stored.get("values")
        if not isinstance(caps, dict):
            return
        self.cloud_capabilities = {
            str(name): tuple(c for c in commands if isinstance(c, str))
            for name, commands in caps.items()
            if isinstance(commands, list)
        }
        self.cloud_values = {
            str(name): tuple(v for v in vals if isinstance(v, str))
            for name, vals in (values if isinstance(values, dict) else {}).items()
            if isinstance(vals, list)
        }

    async def _async_remember_cloud_capabilities(self) -> None:
        if self._cache_data is None:
            return
        stored = {
            "capabilities": {k: list(v) for k, v in self.cloud_capabilities.items()},
            "values": {k: list(v) for k, v in self.cloud_values.items()},
        }
        if self._cache_data.get("cloud") != stored:
            self._cache_data["cloud"] = stored
            await storage.async_save(self._cache, self._cache_data)

    async def _async_cloud_poll(self, _now: Any = None) -> None:
        """Mirror the cloud-only states from the TV's cloud snapshot."""
        if not self._cloud_loaded:
            # Sony was unreachable at start-up: load the capabilities now. If
            # they are not what the entities were built from (the first time
            # they were ever seen), set the entry up afresh so those exist.
            await self._async_load_cloud(seed_local=False)
            if not self._cloud_loaded:
                return
            if self.cloud_capabilities != self._entity_cloud:
                _LOGGER.info(
                    "Sony cloud reachable again for %s; reloading for its controls",
                    self._entry.title,
                )
                self.hass.config_entries.async_schedule_reload(self._entry.entry_id)
                return
            self.async_set_updated_data(dict(self._state))
            return
        creds = self._cloud_credentials()
        device_id = self._cloud_device_id(creds) if creds else None
        if not device_id:
            return
        try:
            async with asyncio.timeout(_CLOUD_LOAD_TIMEOUT):
                token = await self._async_cloud_token()
                snapshot = await cred.async_get_device_states(
                    async_get_clientsession(self.hass), device_id, token
                )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("cloud snapshot poll failed", exc_info=True)
            return
        changed = False
        for item in snapshot.get("states", []):
            name = item.get("name")
            if name in _CLOUD_POLLED_NAMES:
                path = cloud_path(name)
                if self._state.get(path) != item.get("value"):
                    self._state[path] = item.get("value")
                    changed = True
        if changed:
            self.async_set_updated_data(dict(self._state))

    async def async_read_paths(self, paths: list[str]) -> dict[str, Any]:
        """Read ``paths`` from the TV now, merge them into state, return them.

        Used to confirm a write whose effect is not pushed reliably (e.g. an
        audio-output switch, where ``activation_result`` reports the outcome).
        """
        states = await self._async_tv_call(
            ", ".join(paths), self.client.get_states, paths
        )
        if states:
            self._state.update(states)
            self.async_set_updated_data(dict(self._state))
        return states or {}

    async def async_turn_on_power(self) -> None:
        """Power on: local gRPC first, Sony cloud as the standby fallback.

        A TV in deep standby does not answer on the local plane, but its Seeds
        service still receives cloud commands (verified: a cloud ``power`` set
        wakes the TV). Fall back to that when the local write fails, and go
        straight to it while the TV is unreachable.
        """
        if not self.offline:
            try:
                await self.async_set_field("power", True)
                return
            except Exception as err:  # noqa: BLE001
                if not self.cloud_supports("power"):
                    raise
                _LOGGER.info("local power-on failed (%s); trying the Sony cloud", err)
        elif not self.cloud_supports("power"):
            raise self._tv_unreachable()
        await self.async_cloud_command("power", [cloud.set_command("power", True)])
        if self.offline:
            # The TV needs a moment to bring its network up; look for it now
            # instead of at the next interval. Its own report sets the state.
            self.async_request_reconnect()
        else:
            self._apply_delta("power", True)

    def cloud_supports(self, name: str, command: str = "set") -> bool:
        """Whether the TV advertised ``command`` for cloud capability ``name``."""
        return command in self.cloud_capabilities.get(name, ())

    @callback
    def set_cloud_value(self, name: str, value: Any) -> None:
        """Optimistically record a cloud-only state and notify entities."""
        self._state[cloud_path(name)] = value
        self.async_set_updated_data(dict(self._state))

    async def async_cloud_command(
        self, name: str, commands: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Run cloud ``commands`` on the TV and apply any states it reports back.

        ``name`` is the capability being changed (for error messages). Raises
        HomeAssistantError when the cloud is unreachable or the TV rejects the
        command (e.g. ``POWER_OFF`` while in standby).
        """
        for command in commands:
            # Validate enum values against what the TV advertised before the
            # round trip: the cloud would only answer invalidCommandArgsErrors.
            if command.get("command") != "set":
                continue
            allowed = self.cloud_values.get(str(command.get("name")))
            value = (command.get("args") or {}).get("value")
            if allowed and isinstance(value, str) and value not in allowed:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="cloud_invalid_value",
                    translation_placeholders={
                        "name": name,
                        "value": value,
                        "allowed": ", ".join(allowed),
                    },
                )
        creds = self._cloud_credentials()
        device_id = self._cloud_device_id(creds) if creds else None
        if not device_id:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="cloud_unreachable",
                translation_placeholders={
                    "name": name,
                    "reason": "no Sony credentials stored",
                },
            )
        session = async_get_clientsession(self.hass)
        async with self._cloud_lock:
            try:
                async with asyncio.timeout(_CLOUD_COMMAND_TIMEOUT):
                    token = await self._async_cloud_token()
                    try:
                        result = await cloud.async_run_commands(
                            session, device_id, token, commands
                        )
                    except cloud.CloudCommandError as err:
                        if err.status not in (401, 403):
                            raise
                        # Access token no longer accepted: refresh once, retry.
                        token = await self._async_cloud_token(force=True)
                        result = await cloud.async_run_commands(
                            session, device_id, token, commands
                        )
            except cloud.CloudCommandError as err:
                if err.result is not None and not isinstance(
                    err, cloud.CloudCommandTimeout
                ):
                    _LOGGER.warning("cloud command %s rejected: %s", name, err)
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="cloud_rejected",
                        translation_placeholders={
                            "name": name,
                            "reason": err.error or str(err),
                        },
                    ) from err
                _LOGGER.warning("cloud command %s failed: %s", name, err)
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="cloud_unreachable",
                    translation_placeholders={"name": name, "reason": str(err)},
                ) from err
            except (
                cred.GrpcCredentialsError,
                cred.GrpcCredentialsRefreshError,
                aiohttp.ClientError,
                TimeoutError,
                OSError,
            ) as err:
                # No internet, DNS, a reset connection, Sony not answering in
                # time: all the same thing to the user.
                _LOGGER.warning("cloud command %s failed: %r", name, err)
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="cloud_unreachable",
                    translation_placeholders={
                        "name": name,
                        "reason": str(err) or type(err).__name__,
                    },
                ) from err
        for state_name, value in cloud.reported_states(result).items():
            self._state[cloud_path(state_name)] = value
        self.async_set_updated_data(dict(self._state))
        return result

    @callback
    def _apply_delta(self, path: str, value: Any) -> None:
        if path == APPLICATION_LIST_PATH:
            # The installed-app list changed (an app was installed or removed).
            # The pushed value is the encrypted blob, so re-read it via the
            # nonce flow rather than storing it.
            self.hass.async_create_task(
                self._async_refresh_app_list(),
                name="bravia_tv_app_list_refresh",
            )
            return
        previous = self._state.get(path)
        self._state[path] = value
        if path == _SIGNAL_VIDEO and self._hdr_changed(value):
            self._schedule_picture_refresh(_HDR_REFRESH_DELAY)
            self.hass.async_create_task(
                self._async_send_ambient_signal(), name="bravia_tv_ambient_signal"
            )
        elif _picture_set_changed(path, previous, value):
            self._schedule_picture_refresh()
        if path == "power" and not value and cloud_path("sleep_timer") in self._state:
            # The TV clears its sleep timer whenever it powers off (see Sony's
            # help guide); there is no push for cloud-only states, so mirror it.
            self._state[cloud_path("sleep_timer")] = "off"
        if (
            path == "fw_update.update_exist"
            and value
            and not self._entry.data.get(CONF_FW_PENDING)
        ):
            # An update became available; remember it so setup can re-fetch the
            # firmware version once it's applied (see __init__._ensure_device_info).
            self.hass.config_entries.async_update_entry(
                self._entry, data={**self._entry.data, CONF_FW_PENDING: True}
            )
        self.async_set_updated_data(dict(self._state))

    def _on_delta_threadsafe(self, path: str, value: Any) -> None:
        """Notify-thread entrypoint: hop to the event loop before touching state."""
        self.hass.loop.call_soon_threadsafe(self._apply_delta, path, value)

    def _tv_unreachable(self) -> HomeAssistantError:
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="tv_unreachable",
            translation_placeholders={"name": self.device_name},
        )

    async def _async_tv_call(self, path: str, func: Any, *args: Any) -> Any:
        """Run a blocking client call; failures become translated errors.

        No answer from the TV says it is unreachable. An error status from it
        says it refused: the same message as a write it answered "no" to."""
        if self.offline:
            raise self._tv_unreachable()
        try:
            return await self.hass.async_add_executor_job(func, *args)
        except BraviaTvConnectionError as err:
            raise self._tv_unreachable() from err
        except BraviaTvError as err:
            _LOGGER.warning("The TV refused the request for %s: %s", path, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="exec_rejected",
                translation_placeholders={"path": path},
            ) from err

    async def async_set_field(self, path: str, value: Any) -> None:
        """Send an ExecCommand and optimistically reflect the new value.

        Raises HomeAssistantError if the TV rejects the write, so the failure
        surfaces to the user instead of silently reverting on the next push.
        """
        ok = await self._async_tv_call(path, self.client.exec_command, path, value)
        if not ok:
            _LOGGER.warning("ExecCommand for %s=%s was rejected", path, value)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="exec_rejected",
                translation_placeholders={"path": path},
            )
        self._apply_delta(path, value)

    async def async_send_key(self, path: str, value: Any) -> bool:
        """Fire a momentary action (e.g. a remote key) with no state write.

        Unlike ``async_set_field`` these paths are not readable state, so nothing
        is stored; only the ExecCommand is sent. Returns whether it was accepted.
        """
        ok = await self._async_tv_call(path, self.client.exec_command, path, value)
        if not ok:
            _LOGGER.warning("Remote command %s=%s was rejected", path, value)
        return ok

    async def async_shutdown(self) -> None:
        self._shutting_down = True
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        if self._cancel_profile_scan is not None:
            self._cancel_profile_scan()
            self._cancel_profile_scan = None
        if self._cancel_rest_recheck is not None:
            self._cancel_rest_recheck()
            self._cancel_rest_recheck = None
        if self._cancel_picture_refresh is not None:
            self._cancel_picture_refresh()
            self._cancel_picture_refresh = None
        if self._cancel_agent_manifest is not None:
            self._cancel_agent_manifest()
            self._cancel_agent_manifest = None
        if self._cancel_key_renewal is not None:
            self._cancel_key_renewal()
            self._cancel_key_renewal = None
        if self._agent_task is not None:
            self._agent_task.cancel()
            self._agent_task = None
        self._async_agent_pair_stop()
        if self._cancel_refresh is not None:
            self._cancel_refresh()
            self._cancel_refresh = None
        if self._cancel_cloud_poll is not None:
            self._cancel_cloud_poll()
            self._cancel_cloud_poll = None
        await self.hass.async_add_executor_job(self.client.close)
        await super().async_shutdown()
