# Bằng chứng phần 6 — Quan sát

Lần thu bằng chứng ngày 16/12/2026 dùng dịch vụ thật trong Docker/WSL, không dùng
fixture mô hình, không chèn metric và không đổi ngưỡng cảnh báo. Đây là kết quả
từng mục CP6, chưa phải nghiệm thu toàn hệ thống.

## Kết quả

| Yêu cầu | Kết quả lần thu này | Bằng chứng |
|---|---|---|
| 6 container quan sát | Đang chạy healthy; đúng các image ghim trong Compose | `evidence/cp6-status.json` |
| Prometheus 10 target UP | **8/10**; LiteLLM thiếu key scrape, research-agent chưa được triển khai | `evidence/cp6-status.json` |
| Grafana ít nhất 12 panel có dữ liệu | **14/20**, truy vấn qua datasource của Grafana và dashboard đang được provisioning | `evidence/cp6-status.json` |
| Rule SLO | 5 alert được nạp; cấu hình, PromQL và các tình huống rule được kiểm tra | `evidence/cp6-configuration.txt` |
| Langfuse lưu trace/span | Đọc lại được trace `observability-smoke` và span từ backend thật | `evidence/cp6-langfuse-smoke.json` |
| Trace Agent/tool và LiteLLM | **Chưa xác minh**; chưa có API key LLM hợp lệ và key dịch vụ cần thiết | `evidence/cp6-status.json` |
| Dừng/bật pipeline | **Đạt**: ScrapeDown và PipelineStalled FIRING, sau đó target/nhịp bronze phục hồi và cả hai hết alert | `evidence/cp6-pipeline-recovery.json` |
| Sandbox và RBAC | Tính tổng 1..100 trả 5050, exit 0, runtime `runsc`; viewer đọc ERP nhận 403 | `evidence/cp6-application-probes.json` |
| Gold và tài nguyên | Manifest publish thật, RAM/CPU của từng container | `evidence/cp6-pipeline-publication.json`, `evidence/cp6-resources.json` |
| Ảnh giao diện | **Chưa có ảnh mới**: công cụ điều khiển trình duyệt lỗi/treo; không thay bằng ảnh dựng | Log/JSON hiện có không thay cho yêu cầu ảnh khi nộp bài |

Số panel trên là panel trả về ít nhất một giá trị số hữu hạn tại thời điểm đọc.
Giá trị 0 từ counter thật vẫn được tính; không có nghĩa mọi loại nghiệp vụ đã
được chạy. Chưa có lưu lượng LLM/A2A để chứng minh chi phí, token hoặc A2A.

## Phép thử pipeline thật

- Dừng pipeline lúc **19:50:55 +07:00**; ngưỡng `PipelineStalled` giữ nguyên **900 giây**.
- Ghi nhận cả `ScrapeDown` và `PipelineStalled` FIRING lúc **20:06:06**.
- Khởi động lại lúc **20:06:06**; hết cả hai alert lúc **20:06:26**.
- Hoàn tất kiểm target UP và nhịp bronze phục hồi lúc **20:06:46**.
- File evidence chứa diễn biến, ID container và SHA-256 rule trước thử nghiệm.
- Tải bronze ban đầu được gọi qua HTTP thật; Airflow scheduler cũng được bật.
  Đây là phép thử outage của pipeline, không phải kết quả CP3/CP7 mới.

Đã nạp bộ dữ liệu mẫu bằng seeder của nhóm. Gold đã publish từ CDC thật trước khi
thử outage: 200 khách hàng, 8 vùng, `gold_version=0`. Không chạy các biến thể cập
nhật hạn mức/xóa nguồn hay bộ chấp nhận 10 case.

## File lấy riêng từ main

Nguồn: commit `6da1a0d` trên `origin/main`. Không merge/pull toàn bộ main.
Chỉ lấy `.gitattributes`, Compose Data, DAG, generator/seeder/contract, khởi tạo
Postgres/S3/CDC, mã pipeline, embedding dev và script khởi tạo/chờ Data.
Không lấy TEAM, báo cáo hay evidence Data để ghi thành kết quả của người làm quan sát.

`compose.observability-targets.yaml` ghép Agent/MCP/pipeline/Qdrant thật vào mạng
quan sát, giữ Postgres/MinIO và volume đang có. Không cung cấp research-agent giả.
`scripts/build_observability_targets.py` build từ tar USTAR chỉ gồm source để
tránh lỗi đọc extended attributes trên NTFS và không đưa file env vào build context.

## Thu lại bằng chứng

Trong WSL, từ thư mục repo và sau khi các dependency/dịch vụ của nhóm đã sẵn sàng:

```bash
python3 scripts/build_observability_targets.py pipeline mcp agent-api sandbox-runner
python3 scripts/observability.py credentials
python3 scripts/observability.py smoke
python3 scripts/observability.py application-probes
python3 scripts/observability.py pipeline-alert-test
python3 scripts/observability.py verify
```

`pipeline-alert-test` cần pipeline UP, nhịp bronze thật đang tăng và không có alert
outage pipeline trước khi bắt đầu. Lệnh mất khoảng 16–20 phút, luôn thử khởi động
lại container trong `finally`; nếu không đạt chỉ ghi file failure, không ghi PASS.

Đối chiếu cấu hình ghép, không khởi động thêm dịch vụ:

```bash
docker compose --env-file .env --env-file .observability.env \
  -f docker-compose.data.yml -f compose.observability.yaml \
  -f docker-compose.agent.yml -f infra/litellm/compose.gateway.yaml \
  -f compose.observability-targets.yaml \
  --profile data --profile observability config --quiet
```

Không đổi/xóa volume Postgres đang có. `OBS_POSTGRES_VOLUME` phải trỏ tới volume
đang dùng; môi trường thu evidence dùng `postgres-data`. Việc khởi tạo schema/role
trên database đã có là bước tích hợp riêng, không được chạy lại bằng cách xóa volume.

## Còn chờ

1. Xác nhận cấp key đúng phạm vi cho Prometheus, Agent và MCP knowledge. Bộ duyệt
   tự động đã từ chối lệnh cấp key do cần xác nhận rõ người nhận/quyền truy cập;
   lần thu này không thực hiện lại hay dùng master key để thay thế scrape key.
2. Cấu hình `LLM_API_KEY` hợp lệ trong `.llm.env`, tạo lượt chat/tool thật và đọc
   lại trace Agent/tool/LiteLLM. Không gửi key vào chat hoặc Git.
3. Người phụ trách cung cấp research-agent thật để đạt target thứ 10 và lưu lượng A2A.
4. Chụp dashboard Grafana và trace Langfuse khi công cụ trình duyệt hoạt động.

Chỉ đặt `cp6_complete=true` khi đủ mọi điều kiện. Hiện giá trị vẫn là **false**.
