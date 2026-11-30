"""Dựng bản dữ liệu điểm v_2 để thử phát hiện drift: toàn bộ user của v_1 giữ nguyên, thêm hai nhóm user mô phỏng.

    uv run python -m geolife_api.drift_scenarios build
    uv run python -m geolife_api.export_points upload --version 2

Mỗi user `u` của v_1 có thêm hai bản biến đổi, cùng lịch sử đi lại nhưng input đổi theo một kiểu:

| Kịch bản | user_id | Biến đổi | Mô phỏng |
| --- | --- | --- | --- |
| `sensor` | 10000 + u | Giữ ngẫu nhiên 50% số điểm; cộng nhiễu Gaussian σ = 50 m vào mỗi trục toạ độ | Thiết bị ghi thưa hơn, GPS kém hơn |
| `shift` | 20000 + u | Cộng 12 giờ vào `ts_utc` và `ts_local` | Cùng nơi chốn, lịch sinh hoạt đảo ngày ↔ đêm |

`sensor` đổi phân bố input (số điểm, khoảng lấy mẫu). `shift` giữ nguyên hình học của quỹ đạo nhưng đổi giờ, nên
đổi tỉ lệ điểm ban đêm và output của model (home chọn theo giờ đêm, office theo giờ hành chính).

Bố cục và định dạng giống `geolife_api.export_points`, nên `export_points upload --version 2` upload được bản dựng
này. File của user gốc là bản sao byte-by-byte của v_1. Manifest ghi nguồn (SHA-256 của manifest v_1), tham số và
seed; dựng lại với cùng nguồn và tham số thì không ghi gì.

Chạy ở máy local, nơi có `data/serving/v_1/`; API không import module này.
"""
from __future__ import annotations

import argparse
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from geolife.geo import EARTH_R
from geolife.paths import serving_dir
from geolife.publish import sha256

from .export_points import FORMAT, SCHEMA, ExportError, write_user
from .points import MANIFEST, user_file

SOURCE_VERSION = 1
DATA_VERSION = 2
SEED = 0
SCENARIOS = {
    "sensor": {"user_offset": 10000, "keep": 0.5, "noise_m": 50.0},
    "shift": {"user_offset": 20000, "hours": 12},
}


def _replace(t: pa.Table, name: str, values: pa.Array) -> pa.Table:
    return t.set_column(t.schema.get_field_index(name), name, values)


def sensor(t: pa.Table, rng: np.random.Generator, keep: float, noise_m: float) -> pa.Table:
    """Giữ mỗi điểm với xác suất `keep`, rồi cộng nhiễu N(0, noise_m²) mét vào vĩ độ và kinh độ."""
    t = t.filter(pa.array(rng.random(t.num_rows) < keep))
    lat, lon = t["lat"].to_numpy(), t["lon"].to_numpy()
    deg_per_m = np.degrees(1 / EARTH_R)                        # theo kinh tuyến; theo vĩ tuyến chia thêm cos(vĩ độ)
    t = _replace(t, "lat", pa.array(lat + rng.normal(0, noise_m, len(lat)) * deg_per_m))
    return _replace(t, "lon", pa.array(lon + rng.normal(0, noise_m, len(lon)) * deg_per_m / np.cos(np.radians(lat))))


def shift(t: pa.Table, hours: float) -> pa.Table:
    """Dời mọi điểm đi `hours` giờ, giữ nguyên múi giờ."""
    d = np.timedelta64(int(hours * 3600 * 1_000_000), "us")
    for col in ("ts_utc", "ts_local"):
        t = _replace(t, col, pa.array(t[col].to_numpy() + d, pa.timestamp("us")))
    return t


def derive(t: pa.Table, name: str, user_id: int) -> pa.Table:
    """Bản biến đổi theo kịch bản `name` của bảng điểm một user, mang user_id = offset + user_id."""
    p = SCENARIOS[name]
    if name == "sensor":
        t = sensor(t, np.random.default_rng([SEED, user_id]), p["keep"], p["noise_m"])
    else:
        t = shift(t, p["hours"])
    t = _replace(t, "user", pa.array(np.full(t.num_rows, p["user_offset"] + user_id, dtype=np.int16)))
    return t.cast(SCHEMA)


def build(src: Path, out: Path) -> tuple[str, dict]:
    """Dựng `out` từ bản dựng `src` (v_1). Trả về ("built" | "already_built", manifest)."""
    source = {"path": f"{src.parent.name}/{src.name}/{MANIFEST}", "sha256": sha256(src / MANIFEST)}
    params = {"seed": SEED, "scenarios": SCENARIOS}
    manifest_path = out / MANIFEST
    if manifest_path.exists():
        existing = json.loads(manifest_path.read_text())
        if existing["source"] != source or existing["derived"] != params or existing["format"] != FORMAT:
            raise ExportError(f"{out} đã dựng từ nguồn hoặc tham số khác; không ghi đè, hãy dùng data version mới")
        return "already_built", existing

    src_users = json.loads((src / MANIFEST).read_text())["users"]
    if max(u["user"] for u in src_users) >= min(p["user_offset"] for p in SCENARIOS.values()):
        raise ExportError("user_id của v_1 trùng khoảng user_id của user mô phỏng")
    (out / "points").mkdir(parents=True, exist_ok=True)
    users = []
    for u in src_users:
        shutil.copyfile(src / user_file(u["user"]), out / user_file(u["user"]))
        users.append(u)
    for name, p in SCENARIOS.items():
        for u in src_users:
            t = derive(pq.read_table(src / user_file(u["user"])), name, u["user"])
            if t.num_rows:
                users.append(write_user(out, p["user_offset"] + u["user"], t))

    manifest = {"data_version": DATA_VERSION, "source": source, "derived": params, "format": FORMAT,
                "schema": {f.name: str(f.type) for f in SCHEMA},
                "n_users": len(users), "n_points": sum(u["n_points"] for u in users),
                "built_at": datetime.now(UTC).isoformat(timespec="seconds"), "users": users}
    # mode "x": hai lần build chạy song song thì lần sau báo lỗi thay vì ghi đè
    with manifest_path.open("x") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    return "built", manifest


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["build"])
    ap.parse_args(argv)
    out = serving_dir(DATA_VERSION)
    try:
        status, m = build(serving_dir(SOURCE_VERSION), out)
    except ExportError as e:
        raise SystemExit(f"lỗi: {e}") from None
    label = "đã có, không ghi gì" if status == "already_built" else "dựng xong"
    print(f"{out}: {label} ({m['n_users']} user, {m['n_points']} điểm)")


if __name__ == "__main__":
    main()
