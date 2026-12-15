"""Authenticated raw motion payloads; no game input or coordinate conversion.

The relay owns synchronization and invokes ``accept`` only after a successful
touch frame. Phone timestamps are compared only with other phone timestamps;
freshness uses time elapsed on the receiving host, never a cross-device clock.
"""

from copy import deepcopy
import math
import uuid


VERSION = 1
MAX_SEQUENCE = (1 << 53) - 1
FRESH_SECONDS = 0.1
REFERENCE_FRAME = "coremotion.xArbitraryZVertical"
RATE_SOURCE = "coremotion.deviceMotion.unbiased"
ORIENTATIONS = frozenset(("unknown", "portrait", "portraitUpsideDown",
                          "landscapeLeft", "landscapeRight"))
REQUIRED_FIELDS = frozenset(("version", "sequence", "referenceFrameID", "timestamp",
                             "rotationRate", "referenceFrame", "rotationRateSource",
                             "interfaceOrientation"))
OPTIONAL_FIELDS = frozenset(("attitude", "gravity", "userAcceleration"))


def capability():
    # Host receipt is deliberately separate from unimplemented game delivery.
    return {"version": VERSION, "input": "frame", "game_delivery": False}


def _number(value):
    if type(value) not in (int, float):
        raise ValueError("invalid_motion")
    try:
        result = float(value)
    except (OverflowError, ValueError):
        raise ValueError("invalid_motion") from None
    if not math.isfinite(result):
        raise ValueError("invalid_motion")
    return result


def _vector(value, components):
    if not isinstance(value, dict) or set(value) != set(components):
        raise ValueError("invalid_motion")
    return {key: _number(value[key]) for key in components}


def parse_motion(value):
    """Validate and detach a complete v1 sample, or an explicit clear (null).

    Units are fixed by the source identifiers: rotationRate is rad/s, gravity
    and userAcceleration are g, and attitude is the original quaternion. Do not
    clip/normalize measurements or infer a game-specific axis convention here.
    """
    if value is None:
        return None
    if (not isinstance(value, dict) or not REQUIRED_FIELDS <= set(value)
            or set(value) - REQUIRED_FIELDS - OPTIONAL_FIELDS):
        raise ValueError("invalid_motion")
    if (type(value["version"]) is not int or value["version"] != VERSION
            or type(value["sequence"]) is not int
            or not 1 <= value["sequence"] <= MAX_SEQUENCE):
        raise ValueError("invalid_motion")
    reference_id = value["referenceFrameID"]
    if not isinstance(reference_id, str) or len(reference_id) != 36:
        raise ValueError("invalid_motion")
    try:
        parsed_id = str(uuid.UUID(reference_id))
    except ValueError:
        raise ValueError("invalid_motion") from None
    if reference_id.lower() != parsed_id:
        raise ValueError("invalid_motion")
    if (value["referenceFrame"] != REFERENCE_FRAME
            or value["rotationRateSource"] != RATE_SOURCE
            or not isinstance(value["interfaceOrientation"], str)
            or value["interfaceOrientation"] not in ORIENTATIONS):
        raise ValueError("invalid_motion")
    timestamp = _number(value["timestamp"])
    if timestamp < 0:
        raise ValueError("invalid_motion")
    result = {
        "version": VERSION, "sequence": value["sequence"],
        "referenceFrameID": parsed_id, "timestamp": timestamp,
        "rotationRate": _vector(value["rotationRate"], "xyz"),
        "referenceFrame": REFERENCE_FRAME, "rotationRateSource": RATE_SOURCE,
        "interfaceOrientation": value["interfaceOrientation"],
    }
    for key in OPTIONAL_FIELDS:
        if key in value:
            result[key] = _vector(value[key], "xyzw" if key == "attitude" else "xyz")
    return result


class MotionState:
    """One newest raw sample plus counters, under the containing relay lock."""
    def __init__(self, clock):
        self.clock = clock
        self.latest = None
        self.received_at = None
        self.last_sequence = 0
        self.last_reference_id = None
        self.last_timestamp = None
        self.accepted_samples = 0
        self.ignored_samples = 0
        self.explicit_clears = 0

    def clear(self, *, reset_sequence=False):
        self.latest = None
        self.received_at = None
        if reset_sequence:
            self.last_sequence = 0
            self.last_reference_id = None
            self.last_timestamp = None

    def accept(self, sample):
        if sample is None:
            # A clear is not a zero angular-velocity reading, nor a new lease.
            self.clear()
            self.explicit_clears += 1
            return
        if (sample["sequence"] <= self.last_sequence
                or (sample["referenceFrameID"] == self.last_reference_id
                    and sample["timestamp"] <= self.last_timestamp)):
            self.ignored_samples += 1
            return
        self.latest = sample
        self.received_at = self.clock()
        self.last_sequence = sample["sequence"]
        self.last_reference_id = sample["referenceFrameID"]
        self.last_timestamp = sample["timestamp"]
        self.accepted_samples += 1

    def status(self):
        age = None if self.received_at is None else max(0, self.clock() - self.received_at)
        return {
            "version": VERSION,
            "game_delivery": False,
            "game_provider": "provider_unavailable",
            "accepted_samples": self.accepted_samples,
            "ignored_samples": self.ignored_samples,
            "explicit_clears": self.explicit_clears,
            "last_sequence": self.last_sequence,
            "fresh": age is not None and age <= FRESH_SECONDS,
            "age_ms": None if age is None else round(age * 1000, 3),
            "freshness_ms": FRESH_SECONDS * 1000,
            "latest": deepcopy(self.latest),
        }
