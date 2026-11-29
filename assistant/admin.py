from decimal import Decimal

from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.utils import timezone
from rest_framework.exceptions import ValidationError as InputError

from .alternatives import current_relationship, latest_reviews, lock_catalog, missing_fields, official_listing, relationship_fields
from .catalog import review_is_verified, review_signature
from .catalog_import import ProductInput
from .models import CatalogAlternative, CatalogProduct, SubstitutionReview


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


@admin.register(CatalogProduct)
class CatalogProductAdmin(admin.ModelAdmin):
    form = CatalogProductForm
    list_display = ('name', 'key', 'kind', 'medicine', 'verified_on', 'comparison_gaps')
    list_filter = ('kind', 'jurisdiction', ('release', admin.EmptyFieldListFilter))
    search_fields = ('name', 'key', 'generic_name', 'medicine__barcode')
    readonly_fields = tuple(field.name for field in CatalogProduct._meta.fields
                            if not field.auto_created and field.name not in PRODUCT_EDITS)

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


@admin.register(CatalogAlternative)
class CatalogAlternativeAdmin(admin.ModelAdmin):
    form = AlternativeForm
    autocomplete_fields = ('product', 'candidate')
    list_display = ('product', 'candidate', 'origin', 'active', 'updated_at')
    list_filter = ('active', 'origin')
    search_fields = ('product__name', 'candidate__name', 'product__key', 'candidate__key')
    readonly_fields = ('origin', 'specifications', 'evidence', 'updated_at', 'review_status')

    @admin.display(description='Review status')
    def review_status(self, obj):
        if not obj or not obj.pk:
            return 'Pending'
        if not current_relationship(obj, obj.product, obj.candidate):
            return 'Inactive or needs a source refresh'
        if obj.product.kind == CatalogProduct.Kind.DEMO:
            return 'Demo only'
        review = latest_reviews([obj.product_id]).get((obj.product_id, obj.candidate_id))
        if review_is_verified(review, obj.product, obj.candidate):
            return 'Reviewer approved'
        if review and not review.approved:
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
