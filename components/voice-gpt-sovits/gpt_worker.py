"""AI Buddy local G3. V5 Turbo FP16 AR, GSV.CPP 0.1.3 Vulkan, one voice model per worker."""
import base64
from contextlib import ExitStack, contextmanager
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import time

from worker_protocol import directory, reference, speech, worker, WorkerError
from g3_assets import materialize

HOST = "127.0.0.1"
RATE = 48000
PARAMS = dict(text_lang="zh", seed=42, sample_steps=4, cfg_rate=0.0, top_k=15,
              top_p=1.0, temperature=1.0, repetition_penalty=1.35, speed_factor=1.0,
              voice="default", text_split_method="cut0", media_type="wav",
              stream=True, timeout_ms=110000)

# The embedded frontend must only use its bundled language data. In particular,
# a missing dictionary must never turn a local speak request into a download.
FRONTEND = """
import runpy, sys, threading, os, psutil
def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        raise PermissionError("local G3 frontend is offline")
sys.addaudithook(offline)
sys.argv.pop(0)
sidecar=runpy.run_path(sys.argv[0])
handler=sidecar['Handler']
reply=handler._json
post=handler.do_POST
def public_reply(self, code, values):
    reply(self,code,{k:v for k,v in values.items() if k not in ('cached','g2p_cache','g2p_cache_entries')})
def local_post(self):
    # Require the native engine owned by our parent. Even other loopback
    # processes must not get access to text or the phoneme cache.
    try:
        size=int(self.headers.get("Content-Length","0"))
        engine=psutil.Process(int(open('engine.pid',encoding='ascii').read()))
        allowed=(0<size<=65536 and not self.headers.get('Transfer-Encoding')
                 and engine.ppid()==os.getppid() and engine.name().lower()=='gsv_server.exe'
                 and any(c.laddr==self.client_address and c.raddr==self.connection.getsockname()
                         for c in engine.net_connections(kind='tcp4')))
    except (ValueError, OSError, psutil.Error):
        allowed=False
    if not allowed:
        self.close_connection=True
        return self._json(403,{'message':'denied'})
    self.connection.settimeout(15)
    return post(self)
handler.do_POST=local_post
handler._json=public_reply
def failed_thread(event):
    if event.thread.name.endswith('(warm)'):
        os._exit(2)
threading.excepthook=failed_thread
sidecar['main']()
"""


def local_directory(req, key):
    # Host supplies namespaced Windows paths. Native GGUF and ONNX readers
    # also use forward slashes, which are incompatible with that prefix.
    raw = str(directory(req, key))
    if raw.startswith("\\\\?\\") and raw[5:7] == ":\\":
        return Path(raw[4:])
    return Path(raw)


def environment(runtime, work):
    data = runtime / "models/frontend"
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "COMSPEC") if k in os.environ}
    env.update({k: str(work) for k in ("TMP", "TEMP", "HOME", "USERPROFILE", "APPDATA",
                                      "LOCALAPPDATA", "XDG_CACHE_HOME", "HF_HOME")})
    env["PATH"] = os.pathsep.join(map(str, (runtime / "gsv", runtime / "python",
                                           Path(env["SYSTEMROOT"]) / "System32", env["SYSTEMROOT"])))
    env.update(GSV_G2PW_MODEL=str(data / "g2pw"), GSV_BERT_DIR=str(data / "bert_tokenizer"),
               GSV_FAST_LANGDETECT=str(data / "fast_langdetect"), NLTK_DATA=str(data / "nltk_data"),
               HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTHONIOENCODING="utf-8",
               PYTHONDONTWRITEBYTECODE="1")
    return env


def write_manifest(assets, runtime, work):
    models = runtime / "models"
    manifest = dict(name="default", version="v5turbo", ar=str(assets / "gsv-ar-f16.gguf"),
                    cond=str(models / "gsv-cond-f16.gguf"), dit=str(models / "gsv-dit-f16all.gguf"),
                    hubert=str(models / "gsv-hubert-f16.gguf"), refcode=str(models / "gsv-refcode.gguf"),
                    bert=str(models / "gsv-bert-f16.gguf"), vocoder=str(models / "gsv-vocoder-f32.gguf"),
                    filter=str(models / "resampy_kaiser_best.bin"))
    if (not (models / "frontend/g2pw/g2pW.onnx").is_file() or
            any(not Path(manifest[k]).is_file() for k in ("ar", "cond", "dit", "hubert", "refcode", "bert", "vocoder", "filter"))):
        raise WorkerError("VOICE_ASSETS_INVALID", "G3 配音组件不完整，请重新校验本地组件")
    target = work / "voices/default/manifest.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return manifest


def port():
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


@contextmanager
def request(port_no, path, token="", payload=None, timeout=2):
    conn = HTTPConnection(HOST, port_no, timeout=timeout)
    headers = {"Connection": "close"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        if payload is None:
            conn.request("GET", path, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            conn.request("POST", path, json.dumps(payload, ensure_ascii=False).encode("utf8"), headers)
        with conn.getresponse() as reply:
            if reply.status != 200:
                raise WorkerError("VOICE_WORKER_ERROR", f"G3 本地服务响应异常（HTTP {reply.status}）")
            yield reply
    finally:
        conn.close()


def check_running(*procs):
    if any(proc.poll() is not None for proc in procs):
        raise WorkerError("VOICE_WORKER_CLOSED", "G3 服务已退出，请重新启动并检查 Vulkan 设备和组件")


def wait_ready(proc, port_no, predicate, deadline):
    while time.monotonic() < deadline:
        check_running(proc)
        try:
            with request(port_no, "/health") as reply:
                if predicate(json.loads(reply.read(65536))):
                    return
        except (OSError, HTTPException):
            pass
        time.sleep(.05)
    raise WorkerError("VOICE_WORKER_TIMEOUT", "G3 本地服务未能及时启动")


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=3)


def sweep_interrupted_references(cache):
    # A forced process-tree shutdown can interrupt NamedTemporaryFile cleanup.
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    for previous in cache.glob('g3-*-*'):
        parts = previous.name.split('-', 2)
        if not parts[1].isdecimal() or previous.is_symlink() or previous.is_junction():
            continue
        pid = int(parts[1])
        if not 0 < pid <= 0xffffffff:
            continue
        proc = kernel.OpenProcess(0x100000, False, pid)
        if proc:
            kernel.CloseHandle(ctypes.c_void_p(proc))
            continue
        if ctypes.get_last_error() != 87:
            continue
        directory = previous / 'refs'
        if directory.is_symlink() or directory.is_junction():
            continue
        for f in directory.glob('tmp*.wav'):
            if f.is_file() and not f.is_symlink():
                f.unlink(missing_ok=True)


@contextmanager
def service(req):
    assets = local_directory(req, "assetRoot")
    cache = local_directory(req, "cacheRoot")
    runtime = materialize(assets, cache)
    parent = str(os.getpid())
    with ExitStack() as stack:
        sweep_interrupted_references(cache)
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=cache, prefix="g3-"+parent+"-", ignore_cleanup_errors=True)))
        refs = work / "refs"
        refs.mkdir()
        manifest = write_manifest(assets, runtime, work)
        env = environment(runtime, work)

        def start(*args):
            proc = subprocess.Popen(args, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            stack.callback(stop, proc)
            return proc

        deadline = time.monotonic() + 200
        frontend_port = port()
        frontend = start(runtime / "python/python.exe", "-B", "-u", "-c", FRONTEND,
                         runtime / "frontend/text_sidecar.py", "--host", HOST, "--port", str(frontend_port),
                         "--parent-pid", parent)
        # Start Vulkan loading as soon as the frontend binds. The frontend's
        # language warmup may continue while the native engine loads its model.
        wait_ready(frontend, frontend_port, lambda s: s.get("ok"), deadline)
        engine_port, token = port(), secrets.token_hex(24)
        engine = start(runtime / "gsv/gsv_server.exe", "--models", work, "--device", "vulkan",
                       "--host", HOST, "--port", str(engine_port), "--sidecar", f"{HOST}:{frontend_port}",
                       "--allow-path", refs, "--parent-pid", parent, "--token", token)
        (work / "engine.pid").write_text(str(engine.pid), encoding="ascii")
        wait_ready(frontend, frontend_port, lambda s: s.get("ready"), deadline)
        wait_ready(engine, engine_port, lambda s: s.get("engine") == "ready" and s.get("sidecar"), deadline)
        with request(engine_port, "/models", token) as reply:
            models = json.loads(reply.read(65536))
        active = next((v for v in models["voices"] if v["name"] == "default"), {})
        if models["current"] != "default" or any(Path(active.get(k, "")).resolve() != Path(manifest[k]).resolve()
                                                for k in ("ar", "cond", "dit")):
            raise WorkerError("VOICE_ASSETS_INVALID", "G3 运行模型与安装清单不匹配")
        check_running(engine, frontend)
        yield engine_port, token, refs, engine, frontend


def synthesis_payload(text, prompt_text, prompt_lang, ref_audio_path):
    """Give the acoustic model a boundary before a Chinese opening syllable."""
    params = PARAMS.copy()
    if text and '\u3400' <= text[0] <= '\u9fff':
        # Only the synthesis input gets a boundary. Keep captions, the voice
        # reference transcript and language selection exactly as supplied.
        text = '。' + text
        params.update(top_k=5, temperature=0.8)
    return dict(params, text=text, prompt_text=prompt_text, prompt_lang=prompt_lang,
                ref_audio_path=ref_audio_path)


def generate(text, ref, session):
    engine_port, token, refs, engine, frontend = session
    check_running(engine, frontend)
    started = time.perf_counter()
    # C++ keys its reference cache by file contents. Keep a fresh private copy
    # only while synthesizing and never grant access to user profile folders.
    with tempfile.NamedTemporaryFile(dir=refs, suffix=".wav", delete_on_close=False) as wav:
        with ref[0].open("rb") as source:
            audio = source.read(32 * 1024**2 + 1)
        if len(audio) > 32 * 1024**2 or hashlib.sha256(audio).hexdigest() != ref[3]:
            raise WorkerError("VOICE_REFERENCE_INVALID", "参考音频无效或已变更")
        wav.write(audio)
        wav.close()
        payload = synthesis_payload(text, ref[1], ref[2], wav.name)
        with request(engine_port, "/tts", token, payload, timeout=115) as reply:
            header = reply.read(44)
            if (not reply.chunked or len(header) != 44 or header[:4] != b"RIFF" or
                    header[8:16] != b"WAVEfmt " or header[20:24] != b"\x01\x00\x01\x00" or
                    header[34:40] != b"\x10\x00data" or int.from_bytes(header[24:28], "little") != RATE):
                raise WorkerError("VOICE_PCM_INVALID", "G3 返回音频格式无效")
            # cut0 produces the complete utterance together. A RIFF header is
            # not audio. Split the result only to bound private IPC line sizes.
            pcm = reply.read(RATE * 2 * 240 + 1)
    if not pcm or len(pcm) % 2 or not any(abs(v) > 1 for v in memoryview(pcm).cast("h")):
        raise WorkerError("VOICE_PCM_INVALID", "G3 音频静音或不完整")
    first = time.perf_counter() - started
    for offset in range(0, len(pcm), RATE * 2):
        chunk = pcm[offset:offset + RATE * 2]
        yield dict(type="pcm", pcm=base64.b64encode(chunk).decode("ascii"), sample_rate=RATE,
                   elapsed=time.perf_counter() - started)
    elapsed = time.perf_counter() - started
    duration = len(pcm) / (RATE * 2)
    yield dict(type="done", reference_sha256=ref[3], reference_text_sha256=ref[4],
               first_pcm_seconds=first, generation_seconds=elapsed, audio_seconds=duration, rtf=elapsed/duration)


def main():
    with ExitStack() as stack:
        session = None

        def handle(req):
            nonlocal session
            if req["op"] == "initialize" and session is None:
                started = time.perf_counter()
                session = stack.enter_context(service(req))
                yield dict(type="result", state="ready", load_seconds=time.perf_counter() - started)
            elif req["op"] == "speak" and session is not None:
                text, _ = speech(req)
                yield from generate(text, reference(req), session)
            else:
                raise WorkerError("VOICE_TTS_NOT_READY", "GPT-SoVITS 尚未准备就绪")

        worker(handle)


if __name__ == "__main__":
    main()
