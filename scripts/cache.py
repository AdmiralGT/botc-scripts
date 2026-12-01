from collections.abc import Callable
from datetime import date

import requests
from django.core.cache import cache

from scripts import models

CACHE_TIMEOUT = 60 * 60 * 1  # 1 hour
CLOCKTOWER_CHARACTERS_CACHE_KEY = "clocktower_characters"
HOMEBREW_CHARACTERS_CACHE_KEY = "homebrew_characters"
OFFICIAL_ROLES_CACHE_KEY = "official_roles"
SCRIPT_COUNT_HISTORY_CACHE_KEY = "script_count_history"


def get_clocktower_characters(force=False) -> dict[str, models.ClocktowerCharacter]:
    characters = cache.get(CLOCKTOWER_CHARACTERS_CACHE_KEY)
    if force or characters is None:
        characters = {character.character_id: character for character in models.ClocktowerCharacter.objects.all()}
        cache.set(CLOCKTOWER_CHARACTERS_CACHE_KEY, characters, timeout=CACHE_TIMEOUT)  # Cache for 24 hours
    return characters


def get_homebrew_characters(force=False) -> dict[str, models.HomebrewCharacter]:
    characters = cache.get(HOMEBREW_CHARACTERS_CACHE_KEY)
    if force or characters is None:
        characters = {character.character_id: character for character in models.HomebrewCharacter.objects.all()}
        cache.set(HOMEBREW_CHARACTERS_CACHE_KEY, characters, timeout=CACHE_TIMEOUT)  # Cache for 24 hours
    return characters


def get_official_roles() -> list[dict] | None:
    roles = cache.get(OFFICIAL_ROLES_CACHE_KEY)
    if roles is not None:
        return roles

    try:
        response = requests.get("https://release.botc.app/resources/data/roles.json", timeout=2)
    except requests.exceptions.Timeout:
        return None

    if not response.ok:
        return None

    roles = response.json()
    cache.set(OFFICIAL_ROLES_CACHE_KEY, roles, timeout=CACHE_TIMEOUT)
    return roles


def get_script_count_history(
    today: date, compute: Callable[[date], tuple[list[str], list[int]]]
) -> tuple[list[str], list[int]]:
    # Keyed by day so the chart always ends today. Not invalidated on upload: the cache is
    # per gunicorn worker, so a new script can take up to CACHE_TIMEOUT to appear.
    cache_key = f"{SCRIPT_COUNT_HISTORY_CACHE_KEY}:{today.isoformat()}"
    history = cache.get(cache_key)
    if history is None:
        history = compute(today)
        cache.set(cache_key, history, timeout=CACHE_TIMEOUT)
    return history
