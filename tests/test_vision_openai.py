"""OpenAI-compatible vision calls: reasoning-model quirks (athena qwen-flash-next)."""
import json
from unittest.mock import patch

from swarm import vision


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _png(tmp_path):
    from PIL import Image
    p = tmp_path / "s.png"
    Image.new("RGB", (4, 4), (255, 0, 0)).save(p)
    return str(p)


def test_chat_template_kwargs_forwarded(tmp_path):
    sent = {}
    def fake(req, timeout=0):
        sent.update(json.loads(req.data))
        return _Resp({"choices": [{"message": {"content": "red"}}]})
    with patch("urllib.request.urlopen", side_effect=fake):
        out = vision._call_openai(_png(tmp_path), "colour?", {
            "base_url": "http://r/v1", "model": "qwen-flash-next",
            "chat_template_kwargs": {"enable_thinking": False}})
    assert out == "red"
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}


def test_empty_content_falls_back_to_reasoning(tmp_path):
    reply = {"choices": [{"message": {"content": "", "reasoning_content": "The image is a uniform red square."}}]}
    with patch("urllib.request.urlopen", return_value=_Resp(reply)):
        out = vision._call_openai(_png(tmp_path), "colour?", {"base_url": "http://r/v1", "model": "m"})
    assert "red square" in out
