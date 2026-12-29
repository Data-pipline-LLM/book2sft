# book2sft

The default `docker compose` stack runs the RabbitMQ pipeline. Start or rebuild
the whole stack with one command, and stop it without deleting named volumes:

```sh
./scripts/start.sh
./scripts/stop.sh
```

The frontend is then available at `http://localhost:18080/` and proxies API
requests directly to `ops-api`. Configuration lives in `deploy/env/`; see
[deployment instructions](deploy/README.md) and the
[API usage guide](docs/API_USAGE.md).

The frontend source of truth is [`services/frontend/src/`](services/frontend/src/).
Current reference docs are in [`docs/`](docs/), and historical migration
reports are archived under [`docs/archive/`](docs/archive/).
