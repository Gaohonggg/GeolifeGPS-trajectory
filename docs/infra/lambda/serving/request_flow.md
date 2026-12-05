# Một request đi qua API Gateway, Lambda và FastAPI

Lambda là **nơi chạy code**, FastAPI là **code được chạy**. Lambda bật một execution environment từ image, gọi một hàm Python với một dict và nhận lại một dict; nó không biết HTTP, route hay định dạng lỗi. FastAPI khớp route, kiểm tham số, chạy model và trả lỗi theo [`openapi.yaml`](../../../openapi.yaml); nó không biết mình chạy ở đâu.

Code: [`lambda_handlers.py`](../../../../src/geolife_api/lambda_handlers.py), [`app/main.py`](../../../../src/geolife_api/app/main.py), [`docker/api.Dockerfile`](../../../../docker/api.Dockerfile).

## 1. Các khâu

```mermaid
flowchart LR
  client["Client"]
  gw["API Gateway<br/>HTTP API"]
  svc["Dịch vụ Lambda<br/>alias live → version"]
  subgraph env["Execution environment (container từ image)"]
    ric["awslambdaric"]
    handler["handler<br/>lambda_handlers.api"]
    mangum["Mangum"]
    app["FastAPI app"]
  end
  s3[("S3<br/>data/serving/v_2<br/>models/…")]

  client -- "HTTP" --> gw
  gw -- "Invoke: event JSON (payload v2)" --> svc
  svc -- "event" --> ric --> handler --> mangum -- "request ASGI" --> app
  app -- "HEAD / GET Range" --> s3
  app -- "response" --> mangum -- "dict" --> handler --> ric --> svc
  svc -- "dict" --> gw -- "HTTP" --> client
```

| Vai trò | Local (`make api`) | AWS |
| --- | --- | --- |
| Nhận kết nối HTTP | uvicorn | API Gateway |
| Giữ process Python sống giữa các request | uvicorn | Lambda (execution environment) |
| HTTP → request ASGI | uvicorn | API Gateway đổi HTTP thành event, Mangum đổi event thành ASGI |
| Route, kiểm tham số, đọc điểm, chạy model, lỗi | **FastAPI** | **FastAPI** (cùng code) |

Giữ FastAPI thay vì viết route trong handler: một app cho local và AWS, chạy cùng bộ test contract trên cả hai.

## 2. Ví dụ: `POST /v1/users/5/predictions?start=2009-01-01T00:00:00Z`

```mermaid
sequenceDiagram
  autonumber
  participant C as Client
  participant G as API Gateway
  participant L as Dịch vụ Lambda
  participant E as Environment
  participant S as S3

  C->>G: POST /v1/users/5/predictions?start=…
  G->>G: throttling (vượt: 429, không gọi Lambda)
  G->>L: Invoke geolife-api:live, event payload v2, chờ tối đa 30 s
  L->>L: alias live → chọn version theo trọng số
  alt có environment rảnh của version đó
    L->>E: giao event
  else cold start
    L->>E: dựng environment, pha init: import, nạp model (thread nền), dựng app
    L->>E: giao event khi init xong
  end
  E->>S: HEAD points/user=5.parquet (404 → user_not_found)
  E->>S: GET Range: footer, rồi các row group giao [start, end)
  E->>E: lọc dòng, model.predict
  E-->>L: {statusCode: 200, headers, body}
  L-->>G: dict
  G-->>C: HTTP 200 JSON
```

**Event mà handler nhận** (rút gọn):

```json
{
  "version": "2.0",
  "rawPath": "/v1/users/5/predictions",
  "rawQueryString": "start=2009-01-01T00:00:00Z",
  "headers": {"host": "abc123.execute-api.ap-southeast-1.amazonaws.com"},
  "requestContext": {"http": {"method": "POST"}, "requestId": "Xyz123=", "stage": "$default"},
  "isBase64Encoded": false
}
```

**Pha init** chạy một lần cho mỗi environment; model ở lại trong RAM cho mọi request sau:

```
ENTRYPOINT python -m awslambdaric geolife_api.lambda_handlers.api
  _init(): Settings (MODEL_URI, POINTS_URI)
           ModelLoader mở thread nền: tải model từ S3, nạp, chạy thử một lần
           luồng chính: S3PointStore, create_app(state), Mangum(app, lifespan="off")
           chờ thread tới hạn INIT_BUDGET_S = 8,5 s rồi kết thúc init
           (model chưa xong thì request đầu chờ phần còn lại)
```

Hạn 8,5 s giữ pha init dưới trần 10 s của Lambda ([`knowledges.md`](../knowledges.md) mục 19–20). Response đầu tiên của mỗi environment có header `x-cold-start: 1`.

**Event không phải HTTP.** Reader gọi thẳng function API với `{"kind": "compute", "user_id": N}` khi bảng kết quả trượt; handler nhận ra event này, chạy model và ghi bảng mà không qua Mangum ([`precompute.md`](../precompute/precompute.md)).

## 3. Lỗi ở từng khâu

| Tình huống | Khâu | Client nhận |
| --- | --- | --- |
| Vượt throttling của stage | API Gateway | `429`, body của AWS |
| Vượt reserved concurrency | Dịch vụ Lambda | `503 Service Unavailable` của API Gateway |
| Tham số sai kiểu, thời gian sai định dạng | FastAPI | `400 invalid_request` |
| User không có file trên S3 | FastAPI | `404 user_not_found` |
| S3 lỗi quyền, mất kết nối | `S3PointStore` | `503 data_unavailable` |
| Nạp model lỗi | Handler | `503 model_unavailable`; thread nạp lại, request sau chờ lần nạp mới |
| Init lỗi vì lý do khác, function quá timeout hoặc hết RAM | Dịch vụ Lambda | `500` của API Gateway |
| Không có kết quả sau 30 s | API Gateway | `503` của API Gateway |

Ba dòng cuối và hai dòng đầu không đi qua code của dự án, nên không có định dạng lỗi của contract.

## 4. Đường vào thứ hai: Function URL của alias `challenger`

```mermaid
flowchart LR
  dev(["make aws-call-challenger"]) -->|"curl ký SigV4"| url["Function URL<br/>AWS_IAM"]
  url -->|"chữ ký sai: 403"| x(["code không chạy"])
  url --> chal["alias challenger"] --> v["version của @challenger"]
```

Function URL gửi event cùng định dạng payload v2, nên handler xử lý y hệt. Không có throttling của stage, không có access log; timeout là timeout của function (29 s). Hai alias trỏ cùng một version thì dùng chung environment: gọi thử qua Function URL làm ấm environment cho phần traffic canary của `live`.
