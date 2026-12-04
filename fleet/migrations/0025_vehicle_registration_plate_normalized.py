import re
from django.db import migrations, models


def backfill_normalized_plates(apps, schema_editor):
    Vehicle = apps.get_model('fleet', 'Vehicle')
    for vehicle in Vehicle.objects.all().order_by('pk'):
        cleaned = ' '.join((vehicle.registration_plate or '').strip().upper().split())
        norm = re.sub(r'[^A-Z0-9]', '', cleaned)
        vehicle.registration_plate = cleaned
        vehicle.registration_plate_normalized = norm
        vehicle.save(update_fields=['registration_plate', 'registration_plate_normalized'])


class Migration(migrations.Migration):

    dependencies = [
        ('fleet', '0024_alter_tyre_vendor_alter_tyrebrand_vendor'),
    ]

    operations = [
        migrations.AddField(
            model_name='vehicle',
            name='registration_plate_normalized',
            field=models.CharField(
                db_index=True,
                default='',
                editable=False,
                max_length=20,
                null=True,
                verbose_name='Normalized Registration Plate',
            ),
        ),
        migrations.RunPython(backfill_normalized_plates, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='vehicle',
            name='registration_plate_normalized',
            field=models.CharField(
                db_index=True,
                default='',
                editable=False,
                max_length=20,
                unique=True,
                verbose_name='Normalized Registration Plate',
            ),
        ),
    ]
