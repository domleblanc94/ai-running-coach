"""Plant synthetic misplaced asset fixtures, or audit a built public wheel."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path, PurePosixPath
import stat
import tomllib
import zipfile

SENTINEL=b'CANONICAL_' + b'SYNTHETIC_PRIVATE_SENTINEL_DO_NOT_PACKAGE_74eac6b0'
FIXTURES=('.env','private-settings.js','private.sqlite','private-course.gpx')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root',type=Path,default=Path(__file__).resolve().parents[1])
    parser.add_argument('--plant-fixtures',action='store_true')
    parser.add_argument('--wheel',type=Path)
    parser.add_argument('--source-archive',type=Path)
    args=parser.parse_args(argv)
    root=args.source_root.resolve()
    if args.plant_fixtures:
        folder=root/'multisport_coach'/'web_assets'
        if not folder.is_dir() or folder.is_symlink():
            raise ValueError('Use the public source checkout asset directory')
        for name in FIXTURES:
            with (folder/name).open('xb') as stream:
                stream.write(SENTINEL)
        print('Planted synthetic misplaced credential/data assets for wheel exclusion test.')
        return 0
    if args.source_archive is not None:
        with zipfile.ZipFile(args.source_archive) as archive:
            infos=[item for item in archive.infolist() if not item.is_dir()]
            names=[item.filename for item in infos]
            manifests=[name for name in names if name.endswith('/release-manifest.json')]
            if len(manifests)!=1 or len(names)!=len(set(names)):
                raise AssertionError('Source archive manifest or member names are ambiguous')
            prefix=manifests[0].removesuffix('release-manifest.json')
            manifest=json.loads(archive.read(manifests[0]))
            declared={prefix+item['path']:item['sha256'] for item in manifest['files']}
            if set(names)!=set(declared)|set(manifests):
                raise AssertionError('Source archive differs from exact manifest members')
            for item in infos:
                path=PurePosixPath(item.filename)
                if path.is_absolute() or '..' in path.parts or '\\' in item.filename or stat.S_ISLNK(item.external_attr>>16):
                    raise AssertionError('Invalid source archive member path')
                data=archive.read(item)
                if item.filename in declared and hashlib.sha256(data).hexdigest()!=declared[item.filename]:
                    raise AssertionError('Source archive member hash differs from manifest')
                if SENTINEL in data or path.name in FIXTURES or any(part in {'private-artifacts','private-secrets','secrets','canonical-export'} for part in path.parts):
                    raise AssertionError('Private fixture/runtime content leaked into source archive')
        print('Allowlisted source archive members, hashes and private fixture exclusion verified.')
        if args.wheel is None:
            return 0
    if args.wheel is None:
        parser.error('Choose --plant-fixtures, --wheel or --source-archive')
    spec=importlib.util.spec_from_file_location('candidate_release_allowlist',root/'prepare_release.py')
    release=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    allowed=set(release.SOURCE_FILES)
    config=tomllib.loads((root/'pyproject.toml').read_text(encoding='utf-8'))
    data=config['tool']['setuptools'].get('package-data',{}).get('multisport_coach',[])
    if any(any(char in name for char in '*?[') for name in data):
        raise AssertionError('Public wheel package-data must use exact resource names')
    allowed.update('multisport_coach/'+name for name in data)
    findings=[]
    with zipfile.ZipFile(args.wheel) as archive:
        for item in archive.infolist():
            if item.is_dir():
                continue
            path=PurePosixPath(item.filename)
            parts=path.parts
            base=path.name.lower()
            metadata=any(part.endswith('.dist-info') for part in parts)
            if path.is_absolute() or '..' in parts or '\\' in item.filename or stat.S_ISLNK(item.external_attr>>16):
                findings.append('Invalid wheel member path')
            if not metadata and item.filename not in allowed:
                findings.append('Wheel member outside explicit public allowlist: '+item.filename)
            if (base.startswith('.env') or '.sqlite' in base or base.endswith(('.db','.gpx','.fit','.tcx','.key','.pem','.csv'))
                or any(part in {'private-artifacts','private-secrets','secrets','canonical-export','.private-migration-rehearsal'} for part in parts)):
                findings.append('Forbidden runtime/private data member: '+item.filename)
            if SENTINEL in archive.read(item):
                findings.append('Synthetic private fixture content leaked into wheel')
    if findings:
        raise AssertionError('; '.join(findings))
    print('Wheel public allowlist, private filenames and deliberately misplaced asset fixtures verified.')
    return 0


if __name__=='__main__':
    raise SystemExit(main())
