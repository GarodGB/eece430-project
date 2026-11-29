import json
import logging
import os

logger = logging.getLogger(__name__)
DEFAULT_MODEL = 'gemini-3.1-flash-lite'


def presentation(signals, evidence):
    """Choose a server-owned answer plan using public catalog metadata only."""
    key = os.environ.get('GEMINI_API_KEY', '').strip()
    model = os.environ.get('GEMINI_MODEL', DEFAULT_MODEL).strip() or DEFAULT_MODEL
    fallback = {'intent': signals[0], 'style': 'direct', 'engine': 'catalog'}
    if not key:
        return fallback
    try:
        plan = json.loads(request_plan(key, model, signals, evidence))
        if (not isinstance(plan, dict) or set(plan) != {'intent', 'style'}
                or plan['intent'] not in signals or plan['style'] not in ('direct', 'context')):
            return fallback
        return {**plan, 'engine': 'gemini', 'model': model}
    except Exception:
        # Provider exception messages can contain request details. Keep them out of logs.
        logger.warning('Gemini response plan unavailable; serving the catalog answer.')
        return fallback


def request_plan(key, model, signals, evidence):
    from google import genai
    from google.genai import types

    schema = {
        'type': 'object',
        'properties': {
            'intent': {'type': 'string', 'enum': signals},
            'style': {'type': 'string', 'enum': ['direct', 'context']},
        },
        'required': ['intent', 'style'],
    }
    with genai.Client(
        api_key=key, vertexai=False,
        http_options=types.HttpOptions(timeout=15000, retry_options=types.HttpRetryOptions(attempts=1)),
    ) as client:
        answer = client.models.generate_content(
            model=model, contents=json.dumps({'allowed_intents': signals, 'catalog_evidence': evidence}),
            config=types.GenerateContentConfig(
                system_instruction=(
                    'Select a response plan for a pharmacist catalog assistant. '
                    'For pharmacy operations, use the public query terms to choose the primary read-only tool. '
                    'Prefer the first allowed intent unless the evidence favors another provided intent. '
                    'Use context style when the answer needs framing around a catalog source. '
                    'Return only the JSON response plan. Never create medical facts or citations.'
                ),
                response_mime_type='application/json', response_json_schema=schema,
                temperature=0, max_output_tokens=128,
                thinking_config=(
                    types.ThinkingConfig(thinking_level='minimal') if model.startswith('gemini-3')
                    else types.ThinkingConfig(thinking_budget=0)
                ),
            ),
        )
        return answer.text or ''
