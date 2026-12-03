"""Allow more than one named validation configuration per asset type."""

from __future__ import annotations

from django.db import migrations, models


def fill_configuration_names(apps, schema_editor) -> None:
    del schema_editor
    configuration_model = apps.get_model("validation_rules", "UserValidationConfiguration")
    for configuration in configuration_model.objects.all():
        if configuration.name:
            continue
        configuration.name = f"{configuration.asset_type} rules"
        configuration.save(update_fields=["name"])


class Migration(migrations.Migration):
    dependencies = [
        ("validation_rules", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="uservalidationconfiguration",
            name="name",
            field=models.CharField(default="", max_length=80),
            preserve_default=False,
        ),
        migrations.RunPython(fill_configuration_names, migrations.RunPython.noop),
        migrations.RemoveConstraint(
            model_name="uservalidationconfiguration",
            name="unique_user_validation_asset_type",
        ),
        migrations.AddConstraint(
            model_name="uservalidationconfiguration",
            constraint=models.UniqueConstraint(
                fields=("user", "asset_type", "name"),
                name="unique_user_validation_asset_name",
            ),
        ),
        migrations.AlterModelOptions(
            name="uservalidationconfiguration",
            options={
                "db_table": "mda_user_validation_configurations",
                "ordering": ["asset_type", "created_at", "id"],
            },
        ),
    ]
