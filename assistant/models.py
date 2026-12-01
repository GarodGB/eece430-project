from uuid import uuid4

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q
from accounts.models import Pharmacy
from inventory.models import Medicine


class Conversation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    pharmacy = models.ForeignKey(Pharmacy, on_delete=models.CASCADE)
    role = models.CharField(max_length=32)
    state = models.JSONField(default=dict)
    version = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['owner', 'pharmacy', 'role', '-updated_at'],
                                name='assistant_chat_scope_idx')]


class DrugInfo(models.Model):
    medicine = models.OneToOneField(Medicine, on_delete=models.CASCADE, related_name='info')
    description = models.TextField()
    usual_dose = models.CharField(max_length=200)
    side_effects = models.TextField(blank=True)
    warnings = models.TextField(blank=True)

    def __str__(self):
        return f"Info: {self.medicine}"


class Alternative(models.Model):
    medicine = models.ForeignKey(Medicine, on_delete=models.CASCADE, related_name='alternatives')
    alternative = models.ForeignKey(Medicine, on_delete=models.CASCADE, related_name='alternative_for')
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        unique_together = ('medicine', 'alternative')

    def __str__(self):
        return f"{self.alternative} instead of {self.medicine}"


class CatalogProduct(models.Model):
    """Sourced or demo package, optionally mapped to an existing inventory SKU."""

    class Kind(models.TextChoices):
        SOURCED = 'sourced', 'Sourced'
        DEMO = 'demo', 'Synthetic demonstration'

    key = models.SlugField(max_length=100, unique=True)
    identity = models.CharField(max_length=64, unique=True, editable=False)
    kind = models.CharField(max_length=8, choices=Kind.choices)
    medicine = models.OneToOneField(
        Medicine, on_delete=models.SET_NULL, null=True, blank=True, related_name='catalog_product',
    )
    name = models.CharField(max_length=200)
    generic_name = models.CharField(max_length=250, blank=True)
    ingredients = models.JSONField(default=list, blank=True)
    strength = models.CharField(max_length=160, blank=True)
    form = models.CharField(max_length=100, blank=True)
    route = models.CharField(max_length=80, blank=True)
    release = models.CharField(max_length=80, blank=True)
    pack_quantity = models.PositiveIntegerField(null=True, blank=True, validators=[MinValueValidator(1)])
    pack_unit = models.CharField(max_length=60, blank=True)
    presentation = models.CharField(max_length=160, blank=True)
    manufacturer = models.CharField(max_length=200, blank=True)
    description = models.TextField(blank=True)
    uses = models.TextField(blank=True)
    side_effects = models.TextField(blank=True)
    warnings = models.TextField(blank=True)
    prescription = models.BooleanField(null=True, blank=True)
    jurisdiction = models.CharField(max_length=36, blank=True)
    source_url = models.URLField(max_length=500, blank=True)
    verified_on = models.DateField(null=True, blank=True)
    label_url = models.URLField(max_length=500, blank=True)
    label_jurisdiction = models.CharField(max_length=36, blank=True)
    label_verified_on = models.DateField(null=True, blank=True)
    price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, blank=True)
    price_source = models.URLField(max_length=500, blank=True)
    price_date = models.DateField(null=True, blank=True)
    comparison_key = models.CharField(max_length=64, blank=True, db_index=True, editable=False)
    demo_quantity = models.PositiveIntegerField(null=True, blank=True)
    imported_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class CatalogNonCarriage(models.Model):
    """An explicit pharmacy-specific determination that a package is not carried."""

    pharmacy = models.ForeignKey(Pharmacy, on_delete=models.CASCADE)
    product = models.ForeignKey(CatalogProduct, on_delete=models.CASCADE)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, editable=False)
    evidence = models.CharField(max_length=350)
    reviewed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['pharmacy', 'product'], name='unique_catalog_non_carriage'),
        ]


class CatalogAlternative(models.Model):
    """Directional package comparison with provenance and a specification snapshot."""

    class Origin(models.TextChoices):
        GENERATED = 'generated', 'Generated from catalog specifications'
        MANUAL = 'manual', 'Entered by an administrator'

    product = models.ForeignKey(CatalogProduct, on_delete=models.PROTECT, related_name='comparison_candidates')
    candidate = models.ForeignKey(CatalogProduct, on_delete=models.PROTECT, related_name='+')
    origin = models.CharField(max_length=9, choices=Origin.choices)
    specifications = models.JSONField(editable=False)
    evidence = models.JSONField(editable=False)
    evidence_url = models.URLField(max_length=500, blank=True)
    evidence_reference = models.TextField(blank=True)
    reason = models.TextField()
    active = models.BooleanField(default=True, help_text='Clear to remove the candidate from the assistant.')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = 'Catalog comparison research'
        constraints = [
            models.UniqueConstraint(fields=['product', 'candidate'], name='unique_catalog_alternative'),
            models.CheckConstraint(condition=~Q(product=F('candidate')), name='catalog_alternative_distinct'),
        ]

    def __str__(self):
        return f'{self.product} → {self.candidate}'


class InventoryAlternativeCandidate(models.Model):
    """An exact evidence-backed candidate SKU selected for a single pharmacy."""

    pharmacy = models.ForeignKey(Pharmacy, on_delete=models.PROTECT)
    requested_product = models.ForeignKey(CatalogProduct, on_delete=models.PROTECT)
    candidate = models.ForeignKey(Medicine, on_delete=models.PROTECT)
    comparison = models.ForeignKey(CatalogAlternative, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['pharmacy', 'requested_product', 'candidate'],
                                    name='unique_pharmacy_inventory_candidate'),
        ]

    def __str__(self):
        return f'{self.requested_product} / {self.candidate} @ {self.pharmacy}'


class SubstitutionReview(models.Model):
    """One append-only review decision for a directional package pair."""

    product = models.ForeignKey(CatalogProduct, on_delete=models.CASCADE, related_name='reviews')
    candidate = models.ForeignKey(CatalogProduct, on_delete=models.CASCADE, related_name='+')
    evidence_url = models.URLField(max_length=500)
    evidence_reference = models.TextField()
    reviewer = models.ForeignKey('accounts.User', on_delete=models.PROTECT)
    approved = models.BooleanField(default=False)
    reviewed_on = models.DateField()
    recorded_at = models.DateTimeField(auto_now_add=True, null=True)
    product_signature = models.CharField(max_length=64, editable=False)
    candidate_signature = models.CharField(max_length=64, editable=False)

    class Meta:
        indexes = [models.Index(fields=['product', 'candidate', '-id'], name='substitution_latest_idx')]
        constraints = [
            models.CheckConstraint(condition=~Q(product=F('candidate')), name='substitution_distinct_products'),
        ]
