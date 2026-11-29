from rest_framework import filters, generics

from .availability import with_availability
from .models import Medicine, Stock
from .serializers import MedicineSerializer, StockSerializer


class MedicineSearchView(generics.ListAPIView):
    queryset = Medicine.objects.all().order_by('name')
    serializer_class = MedicineSerializer
    filter_backends = [filters.SearchFilter]
    search_fields = ['name', 'generic_name', 'barcode']


class MyStockView(generics.ListAPIView):
    serializer_class = StockSerializer

    def get_queryset(self):
        user = self.request.user
        stocks = with_availability(Stock.objects.select_related('medicine')).order_by('expiry_date')
        if user.is_superuser:
            return stocks
        return stocks.filter(pharmacy=user.pharmacy)
