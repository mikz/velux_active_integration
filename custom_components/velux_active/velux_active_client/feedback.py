"""Coherent device observations carried by VELUX embedded push messages."""

import json
from dataclasses import dataclass
from typing import TypeGuard


@dataclass(frozen=True)
class Feedback:
    home_id: str
    device_id: str
    last_seen: int
    value: bool | tuple[int, int]
    emitted_at: int

    @property
    def order(self) -> tuple[int, int]:
        """Device time establishes freshness; envelope time breaks same-second ties."""
        return self.last_seen, self.emitted_at


def _position(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= 100


def decode_feedback(message: str) -> list[Feedback]:
    """Keep rain or a complete position pair with the device's own observation time."""
    try:
        packet = json.loads(message)
        if not isinstance(packet, dict) or packet.get("push_type") != "embedded_json":
            return []
        event = packet.get("extra_params")
        if isinstance(event, str):
            event = json.loads(event)
    except ValueError, RecursionError:
        return []
    if not isinstance(event, dict):
        return []
    home = event.get("home")
    if not isinstance(home, dict) or not isinstance(home.get("id"), str):
        return []
    modules = home.get("modules")
    if not isinstance(modules, list):
        return []
    observations = []
    for module in modules:
        if not isinstance(module, dict) or module.get("reachable", True) is not True:
            continue
        device_id, seen = module.get("id"), module.get("last_seen")
        if not isinstance(device_id, str) or type(seen) is not int or seen <= 0:
            continue
        emitted = event.get("timestamp")
        emitted_at = emitted if type(emitted) is int else seen
        if module.get("type") == "NXG" and isinstance(rain := module.get("is_raining"), bool):
            observations.append(Feedback(home["id"], device_id, seen, rain, emitted_at))
        elif module.get("type") == "NXO":
            current, target = module.get("current_position"), module.get("target_position")
            if _position(current) and _position(target):
                observations.append(
                    Feedback(home["id"], device_id, seen, (current, target), emitted_at)
                )
    return observations
