FROM python:3.11-slim AS build
RUN pip install --no-cache-dir --timeout 120 --retries 10 \
    --index-url https://pypi.org/simple --prefix=/install \
    aio-pika==9.6.2 asyncpg==0.31.0
RUN pip install --no-cache-dir --timeout 120 --retries 10 \
    --index-url https://pypi.org/simple --prefix=/install \
    fastapi==0.124.0 uvicorn==0.44.0
RUN pip install --no-cache-dir --timeout 120 --retries 10 \
    --index-url https://pypi.org/simple --prefix=/install boto3==1.43.36

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=build /install /usr/local
WORKDIR /app
COPY services/tracker/src/ /app/
COPY packages/ /app/packages/
COPY services/tracker/migrations/ /app/migrations/
RUN useradd --uid 10001 --create-home tracker
USER tracker
CMD ["python", "-m", "tracker.main"]
