#!/usr/bin/env python3
"""Pull allowlisted SPKs from published GitHub releases; never install packages."""
import argparse
import concurrent.futures
import contextlib
import hashlib
import http.client
import json
import logging
import logging.handlers
import os
import pathlib
import re
import signal
import socket
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_SPK = 1024 ** 3
MAX_JSON = 4 * 1024 ** 2
ALLOWLIST = frozenset({'MoviePilot', 'Tailscale'})
DEFAULT_REPO = '200780381/moviepilot-spk-trial'
VERSION_RE = re.compile(r'^\d+(?:\.\d+){1,3}(?:-\d+)?$')
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.+-]{0,190}\.spk$')
SHA_RE = re.compile(r'^[0-9a-f]{64}$')
STOP = False


class SyncError(Exception):
    """Messages are fixed codes, never HTTP bodies or signed download URLs."""


class RetryableTransfer(SyncError):
    """A truncated body may be retried; range identity errors may not."""


def utc_now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def log(event, **fields):
    logging.info(json.dumps({'time': utc_now(), 'event': event, **fields}, ensure_ascii=True))


def load_json(path, default):
    if not path.exists():
        return default
    try:
        with path.open(encoding='utf-8') as stream:
            return json.load(stream)
    except (OSError, ValueError):
        raise SyncError('state_unreadable') from None


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.new')
    with temporary.open('w', encoding='utf-8') as stream:
        os.chmod(temporary, 0o600)
        json.dump(value, stream, ensure_ascii=True, sort_keys=True)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


class FileLock:
    def __init__(self, path, wait=0):
        self.path, self.wait, self.stream = path, wait, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open('a+b')
        deadline = time.monotonic() + self.wait
        while True:
            try:
                if os.name == 'nt':
                    import msvcrt
                    self.stream.seek(0)
                    if not self.stream.read(1):
                        self.stream.write(b'0')
                        self.stream.flush()
                    self.stream.seek(0)
                    msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    self.stream.close()
                    raise SyncError('writer_busy') from None
                time.sleep(0.2)

    def __exit__(self, *_):
        if self.stream:
            if os.name == 'nt':
                import msvcrt
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
            self.stream.close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def trusted_https(url):
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ''
    return (parsed.scheme == 'https' and parsed.username is None and parsed.password is None
            and parsed.port in (None, 443)
            and (host in {'github.com', 'api.github.com', 'objects.githubusercontent.com',
                          'release-assets.githubusercontent.com'}
                 or host.endswith('.blob.core.windows.net')
                 or host.endswith('.actions.githubusercontent.com')))


def stream_to_file(response, destination, expected_size, expected_sha, deadline=None, progress=None):
    digest, size = hashlib.sha256(), 0
    deadline = deadline if deadline is not None else time.monotonic() + 1800
    if destination.is_symlink():
        raise SyncError('staging_symlink_rejected')
    with destination.open('wb') as stream:
        os.chmod(destination, 0o600)
        while True:
            if STOP:
                raise SyncError('interrupted_download_partial_retained')
            if time.monotonic() > deadline:
                raise SyncError('download_time_budget_exceeded')
            block = response.read(64 * 1024)
            if not block:
                break
            size += len(block)
            if size > expected_size or size > MAX_SPK:
                raise SyncError('download_size_exceeded')
            digest.update(block)
            stream.write(block)
            if progress:
                progress(size)
        stream.flush()
        os.fsync(stream.fileno())
    if size != expected_size or digest.hexdigest() != expected_sha:
        raise SyncError('download_integrity_mismatch')


class HTTP:
    def __init__(self, github_token=None, timeout=30, attempts=3, download_workers=8,
                 download_budget=1800, range_threshold=8 * 1024 ** 2, range_block_size=2 * 1024 ** 2):
        if not 1 <= download_workers <= 16:
            raise SyncError('download_workers_out_of_range')
        self.github_token = github_token
        self.timeout, self.attempts = timeout, attempts
        self.download_workers, self.download_budget = download_workers, download_budget
        self.range_threshold, self.range_block_size = range_threshold, range_block_size
        self.opener = urllib.request.build_opener(NoRedirect())

    def _open(self, url, headers=None, data=None, internal=False, opener=None):
        first = url
        for _ in range(6):
            if not internal and not trusted_https(url):
                raise SyncError('untrusted_redirect')
            parsed = urllib.parse.urlsplit(url)
            request_headers = {'User-Agent': 'lifer-spk-sync/1', 'Accept-Encoding': 'identity'}
            if headers:
                request_headers.update(headers)
            # A GitHub credential never leaves api.github.com, including redirects.
            if self.github_token and parsed.hostname == 'api.github.com' and not internal:
                request_headers['Authorization'] = 'Bearer ' + self.github_token
            if url != first:
                request_headers.pop('Authorization', None)
            request = urllib.request.Request(url, headers=request_headers, data=data)
            try:
                return (opener or self.opener).open(request, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                if exc.code in (301, 302, 303, 307, 308):
                    if internal or data is not None:
                        exc.close()
                        raise SyncError('index_redirect_rejected') from None
                    location = urllib.parse.urljoin(url, exc.headers.get('Location', ''))
                    exc.close()
                    if not trusted_https(location):
                        raise SyncError('untrusted_redirect') from None
                    url = location
                    continue
                raise
        raise SyncError('redirect_limit')

    def _retry(self, operation):
        for attempt in range(self.attempts):
            try:
                return operation()
            except urllib.error.HTTPError as exc:
                code = exc.code
                exc.close()
                if code not in (408, 409, 429, 500, 502, 503, 504):
                    raise SyncError('http_' + str(code)) from None
                error = SyncError('http_' + str(code))
            except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError, http.client.HTTPException):
                error = SyncError('network_failure')
            except RetryableTransfer as exc:
                error = exc
            if attempt + 1 == self.attempts:
                raise error
            time.sleep(min(2 ** attempt, 4))

    def json(self, url, data=None, headers=None, internal=False):
        def operation():
            with self._open(url, data=data, headers=headers, internal=internal) as response:
                body = response.read(MAX_JSON + 1)
            if len(body) > MAX_JSON:
                raise SyncError('json_too_large')
            try:
                return json.loads(body)
            except (ValueError, UnicodeError):
                raise SyncError('invalid_json') from None
        return self._retry(operation)

    @staticmethod
    def _check_range(response, start, end, total):
        if getattr(response, 'status', None) != 206:
            raise SyncError('range_status_invalid')
        header = response.headers.get('Content-Range', '').strip()
        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', header, re.I)
        if not match or tuple(map(int, match.groups())) != (start, end, total):
            raise SyncError('range_header_mismatch')
        length = response.headers.get('Content-Length')
        if length is not None and (not str(length).isdigit() or int(length) != end - start + 1):
            raise SyncError('range_length_header_mismatch')
        if response.headers.get('Content-Encoding', 'identity').lower() not in ('', 'identity'):
            raise SyncError('range_content_encoding_rejected')

    def _range_probe(self, url, total):
        probe_size = min(total, 1024)
        def probe():
            try:
                with self._open(url, headers={'Range': 'bytes=0-%d' % (probe_size - 1)}) as response:
                    if getattr(response, 'status', None) == 200:
                        return None
                    self._check_range(response, 0, probe_size - 1, total)
                    if len(response.read(probe_size + 1)) != probe_size:
                        raise SyncError('range_probe_length_mismatch')
                    final_url = response.geturl()
                    if not trusted_https(final_url):
                        raise SyncError('range_probe_untrusted_destination')
                    return final_url
            except urllib.error.HTTPError as exc:
                if exc.code in (400, 405, 416, 501):
                    exc.close()
                    return None
                raise
        return self._retry(probe)

    @staticmethod
    def _cached_part(path, metadata_path, start, end):
        if path.is_symlink() or metadata_path.is_symlink() or not path.is_file() or not metadata_path.is_file():
            return False
        try:
            metadata = load_json(metadata_path, {})
            if (metadata.get('start') != start or metadata.get('end') != end
                    or path.stat().st_size != end - start + 1
                    or not SHA_RE.fullmatch(str(metadata.get('sha256', '')))):
                return False
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(64 * 1024), b''):
                    digest.update(block)
            return digest.hexdigest() == metadata['sha256']
        except (OSError, SyncError):
            return False

    def _download_ranges(self, final_url, destination, size, sha, deadline, progress):
        # Only the content identity and local chunk digests are persisted; never signed URLs.
        part_dir = destination.parent / (sha + '.parts')
        if part_dir.is_symlink():
            raise SyncError('range_directory_symlink_rejected')
        part_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        identity = {'schema_version': 1, 'sha256': sha, 'size_bytes': size, 'block_size': self.range_block_size}
        identity_path = part_dir / 'identity.json'
        if identity_path.exists() and load_json(identity_path, {}) != identity:
            raise SyncError('range_cache_identity_mismatch')
        save_json(identity_path, identity)
        cancel = threading.Event()
        ranges, pending_ranges = [], []
        for start in range(0, size, self.range_block_size):
            end = min(start + self.range_block_size, size) - 1
            path = part_dir / ('%012d-%012d.part' % (start, end))
            metadata_path = path.with_suffix('.json')
            item = (start, end, path, metadata_path)
            ranges.append(item)
            if self._cached_part(path, metadata_path, start, end):
                progress.update(start, end - start + 1, completed=True)
            else:
                pending_ranges.append(item)
        progress.emit('download_range_begin', workers=min(self.download_workers, len(pending_ranges)),
                      block_size=self.range_block_size, reused_chunks=len(ranges) - len(pending_ranges))

        def fetch(item):
            start, end, path, metadata_path = item
            temporary = path.with_suffix('.partial')
            if temporary.is_symlink():
                raise SyncError('range_partial_symlink_rejected')
            expected_length = end - start + 1
            # Each worker gets independent urllib handlers, without cookies or shared auth state.
            worker_opener = urllib.request.build_opener(NoRedirect())
            def operation():
                if STOP or cancel.is_set():
                    raise SyncError('range_download_interrupted')
                if time.monotonic() > deadline:
                    raise SyncError('download_time_budget_exceeded')
                progress.update(start, 0)
                with self._open(final_url, headers={'Range': 'bytes=%d-%d' % (start, end)},
                                opener=worker_opener) as response:
                    self._check_range(response, start, end, size)
                    digest, received = hashlib.sha256(), 0
                    with temporary.open('wb') as output:
                        os.chmod(temporary, 0o600)
                        while True:
                            if STOP or cancel.is_set():
                                raise SyncError('range_download_interrupted')
                            if time.monotonic() > deadline:
                                raise SyncError('download_time_budget_exceeded')
                            block = response.read(min(64 * 1024, expected_length - received + 1))
                            if not block:
                                break
                            received += len(block)
                            if received > expected_length:
                                raise SyncError('range_body_too_large')
                            digest.update(block)
                            output.write(block)
                            progress.update(start, received)
                        output.flush()
                        os.fsync(output.fileno())
                    if received != expected_length:
                        raise RetryableTransfer('range_body_length_mismatch')
                os.replace(temporary, path)
                save_json(metadata_path, {'start': start, 'end': end, 'sha256': digest.hexdigest()})
                progress.update(start, expected_length, completed=True)
            return self._retry(operation)

        if pending_ranges:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(self.download_workers, len(pending_ranges)))
            futures = {pool.submit(fetch, item) for item in pending_ranges}
            try:
                while futures:
                    completed, futures = concurrent.futures.wait(futures, timeout=1,
                                                                 return_when=concurrent.futures.FIRST_COMPLETED)
                    progress.maybe_emit()
                    if STOP or time.monotonic() > deadline:
                        raise SyncError('download_time_budget_exceeded_or_interrupted')
                    for future in completed:
                        future.result()
            finally:
                cancel.set()
                for future in futures:
                    future.cancel()
                pool.shutdown(wait=True, cancel_futures=True)
        if destination.is_symlink():
            raise SyncError('staging_symlink_rejected')
        digest, assembled = hashlib.sha256(), 0
        with destination.open('wb') as output:
            os.chmod(destination, 0o600)
            for start, end, path, metadata_path in ranges:
                if STOP or time.monotonic() > deadline:
                    raise SyncError('download_time_budget_exceeded_or_interrupted')
                if not self._cached_part(path, metadata_path, start, end):
                    raise SyncError('range_cache_changed_before_assembly')
                with path.open('rb') as source:
                    for block in iter(lambda: source.read(64 * 1024), b''):
                        digest.update(block)
                        output.write(block)
                        assembled += len(block)
            output.flush()
            os.fsync(output.fileno())
        if assembled != size or digest.hexdigest() != sha:
            raise SyncError('range_assembled_integrity_mismatch')

    def download(self, url, destination, size, sha):
        deadline = time.monotonic() + self.download_budget
        progress = DownloadProgress(size)
        progress.emit('download_begin', workers=self.download_workers, budget_seconds=self.download_budget)
        if size >= self.range_threshold and self.download_workers > 1:
            final_url = self._range_probe(url, size)
            if final_url is not None:
                self._download_ranges(final_url, destination, size, sha, deadline, progress)
                progress.emit('download_complete', sha256=sha)
                return
            progress.emit('download_range_unsupported_stream_fallback')
        def operation():
            if time.monotonic() > deadline:
                raise SyncError('download_time_budget_exceeded')
            with self._open(url) as response:
                length = response.headers.get('Content-Length')
                if length is not None and int(length) != size:
                    raise SyncError('content_length_mismatch')
                def update(received):
                    progress.update(0, received)
                    progress.maybe_emit()
                stream_to_file(response, destination, size, sha, deadline=deadline, progress=update)
        self._retry(operation)
        progress.update(0, size, completed=True)
        progress.emit('download_complete', sha256=sha)


class DownloadProgress:
    def __init__(self, total):
        self.total, self.values, self.completed = total, {}, set()
        self.lock = threading.Lock()
        self.started = self.last_log = time.monotonic()

    def update(self, key, received, completed=False):
        with self.lock:
            self.values[key] = received
            if completed:
                self.completed.add(key)

    def emit(self, event, **fields):
        with self.lock:
            received = sum(self.values.values())
            verified = sum(self.values[key] for key in self.completed)
        now = time.monotonic()
        self.last_log = now
        log(event, received_bytes=received, verified_chunk_bytes=verified, total_bytes=self.total,
            percent=round(100 * received / self.total, 1), elapsed_seconds=round(now - self.started, 1), **fields)

    def maybe_emit(self):
        if time.monotonic() - self.last_log >= 30:
            self.emit('download_progress')


def package_version(value):
    if not isinstance(value, str) or len(value) > 64 or not VERSION_RE.fullmatch(value):
        raise SyncError('invalid_package_version')
    main, _, revision = value.partition('-')
    numbers = [int(part) for part in main.split('.')]
    return tuple(numbers + [0] * (4 - len(numbers)) + [int(revision or 0)])


def dsm_version(value):
    if not isinstance(value, str) or len(value) > 64 or not re.fullmatch(r'\d+(?:\.\d+){1,2}-\d+', value):
        raise SyncError('invalid_dsm_version')
    main, build = value.split('-')
    numbers = [int(part) for part in main.split('.')]
    return tuple(numbers + [0] * (3 - len(numbers)) + [int(build)])


def asset_map(release, repository):
    tag = release.get('tag_name')
    if not isinstance(tag, str) or not re.fullmatch(r'[A-Za-z0-9._+-]{1,180}', tag):
        raise SyncError('invalid_release_tag')
    result = {}
    assets = release.get('assets', [])
    if not isinstance(assets, list) or len(assets) > 1000:
        raise SyncError('release_assets_invalid')
    for asset in assets:
        if not isinstance(asset, dict) or not isinstance(asset.get('name'), str):
            raise SyncError('release_asset_invalid')
        name = asset.get('name')
        url = asset.get('browser_download_url')
        expected = 'https://github.com/' + repository + '/releases/download/' + urllib.parse.quote(tag, safe='') + '/' + urllib.parse.quote(str(name), safe='')
        if name in result or url != expected:
            raise SyncError('release_asset_url_mismatch')
        result[name] = asset
    return result


def candidates_from_manifest(manifest, release, repository, arch, cpu_arch, dsm):
    if (not isinstance(manifest, dict) or manifest.get('schema_version') != 1
            or manifest.get('repository') != repository
            or manifest.get('release_tag') != release.get('tag_name')):
        raise SyncError('manifest_identity_mismatch')
    entries = manifest.get('packages')
    if not isinstance(entries, list) or not 1 <= len(entries) <= 16:
        raise SyncError('manifest_packages_invalid')
    assets = asset_map(release, repository)
    candidates = []
    for original in entries:
        if not isinstance(original, dict):
            raise SyncError('manifest_entry_invalid')
        if original.get('id') not in ALLOWLIST:
            continue
        entry = dict(original)
        package_version(entry.get('version'))
        name, size, sha = entry.get('filename'), entry.get('size_bytes'), entry.get('sha256')
        if (not isinstance(name, str) or not NAME_RE.fullmatch(name)
                or type(size) is not int or not 0 < size <= MAX_SPK
                or not isinstance(sha, str) or not SHA_RE.fullmatch(sha)
                or not isinstance(entry.get('payload_sha256'), str)
                or not SHA_RE.fullmatch(entry['payload_sha256'])):
            raise SyncError('manifest_file_invalid')
        asset = assets.get(name)
        if (not asset or asset.get('size') != size or entry.get('url') != asset.get('browser_download_url')):
            raise SyncError('manifest_asset_mismatch')
        architectures = entry.get('architectures')
        if (not isinstance(architectures, list) or not architectures
                or any(not isinstance(value, str) or not re.fullmatch(r'[a-z0-9_]+', value) for value in architectures)):
            raise SyncError('manifest_arch_invalid')
        minimum = dsm_version(entry.get('os_min_ver'))
        maximum = dsm_version(entry['os_max_ver']) if entry.get('os_max_ver') else None
        if not set(architectures).intersection({arch, cpu_arch, 'noarch'}):
            continue
        if dsm < minimum or (maximum is not None and dsm > maximum):
            continue
        entry['release_tag'] = release['tag_name']
        candidates.append(entry)
    return candidates


def validate_spk(path, entry):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != entry['size_bytes']:
        raise SyncError('spk_file_invalid')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    if digest.hexdigest() != entry['sha256']:
        raise SyncError('spk_sha256_mismatch')
    required = {}
    try:
        with tarfile.open(path, 'r:') as archive:
            count = 0
            for member in archive:
                count += 1
                name = pathlib.PurePosixPath(member.name)
                if (count > 4096 or member.size > MAX_SPK or member.issparse()
                        or name.is_absolute() or '..' in name.parts or '\\' in member.name):
                    raise SyncError('spk_archive_invalid')
                normalized = member.name[2:] if member.name.startswith('./') else member.name
                if normalized in {'INFO', 'package.tgz'}:
                    if normalized in required or not member.isfile():
                        raise SyncError('spk_archive_duplicate')
                    required[normalized] = member
            if set(required) != {'INFO', 'package.tgz'} or required['INFO'].size > 128 * 1024:
                raise SyncError('spk_required_members_missing')
            raw = archive.extractfile(required['INFO']).read()
            text = raw.decode('utf-8')
            info = {}
            for line in text.splitlines():
                match = re.fullmatch(r'([A-Za-z0-9_]+)\s*=\s*"([^\r\n]*)"\s*', line)
                if match:
                    key, value = match.groups()
                    if key in info:
                        raise SyncError('spk_info_duplicate')
                    info[key] = value
            if info.get('package') != entry['id'] or info.get('version') != entry['version']:
                raise SyncError('spk_info_identity_mismatch')
            if info.get('silent_upgrade', '').strip().lower() in {'yes', 'true', '1'}:
                raise SyncError('silent_upgrade_not_allowed')
            if set(info.get('arch', '').split()) != set(entry['architectures']):
                raise SyncError('spk_info_arch_mismatch')
            if info.get('os_min_ver') != entry['os_min_ver'] or (info.get('os_max_ver') or None) != (entry.get('os_max_ver') or None):
                raise SyncError('spk_info_dsm_mismatch')
            if 'dependencies' in entry and info.get('install_dep_packages', '').split(':') != (entry['dependencies'] or ['']):
                raise SyncError('spk_info_dependencies_mismatch')
            payload_sha, payload_md5 = hashlib.sha256(), hashlib.md5()
            with archive.extractfile(required['package.tgz']) as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    payload_sha.update(block)
                    payload_md5.update(block)
            if payload_sha.hexdigest() != entry['payload_sha256']:
                raise SyncError('spk_payload_sha256_mismatch')
            if info.get('checksum') and payload_md5.hexdigest() != info['checksum'].lower():
                raise SyncError('spk_payload_checksum_mismatch')
    except (tarfile.TarError, UnicodeError, EOFError, KeyError):
        raise SyncError('spk_archive_unreadable') from None
    return info


class Indexer:
    def __init__(self, http, url, token_file, state, save):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {'http', 'https'} or parsed.hostname not in {'web', 'localhost', '127.0.0.1'} or parsed.username or parsed.password:
            raise SyncError('index_url_not_internal')
        self.http, self.url, self.token_file = http, url, token_file
        self.state, self.save = state, save

    def request(self, fields):
        token = self.token_file.read_text(encoding='utf-8').strip()
        if not token or '\n' in token or '\r' in token:
            raise SyncError('index_token_unavailable')
        result = self.http.json(self.url, data=urllib.parse.urlencode(fields).encode(),
                                headers={'Authorization': 'Bearer ' + token,
                                         'Content-Type': 'application/x-www-form-urlencoded'}, internal=True)
        if (not isinstance(result, dict) or result.get('type') not in {'progress', 'complete'}
                or not re.fullmatch(r'[0-9a-f]{32}', str(result.get('job', '')))
                or type(result.get('after')) is not int or not 0 <= result['after'] < 10 ** 12
                or type(result.get('failed')) is not int or result['failed'] < 0):
            raise SyncError('index_response_invalid')
        return result

    def run(self):
        # Two passes cover a prior web-started job whose file snapshot predates a rename.
        for _ in range(1000):
            checkpoint = self.state.get('index_job')
            if checkpoint:
                result = self.request({'operation': 'step', 'job': checkpoint['job'], 'after': str(checkpoint['after'])})
            else:
                result = self.request({'operation': 'start', 'mode': 'incremental'})
            self.state['index_job'] = {'job': result['job'], 'after': result['after']}
            self.save()
            if result['type'] == 'complete':
                if result['failed']:
                    raise SyncError('index_contains_failed_packages')
                self.state['index_job'] = None
                self.state['index_pass'] = self.state.get('index_pass', 0) + 1
                if self.state['index_pass'] >= 2:
                    self.state['index_dirty'] = False
                    self.state['index_pass'] = 0
                    self.state['last_index_success'] = utc_now()
                    self.save()
                    log('index_complete', failed=0)
                    return
                self.save()
            if STOP:
                raise SyncError('interrupted_index_checkpoint_saved')
        raise SyncError('index_step_limit_checkpoint_saved')


class Synchronizer:
    def __init__(self, args, http):
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', args.repo):
            raise SyncError('invalid_repository')
        self.args, self.http = args, http
        self.state_path = args.state_dir / 'state.json'
        self.packages = args.app_root / 'packages'
        self.staging = self.packages / '.sync-staging'
        self.runtime = args.app_root / 'runtime'
        for directory in (args.state_dir, self.packages, self.staging, self.runtime):
            directory.mkdir(parents=True, exist_ok=True)
        self.state = load_json(self.state_path, {'schema_version': 1, 'repository': args.repo, 'packages': {}, 'files': {}, 'index_dirty': False, 'index_pass': 0, 'index_job': None})
        if self.state.get('schema_version') != 1 or not isinstance(self.state.get('packages'), dict) or not isinstance(self.state.get('files'), dict):
            raise SyncError('state_schema_invalid')
        if self.state.get('repository', args.repo) != args.repo:
            raise SyncError('state_repository_mismatch')
        self.indexer = Indexer(http, args.index_url, args.token_file, self.state, self.save)

    def save(self):
        save_json(self.state_path, self.state)

    def discover(self):
        selected, blocked, errors = {}, set(), 0
        log('discover_begin')
        for page in (1, 2):
            log('release_page_begin', page=page)
            url = 'https://api.github.com/repos/' + self.args.repo + '/releases?per_page=100&page=' + str(page)
            releases = self.http.json(url)
            if not isinstance(releases, list) or len(releases) > 100:
                raise SyncError('github_releases_invalid')
            log('release_page_complete', page=page, releases=len(releases))
            for release in releases:
                if not isinstance(release, dict) or release.get('draft') or release.get('prerelease') or not release.get('published_at'):
                    continue
                try:
                    assets = asset_map(release, self.args.repo)
                    if 'manifest.json' not in assets:
                        continue
                    log('manifest_begin', tag=release['tag_name'])
                    manifest = self.http.json(assets['manifest.json']['browser_download_url'])
                    entries = candidates_from_manifest(manifest, release, self.args.repo, self.args.arch,
                                                       self.args.cpu_arch, dsm_version(self.args.dsm_version))
                    log('manifest_complete', tag=release['tag_name'], candidates=len(entries))
                    for entry in entries:
                        if entry['id'] in blocked:
                            continue
                        current = selected.get(entry['id'])
                        if current is None or package_version(entry['version']) > package_version(current['version']):
                            selected[entry['id']] = entry
                        elif entry['version'] == current['version'] and entry['sha256'] != current['sha256']:
                            selected.pop(entry['id'], None)
                            blocked.add(entry['id'])
                            raise SyncError('same_version_has_conflicting_assets')
                except (SyncError, KeyError, TypeError, ValueError) as exc:
                    errors += 1
                    log('release_rejected', error=str(exc) if isinstance(exc, SyncError) else type(exc).__name__)
            if len(releases) < 100:
                break
        return selected, errors

    def import_entry(self, entry):
        current = self.state['packages'].get(entry['id'])
        if current:
            if package_version(entry['version']) < package_version(current['version']):
                return False
            if entry['version'] == current['version']:
                if entry['sha256'] != current['sha256']:
                    raise SyncError('same_version_content_changed')
                destination = self.packages / entry['filename']
                if destination.is_file() and not destination.is_symlink():
                    stat = destination.stat()
                    if stat.st_size == current.get('size_bytes') and stat.st_mtime_ns == current.get('mtime_ns'):
                        return False
                    validate_spk(destination, entry)
                    current.update(size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
                    self.save()
                    return False
        destination = self.packages / entry['filename']
        staged = self.staging / (entry['sha256'] + '.partial')
        if destination.exists():
            validate_spk(destination, entry)
        else:
            self.http.download(entry['url'], staged, entry['size_bytes'], entry['sha256'])
            validate_spk(staged, entry)
            if STOP:
                raise SyncError('interrupted_before_package_publish')
            with FileLock(self.runtime / 'package-refresh.lock', wait=30):
                if destination.exists():
                    validate_spk(destination, entry)
                else:
                    os.chmod(staged, 0o644)
                    os.replace(staged, destination)
        stat = destination.stat()
        self.state['packages'][entry['id']] = {'version': entry['version'], 'sha256': entry['sha256'],
                                              'filename': entry['filename'], 'release_tag': entry['release_tag'],
                                              'size_bytes': stat.st_size, 'mtime_ns': stat.st_mtime_ns}
        self.state['files'][entry['filename']] = {'package': entry['id'], 'version': entry['version'], 'sha256': entry['sha256']}
        self.state['index_dirty'] = True
        self.state['index_pass'] = 0
        self.save()
        log('package_imported', package=entry['id'], version=entry['version'], filename=entry['filename'])
        return True

    def run_once(self):
        with FileLock(self.args.state_dir / 'sync.lock'):
            # Complete a prior checkpoint before changing the package directory again.
            if self.state.get('index_dirty') or self.state.get('index_job'):
                self.indexer.run()
            entries, errors = self.discover()
            changed = 0
            for package in sorted(entries):
                try:
                    changed += bool(self.import_entry(entries[package]))
                except (SyncError, OSError) as exc:
                    errors += 1
                    log('package_failed', package=package, error=str(exc) if isinstance(exc, SyncError) else type(exc).__name__)
            if self.state.get('index_dirty'):
                self.indexer.run()
            self.state['last_poll'] = utc_now()
            self.state['last_poll_errors'] = errors
            if not errors:
                self.state['last_success'] = utc_now()
            self.save()
            log('sync_complete', changed=changed, errors=errors, discovered=len(entries))
            return {'changed': changed, 'errors': errors, 'discovered': len(entries)}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--once', action='store_true')
    group.add_argument('--loop', action='store_true')
    parser.add_argument('--interval', type=int, default=900)
    parser.add_argument('--download-workers', type=int, default=8)
    parser.add_argument('--app-root', type=pathlib.Path, default=pathlib.Path('/srv/app'))
    parser.add_argument('--state-dir', type=pathlib.Path, default=pathlib.Path('/data/sync'))
    parser.add_argument('--index-url', default='http://web:8081/?action=lifer-index-20261201')
    parser.add_argument('--token-file', type=pathlib.Path, default=pathlib.Path('/run/secrets/update-token'))
    parser.add_argument('--github-token-file', type=pathlib.Path)
    parser.add_argument('--repo', default=DEFAULT_REPO)
    parser.add_argument('--arch', default='apollolake')
    parser.add_argument('--cpu-arch', default='x86_64')
    parser.add_argument('--dsm-version', default='7.4.1-90080')
    args = parser.parse_args(argv)
    if args.interval < 30:
        parser.error('--interval must be at least 30 seconds')
    if not 1 <= args.download_workers <= 16:
        parser.error('--download-workers must be between 1 and 16')
    return args


def main(argv=None):
    global STOP
    args = parse_args(argv)
    args.state_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(args.state_dir / 'sync.log', maxBytes=10 * 1024 ** 2,
                                                   backupCount=2, encoding='utf-8')
    logging.basicConfig(level=logging.INFO, format='%(message)s', handlers=[handler, logging.StreamHandler()])
    def stop(*_):
        global STOP
        STOP = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    token = args.github_token_file.read_text(encoding='utf-8').strip() if args.github_token_file else None
    http = HTTP(github_token=token, download_workers=args.download_workers)
    while not STOP:
        try:
            worker = Synchronizer(args, http)
            result = worker.run_once()
            exit_code = 1 if result['errors'] else 0
        except Exception as exc:
            log('sync_failed', error=str(exc) if isinstance(exc, SyncError) else type(exc).__name__)
            exit_code = 1
        if args.once:
            return exit_code
        delay = args.interval if exit_code == 0 else min(args.interval, 120)
        log('sync_wait', seconds=delay, previous_success=(exit_code == 0))
        deadline = time.monotonic() + delay
        while not STOP and time.monotonic() < deadline:
            time.sleep(1)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
