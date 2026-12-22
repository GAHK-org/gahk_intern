from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("kitchen", "0002_assignment_self_enrolled_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="kitchenassignment",
            name="sale_message",
            field=models.CharField(blank=True, max_length=250),
        ),
    ]
