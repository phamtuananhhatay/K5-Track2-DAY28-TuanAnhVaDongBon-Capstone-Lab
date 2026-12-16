# Phần 6 — Quan sát (CP6)

Đã chuẩn bị cấu hình 6 container: Prometheus, Grafana, Langfuse web/worker,
ClickHouse và Redis. Có thể chạy riêng Prometheus + Grafana trước khi các thành
viên khác hoàn thành. Langfuse dùng Postgres và MinIO chung của nhóm.

## File và trách nhiệm

| File | Nội dung |
|---|---|
| `compose.observability.yaml` ở gốc repo | 6 service, image ghim theo đề, giới hạn RAM, healthcheck, volume và network |
| `compose.observability-core.yaml`, `observability/postgres/bootstrap.sql` | Dependency Postgres/MinIO, tạo DB/role lặp lại an toàn |
| `observability/prometheus/prometheus.yml` | 10 target, scrape mỗi 10 giây, đường dẫn và xác thực |
| `observability/prometheus/rules/slo.yaml` | 3 recording rule và 5 alert |
| `observability/grafana/provisioning/` | Tự khai báo datasource và nạp dashboard |
| `observability/grafana/dashboards/day28.json` | 20 panel |
| `scripts/observability.py` | Sinh env, chuẩn bị credential, kiểm tra, chạy và dừng |
| `scripts/observability_probe.py` | Đọc trạng thái thật và xác minh Langfuse đã lưu trace probe |
| `tests/observability/` | Kiểm tra cấu trúc và các tình huống SLO bằng promtool |

## Chạy Prometheus + Grafana trước

Từ thư mục gốc repo, sau khi đã cài Docker Desktop và Python 3.11+:

```powershell
python scripts/observability.py init
python scripts/observability.py up
python scripts/observability.py status
```

Lệnh `init` sinh `.observability.env` với mật khẩu ngẫu nhiên và các file token
trong `.work/observability/secrets/`. Chạy lại giữ nguyên env. Mở file env bằng
editor để lấy tài khoản; script không in giá trị bí mật. Các file này đã được
gitignore; không đưa nội dung vào evidence.

- Grafana: <http://localhost:28105>, user mặc định `admin`, mật khẩu ở `GRAFANA_ADMIN_PASSWORD`.
- Dashboard: <http://localhost:28105/d/day28-observability>.
- Prometheus: <http://localhost:28106>, xem `/targets` và `/alerts`.

Profile `metrics` chỉ khởi động 2 container. Các target chưa có service/token sẽ
DOWN và panel ứng dụng có thể `No data`; đó là trạng thái tích hợp chưa hoàn tất.
Không có dữ liệu giả để làm panel hiện số. Prometheus tự scrape được chính nó.

Các mục tiêu Makefile tương đương: `make obs-init`, `make obs-up`,
`make obs-up-full`, `make obs-status`, `make obs-stop`, `make obs-validate`,
`make obs-credentials`. Makefile cũng có nhóm `gateway-*`; `make up` hiện chỉ
dựng Gateway. Người tích hợp bổ sung các mục tiêu toàn lab (`make test`, ...).

## Làm tiếp Langfuse ngay khi chưa có hạ tầng Data

Có thể dựng hai dependency dùng chung là Postgres và MinIO, rồi bật đủ 6 container
quan sát bằng một lệnh trong WSL:

```bash
python3 scripts/observability.py up --full --with-dependencies
```

Hoặc `make obs-up-local PYTHON=python3`. Lệnh này:

1. Bổ sung credential còn thiếu vào `.env` và `.observability.env`, giữ nguyên giá
   trị không rỗng. Có thể chạy riêng bước này bằng `python3 scripts/observability.py prepare`.
2. Dùng Postgres của `docker-compose.models.yml`, bổ sung MinIO qua `compose.observability-core.yaml`.
3. Tạo DB/role `langfuse` và `agent`/`agent_state` nếu chưa có; không xóa DB hoặc đổi
   mật khẩu role đang tồn tại. Nếu role đã có, cần dùng mật khẩu đúng của hạ tầng đó.
4. Tạo các bucket `lake`, `artifacts`, `langfuse` nếu chưa có, rồi bật 6 service quan sát.
5. Reload rule Prometheus để áp dụng thay đổi ngay cả khi container không bị tạo lại.

Đây là **6 container quan sát + 2 dependency dùng chung**; bước khởi tạo DB là một
container chạy một lần rồi xóa. Không tự khởi động Gateway, Agent, MCP, pipeline
hoặc research-agent. Không tự điền API key mô hình; `.llm.env` được tạo mẫu nếu thiếu.

MinIO mặc định dùng mirror `dappros/minio:RELEASE.2025-09-07T16-13-09Z` vì tag chính
thức tương ứng không còn pull được từ Quay khi kiểm tra. Mirror công bố giữ nguyên
binary upstream; xem [thông tin image](https://hub.docker.com/r/dappros/minio).
Có thể thay `MINIO_IMAGE` bằng image S3-compatible đã kiểm chứng của nhóm. Biến
`OBS_POSTGRES_IMAGE` cho phép dùng image Postgres 16/pgvector ghim phiên bản đã có;
mặc định vẫn là `pgvector/pgvector:pg16`. Lần chạy cục bộ này chọn image đã cache
`pgvector/pgvector:0.8.7-pg16` để tránh tải lại. `OBS_POSTGRES_VOLUME` mặc định
`pg_data` khớp Compose model-serving. Lần chạy hiện tại giữ `postgres-data` từ
cấu hình Gateway cũ; không đổi biến này khi đã có dữ liệu trong volume đó.

Nếu nhóm đã có Postgres/MinIO đang chạy, điền các kết nối hiện có và dùng
`up --full` như phần dưới, không cần tạo dependency mới. Không chạy đồng thời
Compose model-serving để quản lý một Postgres khác tên volume.

### Kiểm tra và lưu bằng chứng thật

```bash
python3 scripts/observability.py verify
python3 scripts/observability.py smoke
python3 scripts/observability.py alert-test
```

`verify` ghi `evidence/cp6-status.json`: target UP/DOWN, số panel có dữ liệu, rule và
trace thật có hay chưa. Thiếu service được ghi rõ, không thay bằng dữ liệu mẫu.
Việc chưa thử tắt/bật pipeline luôn được ghi là chưa kiểm chứng.

`evidence/cp6-prerequisites.json` ghi lần kiểm tra thật đăng nhập Postgres bằng hai
role và danh sách bucket MinIO. Các file evidence là ảnh chụp trạng thái tại thời
điểm kiểm tra, không phải cam kết CP6 đã đạt hoặc các dịch vụ luôn đang chạy.

`smoke` gửi trace **`observability-smoke`** và span `INFRA:ingestion-probe` vào
Langfuse thật, sau đó đọc lại để xác minh đã lưu. Kết quả ghi vào
`evidence/cp6-langfuse-smoke.json` **chỉ khi xác minh thành công**. Đây là phép thử
hạ tầng; không thay thế trace `agent-chat`, tool span hoặc trace LiteLLM của CP6.

`alert-test` chỉ kiểm tra phần quan sát: tạm làm lỗi endpoint **tự scrape của
Prometheus**, chờ `ScrapeDown` FIRING thật rồi khôi phục và kiểm tra cảnh báo hết.
Script luôn khôi phục file cấu hình trong `finally`, kể cả khi timeout hoặc nhận
Ctrl+C; backup ở `.work/observability/prometheus-before-alert-test.yml`. Kết quả
chỉ ghi vào `evidence/cp6-scrape-recovery.json` sau khi cả kích hoạt và phục hồi
đều được xác minh. Không dừng Agent, MCP, pipeline hoặc service của thành viên khác.
Phép thử này không thay thế bài tắt/bật pipeline khi nhóm tích hợp toàn hệ thống.

## Ranh giới bàn giao phần 6

Người phụ trách quan sát bàn giao 6 container healthy, cấu hình 10 scrape target,
rule SLO/alert đã kiểm tra, datasource/dashboard, Langfuse lưu được trace/span,
các lệnh khởi động/kiểm tra và evidence thật. Không cần mua API key hoặc triển
khai lại Agent, Gateway, MCP, pipeline hay research-agent để bàn giao phần này.

Khi các thành viên bật dịch vụ thật, họ cần nối `obs-net`, xuất đúng metrics và
cấp credential để kiểm tra tiếp 10/10 target, >=12 panel có dữ liệu, trace Agent/tool/
LiteLLM và cảnh báo pipeline. Các mục đó là kiểm thử tích hợp CP6, phải ghi là
chưa kiểm chứng khi service tương ứng chưa sẵn sàng.

## Thỏa thuận cần gửi cho nhóm ngay

Tên và cổng dưới đây là **giao diện tích hợp bên trong container**; người phụ trách
từng service cần xác nhận khi triển khai. Nếu nhóm chọn cổng khác, sửa `prometheus.yml` tương ứng.
Cổng host `281xx` không phải cổng Prometheus dùng để scrape.

| Job | Target nội bộ | Path | Credential |
|---|---|---|---|
| agent-api | `agent-api:8000` | `/metrics` | JWT |
| litellm | `litellm:4000` | `/metrics/` | LiteLLM key |
| mcp-data | `mcp-data:8000` | `/metrics` | JWT |
| mcp-knowledge | `mcp-knowledge:8000` | `/metrics` | JWT |
| mcp-actions | `mcp-actions:8000` | `/metrics` | JWT |
| pipeline | `pipeline:8000` | `/metrics` | `PIPELINE_TOKEN` |
| research-agent | `research-agent:8000` | `/metrics` | `A2A_TOKEN` nếu endpoint cần auth |
| sandbox-runner | `sandbox-runner:8000` | `/metrics` | `SANDBOX_TOKEN` |
| qdrant | `qdrant:6333` | `/metrics` | header `api-key` |
| prometheus | `localhost:9090` | `/metrics` | Không |

Mỗi exporter cần tham gia network `obs-net` của project `vin-day28`, thực tế là
`vin-day28_obs-net`. Khi ghép Compose, thêm `obs-net` vào danh sách network hiện
có của từng exporter, giữ lại các network mà dịch vụ đang cần. Prometheus không
cần tham gia `sandbox-net`; sandbox-runner xuất metrics qua `obs-net` còn container
Python tạm vẫn dùng `network_mode: none`.

### Xác thực scrape

Đặt credential chung do chủ service cung cấp vào `.env` hoặc `.observability.env`:

- `JWT_SECRET`: script ký JWT HS256, `iss=vin-day28`, `sub=prometheus`, `role=admin`,
  có `iat/exp`, hạn 24 giờ. Hoặc cung cấp `OBS_METRICS_JWT` đã được phía auth cấp.
  Chủ Agent/MCP cần cho phép danh tính này truy cập `/metrics`; token này chỉ dùng
  cho việc scrape trong cấu hình này.
- `LITELLM_METRICS_KEY`: key được phép đọc metrics; nếu trống, tự dùng key được
  Gateway cấp ở `.work/gateway/prometheus.token`. Không dùng master key để scrape.
  Chạy lại `obs-credentials` nếu Gateway cấp key sau khi Prometheus đã khởi động.
- `PIPELINE_TOKEN`, `SANDBOX_TOKEN`, `A2A_TOKEN`, `QDRANT_API_KEY`: khớp với service.

```powershell
python scripts/observability.py credentials
```

Chạy lại sau khi đổi token hoặc trước khi JWT hết hạn; Prometheus đọc credential
từ file ở các lần scrape tiếp theo. Token thiếu được ghi là `unconfigured`, nên
target cần xác thực sẽ thất bại rõ ràng. Cập nhật lại credential nếu phía auth
đổi issuer/role hoặc cơ chế bảo vệ `/metrics`.

### Hợp đồng metrics cho người viết service

| Service | Metrics/label cần xuất |
|---|---|
| agent-api | `day28_agent_chats_total{outcome="ok\|error"}`, histogram `day28_agent_chat_seconds`, `day28_agent_tool_denied_total{tool,role}` |
| agent-api (bổ sung cho panel tool) | `day28_agent_tool_calls_total{tool,outcome}` |
| pipeline | `day28_pipeline_steps_total{step,outcome="ok\|error\|failed"}`, `day28_pipeline_gold_version`, `day28_pipeline_published_seconds`, `day28_pipeline_cdc_delay_seconds` |
| sandbox-runner | `day28_sandbox_runs_total{outcome="ok\|error\|timeout"}` |
| research-agent | `day28_a2a_tasks_total{outcome}` |
| LiteLLM | Bật callback `prometheus`; xuất histogram latency, counter spend/input/output tokens |

Agent hiện xuất thêm `day28_agent_tool_calls_total{tool,outcome}` cho các lần
thực thi thật, gồm thành công, lỗi, bị backend từ chối và sandbox timeout. Yêu cầu
ghi đang chờ duyệt không làm tăng counter thực thi; chỉ tăng sau khi duyệt và gọi
MCP. Các metric không chứa đối số tool, mật khẩu hay định danh người dùng.

Các chuỗi có dấu `|` trong bảng biểu thị các giá trị được phép, không phải một
giá trị label chứa dấu `|`. Một `/chat` được xử lý hợp lệ, kể cả tạm dừng chờ duyệt
hoặc từ chối công cụ đúng phân quyền, tính `outcome="ok"`; lỗi xử lý tính `error`.
Đếm mỗi lượt đúng một lần, đo thời gian xử lý HTTP, không cộng thời gian người
dùng đang cân nhắc duyệt. Nên đặt bucket histogram có mốc `20` giây và các mốc
cao hơn như `30`, `60`, `120` để đo p95 theo SLO.

`step="bronze",outcome="ok"` phải tăng sau mỗi lần poll Kafka thành công,
**kể cả `changed=false`**. Contract HTTP 422 phải tăng `outcome="failed"`.
Các gauge Gold phải phản ánh phiên bản đã **publish**, không phải bản đang xây.
Histogram phải xuất `_bucket`, `_count`, `_sum`. Khởi tạo label counter đã biết
ở 0 để biểu đồ có baseline. Không đặt prompt, token, mã khách hoặc user ID vào label.

LiteLLM cần thêm vào cấu hình do người Gateway quản lý:

```yaml
litellm_settings:
  callbacks:
    - prometheus
```

Giữ callback trace hiện có khi hợp nhất danh sách này. Metric token dùng hậu tố
`_total`; p95 dùng `litellm_request_total_latency_metric_bucket`. Panel chi phí là
số cộng dồn exporter, có thể reset khi restart; tổng chi phí báo cáo cần đối chiếu
Langfuse hoặc nhà cung cấp.

## SLO và cảnh báo

| Alert | Điều kiện |
|---|---|
| `AgentAvailabilityLow` | Thành công <99% trong 1 giờ và ít nhất 10 chat; duy trì 1 phút |
| `AgentLatencyHigh` | p95 >20 giây trong 5 phút và ít nhất 5 chat; duy trì 1 phút |
| `PipelineStalled` | Không có nhịp bronze thành công, duy trì 15 phút; kiểm tốc độ trong cửa sổ 1 phút |
| `PipelineErrors` | Có bước `error/failed` trong 10 phút gần nhất |
| `ScrapeDown` | Target `up == 0` liên tục 1 phút |

`PipelineStalled` phát sau khoảng 15–16 phút không có nhịp; có khoảng chờ ban đầu
khi chưa có metric. Không chat thì availability không có giá trị và hai alert
Agent không kích hoạt. Panel thời gian từ publish cuối chỉ cung cấp thông tin;
Gold không đổi khi nguồn không đổi vẫn là bình thường. Alert được xem trên
Prometheus/Grafana; chưa cấu hình gửi thông báo ra ngoài hoặc thêm Alertmanager.

## Bật đủ 6 container khi hạ tầng chung sẵn sàng

Người hạ tầng cần chuẩn bị trước:

1. Postgres `postgres:5432` trên `vin-day28_core-net`, database `langfuse` và user
   `langfuse` có quyền tạo/migrate schema trong database riêng đó.
2. MinIO `minio:9000` trên cùng network, bucket `langfuse` và key có quyền bucket đó.
   Cổng S3 host là `28103`, console `28104`.
3. Điền `.observability.env`: `LANGFUSE_DATABASE_URL` (mật khẩu URL-encode),
   `LANGFUSE_S3_ACCESS_KEY_ID`, `LANGFUSE_S3_SECRET_ACCESS_KEY`. Lệnh init có thể
   điền từ `.env` nếu các giá trị chung đã có lúc khởi tạo; nếu thêm sau thì tự
   cập nhật ba biến này. Không tự sinh mật khẩu thay thế cho dịch vụ của người khác.

```powershell
python scripts/observability.py up --full
```

Langfuse: <http://localhost:28109>, email/mật khẩu ở `LANGFUSE_INIT_USER_EMAIL` /
`LANGFUSE_INIT_USER_PASSWORD`. Org/project và API key khởi tạo qua env. Đổi env
không tự đổi mật khẩu hoặc key đã lưu trong database; dùng giao diện quản trị để
đổi các giá trị đã khởi tạo.

Gửi riêng cho người làm Agent/Gateway (không commit key) các biến SDK:

```text
LANGFUSE_HOST=http://langfuse-web:3000
LANGFUSE_BASE_URL=http://langfuse-web:3000
LANGFUSE_PUBLIC_KEY=<lấy từ env cục bộ>
LANGFUSE_SECRET_KEY=<lấy từ env cục bộ>
```

`LANGFUSE_HOST` hoặc `LANGFUSE_BASE_URL` tùy phiên bản SDK/callback mà họ dùng.
Service gửi trace phải truy cập được `langfuse-web` qua `obs-net`. Người viết
agent tạo trace `agent-chat`, session ID `<user>:<thread>` và span từng tool;
người Gateway bật callback Langfuse tương ứng phiên bản LiteLLM. Cấu hình container
không tự tạo được các span ứng dụng này.

Base Compose hiện tại của nhóm là `docker-compose.models.yml`. Có thể kiểm tra
cấu hình ghép với dependency và phần quan sát bằng lệnh sau; khởi động bằng
`obs-up-local` để chỉ bật những service cần thiết:

```powershell
docker compose --env-file .env --env-file .observability.env -f docker-compose.models.yml -f compose.observability-core.yaml -f compose.observability.yaml --profile observability config --quiet
```

Các đường dẫn bind mount được tính từ thư mục gốc repo. Người tích hợp thêm
`depends_on` Postgres/MinIO healthy vào Langfuse khi hai service đã có trong
Compose chung; file độc lập này không khai báo dependency tới service chưa tồn tại.
Không bật đồng thời hai profile `metrics` và `observability` để tạo thêm bản sao;
đó là hai lựa chọn bật cùng service Prometheus/Grafana.

## Kiểm tra trước khi tích hợp

```powershell
python -m pip install -r observability/requirements-dev.txt
python scripts/observability.py validate --promtool <duong-dan-promtool>
```

Dùng promtool **3.5.0**, cùng phiên bản Prometheus. Lệnh kiểm tra cấu trúc YAML,
JSON dashboard, rule, mọi biểu thức dashboard và chạy 12 tình huống SLO (idle,
zero traffic, lưu lượng thấp, lỗi toàn bộ, latency, mất nhịp, lỗi contract, phục
hồi, counter reset, lượt chờ duyệt hợp lệ). Nếu có Docker CLI và env, kiểm thêm `compose config --quiet`.
`promtool` và Compose CLI độc lập cục bộ trong `.work/tools/` cũng được tự nhận
diện khi kiểm cấu hình. Kiểm tra này không khởi động container.

Có thể chạy rule check bằng Docker thay cho promtool cục bộ; lệnh sau dùng
PowerShell từ gốc repo:

```powershell
docker run --rm --entrypoint promtool -v "${PWD}:/work:ro" -w /work prom/prometheus:v3.5.0 check rules observability/prometheus/rules/slo.yaml
docker run --rm --entrypoint promtool -v "${PWD}:/work:ro" -w /work prom/prometheus:v3.5.0 test rules tests/observability/slo.test.yaml
```

Sửa dashboard qua generator để giữ kết quả kiểm tra tái lập:

```powershell
python scripts/build_observability_dashboard.py
```

Dừng riêng phần quan sát, giữ volume và dịch vụ chung:

```powershell
python scripts/observability.py stop
```

## Phần còn chờ tích hợp / evidence CP6

Lần thu mới ngày 16/12/2026 đã có bằng chứng dừng/bật **pipeline thật**, 14/20
panel có dữ liệu qua Grafana và 8/10 scrape target UP sau phục hồi. Xem
[bảng bằng chứng và các mục còn chờ](../docs/OBSERVABILITY-EVIDENCE.md).
Không dùng các số liệu này để tuyên bố toàn bộ CP6 đã đạt.

- Đủ 10/10 target UP với credential thật.
- Chạy chat/tool, pipeline, embedding, sandbox và A2A để 20 panel nhận dữ liệu thật.
- Xác minh trace Agent/tool/LiteLLM và session ID trong Langfuse.
- Dừng pipeline: kiểm `ScrapeDown`, sau đó `PipelineStalled`; bật lại và kiểm hết alert.
- Lưu log, kết quả và ảnh thật đã che bí mật vào `evidence/`. Unit test của rule
  không thay thế cho bằng chứng CP6 trên hệ thống chạy thật.

## Tài liệu đối chiếu

- [Đặc tả lab](../pseudocode/06-observability.md), [API/metrics](../docs/API-SPEC.md).
- [Compose Langfuse đúng tag 3.227.1](https://github.com/langfuse/langfuse/blob/v3.227.1/docker-compose.yml).
- [Metrics LiteLLM](https://docs.litellm.ai/docs/proxy/prometheus).
- [Prometheus configuration](https://prometheus.io/docs/prometheus/latest/configuration/configuration/).
