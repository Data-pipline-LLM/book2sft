FROM python:3.11-slim AS build
RUN pip install --no-cache-dir --timeout 120 --retries 10 \
    --index-url https://pypi.org/simple --prefix=/install \
    httpx==0.28.1 aio-pika==9.6.2 boto3==1.43.36 PyMuPDF==1.26.7 fastapi==0.124.0

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 AWS_EC2_METADATA_DISABLED=true
COPY --from=build /install /usr/local
WORKDIR /app
COPY services/review/src/ /app/
COPY services/review/fonts/ /usr/share/fonts/truetype/dejavu/
COPY packages/ /app/packages/
COPY tools/sft_jsonl_to_review_pdf_audit.py /app/tools/
RUN useradd --uid 10001 --create-home worker && mkdir /data && chown worker:worker /data
USER worker
VOLUME /data
CMD ["python", "-m", "review.worker"]
