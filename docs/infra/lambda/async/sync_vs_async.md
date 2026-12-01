# Sync và async: load test trên AWS

API có hai cách lấy dự đoán cho một user:

- **Sync:** `POST /v1/users/{userId}/predictions` chạy model trong lần gọi và trả kết quả trong response. Function `geolife-api`, alias `live`.
- **Async:** `POST /v1/users/{userId}/prediction-jobs` trả `202` kèm `job_id`; worker `geolife-worker` chạy job từ hàng đợi; client poll `GET /v1/jobs/{jobId}` tới khi job `succeeded` ([`async_jobs.md`](async_jobs.md)).

Trang này đo hai cách gọi dưới cùng một tải và rút ra khi nào dùng cách nào.

## 1. Khái niệm dùng khi đọc số liệu

**p50 / p95 / p99.** Sắp thời gian của mọi request tăng dần: p50 là giá trị ở giữa, p95 là giá trị mà 95% request nhanh hơn, p99 tương tự với 99%. Không dùng trung bình vì phân bố lệch phải: vài request rất chậm (cold start, user lớn) kéo trung bình lên mà không cho biết request điển hình mất bao lâu, cũng không cho biết request chậm chậm tới đâu. p95 / p99 là thứ người dùng chậm nhất cảm nhận; số mẫu ít thì p99 chỉ là vài request cuối nên dao động mạnh.

**Throughput.** Số request trả `200` (sync) hoặc số job `succeeded` (async) mỗi giây.

**Closed-loop và open-loop.** Locust ở đây là closed-loop: mỗi user ảo gửi request, chờ kết quả rồi mới gửi request tiếp, nên hệ thống chậm đi thì tải gửi tới cũng giảm theo. Tải thật từ nhiều client độc lập gần với open-loop: request đến theo nhịp của client, không chờ request trước. Hai lần gửi dồn (mục 4) là open-loop: 100 request / job gửi cùng lúc, không chờ nhau.

**Phía client và phía server.** Thời gian sync đo ở client: gồm đường mạng từ máy đo (Việt Nam) tới Singapore, API Gateway và Lambda. Thời gian async lấy từ mốc của job (giờ của server): chờ trong hàng đợi = `started_at − created_at`, xử lý = `finished_at − started_at`, tới khi có kết quả = `finished_at − created_at`. Client chỉ biết job xong ở lần poll kế tiếp, nên thời gian phía client của async cộng thêm tối đa một khoảng poll.

**Cold start khi tải tăng.** Tải tăng nhanh hơn số environment đang ấm thì Lambda dựng environment mới; request đầu của mỗi environment chờ pha init (nạp model từ S3, khoảng 7–9 giây, [`sizing.md`](../serving/sizing.md)).

## 2. Cách đo

| | |
| --- | --- |
| **Ngày, image** | 2026-11-30; image `0d994cf406c3` |
| **Script** | [`measure_aws/locustfile.py`](../../../../measure_aws/locustfile.py) (Locust 2.47, một process), [`measure_aws/load_test.py`](../../../../measure_aws/load_test.py) (`make aws-load`) |
| **Sync** | Alias `live`: Lambda version 10 (`stay_point` v1) nhận 80%, version 11 (`dbscan` v1, canary) nhận 20%. Bảng sync lấy latency của `stay_point`, model mà worker chạy; `dbscan` ở mục 3.3 |
| **Async** | Worker chạy `stay_point` v1; poll mỗi 1 giây |
| **Giới hạn** | Throttling của stage 30 request/giây, burst 60; reserved concurrency của `geolife-api` 30; worker tối đa 10 cùng lúc (`maximum_concurrency`); RAM 2 048 MB cho cả hai function |
| **Nhóm user** | Nhẹ: 8 user quanh trung vị (31–38 nghìn điểm). Nặng: 19 user từ phân vị 90 trở lên (388 nghìn – 2,16 triệu điểm, gồm user 153). Mỗi request chọn ngẫu nhiên một user trong nhóm |
| **Mức đồng thời** | 1, 5, 20 user ảo; mỗi mức 60 giây; user ảo không nghỉ giữa hai request |
| **Bị từ chối** | `429` / `503`: user ảo chờ 1 giây rồi gửi tiếp (backoff) |
| **Phía Lambda** | Dòng `platform.report` của từng lần gọi: cold start (`initDurationMs`), concurrency đạt được (số lần gọi chồng nhau nhiều nhất), RAM tối đa |
| **Độ sâu hàng đợi** | Tính từ mốc thời gian của job: tại thời điểm t, job đang chờ khi `created_at ≤ t < started_at`. `ApproximateNumberOfMessages` của SQS không dùng được ở độ phân giải vài giây: giá trị xấp xỉ, cập nhật trễ |

```bash
make aws-load                        # 12 tổ hợp + hai lần gửi dồn, khoảng 20 phút
make aws-load ARGS="--levels --burst 100"   # chỉ hai lần gửi dồn
uv run python measure_aws/load_test.py report measure_aws/results/<thời điểm>   # tính lại bảng từ kết quả thô
```

## 3. Kết quả theo mức đồng thời

![p50 / p95 tới khi có kết quả theo số user đồng thời](../images/sync_vs_async_latency.png)

Đường async là thời gian phía server (`finished_at − created_at`), chưa cộng khoảng poll.

### 3.1 Sync

p50 / p95 / p99: request `200` của `stay_point`, không tính request có cold start.

| Nhóm | Đồng thời | Request | `200` | Mã khác | p50 (s) | p95 (s) | p99 (s) | Throughput (req/s) | Cold start: số, thời gian (s) | Concurrency đạt được |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Nhẹ | 1 | 217 | 217 | | 0,25 | 0,31 | 0,37 | 3,6 | 0 | 1 |
| Nhẹ | 5 | 1 038 | 1 038 | | 0,26 | 0,32 | 0,34 | 17,3 | 5 (0,5–8,9) | 6 |
| Nhẹ | 20 | 2 348 | 1 832 | `429`: 516 | 0,27 | 0,33 | 0,37 | 30,6 | 18 (0,9–10,5) | 23 |
| Nặng | 1 | 29 | 28 | `429`: 1 | 1,78 | 3,15 | 4,10 | 0,5 | 0 | 1 |
| Nặng | 5 | 177 | 175 | `429`: 2 | 1,35 | 3,28 | 4,57 | 2,6 | 0 | 5 |
| Nặng | 20 | 657 | 657 | | 1,37 | 3,21 | 4,56 | 9,9 | 5 (1,2–13,7) | 22 |

Không request nào chạm 30 giây của API Gateway. RAM tối đa của một lần gọi: 1 429 MB ở các mức của nhóm nhẹ, 1 826 MB ở nhóm nặng, 20 đồng thời. Environment được dùng lại cho nhiều request nên RAM tính cả phần tích luỹ từ request trước ([`sizing.md`](../serving/sizing.md)), kể cả request trước lần đo.

### 3.2 Async

| Nhóm | Đồng thời | Job xong | Nhận `202` p50 (s) | Chờ hàng đợi p50 / p95 (s) | Xử lý p50 / p95 (s) | Tới khi có kết quả p50 / p95 / p99 (s) | Phía client p50 (s) | Throughput (job/s) | Job chờ nhiều nhất | Cold start worker | Concurrency worker |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Nhẹ | 1 | 51 | 0,10 | 0,02 / 0,04 | 0,20 / 0,27 | 0,23 / 0,30 / 0,35 | 1,18 | 0,8 | 1 | 0 | 1 |
| Nhẹ | 5 | 221 | 0,10 | 0,02 / 0,11 | 0,20 / 0,27 | 0,22 / 0,34 / 8,09 | 1,19 | 3,7 | 5 | 3 | 4 |
| Nhẹ | 20 | 927 | 0,09 | 0,02 / 0,35 | 0,19 / 0,26 | 0,23 / 0,53 / 0,93 | 1,17 | 15,4 | 16 | 5 | 9 |
| Nặng | 1 | 30 | 0,10 | 0,03 / 0,03 | 1,44 / 2,63 | 1,47 / 2,67 / 4,04 | 2,25 | 0,5 | 1 | 0 | 1 |
| Nặng | 5 | 146 | 0,09 | 0,02 / 0,51 | 1,25 / 3,25 | 1,32 / 3,36 / 3,69 | 2,24 | 2,4 | 2 | 0 | 5 |
| Nặng | 20 | 335 | 0,09 | 1,42 / 4,62 | 1,21 / 3,07 | 2,75 / 6,18 / 8,13 | 3,32 | 5,1 | 15 | 1 | 10 |

Mọi job `succeeded` ở lần thử đầu. Ở nhóm nhẹ, 20 đồng thời: 42 lần gửi job và 39 / 997 lần poll nhận `429` (submit, poll và các request khác cùng dùng throttling 30 request/giây của stage).

### 3.3 Model canary trong cùng lần đo

20% request sync vào `dbscan` v1 (Lambda version 11). Không tính cold start:

| Nhóm | Đồng thời | `dbscan` p50 / p95 / p99 (s) | `stay_point` p50 / p95 / p99 (s) |
| --- | --- | --- | --- |
| Nhẹ | 20 | 0,33 / 0,40 / 0,47 | 0,27 / 0,33 / 0,37 |
| Nặng | 20 | 1,95 / 6,89 / 7,02 | 1,37 / 3,21 / 4,56 |

Với user lớn, `dbscan` có p95 gấp đôi `stay_point`: so sync với async phải cùng model, nếu không chênh lệch của model lẫn vào chênh lệch của cách gọi.

## 4. Gửi dồn 100 request / job nặng cùng lúc

Đo ngày 2026-11-30, ngay sau mục 3 (`make aws-load ARGS="--levels --burst 100"`). 100 request lấy lần lượt từ 19 user của nhóm nặng; mỗi request sync gửi một lần, không thử lại; job async bị `429` lúc gửi thì gửi lại sau 1 giây.

| | Sync: 100 request cùng lúc | Async: 100 job cùng lúc |
| --- | --- | --- |
| Có kết quả | 30 | 100 |
| Bị từ chối | 70 × `503` sau 0,3–0,4 giây (Lambda throttle: reserved concurrency 30 đã đủ) | 0 |
| Thời gian của request / job có kết quả | 0,9–16,5 giây; p50 1,96 giây; 7 request có cold start | Chờ trong hàng đợi p50 10,2 giây, lâu nhất 20,3 giây; xử lý p50 1,20 giây, p95 3,06 giây |
| Xong hết sau | 16,5 giây | 24,0 giây (gửi xong 100 job trong 1,4 giây) |
| Concurrency | 30 environment | 10 worker, không cold start |

![Số job đang chờ và đang chạy khi gửi dồn 100 job nặng](../images/sync_vs_async_burst_queue.png)

Hàng đợi lên 94 job trong khoảng 1 giây rồi giảm đều, throughput 4,2 job/s. Trong lúc hàng đợi còn job, số job đang chạy (theo mốc `started_at` / `finished_at`) có trung vị 6, nhiều nhất 9, dù concurrency theo dòng `REPORT` đạt 10: mốc của job không gồm phần mỗi lần gọi worker làm trước và sau khi chạy model (đọc, ghi DynamoDB), cũng không gồm khoảng event source mapping nhận message tiếp theo.

## 5. Đọc kết quả

**Khi tải nằm trong giới hạn, sync nhanh hơn với client.** Thời gian phía server của async ngang sync (nhẹ: 0,23 so với 0,27 giây p50; nặng, 5 đồng thời: 1,32 so với 1,35 giây). Nhưng client async chỉ biết kết quả ở lần poll kế tiếp: p50 phía client 1,17 giây ở nhóm nhẹ, gấp 4 lần sync. Poll dày hơn thì nhanh hơn nhưng tốn thêm request, và các lần poll cùng chịu throttling với request thật (39 lần poll bị `429` ở nhóm nhẹ, 20 đồng thời).

**Throughput của async bị chặn bởi số worker, của sync bởi giới hạn của API.** Nhóm nặng, 20 đồng thời: sync đạt 9,9 request/giây với 22 environment; async đạt 5,1 job/s vì worker dừng ở 10, phần còn lại xếp hàng (chờ p50 1,42 giây, p95 4,62 giây). Nhóm nhẹ, 20 đồng thời: sync dừng ở 30,6 request/giây đúng bằng throttling của stage và 516 request (22%) nhận `429`; async đạt 15,4 job/s.

**Khi tải vượt giới hạn, sync từ chối, async xếp hàng.** Gửi dồn 100 request nặng: sync trả kết quả cho 30, 70 request nhận `503` sau 0,3 giây và client phải tự gửi lại. Async nhận đủ 100 job trong 1,4 giây, không mất job nào; cái giá là thời gian chờ tăng theo vị trí trong hàng (tới 20 giây).

**Cold start ảnh hưởng khác nhau.** Sync: request đầu của environment mới mất tới 10,5 giây (nhẹ) và 13,7 giây (nặng), trong khi request ấm dưới 0,4 giây và dưới 5 giây. Nếu init chạm trần 10 giây và phải chạy lại trong request, request có thể vượt 30 giây của API Gateway (trường hợp ngay sau khi đổi image, [`async_jobs.md`](async_jobs.md) mục 6). Async: cold start của worker chỉ làm job đó chờ lâu hơn (p99 8,09 giây ở nhóm nhẹ, 5 đồng thời), không có giới hạn 30 giây.

**Throttling của stage không chính xác ở tải thấp.** Ba request sync nhận `429` khi tải chỉ 0,5–2,6 request/giây (access log: `latencyMs` 0, không tới Lambda), còn lần gửi dồn 100 request cùng lúc không bị `429` nào dù vượt burst 60. API Gateway áp throttling theo kiểu gần đúng; giới hạn cứng là reserved concurrency (`503` ngay khi đủ 30 environment). Client sync cần thử lại khi gặp `429` / `503` dù tải thấp.

**RAM.** Lần gọi dùng nhiều RAM nhất lên 1 826 MB (sync, nặng, 20 đồng thời), cao hơn 1,5 GB đo ở [`sizing.md`](../serving/sizing.md) vì environment phục vụ liên tiếp nhiều user lớn. Mức 2 048 MB còn khoảng 220 MB dư.

## 6. Dùng cách nào khi nào

| Tình huống | Dùng | Lý do (theo số đo trên) |
| --- | --- | --- |
| Người dùng đang chờ trên màn hình, một user mỗi lần | Sync | Có kết quả sau 0,25–0,3 giây (user trung vị), 1,4 giây (user nặng, p50); async thêm tối đa một khoảng poll |
| User rất lớn, hoặc khoảng `start` / `end` dài | Async | Không có giới hạn 30 giây; worker timeout 120 giây; cold start không làm request thất bại |
| Chạy hàng loạt (nhiều user một lúc, chạy lại ban đêm) | Async | Gửi dồn không mất job; số worker cùng lúc và chi phí bị chặn bởi `maximum_concurrency` |
| Tải dồn không đoán trước | Async, hoặc sync kèm thử lại ở client | Sync từ chối 70 / 100 request khi vượt reserved concurrency; async xếp hàng |
| Cần kết quả nhất quán với lần gọi trước | Cả hai | Job ghi kết quả giữ 7 ngày, đọc lại được; sync không lưu |

**Độ phức tạp đổi lấy khả năng chịu tải:**

| | Sync | Async |
| --- | --- | --- |
| Thành phần AWS | API Gateway, function `geolife-api` | Thêm SQS + DLQ, function `geolife-worker`, event source mapping, bảng DynamoDB, quyền IAM cho từng bên |
| Code server | Một endpoint | Hai endpoint, worker, claim bằng ghi có điều kiện, thử lại, DLQ ([`async_jobs.md`](async_jobs.md)) |
| Client | Một request, xử lý `429` / `503` | Gửi, lưu `job_id`, poll (hoặc chờ), xử lý `failed` |
| Lỗi phải xử lý | Timeout 30 giây, throttle | Message trùng, worker dừng giữa chừng, job kẹt `running`, message trong DLQ |
| Theo dõi | Latency, mã lỗi | Thêm độ sâu và tuổi message trong hàng đợi, DLQ, job `failed` |
| Chi phí khi rảnh | 0 | Long polling rỗng của event source mapping (tính theo request SQS) |

## 7. Giới hạn của phép đo

- Mỗi mức chạy 60 giây với một process Locust trên một máy: nhóm nặng ở 1 đồng thời chỉ có 25 request `stay_point`, p99 chỉ là request chậm nhất.
- Locust closed-loop với backoff 1 giây khi bị từ chối: tải thật tới API thấp hơn tải "20 user" khi hệ thống bắt đầu từ chối.
- Sync đo ở client, gồm đường mạng Việt Nam – Singapore và API Gateway: nhóm nhẹ, 1 đồng thời, p50 phía client 0,25 giây so với `durationMs` p50 0,18 giây; async lấy mốc của server.
- Tỉ lệ cold start phụ thuộc lần đo trước: các mức đo nối tiếp nhau, environment của mức trước còn ấm cho mức sau.
- Giới hạn (30 / 60 request/giây, reserved concurrency 30, 10 worker) là cấu hình của dự án, không phải trần của Lambda; đổi giới hạn thì điểm bão hoà ở mục 3 và 4 đổi theo.
