import argparse
import asyncio
import os
from pathlib import Path
import sys

from sqlalchemy import text
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = PROJECT_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import get_settings  # noqa: E402
from app.core.logging import redact_sensitive_text  # noqa: E402
from app.db.session import (  # noqa: E402
    dispose_engine,
    get_session_factory,
    reset_db_state_async,
)
from app.db.validation import (  # noqa: E402
    APPROVED_MAIN_DB,
    APPROVED_TEST_DB,
    build_test_database_url,
    validate_database_url,
)
from app.services.seed_service import (  # noqa: E402
    SeedIntegrityError,
    SeedValidationError,
    seed_catalog,
    validate_dataset,
)

DEFAULT_DATASET_DIR = PROJECT_ROOT / "data" / "raw" / "twiggy_genie_v1"


def resolve_target_url(target_db: str, confirm_main: bool) -> tuple[str, str]:
    """Validate and resolve the target database name and URL without leaking secrets."""
    main_url = get_settings().database_url.get_secret_value()
    if target_db == "test":
        if confirm_main:
            raise RuntimeError(
                "Conflicting arguments: --confirm-main cannot be used with --target-db test."
            )
        return APPROVED_TEST_DB, build_test_database_url(main_url)

    if target_db == "main":
        if not confirm_main:
            raise RuntimeError(
                "Refusing to seed main database without explicit --confirm-main flag."
            )
        return APPROVED_MAIN_DB, validate_database_url(
            main_url, allowed_db=APPROVED_MAIN_DB
        )

    raise RuntimeError(f"Unsupported target database mode: {target_db}")


async def _run_seed(
    dataset_dir: Path, expected_db_name: str, target_url: str
) -> int:
    dataset = validate_dataset(dataset_dir, enforce_baseline=True)
    print(
        f"Dataset validated: restaurants={len(dataset.restaurants)}, "
        f"dishes={len(dataset.dishes)}, checksum={dataset.checksum[:12]}..."
    )

    prev_db_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = target_url
    await reset_db_state_async()
    try:
        session_factory = get_session_factory()
        async with session_factory() as session:
            async with session.begin():
                actual_db = (
                    await session.execute(text("SELECT current_database()"))
                ).scalar_one()
                if actual_db != expected_db_name:
                    raise RuntimeError(
                        f"Connected database '{actual_db}' does not match '{expected_db_name}'."
                    )
                summary = await seed_catalog(session, dataset)

        print(f"Seed committed to '{expected_db_name}':")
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
        await dispose_engine()
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url
        await reset_db_state_async()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Twiggy Genie dataset validator and seed CLI."
    )
    parser.add_argument(
        "--dataset-dir",
        type=Path,
        default=DEFAULT_DATASET_DIR,
        help="Path to raw dataset directory.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate dataset files without connecting to a database.",
    )
    parser.add_argument(
        "--target-db",
        choices=("test", "main"),
        default="test",
        help="Target database ('test' = twiggy_genie_m12_test, 'main' = twiggy_genie).",
    )
    parser.add_argument(
        "--confirm-main",
        action="store_true",
        help="Required explicit confirmation when --target-db=main.",
    )
    args = parser.parse_args(argv)

    try:
        if args.validate_only:
            if args.confirm_main:
                raise RuntimeError(
                    "Conflicting arguments: --confirm-main cannot be used with --validate-only."
                )
            ds = validate_dataset(args.dataset_dir, enforce_baseline=True)
            print(
                f"Validation OK: restaurants={len(ds.restaurants)}, "
                f"dishes={len(ds.dishes)}, checksum={ds.checksum[:12]}..."
            )
            return 0

        expected_db, target_url = resolve_target_url(args.target_db, args.confirm_main)
        return asyncio.run(_run_seed(args.dataset_dir, expected_db, target_url))
    except (SeedValidationError, SeedIntegrityError, RuntimeError, ValueError, ArgumentError) as exc:
        print(f"Seed failed: {redact_sensitive_text(str(exc))}", file=sys.stderr)
        return 1
    except (SQLAlchemyError, OSError) as exc:
        print(
            f"Seed failed due to database connectivity/transaction error: {type(exc).__name__}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
