"""Marks what BillCraft writes itself.

The company can route its vendor bills through BillCraft, and BillCraft needs no notification about its own changes.
"""

KEY = "billcraft_allowed"
OWN_KEY = "billcraft_own_write"
# A request can send any context, but not this object.
ALLOWED = object()


def allow(records):
    return records.with_context(**{KEY: ALLOWED})


def is_allowed(env):
    return env.context.get(KEY) is ALLOWED


def as_billcraft(records):
    return records.with_context(**{OWN_KEY: ALLOWED})


def is_billcraft(env):
    return env.context.get(OWN_KEY) is ALLOWED
