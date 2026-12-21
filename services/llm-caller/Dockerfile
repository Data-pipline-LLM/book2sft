FROM python:3.11-slim AS build
RUN pip install --no-cache-dir --timeout 120 --retries 10 \
    --index-url https://pypi.org/simple --prefix=/install \
    aio-pika==9.6.2 'httpx[socks]==0.28.1'

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=build /install /usr/local
WORKDIR /app
COPY services/llm-caller/src/ /app/
COPY packages/ /app/packages/
RUN useradd --uid 10001 --create-home caller
USER caller
HEALTHCHECK --interval=10s --timeout=5s --retries=5 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8082/health',timeout=3)"
CMD ["python", "-m", "llm_caller.worker"]
