"""Materialize the signed runtime subset of the original upstream downloads."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import tempfile
from zipfile import ZipFile, BadZipFile

from worker_protocol import WorkerError


def invalid():
    return WorkerError("VOICE_ASSETS_INVALID", "G3 组件目录异常，请关闭语音并重新校验组件")


def member(value):
    path = PurePosixPath(value)
    if (not path.parts or path.is_absolute() or '..' in path.parts or ':' in value
            or '\\' in value or path.as_posix() != value):
        raise invalid()
    return path


def ordinary(info):
    if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise invalid()
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return 'file'
    if stat.S_ISDIR(info.st_mode):
        return 'dir'
    raise invalid()


def inspect_tree(root, expected):
    """Reject links, unexpected modules and path collisions before loading native code."""
    folders = {str(parent) for path in expected for parent in member(path).parents}
    pending = [(root, '')]
    good = set()
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as entries:
            for item in entries:
                name = prefix + item.name
                # DirEntry.stat() does not populate st_nlink on Windows.
                info = os.lstat(item.path)
                if ordinary(info) == 'dir':
                    if name not in folders:
                        raise invalid()
                    pending.append((item.path, name + '/'))
                    continue
                row = expected.get(name)
                if row is None:
                    raise invalid()
                if info.st_size == row['bytes']:
                    with open(item.path, 'rb') as stream:
                        if hashlib.file_digest(stream, 'sha256').hexdigest() == row['sha256']:
                            good.add(name)
    return good


def copy_verified(src, target, row, temp):
    # Output names always come from the signed selection, never from a ZIP's directory.
    digest = hashlib.sha256()
    count = 0
    target.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=temp, delete=False) as dst:
        name = dst.name
        try:
            while block := src.read(1024 * 1024):
                count += len(block)
                if count > row['bytes']:
                    raise invalid()
                digest.update(block)
                dst.write(block)
            if count != row['bytes'] or digest.hexdigest() != row['sha256']:
                raise invalid()
            dst.close()
            os.replace(name, target)
        finally:
            dst.close()
            Path(name).unlink(missing_ok=True)


def materialize(assets, cache):
    """Resume a partial first launch. No process starts until every selected byte matches."""
    # Preserve long paths for Python file operations. The native readers need
    # regular paths, so only return the short directory name to the caller.
    native_cache = cache
    if os.name == 'nt' and cache.drive.endswith(':') and not str(cache).startswith('\\\\'):
        cache = Path('\\\\?\\' + str(cache))
    raw = Path(__file__).with_name('g3-selection.json').read_bytes()
    rows = json.loads(raw)['files']
    expected = {row['path']: row for row in rows}
    if not rows or len({p.casefold() for p in expected}) != len(rows):
        raise invalid()
    root = cache / ('rt-' + hashlib.sha256(raw).hexdigest()[:16])
    try:
        root.mkdir(exist_ok=True)
        if ordinary(root.lstat()) != 'dir':
            raise invalid()
        good = inspect_tree(root, expected)
        missing = [r for r in rows if r['path'] not in good]
        if not missing:
            return native_cache / root.name
        if shutil.disk_usage(cache).free < sum(r['bytes'] for r in missing) + 16 * 1024**2:
            raise WorkerError("VOICE_ASSET_DISK", "G3 首次解包需要约 3 GB 可用空间，请清理磁盘后重试")
        with ExitStack() as stack:
            archives = {}
            for row in missing:
                path = member(row['path'])
                source = member(row.get('source', 'runtime/' + row['path']))
                name = row['archive']
                if name is None:
                    src = (assets / source).open('rb')
                else:
                    if name not in archives:
                        archives[name] = stack.enter_context(ZipFile(assets / member(name)))
                    archive = archives[name]
                    info = archive.getinfo(source.as_posix())
                    if info.file_size != row['bytes'] or stat.S_ISLNK(info.external_attr >> 16):
                        raise invalid()
                    src = archive.open(info)
                with src:
                    copy_verified(src, root / path, row, cache)
    except (OSError, KeyError, BadZipFile) as exc:
        raise invalid() from exc
    return native_cache / root.name
