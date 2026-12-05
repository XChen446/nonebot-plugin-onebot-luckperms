"""Trusted workflow tool: inspect package data without importing or extracting source."""
import argparse
import json, os, re
import stat
import email.parser, gzip, hashlib, io, pathlib, tarfile, zipfile
MAX_PACKAGE = 64 * 1024 * 1024
MAX_EXPANDED = 128 * 1024 * 1024
MAX_INFO = 1024 * 1024
NAME = 'nonebot-plugin-onebot-luckperms'
def package_metadata(data):
    assert len(data) <= MAX_INFO
    message = email.parser.BytesParser().parsebytes(data)
    assert message.get_all('Name') == [NAME]
    assert message.get_all('Version') == [os.environ['VERIFIED_TAG'][1:]]
    assert not message.defects

def validate_packages(files):
    assert len(files) == 2 and all(p.is_file() and not p.is_symlink() and 0 < p.stat().st_size <= MAX_PACKAGE for p in files)
    assert all(re.fullmatch(r'nonebot_plugin_onebot_luckperms-[0-9A-Za-z.+_-]+(?:\.whl|\.tar\.gz)', p.name) for p in files)
    wheels = [p for p in files if p.name.endswith('.whl')]
    sdists = [p for p in files if p.name.endswith('.tar.gz')]
    assert len(wheels) == len(sdists) == 1
    with zipfile.ZipFile(wheels[0]) as archive:
        infos = archive.infolist()
        assert len(infos) <= 10000 and sum(i.file_size for i in infos) <= MAX_EXPANDED
        assert len({i.filename for i in infos}) == len(infos)
        assert all(not i.flag_bits & 1 and not i.filename.startswith('/') and '..' not in i.filename.split('/') and '\\' not in i.filename for i in infos)
        assert all(not i.filename.lower().endswith(('.jar', '.class')) and '/standalone/resources/' not in ('/' + i.filename.lower() + '/') and not stat.S_ISLNK(i.external_attr >> 16) for i in infos), 'wheel must not embed JARs, class files, bridge resources or symlinks'
        matches = [i for i in infos if re.fullmatch(r'nonebot_plugin_onebot_luckperms-[^/]+\.dist-info/METADATA', i.filename)]
        assert len(matches) == 1 and 0 < matches[0].file_size <= MAX_INFO
        with archive.open(matches[0]) as stream:
            package_metadata(stream.read(MAX_INFO + 1))
    # Bound decompression BEFORE tar parsing. Never extract paths or import package code.
    with gzip.open(sdists[0], 'rb') as stream:
        tar_bytes = stream.read(MAX_EXPANDED + 1)
    assert len(tar_bytes) <= MAX_EXPANDED
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode='r:', errorlevel=2) as archive:
        infos, names, matches = [], set(), []
        for member in archive:
            assert len(infos) < 10000 and member.name not in names
            names.add(member.name)
            infos.append(member)
            assert not member.name.startswith('/') and '..' not in member.name.split('/') and '\\' not in member.name
            assert member.isfile() or member.isdir()
            assert not member.name.lower().endswith(('.jar', '.class')) and '/standalone/resources/' not in ('/' + member.name.lower() + '/'), 'sdist must not embed JARs, class files or bridge resources'
            if re.fullmatch(r'nonebot_plugin_onebot_luckperms-[^/]+/PKG-INFO', member.name):
                matches.append(member)
        assert len(matches) == 1 and 0 < matches[0].size <= MAX_INFO
        with archive.extractfile(matches[0]) as stream:
            package_metadata(stream.read(MAX_INFO + 1))
    return {p.name: file_hash(p) for p in files}


def file_hash(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(65536), b''):
            result.update(chunk)
    return result.hexdigest()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        assert key not in result
        result[key] = value
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('create', 'recheck', 'stage'), required=True)
    parser.add_argument('--directory', type=pathlib.Path, required=True)
    parser.add_argument('--stage-directory', type=pathlib.Path)
    args = parser.parse_args(argv)
    tag, sha = os.environ['VERIFIED_TAG'], os.environ['VERIFIED_SHA']
    assert re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+(?:[A-Za-z0-9.+-]*)?', tag)
    assert re.fullmatch(r'[0-9a-f]{40}', sha)
    root = args.directory
    assert root.is_dir() and not root.is_symlink()
    entries = list(root.iterdir())
    manifest_path = root / 'manifest.json'
    if args.mode == 'create':
        hashes = validate_packages(entries)
        manifest = {'schema': 1, 'sha': sha, 'tag': tag, 'files': hashes}
        raw = (json.dumps(manifest, sort_keys=True, separators=(',', ':')) + '\n').encode()
        with manifest_path.open('xb') as stream:
            stream.write(raw)
        outputs = {'manifest_sha': hashlib.sha256(raw).hexdigest()}
        for suffix, key in (('.whl', 'wheel_sha'), ('.tar.gz', 'sdist_sha')):
            outputs[key] = next(v for k, v in hashes.items() if k.endswith(suffix))
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as stream:
            for key, value in outputs.items():
                stream.write(key + '=' + value + '\n')
    else:
        assert len(entries) == 3 and all(p.is_file() and not p.is_symlink() for p in entries)
        assert 0 < manifest_path.stat().st_size <= MAX_INFO
        raw = manifest_path.read_bytes()
        expected = os.environ['MANIFEST_SHA']
        assert re.fullmatch(r'[0-9a-f]{64}', expected) and hashlib.sha256(raw).hexdigest() == expected
        manifest = json.loads(raw, object_pairs_hook=unique_object)
        assert set(manifest) == {'schema', 'sha', 'tag', 'files'}
        assert type(manifest['schema']) is int and manifest['schema'] == 1
        assert manifest['sha'] == sha and manifest['tag'] == tag
        files = [p for p in entries if p != manifest_path]
        # Authenticate producer bytes before parsing archives in a privileged job.
        assert len(files) == 2 and all(0 < p.stat().st_size <= MAX_PACKAGE for p in files)
        hashes = {p.name: file_hash(p) for p in files}
        assert manifest['files'] == hashes
        for suffix, key in (('.whl', 'WHEEL_SHA'), ('.tar.gz', 'SDIST_SHA')):
            digest = os.environ[key]
            assert re.fullmatch(r'[0-9a-f]{64}', digest)
            selected = [v for k, v in hashes.items() if k.endswith(suffix)]
            assert len(selected) == 1 and selected[0] == digest
        assert validate_packages(files) == hashes
        if args.mode == 'stage':
            assert args.stage_directory is not None
            args.stage_directory.mkdir(exist_ok=False)
            for path in files:
                path.rename(args.stage_directory / path.name)
    print('Verified release package data: ' + args.mode)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

