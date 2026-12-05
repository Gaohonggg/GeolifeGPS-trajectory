# Drift: baseline, PSI, alarm

Phát hiện khi traffic không còn giống lúc model được kiểm: so phân bố input và output của các dự đoán gần nhất với baseline của từng model version. Code: [`monitoring/drift.py`](../../../../src/geolife_api/monitoring/drift.py). Chi tiết phép đo: [`measure_aws/drift.ipynb`](../../../../measure_aws/drift.ipynb).

## 1. Kiến trúc

```mermaid
flowchart LR
  api["geolife-api<br/>geolife-worker"] -- "dòng log prediction" --> logs[("CloudWatch Logs")]
  sched["EventBridge Scheduler<br/>mỗi phút"] --> job["geolife-drift<br/>512 MB"]
  logs -- "FilterLogEvents<br/>[now − 6 phút, now − 1 phút)" --> job
  s3[("S3 monitoring/baseline/<br/>model_v=&lt;n&gt;/baseline.json")] --> job
  job -- "dòng log drift (EMF)" --> metric["DriftPSI<br/>theo ModelVersion + tổng"]
  metric --> alarm["alarm geolife-drift-psi<br/>> 0,2"] --> sns["SNS → email"]
```

Mỗi lần chạy: đọc dòng log dự đoán của 5 phút (lùi 1 phút vì log tới sau 10–15 giây), bỏ dòng `source = "precompute"`, gom theo `ModelVersion`, so từng trường với baseline của version đó, phát `DriftPSI` = PSI lớn nhất trong các trường được so.

## 2. Đo được gì

| Loại | Cái gì đổi | Đo được? |
| --- | --- | --- |
| Data drift | Phân bố input P(x): thiết bị ghi thưa hơn, GPS nhiễu hơn | Có: tóm tắt input của mỗi dự đoán |
| Prediction drift | Phân bố output P(ŷ): tỉ lệ abstain tăng | Có: abstain, confidence |
| Concept drift | P(y \| x): người làm ca đêm, nơi ở ban đêm không còn là nhà | Không: GeoLife không có nhãn |

| Cách so hai phân bố | Điểm mạnh | Điểm yếu |
| --- | --- | --- |
| **PSI** | Một số cho mọi loại trường; có ngưỡng quy ước; baseline chỉ là số đếm theo bin | Phụ thuộc cách chia bin; > 0 khi mẫu nhỏ dù cùng phân bố |
| Kolmogorov–Smirnov | Không cần chia bin | Chỉ trường liên tục; mẫu lớn thì chênh lệch nhỏ cũng có p-value rất nhỏ; baseline phải lưu mọi giá trị |
| Jensen–Shannon | Bị chặn trong [0, 1] | Cũng chia bin; không có ngưỡng quy ước |

```
PSI = Σ (a_i − b_i) · ln(a_i / b_i)       b_i, a_i: tỉ lệ dự đoán ở bin i của baseline và của cửa sổ
```

Quy ước: dưới 0,1 coi như không đổi, 0,1–0,2 đổi vừa, trên 0,2 đổi đáng kể. Alarm đặt ở 0,2.

## 3. Trường, bin, baseline

| Trường | Bin |
| --- | --- |
| `inputNPoints`, `inputNDays`, `inputMedianDtS`, `inputNightFrac`, `inputRogKm` | 10 bin theo phân vị của baseline; biên trùng thì gộp |
| `HomeAbstain`, `OfficeAbstain` | 2 bin (0, 1) |
| `HomeConfidence`, `OfficeConfidence` | Như input; chỉ có ở dự đoán không abstain |

Bin theo phân vị để mỗi bin của baseline có khoảng 10% dự đoán, kể cả với phân bố lệch như số điểm. Mỗi bin cộng 0,5 để bin rỗng không làm PSI vô hạn.

**Baseline theo model version**, vì output phụ thuộc model. Lưu ở `s3://<bucket>/monitoring/baseline/model_v=<n>/baseline.json`, ghi một lần bằng `make aws-drift-baseline V=<n> START=... END=...` từ log dự đoán của chính version đó. Version mới có baseline trước khi nhận traffic bằng cách gửi request thẳng vào Lambda version của nó.

## 4. Số mẫu tối thiểu

Hai mẫu cùng phân bố vẫn cho PSI > 0. Với k bin, n_b dự đoán ở baseline và n_a ở cửa sổ, kỳ vọng của PSI khi phân bố không đổi xấp xỉ:

```
(k − 1) · (1/n_b + 1/n_a)  ≤ 0,05   (một phần tư ngưỡng alarm)
```

Trường không thoả thì bị bỏ qua lần đó và ghi lý do; không trường nào được so thì không có datapoint. Với baseline 725 dự đoán: trường 10 bin cần cửa sổ ≥ 240 dự đoán, trường 0 / 1 cần ≥ 21. Trên AWS, PSI đo được khi không có drift (0,004–0,035) khớp giá trị kỳ vọng của công thức (≈ 0,027).

## 5. Lựa chọn

| Lựa chọn | Giá trị | Vì sao |
| --- | --- | --- |
| Đọc log bằng | `FilterLogEvents` | Cần mọi dòng của cửa sổ nhỏ: không có trần 10 000 dòng như Logs Insights, không tính theo GB quét, trả ngay |
| Chu kỳ / cửa sổ | 1 phút / 5 phút | Cửa sổ phải chứa vài trăm dự đoán; traffic thử là các đợt replay dưới 1 phút. Traffic rải đều thì cửa sổ phải dài theo lưu lượng |
| Alarm | Maximum > 0,2, 1 chu kỳ, `notBreaching` | Một lần chạy đã gộp cả cửa sổ; thiếu mẫu thì không có datapoint |
| Lần gọi lỗi | Không thử lại | Lần chạy sau 1 phút tính lại cửa sổ gần nhất |
| Bỏ dự đoán tính sẵn | `source != "precompute"` | Lần chạy tính sẵn chiếm gần hết cửa sổ, làm phân bố là của nhóm tính sẵn, không phải của traffic |

## 6. Mô phỏng drift trên dữ liệu tĩnh

GeoLife dừng ở 2012, nên job drift được thử bằng cách gửi lại chính dữ liệu GeoLife dưới dạng request "dự đoán từ 14 ngày [start, end)", có hoặc không biến đổi. Các khoảng chia ngẫu nhiên thành nửa A (dựng baseline) và nửa B (traffic), cùng phân bố; thứ tự gửi được xáo như traffic thật.

| Kịch bản | user_id | Biến đổi | Mô phỏng |
| --- | --- | --- | --- |
| `sensor` | 10000 + u | Giữ 50% số điểm, nhiễu Gaussian σ = 50 m | Thiết bị ghi thưa hơn, GPS nhiễu hơn |
| `shift` | 20000 + u | Dời mọi điểm 12 giờ | Lịch sinh hoạt đảo ngày ↔ đêm |

Hai bản biến đổi nằm trong bản dữ liệu `v_2` ([`drift_scenarios.py`](../../../../src/geolife_ops/drift_scenarios.py)).

| Pha (v1, 600–770 dự đoán) | Trường lệch nhất | Alarm |
| --- | --- | --- |
| Không biến đổi | Mọi trường ≤ 0,035 | Giữ OK |
| `sensor` | `inputMedianDtS` 0,82, `inputNPoints` 0,26 | ALARM sau 116 s |
| `shift` | `inputNightFrac` 1,12; output gần như không đổi | ALARM sau 100 s |
| Không biến đổi, chỉ giữ user có nhiều điểm | `inputNPoints` 0,13 (gấp 3–4 lần nhiễu) | Giữ OK |

![DriftPSI theo model version khi gửi hai kịch bản](../images/drift_psi.png)

- Drift của input được báo trong khoảng 2 phút và chỉ ra đúng trường bị đổi.
- Với `shift`, model đổi chỗ home và office mà tỉ lệ abstain và confidence không đổi: drift chỉ bắt được qua input.
- Đổi tập user cũng làm PSI tăng dù dữ liệu không kém đi: email drift phải được đọc cùng câu hỏi "traffic có đổi nguồn không".

## 7. Giới hạn

- Không đo được model đúng hay sai; không thấy concept drift khi input và output giữ phân bố cũ.
- PSI không phân biệt dữ liệu kém đi với traffic đổi nguồn.
- Version nhận ít traffic (canary 20%) thường thiếu mẫu; alarm vẫn kêu nhờ PSI lớn nhất trên mọi version.
- Baseline lấy từ dữ liệu lịch sử gửi lại; khi có traffic thật, dựng từ một khoảng traffic đã kiểm là bình thường.
- Cửa sổ 5 phút đặt cho traffic replay.

**Chi phí:** khoảng 1,2 USD/tháng, chủ yếu là 3 metric `DriftPSI`; Lambda chạy mỗi phút chỉ ~0,08 USD.
