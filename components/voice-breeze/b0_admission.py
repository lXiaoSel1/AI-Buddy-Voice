"""B0-A single-stream GPU admission. Only read the selected NVIDIA adapter."""
import ctypes as ct
import os
from typing import NamedTuple

MiB = 1 << 20
GiB = 1 << 30
# 5.58 GiB measured peak, plus ~1.67 GiB for sample gaps, longer inputs
# and desktop allocations. Do not use this limit for full-resident B0.
_REQUIRED = 7424 * MiB
_LEGACY = 9728 * MiB


class Decision(NamedTuple):
    allowed: bool
    message: str
    free: int
    required: int


def board_memory(device_uuid):
    """Return free and total bytes. WDDM CUDA free alone can exceed board free."""
    if os.name != 'nt' or not device_uuid:
        return None
    try:
        # LOAD_LIBRARY_SEARCH_SYSTEM32. Never import a local NVML shim.
        lib = ct.WinDLL('nvml.dll', winmode=0x800)
        if lib.nvmlInit_v2() != 0:
            return None
        try:
            handle = ct.c_void_p()
            uuid = ('GPU-' + str(device_uuid).removeprefix('GPU-')).encode('ascii')
            if lib.nvmlDeviceGetHandleByUUID(uuid, ct.byref(handle)) or not handle.value:
                return None
            # nvmlMemory_t v1 fields are total, free, used (uint64 bytes).
            mem = (ct.c_uint64 * 3)()
            if lib.nvmlDeviceGetMemoryInfo(handle, ct.byref(mem)) != 0:
                return None
            return mem[1], mem[0]
        finally:
            lib.nvmlShutdown()
    except (OSError, AttributeError, UnicodeError):
        return None


def admission(cuda_free, total, board):
    if not 0 <= cuda_free <= total or not total:
        return Decision(False, '无法核实显存（GiB），请检查显卡驱动后重试。', 0, _LEGACY)
    valid = (board is not None and 0 <= board[0] <= board[1] and board[1] > 0
             and abs(board[1] - total) <= 256 * MiB)
    free = min(cuda_free, board[0]) if valid else cuda_free
    required = _REQUIRED if valid else _LEGACY
    fallback = '' if valid else '无法核实整卡余量，按原安全门槛检查。'
    message = (f'{fallback}Breeze 启动需空闲 {required/GiB:.2f} GiB，'
               f'当前可用 {free/GiB:.2f} GiB，总量 {total/GiB:.2f} GiB。')
    if free < required:
        message += f'还差 {(required - free + MiB - 1) // MiB} MiB（向上取整）。'
    return Decision(free >= required, message, free, required)


def check_device(torch, device):
    free, total = torch.cuda.mem_get_info(device)
    uuid = getattr(torch.cuda.get_device_properties(device), 'uuid', None)
    return admission(free, total, board_memory(uuid))
