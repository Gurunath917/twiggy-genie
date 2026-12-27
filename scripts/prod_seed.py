"""Explicit operator-only production seeding CLI for Twiggy Genie.

Unlike ``scripts/seed.py`` (which intentionally restricts seeding to local
``localhost``/``127.0.0.1:5433`` allowlisted databases), this script supports
managed PostgreSQL connections with TLS via ``DATABASE_URL`` + ``DB_SSL_MODE``
and requires explicit ``APP_ENV=production`` plus ``--confirm-production``.

The raw competition dataset is never committed to Git or baked into the Docker
image; operators supply ``--dataset-dir`` at release time.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import sys

from sqlalchemy import text
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = PROJECT_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import get_settings  # noqa: E402
from app.core.logging import redact_sensitive_text  # noqa: E402
from app.db.connect import prepare_asyncpg_url_and_connect_args  # noqa: E402
from app.services.seed_service import (  # noqa: E402
    SeedIntegrityError,
    SeedValidationError,
    seed_catalog,
    validate_dataset,
)

DEFAULT_DATASET_DIR = PROJECT_ROOT / "data" / "raw" / "twiggy_genie_v1"


def validate_production_seed_guard(*, app_env: str, confirm_production: bool, dry_run: bool) -> None:
    """Refuse accidental execution outside explicit production confirmation."""
    if not dry_run and not confirm_production:
        raise RuntimeError(
            "Refusing to seed production database without explicit --confirm-production flag."
        )
    if confirm_production and app_env != "production":
        raise RuntimeError(
            f"Refusing --confirm-production when APP_ENV='{app_env}' (must be 'production')."
        )


async def _run_prod_seed(dataset_dir: Path, *, dry_run: bool) -> int:
    dataset = validate_dataset(dataset_dir, enforce_baseline=True)
    print(
        f"Dataset validated: restaurants={len(dataset.restaurants)}, "
        f"dishes={len(dataset.dishes)}, checksum={dataset.checksum[:12]}..."
    )

    settings = get_settings()
    db_url, connect_args = prepare_asyncpg_url_and_connect_args(
        settings.database_url.get_secret_value(),
        db_ssl_mode=settings.db_ssl_mode,
        db_ssl_root_cert=settings.db_ssl_root_cert,
    )
    engine = create_async_engine(db_url, connect_args=connect_args, pool_pre_ping=True)
    try:
        async with async_sessionmaker(engine)() as session:
            tx = await session.begin()
            try:
                ver_exists = (
                    await session.execute(text("SELECT to_regclass('public.alembic_version')"))
                ).scalar_one()
                if ver_exists is None:
                    raise RuntimeError(
                        "Database schema is not migrated (missing alembic_version). Run alembic upgrade head first."
                    )
                rev = (
                    await session.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
                ).scalar_one_or_none()
                if not rev:
                    raise RuntimeError("alembic_version table is empty. Run alembic upgrade head first.")

                summary = await seed_catalog(session, dataset)
                if dry_run:
                    await tx.rollback()
                    print(f"Dry-run rolled back (alembic_version={rev}):")
                else:
                    await tx.commit()
                    print(f"Production seed committed (alembic_version={rev}):")
            except Exception:
                if tx.is_active:
                    await tx.rollback()
                raise

        print(
            f"  allergens:      +{summary.allergens.inserted} "
            f"~{summary.allergens.updated} ={summary.allergens.unchanged} "
            f"(total={summary.total_allergens})"
        )
        print(
            f"  restaurants:    +{summary.restaurants.inserted} "
            f"~{summary.restaurants.updated} ={summary.restaurants.unchanged} "
            f"deactivated={summary.restaurants.deactivated} "
            f"(total={summary.total_restaurants})"
        )
        print(
            f"  dishes:         +{summary.dishes.inserted} "
            f"~{summary.dishes.updated} ={summary.dishes.unchanged} "
            f"(total={summary.total_dishes})"
        )
        print(
            f"  dish_allergens: +{summary.dish_allergens.inserted} "
            f"-{summary.dish_allergens.deleted} ={summary.dish_allergens.unchanged} "
            f"(total={summary.total_dish_allergens})"
        )
        return 0
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Twiggy Genie operator-only production catalog seed CLI."
    )
    parser.add_argument(
        "--dataset-dir",
        type=Path,
        default=DEFAULT_DATASET_DIR,
        help="Path to externally mounted/supplied raw dataset directory.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate dataset files without connecting to PostgreSQL.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run seed inside a transaction and roll back after printing counts.",
    )
    parser.add_argument(
        "--confirm-production",
        action="store_true",
        help="Required explicit confirmation to commit seed rows (requires APP_ENV=production).",
    )
    args = parser.parse_args(argv)

    try:
        if args.validate_only:
            ds = validate_dataset(args.dataset_dir, enforce_baseline=True)
            print(
                f"Validation OK: restaurants={len(ds.restaurants)}, "
                f"dishes={len(ds.dishes)}, checksum={ds.checksum[:12]}..."
            )
            return 0

        app_env = os.getenv("APP_ENV", get_settings().app_env).strip().lower()
        validate_production_seed_guard(
            app_env=app_env,
            confirm_production=args.confirm_production,
            dry_run=args.dry_run,
        )
        return asyncio.run(_run_prod_seed(args.dataset_dir, dry_run=args.dry_run))
    except (SeedValidationError, SeedIntegrityError, RuntimeError, ValueError, ArgumentError) as exc:
        print(f"Production seed failed: {redact_sensitive_text(str(exc))}", file=sys.stderr)
        return 1
    except (SQLAlchemyError, OSError) as exc:
        print(
            f"Production seed failed due to database/IO error: {type(exc).__name__}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
