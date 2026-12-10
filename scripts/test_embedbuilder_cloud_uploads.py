"""Offline Flask/Discord boundary regressions. Run: python scripts/test_embedbuilder_cloud_uploads.py"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['DASHBOARD_TESTING'] = '1'
from scripts.phase1_support import GUILD, USER, reset_database, execute
import dashboard.app as dash


class Response:
    def __init__(self, status, body):
        self.status_code, self.body, self.text, self.headers = status, body, '', {}
    def json(self):
        return self.body


class CloudUploads(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(reset_database())
        execute("INSERT OR REPLACE INTO dashboard_users (guild_id,user_id,permission_level,enabled) VALUES (?,?,'owner',1)", (GUILD, USER))
        dash.app.config.update(TESTING=True)

    def setUp(self):
        self.client = dash.app.test_client()
        with self.client.session_transaction() as session:
            session['user'] = {'id': str(USER), 'username': 'test'}
            session['guild_id'] = GUILD
            session['expires_at'] = 9999999999
            session['csrf_token'] = 'test-csrf'
        self.tier, self.calls, self.deletes = 3, [], []
        self.put_status, self.message_status, self.url_status = 200, 200, 200
        self.bad_url, self.timeout = False, False
        self.patchers = [patch('dashboard.api.embedbuilder._req.get', side_effect=self.get),
                         patch('dashboard.api.embedbuilder._req.post', side_effect=self.post),
                         patch('dashboard.api.embedbuilder._req.put', side_effect=self.put),
                         patch('dashboard.api.embedbuilder._req.delete', side_effect=self.delete)]
        for p in self.patchers: p.start(); self.addCleanup(p.stop)

    def get(self, url, **kwargs):
        if '/guilds/' in url: return Response(200, {'id': str(GUILD), 'premium_tier': self.tier})
        return Response(200, {'id': '123', 'guild_id': str(GUILD)})

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url.endswith('/attachments'):
            uploads = [{'id': f['id'], 'upload_filename': 'uuid/' + f['filename'],
                        'upload_url': ('https://evil.test/secret' if self.bad_url else 'https://discord-attachments-uploads-prd.storage.googleapis.com/file?secret=abc')}
                       for f in kwargs['json']['files']]
            return Response(self.url_status, {'attachments': uploads})
        if self.timeout: raise TimeoutError('do not leak signed URL')
        return Response(self.message_status, {'id': '123456789', 'message': 'rejected'})

    def put(self, url, **kwargs):
        self.calls.append((url, kwargs))
        self.assertTrue(hasattr(kwargs['data'], 'read'))
        self.assertNotIn('Authorization', kwargs['headers'])
        self.assertFalse(kwargs['allow_redirects'])
        return Response(self.put_status, {})

    def delete(self, url, **kwargs):
        self.deletes.append(url)
        return Response(204, {})

    def send(self, names_sizes, payload=None):
        files = []
        for name, size in names_sizes:
            f = tempfile.TemporaryFile()
            f.truncate(size); f.seek(0)
            files.append((f, name, 'image/png'))
        data = {'channel_id': '123', 'payload_json': json.dumps(payload or {'content': 'hello', 'nonce': 'test-nonce'}), 'files': files}
        try:
            return self.client.post('/api/embedbuilder/send', data=data, headers={'X-CSRF-Token': 'test-csrf'})
        finally:
            for stream, _, _ in files:
                stream.close()

    def test_message_embeds_and_multiple_files(self):
        payload = {'content': 'hello', 'nonce': 'same', 'embeds': [{'image': {'url': 'attachment://a.png'}, 'thumbnail': {'url': 'attachment://b.png'}}]}
        response = self.send([('a.png', 4), ('b.png', 5)], payload)
        self.assertTrue(response.json['success'])
        message = self.calls[-1][1]['json']
        self.assertEqual(message['content'], 'hello')
        self.assertEqual(message['embeds'], payload['embeds'])
        self.assertEqual(message['nonce'], 'same')
        self.assertTrue(message['enforce_nonce'])
        self.assertEqual(message['attachments'][1]['uploaded_filename'], 'uuid/b.png')
        self.assertEqual(len([x for x in self.calls if 'storage.googleapis.com' in x[0]]), 2)

    def test_file_limits_and_large_ingress(self):
        for tier, size, success in [(2, 50*1024*1024, True), (2, 50*1024*1024+1, False), (3, 100*1024*1024, True), (3, 100*1024*1024+1, False)]:
            with self.subTest(tier=tier, size=size):
                self.tier = tier
                response = self.send([('large.png', size)])
                self.assertEqual(response.json['success'], success)

    def test_component_with_uploaded_file(self):
        payload = {'content': 'roles', 'nonce': 'component', 'embeds': [{'title': 'Example'}],
                   'buttons': [{'label': 'Member', 'role_id': '9001', 'color': 'blurple'}]}
        with patch('dashboard.utils.role_validation.validate_assignable_role', return_value=(True, '')), \
             patch('dashboard.api.embedbuilder._req.patch', return_value=Response(200, {'id': '123456789'})):
            response = self.send([('a.png', 10)], payload)
        self.assertTrue(response.json['success'])
        message = next(kwargs['json'] for url, kwargs in self.calls if url.endswith('/messages'))
        self.assertEqual(message['content'], 'roles')
        self.assertEqual(message['embeds'], payload['embeds'])
        self.assertEqual(message['components'][0]['components'][0]['label'], 'Member')
        self.assertEqual(message['attachments'][0]['filename'], 'a.png')

    def test_above_old_aggregate_limit(self):
        self.tier = 2
        self.assertTrue(self.send([('a.png', 16*1024*1024), ('b.png', 16*1024*1024)]).json['success'])

    def test_count_and_duplicates_and_missing_reference(self):
        self.assertTrue(self.send([(f'{i}.png', 1) for i in range(10)]).json['success'])
        self.assertFalse(self.send([(f'{i}.png', 1) for i in range(11)]).json['success'])
        self.assertFalse(self.send([('a.png', 1), ('a.png', 1)]).json['success'])
        self.assertFalse(self.send([('a.png', 1)], {'embeds': [{'image': {'url': 'attachment://missing.png'}}]}).json['success'])

    def test_upload_failures_clean_and_no_credentials_exposed(self):
        self.put_status = 500
        result = self.send([('a.png', 1)])
        self.assertFalse(result.json['success']); self.assertEqual(len(self.deletes), 1)
        self.assertNotIn('secret', result.get_data(as_text=True))
        self.put_status = 200; self.bad_url = True; self.deletes.clear()
        self.assertFalse(self.send([('a.png', 1)]).json['success'])
        self.assertEqual(len(self.deletes), 1)
        self.bad_url = False; self.url_status = 403
        self.assertFalse(self.send([('a.png', 1)]).json['success'])

    def test_final_failure_and_uncertain_timeout(self):
        self.message_status = 400
        self.assertFalse(self.send([('a.png', 1)]).json['success'])
        self.assertEqual(len(self.deletes), 1)
        self.deletes.clear(); self.timeout = True
        result = self.send([('a.png', 1)])
        self.assertTrue(result.json['uncertain']); self.assertFalse(self.deletes)
        self.assertNotIn('secret', result.get_data(as_text=True))
        self.timeout = False; self.message_status = 200
        self.assertTrue(self.send([('a.png', 1)]).json['success'])
        messages = [c[1]['json'] for c in self.calls if c[0].endswith('/messages')]
        self.assertEqual(messages[-1]['nonce'], messages[-2]['nonce'])

    def test_unverified_limit_is_conservative(self):
        self.tier = None
        response = self.client.get('/api/embedbuilder/upload-limit')
        self.assertEqual(response.json, {'file_bytes_max': 20 * 1024 * 1024, 'verified': False})
        self.assertFalse(self.send([('a.png', 20*1024*1024+1)]).json['success'])

if __name__ == '__main__':
    unittest.main(verbosity=2)
