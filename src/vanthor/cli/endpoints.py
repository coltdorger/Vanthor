"""Reading the keys of OpenAI-compatible endpoints (ADR-0024, section 4.4).

An endpoints file holds no key, only the name of the variable that holds one
(``key_env``, shaped ``VANTHOR_<NAME>_API_KEY``). **The value is read here, in
one function, at the moment a provider is built**, and nowhere else:

* from the process environment, for every command;
* else, **only for a command a person typed at a terminal** (``vanthor
  run``), from the one line of ``.env`` in the working directory that
  :func:`vanthor.config.envfile.read_variable` reads by hand: never a loader,
  never expanded, nothing put into the environment.

**The worker reads the environment only** (``dot_env=False``). The process
that runs unattended, model-chosen work has no reader of a file a person
keeps credentials in (ADR-0022, decision 123, unchanged). On an always-on box
the service manager hands the worker its environment.

A key is read only for an endpoint the selected provider can reach: the
endpoint itself, or the endpoints the selected router's or chain's routes
name. It becomes a ``SecretStr`` in the provider's configuration, goes into
one header, and is given to the redaction of everything a run stores
(:func:`key_values`).
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import SecretStr

from vanthor.config.envfile import EnvFileError, read_variable
from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError
from vanthor.gateway.factory import ProviderConfig
from vanthor.gateway.openai_compat import Endpoint

ENV_FILE = ".env"


def _needed(config: ProviderConfig) -> list[Endpoint]:
    """The endpoints the provider of ``config`` can send a request to."""
    names = [config.provider, *(route.provider for route in config.routes)]
    found = (config.endpoint(name) for name in names)
    return [endpoint for endpoint in found if endpoint is not None]


def _key_source(variable: str, *, dot_env: bool) -> str:
    """The value of ``variable``, or ``""``. **The one place an endpoint's
    key is read.** Raises :class:`ConfigurationError` with words that never
    hold the value or anything else of the file."""
    value = os.environ.get(variable, "")
    if not value and dot_env:
        try:
            value = read_variable(Path.cwd() / ENV_FILE, variable) or ""
        except EnvFileError as exc:
            raise ConfigurationError(f"the key {variable} can't be read: {exc}") from None
    return value


def provider_config(settings: Settings, *, dot_env: bool) -> ProviderConfig:
    """``settings.provider_config()`` with the keys its endpoints need.

    ``dot_env`` is True only where a person typed the command. An endpoint
    whose key is found nowhere gets none here, and building its provider
    then fails with the name of the variable to set.
    """
    config = settings.provider_config()
    keys: dict[str, SecretStr] = {}
    for endpoint in _needed(config):
        if endpoint.key_env is None:
            continue
        value = _key_source(endpoint.key_env, dot_env=dot_env)
        if value:
            keys[endpoint.name] = SecretStr(value)
    return config.model_copy(update={"endpoint_keys": keys}) if keys else config


def key_values(config: ProviderConfig) -> frozenset[str]:
    """The key values ``config`` holds, for redaction and for nothing else."""
    return frozenset(key.get_secret_value() for key in config.endpoint_keys.values())
