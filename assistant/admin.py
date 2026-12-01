from decimal import Decimal

from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db.models import F, OuterRef, Q, Value
from django.utils import timezone
from django.utils.html import format_html
from rest_framework.exceptions import ValidationError as InputError

from accounts.models import Pharmacy
from inventory.availability import sellable_quantity, with_stock_totals

from .alternatives import (
    current_relationship, latest_reviews, lock_catalog, missing_fields, official_listing, relationship_fields,
    review_is_current,
)
from .catalog import review_is_verified, review_signature
from .catalog_import import ProductInput
from .inventory_candidates import valid_inventory_candidate
from .models import CatalogAlternative, CatalogNonCarriage, CatalogProduct, InventoryAlternativeCandidate, SubstitutionReview


@admin.register(CatalogNonCarriage)
class CatalogNonCarriageAdmin(admin.ModelAdmin):
    list_display = ('pharmacy', 'product', 'reviewed_by', 'reviewed_at')
    autocomplete_fields = ('product',)
    readonly_fields = ('reviewed_by', 'reviewed_at')

    def has_module_permission(self, request):
        return request.user.is_superuser

    has_view_permission = has_add_permission = has_change_permission = has_delete_permission = (
        lambda self, request, obj=None: request.user.is_superuser
    )

    def save_model(self, request, obj, form, change):
        obj.reviewed_by = request.user
        super().save_model(request, obj, form, change)


PRODUCT_EDITS = (
    'description', 'uses', 'side_effects', 'warnings', 'prescription',
    'label_url', 'label_jurisdiction', 'label_verified_on', 'price', 'currency', 'price_source', 'price_date',
)


class CatalogProductForm(forms.ModelForm):
    price = forms.DecimalField(required=False, min_value=Decimal('0.01'), max_digits=14, decimal_places=2)

    def clean(self):
        values = super().clean()
        serializer = ProductInput()
        payload = {name: values.get(name, getattr(self.instance, name)) for name in serializer.fields
                   if name != 'inventory_barcode'}
        try:
            serializer.validate(payload)
        except InputError as exc:
            raise ValidationError([str(message) for message in exc.detail]) from exc
        return values


class PharmacyStockFilter(admin.SimpleListFilter):
    title = 'Pharmacy for stock quantities'
    parameter_name = 'stock_pharmacy'

    def lookups(self, request, model_admin):
        return Pharmacy.objects.order_by('name').values_list('pk', 'name')

    def queryset(self, request, queryset):
        if request.user.is_superuser and self.value() in {str(pk) for pk, _ in self.lookup_choices}:
            return with_stock_totals(queryset, int(self.value()), OuterRef('medicine_id'))
        return queryset


@admin.register(CatalogProduct)
class CatalogProductAdmin(admin.ModelAdmin):
    form = CatalogProductForm
    list_display = ('name', 'strength', 'pack_quantity', 'kind', 'medicine', 'pharmacy_availability',
                    'verified_on', 'comparison_gaps')
    list_filter = ('kind', 'jurisdiction', ('release', admin.EmptyFieldListFilter))
    search_fields = ('name', 'key', 'generic_name', 'medicine__barcode')
    readonly_fields = tuple(field.name for field in CatalogProduct._meta.fields
                            if not field.auto_created and field.name not in PRODUCT_EDITS)

    def get_list_filter(self, request):
        if request.user.is_superuser:
            return (PharmacyStockFilter, *self.list_filter)
        return self.list_filter

    def get_queryset(self, request):
        products = super().get_queryset(request).select_related('medicine')
        if request.user.pharmacy_id:
            return with_stock_totals(products, request.user.pharmacy_id, OuterRef('medicine_id'))
        return products.annotate(_can_choose_pharmacy=Value(request.user.is_superuser))

    @admin.display(description='Available to sell at your pharmacy')
    def pharmacy_availability(self, product):
        if product.kind == CatalogProduct.Kind.DEMO and not product.medicine_id:
            return 'Synthetic demo'
        if not product.medicine_id:
            return 'Inventory link missing'
        if not hasattr(product, 'total_quantity'):
            return 'Select a pharmacy in the stock filter' if getattr(product, '_can_choose_pharmacy', False) else 'No pharmacy assigned to your account'
        return sellable_quantity(product.total_quantity, product.reserved_quantity)

    @admin.display(description='Comparison gaps')
    def comparison_gaps(self, product):
        return ', '.join(missing_fields(product)) or 'None'

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        # Structural fields and stock links are maintained by the validated importer.
        lock_catalog()
        obj.save(update_fields=[*PRODUCT_EDITS, 'imported_at'])


class AlternativeForm(forms.ModelForm):
    def clean(self):
        data = super().clean()
        product = data.get('product', self.instance.product if self.instance.product_id else None)
        candidate = data.get('candidate', self.instance.candidate if self.instance.candidate_id else None)
        if bool(data.get('evidence_url')) != bool(data.get('evidence_reference')):
            raise ValidationError('Supply the evidence URL and reference together.')
        if product and candidate and (data.get('active') or not self.instance.pk):
            lead = bool(self.instance.pk and self.instance.specifications.get('basis') == 'regulator_listing')
            if lead and not official_listing(data.get('evidence_url') or ''):
                raise ValidationError('Regulator-listed candidates require an official source URL.')
            values = relationship_fields(product, candidate, source_lead=lead)
            if not self.instance.pk:
                if product.kind != CatalogProduct.Kind.SOURCED:
                    raise ValidationError('Manual relationships require sourced products.')
                if not data.get('evidence_url'):
                    raise ValidationError('Manual relationships require an evidence URL and reference.')
            for field, value in values.items():
                setattr(self.instance, field, value)
        return data


class CandidateCategoryFilter(admin.SimpleListFilter):
    title = 'candidate category'
    parameter_name = 'candidate_category'
    labels = ('Regulator-listed lead', 'Same-product packaging', 'Documented candidate', 'Fictional comparison')

    def lookups(self, request, model_admin):
        return [(label, label) for label in self.labels]

    def queryset(self, request, queryset):
        if self.value() in self.labels:
            return queryset.filter(pk__in=[row.pk for row in queryset if self.model_admin.category(row) == self.value()])
        return queryset


class CandidateReviewFilter(admin.SimpleListFilter):
    title = 'verification'
    parameter_name = 'candidate_review'
    labels = ('Reviewer approved', 'Unverified', 'Review rejected; see review history',
              'Inactive or needs a source refresh', 'Demo only')

    def lookups(self, request, model_admin):
        return [(label, label) for label in self.labels]

    def queryset(self, request, queryset):
        if self.value() in self.labels:
            return queryset.filter(pk__in=[row.pk for row in queryset if self.model_admin.review_status(row) == self.value()])
        return queryset


class CandidateEvidenceFilter(admin.SimpleListFilter):
    title = 'pair evidence'
    parameter_name = 'candidate_evidence'

    def lookups(self, request, model_admin):
        return (('pair', 'Pair-specific source'), ('package', 'Package sources only'))

    def queryset(self, request, queryset):
        if self.value() == 'pair':
            return queryset.exclude(evidence_url='')
        if self.value() == 'package':
            return queryset.filter(evidence_url='')
        return queryset


@admin.register(CatalogAlternative)
class CatalogAlternativeAdmin(admin.ModelAdmin):
    form = AlternativeForm
    autocomplete_fields = ('product', 'candidate')
    list_display = ('requested_package', 'candidate_package', 'category', 'review_status', 'active')
    list_filter = ('active', 'origin', 'product__kind')
    search_fields = ('product__name', 'candidate__name', 'product__key', 'candidate__key',
                     'product__generic_name', 'candidate__generic_name', 'candidate__medicine__barcode')
    readonly_fields = ('origin', 'specifications', 'evidence', 'updated_at', 'review_status')

    def get_list_filter(self, request):
        return (CandidateCategoryFilter, CandidateReviewFilter, CandidateEvidenceFilter, *self.list_filter)

    @admin.display(description='Candidate category')
    def category(self, obj):
        if obj.product.kind == CatalogProduct.Kind.DEMO:
            return 'Fictional comparison'
        basis = obj.specifications.get('basis')
        if basis == 'regulator_listing':
            return 'Regulator-listed lead'
        if (basis == 'unit_price' and obj.product.name == obj.candidate.name
                and obj.product.manufacturer and obj.product.manufacturer == obj.candidate.manufacturer):
            return 'Same-product packaging'
        return 'Documented candidate'

    @admin.display(description='Requested package', ordering='product__name')
    def requested_package(self, obj):
        item = obj.product
        return f'{item.name} {item.strength} · {item.pack_quantity} {item.pack_unit}'

    @admin.display(description='Candidate package', ordering='candidate__name')
    def candidate_package(self, obj):
        item = obj.candidate
        return f'{item.name} {item.strength} · {item.pack_quantity} {item.pack_unit}'

    @admin.display(description='Review status')
    def review_status(self, obj):
        if not obj or not obj.pk:
            return 'Pending'
        if not current_relationship(obj, obj.product, obj.candidate):
            return 'Inactive or needs a source refresh'
        if obj.product.kind == CatalogProduct.Kind.DEMO:
            return 'Demo only'
        review = latest_reviews([obj.product_id]).get((obj.product_id, obj.candidate_id))
        if not obj.specifications.get('basis') and review_is_verified(review, obj.product, obj.candidate):
            return 'Reviewer approved'
        if review and not review.approved and review_is_current(review, obj.product, obj.candidate):
            return 'Review rejected; see review history'
        return 'Unverified'

    def get_readonly_fields(self, request, obj=None):
        return (*self.readonly_fields, 'product', 'candidate') if obj else self.readonly_fields

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        lock_catalog()
        if not change:
            obj.origin = CatalogAlternative.Origin.MANUAL
        super().save_model(request, obj, form, change)


class InventoryCandidateStockFilter(admin.SimpleListFilter):
    title = 'live sellable stock'
    parameter_name = 'sellable'

    def lookups(self, request, model_admin):
        return (('yes', 'In stock'), ('no', 'Out of stock'))

    def queryset(self, request, queryset):
        positive = Q(total_quantity__gt=F('reserved_quantity'))
        if self.value() == 'yes':
            return queryset.filter(positive)
        if self.value() == 'no':
            return queryset.exclude(positive)
        return queryset


@admin.register(InventoryAlternativeCandidate)
class InventoryAlternativeCandidateAdmin(admin.ModelAdmin):
    list_display = ('requested', 'inventory_sku', 'pharmacy', 'sellable', 'price', 'review_status', 'proof')
    list_filter = (('pharmacy', admin.RelatedOnlyFieldListFilter), InventoryCandidateStockFilter,
                   CandidateReviewFilter, 'requested_product__kind', 'requested_product__strength')
    search_fields = ('requested_product__name', 'requested_product__generic_name', 'requested_product__strength',
                     'candidate__name', 'candidate__generic_name', 'candidate__barcode')
    list_select_related = ('requested_product', 'candidate', 'pharmacy', 'comparison', 'comparison__product',
                           'comparison__candidate')

    def get_queryset(self, request):
        rows = super().get_queryset(request).select_related(*self.list_select_related)
        if not request.user.is_superuser:
            rows = rows.filter(pharmacy_id=request.user.pharmacy_id)
        return with_stock_totals(rows, OuterRef('pharmacy_id'), OuterRef('candidate_id'))

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    has_delete_permission = has_change_permission

    @admin.display(description='Requested medicine', ordering='requested_product__name')
    def requested(self, obj):
        return f'{obj.requested_product.name} {obj.requested_product.strength}'

    @admin.display(description='Candidate inventory medicine', ordering='candidate__name')
    def inventory_sku(self, obj):
        return f'{obj.candidate.name} · SKU {obj.candidate_id}'

    @admin.display(description='Sellable units')
    def sellable(self, obj):
        return sellable_quantity(obj.total_quantity, obj.reserved_quantity)

    @admin.display(description='POS price per inventory unit', ordering='candidate__price')
    def price(self, obj):
        return f'USD {obj.candidate.price}'

    @admin.display(description='Review status')
    def review_status(self, obj):
        if not valid_inventory_candidate(obj):
            return 'Inactive or needs a source refresh'
        research_admin = self.admin_site._registry[CatalogAlternative]
        return research_admin.review_status(obj.comparison)

    @admin.display(description='Documented evidence')
    def proof(self, obj):
        edge = obj.comparison
        if official_listing(edge.evidence_url):
            return format_html('{} · <a href="{}">Open source</a>', edge.evidence_reference or edge.reason,
                               edge.evidence_url)
        return edge.evidence_reference or edge.reason


class ReviewForm(forms.ModelForm):
    class Meta:
        model = SubstitutionReview
        fields = ('product', 'candidate', 'evidence_url', 'evidence_reference', 'approved')

    def clean(self):
        data = super().clean()
        product, candidate = data.get('product'), data.get('candidate')
        if product and candidate:
            relationship = CatalogAlternative.objects.filter(product=product, candidate=candidate, active=True).first()
            if product.kind != CatalogProduct.Kind.SOURCED or not current_relationship(relationship, product, candidate):
                raise ValidationError('Select an active sourced comparison with current evidence.')
            if data.get('approved') and relationship.specifications.get('basis'):
                raise ValidationError('Approval requires a documented exact-pack match.')
        return data


@admin.register(SubstitutionReview)
class SubstitutionReviewAdmin(admin.ModelAdmin):
    form = ReviewForm
    autocomplete_fields = ('product', 'candidate')
    list_display = ('product', 'candidate', 'approved', 'reviewer', 'reviewed_on')
    list_filter = ('approved', 'reviewed_on')
    readonly_fields = ('reviewer', 'reviewed_on', 'recorded_at', 'product_signature', 'candidate_signature')

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        obj.reviewer = request.user
        obj.reviewed_on = timezone.localdate()
        obj.product_signature = review_signature(obj.product)
        obj.candidate_signature = review_signature(obj.candidate)
        super().save_model(request, obj, form, change)
