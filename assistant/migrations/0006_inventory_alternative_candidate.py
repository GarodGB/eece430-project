import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('assistant', '0005_catalog_non_carriage')]

    operations = [
        migrations.AlterModelOptions(
            name='catalogalternative', options={'verbose_name_plural': 'Catalog comparison research'},
        ),
        migrations.CreateModel(
            name='InventoryAlternativeCandidate',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('candidate', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='inventory.medicine')),
                ('comparison', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='assistant.catalogalternative')),
                ('pharmacy', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='accounts.pharmacy')),
                ('requested_product', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='assistant.catalogproduct')),
            ],
            options={'constraints': [models.UniqueConstraint(fields=('pharmacy', 'requested_product', 'candidate'),
                                                              name='unique_pharmacy_inventory_candidate')]},
        ),
    ]
