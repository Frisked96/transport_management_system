from django.db import migrations


def drop_stale_registration_plate_normalized(apps, schema_editor):
    """Remove orphaned registration_plate_normalized column if present from an earlier reverted migration."""
    Vehicle = apps.get_model('fleet', 'Vehicle')
    connection = schema_editor.connection
    table_name = Vehicle._meta.db_table

    with connection.cursor() as cursor:
        columns = {
            col.name
            for col in connection.introspection.get_table_description(cursor, table_name)
        }

    if 'registration_plate_normalized' in columns:
        if connection.vendor == 'sqlite':
            schema_editor._remake_table(Vehicle)
        else:
            with connection.cursor() as cursor:
                cursor.execute(
                    f'ALTER TABLE {schema_editor.quote_name(table_name)} '
                    f'DROP COLUMN {schema_editor.quote_name("registration_plate_normalized")}'
                )

    with connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM django_migrations WHERE app = 'fleet' AND name = '0025_vehicle_registration_plate_normalized'"
        )


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ('fleet', '0024_alter_tyre_vendor_alter_tyrebrand_vendor'),
    ]

    operations = [
        migrations.RunPython(
            drop_stale_registration_plate_normalized,
            migrations.RunPython.noop,
        ),
    ]
