# English comments only.
import os
import json
import re
import asyncio
import time
from typing import Any, Dict, List, Optional

import aiohttp
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Translation API", version="3.0.0")

# =============================================================================
# INLINE API CLIENT (avoids PYTHONPATH conflict with sft-generation/)
# =============================================================================
class _Gemma4APIClient:
    def __init__(self, base_url: str, api_key: str, model_name: str, timeout: int = 180):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model_name = model_name
        self.timeout = aiohttp.ClientTimeout(total=timeout)

    async def generate_async(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.1,
        max_tokens: int = 4096,
        extra_payload: Optional[Dict[str, Any]] = None,
    ) -> str:
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": self.model_name,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "top_p": 0.95,
        }
        if extra_payload:
            payload.update(extra_payload)

        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                json=payload,
            ) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"HTTP {response.status}: {error_text}")
                result = await response.json()
                return result["choices"][0]["message"]["content"].strip()


class _MultiGemma4APIClient:
    def __init__(self, base_urls: List[str], api_key: str, model_name: str, timeout: int = 180):
        self.clients = [_Gemma4APIClient(url, api_key, model_name, timeout) for url in base_urls]
        self._index = 0
        self._lock = asyncio.Lock()

    async def generate_async(self, prompt: str, **kwargs) -> str:
        async with self._lock:
            client = self.clients[self._index]
            self._index = (self._index + 1) % len(self.clients)
        return await client.generate_async(prompt, **kwargs)


# =============================================================================
# CONFIGURATION
# =============================================================================
def _get_multi_client() -> _MultiGemma4APIClient:
    urls_env = os.getenv("VLLM_BASE_URLS", os.getenv("VLLM_BASE_URL", ""))
    urls = [u.strip() for u in urls_env.split(",") if u.strip()]
    if not urls:
        raise RuntimeError("No VLLM_BASE_URL or VLLM_BASE_URLS configured")

    return _MultiGemma4APIClient(
        base_urls=urls,
        api_key=os.getenv("VLLM_API_KEY", "EMPTY"),
        model_name=os.getenv("VLLM_MODEL_NAME", "google/gemma-4-31B-it"),
        timeout=int(os.getenv("SFT_LLM_RPC_TIMEOUT", "180")),
    )


TRANSLATOR = _get_multi_client()

SYSTEM_PROMPT = """You are an expert bilingual linguist and AI dataset localization engineer. Your task is to translate an English instruction-tuning dataset into high-quality, natural, and standard Persian (Farsi) to train a Persian Large Language Model.

RULES:
1. LOCALIZE, DON'T TRANSLATE: Convert English idioms, jokes, or grammatical tasks into meaningful Persian equivalents. Use natural Persian phrasing.
2. NO CONVERSATION: Do not ask for clarification. Do not say "Here is...". Process all fields silently.
3. PRESERVE CODE: Keep all HTML, Python, SQL, and Markdown formatting exactly as it is.
4. FOREIGN LANGUAGES: If the task asks to translate to French/Spanish, translate the instruction to Persian, but keep the foreign text intact.
5. SYSTEM PROMPT: If the system_prompt field is empty, keep it empty. If it has content, translate it appropriately for Persian LLM context.
6. CATEGORIZATION: In addition to translating, you MUST classify the entry using exactly these two fields:
   - subject_category: The domain or subject area (e.g., Mathematics, Programming, Science, History, Literature, General Knowledge, Common Sense, Biology, Physics, Chemistry, Technology, Medicine, Law, Business, Art).
   - task_category: The type of task being performed (e.g., Question Answering, Reasoning, Summarization, Translation, Code Generation, Creative Writing, Explanation, Classification, Comparison, Brainstorming).

OUTPUT FORMAT REQUIREMENTS (CRITICAL):
You must return strictly a single, valid JSON object. 
DO NOT wrap the output in Markdown blocks (like ```json).
DO NOT return nested JSON strings. 
The output MUST exactly match this structure:
{
  "id": "original_id",
  "system_prompt": "متن فارسی یا خالی",
  "question": "متن فارسی سوال",
  "response": "متن فارسی پاسخ",
  "subject_category": "English subject label",
  "task_category": "English task label"
}"""


REVISION_SYSTEM_PROMPT = """You are a strict Persian translation and localization editor.

Revise the candidate Persian translation using the original source text and validator feedback.

Rules:
- Preserve the source meaning exactly.
- Fix semantic errors, unnatural Persian, omissions, terminology errors, and literal translation.
- Do not add unsupported facts. Do not summarize. Do not explain.
- Return only the revised Persian text in the same JSON format as before:
{
  "id": "original_id",
  "system_prompt": "متن فارسی یا خالی",
  "question": "متن فارسی سوال",
  "response": "متن فارسی پاسخ",
  "subject_category": "English subject label",
  "task_category": "English task label"
}"""


# =============================================================================
# MODELS
# =============================================================================
class TranslateRequest(BaseModel):
    item: Dict[str, Any]
    candidate_text: Optional[str] = None
    revision_feedback: Optional[Dict[str, Any]] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


# =============================================================================
# HELPERS
# =============================================================================
MAX_RETRIES = 30
BASE_RETRY_DELAY = 2.0


def sanitize_unicode(obj):
    if isinstance(obj, str):
        return re.sub(r'[\ud800-\udfff]', '', obj)
    elif isinstance(obj, dict):
        return {k: sanitize_unicode(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [sanitize_unicode(v) for v in obj]
    return obj


def extract_json_object(text: str) -> Dict[str, Any]:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"No JSON object found in: {text[:500]}")
    return json.loads(text[start:end + 1])


def build_user_prompt(item: Dict[str, Any]) -> str:
    user_content = json.dumps({
        "id": item.get("id", ""),
        "system_prompt": item.get("system_prompt", ""),
        "question": item.get("question", ""),
        "response": item.get("response", "")
    }, ensure_ascii=False, indent=2)
    return f"Localize this OpenOrca dataset entry to Persian:\n\n{user_content}"


def build_revision_prompt(item: Dict[str, Any], feedback: Dict[str, Any]) -> str:
    user_content = json.dumps({
        "id": item.get("id", ""),
        "system_prompt": item.get("system_prompt", ""),
        "question": item.get("question", ""),
        "response": item.get("response", "")
    }, ensure_ascii=False, indent=2)

    fb = feedback or {}
    return f"""Original source:
{user_content}

Previous Persian translation attempt was rejected.
Validator score: {fb.get('final_score', 'N/A')}
Validator summary: {fb.get('llm_summary', 'N/A')}
Error tags: {', '.join(fb.get('llm_error_tags', []))}

Revise the Persian translation. Return only the JSON object."""


# =============================================================================
# ENDPOINTS
# =============================================================================
@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "service": "translation",
        "version": "3.0.0",
        "endpoints": len(TRANSLATOR.clients),
        "model": os.getenv("VLLM_MODEL_NAME", "unknown"),
    }


@app.post("/translate")
async def translate(req: TranslateRequest) -> Dict[str, Any]:
    total_start = time.perf_counter()
    timings: Dict[str, float] = {
        "prompt_build_sec": 0.0,
        "llm_call_sum_sec": 0.0,
        "parse_sec": 0.0,
        "retry_sleep_sum_sec": 0.0,
    }
    metrics: Dict[str, Any] = {
        "attempts": 0,
        "retries": 0,
        "llm_calls": 0,
    }

    item = req.item
    is_revision = req.revision_feedback is not None

    step_start = time.perf_counter()
    system = REVISION_SYSTEM_PROMPT if is_revision else SYSTEM_PROMPT
    user_prompt = build_revision_prompt(item, req.revision_feedback) if is_revision else build_user_prompt(item)
    timings["prompt_build_sec"] = round(time.perf_counter() - step_start, 6)

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        metrics["attempts"] = attempt
        metrics["llm_calls"] += 1
        try:
            step_start = time.perf_counter()
            raw = await TRANSLATOR.generate_async(
                prompt=user_prompt,
                system_prompt=system,
                temperature=0.1,
                max_tokens=4096,
                extra_payload={"chat_template_kwargs": {"enable_thinking": False}},
            )
            timings["llm_call_sum_sec"] = round(
                timings["llm_call_sum_sec"] + (time.perf_counter() - step_start), 6
            )

            step_start = time.perf_counter()
            parsed = extract_json_object(raw)

            result = sanitize_unicode({
                "id": parsed.get("id", item.get("id", "")),
                "system_prompt": parsed.get("system_prompt", item.get("system_prompt", "")),
                "question": parsed.get("question", item.get("question", "")),
                "response": parsed.get("response", item.get("response", "")),
                "subject_category": parsed.get("subject_category", "General Knowledge"),
                "task_category": parsed.get("task_category", "Question Answering"),
            })
            timings["parse_sec"] = round(time.perf_counter() - step_start, 6)
            timings["total_sec"] = round(time.perf_counter() - total_start, 6)

            return {
                "translated_item": result,
                "is_revision": is_revision,
                "model": os.getenv("VLLM_MODEL_NAME", "google/gemma-4-31B-it"),
                "telemetry": {
                    "timings": timings,
                    "metrics": {**metrics, "success": True},
                },
            }

        except Exception as e:
            last_error = e
            if attempt < MAX_RETRIES:
                metrics["retries"] += 1
                sleep_start = time.perf_counter()
                await asyncio.sleep(BASE_RETRY_DELAY * attempt)
                timings["retry_sleep_sum_sec"] = round(
                    timings["retry_sleep_sum_sec"] + (time.perf_counter() - sleep_start), 6
                )
            else:
                raise HTTPException(
                    status_code=502,
                    detail=f"Translation failed after {MAX_RETRIES} attempts: {str(last_error)}"
                )

    raise HTTPException(status_code=502, detail="Translation failed")
