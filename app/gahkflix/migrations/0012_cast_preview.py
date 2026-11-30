"""The cast may watch an upcoming premiere before it comes out (models.Video.cast_preview).

Off by default, and so for every video there is: a premiere already announced was announced as
its uploader's and the administrators' alone until it comes out, and stays so unless the uploader
or an administrator turns it on.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("gahkflix", "0011_episode_part")]

    operations = [
        migrations.AddField(
            model_name="video",
            name="cast_preview",
            field=models.BooleanField(default=False, verbose_name="Medvirkende må se den før premieren"),
        ),
    ]
