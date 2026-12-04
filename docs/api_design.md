# Thiết kế API: contract-first, version, lỗi

Contract của API là [`openapi.yaml`](openapi.yaml) (OpenAPI 3.1). Trang này giải thích các nguyên tắc đứng sau contract đó; chi tiết từng endpoint, schema và ví dụ nằm trong chính file contract.

## 1. Contract-first

**Là gì.** Viết contract trước: endpoint, tham số, schema của response, mã lỗi, ví dụ. Code và test làm theo contract, không phải contract sinh ra từ code.

**Vì sao.** Phía gọi API và phía viết API thống nhất input / output / lỗi trước khi có code; review được thiết kế mà không phải đọc code; tài liệu và test sinh ra từ cùng một nguồn nên không lệch nhau.

**Trong dự án:**

| Cơ chế | Ở đâu | Bảo đảm gì |
| --- | --- | --- |
| App phục vụ đúng file contract ở `/openapi.json` và Swagger UI `/docs`, thay cho schema FastAPI tự sinh | [`main.py`](../src/geolife_api/app/main.py) (`create_app`) | Tài liệu người dùng thấy là contract, không phải bản suy ra từ code |
| Response model của FastAPI (`schemas.py`) viết theo schema của contract | [`schemas.py`](../src/geolife_api/app/schemas.py) | Response sai kiểu bị chặn ở server |
| Schemathesis sinh request từ contract (cả hợp lệ lẫn không hợp lệ), gọi API đang chạy, kiểm mọi response khớp schema và mã trạng thái đã khai báo | [`tests/integration/test_live_api.py`](../tests/integration/test_live_api.py) | Code và contract không lệch nhau ở những trường hợp không ai viết test tay |

## 2. Hai loại version

| | Version của API | Version của model |
| --- | --- | --- |
| Đổi khi | Contract đổi không tương thích | Thuật toán hoặc tham số đổi |
| Nằm ở | Đường dẫn: `/v1/...` | Trường `model` (`name`, `version`) trong mọi response |
| Client chọn? | Có, bằng đường dẫn | Không: server phục vụ đúng một model version |

Tương thích: thêm endpoint, thêm trường không bắt buộc ở response, thêm tham số không bắt buộc. Không tương thích: bỏ hoặc đổi tên trường, đổi kiểu hay ý nghĩa của trường, thêm giá trị vào một `enum` (client kiểm chặt sẽ từ chối giá trị lạ), đổi mã trạng thái của một trường hợp. Thay đổi không tương thích đi vào `/v2`, `/v1` giữ nguyên tới khi không còn client.

Model version không nằm trong đường dẫn vì chọn model là việc của bên vận hành, không phải của client; client vẫn biết kết quả đến từ model nào để so sánh hoặc báo lỗi.

## 3. Request

- **Client chỉ gửi `userId`** và tuỳ chọn `start` / `end`. Server tự đọc điểm GPS của user: client không phải gửi hàng triệu điểm, và mọi lần gọi dùng cùng một nguồn dữ liệu đã làm sạch ([`preprocess_v1.md`](preprocess_v1.md)).
- **Thời gian theo ISO 8601, bắt buộc có offset** (`2008-10-23T02:53:04Z`). Thời điểm không có offset bị từ chối thay vì đoán múi giờ: dữ liệu lưu theo UTC còn giờ trong ngày của model là giờ local ([`eda_findings.md`](eda_findings.md) mục 8), đoán sai thì lệch cả khung đêm.
- **Toạ độ WGS84**, độ thập phân.
- **Đọc kết quả lưu sẵn bằng `GET`, tính bằng `POST`.** `GET /v1/users/{userId}/prediction` chỉ nhận `userId` và không chạy model: đọc kết quả trên toàn bộ điểm của user mà server đã tính trước, kèm trường `precomputed` (tính lúc nào, bởi model và bản dữ liệu nào, hết hạn lúc nào). `POST /v1/users/{userId}/predictions` luôn chạy model. Hai đường dùng cùng schema kết quả, nên client xử lý response như nhau ([`precompute.md`](infra/lambda/precompute/precompute.md)).

## 4. Lỗi

Mọi lỗi có cùng một dạng, kể cả lỗi kiểm tham số của framework và lỗi không lường trước:

```json
{"error": {"code": "invalid_time_range", "message": "start must be before end"}}
```

`code` là giá trị trong một danh sách cố định của contract; client rẽ nhánh theo `code`. `message` dành cho người đọc và có thể đổi.

| Mã | `code` | Khi nào | Client nên |
| --- | --- | --- | --- |
| `400` | `invalid_request`, `invalid_time_range` | Tham số sai kiểu, sai định dạng thời gian; `start` không trước `end` | Sửa request |
| `401` / `403` | `unauthorized`, `forbidden` | Thiếu hoặc sai token; tài khoản không được phép | Đăng nhập lại / xin quyền |
| `404` | `user_not_found`, `no_points` | User không có trong dữ liệu; không có điểm nào trong khoảng thời gian | Đổi user hoặc khoảng thời gian |
| `404` | `not_precomputed`, `precomputed_stale` | `GET` kết quả lưu sẵn: chưa có kết quả; kết quả của model / bản dữ liệu không còn phục vụ hoặc đã hết hạn | Gọi `POST /v1/users/{userId}/predictions` |
| `500` | `internal_error` | Lỗi không lường trước; chi tiết chỉ ghi vào log server | Báo lỗi |
| `503` | `model_unavailable`, `data_unavailable` | Model chưa nạp xong; không đọc được nguồn dữ liệu | Thử lại sau |
| `503` | `precomputed_unavailable` | `GET` kết quả lưu sẵn: không đọc được bảng kết quả | Gọi `POST /v1/users/{userId}/predictions` |

Lỗi kiểm tham số của FastAPI mặc định là `422` với định dạng riêng; [`errors.py`](../src/geolife_api/app/errors.py) đổi thành `400 invalid_request` theo dạng chung. Exception không bắt trả `500` với message cố định, không lộ stack trace.

## 5. Không đủ dữ liệu không phải lỗi

User có điểm nhưng quá ít (vài điểm, chỉ đang di chuyển, chưa đủ số đêm) nhận `200`; role tương ứng là abstain kèm lý do thay vì toạ độ. `4xx` chỉ dành cho request sai hoặc không có điểm nào để chạy.

Lý do: model đã chạy xong và trả lời "không đủ căn cứ", khác với request hỏng. Client tách được hai trường hợp mà không phải đọc `message`; tỉ lệ abstain theo lý do cũng là một chỉ số của dữ liệu đầu vào. Dự đoán và abstain loại trừ nhau trong schema (`oneOf`): dự đoán luôn có toạ độ và `confidence`, abstain chỉ có `abstain_reason`.

## 6. Health

`GET /v1/health` trả `200` khi model đã nạp và nguồn dữ liệu đọc được, `503` khi một trong hai chưa sẵn sàng, kèm hai cờ `model_loaded`, `data_available` để biết thiếu gì. Endpoint không cần xác thực để công cụ giám sát gọi được.
