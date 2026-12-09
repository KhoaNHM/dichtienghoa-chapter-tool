# -*- coding: utf-8 -*-
"""Biên tập bản nháp AI local theo từng đoạn.
  python bientap.py pair N [M]   -> data/drafts/NNNN_songngu.txt (đoạn CN + đoạn nháp, đánh số)
  python bientap.py apply N [M]  -> nháp + data/drafts/NNNN_sua.txt (mỗi dòng "số|câu đã sửa") => file VI
apply không ghi đè file VI đã có, không đăng DB (chạy reg.py sau). Kết quả kiểm tra: data/drafts/bientap.log"""
import re, sys, unicodedata
from pathlib import Path

R = Path(__file__).resolve().parent
D = R / "data" / "drafts"
VI = R / "truyen_VI_ThonThienYeuDe"


def cn(n):
    o=[]
    for l in [x.strip() for x in next((R/'truyen_CN_ThonThienYeuDe').glob(f'{n:04d}_*.txt')).read_text(encoding='utf-8').splitlines() if x.strip()]:
        if len(o)>1 and (not re.search(r"[。！？…”」』）\.!?~—]$",o[-1]) or re.fullmatch(r"[”」』）\s]+",l)): o[-1]+=l
        else: o.append(l)
    return o
def vi(n, tag=''):
    t=(R/f'data/drafts/{n:04d}_bonsai{tag}.txt').read_text(encoding='utf-8')
    t=re.sub(r'(?<=\w)⟦',' ',t); t=re.sub(r'(?<=[,.;:!?])⟦',' ',t); t=re.sub(r'⟧(?=\w)',' ',t); t=re.sub('[⟦⟧]','',t)
    t=re.sub(r'[*#]+','',t); t=t.replace('……','…').replace('...','…')
    t=re.sub(r'(^|[\s(—])"',r'\1“',t,flags=re.M).replace('"','”')
    for a,b in [('Cửu Châu Đại Lục','đại lục Cửu Châu'),('một chúng','các'),('bất quá','có điều'),('Bất quá','Có điều'),('pháp tắc thủy triều','thủy triều pháp tắc')]: t=t.replace(a,b)
    return [x.strip() for x in t.splitlines() if x.strip()]


def pair(n, tag=''):
    c, v = cn(n), vi(n, tag)
    o = [f'### {n} CN {len(c)} VI {len(v)}' + ('' if len(c) == len(v) else '  !!! LỆCH SỐ ĐOẠN')]
    for i in range(max(len(c), len(v))):
        o.append(f'{i+1} {c[i] if i < len(c) else "-"}\n  > {v[i] if i < len(v) else "-"}')
    (D / f'{n:04d}_songngu{tag}.txt').write_text('\n'.join(o) + '\n', encoding='utf-8')


def apply(n):
    c, v, ed = cn(n), vi(n), {}
    for l in (D / f'{n:04d}_sua.txt').read_text(encoding='utf-8').splitlines():
        if l.strip():
            k, t = l.split('|', 1); ed[int(k)] = t
    same = len(v) == len(c)
    v = (v + [''] * len(c))[:len(c)]
    if not same:  # nháp lệch đoạn: số thứ tự không còn khớp, bắt buộc sửa mọi đoạn
        v = [''] * len(c)
    for k, t in ed.items():
        v[k - 1] = t
    txt = '\n\n'.join(v) + '\n'
    bad = re.findall(r'[\u3400-\u9fff⟦⟧"]|番茄', txt)
    miss = [i + 1 for i, x in enumerate(v) if not x]
    quote = [i + 1 for i, (a, b) in enumerate(zip(c, v)) if (a.count('“'), a.count('”')) != (b.count('“'), b.count('”'))]
    ok = not bad and not miss and v[0].startswith(f'Chương {n}: ')
    exists = any(VI.glob(f'{n:04d}_*.txt'))
    if ok and not exists:
        t = unicodedata.normalize('NFD', v[0].split(': ', 1)[1].replace('Đ', 'D').replace('đ', 'd'))
        t = ''.join(x for x in t if not unicodedata.combining(x))
        (VI / f"{n:04d}_{'_'.join(re.findall('[A-Za-z0-9]+', t))}.txt").write_text(txt, encoding='utf-8')
    with open(D / 'bientap.log', 'a', encoding='utf-8') as f:
        f.write(f'{n}: sửa {len(ed)}/{len(c)} thiếu={miss} bẩn={bad} lệch ngoặc={quote} đã có file={exists}\n')
    print(n, 'OK' if ok and not exists else 'SKIP (file exists)' if exists else 'FAIL')


if __name__ == '__main__':
    a = int(sys.argv[2]); b = int(sys.argv[3]) if len(sys.argv) > 3 else a
    for n in range(a, b + 1):
        {'pair': pair, 'apply': apply}[sys.argv[1]](n)
