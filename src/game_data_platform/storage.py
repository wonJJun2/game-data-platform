from datetime import datetime, timezone
from psycopg.rows import dict_row

from game_data_platform.database import get_connection

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from game_data_platform.database import SessionLocal
from game_data_platform.models import DiscordPatchGameSubscription, Game, GamePatch, GamePatchProcessing, SteamNews
from game_data_platform.text_utils import clean_patch_content, make_content_hash

from psycopg.types.json import Jsonb

def get_games():
    return _list_games(select(Game))


def get_subscribed_patch_games() -> list[dict]:
    """Return each game once if at least one server subscribes to its patches."""
    subscribed = (
        select(DiscordPatchGameSubscription.id)
        .where(DiscordPatchGameSubscription.game_id == Game.game_id)
        .exists()
    )
    return _list_games(select(Game).where(subscribed))


def _list_games(statement):
    statement = statement.order_by(Game.game_id)

    with SessionLocal() as session:
        games = session.scalars(statement).all()

        return [
            {
                "game_id": game.game_id,
                "steam_app_id": game.steam_app_id,
                "name": game.name,
                "created_at": game.created_at,
                "header_image_url": game.header_image_url,
            }
            for game in games
        ]

def get_game(game_id: int):
    with SessionLocal() as session:
        game = session.get(Game, game_id)

        if game is None:
            return None

        return {
            "game_id": game.game_id,
            "steam_app_id": game.steam_app_id,
            "name": game.name,
            "created_at": game.created_at,
            "header_image_url": game.header_image_url,
        }

def _not_purged(provider: str, key: str) -> str:
    """SQL condition: retention has not expired this patch (see retention.py).

    Without it, collecting an old patch again would refill its texts.
    """
    return f"""NOT EXISTS (
            SELECT 1
            FROM game_patches kept
            JOIN game_patch_processing marker ON marker.patch_id = kept.id
            WHERE kept.source_provider = {provider}
              AND kept.source_key = {key}
              AND marker.translation_status = 'purged'
        )"""


def get_steam_news_anchor(game_id: int) -> tuple[datetime, set[str]] | None:
    """Read all stored IDs at the newest publication timestamp for this game."""
    latest = select(func.max(SteamNews.published_at)).where(SteamNews.game_id == game_id)
    statement = select(SteamNews.published_at, SteamNews.steam_gid).where(
        SteamNews.game_id == game_id,
        SteamNews.published_at == latest.scalar_subquery(),
    )
    with SessionLocal() as session:
        rows = session.execute(statement).all()
    if not rows:
        return None
    return rows[0].published_at, {row.steam_gid for row in rows}


def save_steam_news(data: dict) -> bool:
    return bool(save_steam_news_batch(data["app_id"], [data]))


def save_steam_news_batch(app_id: int, records: list[dict]) -> int:
    """Commit one game's entire fetched batch, or roll it back on any error."""
    if not records:
        return 0

    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT game_id
                FROM games
                WHERE steam_app_id = %s
                """,
                (app_id,),
            )

            row = cursor.fetchone()

            if row is None:
                raise ValueError(
                    f"등록되지 않은 Steam app_id입니다: {app_id}"
                )

            game_id = row[0]

            cursor.executemany(
                """
                INSERT INTO steam_news (
                    game_id,
                    steam_gid,
                    title,
                    url,
                    is_external_url,
                    author,
                    contents,
                    feed_label,
                    feed_name,
                    feed_type,
                    published_at,
                    tags,
                    collected_at
                )
                VALUES (
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s
                )
                ON CONFLICT (game_id, steam_gid)
                DO NOTHING
                """,
                [(
                    game_id,
                    data["steam_gid"],
                    data["title"],
                    data["url"],
                    data["is_external_url"],
                    data.get("author"),
                    data.get("contents"),
                    data.get("feed_label"),
                    data.get("feed_name"),
                    data.get("feed_type"),
                    data["published_at"],
                    Jsonb(data.get("tags", [])),
                    data["collected_at"],
                ) for data in records],
            )

            return cursor.rowcount

def get_undetected_steam_news(
    detector_version: str,
) -> list[dict]:
    query = """
        SELECT
            sn.id,
            sn.title,
            sn.contents,
            sn.tags,
            sn.feed_name
        FROM steam_news sn
        LEFT JOIN steam_news_patch_detection pd
            ON pd.news_id = sn.id
        WHERE
            pd.news_id IS NULL
            OR (
                pd.detector_version <> %s
                -- Emptied by retention: keep the earlier decision.
                AND sn.contents IS DISTINCT FROM ''
            )
        ORDER BY sn.published_at ASC
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                (detector_version,),
            )
            rows = cur.fetchall()

    return [
        {
            "id": row[0],
            "title": row[1],
            "contents": row[2],
            "tags": row[3],
            "feed_name": row[4],
        }
        for row in rows
    ]

def save_patch_detection(
    news_id: int,
    is_patch: bool,
    detection_reason: str,
    detector_version: str,
) -> None:
    query = """
        INSERT INTO steam_news_patch_detection (
            news_id,
            is_patch,
            detection_reason,
            detector_version
        )
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (news_id)
        DO UPDATE SET
            is_patch = EXCLUDED.is_patch,
            detection_reason = EXCLUDED.detection_reason,
            detector_version = EXCLUDED.detector_version,
            detected_at = NOW()
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                (
                    news_id,
                    is_patch,
                    detection_reason,
                    detector_version,
                ),
            )

        conn.commit()

def save_overwatch_patch_note(
    data: dict,
) -> bool:
    if not data["content_text"].strip():
        raise ValueError("Empty Overwatch patch body")
    query = f"""
        INSERT INTO overwatch_patch_notes (
            source_patch_id,
            locale,
            source_date,
            label_text,
            title,
            content_text,
            content_html,
            detected_language,
            source_url
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s
        )
        ON CONFLICT (
            source_patch_id,
            locale
        )
        DO UPDATE SET
            source_date = EXCLUDED.source_date,
            label_text = EXCLUDED.label_text,
            title = EXCLUDED.title,
            content_text = EXCLUDED.content_text,
            content_html = EXCLUDED.content_html,
            detected_language = EXCLUDED.detected_language,
            source_url = EXCLUDED.source_url,
            collected_at = NOW()
        WHERE {_not_purged("'blizzard'", "EXCLUDED.source_patch_id")}
        AND (
            overwatch_patch_notes.source_date
                IS DISTINCT FROM EXCLUDED.source_date
            OR overwatch_patch_notes.label_text
                IS DISTINCT FROM EXCLUDED.label_text
            OR overwatch_patch_notes.title
                IS DISTINCT FROM EXCLUDED.title
            OR overwatch_patch_notes.content_text
                IS DISTINCT FROM EXCLUDED.content_text
            OR overwatch_patch_notes.content_html
                IS DISTINCT FROM EXCLUDED.content_html
            OR overwatch_patch_notes.detected_language
                IS DISTINCT FROM EXCLUDED.detected_language
            OR overwatch_patch_notes.source_url
                IS DISTINCT FROM EXCLUDED.source_url
        )
        RETURNING id
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                (
                    data["source_patch_id"],
                    data["locale"],
                    data["source_date"],
                    data["label_text"],
                    data["title"],
                    data["content_text"],
                    data["content_html"],
                    data["detected_language"],
                    data["source_url"],
                ),
            )

            row = cur.fetchone()

        conn.commit()

    return row is not None

def save_pubg_patch_note(
    data: dict,
) -> bool:
    query = f"""
        INSERT INTO pubg_patch_notes (
            source_patch_id,
            locale,
            source_date,
            title,
            content_text,
            content_html,
            detected_language,
            source_url
        )
        VALUES (
            %s, %s, %s, %s,
            %s, %s, %s, %s
        )
        ON CONFLICT (
            source_patch_id,
            locale
        )
        DO UPDATE SET
            source_date = EXCLUDED.source_date,
            title = EXCLUDED.title,
            content_text = EXCLUDED.content_text,
            content_html = EXCLUDED.content_html,
            detected_language = EXCLUDED.detected_language,
            source_url = EXCLUDED.source_url,
            collected_at = NOW()
        WHERE {_not_purged("'pubg'", "EXCLUDED.source_patch_id")}
        AND (
            pubg_patch_notes.source_date
                IS DISTINCT FROM EXCLUDED.source_date
            OR pubg_patch_notes.title
                IS DISTINCT FROM EXCLUDED.title
            OR pubg_patch_notes.content_text
                IS DISTINCT FROM EXCLUDED.content_text
            OR pubg_patch_notes.content_html
                IS DISTINCT FROM EXCLUDED.content_html
            OR pubg_patch_notes.detected_language
                IS DISTINCT FROM EXCLUDED.detected_language
            OR pubg_patch_notes.source_url
                IS DISTINCT FROM EXCLUDED.source_url
        )
        RETURNING id
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                (
                    data["source_patch_id"],
                    data["locale"],
                    data["source_date"],
                    data["title"],
                    data["content_text"],
                    data["content_html"],
                    data["detected_language"],
                    data["source_url"],
                ),
            )

            row = cur.fetchone()

        conn.commit()

    return row is not None

def save_game_patch(
    data: dict,
) -> bool:
    query = f"""
        INSERT INTO game_patches (
            game_id,
            source_provider,
            source_key,
            source_locale,
            source_language,
            source_date,
            published_at,
            title,
            content_text,
            source_url
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s
        )
        ON CONFLICT (
            source_provider,
            source_key
        )
        DO UPDATE SET
            game_id = EXCLUDED.game_id,
            source_locale = EXCLUDED.source_locale,
            source_language = EXCLUDED.source_language,
            source_date = EXCLUDED.source_date,
            published_at = EXCLUDED.published_at,
            title = EXCLUDED.title,
            content_text = EXCLUDED.content_text,
            source_url = EXCLUDED.source_url,
            synced_at = NOW()
        WHERE {_not_purged("EXCLUDED.source_provider", "EXCLUDED.source_key")}
        AND (
            game_patches.game_id
                IS DISTINCT FROM EXCLUDED.game_id
            OR game_patches.source_locale
                IS DISTINCT FROM EXCLUDED.source_locale
            OR game_patches.source_language
                IS DISTINCT FROM EXCLUDED.source_language
            OR game_patches.source_date
                IS DISTINCT FROM EXCLUDED.source_date
            OR game_patches.published_at
                IS DISTINCT FROM EXCLUDED.published_at
            OR game_patches.title
                IS DISTINCT FROM EXCLUDED.title
            OR game_patches.content_text
                IS DISTINCT FROM EXCLUDED.content_text
            OR game_patches.source_url
                IS DISTINCT FROM EXCLUDED.source_url
        )
        RETURNING id
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                (
                    data["game_id"],
                    data["source_provider"],
                    data["source_key"],
                    data.get("source_locale"),
                    data["source_language"],
                    data.get("source_date"),
                    data.get("published_at"),
                    data["title"],
                    data["content_text"],
                    data["source_url"],
                ),
            )

            row = cur.fetchone()

        conn.commit()

    return row is not None

def get_detected_steam_patches(
    detector_version: str,
) -> list[dict]:
    query = """
        SELECT
            sn.id,
            sn.game_id,
            g.steam_app_id,
            sn.steam_gid,
            sn.title,
            sn.contents,
            sn.url,
            sn.is_external_url,
            sn.published_at
        FROM steam_news sn
        JOIN steam_news_patch_detection pd
            ON pd.news_id = sn.id
        JOIN games g
            ON g.game_id = sn.game_id
        WHERE pd.is_patch = true
            AND pd.detector_version = %s
            -- Emptied by retention: already synced, and its PUBG link is gone.
            AND sn.contents IS DISTINCT FROM ''
        ORDER BY sn.published_at ASC
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                (detector_version,),
            )
            rows = cur.fetchall()

    return [
        {
            "news_id": row[0],
            "game_id": row[1],
            "steam_app_id": row[2],
            "steam_gid": row[3],
            "title": row[4],
            "contents": row[5],
            "url": row[6],
            "is_external_url": row[7],
            "published_at": row[8],
        }
        for row in rows
    ]

def get_canonical_overwatch_patches() -> list[dict]:
    query = """
        SELECT DISTINCT ON (source_patch_id)
            source_patch_id,
            locale,
            source_date,
            title,
            content_text,
            detected_language,
            source_url
        FROM overwatch_patch_notes
        ORDER BY
            source_patch_id,
            CASE
                WHEN locale = 'ko-KR'
                     AND detected_language = 'ko'
                THEN 0

                WHEN locale = 'en-US'
                THEN 1

                ELSE 2
            END
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()

    return [
        {
            "source_patch_id": row[0],
            "locale": row[1],
            "source_date": row[2],
            "title": row[3],
            "content_text": row[4],
            "detected_language": row[5],
            "source_url": row[6],
        }
        for row in rows
    ]

def get_canonical_pubg_patches() -> list[dict]:
    query = """
        SELECT DISTINCT ON (source_patch_id)
            source_patch_id,
            locale,
            source_date,
            title,
            content_text,
            detected_language,
            source_url
        FROM pubg_patch_notes
        ORDER BY
            source_patch_id,
            CASE
                WHEN locale = 'ko-KR'
                     AND detected_language = 'ko'
                THEN 0

                ELSE 1
            END
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()

    return [
        {
            "source_patch_id": row[0],
            "locale": row[1],
            "source_date": row[2],
            "title": row[3],
            "content_text": row[4],
            "detected_language": row[5],
            "source_url": row[6],
        }
        for row in rows
    ]

def get_game_by_steam_app_id(
    steam_app_id: int,
) -> dict | None:
    query = """
        SELECT
            game_id,
            steam_app_id,
            name
        FROM games
        WHERE steam_app_id = %s
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                (steam_app_id,),
            )
            row = cur.fetchone()

    if row is None:
        return None

    return {
        "game_id": row[0],
        "steam_app_id": row[1],
        "name": row[2],
    }

def create_game(
    *,
    steam_app_id: int,
    name: str,
    header_image_url: str | None,
) -> dict:
    game = Game(
        steam_app_id=steam_app_id,
        name=name,
        created_at=datetime.now(
            timezone.utc
        ),
        genre=None,
        header_image_url=header_image_url,
    )

    with SessionLocal() as session:
        session.add(game)
        session.commit()
        session.refresh(game)

        return {
            "game_id": game.game_id,
            "steam_app_id": game.steam_app_id,
            "name": game.name,
            "created_at": game.created_at,
            "header_image_url":
                game.header_image_url,
        }

def save_game_price(
    data: dict,
) -> dict:
    game = get_game_by_steam_app_id(
        data["steam_app_id"]
    )

    if game is None:
        raise ValueError(
            "Game is not registered: "
            f"steam_app_id={data['steam_app_id']}"
        )

    game_id = game["game_id"]

    update_game_image_query = """
        UPDATE games
        SET header_image_url = %s
        WHERE game_id = %s
        AND header_image_url
            IS DISTINCT FROM %s
    """

    select_query = """
        SELECT
            id,
            price_status,
            is_free,
            currency,
            initial_price,
            final_price,
            discount_percent
        FROM game_price_current
        WHERE game_id = %s
          AND provider = %s
          AND country_code = %s
        FOR UPDATE
    """

    insert_current_query = """
        INSERT INTO game_price_current (
            game_id,
            provider,
            country_code,
            price_status,
            is_free,
            currency,
            initial_price,
            final_price,
            discount_percent,
            checked_at,
            changed_at
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s,
            NOW(), NOW()
        )
        RETURNING id, checked_at
    """

    update_current_query = """
        UPDATE game_price_current
        SET
            price_status = %s,
            is_free = %s,
            currency = %s,
            initial_price = %s,
            final_price = %s,
            discount_percent = %s,
            checked_at = NOW(),
            changed_at = NOW()
        WHERE id = %s
        RETURNING checked_at
    """

    touch_current_query = """
        UPDATE game_price_current
        SET checked_at = NOW()
        WHERE id = %s
        RETURNING checked_at
    """

    with get_connection() as conn:
        with conn.cursor() as cur:

            header_image_url = data.get(
                "header_image_url"
            )

            if header_image_url is not None:
                cur.execute(
                    update_game_image_query,
                    (
                        header_image_url,
                        game_id,
                        header_image_url,
                    ),
                )

            cur.execute(
                select_query,
                (
                    game_id,
                    data["provider"],
                    data["country_code"],
                ),
            )

            current = cur.fetchone()

            if current is None:
                cur.execute(
                    insert_current_query,
                    (
                        game_id,
                        data["provider"],
                        data["country_code"],
                        data["price_status"],
                        data["is_free"],
                        data["currency"],
                        data["initial_price"],
                        data["final_price"],
                        data["discount_percent"],
                    ),
                )

                current_id, checked_at = cur.fetchone()

                conn.commit()

                return {
                    "game_id": game_id,
                    "current_id": current_id,
                    "checked_at": checked_at,
                    "changed": True,
                    "action": "created",
                }

            (
                current_id,
                current_price_status,
                current_is_free,
                current_currency,
                current_initial_price,
                current_final_price,
                current_discount_percent,
            ) = current

            has_changed = any(
                (
                    current_price_status
                    != data["price_status"],

                    current_is_free
                    != data["is_free"],

                    current_currency
                    != data["currency"],

                    current_initial_price
                    != data["initial_price"],

                    current_final_price
                    != data["final_price"],

                    current_discount_percent
                    != data["discount_percent"],
                )
            )

            if not has_changed:
                cur.execute(
                    touch_current_query,
                    (current_id,),
                )
                checked_at = cur.fetchone()[0]

                conn.commit()

                return {
                    "game_id": game_id,
                    "current_id": current_id,
                    "checked_at": checked_at,
                    "changed": False,
                    "action": "checked",
                }

            cur.execute(
                update_current_query,
                (
                    data["price_status"],
                    data["is_free"],
                    data["currency"],
                    data["initial_price"],
                    data["final_price"],
                    data["discount_percent"],
                    current_id,
                ),
            )
            checked_at = cur.fetchone()[0]

        conn.commit()

    return {
        "game_id": game_id,
        "current_id": current_id,
        "checked_at": checked_at,
        "changed": True,
        "action": "changed",
    }

def get_current_game_price(
    game_id: int,
    provider: str = "steam",
    country_code: str = "KR",
) -> dict | None:
    query = """
        SELECT
            game_id,
            provider,
            country_code,
            price_status,
            is_free,
            currency,
            initial_price,
            final_price,
            discount_percent,
            checked_at,
            changed_at
        FROM game_price_current
        WHERE game_id = %s
          AND provider = %s
          AND country_code = %s
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                (
                    game_id,
                    provider,
                    country_code,
                ),
            )

            row = cur.fetchone()

    if row is None:
        return None

    return {
        "game_id": row[0],
        "provider": row[1],
        "country_code": row[2],
        "price_status": row[3],
        "is_free": row[4],
        "currency": row[5],
        "initial_price": row[6],
        "final_price": row[7],
        "discount_percent": row[8],
        "checked_at": row[9],
        "changed_at": row[10],
    }

def get_game_patches_for_processing(
    limit: int = 20,
    offset: int = 0,
    *,
    prioritize_waiting: bool = False,
) -> list[dict]:
    order = "gp.source_date DESC NULLS LAST, gp.id DESC"
    if prioritize_waiting:
        order = "COALESCE(gpp.updated_at, gp.synced_at), gp.id DESC"
    query = f"""
        SELECT
            gp.id,
            gp.game_id,
            g.name,
            gp.source_provider,
            gp.source_language,
            gp.title,
            gp.content_text,

            gpp.source_content_hash,

            gpp.translation_status,
            gpp.translated_title,
            gpp.translated_content,
            gpp.translation_provider,
            gpp.translation_model,
            gpp.translation_prompt_version,
            gpp.translation_error,

            gpp.summary_status,
            gpp.summary,
            gpp.summary_provider,
            gpp.summary_model,
            gpp.summary_prompt_version,
            gpp.summary_error,
            gpp.translated_at,
            gpp.summarized_at

        FROM game_patches gp

        JOIN games g
            ON g.game_id = gp.game_id

        LEFT JOIN game_patch_processing gpp
            ON gpp.patch_id = gp.id
            AND gpp.target_language = 'ko'

        ORDER BY {order}

        LIMIT %s
        OFFSET %s
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                (
                    limit,
                    offset,
                ),
            )
            rows = cur.fetchall()

    return [
        {
            "patch_id": row[0],
            "game_id": row[1],
            "game_name": row[2],
            "source_provider": row[3],
            "source_language": row[4],
            "title": row[5],
            "content_text": row[6],

            "source_content_hash": row[7],

            "translation_status": row[8],
            "translated_title": row[9],
            "translated_content": row[10],
            "translation_provider": row[11],
            "translation_model": row[12],
            "translation_prompt_version": row[13],
            "translation_error": row[14],

            "summary_status": row[15],
            "summary": row[16],
            "summary_provider": row[17],
            "summary_model": row[18],
            "summary_prompt_version": row[19],
            "summary_error": row[20],
            "translated_at": row[21],
            "summarized_at": row[22],
        }
        for row in rows
    ]

def get_game_patch_for_processing(
    patch_id: int,
) -> dict | None:
    query = """
        SELECT
            gp.id,
            gp.game_id,
            g.name,
            gp.source_provider,
            gp.source_language,
            gp.title,
            gp.content_text,

            gpp.source_content_hash,

            gpp.translation_status,
            gpp.translated_title,
            gpp.translated_content,
            gpp.translation_provider,
            gpp.translation_model,
            gpp.translation_prompt_version,
            gpp.translation_error,

            gpp.summary_status,
            gpp.summary,
            gpp.summary_provider,
            gpp.summary_model,
            gpp.summary_prompt_version,
            gpp.summary_error,
            gpp.translated_at,
            gpp.summarized_at

        FROM game_patches gp

        JOIN games g
            ON g.game_id = gp.game_id

        LEFT JOIN game_patch_processing gpp
            ON gpp.patch_id = gp.id
            AND gpp.target_language = 'ko'

        WHERE gp.id = %s
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                (patch_id,),
            )
            row = cur.fetchone()

    if row is None:
        return None

    return {
        "patch_id": row[0],
        "game_id": row[1],
        "game_name": row[2],
        "source_provider": row[3],
        "source_language": row[4],
        "title": row[5],
        "content_text": row[6],

        "source_content_hash": row[7],

        "translation_status": row[8],
        "translated_title": row[9],
        "translated_content": row[10],
        "translation_provider": row[11],
        "translation_model": row[12],
        "translation_prompt_version": row[13],
        "translation_error": row[14],

        "summary_status": row[15],
        "summary": row[16],
        "summary_provider": row[17],
        "summary_model": row[18],
        "summary_prompt_version": row[19],
        "summary_error": row[20],
        "translated_at": row[21],
        "summarized_at": row[22],
    }

_EMPTY_TRANSLATION = {
    "translated_title": None,
    "translated_content": None,
    "translation_provider": None,
    "translation_model": None,
    "translation_prompt_version": None,
    "translation_error": None,
    "translated_at": None,
}
_EMPTY_SUMMARY = {
    "summary": None,
    "summary_provider": None,
    "summary_model": None,
    "summary_prompt_version": None,
    "summary_error": None,
    "summarized_at": None,
}


def _lock_current_patch_source(session, patch_id: int, expected_hash: str) -> bool:
    # Synchronize with save_game_patch's upsert, even before processing is reset.
    content = session.scalar(
        select(GamePatch.content_text)
        .where(GamePatch.id == patch_id)
        .with_for_update()
    )
    cleaned_content = clean_patch_content(content)
    return bool(cleaned_content) and make_content_hash(cleaned_content) == expected_hash


def ensure_game_patch_processing(
    patch_id: int,
    target_language: str,
    expected_source_content_hash: str,
    translation_status: str,
) -> bool:
    statement = insert(GamePatchProcessing).values(
        patch_id=patch_id,
        target_language=target_language,
        source_content_hash=expected_source_content_hash,
        translation_status=translation_status,
        summary_status="pending",
    )
    statement = statement.on_conflict_do_update(
        index_elements=[
            GamePatchProcessing.patch_id,
            GamePatchProcessing.target_language,
        ],
        set_={
            "source_content_hash": statement.excluded.source_content_hash,
            "translation_status": statement.excluded.translation_status,
            "summary_status": "pending",
            "updated_at": func.now(),
            **_EMPTY_TRANSLATION,
            **_EMPTY_SUMMARY,
        },
        where=GamePatchProcessing.source_content_hash.is_distinct_from(
            statement.excluded.source_content_hash
        ),
    )

    with SessionLocal.begin() as session:
        if not _lock_current_patch_source(session, patch_id, expected_source_content_hash):
            return False
        session.execute(statement)

    # A same-hash conflict is an intentional no-op, and the work may proceed.
    return True


def _update_patch_processing(
    patch_id: int,
    expected_hash: str,
    *conditions,
    **values,
) -> bool:
    statement = (
        update(GamePatchProcessing)
        .where(
            GamePatchProcessing.patch_id == patch_id,
            GamePatchProcessing.target_language == "ko",
            GamePatchProcessing.source_content_hash == expected_hash,
            *conditions,
        )
        .values(updated_at=func.now(), **values)
        .returning(GamePatchProcessing.id)
    )

    with SessionLocal.begin() as session:
        if not _lock_current_patch_source(session, patch_id, expected_hash):
            return False
        return session.execute(statement).scalar_one_or_none() is not None


def _invalidate_summary_if(changed):
    """Invalidate derived fields in the same UPDATE that replaces their input."""
    empty = {**_EMPTY_SUMMARY, "summary_status": "pending"}
    return {
        field: case((changed, value), else_=getattr(GamePatchProcessing, field))
        for field, value in empty.items()
    }


def _summary_input_matches(translation: tuple[str, str] | None):
    row = GamePatchProcessing
    if translation is None:
        return row.translation_status == "skipped"
    title, body = translation
    return and_(row.translation_status == "completed", row.translated_title == title,
                row.translated_content == body)


def save_patch_translation(
    patch_id: int,
    expected_source_content_hash: str,
    translated_title: str,
    translated_content: str,
    provider: str,
    model: str,
    prompt_version: str,
) -> bool:
    if not translated_title.strip() or not translated_content.strip():
        raise ValueError("Empty translation title or content")
    return _update_patch_processing(
        patch_id,
        expected_source_content_hash,
        translation_status="completed",
        translated_title=translated_title,
        translated_content=translated_content,
        translation_provider=provider,
        translation_model=model,
        translation_prompt_version=prompt_version,
        translation_error=None,
        translated_at=func.now(),
        **_invalidate_summary_if(or_(
            GamePatchProcessing.translation_status != "completed",
            GamePatchProcessing.translated_title.is_distinct_from(translated_title),
            GamePatchProcessing.translated_content.is_distinct_from(translated_content),
        )),
    )


def save_patch_summary(
    patch_id: int,
    expected_source_content_hash: str,
    summary: str,
    provider: str,
    model: str,
    prompt_version: str,
    expected_translation: tuple[str, str] | None,
) -> bool:
    if not summary.strip():
        raise ValueError("Empty patch summary")
    return _update_patch_processing(
        patch_id,
        expected_source_content_hash,
        _summary_input_matches(expected_translation),
        summary_status="completed",
        summary=summary,
        summary_provider=provider,
        summary_model=model,
        summary_prompt_version=prompt_version,
        summary_error=None,
        summarized_at=func.now(),
    )


def start_patch_translation(patch_id: int, expected_source_content_hash: str) -> bool:
    # Keep usable same-source results while a forced or concurrent rerun is in flight.
    return _update_patch_processing(
        patch_id,
        expected_source_content_hash,
        translation_status=case(
            (GamePatchProcessing.translation_status == "completed", "completed"),
            else_="pending",
        ),
        translation_error=None,
    )


def _record_llm_failure(patch_id, source_hash, reason, status, error, saved_at,
                        previous_success_at, valid_result, *input_conditions):
    # A newer success supersedes this attempt. An existing success from before
    # the request remains usable, but the request itself still counts as failed.
    keep = and_(status == "completed", valid_result)
    return _update_patch_processing(
        patch_id, source_hash, *input_conditions,
        or_(status != "completed", saved_at.is_not_distinct_from(previous_success_at)),
        **{
            status.key: case((keep, status), else_="failed"),
            error.key: case((keep, error), else_=reason[:4000]),
        },
    )


def mark_patch_translation_failed(
    patch_id: int, expected_source_content_hash: str, error: str,
    previous_success_at: datetime | None,
) -> bool:
    row = GamePatchProcessing
    return _record_llm_failure(
        patch_id, expected_source_content_hash, error, row.translation_status,
        row.translation_error, row.translated_at, previous_success_at,
        and_(row.translated_title.bool_op("~")("[^[:space:]]"),
             row.translated_content.bool_op("~")("[^[:space:]]")),
    )


def mark_patch_translation_skipped(
    patch_id: int,
    expected_source_content_hash: str,
) -> bool:
    return _update_patch_processing(
        patch_id,
        expected_source_content_hash,
        translation_status="skipped",
        **_invalidate_summary_if(GamePatchProcessing.translation_status != "skipped"),
        **_EMPTY_TRANSLATION,
    )


def start_patch_summary(
    patch_id: int, expected_source_content_hash: str, expected_translation: tuple[str, str] | None,
) -> bool:
    return _update_patch_processing(
        patch_id,
        expected_source_content_hash,
        _summary_input_matches(expected_translation),
        summary_status=case(
            (GamePatchProcessing.summary_status == "completed", "completed"),
            else_="pending",
        ),
        summary_error=None,
    )


def mark_patch_summary_failed(
    patch_id: int, expected_source_content_hash: str, error: str,
    previous_success_at: datetime | None, expected_translation: tuple[str, str] | None,
) -> bool:
    row = GamePatchProcessing
    return _record_llm_failure(
        patch_id, expected_source_content_hash, error, row.summary_status,
        row.summary_error, row.summarized_at, previous_success_at,
        row.summary.bool_op("~")("[^[:space:]]"), _summary_input_matches(expected_translation),
    )


def _build_patch_viewer_filters(
    game_name: str | None = None,
    query_text: str | None = None,
) -> tuple[str, list[str]]:
    conditions = []
    params = []

    if game_name:
        conditions.append(
            "g.name = %s"
        )
        params.append(game_name)

    if query_text:
        keyword = f"%{query_text}%"

        conditions.append(
            """
            (
                COALESCE(
                    gpp.translated_title,
                    gp.title
                ) ILIKE %s

                OR gp.title ILIKE %s

                OR COALESCE(
                    gpp.translated_content,
                    ''
                ) ILIKE %s

                OR gp.content_text ILIKE %s

                OR COALESCE(
                    gpp.summary,
                    ''
                ) ILIKE %s
            )
            """
        )

        params.extend(
            [
                keyword,
                keyword,
                keyword,
                keyword,
                keyword,
            ]
        )

    if not conditions:
        return "", params

    where_clause = (
        "WHERE "
        + " AND ".join(conditions)
    )

    return where_clause, params


def get_patch_viewer_list(
    limit: int = 10,
    offset: int = 0,
    game_name: str | None = None,
    query_text: str | None = None,
) -> list[dict]:
    where_clause, params = (
        _build_patch_viewer_filters(
            game_name=game_name,
            query_text=query_text,
        )
    )

    query = f"""
        SELECT
            gp.id,
            g.name,

            COALESCE(
                gpp.translated_title,
                gp.title
            ) AS display_title,

            gp.title AS original_title,

            gp.source_provider,
            gp.source_language,
            gp.source_date,

            gpp.summary,
            gpp.translation_status,
            gpp.summary_status

        FROM game_patches gp

        JOIN games g
            ON g.game_id = gp.game_id

        LEFT JOIN game_patch_processing gpp
            ON gpp.patch_id = gp.id
            AND gpp.target_language = 'ko'

        {where_clause}

        ORDER BY
            gp.source_date DESC NULLS LAST,
            gp.id DESC

        LIMIT %s
        OFFSET %s
    """

    query_params = [
        *params,
        limit,
        offset,
    ]

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                tuple(query_params),
            )

            rows = cur.fetchall()

    return [
        {
            "patch_id": row[0],
            "game_name": row[1],
            "display_title": row[2],
            "original_title": row[3],
            "source_provider": row[4],
            "source_language": row[5],
            "source_date": row[6],
            "summary": row[7],
            "translation_status": row[8],
            "summary_status": row[9],
        }
        for row in rows
    ]


def get_patch_viewer_count(
    game_name: str | None = None,
    query_text: str | None = None,
) -> int:
    where_clause, params = (
        _build_patch_viewer_filters(
            game_name=game_name,
            query_text=query_text,
        )
    )

    query = f"""
        SELECT
            COUNT(*)

        FROM game_patches gp

        JOIN games g
            ON g.game_id = gp.game_id

        LEFT JOIN game_patch_processing gpp
            ON gpp.patch_id = gp.id
            AND gpp.target_language = 'ko'

        {where_clause}
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                tuple(params),
            )

            row = cur.fetchone()

    return row[0]

def get_patch_viewer_detail(
    patch_id: int,
) -> dict | None:
    query = """
        SELECT
            gp.id,
            g.name,

            COALESCE(
                gpp.translated_title,
                gp.title
            ) AS display_title,

            gp.title AS original_title,

            COALESCE(
                gpp.translated_content,
                gp.content_text
            ) AS display_content,

            gp.content_text AS original_content,

            gp.source_provider,
            gp.source_language,
            gp.source_date,
            gp.source_url,

            gpp.summary,
            gpp.translation_status,
            gpp.summary_status

        FROM game_patches gp

        JOIN games g
            ON g.game_id = gp.game_id

        LEFT JOIN game_patch_processing gpp
            ON gpp.patch_id = gp.id
            AND gpp.target_language = 'ko'

        WHERE gp.id = %s
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                query,
                (patch_id,),
            )

            row = cur.fetchone()

    if row is None:
        return None

    return {
        "patch_id": row[0],
        "game_name": row[1],
        "display_title": row[2],
        "original_title": row[3],
        "display_content": row[4],
        "original_content": row[5],
        "source_provider": row[6],
        "source_language": row[7],
        "source_date": row[8],
        "source_url": row[9],
        "summary": row[10],
        "translation_status": row[11],
        "summary_status": row[12],
    }

def get_patch_viewer_games() -> list[dict]:
    query = """
        SELECT
            g.name,
            COUNT(gp.id) AS patch_count
        FROM game_patches gp

        JOIN games g
            ON g.game_id = gp.game_id

        GROUP BY
            g.name

        ORDER BY
            g.name
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query)

            rows = cur.fetchall()

    return [
        {
            "name": row[0],
            "count": row[1],
        }
        for row in rows
    ]
