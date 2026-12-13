# -*- coding: utf-8 -*-
"""DeepSeek — основной двигатель Фреди, GPT — запасной (с 13.12.2026).

Что проверяется:
1. без FREDI_CHAT_PRIMARY=openai GPT первым не идёт, даже при ключе OpenAI;
2. тупики DeepSeek уходят в reserve_call: сначала GPT, затем Kimi;
3. без ключа OpenAI запасной путь прежний — сразу Kimi;
4. панель двух моделей по-прежнему спрашивает Kimi, а не GPT;
5. входной чат (BasicMode) в потоке зовёт DeepSeek первым, а GPT — только
   когда DeepSeek не дал ни слова.

Сеть не нужна: вызовы подменяются заглушками.
Запуск: python3 backend/tests/test_deepseek_primary.py
"""
import asyncio
import importlib.util
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DEEPSEEK_API_KEY", "test")

_spec = importlib.util.spec_from_file_location(
    "ai_service_primary_probe",
    os.path.join(os.path.dirname(__file__), "..", "services", "ai_service.py"))
ai = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ai)


class _Env:
    """Временная подмена переменных окружения."""

    def __init__(self, **kw):
        self.kw = kw
        self.old = {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.old[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def __exit__(self, *a):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _service():
    ai.LAST_AI_FAIL.update({"reason": "", "detail": "", "ts": 0, "count": 0})
    svc = object.__new__(ai.AIService)
    svc.api_key = "test"
    svc.base_url = "http://deepseek.invalid"
    svc.cache = None
    svc.last_error = ""
    svc.last_provider = "deepseek"
    svc._deepseek_ok_ts = 0.0
    return svc


def test_deepseek_is_primary_by_default():
    with _Env(OPENAI_API_KEY="sk-test", FREDI_CHAT_PRIMARY=None):
        assert ai.openai_enabled() is True
        assert ai.openai_primary() is False
    with _Env(OPENAI_API_KEY="sk-test", FREDI_CHAT_PRIMARY="openai"):
        assert ai.openai_primary() is True
    with _Env(OPENAI_API_KEY=None, FREDI_CHAT_PRIMARY="openai"):
        assert ai.openai_primary() is False, "без ключа GPT первым быть не может"


def test_reserve_tries_gpt_before_kimi():
    svc = _service()
    order = []

    async def gpt(*a, **k):
        order.append("gpt")
        return "Ответ GPT"

    async def kimi(*a, **k):
        order.append("kimi")
        return "Ответ Kimi"

    svc.openai_call = gpt
    svc.kimi_call = kimi
    with _Env(OPENAI_API_KEY="sk-test"):
        out = asyncio.run(svc.reserve_call("s", "u", 10, 0.5))
    assert out == "Ответ GPT"
    assert order == ["gpt"]
    assert svc.last_provider == "openai"


def test_reserve_falls_to_kimi_when_gpt_silent():
    svc = _service()
    order = []

    async def gpt(*a, **k):
        order.append("gpt")
        return None

    async def kimi(*a, **k):
        order.append("kimi")
        return "Ответ Kimi"

    svc.openai_call = gpt
    svc.kimi_call = kimi
    with _Env(OPENAI_API_KEY="sk-test"):
        out = asyncio.run(svc.reserve_call("s", "u", 10, 0.5))
    assert out == "Ответ Kimi"
    assert order == ["gpt", "kimi"]


def test_reserve_without_openai_key_goes_straight_to_kimi():
    svc = _service()
    called = []

    async def gpt(*a, **k):
        called.append("gpt")
        return "не должно"

    async def kimi(*a, **k):
        return "Ответ Kimi"

    svc.openai_call = gpt
    svc.kimi_call = kimi
    with _Env(OPENAI_API_KEY=None):
        out = asyncio.run(svc.reserve_call("s", "u", 10, 0.5))
    assert out == "Ответ Kimi"
    assert called == []


def test_deepseek_without_key_uses_reserve():
    svc = _service()
    svc.api_key = ""

    async def gpt(*a, **k):
        return "Ответ GPT"

    svc.openai_call = gpt
    with _Env(OPENAI_API_KEY="sk-test"):
        out = asyncio.run(svc._call_deepseek("s", "u", max_tokens=10))
    assert out == "Ответ GPT"


def test_panel_secondary_still_asks_kimi():
    src = open(_spec.origin, encoding="utf-8").read()
    assert "self.kimi_call(_secondary_system" in src, \
        "второе мнение панели — Kimi; GPT туда не подставлять"


class _Resp:
    status = 200

    def __init__(self, data):
        self.data = data

    async def json(self):
        return self.data


class _Ctx:
    def __init__(self, resp):
        self.resp = resp

    async def __aenter__(self):
        return self.resp

    async def __aexit__(self, *a):
        return False


def test_openai_call_body_and_parse():
    svc = _service()
    seen = {}

    class _Sess:
        def post(self, url, headers=None, json=None, timeout=None):
            seen.update(url=url, body=json)
            return _Ctx(_Resp({"choices": [{"message": {"content": " {\"a\": 1} "}}]}))

    async def get_session():
        return _Sess()

    svc._get_session = get_session
    with _Env(OPENAI_API_KEY="sk-test", OPENAI_BASIC_CHAT_MODEL=None):
        out = asyncio.run(svc.openai_call("sys", "usr", 50, json_mode=True))
    assert out == '{"a": 1}'
    body = seen["body"]
    assert seen["url"].endswith("/chat/completions")
    assert body["model"] == "gpt-5-mini"
    assert body["response_format"] == {"type": "json_object"}
    assert "temperature" not in body, "gpt-5 принимает только температуру по умолчанию"
    assert body["messages"][0] == {"role": "system", "content": "sys"}


def _basic_mode():
    import modes.basic as basic
    m = object.__new__(basic.BasicMode)
    m.ai_service = _service()
    m._build_system_prompt_block = lambda: "sys"
    m._build_user_message_block = lambda q: q
    m._time_filter_on = lambda q: False
    m._filter_time = lambda s, on: s
    m._simple_clean = lambda t: t
    m._strip_banned_opener = lambda t: t
    m.reply_provider = None
    return basic, m


def _collect(gen):
    async def run():
        return [x async for x in gen]
    return asyncio.run(run())


def test_basic_stream_asks_deepseek_first():
    basic, m = _basic_mode()
    order = []

    async def ds(*a, **k):
        order.append("deepseek")
        yield "Ответ DeepSeek. "

    async def gpt(*a, **k):
        order.append("gpt")
        yield "Ответ GPT. "

    m.ai_service._call_deepseek_streaming = ds
    m.ai_service.stream_basic_openai = gpt
    with _Env(OPENAI_API_KEY="sk-test", FREDI_CHAT_PRIMARY=None, USE_ANTHROPIC=None):
        out = _collect(m._stream_llm_sentences("вопрос"))
    assert order == ["deepseek"], order
    assert "".join(out).startswith("Ответ DeepSeek")


def test_basic_stream_gpt_when_deepseek_silent():
    basic, m = _basic_mode()
    order = []

    async def ds(*a, **k):
        order.append("deepseek")
        if False:
            yield ""

    async def gpt(*a, **k):
        order.append("gpt")
        yield "Ответ GPT. "

    m.ai_service._call_deepseek_streaming = ds
    m.ai_service.stream_basic_openai = gpt
    with _Env(OPENAI_API_KEY="sk-test", FREDI_CHAT_PRIMARY=None, USE_ANTHROPIC=None):
        out = _collect(m._stream_llm_sentences("вопрос"))
    assert order == ["deepseek", "gpt"], order
    assert "".join(out).startswith("Ответ GPT")


def test_basic_stream_openai_first_when_asked():
    basic, m = _basic_mode()
    order = []

    async def ds(*a, **k):
        order.append("deepseek")
        yield "Ответ DeepSeek. "

    async def gpt(*a, **k):
        order.append("gpt")
        yield "Ответ GPT. "

    m.ai_service._call_deepseek_streaming = ds
    m.ai_service.stream_basic_openai = gpt
    with _Env(OPENAI_API_KEY="sk-test", FREDI_CHAT_PRIMARY="openai", USE_ANTHROPIC=None):
        _collect(m._stream_llm_sentences("вопрос"))
    assert order == ["gpt"], order


def test_basic_blocking_does_not_call_gpt_first():
    basic, m = _basic_mode()
    called = []

    async def gpt(*a, **k):
        called.append("gpt")
        yield "Ответ GPT"

    async def ds(*a, **k):
        called.append("deepseek")
        return "Ответ DeepSeek"

    m.ai_service.stream_basic_openai = gpt
    m.ai_service._call_deepseek = ds
    with _Env(OPENAI_API_KEY="sk-test", FREDI_CHAT_PRIMARY=None, USE_ANTHROPIC=None):
        out = asyncio.run(m._call_llm_for_response("вопрос"))
    assert out == "Ответ DeepSeek"
    assert called == ["deepseek"], called


if __name__ == "__main__":
    names = [n for n in dir() if n.startswith("test_")]
    for n in names:
        globals()[n]()
        print("ok", n)
    print(f"{len(names)} tests passed")
