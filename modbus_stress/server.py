"""Asyncio Modbus TCP simulator: one listener per simulated device.

Hand-rolled MBAP/PDU handling (stdlib only) so every request can be
counted in the stats registry. Function codes 1, 2, 3, 4 (reads) and
5, 6, 15, 16 (writes). Modbus exceptions: 01 illegal function,
02 illegal data address, 03 illegal data value.
"""

from __future__ import annotations

import asyncio
import random
import struct
import time

from .config import Config
from .faults import FaultRegistry
from .plan import DevicePlan, build_plan
from .registers import RegisterBank
from .stats import WRITE_FCS, StatsRegistry

EX_ILLEGAL_FUNCTION = 0x01
EX_ILLEGAL_ADDRESS = 0x02
EX_ILLEGAL_VALUE = 0x03

_READ_BITS = {1: "coil", 2: "discrete"}
_READ_REGS = {3: "holding", 4: "input"}
_MAX_BITS = 2000
_MAX_REGS = 125


class _ModbusError(Exception):
    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


def _u16(data: bytes, offset: int = 0) -> int:
    return struct.unpack_from(">H", data, offset)[0]


class Simulator:
    def __init__(self, cfg: Config):
        self.config = cfg
        self.plan: list[DevicePlan] = []
        self.stats = StatsRegistry()
        # Fault injection (faults.py): runtime state, deliberately NOT
        # reset by start()/reset_stats() — a benchmark can reset its
        # counters mid-fault and the fault keeps applying.
        self.faults = FaultRegistry()
        self._fault_rng = random.Random()
        # Wall-clock start of the current stats window: set at start()
        # and at every reset_stats(). The benchmark report measures its
        # run duration from here.
        self.stats_started_at: float | None = None
        self._banks: dict[str, RegisterBank] = {}
        self._servers: list[asyncio.AbstractServer] = []
        self._writers: set[asyncio.StreamWriter] = set()
        self._animator: asyncio.Task | None = None
        self._running = False

    @property
    def running(self) -> bool:
        return self._running

    def reset_stats(self) -> None:
        """Swap in a fresh stats registry and restart the stats clock.

        Used at the start of a benchmark run so the report window
        covers exactly the measured run, without restarting listeners.
        The swap is a single attribute assignment (atomic under the
        GIL); in-flight requests keep recording into the old registry
        and are simply not counted in the new window.
        """
        self.stats = StatsRegistry()
        self.stats_started_at = time.time()
        for bank in self._banks.values():
            bank.reset_read_marks()

    def coverage(self) -> dict:
        """Per-tag read coverage for the current stats window.

        A tag counts as covered when every register it occupies has
        been read at least once since the window started (start() or
        the last reset_stats()). Banks that don't exist yet (simulator
        not started) simply contribute zero covered tags.
        """
        total = sum(p.tag_count for p in self.plan)
        read = 0
        for p in self.plan:
            bank = self._banks.get(p.name)
            if bank is not None:
                covered, _ = bank.coverage()
                read += covered
        return {
            "tags_total": total,
            "tags_read": read,
            "tags_never_read": total - read,
            "coverage_pct": round(read / total * 100, 2) if total else None,
        }

    async def start(self) -> None:
        if self._running:
            return
        cfg = self.config
        self.plan = build_plan(cfg)
        self.stats = StatsRegistry()
        self.stats_started_at = time.time()
        self._banks = {
            p.name: RegisterBank(p, rng_seed=1000 + p.index) for p in self.plan
        }
        try:
            for p in self.plan:
                server = await asyncio.start_server(
                    lambda r, w, plan=p: self._handle(r, w, plan),
                    cfg.host,
                    p.port,
                )
                self._servers.append(server)
        except Exception:
            await self._close_servers()
            raise
        self._animator = asyncio.create_task(self._animate())
        self._running = True

    async def stop(self) -> None:
        if self._animator is not None:
            self._animator.cancel()
            self._animator = None
        for writer in list(self._writers):
            writer.close()
        self._writers.clear()
        await self._close_servers()
        self._running = False
        self.stats_started_at = None

    async def _close_servers(self) -> None:
        for server in self._servers:
            server.close()
        for server in self._servers:
            await server.wait_closed()
        self._servers.clear()

    async def _animate(self) -> None:
        interval = self.config.value_update_ms / 1000.0
        while True:
            await asyncio.sleep(interval)
            now = time.monotonic()
            for bank in self._banks.values():
                bank.tick(now)

    # -- connection handling -------------------------------------------

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, plan: DevicePlan
    ) -> None:
        bank = self._banks[plan.name]
        dev_stats = self.stats.get(plan.name)
        peer = writer.get_extra_info("peername")
        client = peer[0] if peer else "unknown"
        dev_stats.connection_opened(client)
        self._writers.add(writer)
        try:
            # Blackout: new connections are dropped on the floor — the
            # port stays bound (listener lives) but nothing is served.
            if self.faults.blackout_active(plan.name):
                return
            while True:
                header = await reader.readexactly(7)
                tid, _proto, length, unit = struct.unpack(">HHHB", header)
                if length < 2 or length > 260:
                    break
                pdu = await reader.readexactly(length - 1)
                # Processing time: full request read -> response written.
                started = time.perf_counter()
                info, keep_open = await self._respond(
                    plan, bank, tid, unit, pdu, writer
                )
                duration_ms = (time.perf_counter() - started) * 1000.0
                # Record against the *current* registry: a reset_stats()
                # mid-connection moves this connection's later requests
                # into the new window.
                current = self.stats.get(plan.name)
                current.record(
                    info["fc"],
                    info["fc"] in WRITE_FCS,
                    client,
                    error=info["error"],
                    duration_ms=duration_ms,
                    values_returned=info["values_returned"],
                    values_written=info["values_written"],
                )
                if info.get("fault"):
                    current.record_fault()
                if not keep_open:
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._writers.discard(writer)
            dev_stats.connection_closed()
            writer.close()

    # -- fault-aware response path --------------------------------------

    async def _respond(
        self,
        plan: DevicePlan,
        bank: RegisterBank,
        tid: int,
        unit: int,
        pdu: bytes,
        writer: asyncio.StreamWriter,
    ) -> tuple[dict, bool]:
        """Serve one request, applying the device's fault if it has one.

        Returns (stats info, keep_open). With no fault set this is the
        plain path — process, write, done — so the hot path pays one
        ``any_active`` attribute check per request.
        """
        fault = self.faults.effective(plan.name) if self.faults.any_active else None
        if fault is None:
            response, info = self._process(pdu, bank)
            await self._write_frame(writer, tid, unit, response)
            return info, True

        ftype = fault["type"]
        fc = pdu[0] if pdu else 0
        faulted = {"fc": fc, "error": True, "values_returned": 0,
                   "values_written": 0, "fault": True}

        if ftype == "blackout":
            # Swallow the request whole: read, counted, never answered.
            # (New connections are dropped in _handle.)
            return faulted, True

        if ftype == "latency":
            delay_ms = fault["delay_ms"] + self._fault_rng.uniform(
                -fault["jitter_ms"], fault["jitter_ms"]
            )
            if delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000.0)
            response, info = self._process(pdu, bank)
            info["fault"] = True
            await self._write_frame(writer, tid, unit, response)
            return info, True

        # Remaining types are probabilistic: draw once per request.
        if self._fault_rng.random() * 100.0 >= fault["percent"]:
            response, info = self._process(pdu, bank)
            await self._write_frame(writer, tid, unit, response)
            return info, True

        if ftype == "exception":
            # Answered with an exception WITHOUT dispatching: a faulted
            # write must not change the bank.
            await self._write_frame(
                writer, tid, unit, bytes([fc | 0x80, fault["exception_code"]])
            )
            return faulted, True
        if ftype == "no_response":
            return faulted, True
        if ftype == "drop":
            return faulted, False
        # malformed: process normally, corrupt the frame on the wire.
        response, info = self._process(pdu, bank)
        info["error"] = True
        info["values_returned"] = 0
        info["fault"] = True
        frame = struct.pack(">HHHB", tid, 0, len(response) + 1, unit) + response
        variant = fault["variant"]
        if variant == "bad_txid":
            frame = struct.pack(
                ">HHHB", (tid + 1) & 0xFFFF, 0, len(response) + 1, unit
            ) + response
        elif variant == "bad_length":
            frame = struct.pack(
                ">HHHB", tid, 0, len(response) + 1 + 5, unit
            ) + response
        elif variant == "garbage":
            frame = self._garbage_frame(len(frame), tid)
        elif variant == "truncated":
            writer.write(frame[: max(1, len(frame) // 2)])
            await writer.drain()
            return info, False
        writer.write(frame)
        await writer.drain()
        return info, True

    @staticmethod
    async def _write_frame(
        writer: asyncio.StreamWriter, tid: int, unit: int, response: bytes
    ) -> None:
        writer.write(struct.pack(">HHHB", tid, 0, len(response) + 1, unit) + response)
        await writer.drain()

    def _garbage_frame(self, length: int, tid: int) -> bytes:
        """Random bytes of a plausible length. The first byte is forced
        away from the real transaction id's high byte, so a strict
        client always rejects the frame instead of occasionally
        accepting random bytes by chance."""
        data = bytearray(self._fault_rng.getrandbits(8) for _ in range(max(length, 9)))
        data[0] = (tid >> 8) ^ 0xFF
        return bytes(data)

    # -- PDU processing --------------------------------------------------

    def _process(self, pdu: bytes, bank: RegisterBank) -> tuple[bytes, dict]:
        """Dispatch one PDU; return (response PDU, stats info).

        The info dict carries what the caller needs to record the
        request once the response has been written: fc, error flag,
        and how many values the request returned (reads) or accepted
        (writes). Failed requests count 0 values.
        """
        if not pdu:
            return bytes([0x80, EX_ILLEGAL_VALUE]), {
                "fc": 0,
                "error": True,
                "values_returned": 0,
                "values_written": 0,
            }
        fc = pdu[0]
        data = pdu[1:]
        info = {"fc": fc, "error": False, "values_returned": 0, "values_written": 0}
        try:
            response, returned, written = self._dispatch(fc, data, bank)
        except _ModbusError as exc:
            info["error"] = True
            return bytes([fc | 0x80, exc.code]), info
        info["values_returned"] = returned
        info["values_written"] = written
        return response, info

    def _dispatch(self, fc: int, data: bytes, bank: RegisterBank) -> tuple[bytes, int, int]:
        """Return (response PDU, values_returned, values_written)."""
        if fc in _READ_BITS:
            response, count = self._read_bits(fc, data, bank)
            return response, count, 0
        if fc in _READ_REGS:
            response, count = self._read_regs(fc, data, bank)
            return response, count, 0
        if fc == 5:
            return self._write_single_coil(data, bank), 0, 1
        if fc == 6:
            return self._write_single_register(data, bank), 0, 1
        if fc == 15:
            response, count = self._write_multiple_coils(data, bank)
            return response, 0, count
        if fc == 16:
            response, count = self._write_multiple_registers(data, bank)
            return response, 0, count
        raise _ModbusError(EX_ILLEGAL_FUNCTION)

    @staticmethod
    def _addr_count(data: bytes, max_count: int) -> tuple[int, int]:
        if len(data) < 4:
            raise _ModbusError(EX_ILLEGAL_VALUE)
        address, count = _u16(data), _u16(data, 2)
        if count < 1 or count > max_count:
            raise _ModbusError(EX_ILLEGAL_VALUE)
        return address, count

    def _read_bits(self, fc: int, data: bytes, bank: RegisterBank) -> tuple[bytes, int]:
        address, count = self._addr_count(data, _MAX_BITS)
        try:
            bits = bank.read(_READ_BITS[fc], address, count)
        except ValueError:
            raise _ModbusError(EX_ILLEGAL_ADDRESS) from None
        packed = bytearray((count + 7) // 8)
        for i, bit in enumerate(bits):
            if bit:
                packed[i // 8] |= 1 << (i % 8)
        return bytes([fc, len(packed)]) + bytes(packed), count

    def _read_regs(self, fc: int, data: bytes, bank: RegisterBank) -> tuple[bytes, int]:
        address, count = self._addr_count(data, _MAX_REGS)
        try:
            regs = bank.read(_READ_REGS[fc], address, count)
        except ValueError:
            raise _ModbusError(EX_ILLEGAL_ADDRESS) from None
        return bytes([fc, 2 * count]) + struct.pack(f">{count}H", *regs), count

    def _write_single_coil(self, data: bytes, bank: RegisterBank) -> bytes:
        if len(data) < 4:
            raise _ModbusError(EX_ILLEGAL_VALUE)
        address, raw = _u16(data), _u16(data, 2)
        if raw not in (0xFF00, 0x0000):
            raise _ModbusError(EX_ILLEGAL_VALUE)
        try:
            bank.write("coil", address, [raw == 0xFF00])
        except ValueError:
            raise _ModbusError(EX_ILLEGAL_ADDRESS) from None
        return bytes([5]) + data[:4]

    def _write_single_register(self, data: bytes, bank: RegisterBank) -> bytes:
        if len(data) < 4:
            raise _ModbusError(EX_ILLEGAL_VALUE)
        address, value = _u16(data), _u16(data, 2)
        try:
            bank.write("holding", address, [value])
        except ValueError:
            raise _ModbusError(EX_ILLEGAL_ADDRESS) from None
        return bytes([6]) + data[:4]

    def _write_multiple_coils(self, data: bytes, bank: RegisterBank) -> tuple[bytes, int]:
        address, count = self._addr_count(data, 1968)
        if len(data) < 5:
            raise _ModbusError(EX_ILLEGAL_VALUE)
        byte_count = data[4]
        if byte_count != (count + 7) // 8 or len(data) < 5 + byte_count:
            raise _ModbusError(EX_ILLEGAL_VALUE)
        payload = data[5 : 5 + byte_count]
        values = [bool(payload[i // 8] >> (i % 8) & 1) for i in range(count)]
        try:
            bank.write("coil", address, values)
        except ValueError:
            raise _ModbusError(EX_ILLEGAL_ADDRESS) from None
        return bytes([15]) + struct.pack(">HH", address, count), count

    def _write_multiple_registers(self, data: bytes, bank: RegisterBank) -> tuple[bytes, int]:
        address, count = self._addr_count(data, 123)
        if len(data) < 5:
            raise _ModbusError(EX_ILLEGAL_VALUE)
        byte_count = data[4]
        if byte_count != 2 * count or len(data) < 5 + byte_count:
            raise _ModbusError(EX_ILLEGAL_VALUE)
        values = list(struct.unpack(f">{count}H", data[5 : 5 + byte_count]))
        try:
            bank.write("holding", address, values)
        except ValueError:
            raise _ModbusError(EX_ILLEGAL_ADDRESS) from None
        return bytes([16]) + struct.pack(">HH", address, count), count
