"""Asyncio Modbus TCP simulator: one listener per simulated device.

Hand-rolled MBAP/PDU handling (stdlib only) so every request can be
counted in the stats registry. Function codes 1, 2, 3, 4 (reads) and
5, 6, 15, 16 (writes). Modbus exceptions: 01 illegal function,
02 illegal data address, 03 illegal data value.
"""

from __future__ import annotations

import asyncio
import struct
import time

from .config import Config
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
        self._banks: dict[str, RegisterBank] = {}
        self._servers: list[asyncio.AbstractServer] = []
        self._writers: set[asyncio.StreamWriter] = set()
        self._animator: asyncio.Task | None = None
        self._running = False

    @property
    def running(self) -> bool:
        return self._running

    async def start(self) -> None:
        if self._running:
            return
        cfg = self.config
        self.plan = build_plan(cfg)
        self.stats = StatsRegistry()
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
            while True:
                header = await reader.readexactly(7)
                tid, _proto, length, unit = struct.unpack(">HHHB", header)
                if length < 2 or length > 260:
                    break
                pdu = await reader.readexactly(length - 1)
                response = self._process(pdu, bank, dev_stats, client)
                writer.write(
                    struct.pack(">HHHB", tid, 0, len(response) + 1, unit) + response
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._writers.discard(writer)
            dev_stats.connection_closed()
            writer.close()

    # -- PDU processing --------------------------------------------------

    def _process(self, pdu: bytes, bank: RegisterBank, dev_stats, client: str) -> bytes:
        if not pdu:
            return bytes([0x80, EX_ILLEGAL_VALUE])
        fc = pdu[0]
        data = pdu[1:]
        try:
            response = self._dispatch(fc, data, bank)
            error = False
        except _ModbusError as exc:
            response = bytes([fc | 0x80, exc.code])
            error = True
        dev_stats.record(fc, fc in WRITE_FCS, client, error=error)
        return response

    def _dispatch(self, fc: int, data: bytes, bank: RegisterBank) -> bytes:
        if fc in _READ_BITS:
            return self._read_bits(fc, data, bank)
        if fc in _READ_REGS:
            return self._read_regs(fc, data, bank)
        if fc == 5:
            return self._write_single_coil(data, bank)
        if fc == 6:
            return self._write_single_register(data, bank)
        if fc == 15:
            return self._write_multiple_coils(data, bank)
        if fc == 16:
            return self._write_multiple_registers(data, bank)
        raise _ModbusError(EX_ILLEGAL_FUNCTION)

    @staticmethod
    def _addr_count(data: bytes, max_count: int) -> tuple[int, int]:
        if len(data) < 4:
            raise _ModbusError(EX_ILLEGAL_VALUE)
        address, count = _u16(data), _u16(data, 2)
        if count < 1 or count > max_count:
            raise _ModbusError(EX_ILLEGAL_VALUE)
        return address, count

    def _read_bits(self, fc: int, data: bytes, bank: RegisterBank) -> bytes:
        address, count = self._addr_count(data, _MAX_BITS)
        try:
            bits = bank.read(_READ_BITS[fc], address, count)
        except ValueError:
            raise _ModbusError(EX_ILLEGAL_ADDRESS) from None
        packed = bytearray((count + 7) // 8)
        for i, bit in enumerate(bits):
            if bit:
                packed[i // 8] |= 1 << (i % 8)
        return bytes([fc, len(packed)]) + bytes(packed)

    def _read_regs(self, fc: int, data: bytes, bank: RegisterBank) -> bytes:
        address, count = self._addr_count(data, _MAX_REGS)
        try:
            regs = bank.read(_READ_REGS[fc], address, count)
        except ValueError:
            raise _ModbusError(EX_ILLEGAL_ADDRESS) from None
        return bytes([fc, 2 * count]) + struct.pack(f">{count}H", *regs)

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

    def _write_multiple_coils(self, data: bytes, bank: RegisterBank) -> bytes:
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
        return bytes([15]) + struct.pack(">HH", address, count)

    def _write_multiple_registers(self, data: bytes, bank: RegisterBank) -> bytes:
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
        return bytes([16]) + struct.pack(">HH", address, count)
