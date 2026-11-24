from __future__ import annotations


class BinaryError(Exception):
    pass


class Reader:
    __slots__ = ("data", "pos")

    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.data = data
        self.pos = pos

    @property
    def remaining(self) -> int:
        return len(self.data) - self.pos

    def read(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise BinaryError(f"read of {n} bytes past end of buffer at {self.pos}")
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return bytes(out)

    def u8(self) -> int:
        if self.pos >= len(self.data):
            raise BinaryError(f"read past end of buffer at {self.pos}")
        b = self.data[self.pos]
        self.pos += 1
        return b

    def uint(self, n: int) -> int:
        return int.from_bytes(self.read(n), "big")

    def sint(self, n: int) -> int:
        return int.from_bytes(self.read(n), "big", signed=True)

    def u16(self) -> int:
        return self.uint(2)

    def gamma(self) -> int:
        """SlReadSimpleGamma decoder"""
        i = self.u8()
        if i & 0x80:
            i &= ~0x80
            if i & 0x40:
                i &= ~0x40
                if i & 0x20:
                    i &= ~0x20
                    if i & 0x10:
                        i &= ~0x10
                        if i & 0x08:
                            raise BinaryError("unsupported gamma encoding")
                        i = self.u8()  # 32-bit form: first byte carries no payload
                    i = (i << 8) | self.u8()
                i = (i << 8) | self.u8()
            i = (i << 8) | self.u8()
        return i

    def string(self) -> str:
        return self.read(self.gamma()).decode("utf-8", "replace")


def write_gamma(value: int) -> bytes:
    """SlWriteSimpleGamma encoder"""
    if value < 0 or value > 0xFFFFFFFF:
        raise BinaryError(f"gamma value out of range: {value}")
    out = bytearray()
    if value >= (1 << 7):
        if value >= (1 << 14):
            if value >= (1 << 21):
                if value >= (1 << 28):
                    out.append(0xF0)
                    out.append((value >> 24) & 0xFF)
                else:
                    out.append(0xE0 | ((value >> 24) & 0x0F))
                out.append((value >> 16) & 0xFF)
            else:
                out.append(0xC0 | ((value >> 16) & 0x3F))
            out.append((value >> 8) & 0xFF)
        else:
            out.append(0x80 | ((value >> 8) & 0x3F))
    out.append(value & 0xFF)
    return bytes(out)


def write_string(text: str) -> bytes:
    raw = text.encode("utf-8")
    return write_gamma(len(raw)) + raw
