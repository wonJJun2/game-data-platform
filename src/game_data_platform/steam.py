import httpx


def get_news_for_app(
    app_id: int,
    count: int = 20,
) -> list[dict]:
    url = (
        "https://api.steampowered.com/"
        "ISteamNews/GetNewsForApp/v2/"
    )

    response = httpx.get(
        url,
        params={
            "appid": app_id,
            "count": count,
            "maxlength": 0,
        },
        timeout=10.0,
    )

    response.raise_for_status()

    data = response.json()

    try:
        items = data["appnews"].get("newsitems", [])
    except (AttributeError, KeyError, TypeError):
        raise ValueError("Steam news response has an invalid appnews object") from None
    if not isinstance(items, list):
        raise ValueError("Steam news response has an invalid newsitems field")
    return items
