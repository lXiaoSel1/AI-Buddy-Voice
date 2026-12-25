"""Rebuild the small GPT launcher archive from the verified 1.0.3 GPT component tree."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

repo = Path(__file__).resolve().parents[1]
component = repo / 'components' / 'voice-gpt-sovits'


def main(source, output):
    plan = json.loads((component / 'downloads.json').read_bytes())
    archive, = plan['archives']
    inventory = (component / 'assets.json').read_bytes()
    if sha256(inventory).hexdigest() != plan['assetsSha256']:
        raise ValueError('Unexpected component manifest')
    files = {r['path']: r for r in json.loads(inventory)['files']}
    target = output.resolve() / archive['url'].split('/')[-1]
    if target.is_relative_to(repo):
        raise ValueError('Use a destination outside the checkout')
    result = BytesIO()
    with ZipFile(result, 'w') as bundle:
        for name in archive['files']:
            path = (source / name).resolve(strict=True)
            if not path.is_relative_to(source.resolve()) or not name.startswith('python/'):
                raise ValueError(name)
            data = path.read_bytes()
            if len(data) != files[name]['bytes'] or sha256(data).hexdigest() != files[name]['sha256']:
                raise ValueError('Unexpected component file ' + name)
            bundle.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED, compresslevel=6)
    raw = result.getvalue()
    if sha256(raw).hexdigest() != archive['sha256'] or len(raw) != archive['bytes']:
        raise ValueError('ZIP bytes differ. Use the documented Python and zlib versions.')
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as stream:
            stream.write(raw)
    elif target.read_bytes() != raw:
        raise ValueError('Refusing to overwrite different bytes')
    print(archive['sha256'], target.name)


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('Usage: build-g3-python.py <1.0.3-verified-gpt-root> <output-directory>')
    main(Path(sys.argv[1]), Path(sys.argv[2]))
