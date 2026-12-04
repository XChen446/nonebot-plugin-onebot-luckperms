"""Offline candidate controls, not mocked official behavioral acceptance."""
import asyncio
from dataclasses import asdict
import importlib.util
import json
from pathlib import Path
import sys
import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('ci_candidate_tests', ROOT / 'scripts/ci-candidate.py')
ci = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ci
spec.loader.exec_module(ci)


def snapshot(version='5.5.94'):
    return ci.CandidateSnapshot(version, 'a'*40, 'sha256:'+'b'*64, 'sha256:'+'c'*64,
        'sha256:'+'d'*64, 'sha256:'+'e'*64, 1, {})


def test_latest_independent_route(tmp_path, monkeypatch):
    compat = ci.compatibility()
    monkeypatch.setattr(compat, 'candidate_helper', lambda: ci)
    called = []
    monkeypatch.setattr(ci, 'main', lambda argv: called.append(argv) or 7)
    assert compat.main(['--version','latest','--cache',str(tmp_path),'--output',str(tmp_path)]) == 7
    assert called
    with pytest.raises(ValueError):
        compat.versions_module().resolve_version('latest')


@pytest.mark.parametrize('version', ['5.5.94', '5.5.93', '5.5.14'])
def test_source_copy_exact_guard_allowlist(tmp_path, version):
    source = ci.candidate_source_copy(tmp_path, version)
    profile = (source / ('src/profile/'+version+'/java/org/oblp/editorbridge/LpProfile.java')).read_text()
    assert 'VERSION="'+version+'", ID="lp-'+version+'"' in profile
    assert 'VERSION.equals(actual)' in profile and 'new BytesocksClient(new OkHttpClient(),' in profile
    assert 'getDeclaredConstructor' not in profile
    assert "[ValidateSet('"+version+"')]" in (source/'build.ps1').read_text()
    assert set(p.name for p in source.iterdir()) == {'src','build.ps1'}
    assert not list(source.rglob('.env'))
    fixtures = (source/'src/test/java/org/oblp/editorbridge/ProfileTests.java').read_text()
    rejection = fixtures[fixtures.index('for(String v:List.of('):fixtures.index(')) {')]
    assert '"'+version+'",' not in rejection


def test_copy_layer_map_not_number():
    layer={'digest':'sha256:'+'e'*64,'size':1,'mediaType':'application/vnd.oci.image.layer.v1.tar+gzip'}
    manifest={'layers':[layer]}
    image={'rootfs':{'diff_ids':['one']},'history':[{'empty_layer':True},{'created_by':'COPY luckperms-standalone.jar /opt/luckperms/ # buildkit'}]}
    assert ci.copy_layer(manifest,image)==layer
    image['history'].append(image['history'][-1])
    with pytest.raises(ValueError): ci.copy_layer(manifest,image)


def test_wrong_docker_identity_rejected_before_create(tmp_path):
    calls=[]
    def fake(argv, **kwargs):
        calls.append(argv)
        return json.dumps([{'Os':'linux','Architecture':'amd64','Id':'wrong','RepoDigests':['ghcr.io/luckperms/luckperms@'+snapshot().index_digest]}])
    with pytest.raises(ValueError,match='attest'): ci._copy_candidate(snapshot(),tmp_path/'jar',tmp_path,fake)
    assert len(calls)==1


def test_discovery_fail_never_reads_old_stage(tmp_path, monkeypatch):
    (tmp_path/'build.log').write_text('OBLP_CI_STAGE=ABI')
    (tmp_path/'fresh-runtime.json').write_text('{"stage":"BEHAVIOR"}')
    monkeypatch.setattr(ci,'discover_latest',lambda: (_ for _ in ()).throw(ValueError()))
    assert ci.main(['--cache',str(tmp_path/'cache'),'--output',str(tmp_path)])==1
    report=json.loads((tmp_path/'results.json').read_text())
    assert report['stage']=='DISCOVERY' and report['stages']['ABI']=='NOT_RUN'
    assert not (tmp_path/'cache').exists()


def test_unknown_reaches_compile_and_reports_abi_error(tmp_path, monkeypatch):
    monkeypatch.setattr(ci,'discover_latest',lambda:snapshot())
    calls=[]
    def prepare(*args):
        calls.append('prepare')
        return tmp_path,type('Spec',(),{'version':'5.5.94'})(),{}
    def build(*args):
        calls.append('compile')
        raise ci.CandidateBuildError('ABI')
    monkeypatch.setattr(ci,'prepare_candidate',prepare)
    monkeypatch.setattr(ci,'build_candidate',build)
    assert ci.main(['--cache',str(tmp_path),'--output',str(tmp_path/'out')])==1
    report=json.loads((tmp_path/'out/results.json').read_text())
    assert calls==['prepare','compile'] and report['stage']=='ABI'
    assert report['stages']['COMPILE']=='PASS' and report['stages']['ABI']=='FAIL'


def test_worker_rejects_unmarked_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError,match='private root marker'): ci.validate_worker_candidate(tmp_path/'candidate.json')


def test_health_real_transport_strict_candidate():
    class Client:
        async def _request(self, method, route):
            assert (method,route)==('GET','/health')
            return {'healthy':True,'version':'2','mode':'trust_realtime','luckPermsVersion':'5.5.94','profile':'lp-5.5.94'}
    client=Client()
    assert asyncio.run(ci.candidate_health(client,'5.5.94'))['healthy']
    assert client._contract==('2','trust_realtime')
    with pytest.raises(ValueError): asyncio.run(ci.candidate_health(client,'5.5.93'))


def test_manifest_pin_mismatch(tmp_path):
    doc={'snapshot':asdict(snapshot()),'spec':asdict(ci.compatibility().versions_module().resolve_version('5.5.93'))}
    path=tmp_path/'candidate.json'
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError,match='snapshot/pin mismatch'): ci.read_candidate(path,tmp_path)
