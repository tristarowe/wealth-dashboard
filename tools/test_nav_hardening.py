#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E207 净值链路防回归单元测试（纯标准库、不联网）。

把 E191–E206 反复踩过的坑固化成断言，任何后续改动只要退回到旧口径就即时失败：
  - E205：页大小/错误页导致主源静默抓空 → 画像消毒 + 错误页识别 + 降级档位；
  - E192/E194/E195：唯一身份跨日累积不应被单日 ±5 误拦，多份额分歧仍须拦；
  - E197：异常跳升在自动查漏里必须进 NEEDS_REVIEW；
  - E199：唯一源 ECD 必须优先于名称命中（防串份额）；
  - E202：现金类单位净值恒 1.0、万收写官网披露值；
  - E205 附带：check_data 的 asOf 告警模板不得再触发 NameError；
  - E207：自修复必须能重置非法画像、识别重复 ECD。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT / "daily"), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import nav_holdings_t1 as nh  # noqa: E402
import nav_gap_autofix as ng  # noqa: E402
import nav_selfheal as sh  # noqa: E402
import check_data  # noqa: E402


class SourceProfileTests(unittest.TestCase):
    def test_dangerous_page_size_is_sanitized(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "source_profile.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"nlc165": {"page_size": 1000, "max_pages": 20}}, f)
            old = nh.SOURCE_PROFILE
            try:
                nh.SOURCE_PROFILE = path
                prof = nh.load_source_profile()
                self.assertEqual(prof["page_size"], 30)
                self.assertEqual(prof["max_pages"], 400)
            finally:
                nh.SOURCE_PROFILE = old

    def test_error_page_detected_like_e205(self):
        self.assertTrue(nh.looks_like_ccb_error(
            "交易失败 参考代码YDCA03216043 未能处理您的请求"))
        self.assertFalse(nh.looks_like_ccb_error('{"SUCCESS":"true","PROD_MARKET_LIST":[]}'))

    def test_page_size_fallback_order(self):
        self.assertEqual(nh.page_size_candidates(30, [30, 20, 10, 5]),
                         [30, 20, 10, 5])
        self.assertEqual(nh.page_size_candidates(1000, []), [30, 20, 10, 5])

    def test_selfheal_repairs_profile(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "source_profile.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"nlc165": {"page_size": 1000, "max_pages": 20}}, f)
            old = nh.SOURCE_PROFILE
            try:
                nh.SOURCE_PROFILE = path
                problems, prof = sh.check_profile()
                self.assertTrue(any(p["code"] == "PROFILE_PAGE_SIZE" for p in problems))
                sh.repair_profile(problems, prof)
                fixed = nh.load_source_profile()
                self.assertEqual(fixed["page_size"], 30)
                self.assertEqual(fixed["max_pages"], 400)
            finally:
                nh.SOURCE_PROFILE = old


class MatchingTests(unittest.TestCase):
    def test_unique_identity_allows_cross_day_accumulation(self):
        name = "AlphaBeta123号"
        idx = {nh.identity_key(name): [("2026-12-10", 1.0036, name)]}
        hit = nh.pick_identity(idx, name, "2026-12-08", 1.0027)
        self.assertIsNotNone(hit, "唯一身份的跨日累积不应被单日±5误拦（E194/E195）")
        self.assertEqual(hit[0], "2026-12-10")

    def test_multi_share_divergence_still_blocked(self):
        name = "AlphaBeta123号"
        key = nh.identity_key(name)
        idx = {key: [("2026-12-10", 1.0036, name),
                     ("2026-12-10", 1.0099, name + "I")]}
        self.assertIsNone(nh.pick_identity(idx, name, "2026-12-08", 1.0027),
                          "多份额分歧必须继续拦住（防串份额）")

    def test_ecd_unique_source_beats_name_hit(self):
        reg = "Z7000000000001"
        x = {"name": "AlphaBeta123号", "short": "AlphaBeta123号"}
        state = {
            "ecd_reg": {reg: "ECD_OK"}, "alias": {}, "cmap": {},
            "by_name": {nh.name_key("AlphaBeta123号"): ("2026-12-10", 1.0099)},
            "by_ecd": {"ECD_OK": ("2026-12-10", 1.0002)},
            "ident_idx": {}, "loose_idx": {}, "bocom": {}, "psbc": {},
        }
        hit, src, _ = ng.find_source(x, "2026-12-08", 1.0001, reg, state)
        self.assertEqual(hit, ("2026-12-10", 1.0002))
        self.assertIn("ECD", src)

    def test_autofix_rejects_abnormal_jump(self):
        x = {"inception": "2026-01-01"}
        ok, why = ng.validate_hit(x, "2026-12-08", 1.000330,
                                  "2026-12-10", 1.001508, "建行官网ECD")
        self.assertFalse(ok, "E197 异常跳升必须进 NEEDS_REVIEW，不得自动补")
        self.assertIn("异常", why)


class CashAndDataTests(unittest.TestCase):
    def test_cash_nav_one_and_per10k_from_source(self):
        p = {"inception": "2026-01-01", "dates": ["2026-12-08"],
             "nav": [1.0], "per10k": [None], "latestDate": "2026-12-08"}
        self.assertFalse(nh.is_pre_inception_placeholder(p, "2026-12-09", 1.0))
        self.assertTrue(nh.apply_cash_point(p, "2026-12-09", 1.0, 0.2572))
        self.assertEqual(p["nav"][-1], 1.0)
        self.assertEqual(p["per10k"][-1], 0.2572)

    def test_check_data_asof_warning_has_no_nameerror(self):
        d = {"asOf": "2020-01-01", "fetchedAt": "2020-01-01 09:00",
             "products": []}
        problems, warns = [], []
        check_data.check_structure(d, problems, warns)
        self.assertTrue(any("asOf=2020-01-01" in w for w in warns),
                        "E205 的 {asOf}/{asof} 模板 bug 不得回归")


class SelfHealRunnerTests(unittest.TestCase):
    def test_repair_no_network_with_healthy_source_does_not_crash(self):
        """E207 复检 bug 回归：健康源时 check_health() 返回空列表，不能再取 [0]。"""
        with tempfile.TemporaryDirectory() as td:
            health_path = os.path.join(td, "health.json")
            report_path = os.path.join(td, "selfheal.json")
            gap_path = os.path.join(td, "gap.json")
            with open(health_path, "w", encoding="utf-8") as f:
                json.dump({"healthy": True, "rows": 6639, "reason": ""}, f)
            with open(gap_path, "w", encoding="utf-8") as f:
                json.dump({"sourceLag": [], "needsReview": []}, f)
            olds = (sh.HEALTH_JSON, sh.SELFHEAL_REPORT, sh.GAP_REPORT,
                    sh.repair_coverage)
            try:
                sh.HEALTH_JSON = health_path
                sh.SELFHEAL_REPORT = report_path
                sh.GAP_REPORT = gap_path
                sh.repair_coverage = lambda: ["stub: no network in test"]
                rc = sh.run(repair=True, skip_network=True)
                self.assertEqual(rc, 0)
                self.assertTrue(os.path.exists(report_path))
            finally:
                (sh.HEALTH_JSON, sh.SELFHEAL_REPORT, sh.GAP_REPORT,
                 sh.repair_coverage) = olds


class RegistryTests(unittest.TestCase):
    def test_duplicate_ecd_is_fatal(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "ecd_registry.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"bindings": {
                    "Z7000000000001": {"ecd": "DUP"},
                    "Z7000000000002": {"ecd": "DUP"},
                }}, f)
            old = sh.REGISTRY
            try:
                sh.REGISTRY = path
                problems, _ = sh.check_bindings()
                self.assertTrue(any(p["code"] == "DUPLICATE_ECD" for p in problems))
            finally:
                sh.REGISTRY = old


if __name__ == "__main__":
    unittest.main(verbosity=2)
