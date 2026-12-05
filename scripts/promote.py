"""Đưa alias trên registry ra function Lambda: alias live chạy model của @champion, alias challenger chạy model
của @challenger, live chia `canary_weight` % request (API) và job (worker) sang challenger.

    uv run python scripts/promote.py [--champion-only] [--auto-approve]

Mỗi function chạy model (API, worker) có các Lambda version bất biến: mỗi version chứa một image và một registry
version (`MODEL_URI`), không sửa được và không bị xoá. Alias live / challenger trỏ vào một version. Hai function dùng
chung `latest_model_version`, nên một lần đóng version mới xảy ra ở cả hai function; bước 3–4 chạy cho từng function.

1. Đổi @champion / @challenger thành số version (không có @champion thì dừng, AWS giữ nguyên); version nào chưa có
   bản phát hành trên S3 thì phát hành (geolife.publish).
2. `terraform apply` để cấu hình làm việc ($LATEST) theo code và cấu hình hiện tại (image mới nhất trong ECR, RAM,
   timeout…); cấu hình đổi thì Lambda đóng một version mới.
3. Alias live: tìm version có cùng cấu hình với $LATEST (trừ MODEL_URI) và chứa model của @champion, theo thứ tự:
   version live đang trỏ → version challenger đang trỏ → version mới nhất còn lại. Không có thì đóng version mới:
   đặt model của $LATEST trong `infra/app/models.auto.tfvars.json`, `terraform apply`, đọc số version vừa đóng.
4. Alias challenger: không có @challenger hoặc @challenger trùng @champion thì trỏ vào version của live (live nhận
   100%); có thì tìm hoặc đóng version như bước 3.
5. Ghi hai alias vào tfvars và `terraform apply`. Tỉ lệ chia (`canary_weight`) nằm trong `canary.auto.tfvars`,
   promote không sửa.

Version cũ được dùng lại khi rollback hay huỷ canary mà không phải đóng mới, miễn là cùng image hiện tại.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

import boto3
from mlflow.exceptions import MlflowException
from mlflow.tracking import MlflowClient

from geolife import publish
from geolife.paths import ROOT
from geolife.register import env, load_env_file

# Function → khoá Lambda version của function đó trong mục live / challenger của tfvars.
FUNCTIONS = {"geolife-api": "lambda_version", "geolife-worker": "worker_version"}
APP_DIR = ROOT / "infra" / "app"
TFVARS = APP_DIR / "models.auto.tfvars.json"


@dataclass(frozen=True)
class FunctionVersion:
    """Một Lambda version: model nó chứa và phần cấu hình còn lại (image, RAM, timeout, biến môi trường khác)."""
    lambda_version: str
    config: str
    model_uri: str


@dataclass(frozen=True)
class AliasTargets:
    """Lambda version mà mỗi alias trỏ vào. `challenger == live`: không chia traffic."""
    live: int
    challenger: int


def alias_version(client: MlflowClient, model_name: str, alias: str) -> int | None:
    """Số version mà alias đang trỏ tới; None nếu alias chưa được gắn."""
    try:
        return int(client.get_model_version_by_alias(model_name, alias).version)
    except MlflowException:
        return None


def registry_targets(champion: int | None, challenger: int | None) -> tuple[int, int | None]:
    """Registry version cho hai alias. Không có @champion thì dừng; @challenger trùng @champion coi như không có."""
    if champion is None:
        raise SystemExit("registry chưa có alias @champion; AWS giữ nguyên")
    return champion, (None if challenger == champion else challenger)


def ensure_published(model_name: str, version: int, bucket: str, s3) -> None:
    """Phát hành version lên S3 nếu chưa có manifest (manifest được ghi sau cùng, nên có manifest là đã đủ file)."""
    key = publish.version_prefix(model_name, version) + publish.MANIFEST
    try:
        s3.head_object(Bucket=bucket, Key=key)
    except s3.exceptions.ClientError as e:
        if e.response["Error"]["Code"] not in ("404", "NoSuchKey"):
            raise
        print(f"v{version} chưa có trên S3, phát hành")
        publish.main(["--version", str(version), "--bucket", bucket])


def model_uri(bucket: str, model_name: str, version: int) -> str:
    """Giá trị MODEL_URI của function cho một registry version; trùng với cách stack app dựng biến này."""
    return f"s3://{bucket}/{publish.version_prefix(model_name, version)}model"


def find_version(versions: list[FunctionVersion], config: str, uri: str, prefer: list[int | None]) -> int | None:
    """Lambda version có cấu hình `config` và chứa model `uri`; ưu tiên version trong `prefer` theo thứ tự,
    sau đó version mới nhất."""
    matches = {int(v.lambda_version) for v in versions
               if v.lambda_version != "$LATEST" and v.config == config and v.model_uri == uri}
    for v in prefer:
        if v in matches:
            return v
    return max(matches, default=None)


def assign_aliases(champion: int, challenger: int | None, current: AliasTargets | None,
                   find: Callable[[int, list[int | None]], int | None],
                   publish_new: Callable[[int], int]) -> AliasTargets:
    """Chọn Lambda version cho hai alias. `find(model_version, prefer)` tìm version cùng image hiện tại chứa model
    đó; `publish_new(model_version)` đóng version mới và trả số version. Version của live chọn trước, nên khi phải
    đóng hai version thì version của @champion có số nhỏ hơn."""
    prefer = [current.live, current.challenger] if current else []

    def version_for(model_version: int) -> int:
        v = find(model_version, prefer)
        if v is None:
            v = publish_new(model_version)
            print(f"đã đóng Lambda version {v} (registry v{model_version})")
        else:
            print(f"dùng lại Lambda version {v} (registry v{model_version})")
        return v

    live = version_for(champion)
    return AliasTargets(live, live if challenger is None else version_for(challenger))


def describe(lam, function: str, qualifier: str) -> FunctionVersion:
    """Cấu hình của một Lambda version (hoặc $LATEST), tách MODEL_URI ra khỏi phần còn lại."""
    fn = lam.get_function(FunctionName=function, Qualifier=qualifier)
    c = fn["Configuration"]
    env_vars = dict(c.get("Environment", {}).get("Variables", {}))
    uri = env_vars.pop("MODEL_URI", "")
    config = {
        "image": fn["Code"].get("ResolvedImageUri"),
        "image_config": c.get("ImageConfigResponse", {}).get("ImageConfig"),
        "architectures": c.get("Architectures"),
        "memory": c["MemorySize"],
        "timeout": c["Timeout"],
        "ephemeral_storage": c.get("EphemeralStorage"),
        "role": c["Role"],
        "env": env_vars,
        "logging": c.get("LoggingConfig"),
    }
    return FunctionVersion(qualifier, json.dumps(config, sort_keys=True), uri)


def list_versions(lam, function: str) -> list[FunctionVersion]:
    """Mọi Lambda version đã đóng của function (bỏ $LATEST)."""
    versions = [v["Version"] for page in lam.get_paginator("list_versions_by_function").paginate(
        FunctionName=function) for v in page["Versions"] if v["Version"] != "$LATEST"]
    return [describe(lam, function, v) for v in versions]


def read_tfvars() -> dict:
    return json.loads(TFVARS.read_text()) if TFVARS.exists() else {}


def write_tfvars(tfvars: dict) -> None:
    TFVARS.write_text(json.dumps(tfvars, indent=2) + "\n")


def current_aliases(tfvars: dict, key: str = "lambda_version") -> AliasTargets | None:
    """Lambda version mà hai alias của một function đang trỏ vào; `key` là khoá Lambda version của function đó
    (FUNCTIONS)."""
    live = tfvars.get("live", {}).get(key)
    if live is None:
        return None
    challenger = (tfvars.get("challenger") or {}).get(key, live)
    return AliasTargets(live, challenger)


def terraform(*args: str, capture: bool = False) -> str:
    out = subprocess.run(["terraform", f"-chdir={APP_DIR}", *args], check=True, text=True,
                         stdout=subprocess.PIPE if capture else None)
    return out.stdout if capture else ""


def apply(auto_approve: bool) -> None:
    terraform("apply", *(["-auto-approve"] if auto_approve else []))


def published_versions() -> dict[str, int]:
    """Version vừa đóng từ $LATEST của mỗi function, theo khoá trong tfvars."""
    out = json.loads(terraform("output", "-json", "published_versions", capture=True))
    return {"lambda_version": int(out["api"]), "worker_version": int(out["worker"])}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--champion-only", action="store_true", help="bỏ qua @challenger: live nhận 100%%")
    ap.add_argument("--auto-approve", action="store_true", help="terraform apply không hỏi lại")
    a = ap.parse_args(argv)

    load_env_file()
    env("MLFLOW_REGISTRY_URI")
    model_name = env("MLFLOW_MODEL_NAME")
    client = MlflowClient()
    champion, challenger = registry_targets(
        alias_version(client, model_name, "champion"),
        None if a.champion_only else alias_version(client, model_name, "challenger"))
    print(f"@champion = v{champion}, @challenger = {f'v{challenger}' if challenger else '-'}")

    session = boto3.Session(region_name=os.environ.get("AWS_REGION"))
    bucket = publish.default_bucket(session)
    s3 = session.client("s3")
    for v in {champion, challenger} - {None}:
        ensure_published(model_name, v, bucket, s3)

    tfvars = read_tfvars()
    if not tfvars:
        # Lần deploy đầu, function chưa có: đóng version đầu tiên với model của @champion.
        # Version null: stack app cho alias live trỏ vào version vừa đóng.
        tfvars = {"latest_model_version": champion, "live": {"model_version": champion}}
        write_tfvars(tfvars)
        apply(a.auto_approve)
        tfvars["live"].update(published_versions())
        write_tfvars(tfvars)
    apply(a.auto_approve)

    lam = session.client("lambda")
    latest_config = {f: describe(lam, f, "$LATEST").config for f in FUNCTIONS}
    versions = {f: list_versions(lam, f) for f in FUNCTIONS}

    def publish_new(version: int) -> dict[str, int]:
        """Đóng Lambda version chứa registry `version` ở mọi function; trả version mới theo khoá của từng function."""
        if tfvars["latest_model_version"] == version:
            # $LATEST đã chứa model này với cấu hình hiện tại mà không có version nào khớp: Lambda không đóng thêm
            # version khi cấu hình không đổi, nên không đóng được version mới ở đây.
            raise SystemExit(f"$LATEST đã chứa v{version} nhưng không có Lambda version nào khớp; kiểm tra function")
        # Hai alias vẫn trỏ vào version cũ trong lúc đóng.
        tfvars["latest_model_version"] = version
        write_tfvars(tfvars)
        apply(a.auto_approve)
        published = published_versions()
        for f, key in FUNCTIONS.items():
            versions[f].append(describe(lam, f, str(published[key])))
        return published

    targets = {}
    for f, key in FUNCTIONS.items():
        print(f"{f}:")
        targets[key] = assign_aliases(
            champion, challenger, current_aliases(tfvars, key),
            find=lambda version, prefer, f=f: find_version(versions[f], latest_config[f],
                                                           model_uri(bucket, model_name, version), prefer),
            publish_new=lambda version, key=key: publish_new(version)[key])

    tfvars["live"] = {key: t.live for key, t in targets.items()} | {"model_version": champion}
    tfvars["challenger"] = {key: t.challenger for key, t in targets.items()} | {
        "model_version": champion if challenger is None else challenger}
    write_tfvars(tfvars)
    apply(a.auto_approve)
    for f, key in FUNCTIONS.items():
        t = targets[key]
        if t.challenger == t.live:
            print(f"{f}: live → Lambda version {t.live} (registry v{champion}) 100%; challenger trùng live")
        else:
            print(f"{f}: live → Lambda version {t.live} (registry v{champion}), chia canary_weight % sang "
                  f"challenger → Lambda version {t.challenger} (registry v{challenger})")


if __name__ == "__main__":
    main()
