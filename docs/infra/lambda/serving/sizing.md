# Cỡ function: số đo RAM và thời gian trên Lambda

Lambda cấp RAM cố định cho mỗi function (128 MB – 10 240 MB) và cấp vCPU theo tỉ lệ RAM: 1 769 MB ứng với 1 vCPU. Request vượt RAM thì environment bị dừng và client nhận `500` của API Gateway, không theo contract ([`request_flow.md`](request_flow.md), mục 4). Trang này đo function `geolife-api` trên AWS để chọn RAM.

Một execution environment xử lý một request tại một thời điểm và có RAM riêng, nên RAM của function chỉ cần chứa **một** request lớn nhất, cộng phần RAM tích luỹ khi environment được dùng lại cho nhiều request.

Ba user đại diện, chọn theo số điểm:

| Nhãn | `user_id` | Số điểm | File parquet |
| --- | --- | --- | --- |
| Trung vị | 83 | 34 960 | 0,90 MB |
| Phân vị 90 | 14 | 388 211 | 9,9 MB |
| Lớn nhất | 153 | 2 156 929 | 61,0 MB |

## L1. Pha init

Đo ngày 2026-11-25, function `geolife-api` (arm64) sau HTTP API, `stay_point` v1 (registry v1). Image `dce878c4e1e7`, có log thời gian của từng phần trong pha init (`importS`, `downloadS`, `loadS`, `warmUpS`, `initS`).

[`measure_aws/measure_lambda_latency.py`](../../../../measure_aws/measure_lambda_latency.py) gửi 6 request đồng thời (user 83) ngay sau khi alias `live` chuyển sang một Lambda version mới, nên cả 6 request rơi vào environment mới; sau đó đọc log của function trong khoảng thời gian đó.

```bash
uv run python measure_aws/measure_lambda_latency.py --url $(make -s aws-url)
```

**Xét:** thời gian của từng phần trong pha init (giây), ba mức RAM. Mỗi mức là một Lambda version riêng, cùng image và model.

| Phần | 1 769 MB | 2 048 MB (lần 1) | 2 048 MB (lần 2) | 3 008 MB |
| --- | --- | --- | --- | --- |
| Import `geolife_api` (FastAPI, Mangum, MLflow, pyarrow, pandas, boto3) | 2,44–3,19 | 3,18–3,33 | 3,00–3,14 | 2,21–3,03 |
| Tải model từ S3 | 0,82–1,03 | 0,82–0,94 | 0,95–1,01 | 0,83–0,96 |
| Nạp model: import code thuật toán (sklearn, scipy, numba, holidays, timezonefinder), unpickle | 3,43–4,54 | 4,06–4,46 | 4,29–4,55 | 3,13–4,44 |
| Chạy thử (numba biên dịch) | 0,70–1,01 | 0,71–0,74 | 0,92–0,98 | 0,59–0,94 |
| `initDurationMs` của init xong trong trần 10 giây | 7,65–9,93 | 9,14–9,71 | 9,47–9,91 | 7,10–9,65 |
| Số init quá trần 10 giây / 6 | 0 | 3 | 0 | 0 |
| Thời gian phía client của request đầu (user 83) | 8,6–11,0 | 10,0–10,6; 17,3–18,4 khi init quá trần | 10,4–10,9 | 7,9–10,5 |

`initDurationMs` gồm thêm khoảng 0,3 giây trước khi module `geolife_api.lambda_handlers` được import (khởi động Python và `awslambdaric`).

Khi init quá trần, Lambda dừng init rồi chạy lại toàn bộ init ngay trong request đầu tiên; thời gian này tính vào timeout 29 giây của request. Ở lần 1 của 2 048 MB, ba environment chạy lại init mất 6,2–7,3 giây (file trong image đã được đọc một lần nên nhanh hơn), nên client chờ 17–18 giây.

Lần deploy đầu tiên (image `0194a06c8733`, chưa có log thời gian), environment đầu tiên quá trần ở pha init, rồi chạy lại init quá 29 giây: Lambda báo timeout và API Gateway trả `503` cho request đó. Environment kế tiếp chạy lại init mất 24,8 giây. Đây là lần đầu Lambda đọc image này; các lần đo ở bảng trên nhanh hơn nhiều.

**Output cho thấy:**

- Pha init mất 7–10 giây ở cả ba mức RAM, nằm ngay dưới trần 10 giây của function on-demand. Thêm RAM (thêm CPU) không đẩy init xuống rõ rệt: import và nạp model chạy trên một luồng, và phần lớn là đọc file thư viện từ image lần đầu.
- Hai phần lớn nhất là import thư viện của API (2,2–3,3 giây) và import code thuật toán khi nạp model (3,1–4,6 giây). Tải model từ S3 cùng region chỉ mất dưới 1 giây.
- Init nào vượt 10 giây thì request đầu chờ gần gấp đôi. Ở cùng một cấu hình, hai lần đo cho kết quả khác nhau (3/6 và 0/6 init quá trần), nên không chọn được mức RAM nào tránh chắc chắn trường hợp này.

## L2. Thời gian request

**Xét:** environment đã ấm, mỗi user gọi 4 lần tuần tự (sau một lần gọi bỏ đi); thời gian Lambda (`durationMs` trong dòng `REPORT`) / RAM tối đa của environment (`maxMemoryUsedMB`).

| User | 1 769 MB | 2 048 MB | 3 008 MB |
| --- | --- | --- | --- |
| 83 (trung vị) | 0,24–0,28 s / 645 MB | 0,21–0,29 s / 651 MB | 0,23–0,29 s / 651 MB |
| 14 (phân vị 90) | 0,69–0,91 s / 777 MB | 0,68–0,83 s / 782 MB | 0,66–0,87 s / 776 MB |
| 153 (lớn nhất) | 4,23–4,73 s / 1 514 MB | 4,17–4,60 s / 1 506 MB | 4,09–4,62 s / 1 498 MB |

Thời gian phía client ở 2 048 MB (trung vị): 0,51 / 1,08 / 4,53 giây. Phần chênh với `durationMs` (khoảng 0,3 giây) là đường mạng từ máy đo tới Singapore và API Gateway. RAM tối đa cao nhất quan sát được là 1 529 MB (user 153, 2 048 MB, image `0194a06c8733`).

So với Fargate 0,5 vCPU + RDS (`docs/infra/fargate/task_sizing.md`, B5 sau khi sửa truy vấn; cùng `stay_point` v1, thời gian phía client):

| User | Fargate + RDS | Lambda 2 048 MB + S3 |
| --- | --- | --- |
| 83 | 0,33–0,41 s | 0,48–0,57 s |
| 14 | 1,97–2,41 s | 1,02–1,28 s |
| 153 | 14,2–14,5 s | 4,46–5,04 s |

**Output cho thấy:**

- Ba mức RAM cho cùng thời gian request: model chạy trên một nhân, và từ 1 769 MB Lambda đã cấp đủ một vCPU.
- User lớn nhất nhanh hơn Fargate + RDS khoảng 3 lần: đọc 61 MB parquet từ S3 thay cho nhận 173 MB CSV từ RDS (9,7–10,8 giây). User trung vị chậm hơn khoảng 0,15 giây vì thêm một chặng API Gateway → Lambda.

## L3. Pha init có hạn giờ

Đo ngày 2026-11-26, Lambda version 6, 2 048 MB, image `8a31e3ba7ab2`: model nạp ở thread nền, pha init chờ model tối đa 8,5 giây kể từ lúc import handler, request đầu chờ phần còn lại ([`request_flow.md`](request_flow.md), bước 3). Cùng `stay_point` v1 (registry v1) và script như L1.

```bash
uv run python measure_aws/measure_lambda_latency.py --url $(make -s aws-url) --cold 6 --repeat 0
uv run python measure_aws/measure_lambda_latency.py --url $(make -s aws-url) --cold 12 --repeat 0
uv run python measure_aws/measure_lambda_latency.py --url $(make -s aws-url) --cold 0
```

- Đợt 1 chạy ngay sau khi `live` chuyển sang version 6, lần đầu Lambda chạy image này. Đây là trường hợp lần deploy đầu ở L1 bị `503`.
- Đợt 2 gửi 12 request đồng thời khi đã có 6 environment, nên Lambda phải dựng thêm environment; image đã được đọc một lần.

**Xét:** pha init và request đầu tiên của environment mới (giây).

| | Đợt 1: image mới | Đợt 2: image đã đọc |
| --- | --- | --- |
| Environment mới | 6 | 4 |
| Init quá trần 10 giây | 0 | 0 |
| `initDurationMs` | 8,75–8,88 | 8,45–8,80 |
| Pha init theo log của handler (từ lúc import) | 8,50–8,51 | 8,16–8,51 |
| Pha init kết thúc khi model chưa nạp xong | 6/6 | 3/4 |
| Request đầu chờ model | 0,45–3,22 | 0,78–1,04 |
| Import `geolife_api` | 2,97–4,13 | 2,61–3,17 |
| Tải model từ S3 | 1,07–1,24 | 1,06–1,22 |
| Nạp model | 4,11–5,33 | 3,70–4,22 |
| Chạy thử | 0,76–1,02 | 0,79–0,99 |
| Thời gian phía client của request đầu (user 83) | 10,1–12,9 | 9,2–10,6 |

Ở đợt 2, 2 trên 12 request nhận `503` sau 0,2 giây: 6 environment cũ cộng 4 environment mới chạm trần reserved concurrency 10, Lambda từ chối request còn lại mà không chạy code. 6 request còn lại dùng environment đã ấm (0,2–0,5 giây).

**Xét:** environment đã ấm, như L2 (2 048 MB).

| User | Client (s) | Lambda `durationMs` (s) | RAM tối đa (MB) |
| --- | --- | --- | --- |
| 83 | 0,39–0,46 (trung vị 0,41) | 0,22–0,30 | 658–664 |
| 14 | 0,88–0,90 (trung vị 0,89) | 0,67–0,87 | 788–809 |
| 153 | 4,38–4,47 (trung vị 4,42) | 4,16–4,62 | 1 396–1 504 |

**Output cho thấy:**

- Không init nào quá trần, kể cả lần đầu Lambda chạy image mới: cold start là 9–13 giây thay vì 17–18 giây (L1) hay `503` (lần deploy đầu).
- Ở lần đầu chạy image, tải + nạp + chạy thử mất 6–7,5 giây sau import 3–4 giây, tức pha init tuần tự sẽ là 10–12 giây: quá trần ở phần lớn environment. Hạn 8,5 giây chuyển 0,5–3,2 giây đó sang request đầu.
- `initDurationMs` (8,45–8,88 giây) dư hơn 1 giây so với trần.
- Request khi đã ấm không đổi so với L2: thread nạp model không còn chạy khi environment đã phục vụ xong request đầu.

## Kết luận

| | |
| --- | --- |
| **RAM của function API** | **2 048 MB** (≈ 1,15 vCPU) |
| Lý do | Request lớn nhất dùng tới 1,5 GB (`maxMemoryUsedMB` của user 153, L2, L3). 2 048 MB dư hơn 500 MB; 1 769 MB chỉ dư khoảng 250 MB, trong khi RAM tối đa của cùng user dao động hơn 100 MB giữa các lần đo (1 396–1 529 MB) |
| Không chọn cao hơn | 3 008 MB không làm request nhanh hơn (L2) và không đưa pha init ra xa trần 10 giây (L1), nhưng tăng chi phí theo GB-giây khoảng 47% |
| Cold start | Import và nạp model mất 7–12 giây ở mọi mức RAM, sát hoặc quá trần 10 giây của pha init (L1, L3). Pha init dừng chờ model ở 8,5 giây, nên không còn init quá trần; request đầu của environment mới chờ 9–13 giây (L3) |
