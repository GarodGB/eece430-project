from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from .checkout import complete_sale
from .serializers import SaleCreateSerializer, SaleSerializer


@api_view(['POST'])
def create_sale(request):
    if not request.user.pharmacy_id:
        return Response({'error': 'You must belong to a pharmacy to sell.'}, status=status.HTTP_400_BAD_REQUEST)

    serializer = SaleCreateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    sale = complete_sale(request.user, serializer.validated_data)
    return Response(SaleSerializer(sale).data, status=status.HTTP_201_CREATED)
