"""Modbus TCP stress-test simulator for Ignition (core package)."""

from .config import Config
from .plan import DevicePlan, TagDef, build_plan

__all__ = ["Config", "DevicePlan", "TagDef", "build_plan"]
__version__ = "0.1.0"
