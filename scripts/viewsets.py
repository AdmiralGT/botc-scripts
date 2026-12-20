from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import F, Q
from django.http import Http404
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import filters, status, viewsets
from rest_framework.authentication import BasicAuthentication
from rest_framework.decorators import action, authentication_classes
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from scripts import cache, models, script_json, serializers, services, validators
from scripts import filters as filtersets


class ScriptApiPermissions(BasePermission):
    """
    Custom permission to only allow authenticated users to create, update, or delete scripts.
    All users can read scripts.
    """

    def has_permission(self, request, view):
        return bool(request.user and request.user.has_perm("scripts.api_write_permission"))


class CollectionPagination(PageNumberPagination):
    page_size = 25


class ScriptPagination(PageNumberPagination):
    page_size = 50


class CollectionViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = models.Collection.objects.all()
    serializer_class = serializers.CollectionSerializer
    pagination_class = CollectionPagination
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ["pk"]
    ordering = ["-pk"]

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.request.user.is_authenticated:
            return queryset.filter(Q(is_public=True) | Q(owner=self.request.user))
        return queryset.filter(is_public=True)


class ScriptViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = models.Script.objects.all()
    serializer_class = serializers.ScriptSerializer
    pagination_class = ScriptPagination
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ["pk"]
    ordering = ["-pk"]


class VersionViewSet(viewsets.ModelViewSet):
    queryset = models.ScriptVersion.objects.all()
    serializer_class = serializers.VersionSerializer
    filter_backends = [filters.OrderingFilter, DjangoFilterBackend]
    filterset_class = filtersets.ScriptVersionFilter
    ordering_fields = ["pk", "score"]
    ordering = ["-pk"]
    pagination_class = ScriptPagination

    def get_queryset(self):
        return models.ScriptVersion.plain_objects.annotate(score=F("script__num_votes"))

    def filter_queryset(self, queryset):
        # Retrieving a single script by pk should never be filtered, e.g. by "latest".
        if self.action == "retrieve":
            return queryset
        latest = self.request.query_params.get("latest")
        if latest:
            queryset = queryset.filter(latest=True)
        return super().filter_queryset(queryset)

    @action(methods=["get"], detail=True)
    def json(self, _, pk=None):
        return Response(models.ScriptVersion.objects.get(pk=pk).content)

    def get_permissions(self):
        if self.action in ["create", "update", "partial_update", "destroy"]:
            permission_classes = [IsAuthenticated, ScriptApiPermissions]
        else:
            permission_classes = []
        return [permission() for permission in permission_classes]

    @authentication_classes([BasicAuthentication])
    def create(self, request, *args, **kwargs):
        # Fetch the official role data before taking any row locks: it can mean an external HTTP request.
        official_roles = cache.get_official_roles()
        with transaction.atomic():
            return self._create(request, official_roles, *args, **kwargs)

    def _create(self, request, official_roles, *args, **kwargs):
        if settings.UPLOAD_DISABLED and not (request.user.is_authenticated and request.user.is_staff):
            return Response({"error": "Uploads are currently disabled."}, status=status.HTTP_403_FORBIDDEN)
        kwargs.setdefault("context", self.get_serializer_context())
        serializer = serializers.ScriptUploadSerializer(*args, data=request.data, **kwargs)
        if not serializer.is_valid(raise_exception=True):
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        is_latest = True

        json = script_json.get_json_content(serializer.validated_data)
        existing_script = models.Script.objects.filter(name=serializer.validated_data.get("name")).first()
        try:
            validators.validate_homebrew_character(json, existing_script)
        except DjangoValidationError as e:
            return Response({"error": e.messages[0]}, status=status.HTTP_400_BAD_REQUEST)

        # Either get the current script, or create a new one based on the name.
        script, created = models.Script.objects.get_or_create(name=serializer.validated_data.get("name"))
        script = models.Script.objects.select_for_update().get(pk=script.pk)

        user = request.user if request.user.is_authenticated else None
        if created:
            script.owner = user
            script.save()
        else:
            if script.owner and script.owner != user:
                return Response(
                    {"error": "You do not have permission to update this script."}, status=status.HTTP_403_FORBIDDEN
                )

        serializer.is_createable(raise_exception=True)

        superseded_version = None
        if not created:
            is_latest, superseded_version = services.supersede_latest_version(
                script, serializer.validated_data.get("version")
            )

        self.script_version = services.create_script_version(
            script=script,
            content=json,
            version=serializer.validated_data.get("version"),
            script_type=serializer.validated_data.get("script_type"),
            author=serializer.validated_data.get("author") or None,
            pdf=serializer.validated_data.get("pdf") or None,
            notes=serializer.validated_data.get("notes"),
            is_latest=is_latest,
            # Copy all the tags from the version being superseded.
            inherited_tags=superseded_version.tags.all() if superseded_version else (),
            official_roles=official_roles,
        )

        return Response(status=status.HTTP_201_CREATED, data={"pk": self.script_version.pk})

    @authentication_classes([BasicAuthentication])
    @transaction.atomic
    def update(self, request, *args, **kwargs):
        pk = kwargs.pop("pk")
        try:
            script_id = models.ScriptVersion.plain_objects.values_list("script_id", flat=True).get(pk=pk)
            models.Script.objects.select_for_update().get(pk=script_id)
            instance = models.ScriptVersion.plain_objects.get(pk=pk)
        except (models.Script.DoesNotExist, models.ScriptVersion.DoesNotExist):
            return Response({"error": "Script version not found."}, status=status.HTTP_404_NOT_FOUND)

        serializer = serializers.ScriptUploadSerializer(*args, data=request.data, **kwargs)
        if not serializer.is_valid(create=False, raise_exception=True):
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        if not serializer.is_expected_script(instance, raise_exception=True):
            return Response(
                {"error": "You cannot change the name or version of an existing script."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if instance.script.owner and instance.script.owner != request.user:
            return Response(
                {"error": "You do not have permission to update this script."}, status=status.HTTP_403_FORBIDDEN
            )

        if serializer.validated_data.get("content", None):
            json = script_json.get_json_content(serializer.validated_data)

            if instance.content != json:
                return Response(
                    {"error": "You cannot modify the content of an existing script."}, status=status.HTTP_403_FORBIDDEN
                )

        if serializer.validated_data.get("author", None):
            instance.author = serializer.validated_data.get("author")
            instance.save()
        if serializer.validated_data.get("pdf", None):
            instance.pdf = serializer.validated_data.get("pdf")
            instance.save()
        if serializer.validated_data.get("notes", None):
            instance.notes = serializer.validated_data.get("notes")
            instance.save()

        return Response(status=status.HTTP_200_OK)

    @authentication_classes([BasicAuthentication])
    def destroy(self, request, *args, **kwargs):
        pk = kwargs.get("pk")
        try:
            instance = models.ScriptVersion.objects.get(pk=pk)
        except models.ScriptVersion.DoesNotExist:
            return Response({"error": "Script version not found."}, status=status.HTTP_404_NOT_FOUND)

        if instance.script.owner != self.request.user:
            return Response(
                {"error": "You do not have permission to delete this script."}, status=status.HTTP_403_FORBIDDEN
            )

        try:
            instance.script.delete_version(instance.pk)
        except models.ScriptVersion.DoesNotExist:
            return Response({"error": "Script version not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class TranslateScriptViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = models.ScriptVersion.objects.all()
    serializer_class = serializers.VersionSerializer
    filter_backends = [filters.OrderingFilter, DjangoFilterBackend]
    filterset_class = filtersets.ScriptVersionFilter
    ordering_fields = ["pk", "score"]
    ordering = ["-pk"]

    def get_queryset(self):
        queryset = models.ScriptVersion.plain_objects.annotate(score=F("script__num_votes"))
        latest = self.request.query_params.get("latest")
        if latest:
            queryset = queryset.filter(latest=True)
        return queryset

    def get_object(self, pk: int):
        try:
            return models.ScriptVersion.objects.get(pk=pk)
        except models.ScriptVersion.DoesNotExist:
            raise Http404

    def retrieve(self, request: Request, script_version: int, language: str):
        if language not in models.Translation.objects.values_list("language", flat=True).distinct("language").order_by(
            "language"
        ):
            return Response(
                {"error": "Invalid language specified."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        instance = self.get_object(script_version)
        translated_content = services.translate_json_content(instance.content, language)
        return Response(translated_content)


class TranslationViewSet(viewsets.ModelViewSet):
    queryset = models.Translation.objects.all()
    serializer_class = serializers.TranslationSerializer

    def get_object(self, language: str, character: str):
        return models.Translation.objects.get(language=language, character_id=character)

    def retrieve(self, request: Request, language: str, character_id: str):
        instance = self.get_object(language, character_id)
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def update(self, request: Request, language: str, character_id: str, **kwargs):
        partial = kwargs.pop("partial", False)
        instance = self.get_object(language, character_id)
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def create(self, request: Request, language: str, character_id: str, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(language=language, character_id=character_id)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)
