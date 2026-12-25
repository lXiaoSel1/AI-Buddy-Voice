"""One-shot placement for the BF16 worker, before graph capture."""

from contextlib import contextmanager, ExitStack
from types import MethodType

import torch
from torch import nn


@contextmanager
def _stay_on_cpu(module, name):
    """Exclude a registered child from the recursive .to(), even at load peak."""
    child = getattr(module, name)
    if name == "weight":
        # Re-register after eoi_embedding, so the text encoder still reports
        # the compute device through its first parameter.
        delattr(module, name)
    else:
        setattr(module, name, None)
    try:
        yield
    finally:
        setattr(module, name, child)


def _lookup(self, input_ids):
    """Match T5Gemma2TextScaledWordEmbedding, transferring only gathered rows."""
    device = self.eoi_embedding.device
    rows = nn.Embedding.forward(self, input_ids.cpu()).to(device)
    scaled = rows * self.embed_scale.to(self.weight.dtype)
    is_eoi = input_ids.to(device) == self.eoi_token_index
    return torch.where(is_eoi.unsqueeze(-1), self.eoi_embedding.to(scaled.dtype), scaled)


def release_staging(model, ck):
    """Drop the two inactive branches. Reopen only the BF16 lookup by file mapping.

    Keeping even one tensor from each original CPU mapping retained multi-GiB
    working sets after .to(). This mode is solely for the fixed reference path.
    """
    import json
    from safetensors import safe_open
    name='text_encoder.embed_tokens.weight'
    shard=json.loads((ck/'model.safetensors.index.json').read_bytes())['weight_map'][name]
    path=(ck/shard).resolve(strict=True)
    if path.parent!=ck.resolve():
        raise ValueError('unexpected checkpoint path')
    tokens=model.text_encoder.embed_tokens
    with safe_open(str(path),framework='pt',device='cpu') as f:
        w=f.get_tensor(name)
        if w.shape!=tokens.weight.shape or w.dtype!=tokens.weight.dtype or w.dtype!=torch.bfloat16:
            raise ValueError('unexpected vocabulary layout')
        tokens.weight=nn.Parameter(w,requires_grad=False)
    def unsupported(*a, **kw):
        raise RuntimeError('inactive B0 fallback requested')
    # Keep the embedding dtype for the empty-text code path, but never allow
    # actual fallback inference with a placeholder.
    model.embed_text_tokens.to('meta')
    model.embed_text_tokens.forward=unsupported
    model.codec_model.to('meta')
    model.codec_model.encode=unsupported


def place(model, ck, device):
    """Transfer the active model once, excluding unused weights and the lookup table."""
    if model.text_encoder is None:
        raise ValueError("B0 needs the active T5Gemma2 encoder")
    release_staging(model, ck)
    tokens = model.text_encoder.embed_tokens
    from b0_groups import TextGroups
    with ExitStack() as cpu:
        cpu.enter_context(_stay_on_cpu(model, "embed_text_tokens"))
        cpu.enter_context(_stay_on_cpu(model, "codec_model"))
        cpu.enter_context(_stay_on_cpu(tokens, "weight"))
        cpu.enter_context(_stay_on_cpu(model.text_encoder, "layers"))
        model.to(device)
    tokens.forward = MethodType(_lookup, tokens)
    model.eval()
    model.text_encoder.streaming_groups = TextGroups(model.text_encoder, device)
