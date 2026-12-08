import unittest

from modbus_stress.config import Config
from modbus_stress.plan import build_plan


class TestConfig(unittest.TestCase):
    def test_valid_default(self):
        self.assertEqual(Config().validate(), [])

    def test_total_less_than_devices(self):
        problems = Config(device_count=5, total_tags=3).validate()
        self.assertTrue(any("total_tags" in p for p in problems))

    def test_port_overflow(self):
        problems = Config(device_count=10, base_port=65530).validate()
        self.assertTrue(any("65535" in p for p in problems))

    def test_web_port_inside_device_range(self):
        problems = Config(device_count=4, base_port=8080, web_port=8081).validate()
        self.assertTrue(any("web_port" in p for p in problems))

    def test_bad_prefix(self):
        problems = Config(device_name_prefix="Stress-1").validate()
        self.assertTrue(any("alphanumeric" in p for p in problems))

    def test_dict_roundtrip_ignores_unknown_keys(self):
        cfg = Config(device_count=3, total_tags=99)
        d = cfg.to_dict()
        d["bogus"] = 1
        self.assertEqual(Config.from_dict(d), cfg)

    def test_tag_group_default_and_valid_choices(self):
        self.assertEqual(Config().tag_group, "Stress_250ms")
        for name in ("Stress_100ms", "Stress_250ms", "Stress_500ms", "Default"):
            self.assertEqual(Config(tag_group=name).validate(), [], name)

    def test_tag_group_bogus_fails_validation(self):
        problems = Config(tag_group="Bogus").validate()
        self.assertTrue(any("tag_group" in p for p in problems))


class TestPlan(unittest.TestCase):
    def test_split_remainder_to_first_devices(self):
        plan = build_plan(Config(device_count=3, total_tags=10))
        self.assertEqual([d.tag_count for d in plan], [4, 3, 3])

    def test_split_large(self):
        plan = build_plan(Config(device_count=3, total_tags=10000))
        self.assertEqual([d.tag_count for d in plan], [3334, 3333, 3333])
        self.assertEqual(sum(d.tag_count for d in plan), 10000)

    def test_names_and_ports(self):
        plan = build_plan(Config(device_count=2, total_tags=10, base_port=15020))
        self.assertEqual([d.name for d in plan], ["Stress01", "Stress02"])
        self.assertEqual([d.port for d in plan], [15020, 15021])

    def test_type_cycle_and_addresses(self):
        (device,) = build_plan(Config(device_count=1, total_tags=7))
        kinds = [t.kind for t in device.tags]
        self.assertEqual(
            kinds,
            ["int16", "int32", "float32", "coil", "input16", "discrete", "int16"],
        )
        by_kind = {t.kind: t for t in device.tags[:6]}
        self.assertEqual(by_kind["int16"].ignition_address, "HR1")
        self.assertEqual(by_kind["int16"].address, 0)
        self.assertEqual(by_kind["int32"].ignition_address, "HRI2")
        self.assertEqual(by_kind["int32"].address, 1)
        self.assertEqual(by_kind["float32"].ignition_address, "HRF4")
        self.assertEqual(by_kind["float32"].address, 3)
        self.assertEqual(by_kind["coil"].ignition_address, "C1")
        self.assertEqual(by_kind["input16"].ignition_address, "IR1")
        self.assertEqual(by_kind["discrete"].ignition_address, "DI1")
        # second int16 continues the holding sequence after 1+2+2 registers
        self.assertEqual(device.tags[6].ignition_address, "HR6")
        self.assertEqual(device.tags[6].address, 5)

    def test_bank_sizes(self):
        (device,) = build_plan(Config(device_count=1, total_tags=6))
        self.assertEqual(device.holding_size, 5)
        self.assertEqual(device.input_size, 1)
        self.assertEqual(device.coil_size, 1)
        self.assertEqual(device.discrete_size, 1)

    def test_all_tags_carry_config_tag_group(self):
        for group in ("Stress_250ms", "Stress_100ms", "Default"):
            plan = build_plan(Config(device_count=2, total_tags=12, tag_group=group))
            for device in plan:
                for tag in device.tags:
                    self.assertEqual(tag.tag_group, group)

    def test_tag_names_and_opc_paths(self):
        (device,) = build_plan(Config(device_count=1, total_tags=6))
        self.assertEqual(device.tags[0].name, "Stress01_Int16_0001")
        self.assertEqual(device.tags[2].name, "Stress01_Float_0003")
        self.assertEqual(device.tags[0].opc_item_path, "[Stress01]HR1")
        self.assertEqual(device.tags[3].data_type, "Boolean")
        self.assertFalse(device.tags[0].read_only)
        self.assertTrue(device.tags[4].read_only)


if __name__ == "__main__":
    unittest.main()
