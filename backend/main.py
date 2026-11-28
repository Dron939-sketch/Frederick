#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Фреди - Виртуальный психолог
Асинхронный API сервер на FastAPI
Версия 3.2 - Исправлены баги аудита:
  1. Добавлен /api/ai/generate
  2. История диалога загружается перед get_mode()
  3. BasicMode.message_counter передаётся через context
  4. weather 'temp' → 'temperature' (в get_context_string через context_obj)

Build marker: голос — посегментный TTS-стрим (буферизация токен-дельт
в предложения в WS-эндпоинте). Строка нужна для форс-редеплоя Amvera.
"""

import os
import sys
import asyncio
from free_tier import session_history, return_context, ANON_MEMORY_DAYS
import logging
import time
import json
import hashlib
import math
import random
import base64
import re
from datetime import datetime, timedelta, date, timezone
from contextlib import asynccontextmanager
from typing import Optional, Dict, Any, List, Union, Tuple
import signal
import traceback

from fastapi import FastAPI, Request, HTTPException, Depends, File, UploadFile, Form, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, FileResponse, Response, StreamingResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from pydantic import BaseModel, Field
import uvicorn
from services.voice_service import VoiceService, normalize_tts_text
from services.freddy_service import get_freddy_service

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

from db import Database
from cache import RedisCache
from services.ai_service import (AIService, TECH_FAIL_REPLY, is_tech_fail,
                                tech_fail_reply, is_thought_fallback,
                                profile_looks_complete)
import premium_gate
from services.weather_service import WeatherService
from services.weekend_planner import WeekendPlanner
from repositories.user_repo import UserRepository
from repositories.context_repo import ContextRepository
from repositories.message_repo import MessageRepository
from confinement.confinement_model import ConfinementModel9 as ConfinementModel
from confinement.loop_analyzer import LoopAnalyzer, create_analyzer_from_model_data
from confinement.key_confinement import KeyConfinementDetector
from confinement.intervention_library import InterventionLibrary
from confinement.question_analyzer import QuestionContextAnalyzer, create_analyzer_from_user_data
from hypno.hypno_module import HypnoOrchestrator
from hypno.therapeutic_tales import TherapeuticTales
from payment_routes import register_payment_routes
from bot_routes import register_bot_routes
from auth_routes import create_auth_router
from email_service import EmailService
from analytics_routes import register_analytics_routes, log_server_event
from skill_plan_routes import register_skill_plan_routes
from test_routes import register_test_routes
from modes.base_mode import BaseMode
from modes.coach import CoachMode
from modes.psychologist import PsychologistMode
from modes.trainer import TrainerMode
from modes import get_mode


# ===== Многоавторская архитектура психолога: персистенция метода между запросами =====
def _merge_psychologist_state(user_data: dict, context_obj: dict) -> None:
    """Подмешивает сохранённый state многоавторского психолога в user_data."""
    psy = (context_obj or {}).get("psychologist_state") or {}
    user_data["current_method_code"] = psy.get("current_method_code")
    user_data["method_changes_count"] = int(psy.get("method_changes_count", 0) or 0)
    user_data["method_selected_at"] = psy.get("method_selected_at")


async def _save_psychologist_state(user_id, context_obj: dict, mode_instance, mode_name: str) -> None:
    """После работы режима психолога — сохраняет current_method_code/changes_count/selected_at в БД."""
    if mode_name != "psychologist" or mode_instance is None:
        return
    msa = getattr(mode_instance, "method_selected_at", None)
    if hasattr(msa, "isoformat"):
        msa = msa.isoformat()
    state = {
        "current_method_code": getattr(mode_instance, "current_method_code", None),
        "method_changes_count": int(getattr(mode_instance, "method_changes_count", 0) or 0),
        "method_selected_at": msa,
    }
    if context_obj is None:
        context_obj = {}
    context_obj["psychologist_state"] = state
    try:
        await context_repo.save(user_id, context_obj)
    except Exception as e:
        logger.warning(f"Failed to persist psychologist_state for user {user_id}: {e}")

from utils import (
    get_theoretical_path,
    generate_life_context_questions,
    generate_goal_context_questions,
    calculate_feasibility,
    parse_life_context_answers,
    parse_goal_context_answers,
    get_goal_difficulty,
    get_goal_time_estimate,
    save_feasibility_result,
    get_weekend_planner as get_utils_weekend_planner
)
# AI-powered morning messages (а не пустышка из utils)
from morning_messages import MorningMessageManager
from formatters import bold, italic, clean_text_for_safe_display, format_profile_text, format_psychologist_text
from profiles import VECTORS, LEVEL_PROFILES, STAGE_1_FEEDBACK, STAGE_2_FEEDBACK, STAGE_3_FEEDBACK, DILTS_LEVELS, FALLBACK_ANALYSIS

# ============================================
# ГЛОБАЛЬНЫЕ ОБЪЕКТЫ
# ============================================
db: Optional[Database] = None
cache: Optional[RedisCache] = None
ai_service: Optional[AIService] = None
voice_service: Optional[VoiceService] = None
weather_service: Optional[WeatherService] = None
user_repo: Optional[UserRepository] = None
context_repo: Optional[ContextRepository] = None
message_repo: Optional[MessageRepository] = None


def _days_since_msk(ts) -> int:
    """Сколько календарных дней (по Москве) прошло с ts; None — сегодня."""
    if ts is None:
        return 0
    msk = timezone(timedelta(hours=3))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(msk).date() - ts.astimezone(msk).date()).days)


async def _invite_ctx_safe(user_id) -> dict:
    """Флаги приглашения второго человека для промпта (invite_routes).
    Любая ошибка — пустой словарь: разговор важнее учёта."""
    try:
        from invite_routes import invite_flags
        return await invite_flags(db, user_id)
    except Exception as _e:
        logger.debug(f"invite flags skip: {_e}")
        return {}


async def _session_meta(user_id) -> dict:
    """Сколько реплик человек написал в текущем разговоре и есть ли у
    него аккаунт. Нужно BasicMode для ритуала завершения: после пятой
    реплики подряд Фреди подводит итог и зовёт продолжить завтра, а
    анониму называет причину завести аккаунт. История в user_data —
    без времени и обрезана десятью сообщениями, поэтому считаем в базе:
    разговор — реплики с разрывом меньше 40 минут."""
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT (u.email IS NOT NULL AND u.email <> '') AS registered, "
                "       (SELECT COUNT(*) FROM fredi_messages m "
                "         WHERE m.user_id = u.user_id AND m.role = 'user' "
                "           AND m.created_at > NOW() - INTERVAL '40 minutes') AS turns, "
                "       (SELECT MIN(m.created_at) FROM fredi_messages m "
                "         WHERE m.user_id = u.user_id AND m.role = 'user') AS first_seen "
                "FROM fredi_users u WHERE u.user_id = $1", int(user_id))
        meta = {}
        if row:
            meta = {"session_turns": int(row["turns"] or 0), "is_registered": bool(row["registered"])}
            # Сколько дней человек здесь — по московскому календарю. История
            # в промпте идёт без дат, и модель досочиняла сроки: 28.09 в
            # разговоре длиной 18 минут — «ты уже второй день», «три дня
            # назад», «уже неделю». Нет первой реплики — значит, первая сейчас.
            meta["first_seen_days"] = _days_since_msk(row["first_seen"])
        # Сколько бесплатных минут осталось — чтобы Фреди сам, в самом
        # разговоре, за пару минут до стены сказал, что будет дальше.
        # 18.09.2026, по выгрузке 11–17.09: в 1348 ответах подписка
        # упомянута 13 раз, и все 13 — робот-замок. Стена прерывает на
        # полуслове (28 обрывов на 8–11 минуте, все без аккаунта), а
        # предупреждает о ней только тост в углу. Числа берём из статуса
        # счётчика, не вписываем руками: лимиты меняются.
        try:
            from meter_routes import subscription_meter as _m
            if _m is not None:
                st = await _m.get_user_status(int(user_id)) or {}
                meta["is_premium"] = bool(st.get("is_premium"))
                meta["remaining_minutes"] = st.get("remaining_today_minutes")
                meta["limit_minutes"] = st.get("limit_minutes")
                meta["registered_limit_minutes"] = st.get("registered_limit_minutes")
        except Exception as e:
            logger.debug(f"_session_meta meter skip: {e}")
        return meta
    except Exception as e:
        logger.debug(f"_session_meta skip: {e}")
    return {}
hypno: Optional[HypnoOrchestrator] = None
tales: Optional[TherapeuticTales] = None
intervention_lib: Optional[InterventionLibrary] = None
morning_manager: Optional[MorningMessageManager] = None
push_service = None
weekend_planner: Optional[WeekendPlanner] = None
email_service = None

# ============================================
# VOICE CONNECTION MANAGER
# ============================================

class VoiceConnectionManager:
    def __init__(self):
        self.active_connections: Dict[Any, WebSocket] = {}
        self.speaking_tasks: Dict[Any, asyncio.Task] = {}

    async def connect(self, user_id: Any, websocket: WebSocket):
        self.active_connections[user_id] = websocket
        logger.info(f"🔊 Voice WS connected for user {user_id}")

    def disconnect(self, user_id: Any):
        if user_id in self.active_connections:
            del self.active_connections[user_id]
        if user_id in self.speaking_tasks:
            task = self.speaking_tasks.pop(user_id, None)
            if task and not task.done():
                task.cancel()
        logger.info(f"🔊 Voice WS disconnected for user {user_id}")

    async def send_audio(self, user_id: Any, audio_base64: str, is_final: bool = True):
        if user_id in self.active_connections:
            try:
                await self.active_connections[user_id].send_json({
                    "type": "audio", "data": audio_base64, "is_final": is_final
                })
            except Exception as e:
                logger.error(f"Error sending audio to {user_id}: {e}")

    async def send_text(self, user_id: Any, text: str):
        if user_id in self.active_connections:
            try:
                await self.active_connections[user_id].send_json({"type": "text", "data": text})
            except Exception as e:
                logger.error(f"Error sending text to {user_id}: {e}")

    async def send_status(self, user_id: Any, status: str):
        if user_id in self.active_connections:
            try:
                await self.active_connections[user_id].send_json({"type": "status", "status": status})
            except Exception as e:
                logger.error(f"Error sending status to {user_id}: {e}")

    async def send_error(self, user_id: Any, error: str):
        if user_id in self.active_connections:
            try:
                await self.active_connections[user_id].send_json({"type": "error", "error": error})
            except Exception as e:
                logger.error(f"Error sending error to {user_id}: {e}")

voice_manager: Optional[VoiceConnectionManager] = None

# ============================================
# RATE LIMITING
# ============================================
def _real_client_ip(request):
    """Ключ rate-limit — настоящий клиентский IP, а не адрес прокси.

    За прокси Амверы request.client.host — внутренний адрес балансера,
    один на всех (в логах 01.09 это 10.112.222.11): slowapi складывал
    ВСЕХ посетителей в одно ведро, и один активный браузер выжигал
    лимит verify-payment всему миру — проверено с двух разных сетей.
    Настоящий адрес приходит первым в X-Forwarded-For.
    """
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return xff or get_remote_address(request)


limiter = Limiter(key_func=_real_client_ip)

# ============================================
# MODELS (Pydantic)
# ============================================
class SaveContextRequest(BaseModel):
    user_id: int
    context: Dict[str, Any]

class SaveProfileRequest(BaseModel):
    user_id: int
    profile: Dict[str, Any]

class ChatRequest(BaseModel):
    user_id: int
    message: str
    mode: str = "psychologist"

class ChatResponse(BaseModel):
    success: bool
    response: str
    mode_used: Optional[str] = None
    reflection: Optional[str] = None
    action: Optional[str] = None

class VoiceProcessResponse(BaseModel):
    success: bool
    recognized_text: Optional[str] = None
    answer: Optional[str] = None
    audio_base64: Optional[str] = None
    audio_mime: Optional[str] = None
    error: Optional[str] = None
    action: Optional[str] = None

class HealthResponse(BaseModel):
    status: str
    timestamp: str
    services: Dict[str, Any]
    # Снаружи не отличить «сборка ещё идёт» от «сборка упала, прод на старой
    # версии»: 26.09 два мержа подряд, и через час подарок всё ещё отдавал
    # два вложения вместо трёх. build — время файлов в образе (COPY хранит
    # mtime чекаута, то есть время сборки), started — старт процесса.
    build: Optional[str] = None
    started: Optional[str] = None
    database_error: Optional[str] = None

class MorningMessageRequest(BaseModel):
    user_id: int
    day: int = 1

class WeekendIdeasRequest(BaseModel):
    user_id: int
    city: Optional[str] = None

# ФИХ 1: Pydantic-модель для /api/ai/generate
class PushSubscribeRequest(BaseModel):
    user_id: int
    subscription: Dict[str, Any]

class PushSendRequest(BaseModel):
    user_id: int
    title: str
    body: str
    url: str = "/"

class AIGenerateRequest(BaseModel):
    user_id: int
    prompt: str
    max_tokens: int = 1000
    temperature: float = 0.7

# ============================================
# LIFESPAN
# ============================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    global db, cache, ai_service, voice_service, weather_service
    global user_repo, context_repo, message_repo
    global hypno, tales, intervention_lib
    global morning_manager, weekend_planner
    global voice_manager

    logger.info("=" * 60)
    logger.info("🚀 ЗАПУСК ПРИЛОЖЕНИЯ ФРЕДИ v3.2")
    logger.info("=" * 60)

    try:
        logger.info("📦 Подключение к PostgreSQL...")
        db = Database()
        import os
        # Раньше здесь печаталась вся строка подключения — вместе с паролем
        # базы, в каждый лог запуска (убрано 21.10.2026). Для отладки хватает
        # хоста и имени базы: по ним видно, к какой базе подключился сервер.
        try:
            from urllib.parse import urlsplit as _us
            _u = _us(os.environ.get('DATABASE_URL') or '')
            print(f"[DEBUG] DATABASE: host={_u.hostname or 'NOT_SET'} db={(_u.path or '').lstrip('/') or '-'}", flush=True)
        except Exception:
            pass
        await db.connect()
        logger.info("✅ PostgreSQL подключена")

        # Idempotent migration: persist psychologist multi-author state
        try:
            async with db.get_connection() as _conn:
                await _conn.execute(
                    "ALTER TABLE fredi_user_contexts "
                    "ADD COLUMN IF NOT EXISTS psychologist_state JSONB"
                )
            logger.info("✅ fredi_user_contexts.psychologist_state column ensured")
        except Exception as _e:
            logger.warning(f"⚠️ Could not ensure psychologist_state column: {_e}")

        logger.info("📦 Подключение к Redis...")
        cache = RedisCache()
        await cache.connect()
        if cache.is_connected:
            logger.info("✅ Redis подключен")
        else:
            logger.warning("⚠️ Redis не подключен (работаем без кэша)")

        logger.info("📦 Инициализация репозиториев...")
        user_repo = UserRepository(db, cache)
        context_repo = ContextRepository(db, cache)
        message_repo = MessageRepository(db, cache)
        logger.info("✅ Репозитории готовы")

        logger.info("📦 Инициализация сервисов...")
        ai_service = AIService(cache)
        voice_service = VoiceService()
        weather_service = WeatherService(cache)
        weekend_planner = WeekendPlanner(ai_service)
        logger.info("✅ Сервисы готовы")

        logger.info("📦 Инициализация гипнотических модулей...")
        hypno = HypnoOrchestrator()
        tales = TherapeuticTales()
        intervention_lib = InterventionLibrary()
        logger.info("✅ Гипнотические модули готовы")

        logger.info("📦 Инициализация утилит...")
        morning_manager = MorningMessageManager(ai_service)
        logger.info("✅ Утилиты готовы")

        voice_manager = VoiceConnectionManager()

        # Push-уведомления
        from services.push_service import PushService
        global push_service
        push_service = PushService(db)
        logger.info("✅ PushService готов")
        logger.info("✅ VoiceConnectionManager готов")

        logger.info("📦 Проверка и создание таблиц...")
        await init_database_tables()
        _pay_init, _pay_scheduler = register_payment_routes(app, db, limiter)
        await _pay_init()
        _setup_bots = register_bot_routes(app, db)
        await _setup_bots()
        global email_service
        email_service = EmailService()
        app.include_router(create_auth_router(db, limiter, email_service))
        _init_analytics = register_analytics_routes(app, db)
        await _init_analytics()
        _init_skill_plan = register_skill_plan_routes(app, db, limiter)
        await _init_skill_plan()
        _init_test = register_test_routes(app, db, limiter)
        await _init_test()
        from blog_tts_routes import register_blog_tts_routes
        register_blog_tts_routes(app, limiter)
        # Замок Лектория: лекции 2–10 новых курсов — по подписке.
        from lektorij_lock import register_lektorij_lock_routes
        register_lektorij_lock_routes(app, limiter)
        # Таблицы токенов чата /chat/ — при старте, а не первым запросом.
        try:
            import tokens as _tok
            async with db.get_connection() as _c:
                await _tok.ensure_schema(_c)
        except Exception as e:
            logger.error(f"tokens schema init failed: {e}")

        # Живой счётчик Лектория: токен Метрики даёт доступ ко всей
        # статистике сайта, поэтому в браузер он не попадает — наружу
        # уходит одно число.
        from metrika_routes import register_metrika_routes
        register_metrika_routes(app, limiter)

        # Видео-озвучка Лектория (голос Фреди, admin-гейт). Источник правды по
        # озвучке для видео-«завода» (репо 999): ключ Fish не покидает сервер.
        from video_tts_routes import register_video_tts_routes
        register_video_tts_routes(app, limiter)

        from waitlist_routes import register_waitlist_routes
        _init_waitlist = register_waitlist_routes(app, db, limiter)
        await _init_waitlist()
        # Курс из «Скоро» вышел — письмо записавшимся (admin-гейт, одно на заявку).
        from waitlist_notify import register_waitlist_notify_routes
        register_waitlist_notify_routes(app, db, lambda: email_service)

        # «Связаться с разработчиком» из настроек: в базу + Telegram владельцу.
        from feedback_routes import register_feedback_routes
        _init_feedback = register_feedback_routes(app, db, limiter)
        await _init_feedback()

        # Приглашение второго человека в разговор (04.10.2026, как в
        # семейной терапии): ссылки, их учёт и флаги для промпта.
        from invite_routes import register_invite_routes
        _init_invites = register_invite_routes(app, db, limiter)
        await _init_invites()

        # Продажа комплекта напрямую: форма с адресом ПВЗ СДЭК и оплата.
        # Регистрируется после feedback_routes — берёт оттуда доставку
        # заказов владельцу (Telegram, а если он не настроен — почта).
        from order_routes import register_order_routes
        _init_orders = register_order_routes(app, db, limiter)
        await _init_orders()

        # Reengagement (Phase 1 + полу-автомат). Подключаем routes
        # (публичные + админские) + bg-scheduler. EmailService getter
        # — лямбда, чтобы admin-эндпоинты и шедулер всегда брали
        # актуальный экземпляр (на случай переинициализации).
        try:
            from reengagement_routes import register_reengagement_routes
            register_reengagement_routes(app, db, lambda: email_service)
            from services.reengagement import reengagement_scheduler
            background_tasks_extra_reeng = asyncio.create_task(
                reengagement_scheduler(db, lambda: email_service, lambda: push_service)
            )
        except Exception as e:
            logger.warning(f"reengagement init failed: {e}")
            background_tasks_extra_reeng = None

        # Оплаты — владельцу в MAX (owner_notify.py): ссылка привязки и
        # проверка — под X-Admin-Token. Своим try: сбой не трогает остальное.
        try:
            from owner_notify import register_owner_notify_routes
            _init_owner = register_owner_notify_routes(app, db)
            await _init_owner()
        except Exception as e:
            logger.error(f"owner_notify init failed: {e}", exc_info=True)

        # Подарок подписчикам — сборники «Три пути» письмом; только руками
        # из админки, под X-Admin-Token (gift_mail.py). Своим try: сбой
        # здесь не должен ронять планировщик напоминаний выше, и наоборот.
        # Ошибка — в лог уровнем error: warning в потоке старта не виден.
        try:
            from gift_mail import register_gift_mail_routes
            register_gift_mail_routes(app, db, lambda: email_service)
            app.state.gift_mail_ready = True
        except Exception as e:
            logger.error(f"gift_mail init failed: {e}", exc_info=True)
            app.state.gift_mail_ready = False

        # «Семь дней по теме» — план из лекций Лектория после разговора
        # (week_plan_routes.py). Пишет в fredi_skill_plans и живёт на трубах
        # плана навыка. Своим try по той же причине, что и подарок выше.
        try:
            from week_plan_routes import register_week_plan_routes
            register_week_plan_routes(app, db, lambda: ai_service, limiter)
            app.state.week_plan_ready = True
        except Exception as e:
            logger.error(f"week_plan init failed: {e}", exc_info=True)
            app.state.week_plan_ready = False

        # Подключаем учёт расходов на внешние API.
        try:
            from services.api_usage import set_db as _set_api_usage_db
            _set_api_usage_db(db)
            logger.info("✅ api_usage logger подключён")
        except Exception as e:
            logger.warning(f"api_usage init failed: {e}")

        # «Жизненный опыт» Фреди для BasicMode.
        try:
            from services import life_experience as _life_exp
            _life_exp.set_db(db)
            logger.info("✅ life_experience подключён")
        except Exception as e:
            logger.warning(f"life_experience init failed: {e}")

        # Drip-кампания (3-дневный прогрев VK-друзей, 40/день).
        try:
            from drip_campaign import init_drip_tables as _init_drip
            await _init_drip(db)
            logger.info("✅ drip_campaign таблица готова")
        except Exception as e:
            logger.warning(f"drip_campaign init failed: {e}")

        # ОДИ — мультиплеерная оргдеятельностная игра с Фреди-игротехником.
        # get_ai — лямбда, чтобы всегда брать актуальный ai_service.
        try:
            from odi_routes import register_odi_routes
            _init_odi = register_odi_routes(app, db, limiter, lambda: ai_service)
            await _init_odi()
            logger.info("✅ ОДИ готова")
        except Exception as e:
            logger.warning(f"odi init failed: {e}")

        logger.info("✅ Таблицы готовы (включая платежи, auth и analytics)")

        logger.info("📦 Запуск фоновых задач...")
        # Drip-scheduler — отдельная таска, ходит каждые 15 мин по очереди
        # fredi_drip_queue и шлёт Д1/Д2/Д3 в рамках дневного лимита.
        # Запускается всегда — даже если очередь пуста, цикл просто ничего
        # не делает. Если drip_campaign import упал — без шедулера живём.
        _drip_task = None
        try:
            from drip_campaign import drip_scheduler as _drip_scheduler
            _drip_task = asyncio.create_task(_drip_scheduler(db))
        except Exception as e:
            logger.warning(f"drip_scheduler not started: {e}")

        background_tasks = [
            asyncio.create_task(cleanup_old_data()),
            asyncio.create_task(send_reminders()),
            asyncio.create_task(update_metrics()),
            asyncio.create_task(morning_messages_scheduler()),
            asyncio.create_task(_pay_scheduler()),
            asyncio.create_task(cycle_reminders_scheduler()),
            asyncio.create_task(life_experience_scheduler()),
        ]
        if _drip_task is not None:
            background_tasks.append(_drip_task)
        if background_tasks_extra_reeng is not None:
            background_tasks.append(background_tasks_extra_reeng)
        logger.info("✅ Фоновые задачи запущены")

        logger.info("=" * 60)
        logger.info("✅ ПРИЛОЖЕНИЕ ГОТОВО К РАБОТЕ")
        logger.info("=" * 60)

        yield

        logger.info("=" * 60)
        logger.info("🛑 ОСТАНОВКА ПРИЛОЖЕНИЯ")
        logger.info("=" * 60)

        for task in background_tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        if db: await db.close()
        if cache: await cache.close()
        if ai_service: await ai_service.close()
        if voice_service: await voice_service.close()
        if weather_service: await weather_service.close()

        logger.info("✅ Приложение остановлено")

    except Exception as e:
        logger.error(f"❌ Критическая ошибка при запуске: {e}")
        raise

# ============================================
# СОЗДАНИЕ ПРИЛОЖЕНИЯ
# ============================================
app = FastAPI(
    title="Фреди API",
    description="Виртуальный психолог",
    version="3.2.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
    websocket_ping_interval=15,
    websocket_ping_timeout=30,
    websocket_max_size=50 * 1024 * 1024,
)

# Подключаем slowapi rate-limiter к приложению. Без этих двух строк декораторы
# @limiter.limit(...) на login / forgot-pin / платежах НЕ работают: slowapi
# требует app.state.limiter и обработчик RateLimitExceeded, иначе превышение
# лимита либо вообще не применяется, либо отдаёт 500 вместо 429. Это
# восстанавливает анти-брутфорс на входе (4-значный PIN) и тротлинг платежей.
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Единый whitelist для CORSMiddleware и для ручных ответов из middleware
# (например, 402 из meter_guard). meter_guard и log_requests добавлены
# через @app.middleware(), который оборачивает приложение СНАРУЖИ
# CORSMiddleware — поэтому их прямые JSONResponse уходят БЕЗ CORS-заголовков,
# и браузер режет их с «No 'Access-Control-Allow-Origin' header» прежде,
# чем фронт увидит status=402. Используем этот список, чтобы вручную
# добавить CORS-заголовки на 402-ответ.
_CORS_ALLOWED_ORIGINS = [
    # Адреса Amvera после аварии региона Москва_0 (11.10.2026): бэкенд и
    # служебный адрес сайта. Старые оставлены — вреда от них нет.
    "https://fffred-ddd989.mia0.amvera.tech",
    "https://meysternlp-ddd989.msk1.amvera.tech",
    "https://meysternlp-ddd989.amvera.io",
    "https://ffred-ddd989.amvera.io",
    "https://meysternlp.ru",
    "http://meysternlp.ru",
    "https://www.meysternlp.ru",
    "https://fredium.ru",
    "http://fredium.ru",
    "https://www.fredium.ru",
    "https://dron939-sketch.github.io",
    "https://fredi-frontend.onrender.com",
    "https://fredi-app.onrender.com",
    "https://fredi-frontend-flz2.onrender.com",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:8000",
    "http://localhost:10000",
    "https://fredi-backend-flz2.onrender.com",
    # Зеркало сайта на Reza (после переезда рендера). Если хостинг выдаст
    # новый адрес — добавь его в CORS_EXTRA_ORIGINS, код менять не нужно.
    "https://osnovnoi-dron939-7mam.onreza.app",
]
# Дополнительные origin'ы без правки кода: CORS_EXTRA_ORIGINS —
# список доменов через запятую в env деплоя.
_CORS_ALLOWED_ORIGINS += [
    o.strip().rstrip("/") for o in os.environ.get("CORS_EXTRA_ORIGINS", "").split(",")
    if o.strip()
]


def _cors_headers_for(request: Request) -> dict:
    """Возвращает CORS-заголовки для ручных ответов из middleware,
    если Origin запроса есть в whitelist. Иначе пустой словарь —
    браузер запрос отклонит, что правильно для не-whitelisted origins."""
    origin = (request.headers.get("origin") or "").strip()
    if origin and origin in _CORS_ALLOWED_ORIGINS:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Vary": "Origin",
        }
    return {}


app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH", "HEAD"],
    allow_headers=[
        "Accept", "Accept-Language", "Content-Language", "Content-Type",
        "Authorization", "Origin", "X-Requested-With", "X-User-Id",
        "X-Admin-Token",
        "Access-Control-Request-Method", "Access-Control-Request-Headers",
        "Upgrade", "Connection",
    ],
    expose_headers=["Content-Length", "Content-Range", "X-Response-Time", "X-Total-Count"],
    max_age=86400,
)

_QUIET_LOG_PATHS = {"/health", "/api/analytics/events"}


# STT часто распознаёт имя «Фреди» как «Фрейзи / Фразия / Пройди / Вроде /
# Фрейди / Эльф вроде / Фредерик». Нормализуем в начале/конце фразы, если
# слово стоит как обращение, чтобы Фреди не воспринимал это как смысловой
# контекст. Wake-word после нормализации оставляем — так модель получает
# сигнал «это обращение к ней» и не реагирует на имя как на тему.
_FREDI_WAKE_VARIANTS = re.compile(
    r"\b(?:"
    r"фр[ае]йз[иы]|фр[ае]зи(?:я|и)?|фр[ае]йди(?:к)?|фрейи|"
    r"фред(?:дер)?ик|фредд?ик|"
    r"фразия|фрайди|фризи|фрэди|"
    r"пр[ое]йди|пр[ое]йдик"
    r")\b",
    re.IGNORECASE,
)
# «Вроде» / «Эльф» — частые ложные распознавания в самом начале реплики,
# но это обычные слова — нормализуем только если стоят как первое слово
# перед запятой/тире/вопросом, т.е. в роли обращения.
_FREDI_WAKE_START = re.compile(
    r"^\s*(?:вроде|эльф\s+вроде|эльф)\s*([,:\-–—.!?])",
    re.IGNORECASE,
)

def _normalize_fredi_wake_word(text: str) -> str:
    if not text:
        return text
    normalized = _FREDI_WAKE_VARIANTS.sub("Фреди", text)
    normalized = _FREDI_WAKE_START.sub(r"Фреди\1", normalized)
    return normalized


_TEST_ACCEPT_RE = re.compile(
    # Узкий список — только однозначно согласительные слова. Раньше тут были
    # «тест», «поехали», «открой» — они срабатывали в посторонних контекстах
    # («опять ты свой тест предлагаешь», «открой окно», «поехали в кино»).
    r"\b(да|давай|давайте|ок|окей|конечно|ага|хочу|можно|попробую|попробуем|"
    r"начнём|начнем|готов|готова|запускай)\b",
    re.IGNORECASE,
)
_TEST_DECLINE_RE = re.compile(
    r"(\bне\s+(?:хочу|надо|сейчас|буду|готов|готова)\b|\bнет\b|\bпотом\b|\bотстань\b|\bпозже\b|"
    r"\bотмен[аяи]\w*|\bхватит\b|\bдостал[аои]?\b|\bсраный\b)",
    re.IGNORECASE,
)


def _is_test_acceptance(text: str) -> bool:
    """True, если сообщение пользователя — согласие на оффер теста.

    Используется только когда `basic_test_offered=True`: после оффера на 4-м
    сообщении BasicMode мы должны поймать «да/давай/попробую/...» и сообщить
    фронту `action=open_test`, чтобы открыть тест-интерфейс.

    Длинные сообщения (жалобы, обсуждения, дискуссии) НЕ считаются согласием,
    даже если содержат «да» — иначе фраза вроде «Да, у тебя время бежит в 2
    раза быстрее» открывала тест на ровном месте.
    """
    if not text:
        return False
    cleaned = text.strip()
    # Согласие — короткое сообщение, не текст-простыня.
    if len(cleaned) > 40:
        return False
    if _TEST_DECLINE_RE.search(cleaned):
        return False
    return bool(_TEST_ACCEPT_RE.search(cleaned))


@app.middleware("http")
async def log_requests(request: Request, call_next):
    if request.headers.get("upgrade", "").lower() == "websocket":
        return await call_next(request)
    start_time = time.time()
    path = request.url.path
    is_quiet = path in _QUIET_LOG_PATHS
    logger.debug(f"→ {request.method} {path}")
    try:
        response = await call_next(request)
        duration = time.time() - start_time
        # Health-check и аналитика бьют на пинг-режиме (17k/сутки каждый) —
        # держим их в debug, чтобы production stdout не зашумлять.
        log_level = logger.debug if is_quiet else logger.info
        log_level(f"{request.method} {path} status={response.status_code} duration={duration:.3f}s")
        response.headers["X-Response-Time"] = f"{duration:.3f}s"
        return response
    except Exception as e:
        duration = time.time() - start_time
        logger.error(f"{request.method} {request.url.path} error={str(e)} duration={duration:.3f}s")
        raise


# ============================================
# METER GUARD — блокирует AI-вызовы бесплатным юзерам,
# исчерпавшим лимит или находящимся в cooldown.
# ============================================
import re as _re_meter

# ============================================
# PREMIUM-MODE GATING (server-side enforcement)
# ============================================
# Premium-роли диалога. Без активной подписки бэк принудительно
# опускает запрошенный режим до 'basic'. Защита от обхода фронт-гейта
# через DevTools (window.IS_PREMIUM = true).
_PREMIUM_MODES = frozenset({"psychologist", "coach", "trainer"})


_BASIC_PRESET_KEY = "basic_mode_preset"


async def get_basic_mode_preset() -> str:
    """Активный пресет промпта BasicMode из fredi_admin_settings.

    Дефолт — 'current' (текущий нейтральный психолог). При любой ошибке
    тоже возвращает 'current' — лучше работать с известным промптом, чем
    падать.
    """
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchval(
                "SELECT value FROM fredi_admin_settings WHERE key = $1",
                _BASIC_PRESET_KEY,
            )
        from modes.prompts.basic_presets import all_keys, PRESET_KEY_DEFAULT
        if row and str(row).strip().lower() in all_keys():
            return str(row).strip().lower()
        return PRESET_KEY_DEFAULT
    except Exception as e:
        logger.warning(f"get_basic_mode_preset failed: {e}")
        return "current"


async def set_basic_mode_preset(value: str) -> str:
    """UPSERT нового пресета. Возвращает фактически сохранённый ключ."""
    from modes.prompts.basic_presets import all_keys, PRESET_KEY_DEFAULT
    val = (value or "").strip().lower()
    if val not in all_keys():
        val = PRESET_KEY_DEFAULT
    async with db.get_connection() as conn:
        await conn.execute(
            """
            INSERT INTO fredi_admin_settings (key, value, updated_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """,
            _BASIC_PRESET_KEY, val,
        )
    return val


async def _enforce_premium_mode(user_id, requested_mode: str) -> str:
    """Реально применимый режим: подписчику — что попросил, остальным — 'basic'.

    С одним исключением: пока у человека не кончились бесплатные минуты,
    роли работают полностью. Проба обязана показывать тот товар, который
    продаётся: раньше первые десять минут шли в самом слабом режиме, под
    кнопками ролей висело «выбор роли — с подпиской», а посадочная в это
    время обещала, что «внутри пробы работает всё». Человек знакомился
    с урезанной версией и по ней решал, стоит ли платить за ту,
    которую ни разу не видел.
    """
    mode = (requested_mode or "basic").strip().lower()
    if mode not in _PREMIUM_MODES:
        return mode
    # Коуч и тренер до basic не понижаются: у них свой замок после трёх
    # бесплатных ответов (premium_gate, 12.09.2026). Молчаливое понижение
    # выглядело так, будто коуч вдруг заговорил как Бендер.
    if mode in premium_gate.LOCK_MODES:
        return mode
    try:
        from meter_routes import subscription_meter as _m
        if _m is None:
            return "basic"
        if await _m.has_active_subscription(int(user_id)):
            return mode
        status = await _m.get_user_status(int(user_id))
        if status and not status.get("trial_exhausted"):
            return mode
    except Exception:
        return "basic"
    return "basic"


# Точные пути и префиксы (regex), где генерируется AI-контент и идут расходы по API.
# Добавляй сюда новые AI-эндпоинты при появлении.
_METER_AI_REGEX = _re_meter.compile(
    r"^/api/(?:"
    r"chat"
    r"|voice/(?:process(?:_stream)?|stt|tts)"   # ← process_stream + stt/tts тоже LLM/TTS-биллинг
    r"|ai/generate"
    r"|deep-analysis"
    r"|hypno/support"
    r"|psychologist-thoughts/generate"
    r"|dreams/(?:interpret|clarify)"
    r"|reality/(?:check|parse/.+)"
    r"|brand/transformation"
    # mirrors/complete здесь НЕ стоит и стоять не должен: это чистая запись
    # в fredi_mirrors, ни одного токена. Ручка вызывается в самом конце
    # теста — то есть ровно тогда, когда пятнадцать минут уже потрачены и
    # бесплатный лимит у приглашённого кончился. Пока она была под meter,
    # друг проходил тест целиком, а зеркало молча не активировалось: 402,
    # пригласивший не получал ничего. LLM в зеркалах живёт в
    # mirrors/<code>/intimate — это GET, и meter (POST-only) его и так
    # не видит; если понадобится считать и его, метод придётся расширять
    # отдельно, а не возвращать сюда complete.
    r"|morning/send-now"
    # Эзотерика — все три LLM-эндпоинты (audit Phase 1 fix):
    # натальная карта, расклад Таро, гороскоп. До этого фикса
    # шли мимо meter — бесплатное использование.
    r"|natal/interpret"
    r"|tarot/interpret"
    r"|horoscope(?:/.+)?"
    r")(?:/.*)?$"
)


def _extract_user_id_from_body(body_bytes: bytes):
    """Парсит user_id из тела запроса: JSON, multipart/form-data, urlencoded.

    Multipart-fallback закрывает аудит-дыру #4 (Phase 1): голосовые
    endpoints /api/voice/process, /voice/stt, /voice/tts шлют
    multipart/form-data — json.loads на нём падал, middleware
    получал user_id=None и пропускал запрос мимо meter.
    """
    if not body_bytes:
        return None
    # 1. JSON
    try:
        data = json.loads(body_bytes.decode("utf-8"))
        if isinstance(data, dict):
            for key in ("user_id", "uid", "userId"):
                val = data.get(key)
                if val is not None:
                    try:
                        n = int(val)
                        if n > 0:
                            return n
                    except (TypeError, ValueError):
                        pass
    except Exception:
        pass

    # 2. Multipart/form-data — простой regex по полю user_id
    # (content-type содержит boundary, нам он не нужен — ищем
    # «name="user_id"» с числом следом).
    try:
        import re as _re_mp
        m = _re_mp.search(
            br'name="(?:user_id|uid|userId)"\r?\n\r?\n(\d+)',
            body_bytes,
            _re_mp.IGNORECASE,
        )
        if m:
            n = int(m.group(1))
            if n > 0:
                return n
    except Exception:
        pass

    # 3. urlencoded (application/x-www-form-urlencoded)
    try:
        import urllib.parse as _up
        parsed = _up.parse_qs(body_bytes.decode("utf-8", errors="ignore"))
        for key in ("user_id", "uid", "userId"):
            vs = parsed.get(key) or []
            if vs:
                n = int(vs[0])
                if n > 0:
                    return n
    except Exception:
        pass
    return None


@app.middleware("http")
async def meter_guard_middleware(request: Request, call_next):
    """Не пропускает AI-вызовы, если юзер превысил лимит/на cooldown и не имеет подписки."""
    try:
        # Быстрый выход для не-POST или нецелевых путей.
        if request.method != "POST":
            return await call_next(request)
        path = request.url.path or ""
        if not _METER_AI_REGEX.match(path):
            return await call_next(request)

        # Meter мог быть ещё не готов (ранний запрос при старте).
        # FREE_DAILY_MINUTES берём оттуда же, а не числом: запасное значение
        # в ответе 402 попадает пользователю на экран, и вписанное руками
        # число разъезжается с настоящим лимитом в первый же раз, когда
        # лимит меняют.
        try:
            from meter_routes import subscription_meter as _meter  # lazy
            from subscription_meter import FREE_DAILY_MINUTES
        except Exception:
            _meter = None
            FREE_DAILY_MINUTES = 10
        if _meter is None:
            return await call_next(request)

        # Определяем user_id: заголовок X-User-Id → тело.
        user_id = None
        uid_hdr = request.headers.get("X-User-Id") or request.headers.get("x-user-id")
        if uid_hdr:
            try:
                n = int(str(uid_hdr).strip())
                if n > 0:
                    user_id = n
            except (TypeError, ValueError):
                pass

        # Если в заголовке нет — парсим тело. Кешируем body, чтобы handler мог перечитать.
        body_bytes = b""
        if user_id is None:
            try:
                body_bytes = await request.body()
                user_id = _extract_user_id_from_body(body_bytes)
            except Exception:
                body_bytes = b""

            async def _replay_receive():
                return {"type": "http.request", "body": body_bytes, "more_body": False}

            request._receive = _replay_receive  # подменяем, чтобы downstream тоже прочитал

        if user_id is None:
            # Раньше вызов без идентификатора пропускался (legacy) — это
            # была дыра: убрал user_id из тела и говоришь бесплатно. С
            # платной моделью AI-вызов без личности не обслуживается.
            return JSONResponse(
                status_code=402,
                content={
                    "success": False,
                    "error": "METER_BLOCKED",
                    "can_send": False,
                    "block_reason": "auth",
                    "message": ("Чтобы разговаривать с Фреди, нужен аккаунт: "
                                "имя, почта и минута времени. С аккаунтом "
                                "бесплатных минут больше, и они обновляются "
                                "каждый день."),
                },
                headers=_cors_headers_for(request),
            )

        try:
            from meter_routes import meter_ip_hash as _mih
            can_send, status = await _meter.can_send_message(
                int(user_id), ip_hash=_mih(request))
        except Exception as e:
            logger.warning(f"meter_guard: can_send check failed: {e}")
            return await call_next(request)

        if can_send:
            # 04.09: голос — отдельная стена. Дневные минуты ещё есть, но
            # окно «всё включено» выговорено → голосовые пути закрыты,
            # текст продолжает работать. Стена не смешивается с дневной:
            # голос не вернётся в полночь, и мы этого не обещаем.
            if path.startswith("/api/voice/") \
                    and not status.get("is_premium") \
                    and status.get("voice_allowed") is False:
                try:
                    await log_server_event(user_id, "meter_blocked_server", {
                        "path": path, "block_reason": "voice",
                        "trial_used_minutes": status.get("trial_used_minutes", 0),
                    })
                except Exception:
                    pass
                return JSONResponse(
                    status_code=402,
                    content={
                        "success": False,
                        "error": "METER_BLOCKED",
                        "can_send": False,
                        "block_reason": "voice",
                        "voice_allowed": False,
                        "remaining_today_minutes": status.get("remaining_today_minutes"),
                        "limit_minutes": status.get("limit_minutes"),
                        "is_registered": status.get("is_registered"),
                        "message": ("Голосовые минуты знакомства закончились. "
                                    "Текстом можно продолжать бесплатно — голос "
                                    "возвращается с Premium."),
                    },
                    headers=_cors_headers_for(request),
                )
            return await call_next(request)

        # Первая генерация разбора проходит сквозь стену — ровно один раз.
        #
        # Разбор — место продажи: без подписки человек получает превью
        # (начало портрета и размытые разделы), и именно оно должно быть
        # видно тому, кто только что прошёл тест, — а тест обычно
        # кончается уже с исчерпанными минутами. /api/deep-analysis стоит
        # в _METER_AI_REGEX, и без исключения тот же счётчик рубил бы
        # превью с 402: человек не видел бы, что именно ему продают.
        #
        # Дыры здесь нет: _deep_never_generated смотрит, что разборов у
        # человека не было НИ РАЗУ. После первой генерации строка в
        # fredi_deep_analyses появляется, и исключение закрывается
        # навсегда; а сам результат без подписки заперт (locked) и
        # наружу не уходит. Запрос к базе один и только на этом пути,
        # только когда человек и так уже заблокирован.
        if path.rstrip("/") == "/api/deep-analysis":
            try:
                if await _deep_never_generated(user_id):
                    try:
                        await log_server_event(user_id, "deep_first_granted", {
                            "block_reason": status.get("block_reason") or "daily",
                        })
                    except Exception:
                        pass
                    return await call_next(request)
            except Exception as e:
                logger.warning(f"meter_guard: gift check failed: {e}")

        # Дневной reset в 00:00 UTC — считаем сколько минут осталось.
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        _now = _dt.now(_tz.utc)
        _next_midnight = (_now + _td(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        _minutes_until_reset = int((_next_midnight - _now).total_seconds() / 60)

        logger.info(
            f"🚫 meter_guard: blocked {path} for user_id={user_id} "
            f"used={status.get('used_minutes_today')} "
            f"limit={status.get('limit_minutes')}"
        )
        # Почему заблокировали — часть ответа. Раньше 402 отсюда шёл без
        # block_reason и trial-полей, и фронт (showFatigueModal) по
        # fallback'у показывал экран дневного лимита «возвращайся в
        # полночь» даже тому, у кого кончился весь бесплатный запас —
        # человек ждал полуночи впустую. /api/meter/can-send эти поля уже
        # отдаёт; middleware должен отдавать те же.
        _reason = status.get("block_reason") or "daily"
        # Аналитика: server-side fire-and-forget
        try:
            await log_server_event(user_id, "meter_blocked_server", {
                "path": path,
                "block_reason": _reason,
                "used_minutes": status.get("used_minutes_today", 0),
                "limit_minutes": status.get("limit_minutes", FREE_DAILY_MINUTES),
                "trial_used_minutes": status.get("trial_used_minutes", 0),
                "minutes_until_reset": _minutes_until_reset,
            })
        except Exception:
            pass
        _content = {
            "success": False,
            "error": "METER_BLOCKED",
            "can_send": False,
            "block_reason": _reason,
            "trial_exhausted": status.get("trial_exhausted", False),
            "trial_used_minutes": status.get("trial_used_minutes"),
            "trial_limit_minutes": status.get("trial_limit_minutes"),
            "remaining_trial_minutes": status.get("remaining_trial_minutes"),
            "limit_minutes": status.get("limit_minutes", FREE_DAILY_MINUTES),
            "used_minutes_today": status.get("used_minutes_today", 0),
            # Backward-compat — старые билды могут читать.
            "is_on_cooldown": False,
            "remaining_cooldown_minutes": 0,
        }
        if _reason == "auth":
            # Аноним: разговор доступен только с аккаунтом. Никакого
            # таймера до полуночи — полночь тут ничего не вернёт.
            _content["message"] = ("Чтобы разговаривать с Фреди, нужен аккаунт: "
                                   "имя, почта и минута времени. После регистрации — "
                                   "10 минут бесплатно.")
        elif _reason == "trial":
            _content["message"] = ("Бесплатные минуты закончились. "
                                   "Чтобы продолжить без лимитов, открой Premium.")
        else:
            # Дневной лимит отпустит в полночь UTC — таймер уместен
            # только здесь: общий запас полночь не вернёт.
            _content["message"] = ("Фреди отдыхает — мы наговорили дневной лимит. "
                                   "Возвращайся в полночь или открой Premium.")
            _content["reset_at"] = _next_midnight.isoformat()
            _content["minutes_until_reset"] = _minutes_until_reset
        return JSONResponse(
            status_code=402,
            content=_content,
            # CORS вручную: этот ответ возвращается из middleware ВЫШЕ
            # CORSMiddleware, поэтому без явных заголовков браузер режет
            # его как cross-origin до того, как фронт увидит status=402,
            # и пейволл не открывается.
            headers=_cors_headers_for(request),
        )
    except Exception as e:
        logger.error(f"meter_guard_middleware failure: {e}")
        return await call_next(request)

# ============================================
# WEBSOCKET ЭНДПОИНТ
# ============================================

@app.websocket("/ws/voice/{user_id}")
async def websocket_voice_endpoint(websocket: WebSocket, user_id: str):
    # mode можно передать как query parameter: /ws/voice/123?mode=psychologist
    mode_from_query = websocket.query_params.get("mode", "")
    logger.info(f"🔌 WebSocket connection attempt for user {user_id}")

    try:
        await websocket.accept()
        logger.info(f"✅ WebSocket accepted for user {user_id}")
    except Exception as e:
        logger.error(f"❌ Failed to accept WebSocket: {e}")
        return

    if not voice_manager:
        logger.error(f"❌ Voice manager not ready")
        try:
            await websocket.close(code=1011, reason="Voice service not ready")
        except Exception:
            pass
        return

    # ─── METER GATE для WebSocket (audit Phase 1 fix #2) ────────────
    # До этого фикса WS полностью игнорировал meter. Юзер мог болтать
    # голосом неограниченно — самый дорогой стек (Deepgram+DeepSeek+
    # Fish Audio) шёл бесплатно. Теперь проверяем can_send перед
    # передачей управления voice_manager.
    try:
        _uid_for_meter = int(user_id) if str(user_id).isdigit() else 0
        try:
            from meter_routes import subscription_meter as _ws_meter
        except Exception:
            _ws_meter = None
        if _ws_meter is not None:
            # Без идентификатора голосовой стек не обслуживаем — та же
            # дыра, что была в HTTP-мидлвари: убрал user_id и говоришь
            # бесплатно самым дорогим стеком.
            if _uid_for_meter <= 0:
                can_send, st = False, {"block_reason": "auth"}
            else:
                # IP для анонимного потолка — как в meter_ip_hash, но у
                # WebSocket нет Request: заголовок читаем с самого сокета.
                from subscription_meter import client_ip_hash as _cih
                _ws_xff = (websocket.headers.get("x-forwarded-for") or "").split(",")[0].strip()
                _ws_ip = _ws_xff or (websocket.client.host if websocket.client else None)
                can_send, st = await _ws_meter.can_send_message(
                    _uid_for_meter, ip_hash=_cih(_ws_ip))
                # 04.09: голос живёт в окне «всё включено». Дневные минуты
                # могут быть на месте, а окно выговорено — тогда голосовой
                # сокет закрыт, текст в чате продолжает работать. Без этой
                # проверки давний пользователь с can_send=true проходил бы
                # в самый дорогой стек (Deepgram + DeepSeek + Fish Audio).
                if can_send and not st.get("is_premium") \
                        and st.get("voice_allowed") is False:
                    can_send = False
                    st = dict(st)
                    st["block_reason"] = "voice"
            if not can_send:
                logger.info(
                    f"🚫 WS voice meter-blocked uid={_uid_for_meter} "
                    f"premium={st.get('is_premium')} reason={st.get('reason')}"
                )
                # Шлём JSON юзеру, потом закрываем с custom-кодом 4002
                try:
                    await websocket.send_json({
                        "type": "meter_blocked",
                        "reason": st.get("reason") or "limit_reached",
                        "block_reason": st.get("block_reason"),
                        "is_premium": bool(st.get("is_premium")),
                        "free_days_used": st.get("free_days_used", 0),
                        "remaining_minutes": st.get("remaining_minutes", 0),
                        "remaining_trial_minutes": st.get("remaining_trial_minutes"),
                        # Дневной лимит и общий запас — разные новости:
                        # в первом случае человек вернётся завтра, во втором
                        # ему нужен пакет. Один текст на оба вводил в
                        # заблуждение тех, у кого просто кончился день.
                        "message": (
                            "Чтобы говорить с Фреди голосом, нужен аккаунт: "
                            "имя, почта и минута времени."
                            if st.get("block_reason") == "auth" else
                            "Голосовые минуты знакомства закончились. Текстом "
                            "можно продолжать бесплатно — голос возвращается "
                            "с Premium."
                            if st.get("block_reason") == "voice" else
                            "Бесплатные минуты закончились — оформи подписку, "
                            "чтобы продолжить голосовое общение."
                            if st.get("block_reason") == "trial" else
                            "На сегодня лимит исчерпан. Завтра снова будут "
                            "бесплатные минуты."
                        ),
                    })
                except Exception:
                    pass
                try:
                    await websocket.close(code=4002, reason="meter_blocked")
                except Exception:
                    pass
                # Server-side событие в analytics — frontend-side
                # meter_blocked_shown не пишется на WS-разрыве.
                try:
                    await log_event(_uid_for_meter, "meter_blocked_server", {
                        "endpoint": "/ws/voice",
                        "reason": st.get("reason"),
                    })
                except Exception:
                    pass
                return
    except Exception as _e:
        logger.warning(f"WS meter gate skipped: {_e}")

    try:
        user_id_int = int(user_id)
        user_id_for_db = user_id_int
        logger.info(f"✅ Старый формат (число): {user_id_for_db}")
    except ValueError:
        user_id_for_db = user_id
        logger.info(f"✅ Новый формат (строка): {user_id_for_db}")
        async with db.get_connection() as conn:
            exists = await conn.fetchval("SELECT 1 FROM fredi_users WHERE user_id::text = $1", user_id)
            if not exists:
                await conn.execute(
                    "INSERT INTO fredi_users (user_id, username, created_at, last_activity) VALUES ($1, $2, NOW(), NOW())",
                    user_id, f"user_{user_id}"
                )
                logger.info(f"📝 Создан пользователь со строковым ID: {user_id}")

    await voice_manager.connect(user_id_for_db, websocket)

    try:
        context = await context_repo.get(user_id_for_db) or {}
        profile = await user_repo.get_profile(user_id_for_db) or {}
        logger.info(f"📦 Context loaded for user {user_id_for_db}: {context.get('name', 'unknown')}")
    except Exception as e:
        logger.error(f"❌ Failed to load context: {e}")
        await websocket.close(code=1011, reason="Context load failed")
        return

    has_profile = bool(profile.get('profile_data') or profile.get('ai_generated_profile'))

    if not has_profile:
        mode_name = "basic"
    else:
        # Приоритет: query param > сохранённый в context > default
        mode_from_query = websocket.query_params.get("mode", "")
        valid_modes = {"psychologist", "coach", "trainer", "basic"}
        if mode_from_query in valid_modes:
            mode_name = mode_from_query
            logger.info(f"🎭 Mode из query param: {mode_name}")
        else:
            mode_name = context.get("communication_mode", "psychologist")
            logger.info(f"🎭 Mode из context: {mode_name}")
        # Premium-gate: без активной подписки premium-роли понижаются до basic.
        mode_name = await _enforce_premium_mode(user_id, mode_name)

    # ФИХ 3: Загружаем историю для WebSocket тоже
    try:
        history_rows = await message_repo.get_history(user_id_for_db, limit=10)
        history = [{'role': m['role'], 'content': m['content']} for m in reversed(history_rows)]
    except Exception:
        history = []

    user_data = {
        "profile_data": profile.get("profile_data", {}),
        "perception_type": profile.get("perception_type", "не определен"),
        "thinking_level": profile.get("thinking_level", 5),
        "deep_patterns": profile.get("deep_patterns", {}),
        "behavioral_levels": profile.get("behavioral_levels", {}),
        "dilts_counts": profile.get("dilts_counts", {}),
        "confinement_model": profile.get("confinement_model"),
        "history": history,  # ФИХ: реальная история
        "message_count": context.get("basic_message_count", 0),  # счётчик для BasicMode
        "test_offered": context.get("basic_test_offered", False),  # флаг предложения теста
        **(await _session_meta(user_id_for_db)),  # session_turns, is_registered — для ритуала завершения
        "via_voice": True,  # сокет принимает только речь
        **(await _invite_ctx_safe(user_id_for_db)),
    }

    class SimpleContext:
        def __init__(self, data):
            self.name = data.get("name", "друг")
            self.gender = data.get("gender")
            self.age = data.get("age")
            self.city = data.get("city")
            self.weather_cache = data.get("weather_cache")
            self.communication_mode = data.get("communication_mode", "psychologist")

    simple_context = SimpleContext(context)

    try:
        _merge_psychologist_state(user_data, context)
        # Активный пресет промпта BasicMode (current/jarvis/house) из админки.
        if mode_name == "basic":
            user_data["basic_mode_preset"] = await get_basic_mode_preset()
        mode_instance = get_mode(mode_name, user_id_for_db, user_data, simple_context)
        mode_instance, _ = await _premium_gate_instance(mode_name, mode_instance, user_id_for_db)
        logger.info(f"✅ Mode instance created: {mode_instance.__class__.__name__}")
    except Exception as e:
        logger.error(f"❌ Failed to create mode instance: {e}")
        await websocket.close(code=1011, reason="Mode creation failed")
        return

    audio_buffer = bytearray()
    chunk_count = 0

    async def heartbeat_task():
        try:
            while True:
                await asyncio.sleep(25)
                try:
                    await websocket.send_json({"type": "ping", "timestamp": time.time()})
                    logger.debug(f"💓 Server ping sent to user {user_id_for_db}")
                except Exception:
                    break
        except asyncio.CancelledError:
            pass

    heartbeat = asyncio.create_task(heartbeat_task())

    async def process_audio_buffer():
        nonlocal audio_buffer, chunk_count

        if len(audio_buffer) < 1000:
            logger.warning(f"⚠️ Audio too short: {len(audio_buffer)} bytes")
            audio_buffer = bytearray()
            chunk_count = 0
            return

        logger.info(f"🎤 Processing audio: {len(audio_buffer)} bytes from {chunk_count} chunks")
        await websocket.send_json({"type": "status", "status": "processing"})

        try:
            # ФИХ 2: используем speech_to_text_pcm (метод добавлен в voice_service)
            _t_stt = time.time()
            recognized_text = await voice_service.speech_to_text_pcm(
                bytes(audio_buffer), sample_rate=16000
            )
            recognized_text = _normalize_fredi_wake_word(recognized_text)
            _stt_ms = int((time.time() - _t_stt) * 1000)

            logger.info(f"📝 STT result ({_stt_ms}ms): '{recognized_text}'")
            logger.info(f"🎙️ VOICE_LAT[ws] stt={_stt_ms}ms bytes={len(audio_buffer)} chars={len(recognized_text or '')}")

            if recognized_text and len(recognized_text.strip()) > 0:
                await websocket.send_json({"type": "text", "data": f"🎤 Вы: {recognized_text}"})

                # ВАЖНОЕ ИЗМЕНЕНИЕ (05.2026): убран авто-accept оффера теста
                # из голосового режима. Тест запускается явным действием
                # юзера через UI. См. /api/chat (там же удалена эта логика).

                # --- Freddy SDK для голосового режима (basic) ---
                response_text = ""
                freddy_audio = None
                if mode_name == "basic":
                    try:
                        freddy = get_freddy_service()
                        freddy_result = await freddy.chat(
                            user_id=user_id_for_db,
                            message=recognized_text,
                            history=history,
                        )
                        # FreddyService отключён намеренно (services/freddy_service.py
                        # — заглушка): пустой ответ здесь штатный, дальше идёт
                        # обычный путь через BasicMode и DeepSeek. Логировать это
                        # как info с error=agent_disabled нельзя: на каждое
                        # голосовое сообщение в базовом режиме в логе появлялась
                        # строка, неотличимая от поломки, и 16.09.2026 владелец
                        # принёс её как аварию. Настоящие ответы и настоящие
                        # ошибки по-прежнему видны.
                        if freddy_result.get("error") == "agent_disabled":
                            logger.debug("FreddyService отключён — идём через BasicMode")
                        else:
                            logger.info(f"FreddyService chat result: reply={bool(freddy_result.get('reply'))}, model={freddy_result.get('model','?')}, error={freddy_result.get('error','none')}")
                        if freddy_result.get("reply"):
                            response_text = freddy_result["reply"]
                            await websocket.send_json({"type": "text", "data": f"🧠 Фреди: {response_text}"})
                            logger.info(f"FreddyService voice reply for user {user_id_for_db}")
                            # Озвучка голосом Джарвиса
                            try:
                                freddy_audio = await freddy.speak(response_text, voice="jarvis", tone="warm")
                                if freddy_audio:
                                    logger.info(f"FreddyService TTS: {len(freddy_audio)} bytes (Jarvis)")
                                else:
                                    logger.warning(f"FreddyService TTS returned None, fallback to Yandex")
                            except Exception as tts_err:
                                logger.warning(f"FreddyService TTS error, fallback to Yandex: {tts_err}")
                        else:
                            logger.info(f"FreddyService returned empty reply, fallback to BasicMode")
                    except Exception as e:
                        logger.warning(f"FreddyService voice error: {e}")

                # Fallback на process_question_streaming (или основной путь для не-basic).
                # PER-SENTENCE озвучка: как только LLM отдал предложение —
                # синтезируем его и сразу шлём аудио (seq:true), не дожидаясь
                # конца ответа. «Время до первого звука» падает в разы. Модель,
                # голос и качество синтеза НЕ меняются — меняется только порядок:
                # «дождись весь текст → озвучь весь» → «озвучивай по мере готовности».
                # tts_pinned пинит провайдера (fish/yandex) на весь ответ, чтобы
                # голос не менялся посередине.
                streamed_audio = False
                if not response_text:
                    # ВАЖНО: process_question_streaming у разных режимов отдаёт
                    # РАЗНУЮ гранулярность. Психолог/коуч/тренер стримят СЫРЫЕ
                    # токен-дельты LLM (" я", "слыш", "у"), и только basic —
                    # уже готовые предложения. Поэтому склеиваем дельты в буфер
                    # и сами режем на предложения через _split_stream_buffer —
                    # тогда и текст идёт словами (а не слогами в столбик), и TTS
                    # получает целую фразу (а не «по одной букве»).
                    from modes.basic import _split_stream_buffer
                    # ВАЖНО: text_to_speech_with_provider — функция МОДУЛЯ
                    # voice_service, а НЕ метод экземпляра. Раньше звали
                    # voice_service.text_to_speech_with_provider(...) → каждое
                    # предложение падало с AttributeError, посегментная озвучка
                    # не срабатывала ни разу и всё скатывалось в фолбэк «целиком».
                    from services.voice_service import text_to_speech_with_provider as _tts_wp

                    # Инструментирование латентности голоса. По этим логам (греп
                    # «VOICE_LAT») видно: время до первого звука, длину каждого
                    # предложения, задержку TTS, провайдера, размер аудио,
                    # паузу между готовностью предложений (=скорость DeepSeek).
                    _t0 = time.time()            # старт генерации+озвучки
                    _voice = {"t_prev": _t0, "pin": None, "idx": 0}

                    await websocket.send_json({"type": "status", "status": "speaking"})

                    async def _emit_sentence(sentence: str):
                        """Отдать одно готовое предложение: текст → синтез → аудио (seq)."""
                        nonlocal streamed_audio, response_text
                        sentence = (sentence or "").strip()
                        if not sentence:
                            return
                        _voice["idx"] += 1
                        _idx = _voice["idx"]
                        _gap_ms = int((time.time() - _voice["t_prev"]) * 1000)  # ожидание фразы от LLM
                        _voice["t_prev"] = time.time()
                        response_text += ((" " if response_text else "") + sentence)
                        # Хвостовой пробел: фронт склеивает предложения в одно
                        # растущее сообщение, пробел разделяет их словами.
                        await websocket.send_json({"type": "text", "data": f"🧠 Фреди: {sentence} "})
                        _t_tts = time.time()
                        try:
                            audio_bytes, used_provider = await _tts_wp(
                                sentence, mode_name, pin_provider=_voice["pin"]
                            )
                            _tts_ms = int((time.time() - _t_tts) * 1000)
                            if audio_bytes:
                                if _voice["pin"] is None and used_provider:
                                    _voice["pin"] = used_provider
                                audio_base64 = base64.b64encode(audio_bytes).decode()
                                await websocket.send_json({"type": "audio", "data": audio_base64, "is_final": False, "seq": True})
                                if not streamed_audio:
                                    logger.info(
                                        f"🎙️ VOICE_LAT first_audio={int((time.time()-_t0)*1000)}ms "
                                        f"sent#1 chars={len(sentence)} llm_wait={_gap_ms}ms "
                                        f"tts={_tts_ms}ms prov={used_provider} bytes={len(audio_bytes)}"
                                    )
                                else:
                                    logger.info(
                                        f"🎙️ VOICE_LAT sent#{_idx} chars={len(sentence)} "
                                        f"llm_wait={_gap_ms}ms tts={_tts_ms}ms "
                                        f"prov={used_provider or _voice['pin']} bytes={len(audio_bytes)}"
                                    )
                                streamed_audio = True
                            else:
                                logger.warning(
                                    f"🎙️ VOICE_LAT sent#{_idx} chars={len(sentence)} "
                                    f"tts={_tts_ms}ms NO_AUDIO (фоллбэк на озвучку целиком)"
                                )
                        except Exception as _tts_e:
                            logger.warning(f"🎙️ VOICE_LAT sent#{_idx} TTS_ERR: {_tts_e}")

                    _buf = ""
                    async for chunk in mode_instance.process_question_streaming(recognized_text):
                        if not chunk:
                            continue
                        _buf += chunk  # СЫРАЯ склейка — пробелы токенов сохраняются
                        ready, _buf = _split_stream_buffer(_buf)
                        for _s in ready:
                            await _emit_sentence(_s)
                    # Флешим остаток буфера (последнее предложение без завершающего пробела)
                    if _buf.strip():
                        await _emit_sentence(_buf)

                    if streamed_audio:
                        logger.info(
                            f"🎙️ VOICE_LAT done sentences={_voice['idx']} "
                            f"total={int((time.time()-_t0)*1000)}ms chars={len(response_text)} "
                            f"avg_sent_chars={len(response_text)//max(1,_voice['idx'])}"
                        )

                if not response_text:
                    response_text = TECH_FAIL_REPLY

                response_text = response_text.strip()
                logger.info(f"💬 AI response ({len(response_text)} chars): {repr(response_text[:150])}")

                # Сохраняем счётчик сообщений и test_offered для BasicMode
                if mode_name == "basic":
                    try:
                        cur_count = context.get("basic_message_count", 0)
                        context["basic_message_count"] = cur_count + 1
                        # Persist test_offered so it survives reconnections
                        if hasattr(mode_instance, 'test_offered'):
                            context["basic_test_offered"] = mode_instance.test_offered
                        await context_repo.save(user_id_for_db, context)
                    except Exception as _e:
                        logger.warning(f"Не удалось сохранить basic_message_count: {_e}")
                await _save_psychologist_state(user_id_for_db, context, mode_instance, mode_name)

                try:
                    if streamed_audio:
                        # Аудио уже отстримлено по предложениям — закрываем стрим.
                        await websocket.send_json({"type": "audio", "data": "", "is_final": True, "seq": True})
                        logger.info("✅ TTS streaming (per-sentence) complete")
                    elif freddy_audio:
                        # Голос Джарвиса от Freddy SDK (single-shot)
                        await websocket.send_json({"type": "status", "status": "speaking"})
                        audio_base64 = base64.b64encode(freddy_audio).decode()
                        await websocket.send_json({"type": "audio", "data": audio_base64, "is_final": False})
                        await websocket.send_json({"type": "audio", "data": "", "is_final": True})
                        logger.info(f"✅ TTS complete (Freddy Jarvis)")
                    else:
                        # Фоллбэк: per-sentence не дал аудио — озвучиваем весь текст.
                        await websocket.send_json({"type": "status", "status": "speaking"})
                        async for audio_chunk in voice_service.text_to_speech_streaming(
                            response_text, mode_name, chunk_size=32768
                        ):
                            if audio_chunk:
                                audio_base64 = base64.b64encode(audio_chunk).decode()
                                await websocket.send_json({"type": "audio", "data": audio_base64, "is_final": False})

                        await websocket.send_json({"type": "audio", "data": "", "is_final": True})
                        logger.info(f"✅ TTS streaming complete")

                    await message_repo.save(user_id_for_db, "user", recognized_text, {"voice": True, "mode": mode_name})
                    await message_repo.save(user_id_for_db, "assistant", response_text, {"voice": True, "mode": mode_name})

                except Exception as e:
                    logger.error(f"TTS error: {e}")
                    await websocket.send_json({"type": "error", "error": f"TTS error: {str(e)}"})
            else:
                await websocket.send_json({"type": "error", "error": "Не удалось распознать речь"})

        except Exception as e:
            logger.error(f"Processing error: {e}", exc_info=True)
            await websocket.send_json({"type": "error", "error": f"Ошибка: {str(e)}"})

        audio_buffer = bytearray()
        chunk_count = 0
        await websocket.send_json({"type": "status", "status": "idle"})

    try:
        while True:
            try:
                message = await asyncio.wait_for(websocket.receive(), timeout=30.0)
            except asyncio.TimeoutError:
                try:
                    await websocket.send_json({"type": "ping", "timestamp": time.time()})
                    continue
                except Exception:
                    break

            if message.get("type") == "websocket.receive":
                if "bytes" in message:
                    audio_chunk = message["bytes"]
                    audio_buffer.extend(audio_chunk)
                    chunk_count += 1
                    await websocket.send_json({"type": "chunk_ack", "chunk_index": chunk_count, "timestamp": time.time()})
                    if len(audio_buffer) >= 32000:
                        await process_audio_buffer()

                elif "text" in message:
                    try:
                        data = json.loads(message["text"])
                        msg_type = data.get("type")

                        if msg_type == "audio_chunk":
                            chunk_base64 = data.get("data", "")
                            is_final = data.get("is_final", False)
                            chunk_index = data.get("chunk_index", chunk_count)
                            if chunk_base64:
                                chunk_data = base64.b64decode(chunk_base64)
                                audio_buffer.extend(chunk_data)
                                chunk_count += 1
                            if is_final and len(audio_buffer) > 0:
                                await process_audio_buffer()

                        elif msg_type == "interrupt":
                            logger.info(f"🛑 INTERRUPT from user {user_id_for_db}")
                            audio_buffer = bytearray()
                            chunk_count = 0
                            await websocket.send_json({"type": "status", "status": "listening"})

                        elif msg_type == "ping":
                            await websocket.send_json({"type": "pong", "timestamp": data.get("timestamp", time.time())})

                    except json.JSONDecodeError as e:
                        logger.error(f"JSON decode error: {e}")
                        await websocket.send_json({"type": "error", "error": "Invalid JSON"})

            elif message.get("type") == "websocket.disconnect":
                logger.info(f"🔌 WebSocket disconnected for user {user_id_for_db}")
                break

    except WebSocketDisconnect as e:
        logger.info(f"🔌 WebSocket disconnect for user {user_id_for_db}: code={e.code}")
    except Exception as e:
        logger.error(f"❌ WebSocket error: {type(e).__name__}: {e}")
        logger.error(traceback.format_exc())
    finally:
        heartbeat.cancel()
        voice_manager.disconnect(user_id_for_db)
        logger.info(f"🧹 Cleanup complete for user {user_id_for_db}")


# ============================================
# ИНИЦИАЛИЗАЦИЯ БАЗЫ ДАННЫХ
# ============================================
async def init_database_tables():
    async with db.get_connection() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                language_code TEXT,
                platform TEXT DEFAULT 'web',
                profile JSONB DEFAULT '{}',
                settings JSONB DEFAULT '{}',
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                last_activity TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                is_active BOOLEAN DEFAULT TRUE
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_user_contexts (
                user_id BIGINT PRIMARY KEY REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                name TEXT,
                age INTEGER,
                gender TEXT,
                city TEXT,
                birth_date DATE,
                timezone TEXT DEFAULT 'Europe/Moscow',
                timezone_offset INTEGER DEFAULT 3,
                communication_mode TEXT DEFAULT 'coach',
                last_context_update TIMESTAMP WITH TIME ZONE,
                weather_cache JSONB,
                weather_cache_time TIMESTAMP WITH TIME ZONE,
                family_status TEXT,
                has_children BOOLEAN DEFAULT FALSE,
                children_ages TEXT,
                work_schedule TEXT,
                job_title TEXT,
                commute_time INTEGER,
                housing_type TEXT,
                has_private_space BOOLEAN DEFAULT FALSE,
                has_car BOOLEAN DEFAULT FALSE,
                support_people TEXT,
                resistance_people TEXT,
                energy_level INTEGER,
                life_context_complete BOOLEAN DEFAULT FALSE,
                awaiting_context TEXT,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_messages (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
                content TEXT NOT NULL,
                metadata JSONB DEFAULT '{}',
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_test_results (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                test_type TEXT NOT NULL,
                results JSONB NOT NULL,
                profile_code TEXT,
                perception_type TEXT,
                thinking_level INTEGER,
                vectors JSONB,
                behavioral_levels JSONB,
                confinement_model JSONB,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_psychologist_thoughts (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                test_result_id BIGINT REFERENCES fredi_test_results(id) ON DELETE SET NULL,
                thought_type TEXT NOT NULL DEFAULT 'psychologist_thought',
                thought_text TEXT NOT NULL,
                thought_summary TEXT,
                metadata JSONB DEFAULT '{}',
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                is_active BOOLEAN DEFAULT TRUE
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_events (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                event_type TEXT NOT NULL,
                event_data JSONB,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_reminders (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                reminder_type TEXT NOT NULL,
                remind_at TIMESTAMP WITH TIME ZONE NOT NULL,
                data JSONB,
                is_sent BOOLEAN DEFAULT FALSE,
                sent_at TIMESTAMP WITH TIME ZONE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_weekend_ideas_cache (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                ideas_text TEXT NOT NULL,
                main_vector TEXT,
                main_level INTEGER,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                expires_at TIMESTAMP WITH TIME ZONE DEFAULT NOW() + INTERVAL '1 hour'
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_morning_messages (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                message_text TEXT NOT NULL,
                message_type TEXT NOT NULL,
                day_number INTEGER DEFAULT 1,
                sent_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_deep_analyses (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                analysis_text TEXT NOT NULL,
                analysis_type TEXT DEFAULT 'deep_analysis',
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                is_active BOOLEAN DEFAULT TRUE
            )
        """)
        # Контактная почта — та, что человек назвал на знакомстве в тесте,
        # чтобы получить разбор файлом. Отдельно от email, потому что email
        # это логин аккаунта: он уникален и идёт в паре с password_hash, и
        # запись адреса туда без пароля закрыла бы человеку регистрацию —
        # /api/auth/register ответил бы ему «email уже занят» на его же
        # собственный адрес. Здесь адрес нужен для одного: письма третьего
        # дня тем, кто прошёл тест и ушёл без аккаунта.
        await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS contact_email TEXT")
        await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE")
        await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS platform TEXT DEFAULT 'web'")
        await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS profile JSONB DEFAULT '{}'::jsonb")
        await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS settings JSONB DEFAULT '{}'::jsonb")
        # locked — разбор сгенерирован без подписки и наружу идёт только
        # превью (deep_preview.py, 25.09.2026). Старые строки — открытые.
        await conn.execute("ALTER TABLE fredi_deep_analyses ADD COLUMN IF NOT EXISTS locked BOOLEAN DEFAULT FALSE")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_deep_analyses_user_id ON fredi_deep_analyses(user_id, created_at DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_messages_user_id_created ON fredi_messages(user_id, created_at DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_events_user_id ON fredi_events(user_id, created_at DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_events_type ON fredi_events(event_type, created_at DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_test_results_user_id ON fredi_test_results(user_id, created_at DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_test_results_profile ON fredi_test_results(profile_code) WHERE profile_code IS NOT NULL")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_reminders_pending ON fredi_reminders(remind_at) WHERE is_sent = FALSE")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_weekend_cache_expires ON fredi_weekend_ideas_cache(expires_at)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_morning_messages_user ON fredi_morning_messages(user_id, sent_at DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_users_last_activity ON fredi_users(last_activity DESC) WHERE is_active = TRUE")

        # Лог расходов на внешние API (DeepSeek, Anthropic, Fish Audio, Deepgram).
        # Каждая запись = один вызов с computed-USD стоимостью.
        # Защита от orphan-sequence из неудачного предыдущего деплоя:
        # если таблицы нет, но её sequence (BIGSERIAL) висит — дропаем seq,
        # иначе CREATE TABLE упадёт с UniqueViolationError на pg_class.
        _api_usage_exists = await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = 'fredi_api_usage')"
        )
        if not _api_usage_exists:
            await conn.execute(
                "DROP SEQUENCE IF EXISTS fredi_api_usage_id_seq CASCADE"
            )
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_api_usage (
                id BIGSERIAL PRIMARY KEY,
                provider TEXT NOT NULL,
                model TEXT,
                feature TEXT,
                tokens_in INTEGER,
                tokens_out INTEGER,
                chars INTEGER,
                seconds DOUBLE PRECISION,
                cost_usd DOUBLE PRECISION DEFAULT 0,
                user_id BIGINT,
                status TEXT DEFAULT 'ok',
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_fredi_api_usage_created "
            "ON fredi_api_usage(created_at DESC)"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_fredi_api_usage_provider "
            "ON fredi_api_usage(provider, created_at DESC)"
        )

        # Глобальные admin-настройки (key/value). Например, активный
        # пресет промпта BasicMode (current/jarvis/house) — переключается
        # из админки без релиза.
        # Защита от orphan-type из неудачного предыдущего деплоя:
        # если таблицы нет, но её композитный тип висит в pg_type — дропаем
        # type, иначе CREATE TABLE упадёт с UniqueViolationError на
        # pg_type_typname_nsp_index.
        _admin_settings_exists = await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = 'fredi_admin_settings')"
        )
        if not _admin_settings_exists:
            await conn.execute("DROP TYPE IF EXISTS fredi_admin_settings CASCADE")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_admin_settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        # «Жизненный опыт» Фреди для BasicMode (паттерны диалогов).
        try:
            from services import life_experience as _life_exp
            await conn.execute(_life_exp.CREATE_TABLE_SQL)
            await conn.execute(_life_exp.CREATE_INDEX_SQL)
        except Exception as _e:
            logger.warning(f"life_experience table init failed: {_e}")

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_push_subscriptions (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                subscription JSONB NOT NULL,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_push_user ON fredi_push_subscriptions(user_id) WHERE is_active = TRUE")

        # Колонка для отслеживания когда последний раз отправляли утреннее сообщение
        await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS last_morning_sent_at TIMESTAMP WITH TIME ZONE")

        # Канал доставки уведомлений: 'push' (default) | 'telegram' | 'max' | 'none'
        await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS notification_channel TEXT DEFAULT 'push'")

        # === Email/password auth (email = логин) ===
        # CITEXT для case-insensitive unique; если расширение недоступно — fallback на TEXT.
        try:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS citext")
            await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS email CITEXT")
        except Exception:
            await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS email TEXT")
        await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS password_hash TEXT")
        await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS email_verified_at TIMESTAMP WITH TIME ZONE")
        await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS password_updated_at TIMESTAMP WITH TIME ZONE")
        # День регистрации: в этот день аккаунт добавляет минуты к
        # анонимным, а не заменяет их (subscription_meter, 12.09.2026).
        await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS registered_at TIMESTAMP WITH TIME ZONE")

        # === reengagement (Phase 1) ===
        # email_opted_in — общий флаг согласия получать win-back сообщения
        # (как email, так и MAX). Дефолт TRUE — при регистрации мы явно
        # просим согласие чек-боксом, но если кто-то регистрировался ДО
        # внедрения чек-бокса, флаг по умолчанию TRUE = маркетинговое
        # решение (можно поменять на FALSE и считать opt-in явным
        # действием — обсуждать).
        await conn.execute(
            "ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS "
            "email_opted_in BOOLEAN DEFAULT TRUE"
        )
        await conn.execute(
            "ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS "
            "email_opted_out_at TIMESTAMP WITH TIME ZONE"
        )

        # Адреса с коротких тестов сайта (PHQ-9, GAD-7, ревность, умение
        # любить). Отдельная таблица, а не fredi_users: аккаунта у этих
        # людей нет, а строка в users без пароля закрыла бы человеку
        # регистрацию его же почтой.
        try:
            from short_test_mail import CREATE_TABLE_SQL as _leads_sql, CREATE_INDEX_SQL as _leads_idx
            await conn.execute(_leads_sql)
            await conn.execute(_leads_idx)
        except Exception as _e:
            logger.warning(f"fredi_test_leads init failed: {_e}")

        # Лог отправок reengagement-кампаний.
        # UNIQUE (user_id, campaign) — дедуп, одну кампанию слать
        # юзеру один раз.
        # opt_out_token — публичный токен в URL отписки/трекинга,
        # привязан 1:1 к строке лога.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_reengagement_log (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                campaign TEXT NOT NULL,
                channel TEXT NOT NULL,
                message_text TEXT,
                delivered BOOLEAN DEFAULT FALSE,
                opt_out_token TEXT UNIQUE,
                sent_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                clicked_at TIMESTAMP WITH TIME ZONE,
                opted_out_at TIMESTAMP WITH TIME ZONE
            )
        """)
        await conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_reeng_user_campaign "
            "ON fredi_reengagement_log (user_id, campaign)"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_reeng_user_sent "
            "ON fredi_reengagement_log (user_id, sent_at DESC)"
        )

        # Нормализация и дедупликация ДО создания уникального индекса —
        # иначе миграция падает, если кто-то успел завести дубли через раннюю версию auth.
        await conn.execute(
            "UPDATE fredi_users SET email = LOWER(TRIM(email)) "
            "WHERE email IS NOT NULL AND email <> LOWER(TRIM(email))"
        )
        # Для каждого лишнего дубля оставляем самого активного (по last_activity),
        # у остальных обнуляем email. Данные не теряются — только утрачивается логин.
        dup_rows = await conn.fetch("""
            WITH ranked AS (
                SELECT user_id, email,
                       ROW_NUMBER() OVER (
                           PARTITION BY email
                           ORDER BY last_activity DESC NULLS LAST, user_id ASC
                       ) AS rn
                FROM fredi_users
                WHERE email IS NOT NULL
            )
            SELECT user_id, email FROM ranked WHERE rn > 1
        """)
        if dup_rows:
            dup_ids = [int(r["user_id"]) for r in dup_rows]
            logger.warning(
                f"⚠️ auth migration: обнаружено {len(dup_ids)} дублей email "
                f"(user_ids={dup_ids}). Обнуляю email у менее активных записей."
            )
            await conn.execute(
                "UPDATE fredi_users SET email = NULL, password_hash = NULL "
                "WHERE user_id = ANY($1::bigint[])",
                dup_ids,
            )

        await conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_fredi_users_email_unique "
            "ON fredi_users(email) WHERE email IS NOT NULL"
        )

        # Серверные сессии авторизации. Храним sha256(token), сам токен — только в HttpOnly cookie.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_auth_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                remember BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                last_seen TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                user_agent TEXT,
                ip_address TEXT
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON fredi_auth_sessions(user_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires ON fredi_auth_sessions(expires_at)")

        # Лог попыток входа — для audit и защиты от brute-force.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_auth_attempts (
                id BIGSERIAL PRIMARY KEY,
                email TEXT,
                ip_address TEXT,
                user_agent TEXT,
                success BOOLEAN DEFAULT FALSE,
                reason TEXT,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_auth_attempts_email_ts ON fredi_auth_attempts(email, created_at DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_auth_attempts_ip_ts ON fredi_auth_attempts(ip_address, created_at DESC)")

        # Токены сброса пин-кода. Храним sha256, ссылка одноразовая, TTL 1 час.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_password_resets (
                token_hash TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                used_at TIMESTAMP WITH TIME ZONE,
                ip_address TEXT,
                user_agent TEXT
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_password_resets_user ON fredi_password_resets(user_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_password_resets_expires ON fredi_password_resets(expires_at)")

        # Таблица связок web_user_id ↔ messenger chat_id (для деплинков из бота)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_messenger_links (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                platform TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                username TEXT,
                linked_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                is_active BOOLEAN DEFAULT TRUE,
                UNIQUE (user_id, platform)
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_messenger_links_user ON fredi_messenger_links(user_id) WHERE is_active = TRUE")
        # Очередь ожидающих PDF-портретов: пользователь нажал «Отправить в MAX»,
        # но мессенджер ещё не привязан. Бот при /start вызовет /api/messenger/link,
        # хук в этом эндпоинте подберёт pending и отправит файл.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_pending_pdfs (
                user_id BIGINT PRIMARY KEY REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                platform TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'test_profile',
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        # Одноразовые токены для скачивания PDF-портрета по ссылке из MAX-бота.
        # MAX Platform API не принимает наш upload (ловит 404), поэтому
        # отправляем юзеру ссылку с подписанным токеном — он скачивает PDF
        # из браузера. TTL 30 дней.
        #
        # Защита от orphan-type. На проде встретилась ситуация, когда
        # pg_type содержит fredi_pdf_tokens, а pg_class — нет (прошлый
        # деплой упал между созданием типа и таблицы). CREATE TABLE
        # IF NOT EXISTS в этом случае падает с UniqueViolation на
        # pg_type_typname_nsp_index.
        #
        # Стратегия: проверяем по pg_class, существует ли реально таблица.
        # Если нет, но в pg_type есть осиротевший row-тип — дропаем его
        # и создаём таблицу заново.
        table_exists = await conn.fetchval(
            "SELECT 1 FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relname = $1 AND n.nspname = current_schema() "
            "AND c.relkind = 'r'",
            "fredi_pdf_tokens",
        )
        if not table_exists:
            type_exists = await conn.fetchval(
                "SELECT 1 FROM pg_type t "
                "JOIN pg_namespace n ON n.oid = t.typnamespace "
                "WHERE t.typname = $1 AND n.nspname = current_schema()",
                "fredi_pdf_tokens",
            )
            if type_exists:
                logger.warning(
                    "fredi_pdf_tokens: orphan composite type without table — dropping"
                )
                try:
                    await conn.execute("DROP TYPE IF EXISTS fredi_pdf_tokens CASCADE")
                except Exception as _e:
                    logger.warning(f"DROP TYPE fredi_pdf_tokens failed: {_e}")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_pdf_tokens (
                token TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                kind TEXT NOT NULL DEFAULT 'test_profile',
                expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_fredi_pdf_tokens_user "
            "ON fredi_pdf_tokens(user_id, expires_at DESC)"
        )
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_mirrors (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                mirror_code TEXT UNIQUE NOT NULL,
                mirror_type TEXT NOT NULL DEFAULT 'web',
                status TEXT NOT NULL DEFAULT 'active',
                friend_user_id BIGINT,
                friend_name TEXT,
                friend_profile_code TEXT,
                friend_vectors JSONB,
                friend_deep_patterns JSONB,
                friend_ai_profile TEXT,
                friend_perception_type TEXT,
                friend_thinking_level INTEGER,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                completed_at TIMESTAMP WITH TIME ZONE
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_mirrors_user_id ON fredi_mirrors(user_id, created_at DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_mirrors_code ON fredi_mirrors(mirror_code)")
        for col, coltype in [
            ("intimate_profile_cache","JSONB"),
            ("intimate_generated_at","TIMESTAMP WITH TIME ZONE"),
            ("four_f_cache","JSONB"),
            ("four_f_generated_at","TIMESTAMP WITH TIME ZONE"),
            ("brief_profile_cache","TEXT"),
        ]:
            try:
                await conn.execute(f"ALTER TABLE fredi_mirrors ADD COLUMN IF NOT EXISTS {col} {coltype}")
            except Exception:
                pass
        # Anchors table
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_anchors (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'calm',
                source TEXT DEFAULT 'own',
                source_detail TEXT,
                modality TEXT DEFAULT 'auditory',
                trigger_text TEXT,
                phrase TEXT,
                icon TEXT DEFAULT '⚓',
                state_icon TEXT,
                state_name TEXT,
                uses INTEGER DEFAULT 0,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_anchors_user_id ON fredi_anchors(user_id, created_at DESC)")
        for col, coltype in [("type", "TEXT DEFAULT 'anchor'"), ("instruction_steps", "JSONB"), ("program_json", "JSONB"), ("recommended_stimuli", "JSONB")]:
            try:
                await conn.execute(f"ALTER TABLE fredi_anchors ADD COLUMN IF NOT EXISTS {col} {coltype}")
            except Exception:
                pass
        # Dreams table
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_dreams (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                dream_text TEXT NOT NULL,
                interpretation TEXT,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_dreams_user_id ON fredi_dreams(user_id, created_at DESC)")
        # Chats table
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_chats (
                id BIGSERIAL PRIMARY KEY,
                user_id_1 BIGINT NOT NULL,
                user_id_2 BIGINT NOT NULL,
                last_message_text TEXT,
                last_message_at TIMESTAMP WITH TIME ZONE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                UNIQUE(user_id_1, user_id_2)
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_chats_user1 ON fredi_chats(user_id_1, last_message_at DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_chats_user2 ON fredi_chats(user_id_2, last_message_at DESC)")
        # Chat messages table
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_chat_messages (
                id BIGSERIAL PRIMARY KEY,
                chat_id BIGINT REFERENCES fredi_chats(id) ON DELETE CASCADE,
                sender_id BIGINT NOT NULL,
                text TEXT NOT NULL,
                is_read BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_chat_messages_chat ON fredi_chat_messages(chat_id, created_at)")
        # metadata на сообщении — нужно для inline-кнопок (напр. запрос доступа к профилю)
        try:
            await conn.execute("ALTER TABLE fredi_chat_messages ADD COLUMN IF NOT EXISTS metadata JSONB DEFAULT '{}'")
        except Exception:
            pass
        # New table: fredi_user_data (shared with bots)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_user_data (
                user_id BIGINT PRIMARY KEY REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                data JSONB NOT NULL,
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fredi_user_devices (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                device_id TEXT NOT NULL UNIQUE,
                fingerprint_hash TEXT NOT NULL,
                fingerprint JSONB NOT NULL,
                user_agent TEXT,
                ip_address TEXT,
                first_seen TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                last_seen TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_user_devices_user_id ON fredi_user_devices(user_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_user_devices_fp_hash ON fredi_user_devices(fingerprint_hash)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_fredi_user_devices_last_seen ON fredi_user_devices(last_seen DESC)")
        # Add columns to fredi_test_results that exist in bots
        for col, coltype in [
            ("deep_patterns", "JSONB"),
            ("current_destination", "JSONB"),
            ("current_route", "JSONB"),
        ]:
            try:
                await conn.execute(f"ALTER TABLE fredi_test_results ADD COLUMN IF NOT EXISTS {col} {coltype}")
            except Exception:
                pass

        # ==== PROFILE / PRIVACY (idempotent) ====
        try:
            await conn.execute("ALTER TABLE fredi_users ADD COLUMN IF NOT EXISTS profile_photo TEXT")
            for col in ("bio", "occupation", "telegram", "instagram", "phone", "email"):
                await conn.execute(f"ALTER TABLE fredi_user_contexts ADD COLUMN IF NOT EXISTS {col} TEXT")
            await conn.execute("ALTER TABLE fredi_user_contexts ADD COLUMN IF NOT EXISTS privacy JSONB DEFAULT '{}'::jsonb")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_profile_access (
                    id SERIAL PRIMARY KEY,
                    owner_id BIGINT NOT NULL,
                    requester_id BIGINT NOT NULL,
                    field_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    resolved_at TIMESTAMPTZ,
                    UNIQUE (owner_id, requester_id, field_name)
                )
            """)
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_profile_access_owner_status ON fredi_profile_access(owner_id, status)")

            # Уведомления пользователя (для вкладки «Уведомления» в Сообщениях).
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_notifications (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                    type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT,
                    data JSONB DEFAULT '{}',
                    is_read BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fredi_notifications_user_unread "
                "ON fredi_notifications(user_id, is_read, created_at DESC)"
            )

            # Профиль менструального цикла (модуль «Гормоны» → «Циклы»).
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_cycle_profiles (
                    user_id BIGINT PRIMARY KEY REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                    last_period_date DATE NOT NULL,
                    cycle_length INT NOT NULL DEFAULT 28 CHECK (cycle_length BETWEEN 20 AND 45),
                    period_length INT NOT NULL DEFAULT 5 CHECK (period_length BETWEEN 1 AND 10),
                    notifications_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    advance_days INT NOT NULL DEFAULT 2 CHECK (advance_days BETWEEN 0 AND 7),
                    last_notified_cycle_start DATE,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fredi_cycle_profiles_notif "
                "ON fredi_cycle_profiles(notifications_enabled) WHERE notifications_enabled = TRUE"
            )
        except Exception as e:
            logger.warning(f"profile/privacy migration warning: {e}")

        logger.info("✅ Все таблицы и индексы созданы")


# ============================================
# ФОНОВЫЕ ЗАДАЧИ
# ============================================
# Сколько хранить диалоги и события. До 5 сентября 2026 задача раз в час
# удаляла все сообщения старше 30 дней — у всех, включая вернувшихся и
# подписчиков. Выгрузка диалогов начиналась 8 августа, хотя разговоры
# шли с весны: их стёр этот же цикл. Для продукта, который продаёт «я тебя
# помню», это било по главному: память Фреди о человеке кончалась через
# месяц. По умолчанию сообщения теперь не удаляются (0 = хранить всегда),
# события аналитики живут год. Оба срока задаются в env.
MESSAGE_RETENTION_DAYS = int(os.environ.get("MESSAGE_RETENTION_DAYS", "0") or 0)
EVENTS_RETENTION_DAYS = int(os.environ.get("EVENTS_RETENTION_DAYS", "365") or 365)


async def cleanup_old_data():
    while True:
        try:
            await asyncio.sleep(3600)
            async with db.get_connection() as conn:
                if MESSAGE_RETENTION_DAYS > 0:
                    await conn.execute(
                        "DELETE FROM fredi_messages WHERE created_at < NOW() - ($1 || ' days')::interval",
                        str(MESSAGE_RETENTION_DAYS))
                if EVENTS_RETENTION_DAYS > 0:
                    await conn.execute(
                        "DELETE FROM fredi_events WHERE created_at < NOW() - ($1 || ' days')::interval",
                        str(EVENTS_RETENTION_DAYS))
                await conn.execute("DELETE FROM fredi_weekend_ideas_cache WHERE expires_at < NOW()")
                await conn.execute("UPDATE fredi_users SET is_active = FALSE WHERE last_activity < NOW() - INTERVAL '90 days' AND is_active = TRUE")
                logger.info("🧹 Cleanup completed")
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Cleanup error: {e}")


async def send_reminders():
    while True:
        try:
            await asyncio.sleep(60)
            async with db.get_connection() as conn:
                reminders = await conn.fetch("SELECT * FROM fredi_reminders WHERE is_sent = FALSE AND remind_at <= NOW() LIMIT 100")
                for reminder in reminders:
                    try:
                        logger.info(f"📬 Sending reminder {reminder['id']} to user {reminder['user_id']}")
                        await conn.execute("UPDATE fredi_reminders SET is_sent = TRUE, sent_at = NOW() WHERE id = $1", reminder['id'])
                    except Exception as e:
                        logger.error(f"Failed to send reminder {reminder['id']}: {e}")
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Reminders error: {e}")


async def update_metrics():
    while True:
        try:
            await asyncio.sleep(300)
            async with db.get_connection() as conn:
                active_24h = await conn.fetchval("SELECT COUNT(DISTINCT user_id) FROM fredi_events WHERE created_at > NOW() - INTERVAL '24 hours'")
                messages_1h = await conn.fetchval("SELECT COUNT(*) FROM fredi_messages WHERE created_at > NOW() - INTERVAL '1 hour'")
                new_tests = await conn.fetchval("SELECT COUNT(*) FROM fredi_test_results WHERE created_at > NOW() - INTERVAL '24 hours'")
                logger.info(f"📊 Metrics: active_24h={active_24h}, messages_1h={messages_1h}, new_tests={new_tests}")
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Metrics error: {e}")


async def _send_via_telegram(chat_id: str, text: str) -> bool:
    """Шлёт сообщение через Telegram Bot API напрямую."""
    token = os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        logger.warning("TELEGRAM_TOKEN не задан — не могу отправить через Telegram")
        return False
    try:
        import httpx
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "Markdown", "disable_web_page_preview": True}
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(url, json=payload)
            if r.status_code == 200:
                return True
            logger.error(f"Telegram sendMessage failed: {r.status_code} {r.text[:200]}")
            return False
    except Exception as e:
        logger.error(f"Telegram send error: {e}")
        return False


async def _send_via_max(chat_id: str, text: str) -> bool:
    """Шлёт сообщение через Max Platform API напрямую."""
    token = os.environ.get("MAX_TOKEN")
    if not token:
        logger.warning("MAX_TOKEN не задан — не могу отправить через Max")
        return False
    try:
        import httpx
        url = "https://platform-api.max.ru/messages"
        params = {"chat_id": chat_id}
        body = {"text": text, "attachments": [], "format": "markdown", "notify": True}
        headers = {"Authorization": token, "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=15.0, verify=False) as client:
            r = await client.post(url, params=params, json=body, headers=headers)
            if r.status_code in (200, 201):
                return True
            logger.error(f"Max sendMessage failed: {r.status_code} {r.text[:200]}")
            return False
    except Exception as e:
        logger.error(f"Max send error: {e}")
        return False


async def _issue_pdf_token(user_id: int, kind: str = "test_profile",
                            ttl_seconds: int = 30 * 86400) -> str:
    """Создаёт одноразовую длинную случайную ссылку для скачивания PDF."""
    import secrets
    from datetime import datetime, timedelta, timezone
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
    async with db.get_connection() as conn:
        await conn.execute(
            "INSERT INTO fredi_pdf_tokens (token, user_id, kind, expires_at) "
            "VALUES ($1, $2, $3, $4)",
            token, int(user_id), kind, expires_at,
        )
    return token


# Прод живёт на Amvera. Значение по умолчанию оставалось от Render, и
# 15.09.2026 это вышло наружу: в письме с разбором ссылка «если вложение
# не открылось, файл лежит здесь» вела на fredi-backend-flz2.onrender.com,
# а тот отдаёт 503 — хостинга давно нет. Переменную окружения на Amvera
# никто не ставил, потому что до письма ссылку видели только в MAX.
# Значение по умолчанию обязано указывать на живой прод: окружение его
# перекрывает, но когда его нет — ссылка должна работать, а не ломаться.
# С 14.10.2026 — новый адрес после аварии региона Москва_0 у Amvera.
_DEFAULT_PUBLIC_BASE = "https://fffred-ddd989.mia0.amvera.tech"


def _public_base_url() -> str:
    """Базовый URL бэка (для построения скачиваемых ссылок)."""
    base = (os.environ.get("PUBLIC_API_BASE_URL")
            or os.environ.get("APP_BASE_URL")
            or _DEFAULT_PUBLIC_BASE)
    return base.rstrip("/")


async def _send_max_text_with_link(chat_id: str, text: str, link_url: str,
                                    button_label: str = "📄 Открыть портрет") -> bool:
    """
    Шлёт в MAX текстовое сообщение с inline-кнопкой-ссылкой.
    Это работающая альтернатива загрузке файла: MAX Platform API
    не принимает наш upload (на /uploads ловим 404), а текст с
    кнопкой-линком ходит штатно.
    """
    token = os.environ.get("MAX_TOKEN")
    if not token:
        logger.warning("MAX_TOKEN не задан — пропускаю отправку в Max")
        return False
    try:
        import httpx
        body = {
            "text": text,
            "format": "markdown",
            "notify": True,
            "attachments": [{
                "type": "inline_keyboard",
                "payload": {
                    "buttons": [[{
                        "type": "link",
                        "text": button_label,
                        "url": link_url,
                    }]]
                }
            }],
        }
        headers = {"Authorization": token, "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=15.0, verify=False) as client:
            r = await client.post(
                "https://platform-api.max.ru/messages",
                params={"chat_id": chat_id},
                json=body, headers=headers,
            )
            if r.status_code in (200, 201):
                return True
            # На случай, если в БД лежит user_id вместо chat_id
            if r.status_code == 404 and "dialog.not.found" in r.text:
                r = await client.post(
                    "https://platform-api.max.ru/messages",
                    params={"user_id": chat_id},
                    json=body, headers=headers,
                )
                if r.status_code in (200, 201):
                    return True
            logger.error(f"MAX sendMessage(link) failed: {r.status_code} {r.text[:200]}")
            return False
    except Exception as e:
        logger.error(f"MAX send link error: {e}")
        return False


async def _build_test_pdf_for_user(user_id: int) -> Optional[bytes]:
    """
    Генерирует «полный отчёт» PDF: профиль теста + AI-комментарий +
    мысли психолога. Возвращает bytes или None, если нет данных.
    """
    try:
        profile = await user_repo.get_profile(int(user_id)) or {}
    except Exception as e:
        logger.error(f"_build_test_pdf_for_user: get_profile failed: {e}")
        return None
    has_data = bool(profile.get("profile_data") or profile.get("ai_generated_profile")
                    or profile.get("behavioral_levels"))
    if not has_data:
        return None
    try:
        async with db.get_connection() as conn:
            ctx_name = await conn.fetchval(
                "SELECT name FROM fredi_user_contexts WHERE user_id = $1", int(user_id)
            )
    except Exception:
        ctx_name = None
    # Мысли психолога — отдельное поле, лежит в fredi_psychologist_thoughts.
    psychologist_thought = None
    try:
        psychologist_thought = await user_repo.get_psychologist_thought(int(user_id))
    except Exception as e:
        logger.warning(f"get_psychologist_thought failed (non-fatal): {e}")
    # Рекомендации в файл: он единственное, что останется у человека через
    # неделю, и без них разбор заканчивается описанием, а не шагом. Берём
    # тот же кэш, что показан на экране, — ничего не выдумываем и ничего
    # не пересчитываем.
    recs = None
    try:
        recs = profile.get("test_recommendations")
        if not isinstance(recs, list) or not recs:
            recs = ai_service._get_recommendations_fallback(profile) or None
    except Exception as e:
        logger.warning(f"_build_test_pdf_for_user: recs skipped ({e})")
    try:
        from test_pdf import generate_test_pdf_bytes
        return generate_test_pdf_bytes(
            profile, user_name=ctx_name,
            psychologist_thought=psychologist_thought,
            recommendations=recs,
        )
    except Exception as e:
        logger.error(f"generate_test_pdf_bytes failed: {e}")
        return None


async def _deliver_test_pdf_to_messenger(user_id: int, platform: str) -> bool:
    """
    Тянет chat_id из fredi_messenger_links и шлёт ссылку на PDF-портрет
    (с inline-кнопкой). MAX Platform API не принимает upload файла, поэтому
    отдаём ссылку — пользователь скачивает PDF из браузера.
    """
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT chat_id FROM fredi_messenger_links "
                "WHERE user_id = $1 AND platform = $2 AND is_active = TRUE",
                int(user_id), platform,
            )
        if not row:
            return False
        # Проверяем, что профиль есть — без него ссылка бесполезна.
        pdf_bytes = await _build_test_pdf_for_user(int(user_id))
        if not pdf_bytes:
            return False
        token = await _issue_pdf_token(int(user_id), kind="test_profile")
        link_url = f"{_public_base_url()}/api/test/portrait-pdf?token={token}"
        caption = (
            "Это твой полный отчёт по тесту — профиль, AI-комментарий и "
            "мысли психолога. Открой ссылку, PDF загрузится в браузер.\n\n"
            "Без давления: я не буду писать сюда без причины. Если захочешь "
            "напоминания о практиках — включи их в настройках, отвязать "
            "можно в любой момент."
        )
        if platform == "max":
            return await _send_max_text_with_link(row["chat_id"], caption,
                                                   link_url,
                                                   "📄 Скачать отчёт")
        return False
    except Exception as e:
        logger.error(f"_deliver_test_pdf_to_messenger error: {e}")
        return False


class EmailTestPdfIn(BaseModel):
    user_id: int
    email: Optional[str] = None


@app.post("/api/test/email-pdf")
@limiter.limit("5/minute")
async def email_test_pdf(request: Request, data: EmailTestPdfIn):
    """Разбор теста письмом, файлом.

    Почту человек оставляет на знакомстве, в одном ряду с городом и
    возрастом, и оставляет за дело: PDF приходит письмом и остаётся у
    него, даже когда вкладка закрыта. Для нас это единственный канал,
    которым вернувшегося вообще можно позвать обратно.

    Адрес берётся из тела запроса, а если его там нет — из контекста
    (туда его кладёт тот же экран знакомства) или из аккаунта. Ссылка в
    письме стоит рядом с вложением: почтовые клиенты режут крупные
    приложения, и без ссылки человек остался бы ни с чем.
    """
    uid = int(data.user_id)
    email = (data.email or "").strip()
    if not email:
        try:
            ctx = await context_repo.get(uid) or {}
            email = str(ctx.get("email") or "").strip()
        except Exception:
            email = ""
    if not email:
        try:
            async with db.get_connection() as conn:
                email = (await conn.fetchval(
                    "SELECT email FROM fredi_users WHERE user_id = $1", uid) or "").strip()
        except Exception:
            email = ""
    if not email or "@" not in email:
        return {"success": False, "error": "no_email"}

    # Адрес сохраняем у себя: он нужен не только сейчас. Письмо третьего
    # дня — единственный способ позвать обратно того, кто прошёл тест и
    # ушёл, а таких большинство. Пишем в contact_email, а не в email:
    # email — логин аккаунта, и адрес без пароля закрыл бы человеку
    # регистрацию его же почтой. Свой аккаунтный email не трогаем.
    try:
        async with db.get_connection() as conn:
            await conn.execute(
                "UPDATE fredi_users SET contact_email = $2 "
                "WHERE user_id = $1 AND email IS DISTINCT FROM $2",
                uid, email,
            )
    except Exception as e:
        logger.warning(f"email_test_pdf: contact_email not saved (non-fatal): {e}")

    pdf_bytes = await _build_test_pdf_for_user(uid)
    if not pdf_bytes:
        return {"success": False, "error": "profile_not_ready"}

    try:
        token = await _issue_pdf_token(uid)
        link = f"{_public_base_url()}/api/test/portrait-pdf?token={token}"
    except Exception as e:
        logger.warning(f"email_test_pdf: token failed (non-fatal): {e}")
        link = ""

    # Приглашение на курс, который Фреди рекомендовал по этому же тесту
    # (решение владельца 15.09.2026). Не «вот наш каталог», а один курс,
    # выбранный по результату: человек, который только что прочитал про
    # себя разбор, — единственный, кто готов действовать. Курс берётся из
    # тех же рекомендаций, что он видит на экране: выдумывать названия и
    # адреса нельзя, по придуманному имени он ничего не найдёт.
    course = None
    try:
        prof = await user_repo.get_profile(uid) or {}
        recs = prof.get("test_recommendations")
        if not isinstance(recs, list) or not recs:
            recs = ai_service._get_recommendations_fallback(prof) or []
        for it in recs:
            if isinstance(it, dict) and it.get("type") == "course" and it.get("url"):
                course = it
                break
    except Exception as e:
        logger.warning(f"email_test_pdf: course pick failed (non-fatal): {e}")

    from html import escape as _esc_html

    SITE = "https://meysternlp.ru"
    course_text = course_html = ""
    if course:
        c_url = course["url"] if str(course["url"]).startswith("http") else SITE + course["url"]
        c_title = str(course.get("title") or "Курс Лектория")
        # Личное «почему именно он» в письмо не переносим, хотя оно есть в
        # рекомендации: на экране эти строки написаны на «ты», а письмо
        # идёт на «вы», и в одном абзаце это читается как склейка двух
        # чужих текстов. Разбор человек уже прочитал — здесь довольно
        # назвать курс, сказать, что он бесплатный, и что его можно
        # слушать.
        course_text = (
            f"Что с этим делать: {c_title}. Фреди выбрал его по вашему разбору.\n"
            "Курс открыт целиком и бесплатно, без регистрации. У каждой лекции есть "
            "аудиоверсия — можно слушать за рулём, на прогулке и в дороге, читать "
            "необязательно.\n"
            f"{c_url}"
        )
        course_html = (
            '<div style="border-left:3px solid #3b82ff;padding-left:12px;margin:18px 0">'
            f'<p><b>Что с этим делать: <a href="{c_url}">{_esc_html(c_title)}</a></b><br>'
            'Фреди выбрал его по вашему разбору.</p>'
            '<p>Курс открыт целиком и бесплатно, без регистрации. У каждой лекции есть '
            'аудиоверсия — можно слушать за рулём, на прогулке и в дороге, читать '
            'необязательно.</p></div>'
        )

    subject = "Ваш разбор теста — Фреди"
    body = (
        "Здравствуйте!\n\n"
        "Во вложении — разбор вашего теста: восприятие, мышление, поведение, "
        "точка роста и глубинные паттерны.\n\n"
        + (f"Если вложение не открылось, файл лежит здесь: {link}\n\n" if link else "")
        + "Разбор — не приговор и не ярлык. Это описание того, как вы обычно "
        "поступаете; менять привычный ход можно, и именно об этом с вами "
        "говорит Фреди.\n\n"
        + (course_text + "\n\n" if course_text else "")
        + "Вернуться к разговору можно в любой момент — Фреди здесь:\n"
        "https://meysternlp.ru/fredi/\n\n"
        "— Фреди, виртуальный психолог\n"
    )
    html = (
        "<p>Здравствуйте!</p>"
        "<p>Во вложении — разбор вашего теста: восприятие, мышление, поведение, "
        "точка роста и глубинные паттерны.</p>"
        + (f'<p>Если вложение не открылось, файл лежит <a href="{link}">здесь</a>.</p>' if link else "")
        + "<p>Разбор — не приговор и не ярлык. Это описание того, как вы обычно "
        "поступаете; менять привычный ход можно, и именно об этом с вами "
        "говорит Фреди.</p>"
        + course_html
        # Кнопка возврата. Письмо читают через дни после теста, и адрес к
        # этому моменту человек уже не помнит: без кнопки он остаётся с
        # разбором на руках и без двери обратно.
        + '<p style="margin:22px 0 8px">'
          '<a href="https://meysternlp.ru/fredi/" '
          'style="display:inline-block;background:#3b82ff;color:#fff;'
          'text-decoration:none;padding:13px 24px;border-radius:26px;'
          'font-weight:700;font-size:15px">Поговорить с Фреди</a></p>'
          '<p style="font-size:13px;color:#6b7280">Или наберите в браузере '
          '<a href="https://meysternlp.ru/fredi/">meysternlp.ru/fredi</a> — '
          'разговор продолжится с того места, где вы остановились.</p>'
        + '<p>— Фреди, виртуальный психолог</p>'
    )

    sent = False
    if email_service:
        sent = await email_service.send(
            email, subject, body, html=html,
            attachments=[("razbor-testa-fredi.pdf", pdf_bytes, "pdf")],
        )
    await log_event(uid, "test_pdf_emailed", {"sent": bool(sent), "has_link": bool(link)})
    return {"success": bool(sent), "link": link or None}


class ShortTestMailIn(BaseModel):
    test: str
    band: str
    score: Optional[int] = None
    email: str


@app.post("/api/test/email-short")
@limiter.limit("5/minute")
async def email_short_test(request: Request, data: ShortTestMailIn):
    """Результат короткого теста сайта — письмом, и адрес остаётся у нас.

    Короткие тесты (PHQ-9, GAD-7, ревность, умение любить) живут на
    статических страницах, вне приложения: аккаунта у человека нет и
    user_id взять неоткуда. Адрес поэтому ложится в отдельную таблицу
    fredi_test_leads, а не в fredi_users — записывать в users строку без
    пароля значило бы закрыть человеку регистрацию его же почтой.

    Тело запроса несёт только ключ теста, полосу результата и балл.
    Текст письма собирается на сервере из своего каталога: если
    принимать готовый разбор со страницы, ручка становится открытым
    ретранслятором и нашим именем можно разослать что угодно.
    """
    import secrets
    from short_test_mail import valid, build_letter

    email = (data.email or "").strip().lower()
    if not email or "@" not in email or len(email) > 254:
        return {"success": False, "error": "bad_email"}
    if not valid(data.test, data.band, data.score):
        return {"success": False, "error": "unknown_test"}

    token = secrets.token_urlsafe(24)
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                """INSERT INTO fredi_test_leads (email, test, band, score, opt_out_token)
                   VALUES ($1, $2, $3, $4, $5) RETURNING id""",
                email, data.test, data.band, data.score, token,
            )
            lead_id = int(row["id"]) if row else 0
            # Отписался раньше — письма больше не шлём, ни это, ни третьего дня.
            opted = await conn.fetchval(
                "SELECT 1 FROM fredi_test_leads "
                "WHERE email = $1 AND opted_out_at IS NOT NULL LIMIT 1", email)
    except Exception as e:
        logger.warning(f"email_short_test: lead not saved (non-fatal): {e}")
        lead_id, opted = 0, None

    if opted:
        return {"success": False, "error": "opted_out"}

    optout = f"{_public_base_url()}/api/reengagement/optout?t={token}"
    subject, text, html = build_letter(data.test, data.band, data.score, optout)

    sent = False
    if email_service:
        try:
            sent = await email_service.send(email, subject, text, html=html)
        except Exception as e:
            logger.warning(f"email_short_test: send failed: {e}")
    logger.info(f"[short-test] {data.test}/{data.band} → {email[:3]}***: sent={bool(sent)} lead={lead_id}")
    return {"success": bool(sent)}


@app.get("/api/test/portrait-pdf")
async def download_test_portrait_pdf(token: str = ""):
    """Скачивание PDF-портрета по одноразовому токену из MAX-сообщения."""
    from fastapi.responses import Response
    if not token:
        return Response(status_code=400, content=b"token required")
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT user_id, kind FROM fredi_pdf_tokens "
                "WHERE token = $1 AND expires_at > NOW()",
                token,
            )
        if not row:
            return Response(status_code=404, content=b"token not found or expired")
        pdf_bytes = await _build_test_pdf_for_user(int(row["user_id"]))
        if not pdf_bytes:
            return Response(status_code=404, content=b"profile not ready")
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": 'inline; filename="fredi_portrait.pdf"',
                "Cache-Control": "private, max-age=300",
            },
        )
    except Exception as e:
        logger.error(f"download_test_portrait_pdf error: {e}")
        return Response(status_code=500, content=b"internal error")


async def _deliver_morning_message(user_id: int, channel: str, title: str, body_short: str, full_text: str) -> bool:
    """
    Маршрутизирует доставку утреннего сообщения по выбранному каналу.
    push: только короткий body (полный текст читается в приложении).
    telegram/max: полный текст (мессенджеры не имеют ограничения).
    none: ничего не отправляем.
    """
    if channel == "none":
        return False

    if channel == "push":
        if push_service:
            return await push_service.send_to_user(user_id, title, body_short, "/")
        return False

    if channel in ("telegram", "max"):
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT chat_id FROM fredi_messenger_links "
                "WHERE user_id = $1 AND platform = $2 AND is_active = TRUE",
                user_id, channel
            )
        if not row:
            logger.info(f"User {user_id}: канал {channel} выбран, но мессенджер не привязан — fallback на push")
            if push_service:
                return await push_service.send_to_user(user_id, title, body_short, "/")
            return False

        chat_id = row["chat_id"]
        if channel == "telegram":
            return await _send_via_telegram(chat_id, full_text)
        return await _send_via_max(chat_id, full_text)

    return False


async def life_experience_scheduler():
    """
    Раз в минуту проверяет UTC-время. В 03:00 UTC (когда нагрузка минимальна)
    запускает один LLM-проход по BasicMode-диалогам за прошедшие 24 часа.
    Двойной запуск в одни сутки исключён через last_run_date.
    """
    from datetime import timezone as _tz
    from services import life_experience as _life_exp

    last_run_date = None
    logger.info("🧠 Life experience scheduler запущен (03:00 UTC daily)")

    while True:
        try:
            await asyncio.sleep(60)
            now = datetime.now(_tz.utc)
            if now.hour == 3 and last_run_date != now.date():
                last_run_date = now.date()
                count = await _life_exp.run_daily_aggregation()
                logger.info(f"🧠 life_experience daily run: {count} patterns")
        except asyncio.CancelledError:
            logger.info("🛑 Life experience scheduler остановлен")
            break
        except Exception as e:
            logger.error(f"life_experience_scheduler error: {e}")


async def morning_messages_scheduler():
    """
    Каждую минуту проверяет всех пользователей с пройденным тестом
    и активной push-подпиской. Если у пользователя сейчас 9:00-9:05
    по местному времени и день недели пн-пт, и сегодня ещё не отправляли —
    генерирует короткое утреннее сообщение (или пятничное с идеями на выходные)
    и шлёт через Web Push.
    """
    from datetime import timezone as _tz
    logger.info("🌅 Morning messages scheduler запущен")

    while True:
        try:
            await asyncio.sleep(60)

            if morning_manager is None or push_service is None:
                continue

            now_utc = datetime.now(_tz.utc)

            async with db.get_connection() as conn:
                # Все юзеры с пройденным тестом и каналом доставки ≠ 'none',
                # у которых либо есть push-подписка, либо привязан мессенджер.
                # Окончательный фильтр по локальному времени — ниже.
                # Юзеров с активным 21-дневным планом исключаем — пока он
                # формирует навык, ежедневная тренировка важнее общего утреннего
                # сообщения, и два пуша в одно окно — это шум.
                rows = await conn.fetch("""
                    SELECT u.user_id,
                           u.profile,
                           u.last_morning_sent_at,
                           COALESCE(u.notification_channel, 'push') AS notification_channel,
                           c.name, c.gender, c.timezone_offset,
                           c.city,
                           c.weather_cache,
                           c.weather_cache_time
                    FROM fredi_users u
                    LEFT JOIN fredi_user_contexts c ON c.user_id = u.user_id
                    WHERE u.is_active = TRUE
                      AND COALESCE(u.notification_channel, 'push') <> 'none'
                      AND NOT EXISTS (
                          SELECT 1 FROM fredi_skill_plans sp
                          WHERE sp.user_id = u.user_id
                            AND sp.channel IS NOT NULL
                            AND sp.channel <> 'none'
                            AND sp.started_at IS NOT NULL
                            AND (NOW() - sp.started_at) < INTERVAL '21 days'
                      )
                      AND (
                          EXISTS (
                              SELECT 1 FROM fredi_push_subscriptions ps
                              WHERE ps.user_id = u.user_id AND ps.is_active = TRUE
                          )
                          OR EXISTS (
                              SELECT 1 FROM fredi_messenger_links ml
                              WHERE ml.user_id = u.user_id AND ml.is_active = TRUE
                          )
                      )
                """)

            sent_count = 0
            for row in rows:
                try:
                    user_id = row["user_id"]
                    profile = row["profile"] or {}
                    if isinstance(profile, str):
                        try:
                            profile = json.loads(profile)
                        except Exception:
                            profile = {}
                    if not (profile.get("profile_data") or profile.get("ai_generated_profile")):
                        continue

                    tz_offset = row["timezone_offset"] if row["timezone_offset"] is not None else 3
                    local_now = now_utc + timedelta(hours=int(tz_offset))
                    local_hour = local_now.hour
                    local_weekday = local_now.weekday()  # 0=пн, 4=пт, 5=сб

                    # Только пн-пт и только в окне 9:00-9:05 местного времени
                    if local_weekday > 4 or local_hour != 9 or local_now.minute > 5:
                        continue

                    # АТОМАРНЫЙ CLAIM: пытаемся «забронировать» слот через
                    # UPDATE ... WHERE ... RETURNING. Только один воркер
                    # из всех реплик выиграет эту операцию — остальные
                    # получат пустой результат и скипнут юзера.
                    # Это защита от двойной отправки при многопроцессном
                    # развёртывании (Render --workers 2+, несколько реплик).
                    async with db.get_connection() as claim_conn:
                        claimed = await claim_conn.fetchval(
                            """
                            UPDATE fredi_users
                            SET last_morning_sent_at = NOW()
                            WHERE user_id = $1
                              AND (
                                last_morning_sent_at IS NULL
                                OR ((last_morning_sent_at AT TIME ZONE 'UTC')
                                    + make_interval(hours => $2))::date
                                   < ((NOW() AT TIME ZONE 'UTC')
                                      + make_interval(hours => $2))::date
                              )
                            RETURNING user_id
                            """,
                            user_id, int(tz_offset),
                        )
                    if not claimed:
                        # Кто-то другой уже забрал слот — пропускаем.
                        continue

                    # Готовим контекст
                    weather_cache = row["weather_cache"]
                    if isinstance(weather_cache, str):
                        try:
                            weather_cache = json.loads(weather_cache)
                        except Exception:
                            weather_cache = None

                    # Если город известен, а кэш пустой или старше 2 часов — тянем свежую погоду.
                    city = (row["city"] or "").strip() if row["city"] else ""
                    if city and weather_service is not None:
                        cache_age_ok = False
                        if weather_cache:
                            wct = row["weather_cache_time"]
                            if wct:
                                try:
                                    wct_utc = wct.astimezone(_tz.utc) if wct.tzinfo else wct.replace(tzinfo=_tz.utc)
                                    cache_age_ok = (now_utc - wct_utc) < timedelta(hours=2)
                                except Exception:
                                    cache_age_ok = False
                        if not cache_age_ok:
                            try:
                                fresh = await weather_service.get_weather(city)
                                if fresh:
                                    # Сохраняем новый кэш обратно в контекст пользователя.
                                    async with db.get_connection() as wconn:
                                        await wconn.execute(
                                            """
                                            UPDATE fredi_user_contexts
                                            SET weather_cache = $1::jsonb,
                                                weather_cache_time = NOW()
                                            WHERE user_id = $2
                                            """,
                                            json.dumps(fresh), user_id,
                                        )
                                    weather_cache = fresh
                            except Exception as _we:
                                logger.warning(f"morning weather refresh failed for {user_id}: {_we}")

                    context = {
                        "name": row["name"] or "друг",
                        "gender": row["gender"] or "other",
                        "city": city,
                        "weather_cache": weather_cache,
                        "timezone_offset": tz_offset,
                    }

                    # Считаем баллы по векторам
                    scores = {}
                    for k in ["СБ", "ТФ", "УБ", "ЧВ"]:
                        levels = profile.get("behavioral_levels", {}).get(k, [])
                        scores[k] = sum(levels) / len(levels) if levels else 3

                    # day = 1..5 = пн..пт
                    day = local_weekday + 1

                    message = await morning_manager.generate_morning_message(
                        user_id=user_id,
                        user_name=context["name"],
                        scores=scores,
                        profile_data=profile,
                        context=context,
                        day=day
                    )

                    # Сохраняем полный текст
                    # last_morning_sent_at уже выставлен атомарным claim'ом выше.
                    # Здесь только сохраняем сам текст сообщения.
                    async with db.get_connection() as conn2:
                        await conn2.execute(
                            "INSERT INTO fredi_morning_messages (user_id, message_text, message_type, day_number) VALUES ($1, $2, $3, $4)",
                            user_id, message, "weekend" if day == 5 else "morning", day
                        )

                    # Маршрутизация по выбранному каналу
                    title = "🎉 Идеи на выходные" if day == 5 else "🌅 Доброе утро от Фреди"
                    body_short = re.sub(r'\*\*(.*?)\*\*', r'\1', message)
                    body_short = body_short.replace('\n', ' ').strip()
                    if len(body_short) > 120:
                        body_short = body_short[:117] + "..."

                    channel = row["notification_channel"] or "push"
                    delivered = await _deliver_morning_message(
                        user_id=user_id,
                        channel=channel,
                        title=title,
                        body_short=body_short,
                        full_text=message,
                    )
                    if delivered:
                        sent_count += 1
                        logger.info(f"🌅 Morning sent to user {user_id} via {channel} (day={day})")
                    else:
                        logger.warning(f"🌅 Morning NOT delivered to user {user_id} via {channel}")

                except Exception as e:
                    logger.error(f"Morning scheduler error for user {row.get('user_id')}: {e}")

            if sent_count:
                logger.info(f"🌅 Morning scheduler: sent {sent_count} messages this minute")

        except asyncio.CancelledError:
            logger.info("🛑 Morning scheduler остановлен")
            break
        except Exception as e:
            logger.error(f"Morning scheduler loop error: {e}")


# ============================================
# HEALTH CHECK
# ============================================
def _build_stamp() -> Optional[str]:
    """Время файлов образа: docker COPY сохраняет mtime из контекста сборки,
    а Amvera делает чекаут перед сборкой, поэтому это и есть время сборки."""
    try:
        return datetime.utcfromtimestamp(os.path.getmtime(__file__)).isoformat(timespec="seconds")
    except OSError:
        return None


_BUILD_STAMP = _build_stamp()
_STARTED_AT = datetime.utcnow().isoformat(timespec="seconds")


@app.get("/health", response_model=HealthResponse)
async def health_check():
    # Render пингует /health каждые 5 сек → 17k записей/сутки, если info.
    # Держим на debug, чтобы в production stdout был только сигнал, а не шум.
    logger.debug("=" * 50)
    logger.debug("🏥 HEALTH CHECK CALLED")

    status = {
        "status": "healthy",
        "timestamp": datetime.utcnow().isoformat(),
        "build": _BUILD_STAMP,
        "started": _STARTED_AT,
        "services": {
            "database": False, "redis": False, "ai_service": False,
            "voice_service": False, "websocket": voice_manager is not None,
            # Почта — такая же зависимость, как БД и модель: без неё молча
            # не уходят разбор теста, письма возврата и сброс пин-кода, а
            # понять это снаружи было нельзя вовсе. Здесь только флаг: ни
            # хоста, ни логина — health открыт всем.
            "email": bool(email_service and getattr(email_service, "enabled", False)),
            # Ручки подарка подписчикам зарегистрированы (gift_mail.py).
            # Снаружи иначе не отличить «ещё не задеплоилось» от «упало
            # при старте»: обе выглядят как 404.
            "gift_mail": bool(getattr(app.state, "gift_mail_ready", False)),
            "week_plan": bool(getattr(app.state, "week_plan_ready", False)),
        }
    }

    if db:
        try:
            async with db.get_connection() as conn:
                await conn.execute("SELECT 1")
            status["services"]["database"] = True
        except Exception as e:
            logger.error(f"❌ Database connection failed: {e}")
            status["status"] = "degraded"
            status["database_error"] = getattr(db, "last_error", "") or type(e).__name__
    else:
        status["status"] = "degraded"

    if cache and cache.is_connected:
        try:
            await cache.redis.ping()
            status["services"]["redis"] = True
        except Exception as e:
            logger.error(f"❌ Redis connection failed: {e}")

    if ai_service and ai_service.api_key:
        status["services"]["ai_service"] = True

    if voice_service:
        status["services"]["voice_service"] = True

    if not status["services"]["database"]:
        status["status"] = "unhealthy"
        return JSONResponse(status_code=503, content=status)

    return status


@app.get("/api/ping")
async def ping():
    return {
        "pong": True,
        "timestamp": datetime.utcnow().isoformat(),
        "services": {
            "database": db is not None,
            "redis": cache.is_connected if cache else False,
            "websocket": voice_manager is not None
        }
    }


# ============================================
# API ЭНДПОИНТЫ
# ============================================

# ---------- ИДЕНТИФИКАЦИЯ УСТРОЙСТВА (fingerprint) ----------

def _fp_hash(fingerprint: dict) -> str:
    """Стабильный SHA-256 от отсортированного JSON fingerprint."""
    import hashlib
    try:
        payload = json.dumps(fingerprint or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        payload = str(fingerprint)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _user_exists(conn, user_id: int) -> bool:
    try:
        row = await conn.fetchrow("SELECT 1 FROM fredi_users WHERE user_id = $1", int(user_id))
        return row is not None
    except Exception:
        return False


@app.post("/api/user/by-device")
@limiter.limit("20/minute")
async def user_by_device(request: Request):
    """
    Идентификация пользователя по устройству.
    Возвращает BIGINT user_id — совместимо со всеми существующими FK.
    Порядок поиска:
      1) existing_user_id (хинт из localStorage) — если юзер существует, привязываем device к нему.
      2) device_id → возвращаем связанного user_id.
      3) fingerprint_hash → возвращаем (кросс-браузерный матч на том же устройстве).
      4) иначе — создаём нового пользователя с user_id = Date.now()-ish (BIGINT).
    """
    try:
        data = await request.json()
        device_id = (data.get("device_id") or "").strip()
        fingerprint = data.get("fingerprint") or {}
        existing_user_id = data.get("existing_user_id")
        user_agent = (fingerprint.get("userAgent") or request.headers.get("user-agent") or "")[:512]
        client_ip = (request.client.host if request.client else None) or ""

        if not device_id:
            return {"success": False, "error": "device_id required"}

        fp_hash = _fp_hash(fingerprint)
        fp_json = json.dumps(fingerprint, default=str, ensure_ascii=False)

        async with db.get_connection() as conn:
            # (1) Хинт existing_user_id — миграция старых юзеров без потери данных.
            if existing_user_id is not None:
                try:
                    hint_uid = int(existing_user_id)
                    if hint_uid > 0 and await _user_exists(conn, hint_uid):
                        # Привязываем (или обновляем) device_id к этому пользователю.
                        await conn.execute("""
                            INSERT INTO fredi_user_devices
                                (user_id, device_id, fingerprint_hash, fingerprint, user_agent, ip_address, first_seen, last_seen)
                            VALUES ($1, $2, $3, $4::jsonb, $5, $6, NOW(), NOW())
                            ON CONFLICT (device_id) DO UPDATE SET
                                user_id = EXCLUDED.user_id,
                                fingerprint_hash = EXCLUDED.fingerprint_hash,
                                fingerprint = EXCLUDED.fingerprint,
                                user_agent = EXCLUDED.user_agent,
                                ip_address = EXCLUDED.ip_address,
                                last_seen = NOW()
                        """, hint_uid, device_id, fp_hash, fp_json, user_agent, client_ip)
                        await conn.execute(
                            "UPDATE fredi_users SET last_activity = NOW() WHERE user_id = $1",
                            hint_uid
                        )
                        logger.info(f"🔗 by-device: linked existing user {hint_uid} via hint → device {device_id}")
                        return {
                            "success": True,
                            "user_id": hint_uid,
                            "is_new": False,
                            "device_id": device_id,
                            "matched_by": "existing_hint"
                        }
                except (ValueError, TypeError):
                    pass  # хинт не число — игнорируем, идём дальше

            # (2) Поиск по device_id.
            row = await conn.fetchrow(
                "SELECT user_id FROM fredi_user_devices WHERE device_id = $1",
                device_id
            )
            if row:
                uid = int(row["user_id"])
                # Обновляем last_seen и fingerprint (он мог слегка обновиться).
                await conn.execute("""
                    UPDATE fredi_user_devices
                    SET fingerprint_hash = $2, fingerprint = $3::jsonb,
                        user_agent = $4, ip_address = $5, last_seen = NOW()
                    WHERE device_id = $1
                """, device_id, fp_hash, fp_json, user_agent, client_ip)
                await conn.execute(
                    "UPDATE fredi_users SET last_activity = NOW() WHERE user_id = $1",
                    uid
                )
                return {
                    "success": True,
                    "user_id": uid,
                    "is_new": False,
                    "device_id": device_id,
                    "matched_by": "device_id"
                }

            # (3) Поиск по fingerprint_hash (кросс-браузерность на одном устройстве).
            # Берём самую свежую запись; если давнее 30 дней — игнорируем (защита от коллизий).
            row = await conn.fetchrow("""
                SELECT user_id FROM fredi_user_devices
                WHERE fingerprint_hash = $1 AND last_seen > NOW() - INTERVAL '30 days'
                ORDER BY last_seen DESC LIMIT 1
            """, fp_hash)
            if row:
                uid = int(row["user_id"])
                await conn.execute("""
                    INSERT INTO fredi_user_devices
                        (user_id, device_id, fingerprint_hash, fingerprint, user_agent, ip_address, first_seen, last_seen)
                    VALUES ($1, $2, $3, $4::jsonb, $5, $6, NOW(), NOW())
                    ON CONFLICT (device_id) DO UPDATE SET last_seen = NOW()
                """, uid, device_id, fp_hash, fp_json, user_agent, client_ip)
                await conn.execute(
                    "UPDATE fredi_users SET last_activity = NOW() WHERE user_id = $1",
                    uid
                )
                logger.info(f"🔗 by-device: matched user {uid} by fingerprint → new device {device_id}")
                return {
                    "success": True,
                    "user_id": uid,
                    "is_new": False,
                    "device_id": device_id,
                    "matched_by": "fingerprint"
                }

            # (4) Ничего не найдено — создаём нового пользователя.
            import time as _t
            new_uid = int(_t.time() * 1000)  # как Date.now() на фронте
            # Страховка от коллизии (маловероятно, но идемпотентно):
            while await _user_exists(conn, new_uid):
                new_uid += 1
            await conn.execute("""
                INSERT INTO fredi_users (user_id, created_at, last_activity)
                VALUES ($1, NOW(), NOW())
            """, new_uid)
            await conn.execute("""
                INSERT INTO fredi_user_devices
                    (user_id, device_id, fingerprint_hash, fingerprint, user_agent, ip_address, first_seen, last_seen)
                VALUES ($1, $2, $3, $4::jsonb, $5, $6, NOW(), NOW())
                ON CONFLICT (device_id) DO NOTHING
            """, new_uid, device_id, fp_hash, fp_json, user_agent, client_ip)
            logger.info(f"🆕 by-device: created new user {new_uid} for device {device_id}")
            return {
                "success": True,
                "user_id": new_uid,
                "is_new": True,
                "device_id": device_id,
                "matched_by": "new"
            }
    except Exception as e:
        logger.error(f"Error in /api/user/by-device: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/user/verify/{user_id}")
@limiter.limit("60/minute")
async def verify_user(request: Request, user_id: int):
    """Проверяет существование пользователя (для хинта existing_user_id на фронте)."""
    try:
        async with db.get_connection() as conn:
            exists = await _user_exists(conn, int(user_id))
        return {"success": True, "exists": exists, "user_id": int(user_id)}
    except Exception as e:
        logger.error(f"verify_user error: {e}")
        return {"success": False, "exists": False, "error": str(e)}


# ---------- MESSENGER WARNINGS ----------
# Юзер выбрал получать утренние skill-уведомления в Telegram/MAX,
# но бот не запущен (нет записи в fredi_messenger_links).
# Frontend по этому endpoint'у решает, показывать ли «⚠️ Подключи
# бота» toast при первом заходе. См. fredi/app.js обработчик
# fredi_warnings_dismissed-флаг хранит закрытие в localStorage.
@app.get("/api/user/messenger-warnings")
@limiter.limit("30/minute")
async def user_messenger_warnings(request: Request, user_id: int):
    warnings: list = []
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT channel FROM fredi_skill_plans "
                "WHERE user_id = $1 ORDER BY updated_at DESC NULLS LAST LIMIT 1",
                int(user_id),
            )
            plan_channel = (row["channel"] if row else "") or ""

            checks = []
            if plan_channel == "telegram":
                checks.append(("telegram", "TELEGRAM_BOT_LINK", "Telegram"))
            elif plan_channel == "max":
                checks.append(("max", "MAX_BOT_LINK", "MAX"))

            for platform, env_var, label in checks:
                linked = await conn.fetchval(
                    "SELECT 1 FROM fredi_messenger_links "
                    "WHERE user_id = $1 AND platform = $2 AND is_active = TRUE",
                    int(user_id), platform,
                )
                if linked:
                    continue
                bot_link = (os.environ.get(env_var) or "").strip()
                warnings.append({
                    "type": f"{platform}_not_linked",
                    "title": f"⚠️ Подключи {label}",
                    "text": (
                        f"Ты выбрал получать утренние задания в {label}-бот, "
                        f"но он ещё не запущен. Открой бота и нажми «/start» — "
                        f"задания пойдут по плану."
                    ),
                    "action_url": bot_link,
                    "action_label": "🚀 Открыть бота" if bot_link else "",
                })
    except Exception as e:
        logger.warning(f"messenger-warnings({user_id}) failed: {e}")
    return {"success": True, "warnings": warnings}


# ---------- КОНТЕКСТ ----------
@app.post("/api/save-context")
@limiter.limit("30/minute")
async def save_context(request: Request, data: SaveContextRequest):
    try:
        await context_repo.save(data.user_id, data.context)
        await log_event(data.user_id, "save_context", {"context_keys": list(data.context.keys())})
        return {"success": True}
    except Exception as e:
        logger.error(f"Error saving context for user {data.user_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/get-context/{user_id}")
@limiter.limit("60/minute")
async def get_context(request: Request, user_id: int):
    try:
        context = await context_repo.get(user_id)
        return {"success": True, "context": context or {}}
    except Exception as e:
        logger.error(f"Error getting context for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------- ПРОФИЛЬ ----------
@app.post("/api/save-profile")
@limiter.limit("10/minute")
async def save_profile(request: Request, data: SaveProfileRequest):
    try:
        await user_repo.save_profile(data.user_id, data.profile)
        await log_event(data.user_id, "save_profile", {"profile_code": data.profile.get("display_name")})
        return {"success": True}
    except Exception as e:
        logger.error(f"Error saving profile for user {data.user_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/get-profile/{user_id}")
@limiter.limit("60/minute")
async def get_profile(request: Request, user_id: int):
    try:
        profile = await user_repo.get_profile(user_id)
        if profile:
            if profile.get('ai_generated_profile'):
                profile['ai_generated_profile'] = format_profile_text(profile['ai_generated_profile'])
        return {"success": True, "profile": profile}
    except Exception as e:
        logger.error(f"Error getting profile for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/get-profile-interpretation/{user_id}")
@limiter.limit("30/minute")
async def get_profile_interpretation(request: Request, user_id: int):
    try:
        cache_key = f"profile_interpretation:{user_id}"
        interpretation = await cache.get(cache_key) if cache else None
        if not interpretation:
            profile = await user_repo.get_profile(user_id)
            if profile:
                interpretation = await ai_service.generate_profile_interpretation(user_id, profile)
                if cache:
                    await cache.set(cache_key, interpretation, ttl=86400)
        if interpretation:
            interpretation = format_profile_text(interpretation)
        return {"success": True, "interpretation": interpretation}
    except Exception as e:
        logger.error(f"Error getting interpretation for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------- ЧАТ ----------
def _normalize_reply(text: str) -> str:
    """Починка склейки токенов у стримингового ответа.

    LLM отдаёт под-словные дельты, и после конкатенации в тексте пропадают
    пробелы после знаков препинания и на стыке предложений. Вынесено в
    отдельную функцию, потому что этим пользуются оба пути — и обычный
    /api/chat, и потоковый /api/chat/stream.
    """
    text = re.sub(r"([.!?,;:])([^\s\d\)\]\}])", r"\1 \2", text or "")
    text = re.sub(r"([—–])([^\s])", r"\1 \2", text)
    text = re.sub(r"([а-яё])([А-ЯЁ])", r"\1 \2", text)
    return re.sub(r"\s+", " ", text).strip()


async def _ask_mode(mode_instance, question: str) -> Dict[str, Any]:
    """Спросить режим, предпочитая асинхронные методы синхронному.

    У BasicMode и PsychologistMode реально работает только асинхронный путь
    (process_question_full / process_question_streaming); синхронный
    process_question у них — заглушка. Голосовые эндпоинты давно ходят по
    асинхронной цепочке, а текстовый чат вызывал синхронный метод напрямую —
    из-за чего BasicMode отвечал служебной строкой вместо ответа.
    """
    tools_used: List[str] = []
    response_text = None

    if hasattr(mode_instance, "process_question_full"):
        try:
            response_text = await mode_instance.process_question_full(question)
        except Exception as e:
            logger.warning(f"process_question_full failed: {e}")
            response_text = None

    if (not response_text or not response_text.strip()) and hasattr(mode_instance, "process_question_streaming"):
        try:
            chunks = []
            async for chunk in mode_instance.process_question_streaming(question):
                chunks.append(chunk)
            response_text = _normalize_reply("".join(chunks))
        except Exception as e:
            logger.warning(f"process_question_streaming failed: {e}")
            response_text = None

    if not response_text or not response_text.strip():
        try:
            result = mode_instance.process_question(question)
            response_text = (result or {}).get("response", "")
            tools_used = (result or {}).get("tools_used", []) or []
        except Exception as e:
            logger.error(f"All mode methods failed: {e}")
            response_text = ""

    if not response_text or not response_text.strip():
        response_text = TECH_FAIL_REPLY

    return {"response": response_text, "tools_used": tools_used}


# ---------- Возврат после немоты ----------
# 30 августа Фреди несколько часов отвечал заглушкой: кончился баланс
# DeepSeek. В расшифровке видно, чем это стоило: человек, который накануне
# впервые выполнил договорённость (начал рисовать), пришёл рассказать —
# и получил «У меня технический сбой» шесть раз подряд. Он писал в пустоту
# и ушёл без ответа.
#
# Молчание уже случилось, отменить его нельзя. Но можно не делать вид, что
# ничего не было: первый живой ответ после заглушки начинается с признания.
# Отметка живёт в контексте пользователя, то есть переживает перезапуск.
TECH_FAIL_BACK = (
    "Сначала извинюсь: в прошлый раз я молчал не из-за тебя — у меня "
    "сломался доступ к разуму, и на любой вопрос уходила одна и та же "
    "отписка. Сейчас всё работает. "
)


def _mark_tech_fail(context_obj: dict, response_text: str) -> str:
    """Ставит отметку о заглушке или снимает её, извинившись.

    Возвращает текст ответа — с извинением в начале, если предыдущий ход
    был провальным. Контекст меняется на месте; сохранить его — забота
    вызывающего.
    """
    if not isinstance(context_obj, dict):
        return response_text
    failed_now = is_tech_fail(response_text)
    if failed_now:
        context_obj["tech_fail_at"] = time.time()
        return response_text
    if context_obj.pop("tech_fail_at", None):
        return TECH_FAIL_BACK + (response_text or "")
    return response_text


# ---------- Схлопывание повторов одного вопроса ----------
#
# Фронт мог отправить один и тот же текст несколько раз: композер на
# главной ставил защёлку после сетевой проверки лимита, и каждый тап по
# «отправить» уходил отдельной генерацией. В истории от 17.08 один вопрос
# лежит пятнадцатью парами реплик с пятнадцатью разными ответами — человек
# видел, как Фреди сам себе противоречит и считает повторы наугад.
#
# Клиент починен, но повтор придёт и без него: двойной тап, ретрай прокси,
# перезапрос на плохой сети. Поэтому вторая линия защиты стоит здесь.
# Правил два, и они разные по смыслу:
#   • пока ответ ещё генерируется — любой одинаковый запрос ждёт и получает
#     тот же ответ (это заведомо двойное нажатие);
#   • после ответа — повтор в пределах короткого окна отдаётся из памяти.
# Окно нарочно короткое: «да» или «нет» человек может повторить осмысленно
# через полминуты, и такой повтор должен получить свой ответ.
CHAT_DEDUP_WINDOW_SEC = 10.0
_chat_inflight: Dict[tuple, Any] = {}
_chat_recent: Dict[tuple, tuple] = {}


def _chat_dedup_key(user_id: int, message: str) -> tuple:
    norm = " ".join((message or "").split()).lower()
    return (int(user_id), hashlib.sha1(norm.encode("utf-8")).hexdigest())


async def _chat_dedup_claim(key: tuple):
    """Заявка на генерацию ответа.

    Возвращает (answer, mode_name, future):
      • answer не None — это повтор, генерировать не нужно;
      • future не None — генерируем мы и обязаны закрыть заявку в finally.
    """
    now = time.time()
    for stale in [k for k, v in _chat_recent.items() if now - v[0] > CHAT_DEDUP_WINDOW_SEC]:
        _chat_recent.pop(stale, None)

    hit = _chat_recent.get(key)
    if hit:
        return hit[1], hit[2], None

    fut = _chat_inflight.get(key)
    if fut is not None and not fut.done():
        try:
            answer, mode_name = await asyncio.wait_for(asyncio.shield(fut), timeout=90)
            if answer:
                return answer, mode_name, None
        except Exception:
            pass
        # первый ход упал или не уложился — отвечаем сами
        return None, None, None

    fut = asyncio.get_event_loop().create_future()
    _chat_inflight[key] = fut
    return None, None, fut


def _chat_dedup_finish(key: tuple, fut, answer: str, mode_name: Optional[str]) -> None:
    if fut is not None and not fut.done():
        fut.set_result((answer or "", mode_name))
    if _chat_inflight.get(key) is fut:
        _chat_inflight.pop(key, None)
    if answer:
        _chat_recent[key] = (time.time(), answer, mode_name)


async def _premium_gate_instance(mode_name: str, mode_instance, user_id,
                                 fallback_factory=None):
    """Три бесплатных ответа коуча и тренера, дальше — замок.

    Решение владельца 12.09.2026, см. premium_gate.py. Замок подменяет
    инстанс режима. Общая точка для текстовых и голосовых путей — иначе
    голосовой коуч отвечал бы без счёта. Возвращает (инстанс, заперт ли).

    fallback_factory (18.09.2026) — функция без аргументов, отдающая
    инстанс BasicMode того же человека. С ним замок становится строкой
    перед настоящим ответом, а не вместо него. Фабрика, а не готовый
    инстанс: строить BasicMode на каждый ход ради случая, который
    наступает у одного человека из ста, незачем."""
    if mode_name not in premium_gate.LOCK_MODES:
        return mode_instance, False
    try:
        from meter_routes import subscription_meter as _m
        is_premium = bool(_m and await _m.has_active_subscription(int(user_id)))
    except Exception:
        is_premium = False
    if is_premium:
        return mode_instance, False
    used = await premium_gate.free_answers_used(db, user_id)
    if not premium_gate.should_lock(mode_name, is_premium, used):
        return mode_instance, False
    logger.info(f"🔒 {mode_name} locked for user {user_id}: {used} free answers used")
    fallback = None
    if fallback_factory is not None:
        try:
            fallback = fallback_factory()
        except Exception as e:
            # Без фолбэка замок работает как раньше — строкой. Хуже, чем с
            # ответом, но лучше, чем уронить весь ход из-за фабрики.
            logger.warning(f"[premium_gate] fallback build failed for {user_id}: {e}")
    return premium_gate.LockedMode(mode_name, fallback=fallback), True


async def _prepare_chat_turn(user_id: int, message: str, requested_mode: str,
                             persona: Optional[str] = None) -> Dict[str, Any]:
    """Подготовка хода диалога: профиль, режим, история, инстанс режима.

    Общая для обычного /api/chat и потокового /api/chat/stream. Вынесено
    именно ради этого: два пути с продублированной подготовкой разъезжаются
    в поведении при первой же правке одного из них.
    """
    context_obj = await context_repo.get(user_id) or {}
    profile = await user_repo.get_profile(user_id) or {}

    has_profile = bool(profile.get('profile_data') or profile.get('ai_generated_profile'))

    if not has_profile:
        mode_name = "basic"
        logger.info(f"🎭 User {user_id} has no profile → BasicMode")
    else:
        # Роль спрашиваем у клиента, а не у базы. Колонка communication_mode
        # создана с DEFAULT 'coach' (строка ~1606), поэтому у всех, кто
        # прошёл тест и ни разу не переключал роль, в контексте лежит
        # «коуч» — хотя человек его не выбирал. Дальше срабатывал замок
        # premium_gate, и после трёх ответов человек получал «Режим „Коуч“
        # доступен только с подпиской» сразу после портрета, не понимая,
        # при чём тут коуч. Проверено 14.09.2026 на проде: запросы с
        # mode=basic отвечались коучем и упирались в этот замок.
        # Роль человек выбирает в меню, и выбор сохраняется отдельной
        # ручкой save_mode (строка ~5890), так что запрос клиента —
        # источник правды; база нужна только когда клиент ничего не прислал.
        requested = (requested_mode or "").strip().lower()
        stored = (context_obj.get("communication_mode") or "").strip().lower()
        mode_name = requested or stored or "basic"
    # Личность чата /fredi/chat/ живёт поверх базового режима.
    if persona:
        mode_name = "basic"
    # Premium-gate: без активной подписки premium-роли понижаются до basic.
    mode_name = await _enforce_premium_mode(user_id, mode_name)

    session_meta = await _session_meta(user_id)
    # is_registered неизвестен (сбой базы) — считаем, что аккаунт есть:
    # лишняя память дешевле ложного «с чистого листа».
    registered = bool(session_meta.get("is_registered", True))

    # ФИХ 3: Загружаем историю диалога из БД.
    #
    # Окно памяти (free_tier.py): без аккаунта — семь дней, с аккаунтом —
    # без срока. Фильтр стоит ДО того, как строки обрежутся до role и
    # content: с 13.09 по 25.09 он стоял после и отбрасывал всё без
    # времени — аноним получал пустую историю и Фреди не видел даже его
    # предыдущей реплики. Строки идут от новых к старым, разворачиваем.
    return_ctx = {}
    try:
        # С личностями (personas.py) у каждой своя история: метка лежит в
        # metadata.persona, у Фреди её нет. Без фильтра «Без соплей» видел бы
        # разговор с «Лучшей подругой», а Фреди в приложении — оба.
        _pid = persona or "fredi"
        history_rows = await message_repo.get_history(user_id, limit=40)
        history_rows = [m for m in history_rows
                        if ((m.get("metadata") or {}).get("persona") or "fredi") == _pid][-10:]
        rows_asc = [dict(m) for m in reversed(history_rows)]
        rows_asc = session_history(rows_asc, registered)
        # Возвращение после паузы: когда и о чём был прошлый разговор —
        # чтобы первая фраза Фреди была про это, а не «здравствуйте».
        if int(session_meta.get("session_turns") or 0) == 0:
            return_ctx = return_context(rows_asc, registered)
        history = [{'role': m['role'], 'content': m['content']} for m in rows_asc]
    except Exception as e:
        logger.warning(f"Failed to load history: {e}")
        history = []

    # ФИХ 4: Счётчик сообщений BasicMode через context
    if not has_profile:
        msg_count = context_obj.get('_basic_msg_count', 0) + 1
        context_obj['_basic_msg_count'] = msg_count
        await context_repo.save(user_id, context_obj)
    else:
        msg_count = 0

    # Приглашение второго человека: выдавал ли ссылку (тогда не предлагать
    # снова) и пришёл ли сам по приглашению (тогда вести разговор так,
    # чтобы ни одно слово первого не передавалось).
    try:
        from invite_routes import invite_flags
        invite_ctx = await invite_flags(db, user_id)
    except Exception as _e:
        logger.debug(f"invite flags skip: {_e}")
        invite_ctx = {}

    user_data = {
        **invite_ctx,
        "profile_data": profile.get("profile_data", {}),
        "perception_type": profile.get("perception_type", "не определен"),
        "thinking_level": profile.get("thinking_level", 5),
        "deep_patterns": profile.get("deep_patterns", {}),
        "behavioral_levels": profile.get("behavioral_levels", {}),
        "dilts_counts": profile.get("dilts_counts", {}),
        "confinement_model": profile.get("confinement_model"),
        "history": history,           # ФИХ 3: реальная история
        "message_count": msg_count,   # ФИХ 4: счётчик BasicMode
        "test_offered": context_obj.get("basic_test_offered", False),  # флаг предложения теста
        "scenario_key": context_obj.get("scenario_key"),  # выбранный сценарий по проблеме (prompts/scenarios.py)
        # Сводки прошлых сессий — всем; анониму только за семь дней.
        "memory_allowed": True,
        "memory_max_age_days": None if registered else ANON_MEMORY_DAYS,
        **return_ctx,   # return_topic / return_when — первая фраза после паузы
        **session_meta,  # session_turns, is_registered — для ритуала завершения
    }
    if persona:
        user_data["persona"] = persona
        user_data["token_mode"] = True

    class SimpleContext:
        def __init__(self, data):
            self.name = data.get("name", "друг")
            self.gender = data.get("gender")
            self.age = data.get("age")
            self.city = data.get("city")
            self.weather_cache = data.get("weather_cache")
            self.communication_mode = data.get("communication_mode", "psychologist")

    simple_context = SimpleContext(context_obj)
    _merge_psychologist_state(user_data, context_obj)
    if mode_name == "basic":
        user_data["basic_mode_preset"] = await get_basic_mode_preset()
    mode_instance = get_mode(mode_name, user_id, user_data, simple_context)

    # Три бесплатных ответа коуча и тренера, дальше — замок (решение
    # владельца 12.09.2026, см. premium_gate.py). Замок подменяет режим:
    # модель не зовётся, человек получает текст про подписку.
    # Фолбэк для замка: обычный Фреди того же человека, с его профилем.
    # Пресет basic подтягиваем заранее только когда замок вообще
    # возможен — фабрика синхронная, а пресет живёт в базе.
    _lock_factory = None
    if mode_name in premium_gate.LOCK_MODES:
        _preset = await get_basic_mode_preset()
        _lock_factory = lambda: get_mode(  # noqa: E731
            "basic", user_id, {**user_data, "basic_mode_preset": _preset}, simple_context)
    mode_instance, premium_lock = await _premium_gate_instance(
        mode_name, mode_instance, user_id, fallback_factory=_lock_factory)

    reflection = None
    if has_profile and user_data.get("confinement_model"):
        try:
            from confinement.confinement_model import ConfinementModel9 as ConfinementModel
            from confinement.question_analyzer import QuestionContextAnalyzer
            analyzer = QuestionContextAnalyzer(
                ConfinementModel.from_dict(user_data["confinement_model"]),
                simple_context.name or "друг"
            )
            reflection = analyzer.get_reflection_text(message)
        except Exception as e:
            logger.warning(f"Error in question analysis: {e}")

    return {
        "context_obj": context_obj,
        # прошлый ход закончился заглушкой — этот начнём с извинения
        "tech_fail_back": bool(context_obj.get("tech_fail_at")),
        "has_profile": has_profile,
        "history": history,
        "mode_name": mode_name,
        "mode_instance": mode_instance,
        "reflection": reflection,
        "premium_lock": premium_lock,
    }


async def _finish_chat_turn(prep: Dict[str, Any], user_id: int, message: str,
                            response_text: str, mode_name: str,
                            tools_used: Optional[List[str]] = None,
                            streamed: bool = False,
                            timings: Optional[Dict[str, int]] = None,
                            persona: Optional[str] = None) -> None:
    """Сохранение хода: состояние режима, обе реплики, событие аналитики.

    timings попадают в fredi_events и потому видны в админке. Логи
    приложения снаружи не читаются, а без чисел спор о том, где именно
    человек ждёт свои пятнадцать секунд, ведётся вслепую.
    """
    context_obj = prep["context_obj"]
    mode_instance = prep["mode_instance"]

    # Отметка о немоте. Ставится, когда ответ — заглушка; снимается, когда
    # Фреди снова заговорил. Сохранять контекст обязательно в обоих
    # случаях, иначе отметка не переживёт перезапуск, а именно ради этого
    # она и заведена.
    _fail_before = bool(context_obj.get("tech_fail_at"))
    # Служебная метка приглашения [[INVITE:кто]] — для приложения, не для
    # истории: в окне разговора история показывается как есть, и метка
    # торчала бы в прошлых репликах.
    try:
        from modes.prompts.invite import strip_mark as _strip_invite
        response_text = _strip_invite(response_text)
    except Exception:
        pass
    # Та же судьба у метки сценария [[SCN:ключ]] (prompts/scenarios.py);
    # сам ключ остаётся в контексте — по нему следующие ходы получают
    # карточку выбранного сценария, а не всё меню.
    try:
        from modes.prompts.scenarios import strip_mark as _strip_scn, find_mark as _find_scn
        _scn = _find_scn(response_text)
        if _scn:
            context_obj["scenario_key"] = _scn
            context_obj["scenario_at"] = datetime.now(timezone.utc).isoformat()
        response_text = _strip_scn(response_text)
    except Exception:
        pass
    _mark_tech_fail(context_obj, response_text)
    _fail_after = bool(context_obj.get("tech_fail_at"))

    # Persist test_offered for BasicMode after processing
    if mode_name == "basic" and hasattr(mode_instance, 'test_offered'):
        context_obj["basic_test_offered"] = mode_instance.test_offered
        await context_repo.save(user_id, context_obj)
    elif _fail_before != _fail_after:
        await context_repo.save(user_id, context_obj)
    await _save_psychologist_state(user_id, context_obj, mode_instance, mode_name)

    _meta = {"mode": mode_name}
    if persona and persona != "fredi":
        _meta["persona"] = persona
    await message_repo.save(user_id, "user", message, _meta)
    provider = getattr(mode_instance, "reply_provider", None)
    assistant_meta = dict(_meta, provider=provider) if provider and not is_tech_fail(response_text) else _meta
    await message_repo.save(user_id, "assistant", response_text, assistant_meta)

    await log_event(user_id, "chat", {
        "mode": mode_name,
        "message_length": len(message),
        "reply_length": len(response_text or ""),
        "tools_used": tools_used or [],
        "has_profile": prep["has_profile"],
        "streamed": streamed,
        **(timings or {}),
    })


async def _try_freddy(prep: Dict[str, Any], user_id: int, message: str) -> Optional[str]:
    """Спросить FreddyService. Возвращает ответ или None — без фолбэков.

    Отдельно от _freddy_or_mode нарочно: потоковому эндпоинту нужно узнать
    «есть ли готовый ответ от Фредди», НЕ запуская при этом генерацию в
    режиме. Раньше он звал _freddy_or_mode, а тот при пустом Фредди
    молча догонял полным блокирующим ответом — и стрим потом генерировал
    всё заново. Человек ждал две генерации вместо одной; в замерах это
    было видно как 9 лишних секунд между подготовкой и первой дельтой.
    """
    if prep["has_profile"] or (
        prep["mode_name"] == "basic" and os.getenv("OPENAI_API_KEY", "").strip()
    ):
        return None
    try:
        freddy = get_freddy_service()
        freddy_result = await freddy.chat(
            user_id=user_id,
            message=message,
            history=prep["history"],
        )
        if freddy_result.get("reply"):
            logger.info(f"FreddyService replied for user {user_id}, model={freddy_result.get('model')}")
            return freddy_result["reply"]
    except Exception as e:
        logger.warning(f"FreddyService failed for user {user_id}: {e}")
    return None


async def _freddy_or_mode(prep: Dict[str, Any], user_id: int, message: str) -> Dict[str, Any]:
    """Ответ через FreddyService, если тот доступен, иначе через режим.

    ВАЖНОЕ ИЗМЕНЕНИЕ (05.2026): убран авто-оффер теста после 4-го сообщения
    и его accept/decline-обработчики. Они слишком часто ломали разговор:
    «да» в любой длинной фразе открывало тест, «забудь смартфон» залипало
    в шаблонных «понял, стираю». Теперь тест запускается ТОЛЬКО явным
    действием юзера через UI (кнопка «📊 Психологический тест» в левом меню).
    """
    freddy_reply = await _try_freddy(prep, user_id, message)
    if freddy_reply:
        return {"mode_name": "freddy", "response": freddy_reply, "tools_used": ["freddy_sdk"]}

    if not prep["has_profile"]:
        logger.info(f"FreddyService unavailable, falling back to BasicMode for user {user_id}")
    result = await _ask_mode(prep["mode_instance"], message)
    return {"mode_name": prep["mode_name"], **result}


@app.post("/api/chat", response_model=ChatResponse)
@limiter.limit("20/minute")
async def chat(request: Request, data: ChatRequest):
    dedup_key = _chat_dedup_key(data.user_id, data.message)
    dup_answer, dup_mode, dedup_fut = await _chat_dedup_claim(dedup_key)
    if dup_answer:
        # Повтор того же вопроса: отдаём готовый ответ и НЕ пишем историю
        # второй раз — иначе одна реплика человека размножается парами.
        logger.info(f"↩️ chat: повтор вопроса от {data.user_id}, отдан прежний ответ")
        return {
            "success": True,
            "response": dup_answer,
            "mode_used": dup_mode or data.mode,
            "reflection": None,
            "duplicate": True,
        }

    answer, mode_name = "", None
    try:
        prep = await _prepare_chat_turn(data.user_id, data.message, data.mode)
        result = await _freddy_or_mode(prep, data.user_id, data.message)
        mode_name = result["mode_name"]
        answer = result["response"]
        if prep.get("tech_fail_back") and not is_tech_fail(answer):
            answer = TECH_FAIL_BACK + answer

        await _finish_chat_turn(prep, data.user_id, data.message,
                                answer, mode_name,
                                result.get("tools_used"))

        return {
            "success": True,
            "response": answer,
            "mode_used": mode_name,
            "reflection": prep["reflection"],
            "premium_lock": bool(prep.get("premium_lock")),
        }

    except Exception as e:
        logger.error(f"Error in chat for user {data.user_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        _chat_dedup_finish(dedup_key, dedup_fut, answer, mode_name)


@app.post("/api/chat/stream")
@limiter.limit("20/minute")
async def chat_stream(request: Request, data: ChatRequest):
    """Тот же диалог, но ответ идёт дельтами по мере генерации (NDJSON).

    Зачем. Ответ модели пишется 15–20 секунд, и всё это время в обычном
    /api/chat человек смотрит в пустоту: по аналитике до конца ожидания
    доходят единицы. Здесь первые слова появляются через секунду-полторы,
    а дальше текст дописывается на глазах.

    Формат — построчный JSON, как у /api/voice/process_stream:
      {"type":"start"}                        — поток открыт, генерация пошла
      {"type":"delta","text":"…"}             — кусок ответа
      {"type":"done","full_text":…,"mode_used":…,"reflection":…}
      {"type":"error","message":…}

    Дельты нормализуются на лету: модель отдаёт под-словные токены, и без
    починки пробелов текст на экране слипается. Последний символ каждый раз
    придерживается — правило может вставить пробел ровно на стыке, и уже
    показанный кусок не должен меняться задним числом.
    """
    async def event_stream():
        full_text = ""
        _t0 = time.time()
        _t_prep = _t_first = _t_gen = _t_chunk = None
        dedup_key = _chat_dedup_key(data.user_id, data.message)
        dedup_fut = None
        dedup_mode = None
        try:
            dup_answer, dup_mode, dedup_fut = await _chat_dedup_claim(dedup_key)
            if dup_answer:
                # Тот же вопрос уже отвечен (или отвечается прямо сейчас):
                # отдаём готовый текст одной дельтой и не трогаем историю.
                logger.info(f"↩️ chat/stream: повтор вопроса от {data.user_id}, отдан прежний ответ")
                yield json.dumps({"type": "start"}, ensure_ascii=False) + "\n"
                yield json.dumps({"type": "delta", "text": dup_answer},
                                 ensure_ascii=False) + "\n"
                yield json.dumps({"type": "done", "full_text": dup_answer,
                                  "mode_used": dup_mode or data.mode,
                                  "reflection": None, "duplicate": True},
                                 ensure_ascii=False) + "\n"
                return

            prep = await _prepare_chat_turn(data.user_id, data.message, data.mode)
            mode_instance = prep["mode_instance"]
            mode_name = prep["mode_name"]
            tools_used: List[str] = []
            _t_prep = time.time()

            yield json.dumps({"type": "start"}, ensure_ascii=False) + "\n"

            # Извинение уходит первой дельтой: в потоке текст ответа
            # начинает печататься сразу, и приписать что-то в начало потом
            # уже некуда. Копится в _prefix, чтобы попасть и в сохранённую
            # историю, и в поле full_text — иначе человек увидит извинение
            # на экране, а в переписке его не будет.
            _prefix = ""
            if prep.get("tech_fail_back"):
                _prefix = TECH_FAIL_BACK
                yield json.dumps({"type": "delta", "text": _prefix},
                                 ensure_ascii=False) + "\n"

            streamed_ok = False
            # FreddyService сейчас заглушка и отвечает пусто, но если её
            # включат обратно — ответ придёт целиком, отдаём одной дельтой.
            # Спрашиваем ТОЛЬКО его: _freddy_or_mode здесь звать нельзя, он
            # при пустом Фредди догоняет полной блокирующей генерацией, а
            # стрим ниже генерирует всё заново. Человек ждал две генерации
            # подряд — в замерах ровно те 9 секунд, что не сходились между
            # подготовкой (48 мс) и первой дельтой (19,4 с).
            freddy_reply = await _try_freddy(prep, data.user_id, data.message)
            if freddy_reply:
                full_text = freddy_reply
                mode_name = "freddy"
                tools_used = ["freddy_sdk"]
                streamed_ok = True
                yield json.dumps({"type": "delta", "text": full_text},
                                 ensure_ascii=False) + "\n"

            if not streamed_ok and hasattr(mode_instance, "process_question_streaming"):
                acc, sent = "", 0
                # Две отсечки вокруг генератора режима. После правки с двойной
                # генерацией между подготовкой (30 мс) и первой дельтой всё ещё
                # оставалось около 9,6 секунды, не объяснённых ни одним замером,
                # — а замеры режима идут от его собственного начала и этот
                # разрыв не покрывают. Ставим границу ровно здесь.
                _t_gen = time.time()
                try:
                    async for chunk in mode_instance.process_question_streaming(data.message):
                        if _t_chunk is None:
                            _t_chunk = time.time()
                        if not chunk:
                            continue
                        acc += chunk
                        shown = _normalize_reply(acc)
                        # придерживаем хвост в один символ: следующая дельта
                        # может потребовать пробел перед уже показанным знаком
                        safe = shown[:-1]
                        if len(safe) > sent:
                            if _t_first is None:
                                _t_first = time.time()
                            yield json.dumps({"type": "delta", "text": safe[sent:]},
                                             ensure_ascii=False) + "\n"
                            sent = len(safe)
                    full_text = _normalize_reply(acc)
                    if len(full_text) > sent:
                        yield json.dumps({"type": "delta", "text": full_text[sent:]},
                                         ensure_ascii=False) + "\n"
                    streamed_ok = bool(full_text.strip())
                except Exception as e:
                    logger.warning(f"chat stream failed for user {data.user_id}: {e}")
                    streamed_ok = False

            if not streamed_ok:
                # Стриминг не поехал — добираем ответ обычным путём и отдаём
                # целиком. Для юзера это тот же старый /api/chat, но он хотя
                # бы получит ответ, а не пустой пузырь.
                fallback = await _freddy_or_mode(prep, data.user_id, data.message)
                mode_name = fallback["mode_name"]
                tools_used = fallback.get("tools_used", [])
                full_text = fallback["response"]
                yield json.dumps({"type": "delta", "text": full_text},
                                 ensure_ascii=False) + "\n"

            # Извинение — часть ответа, а не отдельная реплика: подклеиваем
            # его к тексту, который уйдёт в историю и в done.
            if _prefix and not is_tech_fail(full_text):
                full_text = _prefix + full_text

            _now = time.time()
            timings = {
                "prep_ms": int((_t_prep - _t0) * 1000),
                "first_delta_ms": int(((_t_first or _now) - _t0) * 1000),
                "total_ms": int((_now - _t0) * 1000),
            }
            # Режим раскладывает своё ожидание подробнее: сколько ушло на
            # походы в БД за памятью и сколько молчала модель.
            timings.update(getattr(mode_instance, "last_timings", None) or {})
            if _t_gen is not None:
                # до входа в генератор и до первого чанка ИЗ него — этими
                # двумя отсечками закрывается последний неучтённый участок
                timings["gen_start_ms"] = int((_t_gen - _t0) * 1000)
                if _t_chunk is not None:
                    timings["gen_first_chunk_ms"] = int((_t_chunk - _t0) * 1000)
            timings.update(
                {"llm_" + k: v
                 for k, v in (getattr(getattr(mode_instance, "ai_service", None),
                                      "last_stream_usage", None) or {}).items()}
            )
            logger.info(
                "⏱️ CHAT_LAT подготовка=%dms первая_дельта=%dms всего=%dms "
                "знаков=%d mode=%s uid=%s"
                % (timings["prep_ms"], timings["first_delta_ms"],
                   timings["total_ms"], len(full_text), mode_name, data.user_id)
            )

            await _finish_chat_turn(prep, data.user_id, data.message,
                                    full_text, mode_name, tools_used,
                                    streamed=True, timings=timings)
            dedup_mode = mode_name

            yield json.dumps({"type": "done", "full_text": full_text,
                              "mode_used": mode_name,
                              "reflection": prep["reflection"],
                              "premium_lock": bool(prep.get("premium_lock")),
                              "timings": timings},
                             ensure_ascii=False) + "\n"

        except Exception as e:
            logger.error(f"Error in chat stream for user {data.user_id}: {e}", exc_info=True)
            yield json.dumps({"type": "error", "message": str(e)[:200]},
                             ensure_ascii=False) + "\n"
        finally:
            # Заявку закрываем всегда: иначе одинаковый вопрос, пришедший
            # следом, будет вечно ждать ответа от упавшего хода.
            _chat_dedup_finish(dedup_key, dedup_fut, full_text, dedup_mode)

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        # без этого nginx/Amvera буферизуют ответ и весь смысл стрима пропадает
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ============================================
# ЧАТ С ЛИЧНОСТЯМИ /chat/ — токены вместо минут (09.10.2026)
# ============================================
# Отдельный продукт на том же движке: та же подготовка хода, тот же
# BasicMode с кризисным перехватом, но поверх — личность (personas.py), а
# платят токенами (tokens.py): 1 сообщение — 2 токена, озвучка — ещё 1,
# 50 бесплатно. Premium — без токенов. Адрес не /api/chat…, поэтому
# счётчик минут (_METER_AI_REGEX) его не трогает: списание здесь своё.

class PersonaChatRequest(BaseModel):
    user_id: int
    message: str
    persona: str = "fredi"
    # Голосовой режим: реплика сказана голосом, ответ прозвучит голосом —
    # списывается COST_VOICE_MODE, озвучка ответа идёт по метке voice_ref.
    voice: bool = False


async def _persona_premium(user_id: int) -> bool:
    try:
        from lektorij_lock import is_premium
        return await is_premium(user_id)
    except Exception:
        return False


@app.get("/api/personas")
async def personas_list():
    from personas import public_list
    return {"success": True, "personas": public_list()}


@app.get("/api/tokens/{user_id}")
@limiter.limit("60/minute")
async def tokens_status(request: Request, user_id: int):
    import tokens as _tok
    if user_id <= 0:
        return {"success": False, "error": "invalid user_id"}
    premium = await _persona_premium(user_id)
    try:
        async with db.get_connection() as conn:
            await conn.execute(
                "INSERT INTO fredi_users (user_id, created_at, updated_at) VALUES ($1, NOW(), NOW()) "
                "ON CONFLICT (user_id) DO NOTHING", user_id)
        st = await _tok.balance(db, user_id, _real_client_ip(request))
    except Exception as e:
        logger.error(f"tokens status {user_id}: {e}")
        return {"success": False, "error": "tokens unavailable"}
    packs = [{"plan": k, "tokens": v["tokens"], "price": int(float(v["amount"]))}
             for k, v in _tok.TOKEN_PACKS.items()]
    return {"success": True, "premium": premium, "packs": packs,
            "cost_message": _tok.COST_MESSAGE, "cost_voice": _tok.COST_VOICE,
            "cost_voice_mode": _tok.COST_VOICE_MODE, **st}


@app.post("/api/persona/stream")
@limiter.limit("20/minute")
async def persona_stream(request: Request, data: PersonaChatRequest):
    import tokens as _tok
    from personas import get as _persona
    uid = int(data.user_id or 0)
    msg = (data.message or "").strip()[:4000]
    if uid <= 0 or not msg:
        return JSONResponse(status_code=400, content={"success": False, "error": "bad request"})
    pid = _persona(data.persona)["id"]
    premium = await _persona_premium(uid)
    cost = _tok.COST_VOICE_MODE if data.voice else _tok.COST_MESSAGE
    import uuid as _uuid
    voice_ref = _uuid.uuid4().hex if data.voice else None
    left = None
    if not premium:
        try:
            await _tok.balance(db, uid, _real_client_ip(request))  # бесплатные при первом заходе
            left = await _tok.spend(db, uid, cost, f"{'vmsg' if data.voice else 'msg'}:{pid}")
        except Exception as e:
            logger.error(f"persona spend {uid}: {e}")
            return JSONResponse(status_code=503, content={"success": False, "error": "tokens unavailable"})
        if left is None:
            return JSONResponse(status_code=402, content={"success": False, "error": "NO_TOKENS", "balance": 0})

    async def event_stream():
        ok = False
        full_text = ""
        try:
            prep = await _prepare_chat_turn(uid, msg, "basic", persona=pid)
            mode_instance = prep["mode_instance"]
            yield json.dumps({"type": "start"}, ensure_ascii=False) + "\n"
            acc, sent = "", 0
            try:
                async for chunk in mode_instance.process_question_streaming(msg):
                    if not chunk:
                        continue
                    acc += chunk
                    shown = _normalize_reply(acc)
                    safe = shown[:-1]
                    if len(safe) > sent:
                        yield json.dumps({"type": "delta", "text": safe[sent:]}, ensure_ascii=False) + "\n"
                        sent = len(safe)
                full_text = _normalize_reply(acc)
                if len(full_text) > sent:
                    yield json.dumps({"type": "delta", "text": full_text[sent:]}, ensure_ascii=False) + "\n"
            except Exception as e:
                logger.warning(f"persona stream failed for {uid}: {e}")
                full_text = ""
            if not full_text.strip():
                fb = await _freddy_or_mode(prep, uid, msg)
                full_text = fb.get("response") or ""
                if full_text:
                    yield json.dumps({"type": "delta", "text": full_text}, ensure_ascii=False) + "\n"
            if not full_text.strip() or is_tech_fail(full_text):
                raise RuntimeError("empty reply")
            await _finish_chat_turn(prep, uid, msg, full_text, "basic", [], streamed=True, persona=pid)
            if voice_ref and not premium:
                await _tok.issue_voice(db, uid, voice_ref)
            ok = True
            yield json.dumps({"type": "done", "full_text": full_text, "persona": pid,
                              "premium": premium, "balance": left, "voice_ref": voice_ref},
                             ensure_ascii=False) + "\n"
        except Exception as e:
            logger.error(f"persona chat error {uid}: {e}", exc_info=True)
            yield json.dumps({"type": "error", "message": "Не получилось ответить. Токен возвращён."},
                             ensure_ascii=False) + "\n"
        finally:
            # Ответа нет — токен назад: человек платит за ответ, а не за попытку.
            if not ok and not premium:
                try:
                    await _tok.credit(db, uid, cost, "refund")
                except Exception as e:
                    logger.error(f"persona refund {uid}: {e}")

    return StreamingResponse(event_stream(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/persona/tts")
@limiter.limit("30/minute")
async def persona_tts(request: Request):
    import tokens as _tok
    from personas import get as _persona
    from services.voice_service import synthesize_persona_voice
    try:
        data = await request.json()
        uid = int(data.get("user_id") or 0)
    except Exception:
        return JSONResponse(status_code=400, content={"success": False, "error": "bad request"})
    text = str(data.get("text") or "").strip()[:2000]
    if uid <= 0 or not text:
        return JSONResponse(status_code=400, content={"success": False, "error": "bad request"})
    p = _persona(data.get("persona"))
    premium = await _persona_premium(uid)
    # Ответ в голосовом режиме уже оплачен целиком (COST_VOICE_MODE) —
    # по метке из done он звучит без второго списания, один раз.
    prepaid = False
    if not premium:
        prepaid = await _tok.claim_voice(db, uid, str(data.get("voice_ref") or ""))
        if not prepaid:
            left = await _tok.spend(db, uid, _tok.COST_VOICE, f"voice:{p['id']}")
            if left is None:
                return JSONResponse(status_code=402, content={"success": False, "error": "NO_TOKENS", "balance": 0})
    v = p.get("voice") or {}
    audio = await synthesize_persona_voice(text, v.get("provider", "fish"),
                                           v.get("voice", "filipp"), float(v.get("speed", 1.0)))
    if not audio:
        if not premium:
            # Голос не прозвучал — возвращаем то, что за него взяли.
            back = (_tok.COST_VOICE_MODE - _tok.COST_MESSAGE) if prepaid else _tok.COST_VOICE
            await _tok.credit(db, uid, back, "refund")
        return JSONResponse(status_code=502, content={"success": False, "error": "TTS failed"})
    return Response(content=audio, media_type="audio/mpeg")


@app.post("/api/persona/stt")
@limiter.limit("20/minute")
async def persona_stt(request: Request):
    """Распознавание речи для голосового режима /chat/. Не под счётчиком
    минут: /api/voice/stt под ним, и у анонима чата распознавание съедало бы
    минуты Фреди. Токены списывает /api/persona/stream с voice=true."""
    try:
        form = await request.form()
        audio_file = form.get("file")
        if not audio_file:
            return {"success": False, "error": "No audio file"}
        audio_bytes = await audio_file.read()
        if len(audio_bytes) > 3_000_000:
            return {"success": False, "error": "too long"}
        filename = audio_file.filename or "voice.webm"
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "webm"
        text = await voice_service.speech_to_text(audio_bytes, ext)
        if text:
            return {"success": True, "text": text}
        return {"success": False, "text": "", "error": "Не удалось распознать речь"}
    except Exception as e:
        logger.error(f"persona stt error: {e}")
        return {"success": False, "error": "stt failed"}


@app.get("/api/chat/history/{user_id}")
@limiter.limit("30/minute")
async def get_chat_history(request: Request, user_id: int, limit: int = 50):
    try:
        messages = await message_repo.get_history(user_id, limit)
        return {"success": True, "messages": messages}
    except Exception as e:
        logger.error(f"Error getting history for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Тема последнего разговора — для строки возврата в шапке приложения.
#
# Зачем. Вернувшийся человек ценнее нового: 15.09.2026 в приложении было
# 50 новых и 16 вернувшихся, но новые сидели 349 секунд, а вернувшиеся —
# 935. При этом шапка встречала обоих одинаково: «Я Фреди — ваш
# виртуальный психолог», как будто человек здесь впервые. Возвращает в
# разговор не приветствие, а собственная незакрытая тема.
#
# Что считается «последним разговором»: подряд идущие сообщения, между
# которыми меньше двух часов. Пауза больше — это уже другой заход, и
# тема у него своя. Тема — первая реплика человека в этом заходе: она
# называет, с чем он пришёл, тогда как последняя — чаще «спасибо» или
# «понятно».
_TOPIC_GAP_SECONDS = 2 * 3600
_TOPIC_MAX_CHARS = 60


def _last_topic(messages: list) -> dict:
    """messages — от старых к новым, как отдаёт message_repo.get_history."""
    from datetime import datetime as _dt, timezone as _tz

    def _ts(m):
        try:
            return _dt.fromisoformat(str(m.get("created_at")).replace("Z", "+00:00"))
        except Exception:
            return None

    msgs = [m for m in (messages or []) if m.get("content")]
    if not msgs:
        return {}
    # Идём с конца, пока паузы меньше двух часов: так отрезается последний заход.
    start = len(msgs) - 1
    for i in range(len(msgs) - 1, 0, -1):
        a, b = _ts(msgs[i - 1]), _ts(msgs[i])
        if a and b and (b - a).total_seconds() > _TOPIC_GAP_SECONDS:
            break
        start = i - 1
    session = msgs[start:]
    first_user = next((m for m in session if m.get("role") == "user"), None)
    if not first_user:
        return {}
    text = " ".join(str(first_user["content"]).split())
    if len(text) > _TOPIC_MAX_CHARS:
        # Режем по границе слова: обрывок посреди слова выглядит поломкой,
        # а не сокращением.
        cut = text[:_TOPIC_MAX_CHARS].rsplit(" ", 1)[0]
        text = (cut or text[:_TOPIC_MAX_CHARS]).rstrip(" ,.;:—-") + "…"
    last_at = _ts(session[-1])
    days = None
    if last_at:
        try:
            days = max(0, (_dt.now(_tz.utc) - last_at).days)
        except Exception:
            days = None
    return {"topic": text, "messages": len(session), "days_ago": days,
            "at": session[-1].get("created_at")}


@app.get("/api/chat/last-topic/{user_id}")
@limiter.limit("30/minute")
async def get_last_topic(request: Request, user_id: int):
    """Тема последнего разговора одной строкой. Пусто — значит разговоров ещё
    не было, и шапка покажет приглашение вместо возврата."""
    try:
        messages = await message_repo.get_history(user_id, 60)
        data = _last_topic(messages)
        return {"success": True, **data} if data else {"success": True}
    except Exception as e:
        logger.error(f"Error getting last topic for user {user_id}: {e}")
        # Шапка без темы просто покажет приглашение — падать тут незачем.
        return {"success": True}


# ФИХ 1: НОВЫЙ ЭНДПОИНТ /api/ai/generate
@app.post("/api/ai/generate")
@limiter.limit("20/minute")
async def ai_generate(request: Request, data: AIGenerateRequest):
    """
    Универсальная генерация текста через AI.
    Используется модулями: diary, emotions, healing, motivation,
    practices, relationships, skill_choice, strategy, tales.
    """
    try:
        # Размышление выключено намеренно. Через этот эндпоинт ходят
        # игры и тренажёры: им нужен короткий размеченный ответ, а не
        # рассуждение. С включённым размышлением бюджет max_tokens уходил
        # в невидимую часть, ответ приходил пустым, и на экране человек видел
        # «AI не вернул ответ». Ровно это уже чинили для чата в
        # modes/basic.py — сюда параметр просто не был проведён.
        result = await ai_service._simple_call(
            prompt=data.prompt,
            max_tokens=data.max_tokens,
            temperature=data.temperature,
            thinking=False
        )
        if result:
            return {"success": True, "content": result}
        else:
            # Причину отдаём наружу: без неё все отказы выглядят на фронте
            # одинаково, и разобрать, что случилось — кончился бюджет
            # токенов, отвалился ключ, был таймаут — по логам клиента
            # невозможно. Модули пишут её в аналитику.
            reason = getattr(ai_service, "last_error", "") or "AI не вернул ответ"
            logger.warning("ai_generate: пусто для user %s — %s", data.user_id, reason)
            return {"success": False, "error": reason}
    except Exception as e:
        logger.error(f"AI generate error for user {data.user_id}: {e}")
        return {"success": False, "error": str(e)}


# ========== ГЛУБОКИЙ АНАЛИЗ ==========
async def _is_premium_user(user_id) -> bool:
    """Есть ли активная подписка (для запертых разделов: полный разбор)."""
    try:
        from meter_routes import subscription_meter as _m
        return bool(_m and await _m.has_active_subscription(int(user_id)))
    except Exception:
        return False


# Первый разбор — в подарок (владелец, 18.09.2026).
#
# Замер 01–17.09: стену оплаты увидел 171 человек, кликнули по подписке 13,
# оплатили 4. Кто дошёл до кнопки — платит нормально; ломается сам экран
# с ценой. В опросе «что остановило» из 18 ответов семь «попробую потом»
# и семь «дорого», а «не понял, что даёт» — ноль. То есть людям понятно,
# что мы продаём, и непонятно, зачем это им: на стене восемь строк
# обещаний и ни одного доказательства.
#
# 25.09.2026: подарок заменён превью. Разбор генерируется каждому, кто
# прошёл тест, но без подписки сохраняется запертым (locked) и наружу
# уходит только начало портрета плюс объём остальных разделов —
# deep_preview.py. Подписка открывает тот же текст той же строкой.
#
# Почему не подарок. Он появился 19.09 как строка на стене оплаты, 23.09
# стену пересобрали под A/B и строку убрали — а серверная выдача осталась:
# любой, кто нажимал «часть 4» на экране теста, получал шесть разделов
# бесплатно и без обещания, при том что на том же экране кнопка звала
# купить их за 69 ₽. Уже выданные разборы остаются открытыми: строки без
# locked читаются как раньше, отбирать выданное нечестно.
async def _deep_never_generated(user_id) -> bool:
    """Первая ли это генерация разбора у человека (по ней — проход сквозь стену)."""
    try:
        return await user_repo.count_deep_analyses(user_id) == 0
    except Exception:
        return False


def _deep_locked_response(saved: dict) -> dict:
    """Ответ без подписки: превью запертого разбора, а не сам разбор."""
    from deep_preview import preview
    return {
        "success": False,
        "error": "premium_required",
        "premium_required": True,
        "locked": True,
        "preview": preview((saved or {}).get("analysis") or {}),
        "created_at": (saved or {}).get("created_at"),
    }


def _vector_levels(profile: dict) -> dict:
    """Четыре вектора так, как их видит человек на экране: среднее, округлённое.

    behavioral_levels — это список уровней по каждому ответу, и свести его
    в одно число можно по-разному. Клиент (test.js, calculateFinalProfile)
    берёт СРЕДНЕЕ и округляет — именно это число стоит в коде профиля
    СБ-5_ТФ-6_УБ-6_ЧВ-6 и в таблице векторов.

    На бэкенде до 14.09.2026 было два разных способа. Утренние сообщения и
    планировщик выходных считали среднее — верно. А полный разбор и поиск
    «двойников» брали ПОСЛЕДНИЙ элемент списка, то есть уровень последнего
    ответа по вектору. Человек с профилем СБ-5 мог получить платный разбор,
    написанный про СБ-3, потому что последним он ответил именно так.
    Заметить это по тексту невозможно: разбор выглядит осмысленным, просто
    он про другого человека.

    Шкала векторов — 1..6, а не 1..9: уровни 7–9 в тесте есть только у
    вопросов этапа мышления (они помечены measures, а не strategy) и в
    behavioral_levels не попадают. Проверено на 108 живых профилях
    17.09.2026: ни одного значения выше шести.

    Ещё две поправки от 17.09.2026, обе найдены на живых данных.

    ПЕРВАЯ: снимок важнее пересчёта. profile_data.sbLevel и соседние —
    это то, что тест посчитал в момент прохождения и показал человеку на
    экране. Пока снимок есть, считать заново незачем: любой пересчёт
    рискует разойтись с числом, которое человек уже видел.

    ВТОРАЯ: round() округляет половину до ЧЁТНОГО, а JS Math.round —
    вверх. Среднее 4.5 давало здесь 4, а на экране 5. У 74 профилей из
    108 «двойники» показывали вектора, не сходившиеся с кодом профиля
    рядом в той же карточке.
    """
    snapshot = profile.get('profile_data') or {}
    fields = {'СБ': 'sbLevel', 'ТФ': 'tfLevel', 'УБ': 'ubLevel', 'ЧВ': 'chvLevel'}
    levels = profile.get('behavioral_levels') or {}
    out = {}
    for k in ('СБ', 'ТФ', 'УБ', 'ЧВ'):
        snap = snapshot.get(fields[k])
        if isinstance(snap, (int, float)) and snap:
            out[k] = int(snap)
            continue
        arr = levels.get(k) or []
        if isinstance(arr, (int, float)):
            arr = [arr]
        nums = [float(x) for x in arr if isinstance(x, (int, float))]
        out[k] = int(math.floor(sum(nums) / len(nums) + 0.5)) if nums else 3
    return out


_ANALYSIS_KEYS = ("portrait", "loops", "mechanisms", "growth", "forecast", "keys")


def _salvage_json_sections(text: str, keys=_ANALYSIS_KEYS) -> dict:
    """Собирает разделы из недописанного или битого JSON.

    14.09.2026 полный разбор падал у владельца двумя способами:
    «Unterminated string starting at: line 6 column 14» — модель уперлась
    в max_tokens и оборвала JSON на пятом разделе из шести, и
    «Expecting ',' delimiter» — незаэкранированный символ внутри строки.
    В обоих случаях человек, заплативший за разбор, видел на экране текст
    питоновского парсера и пустоту.

    Пять готовых разделов из шести — это разбор, а не ошибка. Здесь
    вытаскивается каждый раздел по отдельности: целая строка разбирается
    json.loads, оборванная берётся как есть до обрыва.
    """
    out = {}
    for k in keys:
        m = re.search(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)' % re.escape(k), text, re.S)
        if not m:
            continue
        raw = m.group(1)
        try:
            val = json.loads('"' + raw + '"')
        except json.JSONDecodeError:
            val = raw.replace('\\"', '"').replace('\\n', '\n').replace('\\t', '\t')
        val = val.strip()
        # Совсем короткий огрызок — не раздел, а начало фразы.
        if len(val) >= 40:
            out[k] = val
    return out


@app.post("/api/deep-analysis")
@limiter.limit("5/minute")
async def deep_analysis(request: Request, data: ChatRequest):
    try:
        context_obj = await context_repo.get(data.user_id) or {}
        profile = await user_repo.get_profile(data.user_id) or {}

        has_profile = bool(profile.get('profile_data') or profile.get('ai_generated_profile'))
        if not has_profile:
            return {"success": False, "error": "Сначала пройдите тест"}

        # Полный разбор — часть подписки (решение владельца 12.09.2026).
        # Без подписки разбор генерируется один раз и сохраняется
        # запертым: человек видит начало и объём (превью), текст целиком
        # открывает подписка. Второй разбор без подписки не генерируется:
        # если он уже есть — запертый отдаём превью, открытый (выданный
        # до 25.09) — просто замок.
        is_premium = await _is_premium_user(data.user_id)
        if not is_premium:
            saved = await user_repo.get_last_deep_analysis(data.user_id)
            if saved and saved.get("locked"):
                return _deep_locked_response(saved)
            if saved:
                return {"success": False, "error": "premium_required", "premium_required": True}

        profile_data = profile.get('profile_data', {})
        vec = _vector_levels(profile)
        deep_patterns = profile.get('deep_patterns', {})

        system_prompt = """Ты — психолог Фреди. Проведи ГЛУБОКИЙ психологический анализ личности пользователя.

ВЕРНИ ОТВЕТ СТРОГО В ФОРМАТЕ JSON:
{
  "portrait": "Глубинный портрет (5-6 предложений)",
  "loops": "Системные петли (5-6 предложений)",
  "mechanisms": "Скрытые механизмы (5-6 предложений)",
  "growth": "Точки роста (5-6 предложений)",
  "forecast": "Прогноз (4-5 предложений)",
  "keys": "Персональные ключи (4-5 предложений)"
}

ПРАВИЛА: пиши на русском, обращайся на "ты", без эмодзи, без маркдауна."""

        user_prompt = f"""
Данные пользователя:
Профиль: {profile_data.get('display_name', 'не определен')}
Тип восприятия: {profile.get('perception_type', 'не определен')}
Уровень мышления: {profile.get('thinking_level', 5)}/9

Поведенческие уровни:
СБ: {vec['СБ']}/6
ТФ: {vec['ТФ']}/6
УБ: {vec['УБ']}/6
ЧВ: {vec['ЧВ']}/6

Глубинные паттерны:
{json.dumps(deep_patterns, ensure_ascii=False, indent=2) if deep_patterns else 'Нет данных'}

AI-профиль:
{profile.get('ai_generated_profile', 'Нет данных')[:1500]}

Верни строго JSON, 5-6 предложений в каждом разделе.
"""

        # max_tokens=6000, а не 4000: шесть разделов по 5–6 предложений
        # по-русски в 4000 не помещались, и JSON обрывался на пятом.
        # json_mode заставляет провайдера отдать синтаксически корректный
        # объект, а не JSON обычным текстом.
        response = await ai_service._call_deepseek(
            system_prompt, user_prompt, max_tokens=6000, temperature=0.7, json_mode=True)

        if response:
            cleaned = re.sub(r'^```json\s*', '', response)
            cleaned = re.sub(r'\s*```$', '', cleaned)
            analysis_data = None
            try:
                analysis_data = json.loads(cleaned)
            except json.JSONDecodeError:
                # Модель иногда добавляет фразу до или после JSON — берём
                # первый блок в фигурных скобках. Раньше это давало пустой
                # разбор без ошибки на экране.
                m = re.search(r'\{.*\}', cleaned, re.S)
                if m:
                    try:
                        analysis_data = json.loads(m.group(0))
                    except json.JSONDecodeError:
                        analysis_data = None
            if not isinstance(analysis_data, dict) or not analysis_data:
                analysis_data = _salvage_json_sections(cleaned)
                if analysis_data:
                    logger.warning(
                        "Разбор собран по частям: %s из %s разделов",
                        len(analysis_data), len(_ANALYSIS_KEYS))
            if not analysis_data:
                logger.error("Deep analysis: JSON не разобран, ответ: %r", cleaned[:500])
                return {"success": False,
                        "error": "Разбор не собрался с первого раза. Нажмите «Провести новый анализ»."}
            await user_repo.save_deep_analysis(data.user_id, analysis_data, locked=not is_premium)
            if not is_premium:
                try:
                    await log_server_event(data.user_id, "deep_preview_generated", {
                        "chars": sum(len(str(v or "")) for v in analysis_data.values()),
                    })
                except Exception:
                    pass
                return _deep_locked_response({"analysis": analysis_data})
            return {"success": True, "analysis": analysis_data}
        else:
            return {"success": False, "error": "Не удалось сгенерировать анализ"}

    except Exception as e:
        # Текст исключения наружу не отдаём: 14.09 владелец увидел на
        # экране «Unterminated string starting at: line 6 column 14».
        logger.error(f"Deep analysis error: {e}", exc_info=True)
        return {"success": False, "error": "Не удалось собрать разбор. Попробуйте ещё раз."}


@app.get("/api/deep-analysis/{user_id}")
@limiter.limit("30/minute")
async def get_saved_deep_analysis(request: Request, user_id: Union[int, str]):
    try:
        try:
            user_id_for_db = int(user_id)
        except (ValueError, TypeError):
            user_id_for_db = user_id

        # Открытый разбор человек читает всегда — и подписчик, и тот, кому
        # его выдали до 25.09 (подарком). Отбирать выданное при отписке
        # нечестно, а главное — незачем: текст уже в базе, и повторное
        # чтение нам ничего не стоит.
        #
        # Запертый разбор открывается подпиской в момент чтения: человек
        # заплатил — и получает ровно тот текст, начало которого видел.
        saved_analysis = await user_repo.get_last_deep_analysis(user_id_for_db)

        if saved_analysis:
            if saved_analysis.get("locked"):
                if await _is_premium_user(user_id_for_db):
                    await user_repo.unlock_deep_analysis(user_id_for_db)
                else:
                    return {**_deep_locked_response(saved_analysis), "analysis": None, "cached": True}
            return {
                "success": True,
                "analysis": saved_analysis["analysis"],
                "cached": True,
                "created_at": saved_analysis.get("created_at"),
                "updated_at": saved_analysis.get("updated_at")
            }

        # Разбора нет — клиент зовёт генерацию. Без подписки она вернёт
        # превью, с подпиской — разбор целиком; решает POST, не эта ручка.
        return {
            "success": False,
            "analysis": None,
            "cached": False,
            "will_lock": not await _is_premium_user(user_id_for_db),
            "message": "Анализ ещё не выполнен."
        }
    except Exception as e:
        logger.error(f"Error getting saved deep analysis for user {user_id}: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/deep-analysis/{user_id}/history")
@limiter.limit("20/minute")
async def get_deep_analysis_history(request: Request, user_id: Union[int, str], limit: int = 10):
    try:
        try:
            user_id_for_db = int(user_id)
        except (ValueError, TypeError):
            user_id_for_db = user_id
        history = await user_repo.get_deep_analyses_history(user_id_for_db, limit)
        # Запертый разбор в историю без подписки не попадает: иначе текст,
        # которого нет в превью, читался бы соседней ручкой.
        if not await _is_premium_user(user_id_for_db):
            history = [h for h in history if not h.get("locked")]
        return {"success": True, "history": history, "total": len(history)}
    except Exception as e:
        logger.error(f"Error getting deep analysis history for user {user_id}: {e}")
        return {"success": False, "error": str(e), "history": []}


# ---------- ГОЛОС ----------
@app.post("/api/voice/process")
@limiter.limit("10/minute")
async def process_voice(
    request: Request,
    user_id: str = Form(...),
    voice: UploadFile = File(...),
    mode: str = Form("psychologist")
):
    try:
        audio_bytes = await voice.read()
        if len(audio_bytes) < 1000:
            return {"success": False, "error": "Аудио файл слишком короткий"}

        # Определяем формат из имени файла (iOS отправляет mp4/aac, не wav)
        audio_format = "wav"
        if voice.filename:
            ext = voice.filename.rsplit('.', 1)[-1].lower() if '.' in voice.filename else ""
            if ext in ("mp4", "aac", "webm", "ogg", "mp3"):
                audio_format = ext

        recognized_text = await voice_service.speech_to_text(audio_bytes, audio_format)
        if not recognized_text or not recognized_text.strip():
            return {"success": False, "error": "Не удалось распознать речь"}

        recognized_text = _normalize_fredi_wake_word(recognized_text)
        logger.info(f"🎤 Распознано: «{recognized_text}»")

        try:
            user_id_int = int(user_id)
            user_id_for_db = user_id_int
        except ValueError:
            user_id_for_db = user_id
            async with db.get_connection() as conn:
                exists = await conn.fetchval("SELECT 1 FROM fredi_users WHERE user_id::text = $1", user_id)
                if not exists:
                    await conn.execute(
                        "INSERT INTO fredi_users (user_id, username, created_at) VALUES ($1, $2, NOW())",
                        user_id, f"user_{user_id}"
                    )

        context_obj = await context_repo.get(user_id_for_db) or {}
        profile = await user_repo.get_profile(user_id_for_db) or {}

        has_profile = bool(profile.get('profile_data') or profile.get('ai_generated_profile'))
        if not has_profile:
            mode_name = "basic"
        else:
            mode_name = context_obj.get("communication_mode", mode)
        # Premium-gate: без активной подписки premium-роли понижаются до basic.
        mode_name = await _enforce_premium_mode(user_id_for_db, mode_name)

        # ФИХ 3: загружаем историю
        try:
            history_rows = await message_repo.get_history(user_id_for_db, limit=10)
            history = [{'role': m['role'], 'content': m['content']} for m in reversed(history_rows)]
        except Exception:
            history = []

        # ФИХ 4: счётчик BasicMode
        if not has_profile:
            msg_count = context_obj.get('_basic_msg_count', 0) + 1
            context_obj['_basic_msg_count'] = msg_count
            await context_repo.save(user_id_for_db, context_obj)
        else:
            msg_count = 0

        # ВАЖНОЕ ИЗМЕНЕНИЕ (05.2026): убран авто-accept оффера теста.
        # Тест запускается явным действием юзера через UI.

        user_data = {
            "profile_data": profile.get("profile_data", {}),
            "perception_type": profile.get("perception_type", "не определен"),
            "thinking_level": profile.get("thinking_level", 5),
            "deep_patterns": profile.get("deep_patterns", {}),
            "behavioral_levels": profile.get("behavioral_levels", {}),
            "dilts_counts": profile.get("dilts_counts", {}),
            "confinement_model": profile.get("confinement_model"),
            "history": history,
            "message_count": msg_count,
            "test_offered": context_obj.get("basic_test_offered", False),  # флаг предложения теста
            "via_voice": True,  # распознанная речь — BasicMode переспросит странное слово
        }

        class SimpleContext:
            def __init__(self, data):
                self.name = data.get("name", "друг")
                self.gender = data.get("gender")
                self.age = data.get("age")
                self.city = data.get("city")
                self.weather_cache = data.get("weather_cache")
                self.communication_mode = data.get("communication_mode", "psychologist")

        simple_context = SimpleContext(context_obj)
        _merge_psychologist_state(user_data, context_obj)
        if mode_name == "basic":
            user_data["basic_mode_preset"] = await get_basic_mode_preset()
        mode_instance = get_mode(mode_name, user_id_for_db, user_data, simple_context)
        mode_instance, _ = await _premium_gate_instance(mode_name, mode_instance, user_id_for_db)

        response_text = None

        if hasattr(mode_instance, 'process_question_full'):
            try:
                response_text = await mode_instance.process_question_full(recognized_text)
            except Exception as e:
                logger.warning(f"process_question_full failed: {e}")

        if response_text is None and hasattr(mode_instance, 'process_question_streaming'):
            try:
                response_text = ""
                async for chunk in mode_instance.process_question_streaming(recognized_text):
                    response_text += chunk

                # ФИХ: пробелы после склейки чанков
                import re as _re2
                response_text = _re2.sub(r'([.!?,;:])([^\s\d\)\]\}])', r'\1 \2', response_text)
                response_text = _re2.sub(r'([—–])([^\s])', r'\1 \2', response_text)
                response_text = _re2.sub(r'([а-яё])([А-ЯЁ])', r'\1 \2', response_text)
                response_text = _re2.sub(r'\s+', ' ', response_text).strip()
            except Exception as e:
                logger.warning(f"process_question_streaming failed: {e}")

        if response_text is None or not response_text.strip():
            try:
                result = mode_instance.process_question(recognized_text)
                response_text = result.get("response", "")
            except Exception as e:
                logger.error(f"All methods failed: {e}")
                response_text = tech_fail_reply(user_id)

        if not response_text or not response_text.strip():
            response_text = tech_fail_reply(user_id)

        # Persist test_offered for BasicMode after processing
        if mode_name == "basic" and hasattr(mode_instance, 'test_offered'):
            context_obj["basic_test_offered"] = mode_instance.test_offered
            await context_repo.save(user_id_for_db, context_obj)
        await _save_psychologist_state(user_id_for_db, context_obj, mode_instance, mode_name)

        # normalize_tts_text вызывается внутри voice_service — не дублируем
        logger.info(f"💬 AI response: {len(response_text)} символов")

        audio_base64 = await voice_service.text_to_speech(response_text, mode_name)

        await message_repo.save(user_id_for_db, "user", recognized_text, {"voice": True, "mode": mode_name})
        await message_repo.save(user_id_for_db, "assistant", response_text, {"voice": True, "mode": mode_name})

        await log_event(user_id_for_db, "voice", {
            "text_length": len(recognized_text),
            "mode": mode_name,
            "has_profile": has_profile,
        })

        return {
            "success": True,
            "recognized_text": recognized_text,
            "answer": response_text,
            "audio_base64": audio_base64,
            "audio_mime": "audio/mpeg"
        }

    except Exception as e:
        logger.error(f"Error processing voice for user {user_id}: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


@app.post("/api/voice/process_stream")
@limiter.limit("10/minute")
async def process_voice_stream(
    request: Request,
    user_id: str = Form(...),
    voice: UploadFile = File(...),
    mode: str = Form("psychologist"),
    text_only: bool = Form(False),
):
    """Streaming-версия /api/voice/process.

    Возвращает NDJSON (application/x-ndjson). Каждая строка — JSON-событие:
      • {"type":"transcript","text":"<распознанная речь>"}
      • {"type":"audio","b64":"<mp3-base64>","text":"<предложение>"}   (повторяется)
      • {"type":"done","full_text":"..."}
      • {"type":"error","message":"..."}

    Главный выигрыш: TTS делается per-sentence сразу как только LLM отдал
    предложение, клиент начинает играть первое предложение пока следующие
    ещё в TTS. Time-to-first-audio: ~11с вместо ~14.5с.

    Tест-acceptance edge case (юзер согласился на оффер теста) обрабатывается
    как single-shot: одно audio-событие + done с action=open_test.

    text_only=true — беззвучный режим фронта (кнопка в шапке окна
    разговора): сказать вслух человек может, а слушать сейчас нет. Тогда
    TTS не вызывается вовсе, а события audio уходят с одним полем text.
    Старые клиенты такое событие уже понимают: текст они добавляют в
    ленту, а enqueueAudio на пустом b64 выходит сразу.
    """
    try:
        audio_bytes = await voice.read()
        if len(audio_bytes) < 1000:
            return JSONResponse({"success": False, "error": "Аудио файл слишком короткий"}, status_code=400)

        audio_format = "wav"
        if voice.filename:
            ext = voice.filename.rsplit('.', 1)[-1].lower() if '.' in voice.filename else ""
            if ext in ("mp4", "aac", "webm", "ogg", "mp3"):
                audio_format = ext

        recognized_text = await voice_service.speech_to_text(audio_bytes, audio_format)
        if not recognized_text or not recognized_text.strip():
            return JSONResponse({"success": False, "error": "Не удалось распознать речь"}, status_code=400)

        recognized_text = _normalize_fredi_wake_word(recognized_text)
        logger.info(f"🎤 (stream) Распознано: «{recognized_text}»")

        try:
            user_id_int = int(user_id)
            user_id_for_db = user_id_int
        except ValueError:
            user_id_for_db = user_id
            async with db.get_connection() as conn:
                exists = await conn.fetchval("SELECT 1 FROM fredi_users WHERE user_id::text = $1", user_id)
                if not exists:
                    await conn.execute(
                        "INSERT INTO fredi_users (user_id, username, created_at) VALUES ($1, $2, NOW())",
                        user_id, f"user_{user_id}"
                    )

        context_obj = await context_repo.get(user_id_for_db) or {}
        profile = await user_repo.get_profile(user_id_for_db) or {}
        has_profile = bool(profile.get('profile_data') or profile.get('ai_generated_profile'))
        mode_name = "basic" if not has_profile else context_obj.get("communication_mode", mode)
        # Premium-gate: без активной подписки premium-роли понижаются до basic.
        mode_name = await _enforce_premium_mode(user_id_for_db, mode_name)

        try:
            history_rows = await message_repo.get_history(user_id_for_db, limit=10)
            history = [{'role': m['role'], 'content': m['content']} for m in reversed(history_rows)]
        except Exception:
            history = []

        if not has_profile:
            msg_count = context_obj.get('_basic_msg_count', 0) + 1
            context_obj['_basic_msg_count'] = msg_count
            await context_repo.save(user_id_for_db, context_obj)
        else:
            msg_count = 0

        # ВАЖНОЕ ИЗМЕНЕНИЕ (05.2026): убран авто-accept оффера теста
        # из stream-голосового режима. Тест — только через UI.

        async def event_stream():
            # 1. Transcript
            yield json.dumps({"type": "transcript", "text": recognized_text}, ensure_ascii=False) + "\n"

            try:
                # Обычный режим: stream sentences → TTS per-sentence.
                user_data = {
                    "profile_data": profile.get("profile_data", {}),
                    "perception_type": profile.get("perception_type", "не определен"),
                    "thinking_level": profile.get("thinking_level", 5),
                    "deep_patterns": profile.get("deep_patterns", {}),
                    "behavioral_levels": profile.get("behavioral_levels", {}),
                    "dilts_counts": profile.get("dilts_counts", {}),
                    "confinement_model": profile.get("confinement_model"),
                    "history": history,
                    "message_count": msg_count,
                    "test_offered": context_obj.get("basic_test_offered", False),
                    "via_voice": True,
                }

                class SimpleContext:
                    def __init__(self, data):
                        self.name = data.get("name", "друг")
                        self.gender = data.get("gender")
                        self.age = data.get("age")
                        self.city = data.get("city")
                        self.weather_cache = data.get("weather_cache")
                        self.communication_mode = data.get("communication_mode", "psychologist")

                simple_context = SimpleContext(context_obj)
                _merge_psychologist_state(user_data, context_obj)
                if mode_name == "basic":
                    user_data["basic_mode_preset"] = await get_basic_mode_preset()
                mode_instance = get_mode(mode_name, user_id_for_db, user_data, simple_context)
                mode_instance, _ = await _premium_gate_instance(mode_name, mode_instance, user_id_for_db)

                full_text_parts = []
                # Какой TTS-провайдер озвучивает этот стрим. None = ещё не
                # определился (первое предложение); после первой успешной
                # синтезации фиксируется на весь остаток ответа, чтобы голос
                # не менялся посередине (см. PR с фиксом TTS voice switching).
                tts_pinned_provider: Optional[str] = None
                if hasattr(mode_instance, 'process_question_streaming'):
                    # Посегментная озвучка: первое готовое предложение (до точки)
                    # сразу уходит в TTS, пока LLM дописывает остальное. Склеиваем
                    # токен-дельты (у психолога/коуча/тренера — сырые под-словные)
                    # в буфер и режем на предложения через _split_stream_buffer.
                    #
                    # Диагностика латентности (греп «VOICE_LAT»): first_audio —
                    # время до первого звука; llm_wait — сколько ждали предложение
                    # от LLM (= скорость генерации); tts — задержка синтеза;
                    # done — итог по всему ответу.
                    from modes.basic import _split_stream_buffer
                    from services.voice_service import text_to_speech_with_provider as _tts_wp

                    _t0 = time.time()
                    _lat = {"t_prev": _t0, "idx": 0, "first": False}

                    async def _synth_sentence(sentence: str):
                        """Синтез одного целого предложения. Возвращает (b64|None, text)."""
                        nonlocal tts_pinned_provider
                        sentence = (sentence or "").strip()
                        if not sentence:
                            return None, None
                        _lat["idx"] += 1
                        _idx = _lat["idx"]
                        _gap_ms = int((time.time() - _lat["t_prev"]) * 1000)  # ожидание фразы от LLM
                        _lat["t_prev"] = time.time()
                        full_text_parts.append(sentence)
                        if text_only:
                            # Беззвучный режим: синтез пропускаем целиком.
                            # Это не только тишина у человека — это ещё и
                            # не потраченные деньги и секунды на озвучку,
                            # которую никто не услышит.
                            return None, sentence
                        # Пиним TTS-провайдера на весь стрим: если первое
                        # предложение озвучил Fish, остальные тоже только Fish.
                        # Иначе Fish-сбой посередине переключает на Yandex и
                        # юзер слышит смену голоса в середине ответа.
                        _t_tts = time.time()
                        try:
                            audio_bytes, used_provider = await _tts_wp(
                                sentence, mode_name, pin_provider=tts_pinned_provider
                            )
                            _tts_ms = int((time.time() - _t_tts) * 1000)
                            if audio_bytes is not None:
                                if tts_pinned_provider is None and used_provider:
                                    tts_pinned_provider = used_provider
                                if not _lat["first"]:
                                    _lat["first"] = True
                                    logger.info(
                                        f"🎙️ VOICE_LAT[http] first_audio={int((time.time()-_t0)*1000)}ms "
                                        f"sent#1 chars={len(sentence)} llm_wait={_gap_ms}ms "
                                        f"tts={_tts_ms}ms prov={used_provider} bytes={len(audio_bytes)}"
                                    )
                                else:
                                    logger.info(
                                        f"🎙️ VOICE_LAT[http] sent#{_idx} chars={len(sentence)} "
                                        f"llm_wait={_gap_ms}ms tts={_tts_ms}ms "
                                        f"prov={used_provider or tts_pinned_provider} bytes={len(audio_bytes)}"
                                    )
                                return base64.b64encode(audio_bytes).decode('ascii'), sentence
                            else:
                                logger.warning(
                                    f"🎙️ VOICE_LAT[http] sent#{_idx} chars={len(sentence)} "
                                    f"tts={_tts_ms}ms NO_AUDIO"
                                )
                        except Exception as _e:
                            logger.warning(f"🎙️ VOICE_LAT[http] sent#{_idx} TTS_ERR ({_e}): «{sentence[:60]}»")
                        return None, sentence

                    def _sentence_event(b64, text):
                        """Событие одного предложения. Без b64 — молча, одним текстом."""
                        ev = {"type": "audio", "text": text}
                        if b64:
                            ev["b64"] = b64
                        return json.dumps(ev, ensure_ascii=False) + "\n"

                    _buf = ""
                    async for chunk in mode_instance.process_question_streaming(recognized_text):
                        if not chunk:
                            continue
                        _buf += chunk  # сырая склейка — пробелы токенов сохраняются
                        ready, _buf = _split_stream_buffer(_buf)
                        for _s in ready:
                            _b64, _txt = await _synth_sentence(_s)
                            if _b64 or (text_only and _txt):
                                yield _sentence_event(_b64, _txt)
                    # Флешим остаток буфера (последнее предложение без завершающего пробела)
                    if _buf.strip():
                        _b64, _txt = await _synth_sentence(_buf)
                        if _b64 or (text_only and _txt):
                            yield _sentence_event(_b64, _txt)

                    if _lat["first"]:
                        logger.info(
                            f"🎙️ VOICE_LAT[http] done sentences={_lat['idx']} "
                            f"total={int((time.time()-_t0)*1000)}ms "
                            f"chars={sum(len(p) for p in full_text_parts)}"
                        )

                if not full_text_parts:
                    # Fallback: process_question напрямую.
                    try:
                        result = mode_instance.process_question(recognized_text)
                        full_text = (result.get("response", "") or "").strip()
                    except Exception as _e:
                        logger.error(f"stream fallback process_question failed: {_e}")
                        full_text = tech_fail_reply(user_id)
                    if full_text:
                        full_text_parts = [full_text]
                        if text_only:
                            yield json.dumps({"type": "audio", "text": full_text}, ensure_ascii=False) + "\n"
                        else:
                            try:
                                audio_b64 = await voice_service.text_to_speech(full_text, mode_name)
                                if audio_b64:
                                    yield json.dumps({"type": "audio", "b64": audio_b64, "text": full_text}, ensure_ascii=False) + "\n"
                            except Exception as _e:
                                logger.warning(f"TTS fallback failed: {_e}")

                full_text = " ".join(full_text_parts).strip() or tech_fail_reply(user_id)

                # Persist + analytics.
                if mode_name == "basic" and hasattr(mode_instance, 'test_offered'):
                    context_obj["basic_test_offered"] = mode_instance.test_offered
                    await context_repo.save(user_id_for_db, context_obj)
                await _save_psychologist_state(user_id_for_db, context_obj, mode_instance, mode_name)

                await message_repo.save(user_id_for_db, "user", recognized_text, {"voice": True, "mode": mode_name})
                await message_repo.save(user_id_for_db, "assistant", full_text, {"voice": True, "mode": mode_name})
                await log_event(user_id_for_db, "voice", {
                    "text_length": len(recognized_text),
                    "mode": mode_name,
                    "has_profile": has_profile,
                    "streamed": True,
                })

                yield json.dumps({"type": "done", "full_text": full_text}, ensure_ascii=False) + "\n"

            except Exception as e:
                logger.error(f"voice/process_stream gen failed: {e}", exc_info=True)
                yield json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False) + "\n"

        return StreamingResponse(event_stream(), media_type="application/x-ndjson")

    except Exception as e:
        logger.error(f"Error processing voice stream for user {user_id}: {e}", exc_info=True)
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.post("/api/voice/stt")
@limiter.limit("20/minute")
async def voice_stt_only(request: Request):
    """Speech-to-text only — no AI processing. For dreams, diary, etc."""
    try:
        form = await request.form()
        audio_file = form.get("file")
        if not audio_file:
            return {"success": False, "error": "No audio file"}

        audio_bytes = await audio_file.read()
        filename = audio_file.filename or "voice.wav"
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "wav"

        text = await voice_service.speech_to_text(audio_bytes, ext)
        text = _normalize_fredi_wake_word(text) if text else text
        if text:
            logger.info(f"🎤 STT-only: {len(text)} chars")
            return {"success": True, "text": text}
        else:
            return {"success": False, "text": "", "error": "Не удалось распознать речь"}
    except Exception as e:
        logger.error(f"STT-only error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/voice/tts")
@limiter.limit("30/minute")
async def text_to_speech_endpoint(
    request: Request,
    text: str = Form(...),
    mode: str = Form("psychologist")
):
    try:
        audio_base64 = await voice_service.text_to_speech(text, mode)
        if audio_base64:
            audio_bytes = base64.b64decode(audio_base64)
            return Response(content=audio_bytes, media_type="audio/mpeg")
        raise HTTPException(status_code=500, detail="TTS failed")
    except Exception as e:
        logger.error(f"TTS error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# ---------- ДИАГНОСТИКА ГОЛОСА ----------
@app.post("/api/debug/tts")
async def debug_tts(request: Request):
    """
    Диагностика TTS — показывает текст на каждом шаге обработки.
    POST {"text": "...", "mode": "psychologist|coach|trainer|basic"}
    """
    try:
        from services.voice_service import (
            normalize_tts_text, process_remakes_to_text,
            process_vocal_markers, VOICES, VOICE_SETTINGS
        )
        data = await request.json()
        text = data.get("text", "Привет, как у тебя дела сегодня?")
        mode = data.get("mode", "psychologist")

        # Пошаговая обработка
        steps = {"0_original": text}

        # Шаг 1: эмодзи
        import re
        t = re.sub(
            "[\U0001F600-\U0001F64F\U0001F300-\U0001F5FF"
            "\U0001F680-\U0001F6FF\U0001F900-\U0001F9FF"
            "\U0001FA00-\U0001FAFF]+", '', text, flags=re.UNICODE
        )
        steps["1_no_emoji"] = t

        # Шаг 2: ремарки
        t = process_remakes_to_text(t)
        steps["2_no_remakes"] = t

        # Шаг 3: вокальные маркеры
        t = process_vocal_markers(t)
        steps["3_no_markers"] = t

        # Шаг 4: спецсимволы
        t = re.sub(r'[#_`~<>|@$%^&+={}\\]', '', t)
        steps["4_no_special"] = t

        # Шаг 5: точка в конце
        if t and t[-1] not in '.!?':
            t += '.'
        steps["5_punctuation"] = t

        # Шаг 6: нормализация пробелов
        t = re.sub(r'\s+', ' ', t).strip()
        steps["6_spaces"] = t

        # Итоговый normalize_tts_text
        final = normalize_tts_text(text)
        steps["FINAL"] = final

        # Анализ проблем
        issues = []
        if '  ' in final:                        issues.append("двойные пробелы")
        if re.search(r'[а-яё][А-ЯЁ]', final):   issues.append("склеенные слова")
        if re.search(r'\w,\w', final):          issues.append("запятая без пробела")
        if re.search(r'(?<![а-яё])-(?![а-яё])', final, re.I):
            issues.append("одиночный дефис")

        # Голосовые параметры
        voice    = VOICES.get(mode, VOICES["default"])
        settings = VOICE_SETTINGS.get(mode, VOICE_SETTINGS["default"])

        # Генерируем аудио
        audio_b64 = await voice_service.text_to_speech(text, mode)

        logger.info(f"🔍 DEBUG TTS | режим={mode} голос={voice} скорость={settings['speed']}")
        logger.info(f"   ВХОД:  {repr(text[:200])}")
        logger.info(f"   ИТОГ:  {repr(final[:200])}")
        if issues: logger.warning(f"   ⚠️ {issues}")

        return {
            "pipeline":     steps,
            "voice_params": {"voice": voice, "speed": settings["speed"], "mode": mode},
            "issues":       issues,
            "stats": {
                "words_in":  len(text.split()),
                "words_out": len(final.split()),
                "chars_in":  len(text),
                "chars_out": len(final),
            },
            "audio_base64": audio_b64,
            "audio_mime":   "audio/mpeg"
        }
    except Exception as e:
        logger.error(f"Debug TTS error: {e}", exc_info=True)
        return {"error": str(e)}


@app.get("/api/debug/voice-config")
async def debug_voice_config(request: Request):
    """Текущая конфигурация голосов"""
    from services.voice_service import VOICES, VOICE_SETTINGS
    return {
        "voices":              VOICES,
        "settings":            VOICE_SETTINGS,
        "deepgram_configured": bool(os.environ.get("DEEPGRAM_API_KEY")),
        "yandex_configured":   bool(os.environ.get("YANDEX_API_KEY")),
    }


# ---------- ПОГОДА ----------
@app.get("/api/weather/{user_id}")
@limiter.limit("30/minute")
async def get_weather(request: Request, user_id: int):
    try:
        context = await context_repo.get(user_id) or {}
        city = context.get("city")
        if not city:
            return {"success": False, "error": "Город не указан в профиле"}
        weather = await weather_service.get_weather(city)
        if weather:
            return {
                "success": True,
                "weather": {
                    "city": weather["city"],
                    "temperature": weather["temperature"],    # ФИХ 5: правильный ключ
                    "feels_like": weather["feels_like"],
                    "description": weather["description"],
                    "icon": weather["icon"],
                    "humidity": weather["humidity"],
                    "wind_speed": weather["wind_speed"],
                    "pressure": weather["pressure"]
                }
            }
        else:
            return {"success": False, "error": f"Не удалось получить погоду для города {city}"}
    except Exception as e:
        logger.error(f"Error getting weather for user {user_id}: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/weather/by-city")
@limiter.limit("60/minute")
async def get_weather_by_city(request: Request, city: str):
    try:
        if not city:
            return {"success": False, "error": "Название города не указано"}
        weather = await weather_service.get_weather(city)
        if weather:
            return {
                "success": True,
                "weather": {
                    "city": weather["city"],
                    "temperature": weather["temperature"],    # ФИХ 5
                    "feels_like": weather["feels_like"],
                    "description": weather["description"],
                    "icon": weather["icon"],
                    "humidity": weather["humidity"],
                    "wind_speed": weather["wind_speed"],
                    "pressure": weather["pressure"]
                }
            }
        else:
            return {"success": False, "error": f"Не удалось получить погоду для города {city}"}
    except Exception as e:
        logger.error(f"Error getting weather for city {city}: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/weather/set-city")
@limiter.limit("10/minute")
async def set_user_city(request: Request):
    try:
        data = await request.json()
        user_id = data.get("user_id")
        city = data.get("city")
        if not user_id or not city:
            return {"success": False, "error": "user_id и city обязательны"}
        context = await context_repo.get(user_id) or {}
        context["city"] = city
        await context_repo.save(user_id, context)
        await log_event(user_id, "set_city", {"city": city})
        return {"success": True, "message": f"Город {city} сохранён"}
    except Exception as e:
        logger.error(f"Error setting city: {e}")
        return {"success": False, "error": str(e)}


# ---------- ИДЕИ НА ВЫХОДНЫЕ ----------
@app.get("/api/ideas/{user_id}")
@limiter.limit("10/minute")
async def get_weekend_ideas(request: Request, user_id: int):
    try:
        cache_key = f"weekend_ideas:{user_id}"
        cached = await cache.get(cache_key) if cache else None
        if cached:
            return {"success": True, "ideas": cached}

        profile = await user_repo.get_profile(user_id) or {}
        context = await context_repo.get(user_id) or {}

        scores = {}
        for k in ['СБ', 'ТФ', 'УБ', 'ЧВ']:
            levels = profile.get('behavioral_levels', {}).get(k, [])
            scores[k] = sum(levels) / len(levels) if levels else 3

        ideas = await weekend_planner.get_weekend_ideas(
            user_id=user_id,
            user_name=context.get('name', 'друг'),
            scores=scores,
            profile_data=profile,
            context=context
        )

        if cache:
            await cache.set(cache_key, ideas, ttl=3600)

        return {"success": True, "ideas": ideas}
    except Exception as e:
        logger.error(f"Error getting weekend ideas: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------- УТРЕННИЕ СООБЩЕНИЯ ----------
@app.get("/api/morning-message/{user_id}")
@limiter.limit("5/minute")
async def get_morning_message(request: Request, user_id: int, day: int = 1):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        context = await context_repo.get(user_id) or {}

        scores = {}
        for k in ['СБ', 'ТФ', 'УБ', 'ЧВ']:
            levels = profile.get('behavioral_levels', {}).get(k, [])
            scores[k] = sum(levels) / len(levels) if levels else 3

        message = await morning_manager.generate_morning_message(
            user_id=user_id,
            user_name=context.get('name', 'друг'),
            scores=scores,
            profile_data=profile,
            context=context,
            day=day
        )

        async with db.get_connection() as conn:
            await conn.execute("""
                INSERT INTO fredi_morning_messages (user_id, message_text, message_type, day_number)
                VALUES ($1, $2, $3, $4)
            """, user_id, message, "morning", day)

        return {"success": True, "message": message}
    except Exception as e:
        logger.error(f"Error generating morning message: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/morning-message/schedule")
@limiter.limit("5/minute")
async def schedule_morning_messages(request: Request):
    try:
        data = await request.json()
        user_id = data.get("user_id")
        if not user_id:
            return {"success": False, "error": "user_id required"}

        profile = await user_repo.get_profile(user_id) or {}
        context = await context_repo.get(user_id) or {}

        scores = {}
        for k in ['СБ', 'ТФ', 'УБ', 'ЧВ']:
            levels = profile.get('behavioral_levels', {}).get(k, [])
            scores[k] = sum(levels) / len(levels) if levels else 3

        messages = []
        for day in range(1, 4):
            message = await morning_manager.generate_morning_message(
                user_id=user_id, user_name=context.get('name', 'друг'),
                scores=scores, profile_data=profile, context=context, day=day
            )
            messages.append({"day": day, "message": message})
            async with db.get_connection() as conn:
                await conn.execute(
                    "INSERT INTO fredi_morning_messages (user_id, message_text, message_type, day_number) VALUES ($1, $2, $3, $4)",
                    user_id, message, "morning", day
                )

        await log_event(user_id, "schedule_morning_messages", {"days": 3})
        return {"success": True, "messages": messages}
    except Exception as e:
        logger.error(f"Error scheduling morning messages: {e}")
        return {"success": False, "error": str(e)}


# ---------- ЦЕЛИ ----------
@app.get("/api/goals/{user_id}")
@limiter.limit("20/minute")
async def get_goals(request: Request, user_id: int, mode: str = "coach"):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        goals = await ai_service.generate_goals(user_id, profile, mode)
        return {"success": True, "goals": goals}
    except Exception as e:
        logger.error(f"Error getting goals: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------- ВОПРОСЫ ----------
@app.get("/api/smart-questions/{user_id}")
@limiter.limit("20/minute")
async def get_smart_questions(request: Request, user_id: int):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        questions = await ai_service.generate_questions(user_id, profile)
        return {"success": True, "questions": questions}
    except Exception as e:
        logger.error(f"Error getting questions: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------- МЫСЛИ ПСИХОЛОГА ----------
@app.get("/api/psychologist-thought/{user_id}")
@limiter.limit("20/minute")
async def get_psychologist_thought(request: Request, user_id: int):
    try:
        thought = await user_repo.get_psychologist_thought(user_id)
        # Заглушку, уже лежащую в базе с прошлых сбоев, считаем за «нет
        # мысли» и собираем заново: сохранять её мы перестали, но у тех,
        # кто прошёл тест до этого, она осталась записанной.
        if not thought or is_thought_fallback(thought):
            profile = await user_repo.get_profile(user_id) or {}
            if profile:
                thought = await ai_service.generate_psychologist_thought(user_id, profile)
                await user_repo.save_psychologist_thought(user_id, thought)
        if thought:
            context = await context_repo.get(user_id) or {}
            user_name = context.get('name', 'друг')
            thought = format_psychologist_text(thought, user_name)
        return {"success": True, "thought": thought}
    except Exception as e:
        logger.error(f"Error getting psychologist thought: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------- ПСИХОМЕТРИЧЕСКИЕ ДВОЙНИКИ ----------
@app.get("/api/psychometric/find-doubles")
@limiter.limit("10/minute")
async def find_psychometric_doubles(request: Request, user_id: str, limit: int = 10):
    try:
        try:
            user_id_for_db = int(user_id)
        except (ValueError, TypeError):
            user_id_for_db = user_id

        profile = await user_repo.get_profile(user_id_for_db) or {}
        profile_data = profile.get('profile_data', {})
        behavioral_levels = profile.get('behavioral_levels', {})

        # Среднее, как на экране, а не последний ответ: «двойников» искали
        # по уровню последнего ответа, и совпадения выходили не с теми.
        vectors = _vector_levels(profile)

        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT DISTINCT u.user_id, u.profile, u.username, u.first_name
                FROM fredi_users u
                WHERE u.user_id::text != $1
                AND u.profile IS NOT NULL
                AND u.profile != '{}'
                LIMIT $2
            """, str(user_id_for_db), limit * 3)

        doubles = []
        for row in rows:
            other_profile = row['profile'] if isinstance(row['profile'], dict) else json.loads(row['profile'])
            # Тем же способом, что и свои векторы: иначе сравнивалось бы
            # моё среднее с чужим последним ответом, и «двойник» выходил
            # случайным человеком.
            other_vectors = _vector_levels(other_profile)

            total_diff = sum(abs(vectors.get(k, 4) - other_vectors.get(k, 4)) for k in ['СБ', 'ТФ', 'УБ', 'ЧВ'])
            similarity = max(0, min(100, int((1 - total_diff / 24) * 100)))

            other_context = await context_repo.get(row['user_id']) or {}

            # Имя для карточки в результатах. Кандидата без своего имени
            # в чате выводить как «User_12345» уродливо. Каскад:
            #   c.name (как сам представился в чате) →
            #   u.first_name (имя из Telegram) →
            #   '@' + u.username (telegram-юзернейм, публичен) →
            #   None (фронт сам подставит «Пользователь»).
            #   email специально не используем — приватные данные.
            display_name = (
                ((other_context.get('name') or '').strip()) or
                ((row['first_name'] or '').strip()) or
                (('@' + row['username']) if (row['username'] or '').strip() else None)
            )

            doubles.append({
                "user_id": row['user_id'],
                "name": display_name or f"User_{row['user_id']}",
                "age": other_context.get('age'),
                "city": other_context.get('city'),
                # Пол и вектора нужны фронту для фильтра «противоположный пол»
                # в lover/spouse и для пересчёта совместимости под цель.
                # Без них doubles.js не мог отличить М от Ж и показывал
                # «мужикам мужиков».
                "gender": other_context.get('gender'),
                "vectors": other_vectors,
                "profile_code": other_profile.get('display_name', ''),
                "profile_type": other_profile.get('perception_type', ''),
                "similarity": similarity,
            })

        doubles.sort(key=lambda x: x['similarity'], reverse=True)
        exact_doubles = [d for d in doubles if d['similarity'] >= 80]
        nearby_profiles = [d for d in doubles if 50 <= d['similarity'] < 80]

        return {
            "success": True,
            "doubles": exact_doubles[:limit],
            "nearby": nearby_profiles[:limit],
            "total_found": len(doubles),
            "your_profile": {
                "profile_code": profile_data.get('display_name'),
                "vectors": vectors,
                "profile_type": profile.get('perception_type')
            }
        }
    except Exception as e:
        logger.error(f"Error finding doubles for user {user_id}: {e}")
        return {"success": False, "error": str(e), "doubles": []}


# ---------- СТАТИСТИКА ----------
@app.get("/api/stats/{user_id}")
@limiter.limit("10/minute")
async def get_user_stats(request: Request, user_id: int):
    try:
        async with db.get_connection() as conn:
            messages_count = await conn.fetchval("SELECT COUNT(*) FROM fredi_messages WHERE user_id = $1", user_id)
            sessions = await conn.fetchval("SELECT COUNT(DISTINCT DATE_TRUNC('hour', created_at)) FROM fredi_messages WHERE user_id = $1", user_id)
            weekly_activity = await conn.fetch("""
                SELECT DATE(created_at) as date, COUNT(*) as count
                FROM fredi_messages WHERE user_id = $1 AND created_at > NOW() - INTERVAL '7 days'
                GROUP BY DATE(created_at) ORDER BY date
            """, user_id)
            test_results = await conn.fetch("""
                SELECT test_type, profile_code, created_at FROM fredi_test_results
                WHERE user_id = $1 ORDER BY created_at DESC LIMIT 5
            """, user_id)
            morning_messages_count = await conn.fetchval("SELECT COUNT(*) FROM fredi_morning_messages WHERE user_id = $1", user_id)

        return {
            "success": True,
            "stats": {
                "total_messages": messages_count,
                "total_sessions": sessions,
                "weekly_activity": [dict(row) for row in weekly_activity],
                "test_results": [dict(row) for row in test_results],
                "morning_messages": morning_messages_count
            }
        }
    except Exception as e:
        logger.error(f"Error getting stats: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------- КОНФАЙНТМЕНТ ----------
@app.get("/api/confinement/model/{user_id}")
async def get_confinement_model(user_id: int):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        model_data = profile.get('confinement_model')
        if not model_data:
            scores = {}
            behavioral_levels = profile.get('behavioral_levels', {})
            for vector in ['СБ', 'ТФ', 'УБ', 'ЧВ']:
                levels = behavioral_levels.get(vector, [])
                scores[vector] = sum(levels) / len(levels) if levels else 3.0
            model = ConfinementModel(user_id)
            model.build_from_profile(scores, profile.get('history', []))
            model_data = model.to_dict()
        return {
            "success": True,
            "elements": model_data.get('elements', {}),
            "links": model_data.get('links', []),
            "loops": model_data.get('loops', []),
            "key_confinement": model_data.get('key_confinement'),
            "is_closed": model_data.get('is_closed', False),
            "closure_score": model_data.get('closure_score', 0)
        }
    except Exception as e:
        logger.error(f"Error in confinement model: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/confinement/model/{user_id}/loops")
async def get_confinement_loops(user_id: int):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        model_data = profile.get('confinement_model')
        if not model_data:
            scores = {}
            behavioral_levels = profile.get('behavioral_levels', {})
            for vector in ['СБ', 'ТФ', 'УБ', 'ЧВ']:
                levels = behavioral_levels.get(vector, [])
                scores[vector] = sum(levels) / len(levels) if levels else 3.0
            model = ConfinementModel(user_id)
            model.build_from_profile(scores, profile.get('history', []))
            model_data = model.to_dict()
        model = ConfinementModel.from_dict(model_data)
        analyzer = LoopAnalyzer(model)
        loops = analyzer.analyze()
        return {
            "success": True,
            "loops": loops,
            "statistics": analyzer.get_statistics() if hasattr(analyzer, 'get_statistics') else {}
        }
    except Exception as e:
        logger.error(f"Error in confinement loops: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/confinement/model/{user_id}/key-confinement")
async def get_key_confinement(user_id: int):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        model_data = profile.get('confinement_model')
        if not model_data:
            scores = {}
            behavioral_levels = profile.get('behavioral_levels', {})
            for vector in ['СБ', 'ТФ', 'УБ', 'ЧВ']:
                levels = behavioral_levels.get(vector, [])
                scores[vector] = sum(levels) / len(levels) if levels else 3.0
            model = ConfinementModel(user_id)
            model.build_from_profile(scores, profile.get('history', []))
            model_data = model.to_dict()
        model = ConfinementModel.from_dict(model_data)
        analyzer = LoopAnalyzer(model)
        loops = analyzer.analyze()
        detector = KeyConfinementDetector(model, loops)
        key_confinement = detector.detect()
        return {
            "success": True,
            "key_confinement": key_confinement,
            "break_points": detector.get_break_points() if hasattr(detector, 'get_break_points') else []
        }
    except Exception as e:
        logger.error(f"Error in key confinement: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/confinement/statistics/{user_id}")
async def get_confinement_statistics(user_id: int):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        model_data = profile.get('confinement_model')
        if not model_data:
            return {"statistics": {"total_elements": 0, "active_elements": 0, "total_loops": 0, "is_system_closed": False, "closure_score": 0}}
        model = ConfinementModel.from_dict(model_data)
        analyzer = LoopAnalyzer(model)
        stats = analyzer.get_statistics() if hasattr(analyzer, 'get_statistics') else {}
        return {"statistics": stats}
    except Exception as e:
        logger.error(f"Error in confinement statistics: {e}")
        return {"statistics": {}}


@app.get("/api/intervention/{element_id}")
async def get_intervention(element_id: int, user_id: int):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        model_data = profile.get('confinement_model')
        if not model_data:
            return {"success": False, "error": "Модель не построена"}
        model = ConfinementModel.from_dict(model_data)
        element = model.elements.get(element_id)
        if not element:
            return {"success": False, "error": f"Элемент {element_id} не найден"}
        intervention = intervention_lib.get_daily_practice(element_id) if intervention_lib else {
            'title': 'Осознанность', 'practice': 'Побудь в тишине 2 минуты', 'duration': '2 минуты'
        }
        return {
            "success": True,
            "element": {
                "id": element.id, "name": element.name, "description": element.description,
                "type": element.element_type, "vector": element.vector,
                "level": element.level, "strength": element.strength
            },
            "intervention": intervention,
            "random_quote": intervention_lib.get_random_quote() if intervention_lib else "Изменения начинаются с осознания"
        }
    except Exception as e:
        logger.error(f"Error in intervention: {e}")
        return {"success": False, "error": str(e)}


# ---------- ПРАКТИКИ ----------
@app.get("/api/practice/morning")
async def get_morning_practice():
    return {"practice": "🌅 УТРЕННЯЯ ПРАКТИКА\n\nПроснувшись, не вставайте сразу:\n\n1. Сделайте 3 глубоких вдоха\n2. Потянитесь всем телом\n3. Улыбнитесь себе в зеркало\n4. Скажите: «Сегодня будет хороший день»\n\n⏱ Время: 3-5 минут"}

@app.get("/api/practice/evening")
async def get_evening_practice():
    return {"practice": "🌙 ВЕЧЕРНЯЯ ПРАКТИКА\n\nЗа 15 минут до сна:\n\n1. Вспомните 3 хороших события сегодня\n2. Поблагодарите себя за что-то\n3. Сделайте 5 медленных вдохов\n4. Скажите: «Я справляюсь. Я благодарен за этот день»\n\n⏱ Время: 5-10 минут"}

@app.get("/api/practice/random-exercise")
async def get_random_exercise():
    exercises = [
        "🧘 Дыхание\n\nСделайте паузу. Обратите внимание на своё дыхание. Вдох... выдох... Повторите 5 раз.",
        "👀 Наблюдение\n\nПосмотрите вокруг. Найдите 3 предмета, которые вызывают приятные чувства.",
        "📝 Дневник\n\nНапишите одно дело, которое вы сделали хорошо сегодня.",
        "🚶 Прогулка\n\nВыйдите на 10 минут. Замечайте, что видите, слышите, чувствуете.",
        "💭 Мысли\n\nЗапишите все мысли, которые крутятся в голове. Не оценивайте, просто выпишите."
    ]
    return {"exercise": random.choice(exercises)}

@app.get("/api/practice/random-quote")
async def get_random_quote():
    quotes = [
        "«Не в силе, а в правде. Не в деньгах, а в душевном покое.»",
        "«То, что мы думаем, определяет то, что мы делаем. То, что мы делаем, определяет то, кем мы становимся.»",
        "«Маленькие шаги каждый день ведут к большим изменениям.»",
        "«Проблему нельзя решить на том же уровне, на котором она возникла.» — Альберт Эйнштейн",
        "«Изменения начинаются там, где заканчивается зона комфорта.»"
    ]
    return {"quote": random.choice(quotes)}


# ---------- ГИПНОЗ ----------
@app.get("/api/hypno/process")
async def hypno_process(user_id: int, text: str, mode: str = "psychologist"):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        context = {'mode': mode, 'profile': profile, 'confinement_model': profile.get('confinement_model')}
        if hypno:
            response = hypno.process(user_id, text, context)
        else:
            response = "Сделайте глубокий вдох... Представьте, что с каждым выдохом вы отпускаете напряжение... Вы в безопасности... Дышите..."
        return {"response": response}
    except Exception as e:
        logger.error(f"Error in hypno process: {e}")
        return {"response": "Дышите спокойно. Всё хорошо. Я здесь."}


@app.post("/api/hypno/support")
async def hypno_support(request: Request):
    try:
        data = await request.json()
        support_texts = [
            "Я здесь. Ты справляешься. Дыши спокойно.",
            "Ты в безопасности. Всё идёт своим чередом.",
            "Позволь себе просто быть. Без оценок. Без долженствований.",
            "Ты делаешь достаточно. Ты уже справляешься."
        ]
        return {"response": random.choice(support_texts)}
    except Exception as e:
        logger.error(f"Error in hypno support: {e}")
        return {"response": "Я рядом. Дыши."}


# ---------- СКАЗКИ ----------
@app.get("/api/tale")
async def get_tale(issue: str = None):
    try:
        if issue and tales:
            tale = tales.get_tale_for_issue(issue)
        else:
            tale = tales.get_random_tale()
        return {
            "success": True,
            "tale": tale.get('text', 'Сказка скоро появится...'),
            "title": tale.get('title', 'Сказка'),
            "available_tales": tales.get_all_tale_ids() if tales else ['growth']
        }
    except Exception as e:
        logger.error(f"Error in get tale: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/tale/{tale_id}")
async def get_tale_by_id(tale_id: str):
    try:
        if not tales:
            return {"success": False, "error": "Сказки недоступны"}
        tale = tales.get_tale_by_id(tale_id)
        if not tale:
            return {"success": False, "error": "Сказка не найдена"}
        return {"success": True, "tale": tale.get('text', ''), "title": tale.get('title', '')}
    except Exception as e:
        logger.error(f"Error in get tale by id: {e}")
        return {"success": False, "error": str(e)}


# ---------- ЯКОРЯ ----------
@app.get("/api/anchor/user/{user_id}")
async def get_user_anchors(user_id: int):
    try:
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT metadata->>'name' as name,
                       thought_text as phrase,
                       metadata->>'state' as state
                FROM fredi_psychologist_thoughts
                WHERE user_id = $1 AND thought_type = 'anchor'
                ORDER BY created_at DESC LIMIT 20
            """, user_id)
        anchors = [{"name": r['name'] or "Неизвестный", "phrase": r['phrase'], "state": r['state'] or "calm"} for r in rows]
        if not anchors:
            anchors = [
                {"name": "Спокойствие", "phrase": "Я спокоен. Я дышу ровно. Всё хорошо.", "state": "calm"},
                {"name": "Уверенность", "phrase": "Я знаю, что делаю. У меня всё получится.", "state": "confidence"},
                {"name": "Действие", "phrase": "Пора действовать. Я готов.", "state": "action"}
            ]
        return {"success": True, "anchors": anchors}
    except Exception as e:
        logger.error(f"Error in get user anchors: {e}")
        return {"success": False, "error": str(e), "anchors": []}


@app.post("/api/anchor/set")
async def set_anchor(request: Request):
    try:
        data = await request.json()
        user_id = data.get("user_id")
        anchor_name = data.get("anchor_name")
        state = data.get("state")
        phrase = data.get("phrase")
        if not all([user_id, anchor_name, state, phrase]):
            return {"success": False, "error": "Missing fields"}
        async with db.get_connection() as conn:
            await conn.execute("""
                INSERT INTO fredi_psychologist_thoughts (user_id, thought_type, thought_text, metadata)
                VALUES ($1, 'anchor', $2, $3)
            """, user_id, phrase, json.dumps({"name": anchor_name, "state": state}))
        await log_event(user_id, "set_anchor", {"name": anchor_name, "state": state})
        return {"success": True}
    except Exception as e:
        logger.error(f"Error in set anchor: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/anchor/fire")
async def fire_anchor(request: Request):
    try:
        data = await request.json()
        user_id = data.get("user_id")
        anchor_name = data.get("anchor_name")
        if not user_id or not anchor_name:
            return {"success": False, "error": "user_id and anchor_name required"}
        phrase = None
        if hasattr(tales, 'fire_anchor'):
            phrase = tales.fire_anchor(user_id, anchor_name)
        if not phrase:
            phrases = {
                "calm": "Я спокоен. Я дышу ровно. Всё хорошо.",
                "confidence": "Я знаю, что делаю. У меня всё получится.",
                "action": "Пора действовать. Я готов.",
                "trust": "Я доверяю себе и миру.",
                "insight": "Понимание приходит. Я вижу яснее."
            }
            phrase = phrases.get(anchor_name, "Я здесь и сейчас. Я в безопасности.")
        await log_event(user_id, "fire_anchor", {"name": anchor_name})
        return {"success": True, "phrase": phrase}
    except Exception as e:
        logger.error(f"Error in fire anchor: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/anchor/{state}")
async def get_anchor_state(state: str):
    try:
        phrases = {
            "calm": "Я спокоен. Я дышу ровно. Всё хорошо.",
            "confidence": "Я знаю, что делаю. У меня всё получится.",
            "here": "Я здесь и сейчас. Я в безопасности.",
            "action": "Пора действовать. Я готов.",
            "trust": "Я доверяю себе и миру.",
            "insight": "Понимание приходит. Я вижу яснее."
        }
        phrase = phrases.get(state, "Я здесь. Я спокоен. Я в безопасности.")
        return {"success": True, "phrase": phrase}
    except Exception as e:
        logger.error(f"Error in get anchor: {e}")
        return {"success": False, "error": str(e)}


# ---------- ЯКОРЯ v2 (fredi_anchors) ----------

@app.get("/api/anchors/user/{user_id}")
@limiter.limit("30/minute")
async def get_user_anchors_v2(request: Request, user_id: int):
    """Получить якоря пользователя из fredi_anchors"""
    try:
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT id, name, state, source, source_detail, modality,
                       trigger_text, phrase, icon, state_icon, state_name, uses, created_at,
                       instruction_steps, recommended_stimuli, program_json, type
                FROM fredi_anchors
                WHERE user_id = $1
                ORDER BY created_at DESC LIMIT 50
            """, user_id)

        def _jsonb(v):
            if v is None:
                return None
            if isinstance(v, (dict, list)):
                return v
            if isinstance(v, str):
                try:
                    return json.loads(v)
                except Exception:
                    return v
            return v

        anchors = []
        for r in rows:
            anchors.append({
                "id": r["id"],
                "name": r["name"],
                "state": r["state"],
                "source": r["source"],
                "source_detail": r["source_detail"],
                "modality": r["modality"],
                "trigger": r["trigger_text"],
                "phrase": r["phrase"],
                "icon": r["icon"] or "⚓",
                "state_icon": r["state_icon"],
                "state_name": r["state_name"],
                "uses": r["uses"] or 0,
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                "instruction_steps": _jsonb(r["instruction_steps"]),
                "recommended_stimuli": _jsonb(r["recommended_stimuli"]),
                "program_json": _jsonb(r["program_json"]),
                "type": r["type"] or "anchor"
            })

        return {"success": True, "anchors": anchors}
    except Exception as e:
        logger.error(f"Error in get_user_anchors_v2: {e}")
        return {"success": True, "anchors": []}


@app.post("/api/anchors/save")
@limiter.limit("20/minute")
async def save_anchor_v2(request: Request):
    """Сохранить новый якорь"""
    try:
        data = await request.json()
        user_id = data.get("user_id")
        name = data.get("name", "").strip()
        if not user_id or not name:
            return {"success": False, "error": "user_id and name required"}

        async with db.get_connection() as conn:
            row = await conn.fetchrow("""
                INSERT INTO fredi_anchors (user_id, name, state, source, source_detail,
                    modality, trigger_text, phrase, icon, state_icon, state_name,
                    type, instruction_steps, program_json, recommended_stimuli)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
                RETURNING id
            """,
                user_id,
                name,
                data.get("state", "calm"),
                data.get("source", "own"),
                data.get("source_detail"),
                data.get("modality", "auditory"),
                data.get("trigger", data.get("trigger_text")),
                data.get("phrase"),
                data.get("icon", "⚓"),
                data.get("state_icon"),
                data.get("state_name"),
                data.get("type", "anchor"),
                data.get("instruction_steps"),
                data.get("program_json"),
                data.get("recommended_stimuli")
            )

        await log_event(user_id, "anchor_saved", {"name": name})
        return {"success": True, "id": row["id"]}
    except Exception as e:
        logger.error(f"Error in save_anchor_v2: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/anchors/delete")
@limiter.limit("20/minute")
async def delete_anchor_v2(request: Request):
    """Удалить якорь"""
    try:
        data = await request.json()
        user_id = data.get("user_id")
        anchor_id = data.get("anchor_id")
        if not user_id or not anchor_id:
            return {"success": False, "error": "user_id and anchor_id required"}

        async with db.get_connection() as conn:
            await conn.execute("""
                DELETE FROM fredi_anchors WHERE id = $1 AND user_id = $2
            """, int(anchor_id), user_id)

        return {"success": True}
    except Exception as e:
        logger.error(f"Error in delete_anchor_v2: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/anchors/fire")
@limiter.limit("30/minute")
async def fire_anchor_v2(request: Request):
    """Активировать якорь — увеличить счётчик и вернуть фразу"""
    try:
        data = await request.json()
        user_id = data.get("user_id")
        anchor_id = data.get("anchor_id")
        anchor_name = data.get("anchor_name", "")

        if not user_id:
            return {"success": False, "error": "user_id required"}

        phrase = None

        if anchor_id:
            async with db.get_connection() as conn:
                row = await conn.fetchrow("""
                    UPDATE fredi_anchors SET uses = uses + 1
                    WHERE id = $1 AND user_id = $2
                    RETURNING phrase, name
                """, int(anchor_id), user_id)
            if row:
                phrase = row["phrase"]
                anchor_name = row["name"]

        if not phrase:
            defaults = {
                "calm": "Я спокоен. Я дышу ровно. Всё хорошо.",
                "confidence": "Я знаю, что делаю. У меня всё получится.",
                "action": "Пора действовать. Я готов.",
                "focus": "Мой ум ясен. Я сосредоточен.",
                "energy": "Энергия наполняет меня. Я готов действовать.",
                "love": "Я открыт любви. Я принимаю себя.",
                "gratitude": "Я благодарен за этот момент.",
                "safety": "Я в безопасности. Всё под контролем.",
                "joy": "Радость наполняет меня. Жизнь прекрасна.",
                "grounding": "Я здесь. Моё тело — моя опора."
            }
            phrase = defaults.get(anchor_name, f"Якорь «{anchor_name}» активирован.")

        await log_event(user_id, "anchor_fired", {"name": anchor_name})
        return {"success": True, "phrase": phrase}
    except Exception as e:
        logger.error(f"Error in fire_anchor_v2: {e}")
        return {"success": False, "error": str(e)}


# ---------- ЧАТЫ И СООБЩЕНИЯ ----------

@app.post("/api/chats/create")
@limiter.limit("20/minute")
async def create_chat(request: Request):
    """Create or get existing chat between two users."""
    try:
        data = await request.json()
        user_id_1 = int(data.get("user_id_1"))
        user_id_2 = int(data.get("user_id_2"))
        if not user_id_1 or not user_id_2 or user_id_1 == user_id_2:
            return {"success": False, "error": "Two different user_ids required"}

        # Normalize order so (A,B) and (B,A) map to the same chat
        low, high = min(user_id_1, user_id_2), max(user_id_1, user_id_2)

        async with db.get_connection() as conn:
            # Try to find existing
            row = await conn.fetchrow(
                "SELECT id FROM fredi_chats WHERE user_id_1 = $1 AND user_id_2 = $2",
                low, high
            )
            if row:
                return {"success": True, "chat_id": row["id"], "created": False}

            # Create new
            row = await conn.fetchrow("""
                INSERT INTO fredi_chats (user_id_1, user_id_2, created_at)
                VALUES ($1, $2, NOW())
                ON CONFLICT (user_id_1, user_id_2) DO UPDATE SET user_id_1 = EXCLUDED.user_id_1
                RETURNING id
            """, low, high)
            return {"success": True, "chat_id": row["id"], "created": True}
    except Exception as e:
        logger.error(f"Error creating chat: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/chats")
@limiter.limit("30/minute")
async def get_chats(request: Request, user_id: int):
    """Get all chats for a user."""
    try:
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT ch.id, ch.user_id_1, ch.user_id_2,
                       ch.last_message_text, ch.last_message_at, ch.created_at,
                       c1.name as name_1, c1.age as age_1, c1.gender as gender_1, c1.privacy as priv_1,
                       c2.name as name_2, c2.age as age_2, c2.gender as gender_2, c2.privacy as priv_2,
                       u1.profile_photo as photo_1, u2.profile_photo as photo_2,
                       (SELECT COUNT(*) FROM fredi_chat_messages m
                        WHERE m.chat_id = ch.id AND m.sender_id != $1 AND m.is_read = FALSE) as unread
                FROM fredi_chats ch
                LEFT JOIN fredi_user_contexts c1 ON c1.user_id = ch.user_id_1
                LEFT JOIN fredi_user_contexts c2 ON c2.user_id = ch.user_id_2
                LEFT JOIN fredi_users u1          ON u1.user_id = ch.user_id_1
                LEFT JOIN fredi_users u2          ON u2.user_id = ch.user_id_2
                WHERE ch.user_id_1 = $1 OR ch.user_id_2 = $1
                ORDER BY COALESCE(ch.last_message_at, ch.created_at) DESC
                LIMIT 50
            """, user_id)

        chats = []
        for r in rows:
            # Determine partner
            is_user1 = (r["user_id_1"] == user_id)
            partner_id = r["user_id_2"] if is_user1 else r["user_id_1"]
            partner_name = (r["name_2"] if is_user1 else r["name_1"]) or "Пользователь"
            partner_age = r["age_2"] if is_user1 else r["age_1"]
            partner_gender = r["gender_2"] if is_user1 else r["gender_1"]
            partner_photo_raw = r["photo_2"] if is_user1 else r["photo_1"]
            partner_priv = _norm_privacy((r["priv_2"] if is_user1 else r["priv_1"]) or None)
            # Фото доступно в чате для privacy == public или chat
            partner_photo = partner_photo_raw if partner_priv.get("photo") in ("public", "chat") else None

            chats.append({
                "id": r["id"],
                "partnerId": partner_id,
                "partnerName": partner_name,
                "partnerAge": partner_age,
                "partnerGender": partner_gender,
                "partnerPhoto": partner_photo,
                "lastMessage": {"text": r["last_message_text"] or ""} if r["last_message_text"] else None,
                "lastMessageAt": r["last_message_at"].isoformat() if r["last_message_at"] else None,
                "unreadCount": r["unread"] or 0,
                "createdAt": r["created_at"].isoformat()
            })

        return {"success": True, "chats": chats}
    except Exception as e:
        logger.error(f"Error getting chats: {e}")
        return {"success": True, "chats": []}


@app.get("/api/chats/{chat_id}/messages")
@limiter.limit("30/minute")
async def get_chat_messages(request: Request, chat_id: int, user_id: int, limit: int = 50, offset: int = 0):
    """Get messages in a chat."""
    try:
        async with db.get_connection() as conn:
            # Verify user is participant
            chat = await conn.fetchrow(
                "SELECT id FROM fredi_chats WHERE id = $1 AND (user_id_1 = $2 OR user_id_2 = $2)",
                chat_id, user_id
            )
            if not chat:
                return {"success": False, "error": "Chat not found"}

            rows = await conn.fetch("""
                SELECT id, sender_id as "fromUserId", text, metadata,
                       is_read as "isRead", created_at as "createdAt"
                FROM fredi_chat_messages
                WHERE chat_id = $1
                ORDER BY created_at DESC
                LIMIT $2 OFFSET $3
            """, chat_id, limit, offset)

            # Mark messages as read
            await conn.execute("""
                UPDATE fredi_chat_messages SET is_read = TRUE
                WHERE chat_id = $1 AND sender_id != $2 AND is_read = FALSE
            """, chat_id, user_id)

        messages = []
        for r in rows:
            meta = r["metadata"]
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except Exception:
                    meta = {}
            messages.append({
                "id": r["id"],
                "fromUserId": r["fromUserId"],
                "text": r["text"],
                "metadata": meta or {},
                "isRead": r["isRead"],
                "createdAt": r["createdAt"].isoformat(),
                "type": "text"
            })

        return {"success": True, "messages": list(reversed(messages))}
    except Exception as e:
        logger.error(f"Error getting messages: {e}")
        return {"success": True, "messages": []}


@app.post("/api/chats/{chat_id}/messages")
@limiter.limit("30/minute")
async def send_message(request: Request, chat_id: int, user_id: Optional[int] = None):
    """Send a message in a chat."""
    try:
        data = await request.json()
        sender_raw = data.get("user_id") if isinstance(data, dict) else None
        if sender_raw is None:
            sender_raw = user_id
        if sender_raw is None:
            return {"success": False, "error": "user_id required"}
        try:
            sender_id = int(sender_raw)
        except (TypeError, ValueError):
            return {"success": False, "error": "invalid user_id"}

        text = (data.get("text") or "").strip()
        if not text:
            return {"success": False, "error": "Message text required"}

        async with db.get_connection() as conn:
            # Verify user is participant
            chat = await conn.fetchrow(
                "SELECT id FROM fredi_chats WHERE id = $1 AND (user_id_1 = $2 OR user_id_2 = $2)",
                chat_id, sender_id
            )
            if not chat:
                return {"success": False, "error": "Chat not found"}

            row = await conn.fetchrow("""
                INSERT INTO fredi_chat_messages (chat_id, sender_id, text, created_at)
                VALUES ($1, $2, $3, NOW())
                RETURNING id, created_at
            """, chat_id, sender_id, text[:2000])

            # Update chat last message
            await conn.execute("""
                UPDATE fredi_chats SET last_message_text = $2, last_message_at = NOW()
                WHERE id = $1
            """, chat_id, text[:100])

        return {
            "success": True,
            "message": {
                "id": row["id"],
                "fromUserId": sender_id,
                "text": text,
                "isRead": False,
                "createdAt": row["created_at"].isoformat(),
                "type": "text"
            }
        }
    except Exception as e:
        logger.error(f"Error sending message: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/chats/{chat_id}/read")
@limiter.limit("30/minute")
async def mark_chat_read(request: Request, chat_id: int, user_id: Optional[int] = None):
    """Mark all messages in a chat as read."""
    try:
        try:
            data = await request.json()
        except Exception:
            data = {}
        uid_raw = (data.get("user_id") if isinstance(data, dict) else None) or user_id
        if uid_raw is None:
            return {"success": False, "error": "user_id required"}
        try:
            uid = int(uid_raw)
        except (TypeError, ValueError):
            return {"success": False, "error": "invalid user_id"}
        async with db.get_connection() as conn:
            await conn.execute("""
                UPDATE fredi_chat_messages SET is_read = TRUE
                WHERE chat_id = $1 AND sender_id != $2 AND is_read = FALSE
            """, chat_id, uid)
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/notifications")
@limiter.limit("30/minute")
async def get_notifications(request: Request, user_id: int):
    """Список уведомлений пользователя + счётчик непрочитанных чат-сообщений."""
    try:
        async with db.get_connection() as conn:
            unread_chat = await conn.fetchval("""
                SELECT COUNT(*) FROM fredi_chat_messages m
                JOIN fredi_chats ch ON ch.id = m.chat_id
                WHERE (ch.user_id_1 = $1 OR ch.user_id_2 = $1)
                  AND m.sender_id != $1 AND m.is_read = FALSE
            """, user_id) or 0

            rows = await conn.fetch("""
                SELECT id, type, title, body, data, is_read, created_at
                FROM fredi_notifications
                WHERE user_id = $1
                ORDER BY id DESC
                LIMIT 100
            """, user_id)

        notifications = []
        for r in rows:
            raw = r["data"]
            if isinstance(raw, str):
                try:
                    data_obj = json.loads(raw)
                except Exception:
                    data_obj = {}
            else:
                data_obj = raw or {}
            notifications.append({
                "id": r["id"],
                "type": r["type"],
                "title": r["title"],
                "body": r["body"] or "",
                "data": data_obj,
                "isRead": bool(r["is_read"]),
                "createdAt": r["created_at"].isoformat() if r["created_at"] else None,
            })
        return {"success": True, "notifications": notifications, "unread_total": unread_chat}
    except Exception as e:
        logger.error(f"get_notifications error: {e}")
        return {"success": True, "notifications": [], "unread_total": 0}


@app.post("/api/notifications/read-all")
@limiter.limit("30/minute")
async def notifications_read_all(request: Request):
    try:
        data = await request.json()
        user_id = int(data.get("user_id") or 0)
        if not user_id:
            return {"success": False, "error": "user_id required"}
        async with db.get_connection() as conn:
            await conn.execute(
                "UPDATE fredi_notifications SET is_read = TRUE "
                "WHERE user_id = $1 AND is_read = FALSE",
                user_id
            )
        return {"success": True}
    except Exception as e:
        logger.error(f"notifications_read_all error: {e}")
        return {"success": False, "error": str(e)}


@app.delete("/api/notifications/{notif_id}")
@limiter.limit("60/minute")
async def delete_notification(request: Request, notif_id: int):
    try:
        uid_q = request.query_params.get("user_id")
        user_id = int(uid_q) if uid_q else 0
        async with db.get_connection() as conn:
            if user_id:
                await conn.execute(
                    "DELETE FROM fredi_notifications WHERE id = $1 AND user_id = $2",
                    notif_id, user_id
                )
            else:
                await conn.execute("DELETE FROM fredi_notifications WHERE id = $1", notif_id)
        return {"success": True}
    except Exception as e:
        logger.error(f"delete_notification error: {e}")
        return {"success": False, "error": str(e)}


async def _push_notification(user_id: int, ntype: str, title: str, body: str = "", data: Optional[Dict] = None):
    """Вставка уведомления в fredi_notifications. Никогда не бросает — аналитика/нотиф-канал не должен ломать flow."""
    try:
        payload = json.dumps(data or {}, ensure_ascii=False, default=str)
        async with db.get_connection() as conn:
            await conn.execute("""
                INSERT INTO fredi_notifications (user_id, type, title, body, data, is_read, created_at)
                VALUES ($1, $2, $3, $4, $5::jsonb, FALSE, NOW())
            """, int(user_id), ntype[:40], title[:200], (body or "")[:500], payload)
    except Exception as e:
        logger.warning(f"_push_notification({ntype}) failed: {e}")


@app.post("/api/chats/{chat_id}/contact")
@limiter.limit("10/minute")
async def request_contact(request: Request, chat_id: int):
    """Request contact info from chat partner."""
    try:
        data = await request.json()
        user_id = int(data.get("user_id", 0))
        async with db.get_connection() as conn:
            chat = await conn.fetchrow(
                "SELECT user_id_1, user_id_2 FROM fredi_chats WHERE id = $1", chat_id)
            if not chat:
                return {"success": False, "error": "Chat not found"}
            partner_id = chat["user_id_2"] if chat["user_id_1"] == user_id else chat["user_id_1"]
            await conn.execute("""
                INSERT INTO fredi_chat_messages (chat_id, sender_id, text, created_at)
                VALUES ($1, $2, $3, NOW())
            """, chat_id, user_id, '📱 Запрос контактных данных')
            await conn.execute("UPDATE fredi_chats SET last_message_text = $2, last_message_at = NOW() WHERE id = $1",
                chat_id, '📱 Запрос контакта')
        return {"success": True}
    except Exception as e:
        logger.error(f"Contact request error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/chats/{chat_id}/share-contact")
@limiter.limit("10/minute")
async def share_contact(request: Request, chat_id: int):
    """Share contact info with chat partner."""
    try:
        data = await request.json()
        user_id = int(data.get("user_id", 0))
        contact = data.get("contact", "")
        async with db.get_connection() as conn:
            await conn.execute("""
                INSERT INTO fredi_chat_messages (chat_id, sender_id, text, created_at)
                VALUES ($1, $2, $3, NOW())
            """, chat_id, user_id, f'📱 Мои контакты: {contact}' if contact else '📱 Контакт отправлен')
            await conn.execute("UPDATE fredi_chats SET last_message_text = $2, last_message_at = NOW() WHERE id = $1",
                chat_id, '📱 Контакт отправлен')
        return {"success": True}
    except Exception as e:
        logger.error(f"Share contact error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/chats/{chat_id}/block")
@limiter.limit("10/minute")
async def block_chat(request: Request, chat_id: int):
    """Block a chat."""
    return {"success": True, "message": "Чат заблокирован"}


# ---------- USERS LIST (fallback for doubles) ----------
@app.get("/api/users/list")
@limiter.limit("10/minute")
async def users_list(request: Request, limit: int = 200):
    """List users with profiles for doubles fallback."""
    try:
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT u.user_id, u.profile, u.profile_photo,
                       u.first_name, u.username,
                       c.name, c.age, c.city, c.gender, c.bio, c.privacy
                FROM fredi_users u
                LEFT JOIN fredi_user_contexts c ON c.user_id = u.user_id
                WHERE u.profile IS NOT NULL
                  AND u.profile != '{}'::jsonb
                  AND u.profile -> 'behavioral_levels' IS NOT NULL
                ORDER BY u.last_activity DESC NULLS LAST
                LIMIT $1
            """, limit)

        def last_val(arr, default=4):
            if isinstance(arr, list) and arr: return arr[-1]
            if isinstance(arr, (int, float)): return arr
            return default

        users = []
        for r in rows:
            p = r['profile'] if isinstance(r['profile'], dict) else json.loads(r['profile'])
            bl = p.get('behavioral_levels', {})
            priv = _norm_privacy(r['privacy'] if r['privacy'] else None)
            # В списке отдаём фото/био только если приватность = public
            photo = r['profile_photo'] if priv.get('photo') == 'public' else None
            bio   = r['bio'] if priv.get('bio') == 'public' else None
            # Каскад имени: c.name → u.first_name → '@' + u.username → User_<id>.
            display_name = (
                ((r['name'] or '').strip()) or
                ((r['first_name'] or '').strip()) or
                (('@' + r['username']) if (r['username'] or '').strip() else None)
                or f'User_{r["user_id"]}'
            )
            users.append({
                'user_id': r['user_id'],
                'name': display_name,
                'age': r['age'],
                'city': r['city'],
                'gender': r['gender'],
                'photo': photo,
                'bio': bio,
                'profile_code': p.get('display_name', ''),
                'profile_type': p.get('perception_type', ''),
                'vectors': {
                    'СБ': last_val(bl.get('СБ')),
                    'ТФ': last_val(bl.get('ТФ')),
                    'УБ': last_val(bl.get('УБ')),
                    'ЧВ': last_val(bl.get('ЧВ'))
                }
            })
        return {"success": True, "users": users}
    except Exception as e:
        logger.error(f"Error in users list: {e}")
        return {"success": True, "users": []}


# ---------- USER STATUS ----------
@app.get("/api/user-status")
async def user_status(user_id: Optional[str] = None):
    try:
        if not user_id:
            return {"success": False, "error": "user_id is required"}
        user_id = str(user_id).strip()
        try:
            user_id_int = int(user_id)
        except ValueError:
            user_id_int = None
            async with db.get_connection() as conn:
                exists = await conn.fetchval("SELECT 1 FROM fredi_users WHERE user_id::text = $1", user_id)
                if not exists:
                    await conn.execute(
                        "INSERT INTO fredi_users (user_id, username, created_at) VALUES ($1, $2, NOW())",
                        user_id, f"user_{user_id}"
                    )
            user_id_int = user_id

        profile = await user_repo.get_profile(user_id_int) or {}
        has_profile = bool(profile.get('profile_data') or profile.get('ai_generated_profile'))

        # Extract vectors for frontend (anchors, dreams, doubles)
        behavioral_levels = profile.get('behavioral_levels', {})
        vectors = None
        if behavioral_levels:
            def _lv(arr):
                if isinstance(arr, list) and arr: return arr[-1]
                if isinstance(arr, (int, float)): return arr
                return 4
            vectors = {
                'СБ': _lv(behavioral_levels.get('СБ')),
                'ТФ': _lv(behavioral_levels.get('ТФ')),
                'УБ': _lv(behavioral_levels.get('УБ')),
                'ЧВ': _lv(behavioral_levels.get('ЧВ'))
            }

        return {
            "success": True,
            "has_profile": has_profile,
            "test_completed": has_profile,
            "profile_code": profile.get('display_name', 'СБ-4_ТФ-4_УБ-4_ЧВ-4') if has_profile else "не определен",
            "interpretation_ready": bool(profile.get('ai_generated_profile')),
            "vectors": vectors,
            "user_id": user_id
        }
    except Exception as e:
        logger.error(f"Error in user-status for user_id={user_id}: {e}")
        return {"success": False, "error": "Internal server error"}


@app.post("/api/save-mode")
async def save_mode(request: Request):
    try:
        data = await request.json()
        user_id = data.get("user_id")
        mode = data.get("mode")
        if not user_id or not mode:
            return {"success": False, "error": "user_id and mode required"}
        # Premium-gate: не-premium юзер не может сохранить premium-роль.
        effective_mode = await _enforce_premium_mode(user_id, mode)
        context = await context_repo.get(user_id) or {}
        context["communication_mode"] = effective_mode
        await context_repo.save(user_id, context)
        await log_event(user_id, "save_mode", {
            "mode": effective_mode,
            "requested": mode,
            "downgraded": effective_mode != mode,
        })
        return {"success": True, "mode": effective_mode, "downgraded": effective_mode != mode}
    except Exception as e:
        logger.error(f"Error in save-mode: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/thought")
async def thought(request: Request, user_id: int):
    return await get_psychologist_thought(request, user_id)


@app.post("/api/psychologist-thoughts/generate")
async def generate_thought(request: Request):
    try:
        data = await request.json()
        user_id = data.get("user_id")
        if not user_id:
            return {"success": False, "error": "user_id required"}
        profile = await user_repo.get_profile(user_id) or {}
        thought = await ai_service.generate_psychologist_thought(user_id, profile)
        if thought:
            await user_repo.save_psychologist_thought(user_id, thought)
        return {"success": True, "thought": thought}
    except Exception as e:
        logger.error(f"Error in generate thought: {e}")
        return {"success": False, "error": str(e)}


# ============================================
# ИНТЕРПРЕТАЦИЯ СНОВ
# ============================================

dream_service = None

# Session store for multi-round dream clarifications.
# Основной storage — Redis (TTL=1h). При недоступности Redis падаем на in-memory.
_DREAM_SESSION_TTL_SECONDS = 3600
_DREAM_SESSION_PREFIX = "dream_session:"
_dream_sessions_mem: Dict[str, Dict[str, Any]] = {}
_dream_sessions_mem_exp: Dict[str, datetime] = {}


def _dream_session_cleanup_mem() -> None:
    now = datetime.now()
    expired = [sid for sid, exp in _dream_sessions_mem_exp.items() if exp < now]
    for sid in expired:
        _dream_sessions_mem.pop(sid, None)
        _dream_sessions_mem_exp.pop(sid, None)


async def _dream_session_get(sid: str) -> Optional[Dict[str, Any]]:
    if cache and cache.is_connected:
        data = await cache.get(f"{_DREAM_SESSION_PREFIX}{sid}")
        if data:
            return data
    _dream_session_cleanup_mem()
    return _dream_sessions_mem.get(sid)


async def _dream_session_set(sid: str, data: Dict[str, Any]) -> None:
    payload = {
        "user_id": data.get("user_id"),
        "dream_text": data.get("dream_text", ""),
        "clarifications": data.get("clarifications", []),
        "last_question": data.get("last_question", ""),
        "school": data.get("school", "jung"),
    }
    stored = False
    if cache and cache.is_connected:
        stored = await cache.set(f"{_DREAM_SESSION_PREFIX}{sid}", payload, ttl=_DREAM_SESSION_TTL_SECONDS)
    if not stored:
        _dream_sessions_mem[sid] = payload
        _dream_sessions_mem_exp[sid] = datetime.now() + timedelta(seconds=_DREAM_SESSION_TTL_SECONDS)


async def _dream_session_delete(sid: str) -> None:
    if cache and cache.is_connected:
        await cache.delete(f"{_DREAM_SESSION_PREFIX}{sid}")
    _dream_sessions_mem.pop(sid, None)
    _dream_sessions_mem_exp.pop(sid, None)


@app.post("/api/dreams/interpret")
@limiter.limit("10/minute")
async def interpret_dream(request: Request):
    """Интерпретация сна с учётом профиля пользователя"""
    try:
        data = await request.json()
        user_id = data.get("user_id")
        dream_text = data.get("dream_text", "").strip()
        school = (data.get("school") or "jung").lower().strip()

        if not user_id:
            return {"success": False, "error": "user_id required"}
        if not dream_text:
            return {"success": False, "error": "dream_text required"}

        profile = await user_repo.get_profile(user_id) or {}
        context = await context_repo.get(user_id) or {}

        profile_code = profile.get('display_name')
        perception_type = profile.get('perception_type')
        thinking_level = profile.get('thinking_level')
        vectors = profile.get('behavioral_levels', {})

        if vectors:
            vectors = {
                'СБ': vectors.get('СБ', [3])[-1] if vectors.get('СБ') else 3,
                'ТФ': vectors.get('ТФ', [3])[-1] if vectors.get('ТФ') else 3,
                'УБ': vectors.get('УБ', [3])[-1] if vectors.get('УБ') else 3,
                'ЧВ': vectors.get('ЧВ', [3])[-1] if vectors.get('ЧВ') else 3,
            }

        ai_profile = profile.get('ai_generated_profile', '')
        key_characteristic = None
        main_trap = None

        if ai_profile:
            lines = ai_profile.split('\n')
            for i, line in enumerate(lines):
                if 'КЛЮЧЕВАЯ ХАРАКТЕРИСТИКА:' in line or '🔑' in line:
                    if i + 1 < len(lines):
                        key_characteristic = lines[i + 1].strip()
                if 'ГЛАВНАЯ ЛОВУШКА:' in line or '⚠️' in line:
                    if i + 1 < len(lines):
                        main_trap = lines[i + 1].strip()

        global dream_service
        if dream_service is None:
            from services.dream_service import create_dream_service
            dream_service = create_dream_service(ai_service)

        result = await dream_service.interpret_dream(
            user_id=user_id,
            dream_text=dream_text,
            user_name=context.get('name', 'друг'),
            profile_code=profile_code,
            perception_type=perception_type,
            thinking_level=thinking_level,
            vectors=vectors,
            key_characteristic=key_characteristic,
            main_trap=main_trap,
            clarifications=[],
            school=school,
        )

        if result.get("needs_clarification"):
            sid = result.get("session_id") or f"{user_id}_{int(datetime.now().timestamp())}"
            await _dream_session_set(sid, {
                "user_id": int(user_id),
                "dream_text": dream_text,
                "clarifications": [],
                "last_question": result.get("question") or "",
                "school": school,
            })
            result["session_id"] = sid
        else:
            await user_repo.create_user_if_not_exists(user_id)
            async with db.get_connection() as conn:
                await conn.execute("""
                    INSERT INTO fredi_dreams (user_id, dream_text, interpretation, created_at)
                    VALUES ($1, $2, $3, NOW())
                """, int(user_id), dream_text[:2000], result["interpretation"])

        return {"success": True, **result}

    except Exception as e:
        logger.error(f"Error in dream interpretation: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


@app.post("/api/dreams/clarify")
@limiter.limit("10/minute")
async def clarify_dream(request: Request):
    """Уточнение сна после дополнительных вопросов (многораундовое)"""
    try:
        data = await request.json()
        user_id = data.get("user_id")
        session_id = data.get("session_id")
        answer = (data.get("answer") or "").strip()
        dream_text_req = data.get("dream_text", "") or ""

        if not user_id or not session_id:
            return {"success": False, "error": "user_id and session_id required"}
        if not answer:
            return {"success": False, "error": "answer required"}

        session = await _dream_session_get(session_id)

        if session is None:
            if not dream_text_req:
                return {"success": False, "error": "session not found and dream_text missing"}
            session = {
                "user_id": int(user_id),
                "dream_text": dream_text_req,
                "clarifications": [],
                "last_question": "",
            }
            await _dream_session_set(session_id, session)

        dream_text = session.get("dream_text") or dream_text_req
        history: List[Dict[str, str]] = list(session.get("clarifications") or [])
        history.append({
            "question": session.get("last_question") or "Расскажи подробнее.",
            "answer": answer,
        })

        profile = await user_repo.get_profile(user_id) or {}
        context = await context_repo.get(user_id) or {}

        vectors = profile.get('behavioral_levels', {})
        if vectors:
            vectors = {
                'СБ': vectors.get('СБ', [3])[-1] if vectors.get('СБ') else 3,
                'ТФ': vectors.get('ТФ', [3])[-1] if vectors.get('ТФ') else 3,
                'УБ': vectors.get('УБ', [3])[-1] if vectors.get('УБ') else 3,
                'ЧВ': vectors.get('ЧВ', [3])[-1] if vectors.get('ЧВ') else 3,
            }

        global dream_service
        if dream_service is None:
            from services.dream_service import create_dream_service
            dream_service = create_dream_service(ai_service)

        school = (data.get("school") or session.get("school") or "jung").lower().strip()
        result = await dream_service.interpret_dream(
            user_id=user_id,
            dream_text=dream_text,
            user_name=context.get('name', 'друг'),
            profile_code=profile.get('display_name'),
            perception_type=profile.get('perception_type'),
            thinking_level=profile.get('thinking_level'),
            vectors=vectors,
            clarifications=history,
            school=school,
        )

        if result.get("needs_clarification"):
            session["clarifications"] = history
            session["last_question"] = result.get("question") or ""
            await _dream_session_set(session_id, session)
            result["session_id"] = session_id
        else:
            if not result.get("interpretation"):
                user_name = context.get('name', 'друг')
                result["interpretation"] = f"""🌙 {user_name}, твой сон говорит о глубоких внутренних переживаниях.

Символика сна указывает на поиск свободы и новых впечатлений. Обрати внимание на свои чувства — они подскажут, что действительно важно для тебя сейчас.

Рекомендую в ближайшие дни записывать свои сны и наблюдать за повторяющимися образами. Это поможет лучше понять себя."""
                logger.info(f"✨ Сгенерирован fallback-ответ для сна пользователя {user_id}")

            await user_repo.create_user_if_not_exists(user_id)
            async with db.get_connection() as conn:
                await conn.execute("""
                    INSERT INTO fredi_dreams (user_id, dream_text, interpretation, created_at)
                    VALUES ($1, $2, $3, NOW())
                """, int(user_id), dream_text[:2000], result["interpretation"])

            await _dream_session_delete(session_id)

        return {"success": True, **result}

    except Exception as e:
        logger.error(f"Error in dream clarification: {e}", exc_info=True)
        return {"success": False, "error": str(e)}

@app.get("/api/dreams/history/{user_id}")
@limiter.limit("30/minute")
async def get_dreams_history(request: Request, user_id: int, limit: int = 20):
    """Получить историю снов пользователя"""
    try:
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT id, dream_text, interpretation, created_at
                FROM fredi_dreams
                WHERE user_id = $1
                ORDER BY created_at DESC
                LIMIT $2
            """, user_id, limit)

        dreams = []
        for row in rows:
            dreams.append({
                "id": row["id"],
                "text": row["dream_text"],
                "interpretation": row["interpretation"],
                "date": row["created_at"].strftime("%d.%m.%Y"),
                "datetime": row["created_at"].isoformat()
            })

        return {"success": True, "dreams": dreams}

    except Exception as e:
        logger.error(f"Error getting dreams history: {e}")
        return {"success": True, "dreams": []}


@app.post("/api/dreams/save")
@limiter.limit("20/minute")
async def save_dream(request: Request):
    """Save a dream to history (frontend local save backup)."""
    try:
        data = await request.json()
        user_id = data.get("user_id")
        dream = data.get("dream", {})
        if not user_id or not dream:
            return {"success": False, "error": "user_id and dream required"}
        async with db.get_connection() as conn:
            await conn.execute("""
                INSERT INTO fredi_dreams (user_id, dream_text, interpretation, created_at)
                VALUES ($1, $2, $3, NOW())
            """, int(user_id), (dream.get("text") or "")[:2000], dream.get("interpretation") or "")
        return {"success": True}
    except Exception as e:
        logger.error(f"Error saving dream: {e}")
        return {"success": False, "error": str(e)}


@app.delete("/api/dreams/{dream_id}")
@limiter.limit("10/minute")
async def delete_dream(request: Request, dream_id: int, user_id: int):
    """Удалить сон из истории"""
    try:
        async with db.get_connection() as conn:
            await conn.execute("""
                DELETE FROM fredi_dreams
                WHERE id = $1 AND user_id = $2
            """, dream_id, user_id)

        return {"success": True}

    except Exception as e:
        logger.error(f"Error deleting dream: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/goals/with-confinement")
async def goals_with_confinement(user_id: int, mode: str = "coach"):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        goals = await ai_service.generate_goals(user_id, profile, mode)
        for goal in goals:
            goal["is_priority"] = goal.get("difficulty") == "hard"
        return {
            "success": True,
            "goals": goals[:6],
            "profile_code": profile.get('display_name', 'СБ-4_ТФ-4_УБ-4_ЧВ-4')
        }
    except Exception as e:
        logger.error(f"Error in goals with confinement: {e}")
        return {"success": False, "error": str(e), "goals": []}


@app.get("/api/challenges")
async def get_challenges(user_id: int):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        profile_data = profile.get('profile_data', {})
        challenges = [
            {"id": 1, "name": "Ежедневное общение", "description": "Напиши сообщение в чат",
             "progress": 0, "target": 1, "reward": 10, "emoji": "💬", "type": "daily", "completed": False},
            {"id": 2, "name": "Анализ мыслей", "description": "Запиши 3 мысли в дневник",
             "progress": 0, "target": 3, "reward": 30, "emoji": "📝", "type": "daily", "completed": False}
        ]
        sb_level = profile_data.get('sb_level', 4)
        tf_level = profile_data.get('tf_level', 4)
        if sb_level < 3:
            challenges.append({"id": 4, "name": "Преодоление страхов", "description": "Сделай одно действие, которое пугает",
                              "progress": 0, "target": 1, "reward": 50, "emoji": "🛡️", "type": "personalized", "completed": False})
        if tf_level < 3:
            challenges.append({"id": 5, "name": "Финансовая осознанность", "description": "Запиши все расходы",
                              "progress": 0, "target": 1, "reward": 40, "emoji": "💰", "type": "personalized", "completed": False})
        return {"success": True, "challenges": challenges}
    except Exception as e:
        logger.error(f"Error in challenges: {e}")
        return {"success": False, "error": str(e), "challenges": []}


# ---------- ТЕСТ ----------
@app.post("/api/save-test-results")
@limiter.limit("5/minute")
async def save_test_results(request: Request):
    try:
        data = await request.json()
        user_id = data.get('user_id')
        results = data.get('results', {})
        if not user_id:
            return {"success": False, "error": "user_id required"}

        logger.info(f"📊 Saving test results for user {user_id}")

        profile_data = results.get('profile_data', {})
        perception_type = results.get('perception_type')
        thinking_level = results.get('thinking_level')
        behavioral_levels = results.get('behavioral_levels', {})
        deep_patterns = results.get('deep_patterns', {})
        profile_code = profile_data.get('displayName')

        test_result_id = await user_repo.save_test_results(
            user_id=user_id, test_type='full_test', results=results,
            profile_code=profile_code, perception_type=perception_type,
            thinking_level=thinking_level, vectors=behavioral_levels,
            behavioral_levels=behavioral_levels, confinement_model=deep_patterns
        )

        full_profile = {
            'profile_data': profile_data,
            'perception_type': perception_type,
            'thinking_level': thinking_level,
            'behavioral_levels': behavioral_levels,
            'deep_patterns': deep_patterns,
            # Ответы человека — для разбора. Без них модель видела только
            # коды («СБ 4/6, тревожный тип») и писала про людей такого
            # типа, а не про него; владелец 16.09.2026 о таком тексте:
            # «как будто не дожали — не напугали и не обрадовали».
            'all_answers': results.get('all_answers'),
            'test_result_id': test_result_id,
            'test_completed_at': datetime.now().isoformat(),
            'display_name': profile_code
        }

        await user_repo.save_profile(user_id, full_profile)

        ai_profile = None
        thought = None

        try:
            ai_profile = await ai_service.generate_ai_profile(user_id, full_profile)
            if ai_profile:
                await user_repo.update_profile_field(user_id, 'ai_generated_profile', ai_profile)
                logger.info(f"✅ AI-профиль сгенерирован для {user_id}")
        except Exception as e:
            logger.error(f"❌ Ошибка генерации AI-профиля: {e}")

        try:
            thought = await ai_service.generate_psychologist_thought(user_id, full_profile)
            if thought:
                await user_repo.save_psychologist_thought(user_id, thought, test_result_id)
                logger.info(f"✅ Мысль психолога сгенерирована для {user_id}")
        except Exception as e:
            logger.error(f"❌ Ошибка генерации мысли психолога: {e}")

        await log_event(user_id, "test_completed", {"profile_code": profile_code})

        return {
            "success": True,
            "test_result_id": test_result_id,
            "profile_code": profile_code,
            "ai_profile": ai_profile,
            "psychologist_thought": thought
        }
    except Exception as e:
        logger.error(f"Error saving test results: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/test-results/{user_id}")
@limiter.limit("30/minute")
async def get_test_results(request: Request, user_id: int):
    try:
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT id, test_type, results, profile_code, perception_type, thinking_level, created_at
                FROM fredi_test_results WHERE user_id = $1 ORDER BY created_at DESC LIMIT 5
            """, user_id)
            results = []
            for row in rows:
                results.append({
                    "id": row['id'], "test_type": row['test_type'],
                    "results": row['results'] if isinstance(row['results'], dict) else json.loads(row['results']),
                    "profile_code": row['profile_code'], "perception_type": row['perception_type'],
                    "thinking_level": row['thinking_level'],
                    "created_at": row['created_at'].isoformat() if row['created_at'] else None
                })
            return {"success": True, "results": results}
    except Exception as e:
        logger.error(f"Error getting test results: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/tts")
@limiter.limit("15/minute")
async def tts_compat(request: Request, text: str = Form(...), mode: str = Form("psychologist")):
    # Лимит против абьюза платного TTS: ручка без авторизации и не учитывается
    # счётчиком, фронт Фреди её НЕ использует (озвучка идёт через /api/voice/*).
    # 15/мин гасит массовый синтез, не ломая возможных легаси-вызовов. Если
    # подтвердится, что её никто не использует — стоит закрыть admin-токеном.
    try:
        audio_base64 = await voice_service.text_to_speech(text, mode)
        if audio_base64:
            return {"audio_url": f"data:audio/mpeg;base64,{audio_base64}", "success": True}
        else:
            return JSONResponse(status_code=500, content={"success": False, "error": "TTS failed"})
    except Exception as e:
        logger.error(f"TTS compat error: {e}")
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})


@app.get("/api/test/recommendations/{user_id}")
@limiter.limit("20/minute")
async def get_test_recommendations(request: Request, user_id: int):
    """Три персональных шага после теста: курс, игра, третье по нужде.

    AI выбирает по профилю только из серверного каталога (ссылки собирает
    сервер, модель не может выдумать адрес); без ключа или при сбое — тот
    же формат из rule-based fallback. Результат кэшируется в профиле:
    рекомендации после одного теста не должны меняться от захода к заходу.
    """
    try:
        profile = await user_repo.get_profile(user_id) or {}
        if not profile.get('profile_data'):
            return {"success": False, "status": "no_profile", "items": []}
        cached = profile.get('test_recommendations')
        # Кэш старого формата пересобираем. 14.09.2026 к рекомендации
        # добавились «format» (что это за формат и сколько стоит) и «what»
        # (что человек получит) — без них блок оставался списком ссылок без
        # объяснения. Кэш здесь вечный, и без этой проверки все, кто прошёл
        # тест раньше, так и остались бы со старым видом навсегда.
        _rec_v = getattr(ai_service, 'REC_FORMAT_VERSION', 1)
        if isinstance(cached, list) and cached and all(
                isinstance(it, dict) and it.get('v', 0) >= _rec_v for it in cached):
            return {"success": True, "status": "ready", "items": cached}
        items = await ai_service.generate_test_recommendations(user_id, profile)
        if items:
            await user_repo.update_profile_field(user_id, 'test_recommendations', items)
        return {"success": True, "status": "ready", "items": items or []}
    except Exception as e:
        logger.error(f"Error getting test recommendations for user {user_id}: {e}")
        return {"success": False, "error": str(e), "items": []}


@app.get("/api/generated-profile/{user_id}")
@limiter.limit("30/minute")
async def get_generated_profile(request: Request, user_id: int):
    try:
        profile = await user_repo.get_profile(user_id) or {}
        profile_data = profile.get('profile_data', {})
        deep_patterns = profile.get('deep_patterns', {})
        ai_profile = profile.get('ai_generated_profile')
        psychologist_thought = await user_repo.get_psychologist_thought(user_id)
        # Заглушка с прошлых сбоев — это «нет мысли»: ниже соберём заново.
        if is_thought_fallback(psychologist_thought):
            psychologist_thought = None
        # Оборванный разбор (у одного человека в базе лежал один заголовок
        # в двадцать знаков) — тоже «нет разбора», иначе он остаётся там
        # навсегда: непустое поле означает «уже готово».
        if ai_profile and not profile_looks_complete(ai_profile):
            ai_profile = None

        if psychologist_thought:
            context = await context_repo.get(user_id) or {}
            user_name = context.get('name', 'друг')
            psychologist_thought = format_psychologist_text(psychologist_thought, user_name)

        if not ai_profile and profile_data:
            try:
                ai_profile = await ai_service.generate_ai_profile(user_id, profile)
                if ai_profile:
                    await user_repo.update_profile_field(user_id, 'ai_generated_profile', ai_profile)
            except Exception as e:
                logger.error(f"❌ Ошибка генерации AI-профиля: {e}")

        if not psychologist_thought and profile_data:
            try:
                thought = await ai_service.generate_psychologist_thought(user_id, profile)
                if thought:
                    async with db.get_connection() as conn:
                        test_result = await conn.fetchrow(
                            "SELECT id FROM fredi_test_results WHERE user_id = $1 ORDER BY created_at DESC LIMIT 1", user_id
                        )
                        test_result_id = test_result['id'] if test_result else None
                    await user_repo.save_psychologist_thought(user_id, thought, test_result_id)
                    context = await context_repo.get(user_id) or {}
                    psychologist_thought = format_psychologist_text(thought, context.get('name', 'друг'))
            except Exception as e:
                logger.error(f"❌ Ошибка генерации мысли психолога: {e}")

        return {
            "success": True,
            "status": "ready",
            "profile_data": profile_data,
            "deep_patterns": deep_patterns,
            "ai_profile": ai_profile,
            "psychologist_thought": psychologist_thought,
            "profile_code": profile_data.get('display_name', 'СБ-4_ТФ-4_УБ-4_ЧВ-4')
        }
    except Exception as e:
        logger.error(f"Error getting generated profile for user {user_id}: {e}")
        return {"success": False, "error": str(e)}


# ---------- ПРОВЕРКА РЕАЛЬНОСТИ ----------
@app.get("/api/reality/path/{goal_id}")
async def get_reality_path(goal_id: str, mode: str = "coach"):
    try:
        path = get_theoretical_path(goal_id, mode)
        return {"success": True, "path": path}
    except Exception as e:
        logger.error(f"Error in reality path: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/reality/check")
async def check_reality(request: Request):
    try:
        data = await request.json()
        goal_id = data.get("goal_id")
        mode = data.get("mode", "coach")
        life_context = data.get("life_context", {})
        goal_context = data.get("goal_context", {})
        profile = data.get("profile", {})
        path = get_theoretical_path(goal_id, mode)
        result = calculate_feasibility(path, life_context, goal_context, profile)
        return {"success": True, "result": result}
    except Exception as e:
        logger.error(f"Error in reality check: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/reality/questions/life")
async def get_life_questions():
    return {"success": True, "questions": generate_life_context_questions()}


@app.post("/api/reality/parse/life")
async def parse_life_answers(request: Request):
    try:
        data = await request.json()
        text = data.get("text", "")
        parsed = parse_life_context_answers(text)
        return {"success": True, "parsed": parsed}
    except Exception as e:
        logger.error(f"Error parsing life answers: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/reality/parse/goal")
async def parse_goal_answers(request: Request):
    try:
        data = await request.json()
        text = data.get("text", "")
        parsed = parse_goal_context_answers(text)
        return {"success": True, "parsed": parsed}
    except Exception as e:
        logger.error(f"Error parsing goal answers: {e}")
        return {"success": False, "error": str(e)}


# ---------- НАПОМИНАНИЯ ----------
@app.post("/api/reminder")
@limiter.limit("10/minute")
async def create_reminder(
    request: Request,
    user_id: int = Form(...),
    reminder_type: str = Form(...),
    remind_at: str = Form(...)
):
    try:
        remind_dt = datetime.fromisoformat(remind_at)
        async with db.get_connection() as conn:
            reminder_id = await conn.fetchval("""
                INSERT INTO fredi_reminders (user_id, reminder_type, remind_at) VALUES ($1, $2, $3) RETURNING id
            """, user_id, reminder_type, remind_dt)
        await log_event(user_id, "create_reminder", {"type": reminder_type})
        return {"success": True, "reminder_id": reminder_id}
    except Exception as e:
        logger.error(f"Error creating reminder: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------- МИГРАЦИЯ ----------
@app.post("/api/migrate-user")
async def migrate_user(request: Request):
    try:
        data = await request.json()
        old_user_id = data.get('old_user_id')
        new_user_id = data.get('new_user_id')
        if not old_user_id or not new_user_id:
            return {"success": False, "error": "Missing ids"}
        async with db.get_connection() as conn:
            await conn.execute("UPDATE fredi_messages SET user_id = $1 WHERE user_id::text = $2", new_user_id, old_user_id)
            await conn.execute("UPDATE fredi_user_contexts SET user_id = $1 WHERE user_id::text = $2", new_user_id, old_user_id)
            await conn.execute("UPDATE fredi_test_results SET user_id = $1 WHERE user_id::text = $2", new_user_id, old_user_id)
            await conn.execute("UPDATE fredi_psychologist_thoughts SET user_id = $1 WHERE user_id::text = $2", new_user_id, old_user_id)
            await conn.execute("UPDATE fredi_events SET user_id = $1 WHERE user_id::text = $2", new_user_id, old_user_id)
            await conn.execute("DELETE FROM fredi_users WHERE user_id::text = $1", old_user_id)
        logger.info(f"✅ Миграция: {old_user_id} → {new_user_id}")
        return {"success": True}
    except Exception as e:
        logger.error(f"Migration error: {e}")
        return {"success": False, "error": str(e)}


# ---------- АДМИНКА ----------
@app.get("/api/admin/ai-health")
async def admin_ai_health(request: Request):
    """Почему Фреди отвечает заглушкой (админ).

    Заглушка «У меня технический сбой» выдаётся, когда DeepSeek не ответил.
    Причина до сих пор жила только в логах Amvera: со стороны видно, что бот
    отвечает всем одинаково, а кончившийся баланс от просроченного ключа или
    таймаута не отличить, пока не откроешь лог. 30 августа он молчал так
    несколько часов, и заметили это по одинаковой длине ответов в аналитике.
    """
    expected = (os.environ.get("ADMIN_TOKEN") or "").strip()
    if not expected or (request.headers.get("X-Admin-Token") or "").strip() != expected:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        from services.ai_service import LAST_AI_FAIL
        fail = dict(LAST_AI_FAIL)
    except Exception:
        fail = {}
    ago = (time.time() - fail.get("ts", 0)) if fail.get("ts") else None
    return {
        "reason": fail.get("reason") or "",
        "detail": fail.get("detail") or "",
        "fails_total": fail.get("count", 0),
        "seconds_ago": int(ago) if ago is not None else None,
        # свежий отказ = прямо сейчас людям отвечает заглушка
        "failing_now": bool(ago is not None and ago < 600),
        "hint": {
            "no_balance": "Кончился баланс DeepSeek — пополните счёт",
            "invalid_key": "DEEPSEEK_API_KEY не принят — проверьте ключ в env",
            "rate_limited": "DeepSeek ограничивает частоту запросов",
            "timeout": "DeepSeek не отвечает вовремя",
            "spare_failed": "Дополнительный вызов после сбоя потока тоже не ответил",
        }.get(fail.get("reason") or "", ""),
    }


@app.get("/api/admin/stats")
async def admin_stats(request: Request):
    try:
        async with db.get_connection() as conn:
            total_users = await conn.fetchval("SELECT COUNT(*) FROM fredi_users")
            active_today = await conn.fetchval("SELECT COUNT(DISTINCT user_id) FROM fredi_events WHERE created_at > NOW() - INTERVAL '24 hours'")
            total_messages = await conn.fetchval("SELECT COUNT(*) FROM fredi_messages")
            total_tests = await conn.fetchval("SELECT COUNT(*) FROM fredi_test_results")
            total_morning = await conn.fetchval("SELECT COUNT(*) FROM fredi_morning_messages")
            modes_stats = await conn.fetch("SELECT communication_mode as mode, COUNT(*) as count FROM fredi_user_contexts WHERE communication_mode IS NOT NULL GROUP BY communication_mode")
        return {
            "total_users": total_users,
            "active_today": active_today,
            "total_messages": total_messages,
            "total_tests": total_tests,
            "total_morning_messages": total_morning,
            "modes_distribution": [dict(row) for row in modes_stats]
        }
    except Exception as e:
        logger.error(f"Error getting admin stats: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================

@app.get("/api/admin/mirrors-stats")
async def admin_mirrors_stats(request: Request):
    """Статистика зеркал для секретной комнаты"""
    try:
        async with db.get_connection() as conn:
            total_created   = await conn.fetchval("SELECT COUNT(*) FROM fredi_mirrors") or 0
            total_completed = await conn.fetchval("SELECT COUNT(*) FROM fredi_mirrors WHERE status='used'") or 0

            by_platform = await conn.fetch(
                "SELECT mirror_type, COUNT(*) as cnt FROM fredi_mirrors GROUP BY mirror_type")

            recent = await conn.fetch("""
                SELECT m.mirror_code, m.mirror_type, m.status,
                       m.friend_name, m.created_at, m.completed_at,
                       u.username as user_name
                FROM fredi_mirrors m
                LEFT JOIN fredi_users u ON u.user_id = m.user_id
                ORDER BY m.created_at DESC LIMIT 10
            """)

            top_sharers = await conn.fetch("""
                SELECT COALESCE(u.username, 'user_'||m.user_id::text) as user_name,
                       COUNT(*) as count,
                       COUNT(*) FILTER (WHERE m.status='used') as completed
                FROM fredi_mirrors m
                LEFT JOIN fredi_users u ON u.user_id = m.user_id
                GROUP BY m.user_id, u.username
                ORDER BY count DESC LIMIT 5
            """)

        plat = {'telegram': 0, 'max': 0, 'web': 0}
        for row in by_platform:
            t = row['mirror_type']
            if t in plat: plat[t] = row['cnt']

        conv = round(total_completed / total_created * 100) if total_created else 0

        recent_list = []
        for r in recent:
            recent_list.append({
                'mirror_code': r['mirror_code'],
                'platform': r['mirror_type'],
                'status': r['status'],
                'completed': r['status'] == 'used',
                'friend_name': r['friend_name'],
                'user_name': r['user_name'] or f"user_{r['mirror_code'][:4]}",
                'created_at': r['created_at'].isoformat() if r['created_at'] else '',
            })

        return {
            "success": True,
            "stats": {
                "totalCreated": total_created,
                "totalCompleted": total_completed,
                "conversionRate": conv,
                "byPlatform": plat,
                "recentMirrors": recent_list,
                "topSharers": [dict(r) for r in top_sharers],
            }
        }
    except Exception as e:
        logger.error(f"Admin mirrors stats error: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/admin/recent-users")
async def admin_recent_users(request: Request):
    """Последние пользователи для секретной комнаты"""
    try:
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT u.user_id, u.username, u.first_name, u.email,
                       u.last_activity, u.created_at,
                       c.name AS context_name, c.age, c.gender, c.city,
                       t.profile_code
                FROM fredi_users u
                LEFT JOIN fredi_user_contexts c ON c.user_id = u.user_id
                LEFT JOIN LATERAL (
                    SELECT profile_code FROM fredi_test_results
                    WHERE user_id = u.user_id
                    ORDER BY created_at DESC LIMIT 1
                ) t ON true
                ORDER BY u.last_activity DESC NULLS LAST
                LIMIT 30
            """)
        users = []
        for r in rows:
            # Имя для отображения: как юзер представился в чате →
            # first_name (Telegram) → локальная часть email → ничего
            # (фронт сам подставит "Юзер #<short_id>").
            display_name = (
                (r['context_name'] or '').strip()
                or (r['first_name'] or '').strip()
                or ((r['email'] or '').split('@', 1)[0].strip() if r['email'] else '')
            )
            users.append({
                'user_id': r['user_id'],
                'username': r['username'],
                'first_name': r['first_name'] or display_name or None,
                'display_name': display_name or None,
                'context_name': r['context_name'],
                'age': r['age'],
                'gender': r['gender'],
                'city': r['city'],
                'last_activity': r['last_activity'].isoformat() if r['last_activity'] else '',
                'created_at': r['created_at'].isoformat() if r['created_at'] else '',
                'profile_code': r['profile_code'],
            })
        return {"success": True, "users": users}
    except Exception as e:
        logger.error(f"Admin recent users error: {e}")
        return {"success": False, "error": str(e)}



@app.get("/api/admin/logs")
async def admin_logs(request: Request, limit: int = 50):
    """Последние события/ошибки из таблицы events. ТОЛЬКО админ.

    Ручка была открыта всем без единой проверки и отдавала user_id вместе с
    содержимым событий — то есть кто угодно мог читать, кто и что делает в
    приложении. Проверено запросом без заголовков: возвращались реальные
    записи. Гейт тот же, что у остальных админ-ручек: X-Admin-Token против
    env ADMIN_TOKEN, при незаданном ADMIN_TOKEN ручка закрыта.
    """
    _require_admin_token(request)
    try:
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT user_id, event_type, event_data, created_at
                FROM fredi_events
                ORDER BY created_at DESC
                LIMIT $1
            """, limit)

        logs = []
        for r in rows:
            data = r['event_data']
            if isinstance(data, str):
                import json as _json
                try: data = _json.loads(data)
                except Exception: pass

            # Определяем уровень по типу события
            evt = r['event_type'] or ''
            if 'error' in evt.lower() or 'fail' in evt.lower():
                level = 'ERROR'
            elif 'warn' in evt.lower():
                level = 'WARNING'
            else:
                level = 'INFO'

            msg = evt
            if data and isinstance(data, dict):
                details = ', '.join(f"{k}: {v}" for k, v in list(data.items())[:3])
                if details: msg += f' — {details}'

            logs.append({
                'level': level,
                'timestamp': r['created_at'].isoformat() if r['created_at'] else '',
                'message': msg,
                'user_id': r['user_id'],
            })

        return {"success": True, "logs": logs}
    except Exception as e:
        logger.error(f"Admin logs error: {e}")
        return {"success": False, "error": str(e), "logs": []}



# ============================================
# 🔔 PUSH-УВЕДОМЛЕНИЯ
# ============================================

@app.get("/api/push/vapid-public-key")
async def get_vapid_public_key():
    """Отдаёт публичный VAPID ключ фронтенду (читается из env через PushService)."""
    if not push_service or not getattr(push_service, "enabled", False):
        return {"publicKey": None, "enabled": False,
                "error": "VAPID not configured on server"}
    return {"publicKey": push_service.vapid_public_key, "enabled": True}


@app.get("/api/push/diagnostics")
@limiter.limit("30/minute")
async def push_diagnostics(request: Request, user_id: Optional[int] = None):
    """Диагностика push-подсистемы и утренних сообщений."""
    try:
        result = {
            "push_service_ready": push_service is not None,
            "vapid_public_set":   bool(push_service and push_service.vapid_public_key),
            "vapid_private_set":  bool(push_service and push_service.vapid_private_key),
            "push_enabled":       bool(push_service and getattr(push_service, "enabled", False)),
            "vapid_contact":      (push_service.vapid_claims or {}).get("sub") if push_service else None,
            "vapid_public_key_preview": (push_service.vapid_public_key[:16] + "...") if push_service and push_service.vapid_public_key else None,
            "morning_manager_ready": morning_manager is not None,
        }
        async with db.get_connection() as conn:
            result["active_subscriptions_total"] = int(await conn.fetchval(
                "SELECT COUNT(*) FROM fredi_push_subscriptions WHERE is_active = TRUE"
            ) or 0)
            if user_id:
                uid = int(user_id)
                result["user_id"] = uid
                result["active_subscriptions_user"] = int(await conn.fetchval(
                    "SELECT COUNT(*) FROM fredi_push_subscriptions WHERE user_id = $1 AND is_active = TRUE", uid
                ) or 0)
                last_row = await conn.fetchrow(
                    "SELECT last_morning_sent_at, COALESCE(notification_channel, 'push') AS channel "
                    "FROM fredi_users WHERE user_id = $1", uid
                )
                if last_row:
                    result["user_last_morning_sent_at"] = last_row["last_morning_sent_at"].isoformat() if last_row["last_morning_sent_at"] else None
                    result["user_notification_channel"] = last_row["channel"]
                last_msg = await conn.fetchrow("""
                    SELECT message_text, message_type, day_number, sent_at
                    FROM fredi_morning_messages
                    WHERE user_id = $1
                    ORDER BY sent_at DESC NULLS LAST
                    LIMIT 1
                """, uid)
                if last_msg:
                    result["last_message_preview"] = (last_msg["message_text"] or "")[:250]
                    result["last_message_type"] = last_msg["message_type"]
                    result["last_message_day"] = last_msg["day_number"]
                    result["last_message_sent_at"] = last_msg["sent_at"].isoformat() if last_msg["sent_at"] else None
                # Linked messengers
                ml = await conn.fetch(
                    "SELECT platform, is_active FROM fredi_messenger_links WHERE user_id = $1", uid
                )
                result["messenger_links"] = [{"platform": r["platform"], "is_active": r["is_active"]} for r in ml]
        return {"success": True, **result}
    except Exception as e:
        logger.error(f"push_diagnostics error: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


@app.post("/api/morning/send-now")
@limiter.limit("5/minute")
async def morning_send_now(request: Request):
    """
    Ручной триггер утреннего сообщения — для тестирования, без ожидания 9:00.
    Body: { user_id: int, day?: 1..5, dry_run?: bool }
    dry_run=True — только сгенерирует текст, не доставляет и не пишет в БД.
    """
    try:
        data = await request.json() if await request.body() else {}
    except Exception:
        data = {}
    user_id = data.get("user_id") or request.query_params.get("user_id")
    if not user_id:
        return {"success": False, "error": "user_id required"}
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return {"success": False, "error": "invalid user_id"}

    day = int(data.get("day") or 1)
    if day < 1 or day > 5:
        day = 1
    dry_run = bool(data.get("dry_run"))

    if morning_manager is None:
        return {"success": False, "error": "morning_manager not ready"}

    async with db.get_connection() as conn:
        u = await conn.fetchrow("""
            SELECT u.profile,
                   COALESCE(u.notification_channel, 'push') AS channel,
                   c.name, c.gender, c.weather_cache
            FROM fredi_users u
            LEFT JOIN fredi_user_contexts c ON c.user_id = u.user_id
            WHERE u.user_id = $1
        """, user_id)
    if not u:
        return {"success": False, "error": "user not found"}

    profile = u["profile"] or {}
    if isinstance(profile, str):
        try: profile = json.loads(profile)
        except Exception: profile = {}

    scores = {}
    bl = profile.get("behavioral_levels", {}) if isinstance(profile, dict) else {}
    for k in ("СБ", "ТФ", "УБ", "ЧВ"):
        arr = bl.get(k)
        if isinstance(arr, list) and arr:
            scores[k] = sum(arr) / len(arr)
        elif isinstance(arr, (int, float)):
            scores[k] = arr
        else:
            scores[k] = 3

    weather_cache = u["weather_cache"]
    if isinstance(weather_cache, str):
        try: weather_cache = json.loads(weather_cache)
        except Exception: weather_cache = None

    context = {
        "name": u["name"] or "друг",
        "gender": u["gender"] or "other",
        "weather_cache": weather_cache,
    }

    try:
        message = await morning_manager.generate_morning_message(
            user_id=user_id,
            user_name=context["name"],
            scores=scores,
            profile_data=profile,
            context=context,
            day=day,
        )
    except Exception as e:
        logger.error(f"morning_send_now generate failed: {e}", exc_info=True)
        return {"success": False, "error": f"generation failed: {e}"}

    delivered = False
    if not dry_run:
        title = "🎉 Идеи на выходные" if day == 5 else "🌅 Доброе утро от Фреди"
        body_short = re.sub(r'\*\*(.*?)\*\*', r'\1', message).replace('\n', ' ').strip()
        if len(body_short) > 120:
            body_short = body_short[:117] + "..."
        try:
            delivered = await _deliver_morning_message(user_id, u["channel"], title, body_short, message)
            async with db.get_connection() as conn2:
                await conn2.execute(
                    "INSERT INTO fredi_morning_messages (user_id, message_text, message_type, day_number) VALUES ($1, $2, $3, $4)",
                    user_id, message, "weekend" if day == 5 else "morning_test", day
                )
        except Exception as e:
            logger.error(f"morning_send_now delivery failed: {e}")

    return {
        "success": True,
        "user_id": user_id,
        "day": day,
        "channel": u["channel"],
        "dry_run": dry_run,
        "delivered": delivered,
        "message": message,
    }

@app.post("/api/push/subscribe")
async def push_subscribe(request: Request, data: PushSubscribeRequest):
    try:
        if push_service:
            ok = await push_service.save_subscription(data.user_id, data.subscription)
            return {"success": ok}
        return {"success": False, "error": "PushService не инициализирован"}
    except Exception as e:
        logger.error(f"Push subscribe error: {e}")
        return {"success": False, "error": str(e)}

def _require_admin_token(request: Request):
    """Гейт для админ-ручек: заголовок X-Admin-Token должен совпасть с env
    ADMIN_TOKEN. Если ADMIN_TOKEN не задан — ручка СЧИТАЕТСЯ ВЫКЛЮЧЕННОЙ
    (безопасный дефолт: закрыто, а не открыто всем). Вызывать ДО try-блока,
    чтобы HTTPException не был проглочен generic-except и не превратился в 200.
    """
    import hmac
    expected = (os.environ.get("ADMIN_TOKEN") or "").strip()
    token = (request.headers.get("X-Admin-Token") or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail={"error": "admin_disabled",
                            "message": "Админ-эндпоинты выключены: задайте ADMIN_TOKEN в env"})
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail={"error": "unauthorized"})


@app.post("/api/admin/followup/limit")
async def followup_limit_send(request: Request):
    """Рассылка тем, у кого закончились бесплатные минуты. ТОЛЬКО админ.

    Три варианта письма (limit_reached_mail) и замер: какой из них
    возвращает людей. Вариант закреплён за адресом хешем почты — при
    повторном запуске человек получит то же письмо, иначе замер
    превращается в кашу.

    Параметры тела (все необязательные):
      dry_run    — по умолчанию TRUE. Ничего не отправляет, только
                   показывает, кому и что ушло бы. Рассылка живым людям
                   не должна уходить с опечатки в адресной строке.
      min_hours  — не трогать тех, кто ушёл меньше стольки часов назад
                   (по умолчанию 20: писать в тот же час, когда человека
                   оборвали, — навязчиво).
      max_days   — и не трогать совсем старых (по умолчанию 14).
      limit      — сколько адресов взять за раз (по умолчанию 50).
    """
    _require_admin_token(request)
    try:
        body = {}
        try:
            body = await request.json()
        except Exception:
            pass
        dry_run = bool(body.get("dry_run", True))
        min_hours = int(body.get("min_hours", 20))
        max_days = int(body.get("max_days", 14))
        limit = max(1, min(500, int(body.get("limit", 50))))

        import limit_reached_mail as lrm

        async with db.get_connection() as conn:
            await conn.execute(lrm.ADD_VARIANT_COLUMN_SQL)
            rows = await conn.fetch(lrm.SELECT_RECIPIENTS_SQL,
                                    str(min_hours), str(max_days), limit)

            planned, sent, failed = [], 0, 0
            for r in rows:
                email = (r["email"] or "").strip()
                if not email:
                    continue
                token = r["opt_out_token"]
                optout = (f"{lrm.SITE}/api/test-lead/unsubscribe?t={token}"
                          if token else None)
                variant, subject, text, html = lrm.build_email(
                    email=email, test_title=r["test"], optout_link=optout)
                planned.append({"email": email, "variant": variant,
                                "subject": subject, "test": r["test"]})
                if dry_run:
                    continue
                ok = False
                try:
                    ok = await email_service.send(email, subject, text, html)
                except Exception as e:
                    logger.warning(f"followup send failed for {email}: {e}")
                if ok:
                    await conn.execute(lrm.MARK_SENT_SQL, r["id"], variant)
                    sent += 1
                else:
                    failed += 1

        by_variant = {}
        for p in planned:
            by_variant[p["variant"]] = by_variant.get(p["variant"], 0) + 1
        logger.info(f"followup/limit: dry_run={dry_run} planned={len(planned)} "
                    f"sent={sent} failed={failed} by_variant={by_variant}")
        return {"success": True, "dry_run": dry_run, "planned": len(planned),
                "sent": sent, "failed": failed, "by_variant": by_variant,
                "recipients": planned if dry_run else []}
    except Exception as e:
        logger.error(f"followup/limit error: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/admin/followup/limit/report")
async def followup_limit_report(request: Request):
    """Кто вернулся после какого письма. ТОЛЬКО админ.

    Возврат считаем по разговору ПОСЛЕ отправки: человек написал Фреди
    хотя бы одно сообщение позже, чем ушло письмо. Клик по ссылке не
    годится — его засчитывает и тот, кто открыл и сразу закрыл.
    """
    _require_admin_token(request)
    try:
        import limit_reached_mail as lrm
        async with db.get_connection() as conn:
            await conn.execute(lrm.ADD_VARIANT_COLUMN_SQL)
            rows = await conn.fetch("""
                SELECT l.followup_variant AS variant,
                       COUNT(*) AS sent,
                       COUNT(*) FILTER (WHERE EXISTS (
                           SELECT 1 FROM fredi_users u
                           JOIN fredi_messages m ON m.user_id = u.user_id
                           WHERE lower(u.email) = lower(l.email)
                             AND m.role = 'user'
                             AND m.created_at > l.followed_up_at
                       )) AS returned
                FROM fredi_test_leads l
                WHERE l.followed_up_at IS NOT NULL
                GROUP BY l.followup_variant
                ORDER BY l.followup_variant
            """)
        out = []
        for r in rows:
            sent = int(r["sent"] or 0)
            ret = int(r["returned"] or 0)
            out.append({"variant": r["variant"] or "?", "sent": sent,
                        "returned": ret,
                        "rate": round(100.0 * ret / sent, 1) if sent else 0.0})
        return {"success": True, "by_variant": out}
    except Exception as e:
        logger.error(f"followup/limit/report error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/push/send")
async def push_send(request: Request, data: PushSendRequest):
    """Отправить push конкретному пользователю. ТОЛЬКО админ (X-Admin-Token):
    раньше ручка была открыта всем → любой мог слать произвольный push любому
    user_id (таргетированный фишинг). Внутренние уведомления приложения идут
    через _push_notification, а не через этот HTTP-эндпоинт."""
    _require_admin_token(request)
    try:
        if push_service:
            ok = await push_service.send_to_user(data.user_id, data.title, data.body, data.url)
            return {"success": ok}
        return {"success": False}
    except Exception as e:
        logger.error(f"Push send error: {e}")
        return {"success": False, "error": str(e)}

@app.post("/api/push/broadcast")
async def push_broadcast(request: Request):
    """Рассылка всем подписчикам. ТОЛЬКО админ (X-Admin-Token): раньше была
    открыта всем → любой мог разослать произвольный push-фишинг всей базе."""
    _require_admin_token(request)
    try:
        data = await request.json()
        title = data.get("title", "Фреди")
        body  = data.get("body", "")
        url   = data.get("url", "/")
        if push_service:
            count = await push_service.broadcast(title, body, url)
            return {"success": True, "sent": count}
        return {"success": False}
    except Exception as e:
        logger.error(f"Push broadcast error: {e}")
        return {"success": False, "error": str(e)}


# ============================================
# НАСТРОЙКИ УВЕДОМЛЕНИЙ + СВЯЗКА С МЕССЕНДЖЕРАМИ
# ============================================

ALLOWED_NOTIFICATION_CHANNELS = {"push", "telegram", "max", "none"}
ALLOWED_LINK_PLATFORMS = {"telegram", "max"}


@app.get("/api/settings/notifications/{user_id}")
@limiter.limit("30/minute")
async def get_notification_settings(request: Request, user_id: int):
    """Возвращает текущий канал уведомлений + список привязанных мессенджеров."""
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT notification_channel FROM fredi_users WHERE user_id = $1",
                user_id
            )
            channel = (row["notification_channel"] if row else None) or "push"

            links = await conn.fetch(
                "SELECT platform, username, linked_at FROM fredi_messenger_links "
                "WHERE user_id = $1 AND is_active = TRUE",
                user_id
            )

        return {
            "success": True,
            "channel": channel,
            "linked": [
                {
                    "platform": l["platform"],
                    "username": l["username"],
                    "linked_at": l["linked_at"].isoformat() if l["linked_at"] else None,
                }
                for l in links
            ],
        }
    except Exception as e:
        logger.error(f"get_notification_settings error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/settings/notifications")
@limiter.limit("20/minute")
async def set_notification_settings(request: Request):
    """Меняет канал доставки утренних сообщений (push/telegram/max/none)."""
    try:
        data = await request.json()
        user_id = data.get("user_id")
        channel = (data.get("channel") or "push").strip().lower()
        if not user_id:
            return {"success": False, "error": "user_id required"}
        if channel not in ALLOWED_NOTIFICATION_CHANNELS:
            return {"success": False, "error": f"channel must be one of {sorted(ALLOWED_NOTIFICATION_CHANNELS)}"}

        async with db.get_connection() as conn:
            # Создаём юзера если его ещё нет
            await conn.execute(
                "INSERT INTO fredi_users (user_id, created_at, updated_at) VALUES ($1, NOW(), NOW()) "
                "ON CONFLICT (user_id) DO NOTHING",
                int(user_id)
            )
            await conn.execute(
                "UPDATE fredi_users SET notification_channel = $1, updated_at = NOW() WHERE user_id = $2",
                channel, int(user_id)
            )

        await log_event(int(user_id), "notification_channel_changed", {"channel": channel})
        return {"success": True, "channel": channel}
    except Exception as e:
        logger.error(f"set_notification_settings error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/messenger/link")
@limiter.limit("30/minute")
async def link_messenger(request: Request):
    """
    Вызывается из бота при /start web_<id>.
    Сохраняет связку web_user_id ↔ chat_id для нужной платформы.
    """
    try:
        data = await request.json()
        user_id = data.get("user_id")
        platform = (data.get("platform") or "").strip().lower()
        chat_id = data.get("chat_id")
        username = data.get("username")

        if not user_id or not platform or not chat_id:
            return {"success": False, "error": "user_id, platform, chat_id required"}
        if platform not in ALLOWED_LINK_PLATFORMS:
            return {"success": False, "error": f"platform must be one of {sorted(ALLOWED_LINK_PLATFORMS)}"}

        async with db.get_connection() as conn:
            await conn.execute(
                "INSERT INTO fredi_users (user_id, created_at, updated_at) VALUES ($1, NOW(), NOW()) "
                "ON CONFLICT (user_id) DO NOTHING",
                int(user_id)
            )
            await conn.execute("""
                INSERT INTO fredi_messenger_links (user_id, platform, chat_id, username, linked_at, is_active)
                VALUES ($1, $2, $3, $4, NOW(), TRUE)
                ON CONFLICT (user_id, platform) DO UPDATE SET
                    chat_id = EXCLUDED.chat_id,
                    username = EXCLUDED.username,
                    linked_at = NOW(),
                    is_active = TRUE
            """, int(user_id), platform, str(chat_id), username)

        await log_event(int(user_id), "messenger_linked", {"platform": platform})

        # Если у юзера висит pending PDF-портрет под этот мессенджер —
        # сразу отправляем его. Это и есть «забота»: пользователь нажал
        # «Отправить в MAX» в вебе → попал в бота → бот сам прислал портрет
        # без дополнительных действий.
        delivered = False
        try:
            async with db.get_connection() as conn:
                pending = await conn.fetchrow(
                    "SELECT kind FROM fredi_pending_pdfs "
                    "WHERE user_id = $1 AND platform = $2",
                    int(user_id), platform,
                )
            if pending and pending["kind"] == "test_profile":
                delivered = await _deliver_test_pdf_to_messenger(int(user_id), platform)
                if delivered:
                    async with db.get_connection() as conn:
                        await conn.execute(
                            "DELETE FROM fredi_pending_pdfs WHERE user_id = $1 AND platform = $2",
                            int(user_id), platform,
                        )
                    await log_event(int(user_id), "test_pdf_delivered_after_link",
                                    {"platform": platform})
        except Exception as e:
            logger.warning(f"pending pdf delivery after link failed: {e}")
        return {"success": True, "pdf_delivered": delivered}
    except Exception as e:
        logger.error(f"link_messenger error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/test/send-to-max")
@limiter.limit("10/minute")
async def send_test_pdf_to_max(request: Request):
    """
    Запрашивает отправку PDF-портрета в MAX-бот.

    - Если MAX уже привязан к user_id (fredi_messenger_links) — генерируем
      PDF и шлём сразу. Фронт показывает «готово, проверь MAX».
    - Если не привязан — записываем намерение в fredi_pending_pdfs и отдаём
      deeplink на MAX-бот. Фронт открывает его, бот вызывает /api/messenger/link,
      и в этом эндпоинте срабатывает хук — PDF улетает.
    """
    try:
        data = await request.json()
        user_id = data.get("user_id")
        if not user_id:
            return {"success": False, "error": "user_id required"}
        try:
            uid = int(user_id)
        except (ValueError, TypeError):
            return {"success": False, "error": "user_id must be integer"}

        async with db.get_connection() as conn:
            link = await conn.fetchrow(
                "SELECT chat_id FROM fredi_messenger_links "
                "WHERE user_id = $1 AND platform = 'max' AND is_active = TRUE",
                uid,
            )

        if link:
            sent = await _deliver_test_pdf_to_messenger(uid, "max")
            await log_event(uid, "test_pdf_send_to_max",
                            {"linked": True, "sent": sent})
            return {"success": sent, "linked": True, "sent": sent}

        # Не привязан — кладём в очередь и отдаём deeplink.
        async with db.get_connection() as conn:
            await conn.execute(
                "INSERT INTO fredi_pending_pdfs (user_id, platform, kind) "
                "VALUES ($1, 'max', 'test_profile') "
                "ON CONFLICT (user_id) DO UPDATE SET "
                "  platform = EXCLUDED.platform, "
                "  kind = EXCLUDED.kind, "
                "  created_at = NOW()",
                uid,
            )
        max_bot_link = (os.environ.get("MAX_BOT_LINK")
                        or "https://max.ru/id502238728185_1_bot")
        sep = "&" if "?" in max_bot_link else "?"
        deeplink = f"{max_bot_link}{sep}start=web_{uid}"
        await log_event(uid, "test_pdf_send_to_max",
                        {"linked": False, "deeplink": True})
        return {"success": True, "linked": False, "deeplink": deeplink}
    except Exception as e:
        logger.error(f"send_test_pdf_to_max error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/messenger/unlink")
@limiter.limit("30/minute")
async def unlink_messenger(request: Request):
    """Отвязка платформы (по запросу из веб-приложения)."""
    try:
        data = await request.json()
        user_id = data.get("user_id")
        platform = (data.get("platform") or "").strip().lower()
        if not user_id or platform not in ALLOWED_LINK_PLATFORMS:
            return {"success": False, "error": "bad params"}

        async with db.get_connection() as conn:
            await conn.execute(
                "UPDATE fredi_messenger_links SET is_active = FALSE WHERE user_id = $1 AND platform = $2",
                int(user_id), platform
            )

        await log_event(int(user_id), "messenger_unlinked", {"platform": platform})
        return {"success": True}
    except Exception as e:
        logger.error(f"unlink_messenger error: {e}")
        return {"success": False, "error": str(e)}


async def log_event(user_id: int, event_type: str, event_data: Dict = None):
    try:
        async with db.get_connection() as conn:
            await conn.execute("""
                INSERT INTO fredi_events (user_id, event_type, event_data) VALUES ($1, $2, $3)
            """, user_id, event_type, json.dumps(event_data) if event_data else None)
    except Exception as e:
        logger.error(f"Error logging event for user {user_id}: {type(e).__name__}: {e}")


# ============================================
# ПРОФИЛЬ + ПРИВАТНОСТЬ
# ============================================

PROFILE_FIELDS = ("photo", "name", "age", "gender", "city", "bio",
                  "occupation", "telegram", "instagram", "phone", "email")
DEFAULT_PRIVACY = {
    "photo": "public", "name": "public", "age": "public",
    "gender": "public", "city": "public", "bio": "public",
    "occupation": "chat", "telegram": "chat", "instagram": "chat",
    "phone": "request", "email": "request",
}


def _norm_privacy(raw) -> dict:
    out = dict(DEFAULT_PRIVACY)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in out and v in ("public", "chat", "request"):
                out[k] = v
    return out


async def _load_full_profile(conn, user_id: int) -> dict:
    row_u = await conn.fetchrow("SELECT profile_photo FROM fredi_users WHERE user_id = $1", user_id)
    row_c = await conn.fetchrow("""
        SELECT name, age, gender, city, bio, occupation, telegram, instagram, phone, email, privacy
        FROM fredi_user_contexts WHERE user_id = $1
    """, user_id)
    privacy = _norm_privacy(row_c["privacy"] if row_c and row_c["privacy"] else None)
    data = {
        "photo":      row_u["profile_photo"] if row_u else None,
        "name":       row_c["name"] if row_c else None,
        "age":        row_c["age"] if row_c else None,
        "gender":     row_c["gender"] if row_c else None,
        "city":       row_c["city"] if row_c else None,
        "bio":        row_c["bio"] if row_c else None,
        "occupation": row_c["occupation"] if row_c else None,
        "telegram":   row_c["telegram"] if row_c else None,
        "instagram":  row_c["instagram"] if row_c else None,
        "phone":      row_c["phone"] if row_c else None,
        "email":      row_c["email"] if row_c else None,
        "privacy":    privacy,
    }
    return data


async def _chat_exists(conn, a: int, b: int) -> bool:
    row = await conn.fetchrow("""
        SELECT 1 FROM fredi_chats
        WHERE (user_id_1 = $1 AND user_id_2 = $2) OR (user_id_1 = $2 AND user_id_2 = $1)
        LIMIT 1
    """, a, b)
    return row is not None


@app.get("/api/profile/me")
@limiter.limit("30/minute")
async def profile_me(request: Request, user_id: int):
    """Полный профиль текущего пользователя — для экрана настроек."""
    try:
        async with db.get_connection() as conn:
            data = await _load_full_profile(conn, int(user_id))
        return {"success": True, "profile": data}
    except Exception as e:
        logger.error(f"profile_me error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/profile/me")
@limiter.limit("30/minute")
async def profile_me_save(request: Request):
    """Сохранить поля и/или privacy. user_id в body. Пустые поля принимаются (== null)."""
    try:
        data = await request.json()
        user_id = int(data.get("user_id"))
        fields = data.get("fields") or {}
        privacy = data.get("privacy")
        photo_data_url = data.get("photo")  # null = удалить, string = заменить, undefined = не трогать

        if not user_id:
            return {"success": False, "error": "user_id required"}

        # Лимит на размер data-URL фото: ~220KB после base64 inflation
        if isinstance(photo_data_url, str) and len(photo_data_url) > 300_000:
            return {"success": False, "error": "photo too large (max ~200KB)"}

        async with db.get_connection() as conn:
            # Обеспечить существование пользователя и контекста
            await conn.execute(
                "INSERT INTO fredi_users (user_id, created_at, updated_at) VALUES ($1, NOW(), NOW()) "
                "ON CONFLICT (user_id) DO NOTHING", user_id)
            await conn.execute(
                "INSERT INTO fredi_user_contexts (user_id) VALUES ($1) "
                "ON CONFLICT (user_id) DO NOTHING", user_id)

            if "photo" in data:
                await conn.execute("UPDATE fredi_users SET profile_photo = $2 WHERE user_id = $1",
                                   user_id, photo_data_url)

            # Разрешённые поля для ввода
            allowed = {"name", "age", "gender", "city", "bio", "occupation",
                       "telegram", "instagram", "phone", "email"}
            # Integer-колонки в fredi_user_contexts (нужен int, строка не кодируется asyncpg)
            int_fields = {"age"}
            sets = []
            values = [user_id]
            for key, val in fields.items():
                if key not in allowed:
                    continue
                # Пусто → NULL (пользователь стер поле)
                if val is None or (isinstance(val, str) and val.strip() == ""):
                    coerced = None
                elif key in int_fields:
                    # age: принимаем int / "33" / "33 лет" (цифры извлекаются)
                    try:
                        if isinstance(val, (int, float)):
                            coerced = int(val)
                        else:
                            digits = re.sub(r'\D+', '', str(val))
                            coerced = int(digits) if digits else None
                    except (TypeError, ValueError):
                        coerced = None
                else:
                    # Строковые поля: тримим, обрезаем до 500 символов
                    coerced = str(val).strip()[:500]
                values.append(coerced)
                sets.append(f"{key} = ${len(values)}")
            if sets:
                await conn.execute(
                    f"UPDATE fredi_user_contexts SET {', '.join(sets)}, updated_at = NOW() WHERE user_id = $1",
                    *values)

            if isinstance(privacy, dict):
                await conn.execute(
                    "UPDATE fredi_user_contexts SET privacy = $2 WHERE user_id = $1",
                    user_id, json.dumps(_norm_privacy(privacy)))

            full = await _load_full_profile(conn, user_id)
        return {"success": True, "profile": full}
    except Exception as e:
        logger.error(f"profile_me_save error: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


@app.get("/api/profile/view/{owner_id}")
@limiter.limit("60/minute")
async def profile_view(request: Request, owner_id: int, user_id: int):
    """
    Чужой профиль с учётом приватности и выданных доступов.
    Возвращает поля + метаданные: каждое поле = {value, visibility, locked}.
    """
    try:
        viewer = int(user_id)
        if viewer == int(owner_id):
            # Смотрит сам себя — отдаём всё
            async with db.get_connection() as conn:
                data = await _load_full_profile(conn, int(owner_id))
            fields = {k: {"value": v, "visibility": data["privacy"].get(k, "public"), "locked": False}
                      for k, v in data.items() if k != "privacy"}
            return {"success": True, "owner_id": int(owner_id), "is_self": True, "fields": fields}

        async with db.get_connection() as conn:
            data = await _load_full_profile(conn, int(owner_id))
            chat_ok = await _chat_exists(conn, viewer, int(owner_id))
            granted_rows = await conn.fetch("""
                SELECT field_name FROM fredi_profile_access
                WHERE owner_id = $1 AND requester_id = $2 AND status = 'granted'
            """, int(owner_id), viewer)
            granted = {r["field_name"] for r in granted_rows}
            pending_rows = await conn.fetch("""
                SELECT field_name FROM fredi_profile_access
                WHERE owner_id = $1 AND requester_id = $2 AND status = 'pending'
            """, int(owner_id), viewer)
            pending = {r["field_name"] for r in pending_rows}

        fields = {}
        for key, val in data.items():
            if key == "privacy":
                continue
            visibility = data["privacy"].get(key, "public")
            can_see = False
            if visibility == "public":
                can_see = True
            elif visibility == "chat":
                can_see = chat_ok
            elif visibility == "request":
                can_see = key in granted
            fields[key] = {
                "value": val if can_see else None,
                "visibility": visibility,
                "locked": not can_see,
                "pending": key in pending,
            }
        return {"success": True, "owner_id": int(owner_id), "is_self": False,
                "chat_exists": chat_ok, "fields": fields}
    except Exception as e:
        logger.error(f"profile_view error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/profile/access/request")
@limiter.limit("30/minute")
async def profile_access_request(request: Request):
    """Попросить у owner_id доступ к полю field_name."""
    try:
        data = await request.json()
        requester = int(data.get("user_id"))
        owner = int(data.get("owner_id"))
        field = (data.get("field") or "").strip()
        if not requester or not owner or field not in DEFAULT_PRIVACY:
            return {"success": False, "error": "invalid params"}
        if requester == owner:
            return {"success": False, "error": "cannot request own profile"}
        async with db.get_connection() as conn:
            await conn.execute("""
                INSERT INTO fredi_profile_access (owner_id, requester_id, field_name, status)
                VALUES ($1, $2, $3, 'pending')
                ON CONFLICT (owner_id, requester_id, field_name)
                DO UPDATE SET status = 'pending', resolved_at = NULL, created_at = NOW()
                WHERE fredi_profile_access.status != 'granted'
            """, owner, requester, field)
        return {"success": True}
    except Exception as e:
        logger.error(f"profile_access_request error: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/profile/access/inbox")
@limiter.limit("60/minute")
async def profile_access_inbox(request: Request, user_id: int):
    """Входящие pending-запросы к моему профилю."""
    try:
        owner = int(user_id)
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT a.id, a.requester_id, a.field_name, a.status, a.created_at,
                       c.name AS requester_name
                FROM fredi_profile_access a
                LEFT JOIN fredi_user_contexts c ON c.user_id = a.requester_id
                WHERE a.owner_id = $1 AND a.status = 'pending'
                ORDER BY a.created_at DESC
                LIMIT 50
            """, owner)
        return {"success": True, "requests": [{
            "id": r["id"],
            "requester_id": r["requester_id"],
            "requester_name": r["requester_name"] or f"User_{r['requester_id']}",
            "field": r["field_name"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        } for r in rows]}
    except Exception as e:
        logger.error(f"profile_access_inbox error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/profile/access/{access_id}/resolve")
@limiter.limit("60/minute")
async def profile_access_resolve(request: Request, access_id: int):
    """Одобрить/отклонить запрос. user_id в body — должен быть owner этого запроса.

    На одобрение/отклонение шлём уведомление запрашивающему в таблицу
    fredi_notifications (отображается в «Сообщения → Уведомления»).
    """
    try:
        data = await request.json()
        user_id = int(data.get("user_id"))
        status = (data.get("status") or "").strip()
        if status not in ("granted", "denied"):
            return {"success": False, "error": "status must be granted|denied"}
        requester_id = None
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT owner_id, requester_id, field_name FROM fredi_profile_access WHERE id = $1",
                access_id
            )
            if not row or int(row["owner_id"]) != user_id:
                return {"success": False, "error": "not found"}
            await conn.execute("""
                UPDATE fredi_profile_access
                SET status = $2, resolved_at = NOW()
                WHERE id = $1
            """, access_id, status)
            requester_id = int(row["requester_id"])
            owner_name_row = await conn.fetchrow(
                "SELECT name FROM fredi_user_contexts WHERE user_id = $1", user_id
            )
            owner_name = (owner_name_row["name"] if owner_name_row else None) or "Пользователь"

            # Чтобы не спамить юзера N уведомлениями (когда резолвится сразу 5
            # полей) — дедупим: если уже есть непрочитанное уведомление этого
            # типа от того же owner за последние 10 минут, обновим его, а
            # не создадим новое.
            recent = await conn.fetchrow("""
                SELECT id FROM fredi_notifications
                WHERE user_id = $1
                  AND type = $2
                  AND (data->>'owner_id')::bigint = $3
                  AND is_read = FALSE
                  AND created_at > NOW() - INTERVAL '10 minutes'
                LIMIT 1
            """, requester_id, f"profile_access_{status}", user_id)

        if recent:
            # Уже есть — просто обновим timestamp, чтобы поднялось в топе.
            try:
                async with db.get_connection() as conn:
                    await conn.execute(
                        "UPDATE fredi_notifications SET created_at = NOW() WHERE id = $1",
                        recent["id"]
                    )
            except Exception:
                pass
        else:
            ntype = f"profile_access_{status}"
            if status == "granted":
                title = f"✅ {owner_name} открыл(а) профиль"
                body = "Ты можешь посмотреть полный профиль."
            else:
                title = f"🔒 {owner_name} отклонил(а) запрос"
                body = "Доступ к профилю не предоставлен."
            await _push_notification(
                requester_id, ntype, title, body,
                {"owner_id": user_id, "owner_name": owner_name}
            )

        # Analytics
        try:
            await log_server_event(user_id, f"profile_access_{status}", {"requester_id": requester_id})
        except Exception:
            pass

        # Web-push requester'у
        try:
            if push_service:
                if status == "granted":
                    await push_service.send_to_user(
                        requester_id,
                        title=f"✅ Доступ открыт",
                        body=f"{owner_name} разрешил(а) посмотреть профиль",
                        url="/?tab=messages"
                    )
        except Exception:
            pass

        return {"success": True}
    except Exception as e:
        logger.error(f"profile_access_resolve error: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/profile/access/status-batch")
@limiter.limit("60/minute")
async def profile_access_status_batch(request: Request, user_id: int, owner_ids: str):
    """
    Для списка owner_ids — возвращает статус запроса доступа от user_id к каждому из них.
    Используется в карточках «Двойники»/«Подбор по цели», чтобы кнопка «Профиль»
    сразу показывала правильное состояние (pending / granted / denied / none).

    Статус «granted», если хотя бы одно приватное поле granted — это уже даёт
    возможность открыть профиль. «pending» если что-то висит в ожидании.
    «denied» если все ответы только negative. Иначе «none».
    """
    try:
        owners = []
        for chunk in (owner_ids or "").split(","):
            chunk = chunk.strip()
            if chunk.isdigit():
                owners.append(int(chunk))
        owners = list({o for o in owners if o > 0})[:100]
        if not owners:
            return {"success": True, "statuses": {}}

        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT owner_id,
                       MAX(CASE WHEN status = 'granted' THEN 1 ELSE 0 END) AS has_g,
                       MAX(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS has_p,
                       MAX(CASE WHEN status = 'denied'  THEN 1 ELSE 0 END) AS has_d
                FROM fredi_profile_access
                WHERE requester_id = $1 AND owner_id = ANY($2::bigint[])
                GROUP BY owner_id
            """, int(user_id), owners)

        statuses = {}
        for r in rows:
            if r["has_g"]:
                st = "granted"
            elif r["has_p"]:
                st = "pending"
            elif r["has_d"]:
                st = "denied"
            else:
                st = "none"
            statuses[str(r["owner_id"])] = st
        for o in owners:
            statuses.setdefault(str(o), "none")
        return {"success": True, "statuses": statuses}
    except Exception as e:
        logger.error(f"profile_access_status_batch error: {e}")
        return {"success": True, "statuses": {}}


@app.post("/api/profile/access/respond-all")
@limiter.limit("30/minute")
async def profile_access_respond_all(request: Request):
    """
    Владелец профиля одним кликом отвечает на ВСЕ pending-запросы от
    конкретного requester'а: {user_id (owner), requester_id, status}.
    Плюс обновляет связанное системное сообщение в чате, чтобы собеседник
    сразу увидел результат без перезагрузки.
    """
    try:
        data = await request.json()
        owner = int(data.get("user_id") or 0)
        requester = int(data.get("requester_id") or 0)
        status = (data.get("status") or "").strip()
        if status not in ("granted", "denied"):
            return {"success": False, "error": "status must be granted|denied"}
        if not owner or not requester or owner == requester:
            return {"success": False, "error": "bad params"}

        updated = 0
        owner_name = "Пользователь"
        async with db.get_connection() as conn:
            res = await conn.execute("""
                UPDATE fredi_profile_access
                SET status = $3, resolved_at = NOW()
                WHERE owner_id = $1 AND requester_id = $2 AND status = 'pending'
            """, owner, requester, status)
            try:
                updated = int(str(res).split()[-1])
            except Exception:
                updated = 0

            owner_row = await conn.fetchrow(
                "SELECT name FROM fredi_user_contexts WHERE user_id = $1", owner
            )
            owner_name = (owner_row["name"] if owner_row else None) or "Пользователь"

            # Обновляем системное сообщение access_request в чате обоих, чтобы
            # собеседник увидел результат.
            low, high = min(owner, requester), max(owner, requester)
            chat_row = await conn.fetchrow(
                "SELECT id FROM fredi_chats WHERE user_id_1 = $1 AND user_id_2 = $2",
                low, high
            )
            if chat_row:
                chat_id = chat_row["id"]
                new_text = ("✅ Доступ к профилю открыт" if status == "granted"
                            else "🔒 Запрос доступа отклонён")
                new_meta = {"kind": f"access_{status}", "requester_id": requester, "owner_id": owner}
                await conn.execute("""
                    UPDATE fredi_chat_messages
                    SET text = $3, metadata = $4::jsonb
                    WHERE chat_id = $1
                      AND sender_id = $2
                      AND metadata ? 'kind'
                      AND metadata->>'kind' = 'access_request'
                """, chat_id, requester, new_text, json.dumps(new_meta, ensure_ascii=False))

        # Уведомление requester'у (одно, не спам)
        ntype = f"profile_access_{status}"
        if status == "granted":
            title = f"✅ {owner_name} открыл(а) профиль"
            body = "Ты можешь посмотреть полный профиль."
        else:
            title = f"🔒 {owner_name} отклонил(а) запрос"
            body = "Доступ к профилю не предоставлен."
        await _push_notification(
            requester, ntype, title, body,
            {"owner_id": owner, "owner_name": owner_name}
        )

        # Analytics
        try:
            await log_server_event(owner, f"profile_access_{status}_all", {
                "requester_id": requester, "fields_resolved": updated
            })
        except Exception:
            pass

        # Push
        try:
            if push_service and status == "granted":
                await push_service.send_to_user(
                    requester, title="✅ Доступ открыт",
                    body=f"{owner_name} разрешил(а) посмотреть профиль",
                    url="/?tab=messages"
                )
        except Exception:
            pass

        return {"success": True, "updated": updated, "status": status}
    except Exception as e:
        logger.error(f"profile_access_respond_all error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/profile/access/request-full")
@limiter.limit("10/minute")
async def profile_access_request_full(request: Request):
    """
    Запросить полный доступ к профилю в один приём.
    - Создаёт pending для всех полей с privacy 'chat' и 'request'.
    - Открывает чат (если не было) между requester и owner.
    - Шлёт системное сообщение от имени requester'а.
    - Возвращает статус по каждому полю: pending/granted/already_granted.
    Используется со страницы двойников/подборов по цели.
    """
    try:
        data = await request.json()
        requester = int(data.get("user_id") or 0)
        owner = int(data.get("owner_id") or 0)
        if not requester or not owner:
            return {"success": False, "error": "user_id and owner_id required"}
        if requester == owner:
            return {"success": False, "error": "cannot request own profile"}

        private_fields = [k for k, v in DEFAULT_PRIVACY.items() if v in ("chat", "request")]
        if not private_fields:
            return {"success": True, "requested": [], "already": []}

        requested_fields = []
        already_granted = []
        async with db.get_connection() as conn:
            # Имя запрашивающего для системного сообщения.
            requester_name_row = await conn.fetchrow(
                "SELECT name FROM fredi_user_contexts WHERE user_id = $1", requester
            )
            requester_name = (requester_name_row["name"] if requester_name_row else None) or "Пользователь"

            # Смотрим уже granted-поля, чтобы не пере-пендить.
            granted_rows = await conn.fetch("""
                SELECT field_name FROM fredi_profile_access
                WHERE owner_id = $1 AND requester_id = $2 AND status = 'granted'
            """, owner, requester)
            granted = {r["field_name"] for r in granted_rows}

            for field in private_fields:
                if field in granted:
                    already_granted.append(field)
                    continue
                await conn.execute("""
                    INSERT INTO fredi_profile_access (owner_id, requester_id, field_name, status)
                    VALUES ($1, $2, $3, 'pending')
                    ON CONFLICT (owner_id, requester_id, field_name)
                    DO UPDATE SET status = 'pending', resolved_at = NULL, created_at = NOW()
                    WHERE fredi_profile_access.status != 'granted'
                """, owner, requester, field)
                requested_fields.append(field)

            # ВАЖНО: запросы доступа НЕ создают чат и НЕ пишут в него системное
            # сообщение. Они живут только в fredi_profile_access и
            # fredi_notifications — видны владельцу в «Сообщения → Запросы»
            # и в «Настройки → Аккаунт → Запросы на профиль». Чат между
            # юзерами появится, только когда кто-то явно нажмёт «💬 Написать».
            chat_id = None

        # Analytics
        try:
            await log_server_event(requester, "profile_access_requested", {
                "owner_id": owner,
                "fields_count": len(requested_fields),
                "already_granted_count": len(already_granted),
                "new_request": bool(requested_fields),
            })
        except Exception:
            pass

        # In-app уведомление владельцу (появится в «Сообщения → 🔔 Уведомления»
        # с кнопками Разрешить/Отклонить и в бейдже на ☰).
        if requested_fields:
            try:
                await _push_notification(
                    owner,
                    "profile_access_incoming",
                    f"🔐 {requester_name} просит доступ к профилю",
                    "Ответить: вкладка 🔐 Запросы.",
                    {"requester_id": requester, "requester_name": requester_name},
                )
            except Exception:
                pass

        # Web-push владельцу, если подписка есть
        try:
            if requested_fields and push_service:
                await push_service.send_to_user(
                    owner,
                    title="🔐 Запрос доступа к профилю",
                    body=f"{requester_name} просит посмотреть твой профиль",
                    url="/?tab=messages"
                )
        except Exception:
            pass

        return {
            "success": True,
            "chat_id": chat_id,
            "requested": requested_fields,
            "already_granted": already_granted,
        }
    except Exception as e:
        logger.error(f"profile_access_request_full error: {e}")
        return {"success": False, "error": str(e)}


# ============================================
# BRAND TRANSFORMATION — переход от текущего образа к желаемому
# ============================================

TARGET_IMAGES = {
    "expert":      {"label": "Эксперт-гуру",            "examples": "Стив Джобс на презентации iPhone, доктор Хаус"},
    "visionary":   {"label": "Лидер-визионер",          "examples": "Илон Маск, Тони Старк (Iron Man)"},
    "charismatic": {"label": "Соблазнитель/харизматик", "examples": "Дон Дрейпер (Mad Men), Джеймс Бонд"},
    "ally":        {"label": "Свой парень",             "examples": "Том Хэнкс, Форрест Гамп"},
    "rebel":       {"label": "Бунтарь-новатор",         "examples": "Стив Джобс ранний, Курт Кобейн"},
    "mentor":      {"label": "Заботливый наставник",    "examples": "Опра Уинфри, Робин Уильямс в \"Обществе мёртвых поэтов\""},
}


def _brand_transformation_prompt(current_archetype: str, current_desc: str,
                                 target_label: str, target_examples: str,
                                 user_name: str, profile_summary: str,
                                 custom_target: Optional[str]) -> str:
    target_block = (
        f"ЦЕЛЕВОЙ ОБРАЗ: {target_label}.\n"
        f"Примеры людей с таким образом: {target_examples}."
    ) if not custom_target else (
        f"ЦЕЛЕВОЙ ОБРАЗ описан пользователем своими словами:\n«{custom_target}»\n"
        "Сначала кратко (1 предложение) перефразируй это в архетип."
    )
    return f"""Ты — Фреди, психолог-коуч по личному бренду.
Пользователь: {user_name}
ТЕКУЩИЙ АРХЕТИП: {current_archetype}.
{current_desc}

{target_block}

ЗАДАЧА: построить план трансформации публичного образа от текущего к желаемому.
План должен быть конкретным, без общих слов, и применимым к этому пользователю.

ОБЯЗАТЕЛЬНЫЙ ФОРМАТ ОТВЕТА — строго JSON, без префикса ```json и без лишнего текста:
{{
  "summary": "1-2 предложения: что меняем и зачем",
  "gap_analysis": [
    {{
      "axis": "outfit",
      "axis_label": "Внешний вид",
      "from": "как сейчас одевается / выглядит",
      "to":   "как должен выглядеть для целевого образа",
      "steps": ["конкретный шаг 1","шаг 2","шаг 3"]
    }},
    {{
      "axis": "speech",
      "axis_label": "Речь и манера",
      "from": "как сейчас говорит",
      "to":   "как должен говорить",
      "steps": ["шаг 1","шаг 2","шаг 3"]
    }},
    {{
      "axis": "environment",
      "axis_label": "Окружение",
      "from": "с кем сейчас общается / где бывает",
      "to":   "куда выходит / с кем нужно",
      "steps": ["конкретное место/мероприятие/клуб 1","2","3"]
    }},
    {{
      "axis": "habits",
      "axis_label": "Привычки",
      "from": "что делает регулярно сейчас",
      "to":   "какие новые ритуалы нужны",
      "steps": ["шаг 1","2","3"]
    }},
    {{
      "axis": "behavior",
      "axis_label": "Поведение",
      "from": "как ведёт себя в типичных ситуациях",
      "to":   "как должен себя вести",
      "steps": ["шаг 1","2","3"]
    }}
  ],
  "weekly_plan": [
    {{
      "week": 1,
      "focus": "тема недели",
      "actions": [
        {{"axis":"outfit","title":"конкретное действие","detail":"что именно сделать","time":"30 мин","priority":"high"}}
      ]
    }},
    {{ "week": 2, "focus": "...", "actions": [ ... ] }},
    {{ "week": 3, "focus": "...", "actions": [ ... ] }},
    {{ "week": 4, "focus": "...", "actions": [ ... ] }}
  ],
  "support_rituals": {{
    "daily":   ["ритуал 1","ритуал 2"],
    "weekly":  ["ритуал 1","ритуал 2"],
    "monthly": ["ритуал 1"]
  }},
  "examples": [
    {{
      "name": "Имя персонажа или человека",
      "source": "Фильм/реальность",
      "transformation": "что он(а) поменял(а): по 1 строке про внешний вид / речь / окружение / привычки / поведение",
      "lesson": "1-2 предложения: главный урок для пользователя"
    }},
    {{ "name": "...", "source": "...", "transformation": "...", "lesson": "..." }}
  ]
}}

ТРЕБОВАНИЯ К ВЫВОДУ:
- 4 недели, в каждой 3-5 действий
- Каждое действие: указать axis (outfit/speech/environment/habits/behavior)
- 2 примера: один из фильма, один из жизни
- Без markdown-форматирования внутри строк, без эмодзи в JSON
- Пиши на русском (в значениях), обращайся на «ты»

КРИТИЧЕСКИ ВАЖНО ПО ФОРМАТУ JSON:
- Все КЛЮЧИ строго английскими как в примере выше ("summary","gap_analysis","axis"...).
  Не переводи ключи на русский!
- Используй ТОЛЬКО прямые двойные кавычки U+0022 (ASCII "). Не используй «ёлочки»,
  „лапки", тире, или умные кавычки внутри JSON-строк — заменяй их на слова или тире.
- Экранируй любые двойные кавычки внутри значений: \\" (не обычные « или ").
- Без trailing-запятых (после последнего элемента массива/объекта).
- Без комментариев (// или #).
- Без переносов строк внутри строковых значений — используй \\n если очень нужно.
- Весь ответ — ровно один JSON-объект, БЕЗ префикса ```json и БЕЗ пояснений после.

ПРОФИЛЬ ПОЛЬЗОВАТЕЛЯ (краткая выдержка для контекста):
{profile_summary}
"""


def _brand_parse_transformation_json(raw: str) -> Optional[Any]:
    """
    Пытаемся максимально терпимо распарсить JSON от LLM.
    Шаги:
    1) Прямой json.loads от первой { до последней }
    2) Починка частых косяков LLM:
       - trailing commas (,  ])
       - умные кавычки внутри строк
       - single-line // комментарии
    3) ast.literal_eval как последний шанс (для случаев с одинарными кавычками)
    Возвращает dict/list, либо None если не удалось.
    """
    if not raw:
        return None
    try:
        start = raw.index("{")
        end = raw.rindex("}") + 1
    except ValueError:
        return None
    snippet = raw[start:end]

    # Попытка 1 — как есть
    try:
        return json.loads(snippet)
    except Exception:
        pass

    # Попытка 2 — чистка
    repaired = snippet
    # 2a. Убираем // single-line комментарии
    repaired = re.sub(r'//[^\n]*', '', repaired)
    # 2b. Trailing commas перед ] или }
    repaired = re.sub(r',(\s*[}\]])', r'\1', repaired)
    # 2c. «Ёлочки» → нейтральная кавычка (внутри ЗНАЧЕНИЙ, не ключей)
    #     Грубо: заменяем все « и » на ', \u201C \u201D на ', \u201E на '
    for ch in ("«", "»", "\u201C", "\u201D", "\u201E", "„"):
        repaired = repaired.replace(ch, "'")
    # 2d. Невидимые BOM/zero-width
    repaired = repaired.replace("\ufeff", "").replace("\u200b", "")
    try:
        return json.loads(repaired)
    except Exception:
        pass

    # Попытка 3 — ast.literal_eval (допускает одинарные кавычки, но не всегда корректно мапится на JSON)
    try:
        import ast
        return ast.literal_eval(repaired)
    except Exception:
        return None


# Мапа русских ключей → английских (на случай, если LLM всё-таки их перевёл)
_BRAND_KEY_MAP = {
    "краткое содержание": "summary",
    "сводка": "summary",
    "анализ пробелов": "gap_analysis",
    "анализ": "gap_analysis",
    "план по неделям": "weekly_plan",
    "еженедельный план": "weekly_plan",
    "поддерживающие ритуалы": "support_rituals",
    "ритуалы поддержки": "support_rituals",
    "примеры": "examples",
    "ось": "axis",
    "метка оси": "axis_label",
    "из": "from",
    "к": "to",
    "шаги": "steps",
    "неделя": "week",
    "фокус": "focus",
    "действия": "actions",
    "название": "title",
    "заголовок": "title",
    "детали": "detail",
    "описание": "detail",
    "время": "time",
    "приоритет": "priority",
    "ежедневно": "daily",
    "еженедельно": "weekly",
    "ежемесячно": "monthly",
    "имя": "name",
    "источник": "source",
    "трансформация": "transformation",
    "урок": "lesson",
}


def _brand_normalize_keys(obj):
    """Рекурсивно приводит русские ключи к английским согласно _BRAND_KEY_MAP."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            new_k = _BRAND_KEY_MAP.get(str(k).lower().strip(), k)
            out[new_k] = _brand_normalize_keys(v)
        return out
    if isinstance(obj, list):
        return [_brand_normalize_keys(x) for x in obj]
    return obj


def _brand_transformation_fallback(current_archetype: str, target_label: str, custom_target: Optional[str]) -> dict:
    """Минимальный план-заглушка, если AI не вернул валидный JSON."""
    target = target_label or (custom_target or "Свой образ")
    return {
        "summary": f"Переход от «{current_archetype}» к «{target}». План: внешний вид, речь, окружение, привычки, поведение.",
        "gap_analysis": [
            {"axis": "outfit",      "axis_label": "Внешний вид",   "from": "Текущий", "to": "Новый", "steps": ["Обновить гардероб под новую роль"]},
            {"axis": "speech",      "axis_label": "Речь и манера", "from": "Текущая", "to": "Новая", "steps": ["Говорить короче и увереннее"]},
            {"axis": "environment", "axis_label": "Окружение",     "from": "Текущее", "to": "Новое", "steps": ["Добавить 2 тематических мероприятия в месяц"]},
            {"axis": "habits",      "axis_label": "Привычки",      "from": "Текущие", "to": "Новые", "steps": ["Ввести еженедельные ритуалы"]},
            {"axis": "behavior",    "axis_label": "Поведение",     "from": "Текущее", "to": "Новое", "steps": ["Меняй одну реакцию в неделю"]},
        ],
        "weekly_plan": [
            {"week": i, "focus": ["Стиль", "Голос", "Среда", "Интеграция"][i - 1],
             "actions": [{"axis": "outfit", "title": "Запишись к стилисту или пересобери 3 образа", "detail": "По новому целевому образу", "time": "2 часа", "priority": "high"}]}
            for i in range(1, 5)
        ],
        "support_rituals": {
            "daily":   ["Утром проверить: соответствует ли образ целевому"],
            "weekly":  ["Ревизия действий за неделю"],
            "monthly": ["Пересмотр плана"],
        },
        "examples": [
            {"name": "Тони Старк", "source": "Iron Man",
             "transformation": "Из эгоиста-инженера в публичного героя: поменял гардероб, манеру, окружение.",
             "lesson": "Чёткая цель + видимые внешние перемены быстро переписывают восприятие."},
        ],
        "_fallback": True,
    }


def _brand_archetype_label(profile: dict) -> Tuple[str, str]:
    """Грубое определение текущего архетипа по векторам."""
    bl = (profile or {}).get("behavioral_levels") or {}
    def lv(k, d=4):
        v = bl.get(k)
        if isinstance(v, list) and v: return v[-1]
        if isinstance(v, (int, float)): return v
        return d
    sb, tf, ub, cv = lv("СБ"), lv("ТФ"), lv("УБ"), lv("ЧВ")
    if cv >= 5 and tf <= 3: return ("Искатель/Бунтарь", "сейчас выбираешь свободу и новое, иногда в ущерб системности")
    if tf >= 5 and ub >= 5: return ("Эксперт-Создатель",  "сейчас известен как профессионал, но может не хватать харизмы")
    if sb >= 5 and ub >= 5: return ("Заботливый",         "сейчас воспринимаешься как надёжный и поддерживающий")
    if cv >= 5 and ub >= 5: return ("Любовник/Друг",      "сейчас тебя видят как тёплого, эмоционального, общительного")
    if tf >= 5:             return ("Герой",              "сейчас известен как тот, кто доводит дело до конца")
    return ("Странник",                                   "сейчас образ размытый — это нормально, тебе есть куда расти")


@app.post("/api/brand/transformation")
@limiter.limit("8/minute")
async def brand_transformation(request: Request):
    """План трансформации публичного образа: текущий → выбранный целевой."""
    try:
        data = await request.json()
        user_id = int(data.get("user_id"))
        target_key = (data.get("target") or "").strip().lower()
        custom_target = (data.get("custom_target") or "").strip() or None

        if not target_key and not custom_target:
            return {"success": False, "error": "target or custom_target required"}

        profile = await user_repo.get_profile(user_id) or {}
        context = await context_repo.get(user_id) or {}
        user_name = context.get("name", "друг")

        current_arch, current_desc = _brand_archetype_label(profile)

        target_label = TARGET_IMAGES.get(target_key, {}).get("label", "Свой образ")
        target_examples = TARGET_IMAGES.get(target_key, {}).get("examples", "")

        # Краткое summary профиля для AI-контекста
        bl = profile.get("behavioral_levels", {}) or {}
        def lv(k):
            v = bl.get(k)
            if isinstance(v, list) and v: return v[-1]
            if isinstance(v, (int, float)): return v
            return None
        summary_lines = [
            f"Имя: {user_name}",
            f"Возраст: {context.get('age', '—')}",
            f"Город: {context.get('city', '—')}",
            f"Род занятий: {context.get('occupation', '—')}",
        ]
        vec = ", ".join(f"{k}={lv(k)}" for k in ("СБ", "ТФ", "УБ", "ЧВ") if lv(k) is not None)
        if vec:
            summary_lines.append(f"Поведенческие векторы: {vec}")
        if profile.get("display_name"):
            summary_lines.append(f"Профиль: {profile['display_name']}")

        # Вариатика: развёрнутый контекст по доминирующему и уязвимому векторам
        try:
            from services.varitype_context import build_user_context as _vt_ctx
            raw_vectors = {k: lv(k) for k in ("СБ", "ТФ", "УБ", "ЧВ") if lv(k) is not None}
            vt_block = _vt_ctx(raw_vectors) if raw_vectors else ""
            if vt_block:
                summary_lines.append("")
                summary_lines.append(vt_block)
        except Exception:
            pass

        profile_summary = "\n".join(summary_lines)

        prompt = _brand_transformation_prompt(
            current_archetype=current_arch,
            current_desc=current_desc,
            target_label=target_label,
            target_examples=target_examples,
            user_name=user_name,
            profile_summary=profile_summary,
            custom_target=custom_target,
        )
        system = "Ты помогаешь людям менять публичный образ. Отвечай строго в формате JSON, без преамбул."

        response = await ai_service._call_deepseek(system, prompt, max_tokens=2400, temperature=0.5)
        if not response or not str(response).strip():
            return {"success": False, "error": "empty AI response"}

        clean = re.sub(r'```json|```', '', str(response)).strip()
        payload = _brand_parse_transformation_json(clean)

        if payload is None:
            logger.error(f"brand_transformation JSON parse failed even after repair; raw[:400]={clean[:400]}")
            # Мягкий fallback: не 500, а минимальный план, чтобы фронт не падал
            payload = _brand_transformation_fallback(current_arch, target_label, custom_target)

        # Нормализуем русские ключи, если модель их перевела
        payload = _brand_normalize_keys(payload)

        return {
            "success": True,
            "current_archetype": current_arch,
            "current_description": current_desc,
            "target_key": target_key or "custom",
            "target_label": target_label if target_key else (custom_target[:80] if custom_target else "Свой образ"),
            "target_examples": target_examples,
            "transformation": payload,
        }
    except Exception as e:
        logger.error(f"brand_transformation error: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


# ============================================
# ТОЧКА ВХОДА
# ============================================
if __name__ == "__main__":
    logger.info("🚀 Запуск в режиме разработки")
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, log_level="info", reload=False)

_lifespan_started = False


# ============================================
# 🪞 ЗЕРКАЛА — БАЗОВЫЕ ЭНДПОИНТЫ
# ============================================

@app.post("/api/mirrors/create")
async def create_mirror(request: Request):
    try:
        data = await request.json()
        user_id = data.get("user_id")
        mirror_type = data.get("mirror_type", "web")
        if not user_id:
            return {"success": False, "error": "user_id обязателен"}
        import uuid as _uuid
        mirror_code = f"mirror_{_uuid.uuid4().hex[:12]}"
        web_base = os.environ.get("FREDI_WEB_BASE", "https://meysternlp.ru/fredi/")
        if not web_base.endswith("/"):
            web_base += "/"
        links = {
            "telegram": f"https://t.me/Nanotech_varik_bot?start={mirror_code}",
            "max": f"https://max.ru/id502238728185_bot?start={mirror_code}",
            "web": f"{web_base}?ref={mirror_code}"
        }
        link = links.get(mirror_type, links["web"])
        invite_texts = {
            "telegram": "Нашёл штуку которая определяет психологический профиль. У меня совпало на 90%. Интересно, у тебя тоже?",
            "max": "Есть одна штука. Определяет твой тип личности. У меня совпало на 90%. Интересно, у тебя тоже?",
            "web": "Нашёл интересный психологический тест. Он определил мой тип точнее чем что-либо раньше. Пройди — посмотрим насколько мы похожи?"
        }
        invite_text = invite_texts.get(mirror_type, invite_texts["web"])
        async with db.get_connection() as conn:
            await conn.execute("""
                INSERT INTO fredi_users (user_id, created_at, updated_at, last_activity)
                VALUES ($1, NOW(), NOW(), NOW())
                ON CONFLICT (user_id) DO UPDATE SET last_activity = NOW()
            """, int(user_id))
            await conn.execute("""
                INSERT INTO fredi_mirrors (user_id, mirror_code, mirror_type, status, created_at)
                VALUES ($1, $2, $3, 'active', NOW())
            """, int(user_id), mirror_code, mirror_type)
        await log_event(int(user_id), "mirror_created", {"mirror_code": mirror_code, "mirror_type": mirror_type})
        return {"success": True, "mirror_code": mirror_code, "link": link, "invite_text": invite_text, "mirror_type": mirror_type}
    except Exception as e:
        logger.error(f"Ошибка создания зеркала: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/mirrors/{user_id}/reflections")
async def get_user_reflections(user_id: int):
    try:
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT m.mirror_code, m.mirror_type, m.friend_user_id, m.friend_name,
                       m.friend_profile_code, m.friend_vectors, m.friend_deep_patterns,
                       m.friend_ai_profile, m.friend_perception_type, m.friend_thinking_level,
                       m.completed_at, m.created_at,
                       c.name as context_name, c.city, c.age, c.gender
                FROM fredi_mirrors m
                LEFT JOIN fredi_user_contexts c ON c.user_id = m.friend_user_id
                WHERE m.user_id = $1 AND m.status = 'used'
                ORDER BY m.completed_at DESC
            """, user_id)
            
            reflections = []
            for row in rows:
                r = dict(row)
                
                # Используем настоящее имя: context > mirror > fallback
                real_name = r.pop("context_name", None)
                if real_name and real_name not in ('друг', 'Друг', None, ''):
                    r["friend_name"] = real_name
                elif not r.get("friend_name") or r["friend_name"] in ('Друг', 'друг'):
                    r["friend_name"] = f'Пользователь'
                
                # Добавляем контекст друга (город, возраст, пол)
                r["friend_context"] = {
                    "city": r.pop("city", None),
                    "age": r.pop("age", None),
                    "gender": r.pop("gender", None)
                }
                
                if r.get("completed_at"): 
                    r["completed_at"] = r["completed_at"].isoformat()
                if r.get("created_at"): 
                    r["created_at"] = r["created_at"].isoformat()
                    
                reflections.append(r)
                
            total = await conn.fetchval("SELECT COUNT(*) FROM fredi_mirrors WHERE user_id = $1", user_id)
            
        return {
            "success": True, 
            "reflections": reflections, 
            "stats": {
                "total_mirrors": total or 0, 
                "total_reflections": len(reflections)
            }
        }
    except Exception as e:
        logger.error(f"Ошибка получения отражений: {e}")
        return {"success": False, "reflections": [], "stats": {}}


@app.get("/api/mirrors/pending/{friend_user_id}")
async def get_pending_mirror(friend_user_id: int):
    """Возвращает mirror_code если для этого friend_user_id есть активное зеркало."""
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT mirror_code FROM fredi_mirrors "
                "WHERE friend_user_id = $1 AND status = 'active' "
                "ORDER BY created_at DESC LIMIT 1",
                friend_user_id
            )
        if row:
            return {"mirror_code": row["mirror_code"]}
        return {"mirror_code": None}
    except Exception as e:
        logger.error(f"Pending mirror error: {e}")
        return {"mirror_code": None}


@app.get("/api/mirrors/{user_id}")
async def get_user_mirrors(user_id: int):
    try:
        async with db.get_connection() as conn:
            rows = await conn.fetch("""
                SELECT mirror_code, mirror_type, status, created_at,
                       friend_name, friend_profile_code, completed_at
                FROM fredi_mirrors WHERE user_id = $1 ORDER BY created_at DESC
            """, user_id)
            mirrors = []
            for row in rows:
                m = dict(row)
                if m.get("created_at"): m["created_at"] = m["created_at"].isoformat()
                if m.get("completed_at"): m["completed_at"] = m["completed_at"].isoformat()
                mirrors.append(m)
        used = len([m for m in mirrors if m["status"] == "used"])
        return {"success": True, "mirrors": mirrors, "stats": {"total_mirrors": len(mirrors), "used_mirrors": used}}
    except Exception as e:
        logger.error(f"Ошибка получения зеркал: {e}")
        return {"success": False, "mirrors": [], "stats": {}}


@app.post("/api/mirrors/register-friend")
async def register_mirror_friend(request: Request):
    """Привязывает friend_user_id к зеркалу сразу при /start в боте."""
    try:
        data = await request.json()
        mirror_code = data.get("mirror_code")
        friend_user_id = data.get("friend_user_id")
        friend_name = data.get("friend_name", "Друг")
        if not mirror_code or not friend_user_id:
            return {"success": False, "error": "mirror_code and friend_user_id required"}
        if not mirror_code.startswith("mirror_"):
            mirror_code = f"mirror_{mirror_code}"
        async with db.get_connection() as conn:
            result = await conn.execute(
                "UPDATE fredi_mirrors SET friend_user_id = $1, friend_name = $2 "
                "WHERE mirror_code = $3 AND status = 'active'",
                int(friend_user_id), friend_name, mirror_code
            )
        logger.info(f"🪞 Mirror friend registered: {mirror_code} -> {friend_user_id} ({friend_name})")
        return {"success": True}
    except Exception as e:
        logger.error(f"Register mirror friend error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/api/mirrors/complete")
async def complete_mirror(request: Request):
    try:
        data = await request.json()
        mirror_code = data.get("mirror_code")
        if not mirror_code:
            return {"success": False, "error": "mirror_code обязателен"}
        # Нормализация: фронт может прислать как "mirror_XXX", так и просто "XXX".
        # В БД хранится с префиксом — приводим к каноническому виду.
        if not mirror_code.startswith("mirror_"):
            mirror_code = f"mirror_{mirror_code}"
        friend_user_id = data.get("friend_user_id")
        friend_vectors = data.get("friend_vectors", {})
        friend_deep_patterns = data.get("friend_deep_patterns", {})
        async with db.get_connection() as conn:
            result = await conn.execute("""
                UPDATE fredi_mirrors SET
                    status = 'used', friend_user_id = $2, friend_name = $3,
                    friend_profile_code = $4, friend_vectors = $5, friend_deep_patterns = $6,
                    friend_ai_profile = $7, friend_perception_type = $8,
                    friend_thinking_level = $9, completed_at = NOW()
                WHERE mirror_code = $1 AND status = 'active'
            """,
                mirror_code,
                int(friend_user_id) if friend_user_id else None,
                data.get("friend_name", "Друг"),
                data.get("friend_profile_code"),
                json.dumps(friend_vectors) if isinstance(friend_vectors, dict) else friend_vectors,
                json.dumps(friend_deep_patterns) if isinstance(friend_deep_patterns, dict) else friend_deep_patterns,
                data.get("friend_ai_profile", ""),
                data.get("friend_perception_type"),
                int(data.get("friend_thinking_level")) if data.get("friend_thinking_level") else None
            )
            rows_updated = int(result.split()[-1]) if result else 0
            owner = await conn.fetchrow("SELECT user_id FROM fredi_mirrors WHERE mirror_code = $1", mirror_code)

        logger.info(f"🪞 Mirror complete: code={mirror_code}, rows_updated={rows_updated}, owner={owner['user_id'] if owner else 'N/A'}")

        if rows_updated == 0:
            return {"success": True, "activated": False, "message": "Зеркало не найдено или уже использовано"}

        if owner:
            await log_event(owner["user_id"], "mirror_completed", {"mirror_code": mirror_code})
            if push_service:
                friend_name = data.get("friend_name", "Друг")
                asyncio.create_task(push_service.notify_mirror_completed(owner["user_id"], friend_name))
        return {"success": True, "activated": True, "message": "Зеркало активировано"}
    except Exception as e:
        logger.error(f"Ошибка завершения зеркала: {e}")
        return {"success": False, "error": str(e)}


# ============================================
# 🪞 ЗЕРКАЛА — ДОПОЛНИТЕЛЬНЫЙ ЭНДПОИНТ
# ============================================

@app.post("/api/mirrors/{mirror_code}/complete")
async def complete_mirror_by_url(mirror_code: str, request: Request):
    """Альтернативный эндпоинт с mirror_code в URL (для совместимости с test.js)"""
    try:
        data = await request.json()
        data["mirror_code"] = mirror_code
        # Вызываем существующую функцию complete_mirror
        return await complete_mirror(request)
    except Exception as e:
        logger.error(f"Ошибка в complete_mirror_by_url: {e}")
        return {"success": False, "error": str(e)}

def _build_profile_context(friend_data: dict) -> str:
    vectors = friend_data.get('friend_vectors') or {}
    deep = friend_data.get('friend_deep_patterns') or {}
    vector_names = {'СБ': 'Самооборона', 'ТФ': 'Финансы', 'УБ': 'Убеждения', 'ЧВ': 'Чувства'}
    vectors_text = ', '.join([f"{vector_names.get(k,k)}: {round(v,1)}/6" for k,v in vectors.items()]) if vectors else 'не определены'
    sb = round(vectors.get('СБ',3),1); tf = round(vectors.get('ТФ',3),1)
    ub = round(vectors.get('УБ',3),1); chv = round(vectors.get('ЧВ',3),1)
    sb_d = {1:'замирает',2:'избегает',3:'соглашается внешне',4:'внешне спокоен',5:'умеет защищать',6:'может атаковать'}.get(round(sb),'')
    tf_d = {1:'деньги как повезёт',2:'ищет возможности',3:'зарабатывает трудом',4:'хорошо зарабатывает',5:'создаёт системы',6:'управляет капиталом'}.get(round(tf),'')
    ub_d = {1:'не думает о сложном',2:'верит в знаки',3:'доверяет экспертам',4:'ищет заговоры',5:'анализирует факты',6:'строит теории'}.get(round(ub),'')
    chv_d = {1:'сильно привязывается',2:'подстраивается',3:'хочет нравиться',4:'умеет влиять',5:'строит партнёрства',6:'создаёт сообщества'}.get(round(chv),'')
    attachment = deep.get('attachment','не определён')
    fears = deep.get('core_fears',[])
    fears_text = ', '.join(fears) if isinstance(fears,list) and fears else str(fears) if fears else 'не определены'
    return f"""ПРОФИЛЬ ЧЕЛОВЕКА:
- Код: {friend_data.get('friend_profile_code','неизвестен')}
- Тип восприятия: {friend_data.get('friend_perception_type','не определён')}
- Уровень мышления: {friend_data.get('friend_thinking_level',5)}/9
- Векторы: {vectors_text}
- СБ {sb}/6: {sb_d}
- ТФ {tf}/6: {tf_d}
- УБ {ub}/6: {ub_d}
- ЧВ {chv}/6: {chv_d}
- Привязанность: {attachment}
- Страхи: {fears_text}"""


@app.get("/api/mirrors/{mirror_code}/intimate")
async def generate_intimate_profile(mirror_code: str):
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow("""
                SELECT friend_vectors, friend_deep_patterns, friend_profile_code,
                       friend_perception_type, friend_thinking_level, friend_ai_profile,
                       intimate_profile_cache
                FROM fredi_mirrors WHERE mirror_code = $1 AND status = 'used'
            """, mirror_code)
        if not row:
            return {"success": False, "error": "Зеркало не найдено или ещё не активировано"}
        if row.get('intimate_profile_cache'):
            cache_val = row['intimate_profile_cache']
            return {"success": True, "intimate": cache_val if isinstance(cache_val, dict) else json.loads(cache_val), "cached": True}
        friend_data = dict(row)
        if isinstance(friend_data.get('friend_vectors'), str):
            friend_data['friend_vectors'] = json.loads(friend_data['friend_vectors'])
        if isinstance(friend_data.get('friend_deep_patterns'), str):
            friend_data['friend_deep_patterns'] = json.loads(friend_data['friend_deep_patterns'])
        ctx = _build_profile_context(friend_data)
        system_prompt = "Ты психолог Фреди. Генерируй интимный профиль на основе данных. Отвечай ТОЛЬКО валидным JSON."
        user_prompt = f"""{ctx}

Ответь строго JSON:
{{
  "sexual_triggers": ["триггер 1","триггер 2","триггер 3"],
  "sexual_blockers": ["блокер 1","блокер 2","блокер 3"],
  "intimacy_pattern": "2-3 предложения о паттерне близости",
  "key_need": "главная потребность одним предложением",
  "approach_tip": "совет как подойти"
}}"""
        response = await ai_service._call_deepseek(system_prompt, user_prompt, max_tokens=800, temperature=0.7)
        clean = re.sub(r'```json|```', '', response).strip()
        intimate_data = json.loads(clean)
        async with db.get_connection() as conn:
            await conn.execute("""
                UPDATE fredi_mirrors SET intimate_profile_cache=$1, intimate_generated_at=NOW()
                WHERE mirror_code=$2
            """, json.dumps(intimate_data, ensure_ascii=False), mirror_code)
        return {"success": True, "intimate": intimate_data, "cached": False}
    except json.JSONDecodeError:
        return {"success": False, "error": "Ошибка парсинга JSON"}
    except Exception as e:
        logger.error(f"Ошибка генерации интимного профиля: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/mirrors/{mirror_code}/4f-keys")
async def generate_4f_keys(mirror_code: str):
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow("""
                SELECT friend_vectors, friend_deep_patterns, friend_profile_code,
                       friend_perception_type, friend_thinking_level,
                       four_f_cache
                FROM fredi_mirrors WHERE mirror_code = $1 AND status = 'used'
            """, mirror_code)
        if not row:
            return {"success": False, "error": "Зеркало не найдено или ещё не активировано"}
        if row.get('four_f_cache'):
            cache_val = row['four_f_cache']
            return {"success": True, "keys": cache_val if isinstance(cache_val, dict) else json.loads(cache_val), "cached": True}
        friend_data = dict(row)
        if isinstance(friend_data.get('friend_vectors'), str):
            friend_data['friend_vectors'] = json.loads(friend_data['friend_vectors'])
        if isinstance(friend_data.get('friend_deep_patterns'), str):
            friend_data['friend_deep_patterns'] = json.loads(friend_data['friend_deep_patterns'])
        ctx = _build_profile_context(friend_data)
        system_prompt = "Ты психолог Фреди. Генерируй 4F ключи. Отвечай ТОЛЬКО валидным JSON."
        user_prompt = f"""{ctx}

Ответь строго JSON:
{{
  "1F": {{"title":"Ярость/Нападение","emoji":"🔥","triggers":["т1","т2","т3"],"key_phrase":"фраза","technique":"техника","insight":"инсайт"}},
  "2F": {{"title":"Страх/Бегство","emoji":"🏃","triggers":["т1","т2","т3"],"key_phrase":"фраза","technique":"техника","insight":"инсайт"}},
  "3F": {{"title":"Желание/Секс","emoji":"🧬","triggers":["т1","т2","т3"],"key_phrase":"фраза","technique":"техника","insight":"инсайт"}},
  "4F": {{"title":"Деньги/Поглощение","emoji":"🍽","triggers":["т1","т2","т3"],"key_phrase":"фраза","technique":"техника","insight":"инсайт"}}
}}"""
        response = await ai_service._call_deepseek(system_prompt, user_prompt, max_tokens=1200, temperature=0.7)
        clean = re.sub(r'```json|```', '', response).strip()
        keys_data = json.loads(clean)
        async with db.get_connection() as conn:
            await conn.execute("""
                UPDATE fredi_mirrors SET four_f_cache=$1, four_f_generated_at=NOW()
                WHERE mirror_code=$2
            """, json.dumps(keys_data, ensure_ascii=False), mirror_code)
        return {"success": True, "keys": keys_data, "cached": False}
    except json.JSONDecodeError:
        return {"success": False, "error": "Ошибка парсинга JSON"}
    except Exception as e:
        logger.error(f"Ошибка генерации 4F ключей: {e}")
        return {"success": False, "error": str(e)}

@app.get("/api/mirrors/{mirror_code}/brief-profile")
async def generate_brief_profile(mirror_code: str):
    """Генерирует краткое описание профиля друга от третьего лица"""
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow("""
                SELECT friend_name, friend_vectors, friend_deep_patterns,
                       friend_profile_code, friend_perception_type, 
                       friend_thinking_level, brief_profile_cache
                FROM fredi_mirrors WHERE mirror_code = $1 AND status = 'used'
            """, mirror_code)
        
        if not row:
            return {"success": False, "error": "Зеркало не найдено или ещё не активировано"}
        
        # Проверяем кэш
        if row.get('brief_profile_cache'):
            return {"success": True, "brief_profile": row['brief_profile_cache'], "cached": True}
        
        friend_data = dict(row)
        if isinstance(friend_data.get('friend_vectors'), str):
            friend_data['friend_vectors'] = json.loads(friend_data['friend_vectors'])
        if isinstance(friend_data.get('friend_deep_patterns'), str):
            friend_data['friend_deep_patterns'] = json.loads(friend_data['friend_deep_patterns'])
        
        name = friend_data.get('friend_name', 'Пользователь')
        vectors = friend_data.get('friend_vectors', {})
        sb = round(vectors.get('СБ', 4))
        tf = round(vectors.get('ТФ', 4))
        ub = round(vectors.get('УБ', 4))
        chv = round(vectors.get('ЧВ', 4))
        
        # Определяем пол (если есть в контексте, иначе по имени)
        gender = "Он"
        if name.endswith('а') or name.endswith('я'):
            gender = "Она"
        
        prompt = f"""Ты — психолог Фреди. Напиши КРАТКИЙ портрет человека (3-4 предложения) от третьего лица.

Данные:
- Имя: {name}
- Пол: {gender}
- Векторы: СБ={sb}/6, ТФ={tf}/6, УБ={ub}/6, ЧВ={chv}/6
- Тип восприятия: {friend_data.get('friend_perception_type', 'не определён')}
- Уровень мышления: {friend_data.get('friend_thinking_level', 5)}/9

ПРАВИЛА:
- Пиши от третьего лица ({gender})
- Только 3-4 предложения
- Без приветствий и подписей
- Без эмодзи
- Просто факты о личности

Пример для мужчины:
«Андрей — человек действия. Он ценит конкретные результаты и четкие инструкции. Его сильная сторона — уверенность в конфликтах и аналитическое мышление.»

Пример для женщины:
«Екатерина — человек отношений. Она тонко чувствует эмоции других и умеет создавать гармонию. Её сильная сторона — эмпатия и умение договариваться.»"""

        response = await ai_service._call_deepseek(
            system_prompt="Ты психолог. Пиши кратко, по делу, от третьего лица. Без лишних слов.",
            user_prompt=prompt,
            max_tokens=300,
            temperature=0.7
        )
        
        brief_profile = response.strip()
        
        # Сохраняем в кэш
        async with db.get_connection() as conn:
            await conn.execute("""
                UPDATE fredi_mirrors SET brief_profile_cache = $1
                WHERE mirror_code = $2
            """, brief_profile, mirror_code)
        
        return {"success": True, "brief_profile": brief_profile, "cached": False}
        
    except Exception as e:
        logger.error(f"Ошибка генерации краткого профиля: {e}")
        return {"success": False, "error": str(e)}


async def _force_lifespan():
    global _lifespan_started
    if _lifespan_started:
        return
    logger.info("🔄 Принудительный запуск lifespan...")
    try:
        async with lifespan(app):
            _lifespan_started = True
            logger.info("✅ Lifespan успешно запущен")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                logger.info("⏹️ Lifespan task cancelled (graceful shutdown)")
                raise
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"❌ Ошибка при запуске lifespan: {e}")


@app.post("/api/ai/generate")
async def ai_generate(request: Request):
    data = await request.json()
    prompt = data.get("prompt")
    user_id = data.get("user_id")
    max_tokens = data.get("max_tokens", 200)
    temperature = data.get("temperature", 0.7)

    # Вызов AI сервиса
    response = await ai_service.generate(prompt, max_tokens, temperature)
    return {"success": True, "content": response}


# ============================================
# ГОРОСКОП
# ============================================
_ZODIAC_RU = {
    "aries": "Овен", "taurus": "Телец", "gemini": "Близнецы", "cancer": "Рак",
    "leo": "Лев", "virgo": "Дева", "libra": "Весы", "scorpio": "Скорпион",
    "sagittarius": "Стрелец", "capricorn": "Козерог", "aquarius": "Водолей", "pisces": "Рыбы",
}
_HOROSCOPE_CATEGORIES = {
    "general":  ("общий гороскоп",          "Общий настрой дня: основные энергии и что стоит заметить."),
    "love":     ("любовь и отношения",       "Тема любви, привязанности, общения с близкими."),
    "career":   ("карьера и финансы",        "Работа, проекты, деньги, профессиональный рост."),
    "health":   ("здоровье и энергия",       "Самочувствие, тело, уровень сил, что важно сейчас."),
    "advice":   ("совет дня",                "Короткая практическая подсказка на день."),
}
_FALLBACK_HOROSCOPE = {
    "general": "Сегодня день для наблюдения за собой. Обратите внимание на повторяющиеся мысли и чувства — они укажут, где сейчас ваша энергия.",
    "love":    "В отношениях важно слушать, а не только отвечать. Маленький жест внимания сегодня значит больше, чем длинные слова.",
    "career":  "Сосредоточьтесь на одной задаче, которую откладывали. Завершённое дело даст больше энергии, чем десять начатых.",
    "health":  "Проверьте, достаточно ли вы пили воды и двигались сегодня. Тело благодарно откликается на простые вещи.",
    "advice":  "Сделайте одно маленькое дело, которое вы постоянно откладываете. Это изменит день.",
}


# ============================================
# МЕНСТРУАЛЬНЫЙ ЦИКЛ — профиль + напоминания
# ============================================
async def _is_registered_user(user_id: int) -> bool:
    """Возвращает True, если у пользователя есть email (зарегистрирован)."""
    if not user_id or user_id <= 0 or db is None:
        return False
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT 1 FROM fredi_users WHERE user_id = $1 AND email IS NOT NULL LIMIT 1",
                int(user_id),
            )
            return row is not None
    except Exception as e:
        logger.warning(f"_is_registered_user({user_id}) failed: {e}")
        return False


def _next_period_date(last_period: date, cycle_length: int, today: Optional[date] = None) -> date:
    """Первая дата next_period_date > today, исходя из last_period + N*cycle."""
    if today is None:
        today = date.today()
    nxt = last_period
    while nxt <= today:
        nxt = nxt + timedelta(days=cycle_length)
    return nxt


@app.post("/api/cycle/profile")
async def cycle_profile_upsert(request: Request):
    """Сохраняет/обновляет профиль цикла пользователя.

    Включать уведомления разрешено только зарегистрированным пользователям
    (у которых есть email). Для анонимных — notifications_enabled всегда False.
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    try:
        uid = int(payload.get("user_id") or 0)
    except Exception:
        uid = 0
    if uid <= 0:
        return {"success": False, "error": "user_id is required"}

    last_period_str = (payload.get("last_period_date") or "").strip()
    try:
        last_period = datetime.strptime(last_period_str, "%Y-%m-%d").date()
    except Exception:
        return {"success": False, "error": "last_period_date must be YYYY-MM-DD"}

    today = date.today()
    if last_period > today:
        return {"success": False, "error": "last_period_date cannot be in the future"}
    if (today - last_period).days > 400:
        return {"success": False, "error": "last_period_date too old (>400 days)"}

    try:
        cycle_length = int(payload.get("cycle_length") or 28)
        period_length = int(payload.get("period_length") or 5)
        advance_days = int(payload.get("advance_days") or 2)
    except Exception:
        return {"success": False, "error": "cycle_length / period_length / advance_days must be integers"}

    if not (20 <= cycle_length <= 45):
        return {"success": False, "error": "cycle_length must be 20..45"}
    if not (1 <= period_length <= 10):
        return {"success": False, "error": "period_length must be 1..10"}
    if not (0 <= advance_days <= 7):
        return {"success": False, "error": "advance_days must be 0..7"}

    notifications_requested = bool(payload.get("notifications_enabled"))
    notifications_enabled = False
    if notifications_requested:
        registered = await _is_registered_user(uid)
        if not registered:
            return {"success": False, "error": "not_authenticated",
                    "message": "Уведомления доступны только зарегистрированным пользователям"}
        notifications_enabled = True

    try:
        async with db.get_connection() as conn:
            await conn.execute(
                """
                INSERT INTO fredi_cycle_profiles
                    (user_id, last_period_date, cycle_length, period_length,
                     notifications_enabled, advance_days, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, NOW())
                ON CONFLICT (user_id) DO UPDATE SET
                    last_period_date = EXCLUDED.last_period_date,
                    cycle_length     = EXCLUDED.cycle_length,
                    period_length    = EXCLUDED.period_length,
                    notifications_enabled = EXCLUDED.notifications_enabled,
                    advance_days     = EXCLUDED.advance_days,
                    updated_at       = NOW()
                """,
                uid, last_period, cycle_length, period_length, notifications_enabled, advance_days,
            )
    except Exception as e:
        logger.error(f"cycle_profile_upsert failed: {e}")
        return {"success": False, "error": f"db_error: {e}"}

    nxt = _next_period_date(last_period, cycle_length, today)
    return {
        "success": True,
        "profile": {
            "user_id": uid,
            "last_period_date": last_period.isoformat(),
            "cycle_length": cycle_length,
            "period_length": period_length,
            "notifications_enabled": notifications_enabled,
            "advance_days": advance_days,
            "next_period_date": nxt.isoformat(),
            "days_until_next": (nxt - today).days,
        },
    }


@app.get("/api/cycle/profile")
async def cycle_profile_get(user_id: int):
    """Возвращает текущий профиль цикла + прогноз следующей даты."""
    if not user_id or user_id <= 0:
        return {"success": False, "error": "user_id is required"}
    try:
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                """
                SELECT last_period_date, cycle_length, period_length,
                       notifications_enabled, advance_days, updated_at
                  FROM fredi_cycle_profiles WHERE user_id = $1
                """,
                int(user_id),
            )
    except Exception as e:
        logger.error(f"cycle_profile_get failed: {e}")
        return {"success": False, "error": f"db_error: {e}"}

    if not row:
        return {"success": True, "profile": None}
    today = date.today()
    nxt = _next_period_date(row["last_period_date"], row["cycle_length"], today)
    return {
        "success": True,
        "profile": {
            "user_id": int(user_id),
            "last_period_date": row["last_period_date"].isoformat(),
            "cycle_length": row["cycle_length"],
            "period_length": row["period_length"],
            "notifications_enabled": bool(row["notifications_enabled"]),
            "advance_days": row["advance_days"],
            "next_period_date": nxt.isoformat(),
            "days_until_next": (nxt - today).days,
        },
    }


@app.delete("/api/cycle/profile")
async def cycle_profile_delete(request: Request):
    """Удаляет профиль цикла пользователя."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    try:
        uid = int(payload.get("user_id") or 0)
    except Exception:
        uid = 0
    if uid <= 0:
        return {"success": False, "error": "user_id is required"}
    try:
        async with db.get_connection() as conn:
            await conn.execute("DELETE FROM fredi_cycle_profiles WHERE user_id = $1", uid)
    except Exception as e:
        logger.error(f"cycle_profile_delete failed: {e}")
        return {"success": False, "error": f"db_error: {e}"}
    return {"success": True}


async def cycle_reminders_scheduler():
    """Раз в час проверяет пользователей с включёнными напоминаниями и
    добавляет запись в fredi_notifications, если до следующей менструации
    осталось ровно advance_days (и для этого цикла ещё не уведомляли).

    Уведомление появится на вкладке «Уведомления» в разделе «Сообщения»,
    счётчик непрочитанных обновится автоматически.
    """
    logger.info("🩸 Cycle reminders scheduler запущен")
    await asyncio.sleep(120)  # даём приложению прогреться после старта

    while True:
        try:
            await asyncio.sleep(3600)  # раз в час
            if db is None:
                continue

            today = date.today()
            async with db.get_connection() as conn:
                # Берём только зарегистрированных (есть email) и с включёнными уведомлениями.
                rows = await conn.fetch(
                    """
                    SELECT cp.user_id, cp.last_period_date, cp.cycle_length,
                           cp.advance_days, cp.last_notified_cycle_start
                      FROM fredi_cycle_profiles cp
                      JOIN fredi_users u ON u.user_id = cp.user_id
                     WHERE cp.notifications_enabled = TRUE
                       AND u.email IS NOT NULL
                       AND u.is_active IS NOT FALSE
                    """
                )

            sent = 0
            for r in rows:
                try:
                    nxt = _next_period_date(r["last_period_date"], r["cycle_length"], today)
                    days_until = (nxt - today).days
                    # Уведомляем когда до цикла осталось ровно advance_days, и этот цикл
                    # ещё не фиксировался в last_notified_cycle_start.
                    if days_until != r["advance_days"]:
                        continue
                    last_notified = r["last_notified_cycle_start"]
                    if last_notified is not None and last_notified >= nxt:
                        continue

                    days_word = "день" if days_until == 1 else ("дня" if 2 <= days_until <= 4 else "дней")
                    if days_until == 0:
                        title = "🩸 Сегодня ожидается цикл"
                        body  = "По вашим данным, сегодня может начаться менструация. Подготовьтесь заранее."
                    elif days_until == 1:
                        title = "🩸 Цикл начнётся завтра"
                        body  = "По вашим данным, завтра может начаться менструация. Подготовьтесь заранее."
                    else:
                        title = f"🩸 Цикл через {days_until} {days_word}"
                        body  = f"По вашим данным, менструация ожидается через {days_until} {days_word}. Самое время замедлиться и позаботиться о себе."

                    await _push_notification(
                        int(r["user_id"]),
                        "cycle_reminder",
                        title,
                        body,
                        {"next_period_date": nxt.isoformat(), "days_until": days_until},
                    )

                    async with db.get_connection() as conn:
                        await conn.execute(
                            "UPDATE fredi_cycle_profiles SET last_notified_cycle_start = $1 WHERE user_id = $2",
                            nxt, int(r["user_id"]),
                        )
                    sent += 1
                except Exception as e:
                    logger.warning(f"cycle reminder for user {r.get('user_id')} failed: {e}")

            if sent:
                logger.info(f"🩸 Cycle reminders sent: {sent}")
        except Exception as e:
            logger.error(f"cycle_reminders_scheduler outer error: {e}")
            await asyncio.sleep(300)


# ============================================
# ЭЗОТЕРИКА — серверные события аналитики (fire-and-forget)
# ============================================
async def _esoterica_track(user_id, event: str, data: Optional[dict] = None):
    """Тонкая обёртка над analytics.log_server_event, без падений, если
    user_id отсутствует или сам модуль аналитики ещё не инициализирован."""
    try:
        uid = int(user_id) if user_id else 0
    except Exception:
        uid = 0
    if uid <= 0:
        return
    try:
        from analytics_routes import log_server_event  # type: ignore
        await log_server_event(uid, event, data or {})
    except Exception as e:
        logger.debug(f"esoterica analytics track({event}) failed: {e}")


# ============================================
# НАТАЛЬНАЯ КАРТА
# ============================================
# Использует immanuel-python (MIT) поверх Swiss Ephemeris.
# Lazy-import: если библиотека не установлена, эндпоинты вернут 503,
# а приложение продолжит работать.
_IMMANUEL_LOAD_ERROR: Optional[str] = None
try:
    from immanuel import charts as _immanuel_charts  # type: ignore
except Exception as _e:
    _immanuel_charts = None
    _IMMANUEL_LOAD_ERROR = f"{type(_e).__name__}: {_e}"

_ZODIAC_EN_TO_RU = {
    "aries": "Овен", "taurus": "Телец", "gemini": "Близнецы", "cancer": "Рак",
    "leo": "Лев", "virgo": "Дева", "libra": "Весы", "scorpio": "Скорпион",
    "sagittarius": "Стрелец", "capricorn": "Козерог", "aquarius": "Водолей", "pisces": "Рыбы",
}
_OBJECT_EN_TO_RU = {
    "Sun": "Солнце", "Moon": "Луна", "Mercury": "Меркурий", "Venus": "Венера",
    "Mars": "Марс", "Jupiter": "Юпитер", "Saturn": "Сатурн", "Uranus": "Уран",
    "Neptune": "Нептун", "Pluto": "Плутон", "True North Node": "Северный узел",
    "North Node": "Северный узел", "South Node": "Южный узел",
    "Chiron": "Хирон", "Ascendant": "Асцендент", "ASC": "Асцендент",
    "Midheaven": "MC", "MC": "MC", "Descendant": "Десцендент", "DC": "Десцендент",
    "Imum Coeli": "IC", "IC": "IC",
}
_ASPECT_EN_TO_RU = {
    "Conjunction": "соединение", "Opposition": "оппозиция",
    "Trine": "тригон", "Square": "квадрат", "Sextile": "секстиль",
    "Quincunx": "квинконс", "Semisquare": "полуквадрат", "Sesquiquadrate": "полутораквадрат",
    "Quintile": "квинтиль", "Biquintile": "биквинтиль",
}


def _ru_sign(value: str) -> str:
    if not value:
        return ""
    key = str(value).strip().lower()
    return _ZODIAC_EN_TO_RU.get(key, str(value))


def _ru_object(value: str) -> str:
    if not value:
        return ""
    return _OBJECT_EN_TO_RU.get(str(value), str(value))


def _ru_aspect(value: str) -> str:
    if not value:
        return ""
    return _ASPECT_EN_TO_RU.get(str(value), str(value))


def _natal_serialize(natal) -> dict:
    """Преобразует объект immanuel.Natal в JSON-совместимую структуру.

    Мы защитно читаем атрибуты — у разных версий immanuel слегка отличаются
    имена. Поэтому используем getattr с fallback'ами и ловим ошибки.
    """
    out: dict = {"objects": [], "houses": [], "aspects": []}

    # ---- Subject / координаты ----
    try:
        subj = natal.native
        out["subject"] = {
            "date_time_local": str(getattr(subj, "date_time", "")),
            "latitude":  float(getattr(subj, "latitude", 0.0)) if hasattr(subj, "latitude") else None,
            "longitude": float(getattr(subj, "longitude", 0.0)) if hasattr(subj, "longitude") else None,
        }
    except Exception:
        out["subject"] = {}

    # ---- Планеты и точки ----
    objects = getattr(natal, "objects", None) or {}
    iterable = objects.values() if hasattr(objects, "values") else objects
    for obj in iterable:
        try:
            name_en = str(getattr(obj, "name", ""))
            sign_name = ""
            deg_in_sign = None
            sign_obj = getattr(obj, "sign", None)
            if sign_obj is not None:
                sign_name = str(getattr(sign_obj, "name", sign_obj))
            lon = getattr(obj, "longitude", None)
            if lon is not None:
                try:
                    raw = float(getattr(lon, "raw", lon))
                    deg_in_sign = round(raw % 30.0, 2)
                except Exception:
                    pass
            house_num = None
            house_obj = getattr(obj, "house", None)
            if house_obj is not None:
                house_num = getattr(house_obj, "number", None)
            retro = bool(getattr(obj, "retrograde", False))
            out["objects"].append({
                "name_en":  name_en,
                "name_ru":  _ru_object(name_en),
                "sign_en":  sign_name,
                "sign_ru":  _ru_sign(sign_name),
                "degree":   deg_in_sign,
                "house":    house_num,
                "retrograde": retro,
            })
        except Exception as e:
            logger.warning(f"natal serialize object failed: {e}")

    # ---- Дома ----
    houses = getattr(natal, "houses", None) or {}
    h_iter = houses.values() if hasattr(houses, "values") else houses
    for h in h_iter:
        try:
            sign_obj = getattr(h, "sign", None)
            sign_name = str(getattr(sign_obj, "name", sign_obj)) if sign_obj else ""
            lon = getattr(h, "longitude", None)
            deg_in_sign = None
            if lon is not None:
                try:
                    deg_in_sign = round(float(getattr(lon, "raw", lon)) % 30.0, 2)
                except Exception:
                    pass
            out["houses"].append({
                "number":  getattr(h, "number", None),
                "sign_en": sign_name,
                "sign_ru": _ru_sign(sign_name),
                "degree":  deg_in_sign,
            })
        except Exception as e:
            logger.warning(f"natal serialize house failed: {e}")

    # ---- Аспекты ----
    aspects = getattr(natal, "aspects", None) or []
    if hasattr(aspects, "values"):
        aspects = aspects.values()
    for a in aspects:
        try:
            asp_name = str(getattr(a, "aspect", getattr(a, "type", "")))
            active = getattr(a, "active_object", None) or getattr(a, "active", None)
            passive = getattr(a, "passive_object", None) or getattr(a, "passive", None)
            orb = getattr(a, "orb", None)
            out["aspects"].append({
                "aspect_en": asp_name,
                "aspect_ru": _ru_aspect(asp_name),
                "from_en":   str(getattr(active, "name", active or "")),
                "from_ru":   _ru_object(str(getattr(active, "name", active or ""))),
                "to_en":     str(getattr(passive, "name", passive or "")),
                "to_ru":     _ru_object(str(getattr(passive, "name", passive or ""))),
                "orb":       round(float(orb), 2) if orb is not None else None,
            })
        except Exception as e:
            logger.warning(f"natal serialize aspect failed: {e}")

    return out


@app.post("/api/natal/chart")
async def api_natal_chart(request: Request):
    """Расчёт натальной карты через immanuel-python (Swiss Ephemeris).

    Request JSON:
      {"date_time": "1990-01-01 12:00",  # local naive
       "latitude": 55.7558,
       "longitude": 37.6173}
    """
    if _immanuel_charts is None:
        return {"success": False, "error": f"immanuel недоступен: {_IMMANUEL_LOAD_ERROR or 'не установлен'}"}
    try:
        data = await request.json()
    except Exception:
        data = {}
    date_time = (data.get("date_time") or "").strip()
    try:
        latitude = float(data.get("latitude"))
        longitude = float(data.get("longitude"))
    except (TypeError, ValueError):
        return {"success": False, "error": "latitude/longitude must be numbers"}
    if not date_time:
        return {"success": False, "error": "date_time is required (format: 'YYYY-MM-DD HH:MM')"}

    Subject = getattr(_immanuel_charts, "Subject", None)
    Natal = getattr(_immanuel_charts, "Natal", None)
    if Subject is None or Natal is None:
        return {"success": False, "error": "immanuel.charts.Subject / Natal не найден"}

    def _build():
        return Natal(Subject(date_time=date_time, latitude=latitude, longitude=longitude))

    try:
        # Swiss Ephemeris считает синхронно и не быстро. В async-эндпойнте
        # прямой вызов держал событийный цикл, и пока строилась одна карта,
        # сервер не отвечал никому: 3 сентября в аналитике за тот же час
        # набралось 332 ошибки 504 на /api/chats, /api/notifications и
        # /api/meter/can-send — соседних запросах, ни при чём не виноватых.
        # Считаем в потоке и с потолком по времени: лучше честная ошибка
        # на одной карте, чем повисший на минуту сервер для всех.
        natal = await asyncio.wait_for(asyncio.to_thread(_build), timeout=25)
    except asyncio.TimeoutError:
        logger.error("immanuel natal chart build timed out (25s)")
        return {"success": False, "error": "Расчёт занял слишком долго. Попробуйте ещё раз."}
    except Exception as e:
        logger.error(f"immanuel natal chart build failed: {e}")
        return {"success": False, "error": f"{type(e).__name__}: {e}"}

    chart_data = await asyncio.to_thread(_natal_serialize, natal)
    chart_data["success"] = True
    chart_data["subject"]["date_time_local"] = date_time
    chart_data["subject"]["latitude"] = latitude
    chart_data["subject"]["longitude"] = longitude
    return chart_data


@app.post("/api/natal/interpret")
async def api_natal_interpret(request: Request):
    """AI-интерпретация натальной карты через DeepSeek. Кэш 24ч в Redis."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    chart = data.get("chart") or {}
    question = (data.get("question") or "").strip()
    user_id = data.get("user_id")

    if not isinstance(chart, dict) or not chart.get("objects"):
        return {"success": False, "error": "chart must include 'objects' list"}

    # --- Кэш-ключ по компактному снимку карты ---
    compact_objs = sorted([
        (o.get("name_en"), o.get("sign_en"), o.get("degree"), o.get("house"), bool(o.get("retrograde")))
        for o in chart.get("objects", []) if o.get("name_en")
    ])
    cache_payload = json.dumps(
        {"objs": compact_objs, "q": question},
        sort_keys=True, ensure_ascii=False,
    )
    cache_hash = hashlib.sha1(cache_payload.encode("utf-8")).hexdigest()[:16]
    cache_key = f"natal:{cache_hash}"

    if cache:
        try:
            cached = await cache.get(cache_key)
            if cached:
                await _esoterica_track(user_id, "natal_interpreted_server", {"cached": True})
                return {"success": True, "interpretation": cached, "cached": True}
        except Exception as e:
            logger.warning(f"natal cache get failed: {e}")

    # --- Собираем промпт ---
    obj_lines = []
    for o in chart.get("objects", []):
        name = o.get("name_ru") or o.get("name_en") or "?"
        sign = o.get("sign_ru") or o.get("sign_en") or "?"
        deg = o.get("degree")
        house = o.get("house")
        retro = " (R)" if o.get("retrograde") else ""
        deg_s = f"{deg:.0f}°" if isinstance(deg, (int, float)) else ""
        house_s = f", дом {house}" if house else ""
        obj_lines.append(f"• {name}: {sign} {deg_s}{house_s}{retro}")

    asp_lines = []
    for a in (chart.get("aspects") or [])[:15]:
        left = a.get("from_ru") or a.get("from_en")
        right = a.get("to_ru") or a.get("to_en")
        asp = a.get("aspect_ru") or a.get("aspect_en")
        orb = a.get("orb")
        orb_s = f" (орб {orb:.1f}°)" if isinstance(orb, (int, float)) else ""
        asp_lines.append(f"• {left} {asp} {right}{orb_s}")

    system_prompt = (
        "Ты — Фреди, мягкий психолог-астролог. Говоришь современным русским "
        "языком, без эзотерического жаргона. Читаешь натальную карту как "
        "психологический портрет: опишешь ресурсы, зоны роста и повторяющиеся "
        "темы. Обращение на «вы». Без медицинских/финансовых советов, без запугивания."
    )
    user_parts = ["Натальная карта человека.", "Положения планет и точек:"]
    user_parts.append("\n".join(obj_lines) if obj_lines else "(нет данных)")
    if asp_lines:
        user_parts.append("Основные аспекты:")
        user_parts.append("\n".join(asp_lines))
    if question:
        user_parts.append(f"Вопрос пользователя: «{question}»")
    user_parts.append(
        "Напиши тёплое и конкретное прочтение: "
        "4–6 абзацев. 1-й — общая картина личности. "
        "2-й — эмоциональный профиль (Луна, Венера). "
        "3-й — интеллект и коммуникация (Меркурий, Марс). "
        "4-й — дом, карьера, долгосрочные темы (Сатурн, MC, 10-й дом). "
        "5-й — 1–2 практических совета с опорой на ресурсы карты."
    )
    user_prompt = "\n\n".join(user_parts)

    interpretation = None
    try:
        interpretation = await ai_service._call_deepseek(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=1100,
            temperature=0.75,
        )
        if interpretation:
            interpretation = interpretation.strip()
    except Exception as e:
        logger.error(f"natal DeepSeek failed: {e}")

    if not interpretation:
        return {
            "success": True,
            "interpretation": (
                "Не удалось получить AI-интерпретацию прямо сейчас. "
                "Позиции планет и дома уже рассчитаны — посмотрите, что вас "
                "больше всего заинтересовало, и вернитесь чуть позже."
            ),
            "cached": False,
            "fallback": True,
        }

    if cache:
        try:
            await cache.set(cache_key, interpretation, ttl=86400)
        except Exception as e:
            logger.warning(f"natal cache set failed: {e}")

    await _esoterica_track(user_id, "natal_interpreted_server", {"cached": False})
    return {"success": True, "interpretation": interpretation, "cached": False}


# ============================================
# ТАРО
# ============================================
_TAROT_SPREAD_POSITIONS = {
    "day": [
        "Карта дня",
    ],
    "three": [
        "Прошлое",
        "Настоящее",
        "Будущее",
    ],
    "celtic": [
        "1. Настоящее — текущая ситуация",
        "2. Препятствие — что мешает или бросает вызов",
        "3. Подсознание — скрытые мотивы, корень вопроса",
        "4. Прошлое — что привело к текущей точке",
        "5. Сознание — надежды, цели, к чему стремитесь",
        "6. Ближайшее будущее — что ждёт в ближайшее время",
        "7. Вы сами — ваше отношение, ресурс",
        "8. Окружение — влияние близких и обстоятельств",
        "9. Надежды и страхи — двойственные ожидания",
        "10. Итог — вероятный исход",
    ],
}


@app.post("/api/tarot/interpret")
async def api_tarot_interpret(request: Request):
    """Интерпретирует расклад Таро через DeepSeek. Кэш 1 час в Redis.

    Request JSON:
    {
      "spread_type": "day" | "three" | "celtic",
      "cards": [{"id": "m00", "name": "Шут", "reversed": false}, ...],
      "question": "необязательный вопрос пользователя",
      "user_id": 123        # опционально
    }

    Response: {"success": true, "interpretation": "...", "cached": bool}
    """
    try:
        data = await request.json()
    except Exception:
        data = {}

    spread_type = (data.get("spread_type") or "day").strip().lower()
    cards = data.get("cards") or []
    question = (data.get("question") or "").strip()
    user_id = data.get("user_id")

    if spread_type not in _TAROT_SPREAD_POSITIONS:
        return {"success": False, "error": f"unknown spread_type: {spread_type!r}"}
    if not isinstance(cards, list) or not cards:
        return {"success": False, "error": "cards must be non-empty list"}

    positions = _TAROT_SPREAD_POSITIONS[spread_type]
    if len(cards) != len(positions):
        return {"success": False, "error": f"spread {spread_type} expects {len(positions)} cards, got {len(cards)}"}

    # Нормализуем карты и формируем кэш-ключ
    norm_cards = []
    for i, c in enumerate(cards):
        if not isinstance(c, dict):
            return {"success": False, "error": f"card #{i} is not an object"}
        norm_cards.append({
            "id":   str(c.get("id") or ""),
            "name": str(c.get("name") or c.get("id") or ""),
            "reversed": bool(c.get("reversed")),
        })

    cache_payload = json.dumps(
        {"spread": spread_type, "cards": norm_cards, "q": question},
        sort_keys=True, ensure_ascii=False,
    )
    cache_hash = hashlib.sha1(cache_payload.encode("utf-8")).hexdigest()[:16]
    cache_key = f"tarot:{spread_type}:{cache_hash}"

    # 1. Пробуем кэш (1 час)
    if cache:
        try:
            cached = await cache.get(cache_key)
            if cached:
                await _esoterica_track(user_id, "tarot_interpreted_server",
                                       {"spread_type": spread_type, "cached": True})
                return {"success": True, "interpretation": cached, "cached": True}
        except Exception as e:
            logger.warning(f"tarot cache get failed: {e}")

    # 2. Собираем промпт для DeepSeek
    lines = []
    for pos, card in zip(positions, norm_cards):
        orient = "перевёрнутая" if card["reversed"] else "прямая"
        lines.append(f"• {pos}: {card['name']} ({orient})")
    cards_block = "\n".join(lines)

    system_prompt = (
        "Ты — Фреди, мягкий таролог-психолог. Говоришь на современном русском "
        "языке, без эзотерического жаргона и штампов. Читаешь расклад как "
        "целое: видишь связь между картами, учитываешь их позиции, отмечаешь "
        "перевёрнутые. Пишешь живо, по делу, обращение на «вы». "
        "Не даёшь медицинских/финансовых советов и не запугиваешь — карты "
        "показывают возможности, а не приговор."
    )

    user_prompt_parts = [f"Расклад: {spread_type}.", f"Карты и позиции:\n{cards_block}"]
    if question:
        user_prompt_parts.append(f"Вопрос пользователя: «{question}»")
    else:
        user_prompt_parts.append("Вопрос не задан — дайте общее прочтение.")

    if spread_type == "day":
        user_prompt_parts.append(
            "Напишите короткую интерпретацию карты дня: 2–3 абзаца. "
            "Первый — суть карты здесь и сейчас. Второй — на что обратить внимание. "
            "Третий — мягкая практическая рекомендация."
        )
    elif spread_type == "three":
        user_prompt_parts.append(
            "Дайте прочтение расклада «Прошлое — Настоящее — Будущее» как единое "
            "повествование (3–4 абзаца): что каждая карта значит в своей позиции, "
            "и общая траектория, которую они показывают."
        )
    else:  # celtic
        user_prompt_parts.append(
            "Дайте прочтение Кельтского креста (4–6 абзацев): сначала трактуйте "
            "каждую позицию кратко, затем общий вывод по всему раскладу — "
            "что важнее всего, на что обратить внимание, итоговая динамика."
        )

    user_prompt = "\n\n".join(user_prompt_parts)

    interpretation = None
    try:
        interpretation = await ai_service._call_deepseek(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=900,
            temperature=0.75,
        )
        if interpretation:
            interpretation = interpretation.strip()
    except Exception as e:
        logger.error(f"tarot DeepSeek failed ({spread_type}): {e}")

    if not interpretation:
        return {
            "success": True,
            "interpretation": (
                "Не удалось получить AI-интерпретацию прямо сейчас. "
                "Посмотрите на выпавшие карты и их позиции — что отзывается в вас "
                "первым ощущением? Часто именно интуитивный ответ и есть подсказка."
            ),
            "cached": False,
            "fallback": True,
        }

    # 3. Кэшируем на 1 час
    if cache:
        try:
            await cache.set(cache_key, interpretation, ttl=3600)
        except Exception as e:
            logger.warning(f"tarot cache set failed: {e}")

    await _esoterica_track(user_id, "tarot_interpreted_server",
                           {"spread_type": spread_type, "cached": False})
    return {"success": True, "interpretation": interpretation, "cached": False}


@app.post("/api/horoscope")
async def api_horoscope(request: Request):
    """Возвращает гороскоп на сегодня для знака/категории. Кэш 24 ч в Redis.

    Request JSON: {"sign": "leo", "category": "general"}
    Response:     {"success": true, "sign": "leo", "category": "general",
                   "date": "2026-04-21", "text": "...", "cached": false}
    """
    try:
        data = await request.json()
    except Exception:
        data = {}
    sign = (data.get("sign") or "").strip().lower()
    category = (data.get("category") or "general").strip().lower()
    user_id = data.get("user_id")

    if sign not in _ZODIAC_RU:
        return {"success": False, "error": f"unknown sign: {sign!r}"}
    if category not in _HOROSCOPE_CATEGORIES:
        category = "general"

    today = date.today().isoformat()
    cache_key = f"horoscope:{sign}:{category}:{today}"

    # 1. Пробуем кэш
    if cache:
        try:
            cached = await cache.get(cache_key)
            if cached:
                await _esoterica_track(user_id, "horoscope_generated_server",
                                       {"sign": sign, "category": category, "cached": True})
                return {"success": True, "sign": sign, "category": category,
                        "date": today, "text": cached, "cached": True}
        except Exception as e:
            logger.warning(f"horoscope cache get failed: {e}")

    # 2. Генерируем через DeepSeek
    cat_ru, cat_hint = _HOROSCOPE_CATEGORIES[category]
    sign_ru = _ZODIAC_RU[sign]
    system_prompt = (
        "Ты — астролог с мягкой психологической подачей. Пишешь короткие, "
        "конкретные гороскопы на современном русском языке. Без штампов "
        "и эзотерического жаргона. 2–3 живых предложения, обращение на «вы»."
    )
    user_prompt = (
        f"Напиши {cat_ru} на сегодня ({today}) для знака {sign_ru}.\n"
        f"Контекст темы: {cat_hint}\n"
        f"Верни только текст гороскопа, без заголовков, списков и эмодзи."
    )

    text = None
    try:
        text = await ai_service._call_deepseek(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=220,
            temperature=0.8,
        )
        if text:
            text = text.strip().strip('"').strip("«»")
    except Exception as e:
        logger.error(f"horoscope DeepSeek failed for {sign}/{category}: {e}")

    if not text:
        text = _FALLBACK_HOROSCOPE.get(category, _FALLBACK_HOROSCOPE["general"])
        await _esoterica_track(user_id, "horoscope_generated_server",
                               {"sign": sign, "category": category, "cached": False, "fallback": True})
        return {"success": True, "sign": sign, "category": category,
                "date": today, "text": text, "cached": False, "fallback": True}

    # 3. Кэшируем на 24 часа
    if cache:
        try:
            await cache.set(cache_key, text, ttl=86400)
        except Exception as e:
            logger.warning(f"horoscope cache set failed: {e}")

    await _esoterica_track(user_id, "horoscope_generated_server",
                           {"sign": sign, "category": category, "cached": False})
    return {"success": True, "sign": sign, "category": category,
            "date": today, "text": text, "cached": False}


if __name__ != "__main__":
    # Храним сильную ссылку на фоновую задачу — иначе GC может её
    # уничтожить на рестарте и в логи летит
    # «Task was destroyed but it is pending!».
    _lifespan_bg_task = None
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            _lifespan_bg_task = asyncio.create_task(
                _force_lifespan(), name="fredi-force-lifespan"
            )
        else:
            loop.run_until_complete(_force_lifespan())
    except RuntimeError:
        asyncio.run(_force_lifespan())

application = app
