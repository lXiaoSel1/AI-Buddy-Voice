"""Pinned Breeze BF16 / CFG 4 synthesis over AI Buddy private pipes."""
import base64
import contextlib
import os
import sys
import time
import uuid
from cadence import with_cadence

from worker_protocol import directory, reference, speech, worker, WorkerError

if sys.platform == 'darwin':
    import breeze_mlx
else:
    breeze_mlx = None

SEED, GUIDANCE, MAX_TOKENS = 42, 4., 750
runtime = tokenizer = model = codec = refs = None
failed_memory = False


def _chunks(request):
    if breeze_mlx:
        return breeze_mlx.chunks(runtime, request, seed=SEED, guidance=GUIDANCE, max_tokens=MAX_TOKENS)
    from breeze_infer.runtime import set_all_seeds
    from breeze_infer.templates import prepare_inputs, get_template, select_template_name
    set_all_seeds(SEED)
    inputs = prepare_inputs(tokenizer, codec, model, [request], get_template(select_template_name(request)),
                            guidance_scale=GUIDANCE, guidance_scale_ref=None, guidance_scale_ins=None)
    return runtime.iter_audio_chunks(inputs, request_id=request['id'], seed=SEED)


def generate(text, instruction, ref):
    import numpy as np
    request = {'id':str(uuid.uuid4()), 'text':text, 'speaker':'S0',
               'instruction':'保持参考音色和普通话发音。'+with_cadence(text,instruction),
               'ref_audio_path':str(ref[0]), 'ref_text':ref[1]}
    started = time.perf_counter()
    first = None
    samples = 0
    with contextlib.closing(_chunks(request)) as chunks:
        for chunk in chunks:
            audio = np.asarray(chunk.audio).reshape(-1)
            if not np.isfinite(audio).all():
                raise RuntimeError('Non-finite PCM')
            if not len(audio):
                continue
            now = time.perf_counter() - started
            first = first if first is not None else now
            samples += len(audio)
            pcm = (np.clip(audio, -1, 1)*32767).astype('<i2').tobytes()
            yield {'type':'pcm', 'pcm':base64.b64encode(pcm).decode(), 'sample_rate':runtime.sample_rate, 'elapsed':now}
    elapsed = time.perf_counter() - started
    duration = samples/runtime.sample_rate
    if duration == 0:
        raise RuntimeError('Breeze returned no audio')
    yield {'type':'done', 'reference_sha256':ref[3], 'reference_text_sha256':ref[4], 'first_pcm_seconds':first, 'generation_seconds':elapsed, 'audio_seconds':duration, 'rtf':elapsed/duration}


def _prime_ops(torch, device):
    """Touch small deterministic CUDA kernels during CPU imports and tokenizer setup.

    Only after the GPU gate. No weight fetch, random state, cuBLAS handles,
    model calls or graph capture on the helper thread.
    """
    with torch.cuda.device(device), torch.inference_mode():
        stream = torch.cuda.Stream(device=device)
        with torch.cuda.stream(stream):
            seq = torch.arange(2048, dtype=torch.long, device=device)
            pad = torch.zeros(2, dtype=torch.long, device=device)
            mask = (seq >= pad[:, None]) & (seq <= 100)
            x = torch.zeros((2, 2048), dtype=torch.bfloat16, device=device)
            x.masked_fill_(mask, 1.0)
            y = x.float()
            y.copy_(y * 0.5 + 1.0)
            y.index_select(1, seq)
            y.square().mean(-1)
            torch.where(mask, x, x)
        stream.synchronize()


def load(request):
    global runtime
    engine = directory(request, 'root')
    assets = directory(request, 'assetRoot')
    cache = directory(request, 'cacheRoot')
    started = time.perf_counter()
    if breeze_mlx:
        runtime = breeze_mlx.load(assets / 'checkpoints')
    else:
        _load_cuda(engine, assets, cache)
    return {'type':'result', 'state':'ready', 'load_seconds':time.perf_counter()-started}


def _load_cuda(engine, assets, cache):
    global runtime, tokenizer, model, codec, refs
    sys.path.insert(0, str(engine))

    from b0_start import configure, install_bytecode, prefetch, configure_eager_mark
    from concurrent.futures import ThreadPoolExecutor
    import b0_reference

    configure(cache)
    # Process-local cap. Leave module loading policy and precision unchanged.
    cores = os.cpu_count() or 1
    parallel = cores >= 8 and os.name == 'nt'
    if parallel:
        os.environ.setdefault('CUDA_BINARY_LOADER_THREAD_COUNT', str(min(16, (cores * 2) // 3)))
    install_bytecode(assets)
    device = 'cuda:0'
    ck = assets / 'checkpoints'
    with ThreadPoolExecutor(max_workers=2) as preloader:
        pending = preloader.submit(prefetch, ck)
        import torch
        torch.set_num_threads(6)
        if not torch.cuda.is_available():
            raise WorkerError('VOICE_CUDA_REQUIRED', 'Breeze 当前需要 Windows NVIDIA CUDA')
        from b0_admission import check_device
        decision = check_device(torch, device)
        if not decision.allowed:
            raise WorkerError('VOICE_GPU_MEMORY', decision.message)
        torch.cuda.set_device(device)
        prime = preloader.submit(_prime_ops, torch, device) if parallel else None
        from transformers.utils import import_utils
        # No assisted candidate search is used by this generation configuration.
        import_utils._sklearn_available = False
        from breeze_infer.runtime import (
            AutoTokenizer, BreezeForConditionalGeneration, update_generation_config_for_breeze,
        )
        from models.fast_streaming import FastBreezeStreamingRuntime, FastStreamingConfig
        tokenizer = AutoTokenizer.from_pretrained(ck, fix_mistral_regex=False)
        pending.result()
        if prime is not None:
            prime.result()
    from b0_placement import place
    model = BreezeForConditionalGeneration.from_pretrained(
        ck, dtype=torch.bfloat16, attn_implementation='eager')
    # Another application can allocate GPU memory during CPU imports.
    # Reuse the exact same admission policy immediately before transfer.
    if parallel:
        decision = check_device(torch, device)
        if not decision.allowed:
            raise WorkerError('VOICE_GPU_MEMORY', decision.message)
    place(model, ck, device)
    from qwen_tts import Qwen3TTSTokenizer
    codec = Qwen3TTSTokenizer.from_pretrained(str(ck / 'audio_tokenizer'), device_map=device)
    update_generation_config_for_breeze(model)
    config = FastStreamingConfig(max_new_tokens=MAX_TOKENS, max_seq_len=2048, fast_all=None, fast_backbone_decode=True)
    runtime = FastBreezeStreamingRuntime(model, codec, config, tokenizer=tokenizer)
    runtime._ensure_graphs(2, GUIDANCE)
    depth = runtime._depth_decoder_graph
    depth.bucket_sizes = [2]
    depth.capture(num_warmup=3)
    depth.no_graph = False
    configure_eager_mark(runtime)
    refs = b0_reference.install(sys.modules[__name__], assets.name)


def handle(request):
    global failed_memory
    if failed_memory:
        raise WorkerError('VOICE_GPU_MEMORY', '显存分配失败，请重新启动 Breeze。')
    try:
        yield from dispatch(request)
    except RuntimeError as error:
        torch = sys.modules.get('torch')
        if torch is None or not isinstance(error, torch.cuda.OutOfMemoryError):
            raise
        # The host retires this process, including any graph/private pools.
        failed_memory = True
        if refs is not None:
            refs.clear()
        raise WorkerError('VOICE_GPU_MEMORY', 'Breeze 运行时显存不足，请释放显存后重新启动。') from None


def dispatch(request):
    if request['op'] == 'initialize' and runtime is None:
        yield load(request)
    elif request['op'] == 'speak' and runtime is not None:
        text, instruction = speech(request)
        ref = reference(request)
        yield from generate(text, instruction, ref)
    else:
        raise WorkerError('VOICE_TTS_NOT_READY', 'Breeze 尚未准备就绪')


if __name__ == '__main__':
    try:
        worker(handle)
    finally:
        if refs is not None:
            refs.clear()

