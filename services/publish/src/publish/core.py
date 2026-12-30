"""Validate the committed Review handoff before final publication."""


async def execute(event):
    files = event.payload.get("files")
    if not isinstance(files, dict) or not {
        "sft/sft_pairs.jsonl",
        "sft/all_evaluated_pairs.jsonl",
    }.issubset(files):
        raise ValueError("required publication files missing")
    if any(not isinstance(value, str) or not value for value in files.values()):
        raise ValueError("invalid publication artifact reference")
    selected = event.payload.get("selected_count")
    chunks = event.payload.get("chunk_count")
    if any(
        not isinstance(value, int) or isinstance(value, bool) or value < 0
        for value in (selected, chunks)
    ):
        raise ValueError("invalid publication counts")
    return {"selected_count": selected, "chunk_count": chunks}
