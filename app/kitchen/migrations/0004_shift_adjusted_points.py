"""Køkkengruppen may set a shift's points (services.set_points), which replaces the bonus. A bonus already
given becomes part of the shift's points, so every shift still gives exactly what it did."""

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def fold(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    for shift in apps.get_model("kitchen", "KitchenShift").objects.filter(bonus_points__gt=0):
        if shift.kind == "special":  # not on the schedule: its points are its own
            shift.points_per_spot += shift.bonus_points
        else:
            shift.adjusted_points = shift.points_per_spot + shift.bonus_points
        # Not updated_at: nothing about the shift changes for its residents' calendars.
        shift.save(update_fields=["points_per_spot", "adjusted_points"])


class Migration(migrations.Migration):
    dependencies = [
        ("kitchen", "0003_assignment_sale_message"),
    ]

    operations = [
        migrations.AddField(
            model_name="kitchenshift",
            name="adjusted_points",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        # Backwards, the bonus column returns empty: which part of the points was a bonus is not kept.
        migrations.RunPython(fold, migrations.RunPython.noop),
        migrations.RemoveField(model_name="kitchenshift", name="bonus_points"),
    ]
