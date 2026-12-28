"""Чтение файлов FIT: ровно столько, сколько нужно для суточных рядов из архива Garmin.

Формат описан в FIT SDK. Файл сам объявляет строение своих записей, поэтому лишнее пропускаем, не зная его смысла.
"""

import struct
from collections.abc import Collection, Iterator

EPOCH = 631_065_600  # 31.12.1989 UTC, от этого момента FIT считает секунды
TYPES = {
    0x00: "B", 0x01: "b", 0x02: "B", 0x0A: "B", 0x0D: "B", 0x83: "h", 0x84: "H", 0x85: "i", 0x86: "I", 0x88: "f",
    0x89: "d", 0x8B: "H", 0x8C: "I", 0x8E: "q", 0x8F: "Q", 0x90: "Q",
}  # fmt: skip


class BadFit(ValueError):
    pass


def messages(data: bytes, wanted: Collection[int]) -> Iterator[tuple[int, dict[int, int | float]]]:
    """Записи нужных видов: номер вида и поля с одним значением. Строки и массивы не нужны и пропускаются."""
    try:
        yield from _messages(data, wanted)
    except (struct.error, IndexError, KeyError) as e:
        raise BadFit("Повреждённый файл FIT") from e


def _messages(data: bytes, wanted: Collection[int]) -> Iterator[tuple[int, dict[int, int | float]]]:
    if data[8:12] != b".FIT":
        raise BadFit("Это не файл FIT")
    at = data[0]
    end = at + struct.unpack_from("<I", data, 4)[0]
    if end > len(data):
        raise BadFit("Файл FIT обрезан")
    layouts: dict[int, tuple[int, struct.Struct | None, list[int], int]] = {}
    while at < end:
        header = data[at]
        at += 1
        if header & 0x80:  # короткий заголовок со сдвигом времени
            local = header >> 5 & 3
        elif header & 0x40:
            layouts[header & 15], at = _layout(data, at, bool(header & 0x20), wanted)
            continue
        else:
            local = header & 15
        number, fields, names, size = layouts[local]
        if fields:
            yield number, dict(zip(names, fields.unpack_from(data, at), strict=True))
        at += size


def _layout(
    data: bytes, at: int, developer: bool, wanted: Collection[int]
) -> tuple[tuple[int, struct.Struct | None, list[int], int], int]:
    order = ">" if data[at + 1] else "<"
    number, count = struct.unpack_from(order + "HB", data, at + 2)
    at += 5
    code, names, size = order, [], 0
    for _ in range(count):
        name, length, base = data[at : at + 3]
        at += 3
        size += length
        kind = TYPES.get(base)
        if kind and struct.calcsize(order + kind) == length:
            code += kind
            names.append(name)
        else:
            code += f"{length}x"
    if developer:
        extra = data[at]
        at += 1
        for _ in range(extra):
            size += data[at + 1]
            at += 3
    return (number, struct.Struct(code) if number in wanted else None, names, size), at
