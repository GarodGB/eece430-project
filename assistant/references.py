"""Reviewed ingredient references, independent of local product labels."""
import re


PARACETAMOL = {
    'name': 'Paracetamol',
    'scope': 'General adult ingredient information. Product-specific Lebanese labeling remains separate.',
    'summary': 'Paracetamol (acetaminophen) is used to relieve pain and reduce fever in adults.',
    'precautions': 'Taking too much can damage the liver. Check other medicines for paracetamol to avoid accidentally taking it twice.',
    'side_effects': 'Side effects are uncommon when used correctly. A serious allergic reaction can occur.',
    'sources': [{'label': 'NHS · Paracetamol for adults', 'reviewed_on': '2026-03-24',
                 'url': 'https://www.nhs.uk/medicines/paracetamol-for-adults/'}],
}
REFERENCES = {'paracetamol': PARACETAMOL, 'acetaminophen': PARACETAMOL}


def ingredient_reference(ingredients):
    if len(ingredients) == 1:
        return REFERENCES.get(ingredients[0]['name'].casefold())
    return None


def general_reference(message):
    if re.search(r'\b(?:paracetamol|acetaminophen)\b', message) and not re.search(
        r'\b(?:alternative|substitute|compare|available|stock|price|ingredients?)\w*\b|\d+\s*mg\b', message
    ):
        return PARACETAMOL
    return None
