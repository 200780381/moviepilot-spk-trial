"""Resolve, validate and publish allowlisted SPKs. Never install a NAS package."""
import argparse
import datetime
import hashlib
import json
import os
import pathlib
import re
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPOSITORY = os.environ.get('GITHUB_REPOSITORY', '200780381/moviepilot-spk-trial')
EXPECTED_REPOSITORY = '200780381/moviepilot-spk-trial'
MAX_BYTES = 1024 * 1024 * 1024
POLICY = {'MoviePilot': {'revision': 'r1'}, 'Tailscale': {'revision': 'r1'}}


def gh(*args, optional_404=False):
    result = subprocess.run(['gh', *args], capture_output=True, text=True, timeout=180)
    if result.returncode:
        if optional_404 and 'HTTP 404' in result.stderr:
            return None
        raise RuntimeError('GitHub request failed: ' + result.stderr[-1200:])
    return result.stdout


def api(path, optional_404=False):
    result = gh('api', path, optional_404=optional_404)
    return json.loads(result) if result is not None else None


def create_draft_release(tag, title, body):
    # Use the ID in the creation response; a just-created draft may not yet
    # appear in cached tag/list lookups.
    payload = {'tag_name': tag, 'target_commitish': os.environ['GITHUB_SHA'],
               'name': title, 'body': body, 'draft': True,
               'prerelease': False, 'make_latest': 'false'}
    result = subprocess.run(
        ['gh', 'api', f'repos/{REPOSITORY}/releases', '--method', 'POST', '--input', '-'],
        input=json.dumps(payload), capture_output=True, text=True, timeout=180)
    if result.returncode:
        raise RuntimeError('Draft creation failed: ' + result.stderr[-1200:])
    release = json.loads(result.stdout)
    if not release.get('id') or not release.get('draft') or release.get('tag_name') != tag:
        raise RuntimeError('Unexpected draft creation response')
    return release


def fetch_bytes(url, limit=4 * 1024 * 1024):
    request = urllib.request.Request(url, headers={'User-Agent': 'Lifer-SPK-Automation/1'})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = response.read(limit + 1)
                if len(data) > limit:
                    raise ValueError('Response exceeded its size limit')
                return data
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def download(url, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + '.partial')
    request = urllib.request.Request(url, headers={'User-Agent': 'Lifer-SPK-Automation/1'})
    for attempt in range(3):
        try:
            size = 0
            with urllib.request.urlopen(request, timeout=45) as response, partial.open('wb') as output:
                while True:
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    size += len(block)
                    if size > MAX_BYTES:
                        raise ValueError('SPK exceeded the configured maximum size')
                    output.write(block)
            partial.replace(destination)
            return
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def inspect_spk(path, package_id, version=None):
    if package_id not in POLICY:
        raise ValueError('Package is not allowlisted')
    if not re.fullmatch(r'[A-Za-z0-9_.+-]+\.spk', path.name):
        raise ValueError('Invalid SPK filename')
    with tarfile.open(path, 'r:*') as archive:
        members = {member.name.removeprefix('./'): member for member in archive.getmembers()}
        info_member = members.get('INFO')
        payload_member = members.get('package.tgz')
        if not info_member or not payload_member or info_member.size > 256 * 1024:
            raise ValueError('SPK metadata or payload is missing')
        text = archive.extractfile(info_member).read().decode('utf-8')
        info = dict(re.findall(r'^([A-Za-z0-9_]+)\s*=\s*"([^\r\n]*)"\s*$', text, re.M))
        if info.get('silent_upgrade', '').lower() in {'yes', 'true', '1'}:
            raise ValueError('Silent NAS application upgrades are not enabled for this feed')
        if info.get('package') != package_id:
            raise ValueError('SPK package ID mismatch')
        if version and info.get('version') != version:
            raise ValueError('SPK version mismatch')
        architectures = info.get('arch', '').split()
        if not ({'apollolake', 'x86_64', 'noarch'} & set(architectures)):
            raise ValueError('SPK does not advertise a compatible architecture')
        if not re.fullmatch(r'\d+(?:\.\d+){1,2}-\d+', info.get('os_min_ver', '')):
            raise ValueError('SPK minimum DSM version is missing or malformed')
        sha = hashlib.sha256()
        md5 = hashlib.md5()
        with archive.extractfile(payload_member) as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                sha.update(block)
                md5.update(block)
        checksum = info.get('checksum')
        if checksum and checksum != md5.hexdigest():
            raise ValueError('SPK internal payload checksum mismatch')
        build_metadata = {}
        if package_id == 'MoviePilot':
            with archive.extractfile(payload_member) as stream:
                with tarfile.open(fileobj=stream, mode='r|*') as payload:
                    for member in payload:
                        if member.name.removeprefix('./') == 'BUILD-METADATA':
                            if member.size > 128 * 1024:
                                raise ValueError('Build metadata exceeds size limit')
                            data = payload.extractfile(member).read().decode('utf-8')
                            build_metadata = dict(line.split('=', 1) for line in data.splitlines() if '=' in line)
                            break
            if build_metadata.get('MoviePilot.version') != info['version']:
                raise ValueError('MoviePilot build metadata version mismatch')
    return info, sha.hexdigest(), bool(checksum), build_metadata


def find_release(tag):
    release = api(f'repos/{REPOSITORY}/releases/tags/{tag}', optional_404=True)
    if release is not None:
        return release
    # The tag endpoint can hide drafts even from the workflow token. List releases
    # to resume an existing draft instead of creating duplicate draft releases.
    for page in range(1, 6):
        rows = api(f'repos/{REPOSITORY}/releases?per_page=100&page={page}')
        match = next((row for row in rows if row['tag_name'] == tag), None)
        if match is not None:
            return match
        if len(rows) < 100:
            break
    return None


def published_release(tag):
    release = find_release(tag)
    if release is None or release['draft']:
        return None
    names = {asset['name'] for asset in release['assets']}
    if 'manifest.json' not in names or 'SHA256SUMS' not in names or not any(name.endswith('.spk') for name in names):
        raise RuntimeError('Published release is incomplete; refusing to replace it automatically')
    return release


def outputs(values):
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as stream:
            for key, value in values.items():
                stream.write(f'{key}={value}\n')
    print(json.dumps(values))


def resolve():
    if REPOSITORY != EXPECTED_REPOSITORY:
        raise ValueError('Repository mismatch; review the policy before using another repository')
    upstream = api('repos/jxxghp/MoviePilot/releases/latest')
    moviepilot_version = upstream['tag_name'].removeprefix('v')
    if upstream['prerelease'] or not re.fullmatch(r'\d+\.\d+\.\d+', moviepilot_version):
        raise ValueError('Unexpected MoviePilot stable version')
    moviepilot_tag = f'moviepilot-v{moviepilot_version}-dsm7.2-x86_64-{POLICY["MoviePilot"]["revision"]}'
    moviepilot_needed = published_release(moviepilot_tag) is None
    bootstrap = os.environ.get('BOOTSTRAP_TRIAL', 'false').lower() == 'true'
    if bootstrap and moviepilot_needed:
        if moviepilot_version != '3.2.18':
            raise ValueError('Trial bootstrap is restricted to the verified 3.2.18 build')
        trial = api(f'repos/{REPOSITORY}/actions/runs/46641506494')
        if trial['conclusion'] != 'success' or trial['head_sha'] != '01370f546ddd0d31efd85854ff06ed0768fdb08f':
            raise ValueError('Trial bootstrap provenance mismatch')
    else:
        bootstrap = False
    page = fetch_bytes('https://pkgs.tailscale.com/stable/').decode('utf-8')
    names = set(re.findall(r'tailscale-x86_64-(\d+\.\d+\.\d+)-(\d+)-dsm7\.spk', page))
    if len(names) != 1:
        raise ValueError('Official Tailscale stable package selection is ambiguous')
    tailscale_version, tailscale_build = next(iter(names))
    tailscale_url = f'https://pkgs.tailscale.com/stable/tailscale-x86_64-{tailscale_version}-{tailscale_build}-dsm7.spk'
    tailscale_tag = f'tailscale-v{tailscale_version}-dsm7-x86_64-{POLICY["Tailscale"]["revision"]}'
    outputs({'moviepilot_needed': str(moviepilot_needed).lower(), 'moviepilot_version': moviepilot_version,
             'moviepilot_tag': moviepilot_tag, 'moviepilot_bootstrap': str(bootstrap).lower(),
             'tailscale_needed': str(published_release(tailscale_tag) is None).lower(),
             'tailscale_version': tailscale_version, 'tailscale_tag': tailscale_tag, 'tailscale_url': tailscale_url})


def write_manifest(package_id, path, tag, origin, expected_version=None):
    info, payload_sha, checked_md5, build_metadata = inspect_spk(path, package_id, expected_version)
    target = ROOT / 'publish' / package_id
    target.mkdir(parents=True, exist_ok=True)
    destination = target / path.name
    if path.resolve() != destination.resolve():
        import shutil
        shutil.copyfile(path, destination)
    sha = digest(destination)
    if build_metadata:
        origin['source_commits'] = build_metadata
    manifest = {
        'schema_version': 1, 'repository': REPOSITORY, 'release_tag': tag,
        'created_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
        'workflow': {'run_id': os.environ.get('GITHUB_RUN_ID'), 'commit': os.environ.get('GITHUB_SHA')},
        'packages': [{
            'id': package_id, 'version': info['version'], 'filename': destination.name,
            'url': f'https://github.com/{REPOSITORY}/releases/download/{tag}/{destination.name}',
            'sha256': sha, 'payload_sha256': payload_sha, 'size_bytes': destination.stat().st_size,
            'architectures': info['arch'].split(),
            'build_target': {'arch': 'x86_64', 'dsm_baseline': '7.2' if package_id == 'MoviePilot' else '7'},
            'os_min_ver': info['os_min_ver'], 'os_max_ver': info.get('os_max_ver') or None,
            'dependencies': info.get('install_dep_packages', '').split(':') if info.get('install_dep_packages') else [],
            'origin': origin,
            'validation': {'package_id_version_arch_checked': True,
                           'spk_payload_checksum_checked': checked_md5,
                           'payload_sha256_recorded': True,
                           'nas_installation_tested': False, 'nas_runtime_tested': False},
        }],
    }
    (target / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (target / 'SHA256SUMS').write_text(f'{sha}  {destination.name}\n', encoding='ascii')
    print(json.dumps({'package': package_id, 'version': info['version'], 'sha256': sha,
                      'bytes': destination.stat().st_size, 'release_tag': tag}))


def prepare_moviepilot():
    version = os.environ['VERSION']
    tag = os.environ['TAG']
    paths = list((ROOT / 'dist/7.2/x86_64').glob('*.spk'))
    if len(paths) != 1:
        raise ValueError('Expected one MoviePilot SPK')
    write_manifest('MoviePilot', paths[0], tag,
                   {'kind': 'built', 'upstream': 'https://github.com/jxxghp/MoviePilot',
                    'tag': 'v' + version, 'builder': 'https://github.com/tbc0309/moviepilot-spk',
                    'source_build_run_id': os.environ.get('SOURCE_BUILD_RUN_ID') or os.environ.get('GITHUB_RUN_ID')}, version)


def fetch_tailscale():
    url = os.environ['TAILSCALE_URL']
    short = os.environ['VERSION']
    if not re.fullmatch(r'https://pkgs\.tailscale\.com/stable/tailscale-x86_64-\d+\.\d+\.\d+-\d+-dsm7\.spk', url):
        raise ValueError('Unexpected official Tailscale URL')
    name = urllib.parse.urlparse(url).path.rsplit('/', 1)[1]
    expected = fetch_bytes(url + '.sha256', 8192).decode('ascii').strip().split()[0].lower()
    if not re.fullmatch(r'[a-f0-9]{64}', expected):
        raise ValueError('Official checksum is missing')
    path = ROOT / 'downloads' / name
    download(url, path)
    if digest(path) != expected:
        raise ValueError('Official Tailscale checksum mismatch')
    info, _, _, _ = inspect_spk(path, 'Tailscale')
    if not info['version'].startswith(short + '-'):
        raise ValueError('Official Tailscale version mismatch')
    write_manifest('Tailscale', path, os.environ['TAG'],
                   {'kind': 'official-spk', 'upstream': 'https://tailscale.com',
                    'download_url': url, 'checksum_url': url + '.sha256', 'official_sha256_verified': True})


def publish():
    for manifest_path in sorted((ROOT / 'release-inputs').rglob('manifest.json')):
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if manifest['repository'] != REPOSITORY or len(manifest['packages']) != 1:
            raise ValueError('Invalid publication manifest')
        entry = manifest['packages'][0]
        package_id = entry['id']
        if package_id not in POLICY:
            raise ValueError('Publication package is not allowlisted')
        tag = manifest['release_tag']
        if not re.fullmatch(r'(moviepilot|tailscale)-v\d+\.\d+\.\d+-dsm7(?:\.2)?-x86_64-r\d+', tag):
            raise ValueError('Unexpected release tag')
        spk = manifest_path.parent / entry['filename']
        info, payload_sha, _, _ = inspect_spk(spk, package_id, entry['version'])
        if digest(spk) != entry['sha256'] or payload_sha != entry['payload_sha256'] or spk.stat().st_size != entry['size_bytes']:
            raise ValueError('Publication artifact integrity mismatch')
        existing = find_release(tag)
        if existing and not existing['draft']:
            remote_asset = next((a for a in existing['assets'] if a['name'] == 'manifest.json'), None)
            if not remote_asset:
                raise RuntimeError('Published release has no manifest')
            remote = json.loads(fetch_bytes(remote_asset['browser_download_url']))
            if remote['packages'][0]['sha256'] != entry['sha256']:
                raise RuntimeError('Published release is immutable; different SPK refused')
            print(json.dumps({'release': tag, 'status': 'already-published-identical'}))
            continue
        notes = manifest_path.parent / 'RELEASE-NOTES.txt'
        notes.write_text(
            f'{package_id} {entry["version"]}\n\n'
            'Automated SPK artifact with SHA256, package metadata and recorded provenance.\n'
            'This artifact is intended for a self-hosted package feed; NAS installation/runtime have not been tested.\n'
            'Upstream software and packaging retain their original licenses.\n', encoding='utf-8')
        if not existing:
            existing = create_draft_release(tag, f'{package_id} {entry["version"]} · x86_64',
                                            notes.read_text(encoding='utf-8'))
        gh('release', 'upload', tag, str(spk), str(manifest_path), str(manifest_path.parent / 'SHA256SUMS'),
           '--repo', REPOSITORY, '--clobber')
        uploaded = api(f'repos/{REPOSITORY}/releases/{existing["id"]}')
        assets = {asset['name']: asset for asset in uploaded['assets']}
        if set(assets) != {spk.name, 'manifest.json', 'SHA256SUMS'} or assets[spk.name]['size'] != spk.stat().st_size:
            raise RuntimeError('Draft asset verification failed; draft retained for retry')
        gh('release', 'edit', tag, '--repo', REPOSITORY, '--draft=false', '--prerelease=false', '--latest=false')
        print(json.dumps({'release': tag, 'status': 'published'}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=['resolve', 'prepare-moviepilot', 'fetch-tailscale', 'publish'])
    selected = parser.parse_args().operation
    {'resolve': resolve, 'prepare-moviepilot': prepare_moviepilot,
     'fetch-tailscale': fetch_tailscale, 'publish': publish}[selected]()
