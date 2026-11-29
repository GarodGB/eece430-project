"""Prepare a normalized MOPH catalog from locally downloaded public documents.

Requires xlrd and pypdf. No network calls and no database access.
"""
import argparse
import json
import re
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from html.parser import HTMLParser
from pathlib import Path

import xlrd
from pypdf import PdfReader

SUBSTITUTION_URL = (
    'https://moph.gov.lb/userfiles/files/HealthCareSystem/Pharmaceuticals/'
    'LebanonSubstitutionDrugList/SubstitutionDrugListFE2015.pdf'
)
PRICE_COLUMNS = ('Code', 'Registration number', 'Brand name', 'Strength', 'Presentation',
                 'Form', 'Manufacturer', 'Public Price LL')
PACKAGE = re.compile(
    r'(?P<route>Oral|Rectal|Topical|Vaginal|Nasal|Inhalation|Ophthalmic|Otic):\s*'
    r'(?P<form>.+?)\s+(?:Box|Bottle|Tube|Blister|Pack|Sachet|Container)\s+'
    r'(?P<pack>[1-9][0-9]*)\s+(?P<code>[0-9]+)\s+(?P<registration>[0-9/]+)', re.I,
)
PRODUCT_HEADING = re.compile(r'(.+)\s+-\s+(.+)\s+[BG]$')
INGREDIENT = re.compile(r'(.+?)\s+-\s+(\d+(?:\.\d+)?)\s*(mg|mcg|µg|g|iu|%)', re.I)
RELEASES = {
    'extended release': 'extended release', 'prolonged release': 'prolonged release',
    'sustained release': 'sustained release', 'controlled release': 'controlled release',
    'modified release': 'modified release', 'delayed release': 'delayed release',
    'immediate release': 'immediate release', 'enteric coated': 'enteric coated',
    'gastro resistant': 'gastro resistant', 'gastroresistant': 'gastro resistant',
}


def clean(value):
    return ' '.join(str(value).split())


def equivalent(first, second):
    return re.sub(r'[\W_]', '', first.casefold()) == re.sub(r'[\W_]', '', second.casefold())


def form_details(form):
    form = clean(form).casefold().replace('-', ' ')
    release = next((release for label, release in RELEASES.items() if label in form), '')
    unit = next((unit for term, unit in (
        ('tablet', 'tablets'), ('capsule', 'capsules'), ('caplet', 'caplets'),
        ('suppositor', 'suppositories'), ('implant', 'implants'), ('sachet', 'sachets'),
    ) if term in form), '')
    return release, unit


def pdf_records(path):
    records = {}
    for page_number, page in enumerate(PdfReader(path).pages, 1):
        lines = [clean(line) for line in (page.extract_text() or '').splitlines() if clean(line)]
        for index in range(1, len(lines) - 1):
            package = PACKAGE.fullmatch(lines[index])
            heading = PRODUCT_HEADING.fullmatch(lines[index - 1])
            if not package or not heading:
                continue
            ingredients = parse_ingredients(lines[index + 1])
            if not ingredients:
                continue
            values = package.groupdict()
            values.update(name=heading[1], strength=heading[2], ingredients=ingredients, page=page_number)
            code = values['code']
            if code in records:
                raise ValueError(f'Ambiguous MOPH code in PDF: {code}')
            records[code] = values
    return records


def parse_ingredients(text):
    components = [INGREDIENT.fullmatch(part.strip()) for part in text.split(',')]
    if not all(components) or any(' + ' in component[1] or ' - ' in component[1] for component in components):
        return []
    return [
        {'name': component[1], 'amount': component[2], 'unit': component[3].lower()}
        for component in components
    ]


class RegistryRows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self.row = []
        if tag == 'td' and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == 'td' and self.cell is not None:
            self.row.append(clean(''.join(self.cell)))
            self.cell = None
        if tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def registry_records(path, url):
    table = RegistryRows()
    table.feed(path.read_text(encoding='utf-8-sig'))
    for row in table.rows:
        if len(row) < 12:
            continue
        atc, kind, active, code, registration, name, strength, pack, form, route, *_ = row
        if not (re.fullmatch(r'[A-Z]\d{2}[A-Z]{2}\d{2}', atc) and kind in ('B', 'G')
                and code.isdecimal() and pack.isdecimal()):
            continue
        ingredients = parse_ingredients(active)
        if ingredients:
            yield code, dict(
                registration=registration, name=name, strength=strength, pack=pack, form=form,
                route=route, ingredients=ingredients, url=url,
            )


def workbook_records(path):
    sheet = xlrd.open_workbook(path).sheet_by_index(0)
    header = {clean(value): index for index, value in enumerate(sheet.row_values(0))}
    if not set(PRICE_COLUMNS) <= header.keys():
        raise ValueError('Unexpected public price workbook headers.')
    result = {}
    for row in sheet.get_rows():
        code = row[header['Code']].value
        if not isinstance(code, (float, int)) or int(code) != code or code <= 0:
            continue
        code = str(int(code))
        if code in result:
            raise ValueError(f'Duplicate MOPH code in workbook: {code}')
        result[code] = {name: row[header[name]].value for name in PRICE_COLUMNS}
    return result


def build_product(code, identity, price, options):
    quantity, unit = int(identity['pack']), form_details(identity['form'])[1]
    presentation = clean(price['Presentation'])
    current_form = clean(price['Form'])
    if not (
        equivalent(clean(price['Registration number']), identity['registration'])
        and equivalent(clean(price['Brand name']), identity['name'])
        and equivalent(clean(price['Strength']), identity['strength'])
        and (not current_form or equivalent(current_form, identity['form']))
        and re.fullmatch(rf'{quantity}(?:\.0+)?', presentation)
        and unit
        and isinstance(price['Public Price LL'], (float, int))
        and price['Public Price LL'] > 0
    ):
        return None
    published_price = Decimal(str(price['Public Price LL'])).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return {
        'key': f'lb-moph-{code}',
        'kind': 'sourced',
        'jurisdiction': 'Lebanon',
        'name': clean(price['Brand name']),
        'strength': clean(price['Strength']),
        'generic_name': ' + '.join(item['name'] for item in identity['ingredients']),
        'ingredients': identity['ingredients'],
        'form': current_form or identity['form'],
        'route': identity['route'],
        'release': form_details(current_form or identity['form'])[0],
        'pack_quantity': quantity,
        'pack_unit': unit,
        'presentation': presentation,
        'manufacturer': clean(price['Manufacturer']),
        'source_url': identity.get('url') or f'{options.substitution_url}#page={identity["page"]}',
        'verified_on': options.verified_on,
        'price': str(published_price),
        'currency': 'LBP',
        'price_source': options.price_url,
        'price_date': options.price_date,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workbook', type=Path)
    parser.add_argument('substitution_pdf', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--price-url', required=True)
    parser.add_argument('--substitution-url', default=SUBSTITUTION_URL)
    parser.add_argument('--price-date', required=True, type=lambda value: date.fromisoformat(value).isoformat())
    parser.add_argument('--verified-on', required=True, type=lambda value: date.fromisoformat(value).isoformat())
    parser.add_argument('--registry', action='append', nargs=2, default=[], metavar=('HTML', 'URL'))
    parser.add_argument('--enrichment', type=Path, help='Reviewed JSON list of field overlays, keyed by product key.')
    options = parser.parse_args()
    specifications = pdf_records(options.substitution_pdf)
    pdf_count = len(specifications)
    for path, url in options.registry:
        specifications.update(registry_records(Path(path), url))
    prices = workbook_records(options.workbook)
    products = {}
    for code in sorted(specifications.keys() & prices.keys(), key=int):
        product = build_product(code, specifications[code], prices[code], options)
        if product:
            products[product['key']] = product
    print(f'{pdf_count} parsed PDF entries, {len(prices)} priced workbook codes, {len(products)} exact package matches')
    if options.enrichment:
        for patch in json.loads(options.enrichment.read_text(encoding='utf-8-sig')):
            product = products[patch['key']]
            expected = patch['expected']
            if any(product.get(field) != value for field, value in expected.items()):
                raise ValueError(f'Package identity changed for {patch["key"]}. Review enrichment.')
            product.update(patch['fields'])
    if not products:
        raise ValueError('No matching products were found.')
    options.output.write_text(json.dumps(list(products.values()), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
