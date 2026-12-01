import re
from decimal import Decimal

from django.core import signing
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from accounts.permissions import IsPharmacyStaff
from inventory.availability import sellable_quantity, with_availability
from inventory.models import Stock

from .gemini import presentation, select_tools, small_talk
from .conversations import redact_text, refreshed_context, scoped
from .language import REPHRASE, brand_suggestions, normalize, social_reply
from .local_planner import plan_locally
from .models import CatalogProduct
from .operations import OWNER_TOOLS, TOOL_VIEWS, operation_request, retrieve_operation
from .primary import logger as provider_logger, primary_turn
from .reasoning import run_reasoning
from .references import general_reference, ingredient_reference
from .rankings import OWNER_METRICS, PRICE, VIEWS, execute_ranking, requested_view
from .views import catalog_data, catalog_overview


PATTERNS = (
    ('price_reason', r'\bwhy\b.*\b(cheaper|costs?|prices?|expensive)\b'),
    ('savings', r'\b(sav(?:e|es|ing|ings)|price difference)\b'),
    ('compare', r'\bcompare\b.*\b(prices?|costs?|medicines|products|them)\b'),
    ('alternatives', r'\b(?:a|any|which|what)\s+(?:substitutes?|alternatives?)\s+(?:for|to)\b|'
                     r'^\s*(?:substitutes?|alternatives?)\s+(?:for|to)\b|'
                     r'\b(?:show|find|list)\b.*\b(?:substitutes?|alternatives?|comparable products)\b|'
                     r'\b(?:alternatives?|substitutes?)\s+exist\s+for\b|'
                     r'\b(?:its|their|this medicine.s|that medicine.s)\s+(?:alternatives?|substitutes?)\b|'
                     r'\bwhat alternatives does (?:it|that medicine) have\b'),
    ('substitution', r'\b(substitut\w*|(?:safely\s+)?replace|safe replacement|therapeutic equivalence|what evidence is missing)\b'),
    ('available', r'\b(available|availability|stock(?:ed)?|in my pharmacy|sellable)\b'),
    ('cheaper', r'\b(cheaper|alternatives?|comparables?|lower[- ](?:cost|priced?))\b'),
    ('warnings', r'\b(warnings?|side effects?|adverse (?:effects?|reactions?)|precautions?)\b'),
    ('ingredients', r'\b(ingredients?|contains?|composition|strength|what.s in)\b'),
    ('uses', r'\b(used for|uses?|treats?|indications?|purpose|for what)\b'),
    ('details', r'\b(about|information|details|price|prescription|what is|how much)\b'),
)
ADVICE = re.compile(
    r'\b(what (?:should|can) (?:i|we) take|should (?:i|we|they|he|she)|'
    r'can (?:i|we|they|he|she|my patient) (?:take|use|switch|combine)|how (?:much|many).{0,30}\b(?:take|give)|'
    r'dosage|dose|diagnos\w*|interactions?|pregnan\w*|breastfeed\w*|overdose|'
    r'recommend\w*|prescribe\w*)\b', re.I,
)
COMPARATIVE = ('price_reason', 'savings', 'compare', 'cheaper', 'substitution')
UNSUPPORTED = ('I can look up catalog medicines, label information, published prices, and pharmacy stock. '
               'I don’t have enough evidence to answer this question or make a treatment recommendation.')


class ChatInput(serializers.Serializer):
    message = serializers.CharField(max_length=400)
    kind = serializers.ChoiceField(choices=CatalogProduct.Kind.values, default='sourced')
    selected_key = serializers.SlugField(max_length=100, required=False, allow_blank=True)
    alternative_key = serializers.SlugField(max_length=100, required=False, allow_blank=True)
    focused_key = serializers.SlugField(max_length=100, required=False, allow_blank=True)
    page = serializers.IntegerField(min_value=1, max_value=1000, default=1)
    conversation = serializers.CharField(max_length=3000, required=False)
    conversation_id = serializers.UUIDField(required=False)
    substitution_scope = serializers.BooleanField(default=False)
    grounded_tools = serializers.BooleanField(default=False)


class ChatThrottle(UserRateThrottle):
    scope = 'gemini_assistant'
    rate = '24/min'


def legacy_provider_allowed(request):
    return not getattr(request, 'primary_managed', False) and ChatThrottle().allow_request(request, assistant_chat)


def seal(request, kind, **state):
    if isinstance(state.get('pending'), str):
        state['pending'] = redact_text(state['pending'])
    return signing.dumps({'user': request.user.pk, 'pharmacy': request.user.pharmacy_id, 'role': request.user.role,
                          'kind': kind, **state},
                         salt='assistant.conversation', compress=True)


def unseal(request, data):
    try:
        state = signing.loads(data.get('conversation', ''), salt='assistant.conversation', max_age=1800)
    except signing.BadSignature:
        return {}
    if (state.get('user'), state.get('pharmacy'), state.get('role'), state.get('kind')) != (
        request.user.pk, request.user.pharmacy_id, request.user.role, data['kind'],
    ):
        return {}
    return state


STRENGTH = r'\d+(?:\.\d+)?\s*(?:mcg|mg|g|iu|ml|%)'
PACKAGE_STRENGTH = re.compile(r'(?<!\w)' + STRENGTH + r'(?:\s*/\s*(?:\d+(?:\.\d+)?\s*)?(?:mcg|mg|g|iu|ml|%))*')
ORDINALS = {'first': 0, 'second': 1, 'third': 2, 'fourth': 3, 'fifth': 4}
OPTION_REFERENCE = re.compile(
    r'\b(?:the )?(first|second|third|fourth|fifth) (?:one|option|candidate|alternative|medicine|product)\b'
)


def resume_message(message, state, data, queryset):
    pending = state.get('pending')
    strength = re.fullmatch(r'(?:tell me about (?:the )?|the )?(' + STRENGTH + r')(?: one)?[.!?]*', message)
    if pending and strength:
        requested = re.sub(r'\s+', '', strength[1])
        matches = [product for product in queryset.filter(key__in=state['choices'])
                   if re.sub(r'\s+', '', product.strength.casefold()) == requested]
        if len(matches) == 1:
            data['selected_key'] = matches[0].key
        return f"{pending.rstrip('.?! ')} {strength[1]}"
    if state.get('selected') and not data.get('selected_key'):
        data.update(selected_key=state['selected'], alternative_key=state.get('alternative', ''),
                    focused_key=state.get('focused', ''))
    if not state.get('selected') or data.get('selected_key') != state['selected']:
        return message
    reference = OPTION_REFERENCE.search(message)
    options = state.get('options', [])
    target = state.get('cheaper') if re.search(r'\bthe (?:cheapest|cheaper) one\b', message) else None
    if reference:
        index = ORDINALS[reference[1]]
        if index < len(options):
            target = options[index]
    if target:
        data.update(alternative_key=target, focused_key=target)
        data['referenced_option'] = True
    return message


def operation_response(request, data, message, state):
    if data.get('substitution_scope'):
        return None
    tools, vocabulary = operation_request(message)
    if not tools and re.fullmatch(r'(?:and |what about )?(?:yesterday|today|(?:this|last|previous) (?:week|month)|pending|sent|received)[?.!]?', message):
        tools = state.get('operations', [])
    if tools == ['inventory'] and not re.search(
        r'\b(?:inventory|units?|batches|reserv\w*|holds?|on hand|left|lowest|least|low stock|stock levels?|count)\b', message
    ):
        return None  # Product availability stays on the exact-catalog route.
    if not tools:
        return None
    if request.user.role != 'owner':
        tools = [tool for tool in tools if tool not in OWNER_TOOLS]
        if not tools:
            return Response({'engine': 'catalog', 'answer': 'This lookup requires the pharmacy owner role.'})
    plan = {'intent': tools[0], 'engine': 'catalog'}
    if legacy_provider_allowed(request):
        plan = presentation(tools, {'scope': 'authorized pharmacy operations', 'public_query_terms': vocabulary})
    ordered = [plan['intent'], *(tool for tool in tools if tool != plan['intent'])]
    answer = '\n\n'.join(retrieve_operation(tool, request, message) for tool in ordered)
    return Response({'engine': plan['engine'], 'model': plan.get('model'), 'tools': ordered,
                     'answer': answer,
                     'conversation': seal(request, data['kind'], operations=ordered, recap=answer[:1300], **{
                         key: state[key] for key in ('selected', 'alternative', 'focused', 'options', 'cheaper')
                         if key in state
                     })})


def semantic_operation(request, data, message):
    """Let Gemini select a read-only tool when deterministic routing is inconclusive."""
    if data.get('substitution_scope'):
        return None
    _, vocabulary = operation_request(message)
    if len(vocabulary.split()) < 2 or not legacy_provider_allowed(request):
        return None
    allowed = {tool: views for tool, views in TOOL_VIEWS.items() if tool not in OWNER_TOOLS or request.user.role == 'owner'}
    if 'expired' in vocabulary.split():
        allowed['expiry'] = ('expired',)
    calls, model = select_tools(vocabulary, allowed)
    if not calls:
        return None
    tools = [call['tool'] for call in calls]
    answer = '\n\n'.join(retrieve_operation(call['tool'], request, call['view']) for call in calls)
    return Response({'engine': 'gemini', 'model': model, 'tools': tools, 'answer': answer,
                     'conversation': seal(request, data['kind'], operations=tools, recap=answer[:1300])})


LOCAL_INVENTORY = re.compile(r'\b(?:inventory|on hand|in stock|(?:my|our) pharmacy|on (?:our|my|the) shelves|(?:i|we) (?:have|stock|carry))\b')
STOCK_LOOKUP = re.compile(r'\b(?:have|carry|stock\w*|available|availability|inventory|on hand|left)\b')

OVERVIEW_LABELS = {
    'stocked_comparisons': 'Medicines available to sell in your pharmacy with documented comparison candidates',
    'with_comparisons': 'Packages with documented comparison candidates',
    'without_comparisons': 'Packages without current saved comparison candidates',
    'cheaper_catalog': 'Lower-priced documented comparison pairs',
    'cheapest_catalog': 'Lower-priced pairs ordered by candidate unit price within each currency and publication',
    'pharmacy_comparables': 'Comparison candidates with confirmed sellable stock',
    'ingredient_search': 'Packages listing the requested active ingredient and strength, if specified',
    'product_search': 'Packages matching the catalog search',
}


def overview_request(message, selected):
    clean = message.rstrip('?.! ')
    if not re.match(r'^(?:what|which|show|list|find|search)\b', clean):
        return [], {}
    if re.fullmatch(r'(?:list|show(?: me)?|find) (?:all )?(?:catalog )?(?:medicines|products|packages)', clean):
        return ['product_search'], {}
    ingredient = re.fullmatch(r'(?:what|which|list|find|show(?: me)?) (?:all )?(?:medicines|products|drugs|packages) '
                              r'(?:containing|contain|with (?:the )?active ingredient) ([\w .%-]+)', clean)
    if ingredient:
        name = ingredient[1].strip()
        dose = re.search(r'\s+(\d+(?:\.\d+)?)\s*(mcg|mg|g|iu|ml|%)$', name)
        return ['ingredient_search'], {'ingredient': name[:120] if not dose else name[:dose.start()],
                                       'strength': (Decimal(dose[1]), dose[2]) if dose else None}
    search = re.fullmatch(r'(?:search(?: for)?|find) (?:medicines?|products?|packages?) (?:named |matching )?([\w .-]+)', clean)
    if search and not re.search(r'\b(?:with|without|cheaper|alternatives?|substitutes?)\b', search[1]):
        return ['product_search'], {'query': search[1][:120]}
    if re.search(r'\b(?:for|to)\s+\w+', clean):
        return [], {}
    comparison = re.search(r'\b(?:substitutes?|alternatives?|comparable|comparison)\b', clean)
    general = re.search(r'\b(?:medicines|drugs|products|packages|options)\b', clean)
    if not comparison or (selected and not general):
        return [], {}
    if re.search(r'\b(?:no|without)\s+(?:saved\s+)?(?:alternatives?|substitutes?|comparisons?)\b', clean):
        return ['without_comparisons'], {}
    if general and LOCAL_INVENTORY.search(clean) and not re.search(
        r'\b(?:which|what) (?:cheaper |comparable )?(?:alternatives?|substitutes?|comparable products)\b', clean,
    ):
        return ['stocked_comparisons'], {}
    if re.search(r'\b(?:available|stock|stocked|sellable|in my pharmacy)\b', clean):
        return ['pharmacy_comparables'], {}
    if re.search(r'\bcheapest\b', clean):
        return ['cheapest_catalog'], {}
    if re.search(r'\b(?:cheaper|lower[- ](?:cost|price|priced))\b', clean):
        return ['cheaper_catalog'], {}
    if general or re.match(r'^(?:show|find|list|what|which)\b', clean):
        return ['with_comparisons'], {}
    return [], {}


def overview_response(data, intents, filters, request):
    plan = {'intent': intents[0], 'style': 'direct', 'engine': 'catalog'}
    if intents[0] != 'stocked_comparisons' and data['kind'] == 'sourced' and legacy_provider_allowed(request):
        plan = presentation(intents, {'scope': 'catalog overview'})
    action = plan['intent']
    overview = catalog_overview(data['kind'], action, request.user.pharmacy_id, data['page'], **filters)
    label = OVERVIEW_LABELS[action]
    answer = f'{label}.'
    if not overview['entries']:
        answer = f'No results on this page. {label}.'
        if action == 'stocked_comparisons':
            answer = ('I found no medicines with both confirmed sellable stock in your pharmacy and documented '
                      'comparison candidates on this page. Unlinked catalog packages cannot be counted as stocked.')
        if action == 'pharmacy_comparables' and data['kind'] == 'sourced':
            answer += ' Availability requires an exact inventory link and sellable stock in your pharmacy.'
    elif action in ('stocked_comparisons', 'with_comparisons', 'cheaper_catalog', 'cheapest_catalog', 'pharmacy_comparables'):
        answer += (' Demo results are synthetic.' if data['kind'] == 'demo' else
                   ' Unverified candidates require pharmacist review.')
    elif action == 'without_comparisons':
        answer += ' Missing catalog evidence can prevent a comparison.'
    return Response({'answer': answer, 'engine': plan['engine'], 'model': plan.get('model'), 'overview': overview})


def catalog_brand(product):
    name = product.name.casefold()
    listed = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(mcg|mg|g|iu|ml)', product.strength.casefold())
    suffix = re.fullmatch(r'(.+?)\s+(\d+(?:\.\d+)?)\s*(mcg|mg|g|iu|ml)?', name)
    if listed and suffix and Decimal(listed[1]) == Decimal(suffix[2]) and suffix[3] in (None, listed[2]):
        return suffix[1]
    return name


def named_products(queryset, message):
    # Numeric brand suffixes are resolved only when the stored strength confirms their meaning.
    name_groups = {}
    for product in queryset.only('name', 'strength', 'pack_quantity', 'pack_unit', 'form', 'key'):
        for name in {product.name.casefold(), catalog_brand(product)}:
            name_groups.setdefault(name, []).append(product)
    matches = []
    for name, group in name_groups.items():
        match = re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', message)
        if match:
            matches.append((match.start(), match.end(), group))
    return [
        group for start, end, group in sorted(matches, key=lambda match: match[:2])
        if not any(start >= first and end <= last and (start, end) != (first, last)
                   for first, last, _ in matches)
    ]


def resolve_products(queryset, message, selected, alternative, focus, comparative):
    groups = named_products(queryset, message)
    resolved = []
    for group in groups:
        strengths = set(re.findall(r'\b' + STRENGTH + r'(?!\w)', message))
        if len(group) > 1 and len(strengths) == 1:
            strength = re.sub(r'\s+', '', next(iter(strengths)))
            narrowed = [row for row in group if re.sub(r'\s+', '', row.strength.casefold()) == strength]
            if not narrowed:
                return None, None, group[:12]
            group = narrowed
        known = selected if selected in group else alternative if alternative in group else None
        if len(group) > 1 and known is None:
            return None, None, group[:12]
        resolved.append(known or group[0])
    if len(resolved) > 2 or (len(resolved) == 2 and not comparative):
        return None, None, resolved[:12]
    if len(resolved) == 2:
        first, second = (catalog_brand(row) for row in resolved)
        between = message.partition(first)[2].partition(second)[0]
        if re.search(r'\b(?:cheaper.*\bthan|substitut\w*.*\bfor|replace|instead of)\b', between):
            return resolved[1], resolved[0], []
        return resolved[0], resolved[1], []
    if comparative and selected:
        if not resolved or resolved[0] == selected:
            return selected, alternative, []
        return selected, resolved[0], []
    if not resolved and re.search(r'\b(?:that|the) (?:alternative|candidate)\b', message):
        return alternative, None, []
    return (resolved[0] if resolved else focus or selected), None, []


def inventory_lookup(request, data, message, planned):
    """Resolve a named stock question against pharmacy SKUs and explicit catalog links."""
    if not planned and not (STOCK_LOOKUP.search(message) and LOCAL_INVENTORY.search(message)):
        return None
    stocks = Stock.objects.filter(pharmacy_id=request.user.pharmacy_id)
    names = stocks.order_by().values_list('medicine_id', 'medicine__name').distinct()
    compact = re.sub(r'(?<=\d)\s+(?=(?:mcg|mg|g|iu|ml)\b)', '', message)
    matches = set()
    for pk, name in names:
        label = re.sub(r'(?<=\d)\s+(?=(?:mcg|mg|g|iu|ml)\b)', '', name.casefold())
        if re.search(r'(?<!\w)' + re.escape(label) + r'(?!\w)', compact):
            matches.add(pk)
    products = [product for group in named_products(CatalogProduct.objects.filter(kind=data['kind']), message)
                for product in group]
    if (not products and data['substitution_scope'] and data.get('selected_key')
            and re.search(r'\b(?:it|this (?:medicine|product))\b', message)):
        products = list(CatalogProduct.objects.filter(kind=data['kind'], key=data['selected_key']))
    strengths = {re.sub(r'\s+', '', value) for value in re.findall(r'\b' + STRENGTH + r'(?!\w)', message)}
    if strengths:
        products = [product for product in products if re.sub(r'\s+', '', product.strength.casefold()) in strengths]
    links = {product.medicine_id for product in products if product.medicine_id}
    rows = list(with_availability(stocks.filter(medicine_id__in=links if products else matches)).order_by(
        'medicine__name', 'medicine_id',
    ).values_list('medicine__name', 'medicine_id', 'total_quantity', 'reserved_quantity').distinct()[:11])
    if rows:
        lines = [f'{name}: {sellable_quantity(total, reserved):,} units available to sell.'
                 for name, _, total, reserved in rows[:10]]
        if len(rows) > 10:
            lines.append('More matches exist. Specify a strength or exact product to narrow the results.')
        return 'In your pharmacy:\n' + '\n'.join(lines)
    if products and any(not product.medicine_id for product in products):
        brand = catalog_brand(products[0]).upper()
        return (f'Stock availability for {brand} is unknown. I found it in the catalog, but one or more '
                'matching packages lack an exact inventory link and I found no confirmed stock in your pharmacy.')
    if products or planned:
        if products and links:
            return 'The linked catalog packages have zero sellable stock in your pharmacy.'
        return 'I found no matching inventory record in your pharmacy. Check the exact product name or strength.'
    return None


def public_evidence(data, action):
    product = data['product']
    return {
        'product': product['name'], 'public_label_present': bool(product['label_url']),
        'priced': product['price'] is not None,
        'saved_matches': len(data.get('results', [])) if action != 'available' else None,
        'comparable_pair': bool(data.get('match')),
    }


def ingredient_text(product):
    return ', '.join(
        f"{re.sub(r'\bhcl\b', 'hydrochloride', item['name'], flags=re.I)} {item['amount']} {item['unit']}"
        for item in product['ingredients']
    )


def formulation_text(product):
    form = product['form'].lower()
    release = product['release'].lower()
    plain_form = form.removesuffix(', ' + release)
    formulation = f"{release.replace(' ', '-')} {plain_form}" if plain_form != form else f'{form} ({release})'
    return f"{product['route'].lower()} {formulation}"


def substitution_text(row):
    if not row.get('match'):
        return ('There is no current saved specification match for these packages. '
                'Substitutability remains unverified.')
    status = row.get('verification')
    if status == 'demo':
        return 'This is a synthetic demonstration comparison.'
    if status == 'verified':
        return 'The catalog records a reviewer-approved substitution in this direction. See the cited review evidence.'
    if status == 'rejected':
        return 'A reviewer rejected this substitution. See the recorded review for the evidence and decision.'
    return ('Substitutability is unverified. Matching package specifications alone do not establish therapeutic equivalence. '
            'A qualified pharmacist must review authoritative evidence for these exact products and this substitution direction, '
            'including evidence of therapeutic equivalence where applicable. The catalog has no current approval for this pair.')


def comparison_text(intent, data, style):
    base = data['product']
    if intent == 'substitution' and 'results' in data:
        approved = sum(item['verification'] == 'verified' for item in data['results'])
        missing = ', '.join(field.replace('_', ' ') for field in data.get('missing_fields', []))
        return (f"The catalog lists {approved} pharmacist-approved substitutions for {base['name']}. "
                + (f"Missing comparison evidence: {missing}. " if missing else '')
                + "A pharmacist must review product-specific evidence for each unverified candidate.")
    row = data if 'candidate' in data else next(iter(data.get('results', [])), None)
    if not row:
        if intent == 'substitution':
            return ('There is no current saved comparison for these packages. '
                    'A qualified pharmacist would need exact product specifications and authoritative substitution evidence.')
        if any('Release type' in reason for item in data.get('exclusions', []) for reason in item['reasons']):
            return (f"No saved candidate has confirmed savings for {base['name']}. "
                    "The candidates have published pack prices, but release type and formulation equivalence "
                    "remain unconfirmed for these packs.")
        return 'There is insufficient evidence for a lower-priced saved comparison.'
    candidate = row.get('candidate') or row['product']
    if (row.get('match') or {}).get('basis') == 'regulator_listing':
        return (f"{candidate['name']} is listed as a potential comparison. "
                f"{row['match']['reason']} {row['comparison_reason']}")
    sections = []
    if row['match'] and intent in ('price_reason', 'substitution', 'compare'):
        specs = (
            f"Both {base['name']} and {candidate['name']} list {ingredient_text(base)}. "
            f"The saved comparison matches them on formulation ({formulation_text(base)}) "
            f"and pack size ({base['pack_quantity']} {base['pack_unit']})."
        )
        sections.append(specs)
    comparison = row['comparison']
    if comparison:
        amount = Decimal(comparison['difference'])
        currency = comparison['currency']
        if comparison.get('basis') == 'unit':
            percentage = abs(Decimal(comparison['percent']))
            if amount:
                direction = 'less' if amount > 0 else 'more'
                change = f" {candidate['name']} costs {currency} {abs(amount):,.2f} {direction} per unit ({percentage:.2f}%)."
            elif percentage:
                change = ' The unit-price difference is below the displayed monetary precision.'
            else:
                change = ''
            explanation = (' The publication lists the prices without explaining the difference.'
                           if intent == 'price_reason' else '')
            return (
                f"{base['name']} contains {comparison['reference_quantity']} {comparison['unit']} per pack, while "
                f"{candidate['name']} contains {comparison['candidate_quantity']}. On the dated price snapshot, "
                f"the prices per unit are {currency} {comparison['reference_unit_price']} and "
                f"{currency} {comparison['candidate_unit_price']}, respectively."
                f"{change}{explanation} {substitution_text(row)}"
            )
        if intent in ('price_reason', 'compare'):
            basis = 'Simulated prices' if row['verification'] == 'demo' else f"Published prices ({base['price_date']})"
            sections.append(
                f"{basis}: {base['name']} is {currency} {Decimal(base['price']):,.2f} per pack and "
                f"{candidate['name']} is {currency} {Decimal(candidate['price']):,.2f} per pack."
            )
        if intent != 'substitution':
            if amount:
                wording = 'less' if amount > 0 else 'more'
                change = (
                    f"{candidate['name']} costs {currency} {abs(amount):,.2f} {wording} per pack "
                    f"({abs(Decimal(comparison['percent'])):.2f}%)."
                )
            else:
                change = 'The two pack prices are equal.'
            if intent in ('price_reason', 'compare'):
                sections[-1] += ' ' + change
            else:
                sections.append(change)
    elif intent != 'substitution':
        sections.append(row['comparison_reason'] or 'There is insufficient evidence to compare these prices.')
    if intent == 'price_reason':
        if row['verification'] == 'demo':
            sections.append('The price difference comes from the synthetic demonstration data.')
        elif comparison:
            sections.append(
                'The source documents the price difference. It gives no reason for it.' if style == 'context'
                else 'The price publication lists the pack prices but does not explain why they differ.'
            )
    if intent in ('price_reason', 'substitution') or (intent == 'compare' and style == 'context'):
        sections.append(substitution_text(row))
        if row['verification'] != 'demo':
            missing_labels = [item['name'] for item in (base, candidate) if not item['label_url']]
            if missing_labels:
                sections.append('The catalog has no product-specific clinical label for ' + ' or '.join(missing_labels) + '.')
    elif row['verification'] == 'unverified':
        sections.append('Substitutability is unverified.')
    elif row['verification'] in ('rejected', 'demo'):
        sections.append(substitution_text(row))
    return '\n\n'.join(sections)


SUBSTITUTION_SCOPE = 'I can help you find medicine alternatives available in your pharmacy.'
OUT_OF_SCOPE = ('That is outside what I can help with. I focus on medicines: finding alternatives, '
                'checking your stock and prices, and the evidence behind each option.')
UNKNOWN_MEDICINE = ('I couldn’t find that medicine in this catalog. Check the spelling or strength, '
                    'or search for it on the left.')
LOCAL_PLANNER_REASONS = {'missing_key', 'application_rate_limit', 'provider_rate_limit', 'provider_timeout',
                         'provider_error', 'tool_plan_invalid', 'tool_budget_exhausted'}
SUBSTITUTION_REQUEST = re.compile(r'\b(?:substitut\w*|alternatives?|replace|instead|similar|same ingredient|anything else|what can i offer)\b')
SUBSTITUTION_FOLLOWUP = re.compile(r'\b(?:how many|available|in stock|what can i offer)\b')
SUBSTITUTION_VIEWS = {'substitutions', 'substitution_prices', 'substitution_stock',
                      'substitution_approval', 'substitution_evidence', 'catalog_research'}


def pharmacy_alternatives(request, data, message, state, planned, view=None):
    demo = data['kind'] == 'demo'
    requested = SUBSTITUTION_REQUEST.search(message)
    pending_keys = state.get('pending_packages', [])
    selected = data.get('selected_key') or state.get('selected')
    strength_reply = re.fullmatch(r'(?:(?:what about|and) (?:the )?)?' + STRENGTH + r'[?!.]?', message)
    followup = bool(state.get('local_substitution') and (SUBSTITUTION_FOLLOWUP.search(message)
                    or strength_reply
                    or (data['substitution_scope'] and (STOCK_LOOKUP.search(message) or LOCAL_INVENTORY.search(message)
                                                       or re.search(r'\bsell\b', message))
                        and re.search(r'\b(?:which|those|one|alternatives?)\b', message))))
    if not (demo or planned or followup or pending_keys or requested and (data['substitution_scope'] or
            LOCAL_INVENTORY.search(message) or re.search(r'\binstead\b', message))):
        return None
    queryset = CatalogProduct.objects.filter(kind=data['kind'])
    groups = named_products(queryset, message)
    if data['substitution_scope'] and not groups:
        linked = queryset.filter(medicine_id__in=Stock.objects.filter(
            pharmacy_id=request.user.pharmacy_id,
        ).values('medicine_id')).select_related('medicine')
        exact = [p for p in linked if re.search(
            r'(?<!\w)' + re.escape(p.medicine.name.casefold()) + r'(?!\w)', message,
        )]
        if exact:
            groups = [exact]
    if not groups and strength_reply:
        if pending_keys:
            groups = [list(queryset.filter(key__in=pending_keys))]
        elif followup and selected:
            anchor = queryset.filter(key=selected).first()
            if anchor:
                groups = [[p for group in named_products(queryset, catalog_brand(anchor))
                           for p in group if catalog_brand(p) == catalog_brand(anchor)]]
    if demo and not groups and re.search(r'\badol\b', message):
        groups = [list(queryset.filter(key='demo-adol-beirut'))]
    discover = view == 'catalog_research' or not demo and (
        data['substitution_scope'] or view in SUBSTITUTION_VIEWS or state.get('discovery')
    )
    inventory_mode = data['substitution_scope'] and view != 'catalog_research'
    lookup_action = 'inventory_substitutions' if inventory_mode else 'substitutions' if discover else 'available'
    if not (planned or followup or pending_keys and groups or requested and (demo or data['substitution_scope'] or LOCAL_INVENTORY.search(message) or
            re.search(r'\binstead\b', message)) or demo and groups):
        return None
    if not (demo or planned or followup or groups or data['substitution_scope'] and (selected or requested)):
        return None
    products = [product for group in groups for product in group]
    strength = re.search(STRENGTH, message)
    if strength and products:
        match = re.sub(r'\s+', '', strength[0])
        products = [product for product in products if re.sub(r'\s+', '', product.strength.casefold()) == match]
        if not products:
            return Response({'answer': 'I found the brand, but no exact package with that strength.'})
    if not products and selected:
        if selected in pending_keys or followup or not requested or not re.search(r'\b(?:for|instead of)\s+\w+', message):
            products = list(queryset.filter(key=selected))
    if not products and strength and state.get('pending'):
        prior = named_products(queryset, normalize(state['pending']))
        match = re.sub(r'\s+', '', strength[0])
        products = [product for group in prior for product in group
                    if re.sub(r'\s+', '', product.strength.casefold()) == match]
    preferred = [product for product in products if product.key == selected]
    if preferred and len(groups) <= 1:
        products = preferred
    if not products:
        names = [catalog_brand(product) for product in queryset.only('name', 'strength')]
        suggestions = brand_suggestions(message, names)
        if suggestions:
            choices = [product for product in queryset.only('name', 'strength', 'key', 'pack_quantity', 'pack_unit', 'form')
                       if catalog_brand(product) in suggestions][:15]
            return Response({
                'answer': f"Did you mean {', '.join(name.upper() for name in suggestions)}? Tell me the strength or choose the exact package.",
                'choices': [{'key': p.key, 'name': p.name, 'strength': p.strength, 'form': p.form,
                             'pack_quantity': p.pack_quantity, 'pack_unit': p.pack_unit} for p in choices],
                'context': {'selected_key': ''},
                'conversation': seal(request, data['kind'], pending_packages=[p.key for p in choices], discovery=True),
            })
        return Response({'answer': 'Which medicine would you like me to find alternatives for?'})
    if len(products) > 1:
        if discover or inventory_mode:
            rows = [catalog_data(package, lookup_action, request.user.pharmacy_id)
                    for package in products[:10]]
            summaries = []
            for row in rows:
                package = row['product']
                matches = [item for item in row['results'] if item['category'] != 'packaging']
                stocked = sum(bool(item['product']['available_to_sell']) for item in matches)
                packaging = len(row['results']) - len(matches)
                label = f"{package['strength']}, {package['pack_quantity']} {package['pack_unit']}".strip(', ')
                if len(groups) > 1:
                    label = f"{package['name']} {label}"
                kind = 'inventory' if inventory_mode else 'documented'
                line = f'{label} · {len(matches)} {kind} candidates, {stocked} with confirmed stock'
                if packaging:
                    line += f', {packaging} packaging options'
                summaries.append(line + '.')
            return Response({'answer': 'Which strength or package did you mean?\n\n' + '\n'.join(summaries),
                             'tools': ['catalog', 'inventory'],
                             'choices': [row['product'] for row in rows],
                             'context': {'selected_key': ''},
                             'conversation': seal(request, data['kind'], pending=data['message'],
                                                  pending_packages=[row['product']['key'] for row in rows], discovery=True)})
        keys = [product.pk for product in products]
        packages = queryset.filter(pk__in=keys, comparison_candidates__active=True).distinct().order_by('key')[:10]
        summaries = []
        for package in packages:
            result = catalog_data(package, 'available', request.user.pharmacy_id)
            if result['results'] or any('stock_status' in row for row in result['exclusions']):
                label = f'{package.name}, {package.strength}, {package.pack_quantity} {package.pack_unit}'
                summaries.append(f'{label}\n{answer_text("local_alternatives", result, "direct")}')
        answer = '\n\n'.join(summaries) or 'No current documented alternatives were found for the matching packages.'
        return Response({'answer': answer, 'tools': ['catalog', 'inventory']})
    product = products[0]
    result = catalog_data(product, lookup_action, request.user.pharmacy_id)
    style = 'direct'
    if planned and getattr(request, 'provider_reason', None) == 'lookup':
        style = presentation(['local_alternatives'], {
            'synthetic_demo': demo, 'has_sellable_candidates': any(
                row['product']['available_to_sell'] for row in result['results']
            ),
            'original_unavailable': result['product']['available_to_sell'] == 0,
        })['style']
    answer = substitution_summary(result, view, style) if discover or inventory_mode else answer_text('local_alternatives', result, style)
    reference = OPTION_REFERENCE.search(message)
    if (discover or inventory_mode) and reference and not groups and state.get('selected') == product.key:
        index = ORDINALS[reference[1]]
        prior_options = state.get('options', [])
        choice = next((row['product'] for row in result['results']
                       if index < len(prior_options) and row['product']['key'] == prior_options[index]), None)
        if choice:
            inventory = choice['inventory']
            stock = inventory['sellable_quantity']
            status = ('is confirmed not carried' if inventory['status'] == 'not_carried' else
                      'has unknown stock availability' if stock is None else f'has {stock} sellable packs')
            answer = f"{choice['name']} {choice['strength']} ({choice['pack_quantity']} {choice['pack_unit']}) {status}.\n\n{answer}"
    if followup and not discover and not inventory_mode and not groups and result['results']:
        answer = answer.split('\n\n', 1)[-1] if not demo else answer
    options = [row['product']['key'] for row in result['results'][:10]]
    context = {'selected_key': product.key, 'alternative_key': options[0] if len(options) == 1 else '',
               'focused_key': product.key}
    return Response({
        'answer': answer, 'action': 'catalog_research' if view == 'catalog_research' else lookup_action, 'result': result,
        'tools': ['catalog', 'inventory'],
        'selected_key': product.key, 'context': context,
        'conversation': seal(request, data['kind'], selected=product.key, options=options,
                             local_substitution=True, discovery=bool(discover or inventory_mode), recap=answer[:1300]),
    })


def substitution_summary(result, view, style='direct'):
    product = result['product']
    label = f"{product['name']} {product['strength']} ({product['pack_quantity'] or 'unknown'} {product['pack_unit'] or 'pack units'})"
    quantity = product['available_to_sell']
    stock = ('stock availability is unknown because no exact SKU is linked' if quantity is None else
             f'{quantity} sellable packs in your pharmacy' if quantity else 'out of sellable stock in your pharmacy')
    if product['inventory']['status'] == 'not_carried':
        stock = 'your pharmacy has confirmed it does not carry this package'
    rows = [row for row in result['results'] if row['category'] != 'packaging']
    leads = sum(row['category'] == 'regulator_lead' for row in rows)
    stocked = [row for row in rows if row['product']['available_to_sell']]
    approved = [row for row in rows if row['verification'] == 'verified']
    packaging = sum(row['category'] == 'packaging' for row in result['results'])
    count = f'{len(rows)} comparison candidates, {len(stocked)} with confirmed stock, {len(approved)} pharmacist-approved.'
    if leads:
        count += f' {leads} regulator-listed leads. Release or formulation equivalence remains unverified.'
    if stocked:
        item = stocked[0]['product']
        count += f" {item['name']} {item['strength']} has {item['available_to_sell']} sellable packs."
    if packaging:
        count += f' {packaging} same-product packaging options shown separately.'
    if result['candidate_count'] > len(result['results']):
        count += f" Showing {len(result['results'])} of {result['candidate_count']} documented options."
    if view == 'substitution_prices':
        reference_inventory = product['inventory']
        pos_currency = reference_inventory['pos_currency']
        pos_options = [
            row['product'] for row in stocked
            if row['match']['basis'] == 'pack' and row['product']['inventory']['pos_price']
            and row['product']['inventory']['pos_currency'] == pos_currency
        ]
        if reference_inventory['pos_price'] and pos_options:
            lowest_pos = min(Decimal(option['inventory']['pos_price']) for option in pos_options)
            names = ', '.join(option['name'] for option in pos_options
                              if Decimal(option['inventory']['pos_price']) == lowest_pos)
            savings = Decimal(reference_inventory['pos_price']) - lowest_pos
            count += f' Lowest matched-pack pharmacy POS price: {names}, {pos_currency} {lowest_pos} per inventory unit.'
            if savings > 0:
                count += f' That is {pos_currency} {savings} less per inventory unit.'
        for basis in ('pack', 'unit'):
            comparable = [row for row in stocked if row['comparison'] and
                          row['comparison'].get('basis', 'pack') == basis]
            if not comparable:
                continue
            def amount(row):
                price = Decimal(row['product']['price'])
                return price / row['product']['pack_quantity'] if basis == 'unit' else price
            lowest = min(amount(row) for row in comparable)
            leaders = [row for row in comparable if amount(row) == lowest]
            first = leaders[0]['comparison']
            names = ', '.join(row['product']['name'] for row in leaders)
            price = first['candidate_unit_price'] if basis == 'unit' else leaders[0]['product']['price']
            unit = ('one ' + first['unit'].rstrip('s')) if basis == 'unit' else 'comparable pack'
            count += f" Lowest comparable published price per {unit}: {names}, {first['currency']} {price}."
        if not any(row['comparison'] for row in stocked):
            count += ' No confirmed in-stock candidate has a comparable published price.'
    if view == 'substitution_approval' and not approved:
        count += ' Clinical interchangeability has not been established. Pharmacist review is required.'
    if view == 'substitution_evidence':
        reasons = list(dict.fromkeys(row['match']['reason'] for row in rows))
        if reasons:
            count += '\n\nWhy these products were identified: ' + ' '.join(reasons[:3])
            count += ' Check the exact package codes and source documents in the evidence details.'
    if result['missing_fields']:
        count += ' Missing comparison evidence: ' + ', '.join(
            field.replace('_', ' ') for field in result['missing_fields']) + '.'
    if product['kind'] == 'demo':
        count += ' Fictional demonstration only.'
    if view == 'catalog_research':
        return f'Catalog research for {label}. {count}'
    if not stocked:
        return f'No evidence-supported potential alternative has confirmed sellable stock in your pharmacy.\n\n{label}: {stock}. {count}'
    return f'{count}\n\n{label}: {stock}.' if style == 'context' else f'{label}: {stock}. {count}'


def money_text(inventory):
    if not inventory.get('pos_price'):
        return ''
    return f"{inventory.get('pos_currency') or ''} {inventory['pos_price']}".strip()


def lead_sentence(result, view):
    """One plain sentence that answers the question first; the detailed summary follows it."""
    product = result['product']
    rows = [row for row in result.get('results', []) if row['category'] != 'packaging']
    quantity = product.get('available_to_sell')
    have = (f"{product['name']} has {quantity} sellable packs" if quantity else
            f"{product['name']} has no sellable stock" if quantity == 0 else
            f"{product['name']}'s stock is unknown (it is not linked to an inventory item)")
    stocked = sorted((row for row in rows if row['product']['available_to_sell']),
                     key=lambda row: (row['verification'] != 'verified', -row['product']['available_to_sell']))
    approved = [row for row in rows if row['verification'] == 'verified']
    if view == 'substitution_prices':
        priced = [row for row in stocked if row['product']['inventory'].get('pos_price')
                  and row['product']['inventory'].get('pos_currency') == product['inventory'].get('pos_currency')]
        if not priced:
            return 'None of the in-stock alternatives has a comparable price in your pharmacy.'
        cheapest = min(priced, key=lambda row: Decimal(row['product']['inventory']['pos_price']))
        sentence = (f"{cheapest['product']['name']} is the cheapest in-stock option at "
                    f"{money_text(cheapest['product']['inventory'])}")
        if product['inventory'].get('pos_price'):
            sentence += f", compared with {money_text(product['inventory'])} for {product['name']}"
        return sentence + '.'
    if view == 'substitution_approval':
        if approved:
            return f"{len(approved)} of these options has a recorded pharmacist approval."
        return 'No. None of these options has a recorded pharmacist approval, so a pharmacist must review it first.'
    if view == 'substitution_evidence':
        return (f"They were identified because their documented details match {product['name']}. "
                'A match is not a clinical approval.')
    if not rows:
        return f"{have}, and I found no documented alternative for it."
    if not stocked:
        return f"{have}. I found {len(rows)} documented alternatives, but none has sellable stock in your pharmacy."
    listed = ', '.join(
        f"{row['product']['name']} ({row['product']['available_to_sell']} packs"
        + (f", {money_text(row['product']['inventory'])}" if money_text(row['product']['inventory']) else '') + ')'
        for row in stocked[:3])
    review = (' None has a recorded pharmacist approval, so review before substituting.' if not approved else '')
    return f"{have}. In stock now: {listed}.{review}"


def answer_text(intent, data, style):
    product = data['product']
    if intent in COMPARATIVE:
        return comparison_text(intent, data, style)
    if intent == 'local_alternatives':
        if product['kind'] == 'demo':
            name = product['name']
            quantity = product['available_to_sell']
            lead = (f'{name} is unavailable at your pharmacy.' if quantity == 0 else
                    f'{name} has {quantity} packs available at your pharmacy.' if quantity is not None else
                    f'Stock availability for {name} is unknown.')
            candidates = [f"{row['product']['name']} has {row['product']['available_to_sell']} "
                          f"{'pack' if row['product']['available_to_sell'] == 1 else 'packs'} available."
                          for row in data['results'][:5]]
            if not candidates:
                candidates = [
                    f"{row['name']} has {'unknown stock availability' if row['stock_status'] == 'unknown' else 'zero sellable packs'}."
                    for row in data['exclusions'][:10] if 'stock_status' in row
                ] or ['No documented alternative was found.']
            if style == 'context' and data['results']:
                candidates[0] = 'At your pharmacy, ' + candidates[0]
            return ' '.join([lead, *candidates, 'This is a simulated substitution for the university demo.'])
        label = f"{product['name']} {product['strength']}".strip()
        if product['available_to_sell'] is None:
            lead = f"I can’t confirm stock for {label}. This package has no verified inventory link."
        elif product['available_to_sell'] == 0:
            lead = f"{label} has no sellable stock at your pharmacy."
        else:
            lead = f"{label} has {product['available_to_sell']} units available to sell at your pharmacy."
        rows = data['results']
        if not rows:
            candidates = [item for item in data['exclusions'] if 'stock_status' in item]
            if not candidates:
                return lead + ' There are no current eligible comparison records for this exact package.'
            lines = [f"{item['name']} {item['strength']} ({item['pack_quantity']} {item['pack_unit']})"
                     f" — stock: {item['stock_status']}; review: {item['verification']}."
                     for item in candidates[:10]]
            return lead + ' I found no documented candidates with confirmed available stock. Catalog matches:\n' + '\n'.join(lines)
        lines = []
        for row in rows[:5]:
            item = row['product']
            status = ('Synthetic demo' if item['kind'] == 'demo' else
                      'Pharmacist-approved substitution' if row['verification'] == 'verified' else
                      'Unverified comparison candidate, pharmacist review required')
            quantity = item['available_to_sell']
            lines.append(f"{item['name']} {item['strength']} ({item['pack_quantity']} {item['pack_unit']}) "
                         f"— {quantity} available. {status}.")
        candidates = '\n'.join(lines) + ('\nMore results are shown below.' if len(rows) > 5 else '')
        return (candidates + '\n\n' + lead) if style == 'context' else (lead + '\n\n' + candidates)
    if intent == 'alternatives':
        if not data['results']:
            fields = ', '.join('release type' if field == 'release' else field.replace('_', ' ')
                               for field in data['missing_fields'])
            return (f"I found no documented comparison candidates for {product['name']} {product['strength']}. "
                    + (f"The catalog is missing: {fields}." if fields
                       else "There is no saved comparison that meets the evidence requirements.")
                    + (' See the exclusion reasons below.' if data['exclusions'] else ''))
        approved = sum(row['verification'] == 'verified' for row in data['results'])
        if product['kind'] == 'demo':
            return f"{product['name']} has {len(data['results'])} synthetic comparison results below."
        return (f"{product['name']} has {approved} pharmacist-approved substitutions and "
                f"{len(data['results']) - approved} potentially comparable packages requiring review. "
                "See the exact packs, evidence and remaining limitations below.")
    lead = f"For {product['name']}, here’s what the catalog records. " if style == 'context' else ''
    if intent == 'uses':
        answer = product['uses'] or 'A sourced use is unavailable for this package.'
    elif intent == 'ingredients':
        ingredients = ingredient_text(product)
        answer = f"{product['name']} lists {ingredients}." if ingredients else 'Ingredient information is unavailable.'
    elif intent == 'warnings':
        answer = (f"Side effects: {product['side_effects'] or 'Unavailable.'} "
                  f"Warnings: {product['warnings'] or 'Unavailable.'}")
    elif intent == 'available':
        stock_product = data.get('candidate') or product
        if stock_product['kind'] == 'demo' and not stock_product['inventory_linked']:
            quantity = stock_product['simulated_available']
            answer = f'Simulated sellable quantity: {quantity}.' if quantity is not None else 'Simulated quantity is unknown.'
        elif not stock_product['inventory_linked']:
            answer = f"Availability for {stock_product['name']} is unknown because this package has no confirmed inventory link."
        else:
            answer = f"{stock_product['available_to_sell']} units of {stock_product['name']} are available to sell in your pharmacy."
        if data.get('results'):
            answer += ' Matching available packages are listed below.'
    else:
        answer = product['description'] or 'A sourced description is unavailable for this package.'
    return lead + answer


def grounded_response(request, data, turn, state):
    outcome, items = turn['outcome'], turn['items']
    payload = {'engine': 'gemini' if turn['model'] else 'catalog', 'model': turn['model'],
               'provider_reason': request.provider_reason, 'provider_trace': request.provider_trace,
               'tool_trace': turn['trace']}
    notice = turn.get('notice', '')
    if outcome == 'answer_text':
        payload['answer'] = turn['answer']
        return Response(payload)
    if outcome in ('scope', 'greeting'):
        payload['answer'] = OUT_OF_SCOPE if outcome == 'scope' else 'Hello. How can I help with medicine alternatives?'
        return Response(payload)
    if outcome in ('identity', 'clarify'):
        choices = items[0][2]['choices']
        payload.update(
            answer=' '.join(filter(None, [notice, 'Which exact medicine or strength did you mean?' if choices else
                                          UNKNOWN_MEDICINE])),
            **({'choices': choices, 'context': {'selected_key': ''}} if choices else {}),
            conversation=seal(request, data['kind'], pending_packages=[row['key'] for row in choices], discovery=True),
        )
        return Response(payload)
    rendered = []
    for name, args, _, result in items:
        focus = args['focus']
        if name == 'find_alternatives':
            intent = {'price': 'substitution_prices', 'evidence': 'substitution_evidence',
                      'approval': 'substitution_approval'}.get(focus)
            action = 'inventory_substitutions' if args['scope'] == 'inventory' else 'catalog_research'
            answer = substitution_summary(result, intent if action == 'inventory_substitutions' else action)
            if action == 'inventory_substitutions':
                answer = lead_sentence(result, intent) + '\n\n' + answer
        elif name == 'compare_packages':
            action = 'compare'
            answer = comparison_text({'price': 'compare', 'approval': 'substitution', 'evidence': 'compare'}[focus],
                                     result, 'direct')
            if focus == 'approval' and result.get('candidate'):
                approved = result.get('verification') == 'verified'
                answer = (f"{'Yes' if approved else 'No'}. {result['candidate']['name']} "
                          f"{'has' if approved else 'has no'} recorded pharmacist approval as a substitute for "
                          f"{result['product']['name']}.\n\n" + answer)
        else:
            action = 'available' if focus == 'stock' else focus
            if focus == 'stock':
                item = result['product']
                inventory = item['inventory']
                status = inventory['status']
                label = f"{item['name']} {item['strength']}".strip()
                answer = {
                    'in_stock': f"{label} has {inventory['sellable_quantity']} sellable units in your pharmacy.",
                    'out_of_stock': f'{label} has zero sellable stock in your pharmacy.',
                    'not_carried': f'{label} is confirmed not carried in your pharmacy.',
                    'unknown': f'Stock availability for {label} is unknown because no exact SKU is linked.',
                }[status]
            else:
                answer = answer_text(action, result, 'direct')
        rendered.append((name, action, result, answer))
    anchor = next((item for item in rendered if item[0] == 'find_alternatives'), rendered[0])
    _, action, result, _ = anchor
    selected = result['product']['key']
    focused = selected
    if anchor[0] == 'inspect_product' and selected in state.get('options', []) and state.get('selected'):
        selected = state['selected']
    options = [row['product']['key'] for row in result.get('results', [])[:12]]
    if not options and state.get('selected') == selected:
        options = state.get('options', [])[:12]
    if not options and result.get('candidate'):
        options = [result['candidate']['key']]
    answer = '\n\n'.join(dict.fromkeys(item[3] for item in rendered))
    if notice:
        answer = f'{notice}\n\n{answer}'
    if not turn['model'] and not turn.get('local'):
        answer = 'The lookup ended before Gemini could finish. Here are the facts Django verified.\n\n' + answer
    payload.update(answer=answer, action=action, result=result, selected_key=selected,
                   tools=list(dict.fromkeys(item[0] for item in rendered)),
                   context={'selected_key': selected, 'focused_key': focused},
                   conversation=seal(request, data['kind'], selected=selected, focused=focused, options=options,
                                     local_substitution=bool(options or anchor[0] == 'find_alternatives'),
                                     discovery=True, recap=answer[:1300]))
    return Response(payload)


@api_view(['POST'])
@permission_classes([IsPharmacyStaff])
def assistant_chat(request):
    payload = ChatInput(data=request.data)
    payload.is_valid(raise_exception=True)
    data = payload.validated_data
    recent = []
    if data.get('conversation_id'):
        saved = get_object_or_404(scoped(request), pk=data['conversation_id'])
        recent = [redact_text(item['text'])[:160] for item in saved.state.get('messages', [])[-12:]
                  if isinstance(item, dict) and item.get('user') is True and isinstance(item.get('text'), str)
                  and item['text'] != data['message']][-3:]
        if not unseal(request, data):
            stored = refreshed_context(saved.state, request)
            if not data.get('selected_key') or data.get('selected_key') == stored.get('selected_key'):
                data.update({key: value for key, value in stored.items()
                             if key in ('conversation', 'selected_key', 'alternative_key', 'focused_key')})
    state = unseal(request, data)
    allowed = {name: views for name, views in TOOL_VIEWS.items()
               if name not in OWNER_TOOLS or request.user.role == 'owner'}
    allowed['ranking'] = tuple(view for view in VIEWS
                               if request.user.role == 'owner' or view.rsplit('_', 1)[0] not in OWNER_METRICS)
    if data['substitution_scope']:
        allowed = {'inventory': ('medicine availability',)}
    context = {key: state[key] for key in (
        'selected', 'alternative', 'focused', 'operations', 'choices', 'options', 'cheaper', 'dialogue', 'ranking',
        'pending_packages',
    ) if key in state}
    if recent:
        context['recent_questions'] = recent
    context['catalog_kind'] = data['kind']
    context['substitution_scope'] = data['substitution_scope']
    if state.get('local_substitution'):
        context['local_substitution'] = True
    if data.get('selected_key'):
        # The browser-selected package is used locally. Only a matching catalog key goes to the provider.
        key = CatalogProduct.objects.filter(kind=data['kind'], key=data['selected_key']).values_list('key', flat=True).first()
        if key:
            context['selected'] = key
    permitted = ChatThrottle().allow_request(request, assistant_chat)
    if data['grounded_tools'] and data['substitution_scope']:
        explicit = [p for group in named_products(
            CatalogProduct.objects.filter(kind=data['kind']), normalize(data['message']),
        ) for p in group]
        mentioned_strengths = PACKAGE_STRENGTH.findall(normalize(data['message']))
        if len(mentioned_strengths) == 1 and explicit:
            expected = re.sub(r'\s+', '', mentioned_strengths[0])
            # A single strength can disambiguate one brand. Multi-product requests keep both identities.
            if len({catalog_brand(p) for p in explicit}) == 1:
                context['explicit_strength'] = expected
                explicit = [p for p in explicit if re.sub(r'\s+', '', p.strength.casefold()) == expected]
        context['explicit_packages'] = [p.key for p in explicit[:15]]
        turn = run_reasoning(request, data, context, permitted)
        if not turn and getattr(request, 'provider_reason', None) in LOCAL_PLANNER_REASONS:
            # Gemini could not plan this turn: choose the same validated tools locally.
            turn = plan_locally(request, data, context)
            if turn:
                # Keep Gemini's rejected steps visible next to the local plan that answered.
                turn['trace'] = getattr(request, 'reasoning_trace', []) + turn['trace']
        if turn:
            return grounded_response(request, data, turn, state)
        plan = None
    else:
        plan = primary_turn(request, data['message'], context, allowed, permitted)
    message = normalize(data['message'])
    advice_text = message
    if data['substitution_scope'] and SUBSTITUTION_REQUEST.search(message):
        advice_text = re.sub(r'\bcan (?:i|we) use\b', '', advice_text)
    rejected_scope = ADVICE.search(advice_text) or re.search(
        r'\b(?:another|other|all|every|different) pharmac(?:y|ies)\b|\bpharmacy\s+(?:id\s*)?#?\d+\b|'
        r'\b(?:sql|policy numbers?|daman (?:numbers?|ids?))\b', message,
    )
    local_tools, _ = operation_request(message)
    used = False
    requested = requested_view(message)
    if requested == 'selling_price_asc' and state.get('ranking', '').startswith('catalog_price_') and re.fullmatch(
        r"(?:what.s|which is|and) (?:the )?cheapest[?.!]?", message,
    ):
        requested = 'catalog_price_asc'
    proposed = plan['view'] if plan and plan.get('tool') == 'ranking' else None
    comparison_scope = re.search(r'\b(?:substitutes?|alternatives?|comparables?|therapeutic equivalence)\b', message) or (
        state.get('options') and re.search(r'\b(?:which one|that one|among these)\b.*\b(?:cheaper|cheapest|price)\b', message)
    )
    ranking = (requested or proposed) if not comparison_scope and not data['substitution_scope'] else None
    required_tool = None
    if not requested and not comparison_scope:
        if re.search(r'\b(?:revenue|earn\w*|sales total)\b', message) and re.search(r'\b(?:how much|today|yesterday|last|this)\b', message):
            required_tool = 'sales'
        elif re.search(r'\b(?:about to expire|expir\w* soon|earliest expiry)\b', message):
            required_tool = 'expiry'
    if required_tool:
        ranking = None
    needs_catalog = bool(general_reference(message) or (state.get('options') and OPTION_REFERENCE.search(message)) or (context.get('selected') and re.search(
        r'\b(?:substitut\w*|alternatives?|comparable|strength|available|ingredients?|warnings?)\b', message
    )))
    view = plan.get('view') if plan else None
    local_alternatives = view == 'local_alternatives' or bool(
        (comparison_scope or re.search(r'\b(?:instead|what else (?:can|could))\b', message))
        and LOCAL_INVENTORY.search(message)
        and named_products(CatalogProduct.objects.filter(kind=data['kind']), message)
    )
    overview, filters = overview_request(message, data.get('selected_key')) if comparison_scope and not local_alternatives else ([], {})
    stocked_comparisons = overview == ['stocked_comparisons'] or (
        view == 'stocked_comparisons' and bool(LOCAL_INVENTORY.search(message)) and bool(comparison_scope)
    )
    stock_answer = None
    if (not rejected_scope and not local_alternatives and not requested and not comparison_scope and not required_tool
            and not set(local_tools) - {'inventory'} and not PRICE.search(message)):
        stock_answer = inventory_lookup(request, data, message, view == 'medicine availability')
    if data['substitution_scope'] and (getattr(request, 'provider_reason', None) == 'privacy_guard' or
            required_tool or set(local_tools) - {'inventory'} or
            requested and view not in SUBSTITUTION_VIEWS and not state.get('discovery') and not comparison_scope):
        rejected_scope = True
    lookup_view = view
    if data['substitution_scope'] and not rejected_scope:
        catalog_requested = re.search(r'\bcatalog\b', message) and re.search(r'\b(?:research|leads|comparisons)\b', message)
        if catalog_requested:
            lookup_view = 'catalog_research'
        elif lookup_view == 'catalog_research':
            lookup_view = 'substitutions'
    if (lookup_view in SUBSTITUTION_VIEWS and lookup_view not in ('substitution_prices', 'catalog_research')
            and re.search(r'\b(?:why|evidence|basis)\b', message) and not PRICE.search(message)):
        lookup_view = 'substitution_evidence'
    if (not plan and lookup_view != 'catalog_research' and data['substitution_scope']
            and state.get('discovery') and state.get('selected')):
        if PRICE.search(message):
            lookup_view = 'substitution_prices'
        elif re.search(r'\b(?:why|evidence|difference)\b', message):
            lookup_view = 'substitution_evidence'
        elif re.search(r'\b(?:this|that|it|these|those|one|out)\b', message) and re.search(
            r'\b(?:like|similar|same|other|else|instead|replace|stock|have)\b', message,
        ):
            lookup_view = 'substitution_stock' if STOCK_LOOKUP.search(message) else 'substitutions'
    substitution = None if rejected_scope else pharmacy_alternatives(
        request, data, message, state, lookup_view in SUBSTITUTION_VIEWS or view == 'local_alternatives'
        or (data['kind'] == 'demo' or data['substitution_scope']) and view == 'alternatives'
        and not overview, lookup_view,
    )
    if substitution is not None:
        response = substitution
        used = view in SUBSTITUTION_VIEWS or view in ('local_alternatives', 'alternatives')
    elif local_alternatives and not rejected_scope:
        response = local_chat(request, data, 'local_alternatives')
        used = view == 'local_alternatives'
    elif data['kind'] == 'demo':
        preserved = {key: state[key] for key in ('selected', 'local_substitution', 'options', 'recap') if key in state}
        social = social_reply(message)
        used = bool(social and plan and plan['action'] == 'dialogue')
        response = Response({'answer': plan['answer'] if used else social or SUBSTITUTION_SCOPE,
                             'conversation': seal(request, data['kind'], **preserved)})
    elif view == 'out_of_scope' and not rejected_scope and not (local_tools or needs_catalog or comparison_scope or requested):
        response = Response({'answer': SUBSTITUTION_SCOPE})
        used = True
    elif stocked_comparisons and not rejected_scope:
        response = overview_response(data, ['stocked_comparisons'], filters, request)
        used = view == 'stocked_comparisons'
    elif stock_answer is not None:
        preserved = {key: state[key] for key in ('selected', 'alternative', 'focused', 'options', 'cheaper',
                                                  'local_substitution', 'discovery') if key in state}
        stock_context = {}
        if data['substitution_scope']:
            packages = [product for group in named_products(CatalogProduct.objects.filter(kind=data['kind']), message)
                        for product in group]
            strength = re.search(STRENGTH, message)
            if strength:
                match = re.sub(r'\s+', '', strength[0])
                packages = [product for product in packages if re.sub(r'\s+', '', product.strength.casefold()) == match]
            if len(packages) == 1:
                key = packages[0].key
                stock_data = catalog_data(packages[0], 'details', request.user.pharmacy_id)
                if stock_data['product']['inventory']['status'] == 'not_carried':
                    stock_answer = f"{packages[0].name} is confirmed not carried at your pharmacy."
                if preserved.get('selected') != key:
                    preserved = {'selected': key, 'focused': key}
                stock_context = {'selected_key': key, 'context': {'selected_key': key},
                                 'action': 'details', 'result': stock_data}
        response = Response({'engine': 'catalog', 'answer': stock_answer, 'tools': ['inventory'], **stock_context,
                             'conversation': seal(request, data['kind'], recap=stock_answer[:1300], **preserved)})
        used = view == 'medicine availability'
    elif data['substitution_scope'] and (rejected_scope or view == 'out_of_scope' or
            plan and plan.get('tool') == 'inventory'):
        response = Response({'answer': SUBSTITUTION_SCOPE})
    elif ranking and not rejected_scope:
        answer, rows = execute_ranking(request, ranking, message)
        response = Response({'engine': 'catalog', 'answer': answer, 'tools': ['ranking'],
                             'ranking': {'view': ranking, 'rows': rows},
                             'conversation': seal(request, data['kind'], ranking=ranking, recap=answer[:1300])})
        used = proposed == ranking
    elif required_tool and not rejected_scope:
        answer = (retrieve_operation(required_tool, request, message) if required_tool in allowed
                  else 'This lookup requires the pharmacy owner role.')
        response = Response({'engine': 'catalog', 'answer': answer, 'tools': [required_tool] if required_tool in allowed else [],
                             'conversation': seal(request, data['kind'], operations=[required_tool], recap=answer[:1300])})
        used = bool(plan and plan.get('tool') == required_tool and required_tool in allowed)
    elif plan and not rejected_scope and not local_tools and not needs_catalog and plan['action'] == 'dialogue':
        preserved = {key: state[key] for key in (
            'selected', 'alternative', 'focused', 'operations', 'choices', 'pending', 'options', 'cheaper', 'recap', 'overview',
            'local_substitution', 'discovery',
            'pending_packages',
        ) if key in state}
        response = Response({'answer': plan['answer'],
                             'conversation': seal(request, data['kind'], dialogue=plan['answer'][:240], **preserved)})
        used = True
    elif plan and not rejected_scope and plan.get('tool') in allowed and plan['tool'] != 'ranking' and not PRICE.search(message) and not (
        context.get('selected') and plan['tool'] == 'inventory'
        and re.search(r'\b(?:it|that medicine|this medicine)\b', message)
        and not re.search(r'\b(?:how many|total|reservations?)\b', message)
    ):
        tool = plan['tool']
        view = plan['view']
        query = message if tool in local_tools else view
        # Preserve explicit date/status arguments, and apply low-stock/expiry selection for paraphrases.
        if tool in ('inventory', 'expiry'):
            query = f'{query} {view}'
        answer = retrieve_operation(tool, request, query)
        response = Response({'answer': answer, 'tools': [tool],
                             'conversation': seal(request, data['kind'], operations=[tool], recap=answer[:1300], **{
                                 key: state[key] for key in ('selected', 'alternative', 'focused', 'options', 'cheaper')
                                 if key in state
                             })})
        used = True
    else:
        response = local_chat(request, data, plan.get('view') if plan and plan.get('tool') == 'catalog' else None)
        used = bool(plan and plan['action'] == 'lookup' and not rejected_scope and any(
            field in response.data for field in ('result', 'overview', 'tools', 'choices', 'conversation', 'reference')
        ))
    if getattr(request, 'primary_managed', False):
        response.data['engine'] = 'gemini' if used else 'catalog'
        response.data['model'] = plan['model'] if used else None
        response.data['provider_trace'] = request.provider_trace
        if data['grounded_tools']:
            response.data['tool_trace'] = getattr(request, 'reasoning_trace', [])
        response.data['provider_reason'] = ('ranking_plan_corrected' if ranking and stock_answer is None and not rejected_scope and plan and not used
                                           else 'inventory_scope_corrected' if (stock_answer is not None or stocked_comparisons) and plan and not used
                                           else 'operation_plan_corrected' if required_tool and not rejected_scope and plan and not used
                                           else request.provider_reason if not plan or used else 'server_safety_or_no_result')
        provider_logger.info('turn=%s outcome=%s reason=%s', request.provider_trace,
                             'served_with_gemini' if used else 'served_locally', response.data['provider_reason'])
        if response.data.get('answer') == UNSUPPORTED and not ADVICE.search(message):
            response.data['answer'] = ('I can help with catalog medicines and authorized pharmacy records.'
                                       if plan else 'Gemini is unavailable for this turn. I can still look up catalog '
                                       'medicines and authorized pharmacy records.')
            if data['grounded_tools'] and request.provider_reason in ('tool_plan_invalid', 'tool_budget_exhausted'):
                response.data['answer'] = 'I couldn’t complete a valid database lookup for that request. Please give the exact package or the information you want checked.'
    return response


def local_chat(request, data, catalog_intent=None):
    message = normalize(data['message'])
    queryset = CatalogProduct.objects.filter(kind=data['kind'])
    conversation = unseal(request, data)
    social = social_reply(message)
    if social:
        answer, engine, model = (small_talk(message, social) if legacy_provider_allowed(request)
                                 else (social, 'catalog', None))
        return Response({'engine': engine, 'model': model, 'answer': answer})
    if REPHRASE.fullmatch(message):
        return Response({'engine': 'catalog', 'answer': conversation.get('recap') or 'What would you like me to explain?'})
    if conversation.get('overview') and re.search(r'\b(?:what|which) strengths?\b', message):
        return Response({'engine': 'catalog', 'answer': conversation['overview']})
    if re.search(r'\b(?:credentials?|api[_ -]?keys?|passwords?|sql|policy numbers?|daman (?:numbers?|ids?)|patient names|customer phones?)\b', message):
        return Response({'engine': 'catalog', 'answer': 'I can help with authorized pharmacy summaries and public catalog information.'})
    if re.search(r'\b(?:almost finished|low on stock|medicines are low|low.stock ones)\b', message):
        message += ' low stock'
    if re.search(r'\bhow many (?:medicines|medications)\b.*\b(?:have|got|inventory)\b', message):
        message += ' inventory'
    if re.search(r'\bsell\b.*\byesterday\b', message):
        message += ' sales'
    message = resume_message(message, conversation, data, queryset)
    if ADVICE.search(message):
        return Response({'engine': 'catalog', 'answer': UNSUPPORTED})
    reference = general_reference(message) if data['kind'] == 'sourced' else None
    if reference:
        return Response({'engine': 'catalog', 'answer': reference['summary'], 'reference': reference})
    if re.search(r'\b(?:another|other|all|every|different) pharmac(?:y|ies)\b|\bpharmacy\s+(?:id\s*)?#?\d+\b', message):
        return Response({'engine': 'catalog', 'answer': 'I can only retrieve records for your signed-in pharmacy.'})
    if catalog_intent == 'local_alternatives':
        signals = ['local_alternatives']
    else:
        signals = []
    overview, filters = overview_request(message, data.get('selected_key')) if not signals else ([], {})
    if overview:
        return overview_response(data, overview, filters, request)
    operational = operation_response(request, data, message, conversation) if not signals and not PRICE.search(message) else None
    if operational is not None:
        return operational
    signals = signals or [intent for intent, pattern in PATTERNS if re.search(pattern, message)]
    if catalog_intent in ('alternatives', 'compare', 'cheaper', 'available', 'details', 'uses', 'warnings', 'ingredients'):
        if not data.get('referenced_option') and (catalog_intent == 'alternatives' or not signals):
            signals = [catalog_intent]
    if 'substitution' in signals and not re.search(
        r'\b(?:can|safe|safely|replace|therapeutic|evidence|confirm)\b', message
    ):
        signals = ['alternatives']
    if re.search(r'\balternatives?\b', message) and not re.search(
        r'\b(?:cheaper|cheapest|lower[- ](?:cost|price)|savings?|compare|can.*substitute)\b', message
    ) and signals and signals[0] == 'cheaper':
        signals = ['alternatives']
    if re.search(r'\b(?:why|according to what)\b.*\b(?:comparable|alternatives?|substitutes?)\b', message) and not re.search(
        r'\b(?:cheaper|prices?|expensive|costs?)\b', message
    ):
        signals = ['alternatives']
    if 'alternatives' in signals and re.search(r'\b(?:cheaper|lower[- ](?:cost|price))\b', message):
        signals.remove('alternatives')
    if not signals:
        if named_products(queryset, message) or (
            data.get('focused_key') and re.search(r'\b(?:one|option|candidate|alternative|medicine|product)\b', message)
        ):
            signals = ['details']
        else:
            possible = semantic_operation(request, data, message)
            if possible is not None:
                return possible
            if brand_suggestions(message, (catalog_brand(row) for row in queryset.only('name', 'strength'))):
                signals = ['details']
            else:
                return Response({'engine': 'catalog', 'answer': UNSUPPORTED})
    # Price and availability requests have fixed priority over overlapping generic phrases.
    if signals[0] in COMPARATIVE:
        signals = signals[:1] + (['available'] if 'available' in signals else [])
    elif signals[0] in ('available', 'alternatives'):
        signals = signals[:1]
    if len(signals) > 1 and signals[-1] == 'details':
        signals.pop()
    context = {row.key: row for row in queryset.filter(key__in=[
        data.get('selected_key', ''), data.get('alternative_key', ''), data.get('focused_key', ''),
    ])}
    selected = context.get(data.get('selected_key'))
    alternative = context.get(data.get('alternative_key'))
    alternative = alternative if selected and alternative != selected else None
    focus = context.get(data.get('focused_key'))
    focus = focus if focus in (selected, alternative) else None
    comparative = signals[0] in COMPARATIVE and not (
        signals[0] == 'cheaper' and re.search(r'\b(?:what|show|find|list)\b', message)
    )
    product, candidate, choices = resolve_products(queryset, message, selected, alternative, focus, comparative)
    if product is None:
        suggested = False
        if not choices:
            suggestions = brand_suggestions(message, (catalog_brand(row) for row in queryset.only('name', 'strength')))
            if suggestions:
                choices = [row for row in queryset.order_by('name', 'key') if catalog_brand(row) in suggestions][:12]
                strength = re.search(STRENGTH, message)
                if strength:
                    normalized = re.sub(r'\s+', '', strength[0])
                    narrowed = [row for row in choices if re.sub(r'\s+', '', row.strength.casefold()) == normalized]
                    choices = narrowed or choices
                suggested = bool(choices)
        if not choices and not selected and signals[0] == 'details' and data['kind'] == 'sourced':
            possible = semantic_operation(request, data, message)
            if possible is not None:
                return possible
        brands = {catalog_brand(row) for row in choices}
        different_strengths = len({row.strength for row in choices}) > 1 and len(brands) == 1
        if choices and len(brands) == 1 and signals[0] == 'details' and not suggested:
            formulations = sorted({f'{row.strength} ({row.form})' for row in choices})
            ingredients = sorted({item['name'] for row in choices for item in row.ingredients})
            statement = (f"{next(iter(brands)).upper()} is listed in the catalog with ingredients "
                         f"{', '.join(ingredients) or 'unavailable'}. Catalog presentations: {', '.join(formulations)}. "
                         "Choose a strength for package-specific details.")
            return Response({'engine': 'catalog', 'answer': statement,
                             'conversation': seal(request, data['kind'], pending=message,
                                                  choices=[row.key for row in choices], overview=statement, recap=statement),
                             'choices': [{'key': row.key, 'name': row.name, 'strength': row.strength, 'form': row.form,
                                          'pack_quantity': row.pack_quantity, 'pack_unit': row.pack_unit} for row in choices]})
        return Response({
            'engine': 'catalog',
            'answer': ('Did you mean one of these catalog packages?' if suggested else
                       f"Which strength of {next(iter(brands)).upper()}?" if different_strengths else
                       'Choose the exact medicine package to continue.' if choices else
                       'Tell me the medicine name or select its exact package from the catalog.'),
            'conversation': seal(request, data['kind'], pending=message, choices=[row.key for row in choices]),
            'choices': [{'key': row.key, 'name': row.name, 'strength': row.strength, 'form': row.form,
                         'pack_quantity': row.pack_quantity, 'pack_unit': row.pack_unit} for row in choices],
        })
    group_review = signals[0] == 'substitution' and selected == product and bool(
        re.search(r'\b(?:them|safe replacement|these (?:products|alternatives|candidates)|those (?:products|alternatives|candidates))\b', message)
    )
    if group_review:
        candidate = None
    if signals[0] in ('compare', 'substitution', 'price_reason') and candidate is None and not group_review:
        return Response({'engine': 'catalog', 'answer': 'Choose or name two distinct packages to compare.',
                         'selected_key': product.key, 'pick_comparison': True, 'action': 'details',
                         'context': {'selected_key': product.key},
                         'result': catalog_data(product, 'details', request.user.pharmacy_id)})
    if group_review:
        action = 'alternatives'
    elif candidate:
        action = 'compare'
    elif signals[0] in ('price_reason', 'savings', 'cheaper'):
        action = 'cheaper'
    elif signals[0] == 'local_alternatives':
        action = 'available'
    elif signals[0] in ('available', 'alternatives'):
        action = signals[0]
    else:
        action = 'details'
    retrieved = catalog_data(product, action, request.user.pharmacy_id, candidate)
    reference = ingredient_reference(product.ingredients) if product.kind == 'sourced' and action == 'details' else None
    anchor, counterpart = product.key, candidate.key if candidate else ''
    if candidate is None and selected and product in (selected, alternative):
        anchor = selected.key
        counterpart = alternative.key if alternative else ''
    if signals[0] in ('cheaper', 'alternatives') and candidate is None:
        matches = retrieved['results']
        anchor = product.key
        counterpart = matches[0]['product']['key'] if len(matches) == 1 else ''
    next_context = {'selected_key': anchor, 'alternative_key': counterpart,
                    'focused_key': candidate.key if candidate else counterpart if signals[0] in ('cheaper', 'alternatives') and counterpart else product.key}
    plan = {'intent': signals[0], 'style': 'direct', 'engine': 'catalog'}
    if product.kind == 'sourced' and legacy_provider_allowed(request):
        plan = presentation(signals, public_evidence(retrieved, action))
    intent = plan['intent']
    ordered = [intent, *(item for item in signals if item != intent)]
    focus = intent if len(ordered) == 1 and intent in ('ingredients', 'warnings') else action
    options = [row for row in retrieved.get('results', []) if row['verification'] != 'rejected']
    lower = [row for row in options if row['comparison'] and
             row['comparison'].get('lower_price', Decimal(row['comparison']['difference']) > 0)]
    answer = '\n\n'.join(answer_text(item, retrieved, plan['style'] if index == 0 else 'direct')
                         for index, item in enumerate(ordered))
    if action == 'alternatives' and options and re.search(r'\b(?:why|according to what|evidence)\b', message):
        reasons = list(dict.fromkeys(row['match']['reason'] for row in options if row.get('match')))
        if reasons:
            answer += '\n\n' + ' '.join(reasons[:3])
    if reference and signals[0] in ('details', 'uses') and not retrieved['product'].get(
        'uses' if signals[0] == 'uses' else 'description'
    ):
        answer = reference['summary'] + ' Product-specific clinical information remains incomplete in PharmaLink.'
    prior_options = conversation.get('options', []) if conversation.get('selected') == anchor else []
    option_keys = [row['product']['key'] for row in options[:10]] if action in ('alternatives', 'cheaper', 'available') else prior_options
    return Response({
        'answer': answer,
        'engine': plan['engine'], 'model': plan.get('model'), 'action': focus,
        'selected_key': anchor, 'context': next_context, 'result': retrieved,
        **({'reference': reference} if reference else {}),
        'conversation': seal(request, data['kind'], selected=anchor, alternative=counterpart,
                             focused=next_context['focused_key'], options=option_keys,
                             cheaper=lower[0]['product']['key'] if lower else
                             conversation.get('cheaper') if conversation.get('selected') == anchor else None,
                             recap=answer[:1300]),
    })
