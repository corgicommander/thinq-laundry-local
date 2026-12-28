"""What the machines say. No Home Assistant imports.

The Wi-Fi module sends JSON messages; the machine's status is in `device_packet`, as a frame in hex:
AA, length, body, checksum, BB. How the status is laid out was found by the rethink project (see NOTICE.md).
"""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

WASHER, DRYER = "washer", "dryer"

# The names Home Assistant's lg_thinq integration uses, so that automations keep working after a move.
POWER_OFF, INITIAL, RUNNING, PAUSE, END, ERROR = "power_off", "initial", "running", "pause", "end", "error"
COOLING, WRINKLE_CARE, RESERVED, DIAGNOSIS = "cooling", "wrinkle_care", "reserved", "diagnosis"

UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@dataclass(frozen=True)
class Model:
    """One model of machine and the layout of its status record."""

    id: str
    name: str
    kind: str
    frame: int  # the first byte of its frames
    size: int  # of a status record, which is preceded by 00 and this size
    states: Mapping[int, str]
    courses: Mapping[int, str]
    error_at: int | None = None
    errors: Mapping[int, tuple[str, str]] | None = None  # code on the display, lg_thinq's name
    door_at: int | None = None


@dataclass(frozen=True)
class Status:
    """What a status record says."""

    code: int
    state: str | None  # None: a code nobody has described
    remaining: int  # minutes
    total: int  # minutes
    course: str | None
    error: tuple[str, str] | None = None
    door_open: bool | None = None


TEMPERATURE = "temperature_sensor_error"
MODELS = {
    model.id: model
    for model in (
        Model(
            "F3L2CYU__", "WM3900H", WASHER, 0x20, 24,
            states={
                0: POWER_OFF, 5: INITIAL, 6: PAUSE, 7: ERROR, 10: RESERVED, 20: "detecting", 21: RUNNING,
                22: "detergent_amount", 23: RUNNING, 24: "prewash", 30: "rinsing", 31: "rinse_hold", 40: "spinning",
                50: "drying", 60: END, 61: "refreshing", 79: DIAGNOSIS, 83: "frozen_prevent_initial",
                84: "frozen_prevent_running", 85: "frozen_prevent_pause",
            },
            courses={
                1: "tub_clean", 2: "bright_whites", 3: "allergiene", 4: "sanitary", 5: "bedding", 6: "heavy_duty",
                7: "normal", 8: "sportswear", 9: "perm_press", 10: "delicates", 11: "towels", 12: "speed_wash",
                13: "rinse_spin", 14: "small_load",
            },
            door_at=16,
        ),
        Model(
            "RV13B6BSD_D_US_WIFI", "DLEX3900", DRYER, 0x30, 27,
            states={
                0: POWER_OFF, 1: INITIAL, 2: RUNNING, 3: PAUSE, 4: END, 5: ERROR, 8: DIAGNOSIS, 50: RUNNING,
                51: COOLING, 56: WRINKLE_CARE, 100: RESERVED,
            },
            courses={
                1: "heavy_duty", 2: "towels", 3: "normal", 4: "perm_press", 5: "delicates", 7: "bedding",
                8: "antibacterial", 9: "small_load", 11: "sportswear", 16: "speed_dry", 17: "air_dry", 18: "time_dry",
                21: "steam_fresh", 22: "steam_sanitary", 26: "super_dry",
            },
            error_at=6,
            errors={
                1: ("tE1", TEMPERATURE), 2: ("tE2", TEMPERATURE), 5: ("tE5", TEMPERATURE), 6: ("tE6", TEMPERATURE),
                13: ("PS", "power_code_connection_error"), 19: ("nP", "high_power_supply_error"),
            },
        ),
    )
}


def body(data: str) -> bytes | None:
    """The body of a frame in hex, or None if it isn't a whole frame."""
    try:
        raw = bytes.fromhex(data)
    except ValueError:
        return None
    if len(raw) < 6 or raw[0] != 0xAA or raw[-1] != 0xBB or raw[1] != len(raw) or raw[-2] != _checksum(raw[:-2]):
        return None
    return raw[2:-2]


def read(model: Model, data: str) -> Status | None:
    """The status in a frame; None for the many frames that hold something else."""
    found = body(data)
    if found is None or found[0] != model.frame or found[1] not in (0xEB, 0xEC):
        return None
    # EB has the status now; EC has the one before, then the one now.
    block = model.size + 2
    if len(found) != 2 + block * (found[1] - 0xEA):
        return None
    now = found[-block:]
    if now[:2] != bytes([0, model.size]):
        return None
    rec = now[2:]
    error = None
    if model.error_at is not None and (code := rec[model.error_at]):
        error = (model.errors or {}).get(code, (f"0x{code:02X}", ERROR))
    return Status(
        code=rec[0],
        state=model.states.get(rec[0]),
        remaining=rec[1] * 60 + rec[2],
        total=rec[3] * 60 + rec[4],
        course=model.courses.get(rec[5]),
        error=error,
        door_open=None if model.door_at is None else rec[model.door_at] != 2,
    )


def parse(payload: bytes) -> dict[str, Any] | None:
    """A message from the machine. It ends with a zero byte, as strings do in C."""
    try:
        message = json.loads(payload.rstrip(b"\0"))
    except ValueError:  # includes text that isn't UTF-8
        return None
    return message if isinstance(message, dict) else None


def command_topic(did: str) -> str:
    """Where a machine listens."""
    return f"lime/devices/{did}"


def complete_provisioning(did: str, step: str, topic: str) -> bytes:
    """The answer to a registration that came under `topic`.

    The machine stores the topics in it. One that LG has given its topics keeps them, so that it can go back.
    """
    topics = {"message": f"clip/message/devices/{did}", "provisioning": f"clip/provisioning/devices/{did}"}
    if topic.startswith("$aws/"):
        topics = {"message": f"$aws/rules/clip_http_action_rule/clip/devices/{did}/message", "provisioning": topic}
    return _message(
        did, "completeProvisioning", 0,
        {
            "result": 0, "host": "message", "appInfo": {"host": "message", "publication": topics},
            "provisioningType": step, "deployInterval": 600,
        },
    )


def new_provisioning(did: str) -> bytes:
    """Sent a few seconds after a first registration, or the machine gives up after some minutes."""
    return _message(did, "newProvisioning", 0, None, mid=0)


def time_sync(did: str, now: datetime) -> bytes:
    """The answer to "what time is it": UTC, with the month counted from 0 and the weekday from Sunday."""
    raw = bytes([now.year % 100, now.month - 1, now.day, now.hour, now.minute, now.second, now.isoweekday() % 7])
    return _message(did, "resp_timesync", 1, base64.b64encode(raw).decode())


def ask_status(did: str) -> bytes:
    """Ask for a status. It changes nothing on the machine."""
    content = bytes.fromhex("F0ED1121010000001800")
    start = bytes([0xAA, len(content) + 4]) + content
    return _message(did, "packet", 1, (start + bytes([_checksum(start), 0xBB])).hex().upper())


def _checksum(data: bytes) -> int:
    return (sum(data) & 0xFF) ^ 0x55


def _message(did: str, cmd: str, kind: int, data: Any, mid: int | None = None) -> bytes:
    number = int(time.time() * 1000) if mid is None else mid
    return json.dumps({"did": did, "mid": number, "cmd": cmd, "type": kind, "data": data}, separators=(",", ":")).encode()
