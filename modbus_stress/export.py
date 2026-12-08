"""Ignition export generators.

Every export derives ONLY from ``build_plan(cfg)`` -- never from live
server state -- so downloads work whether or not the simulator is
running, and the server, the tags, and the device list can never drift
apart (docs/CONTRACT.md).
"""

import csv
import io
import json
import pprint
import zipfile

from .config import Config
from .plan import build_plan

__all__ = [
    "tags_json",
    "tags_csv",
    "devices_json",
    "ignition_setup_py",
    "bundle_zip",
]


def _tag_dict(cfg, tag):
    """One Ignition AtomicTag dict for a planned tag."""
    d = {
        "name": tag.name,
        "tagType": "AtomicTag",
        "valueSource": "opc",
        "dataType": tag.data_type,
        "opcServer": cfg.opc_server,
        "opcItemPath": tag.opc_item_path,
    }
    if tag.read_only:
        d["readOnly"] = True
    return d


def _folder_dicts(cfg, plans):
    return [
        {
            "name": device.name,
            "tagType": "Folder",
            "tags": [_tag_dict(cfg, tag) for tag in device.tags],
        }
        for device in plans
    ]


def tags_json(cfg: Config) -> dict:
    """Ignition tag import shape: one folder per device."""
    return {"tags": _folder_dicts(cfg, build_plan(cfg))}


def tags_csv(cfg: Config) -> str:
    """Flat manifest: one row per tag, plus a header row."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(
        [
            "device",
            "tag_name",
            "kind",
            "data_type",
            "area",
            "address",
            "ignition_address",
            "opc_item_path",
            "read_only",
        ]
    )
    for device in build_plan(cfg):
        for tag in device.tags:
            writer.writerow(
                [
                    tag.device_name,
                    tag.name,
                    tag.kind,
                    tag.data_type,
                    tag.area,
                    tag.address,
                    tag.ignition_address,
                    tag.opc_item_path,
                    str(tag.read_only).lower(),
                ]
            )
    return out.getvalue()


def devices_json(cfg: Config) -> list[dict]:
    """Device list for the running config (unit id is always 1).

    No hostname: this export is host-agnostic by contract signature;
    the host belongs in ignition_setup_py / the bundle README, where
    ``sim_host`` is known.
    """
    return [
        {
            "name": device.name,
            "device_type": "ModbusTcp",
            "port": device.port,
            "unit_id": 1,
            "tag_count": device.tag_count,
        }
        for device in build_plan(cfg)
    ]


def ignition_setup_py(cfg: Config, sim_host: str) -> str:
    """Jython 2.7 script that creates the devices AND the tags.

    Ignition has no native device import/export; scripting is the
    supported route. Paste into the Designer Script Console (or run as
    a gateway script). Devices that already exist are skipped, not
    fatal; tags are overwritten (collision policy "o").

    The generated script stays in the Jython-compatible subset: no
    f-strings, no type hints -- it must compile under plain python3.
    """
    plans = build_plan(cfg)
    folders = _folder_dicts(cfg, plans)
    base_path = "[%s]StressSim" % cfg.tag_provider

    lines = []
    lines.append("# modbus-stress-ignition -- Ignition setup script")
    lines.append("#")
    lines.append("# Creates every simulated Modbus TCP device connection and")
    lines.append("# every tag for the current simulator configuration.")
    lines.append("#")
    lines.append("# How to run:")
    lines.append("#   1. Start the modbus-stress simulator (devices listening).")
    lines.append("#   2. In the Ignition Designer, open Tools > Script Console.")
    lines.append("#   3. Paste this whole file in and run it.")
    lines.append("# Devices that already exist are skipped (not fatal). Tags are")
    lines.append("# written under %s with collision policy 'o' (overwrite)," % base_path)
    lines.append("# so re-running is safe.")
    lines.append("")
    lines.append("import system")
    lines.append("")
    lines.append("SIM_HOST = %r" % sim_host)
    lines.append("BASE_PATH = %r" % base_path)
    lines.append("")
    lines.append("# --- Device connections -------------------------------------------")
    for device in plans:
        lines.append("try:")
        lines.append(
            "    system.device.addDevice(deviceType=%r, deviceName=%r, "
            "deviceProps={'hostname': SIM_HOST, 'port': %r, "
            "'zeroBasedAddressing': 'false'})"
            % ("ModbusTcp", device.name, str(device.port))
        )
        lines.append("    print('Created device %s')" % device.name)
        lines.append("except Exception as e:")
        lines.append(
            "    print('Skipping device %s (already exists or failed): ' + str(e))"
            % device.name
        )
        lines.append("")
    lines.append("# --- Tags ----------------------------------------------------------")
    lines.append("tags = " + pprint.pformat(folders, width=100))
    lines.append("result = system.tag.configure(BASE_PATH, tags, 'o')")
    lines.append("print('Tag configure result: ' + str(result))")
    total_tags = sum(device.tag_count for device in plans)
    lines.append(
        "print('Done: %d device(s), %d tag(s) under ' + BASE_PATH)"
        % (len(plans), total_tags)
    )
    lines.append("")
    return "\n".join(lines)


def _readme_txt(cfg: Config, sim_host: str, plans) -> str:
    lines = []
    lines.append("modbus-stress-ignition -- Ignition import bundle")
    lines.append("=" * 48)
    lines.append("")
    lines.append("Contents")
    lines.append("--------")
    lines.append("ignition_setup.py  Creates devices + tags in one paste (recommended).")
    lines.append("tags.json          Tag import for the Designer Tag Browser.")
    lines.append("tags.csv           Flat tag manifest (spreadsheet-friendly).")
    lines.append("devices.json       Device list for this configuration.")
    lines.append("README.txt         This file.")
    lines.append("")
    lines.append("Recommended: run ignition_setup.py")
    lines.append("----------------------------------")
    lines.append("1. Start the simulator so the devices below are listening.")
    lines.append("2. In the Ignition Designer, open Tools > Script Console.")
    lines.append("3. Paste ignition_setup.py and run it. It creates every device")
    lines.append("   connection and every tag under [%s]StressSim." % cfg.tag_provider)
    lines.append("")
    lines.append("Manual fallback")
    lines.append("---------------")
    lines.append("1. In the Gateway web page: Config > OPC UA > Device Connections")
    lines.append("   > Create new Device > Modbus TCP, once per device:")
    for device in plans:
        lines.append(
            "     - Name: %s   Hostname: %s   Port: %d"
            % (device.name, sim_host, device.port)
        )
    lines.append("   Leave Zero-based Addressing OFF (the generated addresses are")
    lines.append("   one-based) and keep the other defaults.")
    lines.append("2. Start (or restart) the simulator so those ports are listening.")
    lines.append("3. In the Designer Tag Browser, right-click the [%s] provider"
                 % cfg.tag_provider)
    lines.append("   (or a folder under it) > Import Tags > Direct, and pick")
    lines.append("   tags.json. The tags land in one folder per device; move the")
    lines.append("   folders under a 'StressSim' folder if you want the same")
    lines.append("   layout the script produces.")
    lines.append("")
    lines.append("Configuration: %d device(s), %d tag(s) total, host %s."
                 % (len(plans), cfg.total_tags, sim_host))
    lines.append("")
    return "\n".join(lines)


def bundle_zip(cfg: Config, sim_host: str) -> bytes:
    """All exports for the current config in one in-memory zip."""
    plans = build_plan(cfg)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("tags.json", json.dumps(tags_json(cfg), indent=2))
        zf.writestr("tags.csv", tags_csv(cfg))
        zf.writestr("devices.json", json.dumps(devices_json(cfg), indent=2))
        zf.writestr("ignition_setup.py", ignition_setup_py(cfg, sim_host))
        zf.writestr("README.txt", _readme_txt(cfg, sim_host, plans))
    return buf.getvalue()
