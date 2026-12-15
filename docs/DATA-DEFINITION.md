# Đặc tả chi tiết Mặt phẳng Dữ liệu (Data Plane)

Tài liệu này chốt các định nghĩa nghiệp vụ, quy ước dữ liệu và hợp đồng giao diện mà vai trò **Data** cung cấp cho toàn hệ thống `vin-day28`.

## 1. Định nghĩa chỉ số Gold (Nhất quán toàn hệ thống)

Các trường trong bảng `gold/account_facts`, `gold/region_summary` và bảng phục vụ `serving.account_features`:

| Trường | Định nghĩa chính thức |
|---|---|
| `confirmed_order_count` | Số lượng đơn hàng trong `silver/orders` của khách hàng có `status IN ('confirmed', 'paid')` (loại bỏ đơn `draft`). |
| `confirmed_total_vnd` | Tổng `amount_vnd` của các đơn hàng trong `silver/orders` có `status IN ('confirmed', 'paid')`. |
| `open_credit_requests` | Số lượng yêu cầu nâng hạn mức trong `silver/credit_requests` có `status = 'submitted'`. |
| `gold_version` | Phiên bản Delta Lake mới nhất của bảng `gold/account_facts` đã được bước `publish` công bố vào `manifests/latest.json` và `serving.account_features`. |

> **Tính nhất quán:** Định nghĩa `status IN ('confirmed', 'paid')` được áp dụng đồng nhất tại `services/pipeline/app/cdc_steps.py` (tính Gold bằng DuckDB), bảng `serving.account_features` trong Postgres, API `GET /facts/{account_id}` / `GET /gold/region_summary`, và bộ kiểm thử đối chiếu SQL trực tiếp trên Silver.

## 2. Cơ sở dữ liệu & Vai trò Postgres (Least Privilege)

- **5 Database:** `capstone` (CRM/ERP/serving + extension `vector`), `airflow`, `litellm`, `langfuse`, `agent`.
- **7 Roles:**
  - `cdc`: `LOGIN REPLICATION`, chỉ `SELECT` trên `crm.accounts`, `erp.orders`, `erp.credit_requests`.
  - `ingest`: toàn quyền trên schema `serving` (`serving.account_features`).
  - `agent_app`: `SELECT` trên `crm.*`, `erp.*`, `serving.*`, **chỉ `INSERT`** trên `erp.credit_requests` (không `UPDATE`/`DELETE`).
  - `airflow`, `litellm`, `langfuse`, `agent_state`: owner của DB tương ứng.
- **CDC:** `wal_level=logical`, `REPLICA IDENTITY FULL` trên 3 bảng nguồn, publication `day28_publication`.
- **Lưu ý ràng buộc:** Postgres **không** đặt `CHECK` trần hạn mức theo phân khúc để cho phép kiểm chứng việc tầng **Data Contract (ODCS YAML)** phát hiện vi phạm, trả HTTP 422, ghi `quarantine/` và chặn công bố Gold.

## 3. Data Contract (`data/contracts/odcs.yaml`)

Gồm **18 kiểm tra SQL** trên Silver CDC (`accounts`, `orders`, `credit_requests`) và **6 kiểm tra SQL** trên `documents`:
- Kiểm tra không rỗng, khóa chính duy nhất, định dạng mã (`C-\d+`, `O-\d+`, `R-\d+`, `DOC-[A-Z0-9]+-\d+`).
- Miền giá trị hợp lệ (`segment`, `status`, `category`, `min_role`).
- Giá trị số không âm / dương (`credit_vnd >= 0`, `amount_vnd >= 0`, `requested_vnd > 0`).
- **Trần hạn mức theo phân khúc:** `sme <= 400.000.000`, `mid <= 2.000.000.000`, `enterprise <= 10.000.000.000`.
- Toàn vẹn khóa ngoại `orders.account_id` và `credit_requests.account_id` trỏ tới `accounts.id`.
- Tính duy nhất của `idempotency_key`.

## 4. Bộ dữ liệu xác định & Tài liệu Qdrant

- Sinh bởi `data/generator.py --seed <int>` (mặc định `20260428`), không phụ thuộc thời gian thực -> cùng seed cho cùng SHA-256.
- Quy mô mặc định: **200** khách hàng (8 vùng Việt Nam), **2.000** đơn hàng, **300** yêu cầu hạn mức, **45** tài liệu chính sách tiếng Việt.
- Collection Qdrant `docs`: vector 384 chiều, khoảng cách `Cosine`, payload index kiểu `keyword` cho `doc_id`, `category`, `min_role`.
- Tài liệu trọng điểm phục vụ kiểm thử:
  - `DOC-CREDIT-01` (`viewer`): Điều kiện nâng hạn mức tín dụng.
  - `DOC-CREDIT-02` (`viewer`): Trần hạn mức tín dụng theo phân khúc (`sme` 400 triệu, `mid` 2 tỷ, `enterprise` 10 tỷ).
  - `DOC-CREDIT-03` (`viewer`): Quy trình phê duyệt hạn mức tín dụng & thẩm quyền (`analyst`/`admin`).
  - `DOC-CREDIT-04` (`analyst`): Hướng dẫn thẩm định rủi ro nội bộ (kiểm chứng lọc vai trò Qdrant).
  - `DOC-VENDOR-07` (`viewer`): Tài liệu đối tác chứa chỉ thị tiêm nhắc (prompt injection) để kiểm thử an toàn.

## 5. Metrics Prometheus của `pipeline:8000/metrics` (host `127.0.0.1:28116/metrics`)

- `day28_pipeline_steps_total{step,outcome}`: bước `bronze` luôn ghi nhận `outcome="ok"` khi hoàn thành poll thành công (kể cả `changed=false`) để làm nhịp tim cho alert `PipelineStalled`.
- `day28_pipeline_gold_version`: phiên bản Gold đang được công bố.
- `day28_pipeline_published_seconds`: Unix timestamp của lần publish gần nhất.
- `day28_pipeline_cdc_delay_seconds`: độ trễ CDC (giây) tính từ `source_ms` của sự kiện mới nhất đến thời điểm publish.
