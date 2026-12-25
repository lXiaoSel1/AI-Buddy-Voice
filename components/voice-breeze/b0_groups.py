"""Bounded BF16 text-layer streaming for the serial Breeze inference worker.

The embedding, rotary buffer and final normalizer live outside this sequence.
The two decode graphs never use the text layers. Do not record this forward in
a graph or share it between requests. All layer parameters are inference-only.
"""
import torch

GROUP_SIZE = 2


class TextGroups:
    def __init__(self, encoder, device):
        layers = list(encoder.layers)
        if len(layers) != 26 or len(layers) != encoder.config.num_hidden_layers:
            raise ValueError("Unrecognized text encoder layout")
        self.host = []
        groups = [layers[i:i + GROUP_SIZE] for i in range(0, len(layers), GROUP_SIZE)]
        for i, group in enumerate(groups):
            params = [p for layer in group for p in layer.parameters()]
            if (not params or any(p.dtype != torch.bfloat16 or p.device.type != 'cpu'
                                  or not p.is_contiguous() or p.requires_grad for p in params)
                    or any(list(layer.buffers()) for layer in group)):
                raise ValueError("Expected frozen CPU BF16 layers without buffers")
            n = sum(p.numel() for p in params)
            host = torch.empty(n, dtype=torch.bfloat16, pin_memory=True, device='cpu')
            if i == 0:
                self.buffer = torch.empty_like(host, device=device)
            if n > self.buffer.numel():
                raise ValueError("Inconsistent text layer shapes")
            pos = 0
            for param in params:
                end = pos + param.numel()
                host[pos:end].copy_(param.detach().view(-1))
                # Tied to a slot, populated by the pre-hook immediately before use.
                param.data = self.buffer[pos:end].view_as(param)
                pos = end
            self.host.append(host)
            group[0].register_forward_pre_hook(self.before(i))

    def before(self, i):
        def stage(layer, args):
            if layer.training or torch.cuda.is_current_stream_capturing():
                raise RuntimeError("Text streaming requires eager evaluation")
            # The copy and both layers execute in order on the same CUDA stream.
            src = self.host[i]
            self.buffer[:src.numel()].copy_(src, non_blocking=True)
        return stage
