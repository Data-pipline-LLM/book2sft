FROM python:3.11-slim AS build
RUN pip install --no-cache-dir --timeout 120 --retries 10 \
    --index-url https://pypi.org/simple --prefix=/install \
    fastapi==0.124.0 uvicorn==0.44.0 httpx==0.28.1

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=build /install /usr/local
WORKDIR /app
COPY services/web-edge/src/ /app/
RUN useradd --uid 10001 --create-home edge
USER edge
EXPOSE 8088
CMD ["uvicorn", "web_edge.app:app", "--host", "0.0.0.0", "--port", "8088", "--no-access-log"]
