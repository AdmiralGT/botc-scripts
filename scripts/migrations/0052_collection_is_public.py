from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("scripts", "0051_script_engagement_events"),
    ]

    operations = [
        migrations.AddField(
            model_name="collection",
            name="is_public",
            field=models.BooleanField(default=True),
        ),
    ]
