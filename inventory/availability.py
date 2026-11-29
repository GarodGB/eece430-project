from datetime import date

from django.db.models import IntegerField, OuterRef, Subquery, Sum
from django.db.models.functions import Coalesce

from .models import MedicineReservation, Stock


def with_availability(stocks):
    valid = Stock.objects.filter(
        pharmacy_id=OuterRef('pharmacy_id'), medicine_id=OuterRef('medicine_id'),
        expiry_date__gte=date.today(),
    ).values('pharmacy_id', 'medicine_id').annotate(total=Sum('quantity')).values('total')
    held = MedicineReservation.objects.filter(
        pharmacy_id=OuterRef('pharmacy_id'), medicine_id=OuterRef('medicine_id'),
        status=MedicineReservation.ACTIVE,
    ).values('pharmacy_id', 'medicine_id').annotate(total=Sum('quantity')).values('total')
    return stocks.annotate(
        total_quantity=Coalesce(Subquery(valid, output_field=IntegerField()), 0),
        reserved_quantity=Coalesce(Subquery(held, output_field=IntegerField()), 0),
    )


def sellable_quantity(physical, reserved):
    return max(0, physical - reserved)
