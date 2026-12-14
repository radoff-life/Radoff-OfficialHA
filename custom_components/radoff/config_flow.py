"""Config flow for radoff integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import (
    CONF_API_KEY,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
)
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import instance_id
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    API,
    APIConnectionError,
    APIKeyLimitError,
    AuthChallengeRequiredError,
    AuthInvalidError,
    AuthUnavailableError,
    installation_id,
)
from .const import (
    AUTH_MODE_API_KEY,
    AUTH_MODE_PASSWORD,
    CONF_AUTH_MODE,
    CONF_DOMAIN_PREFIX,
    CONF_INDEX,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    environment,
)
from .issues import async_forget_api_key_not_ready

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


_PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
    }
)

STEP_REAUTH_CONFIRM_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
    }
)


async def validate_input(
    hass: HomeAssistant,
    data: dict[str, Any],
) -> dict[str, Any]:
    """
    Validate the user input allows us to connect, and discover the user's domains.

    Every outcome this module can interpret becomes a distinct local error -
    `UnsupportedChallengeError`, `InvalidAuthError`, `CannotConnectError` -
    so none of them reaches the callers' generic clause as "unknown".
    """
    api = API(
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
    )

    try:
        await hass.async_add_executor_job(api.connect)
        domains = await hass.async_add_executor_job(api.list_domains)
    except AuthChallengeRequiredError as err:
        raise UnsupportedChallengeError(err.challenge_name) from err
    except AuthInvalidError as err:
        raise InvalidAuthError from err
    except (AuthUnavailableError, APIConnectionError) as err:
        raise CannotConnectError from err

    return {
        "title": "Radoff",
        "username": data[CONF_USERNAME],
        "domains": domains,
        # The already-authenticated client, so a caller needing one more
        # request reuses this session instead of logging in a second time.
        "api": api,
    }


async def async_mint_api_key(hass: HomeAssistant, api: API) -> str:
    """
    Mint the public layer's key for this Home Assistant instance and `api`'s user.

    Minting again from the same instance rotates the key it held, so a
    re-auth or a reinstall never adds one. Every failure becomes a
    `MintError` whose `reason` is the form error to show.
    """
    try:
        user_sub = await hass.async_add_executor_job(api.user_sub)
        installation = installation_id(await instance_id.async_get(hass), user_sub)
        return await hass.async_add_executor_job(api.mint_api_key, installation)
    except (
        APIConnectionError,
        AuthUnavailableError,
        AuthInvalidError,
        AuthChallengeRequiredError,
    ) as err:
        reason = next(reason for kind, reason in _MINT_REASONS if isinstance(err, kind))
        raise MintError(reason) from err
    except Exception as err:
        _LOGGER.exception("Unexpected exception while creating the API key")
        reason = "unknown"
        raise MintError(reason) from err


# The form error each failure to mint is shown as, the most specific first:
# the key limit is a kind of connection error.
_MINT_REASONS: tuple[tuple[type[Exception], str], ...] = (
    (APIKeyLimitError, "too_many_keys"),
    (APIConnectionError, "cannot_connect"),
    (AuthUnavailableError, "cannot_connect"),
    (AuthInvalidError, "invalid_auth"),
    (AuthChallengeRequiredError, "invalid_auth"),
)


def domain_choices(domains: list[dict[str, Any]]) -> dict[str, str]:
    """
    Return `{domain_prefix: label}` for the domains of a `list_domains()` response.

    Each element wraps the domain next to the caller's role in it. The value
    persisted is `prefix`, what every domain-scoped call takes as a query
    parameter; the label is `name`, since most prefixes are UUID fragments a
    user would be guessing between, falling back to the prefix.

    An element without a prefix is skipped rather than raising: one
    malformed entry is no reason to refuse the rest of the list.
    """
    choices: dict[str, str] = {}

    for element in domains:
        domain = element.get("domain") or {}
        prefix = domain.get("prefix")
        if not prefix:
            # Its keys, not the element: what it holds is the API's to
            # decide, and a domain this integration cannot use is exactly the
            # one whose contents are unknown.
            _LOGGER.debug(
                "Skipping a domain with no prefix, carrying the keys %s",
                sorted(element),
            )
            continue
        choices[prefix] = domain.get("name") or prefix

    return choices


class ConfigPatternFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for radoff."""

    VERSION = CONFIG_ENTRY_VERSION
    MINOR_VERSION = CONFIG_ENTRY_MINOR_VERSION

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._user_input: dict[str, Any] = {}
        self._username: str = ""
        self._api: API | None = None
        self._domain_choices: dict[str, str] = {}
        self._domain_prefix: str = ""
        # The form a failed mint is shown on, which is the one that led to it.
        self._last_step: str = "user"

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> RadoffOptionsFlow:  # noqa: ARG004
        """Create the options flow; Home Assistant hands it `config_entry` itself."""
        return RadoffOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)
            except UnsupportedChallengeError:
                # Never create an entry for an account Cognito is asking a
                # challenge for: it could never authenticate.
                return self.async_abort(reason="unsupported_challenge")
            except CannotConnectError:
                errors["base"] = "cannot_connect"
            except InvalidAuthError:
                errors["base"] = "invalid_auth"
            except Exception:
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                choices = domain_choices(info["domains"])

                if not choices:
                    return self.async_abort(reason="no_domains")

                self._user_input = user_input
                self._username = info["username"]
                self._api = info["api"]

                if len(choices) == 1:
                    # One domain is an answer, not a question: the step is
                    # skipped rather than shown pre-selected.
                    self._last_step = "user"
                    return await self._async_create_entry(next(iter(choices)))

                self._domain_choices = choices
                return await self.async_step_domain()

        return self._show_user_form(errors)

    @callback
    def _show_user_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        """Show the credentials form."""
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_DATA_SCHEMA,
                {CONF_USERNAME: self._username} if self._username else {},
            ),
            errors=errors,
        )

    async def async_step_domain(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle domain selection for accounts with access to more than one domain."""
        if user_input is not None:
            self._last_step = "domain"
            return await self._async_create_entry(user_input[CONF_DOMAIN_PREFIX])

        return self._show_domain_form({})

    @callback
    def _show_domain_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        """Show the domain choice."""
        return self.async_show_form(
            step_id="domain",
            data_schema=vol.Schema(
                {vol.Required(CONF_DOMAIN_PREFIX): vol.In(self._domain_choices)}
            ),
            errors=errors,
        )

    async def _async_has_supported_devices(self, domain_prefix: str) -> bool:
        """
        Answer whether the chosen domain holds a device this integration supports.

        The client already leaves out every other type, so an empty list is
        the answer. Only that counts: any failure returns `True`, because the
        check then has no opinion and the first refresh handles a broken
        backend far better than this form can.
        """
        if self._api is None:
            return True

        self._api.domain_prefix = domain_prefix

        try:
            devices = await self.hass.async_add_executor_job(self._api.get_devices)
        except Exception:
            # No failure of this optional check may block a setup, so every
            # one of them is caught and answered the same way.
            _LOGGER.debug(
                "Could not check whether domain %s has devices; "
                "continuing with the setup",
                domain_prefix,
                exc_info=True,
            )
            return True

        return bool(devices)

    async def _async_create_entry(self, domain_prefix: str) -> ConfigFlowResult:
        """
        Create the entry for the chosen domain, warning first if it has nothing to show.

        The account is checked before the warning, so one already configured
        aborts as such rather than after a question about its devices.
        """
        # Normalized only as the identity key. What is persisted and
        # authenticated with stays as typed: Cognito may be case-sensitive.
        await self.async_set_unique_id(self._username.strip().lower())
        self._abort_if_unique_id_configured()

        self._domain_prefix = domain_prefix
        if not await self._async_has_supported_devices(domain_prefix):
            return await self.async_step_no_supported_devices()

        return await self._async_persist_entry()

    async def async_step_no_supported_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """
        Warn that the domain has no supported device, then create the entry anyway.

        A domain may receive a Now+ or a Sense later, and the entry is what
        will show it. Submitting does not check the devices again.
        """
        if user_input is not None:
            self._abort_if_unique_id_configured()
            self._last_step = "no_supported_devices"
            return await self._async_persist_entry()

        return self._show_no_supported_devices_form({})

    @callback
    def _show_no_supported_devices_form(
        self, errors: dict[str, str]
    ) -> ConfigFlowResult:
        """Show the no-supported-device warning."""
        return self.async_show_form(
            step_id="no_supported_devices", data_schema=vol.Schema({}), errors=errors
        )

    async def _async_persist_entry(self) -> ConfigFlowResult:
        """
        Persist the config entry with the domain chosen in this flow.

        Where the public layer exists the entry keeps a freshly minted key
        instead of the password; a key that cannot be minted is an error on
        the form that led here, never a fallback onto the password.
        """
        data: dict[str, Any] = {
            CONF_USERNAME: self._user_input[CONF_USERNAME],
            CONF_DOMAIN_PREFIX: self._domain_prefix,
        }
        if not environment().public_api or self._api is None:
            data |= {
                CONF_PASSWORD: self._user_input[CONF_PASSWORD],
                CONF_AUTH_MODE: AUTH_MODE_PASSWORD,
            }
        else:
            try:
                api_key = await async_mint_api_key(self.hass, self._api)
            except MintError as err:
                errors = {"base": err.reason}
                if self._last_step == "domain":
                    return self._show_domain_form(errors)
                if self._last_step == "no_supported_devices":
                    return self._show_no_supported_devices_form(errors)
                return self._show_user_form(errors)
            data |= {CONF_AUTH_MODE: AUTH_MODE_API_KEY, CONF_API_KEY: api_key}

        return self.async_create_entry(
            title="Radoff", data=data, options={CONF_INDEX: True}
        )

    async def async_step_reauth(
        self,
        entry_data: Mapping[str, Any],  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Handle re-authentication triggered by `ConfigEntryAuthFailed`."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """
        Ask for the new password and validate it.

        A single-field form: the username is shown but not editable, since
        changing the account is a reconfigure. `unique_id` is never touched,
        so re-auth cannot create a duplicate entry, and the entity history
        stays. Where the public layer exists, the password is used once to
        mint a key and is not kept, which is also how a password entry moves
        onto a key. A password entry whose key cannot be minted keeps the new
        password instead: it still works, and the switch repair stays.
        """
        errors: dict[str, str] = {}

        reauth_entry = self._get_reauth_entry()
        username = reauth_entry.data[CONF_USERNAME]

        if user_input is not None:
            data = {**reauth_entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]}
            try:
                info = await validate_input(self.hass, data)
            except UnsupportedChallengeError:
                return self.async_abort(reason="reauth_unsupported_challenge")
            except CannotConnectError:
                errors["base"] = "cannot_connect"
            except InvalidAuthError:
                errors["base"] = "invalid_auth"
            except Exception:
                _LOGGER.exception("Unexpected exception during reauth")
                errors["base"] = "unknown"
            else:
                return await self._async_finish_reauth(
                    reauth_entry, data, info["api"], errors
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_CONFIRM_DATA_SCHEMA,
            description_placeholders={"username": username},
            errors=errors,
        )

    async def _async_finish_reauth(
        self,
        entry: ConfigEntry,
        data: dict[str, Any],
        api: API,
        errors: dict[str, str],
    ) -> ConfigFlowResult:
        """Store what a successful re-auth leaves the entry with, and reload it."""
        password_data = {k: v for k, v in data.items() if k != CONF_API_KEY}
        password_data[CONF_AUTH_MODE] = AUTH_MODE_PASSWORD
        if not environment().public_api:
            return self.async_update_reload_and_abort(entry, data=password_data)

        try:
            api_key = await async_mint_api_key(self.hass, api)
        except MintError as err:
            if entry.data.get(CONF_AUTH_MODE) != AUTH_MODE_API_KEY:
                return self.async_update_reload_and_abort(entry, data=password_data)
            errors["base"] = err.reason
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=STEP_REAUTH_CONFIRM_DATA_SCHEMA,
                description_placeholders={"username": entry.data[CONF_USERNAME]},
                errors=errors,
            )

        key_data = {k: v for k, v in data.items() if k != CONF_PASSWORD}
        key_data |= {CONF_AUTH_MODE: AUTH_MODE_API_KEY, CONF_API_KEY: api_key}
        async_forget_api_key_not_ready(self.hass, entry)
        return self.async_update_reload_and_abort(entry, data=key_data)


class RadoffOptionsFlow(OptionsFlowWithReload):
    """
    Handle an options flow for radoff.

    The poll interval and the index entities. Its bounds come from the
    constants, so moving those moves the form; saving reloads the entry.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and process the single options form."""
        if user_input is not None:
            # Voluptuous re-validates server-side whatever the frontend
            # sent, so a value below the floor never reaches here.
            return self.async_create_entry(data=user_input)

        current_scan_interval = self.config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )
        current_generate_index = self.config_entry.options.get(CONF_INDEX, True)

        options_schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCAN_INTERVAL, default=current_scan_interval
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=10,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="s",
                    )
                ),
                vol.Required(
                    CONF_INDEX, default=current_generate_index
                ): BooleanSelector(),
            }
        )

        return self.async_show_form(step_id="init", data_schema=options_schema)


class CannotConnectError(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuthError(HomeAssistantError):
    """Error to indicate there is invalid auth."""


class MintError(HomeAssistantError):
    """An API key could not be minted; `reason` is the form error to show."""

    def __init__(self, reason: str) -> None:
        """Store the form error this failure is shown as."""
        super().__init__(reason)
        self.reason = reason


class UnsupportedChallengeError(HomeAssistantError):
    """Cognito requires a challenge this flow cannot complete."""

    def __init__(self, challenge_name: str) -> None:
        """Store the Cognito challenge name that triggered this abort."""
        super().__init__(challenge_name)
        self.challenge_name = challenge_name
