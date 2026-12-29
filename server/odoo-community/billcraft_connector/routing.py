"""Marks bills that may be created although the company routes its vendor bills through BillCraft."""

KEY = "billcraft_allowed"
# A request can send any context, but not this object.
ALLOWED = object()


def allow(records):
    return records.with_context(**{KEY: ALLOWED})


def is_allowed(env):
    return env.context.get(KEY) is ALLOWED
