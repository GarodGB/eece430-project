from django.http import JsonResponse
from django.urls import path
from .urls import urlpatterns as application_urls


def health(request):
    return JsonResponse({'status': 'ok'})


urlpatterns = [path('healthz/', health), *application_urls]
