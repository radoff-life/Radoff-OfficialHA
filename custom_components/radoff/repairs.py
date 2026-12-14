"""
Repairs fix flows: choosing the domain to poll, and moving onto an API key.

Repairs rather than part of the migration, which runs at startup and cannot
ask anything of anyone. The config flow's own validation is reused here.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

import probatio as vol
import requests
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.const import CONF_API_KEY, CONF_PASSWORD, CONF_USERNAME

from .api import (
    API,
    APIAuthError,
    APIConnectionError,
    AuthChallengeRequiredError,
    AuthInvalidError,
    AuthUnavailableError,
    PublicAPI,
)
from .config_flow import (
    CannotConnectError,
    InvalidAuthError,
    MintError,
    UnsupportedChallengeError,
    async_mint_api_key,
    domain_choices,
    validate_input,
)
from .const import (
    AUTH_MODE_API_KEY,
    CONF_AUTH_MODE,
    CONF_DOMAIN_PREFIX,
    ISSUE_SWITCH_TO_API_KEY,
)
from .issues import async_forget_api_key_not_ready

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# The outcomes the config flow's validation classifies, mapped to this flow's
# own abort reasons: same situations, worded for a repair not a setup form.
_ABORT_REASONS = {
    UnsupportedChallengeError: "unsupported_challenge",
    InvalidAuthError: "invalid_auth",
    CannotConnectError: "cannot_connect",
}


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """
    Build the fix flow of one of this integration's fixable issues.

    The entry id travels in the issue's `data` rather than being parsed back
    out of `issue_id`, which only says which flow: both domain issues share
    one, since they differ in what the user read, not in what has to happen
    next. The entry may be gone by the time the repair is opened, which
    aborts rather than raises.
    """
    entry_id = (data or {}).get("entry_id")
    entry = (
        hass.config_entries.async_get_entry(str(entry_id))
        if entry_id is not None
        else None
    )
    if issue_id.startswith(f"{ISSUE_SWITCH_TO_API_KEY}_"):
        return SwitchToApiKeyFlow(entry)
    return DomainRepairFlow(entry)


class DomainRepairFlow(RepairsFlow):
    """Discover - and if ambiguous, ask for - the `domain_prefix` of one entry."""

    def __init__(self, config_entry: ConfigEntry | None) -> None:
        """Store the entry to repair (`None` if it no longer exists)."""
        self._config_entry = config_entry
        self._domain_choices: dict[str, str] = {}

    @property
    def _entry(self) -> ConfigEntry:
        """Return the entry to repair, past the step that checks it exists."""
        # Read only after `async_step_confirm`, which aborts on a missing entry.
        return cast("ConfigEntry", self._config_entry)

    async def async_step_init(
        self,
        user_input: dict[str, str] | None = None,  # noqa: ARG002
    ) -> RepairsFlowResult:
        """Handle the first step of the fix flow."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Explain what is about to happen, then run discovery on confirmation."""
        if self._config_entry is None:
            return self.async_abort(reason="entry_not_found")

        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders={
                    "username": self._config_entry.data.get(
                        CONF_USERNAME, self._config_entry.title
                    )
                },
            )

        return await self._async_discover()

    async def _async_discover(self) -> RepairsFlowResult:
        """
        Look the account's domains up and either apply one or ask which.

        Every abort here leaves the Repairs issue in place (the flow manager
        only clears it for a flow that ends in anything but an abort), which
        is what we want: none of these outcomes leaves the entry usable, so
        the user must keep a way back to this repair once they have dealt
        with the cause.
        """
        if self._entry.data.get(CONF_AUTH_MODE) == AUTH_MODE_API_KEY:
            return await self._async_discover_with_key()

        try:
            info = await validate_input(self.hass, dict(self._entry.data))
        except (
            UnsupportedChallengeError,
            InvalidAuthError,
            CannotConnectError,
        ) as err:
            return self.async_abort(reason=_ABORT_REASONS[type(err)])
        except Exception:
            _LOGGER.exception("Unexpected exception while repairing the domain")
            return self.async_abort(reason="unknown")

        return await self._async_offer(info["domains"])

    async def _async_discover_with_key(self) -> RepairsFlowResult:
        """
        Look the domains up with the entry's API key: it holds no password.

        A key the layer refuses opens re-auth, which mints a new one; the
        issue stays, so the domain can be chosen once that is done.
        """
        entry = self._config_entry
        if entry is None:
            return self.async_abort(reason="entry_not_found")

        api = PublicAPI(entry.data[CONF_API_KEY])
        try:
            domains = await self.hass.async_add_executor_job(api.list_domains)
        except AuthInvalidError:
            entry.async_start_reauth(self.hass)
            return self.async_abort(reason="invalid_auth")
        except APIAuthError, requests.exceptions.RequestException:
            return self.async_abort(reason="cannot_connect")
        except Exception:
            _LOGGER.exception("Unexpected exception while repairing the domain")
            return self.async_abort(reason="unknown")

        return await self._async_offer(domains)

    async def _async_offer(self, domains: list[dict[str, Any]]) -> RepairsFlowResult:
        """Apply the only domain, or ask which one."""
        choices = domain_choices(domains)

        if not choices:
            return self.async_abort(reason="no_domains")

        if len(choices) == 1:
            return self._apply(next(iter(choices)))

        self._domain_choices = choices
        return await self.async_step_domain()

    async def async_step_domain(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Ask which domain to use, for accounts that can reach more than one."""
        if user_input is not None:
            return self._apply(user_input[CONF_DOMAIN_PREFIX])

        return self.async_show_form(
            step_id="domain",
            data_schema=vol.Schema(
                {vol.Required(CONF_DOMAIN_PREFIX): vol.In(self._domain_choices)}
            ),
        )

    def _apply(self, domain_prefix: str) -> RepairsFlowResult:
        """Write the resolved `domain_prefix` onto the entry and reload it."""
        entry = self._entry
        self.hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_DOMAIN_PREFIX: domain_prefix},
        )
        self.hass.config_entries.async_schedule_reload(entry.entry_id)

        _LOGGER.debug(
            "Repaired config entry %s with %s=%s",
            entry.entry_id,
            CONF_DOMAIN_PREFIX,
            domain_prefix,
        )

        return self.async_create_entry(data={})


class SwitchToApiKeyFlow(RepairsFlow):
    """Move one password entry onto an API key, minted with its stored password."""

    def __init__(self, config_entry: ConfigEntry | None) -> None:
        """Store the entry to switch (`None` if it no longer exists)."""
        self._config_entry = config_entry

    async def async_step_init(
        self,
        user_input: dict[str, str] | None = None,  # noqa: ARG002
    ) -> RepairsFlowResult:
        """Handle the first step of the fix flow."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """
        Explain the switch, then mint the key on confirmation.

        The password stays in the entry until the key has answered a poll,
        and setup deletes it then. A stored password that no longer works
        opens re-auth, which mints the key itself.
        """
        if self._config_entry is None:
            return self.async_abort(reason="entry_not_found")

        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders={
                    "username": self._config_entry.data.get(
                        CONF_USERNAME, self._config_entry.title
                    )
                },
            )

        return await self._async_switch(self._config_entry)

    async def _async_switch(self, entry: ConfigEntry) -> RepairsFlowResult:
        """Mint the key with the stored password, store it, and reload the entry."""
        api = API(
            username=entry.data[CONF_USERNAME], password=entry.data[CONF_PASSWORD]
        )
        try:
            await self.hass.async_add_executor_job(api.connect)
            api_key = await async_mint_api_key(self.hass, api)
        except AuthInvalidError, AuthChallengeRequiredError:
            entry.async_start_reauth(self.hass)
            return self.async_abort(reason="invalid_auth")
        except AuthUnavailableError, APIConnectionError:
            return self.async_abort(reason="cannot_connect")
        except MintError as err:
            if err.reason == "invalid_auth":
                entry.async_start_reauth(self.hass)
            return self.async_abort(reason=err.reason)
        except Exception:
            _LOGGER.exception("Unexpected exception while switching to an API key")
            return self.async_abort(reason="unknown")

        self.hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_AUTH_MODE: AUTH_MODE_API_KEY,
                CONF_API_KEY: api_key,
            },
        )
        async_forget_api_key_not_ready(self.hass, entry)
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        _LOGGER.info("Config entry %s switched to an API key", entry.entry_id)
        return self.async_create_entry(data={})
