# Dữ liệu điểm GPS cho API

Mỗi lần tính cần đọc nhanh điểm của đúng một user, có thể lọc theo khoảng thời gian. Dữ liệu cho API là mỗi user một file parquet trên S3, sort theo thời gian, row group nhỏ.

Code: [`geolife_ops/export_points.py`](../../../../src/geolife_ops/export_points.py) (dựng, upload), [`geolife_api/app/points.py`](../../../../src/geolife_api/app/points.py) (`S3PointStore`, đọc).

## 1. Bố cục

```
s3://geolife-<account_id>-artifacts/data/serving/v_<n>/      (local: data/serving/v_<n>/)
  points/user=<id>.parquet       mỗi user một file, sort theo ts_utc, zstd, row group 131 072 dòng
  manifest.json                  ghi sau cùng: có manifest là bản dựng đủ file
```

| Bản | Nội dung |
| --- | --- |
| `v_1` | Dựng từ `data/preprocess/v_1/points.parquet`: 182 user, 24,1 triệu điểm |
| `v_2` | Mọi file của `v_1` (giữ nguyên từng byte) cộng hai bản biến đổi của mỗi user để thử drift (user 10000 + u, 20000 + u); stack `app` đang đọc bản này (546 user) |

| Cột | Kiểu | Ghi chú |
| --- | --- | --- |
| `user` | `int16` | |
| `ts_utc`, `ts_local` | `timestamp[us]` | Không mang múi giờ; `ts_utc` là UTC |
| `lat`, `lon` | `double` | |
| `tz` | `string` | Signature của model không nhận category |

Thứ tự dòng giữ nguyên như nguồn (đã kiểm sort theo `(user, ts_utc)`), nên kết quả của API khớp chính xác kết quả chạy hàng loạt (`results/`).

`manifest.json` ghi `data_version`, SHA-256 của nguồn, định dạng, schema, và với mỗi user: `n_points`, `first_ts`, `last_ts`, `size`, `sha256`. Dispatcher của lần chạy tính sẵn lấy danh sách user từ đây.

## 2. Chọn bố cục

| Cách | Điểm mạnh | Điểm yếu |
| --- | --- | --- |
| Đọc thẳng `points.parquet`, lọc theo thống kê `user` | Không tạo dữ liệu mới | Row group ~1 triệu dòng (~26 MB): user trung vị vẫn phải tải cả một row group |
| **Mỗi user một file, row group nhỏ** | Chỉ tải dữ liệu của user; thống kê `ts_utc` theo row group cho phép bỏ qua phần ngoài `[start, end)`; đường dẫn suy ra từ `user_id` | Thêm một bước dựng |
| Athena / DuckDB trên S3 | SQL linh hoạt | Athena trễ vài giây mỗi truy vấn và tính theo dữ liệu quét; DuckDB không lợi hơn pyarrow khi chỉ lọc theo một khoá |

## 3. Cách API đọc

```mermaid
sequenceDiagram
  participant API as S3PointStore
  participant S3
  API->>S3: HEAD points/user=153.parquet
  S3-->>API: 200, ContentLength (404 → user_not_found)
  API->>S3: GET Range: 64 KB cuối file
  S3-->>API: footer: schema, min / max ts_utc của từng row group
  Note over API: chọn row group giao [start, end)
  API->>S3: GET Range: các row group đã chọn (gộp thành một đoạn)
  S3-->>API: dữ liệu
  Note over API: lọc từng dòng theo [start, end)
```

- Mỗi lần pyarrow đọc là một GET có `Range` (`S3ObjectFile`); `pre_buffer=True` gộp các column chunk liền nhau, nên mỗi request 2–3 GET bất kể số row group.
- Đọc bằng boto3 thay cho `pyarrow.fs.S3FileSystem` để dùng cùng chuỗi credential với mọi lệnh AWS khác ([`knowledges.md`](../knowledges.md) mục 2).
- Cùng code đọc được thư mục local khi `POINTS_URI` là đường dẫn.

| Tình huống | API |
| --- | --- |
| Không có file của user | `404 user_not_found` |
| Có file, không có điểm trong `[start, end)` | `404 no_points` |
| S3 lỗi khác 404 (thiếu quyền, mất kết nối, file hỏng) | `503 data_unavailable` |

Phân biệt `404` với `503` cần `s3:ListBucket` trên prefix `data/serving/` ([`knowledges.md`](../knowledges.md) mục 3).

## 4. Dựng và upload

Bản dựng ghi một lần, như bản phát hành model: file của user trước, `manifest.json` sau cùng bằng conditional write (`If-None-Match: *`). Bản đã có manifest thì không ghi lại; nội dung khác thì dừng với lỗi, vì dữ liệu khác phải là data version mới. Upload kèm `ChecksumSHA256` để S3 kiểm lại phía server.

```bash
make aws-export-points          # dựng data/serving/v_1/ nếu chưa có, upload
make aws-export-drift-points    # như trên cho v_2
```
