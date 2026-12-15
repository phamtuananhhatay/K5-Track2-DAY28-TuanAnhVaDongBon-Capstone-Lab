# Phần 2 · Cổng AI

LiteLLM v1.111.0 chạy một worker, giới hạn 2 GiB, nghe tại `127.0.0.1:28108`. Trong Compose dùng `http://litellm:4000`. PostgreSQL 16 lưu chính sách, ngân sách và chi phí trong DB `litellm`. Cổng AI chỉ đảm nhiệm định tuyến. Agent vẫn phải kiểm quyền và chờ người duyệt trước khi gọi công cụ ghi. Từng MCP phải tự kiểm JWT và tham số.

## Chạy trên máy mới

Cần Python 3.11+, Docker Compose hỗ trợ `env_file.format: raw` (2.30+) và Make. Trên Windows có thể thay `make gateway-up` bằng `python infra/litellm/gateway.py up`, tương tự với `init`, `lab`, `lab-stop`, `verify`, `status` và `stop`. Không cần cài gói Python ngoài thư viện chuẩn.

### Kiểm thử độc lập, không cần API key

```sh
make gateway-test
make gateway-lab
make gateway-lab-stop
```

Lab có project `vin-day28-gateway-lab`, volume và thư mục `.work/gateway-lab/` riêng. Docker chạy LiteLLM và PostgreSQL thật. Một container Python mô phỏng chat, embedding, ba MCP và nơi nhận OTLP. Mỗi MCP đòi giá trị giả lập khác nhau để kiểm tra chuyển tiếp header. Lệnh lab chạy lại được, trả mã khác 0 khi kiểm tra lỗi. Lab dùng chung cổng 28108 với cấu hình thật, cần dừng một bên trước khi bật bên kia.

Kết quả lab chỉ xác minh tích hợp của gateway. Không dùng số liệu từ lab làm kết quả chấm CP1, CP4, CP6 hoặc thay cho 10 bài kiểm thử của hệ thống.

### Chạy với mô hình và dịch vụ thật

1. Chạy `make gateway-init` ở thư mục gốc. Script bổ sung giá trị ngẫu nhiên còn thiếu cho PostgreSQL và LiteLLM trong `.env`. Giữ nguyên file và volume khi khởi động lại.
2. Trong `.llm.env` đặt `LLM_MODEL` có tiền tố provider và `LLM_API_KEY` của nhóm. Xem [.llm.env.example](../.llm.env.example). Có thể chọn `openai/gpt-4o-mini` hoặc `openrouter/<tổ-chức>/<model>`. Mỗi dòng dùng dạng `TÊN=giá_trị` không có dấu nháy. Chỉ container LiteLLM nhận file này.
3. Chạy `make obs-init` nếu cần Langfuse. Gateway đọc `LANGFUSE_PUBLIC_KEY` và `LANGFUSE_SECRET_KEY` từ `.observability.env`. Giá trị đặt trong `.env` được ưu tiên. Khi thiếu cả hai, gateway tắt xuất OTLP. Mặc định `LANGFUSE_HOST=http://langfuse-web:3000`.
4. Chạy `make gateway-up`, sau đó `make obs-credentials` để cấp token riêng cho Prometheus. Khởi động lại gateway sau khi đổi cấu hình nhà cung cấp. Kiểm tra trạng thái bằng `make gateway-status`.
5. Khi nhóm đã khởi động các dịch vụ liên quan, chọn lệnh kiểm tra theo bảng dưới.

| Lệnh | Điều kiện | Phạm vi |
|---|---|---|
| `make gateway-agent-check` | Agent ở 28101, ba MCP, CRM có dữ liệu, mật khẩu analyst và viewer trong môi trường hoặc `.env` | Đăng nhập, liệt kê 8 tool, kiểm tra truy vấn CRM, ERP và phản hồi 403 của viewer. Không gọi LLM. |
| `make gateway-verify-local` | Embedding server ở `vllm-embedding:8000` trên mạng `models` | Hai lô embedding, quyền truy cập và metrics. Bỏ qua mô hình chat trả phí. |
| `make gateway-verify` | Có thêm tài khoản nhà cung cấp đang hoạt động | Kiểm tra chat và tool calling trước các bước của verify-local. Hai request chat có thể tính phí. |

Hai lệnh verify còn kiểm tra MCP khi có `GATEWAY_ANALYST_JWT` còn hiệu lực trong môi trường tiến trình. Nếu không có JWT, chạy gateway-agent-check để kiểm tra MCP thông qua đăng nhập. Không ghi JWT hay thông tin đăng nhập vào Git, log hay bằng chứng.

`make gateway-stop` chỉ dừng LiteLLM, giữ PostgreSQL cho các module khác. Để quay lại phiên bản trước, khôi phục cấu hình đã kiểm chứng qua Git rồi chạy lại `make gateway-up`. Giữ nguyên volume, salt và thông tin DB. Trước khi hạ phiên bản image có thay đổi schema cần kiểm tra tính tương thích của DB và bản sao lưu.

## Bàn giao cho các thành viên

| Module | Đường gọi hoặc tên Docker | Điều cần thống nhất |
|---|---|---|
| Agent | `POST /v1/chat/completions` | Model `llm`, hỗ trợ tool calling và tiếng Việt |
| Pipeline và MCP Knowledge | `POST /v1/embeddings` | Model `embed`, input dạng danh sách, 384 chiều mỗi vector |
| Mô hình | `http://vllm-embedding:8000/v1` | Mạng nội bộ `models`, served model `embed`, giá token 0 |
| MCP | `POST /mcp` | Ba server trên `agents-net`, Streamable HTTP |
| Quan sát | `GET /metrics/` | Dùng dấu gạch chéo cuối và token riêng |
| Langfuse | `langfuse-web:3000` | Cùng mạng `obs-net`, callback `langfuse_otel` |
| Platform | `postgres:5432` | Cùng mạng `core-net`, chưa publish cổng PostgreSQL |

Các cổng nội bộ 8000 là quy ước tích hợp đề xuất. Nếu nhóm chọn cổng khác, sửa [config.yaml](../infra/litellm/config.yaml) rồi chạy lại gateway-up. LiteLLM cần truy cập được cả ba hostname `mcp-data`, `mcp-knowledge`, `mcp-actions` ở đường dẫn `/mcp`. Trên host các cổng theo đề bài vẫn là 28112, 28113 và 28114.

### Khóa dành cho dịch vụ

| Tệp dưới `.work/gateway/` | Model | Ngân sách USD | MCP |
|---|---|---:|---|
| agent-api.env | llm | 1.00 | Cả 3 |
| research-agent.env | llm | 0.50 | knowledge |
| pipeline.env | embed | 0.10 | Không |
| mcp-knowledge.env | embed | 0.10 | Không |
| prometheus.token | Không gọi mô hình | — | Không |

Hai hạn mức embedding là lựa chọn của nhóm triển khai, chi phí embedding cục bộ được khai báo bằng 0. Ngân sách tích lũy theo khóa, không tự đặt lại khi khởi động. Sửa `POLICIES` trong [gateway.py](../infra/litellm/gateway.py) để điều chỉnh. Khi thêm dịch vụ vào Compose, chạy bước gateway-up trước khi tạo container tiêu thụ khóa. Mỗi dịch vụ chỉ nạp tệp tương ứng, ví dụ

```yaml
services:
  agent-api:
    env_file:
      - path: ./.work/gateway/agent-api.env
        required: false
```

Dùng `required: false` để Compose đọc được cấu hình khi chưa tạo khóa. Chỉ khởi động Agent sau khi gateway-up thành công. Tệp chứa biến `LITELLM_API_KEY`. Agent của Duy ưu tiên `AGENT_LITELLM_API_KEY` nếu đã cấu hình riêng. Để trống biến này để dùng tệp do gateway sinh. Các mạng chung theo mẫu `vin-day28_agents-net`, `vin-day28_core-net` và `vin-day28_obs-net`. Chat và embedding gửi `Authorization: Bearer <LITELLM_API_KEY>`.

### MCP

Theo [hướng dẫn LiteLLM MCP](https://docs.litellm.ai/docs/mcp_config_reference), khi mở phiên MCP, gửi khóa của dịch vụ qua `x-litellm-api-key`. Gắn JWT của người dùng hiện tại vào header riêng cho từng MCP mà dịch vụ được phép gọi.

```text
x-litellm-api-key: Bearer <virtual-key>
x-mcp-data-authorization: Bearer <JWT>
x-mcp-knowledge-authorization: Bearer <JWT>
x-mcp-actions-authorization: Bearer <JWT>
```

Research Agent chỉ gửi header cho `knowledge` kèm JWT vai trò research. Agent API ánh xạ tên đầy đủ như `data-read_crm` sang `read_crm` khi trả lời client. [verify.py](../infra/litellm/verify.py) minh họa initialize, tools/list và gọi công cụ chỉ đọc.

### Quan sát

[Cấu hình Prometheus](../observability/prometheus/prometheus.yml) đã khai báo `litellm:4000/metrics/`. Lệnh `make obs-credentials` lấy `LITELLM_METRICS_KEY` nếu đã đặt hoặc đọc `.work/gateway/prometheus.token`, rồi tạo tệp `/run/prometheus-secrets/litellm-token` qua bind mount. Nếu chưa có token, script đánh dấu chưa cấu hình. Chạy lại lệnh sau khi cấp hoặc thay khóa.

Khi chạy thật, kiểm tra target UP và trace LLM trong giao diện Langfuse. Việc đẩy OTLP tới đầu nhận mô phỏng chưa xác nhận Langfuse đã lập chỉ mục. Không ghi log token hay nội dung file môi trường. Với model lạ, kiểm tra giá trên LiteLLM trước khi dựa vào ngân sách. Dữ liệu chi phí có thể ghi trễ khoảng một phút.

### Tích hợp PostgreSQL

Khi chạy thật, `make gateway-up` nạp chồng [compose.gateway.yaml](../infra/litellm/compose.gateway.yaml) lên [docker-compose.models.yml](../docker-compose.models.yml) (tạo DB `litellm` qua [init-litellm-db.sh](../scripts/init-litellm-db.sh)); còn môi trường lab cô lập dùng [init.sql](../infra/litellm/init.sql) để tạo role và database riêng khi volume trống. Với PostgreSQL chung đã có dữ liệu, nhóm Platform cần đưa bước tạo role và DB vào migration nếu chưa có. Không xóa volume để chạy lại script. `make up` hiện chỉ dựng phần Cổng AI, cần ghép thêm các bước khác khi nhóm tích hợp toàn hệ thống.
