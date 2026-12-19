FROM python:3.11-slim AS build
RUN pip install --no-cache-dir --timeout 120 --retries 10 \
    --index-url https://pypi.org/simple --prefix=/install \
    httpx==0.28.1 aio-pika==9.6.2 boto3==1.43.36 \
    fastapi==0.124.0 aiohttp==3.13.3 tqdm==4.67.1

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 AWS_EC2_METADATA_DISABLED=true
COPY --from=build /install /usr/local
WORKDIR /app
COPY services/sft-worker/src/ /app/
COPY packages/ /app/packages/
RUN useradd --uid 10001 --create-home worker && mkdir /data && chown worker:worker /data
USER worker
VOLUME /data
CMD ["python", "-m", "sft_worker.worker"]
