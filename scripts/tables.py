import django_tables2 as tables

from scripts.models import Collection, ScriptVersion

table_class = {
    "td": {"class": "pl-2 pr-2 p-0 align-middle text-center"},
    "th": {"class": "align-middle text-center"},
}

# Ensure that the buttons only ever take up one line
script_table_actions_class = {
    "td": {"class": "pl-2 pr-2 p-0 align-middle text-center", "style": "width:15%"},
    "th": {"class": "align-middle text-center", "style": "width:15%"},
}


def cell(name, attrs):
    """Add a cell-<name> class, used by the mobile card layout in site.css."""
    return {
        part: {**values, "class": f"{values.get('class', '')} cell-{name}".strip()}
        for part, values in {"td": {}, "th": {}, **attrs}.items()
    }


script_table_class = {
    "td": {"class": "pl-1 p-0 pr-1 align-middle text-center", "style": "width:10%"},
    "th": {"class": "pl-1 p-0 pr-1 align-middle text-center", "style": "width:10%"},
}

excluded_clocktower_version_fields = (
    "id",
    "content",
    "script",
    "latest",
    "created",
    "notes",
    "num_townsfolk",
    "num_outsiders",
    "num_minions",
    "num_demons",
    "num_travellers",
    "num_fabled",
    "num_loric",
    "edition",
    "version",
    "pdf",
    "homebrewiness",
    "character_mask",
)


class ScriptTable(tables.Table):
    name = tables.Column(
        empty_values=(),
        order_by=("script.name", "-version", "pk"),
        linkify=(
            "script",
            {"pk": tables.A("script.pk"), "version": tables.A("version")},
        ),
        attrs=cell("name", {"td": {"class": "pl-2 pr-2 p-0 align-middle"}}),
    )

    author = tables.Column(attrs=cell("author", table_class), order_by=("author", "pk"))

    script_type = tables.Column(attrs=cell("type", table_class), verbose_name="Type", order_by=("script_type", "pk"))

    score = tables.TemplateColumn(
        template_name="script_table/likes.html",
        verbose_name="Likes",
        order_by=("-score", "-pk"),
        attrs=cell(
            "likes",
            {
                "td": {"class": "pl-2 pr-2 p-0 align-middle text-center"},
                "th": {"class": "align-middle text-center"},
            },
        ),
    )

    num_favs = tables.TemplateColumn(
        template_name="script_table/favourites.html",
        verbose_name="Favs",
        order_by=("-num_favs", "-pk"),
        attrs=cell(
            "favs",
            {
                "td": {"class": "pl-2 pr-2 p-0 align-middle text-center"},
                "th": {"class": "align-middle text-center"},
            },
        ),
    )

    actions = tables.TemplateColumn(
        template_name="script_table/actions/default.html",
        orderable=False,
        verbose_name="",
        attrs=cell("actions", script_table_actions_class),
    )

    expand = tables.TemplateColumn(
        template_name="script_table/expand.html",
        orderable=False,
        verbose_name="",
        attrs=cell("expand", {"td": {"class": "d-md-none"}, "th": {"class": "d-md-none"}}),
    )

    def render_name(self, value, record):
        return f"{record.script.name} ({record.version})"


class ClocktowerTable(ScriptTable):
    tags = tables.TemplateColumn(
        orderable=False,
        template_name="tags.html",
        attrs=cell(
            "tags",
            {
                "td": {"class": "pl-2 pr-2 p-0 align-middle text-center"},
                "th": {"class": "pl-2 pr-2 p-0 align-middle text-center"},
            },
        ),
    )

    class Meta:
        model = ScriptVersion
        attrs = {"class": "table script-table"}
        exclude = excluded_clocktower_version_fields
        template_name = "script_table/table.html"
        sequence = (
            "name",
            "author",
            "script_type",
            "score",
            "num_favs",
            "tags",
            "actions",
            "expand",
        )
        orderable = True


class UserClocktowerTable(ClocktowerTable):
    actions = tables.TemplateColumn(
        template_name="script_table/actions/authenticated.html",
        orderable=False,
        verbose_name="",
        attrs=cell("actions", script_table_actions_class),
    )

    class Meta:
        model = ScriptVersion
        attrs = {"class": "table script-table"}
        exclude = excluded_clocktower_version_fields
        template_name = "script_table/table.html"
        sequence = (
            "name",
            "author",
            "script_type",
            "score",
            "num_favs",
            "tags",
            "actions",
            "expand",
        )
        orderable = True


class PopularityClocktowerTable(ClocktowerTable):
    score = tables.TemplateColumn(
        template_name="script_table/popularity_votes.html",
        accessor="score",
        verbose_name="Likes change",
        order_by=("-score", "-pk"),
        attrs=cell("likes", table_class),
    )

    num_favs = tables.TemplateColumn(
        template_name="script_table/popularity_favourites.html",
        accessor="num_favs",
        verbose_name="Favourites change",
        order_by=("-num_favs", "-pk"),
        attrs=cell("favs", table_class),
    )

    class Meta(ClocktowerTable.Meta):
        order_by = "score"


class UserPopularityClocktowerTable(PopularityClocktowerTable):
    actions = tables.TemplateColumn(
        template_name="script_table/actions/authenticated.html",
        orderable=False,
        verbose_name="",
        attrs=cell("actions", script_table_actions_class),
    )

    class Meta(PopularityClocktowerTable.Meta):
        pass


class CollectionClocktowerTable(UserClocktowerTable):
    actions = tables.TemplateColumn(
        template_name="script_table/actions/collection.html",
        orderable=False,
        verbose_name="",
        attrs=cell("actions", script_table_actions_class),
    )

    class Meta:
        model = ScriptVersion
        attrs = {"class": "table script-table"}
        exclude = excluded_clocktower_version_fields
        template_name = "script_table/table.html"
        sequence = (
            "name",
            "author",
            "script_type",
            "score",
            "num_favs",
            "tags",
            "actions",
            "expand",
        )
        orderable = True


class CollectionTable(tables.Table):
    is_public = tables.TemplateColumn(
        template_name="collection_public.html",
        verbose_name="Public",
        orderable=False,
        attrs=table_class,
    )
    name = tables.Column(
        empty_values=(),
        linkify=(
            "collection",
            {"pk": tables.A("pk")},
        ),
        attrs={"td": {"class": "pl-1 p-0 pr-2 align-middle"}},
    )
    description = tables.Column(attrs=table_class)
    scripts_in_collection = tables.Column(
        attrs=script_table_class,
        verbose_name="Scripts",
        order_by="-scripts_in_collection",
    )

    class Meta:
        model = Collection
        exclude = ("id", "owner", "scripts", "notes")
        sequence = (
            "name",
            "description",
            "scripts_in_collection",
        )
        orderable = True
