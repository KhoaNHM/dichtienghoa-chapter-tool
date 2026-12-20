# -*- coding: utf-8 -*-
import re, sys, glob, collections
from pathlib import Path
R = Path(__file__).resolve().parent
CJK = re.compile(r"[\u3400-\u9fff]")
AD = re.compile(r"退出閱讀模式|番茄|加更|催更|禮物|twkan|請記住|求月票|求推薦|作者", re.I)
sys.stdout.reconfigure(encoding="utf-8")
names = collections.Counter()
for vi in sorted((R / "truyen_VI_CauSinhDiThe").glob("0*.txt")):
    n = vi.name[:4]
    cn = next((R / "truyen_CN_CauSinhDiThe").glob(f"{n}_*.txt"))
    c = [x for x in cn.read_text(encoding="utf-8").split("\n") if x.strip()]
    v = [x for x in vi.read_text(encoding="utf-8").split("\n") if x.strip()]
    issues = []
    if len(c) != len(v): issues.append(f"đoạn CN={len(c)} VI={len(v)}")
    if any(CJK.search(x) for x in v): issues.append("còn chữ Hán")
    if any(AD.search(x) for x in v): issues.append("ad?")
    ratio = sum(map(len, v)) / max(1, sum(map(len, c)))
    if not 1.3 < ratio < 3.2: issues.append(f"tỉ lệ độ dài {ratio:.1f}")
    if any(re.search(r"\b(ngươi|ta )\b", x) for x in v if '"' not in x and "“" not in x and not x.startswith("-")): pass
    for m in re.findall(r"\b[A-ZĐ][a-zà-ỹ]+ [A-ZĐ][a-zà-ỹ]+(?: [A-ZĐ][a-zà-ỹ]+)?", " ".join(v)): names[m] += 1
    print(n, "OK" if not issues else issues, f"{len(v)} đoạn")
print(names.most_common(60))
