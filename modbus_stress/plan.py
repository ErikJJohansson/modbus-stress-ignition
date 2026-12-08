"""Deterministic tag plan — the single source of truth.

The server, the register banks, the stats and every Ignition export are
all derived from build_plan(cfg), so they can never drift apart.
See docs/CONTRACT.md for the binding rules.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import Config

# Fast polling tag groups generated for the gateway (name, rate in ms).
# Ignition tags reference one of these via their "tagGroup" property;
# the groups themselves are installed as filesystem resources (see
# export.tag_groups_zip) because neither the 8.3 REST API nor scripting
# can create tag groups.
TAG_GROUPS = (
    ("Stress_100ms", 100),
    ("Stress_250ms", 250),
    ("Stress_500ms", 500),
)

# kind, area, Ignition address prefix, Ignition dataType, registers, read_only, name label
_CYCLE = (
    ("int16", "holding", "HR", "Int2", 1, False, "Int16"),
    ("int32", "holding", "HRI", "Int4", 2, False, "Int32"),
    ("float32", "holding", "HRF", "Float4", 2, False, "Float"),
    ("coil", "coil", "C", "Boolean", 1, False, "Coil"),
    ("input16", "input", "IR", "Int2", 1, True, "Input"),
    ("discrete", "discrete", "DI", "Boolean", 1, True, "Discrete"),
)


@dataclass(frozen=True)
class TagDef:
    name: str
    device_name: str
    device_index: int
    port: int
    kind: str
    area: str
    address: int
    registers: int
    ignition_address: str
    data_type: str
    read_only: bool
    opc_item_path: str
    tag_group: str = "Stress_250ms"


@dataclass(frozen=True)
class DevicePlan:
    name: str
    index: int
    port: int
    tag_count: int
    tags: tuple[TagDef, ...]
    holding_size: int
    input_size: int
    coil_size: int
    discrete_size: int


def build_plan(cfg: Config) -> list[DevicePlan]:
    n = cfg.device_count
    base, remainder = divmod(cfg.total_tags, n)
    devices: list[DevicePlan] = []

    for index in range(n):
        tag_count = base + (1 if index < remainder else 0)
        name = f"{cfg.device_name_prefix}{index + 1:02d}"
        port = cfg.base_port + index
        next_addr = {"holding": 0, "input": 0, "coil": 0, "discrete": 0}
        tags: list[TagDef] = []

        for seq in range(tag_count):
            kind, area, prefix, data_type, regs, read_only, label = _CYCLE[
                seq % len(_CYCLE)
            ]
            address = next_addr[area]
            next_addr[area] += regs
            ignition_address = f"{prefix}{address + 1}"
            tags.append(
                TagDef(
                    name=f"{name}_{label}_{seq + 1:04d}",
                    device_name=name,
                    device_index=index,
                    port=port,
                    kind=kind,
                    area=area,
                    address=address,
                    registers=regs,
                    ignition_address=ignition_address,
                    data_type=data_type,
                    read_only=read_only,
                    opc_item_path=f"[{name}]{ignition_address}",
                    tag_group=cfg.tag_group,
                )
            )

        devices.append(
            DevicePlan(
                name=name,
                index=index,
                port=port,
                tag_count=tag_count,
                tags=tuple(tags),
                holding_size=next_addr["holding"],
                input_size=next_addr["input"],
                coil_size=next_addr["coil"],
                discrete_size=next_addr["discrete"],
            )
        )
    return devices
