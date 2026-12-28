import os
import json
import logging
from typing import Optional, List, Dict, Any, Tuple

try:
    import asyncpg
except ImportError:
    asyncpg = None

DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip() or None
_POOL = None


def _clean_dsn(dsn: str) -> str:
    """Drop URL options asyncpg does not understand (Neon adds
    channel_binding=require, which asyncpg would send to Postgres as an
    unknown server setting and fail to connect)."""
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

    parts = urlsplit(dsn)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "channel_binding"]
    if not any(k == "sslmode" for k, _ in query) and "neon.tech" in parts.netloc:
        query.append(("sslmode", "require"))
    return urlunsplit(parts._replace(query=urlencode(query)))


async def init_pool() -> bool:
    global _POOL
    if not DATABASE_URL:
        logging.warning("DATABASE_URL is not set. Persistent quiz storage is disabled.")
        return False
    if asyncpg is None:
        logging.error("asyncpg is not installed. Add it to requirements.txt.")
        return False

    _POOL = await asyncpg.create_pool(
        dsn=_clean_dsn(DATABASE_URL),
        # Neon: keep no idle connection open, so the free compute can
        # scale to zero and not burn the monthly CU-hours.
        min_size=0,
        max_size=5,
        max_inactive_connection_lifetime=60,
        command_timeout=60,
        # Neon "-pooler" URLs run through PgBouncer, which breaks
        # asyncpg's prepared-statement cache.
        statement_cache_size=0 if "-pooler" in DATABASE_URL else 100,
    )

    async with _POOL.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id BIGINT PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                plan TEXT NOT NULL DEFAULT 'free',
                pro_expires_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS quizzes (
                id BIGSERIAL PRIMARY KEY,
                owner_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                source_filename TEXT NOT NULL,
                question_count INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE(owner_id, source_filename)
            );

            CREATE TABLE IF NOT EXISTS questions (
                id BIGSERIAL PRIMARY KEY,
                quiz_id BIGINT NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                source_number INTEGER,
                question TEXT NOT NULL,
                options JSONB NOT NULL,
                correct_index INTEGER NOT NULL,
                UNIQUE(quiz_id, position)
            );

            CREATE TABLE IF NOT EXISTS monthly_imports (
                user_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                month_start DATE NOT NULL,
                import_count INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (user_id, month_start)
            );

            CREATE TABLE IF NOT EXISTS user_preferences (
                user_id BIGINT PRIMARY KEY REFERENCES users(telegram_id) ON DELETE CASCADE,
                shuffle_questions BOOLEAN NOT NULL DEFAULT FALSE,
                shuffle_options BOOLEAN NOT NULL DEFAULT FALSE,
                quiz_mode TEXT NOT NULL DEFAULT 'practice',
                default_group_size INTEGER NOT NULL DEFAULT 50,
                default_timer INTEGER NOT NULL DEFAULT 30,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS ai_monthly_usage (
                user_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                month_start DATE NOT NULL,
                import_count INTEGER NOT NULL DEFAULT 0,
                recovered_questions INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (user_id, month_start)
            );

            CREATE TABLE IF NOT EXISTS attempts (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                quiz_id BIGINT REFERENCES quizzes(id) ON DELETE SET NULL,
                mode TEXT NOT NULL DEFAULT 'private',
                chat_id BIGINT,
                section_index INTEGER,
                total INTEGER NOT NULL,
                correct INTEGER NOT NULL,
                wrong INTEGER NOT NULL,
                unanswered INTEGER NOT NULL DEFAULT 0,
                percent INTEGER NOT NULL,
                best_streak INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE INDEX IF NOT EXISTS idx_quizzes_owner
                ON quizzes(owner_id, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_questions_quiz
                ON questions(quiz_id, position);
            CREATE INDEX IF NOT EXISTS idx_attempts_user
                ON attempts(user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_attempts_quiz
                ON attempts(quiz_id, created_at DESC);
            """
        )
        await conn.execute(
            """
            ALTER TABLE user_preferences
                ADD COLUMN IF NOT EXISTS default_group_size INTEGER NOT NULL DEFAULT 50;
            ALTER TABLE user_preferences
                ADD COLUMN IF NOT EXISTS default_timer INTEGER NOT NULL DEFAULT 30;

            CREATE TABLE IF NOT EXISTS question_performance (
                user_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                quiz_id BIGINT NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
                question_position INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                correct INTEGER NOT NULL DEFAULT 0,
                wrong INTEGER NOT NULL DEFAULT 0,
                unanswered INTEGER NOT NULL DEFAULT 0,
                last_result TEXT,
                last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (user_id, quiz_id, question_position)
            );

            CREATE TABLE IF NOT EXISTS question_bookmarks (
                user_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                quiz_id BIGINT NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
                question_position INTEGER NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (user_id, quiz_id, question_position)
            );

            CREATE INDEX IF NOT EXISTS idx_question_performance_quiz
                ON question_performance(user_id, quiz_id, last_seen_at DESC);
            CREATE INDEX IF NOT EXISTS idx_question_bookmarks_quiz
                ON question_bookmarks(user_id, quiz_id, created_at DESC);

            -- Share links: t.me/<bot>?start=q_<code>
            CREATE TABLE IF NOT EXISTS quiz_shares (
                code TEXT PRIMARY KEY,
                quiz_id BIGINT NOT NULL UNIQUE REFERENCES quizzes(id) ON DELETE CASCADE,
                owner_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                opens INTEGER NOT NULL DEFAULT 0,
                saves INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            -- What each person did with a shared link: opened / saved / started
            CREATE TABLE IF NOT EXISTS share_events (
                id BIGSERIAL PRIMARY KEY,
                code TEXT NOT NULL REFERENCES quiz_shares(code) ON DELETE CASCADE,
                user_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                event TEXT NOT NULL,
                part TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_share_events_code
                ON share_events(code, created_at DESC);
            ALTER TABLE quiz_shares ADD COLUMN IF NOT EXISTS notify BOOLEAN NOT NULL DEFAULT TRUE;
            ALTER TABLE quizzes ADD COLUMN IF NOT EXISTS parser_method TEXT;
            ALTER TABLE quizzes ADD COLUMN IF NOT EXISTS ai_recovered INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE quizzes ADD COLUMN IF NOT EXISTS problem_count INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE quizzes ADD COLUMN IF NOT EXISTS total_blocks INTEGER;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS blocked_at TIMESTAMPTZ;

            CREATE TABLE IF NOT EXISTS payments (
                charge_id TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                stars INTEGER NOT NULL,
                days INTEGER NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                refunded_at TIMESTAMPTZ
            );
            CREATE INDEX IF NOT EXISTS idx_payments_user ON payments(user_id);

            CREATE TABLE IF NOT EXISTS broadcasts (
                id BIGSERIAL PRIMARY KEY,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                sent INTEGER NOT NULL DEFAULT 0,
                deleted_at TIMESTAMPTZ
            );
            CREATE TABLE IF NOT EXISTS broadcast_messages (
                broadcast_id BIGINT NOT NULL REFERENCES broadcasts(id) ON DELETE CASCADE,
                user_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                PRIMARY KEY (broadcast_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS support_map (
                admin_message_id BIGINT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
    logging.info("Persistent quiz database initialized.")
    return True


async def close_pool() -> None:
    global _POOL
    if _POOL is not None:
        await _POOL.close()
        _POOL = None


def is_enabled() -> bool:
    return _POOL is not None


async def ensure_user(user_id: int, username: Optional[str], full_name: Optional[str]) -> None:
    if not _POOL:
        return
    async with _POOL.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (telegram_id, username, full_name)
            VALUES ($1, $2, $3)
            ON CONFLICT (telegram_id) DO UPDATE SET
                username = COALESCE(EXCLUDED.username, users.username),
                full_name = COALESCE(EXCLUDED.full_name, users.full_name),
                updated_at = NOW()
            """,
            user_id,
            username,
            full_name,
        )


async def get_plan_status(user_id: int, free_limit: int = 1) -> Dict[str, Any]:
    if not _POOL:
        return {
            "plan": "free",
            "is_pro": False,
            "imports_used": 0,
            "imports_limit": free_limit,
            "imports_remaining": free_limit,
        }

    async with _POOL.acquire() as conn:
        user = await conn.fetchrow(
            """
            SELECT plan, pro_expires_at,
                   (plan = 'pro' AND (pro_expires_at IS NULL OR pro_expires_at > NOW())) AS is_pro
            FROM users
            WHERE telegram_id=$1
            """,
            user_id,
        )
        used = await conn.fetchval(
            """
            SELECT COALESCE(import_count, 0)
            FROM monthly_imports
            WHERE user_id=$1 AND month_start=date_trunc('month', CURRENT_DATE)::date
            """,
            user_id,
        )

    used = int(used or 0)
    is_pro = bool(user and user["is_pro"])
    plan = user["plan"] if user else "free"
    return {
        "plan": plan,
        "is_pro": is_pro,
        "imports_used": used,
        "imports_limit": None if is_pro else free_limit,
        "imports_remaining": None if is_pro else max(0, free_limit - used),
        "pro_expires_at": user["pro_expires_at"] if user else None,
    }


async def quiz_exists_by_filename(owner_id: int, filename: str) -> bool:
    if not _POOL:
        return False
    async with _POOL.acquire() as conn:
        return bool(
            await conn.fetchval(
                "SELECT 1 FROM quizzes WHERE owner_id=$1 AND source_filename=$2",
                owner_id,
                filename,
            )
        )


async def can_import_new_quiz(owner_id: int, filename: str, free_limit: int = 1) -> Tuple[bool, str]:
    """Allow replacing an already-saved filename without consuming a new monthly slot."""
    if not _POOL:
        return True, "database_disabled"

    if await quiz_exists_by_filename(owner_id, filename):
        return True, "existing_quiz_update"

    status = await get_plan_status(owner_id, free_limit=free_limit)
    if status["is_pro"]:
        return True, "pro"
    if status["imports_used"] < free_limit:
        return True, "free_slot"
    return False, "monthly_limit"


async def record_new_import(user_id: int) -> None:
    if not _POOL:
        return
    async with _POOL.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO monthly_imports (user_id, month_start, import_count)
            VALUES ($1, date_trunc('month', CURRENT_DATE)::date, 1)
            ON CONFLICT (user_id, month_start) DO UPDATE SET
                import_count = monthly_imports.import_count + 1,
                updated_at = NOW()
            """,
            user_id,
        )


async def save_quiz(
    owner_id: int,
    username: Optional[str],
    full_name: Optional[str],
    filename: str,
    questions: List[dict],
    display_name: Optional[str] = None,
    parser_method: Optional[str] = None,
    ai_recovered: int = 0,
    problem_count: int = 0,
    total_blocks: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    if not _POOL:
        return None

    await ensure_user(owner_id, username, full_name)
    name = (display_name or filename.rsplit(".", 1)[0]).strip() or "Quiz"

    async with _POOL.acquire() as conn:
        async with conn.transaction():
            quiz_id = await conn.fetchval(
                "SELECT id FROM quizzes WHERE owner_id=$1 AND source_filename=$2",
                owner_id,
                filename,
            )
            created_new = quiz_id is None

            if quiz_id:
                await conn.execute(
                    """
                    UPDATE quizzes
                    SET name=$1, question_count=$2, updated_at=NOW()
                    WHERE id=$3
                    """,
                    name,
                    len(questions),
                    quiz_id,
                )
                await conn.execute("DELETE FROM question_performance WHERE quiz_id=$1", quiz_id)
                await conn.execute("DELETE FROM question_bookmarks WHERE quiz_id=$1", quiz_id)
                await conn.execute("DELETE FROM questions WHERE quiz_id=$1", quiz_id)
            else:
                quiz_id = await conn.fetchval(
                    """
                    INSERT INTO quizzes (owner_id, name, source_filename, question_count)
                    VALUES ($1, $2, $3, $4)
                    RETURNING id
                    """,
                    owner_id,
                    name,
                    filename,
                    len(questions),
                )

            if parser_method is not None:
                await conn.execute(
                    "UPDATE quizzes SET parser_method=$1, ai_recovered=$2, problem_count=$3, total_blocks=$4 WHERE id=$5",
                    str(parser_method)[:40], int(ai_recovered or 0), int(problem_count or 0),
                    int(total_blocks) if total_blocks is not None else None, quiz_id,
                )

            rows = []
            for pos, item in enumerate(questions, start=1):
                item["position"] = pos
                rows.append(
                    (
                        quiz_id,
                        pos,
                        item.get("number"),
                        item["question"],
                        json.dumps(item["options"], ensure_ascii=False),
                        int(item["correct_index"]),
                    )
                )

            if rows:
                await conn.executemany(
                    """
                    INSERT INTO questions
                        (quiz_id, position, source_number, question, options, correct_index)
                    VALUES ($1, $2, $3, $4, $5::jsonb, $6)
                    """,
                    rows,
                )

    if created_new:
        await record_new_import(owner_id)

    return {"quiz_id": int(quiz_id), "created_new": bool(created_new)}


async def list_quizzes(owner_id: int, limit: int = 50) -> List[Dict[str, Any]]:
    if not _POOL:
        return []
    async with _POOL.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, name, source_filename, question_count, created_at, updated_at
            FROM quizzes
            WHERE owner_id=$1
            ORDER BY updated_at DESC
            LIMIT $2
            """,
            owner_id,
            limit,
        )
    return [dict(r) for r in rows]


async def load_quiz(owner_id: int, quiz_id: int) -> Optional[Dict[str, Any]]:
    if not _POOL:
        return None

    async with _POOL.acquire() as conn:
        quiz = await conn.fetchrow(
            """
            SELECT id, name, source_filename, question_count, created_at, updated_at
            FROM quizzes
            WHERE id=$1 AND owner_id=$2
            """,
            quiz_id,
            owner_id,
        )
        if not quiz:
            return None

        qrows = await conn.fetch(
            """
            SELECT position, source_number, question, options, correct_index
            FROM questions
            WHERE quiz_id=$1
            ORDER BY position
            """,
            quiz_id,
        )

    questions = []
    for row in qrows:
        opts = row["options"]
        if isinstance(opts, str):
            opts = json.loads(opts)
        questions.append(
            {
                "number": row["source_number"] or row["position"],
                "position": int(row["position"]),
                "question": row["question"],
                "options": list(opts),
                "correct_index": int(row["correct_index"]),
            }
        )

    result = dict(quiz)
    result["questions"] = questions
    return result


async def delete_quiz(owner_id: int, quiz_id: int) -> bool:
    if not _POOL:
        return False
    async with _POOL.acquire() as conn:
        status = await conn.execute(
            "DELETE FROM quizzes WHERE id=$1 AND owner_id=$2",
            quiz_id,
            owner_id,
        )
    return status.endswith("1")


async def save_attempt(
    user_id: int,
    username: Optional[str],
    full_name: Optional[str],
    quiz_id: Optional[int],
    mode: str,
    chat_id: Optional[int],
    section_index: Optional[int],
    total: int,
    correct: int,
    wrong: int,
    unanswered: int,
    percent: int,
    best_streak: int,
) -> Optional[int]:
    if not _POOL:
        return None

    await ensure_user(user_id, username, full_name)
    async with _POOL.acquire() as conn:
        return await conn.fetchval(
            """
            INSERT INTO attempts
                (user_id, quiz_id, mode, chat_id, section_index,
                 total, correct, wrong, unanswered, percent, best_streak)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
            RETURNING id
            """,
            user_id,
            quiz_id,
            mode,
            chat_id,
            section_index,
            total,
            correct,
            wrong,
            unanswered,
            percent,
            best_streak,
        )


async def list_recent_attempts(user_id: int, limit: int = 10) -> List[Dict[str, Any]]:
    if not _POOL:
        return []
    async with _POOL.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT a.id, a.mode, a.section_index, a.total, a.correct, a.wrong,
                   a.unanswered, a.percent, a.best_streak, a.created_at,
                   q.name AS quiz_name
            FROM attempts a
            LEFT JOIN quizzes q ON q.id=a.quiz_id
            WHERE a.user_id=$1
            ORDER BY a.created_at DESC
            LIMIT $2
            """,
            user_id,
            limit,
        )
    return [dict(r) for r in rows]


DEFAULT_PREFERENCES = {
    "shuffle_questions": False,
    "shuffle_options": False,
    # quiz_mode is retained for backward DB compatibility but is NOT auto-applied.
    "quiz_mode": "practice",
    "default_group_size": 50,
    "default_timer": 30,
}


async def get_user_preferences(user_id: int) -> Dict[str, Any]:
    if not _POOL:
        return dict(DEFAULT_PREFERENCES)
    async with _POOL.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT shuffle_questions, shuffle_options, quiz_mode,
                   default_group_size, default_timer
            FROM user_preferences
            WHERE user_id=$1
            """,
            user_id,
        )
    if not row:
        return dict(DEFAULT_PREFERENCES)
    result = dict(DEFAULT_PREFERENCES)
    result.update(dict(row))
    if result.get("default_group_size") not in (30, 40, 50, 100):
        result["default_group_size"] = 50
    if result.get("default_timer") not in (10, 15, 20, 30, 40, 60, 120):
        result["default_timer"] = 30
    return result


async def update_user_preferences(
    user_id: int,
    username: Optional[str] = None,
    full_name: Optional[str] = None,
    **changes,
) -> Dict[str, Any]:
    if not _POOL:
        result = dict(DEFAULT_PREFERENCES)
        result.update(changes)
        return result

    await ensure_user(user_id, username, full_name)
    current = await get_user_preferences(user_id)
    current.update(changes)

    group_size = int(current.get("default_group_size", 50))
    timer = int(current.get("default_timer", 30))
    if group_size not in (30, 40, 50, 100):
        group_size = 50
    if timer not in (10, 15, 20, 30, 40, 60, 120):
        timer = 30

    async with _POOL.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO user_preferences
                (user_id, shuffle_questions, shuffle_options, quiz_mode,
                 default_group_size, default_timer)
            VALUES ($1,$2,$3,$4,$5,$6)
            ON CONFLICT (user_id) DO UPDATE SET
                shuffle_questions=EXCLUDED.shuffle_questions,
                shuffle_options=EXCLUDED.shuffle_options,
                quiz_mode=EXCLUDED.quiz_mode,
                default_group_size=EXCLUDED.default_group_size,
                default_timer=EXCLUDED.default_timer,
                updated_at=NOW()
            """,
            user_id,
            bool(current.get("shuffle_questions", False)),
            bool(current.get("shuffle_options", False)),
            current.get("quiz_mode", "practice"),
            group_size,
            timer,
        )
    return {
        "shuffle_questions": bool(current.get("shuffle_questions", False)),
        "shuffle_options": bool(current.get("shuffle_options", False)),
        "quiz_mode": current.get("quiz_mode", "practice"),
        "default_group_size": group_size,
        "default_timer": timer,
    }


async def rename_quiz(owner_id: int, quiz_id: int, new_name: str) -> bool:
    if not _POOL:
        return False
    new_name = (new_name or "").strip()
    if not new_name:
        return False
    async with _POOL.acquire() as conn:
        status = await conn.execute(
            """
            UPDATE quizzes SET name=$1, updated_at=NOW()
            WHERE id=$2 AND owner_id=$3
            """,
            new_name[:120], quiz_id, owner_id,
        )
    return status.endswith("1")


async def list_quiz_attempts(owner_id: int, quiz_id: int, limit: int = 10) -> List[Dict[str, Any]]:
    if not _POOL:
        return []
    async with _POOL.acquire() as conn:
        allowed = await conn.fetchval(
            "SELECT 1 FROM quizzes WHERE id=$1 AND owner_id=$2",
            quiz_id, owner_id,
        )
        if not allowed:
            return []
        rows = await conn.fetch(
            """
            SELECT id, mode, section_index, total, correct, wrong,
                   unanswered, percent, best_streak, created_at
            FROM attempts
            WHERE user_id=$1 AND quiz_id=$2
            ORDER BY created_at DESC
            LIMIT $3
            """,
            owner_id, quiz_id, limit,
        )
    return [dict(r) for r in rows]
async def record_question_outcomes(
    user_id: int,
    quiz_id: int,
    outcomes: List[Dict[str, Any]],
) -> None:
    """Persist per-question private/review outcomes for smart Pro revision."""
    if not _POOL or not outcomes:
        return

    async with _POOL.acquire() as conn:
        owned = await conn.fetchval(
            "SELECT 1 FROM quizzes WHERE id=$1 AND owner_id=$2",
            quiz_id, user_id,
        )
        if not owned:
            return

        rows = []
        for item in outcomes:
            try:
                position = int(item["position"])
            except Exception:
                continue
            result = str(item.get("result") or "")
            if result not in ("correct", "wrong", "unanswered"):
                continue
            rows.append((
                user_id, quiz_id, position,
                1 if result == "correct" else 0,
                1 if result == "wrong" else 0,
                1 if result == "unanswered" else 0,
                result,
            ))

        if not rows:
            return

        await conn.executemany(
            """
            INSERT INTO question_performance
                (user_id, quiz_id, question_position, attempts,
                 correct, wrong, unanswered, last_result)
            VALUES ($1,$2,$3,1,$4,$5,$6,$7)
            ON CONFLICT (user_id, quiz_id, question_position) DO UPDATE SET
                attempts = question_performance.attempts + 1,
                correct = question_performance.correct + EXCLUDED.correct,
                wrong = question_performance.wrong + EXCLUDED.wrong,
                unanswered = question_performance.unanswered + EXCLUDED.unanswered,
                last_result = EXCLUDED.last_result,
                last_seen_at = NOW()
            """,
            rows,
        )


async def toggle_bookmark(user_id: int, quiz_id: int, position: int) -> bool:
    """Toggle a bookmark; return True when bookmark is now ON."""
    if not _POOL:
        return False
    async with _POOL.acquire() as conn:
        owned = await conn.fetchval(
            "SELECT 1 FROM quizzes WHERE id=$1 AND owner_id=$2",
            quiz_id, user_id,
        )
        if not owned:
            return False
        exists = await conn.fetchval(
            """
            SELECT 1 FROM question_bookmarks
            WHERE user_id=$1 AND quiz_id=$2 AND question_position=$3
            """,
            user_id, quiz_id, int(position),
        )
        if exists:
            await conn.execute(
                """
                DELETE FROM question_bookmarks
                WHERE user_id=$1 AND quiz_id=$2 AND question_position=$3
                """,
                user_id, quiz_id, int(position),
            )
            return False
        await conn.execute(
            """
            INSERT INTO question_bookmarks (user_id, quiz_id, question_position)
            VALUES ($1,$2,$3)
            ON CONFLICT DO NOTHING
            """,
            user_id, quiz_id, int(position),
        )
        return True


async def list_bookmark_positions(user_id: int, quiz_id: int) -> List[int]:
    if not _POOL:
        return []
    async with _POOL.acquire() as conn:
        owned = await conn.fetchval(
            "SELECT 1 FROM quizzes WHERE id=$1 AND owner_id=$2",
            quiz_id, user_id,
        )
        if not owned:
            return []
        rows = await conn.fetch(
            """
            SELECT question_position
            FROM question_bookmarks
            WHERE user_id=$1 AND quiz_id=$2
            ORDER BY question_position
            """,
            user_id, quiz_id,
        )
    return [int(r["question_position"]) for r in rows]


async def list_question_performance(user_id: int, quiz_id: int) -> List[Dict[str, Any]]:
    if not _POOL:
        return []
    async with _POOL.acquire() as conn:
        owned = await conn.fetchval(
            "SELECT 1 FROM quizzes WHERE id=$1 AND owner_id=$2",
            quiz_id, user_id,
        )
        if not owned:
            return []
        rows = await conn.fetch(
            """
            SELECT question_position, attempts, correct, wrong, unanswered,
                   last_result, last_seen_at
            FROM question_performance
            WHERE user_id=$1 AND quiz_id=$2
            ORDER BY question_position
            """,
            user_id, quiz_id,
        )
    return [dict(r) for r in rows]


async def get_quiz_advanced_stats(user_id: int, quiz_id: int) -> Dict[str, Any]:
    if not _POOL:
        return {}
    async with _POOL.acquire() as conn:
        owned = await conn.fetchval(
            "SELECT 1 FROM quizzes WHERE id=$1 AND owner_id=$2",
            quiz_id, user_id,
        )
        if not owned:
            return {}

        agg = await conn.fetchrow(
            """
            SELECT COUNT(*)::int AS attempt_count,
                   COALESCE(ROUND(AVG(percent)), 0)::int AS average_percent,
                   COALESCE(MAX(percent), 0)::int AS best_percent,
                   COALESCE(MAX(best_streak), 0)::int AS best_streak
            FROM attempts
            WHERE user_id=$1 AND quiz_id=$2
            """,
            user_id, quiz_id,
        )
        latest = await conn.fetchval(
            """
            SELECT percent FROM attempts
            WHERE user_id=$1 AND quiz_id=$2
            ORDER BY created_at DESC LIMIT 1
            """,
            user_id, quiz_id,
        )
        perf = await conn.fetch(
            """
            SELECT attempts, correct, wrong, unanswered, last_result
            FROM question_performance
            WHERE user_id=$1 AND quiz_id=$2
            """,
            user_id, quiz_id,
        )
        bookmarks = await conn.fetchval(
            """
            SELECT COUNT(*) FROM question_bookmarks
            WHERE user_id=$1 AND quiz_id=$2
            """,
            user_id, quiz_id,
        )

    weak_count = 0
    stable_count = 0
    practiced_count = 0
    for row in perf:
        attempts = int(row["attempts"] or 0)
        correct = int(row["correct"] or 0)
        wrong = int(row["wrong"] or 0)
        unanswered = int(row["unanswered"] or 0)
        if attempts <= 0:
            continue
        practiced_count += 1
        accuracy = correct / attempts
        if (wrong + unanswered) > 0 and (accuracy < 0.80 or row["last_result"] != "correct"):
            weak_count += 1
        if attempts >= 2 and accuracy >= 0.80 and row["last_result"] == "correct":
            stable_count += 1

    return {
        "attempt_count": int(agg["attempt_count"] or 0),
        "average_percent": int(agg["average_percent"] or 0),
        "best_percent": int(agg["best_percent"] or 0),
        "latest_percent": int(latest or 0),
        "best_streak": int(agg["best_streak"] or 0),
        "practiced_questions": practiced_count,
        "weak_questions": weak_count,
        "stable_questions": stable_count,
        "bookmarks": int(bookmarks or 0),
    }


async def get_user_advanced_stats(user_id: int) -> Dict[str, Any]:
    if not _POOL:
        return {}
    async with _POOL.acquire() as conn:
        agg = await conn.fetchrow(
            """
            SELECT COUNT(*)::int AS attempt_count,
                   COUNT(DISTINCT quiz_id)::int AS quiz_count,
                   COALESCE(ROUND(AVG(percent)), 0)::int AS average_percent,
                   COALESCE(MAX(percent), 0)::int AS best_percent,
                   COALESCE(MAX(best_streak), 0)::int AS best_streak
            FROM attempts
            WHERE user_id=$1
            """,
            user_id,
        )
        perf = await conn.fetch(
            """
            SELECT attempts, correct, wrong, unanswered, last_result
            FROM question_performance
            WHERE user_id=$1
            """,
            user_id,
        )
        bookmarks = await conn.fetchval(
            "SELECT COUNT(*) FROM question_bookmarks WHERE user_id=$1",
            user_id,
        )

    weak_count = 0
    for row in perf:
        attempts = int(row["attempts"] or 0)
        if attempts <= 0:
            continue
        correct = int(row["correct"] or 0)
        mistakes = int(row["wrong"] or 0) + int(row["unanswered"] or 0)
        accuracy = correct / attempts
        if mistakes > 0 and (accuracy < 0.80 or row["last_result"] != "correct"):
            weak_count += 1

    return {
        "attempt_count": int(agg["attempt_count"] or 0),
        "quiz_count": int(agg["quiz_count"] or 0),
        "average_percent": int(agg["average_percent"] or 0),
        "best_percent": int(agg["best_percent"] or 0),
        "best_streak": int(agg["best_streak"] or 0),
        "weak_questions": weak_count,
        "bookmarks": int(bookmarks or 0),
    }


async def get_ai_usage(user_id: int) -> Dict[str, int]:
    if not _POOL:
        return {"imports_used": 0, "recovered_questions": 0}

    async with _POOL.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT import_count, recovered_questions
            FROM ai_monthly_usage
            WHERE user_id=$1
              AND month_start=date_trunc('month', CURRENT_DATE)::date
            """,
            user_id,
        )

    if not row:
        return {"imports_used": 0, "recovered_questions": 0}
    return {
        "imports_used": int(row["import_count"] or 0),
        "recovered_questions": int(row["recovered_questions"] or 0),
    }


async def can_use_ai_import(user_id: int, monthly_limit: int) -> Tuple[bool, Dict[str, int]]:
    usage = await get_ai_usage(user_id)
    return usage["imports_used"] < monthly_limit, usage


async def record_ai_import(user_id: int, recovered_questions: int) -> None:
    if not _POOL:
        return

    async with _POOL.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO ai_monthly_usage
                (user_id, month_start, import_count, recovered_questions)
            VALUES (
                $1,
                date_trunc('month', CURRENT_DATE)::date,
                1,
                $2
            )
            ON CONFLICT (user_id, month_start) DO UPDATE SET
                import_count = ai_monthly_usage.import_count + 1,
                recovered_questions = ai_monthly_usage.recovered_questions + EXCLUDED.recovered_questions,
                updated_at = NOW()
            """,
            user_id,
            max(0, int(recovered_questions)),
        )


async def grant_pro(
    user_id: int,
    days: int,
    username: Optional[str] = None,
    full_name: Optional[str] = None,
) -> None:
    """Grant/extend Pro from now for manual testing/activation."""
    if not _POOL:
        raise RuntimeError("Database is disabled")

    days = max(1, int(days))
    await ensure_user(user_id, username, full_name)

    async with _POOL.acquire() as conn:
        await conn.execute(
            """
            UPDATE users
            SET plan='pro',
                pro_expires_at=GREATEST(
                    COALESCE(pro_expires_at, NOW()),
                    NOW()
                ) + make_interval(days => $2::int),
                updated_at=NOW()
            WHERE telegram_id=$1
            """,
            user_id,
            days,
        )


async def revoke_pro(user_id: int) -> None:
    if not _POOL:
        raise RuntimeError("Database is disabled")

    async with _POOL.acquire() as conn:
        await conn.execute(
            """
            UPDATE users
            SET plan='free',
                pro_expires_at=NULL,
                updated_at=NOW()
            WHERE telegram_id=$1
            """,
            user_id,
        )

async def duplicate_quiz(owner_id: int, quiz_id: int) -> Optional[Dict[str, Any]]:
    """Create a private copy of a saved quiz without consuming an import slot."""
    if not _POOL:
        return None

    async with _POOL.acquire() as conn:
        async with conn.transaction():
            quiz = await conn.fetchrow(
                """
                SELECT id, name, source_filename, question_count
                FROM quizzes WHERE id=$1 AND owner_id=$2
                """,
                quiz_id, owner_id,
            )
            if not quiz:
                return None

            base_name = str(quiz["name"] or "Test")
            base_file = str(quiz["source_filename"] or "quiz.docx")
            stem, dot, ext = base_file.rpartition(".")
            if not dot:
                stem, ext = base_file, "docx"

            # Make a unique source filename because quizzes use (owner, source_filename)
            # as their persistent identity.
            suffix = 1
            while True:
                source_filename = f"{stem}_nusxa_{suffix}.{ext}"
                exists = await conn.fetchval(
                    "SELECT 1 FROM quizzes WHERE owner_id=$1 AND source_filename=$2",
                    owner_id, source_filename,
                )
                if not exists:
                    break
                suffix += 1

            new_name = f"{base_name} — nusxa {suffix}"
            new_id = await conn.fetchval(
                """
                INSERT INTO quizzes (owner_id, name, source_filename, question_count)
                VALUES ($1,$2,$3,$4)
                RETURNING id
                """,
                owner_id, new_name, source_filename, int(quiz["question_count"] or 0),
            )

            await conn.execute(
                """
                INSERT INTO questions
                    (quiz_id, position, source_number, question, options, correct_index)
                SELECT $1, position, source_number, question, options, correct_index
                FROM questions
                WHERE quiz_id=$2
                ORDER BY position
                """,
                new_id, quiz_id,
            )

    return {"quiz_id": int(new_id), "name": new_name, "source_filename": source_filename}


async def reset_quiz_progress(
    user_id: int,
    quiz_id: int,
    keep_bookmarks: bool = True,
    verify: bool = False,
):
    """
    Reset attempt/per-question learning history for one owned quiz.

    With verify=True returns:
      {"ok": bool, "attempts": 0, "performance": 0, "bookmarks": N}
    Otherwise returns a legacy boolean.
    """
    if not _POOL:
        return {"ok": False} if verify else False

    async with _POOL.acquire() as conn:
        async with conn.transaction():
            owned = await conn.fetchval(
                "SELECT 1 FROM quizzes WHERE id=$1 AND owner_id=$2",
                quiz_id,
                user_id,
            )
            if not owned:
                return {"ok": False} if verify else False

            await conn.execute(
                "DELETE FROM attempts WHERE user_id=$1 AND quiz_id=$2",
                user_id,
                quiz_id,
            )
            await conn.execute(
                "DELETE FROM question_performance WHERE user_id=$1 AND quiz_id=$2",
                user_id,
                quiz_id,
            )

            if not keep_bookmarks:
                await conn.execute(
                    "DELETE FROM question_bookmarks WHERE user_id=$1 AND quiz_id=$2",
                    user_id,
                    quiz_id,
                )

            attempts_left = int(await conn.fetchval(
                "SELECT COUNT(*) FROM attempts WHERE user_id=$1 AND quiz_id=$2",
                user_id,
                quiz_id,
            ) or 0)
            performance_left = int(await conn.fetchval(
                """
                SELECT COUNT(*) FROM question_performance
                WHERE user_id=$1 AND quiz_id=$2
                """,
                user_id,
                quiz_id,
            ) or 0)
            bookmarks_left = int(await conn.fetchval(
                """
                SELECT COUNT(*) FROM question_bookmarks
                WHERE user_id=$1 AND quiz_id=$2
                """,
                user_id,
                quiz_id,
            ) or 0)

    ok = attempts_left == 0 and performance_left == 0

    if verify:
        return {
            "ok": ok,
            "attempts": attempts_left,
            "performance": performance_left,
            "bookmarks": bookmarks_left,
        }
    return ok


async def get_quiz_progress_trend(user_id: int, quiz_id: int) -> Dict[str, Any]:
    """Return first/recent averages and weakness bucket counts for Pro statistics."""
    if not _POOL:
        return {}
    async with _POOL.acquire() as conn:
        owned = await conn.fetchval(
            "SELECT 1 FROM quizzes WHERE id=$1 AND owner_id=$2",
            quiz_id, user_id,
        )
        if not owned:
            return {}

        first_rows = await conn.fetch(
            """
            SELECT percent FROM attempts
            WHERE user_id=$1 AND quiz_id=$2
            ORDER BY created_at ASC LIMIT 5
            """,
            user_id, quiz_id,
        )
        recent_rows = await conn.fetch(
            """
            SELECT percent FROM attempts
            WHERE user_id=$1 AND quiz_id=$2
            ORDER BY created_at DESC LIMIT 5
            """,
            user_id, quiz_id,
        )
        perf = await conn.fetch(
            """
            SELECT attempts, correct, wrong, unanswered, last_result
            FROM question_performance
            WHERE user_id=$1 AND quiz_id=$2
            """,
            user_id, quiz_id,
        )

    first_values = [int(r["percent"] or 0) for r in first_rows]
    recent_values = [int(r["percent"] or 0) for r in recent_rows]
    first_average = round(sum(first_values) / len(first_values)) if first_values else 0
    recent_average = round(sum(recent_values) / len(recent_values)) if recent_values else 0

    buckets = {"red": 0, "orange": 0, "yellow": 0, "stable": 0}
    for row in perf:
        attempts = max(0, int(row["attempts"] or 0))
        correct = max(0, int(row["correct"] or 0))
        mistakes = max(0, int(row["wrong"] or 0)) + max(0, int(row["unanswered"] or 0))
        if attempts <= 0:
            continue
        accuracy = correct / attempts
        last = row["last_result"] or ""
        if mistakes <= 0 or (accuracy >= 0.80 and last == "correct"):
            if attempts >= 2 and accuracy >= 0.80 and last == "correct":
                buckets["stable"] += 1
            continue
        if attempts >= 2 and accuracy <= 0.40:
            buckets["red"] += 1
        elif accuracy <= 0.65:
            buckets["orange"] += 1
        else:
            buckets["yellow"] += 1

    return {
        "first_average": int(first_average),
        "recent_average": int(recent_average),
        "improvement": int(recent_average - first_average) if first_values and recent_values else 0,
        "recent_sample": len(recent_values),
        "first_sample": len(first_values),
        **buckets,
    }


# ---------------------------------------------------------------------------
# Sharing a quiz with other people
# ---------------------------------------------------------------------------

def _new_share_code() -> str:
    import secrets
    # 10 url-safe characters; deep-link payloads allow A-Z a-z 0-9 _ -
    return secrets.token_urlsafe(8)[:10].replace("-", "x").replace("_", "y")


async def get_or_create_share(owner_id: int, quiz_id: int) -> Optional[str]:
    """Return the quiz's share code, creating one the first time."""
    if not _POOL:
        return None
    async with _POOL.acquire() as conn:
        owned = await conn.fetchval(
            "SELECT 1 FROM quizzes WHERE id=$1 AND owner_id=$2", quiz_id, owner_id
        )
        if not owned:
            return None
        code = await conn.fetchval("SELECT code FROM quiz_shares WHERE quiz_id=$1", quiz_id)
        if code:
            return str(code)
        for _ in range(5):
            code = _new_share_code()
            try:
                await conn.execute(
                    "INSERT INTO quiz_shares (code, quiz_id, owner_id) VALUES ($1,$2,$3)",
                    code, quiz_id, owner_id,
                )
                return code
            except asyncpg.UniqueViolationError:
                existing = await conn.fetchval(
                    "SELECT code FROM quiz_shares WHERE quiz_id=$1", quiz_id
                )
                if existing:
                    return str(existing)
    return None


async def get_share(code: str, viewer_id: Optional[int] = None, count_open: bool = True) -> Optional[Dict[str, Any]]:
    """Public info about a shared quiz (no questions)."""
    if not _POOL or not code:
        return None
    async with _POOL.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT s.code, s.quiz_id, s.owner_id, s.opens, s.saves,
                   q.name, q.question_count,
                   u.full_name AS owner_name, u.username AS owner_username
            FROM quiz_shares s
            JOIN quizzes q ON q.id = s.quiz_id
            LEFT JOIN users u ON u.telegram_id = s.owner_id
            WHERE s.code=$1
            """,
            code,
        )
        if not row:
            return None
        if count_open and (viewer_id is None or int(viewer_id) != int(row["owner_id"])):
            await conn.execute("UPDATE quiz_shares SET opens = opens + 1 WHERE code=$1", code)
    return dict(row)


async def save_shared_quiz(
    user_id: int, code: str, first: Optional[int] = None, last: Optional[int] = None
) -> Optional[Dict[str, Any]]:
    """
    Copy a shared quiz - or only questions first..last of it - into the
    user's own library (once per user and range). A shared copy never counts
    as a new import. Returns {"quiz_id", "name", "count", "already": bool}.
    """
    if not _POOL:
        return None
    ranged = first is not None and last is not None
    source_filename = f"shared_{code}_{first}_{last}.quiz" if ranged else f"shared_{code}.quiz"
    async with _POOL.acquire() as conn:
        async with conn.transaction():
            share = await conn.fetchrow(
                """
                SELECT s.quiz_id, s.owner_id, q.name, q.question_count
                FROM quiz_shares s JOIN quizzes q ON q.id = s.quiz_id
                WHERE s.code=$1
                """,
                code,
            )
            if not share:
                return None
            total = int(share["question_count"] or 0)
            if ranged and not (1 <= first <= last <= max(total, 1)):
                return None

            if int(share["owner_id"]) == int(user_id):
                return {"quiz_id": int(share["quiz_id"]), "name": share["name"],
                        "count": total, "already": True}

            existing = await conn.fetchrow(
                "SELECT id, name, question_count FROM quizzes WHERE owner_id=$1 AND source_filename=$2",
                user_id, source_filename,
            )
            if existing:
                return {"quiz_id": int(existing["id"]), "name": existing["name"],
                        "count": int(existing["question_count"] or 0), "already": True}

            lo, hi = (first, last) if ranged else (1, max(total, 1) + 100000)
            count = int(await conn.fetchval(
                "SELECT COUNT(*) FROM questions WHERE quiz_id=$1 AND position BETWEEN $2 AND $3",
                int(share["quiz_id"]), lo, hi,
            ) or 0)
            if count == 0:
                return None
            name = f"{share['name']} ({first}–{last})" if ranged else share["name"]

            new_id = await conn.fetchval(
                """
                INSERT INTO quizzes (owner_id, name, source_filename, question_count)
                VALUES ($1,$2,$3,$4) RETURNING id
                """,
                user_id, name, source_filename, count,
            )
            await conn.execute(
                """
                INSERT INTO questions
                    (quiz_id, position, source_number, question, options, correct_index)
                SELECT $1, ROW_NUMBER() OVER (ORDER BY position), source_number,
                       question, options, correct_index
                FROM questions
                WHERE quiz_id=$2 AND position BETWEEN $3 AND $4
                """,
                new_id, int(share["quiz_id"]), lo, hi,
            )
            await conn.execute("UPDATE quiz_shares SET saves = saves + 1 WHERE code=$1", code)
    return {"quiz_id": int(new_id), "name": name, "count": count, "already": False}


async def log_share_event(code: str, user_id: int, event: str, part: Optional[str] = None) -> None:
    if not _POOL or not code:
        return
    try:
        async with _POOL.acquire() as conn:
            await conn.execute(
                "INSERT INTO share_events (code, user_id, event, part) VALUES ($1,$2,$3,$4)",
                code, user_id, event, part,
            )
    except Exception:
        logging.exception("Could not log share event")


def share_code_from_filename(source_filename: str) -> Optional[Tuple[str, Optional[str]]]:
    """'shared_AbC123xyz_31_60.quiz' -> ('AbC123xyz', '31–60')."""
    import re as _re
    m = _re.fullmatch(r"shared_([A-Za-z0-9]{6,20})(?:_(\d+)_(\d+))?\.quiz", source_filename or "")
    if not m:
        return None
    part = f"{m.group(2)}–{m.group(3)}" if m.group(2) else None
    return m.group(1), part


async def get_share_report(owner_id: Optional[int], quiz_id: int) -> Optional[Dict[str, Any]]:
    """
    Who opened a shared quiz, who took a copy, every finished attempt, and
    the questions people miss most. owner_id=None: any author (bot admin).
    The author's own attempts are always left out.
    """
    if not _POOL:
        return None
    async with _POOL.acquire() as conn:
        share = await conn.fetchrow(
            """
            SELECT s.code, s.opens, s.saves, s.created_at, s.owner_id, q.name, q.question_count,
                   u.full_name AS author_name, u.username AS author_username
            FROM quiz_shares s JOIN quizzes q ON q.id = s.quiz_id
            LEFT JOIN users u ON u.telegram_id = s.owner_id
            WHERE s.quiz_id=$1 AND ($2::bigint IS NULL OR s.owner_id=$2)
            """,
            quiz_id, owner_id,
        )
        if not share:
            return None
        owner_id = int(share["owner_id"])
        code = share["code"]
        pattern = f"shared\\_{code}%"

        people = await conn.fetch(
            """
            WITH copies AS (
                SELECT id, owner_id AS user_id, name, source_filename, created_at
                FROM quizzes
                WHERE source_filename LIKE $1 ESCAPE '\\'
            ),
            ev AS (
                SELECT user_id,
                       MIN(created_at) FILTER (WHERE event='opened')  AS opened_at,
                       MAX(created_at) FILTER (WHERE event='started') AS started_at,
                       COUNT(*)        FILTER (WHERE event='started') AS starts
                FROM share_events WHERE code=$2 GROUP BY user_id
            ),
            att AS (
                SELECT c.user_id,
                       COUNT(a.id)        AS attempts,
                       MAX(a.percent)     AS best_percent,
                       SUM(a.correct)     AS correct,
                       SUM(a.wrong)       AS wrong,
                       SUM(a.unanswered)  AS unanswered,
                       MAX(a.created_at)  AS last_at
                FROM copies c JOIN attempts a ON a.quiz_id = c.id
                GROUP BY c.user_id
            ),
            last_att AS (
                SELECT DISTINCT ON (c.user_id) c.user_id, a.percent AS last_percent,
                       a.correct AS last_correct, a.total AS last_total
                FROM copies c JOIN attempts a ON a.quiz_id = c.id
                ORDER BY c.user_id, a.created_at DESC
            ),
            parts AS (
                SELECT user_id, STRING_AGG(source_filename, ' ' ORDER BY created_at) AS files,
                       MIN(created_at) AS saved_at
                FROM copies GROUP BY user_id
            ),
            everyone AS (
                SELECT user_id FROM ev UNION SELECT user_id FROM copies
            )
            SELECT e.user_id, u.full_name, u.username,
                   ev.opened_at, p.saved_at, p.files, ev.started_at, COALESCE(ev.starts,0) AS starts,
                   COALESCE(att.attempts,0) AS attempts, att.best_percent,
                   la.last_percent, la.last_correct, la.last_total,
                   COALESCE(att.correct,0) AS correct, COALESCE(att.wrong,0) AS wrong,
                   COALESCE(att.unanswered,0) AS unanswered, att.last_at
            FROM everyone e
            LEFT JOIN users u   ON u.telegram_id = e.user_id
            LEFT JOIN ev        ON ev.user_id = e.user_id
            LEFT JOIN parts p   ON p.user_id = e.user_id
            LEFT JOIN att       ON att.user_id = e.user_id
            LEFT JOIN last_att la ON la.user_id = e.user_id
            WHERE e.user_id <> $3
            ORDER BY COALESCE(att.last_at, ev.started_at, p.saved_at, ev.opened_at) DESC NULLS LAST
            """,
            pattern, code, owner_id,
        )

        attempts = await conn.fetch(
            """
            SELECT u.full_name, u.username, c.name AS part_name, a.mode, a.section_index,
                   a.total, a.correct, a.wrong, a.unanswered, a.percent, a.created_at
            FROM quizzes c
            JOIN attempts a ON a.quiz_id = c.id
            LEFT JOIN users u ON u.telegram_id = a.user_id
            WHERE c.source_filename LIKE $1 ESCAPE '\\' AND a.user_id <> $2
            ORDER BY a.created_at DESC
            LIMIT 2000
            """,
            pattern, owner_id,
        )

        hardest = await conn.fetch(
            """
            SELECT qs.source_number, LEFT(qs.question, 200) AS question,
                   SUM(p.attempts) AS answers,
                   SUM(p.wrong + p.unanswered) AS missed,
                   COUNT(DISTINCT p.user_id) AS people
            FROM quizzes c
            JOIN question_performance p ON p.quiz_id = c.id
            JOIN questions qs ON qs.quiz_id = c.id AND qs.position = p.question_position
            WHERE c.source_filename LIKE $1 ESCAPE '\\' AND p.user_id <> $2
            GROUP BY qs.source_number, LEFT(qs.question, 200)
            HAVING SUM(p.attempts) >= 2 AND SUM(p.wrong + p.unanswered) > 0
            ORDER BY SUM(p.wrong + p.unanswered)::float / SUM(p.attempts) DESC, SUM(p.attempts) DESC
            LIMIT 20
            """,
            pattern, owner_id,
        )

    people_list = []
    for r in people:
        d = dict(r)
        parts = []
        for f in (d.pop("files") or "").split():
            parsed = share_code_from_filename(f)
            parts.append(parsed[1] if parsed and parsed[1] else "butun test")
        d["parts"] = parts
        people_list.append(d)

    return {
        "code": code,
        "name": share["name"],
        "author_id": owner_id,
        "author_name": share["author_name"],
        "author_username": share["author_username"],
        "question_count": int(share["question_count"] or 0),
        "opens": int(share["opens"] or 0),
        "saves": int(share["saves"] or 0),
        "people": people_list,
        "attempts": [dict(r) for r in attempts],
        "hardest": [dict(r) for r in hardest],
    }


async def get_share_brief(code: str) -> Optional[Dict[str, Any]]:
    """Owner and notification setting of a share (no counters touched)."""
    if not _POOL or not code:
        return None
    async with _POOL.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT s.code, s.quiz_id, s.owner_id, s.notify, q.name,
                   u.full_name AS author_name, u.username AS author_username
            FROM quiz_shares s JOIN quizzes q ON q.id = s.quiz_id
            LEFT JOIN users u ON u.telegram_id = s.owner_id
            WHERE s.code=$1
            """,
            code,
        )
    return dict(row) if row else None


async def get_share_for_quiz(owner_id: Optional[int], quiz_id: int) -> Optional[Dict[str, Any]]:
    """owner_id=None: any author (bot admin)."""
    if not _POOL:
        return None
    async with _POOL.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT code, opens, saves, notify FROM quiz_shares "
            "WHERE quiz_id=$1 AND ($2::bigint IS NULL OR owner_id=$2)",
            quiz_id, owner_id,
        )
    return dict(row) if row else None


async def set_share_notify(owner_id: Optional[int], quiz_id: int, notify: bool) -> bool:
    """owner_id=None: any author (bot admin)."""
    if not _POOL:
        return False
    async with _POOL.acquire() as conn:
        done = await conn.execute(
            "UPDATE quiz_shares SET notify=$3 WHERE quiz_id=$1 AND ($2::bigint IS NULL OR owner_id=$2)",
            quiz_id, owner_id, notify,
        )
    return done.endswith("1")


async def list_my_shares(owner_id: Optional[int]) -> List[Dict[str, Any]]:
    """Shared tests with quick numbers, newest activity first.
    owner_id=None: every author's shares (bot admin)."""
    if not _POOL:
        return []
    async with _POOL.acquire() as conn:
        rows = await conn.fetch(
            r"""
            SELECT s.quiz_id, q.name, q.question_count, s.opens, s.saves, s.owner_id,
                   u.full_name AS author_name, u.username AS author_username,
                   (SELECT COUNT(DISTINCT a.user_id)
                      FROM quizzes c JOIN attempts a ON a.quiz_id = c.id
                     WHERE c.source_filename LIKE 'shared\_' || s.code || '%' ESCAPE '\'
                       AND a.user_id <> s.owner_id) AS finished,
                   GREATEST(
                       s.created_at,
                       COALESCE((SELECT MAX(e.created_at) FROM share_events e WHERE e.code = s.code), s.created_at)
                   ) AS last_activity
            FROM quiz_shares s JOIN quizzes q ON q.id = s.quiz_id
            LEFT JOIN users u ON u.telegram_id = s.owner_id
            WHERE ($1::bigint IS NULL OR s.owner_id = $1)
            ORDER BY last_activity DESC
            LIMIT 30
            """,
            owner_id,
        )
    return [dict(r) for r in rows]


async def get_share_person(quiz_id: int, user_id: int) -> Optional[Dict[str, Any]]:
    """
    Everything one person did with a shared quiz (bot admin view):
    events, the parts they took, every attempt, and the questions they miss.
    """
    if not _POOL:
        return None
    async with _POOL.acquire() as conn:
        share = await conn.fetchrow(
            "SELECT s.code, s.owner_id, q.name FROM quiz_shares s "
            "JOIN quizzes q ON q.id = s.quiz_id WHERE s.quiz_id=$1",
            quiz_id,
        )
        if not share:
            return None
        code = share["code"]
        pattern = f"shared\\_{code}%"
        user = await conn.fetchrow(
            "SELECT telegram_id AS user_id, full_name, username, created_at FROM users WHERE telegram_id=$1",
            user_id,
        )
        events = await conn.fetch(
            "SELECT event, part, created_at FROM share_events "
            "WHERE code=$1 AND user_id=$2 ORDER BY created_at",
            code, user_id,
        )
        copies = await conn.fetch(
            "SELECT id, name, source_filename, question_count, created_at FROM quizzes "
            "WHERE owner_id=$1 AND source_filename LIKE $2 ESCAPE '\\' ORDER BY created_at",
            user_id, pattern,
        )
        copy_ids = [int(c["id"]) for c in copies]
        attempts = await conn.fetch(
            """
            SELECT a.quiz_id, c.name AS part_name, a.mode, a.section_index, a.total,
                   a.correct, a.wrong, a.unanswered, a.percent, a.best_streak, a.created_at
            FROM attempts a JOIN quizzes c ON c.id = a.quiz_id
            WHERE a.user_id=$1 AND a.quiz_id = ANY($2::bigint[])
            ORDER BY a.created_at
            """,
            user_id, copy_ids,
        ) if copy_ids else []
        missed = await conn.fetch(
            """
            SELECT qs.source_number, LEFT(qs.question, 160) AS question,
                   p.attempts, p.correct, p.wrong, p.unanswered, p.last_result
            FROM question_performance p
            JOIN questions qs ON qs.quiz_id = p.quiz_id AND qs.position = p.question_position
            WHERE p.user_id=$1 AND p.quiz_id = ANY($2::bigint[]) AND (p.wrong + p.unanswered) > 0
            ORDER BY (p.wrong + p.unanswered) DESC, p.attempts DESC, qs.source_number
            LIMIT 30
            """,
            user_id, copy_ids,
        ) if copy_ids else []
        answered = await conn.fetchval(
            "SELECT COUNT(*) FROM question_performance WHERE user_id=$1 AND quiz_id = ANY($2::bigint[])",
            user_id, copy_ids,
        ) if copy_ids else 0

    parts = []
    for c in copies:
        parsed = share_code_from_filename(c["source_filename"])
        parts.append({
            "part": parsed[1] if parsed and parsed[1] else "butun test",
            "question_count": int(c["question_count"] or 0),
            "saved_at": c["created_at"],
        })
    return {
        "quiz_name": share["name"],
        "author_id": int(share["owner_id"]),
        "user": dict(user) if user else {"user_id": user_id},
        "events": [dict(e) for e in events],
        "parts": parts,
        "attempts": [dict(a) for a in attempts],
        "missed": [dict(m) for m in missed],
        "questions_seen": int(answered or 0),
    }



# ---------------------------------------------------------------------------
# Bot admin overview: users, the tests they made, activity.
# ---------------------------------------------------------------------------

async def touch_user(user_id: int, username: Optional[str], full_name: Optional[str]) -> None:
    """Remember when someone last used the bot (cheap upsert)."""
    if not _POOL:
        return
    async with _POOL.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (telegram_id, username, full_name, last_seen_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (telegram_id) DO UPDATE
            SET username=COALESCE(EXCLUDED.username, users.username),
                full_name=COALESCE(EXCLUDED.full_name, users.full_name),
                last_seen_at=NOW(),
                blocked_at=NULL
            """,
            user_id, username, full_name,
        )


def _own_quiz_filter(alias: str = "q") -> str:
    # Copies received through a share link are not tests the person made.
    return f"{alias}.source_filename NOT LIKE 'shared\\_%'"


async def admin_overview() -> Dict[str, Any]:
    if not _POOL:
        return {}
    own = _own_quiz_filter()
    async with _POOL.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            SELECT
              (SELECT COUNT(*) FROM users) AS users_total,
              (SELECT COUNT(*) FROM users WHERE created_at >= NOW() - INTERVAL '1 day') AS users_today,
              (SELECT COUNT(*) FROM users WHERE created_at >= NOW() - INTERVAL '7 days') AS users_week,
              (SELECT COUNT(*) FROM users WHERE COALESCE(last_seen_at, updated_at) >= NOW() - INTERVAL '1 day') AS active_today,
              (SELECT COUNT(*) FROM users WHERE COALESCE(last_seen_at, updated_at) >= NOW() - INTERVAL '7 days') AS active_week,
              (SELECT COUNT(*) FROM users WHERE plan='pro' AND (pro_expires_at IS NULL OR pro_expires_at > NOW())) AS pro_users,
              (SELECT COUNT(*) FROM quizzes q WHERE {own}) AS quizzes_total,
              (SELECT COUNT(*) FROM quizzes q WHERE {own} AND q.created_at >= NOW() - INTERVAL '1 day') AS quizzes_today,
              (SELECT COUNT(*) FROM quizzes q WHERE {own} AND q.created_at >= NOW() - INTERVAL '7 days') AS quizzes_week,
              (SELECT COALESCE(SUM(question_count),0) FROM quizzes q WHERE {own}) AS questions_total,
              (SELECT COUNT(*) FROM quizzes q WHERE NOT ({own})) AS shared_copies,
              (SELECT COUNT(*) FROM attempts) AS attempts_total,
              (SELECT COUNT(*) FROM attempts WHERE created_at >= NOW() - INTERVAL '1 day') AS attempts_today,
              (SELECT COUNT(*) FROM attempts WHERE created_at >= NOW() - INTERVAL '7 days') AS attempts_week,
              (SELECT COALESCE(SUM(import_count),0) FROM ai_monthly_usage
                 WHERE month_start = date_trunc('month', NOW())::date) AS ai_imports_month,
              (SELECT COUNT(*) FROM users WHERE blocked_at IS NOT NULL) AS blocked_users,
              (SELECT COUNT(*) FROM payments WHERE refunded_at IS NULL
                 AND created_at >= date_trunc('month', NOW())) AS payments_month,
              (SELECT COALESCE(SUM(stars),0) FROM payments WHERE refunded_at IS NULL
                 AND created_at >= date_trunc('month', NOW())) AS stars_month,
              (SELECT COALESCE(SUM(stars),0) FROM payments WHERE refunded_at IS NULL) AS stars_total
            """
        )
    return dict(row)


async def admin_users(offset: int = 0, limit: int = 10) -> Dict[str, Any]:
    if not _POOL:
        return {"total": 0, "users": []}
    own = _own_quiz_filter()
    async with _POOL.acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM users")
        rows = await conn.fetch(
            f"""
            SELECT u.telegram_id AS user_id, u.username, u.full_name, u.plan, u.pro_expires_at,
                   u.created_at, COALESCE(u.last_seen_at, u.updated_at) AS last_seen,
                   (SELECT COUNT(*) FROM quizzes q WHERE q.owner_id=u.telegram_id AND {own}) AS made,
                   (SELECT COUNT(*) FROM attempts a WHERE a.user_id=u.telegram_id) AS attempts
            FROM users u
            ORDER BY COALESCE(u.last_seen_at, u.updated_at) DESC NULLS LAST, u.created_at DESC
            OFFSET $1 LIMIT $2
            """,
            offset, limit,
        )
    return {"total": int(total or 0), "users": [dict(r) for r in rows]}


async def admin_user_detail(user_id: int) -> Optional[Dict[str, Any]]:
    if not _POOL:
        return None
    async with _POOL.acquire() as conn:
        user = await conn.fetchrow(
            """
            SELECT telegram_id AS user_id, username, full_name, plan, pro_expires_at,
                   created_at, COALESCE(last_seen_at, updated_at) AS last_seen
            FROM users WHERE telegram_id=$1
            """,
            user_id,
        )
        if not user:
            return None
        quizzes = await conn.fetch(
            """
            SELECT q.id, q.name, q.source_filename, q.question_count, q.created_at, q.updated_at,
                   q.parser_method, q.ai_recovered, q.problem_count, q.total_blocks,
                   (SELECT COUNT(*) FROM attempts a WHERE a.quiz_id=q.id) AS attempts,
                   s.code AS share_code, COALESCE(s.opens, 0) AS share_opens,
                   (SELECT COUNT(*) FROM quizzes c
                      WHERE s.code IS NOT NULL AND c.source_filename LIKE 'shared\\_' || s.code || '%') AS share_copies
            FROM quizzes q
            LEFT JOIN quiz_shares s ON s.quiz_id = q.id
            WHERE q.owner_id=$1
            ORDER BY q.created_at DESC
            LIMIT 40
            """,
            user_id,
        )
        stats = await conn.fetchrow(
            """
            SELECT COUNT(*) AS attempts, COALESCE(ROUND(AVG(percent)),0) AS avg_percent,
                   MAX(created_at) AS last_attempt
            FROM attempts WHERE user_id=$1
            """,
            user_id,
        )
        ai = await conn.fetchrow(
            """
            SELECT COALESCE(SUM(import_count),0) AS imports, COALESCE(SUM(recovered_questions),0) AS recovered
            FROM ai_monthly_usage WHERE user_id=$1
            """,
            user_id,
        )
    return {
        "user": dict(user),
        "quizzes": [dict(q) for q in quizzes],
        "stats": dict(stats),
        "ai": dict(ai),
    }


async def admin_recent_quizzes(limit: int = 15) -> List[Dict[str, Any]]:
    if not _POOL:
        return []
    own = _own_quiz_filter()
    async with _POOL.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT q.id, q.name, q.source_filename, q.question_count, q.created_at,
                   q.parser_method, q.ai_recovered, q.problem_count,
                   u.telegram_id AS user_id, u.username, u.full_name
            FROM quizzes q JOIN users u ON u.telegram_id = q.owner_id
            WHERE {own}
            ORDER BY q.created_at DESC
            LIMIT $1
            """,
            limit,
        )
    return [dict(r) for r in rows]



# ---------------------------------------------------------------------------
# Telegram Stars payments and broadcasts.
# ---------------------------------------------------------------------------

async def record_payment(charge_id: str, user_id: int, stars: int, days: int,
                         username: Optional[str] = None, full_name: Optional[str] = None) -> bool:
    """
    Store a successful payment and extend Pro in ONE transaction.
    Returns False if this charge was already processed (Telegram may resend).
    """
    if not _POOL:
        raise RuntimeError("Database is disabled")
    await ensure_user(user_id, username, full_name)
    async with _POOL.acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchval(
                """
                INSERT INTO payments (charge_id, user_id, stars, days)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (charge_id) DO NOTHING
                RETURNING 1
                """,
                charge_id, user_id, int(stars), int(days),
            )
            if not inserted:
                return False
            await conn.execute(
                """
                UPDATE users
                SET plan='pro',
                    pro_expires_at=GREATEST(COALESCE(pro_expires_at, NOW()), NOW())
                                   + make_interval(days => $2::int),
                    updated_at=NOW()
                WHERE telegram_id=$1
                """,
                user_id, int(days),
            )
    return True


async def get_payment(charge_id: str) -> Optional[Dict[str, Any]]:
    if not _POOL:
        return None
    async with _POOL.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM payments WHERE charge_id=$1", charge_id)
    return dict(row) if row else None


async def mark_payment_refunded(charge_id: str) -> Optional[Dict[str, Any]]:
    """Mark refunded and take back the days it bought. Returns the payment."""
    if not _POOL:
        return None
    async with _POOL.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "UPDATE payments SET refunded_at=NOW() WHERE charge_id=$1 AND refunded_at IS NULL RETURNING *",
                charge_id,
            )
            if not row:
                return None
            await conn.execute(
                """
                UPDATE users
                SET pro_expires_at = pro_expires_at - make_interval(days => $2::int),
                    plan = CASE WHEN pro_expires_at - make_interval(days => $2::int) > NOW()
                                THEN plan ELSE 'free' END,
                    updated_at = NOW()
                WHERE telegram_id=$1 AND pro_expires_at IS NOT NULL
                """,
                row["user_id"], int(row["days"]),
            )
    return dict(row)


async def recent_payments(limit: int = 15) -> List[Dict[str, Any]]:
    if not _POOL:
        return []
    async with _POOL.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT p.*, u.username, u.full_name
            FROM payments p JOIN users u ON u.telegram_id = p.user_id
            ORDER BY p.created_at DESC LIMIT $1
            """,
            limit,
        )
    return [dict(r) for r in rows]


async def broadcast_targets() -> List[int]:
    if not _POOL:
        return []
    async with _POOL.acquire() as conn:
        rows = await conn.fetch("SELECT telegram_id FROM users WHERE blocked_at IS NULL ORDER BY telegram_id")
    return [int(r["telegram_id"]) for r in rows]


async def mark_user_blocked(user_id: int) -> None:
    if not _POOL:
        return
    async with _POOL.acquire() as conn:
        await conn.execute("UPDATE users SET blocked_at=NOW() WHERE telegram_id=$1", user_id)



# ---------------------------------------------------------------------------
# Two-way support chat: which user a message in the owner's chat belongs to.
# ---------------------------------------------------------------------------

async def support_link(admin_message_id: int, user_id: int) -> None:
    if not _POOL:
        return
    async with _POOL.acquire() as conn:
        await conn.execute(
            "INSERT INTO support_map (admin_message_id, user_id) VALUES ($1, $2) "
            "ON CONFLICT (admin_message_id) DO UPDATE SET user_id=EXCLUDED.user_id",
            admin_message_id, user_id,
        )


async def support_user_for(admin_message_id: int) -> Optional[int]:
    if not _POOL:
        return None
    async with _POOL.acquire() as conn:
        uid = await conn.fetchval("SELECT user_id FROM support_map WHERE admin_message_id=$1", admin_message_id)
    return int(uid) if uid is not None else None



async def broadcast_create() -> Optional[int]:
    if not _POOL:
        return None
    async with _POOL.acquire() as conn:
        return int(await conn.fetchval("INSERT INTO broadcasts DEFAULT VALUES RETURNING id"))


async def broadcast_add_message(broadcast_id: int, user_id: int, message_id: int) -> None:
    if not _POOL:
        return
    async with _POOL.acquire() as conn:
        await conn.execute(
            "INSERT INTO broadcast_messages (broadcast_id, user_id, message_id) VALUES ($1, $2, $3) "
            "ON CONFLICT DO NOTHING",
            broadcast_id, user_id, message_id,
        )
        await conn.execute("UPDATE broadcasts SET sent = sent + 1 WHERE id=$1", broadcast_id)


async def broadcast_last() -> Optional[Dict[str, Any]]:
    """Most recent broadcast that has not been deleted yet."""
    if not _POOL:
        return None
    async with _POOL.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, created_at, sent, (NOW() - created_at) < INTERVAL '47 hours' AS deletable "
            "FROM broadcasts WHERE deleted_at IS NULL AND sent > 0 ORDER BY id DESC LIMIT 1"
        )
    return dict(row) if row else None


async def broadcast_messages_of(broadcast_id: int) -> List[Dict[str, Any]]:
    if not _POOL:
        return []
    async with _POOL.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, message_id FROM broadcast_messages WHERE broadcast_id=$1", broadcast_id
        )
    return [dict(r) for r in rows]


async def broadcast_mark_deleted(broadcast_id: int) -> None:
    if not _POOL:
        return
    async with _POOL.acquire() as conn:
        await conn.execute("UPDATE broadcasts SET deleted_at=NOW() WHERE id=$1", broadcast_id)


async def users_brief(user_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    if not _POOL or not user_ids:
        return {}
    async with _POOL.acquire() as conn:
        rows = await conn.fetch(
            "SELECT telegram_id AS user_id, username, full_name FROM users WHERE telegram_id = ANY($1::bigint[])",
            user_ids,
        )
    return {int(r["user_id"]): dict(r) for r in rows}
