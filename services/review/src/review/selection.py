"""Run supplied book-level SFT selection in process."""

import sys
from pathlib import Path

VENDOR = Path(__file__).with_name("vendor")
sys.path.insert(0, str(VENDOR))
import services

if str(VENDOR / "services") not in services.__path__:
    services.__path__.insert(0, str(VENDOR / "services"))


async def select_book(payload: dict) -> dict:
    from services.orchestrator import app as orchestrator

    request = orchestrator.InstructionBookSelectionRequest.model_validate(payload)
    return await orchestrator.select_instruction_book(request)
