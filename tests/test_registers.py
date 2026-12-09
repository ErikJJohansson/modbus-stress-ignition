import math
import struct
import time
import unittest

from modbus_stress.config import Config
from modbus_stress.plan import build_plan
from modbus_stress.registers import RegisterBank


def make_bank(tags=12):
    (device,) = build_plan(Config(device_count=1, total_tags=tags))
    return RegisterBank(device, rng_seed=42), device


class TestRegisterBank(unittest.TestCase):
    def test_read_write_roundtrip(self):
        bank, _ = make_bank()
        bank.write("holding", 0, [4242])
        self.assertEqual(bank.read("holding", 0, 1), [4242])
        bank.write("coil", 0, [True])
        self.assertEqual(bank.read("coil", 0, 1), [True])

    def test_out_of_range_raises(self):
        bank, device = make_bank()
        with self.assertRaises(ValueError):
            bank.read("holding", device.holding_size, 1)
        with self.assertRaises(ValueError):
            bank.read("coil", 0, device.coil_size + 1)
        with self.assertRaises(ValueError):
            bank.write("holding", device.holding_size, [1])

    def test_write_to_readonly_area_raises(self):
        bank, _ = make_bank()
        with self.assertRaises(ValueError):
            bank.write("input", 0, [1])

    def test_write_hold_blocks_animation_then_resumes(self):
        bank, device = make_bank()
        float_tag = next(t for t in device.tags if t.kind == "float32")
        words = list(struct.unpack(">HH", struct.pack(">f", 3.5)))
        bank.write("holding", float_tag.address, words)
        now = time.monotonic()
        bank.tick(now + 1.0)  # inside the 5 s write-hold
        self.assertEqual(
            bank.read("holding", float_tag.address, 2), words
        )
        # after the hold expires the animator takes over again; the value
        # must become a plausible animated float, not stay pinned at 3.5
        seen = set()
        for i in range(30):
            bank.tick(now + 6.0 + i * 0.5)
            regs = bank.read("holding", float_tag.address, 2)
            value = struct.unpack(">f", struct.pack(">HH", *regs))[0]
            self.assertTrue(math.isfinite(value))
            seen.add(round(value, 3))
        self.assertGreater(len(seen), 1)

    def test_animated_values_are_plausible(self):
        bank, device = make_bank()
        bank.tick(100.0)
        int32_tag = next(t for t in device.tags if t.kind == "int32")
        regs = bank.read("holding", int32_tag.address, 2)
        value = struct.unpack(">i", struct.pack(">HH", *regs))[0]
        self.assertLessEqual(abs(value), 1_000_000)


if __name__ == "__main__":
    unittest.main()
