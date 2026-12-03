from django.utils import timezone

from django.db.models import IntegerField, OuterRef, Subquery, Sum
from django.db.models.functions import Coalesce

from .models import MedicineReservation, Stock


def with_availability(stocks):
    return with_stock_totals(stocks, OuterRef('pharmacy_id'), OuterRef('medicine_id'))


def with_stock_totals(queryset, pharmacy, medicine):
    valid = Stock.objects.filter(
        pharmacy_id=pharmacy, medicine_id=medicine,
        expiry_date__gte=timezone.localdate(),
    ).values('pharmacy_id', 'medicine_id').annotate(total=Sum('quantity')).values('total')
    held = MedicineReservation.objects.filter(
        pharmacy_id=pharmacy, medicine_id=medicine,
        status=MedicineReservation.ACTIVE,
    ).values('pharmacy_id', 'medicine_id').annotate(total=Sum('quantity')).values('total')
    return queryset.annotate(
        total_quantity=Coalesce(Subquery(valid, output_field=IntegerField()), 0),
        reserved_quantity=Coalesce(Subquery(held, output_field=IntegerField()), 0),
    )


def sellable_quantity(physical, reserved):
    return max(0, physical - reserved)
