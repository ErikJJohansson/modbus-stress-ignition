"""Fault injection: make simulated devices misbehave on purpose.

A fault attaches to one device (by name) or to every device at once
(the ``all`` scope). Faults are *runtime* state: they live in a
:class:`FaultRegistry` on the simulator, are settable while the server
runs, and are never persisted in the saved config. A device has at
most one fault of its own; the ``all`` fault applies to every device
that doesn't carry one of its own. An active ``blackout`` — from
either slot — overrides any other fault on the device.

Fault types (see docs/API.md for the full schema):

- ``latency``    — delay every response by ``delay_ms`` (± ``jitter_ms``).
- ``exception``  — answer with a Modbus exception (``exception_code``).
- ``no_response``— accept the request, never answer.
- ``drop``       — close the connection without answering.
- ``malformed``  — corrupt the response on the wire (``variant``).
- ``blackout``   — refuse everything for ``duration_s``, then recover.

``exception`` / ``no_response`` / ``drop`` / ``malformed`` apply to
``percent`` of requests (per-request random draw); the rest are
served normally.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

FAULT_TYPES = ("latency", "exception", "no_response", "drop", "malformed", "blackout")
MALFORMED_VARIANTS = ("bad_txid", "truncated", "garbage", "bad_length")

# Parameters accepted per fault type (``type`` itself is always allowed).
_PARAMS = {
    "latency": {"delay_ms", "jitter_ms"},
    "exception": {"exception_code", "percent"},
    "no_response": {"percent"},
    "drop": {"percent"},
    "malformed": {"variant", "percent"},
    "blackout": {"duration_s"},
}


def _number(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"fault parameter {name!r} must be a number, got {value!r}")
    return float(value)


def _percent(value) -> float:
    pct = _number(value, "percent")
    if not 0.0 <= pct <= 100.0:
        raise ValueError(f"fault parameter 'percent' must be within 0-100, got {value!r}")
    return pct


def _non_negative(value, name: str) -> float:
    num = _number(value, name)
    if num < 0:
        raise ValueError(f"fault parameter {name!r} must be >= 0, got {value!r}")
    return num


def validate_fault(raw) -> dict:
    """Validate a fault object from the API; return the normalised dict.

    Raises ValueError with a human-readable message on any problem
    (the web layer turns that into a 400). Normalised faults carry
    exactly the parameters of their type, with defaults filled in.
    """
    if not isinstance(raw, dict):
        raise ValueError(f"fault must be a JSON object, got {type(raw).__name__}")
    ftype = raw.get("type")
    if ftype not in FAULT_TYPES:
        raise ValueError(
            f"unknown fault type: {ftype!r} "
            f"(expected one of: {', '.join(FAULT_TYPES)})"
        )
    unknown = sorted(set(raw) - _PARAMS[ftype] - {"type"})
    if unknown:
        raise ValueError(
            f"unknown fault parameter(s) for type {ftype!r}: {', '.join(unknown)}"
        )
    if ftype == "latency":
        if "delay_ms" not in raw:
            raise ValueError("latency fault requires 'delay_ms'")
        return {
            "type": "latency",
            "delay_ms": _non_negative(raw["delay_ms"], "delay_ms"),
            "jitter_ms": _non_negative(raw.get("jitter_ms", 0), "jitter_ms"),
        }
    if ftype == "exception":
        code = raw.get("exception_code", 4)
        if isinstance(code, bool) or not isinstance(code, (int, float)) or int(code) != code:
            raise ValueError(f"fault parameter 'exception_code' must be an integer, got {code!r}")
        code = int(code)
        if not 1 <= code <= 255:
            raise ValueError(f"fault parameter 'exception_code' must be within 1-255, got {code}")
        return {
            "type": "exception",
            "exception_code": code,
            "percent": _percent(raw.get("percent", 100)),
        }
    if ftype in ("no_response", "drop"):
        return {"type": ftype, "percent": _percent(raw.get("percent", 100))}
    if ftype == "malformed":
        variant = raw.get("variant", "bad_txid")
        if variant not in MALFORMED_VARIANTS:
            raise ValueError(
                f"unknown malformed variant: {variant!r} "
                f"(expected one of: {', '.join(MALFORMED_VARIANTS)})"
            )
        return {
            "type": "malformed",
            "variant": variant,
            "percent": _percent(raw.get("percent", 100)),
        }
    # blackout
    if "duration_s" not in raw:
        raise ValueError("blackout fault requires 'duration_s'")
    duration = _number(raw["duration_s"], "duration_s")
    if duration <= 0:
        raise ValueError(f"fault parameter 'duration_s' must be > 0, got {raw['duration_s']!r}")
    return {"type": "blackout", "duration_s": duration}


def describe_fault(fault: dict | None) -> str:
    """One-line human description of a fault, for reports/dashboards."""
    if not fault:
        return "none"
    ftype = fault.get("type")
    if ftype == "latency":
        text = f"latency {_fmt_num(fault.get('delay_ms'))} ms"
        if fault.get("jitter_ms"):
            text += f" ±{_fmt_num(fault['jitter_ms'])} ms"
        return text
    if ftype == "exception":
        return (
            f"exception code {fault.get('exception_code')}, "
            f"{_fmt_num(fault.get('percent'))}% of requests"
        )
    if ftype == "no_response":
        return f"no response, {_fmt_num(fault.get('percent'))}% of requests"
    if ftype == "drop":
        return f"drop connection, {_fmt_num(fault.get('percent'))}% of requests"
    if ftype == "malformed":
        return (
            f"malformed ({fault.get('variant')}), "
            f"{_fmt_num(fault.get('percent'))}% of requests"
        )
    if ftype == "blackout":
        text = f"blackout {_fmt_num(fault.get('duration_s'))} s"
        remaining = fault.get("seconds_remaining")
        if remaining is not None:
            text += f" ({_fmt_num(remaining)} s left)"
        return text
    return str(ftype)


def _fmt_num(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


class FaultRegistry:
    """Thread-safe store of active faults (web threads write, the
    asyncio request path reads).

    ``any_active`` is a plain bool the hot request path checks first,
    so a fault-free simulator pays one attribute read per request.
    Blackouts carry private start stamps; they expire lazily — any
    read that finds one past its duration clears the slot.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._all: dict | None = None
        self._devices: dict[str, dict] = {}
        self.any_active = False

    # -- writes ---------------------------------------------------------
    def set_fault(self, scope: str, fault: dict | None) -> None:
        """Set (or clear, with None) the fault for ``scope`` — a device
        name or ``"all"``. ``fault`` must already be validated."""
        stored = None
        if fault is not None:
            stored = dict(fault)
            if stored["type"] == "blackout":
                stored["_started_mono"] = time.monotonic()
                stored["_started_wall"] = time.time()
        with self._lock:
            if scope == "all":
                self._all = stored
            elif stored is None:
                self._devices.pop(scope, None)
            else:
                self._devices[scope] = stored
            self._refresh_flag_locked()

    def clear_all(self) -> None:
        with self._lock:
            self._all = None
            self._devices = {}
            self._refresh_flag_locked()

    # -- reads ------------------------------------------------------------
    def effective(self, device_name: str) -> dict | None:
        """The fault that actually applies to a device right now:
        an active blackout (either slot) wins; otherwise the device's
        own fault, else the ``all`` fault."""
        if not self.any_active:
            return None
        with self._lock:
            own = self._live_locked(self._devices.get(device_name), device_name)
            shared = self._live_locked(self._all, "all")
            self._refresh_flag_locked()
        for candidate in (own, shared):
            if candidate is not None and candidate["type"] == "blackout":
                return self._public(candidate)
        chosen = own if own is not None else shared
        return self._public(chosen) if chosen is not None else None

    def blackout_active(self, device_name: str) -> bool:
        fault = self.effective(device_name)
        return fault is not None and fault["type"] == "blackout"

    def snapshot(self, device_names) -> dict:
        """Slot view for GET /api/faults: each device's *own* fault
        (not the effective one), plus the ``all`` slot."""
        with self._lock:
            devices = {}
            for name in device_names:
                live = self._live_locked(self._devices.get(name), name)
                devices[name] = self._public(live) if live is not None else None
            shared = self._live_locked(self._all, "all")
            self._refresh_flag_locked()
        return {
            "devices": devices,
            "all": self._public(shared) if shared is not None else None,
        }

    def effective_snapshot(self, device_names) -> dict:
        """Effective view for status/reports: what each device will
        actually do, plus the ``all`` slot."""
        return {
            "devices": {name: self.effective(name) for name in device_names},
            "all": self.snapshot(device_names)["all"],
        }

    # -- internals --------------------------------------------------------
    def _live_locked(self, stored: dict | None, scope: str) -> dict | None:
        """Return the stored fault, clearing the slot if it is an
        expired blackout. Caller holds the lock."""
        if stored is None:
            return None
        if stored["type"] == "blackout":
            elapsed = time.monotonic() - stored["_started_mono"]
            if elapsed >= stored["duration_s"]:
                if scope == "all":
                    self._all = None
                else:
                    self._devices.pop(scope, None)
                return None
        return stored

    def _refresh_flag_locked(self) -> None:
        self.any_active = self._all is not None or bool(self._devices)

    @staticmethod
    def _public(stored: dict) -> dict:
        """Strip private stamps; add blackout countdown fields."""
        public = {k: v for k, v in stored.items() if not k.startswith("_")}
        if stored["type"] == "blackout":
            remaining = stored["duration_s"] - (time.monotonic() - stored["_started_mono"])
            public["seconds_remaining"] = round(max(remaining, 0.0), 2)
            public["started_at"] = datetime.fromtimestamp(
                stored["_started_wall"], tz=timezone.utc
            ).isoformat()
        return public
