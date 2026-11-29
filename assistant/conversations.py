"""Authenticated conversation snapshots and renewed catalog context."""
import json
from datetime import timedelta

from django.core import signing
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from accounts.permissions import IsPharmacyStaff
from .models import Conversation
from .primary import IDENTIFIERS, PRIVATE


RETENTION = timedelta(days=30)
MAX_MESSAGES = 80
MAX_BYTES = 600_000
STATE_KEYS = {'messages', 'kind', 'selected', 'chatContext', 'picking', 'pendingAction', 'pendingQuestion'}
SENSITIVE_KEYS = {'api_key', 'password', 'credentials', 'patient_name', 'customer_name', 'customer_phone',
                  'policy_number', 'insurance_id', 'access_token', 'refresh_token', 'authorization'}


def redact_text(value):
    return '[Private information omitted]' if PRIVATE.search(value) else IDENTIFIERS.sub('[redacted]', value)


def clean_snapshot(value, depth=0):
    if depth > 20:
        raise serializers.ValidationError('Conversation data is nested too deeply.')
    if isinstance(value, list):
        return [clean_snapshot(item, depth + 1) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key.lower() in SENSITIVE_KEYS or (key == 'conversation' and depth != 1):
                continue
            if (key in ('question', 'pendingQuestion') or key == 'text' and value.get('user') is True) and isinstance(item, str):
                result[key] = redact_text(item)
            elif key == 'text' and isinstance(item, str) and PRIVATE.search(item):
                result[key] = '[Private information omitted]'
            else:
                result[key] = clean_snapshot(item, depth + 1)
        return result
    return value


def refreshed_context(state, request):
    context = state.get('chatContext', {})
    if not isinstance(context, dict):
        return {}
    token = context.get('conversation')
    if token:
        try:
            claims = signing.loads(token, salt='assistant.conversation', max_age=RETENTION.total_seconds())
            expected = (request.user.pk, request.user.pharmacy_id, request.user.role, state.get('kind'))
            if (claims['user'], claims['pharmacy'], claims['role'], claims['kind']) != expected:
                raise ValueError('Conversation scope changed.')
            if isinstance(claims.get('pending'), str):
                claims['pending'] = redact_text(claims['pending'])
            context = {**context, 'conversation': signing.dumps(claims, salt='assistant.conversation', compress=True)}
        except (signing.BadSignature, KeyError, TypeError, ValueError):
            context = {key: value for key, value in context.items() if key != 'conversation'}
    return context


def scoped(request):
    return Conversation.objects.filter(owner_id=request.user.pk, pharmacy_id=request.user.pharmacy_id,
                                       role=request.user.role, updated_at__gte=timezone.now() - RETENTION)


def response_data(conversation, request):
    state = dict(conversation.state)
    if state:
        state['chatContext'] = refreshed_context(state, request)
    return {'id': conversation.pk, 'version': conversation.version, 'state': state}


@api_view(['GET', 'POST'])
@permission_classes([IsPharmacyStaff])
def active_conversation(request):
    if request.method == 'GET':
        conversation = scoped(request).order_by('-updated_at', 'id').first()
        return Response(response_data(conversation, request) if conversation else {'id': None, 'version': 0, 'state': {}})
    conversation = Conversation.objects.create(owner_id=request.user.pk, pharmacy_id=request.user.pharmacy_id,
                                               role=request.user.role)
    return Response(response_data(conversation, request), status=201)


class SaveConversation(serializers.Serializer):
    version = serializers.IntegerField(min_value=0)
    state = serializers.DictField()

    def validate_state(self, state):
        if set(state) - STATE_KEYS or not isinstance(state.get('messages'), list):
            raise serializers.ValidationError('Unexpected conversation fields.')
        if state.get('kind') not in ('sourced', 'demo'):
            raise serializers.ValidationError('Unknown catalog mode.')
        if len(json.dumps(state).encode()) > MAX_BYTES:
            raise serializers.ValidationError('Conversation is too large.')
        state['messages'] = state['messages'][-MAX_MESSAGES:]
        state = clean_snapshot(state)
        context = state.get('chatContext', {})
        if not isinstance(context, dict) or set(context) - {'selected_key', 'alternative_key', 'focused_key', 'conversation'}:
            raise serializers.ValidationError('Unexpected catalog context fields.')
        for key, value in context.items():
            if key == 'conversation' and value is None:
                continue
            if key == 'conversation':
                serializers.CharField(max_length=3000).run_validation(value)
            else:
                serializers.SlugField(max_length=100, allow_blank=True).run_validation(value)
        state['chatContext'] = refreshed_context(state, self.context['request'])
        return state


@api_view(['GET', 'PUT'])
@permission_classes([IsPharmacyStaff])
def conversation_detail(request, conversation_id):
    query = scoped(request).filter(pk=conversation_id)
    conversation = get_object_or_404(query)
    if request.method == 'GET':
        return Response(response_data(conversation, request))
    payload = SaveConversation(data=request.data, context={'request': request})
    payload.is_valid(raise_exception=True)
    state, version = (payload.validated_data[key] for key in ('state', 'version'))
    if not query.filter(version=version).update(state=state, version=F('version') + 1, updated_at=timezone.now()):
        return Response({'detail': 'This conversation changed in another tab. Refresh to reload it.'}, status=409)
    return Response({'id': conversation_id, 'version': version + 1})
