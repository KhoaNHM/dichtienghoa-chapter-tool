"""Tải truyện qua thư viện novel-downloader (saudadez21) rồi ghi ra định dạng của project.

Output giống fetch_all_cn.py:  <out_dir>/NNNN_<tiêu đề chương>.txt  (+ _progress.log, _errors.log)
→ pipeline dịch / hanviet_tools.py dùng tiếp được ngay.

Cài:   <python> -m pip install novel-downloader
Ví dụ:
  python nd_fetch.py https://fanqienovel.com/page/123456 --out truyen_CN_TenTruyen
  python nd_fetch.py 123456 --site fanqienovel --out truyen_CN_TenTruyen --from 100 --to 200
  python nd_fetch.py --list-sites
Chạy lại = tự bỏ qua chương đã có (resume).
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time
from pathlib import Path

try:
    from novel_downloader.infra.book_url_resolver import resolve_book_url
    from novel_downloader.plugins import registrar
    from novel_downloader.schemas.config import ClientConfig, FetcherConfig, ParserConfig
except ImportError:  # pragma: no cover
    sys.exit("Thiếu thư viện: <python> -m pip install novel-downloader")

CACHE = Path("data/novel_downloader")
_BAD = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def safe_name(s: str, limit: int = 80) -> str:
    return _BAD.sub("_", s).strip(" ._")[:limit] or "untitled"


def list_sites() -> list[str]:
    import novel_downloader.plugins.sites as pkg
    return sorted(p.name for p in Path(pkg.__file__).parent.iterdir()
                  if p.is_dir() and not p.name.startswith("_"))


async def run(site: str, book_id: str, out: Path, start: int, end: int | None,
              workers: int, interval: float, locale: str) -> int:
    fcfg = FetcherConfig(request_interval=interval, max_connections=workers,
                         cache_dir=str(CACHE / "cache"), locale_style=locale)
    pcfg = ParserConfig(cache_dir=str(CACHE / "cache"))
    ccfg = ClientConfig(request_interval=interval, workers=workers,
                        cache_dir=str(CACHE / "cache"), raw_data_dir=str(CACHE / "raw"),
                        output_dir=str(CACHE / "out"), fetcher_cfg=fcfg, parser_cfg=pcfg)
    client = registrar.get_client(site, ccfg)
    out.mkdir(parents=True, exist_ok=True)
    plog = (out / "_progress.log").open("a", encoding="utf-8")
    elog = (out / "_errors.log").open("a", encoding="utf-8")

    def log(msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        plog.write(line + "\n"); plog.flush()
        print(line.encode("ascii", "replace").decode())  # console cp1252

    async with client:
        info = await client.get_book_info(book_id)
        chapters = [c for v in info.get("volumes", []) for c in v.get("chapters", [])]
        log(f"START site={site} book={book_id} name={info.get('book_name')!r} chapters={len(chapters)}")
        todo = []
        for idx, ch in enumerate(chapters, 1):
            if idx < start or (end and idx > end):
                continue
            if list(out.glob(f"{idx:04d}_*.txt")):
                continue
            todo.append((idx, ch))
        stats = {"done": 0, "fail": 0}
        sem = asyncio.Semaphore(workers)
        t0 = time.time()

        async def one(idx: int, ch: dict) -> None:
            async with sem:
                try:
                    data = await client.get_chapter(book_id, ch["chapterId"])
                except Exception as e:  # noqa: BLE001
                    data, err = None, repr(e)
                else:
                    err = "empty"
                if not data or not data.get("content", "").strip():
                    stats["fail"] += 1
                    elog.write(f"{idx}\t{ch.get('chapterId')}\t{ch.get('title')}\t{err}\n"); elog.flush()
                    return
                title = data.get("title") or ch.get("title") or f"chapter {idx}"
                (out / f"{idx:04d}_{safe_name(title)}.txt").write_text(
                    f"{title}\n\n{data['content'].strip()}\n", encoding="utf-8")
                stats["done"] += 1
                n = stats["done"] + stats["fail"]
                if n % 25 == 0 or n == len(todo):
                    rate = n / max(time.time() - t0, 1e-6)
                    log(f"{n}/{len(todo)} done={stats['done']} fail={stats['fail']} {rate:.1f} ch/s")

        await asyncio.gather(*(one(i, c) for i, c in todo))
        log(f"FINISHED done={stats['done']} fail={stats['fail']} skipped={len(chapters) - len(todo)} "
            f"in {time.time() - t0:.0f}s")
    plog.close(); elog.close()
    return 1 if stats["fail"] else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", nargs="?", help="URL trang truyện hoặc book_id (kèm --site)")
    ap.add_argument("--site", help="site key, vd. fanqienovel, n69shuba, ttkan")
    ap.add_argument("--out", help="thư mục output, vd. truyen_CN_TenTruyen")
    ap.add_argument("--from", dest="start", type=int, default=1)
    ap.add_argument("--to", dest="end", type=int)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--interval", type=float, default=0.5, help="giây giữa các request")
    ap.add_argument("--locale", default="traditional", choices=["traditional", "simplified"],
                    help="phồn/giản thể (project đang dùng phồn thể)")
    ap.add_argument("--list-sites", action="store_true")
    a = ap.parse_args()

    if a.list_sites:
        print(" ".join(list_sites())); return
    if not a.target or not a.out:
        ap.error("cần target và --out")
    site, book_id = a.site, a.target
    if a.target.startswith("http"):
        r = resolve_book_url(a.target)
        if not r or not r.get("book_id"):
            sys.exit("novel-downloader không nhận diện được URL này (site chưa hỗ trợ).")
        site, book_id = r["site_key"], r["book_id"]
    if not site:
        ap.error("book_id cần kèm --site")
    sys.exit(asyncio.run(run(site, book_id, Path(a.out), a.start, a.end,
                             a.workers, a.interval, a.locale)))


if __name__ == "__main__":
    main()
