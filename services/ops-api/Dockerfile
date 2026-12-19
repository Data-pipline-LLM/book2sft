FROM python:3.11-slim AS build
COPY requirements-ops.txt /tmp/requirements-ops.txt
RUN pip install --no-cache-dir --prefix=/install \
    fastapi==0.124.0 uvicorn==0.44.0 httpx==0.28.1 \
    python-multipart==0.0.20 aio-pika==9.6.2 \
    -r /tmp/requirements-ops.txt

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 AWS_EC2_METADATA_DISABLED=true
COPY --from=build /install /usr/local
WORKDIR /app
COPY backend/ops/ /app/backend/ops/
COPY backend/__init__.py /app/backend/__init__.py
COPY frontend/ /app/frontend/
COPY packages/ /app/packages/
RUN useradd --uid 10001 --create-home ops
USER ops
EXPOSE 8088
CMD ["uvicorn", "backend.ops.main:configured_app", "--factory", "--host", "0.0.0.0", "--port", "8088"]
