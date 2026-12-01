from datetime import timedelta
import os
import pendulum
import psycopg
from sqlalchemy.exc import SQLAlchemyError

from airflow.sdk import dag, task

from game_data_platform.patch_pipeline import (
    run_patch_pipeline,
)
from game_data_platform.discord_patch_notification_service import (
    enqueue_pending_patch_notifications,
)

@dag(
    dag_id="patch_collection",
    schedule="30 7,19 * * *",
    start_date=pendulum.datetime(
        2026,
        1,
        1,
        tz="Asia/Seoul",
    ),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=True,
    tags=[
        "game-data-project",
        "patch",
        "news",
    ],
)
def patch_collection():

    @task(retries=0)
    def collect_patches():
        llm_limit = int(
            os.getenv("PATCH_LLM_PROCESS_LIMIT", "6")
        )

        if llm_limit < 1:
            raise ValueError(
                "PATCH_LLM_PROCESS_LIMIT must be >= 1"
            )

        result = run_patch_pipeline(
            llm_process_limit=llm_limit,
        )

        return {
            "status": result["status"],
            "collection_failures": result["collection_failures"],
            "llm_failed": result["llm_processing"]["failed"],
            "llm_client_error": result["llm_processing"].get("client_error"),
        }

    @task(
        retries=2,
        retry_delay=timedelta(minutes=5),
    )
    def enqueue_patch_notifications():
        try:
            result = enqueue_pending_patch_notifications(batch_size=100)
        except (psycopg.Error, SQLAlchemyError) as exc:
            raise RuntimeError(f"Patch Outbox database failure ({type(exc).__name__})") from None

        print(
            "Patch notification outbox result:",
            result,
        )

        return result

    @task(retries=0)
    def check_patch_pipeline_health(collection: dict):
        if collection["status"] != "success":
            raise RuntimeError(f"Patch pipeline degraded after Outbox registration: {collection}")

    collection_task = collect_patches()
    notification_task = enqueue_patch_notifications()
    health_task = check_patch_pipeline_health(collection_task)
    collection_task >> notification_task >> health_task

patch_collection()