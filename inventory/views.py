from rest_framework import filters, generics
from django.db.models import Exists, OuterRef

from accounts.permissions import IsPharmacyStaff
from .availability import with_availability, with_stock_totals
from .models import Medicine, Stock
from .serializers import MedicineSerializer, POSMedicineSerializer, StockSerializer


class MedicineSearchView(generics.ListAPIView):
    queryset = Medicine.objects.all().order_by('name')
    serializer_class = MedicineSerializer
    filter_backends = [filters.SearchFilter]
    search_fields = ['name', 'generic_name', 'barcode']


class POSMedicineSearchView(MedicineSearchView):
    permission_classes = [IsPharmacyStaff]
    serializer_class = POSMedicineSerializer
    search_fields = [*MedicineSearchView.search_fields, 'catalog_product__name']

    def get_queryset(self):
        pharmacy = self.request.user.pharmacy_id
        batches = Stock.objects.filter(pharmacy_id=pharmacy, medicine_id=OuterRef('pk'))
        medicines = Medicine.objects.filter(Exists(batches)).order_by('name', 'pk')
        return with_stock_totals(medicines, pharmacy, OuterRef('pk'))


class MyStockView(generics.ListAPIView):
    serializer_class = StockSerializer

    def get_queryset(self):
        user = self.request.user
        stocks = with_availability(Stock.objects.select_related('medicine')).order_by('expiry_date')
        if user.is_superuser:
            return stocks
        return stocks.filter(pharmacy=user.pharmacy)
