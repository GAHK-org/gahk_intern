"""The cast may watch an upcoming premiere before it comes out (models.Video.cast_preview).

On by default, and so for every video there is, premieres already announced included: their cast
may open them from now on, until the uploader or an administrator turns it off.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("gahkflix", "0011_episode_part")]

    operations = [
        migrations.AddField(
            model_name="video",
            name="cast_preview",
            field=models.BooleanField(default=True, verbose_name="Medvirkende må se den før premieren"),
        ),
    ]
