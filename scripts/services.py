"""
Business logic shared by the HTML views, the REST API and the management commands.
"""

from collections import Counter
from collections.abc import Iterable

import requests
from django.core.cache import cache as default_cache
from django.db import transaction
from versionfield import Version

from scripts import cache, models
from scripts.script_json import META_ID

SAO_ORDER_URL = "https://botc-tools.vercel.app/sao-sorter/order.json"
EXTERNAL_REQUEST_TIMEOUT = 2  # seconds
DEFAULT_SAO_ORDER = "7"

SAO_ORDER_CACHE_KEY = "sao_order"
EXTERNAL_DATA_CACHE_TIMEOUT = 60 * 60
EXTERNAL_FAILURE_CACHE_TIMEOUT = 60 * 5  # Don't hammer an external site that is down

HOMEBREW_CHARACTER_NAME_MAX_LENGTH = 30

COUNT_FIELD_BY_TYPE = {
    models.CharacterType.TOWNSFOLK: "num_townsfolk",
    models.CharacterType.OUTSIDER: "num_outsiders",
    models.CharacterType.MINION: "num_minions",
    models.CharacterType.DEMON: "num_demons",
    models.CharacterType.FABLED: "num_fabled",
    models.CharacterType.LORIC: "num_loric",
    models.CharacterType.TRAVELLER: "num_travellers",
}

# The "team" values that script JSON can contain. "traveler" is the spelling the official tools use.
CHARACTER_TYPE_BY_TEAM = {
    "townsfolk": models.CharacterType.TOWNSFOLK,
    "outsider": models.CharacterType.OUTSIDER,
    "minion": models.CharacterType.MINION,
    "demon": models.CharacterType.DEMON,
    "traveler": models.CharacterType.TRAVELLER,
    "traveller": models.CharacterType.TRAVELLER,
    "fabled": models.CharacterType.FABLED,
    "loric": models.CharacterType.LORIC,
}

HOMEBREWINESS_TAG_NAMES = {
    models.Homebrewiness.HYBRID: "Hybrid Script",
    models.Homebrewiness.HOMEBREW: "Homebrew Script",
}

# Passed as ``official_roles`` to mean "fetch them now". None means the fetch was attempted and failed.
FETCH_OFFICIAL_ROLES = object()


def get_character_type_from_team(team: str | None) -> models.CharacterType:
    if not isinstance(team, str):
        return models.CharacterType.UNKNOWN
    return CHARACTER_TYPE_BY_TEAM.get(team, models.CharacterType.UNKNOWN)


def get_sao_ordering() -> dict[str, str]:
    """
    The community "Storyteller Approved Order" of characters, keyed by character ID.
    """
    ordering = default_cache.get(SAO_ORDER_CACHE_KEY)
    if ordering is None:
        try:
            response = requests.get(SAO_ORDER_URL, timeout=EXTERNAL_REQUEST_TIMEOUT)
            response.raise_for_status()
            fetched = response.json()
        except (requests.RequestException, ValueError):
            fetched = None
        ordering = fetched if isinstance(fetched, dict) else {}
        timeout = EXTERNAL_DATA_CACHE_TIMEOUT if ordering else EXTERNAL_FAILURE_CACHE_TIMEOUT
        default_cache.set(SAO_ORDER_CACHE_KEY, ordering, timeout=timeout)
    return ordering


def get_all_roles(edition: models.Edition) -> list[dict[str, str]]:
    """
    Every official character up to and including ``edition``, in Storyteller Approved Order.
    """
    ordering = get_sao_ordering()
    character_ids = (
        models.ClocktowerCharacter.objects.filter(edition__lte=edition)
        .order_by("character_id")
        .values_list("character_id", flat=True)
    )
    ordered_ids = sorted(character_ids, key=lambda character_id: ordering.get(character_id, DEFAULT_SAO_ORDER))
    return [{"id": character_id} for character_id in ordered_ids]


def _find_character(entry, official: dict, homebrew: dict):
    """
    The character a script entry refers to, or None if it is the _meta entry or isn't recognised.

    Entries are normally {"id": ...} objects, but plain ID strings are supported for legacy content
    (which can only refer to official characters).
    """
    if isinstance(entry, str):
        return official.get(entry)
    if isinstance(entry, dict):
        character_id = entry.get("id", "")
        if character_id == META_ID:
            return None
        return official.get(character_id) or homebrew.get(character_id)
    return None


def count_characters_by_type(script_content: list, homebrew_characters: dict | None = None) -> Counter:
    """
    Count the characters of each CharacterType in a script.

    ``homebrew_characters`` (keyed by character ID) can be provided when the cached homebrew characters might be
    out of date, e.g. straight after saving a script that introduced new ones.
    """
    official = cache.get_clocktower_characters()
    homebrew = cache.get_homebrew_characters() if homebrew_characters is None else homebrew_characters

    counts = Counter()
    for entry in script_content:
        character = _find_character(entry, official, homebrew)
        if character:
            counts[character.character_type] += 1
    return counts


def count_character(script_content: list, character_type: models.CharacterType) -> int:
    """
    Count the characters of a single type in a script. To count several types, use count_characters_by_type.
    """
    return count_characters_by_type(script_content)[character_type]


def get_character_count_fields(script_content: list, homebrew_characters: dict | None = None) -> dict[str, int]:
    """
    The ScriptVersion ``num_*`` fields for a script's content.
    """
    counts = count_characters_by_type(script_content, homebrew_characters)
    return {field: counts[character_type] for character_type, field in COUNT_FIELD_BY_TYPE.items()}


def calculate_edition(script_content: list) -> int:
    """
    The earliest edition that contains every character in the script. If we don't recognise a character it
    needs tokens we don't know about, so the script is treated as needing all of them.
    """
    official = cache.get_clocktower_characters()
    edition = models.Edition.BASE
    for entry in script_content:
        if isinstance(entry, dict) and entry.get("id", "") == META_ID:
            continue

        character = _find_character(entry, official, {})
        if character is None:
            return models.Edition.ALL
        edition = max(edition, character.edition)
    return edition


def _join_list(value) -> str:
    """
    Join a list of strings from script JSON with commas. The field may be missing or null.
    """
    return ",".join(value or [])


def _homebrew_character_fields(item: dict, character_id: str) -> dict:
    image_url = item.get("image")
    if isinstance(image_url, list):
        image_url = ",".join(image_url)

    return {
        "character_name": (item.get("name") or character_id)[:HOMEBREW_CHARACTER_NAME_MAX_LENGTH],
        "image_url": image_url,
        "character_type": get_character_type_from_team(item.get("team")).value,
        "ability": item.get("ability") or "",
        "first_night_position": item.get("firstNight"),
        "other_night_position": item.get("otherNight"),
        "first_night_reminder": item.get("firstNightReminder"),
        "other_night_reminder": item.get("otherNightReminder"),
        "global_reminders": _join_list(item.get("remindersGlobal")),
        "reminders": _join_list(item.get("reminders")),
        "modifies_setup": item.get("setup", False),
    }


def create_characters_and_determine_homebrew_status(
    script_content: list[dict],
    script: models.Script,
    *,
    clocktower_character_types: dict[str, str] | None = None,
    homebrew_character_updates: dict[str, models.HomebrewCharacter] | None = None,
    official_roles=FETCH_OFFICIAL_ROLES,
) -> models.Homebrewiness:
    """
    Save any homebrew characters in the script, and work out whether the script is made up of official
    characters, homebrew characters or a mixture of both.

    ``clocktower_character_types`` (character ID -> type) and ``homebrew_character_updates`` let bulk callers
    avoid a query per script: when ``homebrew_character_updates`` is given, homebrew characters are added to it
    rather than saved, and the caller is responsible for saving them.

    ``official_roles`` is the official role data (see cache.get_official_roles). Pass it in when calling inside a
    transaction so the external request isn't made while holding locks. None means it is unavailable.
    """
    if official_roles is FETCH_OFFICIAL_ROLES:
        official_roles = cache.get_official_roles()
    official_role_ids = (
        None if official_roles is None else {role.get("id") for role in official_roles if isinstance(role, dict)}
    )

    if clocktower_character_types is None:
        character_ids = [item.get("id", "") for item in script_content if item.get("id", "") != META_ID]
        clocktower_character_types = dict(
            models.ClocktowerCharacter.objects.filter(character_id__in=character_ids).values_list(
                "character_id", "character_type"
            )
        )

    non_clocktower_characters = 0
    entries_to_ignore = 0

    for item in script_content:
        character_id = item.get("id", "")
        if character_id == META_ID:
            entries_to_ignore += 1
            continue

        character_type = clocktower_character_types.get(character_id)
        if character_type is not None:
            # Ignore official Loric and Fabled characters, as they shouldn't count against
            # homebrew/hybrid status (homebrew Loric/Fabled characters still count).
            if character_type in (models.CharacterType.LORIC, models.CharacterType.FABLED):
                entries_to_ignore += 1
            continue

        if official_role_ids is not None and character_id in official_role_ids:
            # It's possible we don't know about this character because it has just been released
            # and it's not been added to the database. In this case check the official role data
            # and if it is present, don't mark this as a homebrew character.
            continue
        if official_role_ids is None and len(item.keys()) == 1:
            # If the character element has more than 1 key then it is almost certainly an attempt at a
            # homebrew/hybrid character, otherwise it's probably official when the role list is unavailable.
            continue

        non_clocktower_characters += 1

        defaults = _homebrew_character_fields(item, character_id)
        if homebrew_character_updates is not None:
            homebrew_character_updates[character_id] = models.HomebrewCharacter(
                character_id=character_id, script=script, **defaults
            )
            continue

        if (
            models.HomebrewCharacter.objects.filter(character_id=character_id, script__isnull=False)
            .exclude(script=script)
            .exists()
        ):
            # Belongs to another script; never reassign or overwrite it.
            continue
        models.HomebrewCharacter.objects.update_or_create(
            character_id=character_id, defaults={"script": script, **defaults}
        )

    countable_entries = len(script_content) - entries_to_ignore
    if non_clocktower_characters == 0:
        # This includes a script with nothing but _meta and official Fabled/Loric characters.
        return models.Homebrewiness.CLOCKTOWER
    if non_clocktower_characters == countable_entries:
        return models.Homebrewiness.HOMEBREW
    return models.Homebrewiness.HYBRID


def supersede_latest_version(
    script: models.Script, new_version: str | Version
) -> tuple[bool, models.ScriptVersion | None]:
    """
    Mark the script's current latest version as no longer the latest if ``new_version`` is newer than it.

    ``new_version`` can be a version string (from a form) or a Version (from a serializer's validated data).

    Returns whether the new version will be the latest, and the version that was superseded (if any).
    """
    latest_version = script.latest_version()
    if latest_version is None:
        return True, None

    if Version(str(new_version)) > latest_version.version:
        latest_version.latest = False
        latest_version.save(update_fields=["latest"])
        return True, latest_version

    # We're uploading an older version than the latest, so that's still the current latest.
    return False, None


def get_homebrewiness_tag(homebrewiness: models.Homebrewiness) -> models.ScriptTag | None:
    tag_name = HOMEBREWINESS_TAG_NAMES.get(homebrewiness)
    if tag_name is None:
        return None
    return models.ScriptTag.objects.filter(name=tag_name).first()


def create_script_version(
    *,
    script: models.Script,
    content: list[dict],
    version: str,
    script_type: str,
    author: str | None,
    pdf,
    notes: str | None,
    is_latest: bool,
    tags: Iterable[models.ScriptTag] = (),
    inherited_tags: Iterable[models.ScriptTag] = (),
    official_roles=FETCH_OFFICIAL_ROLES,
) -> models.ScriptVersion:
    """
    Create a new version of a script, working out its edition, character counts and homebrew status.

    ``official_roles`` should be fetched (cache.get_official_roles) before any surrounding transaction is opened,
    so the external request isn't made while holding row locks.
    """
    if official_roles is FETCH_OFFICIAL_ROLES:
        official_roles = cache.get_official_roles()

    with transaction.atomic():
        homebrewiness = create_characters_and_determine_homebrew_status(content, script, official_roles=official_roles)

        # The character cache may not know about homebrew characters that were only just created, so look
        # them up directly.
        homebrew_characters = models.HomebrewCharacter.objects.in_bulk(
            [item.get("id", "") for item in content if item.get("id", "") != META_ID]
        )

        script_version = models.ScriptVersion.plain_objects.create(
            script=script,
            version=version,
            script_type=script_type,
            content=content,
            pdf=pdf,
            author=author,
            notes=notes or "",
            latest=is_latest,
            edition=calculate_edition(content),
            homebrewiness=homebrewiness,
            **get_character_count_fields(content, homebrew_characters),
        )

        homebrewiness_tag = get_homebrewiness_tag(homebrewiness)
        script_version.tags.add(*tags, *inherited_tags, *([homebrewiness_tag] if homebrewiness_tag else []))
    return script_version


def update_script_version(script_version: models.ScriptVersion, cleaned_data: dict, author, user) -> None:
    """
    Update the editable details (not the content) of an existing script version from the upload form.
    """
    script_version.script_type = cleaned_data["script_type"]
    script_version.author = author
    if cleaned_data.get("notes", None):
        script_version.notes = cleaned_data["notes"]
    if cleaned_data.get("pdf", None):
        # Delete old PDF if it exists to prevent orphaned files
        if script_version.pdf:
            script_version.pdf.delete(save=False)
        script_version.pdf = cleaned_data["pdf"]

    if user.is_staff:
        # Staff members can see all the tags in the form, so any changes they make
        # should actually me made.
        script_version.tags.set(cleaned_data["tags"])
    else:
        # Non-staff members can't see non-public tags so add the current non-public tags back
        current_tags = script_version.tags.filter(public=False)
        script_version.tags.set(cleaned_data["tags"] | current_tags)
    script_version.save()


def translate_json_content(script_content: list[dict], language: str) -> list[dict]:
    """
    Replace each character in the script with its full character JSON translated into ``language``.

    Characters that aren't official characters can't be translated and are replaced with an empty object.
    Official characters without a translation are left in their original language. The _meta entry is left as is.
    """
    character_ids = [entry.get("id") for entry in script_content if entry.get("id") != META_ID]
    characters = models.ClocktowerCharacter.objects.in_bulk(character_ids)
    translations = {
        translation.character_id: translation
        for translation in models.Translation.objects.filter(language=language, character_id__in=character_ids)
    }

    translated_content = []
    for entry in script_content:
        character_id = entry.get("id")
        if character_id == META_ID:
            translated_content.append(entry)
            continue

        character = characters.get(character_id)
        if character is None:
            translated_content.append({})
            continue

        character_json = character.full_character_json()
        translation = translations.get(character_id)
        if translation is not None:
            character_json.update(translation.full_character_json())
        translated_content.append(character_json)
    return translated_content
