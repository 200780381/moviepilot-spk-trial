"""Local fixtures only: no GitHub calls, no NAS access, no package execution."""
import copy
import hashlib
import importlib.util
import io
import json
import pathlib
import tarfile
import tempfile
import threading
import types
import unittest
from unittest import mock
import urllib.parse
import urllib.error

SPEC = importlib.util.spec_from_file_location('lifer_sync', pathlib.Path(__file__).with_name('sync.py'))
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)


def add_member(archive, name, data):
    member = tarfile.TarInfo(name)
    member.size = len(data)
    archive.addfile(member, io.BytesIO(data))


def fixture(package='MoviePilot', version='3.2.18', info_checksum=True, bad_payload_md5=False,
            silent_upgrade=None):
    payload_buffer = io.BytesIO()
    with tarfile.open(fileobj=payload_buffer, mode='w:gz') as archive:
        add_member(archive, 'fixture.txt', b'fixture content, never executed\n')
    payload = payload_buffer.getvalue()
    info = (f'package="{package}"\nversion="{version}"\narch="apollolake x86_64"\n'
            'os_min_ver="7.2-64570"\n')
    if info_checksum:
        checksum = '0' * 32 if bad_payload_md5 else hashlib.md5(payload).hexdigest()
        info += f'checksum="{checksum}"\n'
    if silent_upgrade is not None:
        info += f'silent_upgrade="{silent_upgrade}"\n'
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w:') as archive:
        add_member(archive, 'INFO', info.encode())
        add_member(archive, 'package.tgz', payload)
    data = output.getvalue()
    tag = package.lower() + '-v' + version + '-test-r1'
    filename = package + '-' + version + '.spk'
    base = 'https://github.com/' + sync.DEFAULT_REPO + '/releases/download/' + tag + '/'
    entry = {'id': package, 'version': version, 'filename': filename, 'url': base + filename,
             'sha256': hashlib.sha256(data).hexdigest(), 'payload_sha256': hashlib.sha256(payload).hexdigest(),
             'size_bytes': len(data), 'architectures': ['apollolake', 'x86_64'],
             'os_min_ver': '7.2-64570', 'os_max_ver': None, 'dependencies': []}
    manifest = {'schema_version': 1, 'repository': sync.DEFAULT_REPO, 'release_tag': tag, 'packages': [entry]}
    release = {'tag_name': tag, 'draft': False, 'prerelease': False, 'published_at': '2026-12-01T00:00:00Z',
               'assets': [{'name': filename, 'browser_download_url': base + filename, 'size': len(data)},
                          {'name': 'manifest.json', 'browser_download_url': base + 'manifest.json', 'size': 1000}]}
    return data, manifest, release


class FakeHTTP:
    def __init__(self, data, manifest, release):
        self.data, self.manifest, self.release = data, manifest, release
        self.download_urls, self.index_calls = [], []
        self.started = 0

    def json(self, url, data=None, headers=None, internal=False):
        if internal:
            fields = {key: values[0] for key, values in urllib.parse.parse_qs(data.decode()).items()}
            self.index_calls.append(fields)
            if fields['operation'] == 'start':
                self.started += 1
                return {'type': 'progress', 'job': f'{self.started:032x}', 'after': 0, 'failed': 0}
            return {'type': 'complete', 'job': fields['job'], 'after': int(fields['after']) + 1, 'failed': 0}
        if url.startswith('https://api.github.com/repos/'):
            return [copy.deepcopy(self.release)] if 'page=1' in url else []
        if url.endswith('/manifest.json'):
            return copy.deepcopy(self.manifest)
        raise AssertionError('Unexpected fixture URL')

    def download(self, url, destination, size, sha):
        self.download_urls.append(url)
        sync.stream_to_file(io.BytesIO(self.data), destination, size, sha)


class RangeResponse(io.BytesIO):
    def __init__(self, data, status, headers, url):
        super().__init__(data)
        self.status, self.headers, self.url = status, headers, url

    def geturl(self):
        return self.url


class FakeRangeHTTP(sync.HTTP):
    def __init__(self, data, unsupported=False, bad_range=False, **kwargs):
        super().__init__(range_threshold=1, range_block_size=4096, **kwargs)
        self.data, self.unsupported, self.bad_range = data, unsupported, bad_range
        self.requests, self.request_lock = [], threading.Lock()
        self.cdn = 'https://release-assets.githubusercontent.com/fixture?signature=not-persisted'

    def _open(self, url, headers=None, data=None, internal=False, opener=None):
        requested = (headers or {}).get('Range')
        probe = 'bytes=0-%d' % (min(len(self.data), 1024) - 1)
        with self.request_lock:
            self.requests.append((url, requested))
        if not requested or (requested == probe and self.unsupported):
            return RangeResponse(self.data, 200, {'Content-Length': str(len(self.data))}, self.cdn)
        start, end = map(int, requested.removeprefix('bytes=').split('-'))
        body = self.data[start:end + 1]
        total = len(self.data) + (1 if self.bad_range and requested != probe else 0)
        return RangeResponse(body, 206, {'Content-Range': f'bytes {start}-{end}/{total}',
                                         'Content-Length': str(len(body))}, self.cdn)


class SyncFixtures(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.token = self.root / 'token'
        self.token.write_text('fixture-token-not-a-real-secret')
        self.args = types.SimpleNamespace(repo=sync.DEFAULT_REPO, app_root=self.root / 'app',
                                          state_dir=self.root / 'state', index_url='http://web:8081/?action=fixture',
                                          token_file=self.token, arch='apollolake', cpu_arch='x86_64',
                                          dsm_version='7.4.1-90080')

    def worker(self, **kwargs):
        data, manifest, release = fixture(**kwargs)
        http = FakeHTTP(data, manifest, release)
        return sync.Synchronizer(self.args, http), http

    def test_normal_package_publishes_and_indexes_then_skips_repeat(self):
        worker, http = self.worker()
        result = worker.run_once()
        self.assertEqual(result, {'changed': 1, 'errors': 0, 'discovered': 1})
        destination = worker.packages / http.manifest['packages'][0]['filename']
        self.assertEqual(destination.read_bytes(), http.data)
        self.assertFalse(worker.state['index_dirty'])
        self.assertEqual([row['operation'] for row in http.index_calls], ['start', 'step', 'start', 'step'])
        second = sync.Synchronizer(self.args, http).run_once()
        self.assertEqual(second['changed'], 0)
        self.assertEqual(len(http.download_urls), 1)

    def test_bad_hash_preserves_old_package_and_never_indexes(self):
        worker, http = self.worker()
        old = worker.packages / 'previous-good.spk'
        old.write_bytes(b'previous known good package')
        http.manifest['packages'][0]['sha256'] = '0' * 64
        result = worker.run_once()
        self.assertEqual(result['errors'], 1)
        self.assertEqual(old.read_bytes(), b'previous known good package')
        self.assertFalse((worker.packages / http.manifest['packages'][0]['filename']).exists())
        self.assertEqual(http.index_calls, [])

    def test_non_allowlisted_package_is_not_downloaded(self):
        worker, http = self.worker(package='UnwantedApp')
        result = worker.run_once()
        self.assertEqual(result, {'changed': 0, 'errors': 0, 'discovered': 0})
        self.assertEqual(http.download_urls, [])
        self.assertEqual(http.index_calls, [])

    def test_official_style_package_without_info_checksum_uses_payload_sha(self):
        worker, http = self.worker(package='Tailscale', version='1.104.7-700104007', info_checksum=False)
        result = worker.run_once()
        self.assertEqual(result['changed'], 1)
        self.assertEqual(result['errors'], 0)

    def test_payload_md5_rejects_package_even_when_whole_spk_sha_is_valid(self):
        worker, http = self.worker(bad_payload_md5=True)
        result = worker.run_once()
        self.assertEqual(result['changed'], 0)
        self.assertEqual(result['errors'], 1)
        self.assertEqual(http.index_calls, [])

    def test_silent_upgrade_true_values_are_rejected(self):
        for value in ('yes', 'true', '1', 'YES'):
            with self.subTest(value=value):
                data, manifest, _ = fixture(silent_upgrade=value)
                path = self.root / ('silent-' + value + '.spk')
                path.write_bytes(data)
                with self.assertRaisesRegex(sync.SyncError, '^silent_upgrade_not_allowed$'):
                    sync.validate_spk(path, manifest['packages'][0])

    def test_manifest_url_cannot_escape_the_release_asset(self):
        worker, http = self.worker()
        http.manifest['packages'][0]['url'] = 'https://github.com/other/repo/releases/download/a/evil.spk'
        result = worker.run_once()
        self.assertEqual(result['errors'], 1)
        self.assertEqual(http.download_urls, [])

    def test_index_checkpoint_survives_lost_connection_and_resumes_step(self):
        state = {'index_dirty': True, 'index_pass': 0, 'index_job': None}
        path = self.root / 'checkpoint.json'
        def save():
            sync.save_json(path, state)
        class InterruptedHTTP:
            def json(inner, url, data=None, headers=None, internal=False):
                fields = urllib.parse.parse_qs(data.decode())
                if fields['operation'] == ['start']:
                    return {'type': 'progress', 'job': 'a' * 32, 'after': 7, 'failed': 0}
                raise sync.SyncError('fixture_connection_lost')
        indexer = sync.Indexer(InterruptedHTTP(), self.args.index_url, self.token, state, save)
        with self.assertRaises(sync.SyncError):
            indexer.run()
        recovered = json.loads(path.read_text())
        self.assertEqual(recovered['index_job'], {'job': 'a' * 32, 'after': 7})
        self.assertTrue(recovered['index_dirty'])
        calls = []
        class ResumeHTTP:
            def json(inner, url, data=None, headers=None, internal=False):
                fields = {key: values[0] for key, values in urllib.parse.parse_qs(data.decode()).items()}
                calls.append(fields)
                if fields['operation'] == 'start':
                    return {'type': 'progress', 'job': 'b' * 32, 'after': 0, 'failed': 0}
                return {'type': 'complete', 'job': fields['job'], 'after': int(fields['after']) + 1, 'failed': 0}
        state.clear()
        state.update(recovered)
        sync.Indexer(ResumeHTTP(), self.args.index_url, self.token, state, save).run()
        self.assertEqual(calls[0], {'operation': 'step', 'job': 'a' * 32, 'after': '7'})
        self.assertFalse(state['index_dirty'])
        self.assertIsNone(state['index_job'])

    def test_github_authorization_is_not_forwarded_to_artifact_storage(self):
        client = sync.HTTP(github_token='fixture-github-token')
        calls = []
        class FakeOpener:
            def open(inner, request, timeout):
                calls.append((request.full_url, request.get_header('Authorization')))
                if len(calls) == 1:
                    raise urllib.error.HTTPError(request.full_url, 302, 'redirect',
                                                 {'Location': 'https://release-assets.githubusercontent.com/fixture'}, io.BytesIO(b''))
                return io.BytesIO(b'fixture')
        client.opener = FakeOpener()
        response = client._open('https://api.github.com/repos/fixture/repo/releases')
        self.assertEqual(response.read(), b'fixture')
        self.assertEqual(calls[0][1], 'Bearer fixture-github-token')
        self.assertIsNone(calls[1][1])

    def test_parallel_range_download_and_bounded_sixteen_workers(self):
        data = bytes(range(256)) * 256
        sha = hashlib.sha256(data).hexdigest()
        path = self.root / 'candidate.partial'
        client = FakeRangeHTTP(data, download_workers=16)
        factory = sync.concurrent.futures.ThreadPoolExecutor
        with mock.patch.object(sync.concurrent.futures, 'ThreadPoolExecutor', wraps=factory) as pool:
            client.download('https://github.com/fixture/repo/releases/download/a/example.spk', path, len(data), sha)
            self.assertEqual(pool.call_args.kwargs['max_workers'], 16)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(client.requests[0][1], 'bytes=0-1023')
        self.assertTrue(all(url == client.cdn for url, requested in client.requests[1:]))
        cache = self.root / (sha + '.parts')
        self.assertEqual(len(list(cache.glob('*.part'))), 16)
        for metadata in cache.glob('*.json'):
            self.assertNotIn('signature', metadata.read_text())
        with self.assertRaisesRegex(sync.SyncError, 'download_workers_out_of_range'):
            FakeRangeHTTP(data, download_workers=17)

    def test_range_resume_reuses_complete_chunks_and_refetches_only_missing_one(self):
        data = bytes(range(256)) * 48
        sha = hashlib.sha256(data).hexdigest()
        path = self.root / 'resumed.partial'
        client = FakeRangeHTTP(data, download_workers=4)
        source = 'https://github.com/fixture/repo/releases/download/a/example.spk'
        client.download(source, path, len(data), sha)
        cache = self.root / (sha + '.parts')
        part = cache / ('%012d-%012d.part' % (4096, 8191))
        part.unlink()
        part.with_suffix('.json').unlink()
        path.unlink()
        client.requests.clear()
        client.download(source, path, len(data), sha)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual([requested for _, requested in client.requests], ['bytes=0-1023', 'bytes=4096-8191'])

    def test_range_unsupported_falls_back_to_checked_single_stream(self):
        data = b'fallback fixture data' * 100
        path = self.root / 'fallback.partial'
        client = FakeRangeHTTP(data, unsupported=True, download_workers=4)
        client.download('https://github.com/fixture/repo/releases/download/a/example.spk', path,
                        len(data), hashlib.sha256(data).hexdigest())
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual([requested for _, requested in client.requests], ['bytes=0-1023', None])

    def test_truncated_range_body_is_retried_then_verified(self):
        data = b'retry fixture' * 1000
        path = self.root / 'retry.partial'
        class TruncatedOnce(FakeRangeHTTP):
            truncated = False
            def _open(inner, url, headers=None, **kwargs):
                response = super()._open(url, headers=headers, **kwargs)
                requested = (headers or {}).get('Range')
                with inner.request_lock:
                    truncate = requested not in (None, 'bytes=0-1023') and not inner.truncated
                    if truncate:
                        inner.truncated = True
                if truncate:
                    body, response_headers, final_url = response.getvalue(), response.headers, response.geturl()
                    response.close()
                    return RangeResponse(body[:-1], 206, response_headers, final_url)
                return response
        client = TruncatedOnce(data, download_workers=4)
        client.download('https://github.com/fixture/repo/releases/download/a/example.spk', path,
                        len(data), hashlib.sha256(data).hexdigest())
        self.assertTrue(client.truncated)
        self.assertEqual(path.read_bytes(), data)
        self.assertGreater(len(client.requests), 1 + (len(data) + 4095) // 4096)

    def test_wrong_range_is_rejected_without_overwriting_partial_or_stream_fallback(self):
        data = b'correct content' * 1000
        path = self.root / 'wrong-range.partial'
        path.write_bytes(b'previous partial, not a published package')
        client = FakeRangeHTTP(data, bad_range=True, download_workers=4)
        with self.assertRaisesRegex(sync.SyncError, 'range_header_mismatch'):
            client.download('https://github.com/fixture/repo/releases/download/a/example.spk', path,
                            len(data), hashlib.sha256(data).hexdigest())
        self.assertEqual(path.read_bytes(), b'previous partial, not a published package')
        self.assertTrue(all(requested is not None for _, requested in client.requests))


if __name__ == '__main__':
    unittest.main(verbosity=2)
