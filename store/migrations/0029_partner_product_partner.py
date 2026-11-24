from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0028_productdesign_parent_product'),
    ]

    operations = [
        migrations.CreateModel(
            name='Partner',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=200, unique=True)),
                ('partnership_type', models.CharField(blank=True, choices=[('organization', 'Organization Partnership'), ('community', 'Community Partnership'), ('educational', 'Educational Partnership'), ('business', 'Business Partnership'), ('event_program', 'Event / Program Collaboration'), ('donation', 'Donation Partnership'), ('other', 'Other')], max_length=30)),
                ('contact_person', models.CharField(blank=True, max_length=150)),
                ('email', models.EmailField(blank=True, max_length=254)),
                ('phone', models.CharField(blank=True, max_length=30)),
                ('notes', models.TextField(blank=True)),
                ('is_active', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'ordering': ['name'],
            },
        ),
        migrations.AddField(
            model_name='product',
            name='partner',
            field=models.ForeignKey(blank=True, help_text="Leave on 'Ours' for Likhalaya's own products, or choose the partner this product is for.", null=True, on_delete=django.db.models.deletion.PROTECT, related_name='products', to='store.partner'),
        ),
    ]