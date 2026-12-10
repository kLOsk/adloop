"""Google Search Console API client wrapper."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from googleapiclient.discovery import Resource

    from adloop.config import AdLoopConfig


def get_gsc_client(config: AdLoopConfig) -> Resource:
    """Return an authenticated Google Search Console API client."""
    from googleapiclient.discovery import build

    from adloop.auth import get_gsc_credentials

    credentials = get_gsc_credentials(config)
    return build(
        "searchconsole", "v1", credentials=credentials, cache_discovery=False
    )


def get_gsc_write_client(config: AdLoopConfig) -> Resource:
    """Search Console API client with the read-write scope.

    Raises unless ``gsc.write_enabled`` is set (see
    :func:`adloop.auth.get_gsc_write_credentials`).
    """
    from googleapiclient.discovery import build

    from adloop.auth import get_gsc_write_credentials

    credentials = get_gsc_write_credentials(config)
    return build(
        "searchconsole", "v1", credentials=credentials, cache_discovery=False
    )
