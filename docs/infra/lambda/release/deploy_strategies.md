# Deploy strategy: canary trên Lambda alias

Đưa model mới ra traffic thật sao cho lỗi (nếu có) chạm ít user nhất và quay lại được nhanh nhất. Cơ chế Lambda version, alias và `make aws-promote`: [`deployment.md`](deployment.md).

## 1. Ba chiến lược

| Chiến lược | Cơ chế | Rủi ro | Chi phí | Trên Lambda |
| --- | --- | --- | --- | --- |
| Blue-green | Chuyển 100% traffic một lần | Lỗi chạm mọi user tới lúc rollback; rollback tức thì | Gấp đôi hạ tầng lúc chuyển | Trỏ `live` sang version mới; version cũ vẫn còn, không tính tiền khi rảnh. Là việc promote làm khi không có `@challenger` |
| **Canary** | Chuyển một phần traffic, theo dõi rồi mới chuyển hết | Chỉ phần traffic đó gặp lỗi | Thêm ít compute, tốn thời gian theo dõi | Alias `live` có trọng số (`routing_config`). **Base của dự án** |
| Shadow | Bản mới nhận bản sao request, kết quả không trả cho user | Không chạm user | Gấp đôi compute | Không làm: gấp đôi số lần chạy, và so output hai model là bài toán đánh giá riêng |

**Chọn canary.** `stay_point` và `dbscan` cho kết quả khác nhau trên cùng user, nên cần quan sát model mới trên traffic thật trước khi chuyển hết. Blue-green vẫn có sẵn: đó là bước chốt canary.

| Cách hiện thực canary | Điểm mạnh | Điểm yếu |
| --- | --- | --- |
| **Trọng số của alias, đặt bằng biến Terraform** | Cơ chế gốc; đổi có hiệu lực ngay; metric tách theo `ExecutedVersion` | Chia ngẫu nhiên theo lần gọi; chỉ hai version; chuyển nấc bằng tay |
| CodeDeploy (`LambdaCanary10Percent5Minutes`…) | Tự dịch trọng số, tự rollback theo alarm | Nấc và thời gian cố định, khó dừng lại quan sát |
| Canary của stage API Gateway | Chia ngay ở cổng | Chỉ có ở REST API; chia giữa hai deployment, không giữa hai version của function |

Tỉ lệ là một giá trị cố định (`canary_weight` = 20%): với hai model, câu hỏi là "version mới có lỗi hay chậm bất thường không", và 20% đủ để có số đo sau vài chục request.

## 2. Thiết kế

```mermaid
flowchart LR
  client(["Client"]) --> apigw{{"HTTP API"}} --> live["alias live<br/>geolife-api"]
  reader["geolife-reader (trượt)"] --> live
  live -->|"100 − canary_weight %"| A["version của @champion"]
  live -->|"canary_weight %"| B["version của @challenger"]
  dev(["Máy dev, SigV4"]) --> url["Function URL"] --> chal["alias challenger"] --> B
  sqs[["SQS jobs · precompute"]] --> esm["event source mapping"] --> wlive["alias live<br/>geolife-worker"]
  wlive -->|"100 − canary_weight %"| WA["version worker của @champion"]
  wlive -->|"canary_weight %"| WB["version worker của @challenger"]
```

| Thành phần | Vai trò |
| --- | --- |
| Alias `live` của `geolife-api` | Sync và lần tính khi reader trượt; chia `canary_weight` % sang `@challenger` |
| Alias `live` của `geolife-worker` | Job và message tính sẵn, mỗi lần gọi một message; cùng `canary_weight` |
| Alias `challenger` + Function URL `AWS_IAM` | Gọi thẳng version của `@challenger`, không qua chia ngẫu nhiên |
| `canary_weight` | Một tỉ lệ cho cả hai function; sửa tay, promote không đổi nó |
| Registry | Nguồn sự thật của vai trò; promote chỉ đưa vai trò ra AWS |

**Job và tính sẵn:**

- **Model chọn lúc worker nhận message, không lúc gửi.** Message còn trong hàng đợi lúc promote chạy bằng model mới; cắt canary hay rollback có hiệu lực ngay với cả message đang chờ.
- **Mỗi model một Lambda version của worker, không một worker nạp hai model.** Mỗi model version mang code thuật toán dưới cùng tên package `geolife`; hai version trong một process dùng chung module đã import trước, nên model nạp sau có thể chạy code của model kia.
- **Lần thử lại là lần gọi mới**, có thể rơi vào version kia; `model_version` của job là của lần chạy cuối.

Code mới (image mới, cùng model) không đi qua canary: promote đóng lại cả hai version với image mới, giữ nguyên tỉ lệ.

## 3. Một lần phát hành model

```mermaid
stateDiagram-v2
  direction LR
  state "Thử" as T
  state "Canary" as C
  state "Cắt" as X
  state "Chốt" as P
  state "Huỷ" as H
  [*] --> T: @challenger = v3, canary_weight = 0, promote
  T --> C: canary_weight = 20, aws-deploy
  [*] --> C: @challenger = v3, promote
  C --> P: v3 lên @champion, bỏ @challenger, promote
  C --> H: bỏ @challenger, promote
  C --> X: canary_weight = 0, aws-deploy
  X --> H: bỏ @challenger trên registry
  P --> [*]: live 100% version chứa v3
  H --> [*]: live 100% version chứa v1
```

| Trạng thái | Alias `live` | Làm gì ở đây |
| --- | --- | --- |
| Thử (tuỳ chọn) | 100% v1 | `make aws-call-challenger P=/v1/users/5/predictions`: gọi version mới trước khi có user nào chạm vào |
| Canary | 80% v1, 20% v3 | `make aws-canary-check`, `make aws-canary-check-async`; metric theo `ExecutedVersion` |
| Cắt (khẩn) | 100% v1 | Alias đổi trong vài giây, không đóng version; rồi huỷ trên registry để registry khớp AWS |

**Điều kiện chốt** (`make aws-canary-check` kiểm và in `ok` / `FAIL`):

| Điều kiện | Vì sao |
| --- | --- |
| Tỉ lệ tới version mới trong ±3 sai số chuẩn của tỉ lệ nhị thức quanh `canary_weight` (±12 điểm % với 100 request ở 20%) | Lệch xa hơn là alias chia sai |
| Version mới không có `5xx` (job: không `failed` vì lỗi phía server) | Lỗi phía server của version mới |
| p95 phía client của request **không cold start** của version mới ≤ 1,5 lần version cũ | `dbscan` chậm hơn `stay_point` trên user lớn nên không đòi bằng nhau; phải bỏ cold start vì version nhận 20% có tỉ lệ cold start cao hơn ([`knowledges.md`](../knowledges.md) mục 17) |

`canary_check` lấy Lambda version của từng request bằng cách ghép header `apigw-requestid` → access log (`lambdaRequestId`) → log stream của dòng `platform.report` (`…/[8]…`), vì response lỗi không có trường `model`.

## 4. Các trường hợp của `make aws-promote`

Xuất phát: Lambda version A (v1), B (v3) cùng image; `live` = A 80% | B 20%; `challenger` = B.

| # | Đổi trên registry | Sau `make aws-promote` |
| --- | --- | --- |
| 1 | `@challenger` v3 → v4 | Đóng C (v4). `live`: A 80% \| C 20% |
| 2 | `@champion` = v2, `@challenger` = v4 (chưa có version) | Đóng C (v2), D (v4). `live`: C 80% \| D 20% |
| 3 | v3 lên `@champion`, `@challenger` mới v4 | Đóng C (v4). `live`: B 80% \| C 20% |
| 4 | v3 lên `@champion`, không `@challenger` (chốt) | Không đóng version. `live`: B 100%; A còn để rollback |
| 5 | Xoá `@challenger` (huỷ) | Không đóng version. `live`: A 100% |
| 6 | `@champion` = v2, giữ `@challenger` = v3 | Đóng C (v2), dùng lại B. `live`: C 80% \| B 20% |
| 7 | Rollback sau khi chốt: `@champion` về v1 | Dùng lại A nếu cùng image hiện tại, không thì đóng version mới |
| 8 | `@challenger` trùng `@champion` | Như không có `@challenger` |
| 9 | Xoá `@champion` | Dừng, báo lỗi; AWS giữ nguyên |
| 10 | Không đổi alias, đã push image mới | Đóng version mới cho cả hai model với image mới; tỉ lệ giữ nguyên |

## 5. Kết quả trên AWS

Canary registry v1 → v3, 100 request tuần tự: version mới nhận 20/100, không `5xx`, p95 khi ấm 2,17 s so với 1,79 s (trong 1,5 lần). Đặt `canary_weight = 0`: alias đổi trong dưới 1 giây, 30 request sau đều vào version cũ.

![Invocations của alias live theo ExecutedVersion](../images/canary_invocations.png)

## 6. Giới hạn

- Alias chia theo từng lần gọi: cùng một user có thể nhận kết quả của hai model ở hai lần gọi; trường `model` cho biết kết quả đến từ đâu.
- Alias chỉ chia giữa hai version: một lúc chỉ thử được một model mới.
- Chuyển nấc, chốt, huỷ đều bằng tay; không rollback tự động theo alarm.
