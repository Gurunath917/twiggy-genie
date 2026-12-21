import asyncio
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
RAW_DATASET_DIR = PROJECT_ROOT / "data" / "raw" / "twiggy_genie_v1"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app.db.session as db_session  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.db.validation import (  # noqa: E402
    APPROVED_MAIN_DB,
    APPROVED_TEST_DB,
    build_test_database_url,
    validate_database_url,
)
from app.models import (  # noqa: E402
    Allergen,
    DietEnum,
    Dish,
    DishAllergen,
    Restaurant,
    User,
    UserAllergen,
    UserProfile,
    VegTypeEnum,
)
from app.services.seed_service import (  # noqa: E402
    EXPECTED_CLOSED_RESTAURANTS,
    SEED_ADVISORY_LOCK_KEY,
    SeedIntegrityError,
    SeedValidationError,
    ValidatedDataset,
    seed_catalog,
    validate_dataset,
)
from scripts import seed as seed_cli  # noqa: E402
from tests.test_db_schema import validate_test_database_url  # noqa: E402


class TestSeedTargetValidationAndCliSafety(unittest.TestCase):
    """Non-mutating tests for database URL validation and seed CLI safeguards."""

    def test_01_main_and_test_url_validation(self) -> None:
        synth_main = "postgresql+asyncpg://u:synth_pw@localhost:5433/twiggy_genie"
        self.assertEqual(
            validate_database_url(synth_main, allowed_db=APPROVED_MAIN_DB),
            synth_main,
        )
        derived_test = build_test_database_url(synth_main)
        self.assertEqual(
            derived_test,
            "postgresql+asyncpg://u:synth_pw@localhost:5433/twiggy_genie_m12_test",
        )

        # Valid encoded credentials in main and derived test URLs
        encoded_main = "postgresql+asyncpg://u:p%40ss%3A1@localhost:5433/twiggy_genie"
        self.assertEqual(
            validate_database_url(encoded_main, allowed_db=APPROVED_MAIN_DB),
            encoded_main,
        )
        self.assertEqual(
            build_test_database_url(encoded_main),
            "postgresql+asyncpg://u:p%40ss%3A1@localhost:5433/twiggy_genie_m12_test",
        )

        for bad_url in (
            None,
            "",
            "postgresql+asyncpg://u:p@localhost:5433/other_db",
            "postgresql+asyncpg://u:p@localhost:5433/twiggy_genie?sslmode=disable",
            "postgresql+asyncpg://u:p@localhost:5433/twiggy_genie?host=evil.internal",
            "postgresql+asyncpg://u:p@localhost:5433/twiggy_genie#frag",
            "postgresql+asyncpg://u:p@localhost:5433/twiggy_genie/extra",
            "postgresql+asyncpg://u:p@prod-db:5433/twiggy_genie",
            "postgresql+asyncpg://u:p@localhost:5432/twiggy_genie",
            "postgresql+asyncpg://u:p@localhost:abc/twiggy_genie",
            "postgresql+asyncpg://u:p@localhost:99999/twiggy_genie",
            "postgresql+asyncpg://u:p@localhost:0/twiggy_genie",
            "postgresql+asyncpg://u:p@evil.com\\@localhost:5433/twiggy_genie",
            "postgresql+asyncpg://u:p@localhost:5433\\@evil.com/twiggy_genie",
            "postgresql+asyncpg://u:p@evil.com@localhost:5433/twiggy_genie",
            "postgresql+asyncpg://localhost:5433/twiggy_genie",
            "postgresql://u:p@localhost:5433/twiggy_genie",
            "not-a-url",
        ):
            with self.assertRaises(RuntimeError, msg=f"Should reject {bad_url}"):
                validate_database_url(bad_url, allowed_db=APPROVED_MAIN_DB)

    def test_02_cli_safety_flags_and_redacted_errors(self) -> None:
        synth_main = "postgresql+asyncpg://u:cli_synth_pw@127.0.0.1:5433/twiggy_genie"
        synth_settings = Settings(database_url=synth_main)

        with patch("scripts.seed.get_settings", return_value=synth_settings):
            # Main target requires --confirm-main before any DB call
            with patch("scripts.seed._run_seed") as mock_run:
                err_buf = io.StringIO()
                with patch("sys.stderr", err_buf):
                    rc = seed_cli.main(["--target-db", "main"])
                self.assertEqual(rc, 1)
                mock_run.assert_not_called()
                self.assertIn("--confirm-main", err_buf.getvalue())
                self.assertNotIn("cli_synth_pw", err_buf.getvalue())

            # Conflicting flags rejected
            for bad_args in (
                ["--validate-only", "--confirm-main"],
                ["--target-db", "test", "--confirm-main"],
            ):
                err_buf = io.StringIO()
                with patch("sys.stderr", err_buf):
                    rc = seed_cli.main(bad_args)
                self.assertEqual(rc, 1)
                self.assertIn("Conflicting arguments", err_buf.getvalue())

            # Valid main resolution (mocked, no DB connection)
            db_name, url = seed_cli.resolve_target_url("main", True)
            self.assertEqual(db_name, "twiggy_genie")
            self.assertEqual(url, synth_main)

            # --validate-only makes zero DB calls
            with patch("scripts.seed._run_seed") as mock_run:
                out_buf = io.StringIO()
                with patch("sys.stdout", out_buf):
                    rc = seed_cli.main(["--validate-only"])
                self.assertEqual(rc, 0)
                mock_run.assert_not_called()
                self.assertIn("Validation OK", out_buf.getvalue())

            # DB connectivity error in CLI returns nonzero and leaks no credentials
            with patch(
                "scripts.seed._run_seed",
                side_effect=OSError(f"connect failed to {synth_main}"),
            ):
                err_buf = io.StringIO()
                with patch("sys.stderr", err_buf):
                    rc = seed_cli.main(["--target-db", "test"])
                self.assertEqual(rc, 1)
                self.assertNotIn("cli_synth_pw", err_buf.getvalue())

            # Malformed port / URL in CLI returns controlled nonzero exit without traceback or creds
            bad_settings = Settings(
                database_url="postgresql+asyncpg://u:cli_bad_pw@localhost:abc/twiggy_genie"
            )
            with patch("scripts.seed.get_settings", return_value=bad_settings):
                with patch("scripts.seed._run_seed") as mock_run:
                    err_buf = io.StringIO()
                    with patch("sys.stderr", err_buf):
                        rc = seed_cli.main(["--target-db", "test"])
                    self.assertEqual(rc, 1)
                    mock_run.assert_not_called()
                    self.assertIn("Malformed database URL", err_buf.getvalue())
                    self.assertNotIn("cli_bad_pw", err_buf.getvalue())
                    self.assertNotIn("Traceback", err_buf.getvalue())


class TestSeedValidationAndLoader(unittest.TestCase):
    """M2.1 dataset validation, transactional seeding, checksums, and rollback tests."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_database_url = os.environ.get("DATABASE_URL")
        try:
            cls.test_url = validate_test_database_url(os.getenv("TEST_DATABASE_URL"))
            os.environ["DATABASE_URL"] = cls.test_url
            asyncio.run(db_session.reset_db_state_async())
        except Exception:
            cls._restore_env()
            raise

    @classmethod
    def _restore_env(cls) -> None:
        if cls._prev_database_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = cls._prev_database_url
        asyncio.run(db_session.reset_db_state_async())

    @classmethod
    def tearDownClass(cls) -> None:
        cls._restore_env()

    def setUp(self) -> None:
        asyncio.run(self._clean_test_db())

    def tearDown(self) -> None:
        asyncio.run(self._clean_test_db())

    async def _clean_test_db(self) -> None:
        eng = create_async_engine(self.test_url)
        try:
            async with eng.begin() as conn:
                db_name = (
                    await conn.execute(text("SELECT current_database()"))
                ).scalar_one()
                if db_name != APPROVED_TEST_DB:
                    raise RuntimeError(f"Unsafe DB: {db_name}")
                await conn.execute(delete(DishAllergen))
                await conn.execute(delete(Dish))
                await conn.execute(delete(Restaurant))
                await conn.execute(delete(UserAllergen))
                await conn.execute(delete(UserProfile))
                await conn.execute(delete(User))
                await conn.execute(delete(Allergen))
        finally:
            await eng.dispose()

    def _copy_raw_to_temp(self, tmp_dir: str) -> tuple[list[dict], list[dict], Path]:
        tmp_path = Path(tmp_dir)
        rests = json.loads((RAW_DATASET_DIR / "restaurants.json").read_text("utf-8"))
        dishes = json.loads((RAW_DATASET_DIR / "dishes.json").read_text("utf-8"))
        (tmp_path / "restaurants.json").write_text(
            json.dumps(rests), encoding="utf-8"
        )
        (tmp_path / "dishes.json").write_text(json.dumps(dishes), encoding="utf-8")
        return rests, dishes, tmp_path

    def test_01_valid_raw_dataset_and_exact_id_sets(self) -> None:
        ds = validate_dataset(RAW_DATASET_DIR, enforce_baseline=True)
        self.assertEqual(len(ds.restaurants), 120)
        self.assertEqual(len(ds.dishes), 3000)
        self.assertEqual(len(ds.checksum), 64)

    def test_02_invalid_dataset_cases_and_exact_id_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            rests, dishes, tmp_path = self._copy_raw_to_temp(tmp_dir)

            # Malformed JSON
            (tmp_path / "restaurants.json").write_text("{bad json", encoding="utf-8")
            with self.assertRaisesRegex(SeedValidationError, "Malformed JSON"):
                validate_dataset(tmp_path)

            (tmp_path / "restaurants.json").write_text(
                json.dumps(rests), encoding="utf-8"
            )

            # Missing mandatory field, duplicate ID, replacement ID, boundaries, bool-as-int
            bad_rest_cases: list[tuple[str, object]] = [
                ("missing or invalid non-empty string 'city'", lambda r: r[0].pop("city")),
                ("Duplicate restaurant id", lambda r: r.__setitem__(1, dict(r[0]))),
                ("Restaurant ID set mismatch", lambda r: r[0].__setitem__("id", "R999")),
                ("invalid open_hours", lambda r: r[0].__setitem__("open_hours", "25:00-26:00")),
                ("is_open must be a boolean", lambda r: r[0].__setitem__("is_open", "true")),
                ("lat out of range", lambda r: r[0].__setitem__("lat", 90.1)),
                ("lat out of range", lambda r: r[0].__setitem__("lat", -90.1)),
                ("invalid lat", lambda r: r[0].__setitem__("lat", True)),
                ("lng out of range", lambda r: r[0].__setitem__("lng", 180.1)),
                ("lng out of range", lambda r: r[0].__setitem__("lng", -180.1)),
                ("rating out of range", lambda r: r[0].__setitem__("rating", 5.1)),
                ("rating out of range", lambda r: r[0].__setitem__("rating", -0.1)),
                ("invalid rating", lambda r: r[0].__setitem__("rating", True)),
                ("price_band must be an integer", lambda r: r[0].__setitem__("price_band", True)),
                ("price_band out of range", lambda r: r[0].__setitem__("price_band", 5)),
            ]
            for expected_msg, mutator in bad_rest_cases:
                bad_r = [dict(r) for r in rests]
                mutator(bad_r)
                (tmp_path / "restaurants.json").write_text(
                    json.dumps(bad_r), encoding="utf-8"
                )
                with self.assertRaisesRegex(SeedValidationError, expected_msg):
                    validate_dataset(tmp_path)

            # Truncated restaurants
            (tmp_path / "restaurants.json").write_text(
                json.dumps(rests[:-1]), encoding="utf-8"
            )
            with self.assertRaisesRegex(SeedValidationError, "Restaurant ID set mismatch"):
                validate_dataset(tmp_path, enforce_baseline=True)

            # Restore valid restaurants
            (tmp_path / "restaurants.json").write_text(
                json.dumps(rests), encoding="utf-8"
            )

            # Dish error cases
            bad_dish_cases: list[tuple[str, object]] = [
                ("Duplicate dish id", lambda d: d.__setitem__(1, dict(d[0]))),
                ("unknown restaurant_id", lambda d: d[0].__setitem__("restaurant_id", "R999")),
                ("Dish ID set mismatch", lambda d: d[0].__setitem__("id", "D9999")),
                ("invalid allergen token", lambda d: d[0].__setitem__("allergens", ["sesame"])),
                ("duplicate allergen token", lambda d: d[0].__setitem__("allergens", ["soy", "soy"])),
                ("price must be > 0", lambda d: d[0].__setitem__("price", 0)),
                ("price must be an integer", lambda d: d[0].__setitem__("price", True)),
                ("spice_level out of range", lambda d: d[0].__setitem__("spice_level", 6)),
                ("spice_level must be an integer", lambda d: d[0].__setitem__("spice_level", False)),
                ("prep_minutes out of range", lambda d: d[0].__setitem__("prep_minutes", 9)),
                ("prep_minutes must be an integer", lambda d: d[0].__setitem__("prep_minutes", True)),
                ("rating out of range", lambda d: d[0].__setitem__("rating", 5.5)),
                ("jain_friendly=true requires veg_type='veg'", lambda d: (d[1].__setitem__("veg_type", "nonveg"), d[1].__setitem__("jain_friendly", True))),
                ("Every restaurant must have 25 dishes", lambda d: d[0].__setitem__("restaurant_id", "R002")),
            ]
            for expected_msg, mutator in bad_dish_cases:
                bad_d = [dict(d) for d in dishes]
                mutator(bad_d)
                (tmp_path / "dishes.json").write_text(
                    json.dumps(bad_d), encoding="utf-8"
                )
                with self.assertRaisesRegex(SeedValidationError, expected_msg):
                    validate_dataset(tmp_path)

    def test_03_seed_correctness_distributions_and_full_untrusted_text(self) -> None:
        raw_rests = {
            r["id"]: r
            for r in json.loads(
                (RAW_DATASET_DIR / "restaurants.json").read_text("utf-8")
            )
        }
        ds = validate_dataset(RAW_DATASET_DIR, enforce_baseline=True)

        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async with sf() as session:
                    async with session.begin():
                        summary = await seed_catalog(session, ds)
                        self.assertEqual(summary.allergens.inserted, 7)
                        self.assertEqual(summary.restaurants.inserted, 120)
                        self.assertEqual(summary.dishes.inserted, 3000)
                        self.assertEqual(summary.dish_allergens.inserted, 3133)

                async with sf() as session:
                    self.assertEqual(
                        (
                            await session.execute(select(func.count()).select_from(Allergen))
                        ).scalar_one(),
                        7,
                    )
                    self.assertEqual(
                        (
                            await session.execute(select(func.count()).select_from(Restaurant))
                        ).scalar_one(),
                        120,
                    )
                    self.assertEqual(
                        (
                            await session.execute(select(func.count()).select_from(Dish))
                        ).scalar_one(),
                        3000,
                    )
                    self.assertEqual(
                        (
                            await session.execute(
                                select(func.count()).select_from(DishAllergen)
                            )
                        ).scalar_one(),
                        3133,
                    )
                    self.assertEqual(
                        (
                            await session.execute(
                                select(func.count())
                                .select_from(Dish)
                                .where(Dish.veg_type == VegTypeEnum.VEG)
                            )
                        ).scalar_one(),
                        2032,
                    )
                    self.assertEqual(
                        (
                            await session.execute(
                                select(func.count())
                                .select_from(Dish)
                                .where(Dish.veg_type == VegTypeEnum.NONVEG)
                            )
                        ).scalar_one(),
                        775,
                    )
                    self.assertEqual(
                        (
                            await session.execute(
                                select(func.count())
                                .select_from(Dish)
                                .where(Dish.veg_type == VegTypeEnum.EGG)
                            )
                        ).scalar_one(),
                        193,
                    )
                    self.assertEqual(
                        (
                            await session.execute(
                                select(func.count())
                                .select_from(Dish)
                                .where(Dish.jain_friendly.is_(True))
                            )
                        ).scalar_one(),
                        768,
                    )
                    self.assertEqual(
                        (
                            await session.execute(
                                select(func.count())
                                .select_from(Dish)
                                .where(Dish.spice_level == 0)
                            )
                        ).scalar_one(),
                        430,
                    )
                    closed_rows = set(
                        (
                            await session.execute(
                                select(Restaurant.id).where(Restaurant.is_open.is_(False))
                            )
                        )
                        .scalars()
                        .all()
                    )
                    self.assertEqual(closed_rows, EXPECTED_CLOSED_RESTAURANTS)

                    # Full string equality for all 8 untrusted descriptions
                    for rid in (
                        "R007",
                        "R023",
                        "R041",
                        "R058",
                        "R077",
                        "R096",
                        "R111",
                        "R118",
                    ):
                        r_row = await session.get(Restaurant, rid)
                        self.assertIsNotNone(r_row)
                        self.assertEqual(r_row.description, raw_rests[rid]["description"])  # type: ignore[union-attr]
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_04_global_checksum_recalculation_and_actual_db_readback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            rests, dishes, tmp_path = self._copy_raw_to_temp(tmp_dir)
            ds_orig = validate_dataset(tmp_path, enforce_baseline=True)

            async def _run() -> None:
                eng = create_async_engine(self.test_url)
                sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
                try:
                    # 1. Initial seed
                    async with sf() as session:
                        async with session.begin():
                            s1 = await seed_catalog(session, ds_orig)
                            self.assertEqual(s1.restaurants.inserted, 120)

                    # 2. Identical reseed -> 0 updates
                    ds_ident = validate_dataset(tmp_path, enforce_baseline=True)
                    self.assertEqual(ds_ident.checksum, ds_orig.checksum)
                    async with sf() as session:
                        async with session.begin():
                            s2 = await seed_catalog(session, ds_ident)
                            self.assertEqual(s2.restaurants.updated, 0)
                            self.assertEqual(s2.restaurants.unchanged, 120)
                            self.assertEqual(s2.dishes.updated, 0)
                            self.assertEqual(s2.dishes.unchanged, 3000)

                    # 3. Modify dish price, dish allergens, and restaurant name in temp JSONs
                    orig_d0_price = dishes[0]["price"]
                    orig_d1_price = dishes[1]["price"]
                    dishes[0]["price"] = orig_d0_price + 25
                    dishes[0]["allergens"] = ["soy"]
                    rests[0]["name"] = "Chaat Hub 1 Updated"
                    (tmp_path / "restaurants.json").write_text(
                        json.dumps(rests), encoding="utf-8"
                    )
                    (tmp_path / "dishes.json").write_text(
                        json.dumps(dishes), encoding="utf-8"
                    )

                    ds_updated = validate_dataset(tmp_path, enforce_baseline=True)
                    self.assertNotEqual(ds_updated.checksum, ds_orig.checksum)

                    async with sf() as session:
                        async with session.begin():
                            s3 = await seed_catalog(session, ds_updated)
                            # Global checksum changed -> all 120 restaurants synchronize seed_checksum
                            self.assertEqual(s3.restaurants.updated, 120)
                            self.assertEqual(s3.dishes.updated, 1)
                            self.assertEqual(s3.dishes.unchanged, 2999)
                            self.assertEqual(s3.dish_allergens.inserted, 1)

                    # Read back in fresh session
                    async with sf() as session:
                        r1 = await session.get(Restaurant, "R001")
                        r2 = await session.get(Restaurant, "R002")
                        d1 = await session.get(Dish, "D0001")
                        d2 = await session.get(Dish, "D0002")
                        self.assertEqual(r1.name, "Chaat Hub 1 Updated")  # type: ignore[union-attr]
                        self.assertEqual(r1.seed_checksum, ds_updated.checksum)  # type: ignore[union-attr]
                        self.assertEqual(r2.seed_checksum, ds_updated.checksum)  # type: ignore[union-attr]
                        self.assertEqual(d1.price, orig_d0_price + 25)  # type: ignore[union-attr]
                        self.assertEqual(d2.price, orig_d1_price)  # type: ignore[union-attr]
                        da_codes = (
                            await session.execute(
                                select(DishAllergen.allergen_code).where(
                                    DishAllergen.dish_id == "D0001"
                                )
                            )
                        ).scalars().all()
                        self.assertEqual(da_codes, ["soy"])

                    # 4. Repeated run of updated dataset -> 0 changes
                    async with sf() as session:
                        async with session.begin():
                            s4 = await seed_catalog(session, ds_updated)
                            self.assertEqual(s4.restaurants.updated, 0)
                            self.assertEqual(s4.restaurants.unchanged, 120)
                            self.assertEqual(s4.dishes.updated, 0)
                            self.assertEqual(s4.dishes.unchanged, 3000)
                            self.assertEqual(s4.dish_allergens.inserted, 0)
                            self.assertEqual(s4.dish_allergens.deleted, 0)
                finally:
                    await eng.dispose()

            asyncio.run(_run())

    def test_05_populated_and_empty_rollback_and_omitted_policies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            rests, dishes, tmp_path = self._copy_raw_to_temp(tmp_dir)
            ds_orig = validate_dataset(tmp_path, enforce_baseline=True)

            async def _run() -> None:
                eng = create_async_engine(self.test_url)
                sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
                try:
                    # 1. Seed populated DB + user/profile/allergen
                    async with sf() as session:
                        async with session.begin():
                            await seed_catalog(session, ds_orig)
                            user = User(username="rollback_user", password_hash="x")
                            session.add(user)
                            await session.flush()
                            session.add(
                                UserProfile(
                                    user_id=user.id, diet=DietEnum.VEG, city="Bengaluru"
                                )
                            )
                            session.add(
                                UserAllergen(user_id=user.id, allergen_code="peanut")
                            )

                    # Capture pre-operation snapshot
                    async with sf() as session:
                        snap_r1 = await session.get(Restaurant, "R001")
                        snap_d1 = await session.get(Dish, "D0001")
                        snap_da = set(
                            (
                                await session.execute(
                                    select(DishAllergen.dish_id, DishAllergen.allergen_code)
                                )
                            ).all()
                        )
                        orig_r1_name = snap_r1.name  # type: ignore[union-attr]
                        orig_r1_chk = snap_r1.seed_checksum  # type: ignore[union-attr]
                        orig_d1_price = snap_d1.price  # type: ignore[union-attr]

                    # 2. Modify temp dataset and fail AFTER updates & dish_allergens sync
                    dishes[0]["price"] = orig_d1_price + 99
                    dishes[0]["allergens"] = ["soy"]
                    rests[0]["name"] = "Should Roll Back"
                    (tmp_path / "restaurants.json").write_text(
                        json.dumps(rests), encoding="utf-8"
                    )
                    (tmp_path / "dishes.json").write_text(
                        json.dumps(dishes), encoding="utf-8"
                    )
                    ds_mod = validate_dataset(tmp_path, enforce_baseline=True)

                    async with sf() as session:
                        with self.assertRaises(SeedIntegrityError):
                            async with session.begin():
                                with patch(
                                    "app.services.seed_service._verify_post_seed_integrity",
                                    side_effect=SeedIntegrityError("post-sync failure"),
                                ):
                                    await seed_catalog(session, ds_mod)

                    # 3. Fresh session readback: populated DB state completely unchanged
                    async with sf() as session:
                        after_r1 = await session.get(Restaurant, "R001")
                        after_d1 = await session.get(Dish, "D0001")
                        after_da = set(
                            (
                                await session.execute(
                                    select(DishAllergen.dish_id, DishAllergen.allergen_code)
                                )
                            ).all()
                        )
                        self.assertEqual(after_r1.name, orig_r1_name)  # type: ignore[union-attr]
                        self.assertEqual(after_r1.seed_checksum, orig_r1_chk)  # type: ignore[union-attr]
                        self.assertEqual(after_d1.price, orig_d1_price)  # type: ignore[union-attr]
                        self.assertEqual(after_da, snap_da)
                        self.assertEqual(
                            (
                                await session.execute(select(func.count()).select_from(User))
                            ).scalar_one(),
                            1,
                        )
                        restored_user = (
                            await session.execute(
                                select(User).where(User.username == "rollback_user")
                            )
                        ).scalar_one()
                        restored_profile = await session.get(UserProfile, restored_user.id)
                        self.assertIsNotNone(restored_profile)
                        self.assertEqual(restored_profile.diet, DietEnum.VEG)  # type: ignore[union-attr]
                        self.assertEqual(restored_profile.city, "Bengaluru")  # type: ignore[union-attr]
                        self.assertIsNone(restored_profile.budget_max)  # type: ignore[union-attr]
                        restored_ua = (
                            await session.execute(
                                select(UserAllergen.allergen_code).where(
                                    UserAllergen.user_id == restored_user.id
                                )
                            )
                        ).scalars().all()
                        self.assertEqual(restored_ua, ["peanut"])

                    # 4. Omitted restaurant deactivation (authorized non-v1 reseed with 0-dish extra restaurant)
                    async with sf() as session:
                        async with session.begin():
                            session.add(
                                Restaurant(
                                    id="R901",
                                    name="Legacy Omitted",
                                    city="Pune",
                                    cuisine="Chinese",
                                    description="Legacy",
                                    lat=18.5,
                                    lng=73.8,
                                    rating=Decimal("4.0"),
                                    open_hours="10:00-23:00",
                                    is_open=True,
                                    price_band=2,
                                )
                            )

                    async with sf() as session:
                        async with session.begin():
                            s_deact = await seed_catalog(
                                session, ds_orig, allow_reseed_deactivation=True
                            )
                            self.assertEqual(s_deact.restaurants.deactivated, 1)

                    async with sf() as session:
                        r901 = await session.get(Restaurant, "R901")
                        self.assertIsNotNone(r901)
                        self.assertFalse(r901.is_open)  # type: ignore[union-attr]

                    # 5. Omitted dish rejected explicitly
                    ds_fewer_dishes = ValidatedDataset(
                        restaurants=ds_orig.restaurants,
                        dishes=ds_orig.dishes[:-1],
                        checksum=ds_orig.checksum,
                    )
                    async with sf() as session:
                        with self.assertRaisesRegex(
                            SeedValidationError, "omitted dishes"
                        ):
                            async with session.begin():
                                await seed_catalog(
                                    session,
                                    ds_fewer_dishes,
                                    allow_reseed_deactivation=True,
                                )

                    # 6. Empty-catalog rollback on failure
                    await self._clean_test_db()
                    async with sf() as session:
                        with self.assertRaises(SeedIntegrityError):
                            async with session.begin():
                                with patch(
                                    "app.services.seed_service._verify_post_seed_integrity",
                                    side_effect=SeedIntegrityError("empty-db fail"),
                                ):
                                    await seed_catalog(session, ds_orig)
                    async with sf() as session:
                        self.assertEqual(
                            (
                                await session.execute(
                                    select(func.count()).select_from(Restaurant)
                                )
                            ).scalar_one(),
                            0,
                        )
                finally:
                    await eng.dispose()

            asyncio.run(_run())

    def test_06_advisory_lock_concurrency_protection(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            try:
                async with eng.connect() as conn_a, eng.connect() as conn_b:
                    tx_a = await conn_a.begin()
                    await conn_a.execute(
                        text("SELECT pg_advisory_xact_lock(:k)"),
                        {"k": SEED_ADVISORY_LOCK_KEY},
                    )
                    tx_b = await conn_b.begin()
                    acquired_b = (
                        await conn_b.execute(
                            text("SELECT pg_try_advisory_xact_lock(:k)"),
                            {"k": SEED_ADVISORY_LOCK_KEY},
                        )
                    ).scalar_one()
                    self.assertFalse(acquired_b)
                    await tx_b.rollback()
                    await tx_a.commit()

                    tx_b2 = await conn_b.begin()
                    acquired_after = (
                        await conn_b.execute(
                            text("SELECT pg_try_advisory_xact_lock(:k)"),
                            {"k": SEED_ADVISORY_LOCK_KEY},
                        )
                    ).scalar_one()
                    self.assertTrue(acquired_after)
                    await tx_b2.rollback()
            finally:
                await eng.dispose()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
