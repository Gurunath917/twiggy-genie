"""Managed PostgreSQL URL normalization and TLS configuration for asyncpg.

Cloud PostgreSQL providers commonly supply ``postgres://`` or ``postgresql://``
URLs with libpq-specific query parameters (``sslmode``, ``channel_binding``).
``asyncpg`` does not accept ``sslmode`` as a keyword argument and expects an
``ssl.SSLContext`` (or boolean) via ``connect_args``.
"""

from __future__ import annotations

import os
import ssl
from typing import Any

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

_SUPPORTED_SSL_MODES = frozenset({"disable", "require", "verify-ca", "verify-full"})
_STRIPPED_LIBPQ_QUERY_KEYS = frozenset({"sslmode", "ssl", "channel_binding", "sslrootcert"})


def _build_ssl_context(mode: str, *, root_cert: str | None) -> ssl.SSLContext | None:
    if mode == "disable":
        return None
    if mode == "require":
        # Encrypt transport without CA verification (matches libpq sslmode=require).
        # Prefer sslmode=verify-full whenever provider CAs are publicly trusted or supplied.
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    cafile: str | None = None
    if root_cert:
        if not os.path.isfile(root_cert):
            raise ValueError("Configured DB_SSL_ROOT_CERT file does not exist.")
        cafile = root_cert

    ctx = ssl.create_default_context(cafile=cafile)
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = (mode == "verify-full")
    return ctx


def prepare_asyncpg_url_and_connect_args(
    raw_url: str,
    *,
    db_ssl_mode: str | None = None,
    db_ssl_root_cert: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Normalize a PostgreSQL URL for asyncpg and build matching ``connect_args``.

    Never logs or echoes credentials in error messages.
    """
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError("DATABASE_URL must be a non-empty string.")
    try:
        sa_url = make_url(raw_url.strip())
    except ArgumentError as exc:
        raise ValueError("Malformed DATABASE_URL.") from exc

    driver = sa_url.drivername.lower()
    if driver in ("postgres", "postgresql"):
        sa_url = sa_url.set(drivername="postgresql+asyncpg")
    elif driver != "postgresql+asyncpg":
        raise ValueError(f"Unsupported database drivername: '{driver}'.")

    query = dict(sa_url.query)

    # Query params supply defaults only when explicit DB_SSL_MODE/DB_SSL_ROOT_CERT are unset.
    raw_url_sslmode = query.get("sslmode") or query.get("ssl")
    if isinstance(raw_url_sslmode, (list, tuple)):
        raw_url_sslmode = raw_url_sslmode[-1] if raw_url_sslmode else None

    raw_url_rootcert = query.get("sslrootcert")
    if isinstance(raw_url_rootcert, (list, tuple)):
        raw_url_rootcert = raw_url_rootcert[-1] if raw_url_rootcert else None

    effective_mode_raw = db_ssl_mode if db_ssl_mode is not None else raw_url_sslmode
    effective_root_cert = (
        db_ssl_root_cert.strip()
        if isinstance(db_ssl_root_cert, str) and db_ssl_root_cert.strip()
        else (raw_url_rootcert.strip() if isinstance(raw_url_rootcert, str) and raw_url_rootcert.strip() else None)
    )

    cleaned_query = {
        k: v for k, v in query.items() if k.lower() not in _STRIPPED_LIBPQ_QUERY_KEYS
    }
    sa_url = sa_url.set(query=cleaned_query)

    connect_args: dict[str, Any] = {}
    if effective_mode_raw is not None:
        normalized_mode = str(effective_mode_raw).strip().lower()
        if normalized_mode in ("true", "1"):
            normalized_mode = "require"
        elif normalized_mode in ("false", "0"):
            normalized_mode = "disable"
        if normalized_mode not in _SUPPORTED_SSL_MODES:
            raise ValueError(
                f"Unsupported DB SSL mode '{normalized_mode}'. "
                f"Allowed: {sorted(_SUPPORTED_SSL_MODES)}."
            )
        ctx = _build_ssl_context(normalized_mode, root_cert=effective_root_cert)
        if ctx is not None:
            connect_args["ssl"] = ctx

    return sa_url.render_as_string(hide_password=False), connect_args
