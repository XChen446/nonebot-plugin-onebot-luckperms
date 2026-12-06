"""Trusted data-only bridge asset gate; never execute or extract artifact/source code.

Producer manifests are not a trust root: consumers require independent build-job
manifest/JAR hashes and sizes. Fixed current-run artifact IDs select transport.
Release API digests (not this manifest) are the installed runtime trust authority.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import urllib.parse
import urllib.request

PROFILES = ('5.5.15', '5.5.93')
MAX_JAR = 8 * 1024 * 1024
MAX_METADATA = 1024 * 1024
MANIFEST = 'bridge-build.json'


def require(value, message):
    if not value:
        raise RuntimeError(message)


def digest(value):
    require(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value), 'invalid SHA-256')
    return value


def size(value):
    require(type(value) is int and 0 < value <= MAX_JAR, 'invalid bridge size')
    return value


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate JSON field')
        result[key] = value
    return result


def file_hash(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(65536), b''):
            result.update(chunk)
    return result.hexdigest()


def bridge_assets(root, env, *, consumer):
    sha = env['VERIFIED_SHA']
    require(re.fullmatch(r'[0-9a-f]{40}', sha), 'exact source SHA required')
    require(root.is_dir() and not root.is_symlink(), 'invalid bridge directory')
    names = {MANIFEST, *('editor-bridge-lp-' + v + '.jar' for v in PROFILES)}
    entries = list(root.iterdir())
    require({p.name for p in entries} == names and len(entries) == 3, 'exactly two bridge JARs and build manifest required')
    require(all(p.is_file() and not p.is_symlink() for p in entries), 'regular bridge files required')
    manifest_path = root / MANIFEST
    require(0 < manifest_path.stat().st_size <= MAX_METADATA, 'manifest size exceeded')
    with manifest_path.open("rb") as stream:
        raw = stream.read(MAX_METADATA + 1)
    require(len(raw) <= MAX_METADATA, "manifest size exceeded")
    manifest_hash = hashlib.sha256(raw).hexdigest()
    if consumer:
        require(manifest_hash == digest(env['BRIDGE_MANIFEST_SHA']), 'independent manifest hash mismatch')
    manifest = json.loads(raw, object_pairs_hook=unique_object)
    require(isinstance(manifest, dict) and set(manifest) == {'schema', 'source_sha', 'source_sha256', 'profiles'}, 'invalid build manifest fields')
    require(type(manifest['schema']) is int and manifest['schema'] == 1, 'invalid build schema')
    require(manifest['source_sha'] == sha, 'bridge source SHA mismatch')
    digest(manifest['source_sha256'])  # Helper fingerprints all compiler inputs; manifest hash binds it.
    require(isinstance(manifest['profiles'], dict) and set(manifest['profiles']) == set(PROFILES), 'exact profiles required')
    outputs = {'bridge_manifest_sha': manifest_hash}
    for version in PROFILES:
        profile = manifest['profiles'][version]
        require(isinstance(profile, dict) and set(profile) == {'file', 'sha256', 'size'}, 'invalid profile fields')
        name = 'editor-bridge-lp-' + version + '.jar'
        require(profile['file'] == name, 'invalid profile filename')
        expected_size, expected_hash = size(profile['size']), digest(profile['sha256'])
        path = root / name
        require(path.stat().st_size == expected_size, 'bridge size mismatch')
        key = 'bridge_' + version.replace('.', '_')
        if consumer:
            supplied_size = env[key.upper() + '_SIZE']
            require(re.fullmatch(r'[1-9][0-9]*', supplied_size), 'invalid independent bridge size')
            require(size(int(supplied_size)) == expected_size, 'independent bridge size mismatch')
            require(digest(env[key.upper() + '_SHA']) == expected_hash, 'independent bridge hash mismatch')
        require(file_hash(path) == expected_hash, 'bridge bytes mismatch')
        outputs[key + '_sha'], outputs[key + '_size'] = expected_hash, str(expected_size)
    return outputs


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError('GitHub redirects forbidden')


def draft_identity(env, created_url_file):
    """Bind the ID to the URL returned by this invocation of gh release create."""
    repo, tag, token = env['REPOSITORY'], env['VERIFIED_TAG'], env['GH_TOKEN']
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}', repo), 'invalid repository')
    require(token and '\r' not in token and '\n' not in token, 'invalid API token')
    require(env.get('GITHUB_API_URL', 'https://api.github.com') == 'https://api.github.com', 'fixed API origin required')
    require(created_url_file.is_file() and not created_url_file.is_symlink(), 'creation URL file required')
    with created_url_file.open('rb') as stream:
        raw = stream.read(2049)
    require(len(raw) <= 2048, 'creation URL size exceeded')
    created = raw.decode('ascii').strip()
    prefix = 'https://github.com/' + repo + '/releases/'
    require(created.startswith(prefix), 'creation URL origin mismatch')
    suffix = created[len(prefix):]
    require(re.fullmatch(r'tag/(?:untagged-[0-9a-f]+|' + re.escape(urllib.parse.quote(tag, safe='')) + r')', suffix), 'invalid creation URL')
    url = 'https://api.github.com/repos/' + repo + '/releases?per_page=5'
    request = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + token,
        'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=30) as response:
        require(response.status == 200 and response.geturl() == url, 'unexpected release API response')
        length = response.headers.get('Content-Length')
        require(length is None or (length.isdecimal() and int(length) <= MAX_METADATA), 'release API size exceeded')
        raw = response.read(MAX_METADATA + 1)
    require(len(raw) <= MAX_METADATA, 'release API size exceeded')
    data = json.loads(raw, object_pairs_hook=unique_object)
    require(isinstance(data, list) and len(data) <= 5, 'invalid release list')
    matches = [item for item in data if isinstance(item, dict) and item.get('html_url') == created]
    require(len(matches) == 1 and matches[0].get('tag_name') == tag
            and matches[0].get('draft') is True and matches[0].get('prerelease') is False, 'created draft identity mismatch')
    identity = matches[0].get('id')
    require(type(identity) is int and identity > 0, 'invalid release identity')
    with open(env['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        output.write('release_id=' + str(identity) + '\n')


def release_assets(bridge_root, package_root, env, *, draft):
    """Read only fixed GitHub API metadata; authenticate all uploaded asset bytes."""
    repo, tag, token = env['REPOSITORY'], env['VERIFIED_TAG'], env['GH_TOKEN']
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}', repo), 'invalid repository')
    require(re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+(?:[A-Za-z0-9.+-]*)?', tag), 'invalid release tag')
    require(token and '\r' not in token and '\n' not in token, 'invalid API token')
    require(env.get('GITHUB_API_URL', 'https://api.github.com') == 'https://api.github.com', 'fixed API origin required')
    require(package_root.is_dir() and not package_root.is_symlink(), 'invalid package directory')
    package_files = list(package_root.iterdir())
    require(len(package_files) == 3 and all(p.is_file() and not p.is_symlink() and 0 < p.stat().st_size <= 64 * 1024 * 1024 for p in package_files), 'exact package artifact required')
    expected = {}
    for path in list(bridge_root.iterdir()) + package_files:
        require(path.name not in expected, 'duplicate asset filename')
        expected[path.name] = (path.stat().st_size, file_hash(path))
    require(len(expected) == 6 and 'manifest.json' in expected, 'exact release asset inventory required')
    for suffix, key in (('.whl', 'WHEEL_SHA'), ('.tar.gz', 'SDIST_SHA'), ('manifest.json', 'MANIFEST_SHA')):
        selected = [h for n, (_, h) in expected.items() if n.endswith(suffix)]
        require(len(selected) == 1 and selected[0] == digest(env[key]), 'independent package hash mismatch')
    release_id = env.get('VERIFIED_RELEASE_ID')
    if draft:
        require(isinstance(release_id, str) and re.fullmatch(r'[1-9][0-9]*', release_id), 'exact draft release ID required')
    suffix = release_id if draft else 'tags/' + urllib.parse.quote(tag, safe='')
    url = 'https://api.github.com/repos/' + repo + '/releases/' + suffix
    request = urllib.request.Request(url, method='GET', headers={
        'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=30) as response:
        require(response.status == 200 and response.geturl() == url, 'unexpected release API response')
        length = response.headers.get('Content-Length')
        require(length is None or (length.isdecimal() and int(length) <= MAX_METADATA), 'release API size exceeded')
        raw = response.read(MAX_METADATA + 1)
    require(len(raw) <= MAX_METADATA, 'release API size exceeded')
    document = json.loads(raw, object_pairs_hook=unique_object)
    require(isinstance(document, dict) and document.get('tag_name') == tag, 'release tag mismatch')
    require(document.get('draft') is draft and document.get('prerelease') is False, 'release visibility mismatch')
    require(type(document.get('id')) is int and document['id'] > 0, 'invalid release identity')
    if release_id is not None:
        require(isinstance(release_id, str) and re.fullmatch(r'[1-9][0-9]*', release_id)
                and document['id'] == int(release_id), 'release identity mismatch')
    assets = document.get('assets')
    require(isinstance(assets, list) and len(assets) == 6, 'exact release inventory required')
    seen, ids = set(), set()
    for asset in assets:
        require(isinstance(asset, dict), 'invalid asset metadata')
        name, identity = asset.get('name'), asset.get('id')
        require(isinstance(name, str) and name in expected and name not in seen, 'unexpected or duplicate release asset')
        require(type(identity) is int and identity > 0 and identity not in ids, 'invalid asset identity')
        seen.add(name)
        ids.add(identity)
        expected_size, expected_hash = expected[name]
        require(asset.get('state') == 'uploaded' and type(asset.get('size')) is int and asset['size'] == expected_size, 'incomplete release upload')
        require(asset.get('digest') == 'sha256:' + expected_hash, 'GitHub asset digest differs from producer bytes')
        browser = 'https://github.com/' + repo + '/releases/download/' + urllib.parse.quote(tag, safe='') + '/' + urllib.parse.quote(name, safe='')
        actual_url = asset.get('browser_download_url')
        if draft:
            prefix = 'https://github.com/' + repo + '/releases/download/'
            require(isinstance(actual_url, str) and actual_url.startswith(prefix), 'unexpected browser asset URL')
            segments = actual_url[len(prefix):].split('/')
            require(len(segments) == 2 and segments[1] == urllib.parse.quote(name, safe='')
                    and (segments[0] == urllib.parse.quote(tag, safe='')
                         or re.fullmatch(r'untagged-[0-9a-f]+', segments[0])), 'unexpected draft asset URL')
        else:
            require(actual_url == browser, 'unexpected browser asset URL')
    require(seen == set(expected), 'missing release assets')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('create', 'recheck', 'draft-identity', 'release-draft', 'release-public'), required=True)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--package-directory', type=Path)
    parser.add_argument('--created-url-file', type=Path)
    args = parser.parse_args(argv)
    if args.mode == 'draft-identity':
        require(args.created_url_file is not None, 'creation URL file required')
        draft_identity(os.environ, args.created_url_file)
        print('Verified draft release identity')
        return 0
    outputs = bridge_assets(args.directory, os.environ, consumer=args.mode != 'create')
    if args.mode == 'create':
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as stream:
            for key, value in outputs.items():
                stream.write(key + '=' + value + '\n')
    elif args.mode.startswith('release-'):
        require(args.package_directory is not None, 'package directory required')
        release_assets(args.directory, args.package_directory, os.environ, draft=args.mode == 'release-draft')
    print('Verified bridge asset data: ' + args.mode)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
