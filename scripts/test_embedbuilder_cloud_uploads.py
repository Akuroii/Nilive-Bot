"""Offline Flask/Discord boundary regressions. Run: python scripts/test_embedbuilder_cloud_uploads.py"""
import asyncio
import base64
import io
import json
import os
import sys
import tempfile
import threading
import subprocess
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
        self.slot_timeout = False
        self.multipart_received = []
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
            if self.slot_timeout:
                import requests
                raise requests.exceptions.Timeout('slot timeout')
            uploads = [{'id': f['id'], 'upload_filename': 'uuid/' + f['filename'],
                        'upload_url': ('https://evil.test/secret' if self.bad_url else 'https://discord-attachments-uploads-prd.storage.googleapis.com/file?secret=abc')}
                       for f in kwargs['json']['files']]
            return Response(self.url_status, {'attachments': uploads[:-1] if self.slot_mismatch else uploads})
        if self.timeout: raise TimeoutError('do not leak signed URL')
        if 'data' in kwargs:
            from werkzeug.formparser import parse_form_data
            self.assertFalse(kwargs['allow_redirects'])
            env = {'wsgi.input': kwargs['data'], 'CONTENT_TYPE': kwargs['headers']['Content-Type'],
                   'CONTENT_LENGTH': kwargs['headers']['Content-Length'], 'REQUEST_METHOD': 'POST'}
            _, form, files = parse_form_data(env)
            try:
                self.multipart_received.append((json.loads(form['payload_json']),
                    [(f.filename, f.read()) for _, f in files.items(multi=True)]))
            finally:
                for _, f in files.items(multi=True):
                    f.close()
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
        self.bad_url = False; self.url_status = 429
        self.assertFalse(self.send([('a.png', 1)]).json['success'])

    def test_fallback_on_slot_rejection_preserves_image_and_nonce(self):
        self.url_status = 403
        payload = {'content': 'image', 'nonce': 'same', 'embeds': [{'image': {'url': 'attachment://a.png'}}]}
        result = self.send([('a.png', 4), ('b.png', 3)], payload)
        self.assertTrue(result.json['success'])
        sent, files = self.multipart_received[-1]
        self.assertEqual(sent['embeds'], payload['embeds'])
        self.assertEqual(sent['nonce'], 'same')
        self.assertTrue(sent['enforce_nonce'])
        self.assertEqual(files, [('a.png', b'\x00' * 4), ('b.png', b'\x00' * 3)])
        self.assertFalse(self.deletes)
        self.assertFalse(any('storage.googleapis.com' in url for url, _ in self.calls))

    def test_fallback_transmits_real_png_bytes(self):
        self.url_status = 404
        image = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')
        response = self.client.post('/api/embedbuilder/send', headers={'X-CSRF-Token': 'test-csrf'},
            data={'channel_id': '123', 'payload_json': json.dumps({'embeds': [{'thumbnail': {'url': 'attachment://pixel.png'}}]}),
                  'files': (io.BytesIO(image), 'pixel.png')})
        try:
            self.assertTrue(response.json['success'])
            self.assertEqual(self.multipart_received[-1][1], [('pixel.png', image)])
            self.assertEqual(self.multipart_received[-1][0]['embeds'][0]['thumbnail']['url'], 'attachment://pixel.png')
        finally:
            response.request.environ['wsgi.input'].close()

    def test_fallback_only_before_put_and_below_legacy_budget(self):
        self.slot_timeout = True
        self.assertTrue(self.send([('a.png', 4)]).json['success'])
        self.assertEqual(len(self.multipart_received), 1)
        self.assertFalse(self.send([('large.png', 25 * 1024 * 1024 + 1)]).json['success'])
        self.assertEqual(len(self.multipart_received), 1)
        self.slot_timeout = False; self.put_status = 500
        self.assertFalse(self.send([('a.png', 4)]).json['success'])
        self.assertEqual(len(self.multipart_received), 1)
        self.put_status = 200; self.timeout = True
        self.assertTrue(self.send([('a.png', 4)]).json['uncertain'])
        self.assertEqual(len(self.multipart_received), 1)

    def test_fallback_on_unavailable_slot_service_but_not_rate_limit(self):
        self.url_status = 503
        self.assertTrue(self.send([('a.png', 1)]).json['success'])
        self.assertEqual(len(self.multipart_received), 1)
        self.url_status = 429
        self.assertFalse(self.send([('b.png', 1)]).json['success'])
        self.assertEqual(len(self.multipart_received), 1)

    def test_fallback_default_tier_accepts_20_mib_file(self):
        self.tier = 0
        self.url_status = 404
        result = self.send([('default.png', 20 * 1024 * 1024)])
        self.assertTrue(result.json['success'])
        self.assertEqual(len(self.multipart_received[-1][1][0][1]), 20 * 1024 * 1024)

    def test_fallback_above_20_mib_within_request_limit(self):
        self.url_status = 404
        result = self.send([('large.png', 21 * 1024 * 1024), ('small.png', 1)])
        self.assertTrue(result.json['success'])
        self.assertEqual([len(data) for _, data in self.multipart_received[-1][1]], [21 * 1024 * 1024, 1])
        message_calls = [kwargs for url, kwargs in self.calls if url.endswith('/messages')]
        self.assertEqual(len(message_calls), 1)
        self.assertLessEqual(int(message_calls[0]['headers']['Content-Length']), 25 * 1024 * 1024)

    def test_fallback_rejects_oversized_multipart_before_message(self):
        self.url_status = 404
        result = self.send([('large.png', 25 * 1024 * 1024)])
        self.assertEqual(result.status_code, 413)
        self.assertNotIn('uncertain', result.json)
        self.assertEqual(self.multipart_received, [])
        self.assertFalse(any(url.endswith('/messages') for url, _ in self.calls))

    def test_fallback_still_obeys_per_file_guild_limit(self):
        self.tier = 0
        self.url_status = 404
        result = self.send([('large.png', 20 * 1024 * 1024 + 1)])
        self.assertFalse(result.json['success'])
        self.assertEqual(self.multipart_received, [])
        self.assertFalse(self.calls)

    def test_fallback_timeout_is_uncertain_without_second_attempt(self):
        self.url_status = 405
        self.timeout = True
        result = self.send([('a.png', 1)])
        self.assertTrue(result.json['uncertain'])
        self.assertEqual(len([url for url, _ in self.calls if url.endswith('/messages')]), 1)
        self.assertFalse(self.deletes)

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

    def test_concurrent_requests_rejected_before_parsing_and_released(self):
        entered = threading.Event()
        release = threading.Event()
        result = []
        original_put = self.put

        def blocking_put(url, **kwargs):
            entered.set()
            if not release.wait(10):
                raise TimeoutError('test timed out')
            return original_put(url, **kwargs)

        def send_first():
            try:
                client = dash.app.test_client()
                with client.session_transaction() as session:
                    session.update(user={'id': str(USER), 'username': 'test'}, guild_id=GUILD,
                                   expires_at=9999999999, csrf_token='test-csrf')
                response = client.post('/api/embedbuilder/send', headers={'X-CSRF-Token': 'test-csrf'},
                    data={'channel_id': '123', 'payload_json': json.dumps({'content': 'test'}),
                          'files': (io.BytesIO(b'first'), 'a.png')})
                result.append(response.json)
                response.request.environ['wsgi.input'].close()
            except Exception as exc:
                result.append(exc)

        with patch('dashboard.api.embedbuilder._req.put', side_effect=blocking_put):
            worker = threading.Thread(target=send_first)
            worker.start()
            try:
                self.assertTrue(entered.wait(10), 'first request reached cloud PUT')
                with patch.object(dash.app.request_class, '_load_form_data', side_effect=AssertionError('must not parse')):
                    busy = self.client.post('/api/embedbuilder/send', headers={'X-CSRF-Token': 'test-csrf'},
                                            data=b'not parsed', content_type='multipart/form-data; boundary=x')
                self.assertEqual(busy.status_code, 429)
                self.assertEqual(busy.headers['Retry-After'], '5')
                busy.request.environ['wsgi.input'].close()
            finally:
                release.set()
                worker.join(15)
            self.assertFalse(worker.is_alive())
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], dict)
        self.assertTrue(result[0]['success'])
        self.assertTrue(self.send([('second.png', 1)]).json['success'])

    def test_guard_released_after_failures_and_disconnect(self):
        self.assertEqual(self.send([('..', 1)]).status_code, 400)
        self.assertTrue(self.send([('valid.png', 1)]).json['success'])
        self.put_status = 500
        self.assertFalse(self.send([('bad.png', 1)]).json['success'])
        self.put_status = 200
        with patch('dashboard.api.embedbuilder._req.put', side_effect=TimeoutError('upload timeout')):
            self.assertFalse(self.send([('put-timeout.png', 1)]).json['success'])
        self.assertTrue(self.send([('after-timeout.png', 1)]).json['success'])
        self.timeout = True
        self.assertTrue(self.send([('uncertain.png', 1)]).json['uncertain'])
        self.timeout = False
        # Send-time destination verification seam: _resolve_destination
        # (replaced _verify_channel_in_guild when thread destinations landed).
        with patch('dashboard.api.embedbuilder._resolve_destination', side_effect=RuntimeError('simulated error')):
            with self.assertRaises(RuntimeError):
                self.send([('exception.png', 1)])
        self.assertTrue(self.send([('after.png', 1)]).json['success'])
        disconnected = self.client.post('/api/embedbuilder/send', data=b'partial',
            environ_overrides={'CONTENT_LENGTH': '500'}, content_type='multipart/form-data; boundary=x',
            headers={'X-CSRF-Token': 'test-csrf'})
        self.assertEqual(disconnected.status_code, 400)
        disconnected.request.environ['wsgi.input'].close()
        self.assertTrue(self.send([('after-disconnect.png', 1)]).json['success'])

    def test_lock_failure_is_fail_closed(self):
        with patch('dashboard.api.embedbuilder.fcntl.flock', side_effect=OSError('not available')):
            response = self.send([('a.png', 1)])
        self.assertEqual(response.status_code, 503)
        self.assertFalse(self.calls)
        self.assertTrue(self.send([('a.png', 1)]).json['success'])

    def test_lock_shared_across_processes_and_released_on_exit(self):
        script = ("import fcntl,os,tempfile,time; "
                  "p=os.path.join(tempfile.gettempdir(),'nero-embedbuilder-upload.lock'); "
                  "f=open(p,'a'); fcntl.flock(f,fcntl.LOCK_EX); "
                  "print('locked',flush=True); time.sleep(30)")
        child = subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'locked')
            self.assertEqual(self.send([('busy.png', 1)]).status_code, 429)
        finally:
            child.terminate()
            child.wait(timeout=10)
            child.stdout.close()
        self.assertTrue(self.send([('after-exit.png', 1)]).json['success'])

    def test_unverified_limit_is_conservative(self):
        self.tier = None
        response = self.client.get('/api/embedbuilder/upload-limit')
        self.assertEqual(response.json, {'file_bytes_max': 20 * 1024 * 1024, 'total_bytes_max': 100 * 1024 * 1024, 'verified': False})
        self.assertFalse(self.send([('a.png', 20*1024*1024+1)]).json['success'])

if __name__ == '__main__':
    unittest.main(verbosity=2)
