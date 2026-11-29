"""Read-only pharmacy tools. Scope and authorization come from the request."""

import re
from datetime import timedelta

from django.db.models import Count, Max, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from accounts.permissions import IsPharmacyOwner
from inventory.models import MedicineReservation, Stock
from prediction.models import PurchaseOrder, Supplier
from prediction.views import forecast_data
from sales.models import Sale, SaleItem


LIMIT = 10
DOMAINS = {
    'inventory': r'inventory|stock(?:ed)?|on hand|units?|sellable|reserv\w*|holds?|batches|what.+(?:have|got) left',
    'expiry': r'expir\w*|shelf life',
    'forecasts': r'run(?:ning)?[ -]?out|forecast\w*|stock depletion',
    'sales': r'sales|sold|best[ -]sell\w*|receipts|revenue|turnover',
    'purchase_orders': r'purchase orders?|reorder\w*|(?:pending|sent|received) orders?',
    'suppliers': r'suppliers?|vendors?',
}
OWNER_TOOLS = {'sales', 'purchase_orders', 'suppliers'}
TOOL_WORDS = frozenset((
    'how many what which list find show count total sum units unique distinct medicines medicine inventory stock '
    'on hand physical batches reserved reservations active sellable available lowest low shortage reorder expiring '
    'expiry soon month week today last this sold sales best selling most revenue receipts forecast prediction run '
    'out running holds suppliers vendor vendors purchase orders pending sent received and have got left turnover'.split()
))


def operation_request(message):
    matched = [tool for tool, pattern in DOMAINS.items() if re.search(r'\b(?:' + pattern + r')\b', message)]
    if len(matched) > 1 and 'inventory' in matched and not re.search(r'\band\b', message):
        matched.remove('inventory')
    return matched, ' '.join(word for word in re.findall(r'[a-z]+', message) if word in TOOL_WORDS)


def inventory_data(pharmacy_id, today, message):
    batches = Stock.objects.filter(pharmacy_id=pharmacy_id)
    holds = MedicineReservation.objects.filter(pharmacy_id=pharmacy_id, status=MedicineReservation.ACTIVE)
    held = dict(holds.order_by().values('medicine_id').annotate(units=Sum('quantity')).values_list('medicine_id', 'units'))
    summary = batches.aggregate(physical=Coalesce(Sum('quantity'), 0), batches=Count('pk'),
                                medicines=Count('medicine_id', distinct=True))
    stock = list(batches.order_by().values('medicine_id', 'medicine__name').annotate(
        unexpired=Coalesce(Sum('quantity', filter=Q(expiry_date__gte=today)), 0), threshold=Max('reorder_level')))
    for row in stock:
        row['sellable'] = max(0, row['unexpired'] - held.get(row['medicine_id'], 0))
    row_list = []
    if re.search(r'\b(?:lowest|low|least|shortage)\b', message):
        stock.sort(key=lambda row: (row['sellable'], row['medicine__name'], row['medicine_id']))
        if not re.search(r'\b(?:lowest|least)\b', message):
            stock = [row for row in stock if row['sellable'] < row['threshold']]
        row_list = [f"{row['medicine__name']}: {row['sellable']} sellable units (reorder level {row['threshold']})."
                    for row in stock[:LIMIT]]
    # Keep the totals over the complete inventory, even when alert rows are filtered.
    if row_list or re.search(r'\b(?:lowest|low|least|shortage)\b', message):
        return '\n'.join(row_list) or 'No matching stock rows in your pharmacy.'
    available = sum(row['sellable'] for row in stock)
    held_label = 'medicine' if len(held) == 1 else 'medicines'
    return (f"Your inventory has {summary['medicines']:,} distinct medicine records across "
            f"{summary['batches']:,} batches and {summary['physical']:,} physical units, including expired stock. "
            f"There are {sum(held.values()):,} active reserved units across {len(held):,} {held_label} and "
            f"{available:,} units available to sell after expiry and reservation checks.")


def retrieve_operation(tool, request, message):
    if tool not in DOMAINS:
        raise ValueError('Unknown pharmacy tool.')
    if tool in OWNER_TOOLS and not IsPharmacyOwner().has_permission(request, None):
        raise PermissionDenied('This lookup requires the pharmacy owner role.')
    pharmacy_id = request.user.pharmacy_id
    today = timezone.localdate()
    if tool == 'inventory':
        return inventory_data(pharmacy_id, today, message)
    if tool == 'expiry':
        window = re.search(r'\b(?:next|within) (\d{1,3}) days?\b', message)
        end = today + timedelta(days=max(1, min(int(window[1]), 90)) if window else 30)
        rows = Stock.objects.filter(pharmacy_id=pharmacy_id, quantity__gt=0, expiry_date__range=(today, end))
        lines = [f'{name}: {quantity} units expire on {expiry}.'
                 for name, quantity, expiry in rows.order_by('expiry_date', 'pk')
                 .values_list('medicine__name', 'quantity', 'expiry_date')[:LIMIT]]
        return f'Expiry window: {today} through {end}.\n' + ('\n'.join(lines) or 'No matching batches.')
    if tool == 'forecasts':
        rows = forecast_data(pharmacy_id, today)['forecasts']
        rows.sort(key=lambda row: (row['days_remaining'] is None, row['days_remaining'] or 0, row['medicine_id']))
        lines = [f"{row['medicine_name']}: {row['predicted_run_out_date'] or 'insufficient recent sales for an estimate'}"
                 for row in rows[:LIMIT]]
        return 'Run-out forecasts based on the previous 30 days of recorded demand.\n' + ('\n'.join(lines) or 'No stock records.')
    if tool == 'sales':
        start = today.replace(day=1)
        if re.search(r'\b(?:last|previous) month\b', message):
            end = start
            start = (start - timedelta(days=1)).replace(day=1)
        elif re.search(r'\b(?:last|previous) week\b', message):
            end = today - timedelta(days=today.weekday())
            start = end - timedelta(days=7)
        elif 'this week' in message:
            start, end = today - timedelta(days=today.weekday()), today + timedelta(days=1)
        elif 'today' in message:
            start, end = today, today + timedelta(days=1)
        else:
            end = today + timedelta(days=1)
        receipts = Sale.objects.filter(pharmacy_id=pharmacy_id, created_at__date__gte=start, created_at__date__lt=end)
        totals = receipts.aggregate(receipts=Count('pk'), total=Sum('total'))
        items = (SaleItem.objects.filter(sale__in=receipts).order_by().values('medicine_id', 'medicine__name')
                 .annotate(units=Sum('quantity')).order_by('-units', 'medicine_id'))
        lines = [f"{row['medicine__name']}: {row['units']} units sold." for row in items[:LIMIT]]
        amount = f" Net receipt total: {totals['total']:,.2f}." if totals['total'] is not None else ''
        return (f"Recorded POS sales from {start} through {end - timedelta(days=1)}: {totals['receipts']} receipts.{amount}\n"
                + ('\n'.join(lines) or 'No recorded units sold.'))
    if tool == 'purchase_orders':
        orders = PurchaseOrder.objects.filter(pharmacy_id=pharmacy_id)
        statuses = [key for key, _ in PurchaseOrder.STATUS_CHOICES if re.search(rf'\b{key}\b', message)]
        if statuses:
            orders = orders.filter(status__in=statuses)
        totals = dict(orders.order_by().values('status').annotate(count=Count('pk')).values_list('status', 'count'))
        return 'Purchase orders in your pharmacy: ' + ', '.join(
            f'{totals.get(key, 0)} {key}' for key, _ in PurchaseOrder.STATUS_CHOICES if not statuses or key in statuses) + '.'
    names = list(Supplier.objects.order_by('name', 'pk').values_list('name', flat=True)[:LIMIT])
    return 'Supplier directory: ' + (', '.join(names) if names else 'no suppliers found') + '.'
