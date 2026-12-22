# book2sft

The default `docker compose` stack runs the RabbitMQ pipeline. The frontend is
available at `http://localhost:18080/` and proxies API requests directly to
`ops-api`. Configuration lives in `deploy/env/`; see [deployment instructions](deploy/README.md).
