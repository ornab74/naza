"""Stable daily policy randomization, never a source of SSH key material.

The private seed comes from the operating-system CSPRNG. HMAC gives one stable
sample for a node/calendar day, including after a crash before its database
record is written. The sample is not an entropy measurement, theft detector,
quantum computation, calibrated probability, or prediction of a future event.
"""

import hashlib
import hmac
import re
from datetime import date

PROMPT = "signal high if key theft risk exists in our quantum simcaster futuretuned casting"
SOURCE = "os_csprng_seed_hmac_sha512_policy_randomization"
NODE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def validate_node(node_id):
    if not isinstance(node_id, str) or not NODE_PATTERN.fullmatch(node_id):
        raise ValueError("invalid_node_id")
    return node_id


def sample_day(seed, node_id, calendar_day):
    """Return nonsecret, reproducible daily simulation metadata.

    The score uses all 64 sampled bits and scales to millionths without modulo
    reduction. Palette channels are separately domain-labelled PRF outputs, not
    independent physical entropy sources. No signing/encryption key uses them.
    """
    if not isinstance(seed, bytes) or len(seed) != 32:
        raise ValueError("invalid_sampler_seed")
    validate_node(node_id)
    if not isinstance(calendar_day, str):
        raise ValueError("invalid_calendar_day")
    try:
        parsed = date.fromisoformat(calendar_day)
    except (ValueError, TypeError):
        raise ValueError("invalid_calendar_day") from None
    if parsed.isoformat() != calendar_day:
        raise ValueError("invalid_calendar_day")
    context = b"NAZA/daily-policy/v1\0" + node_id.encode("ascii") + b"\0" + calendar_day.encode("ascii")
    raw = hmac.digest(seed, context + b"\0score", "sha512")

    def scaled(value):
        return int.from_bytes(value[:8], "big") * 1_000_000 // (1 << 64)

    return {
        "date": calendar_day,
        "source": SOURCE,
        "score_ppm": scaled(raw),
        "palette_channels_ppm": {
            color: scaled(hmac.digest(seed, context + b"\0palette/" + color.encode("ascii"), "sha512"))
            for color in ("cyan", "amber", "violet", "silver")
        },
        "commitment": hashlib.sha256(b"NAZA/daily-commitment/v1\0" + raw).hexdigest(),
        "predictive_claim": False,
    }
