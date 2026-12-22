"""Tải truyện từ twkan.com qua Chrome thật (vượt Cloudflare bằng cửa sổ có người bấm nếu cần).

Dùng:
  python tw_fetch.py index <book_id>                -> in mục lục ra data/drafts/<slug>/index.tsv
  python tw_fetch.py fetch <book_id> <slug> [a] [b]  -> tải chương a..b vào data/drafts/<slug>/cn/NNNN.txt (bỏ qua file đã có)
"""
import asyncio, re, subprocess, sys, time, random
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent
CHROME = r"C:\Users\nghoa\AppData\Local\Google\Chrome\Application\chrome.exe"
PORT = 9334
PROFILE = ROOT / "data" / "chrome-profile-tw"


async def get_page():
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    endpoint = f"http://127.0.0.1:{PORT}"
    try:
        browser = await pw.chromium.connect_over_cdp(endpoint)
    except Exception:
        PROFILE.mkdir(parents=True, exist_ok=True)
        subprocess.Popen([CHROME, f"--remote-debugging-port={PORT}", f"--user-data-dir={PROFILE}",
                          "--no-first-run", "--no-default-browser-check", "about:blank"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            await asyncio.sleep(0.5)
            try:
                browser = await pw.chromium.connect_over_cdp(endpoint)
                break
            except Exception:
                pass
        else:
            raise SystemExit("Chrome không mở được cổng CDP")
    ctx = browser.contexts[0]
    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    return pw, page


async def load(page, url, wait_sel=None, timeout=300):
    await page.goto(url, timeout=90000, wait_until="domcontentloaded")
    t0 = time.time()
    while time.time() - t0 < timeout:
        title = await page.title()
        if "Just a moment" not in title and "請稍候" not in title and "请稍候" not in title:
            if not wait_sel or await page.query_selector(wait_sel):
                return await page.content()
        await asyncio.sleep(1)
    raise RuntimeError(f"Hết giờ chờ xác minh: {url}")


async def cmd_index(book):
    pw, page = await get_page()
    url = f"https://twkan.com/book/{book}/index.html"
    html = await load(page, url)
    (ROOT / "data" / "tw_index_debug.html").write_text(html, encoding="utf-8")
    links = await page.eval_on_selector_all("a", "els=>els.map(e=>[e.href,e.innerText.trim()])")
    chap = [(h, t) for h, t in links if f"/{book}/" in h and re.search(r"\d", h.rsplit('/', 1)[-1]) and "index" not in h]
    seen, out = set(), []
    for h, t in chap:
        if h not in seen:
            seen.add(h); out.append((h, t))
    p = ROOT / "data" / "tw_index.tsv"
    p.write_text("\n".join(f"{h}\t{t}" for h, t in out), encoding="utf-8")
    print(f"{len(out)} links -> {p}")
    await pw.stop()


def clean(text):
    lines = [l.strip().replace("\u3000", "") for l in text.splitlines()]
    bad = re.compile(r"twkan|台灣小說網|台湾小说网|本章未完|點擊下一頁|点击下一页|最新章節|加入書簽|上一章|下一章|目錄|目录")
    return [l for l in lines if l and not bad.search(l)]


async def cmd_fetch(book, slug, a, b):
    rows = [l.split("\t", 1) for l in (ROOT / "data" / "tw_index.tsv").read_text(encoding="utf-8").splitlines() if l]
    outdir = ROOT / "data" / "drafts" / slug / "cn"
    outdir.mkdir(parents=True, exist_ok=True)
    pw, page = await get_page()
    for n in range(a, b + 1):
        f = outdir / f"{n:04d}.txt"
        if f.exists():
            continue
        href, title = rows[n - 1]
        await load(page, href, wait_sel="#txtcontent0, .txtnav, #content, .content")
        body = await page.evaluate("""()=>{const e=document.querySelector('#txtcontent0')||document.querySelector('.txtnav')||document.querySelector('#content')||document.querySelector('.content');return e?e.innerText:''}""")
        lines = clean(body)
        if lines and title.replace(" ", "") in lines[0].replace(" ", ""):
            lines = lines[1:]
        f.write_text(title + "\n" + "\n".join(lines) + "\n", encoding="utf-8")
        print(n, len(lines), flush=True)
        await asyncio.sleep(1.5 + random.random())
    await pw.stop()


if __name__ == "__main__":
    c = sys.argv[1]
    if c == "index":
        asyncio.run(cmd_index(sys.argv[2]))
    else:
        bk, sl = sys.argv[2], sys.argv[3]
        a = int(sys.argv[4]) if len(sys.argv) > 4 else 1
        rows = (ROOT / "data" / "tw_index.tsv").read_text(encoding="utf-8").splitlines()
        b = int(sys.argv[5]) if len(sys.argv) > 5 else len(rows)
        asyncio.run(cmd_fetch(bk, sl, a, b))
