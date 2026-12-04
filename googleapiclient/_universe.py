# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Universe domain compatibility helpers.

Prefers ``google.api_core.universe`` helpers when available (>= 2.45.0) and
falls back to local copies for older ``google-api-core`` releases (2.18.0 -
2.44.x).
"""

import collections.abc
import os

from google.api_core import client_options as client_options_lib
from google.auth import compute_engine
from google.auth import credentials as google_auth_credentials

GOOGLE_CLOUD_UNIVERSE_DOMAIN = "GOOGLE_CLOUD_UNIVERSE_DOMAIN"
DEFAULT_UNIVERSE = "googleapis.com"

try:
    from google.api_core import universe as api_core_universe

    HAS_UNIVERSE = True
except ImportError:  # pragma: NO COVER
    api_core_universe = None
    HAS_UNIVERSE = False

try:
    from google.auth.aio import credentials as _aio_credentials

    _ANONYMOUS_CREDENTIAL_TYPES = (
        google_auth_credentials.AnonymousCredentials,
        _aio_credentials.AnonymousCredentials,
    )
except ImportError:  # pragma: NO COVER
    _ANONYMOUS_CREDENTIAL_TYPES = (google_auth_credentials.AnonymousCredentials,)


class APICoreVersionError(ValueError):
    def __init__(self):
        message = (
            "google-api-core >= 2.18.0 is required to use the universe domain feature."
        )
        super().__init__(message)


# TODO(https://github.com/googleapis/google-cloud-python/issues/19297): Replace with
# google.api_core.universe.resolve_client_universe once minimum allowed
# google-api-core version exceeds 2.44.0.
def _fallback_resolve_client_universe(client_options=None):
    """Fallback matching ``google.api_core.universe.resolve_client_universe``."""
    if client_options is None:
        options_universe = None
    elif isinstance(client_options, collections.abc.Mapping):
        options_universe = client_options.get("universe_domain")
    elif isinstance(client_options, client_options_lib.ClientOptions):
        options_universe = client_options.universe_domain
    else:
        raise TypeError(
            "client_options must be a ClientOptions instance, Mapping, or None; "
            f"got {type(client_options).__name__}"
        )
    return api_core_universe.determine_domain(
        options_universe,
        os.getenv(GOOGLE_CLOUD_UNIVERSE_DOMAIN),
    )


# TODO(https://github.com/googleapis/google-cloud-python/issues/19297): Replace with
# google.api_core.universe.validate_credentials_universe once minimum allowed
# google-api-core version exceeds 2.44.0.
def _fallback_validate_credentials_universe(client_universe, credentials):
    """Fallback matching ``google.api_core.universe.validate_credentials_universe``."""
    if credentials is None or isinstance(credentials, _ANONYMOUS_CREDENTIAL_TYPES):
        return
    if isinstance(credentials, compute_engine.Credentials) and not getattr(
        credentials, "_universe_domain_cached", False
    ):
        return
    api_core_universe.compare_domains(client_universe, credentials)


try:
    from google.api_core.universe import resolve_client_universe
except ImportError:  # pragma: NO COVER
    resolve_client_universe = _fallback_resolve_client_universe

try:
    from google.api_core.universe import validate_credentials_universe
except ImportError:  # pragma: NO COVER
    validate_credentials_universe = _fallback_validate_credentials_universe


def check_api_core_compatible_with_credentials_universe(credentials):
    """Raise APICoreVersionError if credentials require universe support."""
    if not HAS_UNIVERSE:
        credentials_universe = getattr(credentials, "universe_domain", None)
        if credentials_universe and credentials_universe != DEFAULT_UNIVERSE:
            raise APICoreVersionError


def resolve_universe_domain(client_options=None):
    """Resolve the client's universe domain, accounting for older api-core.

    Follows AIP-4113 precedence: ``client_options.universe_domain``, then
    ``GOOGLE_CLOUD_UNIVERSE_DOMAIN``, then ``"googleapis.com"``.

    Args:
      client_options: Mapping object or google.api_core.client_options, client
        options to set user options on the client. If None, falls back to
        ``GOOGLE_CLOUD_UNIVERSE_DOMAIN`` and then ``"googleapis.com"``.

    Returns:
      The resolved universe domain string, or None if the installed version of
      google-api-core does not support universe domains.

    Raises:
      google.api_core.universe.EmptyUniverseError: If the configured universe
        domain is an empty string.
      APICoreVersionError: If a universe domain is configured via
        ``client_options`` or a non-default ``GOOGLE_CLOUD_UNIVERSE_DOMAIN``
        environment variable and the installed version of google-api-core does
        not support universe domains.
      TypeError: If ``client_options`` is not a ``ClientOptions`` instance,
        ``Mapping``, or ``None``.
    """
    if HAS_UNIVERSE:
        return resolve_client_universe(client_options)
    # Older google-api-core (< 2.18.0) cannot route to non-default universes;
    # fail before any request if a universe is configured.
    if client_options is None:
        options_universe = None
    elif isinstance(client_options, collections.abc.Mapping):
        options_universe = client_options.get("universe_domain")
    else:
        # Versions of google-api-core that predate universe domains have no
        # `universe_domain` attribute on ClientOptions.
        options_universe = getattr(client_options, "universe_domain", None)
    env_universe = os.getenv(GOOGLE_CLOUD_UNIVERSE_DOMAIN)
    if options_universe or (env_universe and env_universe != DEFAULT_UNIVERSE):
        raise APICoreVersionError
    return None
