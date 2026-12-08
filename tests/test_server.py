import asyncio
import struct
import unittest

from modbus_stress.config import Config
from modbus_stress.server import Simulator

BASE_PORT = 15020


async def request(reader, writer, pdu: bytes, tid: int = 1) -> bytes:
    """Send one Modbus TCP frame, return the response PDU."""
    writer.write(struct.pack(">HHHB", tid, 0, len(pdu) + 1, 1) + pdu)
    await writer.drain()
    header = await reader.readexactly(7)
    _tid, _proto, length, _unit = struct.unpack(">HHHB", header)
    return await reader.readexactly(length - 1)


def pdu(fc: int, *rest: int) -> bytes:
    return bytes([fc]) + struct.pack(">HH", *rest) if rest else bytes([fc])


class TestServer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sim = Simulator(
            Config(
                device_count=2,
                total_tags=40,
                base_port=BASE_PORT,
                host="127.0.0.1",
                value_update_ms=50,
            )
        )
        await self.sim.start()

    async def asyncTearDown(self):
        await self.sim.stop()

    async def connect(self, port):
        return await asyncio.open_connection("127.0.0.1", port)

    async def test_plan_and_running(self):
        self.assertTrue(self.sim.running)
        self.assertEqual([d.tag_count for d in self.sim.plan], [20, 20])
        self.assertEqual([d.port for d in self.sim.plan], [BASE_PORT, BASE_PORT + 1])

    async def test_reads_writes_and_exceptions(self):
        reader, writer = await self.connect(BASE_PORT)
        try:
            # FC3 read holding registers
            resp = await request(reader, writer, pdu(3, 0, 4))
            self.assertEqual(resp[0], 3)
            self.assertEqual(resp[1], 8)
            self.assertEqual(len(resp), 10)

            # FC4 read input registers, FC2 read discrete inputs
            resp = await request(reader, writer, pdu(4, 0, 1))
            self.assertEqual(resp[0], 4)
            resp = await request(reader, writer, pdu(2, 0, 3))
            self.assertEqual(resp[0], 2)

            # FC1 read coils
            resp = await request(reader, writer, pdu(1, 0, 1))
            self.assertEqual(resp[0], 1)
            self.assertEqual(resp[1], 1)

            # FC5 write single coil + read back
            resp = await request(reader, writer, pdu(5, 0, 0xFF00))
            self.assertEqual(resp[0], 5)
            resp = await request(reader, writer, pdu(1, 0, 1))
            self.assertEqual(resp[2] & 1, 1)

            # FC6 write single register + read back within write-hold
            resp = await request(reader, writer, pdu(6, 0, 4242))
            self.assertEqual(resp[0], 6)
            resp = await request(reader, writer, pdu(3, 0, 1))
            self.assertEqual(struct.unpack(">H", resp[2:4])[0], 4242)

            # FC16 write multiple registers + read back
            body = struct.pack(">HHBHH", 1, 2, 4, 1111, 2222)
            resp = await request(reader, writer, bytes([16]) + body)
            self.assertEqual(resp[0], 16)
            resp = await request(reader, writer, pdu(3, 1, 2))
            self.assertEqual(struct.unpack(">HH", resp[2:6]), (1111, 2222))

            # FC15 write multiple coils
            body = struct.pack(">HHB", 0, 2, 1) + bytes([0b10])
            resp = await request(reader, writer, bytes([15]) + body)
            self.assertEqual(resp[0], 15)

            # out-of-range read -> exception 02
            resp = await request(reader, writer, pdu(3, 9999, 1))
            self.assertEqual(resp[0], 3 | 0x80)
            self.assertEqual(resp[1], 2)

            # bad count -> exception 03
            resp = await request(reader, writer, pdu(3, 0, 0))
            self.assertEqual(resp[0], 3 | 0x80)
            self.assertEqual(resp[1], 3)

            # unknown function -> exception 01
            resp = await request(reader, writer, bytes([99, 0, 0, 0, 1]))
            self.assertEqual(resp[0], 99 | 0x80)
            self.assertEqual(resp[1], 1)
        finally:
            writer.close()

        # second device answers on its own port
        reader2, writer2 = await self.connect(BASE_PORT + 1)
        try:
            resp = await request(reader2, writer2, pdu(3, 0, 1))
            self.assertEqual(resp[0], 3)
        finally:
            writer2.close()

        # stats saw the traffic, including writes and errors
        snap = self.sim.stats.snapshot_all(self.sim.plan)
        dev = snap["devices"][0]
        self.assertGreater(dev["requests"], 0)
        self.assertGreater(dev["writes"], 0)
        self.assertGreaterEqual(dev["errors"], 3)
        self.assertIn("3", dev["by_function_code"])
        self.assertEqual(snap["totals"]["requests"], sum(d["requests"] for d in snap["devices"]))

    async def test_stop(self):
        await self.sim.stop()
        self.assertFalse(self.sim.running)
        with self.assertRaises(ConnectionError):
            await asyncio.open_connection("127.0.0.1", BASE_PORT)


if __name__ == "__main__":
    unittest.main()
