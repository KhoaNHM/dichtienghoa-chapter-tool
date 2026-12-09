"""Hán-Việt transliteration from the Thiều Chửu dictionary.

Data: data/hanviet/TudienThienChuu.tab  (CC0, 9897 entries)
Format per line:  <chữ Hán>\t<âm1|âm2><br><nghĩa...>

Dùng để sinh âm Hán-Việt cho tên riêng tiếng Trung một cách nhất quán,
offline, không tốn API. Ví dụ: 吞天妖帝 -> "Thôn Thiên Yêu Đế".
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAB = ROOT / "data" / "hanviet" / "TudienThienChuu.tab"
CACHE = ROOT / "data" / "hanviet" / "hanviet_map.json"

# Khoảng ký tự Hán (CJK Unified Ideographs, gồm cả Ext-A phổ biến).
def is_han(ch: str) -> bool:
    o = ord(ch)
    return 0x3400 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF


# Vài chữ Thiều Chửu để âm chính ít dùng; ép sang âm thông dụng trong truyện.
OVERRIDES: dict[str, str] = {
    "山": "sơn",   # thay vì "san"
    "錢": "tiền",  # thay vì "tiễn"
}


def _build_map() -> dict[str, str]:
    """Parse the .tab file -> {chữ Hán đơn: âm chính}. Chỉ giữ mục 1 ký tự."""
    m: dict[str, str] = {}
    with TAB.open(encoding="utf-8") as fh:
        for line in fh:
            if "\t" not in line:
                continue
            head, body = line.split("\t", 1)
            head = head.strip()
            if len(head) != 1:  # chỉ cần bảng âm theo từng chữ
                continue
            reading = body.split("<br>", 1)[0].split("|")[0].strip()
            if head and reading:
                m[head] = reading
    return m


def load_map(rebuild: bool = False) -> dict[str, str]:
    """Trả về map {chữ: âm}, cache JSON cho lần sau."""
    if CACHE.exists() and not rebuild:
        try:
            return json.loads(CACHE.read_text(encoding="utf-8"))
        except Exception:
            pass
    m = _build_map()
    CACHE.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    return m


_MAP: dict[str, str] | None = None


def _m() -> dict[str, str]:
    global _MAP
    if _MAP is None:
        _MAP = load_map()
    return _MAP


def reading(ch: str) -> str | None:
    """Âm Hán-Việt của một chữ, hoặc None nếu không có trong từ điển."""
    return OVERRIDES.get(ch) or _m().get(ch)


def to_hanviet(text: str, title_case: bool = True) -> str:
    """Phiên âm một chuỗi Hán sang Hán-Việt.

    title_case=True -> viết hoa mỗi âm tiết (dùng cho tên riêng):
        吞天妖帝 -> "Thôn Thiên Yêu Đế".
    Ký tự không có trong từ điển được giữ nguyên.
    """
    out: list[str] = []
    for ch in text:
        if is_han(ch):
            r = OVERRIDES.get(ch) or _m().get(ch, ch)
            out.append(r.capitalize() if title_case and r else r)
        # bỏ qua ký tự không phải Hán khi ghép tên riêng
    return " ".join(out)


if __name__ == "__main__":
    import sys

    m = load_map(rebuild="--rebuild" in sys.argv)
    print(f"{len(m)} chữ trong bảng âm Hán-Việt (cache: {CACHE.name})")
    for arg in sys.argv[1:]:
        if arg.startswith("--"):
            continue
        print(f"{arg} -> {to_hanviet(arg)}")
