"""Production operations API factory."""

import os
import asyncio
import httpx
from sqlalchemy import select, func
from .api import create_app
from .db import Database
from .artifacts import S3Artifacts
from .schema import workers
from .telemetry import configure


def configured_app():
    configure("book2sft-api")
    db = Database(os.environ["OPS_DATABASE_URL"])
    objects = S3Artifacts(
        os.environ["OPS_S3_BUCKET"],
        endpoint_url=os.environ.get("OPS_S3_ENDPOINT") or None,
        region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
    )

    async def workflow_ready():
        # Durable submission is allowed while workers recover; the
        # outbox retains intents. It is not an execution-success acknowledgement.
        return os.getenv("OPS_ACCEPT_SUBMISSIONS", "true").lower() == "true"

    app = create_app(db, objects, workflow_ready=workflow_ready)

    async def readiness():
        await asyncio.wait_for(
            asyncio.to_thread(objects.client.head_bucket, Bucket=objects.bucket),
            timeout=5,
        )
        import aio_pika

        broker = await asyncio.wait_for(
            aio_pika.connect(os.environ["RABBITMQ_URL"]), timeout=5
        )
        await broker.close()

    app.state.readiness = readiness
    return app
