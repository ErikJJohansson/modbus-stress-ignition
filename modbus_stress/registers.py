"""Per-device register banks with value animation.

Float32/int32 are stored big-endian, high word first (Ignition's Modbus
default, reverseWordOrder off). A client write holds its value for at
least WRITE_HOLD_SECONDS before the animator resumes changing it.
"""

from __future__ import annotations

import math
import random
import struct
import threading
import time

from .plan import DevicePlan, TagDef

WRITE_HOLD_SECONDS = 5.0

_REGISTER_AREAS = ("holding", "input")
_BIT_AREAS = ("coil", "discrete")


def _to_signed16(value: int) -> int:
    return value - 0x10000 if value & 0x8000 else value


def _pack_u32(value: int) -> list[int]:
    value &= 0xFFFFFFFF
    return [(value >> 16) & 0xFFFF, value & 0xFFFF]


def _pack_f32(value: float) -> list[int]:
    return list(struct.unpack(">HH", struct.pack(">f", value)))


class RegisterBank:
    def __init__(self, plan: DevicePlan, rng_seed: int):
        self.plan = plan
        self._rng = random.Random(rng_seed)
        self._lock = threading.Lock()
        self._holding = [0] * plan.holding_size
        self._input = [0] * plan.input_size
        self._coils = [False] * plan.coil_size
        self._discrete = [False] * plan.discrete_size
        # Read-coverage marks: one byte per register/bit, set on every
        # successful read. Used to prove which tags a client actually
        # polled (see coverage()). Cleared by reset_read_marks().
        self._read_marks = {
            "holding": bytearray(plan.holding_size),
            "input": bytearray(plan.input_size),
            "coil": bytearray(plan.coil_size),
            "discrete": bytearray(plan.discrete_size),
        }
        # (area, address) -> monotonic time at which animation may resume
        self._hold_until: dict[tuple[str, int], float] = {}
        self.tick(0.0)

    # -- raw access ----------------------------------------------------

    def _array(self, area: str) -> list:
        return {
            "holding": self._holding,
            "input": self._input,
            "coil": self._coils,
            "discrete": self._discrete,
        }[area]

    def read(self, area: str, address: int, count: int) -> list:
        with self._lock:
            arr = self._array(area)
            if address < 0 or count < 1 or address + count > len(arr):
                raise ValueError(
                    f"{area} read {address}+{count} out of range (size {len(arr)})"
                )
            marks = self._read_marks[area]
            marks[address : address + count] = b"\x01" * count
            return list(arr[address : address + count])

    # -- read coverage ---------------------------------------------------

    def reset_read_marks(self) -> None:
        """Forget every read mark (a new stats window starts empty)."""
        with self._lock:
            for marks in self._read_marks.values():
                marks[:] = bytes(len(marks))

    def coverage(self) -> tuple[int, int]:
        """(tags_fully_read, total_tags) since the last marks reset.

        A tag counts as read only when *every* register it occupies
        has been read — a 2-register tag needs both halves. Runs in
        O(total registers); called only when stats are requested.
        """
        with self._lock:
            read = 0
            for tag in self.plan.tags:
                marks = self._read_marks[tag.area]
                if all(marks[tag.address : tag.address + tag.registers]):
                    read += 1
            return read, len(self.plan.tags)

    def write(self, area: str, address: int, values: list) -> None:
        if area not in ("holding", "coil"):
            raise ValueError(f"area {area} is read-only")
        with self._lock:
            arr = self._array(area)
            if address < 0 or address + len(values) > len(arr):
                raise ValueError(
                    f"{area} write {address}+{len(values)} out of range "
                    f"(size {len(arr)})"
                )
            hold_until = time.monotonic() + WRITE_HOLD_SECONDS
            for i, value in enumerate(values):
                arr[address + i] = (
                    int(value) & 0xFFFF if area == "holding" else bool(value)
                )
                self._hold_until[(area, address + i)] = hold_until

    # -- animation -----------------------------------------------------

    def _held(self, tag: TagDef, now: float) -> bool:
        return any(
            self._hold_until.get((tag.area, tag.address + i), 0.0) > now
            for i in range(tag.registers)
        )

    def tick(self, now: float) -> None:
        with self._lock:
            for idx, tag in enumerate(self.plan.tags):
                if self._held(tag, now):
                    continue
                phase = idx * 0.7
                if tag.kind == "int16":
                    current = _to_signed16(self._holding[tag.address])
                    current += self._rng.randint(-100, 100)
                    current = max(-32768, min(32767, current))
                    self._holding[tag.address] = current & 0xFFFF
                elif tag.kind == "int32":
                    value = int(1_000_000 * math.sin(now / 10.0 + phase))
                    self._holding[tag.address : tag.address + 2] = _pack_u32(value)
                elif tag.kind == "float32":
                    value = 100.0 * math.sin(now / 7.0 + phase) + 50.0 * math.sin(
                        now / 3.0 + phase * 2.0
                    )
                    self._holding[tag.address : tag.address + 2] = _pack_f32(value)
                elif tag.kind == "coil":
                    if self._rng.random() < 0.1:
                        self._coils[tag.address] = not self._coils[tag.address]
                elif tag.kind == "input16":
                    ramp = int(now * 10 + idx * 137) % 0x10000
                    self._input[tag.address] = ramp
                elif tag.kind == "discrete":
                    if self._rng.random() < 0.1:
                        self._discrete[tag.address] = not self._discrete[tag.address]
