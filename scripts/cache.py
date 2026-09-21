import time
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

# Unpickling ~200 model instances from the cache backend is far more expensive than a dictionary
# lookup, and the template tags look characters up many times per page. A short-lived in-process
# copy keeps those lookups cheap while still picking up changes quickly.
LOCAL_TIMEOUT = 60
_local_copies: dict[str, tuple[dict, float]] = {}


def _get_character_map(model, cache_key: str, force: bool) -> dict:
    now = time.monotonic()
    local = _local_copies.get(cache_key)
    if not force and local is not None and local[1] > now:
        return local[0]

    characters = None if force else cache.get(cache_key)
    if characters is None:
        characters = {character.character_id: character for character in model.objects.all()}
        cache.set(cache_key, characters, timeout=CACHE_TIMEOUT)

    _local_copies[cache_key] = (characters, now + LOCAL_TIMEOUT)
    return characters


def get_clocktower_characters(force=False) -> dict[str, models.ClocktowerCharacter]:
    return _get_character_map(models.ClocktowerCharacter, CLOCKTOWER_CHARACTERS_CACHE_KEY, force)


def get_homebrew_characters(force=False) -> dict[str, models.HomebrewCharacter]:
    return _get_character_map(models.HomebrewCharacter, HOMEBREW_CHARACTERS_CACHE_KEY, force)


def get_character(character_id: str) -> models.ClocktowerCharacter | models.HomebrewCharacter | None:
    """
    Look up a character by ID, preferring official characters over homebrew ones.
    """
    return get_clocktower_characters().get(character_id) or get_homebrew_characters().get(character_id)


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
