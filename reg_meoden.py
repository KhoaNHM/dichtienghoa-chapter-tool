# -*- coding: utf-8 -*-
"""Kiểm tra và đăng bản dịch truyện mèo đen vào DB. Usage: python reg_meoden.py N [M]

data/drafts/meoden/NNNN.txt (mỗi dòng một đoạn, dòng đầu là tiêu đề) -> books/<id>/edited/.
Chỉ đăng khi số đoạn khớp bản CN và không còn chữ Hán; không ghi đè chương đã dịch."""
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BOOK = "90ed82bc58f64acc833a5071f8a5a9e7"
DRAFTS = ROOT / "data" / "drafts" / "meoden"
CJK = re.compile(r"[㐀-鿿]")
SKIP = {"小黑学长镇楼", "丧坤丧彪两兄弟", "疤眼（旺财）", "警长", "铁锤", "天煞", "二憨", "李逵", "小白", "貘——食梦兽", "搞错了，这张才是", "AI达不到想要的效果，不是完全体", "冒充键盘", "冒死潜入猫猫帮内部", "四川瓦屋山", "刷抖音刷到的，右边的要是一只黑的就完美了", "补上玄冥二老的照片，左右脸反过来", "长发版", "理发后", "战斗形态，不是很满意", "这辆不符合我的要求，但是挺可爱的", "这辆也不大行", "AI有点蠢，让画老虎非画猫，凑活看吧", "长大后的大白和小白", "新情况，后面两章过了12点发的，但是卡在审核阶段了，估计明天早上会放出来", "我们家猫", "剩下两章在晚上", "六更完毕，明天不出意外还是六更，中途还被邪恶的猫咪干扰，真是一场酣畅淋漓的码字啊，再次厚脸皮求一波免费小礼物。"}  # chú thích ảnh, không dịch

MARK = "[Nháp] "


def lines(path):
    return [x.strip() for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]


def register(first, last, draft=False):
    """draft=True: đăng bản nháp Groq; bản dịch kỹ được phép thay bản nháp, không ngược lại."""
    db = sqlite3.connect(ROOT / "data" / "novel_editor.sqlite3", timeout=30)
    for n in range(first, last + 1):
        row = db.execute("SELECT id, raw_path, edit_status, title FROM chapters WHERE book_id=? AND chapter_index=?",
                         (BOOK, n)).fetchone()
        source = (DRAFTS / "nhap" if draft else DRAFTS) / f"{n:04d}.txt"
        if not row or not source.exists():
            print(f"{n}: BỎ QUA (thiếu bản gốc hoặc bản dịch)")
            continue
        cid, raw, status, title = row
        if status == "saved" and not title.startswith(MARK):
            print(f"{n}: BỎ QUA (đã dịch)")
            continue
        cn = [x for x in lines(raw) if x not in SKIP and not x.startswith(("PS：", "PS:", "ps：", "ps:"))]
        vi = lines(source)
        han = [x for x in vi if CJK.search(x)]
        if len(cn) != len(vi) or han:
            print(f"{n}: LỖI đoạn CN={len(cn)} VI={len(vi)}, còn chữ Hán={han[:3]}")
            # Mốc "......" giúp tìm chỗ lệch.
            print("   CN", [i for i, x in enumerate(cn) if x == "......"], "VI", [i for i, x in enumerate(vi) if x == "......"])
            continue
        if draft:
            vi[0] = MARK + vi[0]
        out = ROOT / "data" / "books" / BOOK / "edited" / Path(raw).name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n\n".join(vi) + "\n", encoding="utf-8")
        db.execute("UPDATE chapters SET title=?, polished_path=?, edit_status='saved' WHERE id=?", (vi[0], str(out), cid))
        db.commit()
        print(f"{n}: OK {len(vi)} đoạn — {vi[0]}")
    db.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    register(int(sys.argv[1]), int(sys.argv[-1]))
