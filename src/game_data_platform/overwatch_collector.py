import logging

import httpx

from game_data_platform.overwatch import get_patch_notes
from game_data_platform.storage import save_overwatch_patch_note


logger = logging.getLogger(__name__)
LOCALES = ["ko-KR", "en-US"]


def collect_overwatch_patch_notes() -> dict:
    locale_results = []
    for locale in LOCALES:
        try:
            patches = get_patch_notes(locale)
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
            error = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            logger.warning("Overwatch fetch failed: locale=%s error=%s", locale, error)
            locale_results.append({"locale": locale, "status": "failed", "fetched": 0,
                                   "inserted": 0, "error": error})
            continue

        inserted = sum(save_overwatch_patch_note(patch) for patch in patches)
        locale_results.append({"locale": locale, "status": "success", "fetched": len(patches),
                               "inserted": inserted})

    result = {
        "fetched": sum(locale["fetched"] for locale in locale_results),
        "inserted": sum(locale["inserted"] for locale in locale_results),
        "failed": sum(locale["status"] == "failed" for locale in locale_results),
        "locales": locale_results,
    }
    logger.info("Overwatch collector result: %s", result)
    return result


def main() -> None:
    print(collect_overwatch_patch_notes())
