"""
order_routes.py — продажа товаров напрямую, мимо Ozon: физических (СДЭК) и
цифровых (аудиозаписи «Ключей» — ссылка после оплаты).

Один товар: комплект «Разговорный гипноз» (тренинг на QR-карточках с картой
активации, три книги, три игры «Вариатика») за 19 999 ₽ с доставкой СДЭК.
Доставка входит в цену, поэтому сумма всегда одна и в чеке одна позиция.

Порядок: человек заполняет ФИО, телефон, почту и адрес пункта выдачи →
создаётся заказ в shop_orders и платёж в ЮKassa → уходит на страницу оплаты →
после оплаты владельцу падают данные для отправки (Telegram и почта), а
покупателю — подтверждение с номером заказа.

Статус платежа НИКОГДА не берётся из тела вебхука: ЮKassa его не подписывает,
и подделать payment.succeeded может кто угодно, кто знает адрес. Поэтому и
вебхук, и возврат с формы оплаты ведут в одну функцию, которая перезапрашивает
платёж через API ЮKassa и верит только ответу API.
"""

import base64
import hmac
import logging
import os
import random
import re
import string
import time
from datetime import datetime, timezone

import httpx

logger = logging.getLogger(__name__)


def _check_admin(token):
    from fastapi import HTTPException
    expected = (os.environ.get("ADMIN_TOKEN") or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail={"error": "admin_disabled"})
    if not token or not hmac.compare_digest(str(token).encode(), expected.encode()):
        raise HTTPException(status_code=401, detail={"error": "unauthorized"})


# Релей для компаньона на телефоне (phone_companion.py): в памяти держим
# последнее местоположение/заряд и очередь команд. Компаньон шлёт report и
# получает команды; Джарвис/агент шлёт send и читает state.
_PHONE_STATE = {"location": None, "battery": None, "last_seen": None, "commands": []}

YOOKASSA_API_URL = "https://api.yookassa.ru/v3"

BUNDLE_AMOUNT = "19999.00"
BUNDLE_CURRENCY = "RUB"
BUNDLE_TITLE = "Комплект «Разговорный гипноз»: тренинг, 3 книги, 3 игры"
BUNDLE_SLUG = "gipnoz-komplekt"

# Каталог (20.10.2026). Владелец: «по „Стандартному“ не вести на Ozon,
# брать оплату у себя и отправлять СДЭКом до ближайшего ПВЗ — так мы узнаем
# всё, что нам надо». Ozon не отдаёт, кто купил после перехода с сайта; свой
# заказ показывает всю воронку и даёт почту покупателя. Цена 5 900 ₽ с НДС 22 %
# (владелец 20.10.2026, как товар в «Счетах» ЮKassa), без доставки: доставку
# получатель оплачивает в пункте выдачи по тарифу СДЭК. Сумма в чеке — только
# товар. vat_code — по справочнику ЮKassa: 1 — без НДС, 11 — НДС 22 %.
# С 20.10.2026 у всех товаров НДС 22 % (решение владельца).
PRODUCTS = {
    BUNDLE_SLUG: {
        "amount": BUNDLE_AMOUNT,
        "title": BUNDLE_TITLE,
        "short": "комплекта",
        "letter_name": "Комплект «Разговорный гипноз»: тренинг на QR-карточках с картой "
                       "активации, три книги и три игры «Вариатика».",
        "delivery": "доставка входит в цену",
        "return_url": "https://meysternlp.ru/komplekt/spasibo/",
        "vat_code": 11,
    },
    "standart": {
        "amount": "5900.00",
        "title": "Разговорный гипноз. Пакет «Стандартный»",
        "short": "пакета «Стандартный»",
        "letter_name": "Разговорный гипноз, пакет «Стандартный»: книга «Матчасть» и две схемы, "
                       "доступ к 38 видео на 12 месяцев, блокнот с заданиями, колода игры "
                       "«Маркетолог» и закрытый канал с разбором ваших ситуаций.",
        "delivery": "доставку СДЭК вы оплачиваете при получении в пункте выдачи",
        "return_url": "https://meysternlp.ru/razgovornyj-gipnoz/standart/spasibo/",
        "vat_code": 11,
    },
    # Книги и игры (25.10.2026). Владелец: «в магазине не нужно ссылок на
    # Ozon, теперь мы сами продаём». Книги по 990 ₽, «Вариатика» по 3 800 ₽,
    # «Маркетолог» 1 200 ₽, «Самостоятельный» 3 200 ₽. Как у «Стандартного»:
    # СДЭК до пункта выдачи, доставку оплачивает получатель, НДС 22 %.
    "kniga-tm": {
        "amount": "990.00",
        "title": "Книга «Теория манипуляции. Разговорный гипноз»",
        "short": "книги «Теория манипуляции»",
        "letter_name": "Книга Андрея Мейстера «Теория манипуляции. Разговорный гипноз».",
        "delivery": "доставку СДЭК вы оплачиваете при получении в пункте выдачи",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
    },
    "kniga-var": {
        "amount": "990.00",
        "title": "Книга «Вариатика. Библиотека человеческих паттернов»",
        "short": "книги «Вариатика»",
        "letter_name": "Книга Андрея Мейстера «Вариатика. Библиотека человеческих паттернов».",
        "delivery": "доставку СДЭК вы оплачиваете при получении в пункте выдачи",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
    },
    "kniga-konc": {
        "amount": "990.00",
        "title": "Книга «Концептикон. Семь линз для ясного мышления»",
        "short": "книги «Концептикон»",
        "letter_name": "Книга Андрея Мейстера «Концептикон. Семь линз для ясного мышления».",
        "delivery": "доставку СДЭК вы оплачиваете при получении в пункте выдачи",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
    },
    "marketolog": {
        "amount": "1200.00",
        "title": "Настольная игра «Маркетолог»",
        "short": "игры «Маркетолог»",
        "letter_name": "Настольная карточная игра «Маркетолог»: три колоды, 2–3 игрока, 16+.",
        "delivery": "доставку СДЭК вы оплачиваете при получении в пункте выдачи",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
    },
    "var-basic": {
        "amount": "3800.00",
        "title": "Настольная игра «Вариатика — Basic»",
        "short": "игры «Вариатика — Basic»",
        "letter_name": "Настольная игра «Вариатика — Basic».",
        "delivery": "доставку СДЭК вы оплачиваете при получении в пункте выдачи",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
    },
    "var-intensive": {
        "amount": "3800.00",
        "title": "Настольная игра «Вариатика — Intensive»",
        "short": "игры «Вариатика — Intensive»",
        "letter_name": "Настольная игра «Вариатика — Intensive».",
        "delivery": "доставку СДЭК вы оплачиваете при получении в пункте выдачи",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
    },
    "var-progressive": {
        "amount": "3800.00",
        "title": "Настольная игра «Вариатика — Progressive»",
        "short": "игры «Вариатика — Progressive»",
        "letter_name": "Настольная игра «Вариатика — Progressive».",
        "delivery": "доставку СДЭК вы оплачиваете при получении в пункте выдачи",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
    },
    "samostoyatelnyy": {
        "amount": "3200.00",
        "title": "Разговорный гипноз. Пакет «Самостоятельный»",
        "short": "пакета «Самостоятельный»",
        "letter_name": "Разговорный гипноз, пакет «Самостоятельный»: 38 видео с приёмами речевого воздействия, без печатного комплекта и разбора.",
        "delivery": "доставку СДЭК вы оплачиваете при получении в пункте выдачи",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
    },
    # Аудиосерия «Ключи» (25.10.2026): 690 ₽ за запись, владелец. Товар
    # цифровой — ни телефона, ни пункта выдачи не нужно, только почта для
    # чека и ссылки. Ссылка на Яндекс Диск выдаётся только после оплаты:
    # репозиторий публичный, поэтому в коде её нет — она в переменной
    # окружения link_env. Нет переменной — покупателю «пришлю в течение дня»,
    # владельцу тревога, деньги не теряются.
    "klyuchi-01": {
        "amount": "690.00",
        "title": "«Ключи». Запись 0.1 «Ум-объяснитель»",
        "short": "записи «Ум-объяснитель»",
        "letter_name": "Аудиосерия «Ключи», запись 0.1 «Ум-объяснитель» — 21 минута.",
        "delivery": "электронная запись",
        "return_url": "https://meysternlp.ru/magazin/klyuchi/spasibo/",
        "vat_code": 11,
        "digital": True,
        "link_env": "KLYUCHI_LINK_01",
        "link_label": "Слушать",
        "care": "Слушайте в наушниках, в спокойной обстановке, не за рулём.",
    },
    # Запись 0.2 «Логика» вышла (04.11.2026, владелец): продаётся сразу,
    # ссылка — из KLYUCHI_LINK_0_2, как у 0.1.
    "klyuchi-0-2": {
        "amount": "690.00",
        "title": "«Ключи». Запись 0.2 «Логика»",
        "short": "записи «Логика»",
        "letter_name": "Аудиосерия «Ключи», запись 0.2 «Логика» — 16 минут.",
        "delivery": "электронная запись",
        "return_url": "https://meysternlp.ru/magazin/klyuchi/spasibo/",
        "vat_code": 11,
        "digital": True,
        "link_env": "KLYUCHI_LINK_0_2",
        "link_label": "Слушать",
        "care": "Слушайте в наушниках, в спокойной обстановке, не за рулём.",
    },

    "klyuchi-0-3": {
        "amount": "690.00",
        "title": "«Ключи». Запись 0.3 «Учиться и помнить»",
        "short": "записи «Учиться и помнить»",
        "letter_name": "Аудиосерия «Ключи», запись 0.3 «Учиться и помнить» — 15 минут.",
        "delivery": "электронная запись",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
        "digital": True,
        "link_env": "KLYUCHI_LINK_0_3",
        "link_label": "Слушать",
        "care": "Слушайте в наушниках, в спокойной обстановке, не за рулём.",
    },
    # PDF-версии книг (25.10.2026): 690 ₽, владелец — «книги можно купить как
    # в печатном виде, так и в PDF». Ссылки — в переменных окружения, как у «Ключей».
    "kniga-tm-pdf": {
        "amount": "690.00",
        "title": "Книга «Теория манипуляции. Разговорный гипноз» — PDF",
        "short": "PDF книги «Теория манипуляции»",
        "letter_name": "Книга «Теория манипуляции. Разговорный гипноз» — электронная версия в PDF.",
        "delivery": "электронная книга",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
        "digital": True,
        "link_env": "KNIGA_TM_PDF_LINK",
        "link_label": "Открыть книгу",
    },
    "kniga-var-pdf": {
        "amount": "690.00",
        "title": "Книга «Вариатика. Библиотека человеческих паттернов» — PDF",
        "short": "PDF книги «Вариатика»",
        "letter_name": "Книга «Вариатика. Библиотека человеческих паттернов» — электронная версия в PDF.",
        "delivery": "электронная книга",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
        "digital": True,
        "link_env": "KNIGA_VAR_PDF_LINK",
        "link_label": "Открыть книгу",
    },
    "kniga-konc-pdf": {
        "amount": "690.00",
        "title": "Книга «Концептикон. Семь линз для ясного мышления» — PDF",
        "short": "PDF книги «Концептикон»",
        "letter_name": "Книга «Концептикон. Семь линз для ясного мышления» — электронная версия в PDF.",
        "delivery": "электронная книга",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
        "digital": True,
        "link_env": "KNIGA_KONC_PDF_LINK",
        "link_label": "Открыть книгу",
    },
    # «Настольная книга депутата» — только PDF и пока по предзаказу, 1 490 ₽
    # (владелец 25.10.2026). Ссылки ещё нет: покупателю — «пришлём, как будет
    # готова», владельцу — предзаказ без тревоги. Появится KNIGA_DEP_PDF_LINK —
    # ссылка начнёт уходить сразу, как у остальных PDF.
    "kniga-dep-pdf": {
        "amount": "1490.00",
        "title": "«Настольная книга депутата» — PDF, предзаказ",
        "short": "предзаказ PDF «Настольной книги депутата»",
        "letter_name": "«Настольная книга депутата» — электронная версия в PDF, предзаказ.",
        "preorder": True,
        "delivery": "электронная книга",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
        "digital": True,
        "link_env": "KNIGA_DEP_PDF_LINK",
        "link_label": "Открыть книгу",
    },
}

# Остальные записи «Ключей» — по 690 ₽ (владелец 25.10.2026: «на все
# остальные ключи напиши предзаказ и сформируй их как товары»). Номер и
# название — как в программе серии (магазин, tools/build_magazin.py, KEYS_ALL).
# По умолчанию запись — предзаказ. Запись вышла — добавить её номер в
# KLYUCHI_RELEASED и задать KLYUCHI_LINK_<номер>, например KLYUCHI_LINK_1_5:
# ссылка начнёт уходить сразу; тем, кто оформил предзаказ раньше, её
# отправляют вручную — уведомление о каждом приходит.
KLYUCHI_RELEASED = {"0.4", "1.1", "1.2", "1.3", "1.5", "1.6", "2.1", "2.2", "2.3"}

KLYUCHI_CATALOG = [
    ("0.4", "Решать и изобретать"),
    ("1.1", "Число и алгебра"),
    ("1.2", "Геометрия и пространство"),
    ("1.3", "Изменение и накопление (математический анализ)"),
    ("1.4", "Счёт вариантов и связи (дискретная математика)"),
    ("1.5", "Вероятность"),
    ("1.6", "Статистика и данные"),
    ("2.1", "Механика"),
    ("2.2", "Тепло и энтропия"),
    ("2.3", "Электричество и магнетизм"),
    ("2.4", "Волны, звук и свет"),
    ("2.5", "Атомы и кванты"),
    ("2.6", "Пространство, время и Вселенная"),
    ("3.1", "Атом и связь (химия)"),
    ("3.2", "Реакции и энергия"),
    ("3.3", "Химия жизни"),
    ("3.4", "Земля: недра, вода, климат"),
    ("4.1", "Клетка и наследственность"),
    ("4.2", "Эволюция"),
    ("4.3", "Тело: физиология"),
    ("4.4", "Мозг и нервная система"),
    ("4.5", "Экология"),
    ("4.6", "Биомеханика"),
    ("4.7", "Здоровье и восстановление"),
    ("5.1", "Системы и обратная связь"),
    ("5.2", "Информация и код"),
    ("5.3", "Алгоритмы и вычисление"),
    ("5.4", "Инженерия"),
    ("6.1", "Восприятие и мышление"),
    ("6.2", "Эмоции и мотивация"),
    ("6.3", "Развитие и личность"),
    ("6.4", "Общение и влияние"),
    ("6.5", "Язык"),
    ("6.6", "Риторика и аргументация"),
    ("6.7", "Литература"),
    ("6.8", "История"),
    ("6.9", "Общество"),
    ("6.10", "Стратегия и игры"),
    ("6.11", "Экономика"),
    ("6.12", "Право и государство"),
    ("6.13", "Познание (философия)"),
    ("6.14", "Этика"),
    ("7.1", "Музыка"),
    ("7.2", "Изображение и композиция"),
]
for _num, _title in KLYUCHI_CATALOG:
    PRODUCTS["klyuchi-" + _num.replace(".", "-")] = {
        "amount": "690.00",
        "title": "«Ключи». Запись %s «%s» — предзаказ" % (_num, _title),
        "short": "предзаказ записи «%s»" % _title,
        "letter_name": "Аудиосерия «Ключи», запись %s «%s» — предзаказ." % (_num, _title),
        "delivery": "электронная запись",
        "return_url": "https://meysternlp.ru/magazin/spasibo/",
        "vat_code": 11,
        "digital": True,
        "preorder": True,
        "preorder_text": ("Это предзаказ: запись ещё готовится. Ссылка придёт на эту почту, "
                          "как только она выйдет, — ничего делать не нужно."),
        "link_env": "KLYUCHI_LINK_" + _num.replace(".", "_"),
        "link_label": "Слушать",
        "care": "Слушайте в наушниках, в спокойной обстановке, не за рулём.",
    }

    if _num in KLYUCHI_RELEASED:
        product = PRODUCTS["klyuchi-" + _num.replace(".", "-")]
        product.pop("preorder")
        product.pop("preorder_text")
        product["title"] = f"«Ключи». Запись {_num} «{_title}»"
        product["short"] = f"записи «{_title}»"
        product["letter_name"] = f"Аудиосерия «Ключи», запись {_num} «{_title}» — 15 минут."


def _digital_link(prod: dict) -> str:
    """Ссылка на цифровой товар — только из окружения и только https."""
    link = (os.environ.get(prod.get("link_env") or "") or "").strip()
    return link if link.startswith("https://") else ""

MAX_FIO = 200
MAX_PHONE = 32
MAX_EMAIL = 254
MAX_CITY = 200
MAX_PVZ = 500
MAX_COMMENT = 1000


def _shop_id() -> str:
    return (os.environ.get("YOOKASSA_SHOP_ID") or "").strip()


def _secret_key() -> str:
    return (os.environ.get("YOOKASSA_SECRET_KEY") or "").strip()


def _auth_header() -> str:
    raw = f"{_shop_id()}:{_secret_key()}".encode()
    return "Basic " + base64.b64encode(raw).decode()


def _order_no() -> str:
    """M-20260901-K7QF9X — дата для глаза, хвост от совпадений.

    Номер уходит в ЮKassa как Idempotence-Key, поэтому совпадение двух
    номеров означало бы, что второму заказу вернут чужой платёж. Шесть
    знаков дают два миллиарда вариантов на день — этого достаточно.
    """
    alphabet = string.ascii_uppercase + string.digits
    tail = "".join(random.choice(alphabet) for _ in range(6))
    return "M-%s-%s" % (datetime.now(timezone.utc).strftime("%Y%m%d"), tail)


def _clean_phone(raw: str) -> str:
    """Приводим к +7XXXXXXXXXX. ЮKassa принимает только цифры со знаком."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits[0] == "8":
        digits = "7" + digits[1:]
    if len(digits) == 10:
        digits = "7" + digits
    return "+" + digits if len(digits) == 11 else ""


def _valid_email(email: str) -> bool:
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[a-zA-Z]{2,}$", email or ""))


def register_order_routes(app, db, limiter):
    from fastapi import Request, File, Form, UploadFile

    # Доставка обращений уже решена в форме связи — переиспользуем оба канала,
    # чтобы заказ не потерялся, если Telegram не настроен.
    from feedback_routes import _send_email_to_owner, _send_to_owner

    # ---- Релей компаньона телефона (phone_companion.py) ----
    @app.post("/api/admin/phone/report")
    async def phone_report(request: Request):
        _check_admin(request.headers.get("X-Admin-Token"))
        body = await request.json()
        _PHONE_STATE["location"] = body.get("location")
        _PHONE_STATE["battery"] = body.get("battery")
        _PHONE_STATE["last_seen"] = time.time()
        commands = _PHONE_STATE["commands"]
        _PHONE_STATE["commands"] = []
        return {"ok": True, "commands": commands}

    @app.post("/api/admin/phone/send")
    async def phone_send(request: Request):
        _check_admin(request.headers.get("X-Admin-Token"))
        body = await request.json()
        _PHONE_STATE["commands"].append(body)
        return {"ok": True, "queued": len(_PHONE_STATE["commands"])}

    @app.get("/api/admin/phone/state")
    async def phone_state(request: Request):
        _check_admin(request.headers.get("X-Admin-Token"))
        return {"location": _PHONE_STATE["location"], "battery": _PHONE_STATE["battery"],
                "last_seen": _PHONE_STATE["last_seen"],
                "pending": len(_PHONE_STATE["commands"])}

    # ---- Telegram-мост (бэкенд не заблокирован, в отличие от компьютера) ----
    def _tg_client(total: int) -> httpx.AsyncClient:
        # Как у ЮKassa: повтор только соединения, не запроса — отправка в
        # Telegram не задвоится, а обрыв на рукопожатии не роняет запрос.
        return httpx.AsyncClient(timeout=httpx.Timeout(total, connect=6.0),
                                 transport=httpx.AsyncHTTPTransport(retries=3))

    def _tg_token():
        return (os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()

    @app.get("/api/admin/telegram/updates")
    async def telegram_updates(request: Request):
        _check_admin(request.headers.get("X-Admin-Token"))
        token = _tg_token()
        if not token:
            return {"ok": False, "error": "TELEGRAM_TOKEN не задан"}
        async with _tg_client(20) as client:
            r = await client.get("https://api.telegram.org/bot%s/getUpdates" % token,
                                 params={"limit": "20"})
        data = r.json()
        chats = []
        for u in (data.get("result") or []):
            msg = u.get("message") or u.get("channel_post") or {}
            ch = msg.get("chat") or {}
            cid = ch.get("id")
            if cid and not any(c["id"] == cid for c in chats):
                name = " ".join(x for x in (ch.get("first_name"), ch.get("last_name")) if x) or ch.get("title", "")
                chats.append({"id": cid, "name": name, "username": ch.get("username", "")})
        return {"ok": True, "chats": chats}

    @app.post("/api/admin/telegram/send")
    async def telegram_send(request: Request):
        _check_admin(request.headers.get("X-Admin-Token"))
        body = await request.json()
        token = _tg_token()
        if not token:
            return {"ok": False, "error": "TELEGRAM_TOKEN не задан"}
        parse_mode = (body.get("parse_mode") or "Markdown").strip()
        payload = {"chat_id": body.get("chat_id"),
                   "text": (body.get("text") or "")[:4096]}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        async with _tg_client(20) as client:
            r = await client.post("https://api.telegram.org/bot%s/sendMessage" % token,
                                  json=payload)
        return {"ok": r.status_code == 200, "status": r.status_code, "body": r.text[:300]}

    @app.get("/api/admin/telegram/me")
    async def telegram_me(request: Request):
        """Кто наш бот: username, имя, id (getMe)."""
        _check_admin(request.headers.get("X-Admin-Token"))
        token = _tg_token()
        if not token:
            return {"ok": False, "error": "TELEGRAM_TOKEN не задан"}
        async with _tg_client(20) as client:
            r = await client.get("https://api.telegram.org/bot%s/getMe" % token)
        j = r.json()
        res = j.get("result") or {}
        return {
            "ok": bool(j.get("ok")),
            "id": res.get("id"),
            "username": res.get("username"),
            "first_name": res.get("first_name"),
            "link": ("https://t.me/" + res["username"]) if res.get("username") else None,
        }

    @app.get("/api/admin/telegram/voice")
    async def telegram_voice(request: Request):
        """Берёт последнее голосовое из getUpdates, скачивает и расшифровывает.

        Нужно, чтобы голосовое было отправлено боту Фреди
        (@Nanotech_varik_bot) — тогда Telegram Bot API отдаст файл.
        """
        _check_admin(request.headers.get("X-Admin-Token"))
        token = _tg_token()
        if not token:
            return {"ok": False, "error": "TELEGRAM_TOKEN не задан"}
        dg_key = (os.environ.get("DEEPGRAM_API_KEY") or "").strip()
        if not dg_key:
            return {"ok": False, "error": "DEEPGRAM_API_KEY не задан"}
        async with _tg_client(60) as client:
            r = await client.get("https://api.telegram.org/bot%s/getUpdates" % token,
                                 params={"limit": "30"})
            upd = r.json()
            file_id = None
            for u in reversed(upd.get("result") or []):
                msg = u.get("message") or u.get("channel_post") or {}
                voice = msg.get("voice") or msg.get("audio") or msg.get("video_note")
                if voice and voice.get("file_id"):
                    file_id = voice["file_id"]
                    break
                doc = msg.get("document")
                if doc and (doc.get("mime_type", "").startswith("audio")
                            or "voice" in (doc.get("file_name", "") or "").lower()):
                    file_id = doc["file_id"]
                    break
            if not file_id:
                return {"ok": False, "error": "в getUpdates нет голосового — перешли его боту"}
            gf = await client.get("https://api.telegram.org/bot%s/getFile" % token,
                                  params={"file_id": file_id})
            gj = gf.json()
            fp = (gj.get("result") or {}).get("file_path")
            if not fp:
                return {"ok": False, "error": "getFile: %s" % (gf.text[:200])}
            dl = await client.get("https://api.telegram.org/file/bot%s/%s" % (token, fp))
            audio = dl.content
            if not audio:
                return {"ok": False, "error": "пустой файл"}
            dr = await client.post("https://api.deepgram.com/v1/listen?language=ru&model=nova-2",
                                   headers={"Authorization": "Token " + dg_key,
                                            "Content-Type": "audio/ogg"},
                                   content=audio)
            dj = dr.json()
            try:
                text = dj["results"]["channels"][0]["alternatives"][0].get("transcript", "")
            except Exception:
                return {"ok": False, "error": "deepgram: %s" % (dr.text[:300])}
            return {"ok": True, "text": text, "size": len(audio), "file_path": fp}

    @app.post("/api/admin/telegram/photo")
    async def telegram_photo(
        request: Request,
        photo: UploadFile = File(...),
        chat_id: str = Form("532205848"),
        caption: str = Form(""),
    ):
        """Отправить картинку (график) в Telegram — sendPhoto."""
        _check_admin(request.headers.get("X-Admin-Token"))
        token = _tg_token()
        if not token:
            return {"ok": False, "error": "TELEGRAM_TOKEN не задан"}
        data = await photo.read()
        if not data:
            return {"ok": False, "error": "пустой файл"}
        try:
            async with _tg_client(60) as client:
                r = await client.post(
                    "https://api.telegram.org/bot%s/sendPhoto" % token,
                    data={"chat_id": chat_id, "caption": caption[:1000],
                          "parse_mode": "HTML"},
                    files={"photo": (photo.filename or "chart.png", data,
                                     photo.content_type or "image/png")},
                )
            try:
                j = r.json()
            except Exception:
                j = {}
            return {"ok": bool(j.get("ok")), "body": r.text[:300]}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @app.post("/api/admin/email/broadcast")
    async def email_broadcast(request: Request):
        """Письмо всем подписчикам (email + opt-in). Анонсы, новости продукта."""
        _check_admin(request.headers.get("X-Admin-Token"))
        body = await request.json()
        subject = (body.get("subject") or "").strip()
        text = (body.get("text") or "").strip()
        if not subject or not text:
            return {"ok": False, "error": "subject/text обязательны"}
        try:
            from email_service import EmailService
            svc = EmailService()
        except Exception as e:
            return {"ok": False, "error": "email_service: %s" % e}
        if not svc.enabled:
            return {"ok": False, "error": "SMTP не настроен"}
        async with db.get_connection() as conn:
            rows = await conn.fetch(
                "SELECT email FROM fredi_users "
                "WHERE email IS NOT NULL AND COALESCE(email_opted_in, TRUE) = TRUE"
            )
        sent, failed = 0, 0
        for r in rows:
            try:
                ok = await svc.send(r["email"], subject, text)
                if ok:
                    sent += 1
                else:
                    failed += 1
            except Exception:
                failed += 1
        return {"ok": True, "total": len(rows), "sent": sent, "failed": failed}


    async def init_orders_table():
        async with db.get_connection() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS shop_orders (
                    id BIGSERIAL PRIMARY KEY,
                    order_no TEXT UNIQUE NOT NULL,
                    product TEXT NOT NULL,
                    amount NUMERIC(10,2) NOT NULL,
                    fio TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    email TEXT NOT NULL,
                    city TEXT,
                    pvz TEXT NOT NULL,
                    comment TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    yookassa_id TEXT,
                    notified BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    paid_at TIMESTAMPTZ
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS shop_orders_yk_idx ON shop_orders (yookassa_id)")
            # Возврат брошенных оплат (08.11.2026): отметка, что письмо-напоминание ушло,
            # чтобы одному человеку не писать дважды.
            await conn.execute(
                "ALTER TABLE shop_orders "
                "ADD COLUMN IF NOT EXISTS reminder_sent_at TIMESTAMPTZ")
        logger.info("Shop orders table ready")

    async def _fetch_payment(yookassa_id: str):
        if not _shop_id() or not _secret_key():
            return None
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=6.0),
                                         transport=httpx.AsyncHTTPTransport(retries=3)) as client:
                r = await client.get(
                    f"{YOOKASSA_API_URL}/payments/{yookassa_id}",
                    headers={"Authorization": _auth_header()},
                )
            if r.status_code == 200:
                return r.json()
            logger.error(f"shop: fetch payment {yookassa_id} -> {r.status_code}")
        except Exception as e:
            logger.error(f"shop: fetch payment error: {e}")
        return None

    async def _notify_digital(order: dict, prod: dict) -> None:
        """Цифровой товар: покупателю — ссылка, владельцу — факт продажи."""
        link = _digital_link(prod)
        name = (order.get("fio") or "").strip()
        text = (
            f"🎧 Продана {prod['short']}\n\n"
            f"Номер: {order['order_no']}\n"
            f"Сумма: {order['amount']} ₽\n"
            f"Имя: {name or '—'}\n"
            f"Почта: {order['email']}"
        )
        if not link and prod.get("preorder"):
            text += "\n\n📘 Это предзаказ — отправьте ссылку, когда будет готово."
        elif not link:
            text += (f"\n\n⚠️ Ссылка не задана (переменная {prod.get('link_env')}) — "
                     f"покупатель её не получил, пришлите вручную.")
        if not await _send_to_owner(text):
            await _send_email_to_owner(f"Заказ {order['order_no']} оплачен", text)

        service = _email_service()
        if service is not None and getattr(service, "enabled", False):
            hello = f"{name}, спасибо за покупку." if name else "Спасибо за покупку."
            if link:
                got = (f"{prod.get('link_label', 'Ссылка')}: {link}\n\n"
                       f"Ссылка личная — пожалуйста, не пересылайте её."
                       + (f" {prod['care']}" if prod.get("care") else ""))
            elif prod.get("preorder"):
                got = prod.get("preorder_text") or (
                    "Это предзаказ: книга ещё готовится. PDF придёт на эту почту, как только "
                    "она будет готова, — ничего делать не нужно.")
            else:
                got = "Ссылку пришлю отдельным письмом в течение дня."
            body = (
                f"{hello}\n\n"
                f"Номер заказа: {order['order_no']}\n"
                f"{prod['letter_name']}\n"
                f"Оплачено: {order['amount']} ₽.\n\n"
                f"{got}\n\n"
                f"Если ссылка не открывается — ответьте на это письмо.\n\n"
                f"Андрей Мейстер\nmeysternlp.ru"
            )
            await service.send(order["email"],
                               f"Заказ {order['order_no']} — {prod['title']}", body)

    async def _notify(order: dict) -> None:
        """Владельцу — данные для отправки, покупателю — подтверждение."""
        prod = PRODUCTS.get(order.get("product") or "", PRODUCTS[BUNDLE_SLUG])
        if prod.get("digital"):
            return await _notify_digital(order, prod)
        text = (
            f"📦 Заказ {prod['short']} оплачен\n\n"
            f"Номер: {order['order_no']}\n"
            f"Сумма: {order['amount']} ₽ ({prod['delivery'].replace('вы оплачиваете', 'оплачивает получатель')})\n\n"
            f"ФИО: {order['fio']}\n"
            f"Телефон: {order['phone']}\n"
            f"Почта: {order['email']}\n"
            f"Город: {order.get('city') or '—'}\n"
            f"ПВЗ СДЭК: {order['pvz']}\n"
            f"Комментарий: {order.get('comment') or '—'}"
        )
        if not await _send_to_owner(text):
            await _send_email_to_owner(f"Заказ {order['order_no']} оплачен", text)

        service = _email_service()
        if service is not None and getattr(service, "enabled", False):
            body = (
                f"{order['fio']}, спасибо за заказ.\n\n"
                f"Номер заказа: {order['order_no']}\n"
                f"{prod['letter_name']}\n"
                f"Оплачено: {order['amount']} ₽, {prod['delivery']}.\n\n"
                f"Пункт выдачи: {order['pvz']}\n\n"
                f"Отправлю посылку СДЭК и пришлю трек-номер этим же письмом. "
                f"Если нужно что-то поправить в адресе — ответьте на это письмо.\n\n"
                f"Андрей Мейстер\nmeysternlp.ru"
            )
            await service.send(order["email"],
                               f"Заказ {order['order_no']} принят — {prod['title']}",
                               body)

    async def _alert_unpaid(order: dict, reason: str) -> None:
        """Оплата не прошла — владельцу контакты, чтобы связаться самому.

        Владелец 20.10.2026: «сделай так, чтобы мне приходило сообщение с
        номером телефона и почтой: если оплата не пройдёт, я смогу связаться
        с человеком». Причин две: платёж не создался (из Майами ЮKassa на
        создании платежа отвечает таймаутом) или банк/человек его отменил.
        Канал тот же, что у оплаченного заказа: Telegram, без него — почта.
        В MAX уходит только сигнал без персональных данных (owner_notify)."""
        prod = PRODUCTS.get(order.get("product") or "", PRODUCTS[BUNDLE_SLUG])
        text = (
            f"⚠️ Заказ {prod['short']}: оплата не прошла — свяжитесь с человеком\n\n"
            f"Причина: {reason}\n"
            f"Номер: {order['order_no']}\n"
            f"Сумма: {order['amount']} ₽\n\n"
            f"ФИО: {order['fio']}\n"
            f"Телефон: {order['phone']}\n"
            f"Почта: {order['email']}\n"
            f"Город: {order.get('city') or '—'}\n"
            f"ПВЗ СДЭК: {order['pvz']}\n"
            f"Комментарий: {order.get('comment') or '—'}"
        )
        try:
            if not await _send_to_owner(text):
                await _send_email_to_owner(f"Заказ {order['order_no']}: оплата не прошла", text)
        except Exception as e:
            logger.error(f"shop: unpaid alert failed for {order['order_no']}: {e}")
        try:
            import owner_notify
            await owner_notify.send_to_owner(
                db, f"⚠️ Заказ {order['order_no']} ({prod['short']}): оплата не прошла. "
                    f"Контакты покупателя — в Telegram или на почте.")
        except Exception as e:
            logger.debug(f"shop: MAX ping skipped: {e}")

    def _email_service():
        import sys
        main_mod = sys.modules.get("main") or sys.modules.get("__main__")
        service = getattr(main_mod, "email_service", None)
        if service is None:
            try:
                from email_service import EmailService
                service = EmailService()
            except Exception:
                return None
        return service

    async def _mark_paid(yookassa_id: str) -> dict:
        """Единственное место, где заказ становится оплаченным.

        Вызывается и вебхуком, и проверкой со страницы «спасибо». Статус
        берётся из API ЮKassa, а не из того, что пришло в запросе.
        """
        payment = await _fetch_payment(yookassa_id)
        if not payment:
            return {"success": False, "error": "payment not found"}
        status = payment.get("status", "")
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM shop_orders WHERE yookassa_id = $1", yookassa_id)
            if not row:
                return {"success": False, "error": "order not found"}
            order = dict(row)
            if status != "succeeded":
                alert = False
                if status == "canceled" and order["status"] != "paid":
                    # Сообщение владельцу — один раз: вебхук и опрос со
                    # страницы «спасибо» могут прийти оба.
                    changed = await conn.fetchrow(
                        "UPDATE shop_orders SET status = 'canceled' "
                        "WHERE id = $1 AND status NOT IN ('canceled', 'paid') RETURNING id",
                        order["id"])
                    alert = bool(changed)
                if alert:
                    reason = ((payment.get("cancellation_details") or {}).get("reason")
                              or "платёж отменён")
                    await _alert_unpaid(order, f"ЮKassa отменила платёж ({reason})")
                return {"success": True, "paid": False, "status": status,
                        "order_no": order["order_no"]}
            # succeeded. Уведомляем ровно один раз — флаг ставим тем же
            # запросом, что и статус, чтобы параллельный вебхук и опрос со
            # страницы «спасибо» не прислали владельцу два одинаковых заказа.
            updated = await conn.fetchrow("""
                UPDATE shop_orders
                   SET status = 'paid',
                       paid_at = COALESCE(paid_at, NOW()),
                       notified = TRUE
                 WHERE id = $1 AND notified = FALSE
             RETURNING id
            """, order["id"])
        if updated:
            order["status"] = "paid"
            try:
                await _notify(order)
            except Exception as e:
                logger.error(f"shop: notify failed for {order['order_no']}: {e}")
        res = {"success": True, "paid": True, "status": "succeeded",
               "order_no": order["order_no"]}
        res.update(_digital_payload(order.get("product")))
        return res

    def _digital_payload(product) -> dict:
        """Странице «спасибо» — ссылка на оплаченную запись.

        Отдаётся только по оплаченному заказу; номер заказа — случайный
        хвост из шести знаков, подобрать чужой нельзя."""
        prod = PRODUCTS.get(product or "") or {}
        if not prod.get("digital"):
            return {}
        link = _digital_link(prod)
        res = {"digital": True, "link": link}
        if prod.get("preorder") and not link:
            res["preorder"] = True
        return res

    # Вебхук ЮKassa один на весь проект и живёт в payment_routes. Чтобы он умел
    # отличать заказ от подписки, кладём обработчик в app.state.
    app.state.shop_order_webhook = _mark_paid

    @app.post("/api/shop/order")
    @limiter.limit("10/minute")
    async def create_order(request: Request):
        """Старый адрес — только комплект, поле product не читается.

        Страница комплекта ходит сюда с 2026-09; новые товары идут через
        /api/shop/checkout. Новый адрес, а не поле в старом, нарочно: страница
        «Стандартного» на бэкенде без каталога получит 404, а не платёж на
        19 999 ₽ вместо 5 900."""
        try:
            data = await request.json()
        except Exception:
            return {"success": False, "error": "invalid JSON"}
        return await _create(data, BUNDLE_SLUG)

    @app.post("/api/shop/checkout")
    @limiter.limit("10/minute")
    async def create_checkout(request: Request):
        try:
            data = await request.json()
        except Exception:
            return {"success": False, "error": "invalid JSON"}
        product = (data.get("product") or "").strip()
        if product not in PRODUCTS:
            return {"success": False, "error": "unknown product"}
        return await _create(data, product)

    async def _create(data: dict, product: str):
        prod = PRODUCTS[product]

        # Honeypot — поле скрыто от людей, его заполняют только боты.
        if (data.get("website") or "").strip():
            return {"success": True, "order_no": "M-0000",
                    "confirmation_url": prod["return_url"].rsplit("spasibo/", 1)[0]}

        fio = (data.get("fio") or "").strip()[:MAX_FIO]
        phone = _clean_phone((data.get("phone") or "")[:MAX_PHONE])
        email = (data.get("email") or "").strip().lower()[:MAX_EMAIL]
        city = (data.get("city") or "").strip()[:MAX_CITY]
        pvz = (data.get("pvz") or "").strip()[:MAX_PVZ]
        comment = (data.get("comment") or "").strip()[:MAX_COMMENT]

        digital = bool(prod.get("digital"))
        if digital:
            # Цифровой товар: нужна только почта — на неё чек и ссылка.
            if not _valid_email(email):
                return {"success": False, "error": "Проверьте адрес почты — на него придут чек и ссылка"}
            city, pvz = "", "—"
        else:
            if len(fio.split()) < 2 or len(fio) < 5:
                return {"success": False, "error": "Укажите фамилию, имя и отчество"}
            if not phone:
                return {"success": False, "error": "Телефон должен быть российским, 11 цифр"}
            if not _valid_email(email):
                return {"success": False, "error": "Проверьте адрес почты — на него придёт чек"}
            if len(pvz) < 8:
                return {"success": False, "error": "Укажите адрес пункта выдачи СДЭК"}

        if not _shop_id() or not _secret_key():
            logger.error("shop: YooKassa credentials not configured")
            return {"success": False, "error": "Оплата временно недоступна, напишите нам"}

        order_no = _order_no()
        return_url = (data.get("return_url") or prod["return_url"])
        if not return_url.startswith("https://meysternlp.ru/"):
            return_url = prod["return_url"]
        return_url = f"{return_url}?order={order_no}"

        payment_data = {
            "amount": {"value": prod["amount"], "currency": BUNDLE_CURRENCY},
            "capture": True,
            "confirmation": {"type": "redirect", "return_url": return_url},
            "description": f"{prod['title']}. Заказ {order_no}",
            "metadata": {"type": "shop_order", "order_no": order_no,
                         "product": product},
            "receipt": {
                "customer": ({"email": email, "phone": phone} if phone else {"email": email}),
                "items": [{
                    "description": prod["title"][:128],
                    "quantity": "1.00",
                    "amount": {"value": prod["amount"], "currency": BUNDLE_CURRENCY},
                    "vat_code": prod["vat_code"],
                    "payment_mode": "full_payment",
                    "payment_subject": "service" if digital else "commodity",
                }],
            },
        }

        try:
            # 20 с, а не 30: из Майами создание платежа то отвечает за секунду,
            # то не отвечает вовсе — держать человека полминуты незачем, его
            # заказ всё равно не потеряется (_payment_failed).
            async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=6.0),
                                         transport=httpx.AsyncHTTPTransport(retries=3)) as client:
                r = await client.post(
                    f"{YOOKASSA_API_URL}/payments",
                    json=payment_data,
                    headers={
                        "Authorization": _auth_header(),
                        # Ключ уникален на заказ: повторная отправка формы
                        # создаёт новый заказ, дубля платежа не будет.
                        "Idempotence-Key": order_no,
                        "Content-Type": "application/json",
                    },
                )
            if r.status_code not in (200, 201):
                logger.error(f"shop: YooKassa {r.status_code} {r.text[:300]}")
                return await _payment_failed(order_no, product, prod, fio, phone, email,
                                             city, pvz, comment, f"ЮKassa ответила {r.status_code}")
            payment = r.json()
        except Exception as e:
            logger.error(f"shop: create payment error: {type(e).__name__}: {e}")
            return await _payment_failed(order_no, product, prod, fio, phone, email,
                                         city, pvz, comment,
                                         f"нет ответа от ЮKassa ({type(e).__name__})")

        confirmation_url = (payment.get("confirmation") or {}).get("confirmation_url")
        try:
            async with db.get_connection() as conn:
                await conn.execute("""
                    INSERT INTO shop_orders
                        (order_no, product, amount, fio, phone, email, city, pvz,
                         comment, status, yookassa_id)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,'pending',$10)
                """, order_no, product, float(prod["amount"]), fio, phone, email,
                     city or None, pvz, comment or None, payment.get("id"))
        except Exception as e:
            # Платёж уже создан. Терять заказ нельзя — отдаём ссылку на оплату
            # и кричим в лог: данные для отправки придут владельцу из чека.
            logger.error(f"shop: DB insert failed for {order_no}: {e}")

        logger.info(f"shop: order {order_no} created, payment {payment.get('id')}")
        return {"success": True, "order_no": order_no,
                "confirmation_url": confirmation_url}

    async def _payment_failed(order_no, product, prod, fio, phone, email, city, pvz,
                              comment, reason):
        """Платёж не создался. Заказ не теряем: пишем в базу, владельцу —
        контакты, странице — «заказ принят, с вами свяжутся»."""
        order = {"order_no": order_no, "product": product, "amount": float(prod["amount"]),
                 "fio": fio, "phone": phone, "email": email, "city": city,
                 "pvz": pvz, "comment": comment}
        try:
            async with db.get_connection() as conn:
                await conn.execute("""
                    INSERT INTO shop_orders
                        (order_no, product, amount, fio, phone, email, city, pvz,
                         comment, status, yookassa_id)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,'payment_failed',NULL)
                """, order_no, product, float(prod["amount"]), fio, phone, email,
                     city or None, pvz, comment or None)
        except Exception as e:
            logger.error(f"shop: DB insert (payment_failed) for {order_no}: {e}")
        await _alert_unpaid(order, reason)
        return {"success": True, "manual": True, "order_no": order_no,
                "message": "Заказ принят, но оплата сейчас не открылась. "
                           "Я свяжусь с вами по телефону или почте и помогу оплатить."}

    @app.post("/api/shop/verify")
    @limiter.limit("30/minute")
    async def verify_order(request: Request):
        """Страница «спасибо» спрашивает статус, пока вебхук не дошёл."""
        try:
            data = await request.json()
        except Exception:
            return {"success": False, "error": "invalid JSON"}
        order_no = (data.get("order_no") or "").strip()[:32]
        if not re.match(r"^M-\d{8}-[A-Z0-9]{4,8}$", order_no):
            return {"success": False, "error": "invalid order_no"}
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT status, yookassa_id, product FROM shop_orders WHERE order_no = $1",
                order_no)
        if not row:
            return {"success": False, "error": "order not found"}
        if row["status"] == "paid":
            res = {"success": True, "paid": True, "status": "paid"}
            res.update(_digital_payload(row["product"]))
            return res
        if not row["yookassa_id"]:
            return {"success": True, "paid": False, "status": row["status"]}
        return await _mark_paid(row["yookassa_id"])

    @app.post("/api/admin/shop/remind-unpaid")
    async def remind_unpaid(request: Request):
        """Возврат брошенных оплат: письмо со ссылкой на завершение платежа.

        Зачем: по данным ЮKassa за 90 дней 32 платежа из 96 отменены с причиной
        `expired_on_confirmation` — человек открыл оплату и не подтвердил. Это не отказ
        банка, а брошенная корзина; письмо возвращает часть таких людей к оплате.

        По умолчанию dry-run: считает кандидатов и показывает, кому уйдёт письмо,
        ничего не отправляя. Отправка — только с {"send": true}.
        """
        _check_admin(request.headers.get("X-Admin-Token"))
        try:
            data = await request.json()
        except Exception:
            data = {}
        send = bool(data.get("send"))
        try:
            hours = max(1, min(int(data.get("hours") or 72), 24 * 14))
        except (TypeError, ValueError):
            hours = 72
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT order_no, product, amount, fio, email, yookassa_id, created_at
                  FROM shop_orders
                 WHERE status = 'pending' AND yookassa_id IS NOT NULL
                   AND reminder_sent_at IS NULL
                   AND created_at > NOW() - ($1::int * INTERVAL '1 hour')
                   AND created_at < NOW() - INTERVAL '30 minutes'
                 ORDER BY created_at DESC
                 LIMIT 100
            """, hours)
        service = _email_service()
        can_send = service is not None and getattr(service, "enabled", False)
        candidates, sent, skipped = [], [], []
        for r in rows:
            pay = await _fetch_payment(r["yookassa_id"])
            url = ((pay or {}).get("confirmation") or {}).get("confirmation_url")
            status = (pay or {}).get("status")
            if status != "pending" or not url:
                skipped.append({"order_no": r["order_no"], "status": status})
                continue
            prod = PRODUCTS.get(r["product"] or "") or {}
            title = prod.get("title") or "заказ"
            amount = int(round(float(r["amount"])))
            name = (r["fio"] or "").strip()
            hello = f"Здравствуйте, {name}!" if name else "Здравствуйте!"
            subject = f"Заказ {r['order_no']}: оплата не завершилась"
            body = (
                f"{hello}\n\n"
                f"Вы начали оформлять {title} на meysternlp.ru, но оплата не завершилась — "
                f"платёж остался неподтверждённым, деньги не списаны.\n\n"
                f"Номер заказа: {r['order_no']}\n"
                f"Сумма: {amount} ₽\n\n"
                f"Если хотите закончить оформление — ссылка на оплату:\n{url}\n\n"
                f"Ссылка действует, пока платёж не истечёт. Если передумали или что-то "
                f"смутило — просто ответьте на это письмо, я отвечу и всё отменю. "
                f"Больше напоминать не буду.\n\n"
                f"Андрей Мейстер\nmeysternlp.ru"
            )
            candidates.append({"order_no": r["order_no"],
                               "email": (r["email"] or "")[:3] + "***",
                               "amount": amount})
            if not send:
                continue
            ok = False
            if can_send:
                try:
                    ok = await service.send(r["email"], subject, body)
                except Exception as e:
                    logger.error(f"remind-unpaid: send failed for {r['order_no']}: {e}")
            if ok:
                async with db.get_connection() as conn:
                    await conn.execute(
                        "UPDATE shop_orders SET reminder_sent_at = NOW() WHERE order_no = $1",
                        r["order_no"])
                sent.append(r["order_no"])
            else:
                skipped.append({"order_no": r["order_no"], "status": "email_failed"})
        return {"success": True, "dry": not send, "smtp": can_send, "window_hours": hours,
                "found": len(rows), "candidates": candidates, "sent": sent, "skipped": skipped}

    return init_orders_table
