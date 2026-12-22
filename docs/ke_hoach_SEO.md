# Kế hoạch SEO & quảng bá Văn Mạch

Kiểm tra ngày 21/12/2026 trên https://doc.vanmach.bid, code và DB.

## 1. Hiện trạng

| Chỉ số | Giá trị |
|---|---|
| URL trong sitemap | 3.805 (1 trang chủ, 7 truyện, 3.797 chương) |
| Lượt xem của người (từ 20/12, ngày có bản ghi đầu tiên) | 19, trong đó 18 lượt từ cùng một IP Việt Nam |
| Lượt đến từ trang khác | 0 |
| Googlebot | 4 lần, chỉ vào 1 đường dẫn |

**Đã tốt:** trang `/truyen/...` render sẵn, có title/description/canonical riêng, JSON-LD, link chương trước/sau, URL tiếng Việt, redirect 301 từ link cũ, nén Brotli, phản hồi 0,2–0,4 giây.

## 2. Lỗi cần sửa

### Nghiêm trọng
1. **Trang chủ gần như trống với Google.** Nội dung do JS lấy từ `/api/books`, nhưng `robots.txt` chặn `/api/`. HTML gốc cũng không có link nào tới `/truyen/...`.
2. **Link trong trang đọc dùng dấu `#`** (`#/book/...`, `#/read/...`). Google bỏ phần sau `#`, nên mọi link độc giả chia sẻ đều tính là trang chủ. Facebook/Zalo cũng chỉ hiện thẻ xem trước của trang chủ.
3. **Ảnh bìa bị chặn.** `og:image` trỏ tới `/api/books/{id}/cover`: bị `robots.txt` chặn và còn mang header `noindex`.

### Trung bình
4. `http://doc.vanmach.bid` trả 200, không chuyển sang https.
5. `HEAD` tới trang truyện trả 405; một số công cụ kiểm tra link sẽ báo hỏng.
6. Mục lục Thôn Thiên Yêu Đế dồn 2.310 link vào một trang 454 KB.
7. Bìa quá nhỏ: Thôn Thiên Yêu Đế 120×150, đa số còn lại rộng 180–225 px. Thẻ chia sẻ lớn nên dùng ảnh 1200×630.
8. Mô tả truyện là câu mở đầu chương 1, chưa phải giới thiệu nội dung. Title chứa chữ Hán làm dài thêm.
9. Sitemap không có `lastmod`; Google bỏ qua `priority` và `changefreq`.
10. Thể loại chưa thống nhất: "玄幻魔法", "东方玄幻", một truyện bỏ trống. Chưa có trang thể loại.
11. Trang 404 trả JSON, không có link về trang chủ.
12. `vanmach.bid` là trang giới thiệu tiếng Anh, chưa nhắm tới độc giả Việt; `www.vanmach.bid` không phân giải được.

## 3. Rủi ro lớn hơn kỹ thuật

- **Bản quyền.** Đây là bản dịch phái sinh từ truyện Trung (hai truyện có nguồn Qidian). `DEPLOY.md` cũng khuyên không mở công khai. Chủ quyền có thể yêu cầu Google gỡ URL hoặc nhà cung cấp hạ tầng xử lý. Càng quảng bá, rủi ro càng tăng.
- **Trùng nội dung.** Tuổi Già Võ Thánh (391 chương) lấy từ dichtienghoa.net, một trang tiếng Việt. Nếu bản của mình gần giống, Google thường chỉ hiện một bản.
- **Dịch máy hàng loạt.** Chính sách spam của Google nêu cả nội dung biến đổi tự động, gồm dịch, khi tạo hàng loạt mà ít giá trị cho người đọc.

**Hướng đề xuất:** quảng bá mạnh truyện có phép hoặc sáng tác riêng. Truyện chưa rõ quyền thì để `noindex` hoặc chấp nhận rủi ro có ý thức, và có trang liên hệ/gỡ bài hoạt động thật.

## 4. Lộ trình

### Tuần 1: sửa nền
- [ ] Render sẵn danh sách truyện và chương mới trên trang chủ, link thẳng `/truyen/...`.
- [ ] Đổi link `#/book`, `#/read` sang `/truyen/...`; link `#` cũ tự chuyển sang URL mới.
- [ ] Đưa bìa ra `/bia/{id}.jpg`, ngoài `/api/`.
- [ ] Bật "Always Use HTTPS" trên Cloudflare; hỗ trợ `HEAD`; trang 404 dạng HTML.
- [ ] Xác minh tên miền trong Google Search Console và Bing Webmaster Tools, gửi sitemap.
- [ ] Quyết định truyện nào được index (mục 3).

### Tuần 2–3: trang truyện
- [ ] Viết tay giới thiệu 150–300 từ cho từng truyện: bối cảnh, nhân vật chính, điểm hấp dẫn, tiến độ dịch.
- [ ] Title theo mẫu `Thôn Thiên Yêu Đế - Đọc truyện chương mới nhất | Văn Mạch`; tên Hán để ở phần thông tin.
- [ ] Chia mục lục 100 chương/trang, mỗi trang có canonical riêng.
- [ ] Trang thể loại, chỉ mở khi có từ 3 truyện.
- [ ] Bìa mới 600×800 và ảnh chia sẻ 1200×630.
- [ ] `lastmod` thật trong sitemap; JSON-LD `BreadcrumbList`.

### Tuần 4 trở đi: nội dung riêng
Đây là phần các trang đăng lại không có. Tận dụng `glossary.json`:
- [ ] Bảng cảnh giới, nhân vật, thế lực của từng truyện.
- [ ] Bài giải thích thuật ngữ Hán–Việt trong truyện tu tiên.
- [ ] Bài gợi ý, ví dụ "Truyện nhân vật chính là yêu thú", dẫn về trang truyện.

Nhịp vừa sức: 1 bài/tuần, viết hoặc biên tập kỹ bằng tay.

## 5. Từ khóa

| Nhóm | Ví dụ | Trang đích |
|---|---|---|
| Tên truyện | thôn thiên yêu đế; tên + "chương mới nhất" | Trang truyện |
| Tên truyện + chương | thôn thiên yêu đế chương 2311 | Trang chương |
| Tình tiết | truyện trọng sinh thành cóc, trọng sinh thành mèo đen | Trang truyện, bài gợi ý |
| Thuật ngữ | cảnh giới tu luyện trong [tên truyện] | Bảng cảnh giới |

Chưa đo lượng tìm kiếm. Kiểm tra bằng Google Keyword Planner trước khi viết. Tránh nhắm "đọc truyện", "truyện tiên hiệp" lúc này vì tên miền còn quá mới.

## 6. Quảng bá

Chỉ bắt đầu sau khi xong tuần 1, vì hiện link chia sẻ đều về trang chủ.

1. **Fanpage Facebook:** 3 bài/tuần gồm chương mới, thẻ nhân vật, giải nghĩa thuật ngữ.
2. **Nhóm đọc truyện:** tham gia thảo luận trước, xin phép quản trị rồi mới đăng link.
3. **TikTok/Reels:** 2 video 30–45 giây mỗi tuần, tóm tắt tình tiết mở đầu.
4. **Discord hoặc Telegram:** báo chương mới, nhận góp ý lỗi dịch, giữ độc giả quay lại.

Không mua backlink, không rải link hàng loạt, không dùng tài khoản ảo.

## 7. Đo lường

| Chỉ số | Nguồn | Nhịp |
|---|---|---|
| Số trang được index, lý do bị loại | Search Console | Hằng tuần |
| Lượt hiển thị, lượt nhấp theo truy vấn | Search Console | Hằng tuần |
| Người đọc, nguồn giới thiệu | `/admin` | Hằng tuần |
| Yêu cầu gỡ bài, thao tác thủ công | Search Console, email | Ngay khi có |

- **Sau 2 tuần:** trang chủ và các trang truyện đã chọn được index. Nếu chưa, dùng URL Inspection để tìm nguyên nhân.
- **Sau 6 tuần:** xem truyện nào có lượt hiển thị rồi dồn nội dung vào 1–2 truyện đó.
- **Sau 12 tuần:** bỏ kênh quảng bá không mang lại độc giả quay lại.
