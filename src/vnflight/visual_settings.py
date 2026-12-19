"""Operator limits for the experimental visual path (no eager allocation)."""
import os
import re


def byte_limit(name, default):
    value = os.environ.get(name)
    if value is None:
        return default
    match = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*(B|KiB|MiB|GiB|KB|MB|GB)?\s*', value, re.I)
    if not match:
        raise ValueError(name + ' must be a positive byte size, e.g. 512 MiB or 1 GiB')
    units = {'b': 1, 'kib': 1024, 'mib': 1024**2, 'gib': 1024**3,
             'kb': 1000, 'mb': 1000**2, 'gb': 1000**3}
    try:
        size = int(float(match[1]) * units[(match[2] or 'B').lower()])
    except OverflowError:
        raise ValueError(name + ' must be between 1 byte and 64 GiB') from None
    if not 0 < size <= 64 * 1024**3:
        raise ValueError(name + ' must be between 1 byte and 64 GiB')
    return size


def reply_images():
    value = os.environ.get('VNFLIGHT_VISUAL_REPLY_IMAGES', 'all').strip().lower()
    if value == 'all':
        return None
    if not value.isdecimal() or not 1 <= int(value) <= 8192:
        raise ValueError('VNFLIGHT_VISUAL_REPLY_IMAGES must be all or a positive sample size up to 8192')
    return int(value)
