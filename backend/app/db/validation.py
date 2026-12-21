from urllib.parse import unquote, urlparse

from sqlalchemy.engine.url import URL, make_url
from sqlalchemy.exc import ArgumentError

APPROVED_HOSTS = frozenset({"localhost", "127.0.0.1"})
APPROVED_PORT = 5433
APPROVED_MAIN_DB = "twiggy_genie"
APPROVED_TEST_DB = "twiggy_genie_m12_test"


def validate_database_url(url: str | None, *, allowed_db: str) -> str:
    """Strictly validate a PostgreSQL asyncpg URL using both urlparse and SQLAlchemy make_url."""
    if not url or not url.strip():
        raise RuntimeError(f"Database URL must be set for '{allowed_db}'.")

    raw = url.strip()
    try:
        parsed = urlparse(raw)
        parsed_port = parsed.port
        sa_url: URL = make_url(raw)
    except (ValueError, ArgumentError) as exc:
        raise RuntimeError("Malformed database URL.") from exc

    if parsed.scheme != "postgresql+asyncpg":
        raise RuntimeError(f"Unsupported database scheme: '{parsed.scheme}'.")
    if parsed.query or parsed.fragment or parsed.params:
        raise RuntimeError(
            "Database URL must not contain query parameters, params, or fragments."
        )
    if not parsed.username or not parsed.password:
        raise RuntimeError("Database URL must include username and password.")
    if parsed.hostname not in APPROVED_HOSTS or parsed_port != APPROVED_PORT:
        raise RuntimeError(
            f"Refusing non-local or unexpected host/port: {parsed.hostname}:{parsed_port}."
        )
    raw_path = parsed.path.lstrip("/")
    if not raw_path or "/" in raw_path or raw_path != allowed_db:
        raise RuntimeError(
            f"Refusing database '{raw_path}'; only '{allowed_db}' is allowlisted."
        )

    # Independently validate SQLAlchemy's parsed URL object
    if sa_url.drivername != "postgresql+asyncpg":
        raise RuntimeError(
            f"Unsupported SQLAlchemy drivername: '{sa_url.drivername}'."
        )
    if sa_url.host not in APPROVED_HOSTS or sa_url.port != APPROVED_PORT:
        raise RuntimeError(
            f"Refusing SQLAlchemy target host/port: {sa_url.host}:{sa_url.port}."
        )
    if sa_url.database != allowed_db:
        raise RuntimeError(
            f"Refusing SQLAlchemy database '{sa_url.database}'; only '{allowed_db}' is allowlisted."
        )
    if not sa_url.username or not sa_url.password:
        raise RuntimeError("SQLAlchemy URL must include username and password.")
    if sa_url.query:
        raise RuntimeError("SQLAlchemy URL must not contain query parameters.")

    # Reject any parser disagreement on effective target or credentials
    if (
        parsed.scheme != sa_url.drivername
        or parsed.hostname != sa_url.host
        or parsed_port != sa_url.port
        or raw_path != sa_url.database
        or unquote(parsed.username) != sa_url.username
        or unquote(parsed.password) != sa_url.password
    ):
        raise RuntimeError("Database URL parser disagreement detected.")

    return sa_url.render_as_string(hide_password=False)


def build_test_database_url(main_url: str | None) -> str:
    """Validate the main database URL and derive the allowlisted disposable test URL."""
    validated_main = validate_database_url(main_url, allowed_db=APPROVED_MAIN_DB)
    sa_url = make_url(validated_main).set(database=APPROVED_TEST_DB)
    return validate_database_url(
        sa_url.render_as_string(hide_password=False),
        allowed_db=APPROVED_TEST_DB,
    )
