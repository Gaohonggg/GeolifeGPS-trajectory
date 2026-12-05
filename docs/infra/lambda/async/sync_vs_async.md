# Sync hay async: dùng khi nào

API có ba cách lấy dự đoán của một user. Trang này so hai cách tính theo yêu cầu, sync và job async, dưới cùng một tải, và rút ra khi nào dùng cách nào. Cách thứ ba, đọc kết quả lưu sẵn, ở [`precompute.md`](../precompute/precompute.md).

```mermaid
flowchart LR
  subgraph sync["Sync"]
    c1(["Client"]) -->|"POST /predictions<br/>giữ kết nối"| a1["geolife-api"] -->|"200 + kết quả"| c1
  end
  subgraph async["Async"]
    c2(["Client"]) -->|"POST /prediction-jobs"| a2["geolife-api"] -->|"202 + job_id"| c2
    a2 --> q[["SQS"]] --> w["geolife-worker<br/>tối đa 10"]
    c2 -.->|"poll GET /v1/jobs/{id}"| a2
  end
```

## 1. Khái niệm

- **p50 / p95 / p99.** Sắp thời gian của mọi request tăng dần: p50 ở giữa, p95 là giá trị mà 95% request nhanh hơn. Không dùng trung bình vì phân bố lệch phải: vài request rất chậm (cold start, user lớn) kéo trung bình lên mà không cho biết request điển hình hay request chậm mất bao lâu.
- **Throughput.** Số request `200` (sync) hoặc job `succeeded` (async) mỗi giây.
- **Closed-loop và open-loop.** Closed-loop: mỗi client chờ kết quả rồi mới gửi tiếp, nên hệ thống chậm thì tải tự giảm. Open-loop: request đến theo nhịp của client, không chờ nhau, gần với tải thật từ nhiều client độc lập.
- **Phía client và phía server.** Client async chỉ biết job xong ở lần poll kế tiếp, nên thời gian của nó cộng thêm tối đa một khoảng poll.

## 2. Phép đo

Load test trên AWS bằng Locust ([`measure_aws/load_test.py`](../../../../measure_aws/load_test.py), `make aws-load`): nhóm user nhẹ (quanh trung vị) và nặng (từ phân vị 90), 1 / 5 / 20 client đồng thời mỗi mức 60 giây, poll async mỗi giây; thêm hai lần gửi dồn 100 request / job nặng cùng lúc. Giới hạn đang đặt: throttling 30 request/giây (burst 60), reserved concurrency của API 30, worker tối đa 10.

![p50 / p95 tới khi có kết quả theo số client đồng thời](../images/sync_vs_async_latency.png)

## 3. Kết quả chính

| Điều kiện | Sync | Async |
| --- | --- | --- |
| Tải trong giới hạn, user nhẹ | 0,27 s p50 | Phía server 0,23 s; phía client 1,17 s (chờ lần poll) |
| 20 client, user nhẹ | Chạm throttling 30 request/giây: 22% request nhận `429` | 15,4 job/s, không mất job |
| 20 client, user nặng | 9,9 request/giây với 22 environment | 5,1 job/s, dừng ở 10 worker; chờ hàng đợi p95 4,6 s |
| Gửi dồn 100 request nặng | 30 có kết quả, 70 nhận `503` sau 0,3 s (reserved concurrency) | 100 / 100 xong sau 24 s, chờ hàng đợi tới 20 s |
| Cold start | Request đầu 10–14 s; init quá trần có thể vượt 30 s của API Gateway | Chỉ làm job đó chờ lâu hơn; không có giới hạn 30 s |

Throttling của stage chỉ gần đúng: vài `429` xuất hiện ở tải 0,5–2,6 request/giây, trong khi lần gửi dồn 100 request không nhận `429` nào. Giới hạn cứng là reserved concurrency. Client sync cần thử lại khi gặp `429` / `503` dù tải thấp.

## 4. Dùng cách nào khi nào

| Tình huống | Dùng | Lý do |
| --- | --- | --- |
| Mở app, cần kết quả trên toàn bộ điểm | Đọc kết quả lưu sẵn | Trúng bảng thì không chạy model; trượt thì tính một lần rồi lưu |
| Người dùng chờ trên màn hình, một khoảng thời gian cụ thể | Sync | Có kết quả sau 0,25–0,3 s (user trung vị), ~1,4 s (user nặng); async thêm tối đa một khoảng poll |
| User rất lớn, khoảng `start` / `end` dài | Async | Không có giới hạn 30 s; worker timeout 90 s |
| Chạy hàng loạt | Async | Gửi dồn không mất job; số worker và chi phí bị chặn bởi `maximum_concurrency` |
| Tải dồn không đoán trước | Async, hoặc sync kèm thử lại ở client | Sync từ chối khi vượt reserved concurrency; async xếp hàng |

**Độ phức tạp đổi lấy khả năng chịu tải:**

| | Sync | Async |
| --- | --- | --- |
| Thành phần AWS | API Gateway, function API | Thêm SQS + DLQ, worker, event source mapping, DynamoDB, quyền IAM từng bên |
| Client | Một request, xử lý `429` / `503` | Gửi, lưu `job_id`, poll, xử lý `failed` |
| Lỗi phải xử lý | Timeout 30 s, throttle | Message trùng, worker dừng giữa chừng, job kẹt, DLQ |
| Chi phí khi rảnh | 0 | Long polling rỗng của event source mapping |
