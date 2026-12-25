"""Breeze 2 BF16. Keep startup artifacts bound to the signed package."""
from hashlib import sha256
import json
import os
from pathlib import Path
import sys


MODULES_SHA256 = 'e39a86fecbe48a8ba3c073438adf88b7730866fa2c48292863cf54f77aa7ea6b'
MODULES_BYTES = 31412408


def _compiled_modules(assets):
    """Reproduce the pinned archive using installed sources. Never run a build tool."""
    from importlib.util import MAGIC_NUMBER
    import io
    import marshal
    import tempfile
    import zipfile

    # configure() owns this process-local cache directory. A cache miss costs
    # one compile. Incompatible interpreters can always use the original source.
    cache = Path(os.environ['HF_HOME']) / 'b0-v1'
    target = cache / ('compiled-' + MODULES_SHA256 + '.zip')
    try:
        if target.is_file() and target.stat().st_size == MODULES_BYTES:
            with target.open('rb') as stream:
                data = stream.read(MODULES_BYTES + 1)
            if sha256(data).hexdigest() == MODULES_SHA256:
                return data
    except OSError:
        pass
    index = Path(__file__).with_name('b0-modules.txt').read_text('utf8').splitlines()
    memory = io.BytesIO()
    with zipfile.ZipFile(memory, 'w') as archive:
        for name in index:
            source = (assets / name).read_bytes()
            code = compile(source, name, 'exec', dont_inherit=True, optimize=0)
            payload = MAGIC_NUMBER + sha256(source).digest() + marshal.dumps(code)
            archive.writestr(zipfile.ZipInfo(name), payload, compress_type=zipfile.ZIP_DEFLATED)
    data = memory.getvalue()
    if sha256(data).hexdigest() != MODULES_SHA256:
        return None
    try:
        with tempfile.TemporaryDirectory(dir=cache) as directory:
            pending = Path(directory) / 'modules.zip'
            pending.write_bytes(data)
            os.replace(pending, target)
    except OSError:
        pass
    return data


def install_bytecode(assets):
    """Keep Python's module discovery and source loading. Replace only compilation.

    Only the exact bytes pinned by this signed module may reach marshal.
    Unlisted modules and any source mismatch use regular Python.
    """
    import _imp
    from importlib.machinery import SourceFileLoader
    from importlib.util import MAGIC_NUMBER
    import io
    import marshal
    import zipfile

    if sys.version_info[:3] != (3, 12, 10) or sys.flags.optimize:
        return
    data = _compiled_modules(assets)
    if data is None:
        return
    bundle = zipfile.ZipFile(io.BytesIO(data))
    original = SourceFileLoader.source_to_code
    root = str(assets).removeprefix('\\\\?\\') + os.sep

    def source_to_code(self, data, path, *, _optimize=-1):
        source = path.removeprefix('\\\\?\\')
        if _optimize in (-1, 0) and source.startswith(root):
            rel = source[len(root):].replace(os.sep, '/')
            if rel in bundle.NameToInfo:
                item = bundle.read(rel)
                if item[:4] == MAGIC_NUMBER and item[4:36] == sha256(data).digest():
                    code = marshal.loads(item[36:])
                    _imp._fix_co_filename(code, path)
                    return code
        return original(self, data, path, _optimize=_optimize)

    SourceFileLoader.source_to_code = source_to_code


def configure(cache):
    private = cache / 'b0-v1'
    private.mkdir(exist_ok=True)
    for name in ('cuda', 'numba', 'torch', 'mpl'):
        (private / name).mkdir(exist_ok=True)
    os.environ.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
                      HF_HOME=str(cache), TORCH_HOME=str(private),
                      TORCHINDUCTOR_CACHE_DIR=str(private / 'torch'),
                      NUMBA_CACHE_DIR=str(private / 'numba'), CUDA_CACHE_PATH=str(private / 'cuda'),
                      CUDA_CACHE_MAXSIZE=str(2 * 1024**3), MPLCONFIGDIR=str(private / 'mpl'),
                      XDG_CACHE_HOME=str(private))


def prefetch(checkpoints):
    """Overlap imports with Windows read-ahead of the active tensor ranges."""
    buffer = memoryview(bytearray(4 * 1024**2))
    for shard in sorted(checkpoints.glob('model-*.safetensors')):
        with shard.open('rb', buffering=0) as f:
            size = int.from_bytes(f.read(8), 'little')
            if not 0 < size < 16 * 1024**2:
                raise ValueError('Unexpected weights index')
            index = json.loads(f.read(size))
            ranges = []
            for lo, hi in sorted(row['data_offsets'] for key, row in index.items()
                                 if key != '__metadata__' and not key.startswith(
                                     ('embed_text_tokens.', 'codec_model.', 'text_encoder.embed_tokens.weight'))):
                if ranges and ranges[-1][1] == lo:
                    ranges[-1][1] = hi
                else:
                    ranges.append([lo, hi])
            for lo, hi in ranges:
                f.seek(8 + size + lo)
                while lo < hi:
                    count = f.readinto(buffer[:min(hi - lo, len(buffer))])
                    if not count:
                        raise EOFError('Incomplete weights')
                    lo += count


def configure_eager_mark(runtime):
    """The eager codec needs a compiler step mark only if a compiler is active."""
    if runtime._fast_codec or runtime._depth_decoder_graph.fast:
        return
    from models.stream_runtime.stream import lane
    original = lane._cg_mark

    def mark():
        if 'torch._inductor.cudagraph_trees' in sys.modules:
            original()

    lane._cg_mark = mark
