"""The 玉简 integration.

玉简 (Yujian) is a small Android TV app that turns the TV into a LAN notification
screen: it serves ``POST /{token}/notify`` over HTTP and draws the payload as a
tvOS-style banner. The app also broadcasts ``_yujian._tcp.local.`` (the older
``_tvnotify._tcp.local.`` is still accepted) with the
access token in the TXT record, so this integration discovers the TV and
learns the token without the user copying anything by hand.

The TV's firmware kills the app while it sits in standby, so a failed push is
retried once after reviving the app over ADB (through the Android TV
integration, which is already configured for this TV).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT, CONF_TOKEN, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_extract_entity_ids

from .client import YujianClient, YujianConnectionError, YujianError
from .const import (
    BANNER_POSITIONS,
    CONF_CALLBACK_TOKEN,
    CONF_MODEL,
    CONF_SYNC_PLAYLISTS,
    CONF_TARGET_ENTITY,
    DISPLAY_NAME,
    DOMAIN,
    LEGACY_NAMES,
    MAX_PLAYLISTS,
    PLAYER_STYLES,
    PLAYLIST_SYNC_INTERVAL_SEC,
    PLAY_WEBHOOK_PATH,
    THEMES,
    WLED_EFFECTS,
)
from .coordinator import YujianCoordinator
from .media import (
    async_list_playlists,
    fetch_covers,
    find_browse_player,
    find_owned_player,
)
from .playlists import fit_payload
from .tts_audio import YujianTtsError, async_speech_text_url, speech_text_for
from .webhook import YujianPlayView

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.NOTIFY,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.TEXT,
    Platform.BUTTON,
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
]

# Convenience service, registered in the notify domain like the legacy
# platforms are: yujian.notify pushes a banner to every configured TV.
SERVICE_NOTIFY = "notify"

# Which voice you get:
#   off -> no speech at all
#   ha  -> Home Assistant renders the audio and the TV just plays the URL
#          (the only path that works on Android 6 TVs: no Chinese voice there)
#   tv  -> the TV app reads the title + body with its own TTS engine
SPEAK_MODES = ("off", "ha", "tv")

# Legacy booleans: true used to mean "HA synthesizes".
SPEAK_MODE_ALIASES = {True: "ha", False: "off"}


def _speak_mode(value: Any) -> str:
    """Normalise the speak option (bool or mode string) to a mode."""
    if isinstance(value, bool):
        return SPEAK_MODE_ALIASES[value]
    if value in SPEAK_MODES:
        return str(value)
    return "off"


SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("message", default=""): cv.string,
        vol.Optional("title"): cv.string,
        vol.Optional("duration"): vol.Coerce(int),
        vol.Optional("level"): vol.In(("info", "warn", "error")),
        vol.Optional("sticky"): cv.boolean,
        vol.Optional("sound"): cv.boolean,
        vol.Optional("max_duration"): vol.All(
            vol.Coerce(int), vol.Range(min=30, max=3600)
        ),
        vol.Optional("image"): cv.string,
        vol.Optional("video"): cv.string,
        vol.Optional("notify_id"): cv.string,
        vol.Optional("position"): vol.In(BANNER_POSITIONS),
        vol.Optional("image_interval"): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=10)
        ),
        vol.Optional("queue"): cv.boolean,
        vol.Optional("theme"): vol.In(THEMES),
        vol.Optional("speak"): vol.Any(cv.boolean, vol.In(SPEAK_MODES)),
        # HomeAssistant merges the call's `target` into the service data before
        # validating it, so these three keys must be part of the schema or a
        # targeted call fails with 400. They stay optional: a call without a
        # target still fans out to every TV.
        **cv.ENTITY_SERVICE_FIELDS,
    }
)

SERVICE_DISMISS = "dismiss"

# First app version that downloads and plays an audio URL passed in ``tts``
# instead of handing the string to the local TTS engine.
AUDIO_MIN_VERSION = (1, 3, 2)


def _version_tuple(version: str) -> tuple[int, ...]:
    """Turn "1.3.2" into (1, 3, 2); ignore any suffix and unparsable parts."""
    parts: list[int] = []
    for chunk in version.split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) or (0,)


# Push the TV's own do-not-disturb switch, default banner position and theme.
SERVICE_SET_CONFIG = "set_config"

SET_CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional("muted"): cv.boolean,
        vol.Optional("position"): vol.In(BANNER_POSITIONS),
        vol.Optional("theme"): vol.In(THEMES),
        vol.Optional("player_style"): vol.In(PLAYER_STYLES),
        vol.Optional("wled_sync_enabled"): cv.boolean,
        vol.Optional("wled_sync_port"): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
        vol.Optional("wled_color_sync_enabled"): cv.boolean,
        vol.Optional("wled_color_host"): cv.string,
        vol.Optional("wled_effect"): vol.In(WLED_EFFECTS),
        **cv.ENTITY_SERVICE_FIELDS,
    }
)


def _cancel_playlist_timer(runtime: dict[str, Any]) -> None:
    """Cancel any periodic playlist push subscription held on this entry."""
    unsub = runtime.pop("playlist_unsub", None)
    if callable(unsub):
        unsub()

# Process-wide flag marking that the play webhook has been registered.
_PLAY_VIEW_FLAG = f"{DOMAIN}__play_view"


def _async_register_play_view(hass: HomeAssistant) -> None:
    """Register the play webhook once per Home Assistant process."""
    if hass.data.get(_PLAY_VIEW_FLAG):
        return
    hass.http.register_view(YujianPlayView(hass))
    hass.data[_PLAY_VIEW_FLAG] = True


def _play_callback(hass: HomeAssistant, token: str) -> dict[str, Any]:
    """Build the callback URL + token handed to the TV."""
    from homeassistant.helpers.network import get_url

    base = get_url(hass, allow_ip=True, prefer_external=False).rstrip("/")
    return {"url": f"{base}{PLAY_WEBHOOK_PATH}", "token": token}


def _async_schedule_playlist_sync(
    hass: HomeAssistant, entry: ConfigEntry, callback: dict[str, Any]
) -> None:
    """Push the playlist catalog now and every PLAYLIST_SYNC_INTERVAL_SEC."""
    from homeassistant.helpers.event import async_track_time_interval

    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is not None:
        _cancel_playlist_timer(runtime)

    async def _push(_now=None):
        await _async_push_playlists(hass, entry, callback)

    unsub = async_track_time_interval(
        hass, _push, timedelta(seconds=PLAYLIST_SYNC_INTERVAL_SEC)
    )
    if runtime is not None:
        runtime["playlist_unsub"] = unsub
    # First push is best-effort: the TV may still be waking up.
    hass.async_create_task(_push())


async def _async_push_playlists(
    hass: HomeAssistant, entry: ConfigEntry, callback: dict[str, Any]
) -> None:
    """Browse MA playlists and push the catalog to the TV.

    Serialized per device entry so interval ticks, option updates, and restart
    hooks never race, and skips empty MA responses instead of wiping the TV.
    """
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if not runtime:
        return
    sync_lock = runtime.setdefault("playlist_sync_lock", asyncio.Lock())
    async with sync_lock:
        if not entry.options.get(CONF_SYNC_PLAYLISTS, True):
            return
        # The TV is unreachable when its health check is failing. Browsing the
        # whole MA catalogue and downloading covers just to hit a dead device
        # is wasteful and floods the log with connection warnings every tick.
        # The 60 s coordinator poll will bring this back automatically.
        coordinator = runtime.get("coordinator")
        if coordinator is not None and not coordinator.last_update_success:
            _LOGGER.debug("电视不可达，跳过本次歌单同步（恢复在线后自动继续）")
            return
        preferred = runtime.get("target_entity_id")
        browse_entity = find_browse_player(hass, preferred)
        if not browse_entity:
            # Any offline Music Assistant player fails a browse, so this is the
            # real "cannot sync" condition worth surfacing once.
            if not runtime.get("playlist_warned"):
                runtime["playlist_warned"] = True
                _LOGGER.warning(
                    "未发现可用的 Music Assistant 播放器，歌单无法同步到电视；"
                    "请确认 Music Assistant 集成已加载且至少有一个播放器在线"
                )
            return
        try:
            playlists = await async_list_playlists(hass, browse_entity)
        except Exception as err:  # noqa: BLE001 - browse errors must not break setup
            _LOGGER.debug("浏览 MA 歌单失败 (%s): %s", browse_entity, err)
            playlists = []
        if not playlists:
            fallback_entity = find_browse_player(hass, None)
            if fallback_entity and fallback_entity != browse_entity:
                try:
                    playlists = await async_list_playlists(hass, fallback_entity)
                    if playlists:
                        browse_entity = fallback_entity
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("备用播放器浏览 MA 歌单失败 (%s): %s", fallback_entity, err)
        if not playlists:
            _LOGGER.debug("MA 未返回有效歌单，保留电视端现有歌单目录")
            return
        if len(playlists) > MAX_PLAYLISTS:
            playlists = playlists[:MAX_PLAYLISTS]
        runtime["playlist_warned"] = False

        cache = runtime.setdefault("playlist_covers", {})
        items = await fetch_covers(
            hass, playlists, cache, browse_entity_id=browse_entity
        )
        play_target = (
            runtime.get("target_entity_id")
            or find_owned_player(hass, entry.data.get(CONF_MODEL))
            or browse_entity
        )
        payload = fit_payload(items, callback, play_target)
        try:
            await runtime["client"].async_send_library(payload)
        except YujianConnectionError as err:
            # TV went to sleep between the health poll and this push. Expected
            # in standby; treat as debug instead of a repeated warning.
            _LOGGER.debug("电视在歌单推送期间断开，跳过: %s", err)
            return
        except YujianError as err:
            _LOGGER.warning("推送歌单到电视失败: %s", err)
            return
        runtime["playlist_count"] = len(items)
        _LOGGER.debug("已推送 %s 个歌单到电视", len(items))


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up 玉简 from a config entry."""
    # Older options stored connection overrides alongside duration/TTS. Move
    # them into data once so future discovery updates cannot be shadowed.
    connection_keys = (CONF_HOST, CONF_PORT, CONF_TOKEN, CONF_NAME)
    overrides = {
        key: entry.options[key] for key in connection_keys if key in entry.options
    }
    if overrides:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, **overrides},
            options={
                key: value
                for key, value in entry.options.items()
                if key not in connection_keys
            },
        )
    client = YujianClient(
        hass,
        entry.options.get(CONF_HOST, entry.data[CONF_HOST]),
        entry.options.get(CONF_PORT, entry.data.get(CONF_PORT, 8791)),
        entry.options.get(CONF_TOKEN, entry.data[CONF_TOKEN]),
    )
    coordinator = YujianCoordinator(hass, entry, client)

    # A per-entry secret the TV presents on the play webhook. Generated once
    # and persisted so a restart does not invalidate what the TV already knows.
    callback_token = entry.data.get(CONF_CALLBACK_TOKEN)
    if not callback_token:
        callback_token = secrets.token_hex(16)
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_CALLBACK_TOKEN: callback_token}
        )

    # No automatic fallback to "the first Music Assistant player": with several
    # players around that silently plays the wrong room. An unset option leaves
    # the play target to the model match resolved per request (see webhook).
    target_entity_id = entry.options.get(CONF_TARGET_ENTITY)

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "entry": entry,
        "client": client,
        "coordinator": coordinator,
        "callback_token": callback_token,
        "target_entity_id": target_entity_id,
        "playlist_covers": {},
    }
    _async_migrate_display_name(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_register_service(hass)

    _async_register_play_view(hass)
    # A failed first refresh must still schedule future polling when TV is off.
    # Refresh before the first playlist push so that push sees the real device
    # state and skips a TV that is still asleep.
    await coordinator.async_refresh()

    if entry.options.get(CONF_SYNC_PLAYLISTS, True):
        callback = _play_callback(hass, callback_token)
        _async_schedule_playlist_sync(hass, entry, callback)

        # The TV stores the catalog in memory only, so an app restart empties
        # it. /health exposes the app uptime, which reveals a restart within one
        # poll (60 s) and lets us feed the catalog again right away.
        def _on_tv_restart(_entry_id: str = entry.entry_id) -> None:
            hass.async_create_task(_async_push_playlists(hass, entry, callback))

        coordinator.on_device_restart = _on_tv_restart

    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    return True


async def _async_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply changed options and rediscovered address/token without changing IDs."""
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is None:
        return
    client = runtime["client"]
    client.update(
        host=entry.options.get(CONF_HOST, entry.data[CONF_HOST]),
        port=entry.options.get(CONF_PORT, entry.data.get(CONF_PORT, 8791)),
        token=entry.options.get(CONF_TOKEN, entry.data[CONF_TOKEN]),
    )
    from homeassistant.helpers import device_registry as dr

    registry = dr.async_get(hass)
    device = registry.async_get_device_by_identifier(
        (DOMAIN, entry.unique_id or entry.data.get(CONF_HOST, entry.entry_id)),
        entry.entry_id,
    )
    if device is not None:
        registry.async_update_device(
            device.id, configuration_url=client.configuration_url
        )
    await runtime["coordinator"].async_refresh()

    # Re-detect the MA player and push the catalog again so option changes
    # (target entity, sync toggle) take effect without a restart.
    runtime["target_entity_id"] = entry.options.get(CONF_TARGET_ENTITY)
    runtime["playlist_covers"] = {}
    _cancel_playlist_timer(runtime)
    coordinator = runtime["coordinator"]
    if entry.options.get(CONF_SYNC_PLAYLISTS, True):
        callback = _play_callback(hass, runtime["callback_token"])
        _async_schedule_playlist_sync(hass, entry, callback)

        def _on_tv_restart(_entry_id: str = entry.entry_id) -> None:
            hass.async_create_task(_async_push_playlists(hass, entry, callback))

        coordinator.on_device_restart = _on_tv_restart
    else:
        coordinator.on_device_restart = None


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is not None:
        _cancel_playlist_timer(runtime)
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if not hass.data.get(DOMAIN):
            hass.data.pop(DOMAIN, None)
            for svc in (SERVICE_NOTIFY, SERVICE_DISMISS, SERVICE_SET_CONFIG):
                if hass.services.has_service(DOMAIN, svc):
                    hass.services.async_remove(DOMAIN, svc)
    return unloaded


def _async_migrate_display_name(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Move an entry over to the current display name.

    Entries created by earlier versions carry an old default title (the mDNS
    instance name such as "TVNotify-tyeq", or "电视通知"). Those are replaced
    with the current display name; a title the user chose themselves is left
    untouched.
    """
    old_title = entry.title
    if not old_title.startswith(LEGACY_NAMES):
        return

    _LOGGER.debug("把配置项名称从 %s 迁移为 %s", old_title, DISPLAY_NAME)
    hass.config_entries.async_update_entry(
        entry,
        title=DISPLAY_NAME,
        data={**entry.data, CONF_NAME: DISPLAY_NAME},
    )


def _async_register_service(hass: HomeAssistant) -> None:
    """Register the yujian.notify convenience service."""
    if hass.services.has_service(DOMAIN, SERVICE_NOTIFY):
        return

    async def _targets(call: ServiceCall):
        targets = await async_extract_entity_ids(call)
        explicit = any(
            key in call.data
            for key in ("entity_id", "device_id", "area_id", "floor_id", "label_id")
        )
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(hass)
        entries = set()
        for entity_id in targets:
            registered = registry.async_get(entity_id)
            if registered is not None and registered.platform == DOMAIN:
                entries.add(registered.config_entry_id)
        if explicit and not entries:
            raise HomeAssistantError(
                "No configured Yujian device matches the selected target"
            )
        return [
            item
            for key, item in hass.data.get(DOMAIN, {}).items()
            if not explicit or key in entries
        ]

    async def _async_handle_notify(call: ServiceCall) -> None:
        """Push a banner to the targeted TVs (all of them when none is given)."""
        title = call.data.get("title") or ""
        message = call.data["message"]
        if not any(
            str(call.data.get(key) or "").strip()
            for key in ("title", "message", "image", "video")
        ):
            raise HomeAssistantError(
                "At least one of title, message, image or video is required"
            )
        failures = []
        for entry_data in await _targets(call):
            entity = entry_data.get("entity")
            if entity is None:
                continue
            # `target` in the service call narrows the push to the picked
            # notify entities; without it the call fans out to every TV.
            extras = {
                "duration": call.data.get("duration", entity.default_duration),
                "level": call.data.get("level"),
                "sound": call.data.get("sound"),
                "sticky": call.data.get("sticky"),
                "max_duration": call.data.get("max_duration"),
                "image": call.data.get("image"),
                "video": call.data.get("video"),
                "notify_id": call.data.get("notify_id"),
                "position": call.data.get("position"),
                "tts": None,
                "image_interval": call.data.get("image_interval"),
                "queue": call.data.get("queue"),
                "theme": call.data.get("theme"),
            }

            # speak: off | ha | tv
            #   ha -> Home Assistant synthesizes title + body with the TTS
            #         entity from the options and sends the audio URL (the only
            #         voice path that works on Android 6 TVs).
            #   tv -> let the TV app read the banner with its own engine; on
            #         Android 6 that engine usually has no Chinese voice.
            speak_mode = _speak_mode(call.data.get("speak"))
            if speak_mode == "tv":
                extras["tts"] = True
            elif speak_mode == "ha":
                tts_entity = entity.tts_entity
                try:
                    extras["tts"] = await async_speech_text_url(
                        hass,
                        tts_entity or "",
                        speech_text_for(title, message),
                    )
                except YujianTtsError as err:
                    _LOGGER.warning("为 %s 合成语音失败: %s", entity.entity_id, err)
                    # Preserve delivery of the banner when speech synthesis
                    # fails, but report the partial failure to the caller.
                    failures.append(entity.entity_id)
                else:
                    version = str((entity.coordinator.data or {}).get("version") or "")
                    if version and _version_tuple(version) < AUDIO_MIN_VERSION:
                        _LOGGER.warning(
                            "电视上的玉简 App 是 %s，播放音频需要 %s 以上；"
                            "这条会退化成让电视自己朗读（可能没有声音），"
                            "请把 App 升级到 %s",
                            version,
                            ".".join(map(str, AUDIO_MIN_VERSION)),
                            ".".join(map(str, AUDIO_MIN_VERSION)),
                        )
            # Push through the notify platform's own entry point so it records
            # the "last notified" timestamp -- that timestamp *is* the entity
            # state. Calling async_push() directly would send the banner but
            # leave the entity state stuck at "unknown".
            send = getattr(entity, "_async_send_message", None)
            try:
                if send is not None:
                    await send(message=message, title=title, **extras)
                else:  # pragma: no cover - fallback if HA renames the hook
                    await entity.async_push(title=title, message=message, **extras)
            # One offline TV must not abort the push to the others.
            except (HomeAssistantError, YujianError) as err:
                _LOGGER.warning("推送到 %s 失败: %s", entity.entity_id, err)
                failures.append(entity.entity_id)
        if failures:
            raise HomeAssistantError("Notification failed for: " + ", ".join(failures))

    async def _async_handle_dismiss(call: ServiceCall) -> None:
        """Close the banner on the targeted TVs (all of them by default)."""
        failures = []
        for entry_data in await _targets(call):
            entity = entry_data.get("entity")
            if entity is None:
                continue
            try:
                await entity.async_dismiss()
            except HomeAssistantError as err:
                _LOGGER.warning("关闭 %s 的横幅失败: %s", entity.entity_id, err)
                failures.append(entity.entity_id)
            else:
                await entity.coordinator.async_refresh()
        if failures:
            raise HomeAssistantError("Dismiss failed for: " + ", ".join(failures))

    async def _async_handle_set_config(call: ServiceCall) -> None:
        """Push mute / position / theme / player style / WLED settings to targeted TVs."""
        sendspin_keys = (
            "player_style",
            "wled_sync_enabled",
            "wled_sync_port",
            "wled_color_sync_enabled",
            "wled_color_host",
            "wled_effect",
        )
        failures = []
        for entry_data in await _targets(call):
            client = entry_data.get("client")
            coordinator = entry_data.get("coordinator")
            if client is None:
                continue
            merged_updates: dict[str, Any] = {}
            try:
                if any(call.data.get(k) is not None for k in ("muted", "position", "theme")):
                    result = await client.async_set_config(
                        muted=call.data.get("muted"),
                        position=call.data.get("position"),
                        theme=call.data.get("theme"),
                    )
                    if isinstance(result, dict):
                        merged_updates.update(
                            {k: v for k, v in result.items() if k != "ok"}
                        )
                sendspin_changes = {
                    k: (
                        call.data[k].strip()
                        if k == "wled_color_host" and isinstance(call.data[k], str)
                        else call.data[k]
                    )
                    for k in sendspin_keys
                    if call.data.get(k) is not None
                }
                if sendspin_changes:
                    await client.async_set_sendspin_config(**sendspin_changes)
                    merged_updates.update(sendspin_changes)
            except YujianError as err:
                _LOGGER.warning("设置 %s 的电视配置失败: %s", client.host, err)
                failures.append(client.host)
                continue
            if coordinator is not None and merged_updates:
                merged = dict(coordinator.data or {})
                merged.update(merged_updates)
                coordinator.async_set_updated_data(merged)
        if failures:
            raise HomeAssistantError("Configuration failed for: " + ", ".join(failures))

    hass.services.async_register(
        DOMAIN, SERVICE_NOTIFY, _async_handle_notify, schema=SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DISMISS,
        _async_handle_dismiss,
        schema=vol.Schema(cv.ENTITY_SERVICE_FIELDS),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_CONFIG, _async_handle_set_config, schema=SET_CONFIG_SCHEMA
    )
