import re
from decimal import Decimal

from django.core import signing
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from accounts.permissions import IsPharmacyStaff

from .gemini import presentation, select_tools, small_talk
from .conversations import redact_text, refreshed_context, scoped
from .language import REPHRASE, brand_suggestions, normalize, social_reply
from .models import CatalogProduct
from .operations import OWNER_TOOLS, TOOL_VIEWS, operation_request, retrieve_operation
from .primary import logger as provider_logger, primary_turn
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


OVERVIEW_LABELS = {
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
    if data['kind'] == 'sourced' and legacy_provider_allowed(request):
        plan = presentation(intents, {'scope': 'catalog overview'})
    action = plan['intent']
    overview = catalog_overview(data['kind'], action, request.user.pharmacy_id, data['page'], **filters)
    label = OVERVIEW_LABELS[action]
    answer = f'{label}.'
    if not overview['entries']:
        answer = f'No results on this page. {label}.'
        if action == 'pharmacy_comparables' and data['kind'] == 'sourced':
            answer += ' Availability requires an exact inventory link and sellable stock in your pharmacy.'
    elif action in ('with_comparisons', 'cheaper_catalog', 'cheapest_catalog', 'pharmacy_comparables'):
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
        known = [row for row in group if row in (selected, alternative)]
        if len(group) > 1 and len(known) != 1:
            return None, None, group[:12]
        resolved.append(known[0] if known else group[0])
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


def answer_text(intent, data, style):
    product = data['product']
    if intent in COMPARATIVE:
        return comparison_text(intent, data, style)
    if intent == 'alternatives':
        if not data['results']:
            fields = ', '.join(field.replace('_', ' ') for field in data['missing_fields'])
            return (f"No supported candidates for {product['name']}. "
                    + (f"Missing catalog fields: {fields}." if fields
                       else "There is no active saved relationship that meets the comparison criteria.")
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
        if stock_product['kind'] == 'demo':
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
    context = {key: state[key] for key in (
        'selected', 'alternative', 'focused', 'operations', 'choices', 'options', 'cheaper', 'dialogue', 'ranking',
    ) if key in state}
    if recent:
        context['recent_questions'] = recent
    if data.get('selected_key'):
        # The browser-selected package is used locally. Only a matching catalog key goes to the provider.
        key = CatalogProduct.objects.filter(kind=data['kind'], key=data['selected_key']).values_list('key', flat=True).first()
        if key:
            context['selected'] = key
    plan = primary_turn(request, data['message'], context, allowed, ChatThrottle().allow_request(request, assistant_chat))
    message = normalize(data['message'])
    rejected_scope = ADVICE.search(message) or re.search(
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
    ranking = (requested or proposed) if not comparison_scope else None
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
    if ranking and not rejected_scope:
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
        response.data['provider_reason'] = ('ranking_plan_corrected' if ranking and not rejected_scope and plan and not used
                                           else 'operation_plan_corrected' if required_tool and not rejected_scope and plan and not used
                                           else request.provider_reason if not plan or used else 'server_safety_or_no_result')
        provider_logger.info('turn=%s outcome=%s reason=%s', request.provider_trace,
                             'served_with_gemini' if used else 'served_locally', response.data['provider_reason'])
        if response.data.get('answer') == UNSUPPORTED and not ADVICE.search(message):
            response.data['answer'] = ('I can help with catalog medicines and authorized pharmacy records.'
                                       if plan else 'Gemini is unavailable for this turn. I can still look up catalog '
                                       'medicines and authorized pharmacy records.')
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
    overview, filters = overview_request(message, data.get('selected_key'))
    if overview:
        return overview_response(data, overview, filters, request)
    operational = operation_response(request, data, message, conversation) if not PRICE.search(message) else None
    if operational is not None:
        return operational
    signals = [intent for intent, pattern in PATTERNS if re.search(pattern, message)]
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
    option_keys = [row['product']['key'] for row in options[:10]] if action in ('alternatives', 'cheaper') and options else prior_options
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
