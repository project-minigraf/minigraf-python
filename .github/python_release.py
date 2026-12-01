"""Python binding workflow adapter."""

import argparse
from email.parser import Parser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import zipfile

sys.path.insert(0, str(Path(__file__).parent / 'release'))

import release
from release import ReleaseError
import storage

SETTINGS = json.loads((Path(__file__).parent / 'release/config.json').read_text())


def command(args, cwd=None, capture=False):
    result = storage.run(args, cwd=cwd, text=True, check=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else None


def plan_release(event, env):
    manual = env['GITHUB_EVENT_NAME'] == 'workflow_dispatch'
    inputs = event.get('inputs', {}) if manual else event.get('client_payload', {})
    tag = inputs.get('version', '')
    release.version(tag)
    repository = env['GITHUB_REPOSITORY']
    default = storage.api(f'repos/{repository}')['default_branch']
    plan = release.route(tag, env['GITHUB_EVENT_NAME'], env['GITHUB_WORKFLOW_REF'], default, repository,
                         rehearsal=manual and inputs.get('rehearsal') in (True, 'true'),
                         alias=inputs.get('source_alias', '') if manual else '',
                         candidate=inputs.get('candidate', '') if manual else '')
    plan.update(repository=repository, default_branch=default, workflow_sha=env['GITHUB_WORKFLOW_SHA'],
                origin={'run_id': int(env['GITHUB_RUN_ID']), 'attempt': int(env['GITHUB_RUN_ATTEMPT'])})
    tag_ref = storage.api(f'repos/{repository}/git/ref/tags/{tag}', absent_ok=True)
    plan['production_decision'] = 'resume' if tag_ref else 'prepare'
    plan['resume'] = bool(tag_ref) and not plan['rehearsal']
    if env.get('GITHUB_OUTPUT'):
        outputs({key: plan[key] for key in ['tag', 'pep440', 'rehearsal', 'resume']})
    plan['source_sha'] = storage.branch_sha(repository, plan['source_branch'])
    if plan['resume']:
        if tag_ref['object']['type'] != 'tag':
            raise ReleaseError(f'recovery-conflict: {tag} has no original evidence pointer')
        obj = storage.api(f"repos/{repository}/git/tags/{tag_ref['object']['sha']}")
        try:
            pointer = json.loads(obj['message'])
            if obj['object']['type'] != 'commit' or pointer['prepared_sha'] != obj['object']['sha']:
                raise ValueError('tag commit does not match evidence pointer')
        except (ValueError, KeyError) as error:
            raise ReleaseError(f'recovery-conflict: invalid evidence pointer in {tag}: {error}') from error
        plan['pointer'] = pointer
        plan['prepared_sha'] = obj['object']['sha']
    elif not plan['rehearsal'] and storage.pypi_files(SETTINGS['package'], plan['pep440']):
        raise ReleaseError(f'recovery-conflict: PyPI {tag} exists without original tagged evidence')
    return plan


def stamp_python(source, plan):
    project = source / 'pyproject.toml'
    text, count = re.subn(r'^version = .*$', f'version = "{plan["pep440"]}"',
                         project.read_text(), flags=re.MULTILINE)
    if count != 1:
        raise ReleaseError(f'{project}: expected one package version')
    project.write_text(text)
    readme = source / 'README.md'
    install = 'pip install minigraf' + ('==' + plan['pep440'] if plan['prerelease'] else '')
    text, count = re.subn(r'^pip install minigraf(?:==[^\s]+)?$', install,
                         readme.read_text(), flags=re.MULTILINE)
    if count != 1:
        raise ReleaseError(f'{readme}: expected one installation command')
    readme.write_text(text)


def check_wheel(path, pep440, tag):
    message = f'{path.name}: expected {tag} / PyPI {pep440}'
    if not path.name.startswith(f'minigraf-{pep440}-'):
        raise ReleaseError(message)
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        metadata = [name for name in names if name.endswith('.dist-info/METADATA')]
        if len(metadata) != 1 or Parser().parsestr(archive.read(metadata[0]).decode())['Version'] != pep440:
            raise ReleaseError(message + ': wrong installed metadata')
        if ('minigraf/minigraf_ffi/minigraf_ffi.py' not in names
                or not any(re.fullmatch(r'minigraf/minigraf_ffi/(lib)?minigraf_ffi\.(so|dylib|dll)', name)
                           for name in names)):
            raise ReleaseError(message + ': missing generated bindings or native library')


def seal(plan, dist, receipts):
    artifacts = storage.digests(dist, '*.whl')
    if len(artifacts) != len(SETTINGS['platforms']):
        raise ReleaseError(f'expected {len(SETTINGS["platforms"])} tested wheels, got {list(artifacts)}')
    consumers = {}
    for leg in SETTINGS['platforms']:
        receipt = receipts / f'consumer-{leg}.json'
        provenance = dist / f'provenance-{leg}.json'
        if not receipt.is_file() or not provenance.is_file():
            raise ReleaseError(f'missing tested evidence for {leg}')
        result, graph = json.loads(receipt.read_text()), json.loads(provenance.read_text())
        if (result != dict(leg=leg, result='success', mode='local', version=plan['pep440'],
                           prepared_sha=plan['prepared_sha'], artifacts=artifacts)
                or graph['prepared_sha'] != plan['prepared_sha'] or graph['dependency'] != plan['dependency']):
            raise ReleaseError(f'conflicting test/provenance evidence for {leg}')
        consumers[leg] = result['result']
    return release.identity_record(plan, artifacts, consumers)


def build(source, kind, args):
    lock = storage.text_sha256(source / 'Cargo.lock')
    commands = []
    if kind == 'test':
        commands.append(['cargo', 'test', '--locked'])
    commands.append(['cargo', 'build', '--locked', '--bin', 'uniffi-bindgen'])
    commands.append(['maturin', 'develop' if kind == 'test' else 'build', '--locked', *args])
    if kind == 'test':
        commands.append(['python', '-m', 'pytest', 'tests/', '-v'])
    for args in commands:
        command(args, cwd=source)
        if storage.text_sha256(source / 'Cargo.lock') != lock:
            raise ReleaseError('Cargo.lock changed during locked build')


def restore(pointer, repository, default_branch, target):
    try:
        identity = pointer['identity']
        origin = identity['origin']
        workflow = storage.api(f'repos/{repository}/actions/workflows/release.yml')
        run = storage.api(f"repos/{repository}/actions/runs/{origin['run_id']}")
        artifact = storage.api(f"repos/{repository}/actions/artifacts/{pointer['artifact_id']}")
        jobs = storage.pages(f"repos/{repository}/actions/runs/{origin['run_id']}/attempts/{origin['attempt']}/jobs", 'jobs')
        release.authenticate_origin(identity, run, artifact, jobs, repository, default_branch, workflow['id'])
        if artifact['digest'] != 'sha256:' + pointer['artifact_digest']:
            raise ReleaseError('artifact archive digest differs from tag pointer')
        data = storage.read_bytes(f"https://api.github.com/repos/{repository}/actions/artifacts/{pointer['artifact_id']}/zip")
        target.mkdir(parents=True, exist_ok=True)
        archive = target / 'original.zip'
        archive.write_bytes(data)
        if storage.sha256(archive) != pointer['artifact_digest']:
            raise ReleaseError('original artifact archive digest mismatch')
        storage.extract(archive, target)
        recovered = json.loads((target / 'release.json').read_text())
        if recovered != identity:
            raise ReleaseError('original identity differs from tag pointer')
        release.reconcile(identity['artifacts'], storage.digests(target / 'dist', '*.whl'), {})
        archive.unlink()
        return identity
    except (ReleaseError, KeyError, ValueError, OSError, zipfile.BadZipFile) as error:
        raise ReleaseError(f'recovery-conflict: original evidence unavailable or invalid: {error}') from error


def wait_registry(semver, attempts=20):
    reason = 'missing or yanked'
    for attempt in range(attempts):
        try:
            body = storage.read_bytes('https://index.crates.io/mi/ni/minigraf').decode()
            entries = [json.loads(line) for line in body.splitlines()]
            matches = [entry for entry in entries if entry['vers'] == semver]
            if len(matches) == 1 and matches[0]['yanked'] is False:
                return
        except (ReleaseError, ValueError, KeyError) as error:
            reason = str(error)
        if attempt + 1 < attempts:
            time.sleep(15)
    raise ReleaseError(f'minigraf {semver}: registry index not ready after {attempts} attempts ({reason})')


def host_target():
    output = command(['rustc', '-vV'], capture=True)
    return next(line.removeprefix('host: ') for line in output.splitlines() if line.startswith('host: '))


def check_source(source, target, plan=None):
    manifest = (source / 'Cargo.toml').read_text()
    declaration = release.dependency(manifest)
    if plan:
        semver, candidate = plan['semver'], plan['candidate']
    else:
        candidate = declaration.get('rev', '')
        semver = None
        if 'git' in declaration and not re.fullmatch('[0-9a-f]{40}', candidate):
            raise ReleaseError(f'minigraf: CI requires an exact Git revision, got {candidate!r}')
    metadata = json.loads(command(['cargo', 'metadata', '--locked', '--format-version', '1',
                                   '--filter-platform', target], cwd=source, capture=True))
    return release.provenance(manifest, (source / 'Cargo.lock').read_text(), metadata, semver, candidate)


def is_ancestor(source, ancestor, descendant):
    result = storage.run(['git', 'merge-base', '--is-ancestor', ancestor, descendant], cwd=source)
    if result.returncode not in (0, 1):
        raise ReleaseError(f'git ancestry check failed for {ancestor} in {descendant}')
    return result.returncode == 0


def prepare(plan, source, transport):
    transport.mkdir(parents=True, exist_ok=True)
    if plan['resume']:
        command(['git', 'fetch', 'origin', f"refs/heads/{plan['source_branch']}"], cwd=source)
        release.resume_decision(plan['prepared_sha'],
                                is_ancestor(source, plan['prepared_sha'], 'FETCH_HEAD'), True)
        command(['git', 'checkout', '--detach', plan['prepared_sha']], cwd=source)
        dependency = check_source(source, host_target(), plan)
        original = restore(plan['pointer'], plan['repository'], plan['default_branch'], transport / 'original')
        if (original['tag'] != plan['tag'] or original['prepared_sha'] != plan['prepared_sha']
                or original['dependency'] != dependency or original['source_branch'] != plan['source_branch']
                or original['write_target'] != plan['write_target']):
            raise ReleaseError(f"recovery-conflict: {plan['tag']} does not match original tested source")
        plan['dependency'] = dependency
    else:
        manifest = source / 'Cargo.toml'
        manifest.write_text(release.convert_manifest(manifest.read_text(), plan['semver'],
                            plan['candidate'], SETTINGS['core_url']))
        stamp_python(source, plan)
        if not plan['candidate']:
            wait_registry(plan['semver'])
        command(['cargo', 'update', '-p', 'minigraf'], cwd=source)
        plan['dependency'] = check_source(source, host_target(), plan)
        command(['git', 'config', 'user.name', 'github-actions[bot]'], cwd=source)
        command(['git', 'config', 'user.email', 'github-actions[bot]@users.noreply.github.com'], cwd=source)
        command(['git', 'add', 'Cargo.toml', 'Cargo.lock', 'pyproject.toml', 'README.md'], cwd=source)
        diff = storage.run(['git', 'diff', '--cached', '--quiet'], cwd=source)
        if diff.returncode == 1:
            command(['git', 'commit', '-m', f"chore: release {plan['tag']}"], cwd=source)
        elif diff.returncode != 0:
            raise ReleaseError('git diff failed before release preparation')
        plan['prepared_sha'] = command(['git', 'rev-parse', 'HEAD'], cwd=source, capture=True)
        command(['git', 'bundle', 'create', str((transport / 'source.bundle').resolve()), 'HEAD'], cwd=source)
    plan['lock_digest'] = storage.text_sha256(source / 'Cargo.lock')
    storage.write_json(transport / 'plan.json', plan)
    return plan


def require_production(plan):
    if plan['rehearsal']:
        raise ReleaseError('rehearsal cannot enter a production write stage')


def tag_release(plan, source):
    require_production(plan)
    existing = storage.api(f"repos/{plan['repository']}/git/ref/tags/{plan['tag']}", absent_ok=True)
    if existing:
        pointer = tag_pointer(plan)
        if pointer != plan['pointer']:
            raise ReleaseError(f"recovery-conflict: {plan['tag']} has different tested evidence")
        return
    if plan['resume']:
        raise ReleaseError(f"recovery-conflict: original tag {plan['tag']} disappeared")
    branch = plan['write_target']
    remote = command(['git', 'ls-remote', '--exit-code', 'origin', f'refs/heads/{branch}'],
                     cwd=source, capture=True)
    if remote.split()[0] != plan['source_sha']:
        raise ReleaseError(f'branch {branch} advanced before tagging; prepare and test again')
    command(['git', 'config', 'user.name', 'github-actions[bot]'], cwd=source)
    command(['git', 'config', 'user.email', 'github-actions[bot]@users.noreply.github.com'], cwd=source)
    pointer_file = source.parent / 'tag-evidence.json'
    storage.write_json(pointer_file, plan['pointer'])
    command(['git', 'tag', '-a', plan['tag'], plan['prepared_sha'], '-F', str(pointer_file.resolve())], cwd=source)
    command(['git', 'push', '--atomic', 'origin', f"{plan['prepared_sha']}:refs/heads/{branch}",
             f"refs/tags/{plan['tag']}:refs/tags/{plan['tag']}"], cwd=source)


def publication_files(plan, target):
    require_production(plan)
    pointer = tag_pointer(plan)
    original = restore(pointer, plan['repository'], plan['default_branch'], target / 'original')
    for key in ['tag', 'prepared_sha', 'source_branch', 'write_target', 'pep440']:
        if original[key] != plan[key]:
            raise ReleaseError(f"recovery-conflict: {plan['tag']} original {key} differs")
    missing = release.reconcile(original['artifacts'], storage.digests(target / 'original/dist', '*.whl'),
                                storage.pypi_files(SETTINGS['package'], plan['pep440']))
    upload = target / 'upload'
    upload.mkdir(parents=True, exist_ok=True)
    if list(upload.iterdir()):
        raise ReleaseError(f'recovery-conflict: upload directory {upload} is not empty')
    for name in missing:
        shutil.copy2(target / 'original/dist' / name, upload / name)
    return missing


def tag_pointer(plan):
    ref = storage.api(f"repos/{plan['repository']}/git/ref/tags/{plan['tag']}")
    if ref['object']['type'] != 'tag':
        raise ReleaseError(f"recovery-conflict: {plan['tag']} lacks tested identity")
    tag = storage.api(f"repos/{plan['repository']}/git/tags/{ref['object']['sha']}")
    pointer = json.loads(tag['message'])
    if (tag['object']['type'] != 'commit' or tag['object']['sha'] != plan['prepared_sha']
            or pointer['prepared_sha'] != plan['prepared_sha']):
        raise ReleaseError(f"recovery-conflict: {plan['tag']} commit differs")
    return pointer


def materialize(source, prepared):
    plan = json.loads((prepared / 'plan.json').read_text())
    command(['git', 'fetch', str((prepared / 'source.bundle').resolve()), 'HEAD'], cwd=source)
    command(['git', 'checkout', '--detach', plan['prepared_sha']], cwd=source)
    if (command(['git', 'rev-parse', 'HEAD'], cwd=source, capture=True) != plan['prepared_sha']
            or storage.text_sha256(source / 'Cargo.lock') != plan['lock_digest']):
        raise ReleaseError('prepared commit or Cargo.lock does not match release plan')


def consumer(source, mode, dist, pep440, leg, receipt):
    sha = command(['git', 'rev-parse', 'HEAD'], cwd=source, capture=True)
    args = ['bash', 'consumer-test/run.sh', mode]
    if mode == 'local':
        args.append(str(dist.resolve()))
    args.append(pep440)
    artifacts = storage.digests(dist, '*.whl') if mode == 'local' else {}
    result = 'failure'
    try:
        command(args, cwd=source)
        result = 'success'
    finally:
        storage.write_json(receipt, dict(leg=leg, result=result, prepared_sha=sha, version=pep440, mode=mode, artifacts=artifacts))


def outputs(values):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
        for key, value in values.items():
            if isinstance(value, (str, int, bool)):
                text = str(value).lower() if isinstance(value, bool) else str(value)
                if '\n' in text or '\r' in text:
                    raise ReleaseError(f'invalid output {key}')
                stream.write(f'{key}={text}\n')


def load_plan(path):
    return json.loads(path.read_text()) if path.is_file() else None


def guard_build(args, plan):
    targets = os.environ.get('RUST_TARGETS', '').split() or [host_target()]
    dependency = None
    for target in targets:
        current = check_source(args.source, target, plan)
        if dependency is not None and current != dependency:
            raise ReleaseError(f'minigraf: differing provenance for {target}')
        dependency = current
    if plan and (dependency != plan['dependency'] or storage.text_sha256(args.source / 'Cargo.lock') != plan['lock_digest']):
        raise ReleaseError('minigraf: build graph or Cargo.lock differs from prepared evidence')
    if os.environ.get('PROVENANCE_FILE'):
        storage.write_json(os.environ['PROVENANCE_FILE'], dict(dependency=dependency,
                           prepared_sha=command(['git', 'rev-parse', 'HEAD'], cwd=args.source, capture=True)))


def build_wheel(args, plan):
    pep440 = os.environ['VERSION']
    if not re.fullmatch(r'(?:[0-9]+\.){2}[0-9]+(?:(?:a|b|rc)[0-9]+|\.dev[0-9]+)?', pep440):
        raise ReleaseError(f'unsupported Python artifact version {pep440!r}')
    project = args.source / 'pyproject.toml'
    text, count = re.subn(r'^version = .*$', f'version = "{pep440}"', project.read_text(), flags=re.MULTILINE)
    if count != 1:
        raise ReleaseError(f'{project}: expected one version')
    project.write_text(text)
    build(args.source, 'wheel', os.environ['BUILD_ARGS'].split())
    wheels = list((args.source / 'dist').glob('*.whl'))
    if len(wheels) != 1:
        raise ReleaseError(f'expected one wheel, got {wheels}')
    check_wheel(wheels[0], pep440, plan['tag'] if plan else pep440)


def summarize(args, plan):
    plan['artifacts'] = storage.digests(args.dist, '*.whl')
    consumers = {leg: 'not completed' for leg in SETTINGS['platforms']}
    for path in args.receipts.glob('consumer-*.json'):
        receipt = json.loads(path.read_text())
        consumers[receipt['leg']] = receipt['result']
    summary = release.rehearsal_summary(plan, consumers, [], [])
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as stream:
        stream.write(summary)
    storage.write_json(args.evidence / 'rehearsal.json', dict(plan, consumers=consumers, pushed_refs=[], deleted_refs=[]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=['plan', 'prepare', 'materialize', 'guard', 'test', 'wheel',
                                         'consumer', 'seal', 'tag', 'publish-plan', 'summary'])
    parser.add_argument('--source', type=Path, default=Path('source'))
    parser.add_argument('--prepared', type=Path, default=Path('prepared'))
    parser.add_argument('--dist', type=Path, default=Path('dist'))
    parser.add_argument('--receipts', type=Path, default=Path('receipts'))
    parser.add_argument('--evidence', type=Path, default=Path('evidence'))
    args = parser.parse_args()
    plan = load_plan(args.prepared / 'plan.json')
    stage = args.stage
    if stage == 'plan':
        plan = plan_release(json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text()), os.environ)
        storage.write_json(args.prepared / 'plan.json', plan)
        outputs(dict(plan, checkout_sha=plan.get('prepared_sha', plan['source_sha']),
                     attempt=plan['origin']['attempt']))
    elif stage == 'prepare':
        outputs(prepare(plan, args.source, args.prepared))
    elif stage == 'materialize':
        materialize(args.source, args.prepared)
    elif stage == 'guard':
        guard_build(args, plan)
    elif stage == 'test':
        build(args.source, 'test', [])
    elif stage == 'wheel':
        build_wheel(args, plan)
    elif stage == 'consumer':
        print(f"Consumer: {plan['tag'] if plan else os.environ.get('TAG', '')} / PyPI {os.environ['VERSION']}", flush=True)
        consumer(args.source, os.environ.get('CONSUMER_MODE', 'local'), args.dist, os.environ['VERSION'],
                 os.environ['LEG'], args.receipts / f"consumer-{os.environ['LEG']}.json")
    elif stage == 'seal':
        plan['origin'] = dict(run_id=int(os.environ['GITHUB_RUN_ID']), attempt=int(os.environ['GITHUB_RUN_ATTEMPT']))
        identity = seal(plan, args.dist, args.receipts)
        args.evidence.mkdir(parents=True, exist_ok=True)
        for source, name in [(args.prepared, 'prepared'), (args.dist, 'dist'), (args.receipts, 'receipts')]:
            shutil.copytree(source, args.evidence / name)
        storage.write_json(args.evidence / 'release.json', identity)
    elif stage == 'tag':
        if not plan['resume']:
            identity = json.loads((args.evidence / 'release.json').read_text())
            plan['pointer'] = dict(identity=identity, prepared_sha=plan['prepared_sha'],
                                   artifact_id=int(os.environ['ARTIFACT_ID']), artifact_digest=os.environ['ARTIFACT_DIGEST'])
            restore(plan['pointer'], plan['repository'], plan['default_branch'], args.evidence / 'authenticated')
        tag_release(plan, args.source)
    elif stage == 'publish-plan':
        missing = publication_files(plan, args.evidence)
        outputs({'missing': bool(missing)})
        print(f"{plan['tag']} / PyPI {plan['pep440']}: upload only {missing}")
    elif stage == 'summary':
        summarize(args, plan)


if __name__ == '__main__':
    try:
        main()
    except (ReleaseError, subprocess.CalledProcessError, KeyError, ValueError, OSError) as error:
        sys.exit(f'::error::{error}')
