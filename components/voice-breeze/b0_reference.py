"""Transient reference codes for one serial, already loaded B0 worker.

The caller must authorize the reference and call worker_protocol.reference
for every utterance, including hits. Clear on revocation, or exit the worker.
"""

from collections import OrderedDict
from contextlib import closing
from hashlib import sha256


class _ReferenceCache:
    def __init__(self, worker, version):
        self.worker = worker
        self.version = version
        self.original = worker.generate
        self.binding = None
        self.clear()

    def clear(self):
        self.codes = OrderedDict()

    def generate(self, text, instruction, ref):
        from breeze_infer import templates

        path, transcript, language, audio_sha, text_sha = ref
        worker = self.worker
        codec = worker.codec
        binding = (id(worker.model), id(codec), id(codec.model))
        if self.binding != binding:
            self.clear()
            self.binding = binding
        if codec.model.training:
            raise RuntimeError("Reference caching requires an evaluation codec")

        # Never consult a resident entry using a stale or forged reference.
        def check_reference():
            actual = worker.reference(dict(reference=dict(
                path=path, text=transcript, language=language)))
            if actual != ref:
                raise ValueError("B0 reference changed during request")

        resident = self.codes
        scope = sha256(str(path).encode("utf-8")).digest()
        key = (self.version, scope, audio_sha, text_sha, language)
        original_encode = templates._encode_prompt_audio
        codes = None

        def encode(audio_tokenizer, audio_path):
            nonlocal codes
            if (audio_tokenizer is not codec or str(audio_path) != str(path)
                    or resident is not self.codes):
                raise ValueError("Unexpected B0 reference binding")
            if codes is not None:
                return codes.clone()
            check_reference()
            if key in resident:
                codes = resident[key]
            else:
                result = original_encode(audio_tokenizer, audio_path)
                check_reference()
                if result.device.type != "cpu" or result.ndim != 2:
                    raise ValueError("Unexpected B0 reference code layout")
                codes = result.clone()
            return codes.clone()

        # The pinned worker prepares both CFG branches before its first PCM.
        # Restore the template even if preparation fails or playback is cancelled.
        with closing(self.original(text, instruction, ref)) as stream:
            templates._encode_prompt_audio = encode
            try:
                first = next(stream)
            finally:
                templates._encode_prompt_audio = original_encode
            yield first
            yield from stream

        # An in-flight request must not repopulate a cleared authorization.
        if codes is not None and resident is self.codes:
            resident[key] = codes
            resident.move_to_end(key)
            if len(resident) > 4:
                resident.popitem(last=False)


def install(worker, version):
    """Wrap only this process's worker.generate after loading the pinned model."""
    previous = getattr(worker.generate, "__self__", None)
    if isinstance(previous, _ReferenceCache):
        previous.clear()
        worker.generate = previous.original
    cache = _ReferenceCache(worker, version)
    worker.generate = cache.generate
    return cache
