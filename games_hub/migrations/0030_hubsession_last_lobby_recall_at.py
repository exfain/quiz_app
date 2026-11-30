from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('games_hub', '0029_alter_hubgamestep_game_key')]

    operations = [
        migrations.AddField(
            model_name='hubsession',
            name='last_lobby_recall_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
