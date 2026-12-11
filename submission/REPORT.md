# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Vũ Tiến Hùng · MSSV: 2A202603882 · Máy đo (CPU, số lõi, OS, Python): Intel Core i5-12400F, 6 lõi / 12 luồng, Windows 11 Pro, Python 3.13.17

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`. Số "trước" là policy khởi đầu (`results/before/`), số "sau" là policy nộp (`results/`).

## Phần A: SLI, SLO và baseline

**A1.** SLI latency: tỉ lệ request có TTFT ≤ 800 ms (SLO: p95 ≤ 800 ms). SLI availability: tỉ lệ request trả 200 (SLO: 99% trong 30 ngày). Request bị gateway từ chối (429, 503) cũng tính là lỗi.

TTFT tách khỏi TPOT vì hai số đo hai việc khác nhau. TTFT gồm xếp hàng, retry, backoff và thời gian prefill, tức thời gian người dùng nhìn màn hình trống. TPOT là tốc độ sinh sau khi đã có chữ. Ở baseline TTFT p95 là 178,2 ms còn TPOT p95 là 8,5 ms (`results/baseline.json`). Nếu gộp thành một "latency", độ dài câu trả lời sẽ che mất việc hàng đợi đang phình.

**A2.** Lấy 137 dòng status 200 trong `results/baseline.requests.jsonl`, sắp xếp `ttft_ms`, lấy phần tử chỉ số `int(0.95 × 137) = 130`: được **178,2 ms**, khớp `ttft_ms.p95` trong `results/baseline.json`. Khớp vì dùng đúng định nghĩa percentile "lấy phần tử gần nhất, không nội suy" của gateway. Công cụ có nội suy (ví dụ `numpy.percentile` mặc định) có thể cho số hơi khác.

**A3.** 30 ngày = 43 200 phút, budget 1% = **432 phút**. Ở 300 request/phút có 12 960 000 request trong cửa sổ, budget là **129 600 request lỗi**.

## Phần B: Resilience dưới chaos

**B1.** Bật dần từng hook (success / p95 TTFT ms / amplification). Các bước giữa tắt token bucket và shedding.

| Thay đổi | errors | outage | ratelimit |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,768 / 157 / 1,00 | 0 / không có / 1,00 | 0,852 / 180 / 1,00 |
| + `is_retryable`, `backoff_delay`, 3 lần thử (`results/steps/1-retry/chaos.json`) | 1,0 / 227 / 1,29 | 0 / không có / **3,00** | 0,914 / 1212 / 1,31 |
| + `CircuitBreaker` (`results/steps/2-breaker/chaos.json`) | 1,0 / 226 / 1,29 | 0 / không có / **0,26** | 0,914 / 1219 / 1,28 |
| + `fallback_model` (`results/steps/3-fallback/chaos.json`) | 1,0 / 208 / 1,29 | 1,0 / 159 / 1,26 | 0,914 / 2176 / 1,28 |
| bản nộp, thêm bucket và shedding (`results/chaos.json`) | 1,0 / 229 / 1,29 | 1,0 / 139 / 1,26 | 0,938 / 2249 / 1,41 |

- Retry một mình sửa được lỗi ngẫu nhiên 20%, nhưng khi model chính sập hẳn nó nhân tải gấp 3 mà không cứu được request nào.
- Breaker cắt tải vào model chết: số lần gọi provider ở `outage` từ 207 còn 18. Nó không tự làm request thành công.
- Fallback mới cứu được `outage`, với `fallback_share` = 1,0: toàn bộ khách đang nhận câu trả lời của model nhỏ. Đây là suy giảm chất lượng, không phải "bình thường".

**B2.** Retry 429, 500, 502, 503, 504 vì đây là lỗi tạm thời: lần sau có thể thành công. Không retry 400, 401, 403, 404 và các 4xx khác vì request hoặc key sai thì lần nào cũng sai. Retry chúng chỉ tốn slot và quota, tăng TTFT, và với 401 còn có thể khiến provider khoá key. Backoff là full jitter `U(0, min(0,4 s; 0,05 × 2^(n−1)))` để các request lỗi cùng lúc không quay lại cùng lúc. Khi có `retry-after` thì chờ ít nhất bằng nó (trần 2 s), cộng jitter tối đa 0,1 s.

**B3.** Ở `ratelimit`, chờ theo `retry-after` tăng success từ 0,852 lên 0,938 (`results/before/chaos.json` và `results/chaos.json`), nhưng p95 TTFT tăng từ 180 ms lên 2249 ms và `good_rate` giảm nhẹ từ 0,852 xuống 0,803. Tức là các request được cứu đều đã trễ SLO, và còn chiếm chỗ.

Tôi chọn vẫn retry: với khách CSKH, trả lời sau vài giây tốt hơn trả lỗi, và availability được cải thiện. Cái giá là **ở kịch bản này cả hai SLO đều không đạt** (success 0,938 < 0,99; p95 2249 > 800). Retry không tạo thêm quota; muốn đạt phải tăng quota hoặc giảm token đầu vào.

Fallback không giúp với 429 vì provider giới hạn theo API key, không theo model. Nó làm p95 tăng từ 1219 lên 2176 ms mà success giữ 0,914 (bước 2 so bước 3). Một hạn chế nữa: `record(success)` không cho breaker biết status, nên 429 cũng bị tính là lỗi của model. Bản thật nên tách 429 khỏi breaker và không fallback sang model dùng chung quota.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Ở baseline, thời gian phục vụ trung bình W ≈ 0,391 s (trung bình `total_ms`, `results/baseline.requests.jsonl`), nên 6 slot phục vụ được khoảng 6 / 0,391 ≈ 15,3 req/s.

- `tenant_rate_per_s = 10`: cao hơn tải bình thường của một tenant (8 req/s ở baseline) nên không chặn nhầm, và thấp hơn capacity nên một tenant ồn còn chừa khoảng 5 req/s cho `shop`.
- `tenant_burst = 12`: hấp thụ được chùm đến Poisson khoảng hơn một giây.
- `max_inflight = 12`: 6 request đang decode và tối đa khoảng 6 request chờ. Thời gian chờ ước tính 6 / 15,3 ≈ 0,39 s, vẫn dưới 800 ms. Đây là lớp bảo vệ khi tổng các bucket (3 × 10) vượt capacity.
- `should_shed` còn từ chối khi p95 gần đây > 800 ms **và** đã có ≥ 6 request in-flight. Điều kiện thứ hai tránh việc p95 cũ khoá gateway đang rảnh.

**C2.**

| | success | good_rate | p95 TTFT ms |
|---|---|---|---|
| `shop` trước | 1,0 | 0,111 | 9930 |
| `shop` sau | 0,944 | 0,944 | 352 |
| `noisy` trước | 0,902 | 0,062 | 9899 |
| `noisy` sau | 0,348 | 0,348 | 449 |

Nguồn: `results/before/fairness.json`, `results/fairness.json`. Trước khi sửa, `shop` "thành công" 100% nhưng gần 90% trễ SLO vì xếp hàng sau `noisy`. Một request chờ 10 giây vẫn chiếm slot để trả một câu trả lời khách có thể đã bỏ đi. Trả 429/503 ngay giữ hàng đợi ngắn, client biết để lùi lại.

Sau khi sửa, `noisy` bị 194 lần 429 `tenant_rate_limit` và 5 lần 503 `shed`; `shop` bị 2 lần 503 `shed` (`results/fairness.requests.jsonl`). Nghĩa là cô lập chưa tuyệt đối: giới hạn in-flight là chung cho mọi tenant, và success của `shop` (0,944) vẫn dưới 99% trong lúc bị spam.

**C3.** Với 3 replica, mỗi replica giữ bucket riêng trong bộ nhớ nên một tenant có thể được tới khoảng 3 × 10 = 30 req/s và burst 36, vượt capacity. `max_inflight` và breaker cũng bị chia rời. Bản production cần:

- bucket chung trong Redis, đọc – nạp – trừ trong một Lua script để nguyên tử, dùng giờ của Redis;
- giới hạn theo token (TPM) bên cạnh số request: trừ trước input + `max_tokens`, hoàn lại phần không dùng;
- quyết định trước khi Redis lỗi thì cho qua (fail-open, kèm giới hạn cục bộ rate/số replica) hay chặn;
- quota in-flight riêng theo tenant, để tenant ồn không chiếm hết hàng đợi chung.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Goodput (req/s) và p95 TTFT (ms) theo tải đưa vào (`results/before/ramp.csv`, `results/ramp.csv`):

| offered | 4 | 8 | 12 | 16 | 20 | 24 | 28 |
|---|---|---|---|---|---|---|---|
| goodput trước | 3,5 | 6,33 | 11,83 | 17,33 | 7,17 | 8,0 | 3,17 |
| goodput sau | 3,5 | 6,33 | 11,83 | 17,0 | 16,33 | 16,83 | 16,83 |
| p95 trước | 152 | 190 | 397 | 743 | 1504 | 2989 | 4990 |
| p95 sau | 154 | 203 | 402 | 463 | 493 | 502 | 526 |

Starter: đầu gối giữa 16 và 20 req/s, sau đó goodput sụp (3,17 ở 28 req/s). Bản nộp: goodput đi ngang quanh 16–17 req/s, ở 28 req/s bằng 16,83 / 17,0 = 99% đỉnh.

`first_step_below_slo_rps` lại giảm từ 20 xuống 16 (`ramp_meta.json` hai bản). Lý do: chỉ số này tính `good_rate < 0,99`, và request bị từ chối sớm cũng là không tốt (0,971 ở 16 req/s). Shedding không tăng capacity; nó giữ phần được nhận vẫn nhanh. Ở 28 req/s chỉ 57% request được phục vụ.

**D2.** Little: L = λ·W. Ở baseline λ = 8 req/s, W = 0,391 s nên L ≈ 3,1 slot bận trên 6. Thông lượng tối đa λmax = 6 / 0,391 ≈ 15,3 req/s. `max_goodput_rps` đo được là 17,0, cao hơn khoảng 11%. Cách giải thích hợp lý: goodput lấy số request đến trong 6 giây chia cho 6, nhưng các request xếp hàng cuối bậc được hoàn thành sau mốc 6 giây, nên bậc ngắn làm số này cao hơn thông lượng ổn định. W cũng chỉ đo từ một lượt chạy và có dao động.

**D3.** Giả định: mỗi replica provider có 6 slot (~15,3 req/s), prompt và `max_tokens` như lab, vận hành ở ≤ 70% công suất (~10,7 req/s) để hàng đợi ngắn. 60 / 10,7 = 5,6 nên cần **6 replica provider**, thêm 1 dự phòng (N+1) là 7.

Quota cũng phải tính: 60 req/s × 72 input token × 60 = 259 200 token/phút, trong khi lab cho 60 000 token/phút mỗi key. Tổng quota cần ít nhất gấp khoảng 4,3 lần một key, chưa kể dự phòng.

Gateway: đề xuất **2 replica** để có HA. Đây là giả định, lab không đo giới hạn CPU của gateway. Khi chạy nhiều replica phải chuyển bucket sang Redis (C3).

## Phần E: Cảnh báo, runbook, postmortem

**E1.** % budget bị tiêu trong cửa sổ dài = burn × cửa sổ / 43 200 phút (giả định lưu lượng đều).

| Rule | Cửa sổ dài / ngắn | Burn | % budget | Ý nghĩa |
|---|---|---|---|---|
| `page-fast` | 60 / 5 phút | 14,4 | 2% | cháy nhanh, hết budget sau khoảng 2 ngày: gọi người |
| `page-slow` | 360 / 30 phút | 6 | 5% | hết budget sau 5 ngày: vẫn gọi người |
| `ticket-chronic` | 4320 / 360 phút | 1 | 10% | rò rỉ âm ỉ: xử lý trong giờ làm |

Kết quả (`results/alerts.json`): `fast_burn` page sau 34 phút, `slow_burn` page sau 273 phút, `chronic` ticket sau 2200 phút và không page, `blip` không page, `noise_pages` = 0. Độ trễ phát hiện còn lớn là cái giá của việc không page vì nhiễu; muốn bắt `fast_burn` sớm hơn có thể thêm một rule cửa sổ ngắn với ngưỡng cao.

**E2. Runbook: `page-fast` (error budget cháy nhanh)**

*Triệu chứng:* tỉ lệ request không phải 200 vượt 14,4% ở cả cửa sổ 60 phút và 5 phút. Khách thấy agent CSKH báo lỗi.

*Xem gì* (log JSON của gateway, một dòng mỗi request):
1. Đếm theo `status` và `reason`: `provider_503`/`provider_504`, `breaker_open`, `shed`, `tenant_rate_limit`, `provider_429`.
2. Nhóm theo `tenant`: lỗi ở một tenant hay tất cả.
3. Xem `model`, `fallback`, `attempts`, `ttft_ms` để biết đang retry/fallback tới mức nào.
4. Lấy vài `correlation_id` lỗi, đối chiếu span cùng `trace_id`.

*Giảm thiểu, theo thứ tự* (đổi `CONFIG` cần deploy lại gateway):
1. Chủ yếu `provider_503/504` hoặc `breaker_open`: xác nhận `fallback_model` đang bật và có request `fallback: true`. Nếu chưa, bật. Báo CSKH là chất lượng đang giảm.
2. Một tenant chiếm phần lớn tải: hạ `tenant_rate_per_s` (hiện chung cho mọi tenant, nên kiểm tra không chặn nhầm tenant khác) hoặc thu hồi tạm key của tenant đó.
3. Chủ yếu `shed`: tải vượt capacity. Thêm replica provider hoặc tạm dừng tenant không khẩn (`batch`).
4. Chủ yếu `provider_429`: hết quota. Giảm tải `batch`, xin tăng ITPM; không tăng `max_attempts`.
5. Lỗi bắt đầu ngay sau một lần deploy: rollback.

*Escalate:* sau 15 phút chưa giảm, hoặc fallback cũng lỗi, hoặc đã tiêu trên 5% budget: gọi SRE lead và mở ticket với provider.

*Đóng:* burn cửa sổ 5 phút và 60 phút đều dưới ngưỡng, tỉ lệ lỗi dưới 1% trong 30 phút liên tục, `fallback_share` về 0, cấu hình tạm đã được hoàn lại.

**E3. Postmortem: sự cố `fast_burn`** (mô phỏng, không đổ lỗi)

*Tóm tắt:* ngày thứ 6 của cửa sổ, từ 10:00, 25% request lỗi trong 60 phút.

*Tác động:* tiêu 4,66% error budget 30 ngày (`results/alerts.json`, `budget_consumed`).

*Timeline* (phút tính từ lúc bắt đầu): 0, tỉ lệ lỗi lên 25%. 34, `page-fast` bắn. 60, tỉ lệ lỗi về mức nền.

*Nguyên nhân gốc (giả thuyết):* provider trả 503 một phần trong giờ cao điểm. Dữ liệu replay chỉ có tỉ lệ lỗi theo phút, không có log từng request, nên **chưa kiểm chứng được**.

*Làm tốt:* cảnh báo bắn trong khi sự cố còn diễn ra, và không có page nhiễu trong 30 ngày.

*Cần cải thiện:* 34 phút là hơn nửa thời gian sự cố. Log gateway không có timestamp nên khó dựng timeline. Chưa đổi được cấu hình khi đang chạy.

| Action item | Chủ sở hữu | Hạn |
|---|---|---|
| Thêm timestamp vào log và span | Nhóm gateway | 1 tuần |
| Thử rule page cửa sổ ngắn hơn, replay để kiểm noise | SRE trực | 2 tuần |
| Cho phép đổi bucket và fallback không cần deploy | Nhóm gateway | 1 tháng |
| Dashboard tỉ lệ lỗi theo `reason` và `tenant` | SRE trực | 2 tuần |

## Ghi chú dùng AI

Bài này do AI làm phần lớn, theo yêu cầu của học viên (học viên cho biết giảng viên đã cho phép). Công cụ: Claude Code (model Claude Sonnet 5.5). AI đã viết `submission/policy.py`, `submission/alerts.json`, toàn bộ báo cáo này, chọn các giá trị cấu hình sau khi chạy thử vài tổ hợp, và chạy các lệnh đo trên máy của học viên. `slo.json` giữ nguyên.

Cách đã kiểm tra: số liệu sinh bằng `lab.py` gốc; p95 baseline được tính lại độc lập từ `.requests.jsonl`; hình thức kiểm bằng `python -m labkit`.
