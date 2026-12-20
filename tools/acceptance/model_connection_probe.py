"""Lightweight model metadata and optional one-token chat probe through SOCKS."""

import argparse
import json
import subprocess
from pathlib import Path
from urllib.parse import urlsplit


def read_model_env(path: Path) -> tuple[str, str, str, str]:
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    base = values.get("VLLM_BASE_URL", "").rstrip("/")
    key = values.get("VLLM_API_KEY", "")
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("VLLM_BASE_URL must be an HTTP(S) URL")
    if "\n" in key or "\r" in key:
        raise ValueError("invalid VLLM_API_KEY")
    return base, key, values.get("VLLM_MODEL_NAME", ""), values.get("VLLM_CHAT_URL", "")


def probe(
    path: Path, proxy: str, chat: bool = False, use_listed_model: bool = False
) -> int:
    parsed = urlsplit(proxy)
    if parsed.scheme not in {"socks5", "socks5h"} or not parsed.hostname:
        raise ValueError("--proxy must be a SOCKS5 URL")
    base, key, model, chat_url = read_model_env(path)
    root = base if base.endswith("/v1") else base + "/v1"
    if chat and not model and not use_listed_model:
        raise ValueError("VLLM_MODEL_NAME is required for chat probe")

    def quoted(value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("invalid URL or proxy value")
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def send(url: str, payload: dict | None = None):
        config = f"url = {quoted(url)}\nproxy = {quoted(proxy)}\n"
        if key:
            config += f"header = {quoted('Authorization: Bearer ' + key)}\n"
        if payload is not None:
            config += f"header = {quoted('Content-Type: application/json')}\ndata = {quoted(json.dumps(payload))}\n"
        result = subprocess.run(
            [
                "curl",
                "--config",
                "-",
                "--silent",
                "--show-error",
                "--max-time",
                "10",
                "--max-filesize",
                "65536",
                "--noproxy",
                "",
                "--output",
                "-",
                "--write-out",
                "\n%{http_code}",
            ],
            input=config,
            text=True,
            capture_output=True,
            timeout=15,
        )
        if result.returncode:
            raise RuntimeError(f"model probe failed: curl exit {result.returncode}")
        body, status_text = result.stdout.rsplit("\n", 1)
        try:
            response = json.loads(body)
        except ValueError:
            response = {}
        return int(status_text), response

    if not chat or use_listed_model:
        status, response = send(root + "/models")
        print(f"model metadata HTTP status: {status}")
        if status != 200:
            return status
        data = response.get("data") if isinstance(response, dict) else None
        listed = (
            [
                item["id"]
                for item in data
                if isinstance(item, dict)
                and isinstance(item.get("id"), str)
                and item["id"]
            ]
            if isinstance(data, list)
            else []
        )
        if model:
            print(f"configured model listed: {model in listed}")
        if not chat:
            return status
        if not listed:
            raise ValueError("model list is empty")
        model = model if model in listed else listed[0]

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "temperature": 0,
    }
    status, response = send(chat_url or root + "/chat/completions", payload)
    print(f"model chat HTTP status: {status}")
    if chat and status != 200 and isinstance(response, dict):
        error = response.get("error")
        if isinstance(error, dict):
            code = error.get("code") or error.get("type")
            if isinstance(code, str) and len(code) < 80:
                print(f"model error code: {code}")
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, required=True)
    parser.add_argument("--proxy", required=True, help="test-only SOCKS5 URL")
    parser.add_argument("--chat", action="store_true", help="one-token chat request")
    parser.add_argument(
        "--use-listed-model",
        action="store_true",
        help="test chat with a model advertised by /models",
    )
    args = parser.parse_args(argv)
    status = probe(
        args.env, args.proxy, chat=args.chat, use_listed_model=args.use_listed_model
    )
    return 0 if status == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
