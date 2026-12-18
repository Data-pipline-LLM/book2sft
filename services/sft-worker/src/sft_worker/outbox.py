"""Durable worker result publication after queue acknowledgement."""

import sqlite3


class Outbox:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS events "
            "(id TEXT PRIMARY KEY, body BLOB NOT NULL, delivered INTEGER NOT NULL DEFAULT 0)"
        )
        self.db.commit()

    def add(self, event_id: str, body: bytes):
        self.db.execute(
            "INSERT OR IGNORE INTO events(id,body) VALUES(?,?)", (event_id, body)
        )
        self.db.commit()

    async def flush(self, channel):
        import aio_pika

        delivered = 0
        for event_id, body in list(
            self.db.execute("SELECT id,body FROM events WHERE delivered=0")
        ):
            confirmation = await channel.default_exchange.publish(
                aio_pika.Message(
                    body=body,
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                    content_type="application/json",
                    message_id=event_id,
                ),
                routing_key="q.events",
                mandatory=True,
            )
            if confirmation is False:
                raise RuntimeError("event publication was not confirmed")
            self.db.execute("UPDATE events SET delivered=1 WHERE id=?", (event_id,))
            self.db.commit()
            delivered += 1
        return delivered

    def close(self):
        self.db.close()
