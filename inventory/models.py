from django.conf import settings
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, RegexValidator
from django.db import models

from accounts.models import Pharmacy
from .shelf_life import intake_expiry_error


class Medicine(models.Model):
    name = models.CharField(max_length=100)
    generic_name = models.CharField(max_length=100, blank=True)
    barcode = models.CharField(
        max_length=50,
        unique=True,
        validators=[RegexValidator(r'^\d+$', 'Barcode must contain digits only.')],
    )
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'), 'Price must be greater than 0.')],
    )
    cost = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.00'), "Cost can't be negative.")],
    )
    needs_prescription = models.BooleanField(default=False)

    def clean(self):
        # The selling price can't be lower than the buying price.
        if self.price is not None and self.cost is not None and self.cost > self.price:
            raise ValidationError({'price': "Price can't be lower than cost."})

    def __str__(self):
        return self.name


class Stock(models.Model):
    pharmacy = models.ForeignKey(Pharmacy, on_delete=models.CASCADE)
    medicine = models.ForeignKey(Medicine, on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField(default=0)
    expiry_date = models.DateField()
    reorder_level = models.PositiveIntegerField(default=10)

    def clean(self):
        if self._state.adding and self.expiry_date:
            error = intake_expiry_error(self.expiry_date)
            if error:
                raise ValidationError({'expiry_date': error})

    def __str__(self):
        return f"{self.medicine} at {self.pharmacy}: {self.quantity}"

class MedicineReservation(models.Model):
    """Customer hold on medicine quantity at one pharmacy; no stock deducted."""
    ACTIVE = 'active'
    RELEASED = 'released'
    PURCHASED = 'purchased'
    STATUS_CHOICES = [(ACTIVE, 'Reserved'), (RELEASED, 'Released'), (PURCHASED, 'Purchased')]

    pharmacy = models.ForeignKey(Pharmacy, on_delete=models.CASCADE)
    medicine = models.ForeignKey(Medicine, on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    customer_name = models.CharField(max_length=120)
    customer_phone = models.CharField(max_length=25, blank=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=ACTIVE)
    reserved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_medicine_reservations',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    released_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='released_medicine_reservations',
    )
    released_at = models.DateTimeField(null=True, blank=True)
    purchased_at = models.DateTimeField(null=True, blank=True)
    purchased_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='purchased_medicine_reservations',
    )
    sale = models.OneToOneField('sales.Sale', on_delete=models.PROTECT, null=True, blank=True)
    request_key = models.UUIDField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['pharmacy', 'medicine', 'status'], name='res_lookup_idx')]

    def __str__(self):
        return f"{self.medicine.name} x {self.quantity} for {self.customer_name}"
