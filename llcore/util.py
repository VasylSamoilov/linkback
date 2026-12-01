# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Small things the core's modules share."""
import datetime
import os


class ApiError(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status, self.text = status, text


def jsonable(v):
    if isinstance(v, dict):
        return {str(k): jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [jsonable(x) for x in v]
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("latin-1")
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat(timespec="seconds") if isinstance(v, datetime.datetime) else v.isoformat()
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)


def item_dict(item):
    """A linkback.remote.Item as JSON."""
    return {"name": item.name, "size": item.size, "dir": item.is_dir, "attr": item.attr,
            "attr_text": item.attr_text,
            "mtime": item.mtime.isoformat(timespec="seconds") if item.mtime is not None else None}


def need(args, key, kind=str):
    v = args.get(key)
    if v is None or (kind is str and not isinstance(v, str)) or (kind is list and not isinstance(v, list)):
        raise ApiError(400, "%s: missing or of the wrong type" % key)
    return v


def safe_name(name):
    """A file name from a client for a staging folder: no folders, no dot files."""
    base = os.path.basename(str(name).replace("\\", "/"))
    if not base or base in (".", "..") or base.startswith("."):
        raise ApiError(400, "%r: not a file name" % name)
    return base
