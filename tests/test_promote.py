"""Chọn Lambda version cho alias live / challenger theo cấu hình và model (scripts/promote.py).

Các test `test_case_<n>` đi theo bảng trường hợp của `make aws-promote` (docs/infra/lambda/release/deploy_strategies.md
mục 4). Trạng thái xuất phát chung: function có Lambda version A (v1) và B (v3) cùng image hiện tại; live = A,
challenger = B (live chia canary_weight % sang B); registry @champion = v1, @challenger = v3. Lambda version ghi bằng
số: A = 1, B = 2, C = 3…
"""
from __future__ import annotations

import importlib.util
import sys

import pytest

from geolife.paths import ROOT

_spec = importlib.util.spec_from_file_location("promote", ROOT / "scripts" / "promote.py")
promote = importlib.util.module_from_spec(_spec)
# dataclass tra module của class qua sys.modules
sys.modules["promote"] = promote
_spec.loader.exec_module(promote)
FunctionVersion, AliasTargets, find_version = promote.FunctionVersion, promote.AliasTargets, promote.find_version

CFG_A, CFG_B = '{"image": "repo@sha256:aaa"}', '{"image": "repo@sha256:bbb"}'
V1, V3 = "s3://b/models/m/v=1/model", "s3://b/models/m/v=3/model"
A, B, C, D = 1, 2, 3, 4


class FakeFunction:
    """Function giả: version đóng thêm mang image hiện tại và số version tăng dần."""

    def __init__(self, versions: list[tuple[int, int]], image: str = CFG_A):
        self.versions = [FunctionVersion(str(v), CFG_A, f"v{m}") for v, m in versions]
        self.image = image
        self.published: list[int] = []

    def push_image(self, image: str, model: int) -> None:
        """Như `terraform apply` đầu tiên sau khi push image mới: $LATEST đổi image nên Lambda đóng một version."""
        self.image = image
        self.publish_new(model)

    def find(self, model: int, prefer: list[int | None]) -> int | None:
        return find_version(self.versions, self.image, f"v{model}", prefer)

    def publish_new(self, model: int) -> int:
        v = max((int(x.lambda_version) for x in self.versions), default=0) + 1
        self.versions.append(FunctionVersion(str(v), self.image, f"v{model}"))
        self.published.append(model)
        return v


def promote_with(fn: FakeFunction, champion: int | None, challenger: int | None,
                 current: AliasTargets | None = AliasTargets(A, B)) -> AliasTargets:
    champion, challenger = promote.registry_targets(champion, challenger)
    return promote.assign_aliases(champion, challenger, current, fn.find, fn.publish_new)


@pytest.fixture
def fn() -> FakeFunction:
    return FakeFunction([(A, 1), (B, 3)])


def test_case_1_new_challenger_publishes_one_version(fn):
    assert promote_with(fn, 1, 4) == AliasTargets(A, C)
    assert fn.published == [4]


def test_case_2_both_new_publishes_champion_first(fn):
    assert promote_with(fn, 2, 4) == AliasTargets(C, D)
    assert fn.published == [2, 4]


def test_case_3_challenger_becomes_champion_with_new_challenger(fn):
    assert promote_with(fn, 3, 4) == AliasTargets(B, C)
    assert fn.published == [4]


def test_case_4_finalize_canary_reuses_challenger_version(fn):
    assert promote_with(fn, 3, None) == AliasTargets(B, B)
    assert fn.published == []


def test_case_5_cancel_canary_keeps_old_version(fn):
    assert promote_with(fn, 1, None) == AliasTargets(A, A)
    assert fn.published == []


def test_case_6_new_champion_keeps_challenger_version(fn):
    assert promote_with(fn, 2, 3) == AliasTargets(C, B)
    assert fn.published == [2]


def test_case_7_rollback_after_finalize_reuses_old_version(fn):
    # đã chốt v3: live = challenger = B; @champion về v1
    assert promote_with(fn, 1, None, current=AliasTargets(B, B)) == AliasTargets(A, A)
    assert fn.published == []


def test_case_7_rollback_with_other_image_publishes_new_version(fn):
    fn.push_image(CFG_B, 3)                          # C: v3 với image mới
    assert promote_with(fn, 1, None, current=AliasTargets(C, C)) == AliasTargets(D, D)
    assert fn.published == [3, 1]


def test_case_8_challenger_equal_to_champion_means_no_canary(fn):
    assert promote_with(fn, 1, 1) == AliasTargets(A, A)
    assert fn.published == []


def test_case_9_no_champion_stops():
    with pytest.raises(SystemExit):
        promote.registry_targets(None, 3)


def test_case_10_new_image_publishes_both_versions(fn):
    # $LATEST chứa v3 (challenger đóng sau cùng); apply đầu tiên đóng C (v3, image mới)
    fn.push_image(CFG_B, 3)
    assert promote_with(fn, 1, 3) == AliasTargets(D, C)
    assert fn.published == [3, 1]


def test_nothing_changed_reuses_both_versions(fn):
    assert promote_with(fn, 1, 3) == AliasTargets(A, B)
    assert fn.published == []


def test_live_version_is_preferred_over_challenger_version():
    fn = FakeFunction([(A, 1), (B, 1)])
    assert promote_with(fn, 1, None, current=AliasTargets(A, B)) == AliasTargets(A, A)
    assert promote_with(fn, 1, None, current=AliasTargets(B, A)) == AliasTargets(B, B)


def test_challenger_version_is_preferred_over_older_versions():
    fn = FakeFunction([(A, 3), (B, 1), (C, 3)])
    assert promote_with(fn, 3, None, current=AliasTargets(B, A)) == AliasTargets(A, A)


def test_current_aliases_from_tfvars():
    assert promote.current_aliases({}) is None
    assert promote.current_aliases({"live": {"lambda_version": 6, "model_version": 1}}) == AliasTargets(6, 6)
    assert promote.current_aliases({"live": {"lambda_version": 6, "model_version": 1},
                                    "challenger": {"lambda_version": 7, "model_version": 3}}) == AliasTargets(6, 7)


def test_current_aliases_of_worker():
    tfvars = {"live": {"lambda_version": 18, "worker_version": 2, "model_version": 1},
              "challenger": {"lambda_version": 19, "worker_version": 3, "model_version": 3}}
    assert promote.current_aliases(tfvars, "worker_version") == AliasTargets(2, 3)
    # stack chưa có version của worker: alias của worker coi như chưa trỏ vào version nào
    assert promote.current_aliases({"live": {"lambda_version": 18, "model_version": 1}}, "worker_version") is None


def test_every_function_has_a_version_key():
    assert set(promote.FUNCTIONS.values()) == {"lambda_version", "worker_version"}


def test_no_function_yet_means_new_version():
    assert find_version([], CFG_A, V1, prefer=[None]) is None


def test_version_with_other_config_is_not_reused():
    versions = [FunctionVersion("1", CFG_A, V1)]
    assert find_version(versions, CFG_B, V1, prefer=[1]) is None


def test_latest_is_never_chosen():
    assert find_version([FunctionVersion("$LATEST", CFG_A, V1)], CFG_A, V1, prefer=[None]) is None


def test_model_uri_matches_stack_layout():
    uri = promote.model_uri("geolife-1-artifacts", "workspace.geolife.geolife_home_office", 3)
    assert uri == "s3://geolife-1-artifacts/models/geolife_home_office/v=3/model"
