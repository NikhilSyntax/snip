import asyncio
import secrets
import string
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionFactory, engine
from app.core.security import hash_password
from app.modules.links.models import Link
from app.modules.users.models import User

BATCH_SIZE = 1000
TOTAL_LINKS = 10000


def random_code(length: int = 7) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


async def get_or_create_seed_user(session: AsyncSession) -> User:
    email = "seed_tester@example.com"
    stmt = select(User).where(User.email == email)
    result = await session.execute(stmt)
    user = result.scalar_one_or_none()

    if not user:
        user = User(
            email=email,
            password_hash=hash_password("SeedPassword123!"),
            email_verified_at=datetime.now(UTC),
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        print(f"Created seed user: {email} (ID: {user.id})")
    else:
        print(f"Using existing seed user: {email} (ID: {user.id})")

    return user


async def seed_links():
    print(f"Starting seed of {TOTAL_LINKS:,} links into database...")
    start_time = datetime.now(UTC)

    async with SessionFactory() as session:
        user = await get_or_create_seed_user(session)

        # Check existing count for this user
        count_stmt = (
            select(func.count()).select_from(Link).where(Link.owner_id == user.id)
        )
        current_count = (await session.execute(count_stmt)).scalar_one() or 0
        needed = max(0, TOTAL_LINKS - current_count)

        if needed == 0:
            print(f"Seed user already has {current_count:,} links. Skipping insertion.")
        else:
            print(f"Inserting {needed:,} links in batches of {BATCH_SIZE:,}...")
            base_time = datetime.now(UTC) - timedelta(days=365)
            inserted = 0

            while inserted < needed:
                batch_count = min(BATCH_SIZE, needed - inserted)
                records = []
                for i in range(batch_count):
                    seq = inserted + i
                    # Spread created_at across past year
                    created_at = base_time + timedelta(minutes=seq * 50)
                    records.append(
                        {
                            "code": f"s_{secrets.token_hex(4)}_{seq}",
                            "target_url": f"https://example.com/resources/article-{seq}?q=github",
                            "owner_id": user.id,
                            "expires_at": None
                            if seq % 5 != 0
                            else created_at + timedelta(days=30),
                            "created_at": created_at,
                            "updated_at": created_at,
                        }
                    )

                await session.execute(insert(Link), records)
                await session.commit()
                inserted += batch_count
                sys.stdout.write(
                    f"\rProgress: {inserted:,} / {needed:,} links inserted..."
                )
                sys.stdout.flush()

            print("\nInsertion complete!")

        # Pick row at offset 8,000 (page 400 with size 20) for cursor comparison
        probe_stmt = (
            select(Link.created_at, Link.id)
            .where(Link.owner_id == user.id)
            .order_by(Link.created_at.desc(), Link.id.desc())
            .offset(8000)
            .limit(1)
        )
        probe_row = (await session.execute(probe_stmt)).first()

        print("\n" + "=" * 70)
        print("EXPLAIN ANALYZE PERFORMANCE COMPARISON: OFFSET VS CURSOR")
        print("=" * 70)

        # 1. EXPLAIN ANALYZE for OFFSET (Page 400, Size 20 -> Offset 8000)
        offset_query = text(
            """
            EXPLAIN (ANALYZE, BUFFERS)
            SELECT id, code, target_url, created_at
            FROM links
            WHERE owner_id = :owner_id
            ORDER BY created_at DESC, id DESC
            OFFSET 8000
            LIMIT 20;
            """
        )
        print("\n--- [1] OFFSET PAGINATION (Page 400: OFFSET 8000 LIMIT 20) ---")
        offset_result = await session.execute(offset_query, {"owner_id": user.id})
        for line in offset_result.scalars():
            print(f"  {line}")

        # 2. EXPLAIN ANALYZE for CURSOR (Keyset at the same depth)
        if probe_row:
            cursor_ts, cursor_id = probe_row
            cursor_query = text(
                """
                EXPLAIN (ANALYZE, BUFFERS)
                SELECT id, code, target_url, created_at
                FROM links
                WHERE owner_id = :owner_id
                  AND (
                      created_at < :cursor_ts
                      OR (created_at = :cursor_ts AND id < :cursor_id)
                  )
                ORDER BY created_at DESC, id DESC
                LIMIT 20;
                """
            )
            print(
                "\n--- [2] CURSOR / KEYSET PAGINATION "
                "(Same depth via ix_links_owner_created_id) ---"
            )
            cursor_result = await session.execute(
                cursor_query,
                {"owner_id": user.id, "cursor_ts": cursor_ts, "cursor_id": cursor_id},
            )
            for line in cursor_result.scalars():
                print(f"  {line}")

        elapsed = (datetime.now(UTC) - start_time).total_seconds()
        print("\n" + "=" * 70)
        print(f"Benchmark and seeding finished in {elapsed:.2f}s.")
        print(f"Seed User ID: {user.id} | Email: {user.email}")
        print("=" * 70)

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed_links())
