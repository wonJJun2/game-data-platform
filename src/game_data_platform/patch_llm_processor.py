import logging
import os

import httpx
from google.auth.exceptions import GoogleAuthError
from google.genai.errors import APIError
from requests.exceptions import RequestException

from game_data_platform.llm.factory import (
    create_llm_client,
)
from game_data_platform.patch_prompts import (
    SUMMARY_PROMPT_VERSION,
    SUMMARY_SYSTEM_INSTRUCTION,
    TRANSLATION_PROMPT_VERSION,
    TRANSLATION_SYSTEM_INSTRUCTION,
    build_summary_prompt,
    build_translation_prompt,
    parse_translation_response,
)
from game_data_platform.storage import (
    ensure_game_patch_processing,
    get_game_patch_for_processing,
    get_game_patches_for_processing,
    mark_patch_summary_failed,
    mark_patch_translation_failed,
    mark_patch_translation_skipped,
    save_patch_summary,
    save_patch_translation,
    start_patch_summary,
    start_patch_translation,
)
from game_data_platform.text_utils import (
    clean_patch_content,
    make_content_hash,
)


logger = logging.getLogger(__name__)

TARGET_LANGUAGE = "ko"
LLM_REQUEST_ERRORS = (
    APIError,
    GoogleAuthError,
    httpx.HTTPError,
    httpx.InvalidURL,
    RequestException,
    ConnectionError,
    TimeoutError,
    ValueError,
)
# The SDK loads TLS trust material when it constructs its clients.
LLM_CLIENT_ERRORS = (KeyError, OSError) + LLM_REQUEST_ERRORS


def normalize_language(
    language: str | None,
) -> str:
    if not language:
        return ""

    value = language.lower()

    if value.startswith("ko"):
        return "ko"

    if value.startswith("en"):
        return "en"

    return value

def needs_processing(
    patch: dict,
) -> bool:
    source_language = normalize_language(
        patch["source_language"]
    )

    cleaned_content = clean_patch_content(
        patch["content_text"]
    )

    if not cleaned_content:
        return False

    current_hash = make_content_hash(
        cleaned_content
    )

    # 원문 자체가 변경됨
    if (
        patch["source_content_hash"]
        != current_hash
    ):
        return True

    # 아직 processing row 자체가 없음
    if patch["source_content_hash"] is None:
        return True

    # -----------------------------
    # Translation 상태 확인
    # -----------------------------

    if source_language == "ko":
        if (
            patch["translation_status"]
            != "skipped"
        ):
            return True

    elif source_language == "en":
        if (
            patch["translation_status"]
            != "completed"
        ):
            return True

        if (
            patch["translation_prompt_version"]
            != TRANSLATION_PROMPT_VERSION
        ):
            return True

        if not patch["translated_title"]:
            return True

        if not patch["translated_content"]:
            return True

    else:
        # 아직 지원하지 않는 언어도
        # processor가 상태를 남길 수 있도록 처리 대상
        return True

    # -----------------------------
    # Summary 상태 확인
    # -----------------------------

    if patch["summary_status"] != "completed":
        return True

    if (
        patch["summary_prompt_version"]
        != SUMMARY_PROMPT_VERSION
    ):
        return True

    if not patch["summary"]:
        return True

    return False

class _PatchProcessingSuperseded(Exception):
    """The source changed or a competing job already saved a successful result."""


def _require_current(updated: bool) -> None:
    if not updated:
        raise _PatchProcessingSuperseded


def process_patch(patch: dict, client, force: bool = False) -> bool:
    """Process a patch snapshot. Return False if it was superseded."""
    return _process_patch_result(patch, client, force) != "superseded"


def _process_patch_result(patch: dict, client, force: bool = False) -> str:
    try:
        completed = _process_patch(patch, client, force)
    except _PatchProcessingSuperseded:
        logger.info("patch_id=%s discarded superseded LLM work", patch["patch_id"])
        return "superseded"
    return "succeeded" if completed else "failed"


def _process_patch(patch: dict, client, force: bool) -> bool:
    patch_id = patch["patch_id"]
    source_language = normalize_language(patch["source_language"])
    cleaned_content = clean_patch_content(patch["content_text"])

    if not cleaned_content:
        logger.warning("patch_id=%s empty content", patch_id)
        return False

    content_hash = make_content_hash(cleaned_content)
    content_changed = patch["source_content_hash"] != content_hash
    initial_translation_status = "skipped" if source_language == "ko" else "pending"

    _require_current(ensure_game_patch_processing(
        patch_id, TARGET_LANGUAGE, content_hash, initial_translation_status,
    ))

    logger.info(
        "patch_id=%s game=%s language=%s",
        patch_id, patch["game_name"], source_language,
    )
    translation_reran = False

    if source_language == "ko":
        if force or content_changed or patch["translation_status"] != "skipped":
            _require_current(mark_patch_translation_skipped(patch_id, content_hash))

        korean_title = patch["title"]
        korean_content = cleaned_content

    elif source_language == "en":
        translation_needed = (
            force
            or content_changed
            or patch["translation_status"] != "completed"
            or patch["translation_prompt_version"] != TRANSLATION_PROMPT_VERSION
            or not patch["translated_content"]
            or not patch["translated_title"]
        )

        if translation_needed:
            logger.info("patch_id=%s translating", patch_id)
            _require_current(start_patch_translation(patch_id, content_hash))

            prompt = build_translation_prompt(
                game_name=patch["game_name"],
                title=patch["title"],
                content=cleaned_content,
            )
            try:
                response = client.generate(
                    prompt, system_instruction=TRANSLATION_SYSTEM_INSTRUCTION,
                )
                korean_title, korean_content = parse_translation_response(response)
            except LLM_REQUEST_ERRORS as exc:
                reason = type(exc).__name__
                _require_current(mark_patch_translation_failed(patch_id, content_hash, reason))
                logger.warning("patch_id=%s translation failed (%s)", patch_id, reason)
                return False

            _require_current(save_patch_translation(
                patch_id=patch_id,
                expected_source_content_hash=content_hash,
                translated_title=korean_title,
                translated_content=korean_content,
                provider=client.provider,
                model=client.model,
                prompt_version=TRANSLATION_PROMPT_VERSION,
            ))
            translation_reran = True

        else:
            korean_title = patch["translated_title"]
            korean_content = patch["translated_content"]

    else:
        error = f"Unsupported source language: {patch['source_language']}"
        _require_current(mark_patch_translation_failed(patch_id, content_hash, error))
        logger.error("patch_id=%s %s", patch_id, error)
        return False

    summary_needed = (
        force
        or content_changed
        or translation_reran
        or patch["summary_status"] != "completed"
        or patch["summary_prompt_version"] != SUMMARY_PROMPT_VERSION
    )

    if not summary_needed:
        logger.info("patch_id=%s already processed", patch_id)
        return True

    logger.info("patch_id=%s summarizing", patch_id)
    _require_current(start_patch_summary(patch_id, content_hash))

    prompt = build_summary_prompt(
        game_name=patch["game_name"],
        title=korean_title,
        content=korean_content,
    )
    try:
        summary = client.generate(prompt, system_instruction=SUMMARY_SYSTEM_INSTRUCTION)
    except LLM_REQUEST_ERRORS as exc:
        reason = type(exc).__name__
        _require_current(mark_patch_summary_failed(patch_id, content_hash, reason))
        logger.warning("patch_id=%s summary failed (%s)", patch_id, reason)
        return False

    _require_current(save_patch_summary(
        patch_id=patch_id,
        expected_source_content_hash=content_hash,
        summary=summary,
        provider=client.provider,
        model=client.model,
        prompt_version=SUMMARY_PROMPT_VERSION,
    ))
    logger.info("patch_id=%s completed", patch_id)
    return True


def process_patch_by_id(
    patch_id: int,
    force: bool = False,
) -> dict:
    patch = get_game_patch_for_processing(
        patch_id
    )

    if patch is None:
        return {
            "patch_id": patch_id,
            "status": "not_found",
        }

    if (
        not force
        and not needs_processing(patch)
    ):
        return {
            "patch_id": patch_id,
            "status": "already_completed",
        }

    client = create_llm_client()

    current = process_patch(patch=patch, client=client, force=force)

    return {
        "patch_id": patch_id,
        "status": "processed" if current else "superseded",
    }

def run_patch_llm_processing(
    process_limit: int = 0,
    scan_page_size: int = 50,
) -> dict:
    client = None
    counts = {"processed": 0, "succeeded": 0, "failed": 0, "superseded": 0}
    offset = 0

    while process_limit <= 0 or counts["processed"] < process_limit:
        patches = get_game_patches_for_processing(limit=scan_page_size, offset=offset)
        if not patches:
            break

        for patch in patches:
            if not needs_processing(patch):
                continue

            if client is None:
                try:
                    client = create_llm_client()
                except LLM_CLIENT_ERRORS as exc:
                    reason = type(exc).__name__
                    logger.warning("LLM client unavailable (%s)", reason)
                    return {**counts, "client_error": reason}

            outcome = _process_patch_result(patch, client)
            counts[outcome] += 1
            counts["processed"] += 1
            if 0 < process_limit <= counts["processed"]:
                break

        offset += scan_page_size

    logger.info("LLM processing result: %s", counts)
    return counts


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format=(
            "%(asctime)s | "
            "%(levelname)s | "
            "%(message)s"
        ),
    )

    process_limit = int(
        os.getenv(
            "PATCH_LLM_PROCESS_LIMIT",
            "0",
        )
    )

    scan_page_size = int(
        os.getenv(
            "PATCH_LLM_SCAN_PAGE_SIZE",
            "50",
        )
    )

    result = run_patch_llm_processing(
        process_limit=process_limit,
        scan_page_size=scan_page_size,
    )

    print(result)


if __name__ == "__main__":
    main()
