"""Call the existing SFT orchestrator for one chunk."""

import httpx


async def generate(
    client: httpx.AsyncClient,
    base_url: str,
    payload: dict,
    headers: dict[str, str],
    timeout: float,
) -> dict:
    response = await client.post(
        f'{base_url.rstrip("/")}/run', json=payload, headers=headers, timeout=timeout
    )
    if response.status_code >= 400:
        return {
            "error": True,
            "status_code": response.status_code,
            "body": response.text[:8000],
        }
    return response.json()


async def select_book(
    client: httpx.AsyncClient,
    base_url: str,
    payload: dict,
    service_token: str,
    timeout: float,
) -> dict:
    response = await client.post(
        f'{base_url.rstrip("/")}/select_instruction_book',
        json=payload,
        headers={"X-Service-Token": service_token},
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json()
