# -*- coding: utf-8 -*-
"""Bước 5+6 cho 1 chương: so số đoạn VI/CN (đã nối dòng bị ngắt), quét chữ Hán + quảng cáo,
nếu đạt thì chạy reg.py N và cập nhật dòng 'CHƯƠNG CUỐI ĐÃ DỊCH' trong _glossary.md.
Usage: python check_reg.py N"""
import re, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
n = int(sys.argv[1])
vi_f = next((ROOT / "truyen_VI_ThonThienYeuDe").glob(f"{n:04d}_*.txt"))
cn_f = next((ROOT / "truyen_CN_ThonThienYeuDe").glob(f"{n:04d}_*.txt"))
vi = vi_f.read_text(encoding="utf-8")
cn_lines = [l.strip() for l in cn_f.read_text(encoding="utf-8").splitlines() if l.strip()]
cn = []
for l in cn_lines:
    if len(cn) > 1 and (not re.search(r"[。！？…”」』）\.!?~—]$", cn[-1]) or re.fullmatch(r"[”」』）\s]+", l)):
        cn[-1] += l
    else:
        cn.append(l)
V = [l for l in vi.splitlines() if l.strip()]
han = len(re.findall(r"[㐀-鿿]", vi))
ads = bool(re.search("退出閱讀模式|番茄|加更|催更|禮物|手打中|內容不完整", vi))
dropped = int(sys.argv[2]) if len(sys.argv) > 2 else 0  # số đoạn lời tác giả/quảng cáo đã bỏ
ok = len(V) == len(cn) - dropped and han == 0 and not ads and V[0].startswith(f"Chương {n}:")
print(f"{n}: VI {len(V)} / CN {len(cn)} | han {han} | ads {ads} | {'OK' if ok else 'FAIL'}")
if not ok:
    sys.exit(1)
r = subprocess.run([sys.executable, str(ROOT / "reg.py"), str(n)], capture_output=True, text=True, encoding="utf-8")
print("reg:", r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-200:])
g = ROOT / "truyen_VI_ThonThienYeuDe" / "_glossary.md"
t = g.read_text(encoding="utf-8")
t2 = re.sub(r"CHƯƠNG CUỐI ĐÃ DỊCH: \d+\*\* \(DB đã sync tới \d+", f"CHƯƠNG CUỐI ĐÃ DỊCH: {n}** (DB đã sync tới {n}", t)
g.write_text(t2, encoding="utf-8")
print("glossary status:", "updated" if t2 != t else "UNCHANGED")
