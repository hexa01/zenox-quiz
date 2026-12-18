import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("quiz", "0003_default_workshop")]

    operations = [
        migrations.AlterField(
            model_name="quiz",
            name="workshop",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="quizzes",
                to="quiz.workshop",
            ),
        ),
    ]
