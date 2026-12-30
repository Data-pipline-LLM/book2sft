"""At-least-once PostgreSQL outbox relay with broker confirmation."""

from .rabbit import publish


async def relay_once(pool, channel, limit: int = 100) -> int:
    if not 1 <= limit <= 250:
        raise ValueError("invalid relay batch size")
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                "SELECT id, routing_key, body FROM tracker_outbox "
                "WHERE delivered_at IS NULL ORDER BY created_at, id "
                "FOR UPDATE SKIP LOCKED LIMIT $1",
                limit,
            )
            for row in rows:
                await publish(channel, row["routing_key"], bytes(row["body"]))
                await conn.execute(
                    "UPDATE tracker_outbox SET delivered_at=now() WHERE id=$1",
                    row["id"],
                )
            return len(rows)
