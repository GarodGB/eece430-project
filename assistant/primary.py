"""Gemini-first turn dispatch and privacy-safe diagnostics."""
import json
import logging
import os
import re
from uuid import uuid4

from .gemini import CATALOG_VIEWS, DEFAULT_MODEL, request_turn

logger = logging.getLogger('assistant.provider')
PRIVATE = re.compile(
    r'\b(?:my patient|patient(?:[’\']s)? (?:name|id|phone)|customer(?:[’\']s)? (?:name|id|phone)|'
    r'policy (?:number|id)|daman (?:number|id)|password|api[_ -]?key|credentials?)\b', re.I,
)
IDENTIFIERS = re.compile(r'[\w.+-]+@[\w.-]+\.[a-z]{2,}|\+?\d(?:[(). -]?\d){6,}', re.I)
FACTUAL_REPLY = re.compile(
    r'\d|https?://|\b(?:mg|mcg|dosage|contraindicated|therapeutically equivalent|safe substitute|'
    r'units in stock|approved substitution|prescribe|treats|cures|drug interactions|take a dose)\b', re.I,
)


def primary_turn(request, message, context, tools, permitted):
    request.primary_managed = True
    trace = uuid4().hex[:12]
    request.provider_trace = trace

    def event(outcome, reason):
        logger.info('turn=%s outcome=%s reason=%s', trace, outcome, reason)
        request.provider_reason = reason

    if PRIVATE.search(message):
        event('skipped', 'privacy_guard')
        return None
    key = os.getenv('GEMINI_API_KEY', '').strip()
    model = os.getenv('GEMINI_MODEL', DEFAULT_MODEL).strip() or DEFAULT_MODEL
    if not key or not permitted:
        event('skipped', 'missing_key' if not key else 'application_rate_limit')
        return None
    event('attempted', 'provider_request')
    try:
        plan = json.loads(request_turn(key, model, IDENTIFIERS.sub('[redacted]', message), context, tools))
    except json.JSONDecodeError:
        event('fallback', 'invalid_json')
        return None
    except Exception as exc:
        code = getattr(exc, 'code', None)
        if isinstance(code, int) and 400 <= code < 600:
            logger.info('turn=%s provider_http_status=%s', trace, code)
        reason = ('provider_rate_limit' if code == 429 else 'provider_authentication' if code in (401, 403)
                  else 'provider_timeout' if 'timeout' in type(exc).__name__.lower()
                  else 'provider_http_error' if isinstance(code, int) else 'provider_or_sdk_error')
        event('fallback', reason)
        return None
    if not isinstance(plan, dict) or set(plan) != {'action', 'reply', 'tool', 'view'} or not all(
        isinstance(value, str) for value in plan.values()
    ):
        event('fallback', 'invalid_schema')
        return None
    action, reply, tool, view = (plan[key].strip() for key in ('action', 'reply', 'tool', 'view'))
    if action == 'dialogue' and 0 < len(reply) <= 450 and not tool and not view and not FACTUAL_REPLY.search(reply):
        event('succeeded', 'dialogue')
        return {'action': action, 'answer': reply, 'model': model}
    # Lookup prose is never displayed. Django alone supplies medical and operational facts.
    if action == 'lookup' and (
        (tool == '' and not view) or (tool == 'catalog' and view in CATALOG_VIEWS) or (tool in tools and view in tools[tool])
    ):
        event('succeeded', 'lookup')
        return {'action': action, 'tool': tool, 'view': view, 'model': model}
    event('fallback', 'rejected_plan')
    return None
