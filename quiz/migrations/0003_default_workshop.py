from django.db import migrations
from django.utils import timezone

DEFAULT_SLUG = "genai-workshop"
DEFAULT_NAME = "Practical Generative AI Workshop"


def create_default_workshop(apps, schema_editor):
    """Everything that existed before workshops belongs to the GenAI workshop."""
    Workshop = apps.get_model("quiz", "Workshop")
    Quiz = apps.get_model("quiz", "Quiz")
    workshop, _ = Workshop.objects.get_or_create(
        slug=DEFAULT_SLUG,
        defaults={"name": DEFAULT_NAME, "starts_on": timezone.localdate()},
    )
    Quiz.objects.filter(workshop__isnull=True).update(workshop=workshop)


class Migration(migrations.Migration):
    dependencies = [("quiz", "0002_workshop")]

    operations = [
        migrations.RunPython(create_default_workshop, migrations.RunPython.noop),
    ]
