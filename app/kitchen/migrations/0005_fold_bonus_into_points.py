"""The bonus is gone: Køkkengruppen sets a shift's points instead (services.set_points). A bonus already
given becomes part of the shift's points, so every shift still gives exactly what it did."""

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def fold(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    for shift in apps.get_model("kitchen", "KitchenShift").objects.filter(bonus_points__gt=0):
        if shift.kind == "special":  # not on the schedule: its points are its own
            shift.points_per_spot += shift.bonus_points
        else:
            base = shift.points_per_spot if shift.adjusted_points is None else shift.adjusted_points
            total = base + shift.bonus_points
            shift.adjusted_points = None if total == shift.points_per_spot else total
        shift.bonus_points = 0
        # Not updated_at: nothing about the shift changes for its residents' calendars.
        shift.save(update_fields=["points_per_spot", "adjusted_points", "bonus_points"])


class Migration(migrations.Migration):
    dependencies = [
        ("kitchen", "0004_shift_adjusted_points"),
    ]

    operations = [
        # Backwards, the column returns empty: which part of the points was a bonus is not kept.
        migrations.RunPython(fold, migrations.RunPython.noop),
        migrations.RemoveField(model_name="kitchenshift", name="bonus_points"),
    ]
