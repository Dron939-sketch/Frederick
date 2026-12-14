"""Люди не уходят по ссылкам на мёртвый Render, а посадочная Фреди снова в отчёте.

Render, где жил старый фронтенд, отвечает 503. На него вели приглашения
бота MAX и возврат после оплаты без адреса. Отчёт о посещаемости с 11.11
считал «Фреди» только по счётчику приложения, без посадочной из поиска.
"""

import asyncio
import importlib
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import metrika_routes as mr  # noqa: E402
import payment_routes as pr  # noqa: E402


def test_return_url_defaults_to_site():
    assert pr._validate_return_url(None) == "https://meysternlp.ru/fredi/"
    assert pr._validate_return_url("javascript:x") == "https://meysternlp.ru/fredi/"
    assert pr._validate_return_url(
        "https://fredi-frontend.onrender.com/") == "https://meysternlp.ru/fredi/"
    assert pr._validate_return_url(
        "https://meysternlp.ru/fredi/?paid=1") == "https://meysternlp.ru/fredi/?paid=1"


def _reload_bot(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("WEB_URL", raising=False)
    else:
        monkeypatch.setenv("WEB_URL", value)
    import services.bot_service as bs
    return importlib.reload(bs)


def test_bot_web_url_never_render(monkeypatch):
    assert _reload_bot(monkeypatch, None).WEB_URL == "https://meysternlp.ru/fredi"
    assert _reload_bot(
        monkeypatch, "https://fredi-frontend.onrender.com").WEB_URL == "https://meysternlp.ru/fredi"
    assert _reload_bot(monkeypatch, "https://example.ru/app/").WEB_URL == "https://example.ru/app"
    _reload_bot(monkeypatch, None)


class _App:
    def __init__(self):
        self.routes = {}

    def get(self, path):
        def deco(fn):
            self.routes[path] = fn
            return fn
        return deco


class _Limiter:
    def limit(self, _):
        return lambda fn: fn


class _Req:
    headers = {"X-Admin-Token": "t"}


def test_traffic_counts_landing_again(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "t")
    monkeypatch.setattr(mr, "metrika_configured", lambda: True)

    async def fake_daily(client, days, filt="", counter=""):
        if counter == mr.FREDI_COUNTER:
            return {"2026-12-01": (10, 8)}
        if filt == mr.FREDI_LANDING_FILTER:
            return {"2026-12-01": (30, 25)}
        if filt == mr.LEKTORIJ_FILTER:
            return {"2026-12-01": (5, 4)}
        return {"2026-12-01": (500, 400)}

    monkeypatch.setattr(mr, "_daily", fake_daily)
    app = _App()
    mr.register_metrika_routes(app, _Limiter())
    out = asyncio.run(app.routes["/api/admin/metrika/traffic"](_Req(), days=7))
    row = out["rows"][0]
    assert row["fredi_app_visits"] == 10
    assert row["fredi_landing_visits"] == 30
    assert row["fredi_visits"] == 40
    assert row["fredi_users"] == 33
    assert out["totals"]["fredi_landing_users"] == 25
    assert out["totals"]["fredi_app_users"] == 8
