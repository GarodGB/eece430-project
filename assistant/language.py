"""Normalize public vocabulary and resolve catalog aliases without guessing a SKU."""
import re
from difflib import get_close_matches


WORDS = {
    'inv': 'inventory', 'meds': 'medicines', 'medicins': 'medicines', 'stok': 'stock',
    'wat': 'what', 'wats': 'what is', 'whts': 'what is', 'whats': 'what is',
    'hav': 'have', 'sel': 'sell', 'yestarday': 'yesterday', 'substitue': 'substitute',
}
SOCIAL = (
    (r'(?:good morning|gm(?: bro)?)', 'Good morning! How can I help you with your pharmacy today?'),
    (r'(?:hi|hello|hey|good afternoon|good evening)(?: there)?', 'Hello! How can I help with your pharmacy today?'),
    (r'how are you(?: doing)?', 'I’m ready to help with your pharmacy. What would you like to look up?'),
    (r'(?:thanks|thank you)(?: very much)?', 'You’re welcome!'),
    (r'(?:what can you do|can you help(?: me)?)',
     'I can look up medicines and documented alternatives, check inventory and reservations, and summarize authorized pharmacy records.'),
)
REPHRASE = re.compile(r"(?:explain (?:this|that)(?: simply)?|i don.t understand|can you say that again|tell me more)[.!?]*$")


def normalize(message):
    return ' '.join(re.sub(r"\b[a-z]+\b", lambda match: WORDS.get(match[0], match[0]),
                           message.casefold()).split())


def social_reply(message):
    return next((answer for pattern, answer in SOCIAL if re.fullmatch(pattern, message.rstrip('!?. '))), None)


def brand_suggestions(message, names):
    """Return near matches to individual catalog brand tokens, for explicit confirmation."""
    words = re.findall(r'\b[a-z]{5,}\b', message)
    names = sorted({name for name in names if re.fullmatch(r'[a-z]{5,}', name)})
    choices = set()
    for word in words:
        if word not in WORDS and word not in names and word not in {
            'substitute', 'alternative', 'medicine', 'medicines', 'details', 'ingredients', 'available',
        }:
            collapsed = re.sub(r'(.)\1{2,}', r'\1', word)
            choices.update(get_close_matches(collapsed, names, n=3, cutoff=.84))
    return sorted(choices)[:4]
