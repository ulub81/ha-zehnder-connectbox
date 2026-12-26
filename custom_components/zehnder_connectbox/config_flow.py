"""Discovery, pairing and options of a ConnectBox."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import voluptuous as vol
from homeassistant.components import network
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, UnitOfTime
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .api.discovery import discover_gateways
from .api.errors import PairingError, ProtocolError, TransportError
from .api.models import DiscoveredGateway, PairingData
from .api.pairing import PAIRING_NICKNAME, check_gateway_identity, pair
from .api.status import duty_cycle
from .const import (
    CONF_APP_ID,
    CONF_APP_UUID,
    CONF_CERTIFICATE_SHA256,
    CONF_GATEWAY_UUID,
    CONF_REMOTE_UUID,
    CONF_TELEMETRY_INTERVAL,
    DEFAULT_NAME,
    DEFAULT_TELEMETRY_INTERVAL,
    DOMAIN,
    MAXIMUM_TELEMETRY_INTERVAL,
    MINOR_VERSION,
    PAIRING_TIMEOUT,
)
from .coordinator import ConnectBoxConfigEntry, ConnectBoxCoordinator
from .helpers import gateway_name

CONF_DISCOVERED_GATEWAY = "discovered_gateway"
CONF_PAIRING_NAME = "pairing_name"
PAIRING_NAME_MAX_BYTES = 32
PAIRING_MINUTES = f"{PAIRING_TIMEOUT / 60:g}"

HOST_SCHEMA = vol.Schema({vol.Required(CONF_HOST): str})


class ZehnderConnectBoxConfigFlow(ConfigFlow, domain=DOMAIN):
    """Guide local discovery and deliberate physical pairing."""

    VERSION = 1
    MINOR_VERSION = MINOR_VERSION

    def __init__(self) -> None:
        self._gateways: dict[str, DiscoveredGateway] = {}
        self._selected: DiscoveredGateway | None = None
        self._pair_task: asyncio.Task[PairingData] | None = None
        self._pairing_name = PAIRING_NICKNAME

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConnectBoxConfigEntry) -> OptionsFlow:
        """Return the flow for the options."""
        return OptionsFlow()

    # --- finding a ConnectBox -----------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Search the local network when the integration is added."""
        targets = await network.async_get_ipv4_broadcast_addresses(self.hass)
        discovered = await discover_gateways(
            [str(address) for address in targets] or ["255.255.255.255"]
        )
        self._update_known_hosts(discovered)
        configured = self._async_current_ids()
        self._gateways = {
            str(gateway_uuid): gateway
            for gateway_uuid, gateway in discovered.items()
            if str(gateway_uuid) not in configured
        }
        if not self._gateways:
            return self.async_show_menu(
                step_id="user", menu_options=["retry", "manual"]
            )
        if len(self._gateways) == 1:
            self._selected = next(iter(self._gateways.values()))
            return await self.async_step_confirm()
        return await self.async_step_select()

    async def async_step_retry(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Search again."""
        return await self.async_step_user()

    async def async_step_select(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select one gateway when several were found."""
        if user_input is not None:
            self._selected = self._gateways[user_input[CONF_DISCOVERED_GATEWAY]]
            return await self.async_step_confirm()
        choices = {
            gateway_uuid: f"{gateway.name or DEFAULT_NAME} ({gateway.host})"
            for gateway_uuid, gateway in self._gateways.items()
        }
        return self.async_show_form(
            step_id="select",
            data_schema=vol.Schema(
                {vol.Required(CONF_DISCOVERED_GATEWAY): vol.In(choices)}
            ),
        )

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask a single address for its identity."""
        errors: dict[str, str] = {}
        if user_input is not None:
            discovered = await discover_gateways(
                [user_input[CONF_HOST].strip()], first=True
            )
            if discovered:
                self._selected = next(iter(discovered.values()))
                return await self.async_step_confirm()
            errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="manual",
            data_schema=self.add_suggested_values_to_schema(HOST_SCHEMA, user_input),
            errors=errors,
        )

    @callback
    def _update_known_hosts(self, discovered: dict[UUID, DiscoveredGateway]) -> None:
        """Use the new address of a configured gateway that moved."""
        for entry in self._async_current_entries():
            gateway = next(
                (
                    item
                    for uuid, item in discovered.items()
                    if str(uuid) == entry.unique_id
                ),
                None,
            )
            if gateway is None or entry.data[CONF_HOST] == gateway.host:
                continue
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_HOST: gateway.host}
            )
            if entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY):
                self.hass.config_entries.async_schedule_reload(entry.entry_id)

    # --- pairing ------------------------------------------------------------

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm the gateway and a name before physical pairing starts."""
        if self._selected is None:
            return self.async_abort(reason="discovery_failed")
        await self.async_set_unique_id(str(self._selected.gateway_uuid))
        self._abort_if_unique_id_configured(updates={CONF_HOST: self._selected.host})
        errors: dict[str, str] = {}
        if user_input is not None:
            if self._take_pairing_name(user_input):
                return await self.async_step_pair()
            errors[CONF_PAIRING_NAME] = "invalid_pairing_name"
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema(
                {vol.Required(CONF_PAIRING_NAME, default=self._pairing_name): str}
            ),
            errors=errors,
            description_placeholders={
                "name": self._selected.name or DEFAULT_NAME,
                "host": self._selected.host,
                "minutes": PAIRING_MINUTES,
            },
        )

    def _take_pairing_name(self, user_input: dict[str, Any]) -> bool:
        """Take over the name shown on the ConnectBox, if it is a valid one."""
        name = user_input.get(CONF_PAIRING_NAME, PAIRING_NICKNAME).strip()
        if not 1 <= len(name.encode()) <= PAIRING_NAME_MAX_BYTES:
            return False
        self._pairing_name = name
        return True

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait until the button on the ConnectBox is pressed."""
        if self._selected is None:
            return self.async_abort(reason="discovery_failed")
        if self._pair_task is None:
            self._pair_task = self.hass.async_create_task(
                pair(
                    self._selected.host,
                    self._selected.gateway_uuid,
                    timeout=PAIRING_TIMEOUT,
                    nickname=self._pairing_name,
                ),
                "Zehnder ConnectBox pairing",
            )
        if not self._pair_task.done():
            return self.async_show_progress(
                step_id="pair",
                progress_action="pairing",
                description_placeholders={"minutes": PAIRING_MINUTES},
                progress_task=self._pair_task,
            )
        return self.async_show_progress_done(next_step_id="finish")

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create or update the config entry after pairing completed."""
        if self._selected is None or self._pair_task is None:
            return self.async_abort(reason="pairing_failed")
        try:
            pairing = self._pair_task.result()
        except PairingError:
            self._pair_task = None
            return self.async_show_form(
                step_id="pair_failed",
                data_schema=vol.Schema({}),
                errors={"base": "pairing_failed"},
            )
        data = {
            CONF_HOST: self._selected.host,
            CONF_APP_UUID: str(pairing.app_uuid),
            CONF_REMOTE_UUID: str(pairing.remote_uuid),
            CONF_APP_ID: pairing.app_id,
            CONF_CERTIFICATE_SHA256: pairing.certificate_sha256,
        }
        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            if str(self._selected.gateway_uuid) != entry.data[CONF_GATEWAY_UUID]:
                return self.async_abort(reason="wrong_gateway")
            return self.async_update_reload_and_abort(entry, data_updates=data)
        return self.async_create_entry(
            title=gateway_name(self._selected.name),
            data={**data, CONF_GATEWAY_UUID: str(self._selected.gateway_uuid)},
        )

    async def async_step_pair_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user try again without a new search."""
        if user_input is not None:
            return await self.async_step_pair()
        return self.async_show_form(step_id="pair_failed", data_schema=vol.Schema({}))

    # --- a ConnectBox that is already set up --------------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address of a gateway and keep its pairing."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            error = await self._async_check_host(host, entry.data[CONF_GATEWAY_UUID])
            if error is None:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_HOST: host}
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                HOST_SCHEMA, user_input or {CONF_HOST: entry.data[CONF_HOST]}
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Require confirmation before the trusted identity is replaced."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Check that it is the same gateway, then pair with it again."""
        entry = self._get_reauth_entry()
        gateway_uuid: str = entry.data[CONF_GATEWAY_UUID]
        host: str = entry.data[CONF_HOST]
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            if not self._take_pairing_name(user_input):
                errors[CONF_PAIRING_NAME] = "invalid_pairing_name"
            elif error := await self._async_check_host(host, gateway_uuid):
                errors["base"] = error
            else:
                self._selected = DiscoveredGateway(host, UUID(gateway_uuid))
                await self.async_set_unique_id(gateway_uuid)
                self._abort_if_unique_id_mismatch(reason="wrong_gateway")
                return await self.async_step_pair()
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=host): str,
                    vol.Required(CONF_PAIRING_NAME, default=self._pairing_name): str,
                }
            ),
            errors=errors,
        )

    @staticmethod
    async def _async_check_host(host: str, gateway_uuid: str) -> str | None:
        """Return why an address is not that of the expected gateway.

        Without an answer to the discovery, which other networks may block,
        the gateway identifies itself on a TLS connection.
        """
        expected = UUID(gateway_uuid)
        discovered = await discover_gateways([host], first=True)
        if discovered:
            return None if expected in discovered else "wrong_gateway"
        try:
            await check_gateway_identity(host, expected)
        except TransportError:
            return "cannot_connect"
        except ProtocolError:
            return "cannot_verify_gateway"
        return None


class OptionsFlow(OptionsFlowWithReload):
    """Set how often the units are asked for their values."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and save the options."""
        if user_input is not None:
            return self.async_create_entry(
                data={CONF_TELEMETRY_INTERVAL: int(user_input[CONF_TELEMETRY_INTERVAL])}
            )
        interval = self.config_entry.options.get(
            CONF_TELEMETRY_INTERVAL, DEFAULT_TELEMETRY_INTERVAL
        )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_TELEMETRY_INTERVAL, default=interval
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=MAXIMUM_TELEMETRY_INTERVAL,
                            step=1,
                            unit_of_measurement=UnitOfTime.MINUTES,
                            mode=NumberSelectorMode.BOX,
                        )
                    )
                }
            ),
            description_placeholders={"duty_cycle": self._duty_cycle()},
        )

    def _duty_cycle(self) -> str:
        """Return how much of the radio time is used, which the interval affects."""
        coordinator: ConnectBoxCoordinator | None = getattr(
            self.config_entry, "runtime_data", None
        )
        values = duty_cycle(coordinator.data) if coordinator is not None else None
        return f"{values[0]} %" if values is not None else "?"
