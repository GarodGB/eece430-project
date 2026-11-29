"""Authorized ranking operations. The ORM and Decimal supply every reported value."""
import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Exists, OuterRef, Sum
from django.utils import timezone

from inventory.availability import sellable_quantity, with_stock_totals
from inventory.models import Medicine, Stock
from sales.models import SaleItem
from .models import CatalogProduct


METRICS = ('selling_price', 'acquisition_cost', 'quantity', 'units_sold', 'revenue', 'gross_profit', 'catalog_price')
VIEWS = tuple(f'{metric}_{direction}' for metric in METRICS for direction in ('asc', 'desc'))
OWNER_METRICS = {'units_sold', 'revenue', 'gross_profit', 'acquisition_cost'}
PRICE = re.compile(r'\b(?:pric\w*|expens\w*|cheapest|costs?|costliest|spendy)\b')
UP = re.compile(r'\b(?:highest|most|priciest|costliest|top|descending|biggest|best[- ]selling)\b')
DOWN = re.compile(r'\b(?:lowest|least|cheapest|bottom|ascending)\b')
RANK = re.compile(r'\b(?:rank\w*|sort\w*|between|under|over|above|below|range|within|compare the top)\b')
NUMBER = r'\$?\s*(\d{1,9}(?:\.\d{1,2})?)'


def requested_view(message):
    """Check explicit metric cues independently of the model's proposed tool."""
    if not (UP.search(message) or DOWN.search(message) or RANK.search(message)):
        return None
    if re.search(r'\b(?:gross profit|profit)\b', message):
        metric = 'gross_profit'
    elif re.search(r'\b(?:revenue|earned|earn)\b', message):
        metric = 'revenue'
    elif re.search(r'\b(?:sold|sales|best[- ]selling)\b', message):
        metric = 'units_sold'
    elif PRICE.search(message):
        metric = ('catalog_price' if 'catalog' in message else 'acquisition_cost'
                  if re.search(r'\b(?:acquisition|buying|purchase) cost\b', message) else 'selling_price')
    elif re.search(r'\b(?:stock|quantity|sellable|units on hand)\b', message):
        if re.search(r'\b(?:low stock|reorder|running out|expir\w*)\b', message):
            return None
        metric = 'quantity'
    else:
        return None
    ascending = not re.search(r'\b(?:highest|high) to (?:lowest|low)\b', message) and bool(DOWN.search(message))
    return f"{metric}_{'asc' if ascending else 'desc'}"


def period(message, today):
    start, end = today.replace(day=1), today
    explicit = re.search(r'\b(\d{4}-\d{2}-\d{2})\s+(?:to|through|and)\s+(\d{4}-\d{2}-\d{2})\b', message)
    if explicit:
        try:
            start, end = map(date.fromisoformat, explicit.groups())
        except ValueError:
            return None
    elif 'yesterday' in message:
        start = end = today - timedelta(days=1)
    elif 'today' in message:
        start = today
    elif 'last month' in message:
        end = start - timedelta(days=1)
        start = end.replace(day=1)
    elif 'last week' in message:
        end = today - timedelta(days=today.weekday() + 1)
        start = end - timedelta(days=6)
    elif 'this week' in message:
        start = today - timedelta(days=today.weekday())
    elif relative := re.search(r'\b(?:last|past) (\d{1,3}) days?\b', message):
        days = int(relative[1])
        if not 1 <= days <= 366:
            return None
        start = today - timedelta(days=days - 1)
    elif re.search(r'\b(?:last|previous|past|this) (?:year|quarter)\b|\b\d{4}-\d{2}-\d{2}\b', message):
        return None
    return (start, end) if 0 <= (end - start).days < 366 and end <= today else None


def bounds(message):
    pair = re.search(r'\b(?:between|from)\s*' + NUMBER + r'\s*(?:and|to|through)\s*' + NUMBER, message)
    if pair:
        return tuple(map(Decimal, pair.groups()))
    low = re.search(r'\b(?:over|above|at least|min(?:imum)?)\s*' + NUMBER, message)
    high = re.search(r'\b(?:under|below|at most|max(?:imum)?)\s*' + NUMBER, message)
    return Decimal(low[1]) if low else None, Decimal(high[1]) if high else None


def rank_rows(rows, direction, limit):
    rows = sorted(rows, key=lambda row: (row['name'].casefold(), row['id']))
    rows.sort(key=lambda row: row['value'], reverse=direction == 'desc')
    if len(rows) <= limit:
        return rows, 0
    boundary = rows[limit - 1]['value']
    keep = [row for index, row in enumerate(rows) if index < limit or row['value'] == boundary]
    return keep[:50], max(0, len(keep) - 50)


def inventory_rows(pharmacy_id, metric, sellable_only):
    batches = Stock.objects.filter(pharmacy_id=pharmacy_id, medicine_id=OuterRef('pk'))
    medicines = with_stock_totals(
        Medicine.objects.filter(Exists(batches)), pharmacy_id, OuterRef('pk'),
    ).values('id', 'name', 'price', 'cost', 'total_quantity', 'reserved_quantity')
    rows, missing = [], 0
    for item in medicines:
        quantity = sellable_quantity(item['total_quantity'], item['reserved_quantity'])
        if sellable_only and quantity == 0:
            continue
        value = {'selling_price': item['price'], 'acquisition_cost': item['cost'], 'quantity': quantity}[metric]
        if value is None:
            missing += 1
            continue
        rows.append({'id': item['id'], 'name': item['name'], 'value': value, 'available_to_sell': quantity})
    return rows, missing


def sale_rows(pharmacy_id, metric, start, end):
    items = SaleItem.objects.filter(sale__pharmacy_id=pharmacy_id, sale__created_at__date__range=(start, end))
    if metric == 'units_sold':
        return [{'id': row['medicine_id'], 'name': row['medicine__name'], 'value': row['units']}
                for row in items.values('medicine_id', 'medicine__name').annotate(units=Sum('quantity'))], 0
    groups = defaultdict(Decimal)
    names = {}
    missing = set()
    for item in items.select_related('sale', 'medicine').iterator():
        ident = item.medicine_id
        names[ident] = item.medicine.name
        if item.sale.subtotal <= 0 or (metric == 'gross_profit' and item.unit_cost is None):
            missing.add(ident)
            continue
        net = item.unit_price * item.quantity * item.sale.total / item.sale.subtotal
        groups[ident] += net - item.unit_cost * item.quantity if metric == 'gross_profit' else net
    return [{'id': key, 'name': names[key], 'value': value.quantize(Decimal('.01'))}
            for key, value in groups.items() if key not in missing], len(missing)


def execute_ranking(request, view, message):
    if view not in VIEWS:
        return 'That ranking is unavailable.', []
    metric, direction = view.rsplit('_', 1)
    if metric in OWNER_METRICS and request.user.role != 'owner':
        return 'This ranking requires the pharmacy owner role.', []
    if metric not in ('catalog_price', 'quantity', 'units_sold') and re.search(r'\b(?:in|currency)\s+(?:lbp|eur|gbp)\b', message):
        return 'POS amounts in this ranking are stored in USD. Currency conversion is unavailable.', []
    if metric in ('selling_price', 'acquisition_cost', 'quantity') and re.search(
        r'\b(?:yesterday|last (?:week|month|year|\d+ days?)|past \d+ days?|\d{4}-\d{2}-\d{2})\b', message
    ):
        return 'This tool ranks current inventory prices and stock. A historical inventory snapshot is unavailable.', []
    limit_match = re.search(r'\b(?:top|bottom|first)\s+(\d{1,2}|three|five|ten)\b', message)
    count = {'three': 3, 'five': 5, 'ten': 10}
    limit = min(25, max(1, int(count.get(limit_match[1], limit_match[1])))) if limit_match else (
        10 if RANK.search(message) or re.search(r'\b(?:medicines|products|priciest)\b', message) else 1
    )
    minimum_stock = re.search(r'\b(?:at least|minimum)\s+(\d{1,8})\s+(?:sellable |in.stock )?units\b', message)
    filter_text = message.replace(minimum_stock[0], '', 1) if minimum_stock and metric != 'quantity' else message
    low, high = bounds(filter_text)
    strict_low = bool(re.search(r'\b(?:over|above)\s*' + NUMBER, filter_text))
    strict_high = bool(re.search(r'\b(?:under|below)\s*' + NUMBER, filter_text))
    if low is not None and high is not None and low > high:
        return 'The lower bound exceeds the upper bound.', []
    if metric == 'catalog_price':
        groups = defaultdict(list)
        catalog = CatalogProduct.objects.filter(kind='sourced')
        eligible = catalog.filter(price__isnull=False, pack_quantity__gt=0).exclude(currency='').exclude(pack_unit='')
        for item in eligible.values('pk', 'name', 'strength', 'price', 'currency', 'pack_quantity', 'pack_unit'):
            title = f"{item['currency']} per pack of {item['pack_quantity']} {item['pack_unit']}"
            groups[title].append({'id': item['pk'], 'name': f"{item['name']} {item['strength']}", 'value': item['price']})
        currency = re.search(r'\b(?:in|currency)\s+(usd|lbp|eur|gbp)\b', message)
        currency_code = currency[1].upper() if currency else 'USD' if '$' in message else None
        result = {name: rows for name, rows in sorted(groups.items())
                  if not currency_code or name.startswith(currency_code + ' ')}
        missing = catalog.count() - eligible.count()
        caption = ('Published sourced catalog prices, grouped by currency and package quantity. '
                   'These are catalog pack prices and convey no pharmacy stock.')
    elif metric in ('units_sold', 'revenue', 'gross_profit'):
        dates = period(message, timezone.localdate())
        if not dates:
            return 'Choose valid dates ending today or earlier, with a range of up to 366 days.', []
        start, end = dates
        rows, missing = sale_rows(request.user.pharmacy_id, metric, start, end)
        current_stock = re.search(r'\b(?:currently in stock|available to sell|sellable only)\b', message)
        if current_stock:
            eligible = {row['id'] for row in inventory_rows(request.user.pharmacy_id, 'quantity', True)[0]}
            rows = [row for row in rows if row['id'] in eligible]
        result = {'units sold' if metric == 'units_sold' else 'USD': rows}
        caption = f"Recorded POS {metric.replace('_', ' ')} from {start} through {end}. Only products with recorded sales are included."
        if current_stock:
            caption += ' Results are limited to products with sellable stock today.'
        if metric != 'units_sold':
            caption += ' Receipt discounts are allocated proportionally by line subtotal.'
    else:
        sellable_only = bool(re.search(r'\b(?:in stock|sellable only|available (?:to sell|for sale|now)|only available)\b', message))
        rows, missing = inventory_rows(request.user.pharmacy_id, metric, sellable_only)
        if minimum_stock:
            rows = [row for row in rows if row['available_to_sell'] >= int(minimum_stock[1])]
        unit = 'sellable units' if metric == 'quantity' else 'USD per POS unit'
        result = {unit: rows}
        scope = 'medicines with positive sellable stock' if sellable_only else 'all medicines with inventory batches'
        caption = f"Your pharmacy’s {metric.replace('_', ' ')} ranking for {scope}."
    lines, returned = [caption, 'Highest first.' if direction == 'desc' else 'Lowest first.'], []
    if len(result) > 12:
        lines.append('Showing the first 12 currency and pack groups. Narrow the catalog query for other groups.')
    for unit, rows in list(result.items())[:12]:
        matching = [row for row in rows if
                    (low is None or row['value'] > low or (not strict_low and row['value'] == low)) and
                    (high is None or row['value'] < high or (not strict_high and row['value'] == high))]
        ranked, more_ties = rank_rows(matching, direction, limit)
        for row in ranked:
            value = f"{row['value']:,.2f}" if isinstance(row['value'], Decimal) else str(row['value'])
            quantity = f" · {row['available_to_sell']} available to sell" if 'available_to_sell' in row and metric != 'quantity' else ''
            lines.append(f"{row['name']}: {value} {unit}{quantity}.")
            returned.append({**row, 'value': str(row['value']), 'unit': unit})
        if more_ties:
            lines.append(f'{more_ties} additional products tie at the displayed cutoff.')
        if len(matching) > len(ranked) + more_ties and (limit > 1 or low is not None or high is not None):
            lines.append(f'Showing {len(ranked)} of {len(matching)} matching products ({unit}).')
    if not returned:
        lines.append('No eligible records matched this ranking.')
    if missing:
        lines.append(f'Omitted products with missing price, package, or cost data: {missing}.')
    return '\n'.join(lines), returned
