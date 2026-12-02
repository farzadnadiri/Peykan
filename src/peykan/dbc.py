import logging
from functools import lru_cache
from typing import Any, Dict, Union, cast

import cantools


@lru_cache(maxsize=4)
def load_dbc(path: str) -> cantools.database.Database:
    """Load a DBC file, or `opendbc:<name>` from commaai/opendbc (see opendbc.py)."""
    from .opendbc import PREFIX, resolve

    from_opendbc = path.startswith(PREFIX)
    path = resolve(path)
    # load_file() also supports diagnostics (.cdd) databases; this project only
    # ever loads CAN (.dbc) files, so the result is always a CAN Database.
    try:
        db = cantools.database.load_file(path)
    except cantools.database.Error as e:
        # Real-world DBCs (opendbc's included) often have overlapping or
        # oversized signals that strict mode rejects; decode them anyway.
        # Routine for opendbc's files; worth a warning for your own.
        level = logging.INFO if from_opendbc else logging.WARNING
        logging.getLogger(__name__).log(level, "%s: %s; loading it non-strictly", path, e)
        db = cantools.database.load_file(path, strict=False)
    return cast(cantools.database.Database, db)


def decode_frame(
    db: cantools.database.Database,
    arbitration_id: int,
    data: Union[bytes, bytearray],
) -> Dict[str, Any]:
    message = db.get_message_by_frame_id(arbitration_id)
    decoded = message.decode(bytes(data))
    return cast(Dict[str, Any], decoded)


def signal_int(value: Any) -> int:
    """Coerce a decoded signal value to a plain int.

    A signal with a VAL_ choice table (e.g. an enum-like SERVICE_ID or
    RESPONSE_CODE) decodes to a `cantools.database.NamedSignalValue` rather
    than a raw int, and `int(NamedSignalValue)` raises TypeError — this
    unwraps it via its `.value` attribute, falling through unchanged for
    signals that decode to a plain number already.
    """
    return int(getattr(value, "value", value))

