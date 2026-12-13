"""
payment_routes.py — API endpoints for YooKassa subscription payments.
Usage: register_payment_routes(app, db, limiter)
"""

import asyncio
import ipaddress
import json
import logging
import hashlib
import hmac
import os
from datetime import datetime, timezone

from fastapi import HTTPException, Request

from payment import PaymentService, PLANS, TRIAL_PLAN, plan_restore

logger = logging.getLogger(__name__)

# Как часто проверять продления: проба продлевается сразу после конца,
# а не через сутки (см. subscription_renewal_scheduler).
RENEWAL_TICK_SECONDS = 900

payment_service = None
_pending_poller_task = None

YOOKASSA_WEBHOOK_SECRET = os.environ.get("YOOKASSA_WEBHOOK_SECRET", "").strip()

MIN_USER_ID = 1
MAX_USER_ID = 10**15
MAX_URL_LENGTH = 500

YOOKASSA_IPS = {
    "185.71.76.0/27", "185.71.77.0/27", "77.75.153.0/25",
    "77.75.156.11", "77.75.156.35", "77.75.154.128/25",
    "2a02:5180::/32",
}


def _check_admin(token):
    """Тот же контракт, что у админ-ручек в analytics_routes: без
    ADMIN_TOKEN в окружении эндпоинт выключен, с неверным — 401."""
    expected = (os.environ.get("ADMIN_TOKEN") or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail={"error": "admin_disabled",
                                                      "message": "Админ-эндпоинты выключены: задайте ADMIN_TOKEN в env"})
    if not token or not hmac.compare_digest(str(token), expected):
        raise HTTPException(status_code=401, detail={"error": "unauthorized"})


def _validate_user_id(user_id):
    if user_id is None:
        return None
    try:
        uid = int(user_id)
        if uid < MIN_USER_ID or uid > MAX_USER_ID:
            return None
        return uid
    except (ValueError, TypeError, OverflowError):
        return None


# Куда вернуть человека после оплаты, если страница не прислала адрес.
# Раньше здесь стоял фронтенд на Render, который больше не отвечает.
DEFAULT_RETURN_URL = "https://meysternlp.ru/fredi/"


def _validate_return_url(url):
    if not url or not isinstance(url, str):
        return DEFAULT_RETURN_URL
    url = url.strip()[:MAX_URL_LENGTH]
    if not url.startswith(("https://", "http://")) or "onrender.com" in url:
        return DEFAULT_RETURN_URL
    return url


def _check_ip_trusted(client_ip):
    try:
        client_addr = ipaddress.ip_address(client_ip)
        for cidr in YOOKASSA_IPS:
            try:
                if client_addr in ipaddress.ip_network(cidr, strict=False):
                    return True
            except ValueError:
                if client_ip == cidr:
                    return True
    except ValueError:
        pass
    return False


def register_payment_routes(app, db, limiter):
    global payment_service
    payment_service = PaymentService(db)
    logger.info("PaymentService initialized")

    async def init_payment_tables():
        async with db.get_connection() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_payments (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    yookassa_id TEXT UNIQUE NOT NULL,
                    amount NUMERIC(10,2) NOT NULL DEFAULT 690.00,
                    status TEXT NOT NULL DEFAULT 'pending',
                    payment_type TEXT NOT NULL DEFAULT 'subscription_first',
                    description TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_subscriptions (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT UNIQUE NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    started_at TIMESTAMP WITH TIME ZONE,
                    expires_at TIMESTAMP WITH TIME ZONE,
                    auto_renew BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_payment_methods (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT UNIQUE NOT NULL,
                    payment_method_id TEXT NOT NULL,
                    card_last4 TEXT DEFAULT '****',
                    card_type TEXT DEFAULT 'Unknown',
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
                )
            """)
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_payments_user ON fredi_payments(user_id, created_at DESC)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_payments_yookassa ON fredi_payments(yookassa_id)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_subscriptions_user ON fredi_subscriptions(user_id)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_subscriptions_expires ON fredi_subscriptions(expires_at) WHERE status = 'active' AND auto_renew = TRUE")
            # Add email/phone columns for receipts (54-FZ)
            await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS email TEXT")
            await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS phone TEXT")
            # Отвязка карты обнуляет токен (требование ЮKassa) — колонка
            # должна допускать NULL
            await conn.execute("ALTER TABLE fredi_payment_methods ALTER COLUMN payment_method_id DROP NOT NULL")
            # Тариф платежа и подписки: 'monthly' (месяц, цена в PLANS) или
            # 'trial_week' (с 15.09.2026 — 69 ₽ / 3 дня, до того 290 ₽ / 7
            # дней; ключ оставлен прежним, он лежит в этих же строках).
            # До 06.09.2026 тариф был один,
            # поэтому у старых строк остаётся значение по умолчанию.
            await conn.execute("ALTER TABLE fredi_payments ADD COLUMN IF NOT EXISTS plan TEXT DEFAULT 'monthly'")
            await conn.execute("ALTER TABLE fredi_subscriptions ADD COLUMN IF NOT EXISTS plan TEXT DEFAULT 'monthly'")
            # Повторные попытки автопродления (12.09.2026). До этого
            # неудачное списание сразу выключало автопродление, а окно
            # кандидатов было в сутки: один сбой — и человек выпадал
            # навсегда, без единого повтора. Теперь счётчик попыток,
            # время последней и её ошибка живут в самой подписке.
            await conn.execute("ALTER TABLE fredi_subscriptions ADD COLUMN IF NOT EXISTS renewal_attempts INTEGER NOT NULL DEFAULT 0")
            await conn.execute("ALTER TABLE fredi_subscriptions ADD COLUMN IF NOT EXISTS renewal_last_attempt_at TIMESTAMP WITH TIME ZONE")
            await conn.execute("ALTER TABLE fredi_subscriptions ADD COLUMN IF NOT EXISTS renewal_last_error TEXT")
            # Отметка «о застрявшем платеже владельцу уже сказали»
            # (24.09.2026). Без неё сигнал уходил бы каждые пять минут по
            # одному и тому же платежу, и его перестали бы читать.
            await conn.execute("ALTER TABLE fredi_payments ADD COLUMN IF NOT EXISTS stuck_alert_sent_at TIMESTAMP WITH TIME ZONE")
        logger.info("Payment tables ready")

        # Стартуем фоновый поллинг pending-платежей здесь, чтобы не
        # требовать ручной правки lifespan в main.py. Один раз за время
        # жизни приложения.
        global _pending_poller_task
        if _pending_poller_task is None or _pending_poller_task.done():
            try:
                _pending_poller_task = asyncio.create_task(pending_payments_poller())
                logger.info("pending_payments_poller started")
            except Exception as e:
                logger.error(f"failed to start pending_payments_poller: {e}")

    @app.post("/api/subscription/create-payment")
    @limiter.limit("3/minute")
    async def create_subscription_payment(request: Request):
        try:
            data = await request.json()
            user_id = _validate_user_id(data.get("user_id"))
            if not user_id:
                return {"success": False, "error": "invalid user_id"}
            return_url = _validate_return_url(data.get("return_url"))

            customer_email = data.get("email", "").strip()[:100] if data.get("email") else None
            customer_phone = data.get("phone", "").strip()[:20] if data.get("phone") else None
            if not customer_email and not customer_phone:
                return {"success": False, "error": "Необходимо указать email или телефон для чека"}

            plan = str(data.get("plan") or "monthly")
            from tokens import TOKEN_PACKS
            if plan not in PLANS and plan not in TOKEN_PACKS:
                return {"success": False, "error": "unknown plan"}
            if plan == TRIAL_PLAN and not await payment_service.trial_available(user_id):
                # Проба — один раз на аккаунт. Фронт по статусу её и не
                # покажет; это защита от прямого вызова.
                return {"success": False, "error": "Пробный доступ уже был — доступна подписка на месяц",
                        "code": "trial_used"}

            async with db.get_connection() as conn:
                await conn.execute(
                    "INSERT INTO fredi_users (user_id, created_at, updated_at) "
                    "VALUES ($1, NOW(), NOW()) ON CONFLICT (user_id) DO NOTHING",
                    user_id
                )
                if customer_email:
                    # Только если почты ещё нет. Раньше здесь стоял
                    # безусловный UPDATE: человек вписывал в поле «Email
                    # для чека» рабочий адрес — и терял вход по личному,
                    # потому что логин аккаунта молча подменялся. Туда же
                    # уходило и восстановление пин-кода. Оплаченный аккаунт
                    # переставал открываться сразу после оплаты.
                    await conn.execute(
                        "UPDATE fredi_users SET email = $2, updated_at = NOW() "
                        "WHERE user_id = $1 AND (email IS NULL OR email = '')",
                        user_id, customer_email
                    )
                if customer_phone:
                    await conn.execute(
                        "UPDATE fredi_users SET phone = $2, updated_at = NOW() WHERE user_id = $1",
                        user_id, customer_phone
                    )

            # Идемпотентность: если за последние 10 минут уже создан
            # pending-платёж за эту же подписку — отдаём его confirmation_url
            # вместо создания нового. Это страховка от тройного списания,
            # когда фронт по какой-то причине дёрнул endpoint несколько раз.
            try:
                async with db.get_connection() as conn:
                    existing = await conn.fetchrow(
                        """
                        SELECT yookassa_id, created_at
                        FROM fredi_payments
                        WHERE user_id = $1
                          AND payment_type = 'subscription_first'
                          AND COALESCE(plan, 'monthly') = $2
                          AND status IN ('pending', 'waiting_for_capture')
                          AND created_at > NOW() - INTERVAL '10 minutes'
                        ORDER BY created_at DESC
                        LIMIT 1
                        """,
                        user_id, plan,
                    )
                if existing:
                    existing_id = existing["yookassa_id"]
                    payment_obj = await payment_service._fetch_payment(existing_id)
                    if payment_obj:
                        yk_status = payment_obj.get("status")
                        conf = (payment_obj.get("confirmation") or {}).get(
                            "confirmation_url"
                        )
                        if (
                            yk_status in ("pending", "waiting_for_capture")
                            and conf
                        ):
                            logger.info(
                                "Returning existing pending payment "
                                f"{existing_id} for user {user_id} (dedupe)"
                            )
                            return {
                                "success": True,
                                "payment_id": existing_id,
                                "confirmation_url": conf,
                                "deduplicated": True,
                            }
            except Exception as dedupe_err:
                # Не блокируем создание нового платежа из-за сбоя дедуп-проверки.
                logger.warning(
                    f"dedupe check failed for user {user_id}: {dedupe_err}"
                )

            result = await payment_service.create_subscription_payment(
                user_id, return_url,
                customer_email=customer_email,
                customer_phone=customer_phone,
                plan=plan,
            )
            if result["success"]:
                async with db.get_connection() as conn:
                    await conn.execute(
                        "INSERT INTO fredi_events (user_id, event_type, event_data) VALUES ($1, $2, $3)",
                        user_id, "subscription_payment_created",
                        json.dumps({"payment_id": result["payment_id"], "plan": plan})
                    )
            return result
        except json.JSONDecodeError:
            return {"success": False, "error": "invalid JSON"}
        except Exception as e:
            logger.error(f"create_subscription_payment error: {e}")
            return {"success": False, "error": "internal error"}

    @app.get("/api/subscription/status/{user_id}")
    @limiter.limit("15/minute")
    async def get_subscription_status(request: Request, user_id: int):
        try:
            uid = _validate_user_id(user_id)
            if not uid:
                return {"has_subscription": False, "status": "invalid", "card": None}
            return await payment_service.get_subscription_status(uid)
        except Exception as e:
            logger.error(f"get_subscription_status error: {e}")
            return {"has_subscription": False, "status": "error", "card": None}

    @app.post("/api/subscription/toggle-auto-renew")
    @limiter.limit("5/minute")
    async def toggle_auto_renew(request: Request):
        try:
            data = await request.json()
            user_id = _validate_user_id(data.get("user_id"))
            if not user_id:
                return {"success": False, "error": "invalid user_id"}
            enabled = bool(data.get("enabled", True))
            result = await payment_service.toggle_auto_renew(user_id, enabled)
            async with db.get_connection() as conn:
                await conn.execute(
                    "INSERT INTO fredi_events (user_id, event_type, event_data) VALUES ($1, $2, $3)",
                    user_id, "auto_renew_toggled", json.dumps({"enabled": enabled})
                )
            return result
        except json.JSONDecodeError:
            return {"success": False, "error": "invalid JSON"}
        except Exception as e:
            logger.error(f"toggle_auto_renew error: {e}")
            return {"success": False, "error": "internal error"}

    @app.post("/api/subscription/delete-card")
    @limiter.limit("3/minute")
    async def delete_saved_card(request: Request):
        try:
            data = await request.json()
            user_id = _validate_user_id(data.get("user_id"))
            if not user_id:
                return {"success": False, "error": "invalid user_id"}
            async with db.get_connection() as conn:
                # Требование ЮKassa: при отвязке карты платёжный токен
                # удаляется из нашей системы, а не просто деактивируется.
                await conn.execute(
                    "UPDATE fredi_payment_methods SET is_active = FALSE, payment_method_id = NULL, updated_at = NOW() WHERE user_id = $1",
                    user_id
                )
                await conn.execute(
                    "UPDATE fredi_subscriptions SET auto_renew = FALSE, updated_at = NOW() WHERE user_id = $1",
                    user_id
                )
            logger.info(f"Card deleted for user {user_id}")
            async with db.get_connection() as conn:
                await conn.execute(
                    "INSERT INTO fredi_events (user_id, event_type, event_data) VALUES ($1, $2, $3)",
                    user_id, "card_deleted", json.dumps({})
                )
            return {"success": True}
        except json.JSONDecodeError:
            return {"success": False, "error": "invalid JSON"}
        except Exception as e:
            logger.error(f"delete_card error: {e}")
            return {"success": False, "error": "internal error"}

    @app.post("/api/subscription/verify-payment")
    @limiter.limit("20/minute")
    async def verify_subscription_payment(request: Request):
        """Fallback-проверка статуса платежа после возврата с YooKassa.
        Фронт дёргает этот endpoint с payment_id, чтобы активировать
        подписку, даже если webhook от YooKassa почему-то не пришёл —
        в этом и был баг, из-за которого у клиентки списались деньги,
        а план не активировался."""
        try:
            data = await request.json()
            user_id = _validate_user_id(data.get("user_id"))
            if not user_id:
                return {"success": False, "error": "invalid user_id"}
            payment_id = (data.get("payment_id") or "").strip()
            if not payment_id or len(payment_id) > 100:
                return {"success": False, "error": "invalid payment_id"}
            result = await payment_service.verify_payment(payment_id, expected_user_id=user_id)
            return result
        except json.JSONDecodeError:
            return {"success": False, "error": "invalid JSON"}
        except Exception as e:
            logger.error(f"verify_subscription_payment error: {e}")
            return {"success": False, "error": "internal error"}

    @app.get("/api/payment/diag")
    @limiter.limit("6/minute")
    async def payment_diag(request: Request):
        """Достаёт ли бэкенд до ЮKassa (15.10.2026).

        После аварии Amvera бэкенд пересоздан в другом регионе, и платёж
        упал с пустым «Payment creation error:». Этот адрес делает один
        GET /v3/me от имени магазина и отвечает, дошёл ли запрос, за
        сколько и с каким кодом. Ключи и ответ ЮKassa наружу не отдаются.
        """
        import time as _t
        import httpx
        from payment import YOOKASSA_API_URL
        ps = payment_service
        out = {"shop_id_set": bool(ps and ps.shop_id), "secret_key_set": bool(ps and ps.secret_key)}
        if not (out["shop_id_set"] and out["secret_key_set"]):
            return out
        t0 = _t.monotonic()
        try:
            # тот же клиент, что у платежей: diag показывает, дойдёт ли платёж
            # с повтором соединения, а не одна голая попытка
            from payment import yookassa_client
            async with yookassa_client(20) as client:
                r = await client.get(f"{YOOKASSA_API_URL}/me",
                                     headers={"Authorization": ps._get_auth_header()})
            out.update(reachable=True, status=r.status_code, credentials_ok=r.status_code == 200)
        except Exception as e:  # noqa: BLE001
            out.update(reachable=False, error=type(e).__name__)
        out["ms"] = int((_t.monotonic() - t0) * 1000)
        return out

    @app.post("/api/yookassa-webhook")
    async def yookassa_webhook(request: Request):
        try:
            body_bytes = await request.body()
            if len(body_bytes) > 50000:
                return {"success": False, "error": "payload too large"}

            client_ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or request.client.host
            ip_trusted = _check_ip_trusted(client_ip)

            if not ip_trusted:
                logger.warning(f"Webhook from untrusted IP: {client_ip}")
                # In production, uncomment to block untrusted IPs:
                # return {"success": False, "error": "forbidden"}

            body = json.loads(body_bytes)
            event = body.get("event", "")
            payment_obj = body.get("object", {})
            if not event or not isinstance(payment_obj, dict):
                return {"success": False, "error": "invalid webhook format"}
            logger.info(f"YooKassa webhook: event={event}, id={payment_obj.get('id')}, ip={client_ip}, trusted={ip_trusted}")
            # Вебхук у ЮKassa один на магазин, а платежи бывают двух пород:
            # подписка Фреди и заказ комплекта. Заказ помечен в metadata и
            # уходит своему обработчику — иначе process_webhook попытается
            # активировать подписку неизвестно кому.
            metadata = payment_obj.get("metadata") or {}
            if metadata.get("type") == "shop_order":
                shop_handler = getattr(app.state, "shop_order_webhook", None)
                if shop_handler and payment_obj.get("id"):
                    await shop_handler(payment_obj["id"])
                else:
                    logger.warning("shop_order webhook, но обработчик не зарегистрирован")
                return {"success": True}
            await payment_service.process_webhook(event, payment_obj)
            return {"success": True}
        except json.JSONDecodeError:
            return {"success": False, "error": "invalid JSON"}
        except Exception as e:
            logger.error(f"yookassa_webhook error: {e}")
            return {"success": False, "error": "internal error"}

    async def subscription_renewal_scheduler():
        await asyncio.sleep(60)
        while True:
            try:
                if payment_service:
                    result = await payment_service.process_renewals()
                    logger.info(f"Subscription renewals: {result}")
            except Exception as e:
                logger.error(f"subscription_renewal_scheduler error: {e}")
            # Раньше — раз в сутки от старта сервера. Проба продлевается,
            # только когда уже истекла, поэтому при тике в 18:42 проба,
            # кончившаяся в 23:33, продлевалась на следующий день в 18:42:
            # почти сутки человек без Premium, хотя карта привязана и
            # автопродление включено (29.09.2026, четыре пробы 30.09–01.10).
            # Каждые 15 минут: повторы неудачных списаний и так не чаще
            # раза в RENEWAL_RETRY_HOURS, успешное сдвигает expires_at.
            await asyncio.sleep(RENEWAL_TICK_SECONDS)

    async def pending_payments_poller():
        """Подбирает оплаченные платежи, для которых webhook не дошёл.
        Каждые 5 минут проходит по pending-записям в fredi_payments и
        тянет их статусы из YooKassa API. Если status=succeeded —
        автоматически активирует подписку через ту же логику, что и
        webhook. Это страховка, чтобы такие истории больше не повторялись."""
        await asyncio.sleep(90)
        while True:
            try:
                if payment_service:
                    await payment_service.poll_pending_payments()
            except Exception as e:
                logger.error(f"pending_payments_poller error: {e}")
            await asyncio.sleep(300)

    @app.post("/api/admin/subscription/{user_id}/expires")
    async def admin_set_subscription_expiry(user_id: int, request: Request):
        """Поправить срок подписки руками — только по слову владельца.

        01.10.2026: продление …4673 за 690 ₽ из-за гонки с webhook (#711)
        легло на 60 дней, до 30.11. Владелец: «урежь» — до 31.10, ровно
        месяц от списания. Тело: {"expires_at": ISO-время, "reason": "…"}.
        Срок можно только сократить и не раньше текущего момента: ручка
        не дарит доступ и не обрывает уже оплаченный."""
        _check_admin(request.headers.get("X-Admin-Token")
                     or request.headers.get("x-admin-token"))
        body = await request.json()
        reason = str(body.get("reason") or "").strip()
        try:
            new_exp = datetime.fromisoformat(str(body.get("expires_at")))
            if new_exp.tzinfo is None:
                new_exp = new_exp.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return {"ok": False, "error": "expires_at: нужна дата ISO"}
        if not reason:
            return {"ok": False, "error": "reason обязателен"}
        async with db.get_connection() as conn:
            cur = await conn.fetchval(
                "SELECT expires_at FROM fredi_subscriptions WHERE user_id = $1", user_id)
            if cur is None:
                return {"ok": False, "error": "подписки нет"}
            if new_exp >= cur:
                return {"ok": False, "error": "срок можно только сократить", "expires_at": str(cur)}
            if new_exp <= datetime.now(timezone.utc):
                return {"ok": False, "error": "новый срок уже в прошлом", "expires_at": str(cur)}
            await conn.execute(
                "UPDATE fredi_subscriptions SET expires_at = $2, updated_at = NOW() WHERE user_id = $1",
                user_id, new_exp)
        logger.warning(f"admin: срок подписки …{str(user_id)[-4:]} {cur} → {new_exp}: {reason}")
        try:
            from analytics_routes import log_server_event
            await log_server_event(user_id, "subscription_expiry_fixed", {
                "from": str(cur), "to": new_exp.isoformat(), "reason": reason[:200]})
        except Exception:
            pass
        return {"ok": True, "from": str(cur), "to": str(new_exp)}

    @app.get("/api/admin/payment/{payment_id}")
    async def admin_payment_details(payment_id: str, request: Request):
        """Почему платёж не прошёл — ответ ЮKassa без данных карты.

        01.10.2026: с 30.09 три попытки купить пробу подряд — canceled,
        до этого из семи прошли пять. Причина отмены (cancellation_details:
        3DS не пройден, банк отклонил, человек ушёл со страницы) видна
        только в кабинете ЮKassa. Здесь — статус, причина, тип способа
        оплаты, банк-эмитент и страна; номера карты нет."""
        _check_admin(request.headers.get("X-Admin-Token")
                     or request.headers.get("x-admin-token"))
        if not payment_service:
            return {"ok": False, "error": "payment service off"}
        p = await payment_service._fetch_payment(payment_id)
        if not p:
            return {"ok": False, "error": "not found"}
        pm = p.get("payment_method") or {}
        card = pm.get("card") or {}
        return {
            "ok": True,
            "status": p.get("status"),
            "paid": p.get("paid"),
            "amount": (p.get("amount") or {}).get("value"),
            "created_at": p.get("created_at"),
            "expires_at": p.get("expires_at"),
            "cancellation_details": p.get("cancellation_details"),
            "payment_method": {"type": pm.get("type"), "saved": pm.get("saved"),
                               "card_type": card.get("card_type"),
                               "issuer_country": card.get("issuer_country"),
                               "issuer_name": card.get("issuer_name")},
            "confirmation_type": (p.get("confirmation") or {}).get("type"),
            "authorization_details": {k: v for k, v in (p.get("authorization_details") or {}).items()
                                      if k in ("three_d_secure",)},
            "plan": (p.get("metadata") or {}).get("plan"),
            "test": p.get("test"),
        }

    @app.get("/api/admin/renewals")
    async def admin_renewals(request: Request):
        """Состояние автопродлений: кто на подходе, чем кончилась попытка.

        30.09.2026: проба кончилась в 23:33, продления не случилось, а
        увидеть причину было негде — renewal_last_error и повторные
        платежи жили только в базе и в логе контейнера. Без почт и
        имён: хвост id, тариф, сроки, попытки, ошибка, статус списаний."""
        _check_admin(request.headers.get("X-Admin-Token")
                     or request.headers.get("x-admin-token"))
        async with db.get_connection() as conn:
            subs = await conn.fetch("""
                SELECT s.user_id, s.plan, s.status, s.expires_at, s.auto_renew,
                       COALESCE(s.renewal_attempts, 0) AS renewal_attempts,
                       s.renewal_last_attempt_at, s.renewal_last_error,
                       EXISTS (SELECT 1 FROM fredi_payment_methods pm
                               WHERE pm.user_id = s.user_id AND pm.is_active = TRUE) AS has_card
                FROM fredi_subscriptions s
                WHERE s.auto_renew = TRUE
                  -- повторы идут без срока (01.10.2026), поэтому окно назад длинное
                  AND s.expires_at BETWEEN NOW() - INTERVAL '60 days' AND NOW() + INTERVAL '3 days'
                ORDER BY s.expires_at
            """)
            pays = await conn.fetch("""
                SELECT user_id, yookassa_id, amount, status, created_at
                FROM fredi_payments
                WHERE payment_type = 'subscription_recurring'
                  AND created_at > NOW() - INTERVAL '5 days'
                ORDER BY created_at DESC
            """)
        by_user = {}
        for p in pays:
            by_user.setdefault(p["user_id"], []).append({
                "payment_id": p["yookassa_id"], "amount": float(p["amount"] or 0),
                "status": p["status"], "at": str(p["created_at"])})
        return {
            "now": str(datetime.now(timezone.utc)),
            "subscriptions": [{
                "user": "…" + str(s["user_id"])[-4:],
                "plan": s["plan"], "db_status": s["status"],
                "expires_at": str(s["expires_at"]), "auto_renew": s["auto_renew"],
                "has_card": s["has_card"],
                "attempts": s["renewal_attempts"],
                "last_attempt_at": str(s["renewal_last_attempt_at"]) if s["renewal_last_attempt_at"] else None,
                "last_error": s["renewal_last_error"],
                "recurring_payments": by_user.get(s["user_id"], []),
            } for s in subs],
        }

    @app.get("/api/admin/users-premium")
    @limiter.limit("30/minute")
    async def admin_users_with_premium(request: Request):
        """Расширенный список последних пользователей с пометкой premium.
        Фронт админки (admin.js) дёргает этот endpoint, чтобы показать
        значок ⭐ PRO у тех, кто оплатил подписку. Делается через JOIN с
        fredi_subscriptions, чтобы не править main.py.

        28.09.2026: ручка отвечала без токена. Сейчас она падает на запросе
        и отдаёт только «internal error», но после починки отдала бы любому
        почты и статусы подписок последних 30 человек. Закрыта X-Admin-Token,
        как остальные админ-ручки; проверка стоит до try, чтобы 401 не
        превращался в общий ответ об ошибке."""
        _check_admin(request.headers.get("X-Admin-Token")
                     or request.headers.get("x-admin-token"))
        try:
            async with db.get_connection() as conn:
                rows = await conn.fetch("""
                    SELECT u.user_id, u.username, u.first_name, u.email,
                           u.last_activity, u.created_at,
                           s.status AS sub_status,
                           s.expires_at AS sub_expires_at,
                           s.auto_renew AS sub_auto_renew
                    FROM fredi_users u
                    LEFT JOIN fredi_subscriptions s ON s.user_id = u.user_id
                    ORDER BY u.last_activity DESC NULLS LAST
                    LIMIT 30
                """)
            from datetime import datetime as _dt
            users = []
            now_utc = _dt.utcnow()
            for r in rows:
                sub_expires = r['sub_expires_at']
                is_premium = bool(
                    r['sub_status'] == 'active'
                    and sub_expires is not None
                    and sub_expires > now_utc
                )
                users.append({
                    'user_id': r['user_id'],
                    'username': r['username'],
                    'first_name': r['first_name'],
                    'email': r['email'],
                    'last_activity': r['last_activity'].isoformat() if r['last_activity'] else '',
                    'created_at': r['created_at'].isoformat() if r['created_at'] else '',
                    'is_premium': is_premium,
                    'subscription_expires_at': sub_expires.isoformat() if sub_expires else None,
                    'subscription_auto_renew': bool(r['sub_auto_renew']) if r['sub_auto_renew'] is not None else None,
                })
            return {"success": True, "users": users}
        except Exception as e:
            logger.error(f"admin_users_with_premium error: {e}")
            return {"success": False, "error": "internal error"}

    @app.get("/api/admin/user-contacts/{user_id}")
    @limiter.limit("30/minute")
    async def admin_user_contacts(request: Request, user_id: int):
        """Возвращает все каналы доставки уведомлений конкретного юзера:
        email, привязки Telegram/MAX, наличие web-push подписки. Нужен,
        чтобы понять, дойдёт ли до юзера автоматическое сообщение об
        активации подписки (см. services/subscription_notify.py)."""
        try:
            uid = _validate_user_id(user_id)
            if not uid:
                return {"success": False, "error": "invalid user_id"}
            email = None
            phone = None
            first_name = None
            messenger_links = []
            push_count = 0
            sub_status = None
            sub_expires = None
            try:
                async with db.get_connection() as conn:
                    u = await conn.fetchrow(
                        "SELECT email, phone, first_name FROM fredi_users WHERE user_id = $1",
                        uid,
                    )
                    if u:
                        email = (u.get("email") or "").strip() or None
                        phone = (u.get("phone") or "").strip() or None
                        first_name = (u.get("first_name") or "").strip() or None
                    ml = await conn.fetch(
                        "SELECT platform, chat_id, username, is_active, linked_at "
                        "FROM fredi_messenger_links WHERE user_id = $1",
                        uid,
                    )
                    for r in ml:
                        messenger_links.append({
                            "platform": r["platform"],
                            "chat_id": str(r["chat_id"]) if r["chat_id"] is not None else None,
                            "username": r["username"],
                            "is_active": bool(r["is_active"]),
                            "linked_at": r["linked_at"].isoformat() if r["linked_at"] else None,
                        })
                    try:
                        push_count = await conn.fetchval(
                            "SELECT COUNT(*) FROM fredi_push_subscriptions "
                            "WHERE user_id = $1 AND is_active = TRUE",
                            uid,
                        ) or 0
                    except Exception:
                        push_count = 0
                    s = await conn.fetchrow(
                        "SELECT status, expires_at FROM fredi_subscriptions WHERE user_id = $1",
                        uid,
                    )
                    if s:
                        sub_status = s["status"]
                        sub_expires = s["expires_at"].isoformat() if s["expires_at"] else None
            except Exception as e:
                logger.error(f"admin_user_contacts db error: {e}")
                return {"success": False, "error": "db error"}

            return {
                "success": True,
                "user_id": uid,
                "first_name": first_name,
                "email": email,
                "phone": phone,
                "messenger_links": messenger_links,
                "active_telegram": any(
                    l["platform"] == "telegram" and l["is_active"] for l in messenger_links
                ),
                "active_max": any(
                    l["platform"] == "max" and l["is_active"] for l in messenger_links
                ),
                "push_subscriptions": int(push_count),
                "subscription_status": sub_status,
                "subscription_expires_at": sub_expires,
                "can_notify": bool(
                    email
                    or any(l["is_active"] for l in messenger_links)
                    or push_count
                ),
            }
        except Exception as e:
            logger.error(f"admin_user_contacts error: {e}")
            return {"success": False, "error": "internal error"}

    @app.post("/api/admin/transfer-subscription")
    @limiter.limit("10/minute")
    async def admin_transfer_subscription(request: Request):
        """Переносит оплаченную подписку с одного user_id на другой.

        Зачем. Человек платит с одного идентификатора, а в кабинет
        заходит с другим (localStorage почистился, второй браузер,
        случайная вторая регистрация) — и видит «подписки нет», хотя
        чек пришёл. 08.09.2026 так случилось с первой же оплатой
        пробной недели. Починка входа лечит будущее, но у уже
        заплативших подписка остаётся на старом id, и вернуть её нечем:
        руками в базу никто не ходит, а merge-anon отказывается
        работать, когда у донора есть email.

        Переносит всё, что делает подписку подпиской: саму запись,
        привязанную карту (иначе автопродление спишет деньги в пользу
        аккаунта, которым не пользуются) и историю платежей.

        Защита — X-Admin-Token, как у остальных админ-ручек.
        """
        try:
            _check_admin(request.headers.get("X-Admin-Token")
                         or request.headers.get("x-admin-token"))
            try:
                body = await request.json()
            except Exception:
                body = {}
            src = _validate_user_id(body.get("from_user_id"))
            dst = _validate_user_id(body.get("to_user_id"))
            if not src or not dst:
                return {"success": False, "error": "invalid user_id"}
            if src == dst:
                return {"success": False, "error": "same user_id"}

            async with db.get_connection() as conn:
                async with conn.transaction():
                    sub = await conn.fetchrow(
                        "SELECT status, plan, started_at, expires_at, auto_renew "
                        "FROM fredi_subscriptions WHERE user_id = $1", src)
                    if not sub:
                        return {"success": False, "error": "source_has_no_subscription"}

                    # Чужую живую подписку не затираем: если у получателя
                    # уже есть действующая — это не тот случай, для
                    # которого ручка сделана, и разбираться нужно руками.
                    dst_sub = await conn.fetchrow(
                        "SELECT status, expires_at FROM fredi_subscriptions WHERE user_id = $1", dst)
                    if dst_sub and dst_sub["status"] == "active" \
                            and dst_sub["expires_at"] is not None \
                            and dst_sub["expires_at"] > datetime.now(timezone.utc):
                        return {"success": False, "error": "target_already_active",
                                "target_expires_at": dst_sub["expires_at"].isoformat()}

                    # user_id в обеих таблицах UNIQUE, поэтому мёртвую
                    # запись получателя сначала убираем, потом переносим.
                    if dst_sub:
                        await conn.execute(
                            "DELETE FROM fredi_subscriptions WHERE user_id = $1", dst)
                    await conn.execute(
                        "UPDATE fredi_subscriptions SET user_id = $1, updated_at = NOW() "
                        "WHERE user_id = $2", dst, src)

                    card = await conn.fetchrow(
                        "SELECT payment_method_id, card_last4, card_type "
                        "FROM fredi_payment_methods WHERE user_id = $1", src)
                    if card:
                        await conn.execute(
                            "DELETE FROM fredi_payment_methods WHERE user_id = $1", dst)
                        await conn.execute(
                            "UPDATE fredi_payment_methods SET user_id = $1, updated_at = NOW() "
                            "WHERE user_id = $2", dst, src)

                    moved = await conn.execute(
                        "UPDATE fredi_payments SET user_id = $1, updated_at = NOW() "
                        "WHERE user_id = $2", dst, src)
                    try:
                        payments_moved = int(str(moved).split()[-1])
                    except Exception:
                        payments_moved = 0

            logger.info(f"💳 transfer-subscription: {src} → {dst} "
                        f"plan={sub['plan']} expires={sub['expires_at']} "
                        f"card={'yes' if card else 'no'} payments={payments_moved}")
            return {
                "success": True,
                "from_user_id": src,
                "to_user_id": dst,
                "status": sub["status"],
                "plan": sub["plan"],
                "expires_at": sub["expires_at"].isoformat() if sub["expires_at"] else None,
                "auto_renew": bool(sub["auto_renew"]),
                "card_moved": bool(card),
                "payments_moved": payments_moved,
            }
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"admin_transfer_subscription error: {e}")
            return {"success": False, "error": "internal error"}

    @app.post("/api/admin/restore-subscriptions")
    @limiter.limit("5/minute")
    async def admin_restore_subscriptions(request: Request):
        """Собирает подписки заново из оплаченных платежей ЮKassa.

        24.10.2026 база слетела вместе со всеми подписками. Ручка забирает
        из кассы платежи с даты since, считает по ним сроки (plan_restore)
        и без apply только показывает, что будет восстановлено. С
        "apply": true — записывает. Повторный запуск безопасен: платежи
        вставляются по yookassa_id, более длинная подписка не укорачивается.

        Тело: {"since": "2026-08-01", "extend_days": 0, "apply": false}.
        Защита — X-Admin-Token.
        """
        _check_admin(request.headers.get("X-Admin-Token")
                     or request.headers.get("x-admin-token"))
        try:
            body = await request.json()
        except Exception:
            body = {}
        body = body or {}
        try:
            since = datetime.fromisoformat(str(body.get("since") or "2026-08-01")).replace(tzinfo=timezone.utc)
            extend_days = min(60, max(0, int(body.get("extend_days") or 0)))
        except (TypeError, ValueError):
            return {"success": False, "error": "bad since / extend_days"}
        try:
            payments = await payment_service.list_succeeded_payments(since)
        except Exception as e:
            logger.error(f"restore-subscriptions: касса не ответила: {e}")
            return {"success": False, "error": f"yookassa: {e}"}
        now = datetime.now(timezone.utc)
        plan = plan_restore(payments, now, extend_days)
        result = None
        if body.get("apply"):
            result = await payment_service.apply_restore(plan)
        return {
            "success": True,
            "applied": bool(body.get("apply")),
            "payments_seen": len(payments),
            "skipped_not_subscription": plan["skipped"],
            "subscriptions": [{
                "user_id": s["user_id"], "plan": s["plan"],
                "payments": len(s["payments"]), "total_rub": s["total"],
                "started_at": s["started_at"].isoformat() if s["started_at"] else None,
                "expires_at": s["expires_at"].isoformat(),
                "active": s["active"], "card": bool(s["card"]),
            } for s in plan["subscriptions"]],
            "active_count": sum(1 for s in plan["subscriptions"] if s["active"]),
            "token_packs": plan["tokens"],
            "result": result,
        }

    return init_payment_tables, subscription_renewal_scheduler
