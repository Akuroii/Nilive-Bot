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
        self.slot_mismatch = False
        self.upload_streams = []
        self.returned_attachments = None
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
            return Response(self.url_status, {'attachments': uploads[:-1] if self.slot_mismatch else uploads})
        if self.timeout: raise TimeoutError('do not leak signed URL')
        body = {'id': '123456789', 'message': 'rejected'}
        if self.returned_attachments is not None: body['attachments'] = self.returned_attachments
        return Response(self.message_status, body)

    def put(self, url, **kwargs):
        self.calls.append((url, kwargs))
        self.assertTrue(hasattr(kwargs['data'], 'read'))
        self.upload_streams.append(kwargs['data'])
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
            response = self.client.post('/api/embedbuilder/send', data=data, headers={'X-CSRF-Token': 'test-csrf'})
            response.request.environ['wsgi.input'].close()
            return response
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
        for tier, size, success in [(0, 20*1024*1024, True), (0, 20*1024*1024+1, False), (1, 20*1024*1024, True), (1, 20*1024*1024+1, False), (2, 50*1024*1024, True), (2, 50*1024*1024+1, False), (3, 100*1024*1024, True), (3, 100*1024*1024+1, False)]:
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

    def test_component_patch_error_does_not_expose_secrets(self):
        payload = {'content': 'roles', 'nonce': 'component-secret', 'embeds': [{'title': 'Example'}],
                   'buttons': [{'label': 'Member', 'role_id': '9001', 'color': 'blurple'}]}
        with patch('dashboard.utils.role_validation.validate_assignable_role', return_value=(True, '')), \
             patch('dashboard.api.embedbuilder._req.patch', side_effect=RuntimeError('signed-url-secret')):
            response = self.send([('a.png', 10)], payload)
        self.assertFalse(response.json['success'])
        self.assertNotIn('signed-url-secret', response.get_data(as_text=True))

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

    def test_spooled_stream_and_prepared_request(self):
        import requests
        self.assertTrue(self.send([('large.png', 26*1024*1024)]).json['success'])
        stream = self.upload_streams[-1]
        self.assertTrue(stream.closed)  # Flask closes the parsed upload at teardown
        # requests must preserve a seekable file object, not pre-read its body.
        with tempfile.TemporaryFile() as f:
            f.truncate(26*1024*1024); f.seek(0)
            prepared = requests.Request('PUT', 'https://example.invalid', data=f).prepare()
            self.assertIs(prepared.body, f)
            self.assertEqual(prepared.headers['Content-Length'], str(26*1024*1024))

    def test_slot_count_mismatch_cleanup(self):
        self.slot_mismatch = True
        response = self.send([('a.png', 1), ('b.png', 1)])
        self.assertFalse(response.json['success'])
        self.assertEqual(self.deletes, ['https://discord.com/api/v10/attachments/uuid/a.png'])
        self.assertFalse(any(url.endswith('/messages') for url, _ in self.calls))

    def test_retry_cleanup_requires_explicit_cloud_identity(self):
        self.returned_attachments = [{'uploaded_filename': 'old/a.png'}]
        self.assertTrue(self.send([('a.png', 1)]).json['success'])
        self.assertEqual(self.deletes, ['https://discord.com/api/v10/attachments/uuid/a.png'])
        self.deletes.clear()
        self.returned_attachments = [{'uploaded_filename': 'uuid/a.png'}]
        self.assertTrue(self.send([('a.png', 1)]).json['success'])
        self.assertFalse(self.deletes)
        self.returned_attachments = [{'filename': 'a.png'}]
        self.assertTrue(self.send([('a.png', 1)]).json['success'])
        self.assertFalse(self.deletes)

    def test_icon_references_and_cleanup_path_validation(self):
        from dashboard.api.embedbuilder import _cleanup_uploads
        payload = {'embeds': [{'author': {'name': 'a', 'icon_url': 'attachment://a.png'},
                               'footer': {'text': 'b', 'icon_url': 'attachment://b.png'}}]}
        self.assertTrue(self.send([('a.png', 1), ('b.png', 1)], payload).json['success'])
        self.assertFalse(self.send([('a.png', 1)], payload).json['success'])
        _cleanup_uploads([{'upload_filename': '../messages/123'}, {'upload_filename': '/oops'}], 'token')
        self.assertFalse(self.deletes)

    def test_aggregate_and_early_request_limits(self):
        result = self.send([('a.png', 50 * 1024 * 1024), ('b.png', 50 * 1024 * 1024 + 1)])
        self.assertEqual(result.status_code, 413)
        self.assertEqual(result.json['error'], 'Attachments exceed the 100 MiB total limit.')
        self.assertFalse(self.calls)
        result = self.client.post('/api/embedbuilder/send', data=b'x',
            environ_overrides={'CONTENT_LENGTH': str(101 * 1024 * 1024 + 1)},
            headers={'X-CSRF-Token': 'test-csrf'})
        self.assertEqual(result.status_code, 413)
        self.assertFalse(self.calls)
        result.request.environ['wsgi.input'].close()
        result = self.client.post('/api/embedbuilder/send', data=b'x',
            environ_overrides={'CONTENT_LENGTH': None}, headers={'X-CSRF-Token': 'test-csrf'})
        self.assertEqual(result.status_code, 411)
        result.request.environ['wsgi.input'].close()

    def test_bad_input_and_untrusted_upload_hosts(self):
        from dashboard.api.embedbuilder import _upload_url_safe
        self.assertFalse(_upload_url_safe('https://evil.storage.googleapis.com/a'))
        self.assertFalse(_upload_url_safe('https://storage.googleapis.com/evil/a'))
        self.assertFalse(_upload_url_safe('https://discord-attachments-uploads-prd.storage.googleapis.com.evil.test/a'))
        self.assertFalse(_upload_url_safe('http://discord-attachments-uploads-prd.storage.googleapis.com/a'))
        self.assertTrue(_upload_url_safe('https://discord-attachments-uploads-prd.storage.googleapis.com/a'))
        self.assertEqual(self.send([('..', 1)]).status_code, 400)
        result = self.client.post('/api/embedbuilder/send', data={'channel_id': '123', 'payload_json': '[]'},
                                  headers={'X-CSRF-Token': 'test-csrf'})
        self.assertEqual(result.status_code, 400)
        result.request.environ['wsgi.input'].close()

    def test_put_redirect_cleanup_and_final_5xx_uncertain(self):
        self.put_status = 302
        self.assertFalse(self.send([('a.png', 1)]).json['success'])
        self.assertEqual(len(self.deletes), 1)
        self.deletes.clear(); self.put_status = 200; self.message_status = 503
        result = self.send([('a.png', 1)])
        self.assertTrue(result.json['uncertain'])
        self.assertFalse(self.deletes)
        self.message_status = 408
        result = self.send([('a.png', 1)])
        self.assertTrue(result.json['uncertain'])
        self.assertFalse(self.deletes)

    def test_unverified_limit_is_conservative(self):
        self.tier = None
        response = self.client.get('/api/embedbuilder/upload-limit')
        self.assertEqual(response.json, {'file_bytes_max': 20 * 1024 * 1024, 'total_bytes_max': 100 * 1024 * 1024, 'verified': False})
        self.assertFalse(self.send([('a.png', 20*1024*1024+1)]).json['success'])

if __name__ == '__main__':
    unittest.main(verbosity=2)
