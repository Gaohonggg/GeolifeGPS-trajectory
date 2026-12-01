# Drift: baseline, PSI, alarm

Trang này mô tả cách API phát hiện khi traffic không còn giống lúc model được kiểm: so gì, so bằng cách nào, khi nào báo, và vì sao các con số được chọn như vậy. Số đo lấy trên stack `app` đang chạy bằng notebook [`measure_aws/drift.ipynb`](../../../../measure_aws/drift.ipynb); bảng và hình dưới đây lấy từ notebook đó. Dòng log dự đoán mà job drift đọc được mô tả ở [`monitoring.md`](monitoring.md) mục 2.

## 1. Drift là gì, đo được gì

Model được chọn tham số và kiểm trên một phân bố dữ liệu. Khi dữ liệu lúc chạy khác phân bố đó, kết quả kiểm không còn đảm bảo gì.

| Loại | Cái gì đổi | Ví dụ trong bài toán | Đo được ở đây? |
| --- | --- | --- | --- |
| Data drift | Phân bố input P(x) | Thiết bị ghi thưa hơn, GPS nhiễu hơn | Có: tóm tắt input của mỗi request |
| Prediction drift | Phân bố output P(ŷ) | Tỉ lệ abstain của office tăng | Có: abstain, confidence |
| Concept drift | Quan hệ giữa input và nhãn P(y \| x) | Người làm ca đêm: nơi ở ban đêm không còn là nhà | Không: GeoLife không có nhãn home / office |

Không có nhãn thì không đo được accuracy, nên không phát hiện trực tiếp được concept drift. Job drift theo dõi hai thứ đo được: phân bố input và phân bố output. Output đổi trong khi input không đổi là dấu hiệu gián tiếp duy nhất của concept drift mà hệ thống thấy được.

**Cách so hai phân bố.** Mỗi trường được so riêng giữa baseline và cửa sổ gần nhất:

| Cách | Điểm mạnh | Điểm yếu |
| --- | --- | --- |
| **PSI (population stability index)** | Một số cho mọi loại trường (liên tục, rời rạc, 0 / 1); có ngưỡng quy ước; baseline chỉ cần lưu số đếm theo bin | Phụ thuộc cách chia bin; vẫn lớn hơn 0 khi hai mẫu cùng phân bố, nhất là mẫu nhỏ |
| Kiểm định Kolmogorov–Smirnov | Không cần chia bin | Chỉ cho trường liên tục; với mẫu lớn, chênh lệch nhỏ không đáng kể vẫn có p-value rất nhỏ; baseline phải lưu toàn bộ giá trị |
| Khoảng cách Jensen–Shannon | Bị chặn trong [0, 1], đối xứng | Cũng phải chia bin; không có ngưỡng quy ước |

**Chọn PSI.** Với k bin, b_i và a_i là tỉ lệ dự đoán rơi vào bin i ở baseline và ở cửa sổ:

```
PSI = Σ (a_i − b_i) · ln(a_i / b_i)
```

Quy ước hay dùng: dưới 0,1 coi như không đổi, 0,1–0,2 đổi vừa, trên 0,2 đổi đáng kể. Alarm đặt ở 0,2.

## 2. Trường được so

Chín trường của dòng log dự đoán ([`monitoring.md`](monitoring.md) mục 2):

| Nhóm | Trường | Bin |
| --- | --- | --- |
| Tóm tắt input | `inputNPoints`, `inputNDays`, `inputMedianDtS`, `inputNightFrac`, `inputRogKm` | 10 bin theo phân vị 10%, 20%, …, 90% của baseline; biên trùng thì gộp (vd. số ngày là số nguyên) |
| Output | `HomeAbstain`, `OfficeAbstain` | 2 bin (0, 1) |
| Output | `HomeConfidence`, `OfficeConfidence` | Như tóm tắt input; chỉ có ở dự đoán không abstain |

Bin theo phân vị để mỗi bin của baseline chứa khoảng 10% dự đoán: phân bố lệch như số điểm (vài trăm tới vài trăm nghìn) vẫn có đủ bin ở vùng đông. Mỗi bin cộng thêm 0,5 khi tính tỉ lệ, để bin rỗng ở một phía không làm PSI vô hạn.

## 3. Baseline

Baseline của registry version n là biên bin và số dự đoán mỗi bin của từng trường, lấy từ dòng log dự đoán của chính version n trong một khoảng tham chiếu. Mỗi version một baseline vì output phụ thuộc model: cùng một input, `stay_point` và `dbscan` abstain với tỉ lệ khác nhau.

- Nằm ở `s3://<bucket>/monitoring/baseline/model_v=<n>/baseline.json`, ghi một lần như bản phát hành model ([`../../../src/geolife_api/monitoring/drift.py`](../../../../src/geolife_api/monitoring/drift.py)).
- Dựng bằng `make aws-drift-baseline V=<n> START=... END=...` từ log của khoảng [START, END). Khoảng tham chiếu là traffic được coi là bình thường của version đó.
- Version mới có baseline trước khi nhận traffic: gửi request thẳng vào Lambda version chứa nó (như D2), không phải chờ canary.

## 4. Số mẫu tối thiểu

Hai mẫu lấy từ cùng một phân bố vẫn cho PSI > 0. Với k bin, n_b dự đoán ở baseline và n_a ở cửa sổ, kỳ vọng của PSI khi phân bố không đổi xấp xỉ

```
(k − 1) · (1/n_b + 1/n_a)
```

Một trường chỉ được so khi giá trị này không quá 0,05 (một phần tư ngưỡng alarm), để PSI vượt 0,2 là do phân bố đổi chứ không do thiếu mẫu. Cửa sổ thiếu mẫu thì trường đó bị bỏ qua và ghi lý do; không trường nào được so thì không có datapoint.

| Baseline | Trường 10 bin, cửa sổ cần | Trường 0 / 1, cửa sổ cần |
| --- | --- | --- |
| 725 dự đoán (như D2) | ≥ 240 | ≥ 21 |
| 400 dự đoán | ≥ 328 | ≥ 22 |
| 180 dự đoán | không so được | ≥ 23 |

## 5. Job drift và alarm

```mermaid
flowchart LR
  api["geolife-api<br/>geolife-worker"] -- "dòng log prediction" --> logs[("CloudWatch Logs")]
  sched["EventBridge Scheduler<br/>mỗi phút"] --> job["geolife-drift"]
  logs -- "FilterLogEvents<br/>5 phút gần nhất" --> job
  s3[("S3<br/>baseline theo version")] --> job
  job -- "dòng log drift (EMF)" --> metric["metric DriftPSI"]
  metric --> alarm["alarm geolife-drift-psi<br/>> 0,2"] --> sns["SNS → email"]
```

Mỗi lần chạy, function `geolife-drift` (cùng image với API, handler `geolife_api.monitoring.drift.handler`, 512 MB):

1. Đọc dòng log dự đoán của api và worker trong [now − 6 phút, now − 1 phút). Lùi 1 phút vì dòng log tới CloudWatch Logs sau 10–15 giây ([`monitoring.md`](monitoring.md) M2).
2. Gom theo `ModelVersion`; version chưa có baseline thì ghi `no_baseline`.
3. So từng trường với baseline của version đó (mục 4), ghi một dòng log `event = "drift"` mỗi version với PSI từng trường và trường bị bỏ qua.
4. Dòng có ít nhất một trường được so là document EMF với metric `DriftPSI` = PSI lớn nhất trong các trường, theo hai tập dimension: `ModelVersion` (dashboard) và không dimension (alarm, nên là PSI lớn nhất trên mọi version).

| Lựa chọn | Giá trị | Vì sao |
| --- | --- | --- |
| Đọc log bằng | `FilterLogEvents` | Cửa sổ nhỏ, cần mọi dòng chứ không cần gộp: không có trần 10 000 dòng như Logs Insights, không tính tiền theo GB quét, trả kết quả ngay chứ không phải chờ truy vấn chạy |
| Chu kỳ / cửa sổ | 1 phút / 5 phút | Cửa sổ phải chứa vài trăm dự đoán (mục 4). Traffic của API là các đợt replay, mỗi đợt vài trăm request trong dưới 1 phút, nên 5 phút đã chứa trọn một đợt. Cửa sổ dài hơn không đổi PSI của một đợt, chỉ kéo dài thời gian alarm còn kêu sau đợt đó. Traffic rải đều thì cửa sổ phải dài theo lưu lượng |
| Alarm | `DriftPSI` (không dimension) Maximum > 0,2, 1 chu kỳ 1 phút; `notBreaching` | Một lần chạy đã gộp cả cửa sổ nên không cần "M trong N"; không đủ mẫu thì không có datapoint, coi là bình thường |
| Lần gọi lỗi | Không thử lại | Lần chạy sau 1 phút tính lại cửa sổ gần nhất; alarm `geolife-drift-errors` báo khi function lỗi |

Dashboard `geolife`, hàng 4: `DriftPSI` theo model version kèm ngưỡng; bảng PSI theo trường của các lần chạy gần nhất (Logs Insights trên log group của job); trạng thái mọi alarm. `make aws-drift` chạy job ngay trên cửa sổ gần nhất, hoặc trên `START` / `END`.

**Khi nhận email.** Bảng trên dashboard cho biết version nào, trường nào lệch. Trường input lệch: xem nguồn dữ liệu (thiết bị, cách ghi) đổi gì. Chỉ output lệch: model đang gặp kiểu hành vi nó không giả định; đọc lý do abstain trong log dự đoán. Version mới đang canary lệch còn version cũ thì không: giảm `canary_weight`.

## 6. Mô phỏng drift trên dữ liệu tĩnh

GeoLife dừng ở 2012, không có traffic mới để chờ drift xảy ra. Thử job drift bằng cách gửi lại chính dữ liệu GeoLife dưới dạng request, có hoặc không biến đổi.

**Request.** "Dự đoán home / office của user u từ điểm trong 14 ngày [start, end)". Các khoảng 14 ngày nối tiếp nhau tính từ thứ Hai 2007-01-01; mỗi (user, khoảng) có điểm là một request. Từ "cửa sổ" trong trang này chỉ dùng cho cửa sổ thời gian của job drift. 14 ngày đủ để model gặp ngưỡng 3 đêm / 3 ngày làm việc (`stay_point`; `dbscan` cần 2), nên phần lớn request có output.

**Hai nửa.** Các khoảng chia ngẫu nhiên thành nửa A (dựng baseline) và nửa B (traffic ở các bước sau). Hai nửa cùng phân bố, nên PSI giữa chúng chỉ là nhiễu do lấy mẫu; khác biệt ở các kịch bản drift đến từ phép biến đổi, không đến từ việc đổi user hay đổi thời kỳ.

**Thứ tự gửi** trong mỗi nửa được xáo ngẫu nhiên, như traffic thật xen kẽ giữa các user. Cửa sổ của job có thể chỉ chứa một phần của một đợt gửi, và phần đó phải là mẫu ngẫu nhiên của cả đợt. Gửi theo thứ tự `user_id` thì đầu và cuối đợt là hai nhóm user khác nhau: trong một lần đo thử như vậy, phần cuối đợt (147 dự đoán) cho PSI 0,12–0,15 dù dữ liệu không bị biến đổi.

**Mỗi pha bắt đầu sạch:** trước khi gửi, notebook chờ tới khi cửa sổ của job không còn dự đoán nào và alarm ở OK.

**Kịch bản** ([`src/geolife_ops/drift_scenarios.py`](../../../../src/geolife_ops/drift_scenarios.py)). Mỗi user u có thêm hai bản biến đổi trong bản dữ liệu điểm `v_2`; mọi file của `v_1` giữ nguyên từng byte:

| Kịch bản | user_id | Biến đổi | Mô phỏng | Dự kiến lệch |
| --- | --- | --- | --- | --- |
| `sensor` | 10000 + u | Giữ ngẫu nhiên 50% số điểm; nhiễu Gaussian σ = 50 m trên mỗi trục toạ độ | Thiết bị ghi thưa hơn (tiết kiệm pin), GPS nhiễu hơn | Input: số điểm, khoảng lấy mẫu |
| `shift` | 20000 + u | Dời mọi điểm 12 giờ | Cùng nơi chốn, lịch sinh hoạt đảo ngày ↔ đêm | Tỉ lệ điểm ban đêm và output (home theo giờ đêm, office theo giờ hành chính) |

Nhiễu 50 m lớn hơn mức dao động khi đứng yên mà EDA thấy ở phần lớn điểm (vài chục mét, [`eda_findings.md`](../../../eda_findings.md) mục 14), nên đây là GPS kém đi rõ rệt chứ không phải mức nhiễu sẵn có.

`make aws-export-drift-points` dựng và upload `data/serving/v_2/`; stack `app` đặt `data_version = 2`.

## 7. Kết quả đo

Đo ngày 2026-12-01, image `6e23ef63e5bd`; alias `live` ở Lambda version 14 (registry v1, `stay_point`) chia 20% sang version 15 (registry v3, `dbscan`); job drift chạy mỗi phút với cửa sổ 5 phút. Mỗi D tương ứng một bước B của notebook.

### D1. Các khoảng 14 ngày được gửi

| Nửa | Khoảng | User | Số điểm p10 / p50 / p90 |
| --- | --- | --- | --- |
| A (baseline) | 725 | 156 | 375 / 9 719 / 36 956 |
| B (traffic) | 772 | 157 | 376 / 11 151 / 40 709 |

1 497 khoảng của 182 user, từ 2007-04-09 tới 2012-08-06. Hai nửa có cỡ và phân bố số điểm gần nhau.

### D2. Baseline

**Xét:** gửi 725 khoảng của nửa A thẳng vào Lambda version 14 rồi version 15 (mỗi lượt khoảng 40 giây, 8 request cùng lúc, tất cả `200`).

| Trường | v1: dự đoán / bin / cửa sổ cần | v3: dự đoán / bin / cửa sổ cần |
| --- | --- | --- |
| `inputNPoints`, `inputNDays`, `inputRogKm` | 725 / 10 / ≥ 240 | 725 / 10 / ≥ 240 |
| `inputMedianDtS` | 725 / 6 / ≥ 116 | 725 / 6 / ≥ 116 |
| `inputNightFrac` | 725 / 9 / ≥ 206 | 725 / 9 / ≥ 206 |
| `HomeAbstain`, `OfficeAbstain` | 725 / 2 / ≥ 21 | 725 / 2 / ≥ 21 |
| `HomeConfidence` | 249 / 8 / ≥ 320 | 361 / 5 / ≥ 103 |
| `OfficeConfidence` | 166 / 8 / ≥ 894 | 246 / 7 / ≥ 235 |

**Output cho thấy:**

- Khoảng lấy mẫu chỉ còn 6 bin: trung vị khoảng lấy mẫu của một request dồn vào vài giá trị giây nguyên (thiết bị ghi theo nhịp cố định), nên nhiều phân vị trùng nhau.
- Với khoảng 14 ngày, `stay_point` abstain home ở 66% và office ở 77% số request; `dbscan` (cần 2 đêm thay vì 3) abstain ít hơn: 50% và 66%. Confidence chỉ có ở phần không abstain nên baseline của nó nhỏ; confidence office của v1 cần cửa sổ ≥ 894 dự đoán, gần như không bao giờ được so.

**⇒** Trường input và abstain được so ở mọi cửa sổ vài trăm dự đoán; confidence chỉ là tín hiệu phụ.

### D3. Không có drift

**Xét:** 772 khoảng của nửa B qua HTTP API (65 giây, tất cả `200`); alias `live` chia 621 dự đoán cho v1, 149 cho v3.

| Trường | v1 | v3 |
| --- | --- | --- |
| `inputNPoints` | 0,033 | thiếu mẫu (149 < 240) |
| `inputNDays` | 0,033 | thiếu mẫu |
| `inputMedianDtS` | 0,004 | 0,023 |
| `inputNightFrac` | 0,025 | thiếu mẫu (149 < 206) |
| `inputRogKm` | 0,035 | thiếu mẫu |
| `HomeAbstain` | 0,013 | 0,017 |
| `OfficeAbstain` | 0,010 | 0,018 |
| `HomeConfidence`, `OfficeConfidence` | thiếu mẫu | thiếu mẫu |

Các lần chạy theo lịch đọc trọn pha cho `DriftPSI` 0,021–0,034; hai lần chạy chỉ thấy đầu hoặc cuối pha cho tối đa 0,14 (v3, 38 dự đoán). Alarm giữ OK.

**Output cho thấy:**

- PSI của v1 nằm trong 0,004–0,035, quanh giá trị kỳ vọng khi phân bố không đổi: 9 × (1/725 + 1/621) ≈ 0,027 với trường 10 bin. Công thức ở mục 4 khớp với số đo.
- v3 chỉ nhận 20% traffic nên phần lớn trường thiếu mẫu và bị bỏ qua, đúng như luật số mẫu tối thiểu; các trường được so dưới 0,02.
- Cửa sổ chỉ chứa một phần pha thì ít mẫu hơn nên PSI dao động mạnh hơn, nhưng vẫn dưới ngưỡng.

**⇒** Traffic cùng phân bố không làm alarm kêu; ngưỡng 0,2 cách xa nhiễu do lấy mẫu.

### D4. Drift của input: `sensor`

**Xét:** cùng 772 khoảng của nửa B, gửi cho user `10000 + u` (50% số điểm, nhiễu 50 m).

| Trường | v1 | v3 |
| --- | --- | --- |
| `inputMedianDtS` | **0,821** | **0,365** |
| `inputNPoints` | **0,259** | thiếu mẫu (150 < 240) |
| `inputNDays`, `inputNightFrac`, `inputRogKm` | 0,035–0,037 | thiếu mẫu |
| `HomeAbstain`, `OfficeAbstain` | 0,008; 0,007 | 0,001; 0,009 |

| Gửi xong | Alarm → ALARM | Alarm → OK |
| --- | --- | --- |
| 10:28:13 | 10:30:09 (sau 116 giây) | 10:40:09 (sau 716 giây) |

**Output cho thấy:**

- Đúng hai trường do phép biến đổi tác động vượt ngưỡng: khoảng lấy mẫu dài gấp đôi, số điểm còn một nửa. Nhiễu 50 m gần như không đổi bán kính hồi chuyển và không đổi tỉ lệ abstain.
- ALARM sau 116 giây: chờ lần chạy kế tiếp (tối đa 60 giây) cộng lag 60 giây.
- OK sau 716 giây: pha ra khỏi cửa sổ sau khoảng 6 phút; sau đó các lần chạy không còn dự đoán nào nên không có datapoint, và khi thiếu datapoint CloudWatch còn xét lại các datapoint vượt ngưỡng gần nhất thêm khoảng 6 phút trước khi về OK.

**⇒** Drift của input được báo trong khoảng 2 phút, chỉ ra đúng trường bị đổi.

### D5. Drift khi lịch sinh hoạt đổi: `shift`

**Xét:** cùng 772 khoảng, dời 12 giờ, gửi cho user `20000 + u`.

| Trường | v1 | v3 |
| --- | --- | --- |
| `inputNightFrac` | **1,117** | thiếu mẫu (130 < 206) |
| `inputNPoints`, `inputNDays`, `inputMedianDtS`, `inputRogKm` | 0,004–0,040 | `inputMedianDtS` 0,024; còn lại thiếu mẫu |
| `HomeAbstain` | 0,055 | 0,080 |
| `OfficeAbstain` | 0,009 | 0,017 |

| Gửi xong | Alarm → ALARM | Alarm → OK |
| --- | --- | --- |
| 10:41:29 | 10:43:09 (sau 100 giây) | 10:48:09 (sau 400 giây) |

**Output cho thấy:**

- Chỉ tỉ lệ điểm ban đêm lệch, rất mạnh; số điểm, khoảng lấy mẫu, bán kính hồi chuyển giữ nguyên.
- Output gần như không đổi phân bố. Model vẫn tìm được home và office, chỉ là đổi chỗ cho nhau (home theo giờ đêm rơi vào nơi làm việc); tỉ lệ abstain và confidence không thấy được việc đổi chỗ đó.
- v3 không báo: 130 dự đoán dưới số mẫu tối thiểu của tỉ lệ điểm đêm, các trường được so của nó dưới 0,08. Alarm vẫn kêu vì đọc PSI lớn nhất trên mọi version.
- Về OK nhanh hơn D4 (400 so với 716 giây): các lần chạy cuối còn vài chục dự đoán với PSI dưới ngưỡng, tức có datapoint không vượt ngưỡng, nên alarm về OK ngay thay vì chờ như khi thiếu datapoint.

**⇒** Việc đổi lịch sinh hoạt chỉ được phát hiện qua input. Nếu input giữ nguyên phân bố mà model trả sai chỗ, job drift không thấy.

### D6. Phân bố theo bin và PSI theo thời gian

![Tỉ lệ dự đoán v1 theo bin của baseline](../images/drift_bins.png)

![DriftPSI theo model version trong D4, D5](../images/drift_psi.png)

- B3 bám sát baseline ở mọi trường; B4 dồn khoảng lấy mẫu sang bin cao (bin 1 gần như rỗng) và số điểm sang bin thấp; B5 dồn tỉ lệ điểm đêm ra hai đầu (bin 1 từ 30% còn 10%, bin 8 từ 10% lên 35%).
- Tỉ lệ abstain office gần như không đổi qua cả ba pha.
- `DriftPSI` của v1 vượt ngưỡng suốt thời gian pha nằm trong cửa sổ rồi rơi về dưới ngưỡng; v3 chỉ vượt ở D4.

### D7. Đổi tập user cũng làm PSI tăng

**Xét:** lấy lại các dự đoán v1 của D3 (không biến đổi gì), chỉ giữ 91 user có tổng số điểm trên trung vị: 507 trên 622 dự đoán.

| Trường | `inputNPoints` | `inputMedianDtS` | `inputNDays` | `inputNightFrac`, `HomeAbstain` | `OfficeAbstain` | `inputRogKm` |
| --- | --- | --- | --- | --- | --- | --- |
| PSI | 0,131 | 0,091 | 0,086 | 0,049 | 0,040 | 0,037 |

**Output cho thấy:** PSI tăng gấp 3–4 lần so với D3 dù dữ liệu không bị biến đổi, chỉ vì traffic đến từ một nhóm user. Chưa vượt 0,2 vì nhóm này đã chiếm 82% traffic; traffic dịch hẳn sang một nhóm nhỏ hơn thì PSI tăng tiếp.

**⇒** Email drift phải được đọc cùng câu hỏi "traffic có đổi nguồn không" trước khi kết luận dữ liệu kém đi.

## 8. Giới hạn

- **Không đo được model đúng hay sai.** Job drift báo input hoặc output đổi phân bố; không báo được accuracy giảm, và không thấy concept drift khi input và output vẫn giữ phân bố cũ.
- **PSI không phân biệt nguyên nhân.** Dữ liệu kém đi và traffic đến từ nhóm user khác cùng làm PSI tăng (D7). Email drift là lời nhắc đi xem, không phải kết luận.
- **Output đang so không thấy việc đổi chỗ home / office.** Trong D5 model đổi chỗ home và office mà tỉ lệ abstain, confidence gần như không đổi; drift chỉ bị bắt qua input. Theo dõi toạ độ dự đoán thì cần dữ liệu riêng của từng user, không gộp được thành một phân bố chung.
- **Cần đủ mẫu.** Version nhận ít traffic (canary 20%) không đủ mẫu cho phần lớn trường, nên drift của riêng nó có thể bị bỏ sót (D5: v3 không báo). Alarm vẫn kêu nhờ version kia; muốn theo dõi riêng version ít traffic thì kéo dài cửa sổ hoặc dựng baseline với ít bin hơn.
- **Một ngưỡng cho mọi trường, lấy PSI lớn nhất.** So 7–9 trường mỗi lần chạy thì khả năng một trường vượt ngưỡng do ngẫu nhiên cao hơn khi so một trường; luật số mẫu tối thiểu (mục 4) giữ phần nhiễu này nhỏ.
- **Baseline lấy từ dữ liệu lịch sử gửi lại, không phải từ traffic thật.** Khi có traffic thật, baseline nên dựng từ một khoảng traffic đã được kiểm là bình thường.
- **Cửa sổ 5 phút đặt cho traffic replay.** Traffic thật rải đều thì phải chọn cửa sổ theo lưu lượng để mỗi lần chạy có vài trăm dự đoán; cửa sổ dài thì alarm kêu lâu hơn sau khi drift đã hết.
- **Thời gian về OK phụ thuộc dữ liệu cuối.** Hết dự đoán thì không có datapoint, CloudWatch xét lại datapoint vượt ngưỡng gần nhất nên về OK chậm hơn khoảng 6 phút so với khi còn datapoint dưới ngưỡng (D4, D5).
- **`FilterLogEvents` đọc mọi dòng của cửa sổ.** Với vài trăm tới vài nghìn dự đoán mỗi cửa sổ thì nhanh (trung vị 0,25 giây mỗi lần chạy); lưu lượng lớn hơn nhiều thì nên gộp số đếm theo bin ngay khi ghi log, hoặc dùng Logs Insights để gộp phía server.
- **Kịch bản drift là phép biến đổi đơn giản** (bỏ điểm ngẫu nhiên, nhiễu độc lập từng điểm, dời giờ đều), không phải thay đổi thiết bị hay hành vi có thật.

## 9. Chi phí

### D8. Phần chi phí do job drift thêm vào

**Xét:** dòng `platform.report` của 65 lần chạy trong lúc đo; giá của `ap-southeast-1` lấy từ AWS Price List API.

| Mục | Số lượng | USD / tháng |
| --- | --- | --- |
| Lambda: lần chạy mỗi phút (khoảng 0,25 giây, 512 MB) | 43 200 | 0,08 |
| Metric `DriftPSI` (v1, v3, không dimension) | 3 | 0,90 |
| Alarm (`geolife-drift-psi`, `geolife-drift-errors`) | 2 | 0,20 |
| Dòng log `drift` (852 byte mỗi dòng, một version mỗi lần chạy) | 0,034 GB | 0,02 |
| **Tổng** | | **khoảng 1,2** |

**Output cho thấy:** mỗi lần chạy dùng 217 MB trên 512 MB; một lần chạy mất 16 giây vì đọc log chậm, vẫn xa timeout 120 giây. Phần lớn chi phí là metric; chạy mỗi phút thay vì mỗi 5 phút chỉ thêm khoảng 0,06 USD.

**⇒** Job drift thêm khoảng 1,2 USD / tháng vào phần monitoring; mỗi registry version mới có baseline thêm một metric `DriftPSI`.
