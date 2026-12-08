"""Tests for modbus_stress.export (stdlib unittest only)."""

import io
import json
import unittest
import zipfile

from modbus_stress.config import Config
from modbus_stress.export import (
    bundle_zip,
    devices_json,
    ignition_setup_py,
    tags_csv,
    tags_json,
)
from modbus_stress.plan import build_plan

SIM_HOST = "192.168.1.99"


def small_cfg():
    # 3 devices / 10 tags -> split 4 / 3 / 3
    return Config(device_count=3, total_tags=10, base_port=502)


class TagsJsonTest(unittest.TestCase):
    def test_split_reflected_in_folder_sizes(self):
        data = tags_json(small_cfg())
        folders = data["tags"]
        self.assertEqual(len(folders), 3)
        self.assertEqual([len(f["tags"]) for f in folders], [4, 3, 3])
        for folder in folders:
            self.assertEqual(folder["tagType"], "Folder")

    def test_folder_names_and_every_opc_path_matches_plan(self):
        cfg = small_cfg()
        plans = build_plan(cfg)
        data = tags_json(cfg)
        self.assertEqual([f["name"] for f in data["tags"]], [p.name for p in plans])
        for folder, plan in zip(data["tags"], plans):
            self.assertEqual(len(folder["tags"]), plan.tag_count)
            for tag_dict, tag_def in zip(folder["tags"], plan.tags):
                self.assertEqual(tag_dict["name"], tag_def.name)
                self.assertEqual(tag_dict["tagType"], "AtomicTag")
                self.assertEqual(tag_dict["valueSource"], "opc")
                self.assertEqual(tag_dict["dataType"], tag_def.data_type)
                self.assertEqual(tag_dict["opcServer"], cfg.opc_server)
                self.assertEqual(tag_dict["opcItemPath"], tag_def.opc_item_path)
                if tag_def.read_only:
                    self.assertEqual(tag_dict.get("readOnly"), True)
                else:
                    self.assertNotIn("readOnly", tag_dict)

    def test_read_only_only_on_input_and_discrete(self):
        # 6 tags on one device covers the full type cycle once.
        data = tags_json(Config(device_count=1, total_tags=6))
        tags = data["tags"][0]["tags"]
        read_only_kinds = [t["name"] for t in tags if t.get("readOnly")]
        self.assertEqual(len(read_only_kinds), 2)
        self.assertTrue(any("Input" in n for n in read_only_kinds))
        self.assertTrue(any("Discrete" in n for n in read_only_kinds))

    def test_json_serializable(self):
        json.dumps(tags_json(small_cfg()))


class DevicesJsonTest(unittest.TestCase):
    def test_ports_are_base_base1_base2(self):
        cfg = small_cfg()
        devices = devices_json(cfg)
        self.assertEqual([d["port"] for d in devices], [502, 503, 504])
        self.assertEqual(
            [d["port"] for d in devices],
            [cfg.base_port + i for i in range(cfg.device_count)],
        )

    def test_names_counts_and_unit_id(self):
        devices = devices_json(small_cfg())
        self.assertEqual([d["name"] for d in devices], ["Stress01", "Stress02", "Stress03"])
        self.assertEqual([d["tag_count"] for d in devices], [4, 3, 3])
        for d in devices:
            self.assertEqual(d["unit_id"], 1)
            self.assertEqual(d["device_type"], "ModbusTcp")
        json.dumps(devices)


class IgnitionSetupPyTest(unittest.TestCase):
    def test_compiles_and_mentions_every_device(self):
        script = ignition_setup_py(small_cfg(), SIM_HOST)
        compile(script, "ignition_setup.py", "exec")  # raises on bad syntax
        for name in ("Stress01", "Stress02", "Stress03"):
            self.assertIn(name, script)
        self.assertIn("ModbusTcp", script)
        self.assertIn("system.device.addDevice", script)
        self.assertIn("system.tag.configure", script)
        self.assertIn(SIM_HOST, script)
        self.assertIn("[default]StressSim", script)
        self.assertIn("zeroBasedAddressing", script)
        for port in ("502", "503", "504"):
            self.assertIn(port, script)

    def test_no_python3_only_syntax(self):
        script = ignition_setup_py(small_cfg(), SIM_HOST)
        self.assertNotIn("f'", script)
        self.assertNotIn('f"', script)

    def test_tag_structure_matches_tags_json(self):
        cfg = small_cfg()
        script = ignition_setup_py(cfg, SIM_HOST)
        # The embedded literal is the same folder structure tags_json emits.
        for plan in build_plan(cfg):
            for tag in plan.tags:
                self.assertIn(tag.opc_item_path, script)
                self.assertIn(tag.name, script)


class TagsCsvTest(unittest.TestCase):
    def test_row_count_is_total_tags_plus_header(self):
        cfg = small_cfg()
        rows = [line for line in tags_csv(cfg).splitlines() if line.strip()]
        self.assertEqual(len(rows), cfg.total_tags + 1)
        self.assertTrue(rows[0].startswith("device,tag_name,"))

    def test_rows_match_plan(self):
        cfg = small_cfg()
        lines = tags_csv(cfg).splitlines()
        expected_paths = [t.opc_item_path for p in build_plan(cfg) for t in p.tags]
        for line, path in zip(lines[1:], expected_paths):
            self.assertIn(path, line)


class BundleZipTest(unittest.TestCase):
    def test_bundle_contains_all_five_members(self):
        blob = bundle_zip(small_cfg(), SIM_HOST)
        self.assertIsInstance(blob, bytes)
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            names = set(zf.namelist())
            self.assertEqual(
                names,
                {"tags.json", "tags.csv", "devices.json", "ignition_setup.py", "README.txt"},
            )
            tags = json.loads(zf.read("tags.json").decode("utf-8"))
            self.assertEqual([len(f["tags"]) for f in tags["tags"]], [4, 3, 3])
            devices = json.loads(zf.read("devices.json").decode("utf-8"))
            self.assertEqual([d["port"] for d in devices], [502, 503, 504])
            script = zf.read("ignition_setup.py").decode("utf-8")
            compile(script, "ignition_setup.py", "exec")
            readme = zf.read("README.txt").decode("utf-8")
            for name in ("Stress01", "Stress02", "Stress03"):
                self.assertIn(name, readme)
            self.assertIn(SIM_HOST, readme)
            self.assertIn("Modbus TCP", readme)
            csv_text = zf.read("tags.csv").decode("utf-8")
            self.assertEqual(len([l for l in csv_text.splitlines() if l.strip()]), 11)


if __name__ == "__main__":
    unittest.main()
