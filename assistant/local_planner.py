"""Local planner for the substitution workspace when Gemini can't plan the turn.

Gemini plans a turn by calling the read-only tools in reasoning.TOOLS. When Gemini is not available
(no key, provider error, rate limit or an invalid plan), this planner chooses the same tools itself and
runs them through the same Retrieval validator, so stock, prices and evidence still come only from
Django. Nothing here is specific to one medicine: names are resolved against the catalog that the
pharmacist selected, using exact names, brand words and close spellings.
"""
import re
from difflib import SequenceMatcher

from .language import normalize, social_reply
from .models import CatalogProduct
from .reasoning import Retrieval, compact
from .views import product_data

STRENGTH = re.compile(r'(?<![\w.])(\d+(?:\.\d+)?)\s*(mcg|mg|g|iu|ml|%)(?:\s*/\s*(?:\d+(?:\.\d+)?\s*)?(?:mcg|mg|g|iu|ml))?(?!\w)')

# What the pharmacist wants. These are broad meanings, not fixed sentences.
SUBSTITUTE = re.compile(
    r'\b(?:substitut\w*|alternativ\w*|replac\w*|instead|similar|comparable|equivalent\w*|generics?|swap|'
    r'same (?:active )?ingredients?|(?:other|another|different) (?:brands?|options?|ones?|products?|medicines?)|'
    r'(?:anything|something|what) (?:else|like|similar)|any other|other options?|'
    r'r[au]n out|out of (?:it|stock|this)|(?:we|i) (?:are|re|am|\'re) out|(?:don.?t|do not|dont) have|'
    r'not available|unavailable|on the shelf|on (?:our|my) shelves)\b'
)
PRICE = re.compile(r'\b(?:pric\w*|cheap\w*|expens\w*|costs?|costly|afford\w*|less money|save|savings?)\b')
APPROVAL = re.compile(r'\b(?:approv\w*|allowed|authori[sz]ed|verified|reviewed|safe to (?:swap|switch|substitute))\b')
EVIDENCE = re.compile(r'\b(?:why|evidence|basis|reason|source|sources|proof|how (?:is|are) (?:it|they|this|that) similar|'
                      r'what makes|considered similar|difference|differ\w*)\b')
STOCK = re.compile(r'\b(?:stock|in stock|have|carry|available|availability|how many|left|on hand|shelf|shelves|sell)\b')
DETAILS = {
    'ingredients': re.compile(r'\b(?:ingredients?|contains?|made of|composition)\b'),
    'warnings': re.compile(r'\b(?:warnings?|side effects?|precautions?|risks?)\b'),
    'uses': re.compile(r'\b(?:used for|uses?|indications?|what is it for|treats?)\b'),
    'details': re.compile(r'\b(?:tell me about|details?|information|info|describe|what is)\b'),
}
PRONOUN = re.compile(r'\b(?:it|this|that|these|those|they|them|one|ones|same)\b')
ORDINAL = re.compile(r'\b(first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th|last)\b')
ORDINALS = {'first': 0, '1st': 0, 'second': 1, '2nd': 1, 'third': 2, '3rd': 2,
            'fourth': 3, '4th': 3, 'fifth': 4, '5th': 4}
COMPARE = re.compile(r'\b(?:vs\.?|versus|compare\w*|compared to|difference between|better than|cheaper than)\b')
# Words that are never medicine names, so they are never fuzzy-matched to one.
COMMON = set('''
about after again alternative alternatives another anything approved available because before brand brands
capsule capsules cheaper cheapest compare customer customers demo different does dont else evidence expensive
generic give have here instead ingredient ingredients inventory left like medicine medicines more much need
needs option options other out pharmacy price prices product products replace same shelf shelves similar
something stock strength substitute substitutes substitution tablet tablets than that their them then there
these they this those what when where which while with would wants want your ours have value standard
economy lower larger pack capsule extended release incomplete currency other cream syrup drops spray
sachet suspension solution injection ointment gel tablets caplet caplets please thanks hello
'''.split())


def compact_strength(value):
    return re.sub(r'\s+', '', value.casefold())


def words(text):
    return re.findall(r'[a-z][a-z0-9-]*', text)


class Catalog:
    """Name index of one catalog (sourced or synthetic demo)."""

    def __init__(self, kind):
        self.kind = kind
        self.products = list(CatalogProduct.objects.filter(kind=kind).only(
            'key', 'name', 'strength', 'form', 'pack_quantity', 'pack_unit', 'kind'))
        self.brands = {}
        for product in self.products:
            brand = self.brand(product)
            if brand:
                self.brands.setdefault(brand, []).append(product)

    @staticmethod
    def brand(product):
        # The brand is the first distinctive word of the name ("Demo Asterol Value" -> "asterol").
        tokens = [w for w in words(product.name.casefold()) if w != 'demo' and not w[0].isdigit()]
        return tokens[0] if tokens and len(tokens[0]) >= 3 else None

    def find(self, message):
        """Return (products, how, typed) for the medicine named in the message, or ([], None, None)."""
        text = message.casefold()
        # 1. Exact full names, longest first, so "demo asterol value" beats "demo asterol".
        named = sorted((p for p in self.products if re.search(
            r'(?<!\w)' + re.escape(p.name.casefold()) + r'(?!\w)', text)), key=lambda p: -len(p.name))
        if named:
            longest = len(named[0].name)
            return [p for p in named if len(p.name) == longest], 'exact', named[0].name
        # 2. A brand word ("asterol") names a whole family of packages.
        tokens = [w for w in words(text) if len(w) >= 4 and w not in COMMON]
        for token in tokens:
            if token in self.brands:
                return self.narrow(self.brands[token], text), 'brand', token
        # 3. Close spellings of a brand word ("asteroll", "bellavr").
        best = (0, None, None)
        for token in tokens:
            for brand in self.brands:
                if abs(len(brand) - len(token)) > 2 or brand[0] != token[0]:
                    continue
                score = SequenceMatcher(None, token, brand).ratio()
                if score > best[0]:
                    best = (score, brand, token)
        if best[0] >= .8:
            return self.narrow(self.brands[best[1]], text), 'fuzzy', best[2]
        return [], None, None

    @staticmethod
    def narrow(family, text):
        """Keep the packages whose extra name words or strength the message mentions."""
        strengths = {compact_strength(m[0]) for m in STRENGTH.finditer(text)}
        if strengths:
            matched = [p for p in family if compact_strength(p.strength) in strengths]
            family = matched or family
        said = set(words(text))

        def score(product):
            extra = [w for w in words(product.name.casefold()) if w != 'demo'][1:]
            return sum(w in said for w in extra)
        top = max(score(p) for p in family)
        return [p for p in family if score(p) == top] if top else family


def intent_of(message):
    if APPROVAL.search(message):
        return 'approval'
    if PRICE.search(message):
        return 'price'
    if EVIDENCE.search(message):
        return 'evidence'
    if SUBSTITUTE.search(message):
        return 'options'
    for focus, pattern in DETAILS.items():
        if pattern.search(message):
            return focus
    if STOCK.search(message):
        return 'stock'
    return None


def choices_receipt(products, status='ambiguous_identity'):
    rows = [compact(product_data(p, {})) for p in products[:12]]
    return ('search_products', {'query': ''}, {'choices': rows, 'status': status}, None)


def plan_locally(request, data, context):
    """Return a turn for grounded_response, or None to let the older local flow answer."""
    message = normalize(data['message'])
    if social_reply(message):
        return {'outcome': 'greeting', 'items': [], 'trace': [], 'model': None, 'local': True}
    retrieval = Retrieval(request.user, data['kind'], data['message'], {})
    catalog = Catalog(data['kind'])
    products, how, typed = catalog.find(message)
    intent = intent_of(message)
    selected = context.get('selected')
    options = context.get('options', [])
    notice = ''
    trace = [{'tool': 'local_planner', 'status': how or 'no_name'}]

    if not products:
        ordinal = ORDINAL.search(message)
        strength = STRENGTH.search(message)
        if ordinal and options:
            index = len(options) - 1 if ordinal[1] == 'last' else ORDINALS[ordinal[1]]
            if index >= len(options):
                return None
            candidate = options[index]
            retrieval.eligible.update({candidate, *([selected] if selected else [])})
            if selected and intent in ('approval', 'evidence', 'price'):
                return run(retrieval, [('compare_packages', {'key': selected, 'other': candidate, 'focus': intent})], trace)
            return run(retrieval, [('inspect_product', {'key': candidate, 'focus': intent if intent in DETAILS else 'stock'})], trace)
        if selected and strength and intent not in ('price', 'approval', 'evidence'):
            # "what about the 10 mg one?" means the same brand at another strength.
            anchor = next((p for p in catalog.products if p.key == selected), None)
            family = catalog.brands.get(catalog.brand(anchor)) if anchor else None
            products = [p for p in (family or []) if compact_strength(p.strength) == compact_strength(strength[0])]
            if not products:
                return {'outcome': 'answer_text', 'items': [], 'trace': trace, 'model': None, 'local': True,
                        'answer': f'I found no {anchor.name if anchor else "matching"} package at {strength[0]}.'}
            how = 'context'
        elif selected and (intent or PRONOUN.search(message)):
            products = [p for p in catalog.products if p.key == selected]
            how = 'context'
        else:
            other = 'sourced' if data['kind'] == 'demo' else 'demo'
            elsewhere, _, _ = Catalog(other).find(message)
            if elsewhere and (intent or len(words(message)) <= 6):
                label = 'Synthetic demonstration' if other == 'demo' else 'Sourced medicines'
                return {'outcome': 'answer_text', 'items': [], 'trace': trace, 'model': None, 'local': True,
                        'answer': f'{elsewhere[0].name} is in the {label} catalog. Switch the Catalog menu to '
                                  f'“{label}” and ask again.'}
            if intent:
                return {'outcome': 'identity', 'items': [choices_receipt([], 'unknown_identity')],
                        'trace': trace, 'model': None, 'local': True}
            return {'outcome': 'scope', 'items': [], 'trace': trace, 'model': None, 'local': True}

    if how == 'fuzzy':
        names = sorted({p.name for p in products})
        notice = f'I read “{typed}” as {names[0] if len(names) == 1 else catalog.brand(products[0]).title()}.'
    if len(products) > 1:
        keep = [p for p in products if p.key == selected]
        if keep:
            products = keep
        else:
            turn = {'outcome': 'clarify', 'items': [choices_receipt(products)], 'trace': trace, 'model': None,
                    'local': True}
            if notice:
                turn['notice'] = notice
            return turn
    key = products[0].key
    retrieval.eligible.add(key)
    if intent in DETAILS:
        steps = [('inspect_product', {'key': key, 'focus': intent})]
    elif intent == 'stock' and not SUBSTITUTE.search(message):
        steps = [('inspect_product', {'key': key, 'focus': 'stock'})]
    else:
        # Alternatives are the default question in this workspace.
        focus = intent if intent in ('price', 'evidence', 'approval') else 'options'
        steps = [('find_alternatives', {'key': key, 'scope': 'inventory', 'focus': focus})]
    turn = run(retrieval, steps, trace)
    if turn and notice:
        turn['notice'] = notice
    return turn


def run(retrieval, steps, trace):
    items = []
    for name, args in steps:
        facts, result = retrieval.execute(name, args)
        trace.append({'tool': name, 'status': facts.get('error') or 'ok'})
        if facts.get('error') or result is None:
            return None
        items.append((name, args, facts, result))
    return {'outcome': 'answer', 'items': items, 'trace': trace, 'model': None, 'local': True}
