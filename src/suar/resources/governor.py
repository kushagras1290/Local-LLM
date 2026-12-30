"""Read-only host pressure signals and admission rules (B37)."""

from __future__ import annotations

import ctypes
import os
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path

GIB = 1024**3
_PRESSURE = {1: "normal", 2: "warning", 4: "critical"}
_THERMAL = {0: "nominal", 1: "moderate", 2: "heavy", 3: "trapping", 4: "sleeping"}
_libc = ctypes.CDLL(None, use_errno=True)


def _sysctl(name: str) -> bytes | None:
    size = ctypes.c_size_t(0)
    key = name.encode()
    if _libc.sysctlbyname(key, None, ctypes.byref(size), None, 0) != 0:
        return None
    buffer = ctypes.create_string_buffer(size.value)
    if _libc.sysctlbyname(key, buffer, ctypes.byref(size), None, 0) != 0:
        return None
    return buffer.raw[: size.value]


def sysctl_int(name: str) -> int | None:
    raw = _sysctl(name)
    return int.from_bytes(raw, "little") if raw and len(raw) in (4, 8) else None


def sysctl_text(name: str) -> str | None:
    raw = _sysctl(name)
    return raw.rstrip(b"\0").decode("utf-8", "replace") if raw else None


def _thermal_level() -> int | None:
    token = ctypes.c_int(0)
    name = b"com.apple.system.thermalpressurelevel"
    if _libc.notify_register_check(name, ctypes.byref(token)) != 0:
        return None
    state = ctypes.c_uint64(0)
    status = _libc.notify_get_state(token, ctypes.byref(state))
    _libc.notify_cancel(token)
    return int(state.value) if status == 0 else None


class _SwapUsage(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_uint64),
        ("available", ctypes.c_uint64),
        ("used", ctypes.c_uint64),
        ("page_size", ctypes.c_uint32),
        ("encrypted", ctypes.c_uint32),
    ]


@dataclass(frozen=True, slots=True)
class Pressure:
    """None means the measurement is unavailable, never zero."""

    memory: str | None
    memory_total_bytes: int | None
    swap_used_bytes: int | None
    thermal: str | None
    disk_free_bytes: int
    load_1m: float

    @property
    def critical(self) -> bool:
        return self.memory == "critical" or self.thermal in ("trapping", "sleeping")

    @property
    def elevated(self) -> bool:
        return self.critical or self.memory == "warning" or self.thermal == "heavy"

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def sample(path: Path) -> Pressure:
    swap_raw = _sysctl("vm.swapusage")
    swap = (
        _SwapUsage.from_buffer_copy(swap_raw).used
        if swap_raw and len(swap_raw) >= ctypes.sizeof(_SwapUsage)
        else None
    )
    level = sysctl_int("kern.memorystatus_vm_pressure_level")
    thermal = _thermal_level()
    return Pressure(
        memory=_PRESSURE.get(level) if level is not None else None,
        memory_total_bytes=sysctl_int("hw.memsize"),
        swap_used_bytes=swap,
        thermal=_THERMAL.get(thermal) if thermal is not None else None,
        disk_free_bytes=shutil.disk_usage(path).free,
        load_1m=round(os.getloadavg()[0], 2),
    )


def host_facts() -> dict[str, object]:
    return {
        "chip": sysctl_text("machdep.cpu.brand_string"),
        "model": sysctl_text("hw.model"),
        "cpu_count": os.cpu_count(),
        "macos": sysctl_text("kern.osproductversion"),
        "build": sysctl_text("kern.osversion"),
        "arch": os.uname().machine,
    }
