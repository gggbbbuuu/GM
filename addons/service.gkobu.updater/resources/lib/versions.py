# -*- coding: utf-8 -*-
import re


def version_tuple(value):
    parts = [int(x) for x in re.findall(r'\d+', str(value or ''))]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def is_newer(new, old):
    """Numeric comparison, so that 1.10 is newer than 1.9."""
    return version_tuple(new) > version_tuple(old)
