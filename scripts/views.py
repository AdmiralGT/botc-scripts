import json as js
import os
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from tempfile import TemporaryFile
from typing import Any
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import permission_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, F, IntegerField, Min, OuterRef, Prefetch, Q, Subquery, Value
from django.db.models.functions import Coalesce, TruncDate
from django.http import (
    FileResponse,
    Http404,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
    QueryDict,
)
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.text import get_valid_filename
from django.views import generic
from django.views.decorators.http import require_GET
from django_filters.views import FilterView
from django_tables2.views import SingleTableMixin, SingleTableView
from versionfield import Version

from scripts import (
    cache,
    constants,
    filters,
    forms,
    models,
    popularity,
    script_json,
    tables,
)
from scripts.redirects import get_safe_redirect_url


def build_script_count_history(
    start_date: date, end_date: date, initial_count: int, additions_by_date: dict[date, int]
) -> tuple[list[str], list[int]]:
    dates = []
    counts = []
    count = initial_count
    current_date = start_date

    while current_date <= end_date:
        count += additions_by_date.get(current_date, 0)
        dates.append(current_date.isoformat())
        counts.append(count)
        current_date += timedelta(days=1)

    return dates, counts


class ScriptOrderToggleMixin:
    order_query_parameter = "script_order"

    def order_script_queryset(self, queryset):
        ordering = "pk" if self.request.GET.get(self.order_query_parameter) == "asc" else "-pk"
        return queryset.order_by(ordering)

    def get_script_order_toggle(self):
        oldest_first = self.request.GET.get(self.order_query_parameter) == "asc"
        query_params = self.request.GET.copy()
        query_params.pop("page", None)
        query_params.pop("sort", None)
        if oldest_first:
            query_params.pop(self.order_query_parameter, None)
        else:
            query_params[self.order_query_parameter] = "asc"

        label = "Show newest first" if oldest_first else "Show oldest first"
        return f"?{query_params.urlencode()}", label

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        oldest_first = self.request.GET.get(self.order_query_parameter) == "asc"
        context["script_order_oldest_first"] = oldest_first
        context["script_order_toggle_url"], context["script_order_toggle_label"] = self.get_script_order_toggle()
        return context

    def get_table(self, **kwargs):
        table = super().get_table(**kwargs)
        table.script_order_toggle_url, table.script_order_toggle_label = self.get_script_order_toggle()
        table.script_order_oldest_first = self.request.GET.get(self.order_query_parameter) == "asc"
        return table

    def get_filterset_kwargs(self, filterset_class):
        kwargs = super().get_filterset_kwargs(filterset_class)
        data = kwargs["data"]
        if data is not None and self.order_query_parameter in data:
            data = data.copy()
            data.pop(self.order_query_parameter)
            kwargs["data"] = data or None
        return kwargs


class ActiveFilterStyleMixin:
    def get_filterset(self, filterset_class):
        filterset = super().get_filterset(filterset_class)
        filter_form = filterset.form
        filter_form.is_valid()
        cleaned_data = getattr(filter_form, "cleaned_data", {})
        errors = filter_form.errors
        for field_name in filter_form.changed_data:
            if field_name not in errors and cleaned_data.get(field_name):
                widget = filter_form.fields[field_name].widget
                classes = widget.attrs.get("class", "").split()
                if "is-valid" not in classes:
                    classes.append("is-valid")
                widget.attrs["class"] = " ".join(classes)
        return filterset


class ScriptsListView(ActiveFilterStyleMixin, ScriptOrderToggleMixin, SingleTableMixin, FilterView):
    model = models.ScriptVersion
    template_name = "scriptlist.html"
    table_pagination = {"per_page": 20}
    ordering = ["-pk"]
    script_view = None

    def get_queryset(self):
        return self.order_script_queryset(super().get_queryset()).prefetch_related(
            Prefetch(
                "tags",
                queryset=models.ScriptTag.objects.all().order_by("order"),
            )
        )

    def get_filterset_class(self):
        if self.request.user.is_authenticated:
            return filters.FavouriteScriptVersionFilter
        return filters.ScriptVersionFilter

    def get_filterset_kwargs(self, filterset_class):
        kwargs = super().get_filterset_kwargs(filterset_class)
        if kwargs["data"] is None:
            kwargs["data"] = {"latest": True}
        return kwargs

    def get_table_class(self):
        if self.request.user.is_authenticated:
            return tables.UserClocktowerTable
        return tables.ClocktowerTable


class PopularityView(ActiveFilterStyleMixin, SingleTableMixin, FilterView):
    model = models.ScriptVersion
    filterset_class = filters.PopularityScriptVersionFilter
    template_name = "popularity.html"
    table_pagination = {"per_page": 20}

    def get_queryset(self):
        period_index = popularity.normalize_period_index(self.request.GET.get("period_index"))
        period_days = popularity.POPULARITY_PERIODS[period_index]
        cutoff = timezone.now() - timedelta(days=period_days)
        recent_events = (
            models.ScriptEngagementEvent.objects.filter(created_at__gte=cutoff)
            .order_by()
            .values("script_id")
            .annotate(
                votes_added=Count(
                    "pk",
                    filter=Q(event_type=models.ScriptEngagementEvent.EventType.VOTE_ADDED),
                ),
                votes_removed=Count(
                    "pk",
                    filter=Q(event_type=models.ScriptEngagementEvent.EventType.VOTE_REMOVED),
                ),
                favourites_added=Count(
                    "pk",
                    filter=Q(event_type=models.ScriptEngagementEvent.EventType.FAVOURITE_ADDED),
                ),
                favourites_removed=Count(
                    "pk",
                    filter=Q(event_type=models.ScriptEngagementEvent.EventType.FAVOURITE_REMOVED),
                ),
            )
            .annotate(
                vote_change=F("votes_added") - F("votes_removed"),
                favourite_change=F("favourites_added") - F("favourites_removed"),
            )
        )
        # One grouped pass over the period's events picks the scripts with a positive change, so the
        # per-script subqueries below only run for those rows and the paginator's COUNT skips them.
        popular_script_ids = recent_events.filter(Q(vote_change__gt=0) | Q(favourite_change__gt=0)).values("script_id")
        events_by_script = recent_events.filter(script_id=OuterRef("script_id"))
        return (
            models.ScriptVersion.plain_objects.filter(
                latest=True,
                homebrewiness=models.Homebrewiness.CLOCKTOWER,
                script_id__in=Subquery(popular_script_ids),
            )
            .select_related("script")
            .prefetch_related(Prefetch("tags", queryset=models.ScriptTag.objects.order_by("order")))
            .annotate(
                score=Coalesce(
                    Subquery(events_by_script.values("vote_change")[:1]),
                    Value(0),
                    output_field=IntegerField(),
                ),
                num_favs=Coalesce(
                    Subquery(events_by_script.values("favourite_change")[:1]),
                    Value(0),
                    output_field=IntegerField(),
                ),
            )
        )

    def get_table_class(self):
        if self.request.user.is_authenticated:
            return tables.UserPopularityClocktowerTable
        return tables.PopularityClocktowerTable

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        period_index = popularity.normalize_period_index(self.request.GET.get("period_index"))
        context["period_index"] = period_index
        context["period_days"] = popularity.POPULARITY_PERIODS[period_index]
        context["popularity_periods"] = popularity.POPULARITY_PERIODS
        return context


class UserScriptsListView(
    ActiveFilterStyleMixin, LoginRequiredMixin, ScriptOrderToggleMixin, SingleTableMixin, FilterView
):
    model = models.ScriptVersion
    table_class = tables.UserClocktowerTable
    template_name = "scriptlist.html"
    script_view = None
    table_pagination = {"per_page": 20}
    ordering = ["-pk"]

    def get_filterset_class(self):
        return filters.UserScriptVersionFilter

    def get_queryset(self):
        queryset = super().get_queryset()
        queryset = self.order_script_queryset(queryset)
        queryset = queryset.prefetch_related("tags")
        if self.script_view == "favourite":
            queryset = queryset.filter(script__favourites__user=self.request.user)
        elif self.script_view == "owned":
            queryset = queryset.filter(script__owner=self.request.user)
        return queryset

    def get_filterset_kwargs(self, filterset_class):
        kwargs = super().get_filterset_kwargs(filterset_class)
        data = kwargs["data"]
        # The filter form carries a hidden marker, and sort, page and tag links keep the query string it submitted.
        # Without the marker (a plain visit, or a link such as ?search= or ?tags=), show all of the user's scripts,
        # hybrid and homebrew included, so the list isn't mistaken for empty. With it, the ticked boxes decide.
        if data is None or filters.FILTER_SUBMITTED_PARAM not in data:
            data = data.copy() if data is not None else QueryDict(mutable=True)
            for name in ("include_hybrid", "include_homebrew"):
                data.setdefault(name, "on")
            kwargs["data"] = data
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["filter_submitted_param"] = filters.FILTER_SUBMITTED_PARAM
        return context


def get_comment_data(comment: models.Comment, indent: int) -> list:
    data = []
    comment_data = {}
    comment_data["comment"] = comment
    comment_data["indent"] = indent
    data.append(comment_data)
    for child_comment in comment.children.all().order_by("created"):
        data.extend(get_comment_data(child_comment, min(indent + 1, 6)))
    return data


def get_comments(script: models.Script) -> dict:
    comments = []
    for comment in script.comments.filter(parent__isnull=True).order_by("created"):
        comments.extend(get_comment_data(comment, 0))
    return comments


def count_character(script_content, character_type: models.CharacterType) -> int:
    count = 0
    clocktower_characters = cache.get_clocktower_characters()
    for json_entry in script_content:
        character = None
        character_id = ""
        if isinstance(json_entry, str):
            character = clocktower_characters.get(json_entry, None)
        elif isinstance(json_entry, dict):
            character_id = json_entry.get("id", "")
            if character_id == "_meta":
                continue
            character = clocktower_characters.get(character_id, None)
            if not character:
                character = cache.get_homebrew_characters().get(character_id, None)

        if character and character.character_type == character_type:
            count += 1
    return count


def calculate_edition(script_content: dict) -> int:
    edition = models.Edition.BASE
    clocktower_characters = cache.get_clocktower_characters()
    for json_entry in script_content:
        character = None
        character_id = ""
        if isinstance(json_entry, str):
            character = clocktower_characters.get(json_entry, None)
        elif isinstance(json_entry, dict):
            character_id = json_entry.get("id", "")
            if character_id == "_meta":
                continue
            character = clocktower_characters.get(character_id, None)

        if not character:
            # We don't know what this character is, therefore this needs
            # tokens we don't know about.
            edition = models.Edition.ALL
        elif character.edition > edition:
            edition = character.edition

        if edition == models.Edition.ALL:
            return edition

    return edition


class ScriptView(generic.DetailView):
    template_name = "script.html"
    model = models.Script

    def get_queryset(self):
        return models.Script.objects.select_related("owner").prefetch_related(
            Prefetch(
                "versions",
                queryset=models.ScriptVersion.objects.prefetch_related("tags").order_by("-version"),
            ),
            Prefetch(
                "comments",
                queryset=models.Comment.objects.select_related("user")
                .prefetch_related(
                    Prefetch("children", queryset=models.Comment.objects.select_related("user").order_by("created"))
                )
                .filter(parent__isnull=True)
                .order_by("created"),
            ),
            "votes",
            "favourites",
        )

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        context = self.get_context_data(object=self.object)
        context["active-tab"] = ""
        _messages = messages.get_messages(request)
        for message in _messages:
            context["activetab"] = message.message
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        if "selected_version" in self.request.GET:
            current_script = self.object.versions.get(version=self.request.GET["selected_version"])
        elif "version" in self.kwargs:
            current_script = self.object.versions.get(version=self.kwargs["version"])
        else:
            current_script = self.object.versions.order_by("-version").first()
        context["script_version"] = current_script

        changes = {}
        diff_script_version = None
        for script_version in self.object.versions.all().order_by("-version"):
            # If we're looking at an older script, don't show changes future to that.
            if script_version.version > current_script.version:
                continue

            if diff_script_version:
                changes[diff_script_version.version] = {}
                changes[diff_script_version.version]["additions"] = script_json.get_json_additions(
                    script_version.content.copy(),
                    diff_script_version.content.copy(),
                )
                changes[diff_script_version.version]["deletions"] = script_json.get_json_additions(
                    diff_script_version.content.copy(),
                    script_version.content.copy(),
                )
                changes[diff_script_version.version]["changes"] = script_json.get_json_changes(
                    script_version.content.copy(),
                    diff_script_version.content.copy(),
                )
                changes[diff_script_version.version]["previous_version"] = script_version.version
                changes[diff_script_version.version]["created"] = diff_script_version.created
            diff_script_version = script_version

        context["changes"] = changes
        context["script_version"] = current_script
        context["comments"] = get_comments(current_script.script)
        visible = Q(is_public=True)
        if self.request.user.is_authenticated:
            visible |= Q(owner=self.request.user)
        context["collections"] = list(current_script.collections.filter(visible).order_by("pk"))
        context["languages"] = (
            models.Translation.objects.values_list("language", flat=True).distinct("language").order_by("language")
        )

        context["can_delete"] = self.request.user == current_script.script.owner
        context["script_tool_link"] = (
            f"https://script.bloodontheclocktower.com?script={script_json.compress_json(current_script.content)}"
        )
        context["bootlegger_rules"] = script_json.get_bootlegger_rules_from_json(current_script.content)

        return context


def get_all_roles(edition: models.Edition):
    roles = []
    ordering = {}
    try:
        r = requests.get("https://botc-tools.vercel.app/sao-sorter/order.json")
        ordering = r.json()
    except requests.RequestException:
        pass
    for character in models.ClocktowerCharacter.objects.all().filter(edition__lte=edition):
        roles.append(Role(character.character_id, ordering.get(character.character_id, "7")))
    roles.sort()
    return [{"id": x.character_id} for x in roles]


@dataclass
class Role:
    character_id: str
    sao_order: str

    def __lt__(self, other):
        return self.sao_order < other.sao_order


def get_edition_from_request(request):
    if "selected_edition" in request.GET:
        for possible_edition in models.Edition:
            if possible_edition.label == request.GET.get("selected_edition"):
                return possible_edition
    return models.Edition.ALL


class AllRolesScriptView(generic.TemplateView):
    template_name = "all_roles.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        edition = get_edition_from_request(self.request)
        context["content"] = get_all_roles(edition)
        context["edition"] = edition
        context["editions"] = models.Edition.choices
        context["languages"] = (
            models.Translation.objects.values_list("language", flat=True).distinct("language").order_by("language")
        )
        return context


def download_all_roles_json(request, language: str | None = None) -> FileResponse:
    edition = get_edition_from_request(request)
    content = get_all_roles(edition)
    content = translate_content(content, request, language)
    return json_file_response("all_roles", "", content)


def update_script(script_version: models.ScriptVersion, cleaned_data, author, user):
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


class BaseScriptUploadView(generic.FormView):
    template_name = "upload.html"
    script_version = None

    def post(self, request, *args, **kwargs):
        if settings.UPLOAD_DISABLED and not request.user.is_staff:
            raise PermissionDenied("Uploads are currently disabled.")
        return super().post(request, *args, **kwargs)

    def get_script(self, script_pk):
        if script_pk:
            script = models.Script.objects.get(pk=script_pk)
            return script

    def get_initial(self):
        initial = super().get_initial()
        script_pk = self.request.GET.get("script", None)
        script = self.get_script(script_pk)
        if script:
            script_version = script.latest_version()
            initial["name"] = script.name
            initial["author"] = script_version.author
            initial["version"] = script_version.version
            if script_version.notes:
                initial["notes"] = script_version.notes

        return initial

    def get_form_kwargs(self):
        """
        We want to provide the user to the Form's clean method so the user
        can't overwrite scripts owned by someone else.
        """
        kwargs = super().get_form_kwargs()
        kwargs.update({"user": self.request.user})
        return kwargs

    def get_form(self):
        """
        If this is an anonymous user, don't allow them to add notes.
        """
        form = super().get_form(self.form_class)

        # If this user isn't authenticated, don't allow them to add notes or upload anonymously
        # (since it will be anonymous anyway).
        if not self.request.user.is_authenticated:
            form.fields.pop("notes")
            form.fields.pop("anonymous")
        else:
            script_pk = self.request.GET.get("script", None)
            if script_pk:
                script = models.Script.objects.get(pk=script_pk)

                # If this script is owned by someone, and it is not the currently logged in
                # user, don't show the notes field.
                if script and script.owner and (script.owner != self.request.user):
                    form.fields.pop("notes")

                # If this is an update to an existing script, we can't make it anonymous.
                if script:
                    form.fields.pop("anonymous")
                    form.fields.get("name").disabled = True

        return form


class ScriptUploadView(BaseScriptUploadView):
    form_class = forms.ScriptForm

    def get_initial(self):
        initial = super().get_initial()
        initial["tags"] = []
        script_pk = self.request.GET.get("script", None)
        script = self.get_script(script_pk)
        if script:
            script_version = script.latest_version()
            if script_version.tags:
                initial["tags"] = script_version.tags.all()

        tags = self.request.GET.getlist("tags", [])
        for tag in tags:
            try:
                initial["tags"].append(models.ScriptTag.objects.get(pk=tag))
            except models.ScriptTag.DoesNotExist:
                continue

        return initial

    def get_form(self):
        form = super().get_form()
        if self.request.user.is_staff and form.fields.get("tags"):
            form.fields.get("tags").queryset = models.ScriptTag.objects.all().order_by("order")
        return form

    def get_success_url(self):
        return "/script/" + str(self.script_version.script.pk)

    @transaction.atomic
    def form_valid(self, form):
        user = self.request.user
        json = script_json.get_json_content(form.cleaned_data)
        is_latest = True
        current_tags = None

        # Temporarily remove getting information from the _meta fields due to them
        # not including spaces.
        # https://github.com/AdmiralGT/botc-scripts/issues/220

        # Use the script name from the JSON in preference of the text field.
        # script_name = script_json.get_name_from_json(json)
        # if not script_name:
        #     script_name = form.cleaned_data["name"]
        script_name = form.cleaned_data["name"]

        # Either get the current script, or create a new one based on the name.
        script, created = models.Script.objects.get_or_create(name=script_name)

        # Serialize uploads for this script before checking or changing its versions.
        script = models.Script.objects.select_for_update().get(pk=script.pk)

        # We only want to set the owner on newly created scripts, so if we've
        # just created the script and the user is authenticated, set the owner to this user
        # unless they uploaded anonymously.
        # It's possible the user is uploading a "new" script by uploading a new version
        # of an existing script with a new name. In this instance, the anonymous field
        # isn't present, so default that this is anonymous.
        if created and user.is_authenticated and not form.cleaned_data.get("anonymous", True):
            script.owner = user
            script.save()

        # Temporarily remove getting information from the _meta fields due to them
        # not including spaces.
        # https://github.com/AdmiralGT/botc-scripts/issues/220

        # Use the author in the JSON in preference of the text field.
        # author = script_json.get_author_from_json(json)
        # if not author:
        #     author = form.cleaned_data["author"]
        author = form.cleaned_data["author"]

        # If the script object has not just been created, we're either updating an existing version of the script
        # or we're uploading a new version of the script.
        if not created:
            try:
                script_version = models.ScriptVersion.objects.get(script=script, version=form.cleaned_data["version"])
                # We're updating an existing version of a script.
                if script_version.content != json:
                    form.add_error(
                        "version",
                        f"Version {form.cleaned_data['version']} already exists. "
                        "You cannot upload a different script with the same version number.",
                    )
                    return self.form_invalid(form)

                update_script(script_version, form.cleaned_data, author, user)
                self.script_version = script_version
                return HttpResponseRedirect(self.get_success_url())
            except models.ScriptVersion.DoesNotExist:
                # We're uploading a new version of this script.
                if script.latest_version():
                    # We need to protect this code against instances where a script doesn't
                    # have a latest version.
                    if script.latest_version().content == json:
                        form.add_error(
                            "content",
                            "This script is identical to the latest version. Please use the same version number if you're trying to update the script.",
                        )
                        return self.form_invalid(form)

                    if Version(form.cleaned_data["version"]) > script.latest_version().version:
                        # This is newer than the latest version, so set that
                        # version to not be latest.
                        current_tags = script.latest_version().tags
                        latest_version = script.latest_version()
                        latest_version.latest = False
                        latest_version.save()
                    else:
                        # We're uploading an older version than the latest, so don't mark this version
                        # as the latest, that's still the current latest.
                        is_latest = False

        homebrewiness = create_characters_and_determine_homebrew_status(json, script)

        num_townsfolk = count_character(json, models.CharacterType.TOWNSFOLK)
        num_outsiders = count_character(json, models.CharacterType.OUTSIDER)
        num_minions = count_character(json, models.CharacterType.MINION)
        num_demons = count_character(json, models.CharacterType.DEMON)
        num_fabled = count_character(json, models.CharacterType.FABLED)
        num_loric = count_character(json, models.CharacterType.LORIC)
        num_travellers = count_character(json, models.CharacterType.TRAVELLER)
        edition = calculate_edition(json)

        # Create the Script Version object from the form.
        self.script_version = models.ScriptVersion.objects.create(
            version=form.cleaned_data["version"],
            script_type=form.cleaned_data["script_type"],
            content=json,
            script=script,
            pdf=form.cleaned_data["pdf"],
            author=author,
            latest=is_latest,
            num_townsfolk=num_townsfolk,
            num_outsiders=num_outsiders,
            num_minions=num_minions,
            num_demons=num_demons,
            num_fabled=num_fabled,
            num_loric=num_loric,
            num_travellers=num_travellers,
            edition=edition,
            homebrewiness=homebrewiness,
        )
        if form.cleaned_data.get("notes", None):
            self.script_version.notes = form.cleaned_data["notes"]
            self.script_version.save()

        # Set the tags to be what the form indicates should be set
        self.script_version.tags.set(form.cleaned_data["tags"])

        # Re-add public tags that are inheritable and haven't been included
        if current_tags:
            for tag in current_tags.all():
                # If the tag is public, and wasn't included in the form
                # or the tag is not inheritable, remove it from the tags to
                # add.
                if tag.public and tag not in form.cleaned_data["tags"] or not tag.inheritable:
                    current_tags.remove(tag)
            self.script_version.tags.add(*current_tags.all())

        if homebrewiness == models.Homebrewiness.HYBRID:
            try:
                hybrid_tag = models.ScriptTag.objects.get(name="Hybrid Script")
                self.script_version.tags.add(hybrid_tag)
            except models.ScriptTag.DoesNotExist:
                pass
        elif homebrewiness == models.Homebrewiness.HOMEBREW:
            try:
                homebrew_tag = models.ScriptTag.objects.get(name="Homebrew Script")
                self.script_version.tags.add(homebrew_tag)
            except models.ScriptTag.DoesNotExist:
                pass

        return HttpResponseRedirect(self.get_success_url())


class ScriptDeleteView(LoginRequiredMixin, generic.edit.BaseDeleteView):
    """
    Deletes a script version.
    """

    model = models.Script

    def form_valid(self, form):
        self.object: models.Script = self.get_object()
        script: models.Script = self.object
        try:
            script_version: models.ScriptVersion = script.versions.all().get(version=self.kwargs.get("version"))
        except models.ScriptVersion.DoesNotExist:
            raise Http404("Cannot delete a script version that does not exist.")

        if script.owner != self.request.user:
            return HttpResponseForbidden()

        try:
            script_remains = script.delete_version(script_version.pk)
        except models.ScriptVersion.DoesNotExist:
            raise Http404("Cannot delete a script version that does not exist.")

        if script_remains:
            self.success_url = self.determine_success_url(script)
        else:
            self.success_url = "/"

        return HttpResponseRedirect(self.get_success_url())

    def determine_success_url(self, script):
        return f"/script/{script.pk}"


class StatisticsView(ActiveFilterStyleMixin, generic.ListView, FilterView):
    model = models.ScriptVersion
    template_name = "statistics.html"
    filterset_class = filters.StatisticsFilter

    # ScriptVersion.created was auto_now until migration 0024, so earlier values
    # indicate the last save rather than when a version was first uploaded.
    SCRIPT_COUNT_HISTORY_START = date(2023, 4, 21)

    def get_script_count_history(self) -> tuple[list[str], list[int]]:
        return cache.get_script_count_history(timezone.localdate(), self.compute_script_count_history)

    def compute_script_count_history(self, today: date) -> tuple[list[str], list[int]]:
        eligible_script_ids = models.ScriptVersion.plain_objects.filter(
            latest=True,
            homebrewiness=models.Homebrewiness.CLOCKTOWER,
        ).values("script_id")
        script_creation_dates = (
            models.Script.objects.filter(pk__in=Subquery(eligible_script_ids))
            .annotate(first_version=Min("versions__created"))
            .values_list("first_version", flat=True)
        )
        initial_count = 0
        additions_by_date = Counter()
        for first_version in script_creation_dates:
            if first_version is None:
                initial_count += 1
                continue
            creation_date = timezone.localtime(first_version).date()
            if creation_date < self.SCRIPT_COUNT_HISTORY_START:
                initial_count += 1
            elif creation_date <= today:
                additions_by_date[creation_date] += 1

        return build_script_count_history(
            self.SCRIPT_COUNT_HISTORY_START,
            today,
            initial_count,
            additions_by_date,
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        self.object_list = super().get_queryset()
        context = super().get_context_data(**kwargs)
        context["script_count_history_dates"], context["script_count_history_values"] = self.get_script_count_history()
        stats_character = None
        characters_to_display = 25

        # plain_objects, not objects: statistics only ever count, so the default manager's
        # vote/favourite annotations are joins and a GROUP BY for data that is never read.
        if "all" in self.request.GET:
            queryset = models.ScriptVersion.plain_objects.all()
        else:
            queryset = models.ScriptVersion.plain_objects.filter(latest=True)
        queryset = queryset.filter(homebrewiness=models.Homebrewiness.CLOCKTOWER)

        if self.request.user.is_authenticated:
            context["filter"] = self.get_filterset(self.get_filterset_class())
            if "is_owner" in self.request.GET:
                queryset = queryset.filter(script__owner=self.request.user)

        if "character" in self.kwargs:
            try:
                stats_character = models.ClocktowerCharacter.objects.get(character_id=self.kwargs.get("character"))
                queryset = queryset.filter(characters__character_id=stats_character.character_id)
            except models.ClocktowerCharacter.DoesNotExist:
                raise Http404()
        elif "tags" in self.kwargs:
            tags = models.ScriptTag.objects.get(pk=self.kwargs.get("tags"))
            if tags:
                queryset = models.ScriptVersion.plain_objects.filter(tags__in=[tags])

        if "tags" in self.request.GET:
            try:
                tags = models.ScriptTag.objects.get(pk=self.request.GET.get("tags"))
                if tags:
                    queryset = queryset.filter(tags__in=[tags])
            except ValueError:
                pass

        if "num" in self.request.GET:
            try:
                if int(self.request.GET.get("num")):
                    characters_to_display = int(self.request.GET.get("num"))
                    if characters_to_display < 1:
                        characters_to_display = 25
            except ValueError:
                pass

        if "edition" in self.request.GET:
            try:
                edition = models.Edition(int(self.request.GET.get("edition")))
                queryset = queryset.filter(edition__lte=edition)
            except ValueError:
                pass

        total = queryset.count()
        context["total"] = total
        if total == 0:
            return context

        character_count = {}
        num_count = {}
        for type in models.CharacterType:
            character_count[type.value] = Counter()
            num_count[type.value] = Counter()

        # Seed every character's count to 0 so that characters which never appear in the
        # filtered scripts still show up (e.g. in the "least common" lists).
        character_lookup = {}
        for character in cache.get_clocktower_characters().values():
            # If we're on a Character Statistics page, don't include this character in the count.
            if character == stats_character:
                continue
            character_count[character.character_type][character] = 0
            character_lookup[character.character_id] = character

        character_counts = (
            models.ScriptVersionCharacter.objects.filter(script_version__in=queryset)
            .values("character_id")
            .annotate(script_count=Count("script_version"))
        )
        for row in character_counts:
            character = character_lookup.get(row["character_id"])
            if character is not None:
                character_count[character.character_type][character] = row["script_count"]

        for type in models.CharacterType:
            context[type.value] = character_count[type.value].most_common(characters_to_display)
            context[type.value + "least"] = character_count[type.value].most_common()[
                : ((characters_to_display + 1) * -1) : -1
            ]

        character_count_fields = {
            "num_townsfolk": models.CharacterType.TOWNSFOLK.value,
            "num_outsiders": models.CharacterType.OUTSIDER.value,
            "num_minions": models.CharacterType.MINION.value,
            "num_demons": models.CharacterType.DEMON.value,
            "num_travellers": models.CharacterType.TRAVELLER.value,
            "num_fabled": models.CharacterType.FABLED.value,
            "num_loric": models.CharacterType.LORIC.value,
        }

        for field, label in character_count_fields.items():
            result = (
                queryset.values(field)
                .annotate(script_count=Count(field), character_count=F(field))
                .order_by("character_count")
            )
            for row in result:
                num_count[label][str(row["character_count"])] = row["script_count"]

        for type in models.CharacterType:
            num_count[type.value] = dict(num_count[type.value])
        context["num_count"] = num_count
        context["stats_character"] = stats_character

        return context


class UserDeleteView(LoginRequiredMixin, generic.TemplateView):
    """
    Deletes the currently signed-in user.
    """

    template_name = "account/delete.html"

    def post(self, request):
        user = request.user
        logout(request)
        user.delete()
        return HttpResponseRedirect("/")


def redirect_to_next(request) -> HttpResponseRedirect:
    """
    Redirect to the "next" value submitted with a form, but only if it stays on this site.
    """
    return redirect(get_safe_redirect_url(request.POST.get("next"), request.get_host(), request.is_secure()))


def get_script(request, pk: int) -> models.Script:
    try:
        script = models.Script.objects.get(pk=pk)
    except models.Script.DoesNotExist:
        raise Http404("Script not found.")
    return script


@transaction.atomic
def update_user_related_script(model, user: User, script: models.Script) -> None:
    if user.is_authenticated:
        # Lock the script row so concurrent toggles (a double-click, two tabs) run one after the other.
        # Without it both can see the same state and then create a duplicate or delete the row twice.
        models.Script.objects.select_for_update(no_key=True).only("pk").get(pk=script.pk)
        if model.objects.filter(user=user, parent=script).exists():
            object = model.objects.get(user=user, parent=script)
            object.delete()
        else:
            model.objects.create(user=user, parent=script)


def vote_for_script(request, pk: int) -> None:
    if request.method != "POST":
        raise Http404()
    script = get_script(request, pk)
    update_user_related_script(models.Vote, request.user, script)
    return redirect_to_next(request)


# Seperate call to calculate similar scripts so we can lazy load it
def get_similar_scripts(request, pk: int, version: str) -> JsonResponse:
    if request.method != "GET":
        raise Http404()

    current_script = models.ScriptVersion.plain_objects.filter(script=pk, version=version).first()
    if current_script is None:
        raise Http404()

    similar = {category: [] for category in models.SIMILARITY_CATEGORIES}
    mask = current_script.character_mask
    if not mask or "1" not in mask:
        return JsonResponse(similar)

    for category, script_pk, name, value in current_script.similar_scripts():
        similar[category].append({"value": int(value), "name": name, "scriptPK": script_pk})

    return JsonResponse(similar)


@require_GET
def script_popularity(request, pk: int) -> JsonResponse:
    # A plain read: no row lock, so chart views never block votes or favourites. Changes
    # committing between the two reads can shift the older points by that many until the
    # next view; today's point always matches the counts as read.
    script = get_object_or_404(
        models.Script.objects.only("pk", "num_votes", "num_favourites", "popularity_tracking_started_at"),
        pk=pk,
    )
    today = timezone.localdate()
    tracking_start = timezone.localtime(script.popularity_tracking_started_at).date()
    start_date = max(today - timedelta(days=89), tracking_start)
    current_timezone = timezone.get_current_timezone()
    start_datetime = datetime.combine(start_date, time.min, tzinfo=current_timezone)
    end_datetime = datetime.combine(today + timedelta(days=1), time.min, tzinfo=current_timezone)

    event_counts = (
        models.ScriptEngagementEvent.objects.filter(
            script_id=script.pk,
            created_at__gte=start_datetime,
            created_at__lt=end_datetime,
        )
        .annotate(day=TruncDate("created_at", tzinfo=current_timezone))
        .values("day")
        .annotate(
            votes_added=Count("pk", filter=Q(event_type=models.ScriptEngagementEvent.EventType.VOTE_ADDED)),
            votes_removed=Count("pk", filter=Q(event_type=models.ScriptEngagementEvent.EventType.VOTE_REMOVED)),
            favourites_added=Count("pk", filter=Q(event_type=models.ScriptEngagementEvent.EventType.FAVOURITE_ADDED)),
            favourites_removed=Count(
                "pk", filter=Q(event_type=models.ScriptEngagementEvent.EventType.FAVOURITE_REMOVED)
            ),
        )
        .order_by("day")
    )
    changes_by_date = {
        event_count["day"]: (
            event_count["votes_added"],
            event_count["votes_removed"],
            event_count["favourites_added"],
            event_count["favourites_removed"],
        )
        for event_count in event_counts
    }

    return JsonResponse(
        popularity.build_popularity_history(
            start_date,
            today,
            script.num_votes,
            script.num_favourites,
            changes_by_date,
        )
    )


def favourite_script(request, pk: int) -> None:
    if request.method != "POST":
        raise Http404()
    script = get_script(request, pk)
    update_user_related_script(models.Favourite, request.user, script)
    return redirect_to_next(request)


def translate_character(character_id: str, language: str) -> dict:
    try:
        character = models.ClocktowerCharacter.objects.get(character_id=character_id)
    except models.ClocktowerCharacter.DoesNotExist:
        return {}

    original_character = character.full_character_json()
    try:
        translation = models.Translation.objects.get(character_id=character_id, language=language)
        translated_character = translation.full_character_json()
    except models.Translation.DoesNotExist:
        return original_character

    return_object = {**original_character, **translated_character}
    return return_object


def translate_json_content(json_content: list, language: str):
    translated_content = []
    for character_id in json_content:
        if character_id.get("id") == "_meta":
            translated_content.append(character_id)
            continue
        translated_content.append(translate_character(character_id.get("id"), language))
    return translated_content


def translate_content(content, request, language):
    if language or request.GET.get("language_select"):
        language = language if language else request.GET.get("language_select")
        return translate_json_content(content, language)
    return content


def json_file_response(name, script_version, content):
    json = js.JSONEncoder(ensure_ascii=False).encode(content)
    # Not opened via `with`: FileResponse streams from this file lazily and closes
    # it itself once the response finishes, so closing it here would break that.
    temp_file = TemporaryFile()  # noqa: SIM115
    temp_file.write(json.encode("utf-8"))
    temp_file.flush()
    temp_file.seek(0)
    if script_version:
        version = str(script_version.version).replace(".", "_")
        response = FileResponse(temp_file, as_attachment=True, filename=(name + "_" + version + ".json"))
    else:
        response = FileResponse(temp_file, as_attachment=True, filename=(name + ".json"))
    return response


def download_json(request, pk: int, version: str, language: str | None = None) -> FileResponse:
    script = models.Script.objects.get(pk=pk)
    script_version = script.versions.get(version=version)
    content = translate_content(script_version.content, request, language)
    script.num_downloads = F("num_downloads") + 1
    script.save()

    return json_file_response(script.name, script_version, content)


@permission_required("scripts.download_unsupported_json")
def download_unsupported_json(request, pk: int, version: str) -> FileResponse:
    script = models.Script.objects.get(pk=pk)
    script_version = script.versions.get(version=version)
    content = []
    for character_json in script_version.content:
        if character_json.get("id") == "__meta":
            content.append(character_json)
            continue

        try:
            character = models.ClocktowerCharacter.objects.get(character_id=character_json.get("id"))
            if character.edition == models.Edition.ALL:
                content.append(character.full_character_json())
            else:
                content.append(character_json)
        except models.ClocktowerCharacter.DoesNotExist:
            content.append(character_json)

    return json_file_response(script.name, content)


def download_pdf(request, pk: int, version: str) -> FileResponse:
    script = models.Script.objects.get(pk=pk)
    script_version = script.versions.get(version=version)
    # Sanitize script name for safe filename
    safe_name = get_valid_filename(script.name)
    filename = f"{safe_name}_v{version}.pdf"
    if os.environ.get("DJANGO_HOST", None):
        return FileResponse(script_version.pdf, as_attachment=True, filename=filename)
    else:
        return FileResponse(open(script_version.pdf.name, "rb"), as_attachment=True, filename=filename)


class CollectionScriptListView(SingleTableView):
    model = models.ScriptVersion
    template_name = "collection.html"
    table_pagination = {"per_page": 20}
    ordering = ["pk"]

    def get_collection(self):
        if not hasattr(self, "_collection"):
            queryset = models.Collection.objects.all()
            if self.request.user.is_authenticated:
                queryset = queryset.filter(Q(is_public=True) | Q(owner=self.request.user))
            else:
                queryset = queryset.filter(is_public=True)
            self._collection = get_object_or_404(queryset, pk=self.kwargs["pk"])
        return self._collection

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["collection"] = self.get_collection()
        return context

    def get_table_class(self):
        collection = self.get_collection()
        if self.request.user == collection.owner:
            return tables.CollectionClocktowerTable
        elif self.request.user.is_authenticated:
            return tables.UserClocktowerTable
        return tables.ClocktowerTable

    def get_queryset(self):
        collection = self.get_collection()
        return collection.scripts.select_related("script").prefetch_related("tags").order_by("pk")


class CollectionListView(ActiveFilterStyleMixin, SingleTableMixin, FilterView):
    model = models.Collection
    template_name = "collection_list.html"
    table_pagination = {"per_page": 20}
    ordering = ["pk"]
    table_class = tables.CollectionTable
    filterset_class = filters.CollectionFilter

    def get_table(self, **kwargs):
        table = super().get_table(**kwargs)
        if not (self.request.user.is_authenticated and self.request.GET.get("is_owner") == "on"):
            table.columns.hide("is_public")
        return table

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.request.user.is_authenticated:
            return queryset.filter(Q(is_public=True) | Q(owner=self.request.user))
        return queryset.filter(is_public=True)


class CollectionCreateView(LoginRequiredMixin, generic.edit.CreateView):
    template_name = "upload.html"
    form_class = forms.CollectionForm
    model = models.Collection

    def form_valid(self, form):
        form.instance.owner = self.request.user
        return super().form_valid(form)

    def get_success_url(self) -> str:
        return "/collection/" + str(self.object.id)


class CollectionEditView(LoginRequiredMixin, generic.edit.UpdateView):
    template_name = "upload.html"
    form_class = forms.CollectionForm
    model = models.Collection

    def get_object(self, queryset=None):
        """
        A user should only be able to edit the collections they own. get_object() is used by
        both GET and POST.
        """
        try:
            collection = super().get_object(queryset)
        except Http404:
            raise Http404("This collection doesn't exist.")
        if collection.owner != self.request.user:
            raise PermissionDenied("You can only edit collections you own.")
        return collection

    def get_success_url(self) -> str:
        return "/collection/" + str(self.object.id)


class CollectionDeleteView(LoginRequiredMixin, generic.edit.BaseDeleteView):
    """
    Deletes a collection.
    """

    model = models.Collection

    def get_object(self, queryset=None):
        return get_object_or_404(models.Collection.objects.filter(owner=self.request.user), pk=self.kwargs["pk"])

    def get_success_url(self) -> str:
        return "/"

    def form_valid(self, form):
        self.object = self.get_object()
        success_url = self.get_success_url()
        self.object.delete()
        return HttpResponseRedirect(success_url)


class AddScriptToCollectionView(LoginRequiredMixin, generic.View):
    """
    Adds a script to a collection.
    """

    def post(self, request, *args, **kwargs):
        try:
            collection = models.Collection.objects.get(pk=request.POST.get("collection"))
        except (models.Collection.DoesNotExist, ValueError):
            raise Http404("This collection doesn't exist.")

        if collection.owner != request.user:
            raise PermissionDenied("You can only add scripts to collections you own.")

        try:
            script = models.ScriptVersion.objects.get(pk=request.POST.get("script_version"))
        except (models.ScriptVersion.DoesNotExist, ValueError):
            raise Http404("This script doesn't exist.")

        collection.scripts.add(script)
        return HttpResponseRedirect("/script/" + str(script.script.pk) + "/" + str(script.version))


class RemoveScriptFromCollectionView(LoginRequiredMixin, generic.View):
    """
    Removes a script from a collection.
    """

    def post(self, request, *args, **kwargs):
        try:
            collection = models.Collection.objects.get(pk=kwargs["collection"])
        except models.Collection.DoesNotExist:
            raise Http404("Unknown collection.")

        if collection.owner != self.request.user:
            raise Http404("Cannot edit a collection you don't own.")

        try:
            script = models.ScriptVersion.objects.get(pk=kwargs["script"])
        except models.ScriptVersion.DoesNotExist:
            raise Http404("Unknown script.")

        collection.scripts.remove(script)
        return HttpResponseRedirect(f"/collection/{collection.pk}")


class CommentCreateView(LoginRequiredMixin, generic.View):
    """
    Creates comments on scripts.
    """

    def post(self, request, *args, **kwargs):
        parent = None
        try:
            script = models.Script.objects.get(pk=request.POST["script"])
        except models.Script.DoesNotExist:
            return HttpResponseRedirect("/")

        redirect_url = f"/script/{script.pk}"

        if request.POST.get("parent"):
            try:
                parent = models.Comment.objects.get(pk=request.POST["parent"])
            except models.Comment.DoesNotExist:
                return HttpResponseRedirect(redirect_url)

        if request.POST["comment"]:
            if parent:
                models.Comment.objects.create(
                    user=request.user,
                    comment=request.POST["comment"],
                    script=script,
                    parent=parent,
                )
            else:
                models.Comment.objects.create(user=request.user, comment=request.POST["comment"], script=script)
        messages.success(request, "comments-tab")
        return HttpResponseRedirect(redirect_url)


class CommentEditView(LoginRequiredMixin, generic.View):
    """
    Edits a comment.
    """

    def post(self, request, *args, **kwargs):
        if request.POST["comment"]:
            comment = models.Comment.objects.get(pk=kwargs["pk"])

            if comment.user != request.user:
                raise Http404("Cannot edit a comment you did not create.")

            comment.comment = request.POST["comment"]
            comment.save()

        messages.success(request, "comments-tab")

        success_url = f"/script/{comment.script.pk}"
        return HttpResponseRedirect(success_url)


class CommentDeleteView(LoginRequiredMixin, generic.View):
    """
    Removes a script from a collection.
    """

    def post(self, request, *args, **kwargs):
        comment = models.Comment.objects.get(pk=kwargs["pk"])

        if comment.user != request.user:
            raise Http404("Cannot delete a comment you did not make.")

        if comment.parent:
            # If this comment has a parent then update all our child comments to point
            # to that same parent.
            for child in comment.children.all():
                child.parent = comment.parent
                child.save()

        success_url = f"/script/{comment.script.pk}"
        comment.delete()
        messages.success(request, "comments-tab")
        return HttpResponseRedirect(success_url)


def get_advanced_search_form(**kwargs):
    count_choices = [(i, i) for i in range(constants.MAX_CHARACTER_COUNT + 1)]
    return forms.AdvancedSearchForm(
        townsfolk_choices=count_choices,
        outsider_choices=count_choices,
        minion_choices=count_choices,
        demon_choices=count_choices,
        fabled_choices=count_choices,
        loric_choices=count_choices,
        traveller_choices=count_choices,
        **kwargs,
    )


class AdvancedSearchResultsView(ScriptOrderToggleMixin, SingleTableView):
    """
    Displays the results of an Advanced Search. All of the search criteria are held in the query string (alongside the
    table's own "sort" and "page" parameters) and the search is re-run on every request. This keeps pagination and
    sorting working without any server side state, so it is safe with multiple workers and results never expire.
    """

    model = models.ScriptVersion
    template_name = "scriptlist.html"
    table_pagination = {"per_page": 20}
    ordering = ["-pk"]
    script_view = None
    search_errors: list[str] = []

    def get_search_data(self):
        """
        Returns the search criteria from the query string, or None if the request has no search criteria at all.
        """
        form_fields = forms.AdvancedSearchForm.base_fields
        if not any(name in self.request.GET for name in form_fields):
            return None
        data = self.request.GET.copy()
        for name, field in form_fields.items():
            if field.required and field.initial is not None:
                data.setdefault(name, str(field.initial))
        return data

    def get_queryset(self):
        self.search_errors = []
        data = self.get_search_data()
        if data is None:
            self.search_errors = ["No search criteria were provided."]
            return models.ScriptVersion.objects.none()

        form = get_advanced_search_form(data=data)
        if not form.is_valid():
            for field, errors in form.errors.items():
                label = getattr(form.fields.get(field), "label", None) or field.replace("_", " ").capitalize()
                self.search_errors.extend(f"{label}: {error}" for error in errors)
            return models.ScriptVersion.objects.none()

        queryset = filters.advanced_search_queryset(form.cleaned_data).prefetch_related("tags")
        return self.order_script_queryset(queryset)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["search_errors"] = self.search_errors
        return context

    def get_table_class(self):
        if self.request.user.is_authenticated:
            return tables.UserClocktowerTable
        return tables.ClocktowerTable


class AdvancedSearchView(generic.FormView):
    """
    Displays the Advanced Search form. A valid submission is redirected to AdvancedSearchResultsView with the search
    criteria in the query string, so the results can be paged, sorted and refreshed without any server side state.
    """

    template_name = "advanced_search.html"
    form_class = forms.AdvancedSearchForm
    script_view = None

    def get_form(self):
        return get_advanced_search_form(**self.get_form_kwargs())

    def form_valid(self, form):
        params = {}
        for name in form.fields:
            if name in form.data:
                values = [value for value in form.data.getlist(name) if value.strip()]
                if values:
                    params[name] = values
        return redirect(f"{reverse('advanced_search_results')}?{urlencode(params, doseq=True)}")


class HealthCheckView(generic.View):
    def get(self, request, *args, **kwargs):
        return HttpResponse()


class UpdateDatabaseView(LoginRequiredMixin, generic.FormView):
    """
    Updates scripts in the database.
    """

    template_name = "update_database.html"
    form_class = forms.UpdateDatabaseForm
    success_url = "/update"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_staff:
            return self.handle_no_permission()
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        if not self.request.user.is_staff:
            return redirect("")

        start = form.cleaned_data.get("start", 0)
        end = form.cleaned_data.get("end", 0)

        for i in range(start, end + 1):
            try:
                script = models.ScriptVersion.objects.get(pk=i)
                script.content = script_json.strip_special_characters_from_json(script.content)
                script.save()
            except models.ScriptVersion.DoesNotExist:
                # It's quite possible some script numbers don't exist, so just continue
                continue

        return HttpResponseRedirect(self.get_success_url())


def get_character_type_from_team(team):
    match team:
        case "townsfolk":
            return models.CharacterType.TOWNSFOLK
        case "outsider":
            return models.CharacterType.OUTSIDER
        case "minion":
            return models.CharacterType.MINION
        case "demon":
            return models.CharacterType.DEMON
        case "traveler" | "traveller":
            return models.CharacterType.TRAVELLER
        case "fabled":
            return models.CharacterType.FABLED
        case "loric":
            return models.CharacterType.LORIC
        case _:
            return models.CharacterType.UNKNOWN


def character_missing_from_database(character_id, roles):
    for role in roles:
        if character_id == role.get("id", "UNKNOWN CHARACTER"):
            return True
    return False


def create_characters_and_determine_homebrew_status(
    script_content: dict,
    script: models.Script,
    *,
    clocktower_character_types: dict[str, str] | None = None,
    homebrew_character_updates: dict[str, models.HomebrewCharacter] | None = None,
):
    homebrewiness = models.Homebrewiness.CLOCKTOWER
    non_clocktower_characters = 0
    entries_to_ignore = 0
    roles = cache.get_official_roles()

    for item in script_content:
        character_id = item.get("id", "")
        if character_id == "_meta":
            entries_to_ignore += 1
            continue

        if clocktower_character_types is None:
            try:
                character_type = (
                    models.ClocktowerCharacter.objects.only("character_type")
                    .get(character_id=character_id)
                    .character_type
                )
            except models.ClocktowerCharacter.DoesNotExist:
                character_type = None
        else:
            character_type = clocktower_character_types.get(character_id)

        if character_type is not None:
            # Ignore official Loric and Fabled characters, as they shouldn't count against
            # homebrew/hybrid status (homebrew Loric/Fabled characters still count).
            if character_type in (
                models.CharacterType.LORIC,
                models.CharacterType.FABLED,
            ):
                entries_to_ignore += 1
            continue

        if roles is not None and character_missing_from_database(character_id, roles):
            # It's possible we don't know about this character because it has just been released
            # and it's not been added to the database. In this case check the official role data
            # and if it is present, don't mark this as a homebrew character.
            continue
        if roles is None and len(item.keys()) == 1:
            # If the character element has more than 1 key then it is almost certainly an attempt at a
            # homebrew/hybrid character, otherwise it's probably official when the role list is unavailable.
            continue

        non_clocktower_characters += 1

        image_url = item.get("image")
        if isinstance(image_url, list):
            image_url = ",".join(image_url)
        defaults = {
            "character_name": (item.get("name") or character_id)[:30],
            "image_url": image_url,
            "character_type": get_character_type_from_team(item.get("team")).value,
            "ability": item.get("ability") or "",
            "first_night_position": item.get("firstNight", None),
            "other_night_position": item.get("otherNight", None),
            "first_night_reminder": item.get("firstNightReminder", None),
            "other_night_reminder": item.get("otherNightReminder", None),
            "global_reminders": ",".join(item.get("remindersGlobal", [])),
            "reminders": ",".join(item.get("reminders", [])),
            "modifies_setup": item.get("setup", False),
        }
        if homebrew_character_updates is not None:
            homebrew_character_updates[character_id] = models.HomebrewCharacter(
                character_id=character_id,
                script=script,
                **defaults,
            )
        else:
            if (
                models.HomebrewCharacter.objects.filter(character_id=character_id, script__isnull=False)
                .exclude(script=script)
                .exists()
            ):
                # Belongs to another script; never reassign or overwrite it.
                continue
            models.HomebrewCharacter.objects.update_or_create(
                character_id=character_id,
                defaults={"script": script, **defaults},
            )

    if non_clocktower_characters == len(script_content) - entries_to_ignore:
        homebrewiness = models.Homebrewiness.HOMEBREW
    elif non_clocktower_characters > 0:
        homebrewiness = models.Homebrewiness.HYBRID

    return homebrewiness
