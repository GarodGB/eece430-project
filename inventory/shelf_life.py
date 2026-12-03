from datetime import timedelta

from django.utils import timezone


def minimum_intake_expiry():
    return timezone.localdate() + timedelta(days=15)


def intake_expiry_error(value):
    minimum = minimum_intake_expiry()
    if value < minimum:
        return f'New batches need at least 15 days of remaining shelf life. Earliest expiry: {minimum}.'
    return None
