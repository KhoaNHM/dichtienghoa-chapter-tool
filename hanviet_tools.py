"""Công cụ Hán-Việt cho pipeline dịch.

Dùng từ điển Thiều Chửu (data/hanviet/TudienThienChuu.tab) để:
  1) convert : phiên âm nhanh một chuỗi Hán -> Hán-Việt.
  2) scan    : dò cụm Hán lặp lại (ứng viên tên riêng) trong các chương CN,
               sinh âm Hán-Việt, loại các cụm đã có trong glossary.json,
               rồi XUẤT FILE ĐỀ XUẤT để bạn duyệt (KHÔNG tự sửa glossary).
  3) merge   : gộp các đề xuất bạn đã duyệt vào glossary.json (có sao lưu).

Ví dụ:
  python hanviet_tools.py convert 吞天妖帝 莫凡
  python hanviet_tools.py scan --chapters 17-60 --min-count 3
  python hanviet_tools.py merge data/hanviet/proposals.json
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.hanviet import is_han, to_hanviet  # noqa: E402

ROOT = Path(__file__).resolve().parent
CN_DIR = ROOT / "truyen_CN_ThonThienYeuDe"
GLOSSARY = ROOT / "glossary.json"
OUT_DIR = ROOT / "data" / "hanviet"

# Hán tự/âm tiết quá phổ biến -> loại bớt nhiễu khi dò tên riêng.
STOP_CHARS = set("的了是我你他她它们这那不在有和就都也要会把被让从向对与之其所而且但却")
# Cụm Hán thường gặp không phải tên riêng.
STOP_WORDS = {
    "什么", "这个", "那个", "自己", "一个", "没有", "可以", "知道", "起来",
    "我们", "你们", "他们", "怎么", "这样", "那样", "现在", "时候", "已经",
    "如果", "因为", "所以", "但是", "这些", "那些", "一样", "东西", "事情",
}

HAN_RUN = re.compile(r"[㐀-鿿豈-﫿]+")


def load_glossary() -> dict:
    return json.loads(GLOSSARY.read_text(encoding="utf-8"))


def existing_keys(gl: dict) -> set[str]:
    """Các cụm (chữ thường) đã có trong glossary replace (cả key lẫn value)."""
    rep = gl.get("replace", {})
    out = {k.strip().lower() for k in rep}
    out |= {v.strip().lower() for v in rep.values()}
    return out


def iter_cn_files(chapters: str | None) -> list[Path]:
    files = sorted(CN_DIR.glob("[0-9][0-9][0-9][0-9]_*.txt"))
    if not chapters:
        return files
    lo, hi = (chapters.split("-") + [chapters])[:2]
    lo, hi = int(lo), int(hi)
    keep = []
    for f in files:
        try:
            n = int(f.name[:4])
        except ValueError:
            continue
        if lo <= n <= hi:
            keep.append(f)
    return keep


def ngrams(text: str, nmin: int = 2, nmax: int = 4) -> Counter:
    c: Counter = Counter()
    for run in HAN_RUN.findall(text):
        L = len(run)
        for n in range(nmin, nmax + 1):
            for i in range(L - n + 1):
                g = run[i : i + n]
                if any(ch in STOP_CHARS for ch in g):
                    continue
                c[g] += 1
    return c


def cmd_convert(args) -> None:
    for s in args.text:
        print(f"{s}\t{to_hanviet(s)}")


def cmd_scan(args) -> None:
    files = iter_cn_files(args.chapters)
    if not files:
        print("Không tìm thấy chương CN nào trong khoảng đã chọn.")
        return
    counts: Counter = Counter()
    for f in files:
        counts.update(ngrams(f.read_text(encoding="utf-8")))

    gl = load_glossary()
    known = existing_keys(gl)

    # Ứng viên: đạt ngưỡng tần suất, không phải stop-word, chưa có trong glossary.
    cand = []
    for g, n in counts.items():
        if n < args.min_count or g in STOP_WORDS:
            continue
        hv = to_hanviet(g)
        key = hv.lower()
        if not key or key in known:
            continue
        if any(is_han(c) for c in hv):  # còn chữ Hán chưa phiên âm -> bỏ
            continue
        cand.append({"cn": g, "hanviet": hv, "key": key, "count": n})

    # Ưu tiên cụm dài; bỏ cụm ngắn là mảnh con của cụm dài hơn có tần suất gần bằng.
    cand.sort(key=lambda d: (-len(d["cn"]), -d["count"]))
    kept: list[dict] = []
    for d in cand:
        if any(
            d["cn"] in k["cn"] and d["count"] <= k["count"] * 2 for k in kept
        ):
            continue
        kept.append(d)
    kept.sort(key=lambda d: -d["count"])
    kept = kept[: args.top]

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "proposals.json").write_text(
        json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    md = ["# Đề xuất glossary (Hán-Việt tự động)\n",
          f"Quét {len(files)} chương, min-count={args.min_count}. "
          "Xóa dòng KHÔNG muốn, rồi `merge proposals.json`.\n",
          "| CN | Hán-Việt | tần suất |", "|----|----------|---------|"]
    for d in kept:
        md.append(f"| {d['cn']} | {d['hanviet']} | {d['count']} |")
    (OUT_DIR / "proposals.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print(f"Quét {len(files)} chương. {len(kept)} ứng viên mới.")
    print(f"  -> {OUT_DIR / 'proposals.md'}  (bảng để xem)")
    print(f"  -> {OUT_DIR / 'proposals.json'}  (sửa rồi merge)")


def cmd_merge(args) -> None:
    props = json.loads(Path(args.file).read_text(encoding="utf-8"))
    gl = load_glossary()
    rep = gl.setdefault("replace", {})
    added = 0
    for d in props:
        key, val = d["key"], d["hanviet"]
        if key not in rep:
            rep[key] = val
            added += 1
    bak = GLOSSARY.with_suffix(".json.bak")
    shutil.copy2(GLOSSARY, bak)
    GLOSSARY.write_text(
        json.dumps(gl, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Đã thêm {added} mục vào glossary.json (sao lưu: {bak.name}).")


def main() -> None:
    p = argparse.ArgumentParser(description="Công cụ Hán-Việt (Thiều Chửu).")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("convert", help="phiên âm chuỗi Hán -> Hán-Việt")
    c.add_argument("text", nargs="+")
    c.set_defaults(func=cmd_convert)

    s = sub.add_parser("scan", help="dò ứng viên tên riêng trong chương CN")
    s.add_argument("--chapters", help="khoảng chương, vd 17-60 (mặc định: tất cả)")
    s.add_argument("--min-count", type=int, default=3, help="tần suất tối thiểu")
    s.add_argument("--top", type=int, default=300, help="số ứng viên tối đa")
    s.set_defaults(func=cmd_scan)

    m = sub.add_parser("merge", help="gộp đề xuất đã duyệt vào glossary.json")
    m.add_argument("file", help="đường dẫn proposals.json")
    m.set_defaults(func=cmd_merge)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
