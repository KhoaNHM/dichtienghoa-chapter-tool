# Văn Mạch — crawl, dịch & đọc truyện (FastAPI + SQLite)

## Chạy
- Python KHÔNG có trong PATH (`python` là stub của Microsoft Store). Luôn dùng:
  `C:\Users\nghoa\AppData\Local\Programs\Python\Python312\python.exe`
- Web app: `<python> web_app.py` → http://127.0.0.1:8765 (`run_dev.py` = hot-reload).
- Console là cp1252: output tiếng Việt/Trung phải ghi ra file UTF-8, đừng print.
- Model local: deepseek-r1:8b qua Ollama.
- Tốc độ crawl: env `NOVEL_CONCURRENCY` (mặc định 5) + `NOVEL_MIN_DELAY` (giây giữa request cùng host, mặc định 0.4). Changjin: 1 chương ≈ 3 request; 10/0.15 ≈ 1.9 ch/s, 16/0.1 ≈ 3.1 ch/s.

## Cấu trúc
- `app/` — `main.py` (FastAPI), `crawler.py`, `sources.py` (adapter nguồn, vd. Changjin), `db.py`/`models.py` (SQLite `data/novel_editor.sqlite3`), `editing.py` (AI edit), `hanviet.py`, `spa.py`/`browser.py` (Playwright).
- `web/index.html` (UI chính), `web/reader.html`.
- `hanviet_tools.py` — `convert` / `scan` (đề xuất tên riêng, không tự sửa) / `merge` (gộp vào glossary, có backup).
- `nd_fetch.py` — tải truyện qua thư viện novel-downloader (~85 site TQ, async) → ghi ra định dạng `truyen_CN_*`. `--list-sites` để xem site hỗ trợ. Không có changjin.
- `glossary.json` — nguồn chuẩn cho tên riêng & thuật ngữ.

## Dịch 《吞天妖帝》 (Thôn Thiên Yêu Đế)
- Bản CN: `truyen_CN_ThonThienYeuDe/NNNN_第N章<tiêu đề>.txt`
- Bản VI: `truyen_VI_ThonThienYeuDe/NNNN_<Tieu_De_Khong_Dau>.txt`
- Chương tiếp theo = số chương VI lớn nhất + 1.
- Theo `huong_dan_dich_ThonThienYeuDe.md` + `glossary.json`. Giữ từ vựng Hán-Việt đặc trưng, chỉ làm mượt câu — không "thuần Việt hoá" quá mức.
- Gặp tên riêng mới: đề xuất bổ sung glossary, không tự ý đổi tên đã chốt.
- **Quy trình bắt buộc cho mỗi chương:**
  1. Kiểm tra VI cuối cùng + file chương sắp dịch có tồn tại chưa (không ghi đè).
  2. Đọc TOÀN BỘ chương CN; nếu CN bị cắt giữa chừng / có chữ "手打中" / "內容不完整" / đoạn VIP → KHÔNG dịch, báo người dùng để tải lại.
  3. Dịch bám sát từng đoạn của bản gốc: không thêm câu, không bỏ đoạn, không đổi thứ tự sự kiện, không tự sáng tác hội thoại. Nếu không chắc, ghi chú thay vì bịa.
  4. Bỏ lời tác giả / quảng cáo / lời nhắc đọc (cuối hoặc giữa chương).
  5. Sau khi ghi file: đọc lại file (dòng đầu, đoạn cuối) và so số đoạn với CN; quét tìm chữ Hán, dấu hiệu quảng cáo ("退出閱讀模式", "番茄", "加更", "催更", "禮物").
  6. Chỉ đăng DB (`reg.py N M`) sau khi bước 5 đạt.
- Tên riêng: mục 'Đạo' (Nhân Đạo, Thiên Đạo, Tiên Đạo, đại đạo, thiên địa…) giữ Hán-Việt, không dịch nghĩa.
- Quy tắc xưng hô / phong cách: giữ nguyên như chương trước; đối chiếu `_glossary.md` trong thư mục VI.

## Lưu ý
- DB chép từ máy khác: đường dẫn trong DB (.txt) có thể không khớp file local (.docx).
- Trang phân trang SPA của dichtienghoa dùng `?page=N`.
- `data/` bị gitignore — đừng xoá DB; luôn backup trước khi migrate.
