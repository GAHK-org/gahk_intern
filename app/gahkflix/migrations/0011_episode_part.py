"""Episodes in parts (Video.part, I–X), and episode 0 as a trailer.

Every video there is keeps its numbers as they were: the column is added empty (NULL), which is an
episode in one piece — "S2:A3" stays "S2:A3". Nothing is rewritten, and the check only holds a part
to 1–10 and to an episode, which no existing row has.
"""

import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("gahkflix", "0010_file_date_guess"),
    ]

    operations = [
        migrations.AddField(
            model_name="video",
            name="part",
            field=models.PositiveSmallIntegerField(
                blank=True,
                null=True,
                validators=[
                    django.core.validators.MinValueValidator(1),
                    django.core.validators.MaxValueValidator(10),
                ],
                verbose_name="Del",
            ),
        ),
        migrations.AddConstraint(
            model_name="video",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("part__isnull", True),
                    models.Q(("episode__isnull", False), ("part__range", (1, 10))),
                    _connector="OR",
                ),
                name="gahkflix_video_part",
            ),
        ),
    ]
