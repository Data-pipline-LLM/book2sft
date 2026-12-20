import subprocess

from tools.acceptance.model_connection_probe import probe


def test_model_probe_uses_test_proxy_without_exposing_key(
    tmp_path, monkeypatch, capsys
):
    env = tmp_path / "model.env"
    env.write_text("VLLM_BASE_URL=https://model.example/v1\nVLLM_API_KEY=private-key\n")
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = args
        seen["config"] = kwargs["input"]
        return subprocess.CompletedProcess(args, 0, stdout="{}\n200", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert probe(env, "socks5h://localhost:1080") == 200
    assert "/v1/models" in seen["config"]
    assert "socks5h://localhost:1080" in seen["config"]
    assert "private-key" in seen["config"]
    assert "private-key" not in repr(seen["args"])
    assert capsys.readouterr().out == "model metadata HTTP status: 200\n"


def test_one_token_chat_probe_is_bounded(tmp_path, monkeypatch, capsys):
    env = tmp_path / "model.env"
    env.write_text(
        "VLLM_BASE_URL=https://model.example/v1\nVLLM_MODEL_NAME=test-model\n"
    )
    seen = {}

    def fake_run(args, **kwargs):
        seen["config"] = kwargs["input"]
        return subprocess.CompletedProcess(args, 0, stdout="{}\n200", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert probe(env, "socks5h://localhost:1080", chat=True) == 200
    assert "/v1/chat/completions" in seen["config"]
    assert '\\"max_tokens\\": 1' in seen["config"]
    assert capsys.readouterr().out == "model chat HTTP status: 200\n"


def test_chat_can_use_advertised_model_without_changing_env(
    tmp_path, monkeypatch, capsys
):
    env = tmp_path / "model.env"
    env.write_text(
        "VLLM_BASE_URL=https://model.example/v1\nVLLM_MODEL_NAME=old-model\n"
    )
    seen = []

    def fake_run(args, **kwargs):
        seen.append(kwargs["input"])
        body = '{"data":[{"id":"live-model"}]}' if len(seen) == 1 else "{}"
        return subprocess.CompletedProcess(args, 0, stdout=body + "\n200", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert (
        probe(env, "socks5h://localhost:1080", chat=True, use_listed_model=True) == 200
    )
    assert "live-model" in seen[1] and "old-model" not in seen[1]
    assert "configured model listed: False" in capsys.readouterr().out
