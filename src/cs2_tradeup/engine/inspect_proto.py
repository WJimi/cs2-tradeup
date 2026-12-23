"""CS2 物品检视数据与 IEEE 754 单精度磨损复核工具（复核《重构数据层》第二节公开反例）。"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional


def uint32_to_float32_bits_and_decimal(uint_val: int) -> tuple[str, float, Decimal]:
    """将 32 位无符号整数按 IEEE 754 单精度浮点数解释，返回 (十六进制位模式, float, 精确十进制 Decimal)。"""
    if not (0 <= uint_val <= 0xFFFFFFFF):
        raise ValueError(f"超出 32 位无符号整数范围: {uint_val}")
    raw_bytes = struct.pack(">I", uint_val)
    f_val = struct.unpack(">f", raw_bytes)[0]
    # Decimal.from_float 精确展开 IEEE 754 二进制分数的完整十进制值，不做截断
    exact_dec = Decimal.from_float(f_val)
    hex_str = f"0x{uint_val:08X}"
    return hex_str, f_val, exact_dec


def hex_to_float32_decimal(hex_str: str) -> Decimal:
    """将 '0x3E96D941' 形式的单精度位模式转为精确 Decimal（如 0.2946262657642364501953125）。"""
    cleaned = hex_str.strip()
    uint_val = int(cleaned, 16)
    _, _, exact_dec = uint32_to_float32_bits_and_decimal(uint_val)
    return exact_dec


def _read_varint(buf: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    pos = offset
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("Protobuf varint 过长")
    raise ValueError("Protobuf varint 截断")


@dataclass(frozen=True)
class DecodedInspectData:
    """解码后的 CS2 CEconItemPreviewDataBlock 核心检视字段。"""

    accountid: Optional[int]
    itemid: Optional[int]
    defindex: Optional[int]
    paintindex: Optional[int]
    rarity: Optional[int]
    quality: Optional[int]
    paintwear_uint32: Optional[int]
    paintwear_hex: Optional[str]
    paintwear_decimal: Optional[Decimal]
    paintseed: Optional[int]
    trailing_checksum_hex: str


def decode_cs2_inspect_hex(masked_hex: str) -> DecodedInspectData:
    """解码 CS2 / CSFloat 检视链接中的十六进制掩码负载（CEconItemPreviewDataBlock）。

    格式：首字节为 XOR 掩码 key（若非 0 则全串逐字节异或 key），
    随后为 Protobuf 字段流，末尾 4 字节为原始校验字段。
    """
    raw = bytes.fromhex(masked_hex.strip())
    if len(raw) < 6:
        raise ValueError("检视负载长度不足")
    key = raw[0]
    unmasked = bytes(b ^ key for b in raw)
    proto_body = unmasked[1:-4]
    checksum_hex = f"0x{unmasked[-4:].hex().upper()}"

    fields: dict[int, int] = {}
    pos = 0
    while pos < len(proto_body):
        tag, pos = _read_varint(proto_body, pos)
        field_no = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:  # varint
            val, pos = _read_varint(proto_body, pos)
            fields[field_no] = val
        elif wire_type == 2:  # length-delimited (e.g. stickers)
            length, pos = _read_varint(proto_body, pos)
            pos += length
        elif wire_type == 5:  # 32-bit
            val = struct.unpack("<I", proto_body[pos : pos + 4])[0]
            pos += 4
            fields[field_no] = val
        elif wire_type == 1:  # 64-bit
            val = struct.unpack("<Q", proto_body[pos : pos + 8])[0]
            pos += 8
            fields[field_no] = val
        else:
            raise ValueError(f"不支持的 Protobuf wire_type: {wire_type}")

    pw_uint = fields.get(7)
    pw_hex: Optional[str] = None
    pw_dec: Optional[Decimal] = None
    if pw_uint is not None:
        pw_hex, _, pw_dec = uint32_to_float32_bits_and_decimal(pw_uint)

    return DecodedInspectData(
        accountid=fields.get(1),
        itemid=fields.get(2),
        defindex=fields.get(3),
        paintindex=fields.get(4),
        rarity=fields.get(5),
        quality=fields.get(6),
        paintwear_uint32=pw_uint,
        paintwear_hex=pw_hex,
        paintwear_decimal=pw_dec,
        paintseed=fields.get(8),
        trailing_checksum_hex=checksum_hex,
    )
