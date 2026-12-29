# =============================================================================
# MODEL WRAPPER: Connects pipeline to your vLLM API
# =============================================================================
# api_client.py
# =============================================================================

import aiohttp
import asyncio
import json
import os
import random
import logging
import time
import re
from typing import Optional, Dict, Any


class _TransientLLMError(Exception):
    pass


logger = logging.getLogger(__name__)

def _safe_transient_reason(exc: BaseException) -> str:
    """Keep HTTP status/error type, not upstream response bodies or prompts."""
    if isinstance(exc, _TransientLLMError):
        match = re.match(r"HTTP (\d{3})", str(exc))
        return f"HTTP {match.group(1)}" if match else "TransientHTTPError"
    return type(exc).__name__



class Gemma4APIClient:
    """
    Wrapper for your vLLM API endpoint.
    Replaces local model loading with HTTP API calls.
    """
    
    def __init__(
        self,
        base_url: str = "http://your-server:8000/v1",  # Change this
        api_key: str = "EMPTY",
        model_name: str = "google/gemma-4-31B-it",
        temperature: float = 0.7,
        max_tokens: int = 1500,
        timeout: int = int(os.getenv("SFT_LLM_RPC_TIMEOUT", os.getenv("REQUEST_TIMEOUT_SEC", "120")))
    ):
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.model_name = model_name
        self.default_temperature = temperature
        self.default_max_tokens = max_tokens
        self.timeout = aiohttp.ClientTimeout(total=timeout)
    
    def _build_payload(
        self,
        prompt: str,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        system_prompt: Optional[str] = None
    ) -> Dict:
        """Build OpenAI-compatible chat completion payload."""
        
        # Backwards compatible with the existing prompt builder while preserving
        # the entire instruction block. Never infer roles from prose heuristics.
        messages = []
        if prompt.startswith("<start_of_turn>user\n"):
            inner = prompt[len("<start_of_turn>user\n"):].split("<end_of_turn>", 1)[0]
            # New unambiguous delimiter; fallback keeps older prompts intact.
            if "\n<|SFT_USER_MESSAGE|>\n" in inner:
                embedded_system, user_content = inner.split("\n<|SFT_USER_MESSAGE|>\n", 1)
                messages.append({"role": "system", "content": embedded_system.strip()})
                messages.append({"role": "user", "content": user_content.strip()})
            else:
                if system_prompt:
                    messages.append({"role": "system", "content": system_prompt})
                messages.append({"role": "user", "content": inner.strip()})
        else:
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})

        return {
            "model": self.model_name,
            "messages": messages,
            # Zero is a valid deterministic temperature. Using ``or`` here
            # silently replaced 0.0 with the service default.
            "temperature": (
                temperature if temperature is not None
                else self.default_temperature
            ),
            "max_tokens": (
                max_tokens if max_tokens is not None
                else self.default_max_tokens
            ),
            "top_p": 0.95,
            # Chat templates and EOS tokens belong to vLLM; do not stop on literal role tokens.
        }
    
    def generate(
        self,
        prompt: str,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        system_prompt: Optional[str] = None
    ) -> str:
        """
        Synchronous generation (for sequential pipeline).
        Uses asyncio internally for the HTTP call.
        """
        return asyncio.run(self._generate_async(prompt, temperature, max_tokens, system_prompt))
    
    async def _generate_async(
        self,
        prompt: str,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        system_prompt: Optional[str] = None
    ) -> str:
        """Async generation with proper error handling."""
        
        payload = self._build_payload(prompt, temperature, max_tokens, system_prompt)
        
        # Retry only transient backend/network failures; bound retries and delay.
        attempts = max(1, min(8, int(os.getenv("SFT_LLM_MAX_ATTEMPTS", "4"))))
        backoff = max(0.1, float(os.getenv("SFT_LLM_RETRY_BASE_SEC", "1.0")))
        max_delay = max(backoff, float(os.getenv("SFT_LLM_RETRY_MAX_SEC", "12.0")))
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            for attempt in range(1, attempts + 1):
                try:
                    request_started = time.monotonic()
                    async with session.post(
                        f"{self.base_url}/chat/completions",
                        headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Content-Type": "application/json",
                        },
                        json=payload,
                    ) as response:
                        if response.status != 200:
                            body = (await response.text())[:1200]
                            if response.status in {408, 429, 500, 502, 503, 504}:
                                raise _TransientLLMError(f"HTTP {response.status}: {body}")
                            raise RuntimeError(f"Non-retryable HTTP {response.status}: {body}")
                        result = await response.json()
                        return result["choices"][0]["message"]["content"].strip()
                except (aiohttp.ClientError, asyncio.TimeoutError, _TransientLLMError) as exc:
                    reason = _safe_transient_reason(exc)
                    elapsed = time.monotonic() - request_started
                    if attempt == attempts:
                        logger.error(
                            "LLM request exhausted retries: reason=%s attempt=%d/%d elapsed_sec=%.2f",
                            reason, attempt, attempts, elapsed,
                        )
                        raise RuntimeError(
                            f"LLM request failed after {attempts} attempts ({reason})"
                        ) from exc
                    delay = min(max_delay, backoff * (2 ** (attempt - 1))) * random.uniform(0.7, 1.3)
                    logger.warning(
                        "Transient LLM error: reason=%s attempt=%d/%d elapsed_sec=%.2f retry_delay_sec=%.1f",
                        reason, attempt, attempts, elapsed, delay,
                    )
                    await asyncio.sleep(delay)
        raise RuntimeError("Unreachable LLM retry state")

    async def generate_batch(
        self,
        prompts: list,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        concurrency: int = 5
    ) -> list:
        """
        Batch generation with controlled concurrency.
        """
        semaphore = asyncio.Semaphore(concurrency)
        
        async def _single(prompt):
            async with semaphore:
                return await self._generate_async(prompt, temperature, max_tokens)
        
        tasks = [_single(p) for p in prompts]
        return await asyncio.gather(*tasks, return_exceptions=True)
