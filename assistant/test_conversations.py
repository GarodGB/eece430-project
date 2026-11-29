from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import signing
from rest_framework.test import APITestCase

from accounts.models import Pharmacy
from .catalog_import import plan_import, prepare
from .tests import row


ACTIVE = '/api/assistant/conversations/active/'
CHAT = '/api/assistant/chat/'


class ConversationTests(APITestCase):
    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(name='Conversation pharmacy', phone='123')
        self.user = get_user_model().objects.create_user(username='conversation-owner', pharmacy=self.pharmacy)
        self.client.force_authenticate(self.user)

    def test_round_trip_redaction_and_version_conflict(self):
        new = self.client.post(ACTIVE, {}, format='json').data
        path = f"/api/assistant/conversations/{new['id']}/"
        state = {'kind': 'sourced', 'messages': [
            {'user': True, 'text': 'Patient name confidential'},
            {'text': 'Published price LBP 683439.90', 'result': {'policy_number': 'private'}},
        ]}
        self.assertEqual(self.client.put(path, {'state': state, 'version': 0}, format='json').status_code, 200)
        restored = self.client.get(ACTIVE).data['state']['messages']
        self.assertEqual(restored[0]['text'], '[Private information omitted]')
        self.assertIn('683439.90', restored[1]['text'])
        self.assertEqual(restored[1]['result'], {})
        self.assertEqual(self.client.put(path, {'state': state, 'version': 0}, format='json').status_code, 409)
        self.client.post(ACTIVE, {}, format='json')
        self.assertEqual(self.client.get(ACTIVE).data['state'], {})

    def test_owner_and_pharmacy_isolation(self):
        new = self.client.post(ACTIVE, {}, format='json').data
        path = f"/api/assistant/conversations/{new['id']}/"
        other = get_user_model().objects.create_user(username='same-pharmacy', pharmacy=self.pharmacy)
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.put(path, {}, format='json').status_code, 404)
        self.assertEqual(self.client.post(CHAT, {'message': 'hello', 'conversation_id': new['id']}, format='json').status_code, 404)
        self.user.pharmacy = Pharmacy.objects.create(name='Other pharmacy', phone='456')
        self.user.save(update_fields=['pharmacy'])
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get(path).status_code, 404)

    @patch('assistant.chat.primary_turn', return_value=None)
    def test_saved_context_restores_exact_product_and_external_reference(self, provider):
        plan_import(prepare([
            row('adol-500', name='ADOL', strength='500 mg',
                ingredients=[{'name': 'paracetamol', 'amount': '500', 'unit': 'mg'}]),
            row('adol-250', name='ADOL', strength='250 mg',
                ingredients=[{'name': 'paracetamol', 'amount': '250', 'unit': 'mg'}]),
        ]), apply=True)
        reply = self.client.post(CHAT, {'message': 'adol substitute', 'selected_key': 'adol-500'}, format='json').data
        self.assertEqual(reply['selected_key'], 'adol-500')
        self.assertEqual(reply['action'], 'alternatives')
        new = self.client.post(ACTIVE, {}, format='json').data
        state = {'kind': 'sourced', 'messages': [], 'chatContext': {
            'selected_key': reply['selected_key'], 'conversation': reply['conversation'],
        }}
        path = f"/api/assistant/conversations/{new['id']}/"
        self.assertEqual(self.client.put(path, {'state': state, 'version': 0}, format='json').status_code, 200)
        restored = self.client.get(path).data['state']['chatContext']['conversation']
        self.assertEqual(signing.loads(restored, salt='assistant.conversation')['selected'], 'adol-500')
        follow = self.client.post(CHAT, {'message': 'Is it available?', 'conversation_id': new['id']}, format='json').data
        self.assertEqual(follow['result']['product']['key'], 'adol-500')
        self.assertFalse(follow['result']['product']['inventory_linked'])
        reference = self.client.post(CHAT, {'message': 'What is paracetamol?'}, format='json').data['reference']
        self.assertIn('nhs.uk', reference['sources'][0]['url'])
