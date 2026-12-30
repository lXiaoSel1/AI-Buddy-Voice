"""Apple Silicon adapter for mlx-audio 0.6.13 and Breeze-TTS-2-mlx (BF16)."""
from worker_protocol import WorkerError


def load(checkpoints):
    import mlx.core as mx
    from mlx.utils import tree_flatten
    from mlx_audio.tts import load as load_model

    if not checkpoints.is_dir():
        raise WorkerError('VOICE_ASSETS_INVALID', '缺少 Breeze MLX 模型目录')
    model = load_model(checkpoints, strict=True)
    weights = tree_flatten(model.backbone_model.parameters())
    if not weights or any(w.dtype != mx.bfloat16 for _, w in weights if w.ndim >= 2):
        raise WorkerError('VOICE_ASSETS_INVALID', '需要未量化的 Breeze TTS 2 BF16 权重')
    return model


def chunks(model, request, *, seed, guidance, max_tokens):
    return model.generate(
        text=request['text'], voice=request['speaker'], instruct=request['instruction'],
        ref_audio=request['ref_audio_path'], ref_text=request['ref_text'],
        seed=seed, cfg_scale=guidance, max_tokens=max_tokens,
        stream=True, streaming_interval=0.4,
    )
