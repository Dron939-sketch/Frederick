"""
vk_routes.py — Привязка VK-профилей к юзерам Фреди (Фаза 1) + парс (Фаза 2) + признаки (Фаза 3).
"""

import json
import logging
import os
import re
from typing import Optional, Dict, Any, List

from fastapi import HTTPException, Header, Body, UploadFile, File, Form

logger = logging.getLogger(__name__)


def _check_admin(token: Optional[str]):
    expected = (os.environ.get("ADMIN_TOKEN") or "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail={"error": "admin_disabled",
                    "message": "Админ-эндпоинты выключены: задайте ADMIN_TOKEN в env"},
        )
    if not token or token != expected:
        raise HTTPException(status_code=401, detail={"error": "unauthorized"})


_VK_URL_RE = re.compile(
    r"""^
        (?:https?://)?
        (?:[a-z0-9.-]*\.)?vk\.
        (?:com|ru)/
        (?P<rest>[^/?#]+)
        (?:[/?#].*)?
    $""",
    re.IGNORECASE | re.VERBOSE,
)
_NUMERIC_RE = re.compile(r"^\d{1,12}$")
_ID_RE = re.compile(r"^id(\d{1,12})$", re.IGNORECASE)
_SCREEN_RE = re.compile(r"^[a-z][a-z0-9._]{2,31}$", re.IGNORECASE)


def _parse_vk_input(raw: str):
    if not raw or not isinstance(raw, str):
        raise HTTPException(status_code=400, detail={"error": "vk_id_required"})
    s = raw.strip()
    if not s:
        raise HTTPException(status_code=400, detail={"error": "vk_id_required"})
    if _NUMERIC_RE.match(s):
        return int(s), None
    m = _ID_RE.match(s)
    if m:
        return int(m.group(1)), None
    m = _VK_URL_RE.match(s)
    if m:
        rest = m.group("rest")
        m2 = _ID_RE.match(rest)
        if m2:
            return int(m2.group(1)), None
        if _NUMERIC_RE.match(rest):
            return int(rest), None
        if _SCREEN_RE.match(rest):
            return None, rest.lower()
        raise HTTPException(status_code=400, detail={"error": "vk_id_invalid", "input": s})
    if _SCREEN_RE.match(s):
        return None, s.lower()
    raise HTTPException(status_code=400, detail={"error": "vk_id_invalid", "input": s})


def _row_to_dict(r):
    return {
        "user_id": r["user_id"],
        "vk_id": r["vk_id"],
        "vk_screen_name": r["vk_screen_name"],
        "notes": r["notes"] or "",
        "linked_at": r["linked_at"].isoformat() if r["linked_at"] else None,
        "parsed_at": r["parsed_at"].isoformat() if r["parsed_at"] else None,
        "user_name": r["user_name"] or "",
    }


def register_vk_routes(app, db):
    """Регистрирует /api/admin/vk/* и возвращает init-функцию для таблицы."""

    async def init_vk_table():
        async with db.get_connection() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_vk_profiles (
                    user_id        BIGINT PRIMARY KEY
                                   REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                    vk_id          BIGINT,
                    vk_screen_name TEXT,
                    notes          TEXT DEFAULT '',
                    vk_data        JSONB,
                    archetype_id   INT,
                    linked_at      TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                    parsed_at      TIMESTAMP WITH TIME ZONE,
                    CONSTRAINT fredi_vk_profiles_id_or_screen
                        CHECK (vk_id IS NOT NULL OR vk_screen_name IS NOT NULL)
                )
            """)
            # Phase 3: «слепок признаков» от DeepSeek + время последнего извлечения.
            try:
                await conn.execute(
                    "ALTER TABLE fredi_vk_profiles ADD COLUMN IF NOT EXISTS features JSONB"
                )
                await conn.execute(
                    "ALTER TABLE fredi_vk_profiles "
                    "ADD COLUMN IF NOT EXISTS features_extracted_at TIMESTAMP WITH TIME ZONE"
                )
            except Exception as e:
                logger.warning(f"features column migration skipped: {e}")
            await conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_fredi_vk_profiles_vk_id "
                "ON fredi_vk_profiles(vk_id) WHERE vk_id IS NOT NULL"
            )
            await conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_fredi_vk_profiles_screen "
                "ON fredi_vk_profiles(vk_screen_name) WHERE vk_screen_name IS NOT NULL"
            )
            # Phase 4: «близнецы» — кандидаты на outreach.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_vk_candidates (
                    id BIGSERIAL PRIMARY KEY,
                    source_user_id BIGINT NOT NULL
                        REFERENCES fredi_users(user_id) ON DELETE CASCADE,
                    candidate_vk_id BIGINT NOT NULL,
                    candidate_data JSONB,
                    match_score INT NOT NULL DEFAULT 0,
                    matched_groups JSONB DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'new',
                    notes TEXT DEFAULT '',
                    found_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                    contacted_at TIMESTAMP WITH TIME ZONE,
                    UNIQUE(source_user_id, candidate_vk_id)
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fredi_vk_candidates_source "
                "ON fredi_vk_candidates(source_user_id, match_score DESC)"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fredi_vk_candidates_status "
                "ON fredi_vk_candidates(status)"
            )
            # Phase 7: re-rank by post topic similarity (quality_score 0..100).
            try:
                await conn.execute(
                    "ALTER TABLE fredi_vk_candidates "
                    "ADD COLUMN IF NOT EXISTS quality_score INT"
                )
                await conn.execute(
                    "ALTER TABLE fredi_vk_candidates "
                    "ADD COLUMN IF NOT EXISTS quality_reasoning TEXT"
                )
                await conn.execute(
                    "ALTER TABLE fredi_vk_candidates "
                    "ADD COLUMN IF NOT EXISTS quality_signals JSONB"
                )
                await conn.execute(
                    "ALTER TABLE fredi_vk_candidates "
                    "ADD COLUMN IF NOT EXISTS quality_at TIMESTAMP WITH TIME ZONE"
                )
            except Exception as e:
                logger.warning(f"quality columns migration skipped: {e}")
            # Phase 8: глобальный лог контактов (антиспам + воронка).
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_vk_contacted_log (
                    id BIGSERIAL PRIMARY KEY,
                    vk_id BIGINT NOT NULL,
                    source_user_id BIGINT
                        REFERENCES fredi_users(user_id) ON DELETE SET NULL,
                    candidate_id BIGINT,
                    message TEXT,
                    contacted_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                    response_at TIMESTAMP WITH TIME ZONE,
                    response_text TEXT,
                    notes TEXT
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fredi_vk_contacted_log_vk_id "
                "ON fredi_vk_contacted_log(vk_id, contacted_at DESC)"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fredi_vk_contacted_log_source "
                "ON fredi_vk_contacted_log(source_user_id, contacted_at DESC)"
            )
            # Phase 5A: черновик сообщения и метаданные генерации.
            try:
                await conn.execute(
                    "ALTER TABLE fredi_vk_candidates "
                    "ADD COLUMN IF NOT EXISTS draft_message TEXT"
                )
                await conn.execute(
                    "ALTER TABLE fredi_vk_candidates "
                    "ADD COLUMN IF NOT EXISTS draft_alternatives JSONB"
                )
                await conn.execute(
                    "ALTER TABLE fredi_vk_candidates "
                    "ADD COLUMN IF NOT EXISTS draft_meta JSONB"
                )
                await conn.execute(
                    "ALTER TABLE fredi_vk_candidates "
                    "ADD COLUMN IF NOT EXISTS draft_generated_at TIMESTAMP WITH TIME ZONE"
                )
            except Exception as e:
                logger.warning(f"draft columns migration skipped: {e}")

            # Phase 9: per-phrase performance + override storage для
            # самокоррекции фраз поиска по проблеме.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_vk_phrase_perf (
                    category TEXT NOT NULL,
                    phrase   TEXT NOT NULL,
                    times_used         INTEGER NOT NULL DEFAULT 0,
                    posts_seen         INTEGER NOT NULL DEFAULT 0,
                    candidates_yielded INTEGER NOT NULL DEFAULT 0,
                    drafts_made        INTEGER NOT NULL DEFAULT 0,
                    last_used_at       TIMESTAMPTZ,
                    PRIMARY KEY (category, phrase)
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_vk_phrase_overrides (
                    category    TEXT PRIMARY KEY,
                    phrases     JSONB NOT NULL,
                    suggested_by TEXT,
                    updated_at  TIMESTAMPTZ DEFAULT NOW()
                )
            """)

            # Phase 10: лог использований VK-анализа из dashboard.
            # Бесплатный лимит — 2 успешных анализа на user_id (lifetime).
            # С активной подпиской — без лимита.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_vk_analysis_usage (
                    id BIGSERIAL PRIMARY KEY,
                    user_id   BIGINT NOT NULL,
                    vk_target TEXT,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vk_analysis_usage_user "
                "ON fredi_vk_analysis_usage(user_id, created_at DESC)"
            )

            # Phase 11: кеш персонализированных mirror-pitch'ей по vk_id.
            # 4 LLM-вызова на рыбака (~$0.05) — повторно не платим.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_vk_mirror_pitches (
                    vk_id        BIGINT PRIMARY KEY,
                    message      TEXT NOT NULL,
                    vk_url       TEXT,
                    vk_chat_url  TEXT,
                    full_name    TEXT,
                    category     TEXT,
                    created_at   TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            # Миграция: голосовой скрипт (отдельный текст для TTS, дополняет message).
            await conn.execute(
                "ALTER TABLE fredi_vk_mirror_pitches "
                "ADD COLUMN IF NOT EXISTS voice_script TEXT"
            )

            # Phase 12: пометки «кому отправляли» — защита от повторной
            # рассылки. Оператор сам жмёт «отметить отправленным» в UI
            # после реальной отправки в VK.
            # status: sent | replied | converted | declined (расширяемо).
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS fredi_vk_b2b_outreach (
                    vk_id     BIGINT PRIMARY KEY,
                    status    TEXT NOT NULL DEFAULT 'sent',
                    note      TEXT,
                    category  TEXT,
                    marked_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vk_b2b_outreach_marked "
                "ON fredi_vk_b2b_outreach(marked_at DESC)"
            )

        # Phase 13: очередь авто-аутрича (parse-all → queue → process-one).
        # Таблица fredi_vk_outreach_queue с UNIQUE(vk_id) для защиты
        # от повторов и индексом по (status, added_at) для воркера.
        try:
            from services.vk_outreach_queue import init_outreach_queue_table
            await init_outreach_queue_table(db)
        except Exception as e:
            logger.warning(f"outreach_queue table init skipped: {e}")

        logger.info("VK profiles + candidates + phrase + outreach-queue tables ready (phase 13)")

    @app.get("/api/admin/vk/links")
    async def vk_list_links(
        limit: int = 100,
        offset: int = 0,
        search: str = "",
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        lim = max(1, min(int(limit), 500))
        off = max(0, int(offset))
        q = (search or "").strip()
        async with db.get_connection() as conn:
            base = (
                "SELECT p.user_id, p.vk_id, p.vk_screen_name, p.notes, "
                "p.linked_at, p.parsed_at, "
                "COALESCE(c.name, u.first_name, u.username, '') AS user_name "
                "FROM fredi_vk_profiles p "
                "LEFT JOIN fredi_users u ON u.user_id = p.user_id "
                "LEFT JOIN fredi_user_contexts c ON c.user_id = p.user_id"
            )
            args = []
            where = ""
            if q:
                where = (
                    " WHERE CAST(p.user_id AS TEXT) ILIKE $1 "
                    "OR CAST(p.vk_id AS TEXT) ILIKE $1 "
                    "OR p.vk_screen_name ILIKE $1 "
                    "OR COALESCE(c.name, u.first_name, u.username, '') ILIKE $1"
                )
                args.append(f"%{q}%")
            args_page = args + [lim, off]
            ph_lim = f"${len(args)+1}"
            ph_off = f"${len(args)+2}"
            rows = await conn.fetch(
                base + where + f" ORDER BY p.linked_at DESC LIMIT {ph_lim} OFFSET {ph_off}",
                *args_page,
            )
            total = await conn.fetchval(
                "SELECT COUNT(*) FROM fredi_vk_profiles p "
                "LEFT JOIN fredi_users u ON u.user_id = p.user_id "
                "LEFT JOIN fredi_user_contexts c ON c.user_id = p.user_id" + where,
                *args,
            )
        return {"total": total or 0, "items": [_row_to_dict(r) for r in rows]}

    @app.post("/api/admin/vk/links")
    async def vk_create_link(payload: dict, x_admin_token: Optional[str] = Header(default=None)):
        _check_admin(x_admin_token)
        try:
            user_id = int(payload.get("user_id"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"error": "user_id_required"})
        if user_id <= 0:
            raise HTTPException(status_code=400, detail={"error": "user_id_invalid"})
        vk_id, screen = _parse_vk_input(payload.get("vk", ""))
        notes = (payload.get("notes") or "").strip()[:500]
        async with db.get_connection() as conn:
            exists = await conn.fetchval("SELECT 1 FROM fredi_users WHERE user_id = $1", user_id)
            if not exists:
                raise HTTPException(status_code=404, detail={"error": "user_not_found", "user_id": user_id})
            try:
                await conn.execute(
                    "INSERT INTO fredi_vk_profiles (user_id, vk_id, vk_screen_name, notes) "
                    "VALUES ($1, $2, $3, $4) "
                    "ON CONFLICT (user_id) DO UPDATE SET "
                    "vk_id = EXCLUDED.vk_id, vk_screen_name = EXCLUDED.vk_screen_name, "
                    "notes = EXCLUDED.notes, linked_at = NOW()",
                    user_id, vk_id, screen, notes,
                )
            except Exception as e:
                msg = str(e)
                if "uq_fredi_vk_profiles_vk_id" in msg or "uq_fredi_vk_profiles_screen" in msg:
                    raise HTTPException(status_code=409, detail={"error": "vk_already_linked",
                                                                  "message": "Этот VK уже привязан к другому user_id"})
                logger.error(f"vk link insert failed: {e}")
                raise HTTPException(status_code=500, detail={"error": "internal"})
            row = await conn.fetchrow(
                "SELECT p.user_id, p.vk_id, p.vk_screen_name, p.notes, p.linked_at, p.parsed_at, "
                "COALESCE(c.name, u.first_name, u.username, '') AS user_name "
                "FROM fredi_vk_profiles p "
                "LEFT JOIN fredi_users u ON u.user_id = p.user_id "
                "LEFT JOIN fredi_user_contexts c ON c.user_id = p.user_id "
                "WHERE p.user_id = $1", user_id,
            )
        return _row_to_dict(row)

    @app.patch("/api/admin/vk/links/{user_id}")
    async def vk_update_link(user_id: int, payload: dict, x_admin_token: Optional[str] = Header(default=None)):
        _check_admin(x_admin_token)
        sets, args = [], []
        if "vk" in payload:
            vk_id, screen = _parse_vk_input(payload.get("vk", ""))
            args.append(vk_id); sets.append(f"vk_id = ${len(args)}")
            args.append(screen); sets.append(f"vk_screen_name = ${len(args)}")
        if "notes" in payload:
            args.append((payload.get("notes") or "").strip()[:500])
            sets.append(f"notes = ${len(args)}")
        if not sets:
            raise HTTPException(status_code=400, detail={"error": "nothing_to_update"})
        args.append(int(user_id))
        async with db.get_connection() as conn:
            try:
                res = await conn.execute(
                    f"UPDATE fredi_vk_profiles SET {', '.join(sets)} WHERE user_id = ${len(args)}",
                    *args,
                )
            except Exception as e:
                msg = str(e)
                if "uq_fredi_vk_profiles_vk_id" in msg or "uq_fredi_vk_profiles_screen" in msg:
                    raise HTTPException(status_code=409, detail={"error": "vk_already_linked"})
                logger.error(f"vk patch failed: {e}")
                raise HTTPException(status_code=500, detail={"error": "internal"})
            if res.endswith(" 0"):
                raise HTTPException(status_code=404, detail={"error": "link_not_found"})
            row = await conn.fetchrow(
                "SELECT p.user_id, p.vk_id, p.vk_screen_name, p.notes, p.linked_at, p.parsed_at, "
                "COALESCE(c.name, u.first_name, u.username, '') AS user_name "
                "FROM fredi_vk_profiles p "
                "LEFT JOIN fredi_users u ON u.user_id = p.user_id "
                "LEFT JOIN fredi_user_contexts c ON c.user_id = p.user_id "
                "WHERE p.user_id = $1", int(user_id),
            )
        return _row_to_dict(row)

    @app.delete("/api/admin/vk/links/{user_id}")
    async def vk_delete_link(user_id: int, x_admin_token: Optional[str] = Header(default=None)):
        _check_admin(x_admin_token)
        async with db.get_connection() as conn:
            res = await conn.execute("DELETE FROM fredi_vk_profiles WHERE user_id = $1", int(user_id))
        if res.endswith(" 0"):
            raise HTTPException(status_code=404, detail={"error": "link_not_found"})
        return {"ok": True}

    @app.get("/api/admin/vk/users")
    async def vk_users_search(
        search: str = "",
        only_unlinked: bool = True,
        limit: int = 30,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        lim = max(1, min(int(limit), 100))
        q = (search or "").strip()
        where, args = [], []
        if only_unlinked:
            where.append("NOT EXISTS (SELECT 1 FROM fredi_vk_profiles p WHERE p.user_id = u.user_id)")
        if q:
            args.append(f"%{q}%")
            where.append(
                f"(CAST(u.user_id AS TEXT) ILIKE ${len(args)} "
                f"OR u.username ILIKE ${len(args)} "
                f"OR u.first_name ILIKE ${len(args)} "
                f"OR c.name ILIKE ${len(args)})"
            )
        sql = (
            "SELECT u.user_id, u.username, u.first_name, "
            "COALESCE(c.name, u.first_name, u.username, '') AS display_name, "
            "(SELECT m.content FROM fredi_messages m "
            " WHERE m.user_id = u.user_id AND m.role='user' "
            " ORDER BY m.id DESC LIMIT 1) AS last_message "
            "FROM fredi_users u "
            "LEFT JOIN fredi_user_contexts c ON c.user_id = u.user_id "
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        args.append(lim)
        sql += f" ORDER BY u.user_id DESC LIMIT ${len(args)}"
        async with db.get_connection() as conn:
            rows = await conn.fetch(sql, *args)
        return {"items": [{
            "user_id": r["user_id"],
            "username": r["username"] or "",
            "display_name": r["display_name"] or "",
            "last_message": (r["last_message"] or "")[:200],
        } for r in rows]}

    @app.get("/api/admin/vk/profile-summary/{user_id}")
    async def vk_profile_summary(
        user_id: int,
        msg_limit: int = 15,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        uid = int(user_id)
        msg_lim = max(1, min(int(msg_limit), 50))
        async with db.get_connection() as conn:
            user = await conn.fetchrow(
                "SELECT user_id, username, first_name, last_name, language_code, "
                "platform, profile, settings, created_at FROM fredi_users WHERE user_id = $1", uid,
            )
            if not user:
                raise HTTPException(status_code=404, detail={"error": "user_not_found"})
            ctx = await conn.fetchrow("SELECT * FROM fredi_user_contexts WHERE user_id = $1", uid)
            messages = await conn.fetch(
                "SELECT role, content, metadata, created_at FROM fredi_messages "
                "WHERE user_id = $1 ORDER BY id DESC LIMIT $2", uid, msg_lim,
            )
            vk_link = await conn.fetchrow(
                "SELECT vk_id, vk_screen_name, notes, linked_at, parsed_at, vk_data, "
                "       features, features_extracted_at "
                "FROM fredi_vk_profiles WHERE user_id = $1", uid,
            )
            user_msg_count = await conn.fetchval(
                "SELECT COUNT(*) FROM fredi_messages WHERE user_id = $1 AND role='user'", uid,
            ) or 0

        def _jb(v):
            if v is None:
                return None
            if isinstance(v, str):
                try:
                    return json.loads(v)
                except Exception:
                    return v
            return v

        profile = _jb(user["profile"]) or {}
        ctx_dict = {}
        if ctx is not None:
            ctx_dict = {k: _jb(ctx[k]) if k != "user_id" else ctx[k] for k in ctx.keys()}
        msgs_chron = list(messages); msgs_chron.reverse()

        # Phase 9: cross-session memory — отдадим топ-5 сводок прошлых сессий.
        session_summaries = []
        try:
            async with db.get_connection() as conn:
                srows = await conn.fetch(
                    "SELECT id, mode, method_code, started_at, ended_at, message_count, "
                    "       summary, key_facts, continuity_hooks, client_state_at_end, "
                    "       generated_at "
                    "FROM fredi_session_summaries WHERE user_id = $1 "
                    "ORDER BY ended_at DESC LIMIT 5",
                    uid,
                )
            for sr in srows:
                session_summaries.append({
                    "id": sr["id"],
                    "mode": sr["mode"],
                    "method_code": sr["method_code"],
                    "started_at": sr["started_at"].isoformat() if sr["started_at"] else None,
                    "ended_at": sr["ended_at"].isoformat() if sr["ended_at"] else None,
                    "message_count": sr["message_count"],
                    "summary": sr["summary"],
                    "key_facts": _jb(sr["key_facts"]) or {},
                    "continuity_hooks": _jb(sr["continuity_hooks"]) or [],
                    "client_state_at_end": sr["client_state_at_end"],
                    "generated_at": sr["generated_at"].isoformat() if sr["generated_at"] else None,
                })
        except Exception as e:
            # Таблица может ещё не быть создана — это не критично для остального ответа.
            logger.debug(f"session_summaries fetch skipped: {e}")

        return {
            "user_id": uid,
            "user": {
                "username": user["username"] or "",
                "first_name": user["first_name"] or "",
                "last_name": user["last_name"] or "",
                "language_code": user["language_code"] or "",
                "platform": user["platform"] or "",
                "created_at": user["created_at"].isoformat() if user["created_at"] else None,
            },
            "profile": profile,
            "context": ctx_dict,
            "messages": [{
                "role": m["role"], "content": m["content"],
                "metadata": _jb(m["metadata"]) or {},
                "created_at": m["created_at"].isoformat() if m["created_at"] else None,
            } for m in msgs_chron],
            "stats": {"user_msg_count": user_msg_count},
            "session_summaries": session_summaries,
            "vk": ({
                "vk_id": vk_link["vk_id"],
                "vk_screen_name": vk_link["vk_screen_name"],
                "notes": vk_link["notes"] or "",
                "linked_at": vk_link["linked_at"].isoformat() if vk_link["linked_at"] else None,
                "parsed_at": vk_link["parsed_at"].isoformat() if vk_link["parsed_at"] else None,
                "vk_data": _jb(vk_link["vk_data"]),
                "features": _jb(vk_link["features"]),
                "features_extracted_at": (
                    vk_link["features_extracted_at"].isoformat()
                    if vk_link["features_extracted_at"] else None
                ),
            } if vk_link else None),
        }

    @app.get("/api/admin/vk/stats")
    async def vk_stats(x_admin_token: Optional[str] = Header(default=None)):
        _check_admin(x_admin_token)
        async with db.get_connection() as conn:
            linked = await conn.fetchval("SELECT COUNT(*) FROM fredi_vk_profiles") or 0
            with_vk_id = await conn.fetchval("SELECT COUNT(*) FROM fredi_vk_profiles WHERE vk_id IS NOT NULL") or 0
            parsed = await conn.fetchval("SELECT COUNT(*) FROM fredi_vk_profiles WHERE parsed_at IS NOT NULL") or 0
            extracted = await conn.fetchval(
                "SELECT COUNT(*) FROM fredi_vk_profiles WHERE features IS NOT NULL"
            ) or 0
            total_users = await conn.fetchval("SELECT COUNT(*) FROM fredi_users") or 0
        return {
            "linked": linked, "with_vk_id": with_vk_id, "parsed": parsed,
            "extracted": extracted,
            "total_users": total_users,
            "coverage_pct": round((linked / total_users) * 100, 1) if total_users else 0,
        }

    @app.post("/api/admin/vk/parse/{user_id}")
    async def vk_parse_user(user_id: int, x_admin_token: Optional[str] = Header(default=None)):
        """«Копать» — выкачать публичные данные VK-страницы привязанного юзера."""
        _check_admin(x_admin_token)
        uid = int(user_id)
        async with db.get_connection() as conn:
            link = await conn.fetchrow(
                "SELECT vk_id, vk_screen_name FROM fredi_vk_profiles WHERE user_id = $1", uid,
            )
        if not link:
            raise HTTPException(status_code=404, detail={"error": "link_not_found"})
        try:
            from vk_parser import parse_user as _parse_user
        except Exception as e:
            logger.error(f"vk_parser import failed: {e}")
            raise HTTPException(status_code=500, detail={"error": "parser_unavailable",
                                                          "message": "Модуль vk_parser недоступен"})
        try:
            data = await _parse_user(vk_id=link["vk_id"], screen_name=link["vk_screen_name"])
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={"error": "vk_api_error", "message": str(e)})
        except ValueError as e:
            raise HTTPException(status_code=400, detail={"error": "bad_input", "message": str(e)})
        resolved_id = data.get("user", {}).get("id") if isinstance(data.get("user"), dict) else None
        async with db.get_connection() as conn:
            if resolved_id and not link["vk_id"]:
                try:
                    await conn.execute(
                        "UPDATE fredi_vk_profiles SET vk_id = $1, vk_data = $2::jsonb, parsed_at = NOW() "
                        "WHERE user_id = $3",
                        int(resolved_id), json.dumps(data, ensure_ascii=False), uid,
                    )
                except Exception as e:
                    if "uq_fredi_vk_profiles_vk_id" in str(e):
                        await conn.execute(
                            "UPDATE fredi_vk_profiles SET vk_data = $1::jsonb, parsed_at = NOW() "
                            "WHERE user_id = $2", json.dumps(data, ensure_ascii=False), uid,
                        )
                    else:
                        raise
            else:
                await conn.execute(
                    "UPDATE fredi_vk_profiles SET vk_data = $1::jsonb, parsed_at = NOW() WHERE user_id = $2",
                    json.dumps(data, ensure_ascii=False), uid,
                )
        u = data.get("user", {}) if isinstance(data.get("user"), dict) else {}
        wall = data.get("wall", {}) if isinstance(data.get("wall"), dict) else {}
        groups = data.get("groups", {}) if isinstance(data.get("groups"), dict) else {}
        return {
            "ok": True, "user_id": uid,
            "vk_id": resolved_id or link["vk_id"],
            "summary": {
                "name": (str(u.get("first_name") or "") + " " + str(u.get("last_name") or "")).strip(),
                "city": (u.get("city") or {}).get("title") if isinstance(u.get("city"), dict) else None,
                "is_closed": bool(u.get("is_closed")),
                "wall_posts": wall.get("count") if "count" in wall else (None if "error" in wall else 0),
                "wall_error": wall.get("error"),
                "groups_count": groups.get("count") if "count" in groups else (None if "error" in groups else 0),
                "groups_error": groups.get("error"),
            },
        }

    @app.post("/api/admin/vk/extract-features/{user_id}")
    async def vk_extract_features_endpoint(
        user_id: int,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """«Извлечь признаки» — DeepSeek-анализ собирательного образа + VK-данных.

        На вход берёт всё что есть в БД о юзере: профиль (тест), контекст,
        последние 30 user-сообщений, спарсенный VK. Шлёт в DeepSeek с
        промптом, который требует строгого JSON-слепка с ключевыми темами,
        marker-группами, marker-словами, демографией и стратегиями поиска
        близнецов. Кладёт результат в fredi_vk_profiles.features JSONB.
        """
        _check_admin(x_admin_token)
        uid = int(user_id)

        async with db.get_connection() as conn:
            link = await conn.fetchrow(
                "SELECT vk_id, vk_screen_name, vk_data, parsed_at "
                "FROM fredi_vk_profiles WHERE user_id = $1", uid,
            )
            if not link:
                raise HTTPException(status_code=404, detail={"error": "link_not_found"})
            if not link["parsed_at"]:
                raise HTTPException(status_code=409, detail={
                    "error": "not_parsed",
                    "message": "Сначала нажми «Копать», потом извлекай признаки",
                })
            user = await conn.fetchrow(
                "SELECT user_id, username, first_name, last_name, language_code, "
                "platform, profile FROM fredi_users WHERE user_id = $1", uid,
            )
            if not user:
                raise HTTPException(status_code=404, detail={"error": "user_not_found"})
            ctx = await conn.fetchrow("SELECT * FROM fredi_user_contexts WHERE user_id = $1", uid)
            # Берём больше сообщений чем в profile-summary — модели нужен материал.
            messages = await conn.fetch(
                "SELECT role, content, metadata, created_at FROM fredi_messages "
                "WHERE user_id = $1 ORDER BY id DESC LIMIT 30", uid,
            )

        def _jb(v):
            if v is None:
                return None
            if isinstance(v, str):
                try:
                    return json.loads(v)
                except Exception:
                    return v
            return v

        composite = {
            "user": {
                "username": user["username"] or "",
                "first_name": user["first_name"] or "",
                "last_name": user["last_name"] or "",
                "language_code": user["language_code"] or "",
                "platform": user["platform"] or "",
            },
            "profile": _jb(user["profile"]) or {},
            "context": (
                {k: _jb(ctx[k]) if k != "user_id" else ctx[k] for k in ctx.keys()}
                if ctx is not None else {}
            ),
            "messages": list(reversed([{
                "role": m["role"], "content": m["content"],
                "created_at": m["created_at"].isoformat() if m["created_at"] else None,
            } for m in messages])),
        }
        vk_data = _jb(link["vk_data"]) or {}

        try:
            from vk_feature_extractor import extract_features as _extract
        except Exception as e:
            logger.error(f"vk_feature_extractor import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "extractor_unavailable",
                "message": "Модуль vk_feature_extractor недоступен",
            })

        try:
            features = await _extract(composite, vk_data)
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={
                "error": "deepseek_error", "message": str(e),
            })

        async with db.get_connection() as conn:
            await conn.execute(
                "UPDATE fredi_vk_profiles "
                "SET features = $1::jsonb, features_extracted_at = NOW() "
                "WHERE user_id = $2",
                json.dumps(features, ensure_ascii=False), uid,
            )

        return {
            "ok": True,
            "user_id": uid,
            "features": features,
            "extracted_at_unix": None,  # фронт сам через features_extracted_at в profile-summary возьмёт
        }

    @app.post("/api/admin/vk/find-twins/{user_id}")
    async def vk_find_twins(
        user_id: int,
        max_groups: int = 3,
        max_candidates: int = 50,
        geo_scope: str = "auto",
        min_intersections: int = 3,
        re_rank: bool = False,
        quality_threshold: int = 60,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Найти «близнецов» в VK (Phase 7: двухэтапный поиск).

        Этап 1 (всегда): groups.getMembers + пересечение по marker_groups
          — min_intersections (default 3) — минимум групп пересечения
          — фильтр по demographics + geo_scope
          — сохранение в fredi_vk_candidates

        Этап 2 (опционально, re_rank=true): для каждого кандидата
          — wall.get(count=20) → DeepSeek сравнивает посты со слепком
          — quality_score 0..100, отсев по quality_threshold (default 60)
          — кандидаты ниже порога помечаются status='rejected'
          — стоит DeepSeek-токенов и rate-limit'а VK
        """
        _check_admin(x_admin_token)
        uid = int(user_id)
        max_groups = max(1, min(int(max_groups), 5))
        max_candidates = max(10, min(int(max_candidates), 200))
        min_int = max(1, min(int(min_intersections), 5))
        q_thr = max(0, min(int(quality_threshold), 100))

        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT vk_id, vk_screen_name, features "
                "FROM fredi_vk_profiles WHERE user_id = $1", uid,
            )
        if not row:
            raise HTTPException(status_code=404, detail={"error": "link_not_found"})
        if row["features"] is None:
            raise HTTPException(status_code=409, detail={
                "error": "no_features",
                "message": "Сначала «🧠 Признаки» — без слепка нечего искать",
            })

        features_raw = row["features"]
        features = (
            json.loads(features_raw) if isinstance(features_raw, str) else features_raw
        )
        seed_vk_id = row["vk_id"] or 0

        try:
            from vk_twin_finder import find_twins as _find_twins
        except Exception as e:
            logger.error(f"vk_twin_finder import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "twin_finder_unavailable",
                "message": "Модуль vk_twin_finder недоступен",
            })

        # Whitelist geo_scope; невалидные значения → "auto"
        gs = (geo_scope or "auto").strip().lower()
        if gs not in ("auto", "same_city", "russia", "worldwide"):
            gs = "auto"

        try:
            result = await _find_twins(
                seed_vk_id=int(seed_vk_id),
                features=features,
                max_groups_to_scan=max_groups,
                max_candidates=max_candidates,
                geo_scope=gs,
                min_intersections=min_int,
            )
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={"error": "vk_api_error", "message": str(e)})

        candidates = result.get("candidates") or []
        # Записываем кандидатов в БД (UPSERT). Сохраняем match_score, обновляем
        # candidate_data при повторном поиске — чтобы свежие данные ложились.
        if candidates:
            async with db.get_connection() as conn:
                for c in candidates:
                    cvk = int(c.get("vk_id") or 0)
                    if not cvk:
                        continue
                    await conn.execute(
                        "INSERT INTO fredi_vk_candidates "
                        "(source_user_id, candidate_vk_id, candidate_data, match_score, matched_groups, status) "
                        "VALUES ($1, $2, $3::jsonb, $4, $5::jsonb, 'new') "
                        "ON CONFLICT (source_user_id, candidate_vk_id) DO UPDATE SET "
                        "  candidate_data = EXCLUDED.candidate_data, "
                        "  match_score = GREATEST(fredi_vk_candidates.match_score, EXCLUDED.match_score), "
                        "  matched_groups = EXCLUDED.matched_groups",
                        uid, cvk,
                        json.dumps(c, ensure_ascii=False),
                        int(c.get("match_score") or 0),
                        json.dumps(c.get("matched_groups") or [], ensure_ascii=False),
                    )

        # Phase 7B: опциональный re-rank по постам через DeepSeek
        rerank_stats = None
        if re_rank and candidates:
            try:
                from vk_twin_reranker import (
                    fetch_candidate_wall as _fetch_wall,
                    rerank_candidate as _rerank,
                )
                import httpx as _httpx
            except Exception as e:
                logger.error(f"vk_twin_reranker import failed: {e}")
                raise HTTPException(status_code=500, detail={
                    "error": "reranker_unavailable",
                    "message": "Модуль vk_twin_reranker недоступен",
                })

            reranked: list = []
            failed_reranks = 0
            try:
                async with _httpx.AsyncClient() as _vk_client:
                    for c in candidates:
                        cvk = int(c.get("vk_id") or 0)
                        if not cvk:
                            continue
                        wall = await _fetch_wall(_vk_client, cvk)
                        try:
                            rr = await _rerank(features, c, wall)
                        except RuntimeError as _e:
                            logger.warning(f"rerank({cvk}) failed: {_e}")
                            failed_reranks += 1
                            continue
                        reranked.append((c, rr))
            except RuntimeError as e:
                raise HTTPException(status_code=502, detail={"error": "vk_api_error", "message": str(e)})

            # Сохраняем quality_* и переводим status
            async with db.get_connection() as conn:
                for c, rr in reranked:
                    cvk = int(c.get("vk_id") or 0)
                    score = int(rr.get("quality_score") or 0)
                    new_status = "rejected" if score < q_thr else "reviewed"
                    await conn.execute(
                        "UPDATE fredi_vk_candidates "
                        "SET quality_score = $1, quality_reasoning = $2, "
                        "    quality_signals = $3::jsonb, quality_at = NOW(), "
                        "    status = CASE WHEN status IN ('new','reviewed') THEN $4 ELSE status END "
                        "WHERE source_user_id = $5 AND candidate_vk_id = $6",
                        score,
                        rr.get("reasoning") or "",
                        json.dumps({
                            "matched": rr.get("matched_signals") or [],
                            "missing": rr.get("missing_signals") or [],
                        }, ensure_ascii=False),
                        new_status,
                        uid, cvk,
                    )
            rerank_stats = {
                "reranked": len(reranked),
                "failed": failed_reranks,
                "passed_threshold": sum(1 for _, rr in reranked if int(rr.get("quality_score") or 0) >= q_thr),
                "rejected_below_threshold": sum(1 for _, rr in reranked if int(rr.get("quality_score") or 0) < q_thr),
                "threshold": q_thr,
            }

        return {
            "ok": True,
            "user_id": uid,
            "stats": result.get("stats"),
            "groups_used": result.get("groups_used"),
            "demographics_used": result.get("demographics_used"),
            "note": result.get("note"),
            "rerank_stats": rerank_stats,
            "candidates_preview": candidates[:20],  # фронт сам подгрузит остальное через GET
        }

    @app.get("/api/admin/vk/candidates/{user_id}")
    async def vk_list_candidates(
        user_id: int,
        status: str = "",
        limit: int = 100,
        offset: int = 0,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Список найденных близнецов для конкретного source-юзера."""
        _check_admin(x_admin_token)
        uid = int(user_id)
        lim = max(1, min(int(limit), 500))
        off = max(0, int(offset))
        st = (status or "").strip()

        sql = (
            "SELECT id, candidate_vk_id, candidate_data, match_score, matched_groups, "
            "       status, notes, found_at, contacted_at, "
            "       draft_message, draft_alternatives, draft_meta, draft_generated_at, "
            "       quality_score, quality_reasoning, quality_signals, quality_at "
            "FROM fredi_vk_candidates WHERE source_user_id = $1 "
        )
        args: list = [uid]
        if st:
            args.append(st)
            sql += f" AND status = ${len(args)}"
        args.extend([lim, off])
        sql += (
            f" ORDER BY COALESCE(quality_score, -1) DESC, match_score DESC, found_at DESC "
            f"LIMIT ${len(args)-1} OFFSET ${len(args)}"
        )

        async with db.get_connection() as conn:
            rows = await conn.fetch(sql, *args)
            total = await conn.fetchval(
                "SELECT COUNT(*) FROM fredi_vk_candidates WHERE source_user_id = $1", uid,
            ) or 0

        def _jb(v):
            if v is None:
                return None
            if isinstance(v, str):
                try:
                    return json.loads(v)
                except Exception:
                    return v
            return v

        return {
            "total": total,
            "items": [{
                "id": r["id"],
                "vk_id": r["candidate_vk_id"],
                "data": _jb(r["candidate_data"]) or {},
                "match_score": r["match_score"],
                "matched_groups": _jb(r["matched_groups"]) or [],
                "status": r["status"],
                "notes": r["notes"] or "",
                "found_at": r["found_at"].isoformat() if r["found_at"] else None,
                "contacted_at": r["contacted_at"].isoformat() if r["contacted_at"] else None,
                "draft_message": r["draft_message"] or "",
                "draft_alternatives": _jb(r["draft_alternatives"]) or [],
                "draft_meta": _jb(r["draft_meta"]) or {},
                "draft_generated_at": (
                    r["draft_generated_at"].isoformat() if r["draft_generated_at"] else None
                ),
                "quality_score": r["quality_score"],
                "quality_reasoning": r["quality_reasoning"] or "",
                "quality_signals": _jb(r["quality_signals"]) or {},
                "quality_at": (
                    r["quality_at"].isoformat() if r["quality_at"] else None
                ),
            } for r in rows],
        }

    @app.patch("/api/admin/vk/candidates/{candidate_id}")
    async def vk_update_candidate(
        candidate_id: int,
        payload: dict,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Обновить статус и/или заметку кандидата."""
        _check_admin(x_admin_token)
        sets: list = []
        args: list = []
        if "status" in payload:
            allowed = {"new", "reviewed", "contacted", "responded", "rejected", "scheduled"}
            st = str(payload.get("status") or "").strip()
            if st not in allowed:
                raise HTTPException(status_code=400, detail={"error": "bad_status",
                                                              "allowed": sorted(allowed)})
            args.append(st); sets.append(f"status = ${len(args)}")
            if st == "contacted":
                sets.append("contacted_at = NOW()")
        if "notes" in payload:
            args.append(str(payload.get("notes") or "").strip()[:500])
            sets.append(f"notes = ${len(args)}")
        if not sets:
            raise HTTPException(status_code=400, detail={"error": "nothing_to_update"})
        args.append(int(candidate_id))
        new_status = payload.get("status") if "status" in payload else None
        async with db.get_connection() as conn:
            res = await conn.execute(
                f"UPDATE fredi_vk_candidates SET {', '.join(sets)} WHERE id = ${len(args)}",
                *args,
            )
            if res.endswith(" 0"):
                raise HTTPException(status_code=404, detail={"error": "candidate_not_found"})

            # Phase 8: при переводе в 'contacted' пишем в глобальный лог
            # (если ещё не писали для этого кандидата за последний час —
            # защита от двойного клика).
            if new_status == "contacted":
                row = await conn.fetchrow(
                    "SELECT candidate_vk_id, source_user_id, draft_message "
                    "FROM fredi_vk_candidates WHERE id = $1", int(candidate_id),
                )
                if row and row["candidate_vk_id"]:
                    recent = await conn.fetchval(
                        "SELECT 1 FROM fredi_vk_contacted_log "
                        "WHERE candidate_id = $1 AND contacted_at > NOW() - INTERVAL '1 hour'",
                        int(candidate_id),
                    )
                    if not recent:
                        await conn.execute(
                            "INSERT INTO fredi_vk_contacted_log "
                            "(vk_id, source_user_id, candidate_id, message) "
                            "VALUES ($1, $2, $3, $4)",
                            int(row["candidate_vk_id"]),
                            int(row["source_user_id"]) if row["source_user_id"] else None,
                            int(candidate_id),
                            (row["draft_message"] or "")[:2000],
                        )
        return {"ok": True, "id": int(candidate_id)}

    @app.post("/api/admin/vk/candidates/{candidate_id}/draft-message")
    async def vk_draft_message(
        candidate_id: int,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Phase 5A: сгенерировать черновик личного сообщения кандидату.

        Берёт features исходного source_user_id (что за проблематика) +
        candidate_data (имя, статус, общие группы), шлёт в DeepSeek через
        vk_outreach. Сохраняет черновик в fredi_vk_candidates.draft_message.

        НЕ отправляет — только генерит. Отправляет оператор вручную.
        """
        _check_admin(x_admin_token)
        cid = int(candidate_id)

        async with db.get_connection() as conn:
            cand = await conn.fetchrow(
                "SELECT id, source_user_id, candidate_vk_id, candidate_data, matched_groups "
                "FROM fredi_vk_candidates WHERE id = $1", cid,
            )
            if not cand:
                raise HTTPException(status_code=404, detail={"error": "candidate_not_found"})
            src = await conn.fetchrow(
                "SELECT features FROM fredi_vk_profiles WHERE user_id = $1",
                int(cand["source_user_id"]),
            )

        if not src or src["features"] is None:
            raise HTTPException(status_code=409, detail={
                "error": "no_features",
                "message": "У source-юзера нет features — сначала «🧠 Признаки»",
            })

        def _jb(v):
            if v is None:
                return None
            if isinstance(v, str):
                try:
                    return json.loads(v)
                except Exception:
                    return v
            return v

        features = _jb(src["features"]) or {}
        cand_payload = {
            "data": _jb(cand["candidate_data"]) or {},
            "matched_groups": _jb(cand["matched_groups"]) or [],
        }

        try:
            from vk_outreach import draft_message as _draft
        except Exception as e:
            logger.error(f"vk_outreach import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "outreach_unavailable",
                "message": "Модуль vk_outreach недоступен",
            })

        try:
            result = await _draft(features, cand_payload)
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={
                "error": "deepseek_error", "message": str(e),
            })

        draft = (result.get("draft") or "").strip()
        alts = result.get("alternatives") or []
        meta = {
            "reasoning": result.get("reasoning") or "",
            "hook_used": result.get("hook_used") or "",
            "pain_targeted": result.get("pain_targeted") or "",
            "_meta": result.get("_meta") or {},
        }

        # Phase 8: проверка cooldown — не писали ли уже этому VK ID
        # за последние 30 дней (хоть от другого source-юзера).
        cooldown_warning = None
        if cand["candidate_vk_id"]:
            async with db.get_connection() as conn:
                last = await conn.fetchrow(
                    "SELECT contacted_at, source_user_id, candidate_id "
                    "FROM fredi_vk_contacted_log "
                    "WHERE vk_id = $1 AND contacted_at > NOW() - INTERVAL '30 days' "
                    "ORDER BY contacted_at DESC LIMIT 1",
                    int(cand["candidate_vk_id"]),
                )
            if last:
                # Определяем сколько дней прошло
                from datetime import datetime, timezone
                now = datetime.now(timezone.utc)
                delta = now - last["contacted_at"].replace(tzinfo=timezone.utc) if last["contacted_at"].tzinfo is None else now - last["contacted_at"]
                days_ago = delta.days
                same_source = last["source_user_id"] == int(cand["source_user_id"])
                cooldown_warning = {
                    "days_ago": days_ago,
                    "same_source": same_source,
                    "previous_candidate_id": last["candidate_id"],
                    "message": (
                        f"⚠ Этому VK уже писали {days_ago} дн. назад"
                        + (" (тот же source-юзер)" if same_source else " (другой source-юзер)")
                        + ". Подумай дважды перед повторным контактом."
                    ),
                }

        async with db.get_connection() as conn:
            # При первой генерации статус new → reviewed (оператор посмотрел
            # черновик = просмотрел кандидата). Если уже > reviewed, не трогаем.
            await conn.execute(
                "UPDATE fredi_vk_candidates "
                "SET draft_message = $1, draft_alternatives = $2::jsonb, "
                "    draft_meta = $3::jsonb, draft_generated_at = NOW(), "
                "    status = CASE WHEN status = 'new' THEN 'reviewed' ELSE status END "
                "WHERE id = $4",
                draft,
                json.dumps(alts, ensure_ascii=False),
                json.dumps(meta, ensure_ascii=False),
                cid,
            )

        return {
            "ok": True,
            "candidate_id": cid,
            "candidate_vk_id": cand["candidate_vk_id"],
            "draft": draft,
            "alternatives": alts,
            "reasoning": meta["reasoning"],
            "hook_used": meta["hook_used"],
            "pain_targeted": meta["pain_targeted"],
            "vk_chat_url": f"https://vk.com/im?sel={cand['candidate_vk_id']}",
            "cooldown_warning": cooldown_warning,
        }

    # =========================================================
    # TTS для админа — озвучить любой текст в MP3.
    # Используется в UI «👥 Клиенты» для генерации голосового
    # варианта черновика VK-сообщения: оператор может приложить
    # mp3 к сообщению в VK для большего отклика.
    #
    # Защита: X-Admin-Token (ADMIN_TOKEN env). Rate-limit мягкий
    # (через slowapi), т.к. реальный потолок — кошелёк Fish Audio.
    # =========================================================
    @app.post("/api/admin/tts/synthesize")
    async def admin_tts_synthesize(
        body: dict = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        from fastapi.responses import Response as _FastResponse

        _check_admin(x_admin_token)
        text = (body.get("text") or "").strip()
        mode = (body.get("mode") or "psychologist").strip()
        voice_id = (body.get("voice_id") or "").strip() or None
        if not text:
            raise HTTPException(status_code=400, detail={
                "error": "empty_text",
                "message": "text обязателен и не может быть пустым",
            })
        # Жёсткий потолок — против случайного фуллстейт-дампа в TTS.
        # 4000 символов ≈ 4 минуты речи, дороже не пускаем.
        if len(text) > 4000:
            raise HTTPException(status_code=400, detail={
                "error": "text_too_long",
                "message": f"Максимум 4000 символов (сейчас {len(text)})",
            })

        try:
            from services.fish_audio_service import synthesize_fish_audio
        except Exception as e:
            logger.error(f"fish_audio import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "tts_unavailable",
                "message": "Fish Audio модуль недоступен",
            })

        audio = await synthesize_fish_audio(text, mode=mode, reference_id=voice_id)
        if not audio or len(audio) < 100:
            raise HTTPException(status_code=502, detail={
                "error": "tts_failed",
                "message": (
                    "Fish Audio вернул пустой ответ. Проверь FISH_AUDIO_API_KEY / "
                    "FISH_AUDIO_VOICE_ID и баланс на fish.audio."
                ),
            })

        logger.info(f"🔊 admin TTS ok: {len(text)} chars → {len(audio)} bytes mp3")
        # Возвращаем сырой MP3 — фронт сделает blob → audio/download/share.
        return _FastResponse(
            content=audio,
            media_type="audio/mpeg",
            headers={
                "Cache-Control": "no-store",
                # Подсказка фронту — длина в байтах, имя для скачивания
                # выбирает сам клиент через JS.
                "X-Audio-Bytes": str(len(audio)),
            },
        )

    # =========================================================
    # VK SEND VOICE — отправка нативного голосового сообщения
    # рыбаку прямо из админ-панели. Сначала голосовое (audio_message),
    # потом текст вдогонку. См. backend/vk_send_voice.py для деталей
    # pipeline (TTS → ffmpeg OGG/Opus → docs.* → messages.send).
    # =========================================================
    @app.get("/api/admin/vk/token-info")
    async def vk_token_info(
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Диагностика VK_SERVICE_TOKEN: user-token или service-token.
        Нужен user-token для отправки голосовых (messages.send + docs.*)."""
        _check_admin(x_admin_token)
        try:
            from vk_send_voice import _vk_token_info
            info = await _vk_token_info()
            return {"success": True, **info}
        except Exception as e:
            logger.error(f"vk_token_info failed: {e}")
            return {"success": False, "error": str(e)}

    @app.post("/api/admin/vk/send-voice")
    async def vk_send_voice(
        body: dict = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Отправить рыбаку голосовое + текст в личку.

        Body: {
          voice_text: str,    # текст для озвучки (без эмодзи/URL — желат.)
          vk_peer_id: int,    # vk_id рыбака (для лички = его user_id)
          text_followup: str?,# текст вдогонку (письмо целиком, опц.)
        }
        """
        _check_admin(x_admin_token)
        voice_text = (body.get("voice_text") or "").strip()
        text_followup = (body.get("text_followup") or "").strip()
        peer_raw = body.get("vk_peer_id") or body.get("peer_id") or 0
        try:
            peer_id = int(peer_raw)
        except (TypeError, ValueError):
            peer_id = 0
        if not voice_text:
            raise HTTPException(status_code=400, detail={
                "error": "empty_voice_text",
                "message": "voice_text обязателен",
            })
        if peer_id <= 0:
            raise HTTPException(status_code=400, detail={
                "error": "bad_peer_id",
                "message": "vk_peer_id должен быть положительным int",
            })
        # Жёсткий потолок длины — TTS дороже, голосовое >2 минут редко слушают.
        if len(voice_text) > 4000:
            raise HTTPException(status_code=400, detail={
                "error": "voice_text_too_long",
                "message": f"max 4000 символов (сейчас {len(voice_text)})",
            })

        try:
            from vk_send_voice import send_voice_message_to_vk
        except Exception as e:
            logger.error(f"vk_send_voice import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "module_unavailable", "message": str(e),
            })

        try:
            result = await send_voice_message_to_vk(
                voice_text=voice_text,
                vk_peer_id=peer_id,
                text_followup=text_followup or None,
            )
        except RuntimeError as e:
            # Понятные ошибки из pipeline (нет токена / TTS / ffmpeg / VK API).
            raise HTTPException(status_code=502, detail={
                "error": "send_failed",
                "message": str(e),
            })
        except Exception as e:
            logger.error(f"vk_send_voice unexpected: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "internal",
                "message": str(e),
            })

        return {"success": True, **result}

    # =========================================================
    # MAX SEND AUDIO — отправка MP3 в MAX-чат через Platform API.
    # Используется из admin-analytics.html (вкладка «🔊 Озвучка»):
    # после генерации TTS админ может одним кликом отправить голос
    # в конкретный MAX-чат (свой тестовый или юзера). Под капотом —
    # 3-этапный pipeline uploads → upload-file → messages.send с
    # attachment, см. backend/services/max_send_audio.py.
    # =========================================================
    @app.post("/api/admin/max/send-audio")
    async def admin_max_send_audio(
        audio: UploadFile = File(...),
        chat_id: int = Form(...),
        caption: str = Form(""),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        try:
            from services.max_send_audio import send_audio_to_max
        except Exception as e:
            logger.error(f"max_send_audio import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "max_module_unavailable", "message": str(e),
            })

        audio_bytes = await audio.read()
        if not audio_bytes or len(audio_bytes) < 100:
            raise HTTPException(status_code=400, detail={
                "error": "empty_audio",
                "message": "audio пуст или меньше 100 байт",
            })
        # Жёсткий потолок 10 МБ — MAX и так не примет больше,
        # лучше отсечь сразу с понятной ошибкой.
        if len(audio_bytes) > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail={
                "error": "audio_too_large",
                "message": f"max 10 MB (сейчас {len(audio_bytes)//1024} KB)",
            })

        try:
            result = await send_audio_to_max(
                chat_id=int(chat_id),
                audio_bytes=audio_bytes,
                audio_filename=audio.filename or "fredi-voice.mp3",
                caption=(caption or "").strip() or None,
            )
        except RuntimeError as e:
            # Понятные ошибки MAX API (нет токена / upload / messages.send)
            raise HTTPException(status_code=502, detail={
                "error": "max_send_failed", "message": str(e),
            })
        except Exception as e:
            logger.error(f"admin_max_send_audio unexpected: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "internal", "message": str(e),
            })

        return result

    @app.get("/api/admin/max/recent-chats")
    async def admin_max_recent_chats(
        limit: int = 20,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Список последних MAX-юзеров для удобного выбора получателя
        в TTS-вкладке. Берём из fredi_users тех, у кого есть привязка
        к MAX-каналу (platform или max_chat_id)."""
        _check_admin(x_admin_token)
        lim = max(1, min(int(limit), 100))
        items: List[Dict[str, Any]] = []
        try:
            async with db.get_connection() as conn:
                # Пробуем по полю max_chat_id если оно есть
                try:
                    rows = await conn.fetch(
                        "SELECT u.user_id, u.first_name, u.last_name, "
                        "       u.max_chat_id, u.created_at "
                        "FROM fredi_users u "
                        "WHERE u.max_chat_id IS NOT NULL "
                        "ORDER BY u.user_id DESC LIMIT $1",
                        lim,
                    )
                    for r in rows:
                        name = (r["first_name"] or "").strip()
                        if r["last_name"]:
                            name = (name + " " + r["last_name"]).strip()
                        items.append({
                            "user_id": r["user_id"],
                            "max_chat_id": int(r["max_chat_id"]),
                            "name": name or f"id{r['user_id']}",
                            "created_at": (
                                r["created_at"].isoformat() if r["created_at"] else None
                            ),
                        })
                except Exception:
                    # max_chat_id колонки нет — отдадим пустой список,
                    # UI всё равно даст ввести chat_id вручную.
                    pass
        except Exception as e:
            logger.warning(f"max recent-chats fetch skipped: {e}")
        return {"success": True, "items": items}

    # =========================================================
    # ПОИСК ПО ПРОБЛЕМЕ — альтернативный вход в воронку.
    # Не требует source-юзера Фреди: оператор выбирает категорию,
    # бэк тащит участников из тематических сообществ + фильтрует
    # по демографии. Кандидаты возвращаются транзитом, без записи
    # в fredi_vk_candidates (черновик и отметка «отправил» — отдельным
    # шагом, через драфт по категории, в следующей итерации).
    # =========================================================
    @app.get("/api/admin/vk/problem-categories")
    async def vk_problem_categories(
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Список доступных проблемных категорий для UI."""
        _check_admin(x_admin_token)
        try:
            from services.problem_categories import all_categories
        except Exception as e:
            logger.error(f"problem_categories import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "problem_categories_unavailable",
                "message": "Модуль problem_categories недоступен",
            })
        items = []
        for c in all_categories():
            items.append({
                "code": c["code"],
                "name_ru": c["name_ru"],
                "icon": c["icon"],
                "audience_brief": c.get("audience_brief", ""),
                "best_send_hours": c.get("best_send_hours") or [],
                "demographics": c.get("demographics") or {},
                "archetype_affinity": c.get("archetype_affinity") or [],
            })
        return {"success": True, "categories": items}

    @app.post("/api/admin/vk/search-by-problem")
    async def vk_search_by_problem(
        category: str,
        max_groups: int = 3,
        max_candidates: int = 10,
        members_per_group: int = 1000,
        geo_scope: str = "auto",
        rerank: bool = False,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Найти кандидатов по проблемной категории.

        Работает напрямую с VK API — `groups.getById` → `groups.getMembers` →
        фильтр по `category.demographics`. Не сохраняет в БД (транзитный
        результат для оператора). Возвращает список кандидатов с VK-ссылками.

        rerank=True: после эвристик прогоняет топ-30 через DeepSeek для
        финальной оценки «реально ли автор страдает от категории». Стоит
        одного DeepSeek-запроса (+несколько секунд + токены), но сильно
        улучшает качество выдачи на граничных случаях.
        """
        _check_admin(x_admin_token)
        max_groups = max(1, min(int(max_groups), 5))
        max_candidates = max(10, min(int(max_candidates), 200))
        members_per_group = max(100, min(int(members_per_group), 1000))

        try:
            from vk_problem_search import search_by_problem as _search
        except Exception as e:
            logger.error(f"vk_problem_search import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "problem_search_unavailable",
                "message": "Модуль vk_problem_search недоступен",
            })

        try:
            result = await _search(
                category_code=str(category),
                max_groups_to_scan=max_groups,
                members_per_group=members_per_group,
                max_candidates=max_candidates,
                geo_scope=str(geo_scope or "auto"),
                db=db,  # читаем phrase override + пишем phrase perf
                rerank=bool(rerank),
            )
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={
                "error": "vk_api_error", "message": str(e),
            })
        if not result.get("category"):
            raise HTTPException(status_code=400, detail={
                "error": "unknown_category",
                "message": f"Категория не найдена: {category}",
            })
        return {"success": True, **result}

    @app.post("/api/admin/vk/draft-by-problem")
    async def vk_draft_by_problem(
        body: Dict[str, Any] = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Сгенерить черновик для кандидата из поиска по проблеме.

        В отличие от твин-драфта, тут нет источника-Fredi-юзера. Поэтому
        строим синтетический source_features из категории
        (problem_categories.synthesize_features) и кормим существующий
        vk_outreach.draft_message — он пишет в нашем этичном регистре,
        с подтянутыми архетипными директивами.

        Тело запроса:
          {
            "category": "BURNOUT",
            "candidate": { vk_id, first_name, last_name, sex,
                           bdate, city, status, about, from_group: {...} }
          }
        Ответ — то же, что у обычного draft-message: draft, alternatives,
        reasoning, hook_used, pain_targeted.
        """
        _check_admin(x_admin_token)
        category = (body or {}).get("category")
        candidate = (body or {}).get("candidate")
        if not category or not isinstance(candidate, dict):
            raise HTTPException(status_code=400, detail={
                "error": "bad_request",
                "message": "category и candidate обязательны",
            })

        try:
            from services.problem_categories import synthesize_features
        except Exception as e:
            logger.error(f"problem_categories import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "problem_categories_unavailable", "message": str(e),
            })

        source_features = synthesize_features(str(category))
        if not source_features:
            raise HTTPException(status_code=400, detail={
                "error": "unknown_category",
                "message": f"Категория не найдена: {category}",
            })

        # Передаём from_group как matched_groups — copywriter использует
        # это как «нейтральный мостик» при формировании крючка.
        from_group = candidate.get("from_group") or {}
        cand_for_outreach = dict(candidate)
        if from_group and not cand_for_outreach.get("matched_groups"):
            cand_for_outreach["matched_groups"] = [{
                "id": from_group.get("id"),
                "name": from_group.get("name"),
            }]

        try:
            from vk_outreach import draft_message as _draft
        except Exception as e:
            logger.error(f"vk_outreach import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "outreach_unavailable", "message": str(e),
            })

        try:
            result = await _draft(source_features, cand_for_outreach)
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={
                "error": "deepseek_error", "message": str(e),
            })

        # +1 к drafts_made для фразы-источника кандидата. Это самый сильный
        # сигнал phrase-оптимизатору: «оператор счёл этого кандидата стоящим».
        # phrase берём из source_phrase кандидата (newsfeed) или из
        # triggering_comment.source_phrase (comment). Для group-кандидатов
        # фразы нет — пропускаем.
        try:
            phrase = (
                candidate.get("source_phrase")
                or (candidate.get("triggering_comment") or {}).get("source_phrase")
                or (candidate.get("triggering_post") or {}).get("source_phrase")
            )
            if phrase:
                from vk_phrase_optimizer import track_drafts_made
                await track_drafts_made(db, str(category), str(phrase))
        except Exception as _e:
            logger.debug(f"track_drafts_made failed: {_e}")

        return {
            "success": True,
            "category": category,
            "draft": result.get("draft", ""),
            "alternatives": result.get("alternatives") or [],
            "reasoning": result.get("reasoning") or "",
            "hook_used": result.get("hook_used") or "",
            "pain_targeted": result.get("pain_targeted") or "",
            "vk_chat_url": f"https://vk.com/im?sel={candidate.get('vk_id')}" if candidate.get("vk_id") else None,
        }

    # =========================================================
    # САМОКОРРЕКЦИЯ ФРАЗ (Phase 9)
    # =========================================================
    @app.post("/api/admin/vk/phrases/optimize")
    async def vk_phrases_optimize(
        category: str,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """DeepSeek анализирует перфоманс текущих фраз категории и
        предлагает: какие оставить, какие выкинуть, какие добавить."""
        _check_admin(x_admin_token)
        try:
            from vk_phrase_optimizer import optimize_phrases as _optimize
        except Exception as e:
            logger.error(f"vk_phrase_optimizer import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "phrase_optimizer_unavailable", "message": str(e),
            })
        try:
            result = await _optimize(db, str(category))
        except Exception as e:
            logger.error(f"phrase optimize failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "optimize_failed", "message": str(e),
            })
        if result.get("error") and result["error"] not in ("deepseek_error", "deepseek_unavailable"):
            raise HTTPException(status_code=400, detail=result)
        return {"success": True, **result}

    @app.post("/api/admin/vk/phrases/apply")
    async def vk_phrases_apply(
        body: Dict[str, Any] = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Применить набор фраз к категории — следующий поиск возьмёт их.
        Тело: {category, phrases: [...]}"""
        _check_admin(x_admin_token)
        category = (body or {}).get("category")
        phrases = (body or {}).get("phrases")
        if not category or not isinstance(phrases, list):
            raise HTTPException(status_code=400, detail={
                "error": "bad_request", "message": "category и phrases обязательны",
            })
        try:
            from vk_phrase_optimizer import save_override
            await save_override(
                db, str(category),
                [str(p) for p in phrases if str(p).strip()],
                suggested_by=str((body or {}).get("suggested_by") or "manual"),
            )
        except Exception as e:
            logger.error(f"phrase apply failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "apply_failed", "message": str(e),
            })
        return {"success": True, "category": category, "applied": len([p for p in phrases if str(p).strip()])}

    # =========================================================
    # B2C: глубокий анализ одной страницы по URL.
    # Транзитный режим (без БД), возвращает профиль + боль + 3 крючка.
    # =========================================================
    @app.post("/api/admin/vk/profile-analysis")
    async def vk_profile_analysis(
        body: Dict[str, Any] = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        url = (body or {}).get("url") or (body or {}).get("screen_name")
        with_pitch = bool((body or {}).get("with_pitch") or False)
        if not url:
            raise HTTPException(status_code=400, detail={
                "error": "bad_request",
                "message": "укажи url (vk.com/...) или screen_name",
            })
        try:
            from vk_b2c_analyzer import analyze_profile
        except Exception as e:
            logger.error(f"vk_b2c_analyzer import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "b2c_unavailable", "message": str(e),
            })
        try:
            result = await analyze_profile(str(url))
        except Exception as e:
            logger.error(f"profile_analysis failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "analysis_failed", "message": str(e),
            })
        if result.get("error"):
            raise HTTPException(status_code=400 if result["error"] in ("invalid_url", "no_user")
                                else 502, detail=result)

        # B2C режим с pitch: после анализа сразу генерим текст-обращение
        # (как в Mirror-pitch, но БЕЗ привязки к категории — универсальный
        # pitch с тремя плоскостями психологии) + голосовой скрипт.
        # Это 2 дополнительных LLM-вызова (~$0.01) — параллельно.
        if with_pitch:
            try:
                from vk_mirror_pitch import (
                    _compose_body, _llm_tail, _llm_voice_script,
                    compose_outbound_message,
                )
                import asyncio as _asyncio

                ub = (result.get("vk_data") or {}).get("user_basic") or {}
                first_name = (ub.get("first_name") or "").strip()
                last_name = (ub.get("last_name") or "").strip()
                full_name = " ".join(filter(None, [first_name, last_name])).strip()

                body_text = _compose_body(
                    result.get("profile") or {},
                    result.get("pain") or {},
                    result.get("hooks") or {},
                    full_name,
                    first_name=first_name,
                )

                # ===========================================================
                # ВЫБОР ИСХОДЯЩЕГО ТЕКСТА: используем САМЫЙ СИЛЬНЫЙ tier
                # из 4 слоёв собранной базы (compose_outbound_message).
                #
                #   tier=journey       — narrative_hook А→Б→С (сильнейший)
                #   tier=compensatory  — render_hook + точечный tool
                #   tier=skip          — НЕ отправляем (не-ЦА, нет signals)
                #
                # Это решает проблему «база богатая — сообщения слабые»:
                # раньше уходил LLM-копирайт игнорируя journey/signals.
                # ===========================================================
                outbound = compose_outbound_message(result, first_name, voice=False)
                outbound_voice = compose_outbound_message(result, first_name, voice=True)

                # voice_script через LLM остаётся как запасной вариант
                # (когда compose_outbound_message не дал voice — для skip).
                empty_cat: Dict[str, Any] = {}
                tail, voice_script = await _asyncio.gather(
                    _llm_tail(
                        empty_cat,
                        first_name or "коллега",
                        pain_summary=result.get("pain") or {},
                        profile_summary=result.get("profile") or {},
                    ),
                    _llm_voice_script(
                        result.get("profile") or {},
                        result.get("pain") or {},
                        empty_cat,
                        first_name,
                    ),
                )

                vk_id = ub.get("id")
                # SMART NAME для fallback-приветствия: VK даёт «Маникюр»
                # как first_name, реальное имя в last_name. Не пишем
                # «Привет, Маникюр!» — это business-страница, не имя.
                try:
                    from vk_mirror_pitch import _smart_first_name
                    greet = _smart_first_name(first_name, last_name).strip()
                except Exception:
                    greet = (first_name or "").strip()

                # Если outbound определил tier=journey/compensatory — берём
                # его готовый text (без greet_line, т.к. шаблон уже включает имя).
                # Если skip — fallback на старый «Привет + LLM tail» (хотя бы
                # что-то отправить, если оператор всё-таки решит).
                if outbound and outbound.get("tier") in ("journey", "compensatory"):
                    final_message = outbound.get("message", "")
                    final_voice = (
                        (outbound_voice or {}).get("message")
                        if outbound_voice and outbound_voice.get("tier") in ("journey", "compensatory")
                        else voice_script
                    )
                    pitch_tier = outbound.get("tier")
                    pitch_reason = outbound.get("tier_reason", "")
                    pitch_skip = False
                else:
                    # SKIP / fallback
                    greet_line = f"Привет, {greet}!\n\n" if greet else ""
                    final_message = greet_line + tail
                    final_voice = voice_script
                    pitch_tier = (outbound or {}).get("tier", "fallback")
                    pitch_reason = (outbound or {}).get("tier_reason", "no_outbound")
                    pitch_skip = bool((outbound or {}).get("skip"))

                result["pitch"] = {
                    "message": final_message,
                    "preview_full": body_text + "\n\n—\n\n" + (final_message or tail),
                    "voice_script": final_voice,
                    "full_name": full_name,
                    "vk_id": vk_id,
                    "vk_chat_url": f"https://vk.com/im?sel={vk_id}" if vk_id else "",
                    "tier": pitch_tier,
                    "tier_reason": pitch_reason,
                    "skip_recommended": pitch_skip,
                    "tool_recommended": (outbound or {}).get("tool_recommended"),
                }
            except Exception as e:
                logger.warning(f"B2C with_pitch generation failed: {e}")
                # Не валим весь analysis — pitch это опциональный bonus.
                result["pitch"] = None
                result["pitch_error"] = str(e)[:200]

        return {"success": True, **result}

    # =========================================================
    # USER-facing: VK-анализ из dashboard (модуль "Зеркало").
    # Бесплатный лимит: 2 анализа суммарно. Подписка — без лимита.
    # =========================================================

    FREE_ANALYSIS_LIMIT = 2

    async def _user_has_active_subscription(uid: int) -> bool:
        from datetime import datetime as _dt
        try:
            async with db.get_connection() as conn:
                sub = await conn.fetchrow(
                    "SELECT status, expires_at FROM fredi_subscriptions "
                    "WHERE user_id = $1 ORDER BY expires_at DESC LIMIT 1",
                    uid,
                )
        except Exception as e:
            logger.warning(f"vk-analyze sub check failed: {e}")
            return False
        if not sub:
            return False
        return bool(
            sub["status"] == "active"
            and sub["expires_at"]
            and sub["expires_at"] > _dt.utcnow()
        )

    async def _user_analysis_used(uid: int) -> int:
        try:
            async with db.get_connection() as conn:
                n = await conn.fetchval(
                    "SELECT COUNT(*) FROM fredi_vk_analysis_usage WHERE user_id = $1",
                    uid,
                )
            return int(n or 0)
        except Exception as e:
            logger.warning(f"vk-analyze usage count failed: {e}")
            return 0

    @app.get("/api/mirrors/vk-analyze/quota")
    async def vk_user_analyze_quota(user_id: int):
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"error": "user_id_invalid"})
        has_sub = await _user_has_active_subscription(uid)
        used = await _user_analysis_used(uid)
        return {
            "has_subscription": has_sub,
            "used": used,
            "limit": FREE_ANALYSIS_LIMIT,
            "remaining": None if has_sub else max(0, FREE_ANALYSIS_LIMIT - used),
        }

    @app.post("/api/mirrors/vk-analyze")
    async def vk_user_analyze(body: Dict[str, Any] = Body(...)):
        """Анализ VK-страницы для пользователя dashboard.

        Body: {user_id, url}.
        Бесплатно — 2 успешных анализа суммарно. Подписка снимает лимит.
        Неудачный анализ (invalid_url / vk_failed) лимит не тратит.
        """
        user_id = (body or {}).get("user_id")
        url = (body or {}).get("url") or (body or {}).get("screen_name") or ""
        if not user_id:
            raise HTTPException(status_code=400, detail={"error": "user_id_required"})
        if not url:
            raise HTTPException(status_code=400, detail={"error": "url_required"})
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"error": "user_id_invalid"})

        has_sub = await _user_has_active_subscription(uid)
        used = await _user_analysis_used(uid) if not has_sub else 0
        if not has_sub and used >= FREE_ANALYSIS_LIMIT:
            raise HTTPException(status_code=402, detail={
                "error": "paywall",
                "message": (
                    f"Бесплатный лимит — {FREE_ANALYSIS_LIMIT} анализа. "
                    "Оформи подписку для безлимита."
                ),
                "used": used,
                "limit": FREE_ANALYSIS_LIMIT,
                "has_subscription": False,
            })

        try:
            from vk_b2c_analyzer import analyze_profile
        except Exception as e:
            logger.error(f"vk_b2c_analyzer import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "analyzer_unavailable", "message": str(e),
            })

        try:
            result = await analyze_profile(str(url))
        except Exception as e:
            logger.error(f"user vk-analyze failed for user_id={uid}: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "analysis_failed", "message": str(e),
            })

        if result.get("error"):
            raise HTTPException(
                status_code=400 if result["error"] in ("invalid_url", "no_user") else 502,
                detail=result,
            )

        # Лимит тратится только на успешный анализ.
        try:
            async with db.get_connection() as conn:
                await conn.execute(
                    "INSERT INTO fredi_vk_analysis_usage (user_id, vk_target) "
                    "VALUES ($1, $2)",
                    uid, str(url)[:200],
                )
        except Exception as e:
            logger.warning(f"vk-analyze usage log failed for uid={uid}: {e}")

        new_used = used + 1 if not has_sub else None
        return {
            "success": True,
            "has_subscription": has_sub,
            "used": new_used,
            "limit": FREE_ANALYSIS_LIMIT if not has_sub else None,
            **result,
        }

    # =========================================================
    # USER-facing: BRAND VK-AUDIT (модуль «Бренд», таб «📊 Бренд»).
    # Привязка VK-страницы к юзеру + аудит в контексте архетипа.
    # Квота шарится с /api/mirrors/vk-analyze (fredi_vk_analysis_usage).
    # =========================================================

    def _resolve_screen(raw: str) -> str:
        """Нормализация любых вариантов VK-ссылки/имени → screen_name или idN.

        Принимает:
          • https://vk.com/example
          • http://vk.com/example/
          • vk.com/example?w=wall1_2
          • https://m.vk.com/example
          • https://www.vk.com/example
          • vk.ru/example
          • https://vk.com/id123456
          • https://vk.com/example#about
          • https://vk.com/example/photos
          • @example  (Telegram-style)
          • «example», "example"  (с кавычками)
          • просто example / id123456
          • с пробелами и переводами строк по краям
        """
        s = (raw or "").strip()
        if not s:
            return ""
        # Кавычки/скобки.
        s = s.strip("«»\"'() \t\n\r")
        # Удаляем @-префикс если есть.
        if s.startswith("@"):
            s = s[1:]
        # Отрезаем хеш-фрагмент и query.
        s = s.split("#", 1)[0]
        s = s.split("?", 1)[0]
        # Протокол.
        low = s.lower()
        if low.startswith("https://"):
            s = s[8:]
        elif low.startswith("http://"):
            s = s[7:]
        # Все варианты доменов VK.
        for prefix in ("www.vk.com/", "www.vk.ru/", "m.vk.com/", "m.vk.ru/", "vk.com/", "vk.ru/"):
            if s.lower().startswith(prefix):
                s = s[len(prefix):]
                break
        # Если остался слэш (юзер вставил vk.com/example/wall1_2),
        # берём только первый сегмент — это сам screen_name.
        if "/" in s:
            s = s.split("/", 1)[0]
        s = s.strip().rstrip("/")
        return s

    @app.post("/api/brand/vk-link")
    async def brand_vk_link_post(body: Dict[str, Any] = Body(...)):
        """Привязать VK-страницу к юзеру (или обновить).

        Body: {user_id, url}.
        Резолвит screen_name через VK users.get → vk_id.
        UPSERT в fredi_vk_profiles (PRIMARY KEY user_id).
        """
        user_id = (body or {}).get("user_id")
        url = ((body or {}).get("url") or "").strip()
        if not user_id:
            raise HTTPException(status_code=400, detail={"error": "user_id_required"})
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"error": "user_id_invalid"})
        if not url:
            raise HTTPException(status_code=400, detail={"error": "url_required"})

        sn = _resolve_screen(url)
        if not sn:
            raise HTTPException(status_code=400, detail={"error": "url_invalid"})

        # Резолвим vk_id через users.get.
        try:
            from vk_parser import _call
            import httpx as _httpx
            async with _httpx.AsyncClient() as client:
                resp = await _call(client, "users.get", {"user_ids": sn})
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={
                "error": "vk_api_error", "message": str(e),
            })
        except Exception as e:
            raise HTTPException(status_code=500, detail={
                "error": "vk_resolve_failed", "message": str(e),
            })

        if not isinstance(resp, list) or not resp:
            raise HTTPException(status_code=400, detail={
                "error": "vk_user_not_found", "message": f"Не нашёл VK-юзера: {sn}",
            })
        u = resp[0]
        vk_id = u.get("id")
        # screen_name VK не отдаёт в users.get без fields — но есть ли он в нашем ответе?
        vk_screen = sn  # сохраняем то, что юзер вбил (это и есть resolved screen)
        if not vk_id:
            raise HTTPException(status_code=400, detail={
                "error": "vk_user_not_found", "message": "VK не вернул id",
            })

        try:
            async with db.get_connection() as conn:
                async with conn.transaction():
                    # Обеспечить существование пользователя — иначе FK на
                    # fredi_users(user_id) уронит upsert (анонимные юзеры
                    # могут ещё не иметь строки в fredi_users).
                    await conn.execute(
                        "INSERT INTO fredi_users (user_id, created_at, updated_at) "
                        "VALUES ($1, NOW(), NOW()) ON CONFLICT (user_id) DO NOTHING",
                        uid,
                    )
                    # Takeover: если этот vk_id уже привязан к ДРУГОМУ
                    # user_id (юзер заходил с другого устройства/браузера
                    # с новым анонимным id) — отвязываем старую запись.
                    # Иначе уникальный индекс uq_fredi_vk_profiles_vk_id
                    # уронит INSERT с 500-ошибкой.
                    deleted = await conn.execute(
                        "DELETE FROM fredi_vk_profiles "
                        "WHERE vk_id = $1 AND user_id != $2",
                        int(vk_id), uid,
                    )
                    if deleted and deleted.startswith("DELETE ") and deleted != "DELETE 0":
                        logger.info(
                            f"brand vk-link: takeover vk_id={vk_id} "
                            f"from previous user (now linked to uid={uid})"
                        )
                    # Теперь основной UPSERT.
                    await conn.execute(
                        """
                        INSERT INTO fredi_vk_profiles (user_id, vk_id, vk_screen_name, linked_at)
                        VALUES ($1, $2, $3, NOW())
                        ON CONFLICT (user_id) DO UPDATE SET
                            vk_id = EXCLUDED.vk_id,
                            vk_screen_name = EXCLUDED.vk_screen_name,
                            linked_at = NOW()
                        """,
                        uid, int(vk_id), vk_screen[:128],
                    )
        except Exception as e:
            logger.error(f"brand vk-link upsert failed for uid={uid}: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "db_write_failed", "message": str(e),
            })

        return {
            "success": True,
            "vk_id": int(vk_id),
            "vk_screen_name": vk_screen,
            "vk_url": f"https://vk.com/{vk_screen}",
            "first_name": u.get("first_name") or "",
            "last_name": u.get("last_name") or "",
        }

    @app.get("/api/brand/vk-link")
    async def brand_vk_link_get(user_id: int):
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"error": "user_id_invalid"})
        async with db.get_connection() as conn:
            row = await conn.fetchrow(
                "SELECT vk_id, vk_screen_name, linked_at, parsed_at "
                "FROM fredi_vk_profiles WHERE user_id = $1",
                uid,
            )
        if not row or not row["vk_id"]:
            return {"has_link": False}
        sn = row["vk_screen_name"] or f"id{row['vk_id']}"
        return {
            "has_link": True,
            "vk_id": int(row["vk_id"]),
            "vk_screen_name": sn,
            "vk_url": f"https://vk.com/{sn}",
            "linked_at": row["linked_at"].isoformat() if row["linked_at"] else None,
            "parsed_at": row["parsed_at"].isoformat() if row["parsed_at"] else None,
        }

    @app.post("/api/brand/vk-audit")
    async def brand_vk_audit(body: Dict[str, Any] = Body(...)):
        """Аудит VK-канала юзера в контексте его архетипа.

        Body: {user_id, internal_archetype, target_archetype?, url?}.
        Если url не передан — берём привязанный из fredi_vk_profiles.
        Квота шарится с /api/mirrors/vk-analyze.
        """
        user_id = (body or {}).get("user_id")
        internal_arch = ((body or {}).get("internal_archetype") or "").strip()
        target_arch = ((body or {}).get("target_archetype") or "").strip()
        url_override = ((body or {}).get("url") or "").strip()

        if not user_id:
            raise HTTPException(status_code=400, detail={"error": "user_id_required"})
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"error": "user_id_invalid"})
        if not internal_arch:
            raise HTTPException(status_code=400, detail={
                "error": "internal_archetype_required",
                "message": "Сначала пройди психо-тест, чтобы определить твой внутренний архетип",
            })

        # Берём URL: либо переданный, либо из связки.
        url = url_override
        if not url:
            async with db.get_connection() as conn:
                row = await conn.fetchrow(
                    "SELECT vk_screen_name, vk_id FROM fredi_vk_profiles WHERE user_id = $1",
                    uid,
                )
            if not row or not (row["vk_screen_name"] or row["vk_id"]):
                raise HTTPException(status_code=400, detail={
                    "error": "vk_not_linked",
                    "message": "Сначала привяжи свою VK-страницу",
                })
            url = row["vk_screen_name"] or f"id{row['vk_id']}"

        # Квота (та же таблица fredi_vk_analysis_usage).
        has_sub = await _user_has_active_subscription(uid)
        used = await _user_analysis_used(uid) if not has_sub else 0
        if not has_sub and used >= FREE_ANALYSIS_LIMIT:
            raise HTTPException(status_code=402, detail={
                "error": "paywall",
                "message": (
                    f"Бесплатный лимит — {FREE_ANALYSIS_LIMIT} анализа. "
                    "Оформи подписку для безлимита."
                ),
                "used": used,
                "limit": FREE_ANALYSIS_LIMIT,
                "has_subscription": False,
            })

        try:
            from vk_brand_audit import run_audit
        except Exception as e:
            logger.error(f"vk_brand_audit import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "audit_unavailable", "message": str(e),
            })

        try:
            result = await run_audit(url, internal_arch, target_arch or None)
        except Exception as e:
            logger.error(f"brand vk-audit failed for uid={uid}: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "audit_failed", "message": str(e),
            })

        if result.get("error"):
            raise HTTPException(
                status_code=400 if result["error"] in (
                    "invalid_url", "no_user", "internal_archetype_required"
                ) else 502,
                detail=result,
            )

        # Списать слот квоты на успешный аудит.
        try:
            async with db.get_connection() as conn:
                await conn.execute(
                    "INSERT INTO fredi_vk_analysis_usage (user_id, vk_target) "
                    "VALUES ($1, $2)",
                    uid, str(url)[:200],
                )
        except Exception as e:
            logger.warning(f"brand vk-audit usage log failed: {e}")

        return {
            "success": True,
            "has_subscription": has_sub,
            "used": (used + 1) if not has_sub else None,
            "limit": FREE_ANALYSIS_LIMIT if not has_sub else None,
            **result,
        }

    # =========================================================
    # B2B: каталог рыбаков (категории) + поиск + питч.
    # =========================================================
    @app.get("/api/admin/vk/fisherman-categories")
    async def vk_fisherman_categories(
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        try:
            from services.fisherman_categories import all_fishermen
        except Exception as e:
            logger.error(f"fisherman_categories import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "fisherman_categories_unavailable", "message": str(e),
            })
        items = []
        for c in all_fishermen():
            items.append({
                "code": c["code"],
                "name_ru": c["name_ru"],
                "icon": c["icon"],
                "description": c.get("description", ""),
                "product_hint": c.get("product_hint", ""),
            })
        return {"success": True, "categories": items}

    @app.post("/api/admin/vk/fisherman-search")
    async def vk_fisherman_search_endpoint(
        category: str,
        max_per_term: int = 100,
        min_audience: int = 100,
        max_results: int = 30,
        include_newsfeed: bool = False,
        include_groups: bool = False,
        city_id: int = 0,  # 0 = вся Россия; >0 = конкретный VK city_id
        city_name: str = "",  # альтернатива city_id — название, резолвится через database.getCities
        age_min: int = 0,    # 0 = без фильтра
        age_max: int = 0,    # 0 = без фильтра
        sex: int = 0,        # 0=любой, 1=жен, 2=муж (VK API)
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        try:
            from vk_fisherman_search import search_fishermen, resolve_city
        except Exception as e:
            logger.error(f"vk_fisherman_search import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "fisherman_search_unavailable", "message": str(e),
            })

        # Если передали имя без ID — резолвим через VK database.getCities.
        # Это надёжнее хардкода city_id на фронте (VK может менять ID
        # или дополнять списком новых городов).
        resolved_name = (city_name or "").strip()
        if (not city_id or int(city_id) <= 0) and resolved_name:
            try:
                rc = await resolve_city(resolved_name)
                if rc:
                    city_id = rc["id"]
                    resolved_name = rc["title"]
            except Exception as e:
                logger.warning(f"resolve_city({city_name}) failed: {e}")

        try:
            result = await search_fishermen(
                category_code=str(category),
                max_per_term=max(10, min(int(max_per_term), 1000)),
                min_audience=max(0, int(min_audience)),
                max_results=max(5, min(int(max_results), 100)),
                include_newsfeed=bool(include_newsfeed),
                include_groups=bool(include_groups),
                city_id=(int(city_id) if city_id and int(city_id) > 0 else None),
                city_name=resolved_name or None,
                age_min=(int(age_min) if age_min and int(age_min) > 0 else None),
                age_max=(int(age_max) if age_max and int(age_max) > 0 else None),
                sex=(int(sex) if sex in (1, 2) else None),
            )
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={
                "error": "vk_api_error", "message": str(e),
            })
        if not result.get("category"):
            raise HTTPException(status_code=400, detail=result.get("stats") or {})

        # Подмешиваем outreach-метки: для каждого кандидата проверяем,
        # есть ли он в fredi_vk_b2b_outreach. Если да — флаг marked + статус.
        cands = result.get("candidates") or []
        if cands:
            ids = [int(c["vk_id"]) for c in cands if c.get("vk_id")]
            if ids:
                try:
                    async with db.get_connection() as conn:
                        rows = await conn.fetch(
                            "SELECT vk_id, status, marked_at, note "
                            "FROM fredi_vk_b2b_outreach WHERE vk_id = ANY($1::bigint[])",
                            ids,
                        )
                    by_id = {int(r["vk_id"]): r for r in rows}
                    for c in cands:
                        row = by_id.get(int(c.get("vk_id") or 0))
                        if row:
                            c["marked"] = True
                            c["marked_status"] = row["status"]
                            c["marked_at"] = (
                                row["marked_at"].isoformat() if row["marked_at"] else None
                            )
                            c["marked_note"] = row["note"] or ""
                        else:
                            c["marked"] = False
                except Exception as e:
                    logger.warning(f"outreach LEFT JOIN failed: {e}")

        return {"success": True, **result}

    @app.post("/api/admin/vk/outreach-mark")
    async def vk_outreach_mark(
        body: Dict[str, Any] = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Пометить рыбака как «отправили» (или с другим статусом).

        Body: {vk_id, status?='sent', note?, category?}.
        UPSERT по vk_id — повторный клик обновит статус/время.
        """
        _check_admin(x_admin_token)
        vk_id_raw = (body or {}).get("vk_id")
        try:
            vk_id = int(vk_id_raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={
                "error": "vk_id_required",
                "message": "vk_id обязателен и должен быть числом",
            })
        status = ((body or {}).get("status") or "sent").strip()[:32]
        note = ((body or {}).get("note") or "").strip()[:500]
        category = ((body or {}).get("category") or "").strip()[:64]

        async with db.get_connection() as conn:
            await conn.execute(
                """
                INSERT INTO fredi_vk_b2b_outreach (vk_id, status, note, category)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (vk_id) DO UPDATE SET
                    status    = EXCLUDED.status,
                    note      = EXCLUDED.note,
                    category  = EXCLUDED.category,
                    marked_at = NOW()
                """,
                vk_id, status, note or None, category or None,
            )
        return {"success": True, "vk_id": vk_id, "status": status}

    @app.delete("/api/admin/vk/outreach-mark")
    async def vk_outreach_unmark(
        vk_id: int,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Снять пометку (если ошиблись)."""
        _check_admin(x_admin_token)
        async with db.get_connection() as conn:
            await conn.execute(
                "DELETE FROM fredi_vk_b2b_outreach WHERE vk_id = $1", int(vk_id),
            )
        return {"success": True, "vk_id": int(vk_id)}

    @app.get("/api/admin/vk/outreach-list")
    async def vk_outreach_list(
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Все помеченные рыбаки (для воронки/отчёта)."""
        _check_admin(x_admin_token)
        async with db.get_connection() as conn:
            rows = await conn.fetch(
                "SELECT vk_id, status, note, category, marked_at "
                "FROM fredi_vk_b2b_outreach ORDER BY marked_at DESC LIMIT 1000"
            )
        return {
            "success": True,
            "count": len(rows),
            "items": [
                {
                    "vk_id": int(r["vk_id"]),
                    "status": r["status"],
                    "note": r["note"] or "",
                    "category": r["category"] or "",
                    "marked_at": r["marked_at"].isoformat() if r["marked_at"] else None,
                }
                for r in rows
            ],
        }

    @app.post("/api/admin/vk/fisherman-pitch")
    async def vk_fisherman_pitch_endpoint(
        body: Dict[str, Any] = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        category = (body or {}).get("category")
        fisherman = (body or {}).get("fisherman")
        if not category or not isinstance(fisherman, dict):
            raise HTTPException(status_code=400, detail={
                "error": "bad_request",
                "message": "category и fisherman обязательны",
            })
        try:
            from services.fisherman_categories import get_fisherman
            from vk_pitcher import generate_pitch
        except Exception as e:
            logger.error(f"vk_pitcher import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "pitcher_unavailable", "message": str(e),
            })
        cat_meta = get_fisherman(str(category))
        if not cat_meta:
            raise HTTPException(status_code=400, detail={
                "error": "unknown_category", "message": str(category),
            })
        try:
            result = await generate_pitch(cat_meta, fisherman)
        except Exception as e:
            logger.error(f"generate_pitch failed: {e}")
            raise HTTPException(status_code=502, detail={
                "error": "deepseek_error", "message": str(e),
            })
        if result.get("error"):
            raise HTTPException(status_code=502, detail=result)
        vk_id = fisherman.get("vk_id")
        return {
            "success": True,
            "category": category,
            "vk_chat_url": f"https://vk.com/im?sel={vk_id}" if vk_id else None,
            **result,
        }

    @app.post("/api/admin/vk/mirror-pitch")
    async def vk_mirror_pitch_endpoint(
        body: Dict[str, Any] = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Mirror-pitch: запускает b2c-анализ страницы рыбака и собирает
        персонализированное сообщение (профиль → боль → product-tail).

        Кеш по vk_id в fredi_vk_mirror_pitches — повторный клик возвращает
        сохранённое сообщение без новых LLM-вызовов. Старый формат с
        секцией крючка считается stale и регенерится.
        """
        _check_admin(x_admin_token)
        category = (body or {}).get("category") or ""
        fisherman = (body or {}).get("fisherman") or {}
        if not isinstance(fisherman, dict) or not fisherman:
            raise HTTPException(status_code=400, detail={
                "error": "bad_request",
                "message": "fisherman обязателен (vk_id/vk_url/screen_name)",
            })

        vk_id_raw = fisherman.get("vk_id")
        vk_id_int: Optional[int] = None
        if vk_id_raw is not None:
            try:
                vk_id_int = int(vk_id_raw)
            except (TypeError, ValueError):
                vk_id_int = None

        # Кеш-чтение по vk_id. Если в кеше старая структура (с секцией
        # «КАК С ТОБОЙ МОЖНО ЗАЙТИ В РАЗГОВОР» — заход на страдальца,
        # не подходит для B2B), считаем кеш stale и регенерим.
        if vk_id_int:
            try:
                async with db.get_connection() as conn:
                    cached = await conn.fetchrow(
                        "SELECT message, voice_script, vk_url, vk_chat_url, full_name, category "
                        "FROM fredi_vk_mirror_pitches WHERE vk_id = $1",
                        vk_id_int,
                    )
                if cached and "КАК С ТОБОЙ МОЖНО ЗАЙТИ" in (cached["message"] or ""):
                    cached = None  # stale, regenerate
                # Старые записи без voice_script — пересоздаём, чтобы у юзера
                # появился голосовой вариант (5-й LLM-вызов, ~$0.005).
                if cached and not (cached["voice_script"] or "").strip():
                    cached = None
                if cached:
                    return {
                        "success": True,
                        "cached": True,
                        "vk_id": vk_id_int,
                        "message": cached["message"],
                        "voice_script": cached["voice_script"] or "",
                        "vk_url": cached["vk_url"] or "",
                        "vk_chat_url": cached["vk_chat_url"] or f"https://vk.com/im?sel={vk_id_int}",
                        "full_name": cached["full_name"] or "",
                        "category": cached["category"] or category,
                    }
            except Exception as e:
                logger.warning(f"mirror-pitch cache read failed: {e}")

        # Категория-метаданные (для tail-а).
        cat_meta: Dict[str, Any] = {}
        try:
            from services.fisherman_categories import get_fisherman
            m = get_fisherman(str(category)) if category else None
            if m:
                cat_meta = m
        except Exception as e:
            logger.warning(f"mirror-pitch category meta load failed: {e}")

        try:
            from vk_mirror_pitch import generate_mirror_pitch
        except Exception as e:
            logger.error(f"vk_mirror_pitch import failed: {e}")
            raise HTTPException(status_code=500, detail={
                "error": "module_unavailable", "message": str(e),
            })

        try:
            result = await generate_mirror_pitch(cat_meta, fisherman)
        except Exception as e:
            logger.error(f"generate_mirror_pitch failed: {e}")
            raise HTTPException(status_code=502, detail={
                "error": "generation_failed", "message": str(e),
            })

        if result.get("error"):
            raise HTTPException(
                status_code=400 if result["error"] in ("invalid_url", "no_user", "no_target") else 502,
                detail=result,
            )

        # Кеш-запись (по vk_id из ответа b2c-анализатора, если есть).
        new_vk_id = result.get("vk_id") or vk_id_int
        if new_vk_id:
            try:
                async with db.get_connection() as conn:
                    await conn.execute(
                        """
                        INSERT INTO fredi_vk_mirror_pitches
                            (vk_id, message, voice_script, vk_url, vk_chat_url, full_name, category)
                        VALUES ($1, $2, $3, $4, $5, $6, $7)
                        ON CONFLICT (vk_id) DO UPDATE SET
                            message      = EXCLUDED.message,
                            voice_script = EXCLUDED.voice_script,
                            vk_url       = EXCLUDED.vk_url,
                            vk_chat_url  = EXCLUDED.vk_chat_url,
                            full_name    = EXCLUDED.full_name,
                            category     = EXCLUDED.category,
                            created_at   = NOW()
                        """,
                        int(new_vk_id),
                        result["message"],
                        result.get("voice_script") or "",
                        (result.get("vk_url") or "")[:500],
                        (result.get("vk_chat_url") or "")[:500],
                        (result.get("full_name") or "")[:200],
                        str(category)[:64],
                    )
            except Exception as e:
                logger.warning(f"mirror-pitch cache write failed: {e}")

        return {"success": True, "cached": False, "category": category, **result}

    @app.get("/api/admin/vk/funnel")
    async def vk_funnel(
        user_id: Optional[int] = None,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Phase 8: воронка эффективности подбора.

        Если user_id передан — статистика только по этому source-юзеру.
        Без user_id — глобальная по всему VK-таргетингу.
        """
        _check_admin(x_admin_token)
        async with db.get_connection() as conn:
            if user_id is not None:
                uid = int(user_id)
                # Per-source funnel
                linked = await conn.fetchval(
                    "SELECT 1 FROM fredi_vk_profiles WHERE user_id = $1", uid,
                )
                parsed = await conn.fetchval(
                    "SELECT 1 FROM fredi_vk_profiles WHERE user_id = $1 AND parsed_at IS NOT NULL", uid,
                )
                with_features = await conn.fetchval(
                    "SELECT 1 FROM fredi_vk_profiles WHERE user_id = $1 AND features IS NOT NULL", uid,
                )
                cand_total = await conn.fetchval(
                    "SELECT COUNT(*) FROM fredi_vk_candidates WHERE source_user_id = $1", uid,
                ) or 0
                by_status = await conn.fetch(
                    "SELECT status, COUNT(*) AS c FROM fredi_vk_candidates "
                    "WHERE source_user_id = $1 GROUP BY status", uid,
                )
                contacted = await conn.fetchval(
                    "SELECT COUNT(*) FROM fredi_vk_contacted_log WHERE source_user_id = $1", uid,
                ) or 0
                responded = await conn.fetchval(
                    "SELECT COUNT(*) FROM fredi_vk_contacted_log "
                    "WHERE source_user_id = $1 AND response_at IS NOT NULL", uid,
                ) or 0
                return {
                    "scope": "user", "user_id": uid,
                    "linked": bool(linked), "parsed": bool(parsed),
                    "with_features": bool(with_features),
                    "candidates_total": cand_total,
                    "candidates_by_status": {r["status"]: r["c"] for r in by_status},
                    "contacted_total": contacted,
                    "responded_total": responded,
                    "response_rate_pct": round(100 * responded / contacted, 1) if contacted else 0,
                }

            # Global funnel
            linked = await conn.fetchval("SELECT COUNT(*) FROM fredi_vk_profiles") or 0
            parsed = await conn.fetchval(
                "SELECT COUNT(*) FROM fredi_vk_profiles WHERE parsed_at IS NOT NULL"
            ) or 0
            with_features = await conn.fetchval(
                "SELECT COUNT(*) FROM fredi_vk_profiles WHERE features IS NOT NULL"
            ) or 0
            cand_total = await conn.fetchval(
                "SELECT COUNT(*) FROM fredi_vk_candidates"
            ) or 0
            by_status = await conn.fetch(
                "SELECT status, COUNT(*) AS c FROM fredi_vk_candidates GROUP BY status"
            )
            contacted = await conn.fetchval(
                "SELECT COUNT(*) FROM fredi_vk_contacted_log"
            ) or 0
            unique_contacted = await conn.fetchval(
                "SELECT COUNT(DISTINCT vk_id) FROM fredi_vk_contacted_log"
            ) or 0
            responded = await conn.fetchval(
                "SELECT COUNT(*) FROM fredi_vk_contacted_log WHERE response_at IS NOT NULL"
            ) or 0
            recent_7d = await conn.fetchval(
                "SELECT COUNT(*) FROM fredi_vk_contacted_log "
                "WHERE contacted_at > NOW() - INTERVAL '7 days'"
            ) or 0
            return {
                "scope": "global",
                "linked": linked,
                "parsed": parsed,
                "with_features": with_features,
                "candidates_total": cand_total,
                "candidates_by_status": {r["status"]: r["c"] for r in by_status},
                "contacted_total": contacted,
                "contacted_unique_vk_ids": unique_contacted,
                "contacted_last_7d": recent_7d,
                "responded_total": responded,
                "response_rate_pct": round(100 * responded / contacted, 1) if contacted else 0,
            }

    # =========================================================
    # OUTREACH QUEUE — авто-аутрич по очереди (B2C массовая).
    # Endpoints для UI и для cron-воркера.
    # =========================================================
    @app.post("/api/admin/vk/outreach-queue/parse-all")
    async def vk_outreach_parse_all(
        body: Dict[str, Any] = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Парсит ВСЕ fisherman-категории под фильтром (город/возраст/пол/активные),
        возвращает дедуплицированный список. Не записывает в очередь."""
        _check_admin(x_admin_token)
        try:
            from services.vk_outreach_queue import parse_all_categories
        except Exception as e:
            raise HTTPException(status_code=500, detail={
                "error": "outreach_module_unavailable", "message": str(e),
            })
        try:
            res = await parse_all_categories(
                city_id=int((body or {}).get("city_id") or 0) or None,
                city_name=((body or {}).get("city_name") or "").strip() or None,
                age_min=int((body or {}).get("age_min") or 0) or None,
                age_max=int((body or {}).get("age_max") or 0) or None,
                sex=int((body or {}).get("sex") or 0) if (body or {}).get("sex") in (1, 2) else None,
                active_only=bool((body or {}).get("active_only", True)),
                active_inactivity_days=int((body or {}).get("active_inactivity_days") or 90),
                max_per_term=int((body or {}).get("max_per_term") or 100),
                max_per_category=int((body or {}).get("max_per_category") or 100),
            )
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={
                "error": "vk_api_error", "message": str(e),
            })
        return {"success": True, **res}

    @app.post("/api/admin/vk/send-voice-split")
    async def vk_send_voice_split(
        body: dict = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """То же что /send-voice, но текст разбит на «имя» и «тело».
        Тело TTS-генерится ОДИН раз и кэшируется по hash — последующие
        вызовы тратят TTS только на имя (короткий префикс), и склеивают
        кэшированное тело через ffmpeg. Используется для рассылок где
        тело сообщения одинаковое, имя разное.

        Body:
          voice_name_text: str   # текст до и включая имя ("Арина, ")
          voice_body_text: str   # остальной текст (одинаков у всех)
          vk_peer_id: int
          text_followup: str?
          pause_ms: int?         # пауза между именем и телом, по умолч. 350
        """
        _check_admin(x_admin_token)
        voice_name_text = (body.get("voice_name_text") or "").strip()
        voice_body_text = (body.get("voice_body_text") or "").strip()
        text_followup = (body.get("text_followup") or "").strip()
        try:
            peer_id = int(body.get("vk_peer_id") or 0)
        except (TypeError, ValueError):
            peer_id = 0
        if peer_id <= 0:
            raise HTTPException(status_code=400, detail={"error": "bad_peer_id"})
        if not voice_body_text and not voice_name_text:
            raise HTTPException(status_code=400, detail={"error": "empty_text"})
        if len(voice_name_text) + len(voice_body_text) > 4000:
            raise HTTPException(status_code=400, detail={
                "error": "voice_text_too_long",
                "message": f"max 4000 символов в сумме (сейчас {len(voice_name_text)+len(voice_body_text)})",
            })
        try:
            from vk_send_voice import send_voice_with_split
        except Exception as e:
            raise HTTPException(status_code=500, detail={"error": "module_unavailable", "message": str(e)})
        try:
            pause_ms = int(body.get("pause_ms") or 350)
        except (TypeError, ValueError):
            pause_ms = 350
        pause_ms = max(0, min(pause_ms, 2000))
        try:
            result = await send_voice_with_split(
                voice_name_text=voice_name_text,
                voice_body_text=voice_body_text,
                vk_peer_id=peer_id,
                text_followup=text_followup or None,
                pause_ms=pause_ms,
            )
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={"error": "send_failed", "message": str(e)})
        except Exception as e:
            logger.error(f"send_voice_with_split error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, **result}

    @app.post("/api/admin/vk/resolve-users")
    async def vk_resolve_users(
        body: Dict[str, Any] = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Резолвит произвольные VK-входы в массив {vk_id, first_name}.
        Принимает любую смесь: численные id, screen_name, URL'ы vk.com/<…>.
        Используется формой "2-я волна" в admin-analytics.html.

        body: {inputs: [str, ...]}
        return: {success: True, users: [{vk_id, first_name, last_name, deactivated?}, ...], failed: [str, ...]}
        """
        _check_admin(x_admin_token)
        inputs = (body or {}).get("inputs") or []
        if not isinstance(inputs, list):
            raise HTTPException(status_code=400, detail={
                "error": "inputs_required",
                "message": "inputs must be a list of strings",
            })
        # Нормализация: убираем URL-префикс vk.com/, спецсимволы, дубли.
        cleaned: List[str] = []
        seen = set()
        url_re = re.compile(r"^(?:https?://)?(?:[a-z0-9.-]*\.)?vk\.(?:com|ru)/", re.I)
        for raw in inputs:
            s = (str(raw) or "").strip()
            if not s:
                continue
            s = url_re.sub("", s)
            s = s.split("?")[0].split("#")[0].rstrip("/")
            if not s:
                continue
            if s.lower() in seen:
                continue
            seen.add(s.lower())
            cleaned.append(s)
        if not cleaned:
            return {"success": True, "users": [], "failed": []}
        if len(cleaned) > 500:
            raise HTTPException(status_code=400, detail={
                "error": "too_many_inputs",
                "message": "max 500 inputs per request",
            })
        # VK users.get принимает в user_ids смесь id и screen_name (CSV, до 1000)
        try:
            from vk_parser import _call
            import httpx
            async with httpx.AsyncClient() as client:
                resp = await _call(client, "users.get", {
                    "user_ids": ",".join(cleaned),
                    "fields": "first_name,last_name,deactivated",
                })
        except Exception as e:
            logger.error(f"vk_resolve_users: VK API failed: {e}")
            raise HTTPException(status_code=502, detail={
                "error": "vk_api_error", "message": str(e),
            })
        users = []
        resolved_keys = set()
        for u in (resp or []):
            vk_id = u.get("id")
            if not vk_id:
                continue
            fn = (u.get("first_name") or "").strip()
            ln = (u.get("last_name") or "").strip()
            users.append({
                "vk_id": int(vk_id),
                "first_name": fn,
                "last_name": ln,
                "deactivated": u.get("deactivated"),
            })
            resolved_keys.add(str(vk_id))
            resolved_keys.add(fn.lower())
        # Определяем что не зарезолвилось (грубо — по числовому ID если был)
        failed = []
        for raw in cleaned:
            r_norm = raw.lower().lstrip("id")
            if r_norm.isdigit():
                if r_norm not in resolved_keys:
                    failed.append(raw)
            else:
                # screen_name — сложно матчить однозначно, пропускаем
                pass
        return {"success": True, "users": users, "failed": failed}

    @app.post("/api/admin/vk/outreach-queue/parse-group")
    async def vk_outreach_parse_group(
        body: Dict[str, Any] = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Парсит подписчиков указанной VK-группы с теми же фильтрами.
        body: {group, max_members, age_min, age_max, sex, city_id/city_name,
               active_only, active_inactivity_days}"""
        _check_admin(x_admin_token)
        group_raw = ((body or {}).get("group") or "").strip()
        if not group_raw:
            raise HTTPException(status_code=400, detail={
                "error": "group_required",
                "message": "Укажи группу (id / screen_name / vk.com/...)",
            })
        try:
            from services.vk_group_members import parse_group_members
            from vk_fisherman_search import resolve_city
        except Exception as e:
            raise HTTPException(status_code=500, detail={
                "error": "module_unavailable", "message": str(e),
            })

        # Резолвим город если только name
        city_id = int((body or {}).get("city_id") or 0)
        city_name = ((body or {}).get("city_name") or "").strip()
        if (city_id <= 0) and city_name:
            try:
                rc = await resolve_city(city_name)
                if rc:
                    city_id = rc["id"]
            except Exception as e:
                logger.warning(f"resolve_city({city_name}) failed: {e}")

        try:
            res = await parse_group_members(
                group_raw=group_raw,
                max_members=int((body or {}).get("max_members") or 1000),
                age_min=int((body or {}).get("age_min") or 0) or None,
                age_max=int((body or {}).get("age_max") or 0) or None,
                sex=int((body or {}).get("sex") or 0) if (body or {}).get("sex") in (1, 2) else None,
                city_id=(int(city_id) if city_id > 0 else None),
                active_only=bool((body or {}).get("active_only", True)),
                active_inactivity_days=int((body or {}).get("active_inactivity_days") or 90),
                check_can_write=bool((body or {}).get("check_can_write", False)),
            )
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={
                "error": "vk_api_error", "message": str(e),
            })
        if not res.get("group"):
            raise HTTPException(status_code=400, detail={
                "error": "group_not_found",
                "message": f"Группа не найдена: {group_raw}",
            })
        return {"success": True, **res}

    @app.post("/api/admin/vk/outreach-queue/add")
    async def vk_outreach_add(
        body: Dict[str, Any] = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Добавляет батч кандидатов в очередь. body: {candidates: [{vk_id, first_name, ...}]}"""
        _check_admin(x_admin_token)
        try:
            from services.vk_outreach_queue import add_batch_to_queue
        except Exception as e:
            raise HTTPException(status_code=500, detail={
                "error": "outreach_module_unavailable", "message": str(e),
            })
        candidates = (body or {}).get("candidates") or []
        if not isinstance(candidates, list):
            raise HTTPException(status_code=400, detail={
                "error": "bad_candidates", "message": "candidates должен быть list",
            })
        result = await add_batch_to_queue(db, candidates)
        return {"success": True, **result, "total_received": len(candidates)}

    @app.get("/api/admin/vk/outreach-queue/list")
    async def vk_outreach_list(
        status: str = "",
        limit: int = 100,
        offset: int = 0,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        try:
            from services.vk_outreach_queue import list_queue
        except Exception as e:
            raise HTTPException(status_code=500, detail={
                "error": "outreach_module_unavailable", "message": str(e),
            })
        result = await list_queue(
            db, status=(status or "").strip() or None,
            limit=limit, offset=offset,
        )
        return {"success": True, **result}

    @app.post("/api/admin/vk/outreach-queue/process-one")
    async def vk_outreach_process_one(
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Worker: берёт следующий queued, делает B2C-pitch + send-voice,
        помечает sent/skipped/error. Один шаг — для UI и для cron'а."""
        _check_admin(x_admin_token)
        try:
            from services.vk_outreach_queue import process_one
        except Exception as e:
            raise HTTPException(status_code=500, detail={
                "error": "outreach_module_unavailable", "message": str(e),
            })
        result = await process_one(db)
        return {"success": True, **result}

    @app.delete("/api/admin/vk/outreach-queue/{queue_id}")
    async def vk_outreach_delete(
        queue_id: int,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        try:
            from services.vk_outreach_queue import delete_item
        except Exception as e:
            raise HTTPException(status_code=500, detail={
                "error": "outreach_module_unavailable", "message": str(e),
            })
        ok = await delete_item(db, int(queue_id))
        return {"success": True, "deleted": bool(ok), "id": int(queue_id)}

    @app.post("/api/admin/vk/outreach-queue/reset-errors")
    async def vk_outreach_reset_errors(
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Переводит status='error' → 'queued' для повторной попытки."""
        _check_admin(x_admin_token)
        try:
            from services.vk_outreach_queue import reset_status
        except Exception as e:
            raise HTTPException(status_code=500, detail={
                "error": "outreach_module_unavailable", "message": str(e),
            })
        n = await reset_status(db, from_status="error", to_status="queued")
        return {"success": True, "reset_count": n}

    # =========================================================
    # DRIP CAMPAIGN — 3-дневный прогрев VK-друзей (Д1 voice+text
    # → Д2 text → Д3 text), 40/день. Подробности — backend/drip_campaign.py.
    # =========================================================
    @app.post("/api/admin/vk/drip/init")
    async def vk_drip_init(
        body: dict = Body(default={}),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Парсит твоих VK-друзей и добавляет в очередь прогрева.
        body: {sex: 1|2, age_min: int, age_max: int}
        """
        _check_admin(x_admin_token)
        try:
            from drip_campaign import init_campaign
        except Exception as e:
            raise HTTPException(status_code=500, detail={
                "error": "drip_module_unavailable", "message": str(e),
            })
        try:
            sex = int(body.get("sex") or 1)
        except (TypeError, ValueError):
            sex = 1
        try:
            age_min = int(body.get("age_min") or 30)
            age_max = int(body.get("age_max") or 55)
        except (TypeError, ValueError):
            age_min, age_max = 30, 55
        age_min = max(14, min(age_min, 99))
        age_max = max(age_min, min(age_max, 99))
        try:
            result = await init_campaign(db, sex=sex, age_min=age_min, age_max=age_max)
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={"error": "vk_api", "message": str(e)})
        except Exception as e:
            logger.error(f"drip init error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, **result, "filters": {"sex": sex, "age_min": age_min, "age_max": age_max}}

    @app.get("/api/admin/vk/drip/status")
    async def vk_drip_status(x_admin_token: Optional[str] = Header(default=None)):
        _check_admin(x_admin_token)
        try:
            from drip_campaign import get_status
        except Exception as e:
            raise HTTPException(status_code=500, detail={"error": "drip_module_unavailable", "message": str(e)})
        try:
            s = await get_status(db)
        except Exception as e:
            logger.error(f"drip status error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, **s}

    @app.post("/api/admin/vk/drip/pause")
    async def vk_drip_pause(x_admin_token: Optional[str] = Header(default=None)):
        _check_admin(x_admin_token)
        from drip_campaign import set_paused
        return {"success": True, "paused": set_paused(True)}

    @app.post("/api/admin/vk/drip/resume")
    async def vk_drip_resume(x_admin_token: Optional[str] = Header(default=None)):
        _check_admin(x_admin_token)
        from drip_campaign import set_paused
        return {"success": True, "paused": set_paused(False)}

    @app.post("/api/admin/vk/drip/stop")
    async def vk_drip_stop(x_admin_token: Optional[str] = Header(default=None)):
        """Полностью очищает очередь — рассылка прекращается."""
        _check_admin(x_admin_token)
        try:
            from drip_campaign import stop_and_clear
        except Exception as e:
            raise HTTPException(status_code=500, detail={"error": "drip_module_unavailable", "message": str(e)})
        try:
            deleted = await stop_and_clear(db)
        except Exception as e:
            logger.error(f"drip stop error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, "deleted": deleted}

    @app.get("/api/admin/vk/drip/templates")
    async def vk_drip_templates_get(
        campaign: Optional[str] = None,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        from drip_campaign import get_templates
        try:
            info = await get_templates(db, campaign)
        except Exception as e:
            logger.error(f"drip templates get error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, **info}

    @app.post("/api/admin/vk/drip/templates")
    async def vk_drip_templates_save(
        body: dict = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        from drip_campaign import save_templates
        templates = body.get("templates")
        campaign = body.get("campaign")
        if not isinstance(templates, dict):
            raise HTTPException(status_code=400, detail={"error": "bad_input", "message": "templates: dict required"})
        try:
            await save_templates(db, templates, campaign)
        except ValueError as e:
            raise HTTPException(status_code=400, detail={"error": "validation", "message": str(e)})
        except Exception as e:
            logger.error(f"drip templates save error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True}

    @app.post("/api/admin/vk/drip/templates/reset")
    async def vk_drip_templates_reset(
        body: dict = Body(default={}),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        from drip_campaign import reset_templates_to_default
        try:
            await reset_templates_to_default(db, (body or {}).get("campaign"))
        except Exception as e:
            logger.error(f"drip templates reset error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True}

    @app.get("/api/admin/vk/drip/campaign")
    async def vk_drip_campaign_get(x_admin_token: Optional[str] = Header(default=None)):
        """Какая кампания сейчас активна (какой набор шаблонов уходит)."""
        _check_admin(x_admin_token)
        from drip_campaign import get_active_campaign, CAMPAIGNS
        try:
            active = await get_active_campaign(db)
        except Exception as e:
            logger.error(f"drip campaign get error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, "active_campaign": active,
                "campaigns": {k: v["name"] for k, v in CAMPAIGNS.items()}}

    @app.post("/api/admin/vk/drip/campaign")
    async def vk_drip_campaign_set(
        body: dict = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Переключить активную кампанию: {campaign: 'warmup'|'lektorij'}."""
        _check_admin(x_admin_token)
        from drip_campaign import set_active_campaign, CAMPAIGNS
        campaign = (body or {}).get("campaign")
        if campaign not in CAMPAIGNS:
            raise HTTPException(status_code=400, detail={
                "error": "bad_input",
                "message": f"campaign must be one of {list(CAMPAIGNS.keys())}"})
        try:
            active = await set_active_campaign(db, campaign)
        except Exception as e:
            logger.error(f"drip campaign set error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, "active_campaign": active}

    @app.get("/api/admin/vk/drip/recent")
    async def vk_drip_recent(
        limit: int = 30,
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Последние N сообщений из очереди (отправленные и упавшие)."""
        _check_admin(x_admin_token)
        from drip_campaign import get_recent_log
        try:
            items = await get_recent_log(db, limit=int(limit))
        except Exception as e:
            logger.error(f"drip recent error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, "items": items}

    @app.post("/api/admin/vk/experts/preview")
    async def vk_experts_preview(
        body: dict = Body(default={}),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Разбор собственного списка друзей под предложение о странице
        в справочнике: кому она нужна и кто захочет ей заниматься.

        Отличается от drip/preview тем, что читает не только пол и возраст.
        friends.get отдаёт лишь имя, пол, возраст и признак «можно ли писать»
        — по этим полям видно «женщина 34 года», но не видно, мастер это с
        частной практикой или бухгалтер в найме. Здесь второй проход через
        users.get с occupation, career, site, about, status.

        Ничего не отправляет и не ставит в очередь: возвращает список с двумя
        оценками и объяснением, дальше человек решает сам.

        Body: {min_nado?=2, min_hochet?=1, limit?=300}
        """
        _check_admin(x_admin_token)
        from expert_scout import find_experts

        def _int(key, default, lo, hi):
            try:
                return max(lo, min(int(body.get(key) or default), hi))
            except (TypeError, ValueError):
                return default

        try:
            result = await find_experts(
                db,
                min_nado=_int("min_nado", 2, 0, 3),
                min_hochet=_int("min_hochet", 1, 0, 9),
                limit=_int("limit", 300, 1, 1000),
            )
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={"error": "vk_api", "message": str(e)})
        except Exception as e:
            logger.error(f"experts preview error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, **result}

    @app.post("/api/admin/vk/experts/ai")
    async def vk_experts_ai(
        body: dict = Body(default={}),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Вся цепочка одной кнопкой: сбор друзей → предфильтр → разбор
        моделью → готовые письма для верхушки списка.

        Регулярный предфильтр оставлен сознательно: он бесплатен и снимает с
        модели тех, у кого в профиле пусто. Дальше решает модель — она видит
        разницу между «я мастер маникюра» и «ищу мастера маникюра», отличает
        частную практику от работы на ставке и достаёт из профиля зацепку для
        первой строки письма. Придумать такие зацепки на триста человек руками
        невозможно, а без них ВК считает отправку рассылкой.

        Идёт порциями: за один заход модель разбирает rank_top профилей и
        пишет write_top писем. Это не экономия, а условие работоспособности —
        триста профилей это пятнадцать последовательных запросов к модели
        плюс письма, и прокси рвёт соединение задолго до конца. Повторное
        нажатие продвигает очередь дальше: разобранные лежат в кэше.

        Body: {min_nado?=2, min_hochet?=0, min_fit?=6, rank_top?=80,
               write_top?=10, refresh?=false}
        """
        _check_admin(x_admin_token)
        from expert_ai import run_pipeline

        def _int(key, default, lo, hi):
            try:
                return max(lo, min(int(body.get(key) or default), hi))
            except (TypeError, ValueError):
                return default

        try:
            result = await run_pipeline(
                db,
                min_nado=_int("min_nado", 2, 0, 3),
                min_hochet=_int("min_hochet", 0, 0, 9),
                min_fit=_int("min_fit", 6, 0, 10),
                rank_top=_int("rank_top", 80, 10, 300),
                write_top=_int("write_top", 10, 0, 60),
                refresh=bool(body.get("refresh")),
            )
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={"error": "vk_api", "message": str(e)})
        except Exception as e:
            logger.error(f"experts ai error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, **result}

    @app.post("/api/admin/vk/experts/ai-message")
    async def vk_experts_ai_message(
        body: dict = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Написать (или переписать) письмо под одного человека.

        Body: {vk_id, name?, occupation?, city?, hook?, refresh?=true}
        """
        _check_admin(x_admin_token)
        from expert_ai import ai_message

        try:
            vk_id = int((body or {}).get("vk_id"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={
                "error": "vk_id_required", "message": "vk_id обязателен"})
        try:
            text = await ai_message(
                db,
                {"vk_id": vk_id, "name": body.get("name") or "",
                 "occupation": body.get("occupation") or "",
                 "city": body.get("city") or ""},
                hook=body.get("hook") or "",
                refresh=bool(body.get("refresh", True)),
            )
        except Exception as e:
            logger.error(f"experts ai-message error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, "text": text}

    @app.post("/api/admin/vk/experts/send")
    async def vk_experts_send(
        body: dict = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Отправить предложение одному кандидату и отметить его.

        Текст приходит с фронта уже отредактированным: в интерфейсе он
        показывается целиком и правится перед отправкой. Шаблон здесь не
        подставляется намеренно — одинаковые сообщения и есть то, на что
        срабатывает антиспам ВК.

        Body: {vk_id, text}
        """
        _check_admin(x_admin_token)
        from expert_scout import send_offer

        try:
            vk_id = int((body or {}).get("vk_id"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={
                "error": "vk_id_required", "message": "vk_id обязателен"})

        try:
            return {"success": True, **await send_offer(db, vk_id=vk_id, text=(body or {}).get("text") or "")}
        except ValueError as e:
            raise HTTPException(status_code=400, detail={"error": "bad_text", "message": str(e)})
        except RuntimeError as e:
            # Сюда же приходит превышение дневного лимита — 429 честнее 500.
            code = 429 if "лимит" in str(e).lower() else 502
            raise HTTPException(status_code=code, detail={"error": "vk_api", "message": str(e)})
        except Exception as e:
            logger.error(f"experts send error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})

    @app.post("/api/admin/vk/drip/preview")
    async def vk_drip_preview(
        body: dict = Body(default={}),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Парсит друзей по фильтру и возвращает список БЕЗ записи в очередь.
        Фронт показывает их в таблице с галочками, чтобы админ выбрал кого
        реально слать. После выбора фронт дёргает /drip/enqueue."""
        _check_admin(x_admin_token)
        from drip_campaign import preview_friends
        try:
            sex = int(body.get("sex") or 1)
        except (TypeError, ValueError):
            sex = 1
        try:
            age_min = int(body.get("age_min") or 30)
            age_max = int(body.get("age_max") or 55)
        except (TypeError, ValueError):
            age_min, age_max = 30, 55
        age_min = max(14, min(age_min, 99))
        age_max = max(age_min, min(age_max, 99))
        try:
            result = await preview_friends(db, sex=sex, age_min=age_min, age_max=age_max)
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail={"error": "vk_api", "message": str(e)})
        except Exception as e:
            logger.error(f"drip preview error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, **result, "filters": {"sex": sex, "age_min": age_min, "age_max": age_max}}

    @app.post("/api/admin/vk/drip/enqueue")
    async def vk_drip_enqueue(
        body: dict = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        """Принимает {friends: [...], interval_min?: int} — кладёт выбранных
        в очередь и (опционально) сохраняет новый интервал scheduler-а."""
        _check_admin(x_admin_token)
        from drip_campaign import enqueue_friends, save_config
        friends = body.get("friends")
        if not isinstance(friends, list):
            raise HTTPException(status_code=400, detail={"error": "bad_input", "message": "friends: list required"})
        try:
            res = await enqueue_friends(db, friends)
        except Exception as e:
            logger.error(f"drip enqueue error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        # Если фронт прислал interval_min — обновляем глобальный интервал.
        interval_min = body.get("interval_min")
        if interval_min is not None:
            try:
                await save_config(db, int(interval_min) * 60)
            except Exception as e:
                logger.warning(f"drip enqueue: save_config failed: {e}")
        return {"success": True, **res}

    @app.get("/api/admin/vk/drip/config")
    async def vk_drip_config_get(x_admin_token: Optional[str] = Header(default=None)):
        _check_admin(x_admin_token)
        from drip_campaign import get_config
        try:
            cfg = await get_config(db)
        except Exception as e:
            logger.error(f"drip config get error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, **cfg}

    @app.post("/api/admin/vk/drip/run-once")
    async def vk_drip_run_once(x_admin_token: Optional[str] = Header(default=None)):
        """Принудительный одиночный тик scheduler-а: игнорит pause,
        рабочие часы, flood cooldown. Возвращает summary тика
        (сколько отправок прошло)."""
        _check_admin(x_admin_token)
        from drip_campaign import force_tick_now
        try:
            result = await force_tick_now(db)
        except Exception as e:
            logger.error(f"drip run-once error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True, **result}

    @app.post("/api/admin/vk/drip/config")
    async def vk_drip_config_save(
        body: dict = Body(...),
        x_admin_token: Optional[str] = Header(default=None),
    ):
        _check_admin(x_admin_token)
        from drip_campaign import save_config
        interval_min = body.get("interval_min")
        if interval_min is None:
            raise HTTPException(status_code=400, detail={"error": "bad_input", "message": "interval_min required"})
        try:
            await save_config(db, int(interval_min) * 60)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"error": "bad_input", "message": "interval_min must be int"})
        except Exception as e:
            logger.error(f"drip config save error: {e}")
            raise HTTPException(status_code=500, detail={"error": "internal", "message": str(e)})
        return {"success": True}

    return init_vk_table
