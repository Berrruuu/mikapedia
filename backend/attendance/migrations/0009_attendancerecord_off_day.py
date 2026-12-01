from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0008_update_schedule_entry_constraints'),
    ]

    operations = [
        migrations.AlterField(
            model_name='attendancerecord',
            name='status',
            field=models.CharField(
                choices=[
                    ('Present', 'Present'),
                    ('Late', 'Late'),
                    ('Absent', 'Absent'),
                    ('Off Day', 'Off Day'),
                ],
                default='Absent',
                max_length=10,
            ),
        ),
        migrations.AddConstraint(
            model_name='attendancerecord',
            constraint=models.UniqueConstraint(
                condition=models.Q(('status', 'Off Day')),
                fields=('user', 'date'),
                name='uniq_attendance_record_user_date_offday',
            ),
        ),
    ]
