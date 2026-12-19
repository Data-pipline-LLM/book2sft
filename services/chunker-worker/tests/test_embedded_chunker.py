from pathlib import Path
from types import SimpleNamespace
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from chunker_worker import local


def test_vendored_chunker_runs_with_llm_endpoint(monkeypatch):
    monkeypatch.setenv("CHUNKER_LLM_URL", "http://llm/v1/chat/completions")

    def fake_run(command, **kwargs):
        assert Path(command[2]) == local.SOURCE
        assert (
            command[command.index("--llm-url") + 1] == "http://llm/v1/chat/completions"
        )
        book = Path(command[command.index("--input-folders") + 1])
        assert (book / "ocr.json").read_bytes() == b'{"pages": []}'
        output = Path(command[command.index("--output-root") + 1]) / "book"
        output.mkdir(parents=True)
        (output / "chunks.jsonl").write_bytes(b'{"id":"one"}\n')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(local.subprocess, "run", fake_run)
    assert local.chunk(b'{"pages": []}') == b'{"id":"one"}\n'
