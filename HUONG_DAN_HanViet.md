# Hướng dẫn công cụ Hán-Việt (sinh glossary tự động)

Bộ công cụ phiên âm tên riêng tiếng Trung sang **âm Hán-Việt** nhất quán,
offline, không tốn API — dùng kèm quy trình dịch ChatGPT + `glossary.json`.

## 1. Thành phần

| File | Vai trò |
|------|---------|
| `data/hanviet/TudienThienChuu.tab` | Từ điển Thiều Chửu (CC0, 9897 chữ) — dữ liệu gốc |
| `app/hanviet.py` | Thư viện tra âm: `to_hanviet()`, `reading()` + `OVERRIDES` |
| `hanviet_tools.py` | Công cụ dòng lệnh: `convert` / `scan` / `merge` |
| `data/hanviet/hanviet_map.json` | Cache map `chữ → âm` (tự sinh lần chạy đầu) |
| `data/hanviet/proposals.{md,json}` | Đề xuất glossary (do `scan` tạo ra) |

## 2. Cách chạy

> Python ở máy này không nằm trong PATH. Nếu gõ `python` không được, dùng đường dẫn đầy đủ:
> `C:\Users\nghoa\AppData\Local\Programs\Python\Python312\python.exe`
> Nếu chữ Hán bị lỗi hiển thị trên terminal, đặt trước lệnh: `set PYTHONIOENCODING=utf-8`

### a) Phiên âm nhanh một chuỗi Hán

```bash
python hanviet_tools.py convert 吞天妖帝 莫凡
# 吞天妖帝   Thôn Thiên Yêu Đế
# 莫凡       Mạc Phàm
```

### b) Dò tên riêng trong một đợt chương CN → xuất đề xuất

```bash
python hanviet_tools.py scan --chapters 17-60 --min-count 3
```

- `--chapters 17-60` : khoảng chương cần quét (bỏ qua = quét tất cả).
- `--min-count 3`    : chỉ lấy cụm Hán xuất hiện ≥ 3 lần (mặc định 3).
- `--top 300`        : số ứng viên tối đa.

Kết quả (KHÔNG tự sửa glossary):
- `data/hanviet/proposals.md`  — bảng để **xem và XÓA dòng không muốn**.
- `data/hanviet/proposals.json` — sửa xong rồi mới merge.

### c) Gộp đề xuất đã duyệt vào glossary.json

```bash
python hanviet_tools.py merge data/hanviet/proposals.json
```

Tự sao lưu `glossary.json.bak` trước khi ghi. Chỉ thêm mục mới, không ghi đè mục đã có.

## 3. Quy trình khuyến nghị (mỗi đợt dịch)

1. `scan` đợt chương sắp dịch → mở `proposals.md`.
2. **Xóa** các dòng là từ thông dụng, không phải tên riêng (vd 妖怪, 什麼, 這些).
   Xóa luôn dòng tương ứng trong `proposals.json`.
3. `merge proposals.json` → tên riêng vào glossary.
4. Đưa chương CN cho ChatGPT dịch — tên riêng giờ đã nhất quán.
5. Chỉnh sửa lại chương trong app là glossary có hiệu lực (không cần restart).

## 4. Lưu ý

- **Không** dán cả từ điển vào prompt ChatGPT → chậm và loãng ngữ cảnh. Dùng như bộ tra cứu.
- Thiều Chửu lấy **âm đầu** làm âm chính; chữ đa âm đôi khi cần sửa tay.
  Sửa cố định trong `OVERRIDES` ở đầu `app/hanviet.py` (vd đã thêm 山→sơn, 錢→tiền).
- `scan` vẫn lọt vài từ thông dụng — đó là lý do có bước **duyệt tay** trước khi merge.
