#!/usr/bin/env python3
"""Bind the package and operator tools into a versioned release archive."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

source, output = map(Path, sys.argv[1:])
version = next(line.split(': ', 1)[1] for line in (source / 'packaging/control').read_text().splitlines() if line.startswith('Version: '))
release_version = version.replace('~', '-')
package = output / f'codex-manager_{version}_all.deb'
# Preserve the existing release asset filename transformation.
public_package = output / f'codex-manager_{version.replace("~", ".")}_all.deb'
if package != public_package:
    package.replace(public_package)
name = f'codex-manager-{release_version}'
epoch = int(os.environ.get('SOURCE_DATE_EPOCH', '1795824000'))
with tempfile.TemporaryDirectory(prefix='.release-', dir=output) as temporary:
    root = Path(temporary) / name
    root.mkdir()
    shutil.copy2(public_package, root / public_package.name)
    for tree in ('install', 'recovery'):
        shutil.copytree(source / 'deploy' / tree, root / tree, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    shutil.copy2(source / 'LICENSE', root / 'LICENSE')
    shutil.copy2(source / 'packaging/README.Debian', root / 'README.Debian')
    files = {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
             for path in sorted(root.rglob('*')) if path.is_file()}
    commit = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
    manifest = {
        'schema_version': 1, 'version': version, 'tag': f'v{release_version}',
        'source_commit': commit, 'target': 'Ubuntu Server 26.04 LTS',
        'architecture': 'all', 'upgrade_from': ['0.1.0~pilot2'],
        'services': 'Operator-led bootstrap; installation and upgrade do not start or restart services.',
        'runtime_requirements': 'APT dependencies are in the Debian control file. Optional Codex, Obsidian, Playwright and MCP runtimes require operator bootstrap.',
        'sha256': files,
    }
    (root / 'manifest.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n')
    (root / 'SHA256SUMS').write_text(''.join(f'{digest}  {path}\n' for path, digest in files.items())
                                  + hashlib.sha256((root / 'manifest.json').read_bytes()).hexdigest() + '  manifest.json\n')
    archive = output / f'{name}.tar.gz'
    def metadata(info):
        info.uid = info.gid = 0
        info.uname = info.gname = 'root'
        info.mtime = epoch
        return info
    import gzip
    with archive.open('wb') as raw, gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=epoch) as compressed:
        with tarfile.open(fileobj=compressed, mode='w') as bundle:
            for path in [root, *sorted(root.rglob('*'))]:
                bundle.add(path, arcname=str(path.relative_to(root.parent)), recursive=False, filter=metadata)
    shutil.copy2(root / 'manifest.json', output / 'manifest.json')
assets = [public_package, archive, output / 'manifest.json']
(output / 'SHA256SUMS').write_text(''.join(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n' for path in assets))
print(archive)
