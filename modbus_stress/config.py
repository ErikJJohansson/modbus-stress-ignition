"""Simulator configuration (see docs/CONTRACT.md)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields


@dataclass
class Config:
    device_count: int = 2
    total_tags: int = 100
    base_port: int = 502
    host: str = "0.0.0.0"
    web_port: int = 8080
    value_update_ms: int = 250
    device_name_prefix: str = "Stress"
    tag_provider: str = "default"
    tag_group: str = "Stress_250ms"
    opc_server: str = "Ignition OPC UA Server"

    def validate(self) -> list[str]:
        problems: list[str] = []
        if self.device_count < 1:
            problems.append("device_count must be >= 1")
        if self.total_tags < self.device_count:
            problems.append("total_tags must be >= device_count")
        if self.base_port < 1:
            problems.append("base_port must be >= 1")
        last_port = self.base_port + self.device_count - 1
        if self.device_count >= 1 and last_port > 65535:
            problems.append(
                f"device ports {self.base_port}..{last_port} exceed 65535"
            )
        if self.device_count >= 1 and self.base_port <= self.web_port <= last_port:
            problems.append(
                f"web_port {self.web_port} falls inside the device port "
                f"range {self.base_port}..{last_port}"
            )
        if not self.device_name_prefix or not self.device_name_prefix.isalnum():
            problems.append(
                "device_name_prefix must be alphanumeric "
                "(it becomes part of Ignition device names)"
            )
        if self.value_update_ms < 1:
            problems.append("value_update_ms must be >= 1")
        # Lazy import: plan.py imports Config from this module.
        from .plan import TAG_GROUPS

        valid_groups = [name for name, _rate in TAG_GROUPS] + ["Default"]
        if self.tag_group not in valid_groups:
            problems.append(
                "tag_group must be one of: %s" % ", ".join(valid_groups)
            )
        return problems

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Config":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})
