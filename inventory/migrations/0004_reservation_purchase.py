import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('inventory', '0003_medicinereservation'),
        ('sales', '0002_sale_discount'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='medicinereservation', name='purchased_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='medicinereservation', name='purchased_by',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='purchased_medicine_reservations', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='medicinereservation', name='sale',
            field=models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to='sales.sale'),
        ),
        migrations.AlterField(
            model_name='medicinereservation', name='status',
            field=models.CharField(choices=[('active', 'Reserved'), ('released', 'Released'),
                                            ('purchased', 'Purchased')], default='active', max_length=12),
        ),
    ]
