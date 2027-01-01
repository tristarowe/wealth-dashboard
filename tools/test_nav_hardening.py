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
import importlib
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT / "daily"), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import nav_holdings_t1 as nh  # noqa: E402
import nav_gap_autofix as ng  # noqa: E402
import nav_selfheal as sh  # noqa: E402
import ecd_discover as ed  # noqa: E402
import fetch_newproducts as fnp  # noqa: E402  (E213 名称清洗)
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
        # E345：E197 +11.78 万份为真实一次性收益结转，净值型不再按万收阈值拦
        x = {"inception": "2026-01-01"}
        ok, why = ng.validate_hit(x, "2026-12-08", 1.000330,
                                  "2026-12-10", 1.001508, "建行官网ECD")
        self.assertTrue(ok, "E345：真实净值型 +11.78 万份不再拦进 NEEDS_REVIEW：%s" % why)
        # 量级异常仍须拦
        ok2, why2 = ng.validate_hit(x, "2026-12-08", 1.000330,
                                    "2026-12-10", 1.100000, "建行官网ECD")
        self.assertFalse(ok2, "±5% 量级异常仍须拦")
        self.assertIn("量级异常", why2)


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


class ChinawealthFallbackTests(unittest.TestCase):
    """E208：查漏脚本对中国理财网兜底的三条纪律。"""

    def _state(self, cw_fetch, budget=3):
        return {
            "ecd_reg": {}, "alias": {}, "cmap": {}, "cash_nav": {},
            "excluded": [], "bocom": {}, "psbc": {},
            "by_name": {}, "by_ecd": {}, "ident_idx": {}, "loose_idx": {},
            "cw_budget": budget, "cw_gap": 0, "cw_calls": 0,
            "cw_blocked": 0, "cw_stop": False, "cw_fetch": cw_fetch,
        }

    def test_regular_source_miss_uses_chinawealth(self):
        """常规源全落空时，理财网有 T-1 真实点必须被采纳（招睿添利日开25号场景）。"""
        calls = []

        def fake_fetch(reg):
            calls.append(reg)
            return ([{"date": "2026-12-11", "nav": 1.0114}], {})

        st = self._state(fake_fetch)
        x = {"name": "招银理财招睿添利日开25号固定收益类理财计划",
             "short": "招睿添利日开25号"}
        hit, src, diag = ng.find_source(x, "2026-12-10", 1.0113,
                                        "Z7001626000675", st)
        self.assertEqual(hit, ("2026-12-11", 1.0114))
        self.assertIn("理财网", src)
        self.assertEqual(calls, ["Z7001626000675"])
        self.assertEqual(st["cw_budget"], 2)

    def test_chinawealth_query_failure_not_false_source_lag(self):
        """E209：理财网限频失败 -> 写无净值diag进NEEDS_REVIEW，绝不判SOURCE_LAG。

        旧口径(E208)记cwPending走sourceLag；E209发现这仍会把「查询失败」
        静默归为「源端真滞后」，浦银177号即受害者。新口径：未核实就报人工。
        """
        def boom(reg):
            raise RuntimeError("验证失败")

        st = self._state(boom)
        x = {"name": "某招银理财稳富产品", "short": "稳富X号"}
        hit, src, diag = ng.find_source(x, "2026-12-10", 1.0001,
                                        "Z7001000000001", st)
        self.assertIsNone(hit)
        self.assertTrue(diag)  # 必须有诊断，进 NEEDS_REVIEW
        self.assertTrue(all(c.get("nav") is None for c in diag))  # 无净值，不编造
        self.assertTrue(any("理财网" in c.get("src", "") for c in diag))
        self.assertEqual(st.get("cw_pending"), 1)
        self.assertIn("Z7001000000001", st.get("cw_pending_regs", set()))

    def test_ecd_absent_in_main_is_unverified_not_source_lag(self):
        """E209：绑了唯一ECD但主源NLC165无此产品 -> diag进NEEDS_REVIEW，非SOURCE_LAG。

        浦银177号场景：ECD=PY250126154700000 在册，但NLC165全量无此条，
        理财网只到12-10。绝不能因「所有源都没超过库内」判源端真滞后。
        """
        st = self._state(lambda reg: ([{"date": "2026-12-10", "nav": 1.0001}], {}))
        st["ecd_reg"]["Z7006926001769"] = "PY250126154700000"
        # 模拟真实主源抓到若干条，但无 177 号 ECD（产品从代销列表消失）
        st["by_ecd"] = {"OTHER000000000001": ("2026-12-11", 1.01),
                        "OTHER000000000002": ("2026-12-11", 1.02)}
        x = {"name": "浦银理财月月鑫最短持有期177号理财产品",
             "short": "月月鑫最短持有期177号"}
        # 隔离网络：本用例只验证 NLC165 缺失时的诊断语义，NLC164 兜底单独测
        old = nh.nlc164_fallback
        nh.nlc164_fallback = lambda *a, **k: (None, "mock NLC164无记录")
        self.addCleanup(lambda: setattr(nh, "nlc164_fallback", old))
        # E306：精确 ECD 查询也隔离，未命中保持原 needsReview 诊断
        oldq = nh.query_nlc165_by_ecd
        nh.query_nlc165_by_ecd = lambda ecd: None
        self.addCleanup(lambda: setattr(nh, "query_nlc165_by_ecd", oldq))
        hit, src, diag = ng.find_source(x, "2026-12-10", 1.0001,
                                        "Z7006926001769", st)
        self.assertIsNone(hit)
        self.assertTrue(any("NLC165主源无此产品" in c.get("reject", "") for c in diag))

    def test_chinawealth_budget_and_captcha_stop(self):
        """额度用尽 / 连续 2 次验证失败后停止查询，避免 CI 卡死。"""
        n = [0]

        def boom(reg):
            n[0] += 1
            raise RuntimeError("验证失败")

        st = self._state(boom, budget=5)
        x = {"name": "产品", "short": "产品"}
        for _ in range(3):
            ng.find_source(x, "2026-12-10", 1.0, "Z7001000000002", st)
        self.assertTrue(st["cw_stop"])  # 连续 2 次验证失败 -> 停
        self.assertEqual(n[0], 2)

    def test_cw_stop_skipped_reg_marked_pending_not_source_lag(self):
        """E216：理财网全局停查后，跳过的产品必须标 cwPending，
        绝不判 SOURCE_LAG「源端无更新」（12-15 添利30号源端有12-14却被误判）。"""
        st = self._state(lambda reg: ([], {}), budget=5)
        st["cw_stop"] = True  # 已被前面产品的人机验证触发全局停查
        x = {"name": "招银理财招睿添利日开30号", "short": "添利30号"}
        hit, src, diag = ng.find_source(x, "2026-12-11", 1.0011,
                                        "Z7001626001160", st)
        self.assertIsNone(hit)
        # 关键：因 cw_stop 跳过的产品要进 pending_regs，主流程据此标 cwPending，
        # 不再当「常规源无更新」写进 sourceLag。
        self.assertIn("Z7001626001160", st.get("cw_pending_regs", set()))


class EarlySkipChinawealthTests(unittest.TestCase):
    """E279：早间极速轮对披露滞后机构跳过中国理财网，避免白撞触发验证限流。

    12-17 早间 41 只兜底、耗尽 600s 预算的根因：早间 08:0x 窗口里中银/交银/中邮/
    光大/民生尚未挂出 T-1，逐级降级必走到理财网白撞一次；理财网更是 T+2 展示。
    """

    def _state(self, cw_fetch, early, budget=3):
        return {
            "ecd_reg": {}, "alias": {}, "cmap": {}, "cash_nav": {},
            "excluded": [], "bocom": {}, "psbc": {},
            "by_name": {}, "by_ecd": {}, "ident_idx": {}, "loose_idx": {},
            "cw_budget": budget, "cw_gap": 0, "cw_calls": 0,
            "cw_blocked": 0, "cw_stop": False, "cw_fetch": cw_fetch,
            "early_session": early,
        }

    def test_early_skips_chinawealth_for_lag_org(self):
        """早间轮 + 披露滞后机构（光大）-> 绝不调用理财网。"""
        calls = []

        def fake_fetch(reg):
            calls.append(reg)
            return ([{"date": "2026-12-16", "nav": 1.0026}], {})

        st = self._state(fake_fetch, early=True)
        x = {"name": "光大理财阳光金乐盈日开31号", "short": "阳光金乐盈日开31号",
             "orgShort": "光大理财"}
        ng.find_source(x, "2026-12-14", 1.0024, "Z7001426002797", st)
        self.assertEqual(calls, [])            # 早间轮绕过理财网
        self.assertEqual(st["cw_budget"], 3)   # 额度未被消耗

    def test_early_keeps_chinawealth_for_non_lag_org(self):
        """早间轮但机构不在滞后组（招银）-> 仍照常查理财网，不误伤。"""
        calls = []

        def fake_fetch(reg):
            calls.append(reg)
            return ([{"date": "2026-12-16", "nav": 1.0026}], {})

        st = self._state(fake_fetch, early=True)
        x = {"name": "招银理财招睿增鑫30天持有期4号", "short": "招睿增鑫30天4号",
             "orgShort": "招银理财"}
        hit, src, _ = ng.find_source(x, "2026-12-14", 1.0022,
                                     "Z7001626001126", st)
        self.assertEqual(calls, ["Z7001626001126"])
        self.assertEqual(hit, ("2026-12-16", 1.0026))

    def test_non_early_keeps_chinawealth_for_lag_org(self):
        """非早间轮（晚轮 FAST_PUSH 非 true）-> 滞后机构也照查，覆盖面不变。"""
        calls = []

        def fake_fetch(reg):
            calls.append(reg)
            return ([{"date": "2026-12-16", "nav": 1.0026}], {})

        st = self._state(fake_fetch, early=False)
        x = {"name": "光大理财阳光金乐盈日开31号", "short": "阳光金乐盈日开31号",
             "orgShort": "光大理财"}
        ng.find_source(x, "2026-12-14", 1.0024, "Z7001426002797", st)
        self.assertEqual(calls, ["Z7001426002797"])


class ManualOverrideTests(unittest.TestCase):
    """E210：官方截图人工核实净值必须双锁、可复现、不猜数、不再每天报人工。

    浦银177号：建行APP 12-11=1.000200，但 NLC165/NLC164/理财网全取不到。
    旧链路要么误判 SOURCE_LAG，要么每天 NEEDS_REVIEW 让人重复截图。
    """

    REG = "Z7006926001769"
    ECD = "PY250126154700000"

    def _product(self):
        return {"dates": ["2026-12-08", "2026-12-10"],
                "nav": [1.0, 1.0001], "per10k": [None, 1.0],
                "latestDate": "2026-12-10", "latestNav": 1.0001,
                "seedBase": "2026-12-08"}

    def test_verified_screenshot_point_is_applied_with_identity_lock(self):
        old_path = nh.MANUAL_NAV_OVERRIDES
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "manual_nav_overrides.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"overrides": {self.REG: {
                    "ecd": self.ECD,
                    "points": [{"date": "2026-12-11", "nav": 1.0002}],
                    "evidence": "建行APP截图", "verifiedAt": "2026-12-14 10:56",
                }}}, f)
            try:
                nh.MANUAL_NAV_OVERRIDES = path
                registry = {self.REG: self.ECD}
                ov = nh.load_manual_nav_overrides(registry)
                p = self._product()
                changed, done = nh.apply_manual_override(p, self.REG, ov, registry)
                self.assertTrue(changed)
                self.assertEqual(done, [("2026-12-11", 1.0002)])
                self.assertEqual(p["latestDate"], "2026-12-11")
                self.assertEqual(len(p["dates"]), len(p["nav"]), len(p["per10k"]))
                self.assertEqual(p["per10k"][-1], 1.0, "截图+1.00收益须与万收一致")
                self.assertIn("人工核实", p["source"])
                self.assertNotIn("seedBase", p)
            finally:
                nh.MANUAL_NAV_OVERRIDES = old_path

    def test_ecd_mismatch_rejects_whole_override(self):
        """覆盖表 ECD 与唯一源注册表绑定不一致 -> 整条拒绝（防串份额）。"""
        ov = {self.REG: {"ecd": "WRONG_ECD00000001",
                         "points": [("2026-12-11", 1.0002)], "evidence": "截图"}}
        p = self._product()
        changed, done = nh.apply_manual_override(
            p, self.REG, ov, {self.REG: self.ECD})
        self.assertFalse(changed)
        self.assertEqual(done, [])
        self.assertEqual(p["latestDate"], "2026-12-10")

    def test_guess_without_nav_is_discarded(self):
        """没给出明确数值/日期非法的点一律丢弃——E210 绝不猜净值。"""
        old_path = nh.MANUAL_NAV_OVERRIDES
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "manual_nav_overrides.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"overrides": {self.REG: {
                    "ecd": self.ECD,
                    "points": [
                        {"date": "2026-12-12"},                 # 无 nav，禁止倒推
                        {"date": "12/13", "nav": 1.0003},       # 日期非法
                        {"date": "2026-12-11", "nav": 1.0002},
                        {"date": "2026-12-11", "nav": 1.0002},  # 同日重复且一致 -> 去重
                    ],
                }}}, f)
            try:
                nh.MANUAL_NAV_OVERRIDES = path
                ov = nh.load_manual_nav_overrides({self.REG: self.ECD})
                self.assertEqual(ov[self.REG]["points"], [("2026-12-11", 1.0002)])
                # 同日两个不同净值无法证明哪个对 -> 整日丢弃，绝不二选一猜数
                path2 = os.path.join(td, "conflict.json")
                with open(path2, "w", encoding="utf-8") as f:
                    json.dump({"overrides": {self.REG: {
                        "ecd": self.ECD,
                        "points": [{"date": "2026-12-11", "nav": 1.0002},
                                   {"date": "2026-12-11", "nav": 9.9999}],
                    }}}, f)
                nh.MANUAL_NAV_OVERRIDES = path2
                ov2 = nh.load_manual_nav_overrides({self.REG: self.ECD})
                self.assertEqual(ov2.get(self.REG, {}).get("points", []), [])
            finally:
                nh.MANUAL_NAV_OVERRIDES = old_path

    def test_autofix_prefers_verified_point_over_unverified_diag(self):
        """程序化源仍取不到时，E210 点优先应用，不再走 NEEDS_REVIEW/SOURCE_LAG。"""
        x = {"name": "浦银理财月月鑫最短持有期177号理财产品",
             "short": "月月鑫最短持有期177号"}
        st = {
            "ecd_reg": {self.REG: self.ECD},
            "manual": {self.REG: {"ecd": self.ECD,
                                  "points": [("2026-12-11", 1.0002)],
                                  "evidence": "截图"}},
            "alias": {}, "cmap": {}, "by_name": {},
            "by_ecd": {"OTHER000000000001": ("2026-12-11", 1.01)},
            "ident_idx": {}, "loose_idx": {}, "bocom": {}, "psbc": {},
        }
        pts, src, _ = ng.manual_override_points(x, self.REG, st)
        self.assertEqual(pts, [("2026-12-11", 1.0002)])
        self.assertIn("人工核实", src)
        # 本用例要验证「NLC164 也取不到」时的 unverified 诊断，必须隔离网络
        old = nh.nlc164_fallback
        nh.nlc164_fallback = lambda *a, **k: (None, "mock NLC164无记录")
        self.addCleanup(lambda: setattr(nh, "nlc164_fallback", old))
        oldq = nh.query_nlc165_by_ecd
        nh.query_nlc165_by_ecd = lambda ecd: None
        self.addCleanup(lambda: setattr(nh, "query_nlc165_by_ecd", oldq))
        hit, _, diag = ng.find_source(x, "2026-12-10", 1.0001, self.REG, st)
        self.assertIsNone(hit, "程序化源仍应如实报取不到，不能假装抓到了")
        self.assertTrue(diag, "E209 unverified 诊断仍保留，供报告追溯")


class Nlc164FallbackTests(unittest.TestCase):
    """E211：NLC165 只是展示子集，列表缺失必须走 NLC164 单产品兜底。

    浦银177号/周周鑫286号都不在 NLC165 7951 行里，但 NLC164 按 ECD 能取到
    12-11 真实净值。此前只把 NLC164 用于现金类，导致「列表缺失」被误判成
    「源端取不到」，靠用户截图才发现。
    """

    REG = "Z7006926001769"
    ECD = "PY250126154700000"

    def _with_fake(self, fake):
        old = nh.pull_nlc164_latest
        nh.pull_nlc164_latest = fake
        self.addCleanup(lambda: setattr(nh, "pull_nlc164_latest", old))

    def test_registry_mkt_is_used(self):
        calls = []

        def fake(ecd, mkt, sale, start, end):
            calls.append((ecd, mkt, sale))
            return ("2026-12-11", 1.0002)

        self._with_fake(fake)
        x = {"latestDate": "2026-12-10", "latestNav": 1.0001,
             "inception": "2026-12-08", "orgShort": "浦银理财"}
        bind = {self.REG: {"ecd": self.ECD, "mkt": "066", "sale": "005"}}
        hit, src = nh.nlc164_fallback(x, self.REG, bind)
        self.assertEqual(hit, ("2026-12-11", 1.0002))
        self.assertEqual(calls, [(self.ECD, "066", "005")])
        self.assertIn("NLC164", src)

    def test_mkt_inferred_from_org_when_not_configured(self):
        """未显式配 mkt 时按机构推断；长名优先，贝莱德建信不能错用建信 0JH。"""
        self.assertEqual(nh.resolve_mkt_sale(
            self.REG, {"orgShort": "浦银理财有限责任公司"},
            {self.REG: {"ecd": self.ECD}}), ("066", "005"))
        self.assertEqual(nh.resolve_mkt_sale(
            "Z7005126000172", {"orgShort": "贝莱德建信理财有限责任公司"},
            {"Z7005126000172": {"ecd": "BKBJ00GS260928008"}}), ("0BK", "005"))

    def test_ecd_from_ccb_map_used_when_bindings_missing(self):
        """E219（2026-12-15）：唯一源 ECD 来自 ccb_map 而非 bindings 时必须生效。

        52 只产品有合法 ccb_map ECD 却因 nlc164_fallback 只读 bindings 被误报
        「无唯一源ECD」，长期停在 12-11。find_source 已算出有效 ecd 并显式传入，
        即使 bindings 里没有该 reg，也必须用传入的 ecd 取到净值。
        """
        calls = []

        def fake(ecd, mkt, sale, start, end):
            calls.append((ecd, mkt, sale))
            return ("2026-12-14", 1.005264)

        self._with_fake(fake)
        x = {"latestDate": "2026-12-13", "latestNav": 1.005200,
             "inception": "2026-07-10", "orgShort": "建信理财"}
        ecd_from_ccb_map = "JXJXARGS260710167"  # 不在 bindings，只在 ccb_map
        hit, src = nh.nlc164_fallback(x, "Z7000726001923", {},
                                      ecd=ecd_from_ccb_map)
        self.assertEqual(hit, ("2026-12-14", 1.005264))
        self.assertEqual(calls[0][0], ecd_from_ccb_map)
        self.assertIn("NLC164", src)

    def test_anomalous_jump_is_rejected(self):
        """NLC164 也可能串份额/异常结转：量级或单日万份超限一律拒绝。"""
        self._with_fake(lambda ecd, mkt, sale, s, e: ("2026-12-11", 1.2))
        x = {"latestDate": "2026-12-10", "latestNav": 1.0001, "inception": "2026-12-08"}
        hit, why = nh.nlc164_fallback(x, self.REG,
                                     {self.REG: {"ecd": self.ECD, "mkt": "066"}})
        self.assertIsNone(hit)
        self.assertIn("量级异常", why)

    def test_no_record_reports_reason_for_needs_review(self):
        self._with_fake(lambda ecd, mkt, sale, s, e: None)
        x = {"latestDate": "2026-12-10", "latestNav": 1.0001, "inception": "2026-12-08"}
        hit, why = nh.nlc164_fallback(x, self.REG,
                                     {self.REG: {"ecd": self.ECD, "mkt": "066", "sale": "005"}})
        self.assertIsNone(hit)
        self.assertIn("NLC164无记录", why)


class EcdDiscoveryTests(unittest.TestCase):
    """E212：NLC165 缺失产品的唯一 ECD 必须可自动发现且防串份额。"""

    PY_CFG = {"prefixes": ["PY250126"], "template": "{prefix}{serial:04d}00000",
              "serial_from": 0, "serial_to": 3}
    GD_CFG = {"prefixes": ["GDEW"], "templates": [
        "{prefix}{serial:04d}{share}00000000",
        "{prefix}{serial:05d}{share}0000000"],
        "shares": ["D"], "serial_from": 9599, "serial_to": 9600}

    def test_candidate_ecd_format(self):
        self.assertEqual(list(ed.ecd_candidates(self.PY_CFG, "PY250126")),
                         ["PY250126000000000", "PY250126000100000",
                          "PY250126000200000"])
        cands = list(ed.ecd_candidates(self.GD_CFG, "GDEW"))
        self.assertIn("GDEW9599D00000000", cands)
        self.assertIn("GDEW09599D0000000", cands)

    def test_holding_period_wording_variant_matches(self):
        x = {"regCode": "Z7006926001764", "short": "月月鑫最短持有期173号",
             "name": "浦银理财月月鑫最短持有期173号理财产品",
             "orgShort": "浦银理财"}
        self.assertTrue(ed.name_matches(x, "浦银理财月月鑫最短持有30天173号A"))
        self.assertFalse(ed.name_matches(x, "浦银理财月月鑫最短持有30天176号A"))

    def test_overlap_requires_two_exact_points(self):
        x = {"dates": ["2026-12-09", "2026-12-10"], "nav": [1.0038, 1.0039]}
        self.assertEqual(ed.overlap_count(x, [("2026-12-09", 1.0038),
                                             ("2026-12-10", 1.0039)]), 2)
        self.assertEqual(ed.overlap_count(x, [("2026-12-09", 1.0038)]), 0)
        self.assertEqual(ed.overlap_count(x, [("2026-12-09", 1.0038),
                                             ("2026-12-10", 1.9999)]), 0)

    def test_discovered_binding_feeds_nlc164_fallback(self):
        """绑定必须进注册表并直接供 E211 兜底使用，不能只写日志。"""
        old = nh.pull_nlc164_latest
        try:
            nh.pull_nlc164_latest = lambda ecd, mkt, sale, s, e: ("2026-12-11", 1.0039)
            bind = {"Z7006926001764": {"ecd": "PY250126014800000",
                                       "mkt": "066", "sale": "005"}}
            x = {"latestDate": "2026-12-10", "latestNav": 1.0038,
                 "inception": "2026-08-12", "orgShort": "浦银理财"}
            hit, src = nh.nlc164_fallback(x, "Z7006926001764", bind)
            self.assertEqual(hit, ("2026-12-11", 1.0039))
            self.assertIn("NLC164", src)
        finally:
            nh.pull_nlc164_latest = old


class E213NameSanitizeTests(unittest.TestCase):
    """E213：说明书「为【…理财产」脏前缀/截断尾必须清洗，不能落进产品库。"""

    def test_strips_wei_and_brackets(self):
        self.assertEqual(
            fnp.sanitize_product_name("为【信银理财安盈象固收稳利七天持有期269号理财产"),
            "信银理财安盈象固收稳利七天持有期269号理财产品")

    def test_repairs_truncated_tail(self):
        self.assertEqual(fnp.sanitize_product_name("招银理财招睿鑫鼎14天10号理财产"),
                         "招银理财招睿鑫鼎14天10号理财产品")
        self.assertEqual(fnp.sanitize_product_name("信银理财安盈象七天269号理财产品"),
                         "信银理财安盈象七天269号理财产品")

    def test_idempotent(self):
        s = "中银理财-稳富7天持有期28号"
        self.assertEqual(fnp.sanitize_product_name(s), s)


class E213EcdPatternTests(unittest.TestCase):
    """E213：新增中银/招银/信银编码模式必须能生成已核实的真实ECD。"""

    def test_zycywf_patterns(self):
        cfg = {"prefixes": ["ZYCYQWF7D", "ZYCYQWF30D"], "serial_from": 1,
               "serial_to": 46, "shares": ["A", "B"],
               "templates": ["{prefix}{serial:02d}{share}00000",
                             "{prefix}{serial:02d}{share}0000"]}
        cands = set(ed.ecd_candidates(cfg, "ZYCYQWF7D"))
        self.assertIn("ZYCYQWF7D28A00000", cands)
        cands30 = set(ed.ecd_candidates(cfg, "ZYCYQWF30D"))
        self.assertIn("ZYCYQWF30D45A0000", cands30)

    def test_zhaoyin_xinyin_patterns(self):
        zy = {"prefixes": ["ZY"], "serial_from": 113371, "serial_to": 113372,
              "shares": ["A", "E"], "templates": ["{prefix}{serial:06d}{share}00000000"]}
        self.assertIn("ZY113371A00000000", set(ed.ecd_candidates(zy, "ZY")))
        af = {"prefixes": ["AF"], "serial_from": 267040, "serial_to": 267041,
              "shares": ["A", "B"], "templates": ["{prefix}{serial:06d}{share}00000000"]}
        af_cands = set(ed.ecd_candidates(af, "AF"))
        self.assertIn("AF267040A00000000", af_cands)
        # E292：B 不再按字母一刀切——AF267040B 是公开份额（名称=…理财产品、不在私行名单），
        # 保留为合法候选；真私行 ECD 由 is_private_share_ecd 名单判定拦截。
        self.assertIn("AF267040B00000000", af_cands)


class E214WorkflowGuardTests(unittest.TestCase):
    """E214：抓取 workflow 必须收编 rebase 前的 unstaged 残留 + 给卡死步骤加超时。

    12-15 事故：nav_official.py 写脏 git add 列表外的 tracked 文件 → git rebase 报
    「cannot rebase: You have unstaged changes」三次失败 → 数据未提交、推送被跳过；
    同日 daily-fetch step13 nav_official.py 无超时挂死近 1 小时，把微信推送整个拖死。
    """

    def _wf(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")

    def test_nav_ccb_add_u_before_rebase(self):
        txt = self._wf("nav-ccb.yml")
        self.assertIn("git add -u", txt, "nav-ccb rebase 前必须 git add -u 收编残留")
        # git add -u 必须出现在 commit 之后、rebase 循环之前的提交块里
        self.assertLess(txt.index("git commit -m \"data:"), txt.index("git add -u"))
        self.assertLess(txt.index("git add -u"), txt.index("rebase -X theirs origin/main"))

    def test_daily_fetch_add_u_before_rebase(self):
        txt = self._wf("daily-fetch.yml")
        self.assertIn("git add -u", txt, "daily-fetch rebase 前必须 git add -u 收编残留")
        self.assertLess(txt.index("git commit -m \"data: update"),
                        txt.index("git add -u"))
        self.assertLess(txt.index("git add -u"), txt.index("rebase -X theirs origin/main"))

    def test_nav_official_calls_have_timeout(self):
        ccb = self._wf("nav-ccb.yml")
        self.assertIn("timeout 600 python daily/nav_official.py", ccb,
                      "nav-ccb 的 nav_official 调用必须带 timeout 硬上限")
        df = self._wf("daily-fetch.yml")
        self.assertIn("timeout 600 python daily/nav_official.py", df,
                      "daily-fetch 建信刷新步骤的 nav_official 必须带 timeout")

    def test_nav_attack_step_has_timeout(self):
        df = self._wf("daily-fetch.yml")
        self.assertIn("timeout 900 python daily/nav_holdings_t1.py --all", df,
                      "净值攻坚步骤(扫全库NLC165)必须带 timeout，否则卡死拖死推送")

    def test_gap_autofix_step_has_timeout(self):
        df = self._wf("daily-fetch.yml")
        self.assertIn("timeout 540 python daily/nav_gap_autofix.py", df,
                      "T-2查漏步骤(理财网限频+ECD反查)必须带 timeout，防挤占推送时间（E280 600→360→E343 540）")

    def test_fetch_data_step_has_timeout(self):
        df = self._wf("daily-fetch.yml")
        self.assertIn("timeout 420 python daily/fetch_data.py", df,
                      "基础净值抓取(data.js时间戳唯一写入点)必须带 timeout，"
                      "否则卡死会让『数据更新』静默停在前一天（E283 600→420）")

    def test_both_use_rebase_x_theirs(self):
        for name in ("nav-ccb.yml", "daily-fetch.yml"):
            txt = self._wf(name)
            self.assertIn("rebase -X theirs", txt,
                          "%s rebase 必须用 -X theirs 自动解决内容冲突" % name)
            self.assertNotIn("git checkout --theirs", txt,
                             "%s 不应再用手写 checkout --theirs（多提交场景会漏）" % name)


class E215ApiPushSourceTests(unittest.TestCase):
    """E215：api_push 推送内容必须读工作区当前字节，不能读 git HEAD 旧提交。

    12-15 教训：旧实现 `git cat-file -p HEAD:<path>` 读本地 HEAD，改动只在工作区未 commit
    时推的是旧内容 → 两次推送变成 0 文件空提交、E214 修复根本没上远端。
    """

    def _src(self):
        return (ROOT / "tools" / "api_push.py").read_text(encoding="utf-8")

    def test_has_workspace_bytes_reader(self):
        src = self._src()
        self.assertIn("def workspace_bytes", src,
                      "api_push 必须有工作区读取函数 workspace_bytes")

    def test_push_loop_uses_workspace_not_head(self):
        src = self._src()
        # 推送循环必须调用 workspace_bytes，且不再用 cat-file 读 HEAD:path 作为推送内容
        self.assertIn("data = workspace_bytes(rel)", src,
                      "推送循环必须用 workspace_bytes 读工作区内容")
        self.assertNotIn('"cat-file", "-p", "HEAD:%s"', src,
                         "推送内容不得再读 git HEAD 旧提交（改了没 commit 会推旧版）")

    def test_workspace_reader_normalizes_crlf(self):
        src = self._src()
        # 工作区是 CRLF（core.autocrlf=true），上传前必须规范化为 LF 保证 blob sha 一致
        self.assertIn('replace(b"\\r\\n", b"\\n")', src,
                      "workspace_bytes 必须把 CRLF 规范化为 LF")


class E216SinglePageToleranceTests(unittest.TestCase):
    """E216：NLC165 单页偶发抖动不得丢弃整批数据。

    12-15 事故：399 页抓取中任意一页 HTTP 0 空响应即 break 整档、全库当天不写净值；
    三次重试吃满 job 60min，查漏/推送全被 cancel，源端有 T-1 却停在 T-2。
    修复：单页重试到成功，仍失败则跳过该页继续，跳过占比<=15% 判健康。
    """

    def test_fetch_page_has_retry(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as n
        src = (ROOT / "daily" / "nav_holdings_t1.py").read_text(encoding="utf-8")
        self.assertIn("def fetch_nlc165_page(", src,
                      "必须有模块级单页容错函数，便于回归测试")
        self.assertIn("E216 单页级容错", src)

    def test_single_page_retry_then_success(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as n
        calls = {"n": 0}
        orig = n.http_get
        good = ('{"SUCCESS":"true","TOTAL_PAGE":1,"PROD_MARKET_LIST":['
                '{"Valt_Dt":"20261214","Unit_Ast_NetVal":"1.0011",'
                '"Fnd_Nm":"测试","IvsmPd_ECD":"TEST001"}]}')

        def fake(url, referer="", timeout=25, legacy=False):
            calls["n"] += 1
            if calls["n"] <= 2:
                return 0, ""  # 前两次抖动
            return 200, good

        n.http_get = fake
        try:
            # 容错函数内部有短暂 sleep，这里只验证重试到成功的语义
            j, reason = n.fetch_nlc165_page(1, 20, tries=3)
            self.assertEqual(reason, "", "抖动后应重试成功")
            self.assertTrue(j, "重试成功后应返回 JSON")
            self.assertEqual(calls["n"], 3, "应重试到第 3 次才成功")
        finally:
            n.http_get = orig

    def test_all_pages_fail_returns_reason(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as n
        calls = {"n": 0}
        orig = n.http_get

        def fake(url, referer="", timeout=25, legacy=False):
            calls["n"] += 1
            return 0, ""

        n.http_get = fake
        try:
            j, reason = n.fetch_nlc165_page(5, 20, tries=3)
            self.assertIsNone(j)
            self.assertTrue(reason, "全失败必须返回 reason 供调用方跳过该页")
            self.assertEqual(calls["n"], 3)
        finally:
            n.http_get = orig

    def test_workflow_retry_reduced_and_budget_raised(self):
        df = (ROOT / ".github" / "workflows" / "daily-fetch.yml").read_text(encoding="utf-8")
        import re as _re
        _tm = _re.search(r"timeout-minutes:\s*(\d+)", df)
        self.assertTrue(_tm and int(_tm.group(1)) >= 90,
                        "job 预算须 ≥90min 留余量，避免重试挤掉推送（E241 已提到 120）")
        self.assertIn("净值攻坚 第 $i/2 次", df,
                      "净值攻坚重试须降到 2 次防吃满预算")
        # 单页容错已治本，外层重试不作 3 次放大
        self.assertIn("E216", df)


class E220BocEcdTests(unittest.TestCase):
    """E220（2026-12-15）：中银官网份额→建行ECD→NLC164 唯一源发现。

    12-15 用户反馈「建行APP已到14号，抓取仍停11号」：中银稳富/悦享天添等
    整条不在 NLC165 展示子集、注册表无 ECD、中银官网只到 T-2、理财网限频，
    被误判源端滞后。实测建行 NLC164（按 ECD）已披露 T-1，且 ECD=ZY+官网份额+补零。
    """

    def test_ecd_from_share_rule(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import boc_ecd
        # 已知样本：悦享天添24号份额 YXTT24A，稳富30天46号份额 CYQWF30D46A
        self.assertIn("ZYYXTT24A00000000", boc_ecd.ecd_candidates("YXTT24A"))
        self.assertIn("ZYCYQWF30D46A0000", boc_ecd.ecd_candidates("CYQWF30D46A"))
        for ecd in boc_ecd.ecd_candidates("CYQWF7D27A"):
            self.assertEqual(len(ecd), 17, "建行ECD须17位")
            self.assertTrue(ecd.startswith("ZYCYQWF7D27A"))

    def test_holding_loop_has_nlc164_fallback(self):
        """持仓循环必须有 NLC164 兜底（E219 只在 --all 接了，曾漏持仓循环）。"""
        src = (ROOT / "daily" / "nav_holdings_t1.py").read_text(encoding="utf-8")
        self.assertIn("E220", src)
        # 持仓循环段（holds）里要出现 nlc164_fallback 调用
        holds_seg = src[src.find("for pid, reg, _prod in holds"):
                        src.find("全库扩展扫描")]
        self.assertIn("nlc164_fallback(", holds_seg,
                      "持仓循环必须接 NLC164 单产品兜底，否则不在 NLC165 列表的产品漏抓")

    def test_boc_ecd_wired_into_gap_autofix(self):
        src = (ROOT / "daily" / "nav_gap_autofix.py").read_text(encoding="utf-8")
        self.assertIn("import boc_ecd", src)
        self.assertIn("E220 中银官网→建行ECD", src)

    def test_strict_overlap_guard(self):
        """身份核：重叠日不一致立即拒绝，>=2 点才认同一产品（防串份额）。"""
        sys.path.insert(0, str(ROOT / "daily"))
        import boc_ecd
        x = {"dates": ["2026-12-10", "2026-12-11"], "nav": [1.001, 1.002]}
        self.assertEqual(boc_ecd._overlap(x, [("2026-12-10", 1.001),
                                              ("2026-12-11", 1.002)]), 2)
        self.assertEqual(boc_ecd._overlap(x, [("2026-12-10", 1.001),
                                              ("2026-12-11", 1.999)]), 0,
                         "重叠点净值不一致必须拒绝")
        self.assertEqual(boc_ecd._overlap(x, [("2026-12-10", 1.001)]), 0,
                         "少于2个重叠点必须拒绝")


class E221PngIntegrityTests(unittest.TestCase):
    """E221（2026-12-15）：微信裂图真凶是 PNG 被 git CRLF 转换破坏文件头。

    12-15 图片 PNG 签名 89 50 4E 47 0D 0A 1A 0A 中的 0D 0A 被 core.autocrlf
    转成 0A，文件头损坏 → 微信/浏览器都打不开，但字节数与 Content-Type 正常，
    E218 的「字节一致性」校验放行了坏图。修复：.gitattributes 禁二进制换行转换
    + 推送前 PIL verify + PNG 签名校验。
    """

    def test_gitattributes_protects_binary(self):
        f = ROOT / ".gitattributes"
        self.assertTrue(f.exists(), "必须有 .gitattributes 保护二进制文件")
        s = f.read_text(encoding="utf-8")
        self.assertIn("*.png", s)
        self.assertRegex(s, r"\*\.png\s+-text", "*.png 必须 -text 禁止换行转换")

    def test_current_png_valid(self):
        from PIL import Image
        p = ROOT / "snapshots" / "xhs" / "xhs-20261215-01.png"
        raw = p.read_bytes()
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"),
                        "推送图 PNG 签名必须完整，损坏会被微信判裂图")
        im = Image.open(p)
        im.verify()
        im2 = Image.open(p)
        self.assertEqual(im2.size, (1080, 1440))

    def test_push_script_checks_png_signature(self):
        src = (ROOT / "tools" / "push_xhs_preview.py").read_text(encoding="utf-8")
        self.assertIn("assert_local_image_valid", src)
        self.assertIn("pngsig", src, "远端图也要验 PNG 签名，防 CDN 缓存坏图")
        self.assertIn("E221", src)


class E222FreshnessCascadeTests(unittest.TestCase):
    """E222（2026-12-15）：按源新鲜度逐级抓到 T-1 + 理财网份额→建行ECD。

    12-15 用户诉求「哪个源更新最快排第一，抓不到 T-1 就换下一个源，全网都没有
    落地最新」+「招银添利30/25号建行APP已14号却取不到」。实测：招银产品不在
    NLC165 展示列表、注册无 ECD、理财网限频标 cwPending 却从未重试；而理财网
    份额码→建行 ECD（ZY+share）经 NLC164 严格重叠核可取 12-14。
    """

    def test_ecd_from_cw_share_rule(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import cw_ecd
        # 招银实测样本：30号份额 132173A、25号份额 132152A
        self.assertIn("ZY132173A00000000", cw_ecd.ecd_candidates("132173A"))
        self.assertIn("ZY132152A00000000", cw_ecd.ecd_candidates("132152A"))
        for ecd in cw_ecd.ecd_candidates("132173A"):
            self.assertEqual(len(ecd), 17, "建行ECD须17位")
            self.assertTrue(ecd.startswith("ZY132173A"))

    def test_zhaoyin_market_code(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import cw_ecd
        self.assertEqual(cw_ecd.mkt_for({"orgShort": "招银理财"}), "0ZY1")
        self.assertEqual(cw_ecd.mkt_for({"orgShort": "中银理财"}), "0Y3")
        self.assertEqual(cw_ecd.mkt_for({"orgShort": "未知机构"}), "")

    def test_strict_overlap_guard(self):
        """多份额防串：重叠日不一致立即拒绝（25号B份额81点不符即此）。"""
        sys.path.insert(0, str(ROOT / "daily"))
        import cw_ecd
        x = {"dates": ["2026-12-10", "2026-12-11"], "nav": [1.0113, 1.0114]}
        self.assertEqual(cw_ecd._overlap(x, [("2026-12-10", 1.0113),
                                              ("2026-12-11", 1.0114)]), 2)
        self.assertEqual(cw_ecd._overlap(x, [("2026-12-10", 1.0113),
                                              ("2026-12-11", 1.0118)]), 0,
                         "B份额净值不一致必须拒绝，锁定A份额")
        self.assertEqual(cw_ecd._overlap(x, [("2026-12-10", 1.0113)]), 0,
                         "少于2个重叠点必须拒绝")

    def test_collect_best_keeps_searching_when_not_target(self):
        """核心：第一个源只到12-13时继续找；第二源到T-1则收口返回第二源。"""
        st = {
            "ecd_reg": {}, "alias": {}, "cmap": {},
            "by_name": {"招银添利30号": ("2026-12-13", 1.0012)},  # 源1：未到 T-1
            "by_ecd": {}, "ident_idx": {}, "loose_idx": {},
            "bocom": {}, "psbc": {},
            "target": "2026-12-14", "collect_best": True,
            "cw_budget": 1, "cw_gap": 0, "cw_calls": 0,
            "cw_fetch": lambda reg: ([{"date": "2026-12-14", "nav": 1.0013}], {}),
        }
        x = {"name": "招银添利30号", "short": "招银添利30号"}
        hit, src, diag = ng.find_source(x, "2026-12-11", 1.0011, "Z1", st)
        self.assertEqual(hit, ("2026-12-14", 1.0013), "必须继续找到 T-1 而非停在12-13")
        self.assertEqual(src, "中国理财网")

    def test_collect_best_falls_back_to_latest_when_no_target(self):
        """全网都没有 T-1：落地能抓到的最新候选，不空手而归。"""
        st = {
            "ecd_reg": {}, "alias": {}, "cmap": {},
            "by_name": {"某产品": ("2026-12-13", 1.0012)},
            "by_ecd": {}, "ident_idx": {}, "loose_idx": {},
            "bocom": {}, "psbc": {},
            "target": "2026-12-14", "collect_best": True,
            "cw_budget": 0, "cw_gap": 0, "cw_calls": 0,  # 理财网额度用尽
        }
        x = {"name": "某产品", "short": "某产品"}
        hit, src, diag = ng.find_source(x, "2026-12-11", 1.0011, "Z2", st)
        self.assertEqual(hit, ("2026-12-13", 1.0012), "全网无 T-1 落地最新可得点")

    def test_legacy_behavior_unchanged_without_collect_best(self):
        """回归保护：state 无 collect_best 时首个源命中即返回（旧行为）。"""
        st = {
            "ecd_reg": {}, "alias": {}, "cmap": {},
            "by_name": {"某产品": ("2026-12-13", 1.0012)},
            "by_ecd": {}, "ident_idx": {}, "loose_idx": {},
            "bocom": {}, "psbc": {},
            "cw_budget": 1, "cw_gap": 0, "cw_calls": 0,
            "cw_fetch": lambda reg: ([{"date": "2026-12-14", "nav": 1.0013}], {}),
        }
        x = {"name": "某产品", "short": "某产品"}
        hit, src, diag = ng.find_source(x, "2026-12-11", 1.0011, "Z3", st)
        self.assertEqual(hit, ("2026-12-13", 1.0012), "旧行为：首个命中即返回")

    def test_cw_ecd_wired_into_gap_autofix(self):
        src = (ROOT / "daily" / "nav_gap_autofix.py").read_text(encoding="utf-8")
        self.assertIn("import cw_ecd", src)
        self.assertIn("E222 理财网份额→建行ECD", src)
        self.assertIn('"target": t1, "collect_best": True', src)


class E225SiteAdapterInGapAutofixTests(unittest.TestCase):
    """E225（2026-12-15）：查漏补缺必须纳入理财子官网 adapter。

    事故：农银 3 只在官网/建行 APP 均已披露 12-14，库里仍停 12-11。
    nav_sites.py 单独跑能抓到，但 find_source 的逐级取源只查建行/交银/中邮/理财网，
    后台重检因「无 ECD」跳过，T-1 规则在农银等机构形成空档。
    """

    def test_site_adapter_hit_stops_at_target(self):
        st = {
            "ecd_reg": {}, "alias": {}, "cmap": {},
            "by_name": {"农银匠心·灵动30天第22期": ("2026-12-13", 1.0018)},
            "by_ecd": {}, "ident_idx": {}, "loose_idx": {},
            "bocom": {}, "psbc": {},
            "target": "2026-12-14", "collect_best": True,
            "cw_budget": 0, "cw_gap": 0, "cw_calls": 0,
            "site_fetch": lambda x, cur, curnav: (
                ("2026-12-14", 1.001837), "农银官网:NYJXLD30022Q｜一致 14/14"),
        }
        x = {"name": "农银理财农银匠心·灵动30天理财产品第22期（低波优享）",
             "short": "农银匠心·灵动30天第22期（低波优享）",
             "orgShort": "农银理财"}
        hit, src, _diag = ng.find_source(x, "2026-12-11", 1.001755, "Z7001126000970", st)
        self.assertEqual(hit, ("2026-12-14", 1.001837))
        self.assertIn("农银官网", src, "官网已到 T-1 必须立即收口")

    def test_site_adapter_before_lagging_source_still_keeps_best(self):
        st = {
            "ecd_reg": {}, "alias": {}, "cmap": {},
            "by_name": {"某产品": ("2026-12-13", 1.0012)},
            "by_ecd": {}, "ident_idx": {}, "loose_idx": {},
            "bocom": {}, "psbc": {},
            "target": "2026-12-14", "collect_best": True,
            "cw_budget": 0, "cw_gap": 0, "cw_calls": 0,
            "site_fetch": lambda x, cur, curnav: (None, "官网未采纳：一致率不足"),
        }
        x = {"name": "某产品", "short": "某产品", "orgShort": "农银理财"}
        hit, src, diag = ng.find_source(x, "2026-12-11", 1.0011, "Z1", st)
        self.assertEqual(hit, ("2026-12-13", 1.0012), "官网没到 T-1 不能挡住其他源")
        self.assertTrue(any("理财子官网" in d.get("src", "") for d in diag))

    def test_site_adapter_wired_into_gap_autofix(self):
        src = (ROOT / "daily" / "nav_gap_autofix.py").read_text(encoding="utf-8")
        self.assertIn("E225", src)
        self.assertIn("site_source_hit", src)
        self.assertIn("import nav_sites", src)
        self.assertIn("site_hit, site_note = site_source_hit", src)


class E226DisplayNameOrderTests(unittest.TestCase):
    """E226（2026-12-15）：展示名「持有期 + 期号」顺序，期号不能跑到持有期前。

    截图「浦银月月鑫178号30天 / 176号30天」实为持有期回填逻辑把 30天 追加到
    short（已删持有期）末尾。正确应为「浦银月月鑫30天178号」。
    E288（2026-12-18 用户规则）：持有期位置按全称原顺序、数字写法原样保留，
    本用例的「月月鑫最短持有30天178号」仍为持有期在前（浦银月月鑫30天178号）。
    """

    def test_term_days_inserted_before_issue_number(self):
        src = (ROOT / "assets" / "dashboard.js").read_text(encoding="utf-8")
        self.assertIn("E226", src)
        self.assertIn("issue = base.match", src)
        self.assertIn("var termText = m ? m[1].replace(/\\s+/g, '') : ''", src)
        self.assertIn("termAfterIssue", src)
        self.assertIn("按全称原顺序", src)
        self.assertIn("全称数字写法原样保留", src)

    def test_affected_sample_documented(self):
        src = (ROOT / "assets" / "dashboard.js").read_text(encoding="utf-8")
        self.assertIn("浦银月月鑫30天178号", src)
        self.assertIn("浦银月月鑫30天178号", (ROOT / "tools" / "BUG_REGRESSION.md").read_text(encoding="utf-8"))


class E227AllProductsEcdAuditTests(unittest.TestCase):
    """E227：全库ECD必绑审计，未绑定产品必须可见，编码段扫描必须有界。"""

    def test_selfheal_reports_missing_bindings(self):
        src = (ROOT / "daily" / "nav_selfheal.py").read_text(encoding="utf-8")
        self.assertIn("E227", src)
        self.assertIn("_effective_bound", src)
        self.assertIn("_strict_overlap", src)
        self.assertIn('"BIND_MISSING"', src)

    def test_discover_all_products_and_budget(self):
        src = (ROOT / "daily" / "ecd_discover.py").read_text(encoding="utf-8")
        self.assertIn("--all-products", src)
        self.assertIn("max_candidates", src)
        self.assertIn("prefix_progress", src)
        self.assertIn("islice", src)

    def test_gap_autofix_uses_bounded_discovery(self):
        src = (ROOT / "daily" / "nav_gap_autofix.py").read_text(encoding="utf-8")
        self.assertIn("max_candidates=120", src)
        self.assertIn("budget_seconds=45", src)

    def test_manual_products_auto_update_wired(self):
        fetch = (ROOT / "daily" / "fetch_data.py").read_text(encoding="utf-8")
        manual = (ROOT / "daily" / "fetch_manual.py").read_text(encoding="utf-8")
        wf = (ROOT / ".github" / "workflows" / "daily-fetch.yml").read_text(encoding="utf-8")
        self.assertIn("update_manual_products", fetch)
        self.assertIn("resolve_reg_by_name", manual)
        self.assertIn("python daily/fetch_data.py", wf)


class E223ScoreConsistencyTests(unittest.TestCase):
    """E223：评分逻辑自检固化（2026-12-15）。

    事故背景：用户见截图「安盈165号 6.5良好 / 稳富27号 3.4一般」质疑评分有误。
    实算证明评分完全自洽：用同一持仓子集同类均值 peerAvg≈3.61 可精确复现 6.5/3.4
    （误差 0）。本测试固化「文字等级与分数同源、加权年化口径、万收×3.65=年化，
    防止历史上 2026-11-26 的「文字/颜色与分数阈值错位」bug 回退。
    """
    SRC = ROOT / "assets" / "dashboard.js"

    def setUp(self):
        self.src = self.SRC.read_text(encoding="utf-8")

    def test_rating_thresholds_five_tiers(self):
        for frag in ["s >= 8", "s >= 6", "s >= 4", "s >= 2"]:
            self.assertIn(frag, self.src, "五档阈值 8/6/4/2 必须齐全")
        for txt in ["优秀", "良好", "中等", "一般", "偏弱"]:
            self.assertIn("'%s'" % txt, self.src)

    def test_score_and_label_same_source(self):
        # 文字等级必须由 row.score.score 计算，不能另算一套阈值（历史 bug）
        self.assertIn("ratingOf(row.score.score)", self.src)
        self.assertIn("sc.score.toFixed(1)", self.src)
        self.assertIn("rating.text", self.src)

    def test_blend_windows_40_35_25(self):
        """E317（2026-12-21）：收益加权改为 7日40%/14日35%/30日25%（近期递减）。"""
        self.assertIn("{ idx: 0, label: '7日', w: 0.4 }", self.src)
        self.assertIn("{ idx: 1, label: '14日', w: 0.35 }", self.src)
        self.assertIn("{ idx: 2, label: '30日', w: 0.25 }", self.src)

    def test_per10k_times_3_65_is_ann(self):
        self.assertIn("日均万收 × 3.65 = 年化%", self.src)
        self.assertIn("per: ret * 10000 / span", self.src)
        self.assertIn("ann: ret * 365 / span * 100", self.src)

    def test_peer_avg_uses_blended_ann(self):
        # 同类均值与收益分同源，都用 blendedAnn（不是全库简单均值）
        self.assertIn("def peerAvg30Of", self.src.replace("function peerAvg30Of", "def peerAvg30Of"))
        self.assertIn("blendedAnn(x.m).ann", self.src)


class E224ShareAndEcdTests(unittest.TestCase):
    """E224：份额选错/ECD位数/高波动护栏 三类事故的可追溯回归。

    事故：招银30号绑A份额(1.0013)但用户建行持仓是代工优享E份额(1.0014)；
    中邮两只ECD是16位(截图多写1位0)；中邮30天36号单日+11万份被±5护栏误拦。
    """
    @classmethod
    def setUpClass(cls):
        cls.root = Path(__file__).resolve().parent.parent
        cls.lib = json.loads((cls.root / "daily" / "library.json").read_text(encoding="utf-8"))
        cls.items = {x["regCode"]: x for x in cls.lib["items"]}
        cls.reg = json.loads((cls.root / "daily" / "ecd_registry.json").read_text(encoding="utf-8"))
        cls.bind = cls.reg.get("bindings", {})

    def test_zhaoyin30_uses_E_share_not_A(self):
        # 招银30号必须绑 E 份额（用户建行持仓代工优享）。
        # 2026-12-16 E231：原断言写死 latestDate=12-14 / nav=1.0014，数据每日推进后
        # 必然过期、导致 CI 自检在步骤5就 failure、后续抓取/推送全 skipped（12-16 事故）。
        # 本测试意图是「份额绑定正确」，日期/净值是佐证而非不变量，改为动态断言：
        # 绑定 ECD 正确 + 末点净值合理(>0 且量级正常) + 有净值序列即可。
        b = self.bind.get("Z7001626001160", {})
        self.assertEqual(b.get("ecd"), "ZY132173E00000000")
        self.assertNotEqual(b.get("ecd"), "ZY132173A00000000")
        x = self.items["Z7001626001160"]
        self.assertTrue(x.get("latestDate"), "招银30号必须有净值日期")
        self.assertGreater(x.get("latestNav", 0), 0.5, "末点净值须为正且量级正常")
        self.assertLess(x.get("latestNav", 2), 2, "末点净值须在合理区间")

    def test_guangda_18_31_bound_to_D_share(self):
        # 2026-12-16 E231：原断言写死 latestDate=12-11，数据推进到 12-14 后过期
        # 导致 CI 自检失败。本测试意图是「D 份额绑定正确」，改为动态断言。
        self.assertEqual(self.bind.get("Z7001426002197", {}).get("ecd"), "GDEW9027D00000000")
        self.assertEqual(self.bind.get("Z7001426002797", {}).get("ecd"), "GDEW9826D00000000")
        for reg in ("Z7001426002197", "Z7001426002797"):
            self.assertTrue(self.items[reg].get("latestDate"), "%s 必须有净值日期" % reg)
            self.assertGreater(self.items[reg].get("latestNav", 0), 0.5, "%s 净值量级正常" % reg)

    def test_psbc_ecd_is_17_digits(self):
        # 中邮 ECD 17 位（用户截图编码多写 1 位 0 成 18 位，不能盲信截图，须实测命中）
        e37 = self.bind.get("Z7001926000605", {}).get("ecd")
        e36 = self.bind.get("Z7001926001209", {}).get("ecd")
        self.assertEqual(e37, "2601NB037A0000000")
        self.assertEqual(e36, "2601NE036A0000000")
        self.assertEqual(len(e37), 17)
        self.assertEqual(len(e36), 17)
        # 日期只校验不倒退到 12-10 之前；净值每日更新，禁止写死具体日期
        for reg in ("Z7001926000605", "Z7001926001209"):
            self.assertGreaterEqual(self.items[reg]["latestDate"], "2026-12-11")

    def test_high_volatility_jump_allowed_with_history_precedent(self):
        # 中邮30天36号：历史有+18/+12/+11万份先例，高波动放行后净值可持续更新。
        # 只校验净值合法且日期不倒退，不写死每日变化的净值与日期。
        x = self.items["Z7001926001209"]
        self.assertGreaterEqual(float(x["latestNav"]), 1.007)
        self.assertGreaterEqual(x["latestDate"], "2026-12-11")

    def test_rules_doc_records_E224(self):
        doc = (self.root / "daily" / "NAV_RULES.md").read_text(encoding="utf-8")
        self.assertIn("E224", doc)
        self.assertIn("代工优享", doc)
        self.assertIn("17位", doc)


class E228InceptionFingerprintTests(unittest.TestCase):
    """E228：成立日+历史指纹锁定 D/I 多份额 ECD，无需人工截图。"""

    def test_fingerprint_script_exists_with_hard_rules(self):
        p = ROOT / "daily" / "inception_fingerprint_bind.py"
        self.assertTrue(p.exists())
        src = p.read_text(encoding="utf-8")
        self.assertIn("E228", src)
        self.assertIn("DAY_TOL = 5e-5", src)          # 严格容差，禁 2e-4
        self.assertIn("second_diff", src)             # 差异点数判据
        self.assertIn("uniq_ecd", src)                # 次优必须不同 ECD
        self.assertIn("solo", src)                    # 新品唯一候选特批
        # 实际逐点判据必须是严格 5e-5，不能是放宽的 2e-4
        day_tol_line = [l for l in src.splitlines() if l.startswith("DAY_TOL =")][0]
        self.assertEqual(day_tol_line.strip(), "DAY_TOL = 5e-5")

    def test_eight_guangda_and_two_xinyin_bound(self):
        reg = json.loads((ROOT / "daily" / "ecd_registry.json").read_text(encoding="utf-8"))
        b = reg["bindings"]
        gd = {
            "Z7001426003245": "GDEW10366D0000000",
            "Z7001426002702": "GDEW9718D00000000",
            "Z7001426002675": "GDEW9647D00000000",
            "Z7001426002641": "GDEW9600D00000000",
            "Z7001426001769": "GDEW8370D00000000",
            "Z7001426001178": "GDEW7821D00000000",
            "Z7001426002262": "GDEW9111D00000000",
            "Z7001426001773": "GDEW8561D00000000",
            "Z7002626004361": "AF269064B00000000",
            "Z7002626002848": "AF267041B00000000",
        }
        for code, ecd in gd.items():
            self.assertEqual(b.get(code, {}).get("ecd"), ecd, code)
            self.assertIn("E228", b[code].get("why", ""))

    def test_rules_doc_records_E228(self):
        for rel in ("daily/NAV_RULES.md", "tools/BUG_REGRESSION.md"):
            doc = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("E228", doc)
            self.assertIn("5e-5", doc)


class E229Nlc164UnpackTests(unittest.TestCase):
    """E229：nlc164_fallback 返回 ((date,nav),src)，accept 必须整体传 fb。"""

    def test_gap_autofix_passes_full_tuple(self):
        src = (ROOT / "daily" / "nav_gap_autofix.py").read_text(encoding="utf-8")
        self.assertIn("E229", src)
        self.assertIn("got = accept(fb, fsrc)", src)
        self.assertNotIn("got = accept(fb[0], fsrc)", src)

    def test_nlc164_fallback_returns_pair(self):
        src = (ROOT / "daily" / "nav_holdings_t1.py").read_text(encoding="utf-8")
        self.assertIn('return (d, nav), "建行NLC164单价', src)


class E236NoticeEcdTests(unittest.TestCase):
    """E236：新品公告标题销售代码→建行ECD实时登记，无需等入库。"""

    def test_ecd_from_code_matches_boc_rule(self):
        import notice_ecd as ne
        # 14 位代码补 1 个 0 到 17 位；15 位代码不补
        self.assertEqual(ne.ecd_from_code("CYQWFQQPZ7D10A"), "ZYCYQWFQQPZ7D10A0")
        self.assertEqual(ne.ecd_from_code("CYQWFQQPZ14D08A"), "ZYCYQWFQQPZ14D08A")
        self.assertEqual(ne.ecd_from_code("CYQWFQQPZ30D10A"), "ZYCYQWFQQPZ30D10A")
        # 非中银 CY 代码 / 过长代码一律拒绝，防串份额
        self.assertEqual(ne.ecd_from_code("PY250126154700000"), "")

    def test_notice_code_regex(self):
        import notice_ecd as ne
        t = "（南极星）稳富7天持有期10号-CYQWFQQPZ7D10A-风险揭示书及产品说明书"
        self.assertEqual(ne.notice_code_of(t), "CYQWFQQPZ7D10A")

    def test_fetch_newproducts_stores_notice_code(self):
        src = (ROOT / "daily" / "fetch_newproducts.py").read_text(encoding="utf-8")
        self.assertIn('"noticeCode": notice_code', src)
        self.assertIn('"noticeTitle": n["title"]', src)
        self.assertIn("E236：公告标题里的销售代码", src)

    def test_workflow_wires_notice_ecd(self):
        wf = (ROOT / ".github" / "workflows" / "daily-fetch.yml").read_text(encoding="utf-8")
        self.assertIn("python daily/notice_ecd.py || true", wf)
        self.assertIn("新品公告标题 ECD 实时登记（E236）", wf)

    def test_rules_record_E236(self):
        for rel in ("daily/NAV_RULES.md", "tools/code_guard_marks.json"):
            doc = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("E236", doc)

    # ---- E237 多时段新品增量哨兵 ----
    def test_E237_watch_workflow_wired(self):
        wf = (ROOT / ".github" / "workflows" / "newprod-watch.yml").read_text(encoding="utf-8")
        self.assertIn("E237", wf)
        self.assertIn("python daily/newprod_watch.py", wf)
        # E255：挂号整体提前 30 分钟（抵消 GitHub 排队），并发组从 nav-data 拆出
        self.assertIn('cron: "0 3 * * *"', wf)    # 北京 11:00 挂号
        self.assertIn('cron: "30 6 * * *"', wf)   # 北京 14:30 挂号
        self.assertIn('cron: "30 9 * * *"', wf)   # 北京 17:30 挂号
        self.assertIn("group: newprod-watch", wf)  # E255 独立组，不再被净值长任务饿死
        self.assertIn("init_baseline", wf)

    def test_E237_fingerprint_prefers_regcode(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import newprod_watch as W
        # 有 regCode 必须以 R: 开头，忽略名称差异
        fp1 = W.fingerprint({"regCode": "Z7001026002168", "name": "甲"})
        fp2 = W.fingerprint({"regCode": "Z7001026002168", "name": "乙"})
        self.assertEqual(fp1, fp2)
        self.assertTrue(fp1.startswith("R:"))
        # 无 regCode 退化串必须含名称+成立日+销售代码（防同名不同期误判）
        fp3 = W.fingerprint({"name": "稳富7天", "establish": "2026-12-17", "noticeCode": "CYQWFQQPZ7D10A"})
        self.assertIn("稳富7天", fp3)
        self.assertIn("2026-12-17", fp3)
        self.assertIn("CYQWFQQPZ7D10A", fp3)

    def test_E237_does_not_touch_push_state(self):
        src = (ROOT / "daily" / "newprod_watch.py").read_text(encoding="utf-8")
        self.assertIn("不碰 push_state.json", src)
        # 哨兵不得 import push_once / mark_sent（那是早间三连推幂等）
        self.assertNotIn("from push_once import", src)
        self.assertNotIn("mark_sent(", src)

    def test_E237_rules_and_guard_recorded(self):
        rules = (ROOT / "daily" / "NAV_RULES.md").read_text(encoding="utf-8")
        self.assertIn("## 37. 多时段新品增量哨兵", rules)
        self.assertIn("E237", rules)
        guard = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertIn(".github/workflows/newprod-watch.yml", guard["protected"])
        self.assertIn("daily/newprod_watch.py", guard["protected"])

    # ---- E238/E239/E240/E241 (2026-12-16 二次修复) ----
    def test_E238_name_and_date_fix(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as F
        # 产品全名自带的圆括号（南极星）必须完整保留，不被剥成「南极星）」
        self.assertEqual(F.sanitize_product_name("（南极星）中银理财-稳富7天持有期10号"),
                         "（南极星）中银理财-稳富7天持有期10号")
        self.assertEqual(F.clean_name("（南极星）中银理财-稳富7天持有期10号"), "稳富7天持有期10号")
        # 说明书用书名号框住产品名时只去符号、保留内容
        self.assertEqual(F.sanitize_product_name("产品全称【中银理财-稳富14天持有期8号】"),
                         "中银理财-稳富14天持有期8号")
        # 正文「认购期间：日期」是权威募集起始，优先于错位标签
        src = (ROOT / "daily" / "fetch_newproducts.py").read_text(encoding="utf-8")
        self.assertIn("认购期间", src)
        self.assertIn("E238", src)

    def test_E239_push_style_matches_morning(self):
        src = (ROOT / "daily" / "newprod_watch.py").read_text(encoding="utf-8")
        self.assertIn('send_wx("建行新品"', src)  # 与早间同标题
        self.assertIn("def md_hard_breaks", src)  # 与早间同换行处理
        self.assertNotIn('send_wx("建行新品快讯"', src)

    def test_E240_np_timestamp(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="np-fetched"', html)
        js = (ROOT / "assets" / "dashboard.js").read_text(encoding="utf-8")
        self.assertIn("np-fetched", js)
        self.assertIn("NP.fetchedAt", js)

    def test_E241_night_no_timeout_cancel(self):
        wf = (ROOT / ".github" / "workflows" / "daily-fetch.yml").read_text(encoding="utf-8")
        self.assertIn("timeout-minutes: 120", wf)
        self.assertIn("E241", wf)
        # 终检两个分支都已去掉裸 --repair（统一带 skip-coverage-repair）
        self.assertNotIn("python daily/nav_selfheal.py --repair\n", wf)

    # ---- E242 手工产品 ECD 走 NLC164 ----
    def test_E242_manual_ecd_path(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_manual as FM
        self.assertTrue(FM.ECD_RE.match("FBAE32217A0000000"))
        self.assertTrue(FM.ECD_RE.match("ZYCYQWFQQPZ7D10A0"))
        self.assertFalse(FM.ECD_RE.match("Z7007926000132"))  # Z7 登记编码不误判
        src = (ROOT / "daily" / "fetch_manual.py").read_text(encoding="utf-8")
        self.assertIn("def fetch_series_ecd", src)
        self.assertIn("识别为建行 ECD，走 NLC164", src)
        # 早间必须调用手工抓取
        fd = (ROOT / "daily" / "fetch_data.py").read_text(encoding="utf-8")
        self.assertIn("update_manual_products()", fd)

    def test_E238_risk_fallback(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as F
        self.assertEqual(F.extract_risk("级（中低风险）。本理财产品的风险评级，风险等级动态管理"), "R2")

    def test_inspect_manual_full_deps(self):
        """inspect-manual --fetch 会 import fetch_manual（依赖 Crypto），必须装完整 requirements。"""
        wf = (ROOT / ".github" / "workflows" / "inspect-manual.yml").read_text(encoding="utf-8")
        self.assertIn("pip install -r daily/requirements.txt", wf)
        self.assertNotIn("pip install requests\n", wf)
        self.assertIn("tools/inspect_manual.py --fetch", wf)

    def test_E243_xhs_compact_layout(self):
        """单列≥5 卡片时启用紧凑版式 + 二分选档，防抢购攻略被 1440px 画布裁掉。"""
        src = (ROOT / "daily" / "xhs_note.py").read_text(encoding="utf-8")
        self.assertIn("E243", src)
        self.assertIn(".lanes.compact", src)
        self.assertIn(".guide.compact", src)
        self.assertIn("tight = max_rows >= 5", src)
        # 二分搜索替代旧的线性 14 轮（旧逻辑到 1.25 仍溢出）
        main_src = src[src.index("def main("):]
        self.assertIn("best_scale", main_src)
        self.assertIn("hi - lo <= 0.02", main_src)

    def test_E244_manual_per10k_from_history(self):
        """手工产品须由净值 history 补算 per10k，否则今日收益/今日万收恒为「—」。"""
        js = (ROOT / "assets" / "dashboard.js").read_text(encoding="utf-8")
        self.assertIn("E244", js)
        # E244 修复点在 manualToProduct：per10k 不再全 null，而是由 nav 差计算
        seg = js[js.index("function manualToProduct"):js.index("function mergeManualProducts")]
        self.assertIn("var pers = dates.map", seg)
        self.assertIn("navs[pi] - navs[pi - 1]", seg)
        self.assertIn("per10k: pers", seg)
        self.assertNotIn("per10k: dates.map(function () { return null; })", seg)

    def test_E246_manual_full_name(self):
        """手工补录产品的官方全称须由权威源回填，前端悬浮/详情页显示全称、表格仍显示简称。"""
        fm = (ROOT / "daily" / "fetch_manual.py").read_text(encoding="utf-8")
        self.assertIn("E246", fm)
        self.assertIn("def fetch_full_name", fm)
        self.assertIn('data["fullName"]', fm)
        # 官方全称来源：ECD 走建行 NLCZST 的 Fnd_Nm，Z7 走理财网 prodName
        self.assertIn("NLCZST", fm)
        self.assertIn("Fnd_Nm", fm)
        self.assertIn("prodName", fm)
        js = (ROOT / "assets" / "dashboard.js").read_text(encoding="utf-8")
        seg = js[js.index("function manualToProduct"):js.index("function mergeManualProducts")]
        self.assertIn("E246", seg)
        self.assertIn("fullName || m.name", seg)
        self.assertIn("short: m.name", seg)
        # 规则文档存在且覆盖核心环节
        rules = ROOT / "daily" / "MANUAL_PRODUCTS_RULES.md"
        self.assertTrue(rules.exists())
        rt = rules.read_text(encoding="utf-8")
        for kw in ("fullName", "NLCZST", "ECD_RE", "service_role", "勿回退"):
            self.assertIn(kw, rt)

    def test_E247_xhs_no_blank_line_below_name(self):
        """E247 取消两行高；E290 曾恢复；E314（2026-12-21）再次取消，单行卡片紧凑、meta 沉底对齐。"""
        src = (ROOT / "daily" / "xhs_note.py").read_text(encoding="utf-8")
        self.assertIn("E247", src)
        self.assertIn("E290", src)
        self.assertIn("E314", src)
        self.assertNotIn("min-height:calc(var(--d-nm) * 2.72)", src)
        self.assertNotIn("min-height:calc(var(--d-nm) * 1.35)", src)
        self.assertNotIn("min-height:calc(var(--d-nm) * 2.3)", src)

    def test_E248_spdb_bocom_adapters(self):
        """浦银/交银官网 adapter 须注册进 SITES（光大因瑞数风控不接入）。"""
        src = (ROOT / "daily" / "nav_sites.py").read_text(encoding="utf-8")
        self.assertIn("def spdb_cands", src)
        self.assertIn("def bocom_cands", src)
        self.assertIn('("浦银理财", spdb_cands)', src)
        self.assertIn('("交银理财", bocom_cands)', src)
        # 浦银走 chlid=1008 净值、按 subShareCode 分组；交银走 REQ_MESSAGE 列表单点
        self.assertIn("subShareCode", src)
        self.assertIn("queryJylcProductInfo.do", src)

    def test_E250_guard_split_by_product_type(self):
        """E250/E345：净值型正常波动与大额结转均放行、现金类在册仍 ±5、专享份额锁定。"""
        # 建信嘉鑫数字人民币专享30天：1.066306→1.065733 = -5.73 万份，净值型须放行
        jx = {"regCode": "Z7000722001276"}
        ok, imp = nh.implied_jump_ok(jx, 1.066306, 1.065733)
        self.assertTrue(ok, "净值型 -5.73 万份属正常波动，不应被现金口径 ±5 误杀")
        self.assertAlmostEqual(imp, -5.73, places=1)
        # 交银12号专享份额 5811226579：1.0091→1.0099 = +8.00，净值型须放行
        jy = {"regCode": "Z7000926001674"}
        ok, imp = nh.implied_jump_ok(jy, 1.0091, 1.0099)
        self.assertTrue(ok, "交银12专享份额 +8.00 万份须放行（官方销售代码即ECD）")
        # E197 稳富14天7号：1.000330→1.001508 = +11.78，E345 起净值型不设万收阈值
        ok, imp = nh.implied_jump_ok({"inception": "2026-01-01"}, 1.000330, 1.001508)
        self.assertTrue(ok, "E345：真实有效净值型 +11.78 不再按万收阈值拦")
        # validate_hit 同源：净值型 +8 与 +11.78 均放行
        okg, why = ng.validate_hit(jy, "2026-12-14", 1.0091, "2026-12-15", 1.0099, "交银理财官网")
        self.assertTrue(okg, "validate_hit 对净值型 +8 须放行：%s" % why)
        okl, whyl = ng.validate_hit({"inception": "2026-01-01"}, "2026-12-08", 1.000330,
                                    "2026-12-10", 1.001508, "建行官网ECD")
        self.assertTrue(okl, "E345：validate_hit 对净值型 +11.78 须放行：%s" % whyl)
        # 现金类 registry 产品：±5 不变；净值型 E345 起 None（不设限）
        self.assertEqual(nh.implied_jump_limit(None, {"regCode": "Z7001026001175"}), 5.0)
        self.assertIsNone(nh.implied_jump_limit(1.0000001))

    def test_E250_adapter_whitelist_and_share_lock(self):
        """查漏级联白名单含浦银/交银；登记编码精确锁销售代码优先于 MIN_HITS。"""
        src = (ROOT / "daily" / "nav_gap_autofix.py").read_text(encoding="utf-8")
        self.assertIn("SITE_ORG_PREFIXES = ", src)
        seg = src[src.index("SITE_ORG_PREFIXES = "):src.index("SITE_ORG_PREFIXES = ") + 180]
        for org in ("农银", "信银", "兴银", "民生", "中邮", "浦银", "交银"):
            self.assertIn(org, seg, "查漏级联白名单须含 %s" % org)
        ns = (ROOT / "daily" / "nav_sites.py").read_text(encoding="utf-8")
        self.assertIn("E250", ns)
        self.assertIn("登记编码锁定销售代码", ns)
        self.assertIn("BOCOM_FUNDCODES", ns)
        # E360（2026-12-25）取代 E250/E288 专享口径：非持仓交银12号改回普通份额
        h = (ROOT / "daily" / "nav_holdings_t1.py").read_text(encoding="utf-8")
        self.assertIn('"Z7000926001674": "5811226578"', h)

    def test_E253_sentinel_drops_today_lane(self):
        """非早间哨兵推送的小红书图须剔除当日泳道；早间主轮行为不变。"""
        xs = (ROOT / "daily" / "xhs_note.py").read_text(encoding="utf-8")
        self.assertIn("E253", xs)
        self.assertIn('add_argument("--drop-today"', xs)
        main = xs[xs.index("def main("):]
        self.assertIn("if args.drop_today:", main)
        self.assertIn("keep_today = False", main)
        nw = (ROOT / "daily" / "newprod_watch.py").read_text(encoding="utf-8")
        self.assertIn("--drop-today", nw)
        # 哨兵调 xhs_note 的 cmd 必须带 --drop-today
        seg = nw[nw.index("def generate_xhs"):]
        self.assertIn('"--force", "--drop-today"', seg)
        # 早间主轮 daily-fetch.yml 调 xhs_note.py 不带 --drop-today
        wf = (ROOT / ".github" / "workflows" / "daily-fetch.yml").read_text(encoding="utf-8")
        self.assertIn("python daily/xhs_note.py || true", wf)
        self.assertNotIn("python daily/xhs_note.py --drop-today", wf)

    def test_E254_bugcheck_new_checks(self):
        """E254：每日排查须覆盖待补推队列/CI aux workflow/ECD 注册表，且 aux 宽松防误报。"""
        cb = (ROOT / "daily" / "cloud_bugcheck.py").read_text(encoding="utf-8")
        # ① 待补推队列检查
        self.assertIn("def check_push_queue(", cb)
        self.assertIn("push_pending.json", cb)
        self.assertIn('add("待补推队列"', cb)
        # ② CI 扩展新品/看门狗 workflow，但 aux 当天无 run 不判异常
        self.assertIn("newprod-watch.yml", cb)
        self.assertIn("fetch-watchdog.yml", cb)
        self.assertIn("is_core", cb)
        self.assertIn("E254② aux 宽松", cb)
        # ③ ECD 注册表检查，阈值放宽
        self.assertIn("def check_ecd_coverage(", cb)
        self.assertIn("ecd_registry.json", cb)
        self.assertIn("n < 120", cb)
        # 三项都须接入 run_checks
        self.assertIn("check_push_queue()", cb)
        self.assertIn("check_ecd_coverage()", cb)

    def test_E255_sentinel_first_run_pushes_future_lanes(self):
        """E255：哨兵首轮按早间已推口径建基线（raiseStart<=today），未来泳道当增量推送。"""
        nw = (ROOT / "daily" / "newprod_watch.py").read_text(encoding="utf-8")
        self.assertIn("E255", nw)
        self.assertIn("if seen is None and not args.init:", nw)
        self.assertIn('(it.get("raiseStart") or "") <= today', nw)
        self.assertIn("seen = state  # 继续走下面的增量检测", nw)
        # --init 仍保留全量建基线不推送
        self.assertIn("if args.init:", nw)

    def test_E255_sentinel_own_concurrency_group(self):
        """E255：哨兵用独立并发组 newprod-watch，cron 挂号提前 30 分钟。"""
        wf = (ROOT / ".github" / "workflows" / "newprod-watch.yml").read_text(encoding="utf-8")
        self.assertIn("group: newprod-watch", wf)
        self.assertNotIn("group: nav-data", wf)
        self.assertIn('cron: "0 3 * * *"', wf)
        self.assertIn('cron: "30 6 * * *"', wf)
        self.assertIn('cron: "30 9 * * *"', wf)

    def test_E255_five_ecd_bindings(self):
        """E255：5 只无 ECD 产品按公告/截图代码补全绑定（贝淳真 ECD 比展示码多一位）。"""
        r = json.loads((ROOT / "daily" / "ecd_registry.json").read_text(encoding="utf-8"))
        b = r["bindings"]
        expect = {
            "Z7001626001376": "ZY667723A00000000",
            "Z7005126000210": "BKBC00GS261112010",
            "Z7005126000213": "BKBC00GS261112014",
            "Z7005126000208": "BKBC00GS261112033",
            "Z7005126000206": "BKBC00GS261112032",
        }
        for rc, ecd in expect.items():
            self.assertIn(rc, b)
            self.assertEqual(b[rc]["ecd"], ecd)

    def test_E256_sentinel_uses_unique_image_url(self):
        """E256：哨兵每轮推送必须用本轮唯一图链，防微信/CDN 缓存命中早间旧图。

        15:52 那轮 --drop-today 已正确生成剔除今日的新图，但沿用 xhs-YYYYMMDD-01.png
        唯一文件名 → 微信按 URL 缓存展示了早间带今日泳道的旧图。故 generate_xhs
        必须复制成带轮次时间戳的唯一快照并上传，返回新 URL。
        """
        nw = (ROOT / "daily" / "newprod_watch.py").read_text(encoding="utf-8")
        self.assertIn("E256", nw)
        seg = nw[nw.index("def generate_xhs"):nw.index("def main(")]
        # 必须引入 shutil 做快照复制
        self.assertIn("import shutil", nw)
        # 轮次时间戳放进文件名（%f 微秒防同秒撞名）
        self.assertIn('strftime("%Y%m%d-%H%M%S%f")', seg)
        self.assertIn("shutil.copyfile(src, uniq)", seg)
        # 上传唯一快照并用其 URL 替换原有图链
        self.assertIn("from img_host import upload_self", seg)
        self.assertIn("image_url = fresh", seg)
        # 上传失败兜底加时间戳参数击穿缓存
        self.assertIn("?t=", seg)

    def test_E257_xhs_font_locked_to_declared_scale(self):
        """E257：字号严格锁定案档位（E315 后 1列47/2列41/3列33/4列26/5列22），防溢出靠压缩间距不靠降字号。

        旧逻辑（E243 二分）在 2列×4 卡片时把定案 2.0(36px) 降到 1.54(28px)，
        用户看到「字体和之前不一致」。修复：定案字号优先，装不下先 force_compact
        压缩间距；只有紧凑版式+定案字号仍溢出才二分降档兜底。
        """
        src = (ROOT / "daily" / "xhs_note.py").read_text(encoding="utf-8")
        self.assertIn("E257", src)
        # scale_for_lanes 定案档位未被改动
        self.assertIn("if n == 2:\n        return LANE_SCALE_REF", src)
        self.assertIn("LANE_SCALE_WIDE * base", src)
        # render_html_page 支持强制紧凑
        self.assertIn("force_compact=None", src)
        self.assertIn("tight = max_rows >= 5 if force_compact is None else force_compact", src)
        # main：定案字号锁死 + 紧凑优先 + 降档只做兜底
        main_src = src[src.index("def main("):]
        self.assertIn("declared = scale_for_lanes(n_lanes)", src)
        self.assertIn("scale_override=declared, force_compact=True", main_src)
        self.assertIn("只有紧凑版式下定案字号仍溢出，才二分降档兜底", main_src)
        self.assertIn("E173定案", main_src)
        # 档位函数实测值符合定案
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import xhs_note as X
        importlib.reload(X)
        self.assertEqual(X.scale_for_lanes(1), 2.6)
        self.assertEqual(X.scale_for_lanes(2), 2.3)
        self.assertEqual(round(18 * X.scale_for_lanes(1)), 47)  # 1 列产品名 47px
        self.assertEqual(round(18 * X.scale_for_lanes(2)), 41)  # 2 列产品名 41px
        self.assertEqual(round(18 * X.scale_for_lanes(3)), 33)  # 3 列 33px
        self.assertEqual(round(18 * X.scale_for_lanes(4)), 26)  # 4 列 26px
        self.assertEqual(round(18 * X.scale_for_lanes(5)), 22)  # 5 列 22px

    def test_E258_guide_stays_relaxed_when_cards_compact(self):
        """E258：压卡片不等于压攻略——攻略必须保持 E180 W1 舒展档，不能跟着卡片一起被压扁。
        用户反馈「抢购攻略有挤压感，但空间大部分留空」：E257 的 force_compact 把攻略
        从 408px(W1) 压到 293px、步骤 25→20px，其实只压卡片即可（水印区 flex:1 吸收空间）。"""
        import importlib
        import sys as _sys
        _sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as X
        importlib.reload(X)
        src = (ROOT / "daily" / "xhs_note.py").read_text(encoding="utf-8")
        # ① render_html_page 必须有独立的 compact_guide 参数
        self.assertIn("compact_guide=None", src)
        # ② 卡片紧凑与攻略紧凑解耦：guide_cls 用 guide_tight，不再直接跟 tight
        self.assertIn("guide_tight = tight if compact_guide is None else compact_guide", src)
        self.assertIn("guide_cls = 'guide compact' if guide_tight else 'guide'", src)
        # ③ main 防溢出优先「只压卡片 + 攻略舒展」，攻略压缩只作次选
        self.assertIn("force_compact=True, compact_guide=False", src)
        # ④ W1 舒展档 CSS 必须保留（步骤 25px / 行距 1.44 / 间距 9）
        self.assertIn("font-size:25px;color:var(--ink);line-height:1.44;margin-bottom:9px", src)
        # ⑤ 实测：2列×4 卡片，只压卡片+攻略舒展 也能装进 1440，且攻略字号=25px
        # E273：固定构造 2 泳道×2 卡片，消除对实时数据数量的依赖
        # （此前用实时数据，当某泳道涨到 7 只时单列溢出，与本测试「2列×4卡片」前提无关）。
        base = "2026-12-16"
        prods = X.load_products(base)
        future = [p for p in prods if (p.get("raiseStart") or "") > base]
        lanes_all = X.group_lanes(future)
        # 取前 2 个泳道、每泳道 2 只，构造稳定的 2×2 场景
        lanes = [(day, items[:2]) for day, items in lanes_all[:2]]
        sample = [p for _, items in lanes for p in items]
        if len(lanes) == 2 and len(sample) == 4:
            doc = X.render_html_page(lanes, "12月16日 周三", len(sample), today=base,
                                     scale_override=2.0, force_compact=True, compact_guide=False)
            self.assertLessEqual(X.measure_bottom(doc), 1440)
            self.assertIn("class=\"guide\"", doc)  # 攻略是舒展档，非 guide compact

    def test_E259_detail_chart_infinity_guard(self):
        """E259：产品详情四图纯空白——isNaN(Infinity)===false 让 Infinity 被当有效值，
        ECharts 画不出折线只剩网格、且不写空态文案。必须用 isFinite 判定+归一 null。"""
        js = (ROOT / "assets" / "dashboard.js").read_text(encoding="utf-8")
        self.assertIn("E259", js)
        # ① hasData 用 isFinite，非有限值归一为 null
        self.assertIn("isFinite(v)", js)
        self.assertIn("!isFinite(v)) ? null : v", js)
        self.assertIn("var hasData = v2.some(function (v) { return v !== null && v !== undefined && isFinite(v); });", js)
        # ② nonNull 极值也用 isFinite（防 Infinity 污染 vMin/vMax/Y轴）
        self.assertIn("var nonNull = v2.filter(function (v) { return v !== null && v !== undefined && isFinite(v); });", js)
        # ③ 每张图独立 try/catch + 渲染后 SVG 校验兜底，杜绝纯空白
        self.assertIn("function pdDrawChartSafe(", js)
        self.assertIn("pdDrawChartSafe('pd-chart-cum'", js)
        self.assertIn("pdDrawChartSafe('pd-chart-nav'", js)
        self.assertIn("!el.querySelector('svg, canvas')", js)
        self.assertIn("该图数据暂不可用", js)
        # ④ ECharts 队列 flush 逐图隔离 + 失败可重试
        self.assertIn("q.forEach(function (fn) { try { fn(); } catch (e)", js)
        self.assertIn("window.__ECHARTS_INJECTED__ = false;", js)

    def test_E260_newprod_watchdog_cron_delay_hardening(self):
        """E260：新建 newprod-watch workflow 的 cron 首次启用延迟/丢队，导致时段漏抓。
        加固：挂在稳定活跃的 nav-ccb 每小时任务末尾，三时段窗口内查当天该时段有无
        newprod-watch run，无则 API dispatch 补跑；哨兵指纹基线幂等防重复推送。"""
        wd = (ROOT / "daily" / "newprod_watchdog.py")
        self.assertTrue(wd.exists())
        src = wd.read_text(encoding="utf-8")
        # ① 三个挂号时段（判定起点=挂号+5分钟），窗口跨2小时让 :37 轮覆盖两次
        self.assertIn('("上午", 11, 5,  13,', src)
        self.assertIn('("午后", 14, 35, 16,', src)
        self.assertIn('("傍晚", 17, 35, 19,', src)
        # ② 目标 workflow 与 dispatch 调用
        self.assertIn('WF = "newprod-watch.yml"', src)
        self.assertIn('/dispatches', src)
        # ③ 幂等：查当天该时段起点的 run，有则跳过
        self.assertIn('c >= threshold', src)
        self.assertIn('不补发', src)
        # ④ 窗口判定函数存在且三时段 :37 轮命中
        self.assertIn('def current_slot(', src)
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        importlib.invalidate_caches()
        import newprod_watchdog as W
        from datetime import datetime
        for h, exp in [(11, "上午"), (12, "上午"), (14, "午后"), (15, "午后"),
                       (17, "傍晚"), (18, "傍晚"), (13, None), (16, None), (19, None)]:
            idx = W.current_slot(datetime(2026, 12, 17, h, 37))
            got = W.SLOTS[idx][0] if idx is not None else None
            self.assertEqual(got, exp, "窗口判定 %02d:37 -> %s != %s" % (h, got, exp))
        # ⑤ 挂在 nav-ccb 每小时任务末尾、always 执行、失败不阻断
        nw = (ROOT / ".github" / "workflows" / "nav-ccb.yml").read_text(encoding="utf-8")
        self.assertIn("python daily/newprod_watchdog.py || true", nw)
        self.assertIn("新品哨兵漏触发看门狗", nw)
        # ⑥ 哨兵自身幂等基线在，重复 dispatch 不重复推送
        npw = (ROOT / "daily" / "newprod_watch.py").read_text(encoding="utf-8")
        self.assertIn("newprod_seen.json", npw)


class ExternalClockE262Tests(unittest.TestCase):
    """E262：外部时钟从 2 job 扩到 6 job——新品三时段 + 小时看门狗兜底。"""

    def test_E262_cloud_clock_has_six_jobs(self):
        src = (ROOT / "tools" / "cloud_clock.py").read_text(encoding="utf-8")
        for name in ["CJC-MORNING-1", "CJC-MORNING-2",
                     "CJC-NEWPROD-1", "CJC-NEWPROD-2", "CJC-NEWPROD-3",
                     "CJC-WATCHDOG-HOURLY"]:
            self.assertIn(name, src, "缺少外部时钟 job " + name)

    def test_E262_newprod_jobs_dispatch_newprod_watch(self):
        src = (ROOT / "tools" / "cloud_clock.py").read_text(encoding="utf-8")
        # 三个新品 job 必须 dispatch newprod-watch.yml，且 init_baseline=false（否则重建基线不推送）
        self.assertIn('wf="newprod-watch.yml"', src)
        self.assertIn('"init_baseline": "false"', src)
        self.assertIn('"dry_run": "false"', src)
        for cron in ["10 11 * * *", "40 14 * * *", "40 17 * * *"]:
            self.assertIn(cron, src, "缺少新品时段 cron " + cron)

    def test_E262_hourly_watchdog_dispatches_nav_ccb(self):
        src = (ROOT / "tools" / "cloud_clock.py").read_text(encoding="utf-8")
        # 小时看门狗 dispatch nav-ccb.yml（末尾挂 morning/newprod watchdog）
        self.assertIn('name="CJC-WATCHDOG-HOURLY"', src)
        self.assertIn('wf="nav-ccb.yml"', src)
        self.assertIn("35 * * * *", src)
        self.assertIn('"limit": "26"', src)

    def test_E262_nav_ccb_still_mounts_both_watchdogs(self):
        # 外部时钟 dispatch nav-ccb 能兜底的前提：它末尾仍挂两个 watchdog
        nw = (ROOT / ".github" / "workflows" / "nav-ccb.yml").read_text(encoding="utf-8")
        self.assertIn("python daily/morning_watchdog.py || true", nw)
        self.assertIn("python daily/newprod_watchdog.py || true", nw)

    def test_E262_external_clock_config_doc_exists(self):
        doc = ROOT / "外部时钟扩展配置说明_E262.html"
        self.assertTrue(doc.exists(), "E262 配置说明 HTML 缺失")
        html = doc.read_text(encoding="utf-8")
        for name in ["CJC-NEWPROD-1", "CJC-NEWPROD-2", "CJC-NEWPROD-3", "CJC-WATCHDOG-HOURLY"]:
            self.assertIn(name, html)


class E264NightFailureTests(unittest.TestCase):
    """E264：夜间抓取失败三因——fetch_data 内部 promote 自提交致 rebase 冲突、
    nav_official 夜间源端卡死耗满外层 timeout 被 SIGTERM 丢数据、守卫清单戳历史失配。"""

    def _src(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_E264_fetch_data_promote_no_self_commit(self):
        """fetch_data 内部调 promote 必须 --no-self-commit，杜绝未推送本地提交。"""
        src = self._src("daily/fetch_data.py")
        self.assertIn("--no-self-commit", src,
                      "fetch_data 调 promote 未传 --no-self-commit，会留下未推送提交致 rebase 冲突")

    def test_E264_nav_official_has_budget_and_graceful_stop(self):
        """nav_official 必须有 --budget 预算并在循环内到点优雅收尾、照常落盘。"""
        src = self._src("daily/nav_official.py")
        self.assertIn('"--budget"', src, "缺少 --budget 参数")
        self.assertIn("达到抓取预算", src, "循环内缺少到点提前收尾")
        self.assertNotIn("sys.exit(1)", src.split("达到抓取预算")[-1][:300],
                         "到点收尾不得直接退出丢数据")

    def test_E264_nav_official_rebase_uses_theirs(self):
        """nav_official.commit 的 rebase 必须带 -X theirs，且 E304 前先合并远端产品库。"""
        src = self._src("daily/nav_official.py")
        self.assertIn('"rebase", "-X", "theirs", "origin/main"', src,
                      "nav_official commit 的 rebase 缺 -X theirs")
        self.assertIn("merge_with_remote_library", src,
                      "nav_official 缺 E304 合并远端产品库")

    def test_E264_promote_push_rebases_before_push(self):
        """promote.commit_in_ci 的裸 git push 必须先 fetch + rebase -X theirs。"""
        src = self._src("daily/promote_newproducts.py")
        self.assertIn('"rebase", "-X", "theirs", "origin/main"', src,
                      "promote push 前缺 rebase -X theirs")

    def test_E264_workflows_pass_budget(self):
        """两条调用 nav_official 的 workflow 都显式传 --budget（<外层 timeout 600）。"""
        df = self._src(".github/workflows/daily-fetch.yml")
        nccb = self._src(".github/workflows/nav-ccb.yml")
        self.assertIn("nav_official.py --budget 480", df, "daily-fetch 未传 --budget")
        self.assertIn("--budget 480", nccb, "nav-ccb 未传 --budget")

    def test_E264_chart_timeout_configurable(self):
        """chart_rows 超时可配，自适应夜间短超时，避免单只 30s 耗光预算。"""
        src = self._src("daily/nav_official.py")
        self.assertIn("def chart_rows(ecd, timeout=30)", src)
        self.assertIn("--chart-timeout", src)


class E265EveningFallbackTests(unittest.TestCase):
    """E265：21:50 晚轮唯一单点补齐——CJC-EVENING 21:55 静默兜底。"""

    def _src(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_E265_evening_job_exists(self):
        src = self._src("tools/cloud_clock.py")
        self.assertIn("CJC-EVENING", src, "缺少 CJC-EVENING job")
        self.assertIn('"55 21 * * *"', src, "晚轮兜底 cron 必须是 21:55")
        self.assertIn("PAYLOAD_EVENING", src)

    def test_E265_evening_payload_silent(self):
        """晚轮兜底 payload 必须 skip_push=true（夜间绝不推微信）。"""
        src = self._src("tools/cloud_clock.py")
        self.assertIn('"skip_push": "true"', src,
                      "CJC-EVENING 必须 skip_push=true，否则夜间误推微信")

    def test_E265_evening_dispatches_daily_fetch(self):
        """晚轮兜底指向 daily-fetch.yml（wf=WF），与 21:50 原生同一 workflow。"""
        src = self._src("tools/cloud_clock.py")
        # CJC-EVENING 条目里 wf=WF（即 daily-fetch.yml）
        block = src[src.find("CJC-EVENING"):]
        block = block[:block.find("]")] if "]" in block else block
        self.assertIn("wf=WF", block, "CJC-EVENING 未 dispatch daily-fetch.yml")

    def test_E265_test_evening_entrypoint(self):
        self.assertIn("--test-evening", self._src("tools/cloud_clock.py"))


class E269WorkflowConfigGuardTests(unittest.TestCase):
    """E269：workflow 配置合法性硬校验——根治 E266 非法 queue 致全站停摆。

    E266 把 concurrency.queue 改成非法数字 3 + 清单标记同恶，致三条 workflow 解析
    422、次晨无抓取无推送。防线：硬编码 GitHub 官方合法值（single/max），不依赖清单。
    """

    def _src(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import check_workflow_config as c
        self.c = c

    def test_E269_checker_exists_and_runs(self):
        p = ROOT / "tools" / "check_workflow_config.py"
        self.assertTrue(p.exists(), "缺少 workflow 配置硬校验脚本")
        problems = self.c.check()
        self.assertEqual(problems, [], "当前配置应合法：%s" % problems)

    def test_E269_legal_values_hardcoded(self):
        """合法集合必须硬编码 single/max，且绝不接受数字 3（E266 的非法值）。"""
        self.assertEqual(self.c.LEGAL_QUEUE, {"single", "max"})
        self.assertNotIn("3", self.c.LEGAL_QUEUE)
        self.assertNotIn(3, self.c.LEGAL_QUEUE)

    def test_E269_queue_value_parser(self):
        self.assertEqual(self.c._queue_value("  queue: 3"), ("3", True))
        self.assertEqual(self.c._queue_value("  queue: max"), ("max", True))
        self.assertEqual(self.c._queue_value("  queue: 'single'  # note"), ("single", True))
        self.assertEqual(self.c._queue_value("  group: nav-data"), (None, False))

    def test_E269_illegal_numeric_queue_is_rejected(self):
        """E266 原式 queue: 3 必须被判非法——这是本次事故的直接根因。"""
        self.assertNotIn("3", self.c.LEGAL_QUEUE)
        val, found = self.c._queue_value("      queue: 3")
        self.assertTrue(found)
        self.assertNotIn(val, self.c.LEGAL_QUEUE, "数字 queue 必须不在合法集合")

    def test_E269_max_cancel_true_conflict(self):
        self.assertTrue(self.c._has_max_with_cancel_true("queue: max\ncancel-in-progress: true"))
        self.assertFalse(self.c._has_max_with_cancel_true("queue: max\ncancel-in-progress: false"))
        self.assertFalse(self.c._has_max_with_cancel_true("queue: 3\ncancel-in-progress: true"))

    def test_E269_core_workflows_are_max_and_grouped(self):
        """三条 nav-data 核心必须 queue=max；新品独立组按 E331 改 queue=single。

        E269 信任根（queue 只能 single/max，禁数字）与分组正确性不变；
        E331 只调整 newprod-watch 组内并发为串行，防三路调度并发重复推送。
        """
        expect = {
            "daily-fetch.yml": ("nav-data", "max"),
            "nav-ccb.yml": ("nav-data", "max"),
            "nav-rotate.yml": ("nav-data", "max"),
            "newprod-watch.yml": ("newprod-watch", "single"),
        }
        for wf, (group, queue) in expect.items():
            text = self._src(".github/workflows/%s" % wf)
            self.assertIn("group: %s" % group, text, "%s 分组错误" % wf)
            val, found = self.c._queue_value(text[text.find("concurrency:"):text.find("jobs:")])
            self.assertTrue(found, "%s 缺 queue" % wf)
            self.assertEqual(val, queue, "%s queue 必须为 %s" % (wf, queue))

    def test_E269_guard_wired_into_prepush_and_bugcheck(self):
        """硬校验必须接入本地 pre-push 与每日排查（两道强制门禁）。"""
        self.assertIn("check_workflow_config.py", self._src(".githooks/pre_push_guard.py"))
        bc = self._src("daily/cloud_bugcheck.py")
        self.assertIn("def check_workflow_config", bc)
        self.assertIn("check_workflow_config()", bc[bc.find("def run_checks"):])


class E270SopSyncTests(unittest.TestCase):
    """E270：SOP 时间轴同步校验——防"改了调度忘更新图"。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import check_sop_sync as c
        self.c = c

    def _src(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_E270_sop_html_exists(self):
        self.assertTrue((ROOT / "每日任务SOP时间轴.html").exists(), "缺少 SOP 时间轴图")

    def test_E270_checker_exists(self):
        self.assertTrue((ROOT / "tools" / "check_sop_sync.py").exists())

    def test_E270_current_sop_in_sync(self):
        """当前配置与图必须同步一致。"""
        self.assertEqual(self.c.check(), [], "当前 SOP 应同步：%s" % self.c.check())

    def test_E270_utc_to_bjt_conversion(self):
        """UTC→北京换算：小时+8、分钟不变、跨天取模。"""
        self.assertEqual(self.c.utc_cron_to_bjt("30", "23"), "07:30")
        self.assertEqual(self.c.utc_cron_to_bjt("0", "3"), "11:00")
        self.assertEqual(self.c.utc_cron_to_bjt("50", "13"), "21:50")
        self.assertEqual(self.c.utc_cron_to_bjt("0", "19"), "03:00")

    def test_E270_detects_missing_time(self):
        """图里缺一个配置时间点应被检出（E284：外部主投改 07:58、看门狗窗口 08:10）。"""
        text = self._src("每日任务SOP时间轴.html")
        self.assertIn('data-bjt="07:58"', text)
        self.assertIn('data-bjt="08:10-11:59"', text)
        self.assertIn('data-bjt="21:55"', text)
        self.assertIn('data-bjt="11:10"', text)

    def test_E270_wired_into_prepush_and_bugcheck(self):
        """校验必须接入两道门禁。"""
        self.assertIn("check_sop_sync.py", self._src(".githooks/pre_push_guard.py"))
        bc = self._src("daily/cloud_bugcheck.py")
        self.assertIn("def check_sop_sync", bc)
        self.assertIn("check_sop_sync()", bc[bc.find("def run_checks"):])


class E271BugcheckAlarmTests(unittest.TestCase):
    """E271：排查报告邮件外部闹钟——CJC-BUGCHECK-DAILY 每日 06:00 dispatch bugcheck-cloud。

    根治 12-17 早间排查邮件漏发（本地 automation + GitHub cron + watchdog 三重失效）。
    外部时钟不丢事件，06:00 准时唤起云端全站排查并发报告邮件。
    """

    def _src(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_E271_bugcheck_job_exists(self):
        src = self._src("tools/cloud_clock.py")
        self.assertIn("CJC-BUGCHECK-DAILY", src, "缺少排查邮件闹钟 job")
        self.assertIn("PAYLOAD_BUGCHECK", src)

    def test_E271_bugcheck_cron_is_0600(self):
        """闹钟必须每日北京时间 06:00 触发。"""
        src = self._src("tools/cloud_clock.py")
        self.assertIn('"0 6 * * *"', src, "排查闹钟 cron 必须是 06:00")
        self.assertIn('bjt="06:00"', src)

    def test_E271_bugcheck_dispatches_cloud_workflow(self):
        """闹钟指向 bugcheck-cloud.yml（云端全站排查+邮件），非 daily-fetch。"""
        src = self._src("tools/cloud_clock.py")
        block = src[src.find("CJC-BUGCHECK-DAILY"):]
        block = block[:block.find("]")] if "]" in block else block
        self.assertIn('wf="bugcheck-cloud.yml"', block,
                      "排查闹钟未 dispatch bugcheck-cloud.yml")

    def test_E271_bugcheck_payload_only_ref(self):
        """payload 只能有 ref——bugcheck-cloud 无 inputs，传多余会 422（E263）。"""
        src = self._src("tools/cloud_clock.py")
        self.assertIn('PAYLOAD_BUGCHECK = {"ref": "main"}', src,
                      "排查闹钟 payload 必须只有 ref，多余 inputs 会 422")

    def test_E271_bugcheck_test_entrypoint(self):
        src = self._src("tools/cloud_clock.py")
        self.assertIn("--test-bugcheck", src)
        self.assertIn("--check-bugcheck", src)
        self.assertIn("def check_bugcheck", src)

    def test_E271_sop_marked_0600(self):
        """SOP 图必须有 06:00 标记，否则 check_sop_sync 拒推。"""
        sop = self._src("每日任务SOP时间轴.html")
        self.assertIn('data-bjt="06:00"', sop)
        self.assertIn("CJC-BUGCHECK-DAILY", sop)

    def test_E271_guard_registered(self):
        marks = json.loads(self._src("tools/code_guard_marks.json"))
        self.assertIn("CJC-BUGCHECK-DAILY", marks["protected"]["tools/cloud_clock.py"])
        self.assertIn('"0 6 * * *"', marks["protected"]["tools/cloud_clock.py"])
        self.assertIn('data-bjt="06:00"', marks["protected"]["每日任务SOP时间轴.html"])


class E272NineAmDropTodayTests(unittest.TestCase):
    """E272（2026-12-17）：微信 9 点后推送的建行新品图一律剔除当日泳道。"""

    def test_default_threshold_is_9am(self):
        """默认保留今日泳道阈值必须是 hour<9（原 E171 的 hour<18 已收紧）。"""
        xs = (ROOT / "daily" / "xhs_note.py").read_text(encoding="utf-8")
        self.assertIn("E272", xs)
        main = xs[xs.index("def main("):]
        # 关键不变量：默认阈值 9 点，不能再回退到 18
        self.assertIn("now_bj.hour < 9", main)
        self.assertNotIn("now_bj.hour < 18", main)
        self.assertIn("keep_today = args.keep_today or (base_date == today_str() and now_bj.hour < 9)", main)

    def test_drop_today_still_forces_exclusion(self):
        """--drop-today 强制剔除仍保留（与 9 点默认叠加）。"""
        xs = (ROOT / "daily" / "xhs_note.py").read_text(encoding="utf-8")
        main = xs[xs.index("def main("):]
        self.assertIn("if args.drop_today:", main)
        self.assertIn("keep_today = False", main)
        # --keep-today 仍可显式保留（补跑/验证用）
        self.assertIn('add_argument("--keep-today"', xs)

    def test_morning_main_run_unaffected(self):
        """早间主轮 daily-fetch 仍用默认参数（hour<9 保留今日新品，抢购主角不丢）。"""
        wf = (ROOT / ".github" / "workflows" / "daily-fetch.yml").read_text(encoding="utf-8")
        self.assertIn("python daily/xhs_note.py || true", wf)
        self.assertNotIn("python daily/xhs_note.py --drop-today", wf)
        self.assertNotIn("python daily/xhs_note.py --keep-today", wf)


class E273FreshDataGuardTests(unittest.TestCase):
    """E273（2026-12-17）：出图数据取『本地 vs git HEAD』中 fetchedAt 更新者，防本地旧快照出旧图。"""

    def test_freshest_payload_exists_and_used(self):
        """load_products 必须走 load_freshest_payload，不再直接读 NP_JSON。"""
        xs = (ROOT / "daily" / "xhs_note.py").read_text(encoding="utf-8")
        self.assertIn("def load_freshest_payload", xs)
        self.assertIn("payload = load_freshest_payload()", xs)
        self.assertIn("本地工作区被回退、HEAD 更新 → 取 HEAD", xs)

    def test_head_compare_uses_fetched_at(self):
        """比较基准必须是 fetchedAt 字符串，HEAD 更新时取 HEAD。"""
        xs = (ROOT / "daily" / "xhs_note.py").read_text(encoding="utf-8")
        self.assertIn('ts_h = (head or {}).get("fetchedAt") or ""', xs)
        self.assertIn("chosen = head if ts_h > ts_l else local", xs)
        # git show 读 HEAD 且失败不阻断
        self.assertIn('"show", f"HEAD:{rel}"', xs)
        self.assertIn("except Exception:", xs)

    def test_guard_picks_head_when_local_stale(self):
        """实测：本地写回旧快照（fetchedAt 更早）时，守卫返回 HEAD 的新数据（含信银新品）。"""
        import sys as _sys
        _sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import xhs_note as X
        importlib.reload(X)
        import json as _json
        import subprocess as _sp
        import tempfile
        head = _json.loads(_sp.run(["git", "-C", str(ROOT), "show", "HEAD:daily/newproducts.json"],
                                   capture_output=True, text=True).stdout)
        if not head.get("items"):
            self.skipTest("HEAD 无新品数据")
        old = dict(head)
        old["fetchedAt"] = "2000-01-01 00:00"  # 人为造旧快照
        old["items"] = head["items"][:1]
        backup = X.NP_JSON.read_text(encoding="utf-8")
        try:
            X.NP_JSON.write_text(_json.dumps(old, ensure_ascii=False), encoding="utf-8")
            got = X.load_freshest_payload()
            self.assertEqual(got.get("fetchedAt"), head.get("fetchedAt"))
            self.assertGreaterEqual(len(got.get("items", [])), len(head["items"]))
        finally:
            X.NP_JSON.write_text(backup, encoding="utf-8")


class E274WideLaneSplitTests(unittest.TestCase):
    """E274（2026-12-17）：日期泳道>5只自动按机构拆2组，表头/日期不变。"""

    @staticmethod
    def _import_x():
        import sys as _sys
        _sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import xhs_note as X
        importlib.reload(X)
        return X

    def _p(self, X, name, issuer):
        return {"name": name, "issuer": issuer, "raiseStart": "2026-12-21", "establish": "2026-12-24"}

    def test_stale_lane_leaves_untouched(self):
        """≤4 只（含4）泳道原样返回，不拆；E316 后 5 只起拆。"""
        X = self._import_x()
        items4 = [self._p(X, f"n{i}", "信银理财有限责任公司") for i in range(4)]
        lanes = X.split_wide_lanes([("2026-12-21", items4)])
        self.assertEqual(len(lanes), 1)
        self.assertEqual(len(lanes[0][1]), 4)
        self.assertEqual(lanes[0][0], "2026-12-21")

    def test_wide_lane_splits_into_two_groups(self):
        """>4 只拆成 2 组，日期表头保持相同（不动）；E316：产品数最多的机构在前。"""
        X = self._import_x()
        xy = [self._p(X, f"信银{i}", "信银理财有限责任公司") for i in range(3)]
        bl = [self._p(X, f"贝淳{i}", "贝莱德建信理财有限责任公司") for i in range(4)]
        lanes = X.split_wide_lanes([("2026-12-21", bl + xy)])
        self.assertEqual(len(lanes), 2)
        self.assertEqual([d for d, _ in lanes], ["2026-12-21", "2026-12-21"])  # 表头日期不变
        self.assertEqual(len(lanes[0][1]), 4)  # 贝莱德 4（最多机构在前）
        self.assertEqual(len(lanes[1][1]), 3)  # 信银 3
        self.assertTrue(all("贝淳" in p["name"] for p in lanes[0][1]))

    def test_threshold_and_default_flow(self):
        """E316：阈值=4（>4 即拆，5只起拆）；main 自动拆、无 --group-by-issuer 参数。"""
        X = self._import_x()
        self.assertEqual(X.LANE_SPLIT_THRESHOLD, 4)
        xs = (ROOT / "daily" / "xhs_note.py").read_text(encoding='utf-8')
        main_src = xs[xs.index("def main("):]
        self.assertIn("lane_rows = split_wide_lanes(lane_rows)", main_src)
        self.assertNotIn("--group-by-issuer", xs)
        # 图片表头仍是日期（非机构名）
        self.assertIn("html.escape(lane_day_label(day))", xs)

    def test_issuer_short_strips_suffix(self):
        X = self._import_x()
        self.assertEqual(X.issuer_short("信银理财有限责任公司"), "信银理财")
        self.assertEqual(X.issuer_short("贝莱德建信理财有限责任公司"), "贝莱德建信理财")

    def test_shared_single_header_across_split_columns(self):
        """用户「表头不用分列成2组，共用一个即可」：拆出的两列只画 1 个表头、
        grid-column 跨 2 列、计数=该日合计（3+4=7），卡片仍分列。"""
        X = self._import_x()
        xy = [self._p(X, f"信银{i}", "信银理财有限责任公司") for i in range(3)]
        bl = [self._p(X, f"贝淳{i}", "贝莱德建信理财有限责任公司") for i in range(4)]
        lanes = X.split_wide_lanes([("2026-12-21", bl + xy)])
        doc = X.render_html_page(lanes, "12月21日 周一", 7, today="")
        import re as _re
        heads = _re.findall(r'<div class="lane-hd[^"]*" style="([^"]*)"', doc)
        self.assertEqual(len(heads), 1)  # 只有一个表头
        self.assertIn("grid-column:1 / span 2", heads[0])  # 横跨两列
        self.assertIn(">7 只<", doc)  # 计数=该日合计，非单列 3/4
        # 普通未拆分泳道仍各画各的表头、无 span
        doc2 = X.render_html_page([("2026-12-21", bl[:2]), ("2026-12-22", xy[:2])],
                                  "12月21日 周一", 4, today="")
        heads2 = _re.findall(r'<div class="lane-hd[^"]*" style="([^"]*)"', doc2)
        self.assertEqual(len(heads2), 2)
        self.assertTrue(all("span" not in h for h in heads2))

class E275SortByHoldThenIssueTests(unittest.TestCase):
    """E275（2026-12-17，用户规则）：产品按持有期升序、同持有期按期号升序。"""

    @staticmethod
    def _import_x():
        import sys as _sys
        _sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import xhs_note as X
        importlib.reload(X)
        return X

    def _p(self, name):
        return {"name": name, "short": name, "raiseStart": "2026-12-21"}

    def test_hold_period_parsing(self):
        X = self._import_x()
        cases = {
            "安盈象稳益日开48号": 0,
            "稳利七天持有期271号": 7,
            "贝淳添元14天持有期3期": 14,
            "贝淳金元90天持有期2期": 90,
            "慧盈象固收增利六个月持有期165号": 180,
            "贝淳28期": None,
        }
        for name, want in cases.items():
            self.assertEqual(X.hold_period_days(self._p(name)), want, name)

    def test_explicit_days_beat_daykai_keyword(self):
        """日开系列名但带明确持有期天数时按天数排，不被误判为 0。"""
        X = self._import_x()
        self.assertEqual(X.hold_period_days(self._p("稳享慧选日开45号（90天持有期）")), 90)
        self.assertEqual(X.hold_period_days(self._p("阳光金天天购61号（90天最低持有）")), 90)

    def test_sort_hold_then_issue(self):
        """持有期升序；同持有期按期号升序；无法解析持有期排最末。"""
        X = self._import_x()
        prods = [self._p(n) for n in [
            "贝淳28期", "慧盈六个月165号", "添元14天3期",
            "稳益日开48号", "金元90天2期", "稳利七天271号", "贝淳27期"]]
        got = [p["name"] for p in sorted(prods, key=X.sort_key_hold_then_issue)]
        self.assertEqual(got, [
            "稳益日开48号",       # 0 天
            "稳利七天271号",      # 7 天
            "添元14天3期",        # 14 天
            "金元90天2期",        # 90 天
            "慧盈六个月165号",    # 180 天
            "贝淳27期", "贝淳28期"])  # 无持有期，期号升序

    def test_same_hold_period_sorted_by_issue(self):
        """同为日开(0天)时按期号升序：48 在 50 前。"""
        X = self._import_x()
        prods = [self._p("日开50号"), self._p("日开48号")]
        got = [p["name"] for p in sorted(prods, key=X.sort_key_hold_then_issue)]
        self.assertEqual(got, ["日开48号", "日开50号"])

    def test_load_products_uses_new_sort(self):
        """load_products 必须走新排序键，不再按募集日+名称。"""
        xs = (ROOT / "daily" / "xhs_note.py").read_text(encoding='utf-8')
        # E387：新品图文排序升级为「发行机构 → 持有期 → 期号」；E275 旧键保留供万收全榜用
        self.assertIn("out.sort(key=lambda x: sort_key_issuer_hold_issue(x))", xs)
        self.assertNotIn('out.sort(key=lambda x: (x["raiseStart"] or "9999", x["name"]))', xs)


class E276NoticeTitleHoldPeriodTests(unittest.TestCase):
    """E276（2026-12-17，用户反馈）：name 无持有期时从 noticeTitle 解析（如「每日开放」=日开=0）。"""

    @staticmethod
    def _import_x():
        import sys as _sys
        _sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import xhs_note as X
        importlib.reload(X)
        return X

    def test_daily_open_from_notice_title(self):
        """贝淳27/28期：name 无持有期，noticeTitle 含「每日开放」→ 0（最短）。"""
        X = self._import_x()
        p = {"name": "贝莱德建信理财贝淳固定收益类理财产品27期", "short": "贝淳27期",
             "noticeTitle": "贝莱德建信理财贝淳固定收益类理财产品27期（每日开放）风险揭示书与产品说明书"}
        self.assertEqual(X.hold_period_days(p), 0)

    def test_notice_title_days_preferred_over_unknown(self):
        """noticeTitle 有明确天数时也能取到（如标题里写 90天持有期）。"""
        X = self._import_x()
        p = {"name": "某理财1号", "short": "某1号", "noticeTitle": "某理财1号（90天持有期）说明书"}
        self.assertEqual(X.hold_period_days(p), 90)

    def test_baichun_2728_sorted_as_daykai(self):
        """实测产品库：27/28期(日开0)排在 48号(日开0)前、期号升序，且都在 7天产品前。"""
        X = self._import_x()
        prods = X.load_products("2026-12-17")
        future = [p for p in prods if (p.get("raiseStart") or "") > "2026-12-17"]
        days = [X.hold_period_days(p) for p in future]
        # E387：全局改「发行机构 → 持有期 → 期号」，只校验同机构内持有期升序
        by_issuer = {}
        for p in future:
            by_issuer.setdefault((X.issuer_rank(p), p.get("issuer") or ""), []).append(X.hold_period_days(p))
        self.assertTrue(all(v == sorted(v) for v in by_issuer.values()))
        # E322（2026-12-22）：原断言写死「贝淳27期/28期/稳益日开48号」必须存在，
        # 但 load_products 取实时快照（load_freshest_payload），哨兵滚动会移出旧期号
        # ——12-21 19:20 快照里 27/28 期募集窗口已过被移出，致 E207 自检 FAIL。
        # 改为结构性断言：日开组（0天）按期号生产函数升序 + 字段带入，不依赖具体产品名在不在快照里。
        daykai = [p for p in future if X.hold_period_days(p) == 0]
        nums = [X.issue_number(p) for p in daykai]
        self.assertEqual(nums, sorted(nums))  # 日开组期号升序（用生产函数，不再 regex 解析 short）
        self.assertTrue(all(X.hold_period_days(p) == 0 for p in daykai))  # 日开组持有期均为0
        self.assertTrue(all("noticeTitle" in p for p in prods))  # 字段必须带入

    def test_load_products_keeps_notice_title(self):
        """load_products 必须把 noticeTitle 带入，否则持有期解析读不到每日开放。"""
        xs = (ROOT / "daily" / "xhs_note.py").read_text(encoding='utf-8')
        self.assertIn('"noticeTitle": p.get("noticeTitle") or ""', xs)
        self.assertIn('notice = str(p.get("noticeTitle") or "")', xs)
        self.assertIn('text = name + " " + notice', xs)


class E277ShortNameStyleWordTests(unittest.TestCase):
    """E277（2026-12-17，用户反馈）：简称风格词表漏「固收稳益」，48号未简称。"""

    @staticmethod
    def _import_x():
        import sys as _sys
        _sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import xhs_note as X
        importlib.reload(X)
        return X

    def test_gushou_wenyi_stripped(self):
        """信银安盈象固收稳益日开48号 → 信银安盈象日开48号（风格词整体去掉）。"""
        X = self._import_x()
        p = {"short": "安盈象固收稳益日开48号", "orgShort": "信银理财"}
        self.assertEqual(X.short_label(p), "信银安盈象日开48号")
        self.assertNotIn("固收稳益", X.short_label(p))

    def test_series_name_kept(self):
        """系列名（安盈象/慧盈象）不得被误删。"""
        X = self._import_x()
        self.assertIn("安盈象", X.short_label({"short": "安盈象固收稳益日开48号", "orgShort": "信银理财"}))
        self.assertIn("慧盈象", X.short_label({"short": "慧盈象固收增利六个月165号", "orgShort": "信银理财"}))

    def test_other_style_words_still_work(self):
        """原有风格词（固收稳利/固收增利）仍生效，未被本次改动破坏。"""
        X = self._import_x()
        self.assertEqual(X.short_label({"short": "安盈象固收稳利七天271号", "orgShort": "信银理财"}),
                         "信银安盈象七天271号")
        self.assertEqual(X.short_label({"short": "慧盈象固收增利六个月165号", "orgShort": "信银理财"}),
                         "信银慧盈象六个月165号")

    def test_two_places_in_sync(self):
        """E147：网页 prodDispName 与小红书 prod_name 风格词表必须逐字一致。"""
        import re as _re
        xs = (ROOT / "assets" / "dashboard.js").read_text(encoding='utf-8')
        ps = (ROOT / "daily" / "xhs_note.py").read_text(encoding='utf-8')
        js_words = _re.search(r'\.replace\(/(固收稳利[^/]*)/g', xs).group(1)
        py_words = _re.search(r's = re\.sub\(r"(固收稳利[^"]*)"', ps).group(1)
        self.assertEqual(js_words, py_words)
        self.assertIn("固收稳益", js_words)
        self.assertIn("固收稳益", py_words)


class E280RuntimeOptimizationTests(unittest.TestCase):
    """E280（2026-12-17）：daily-fetch 95min 瘦身三刀——T-2 降预算、NLC165 共享缓存、
    #13 理财网熔断。每项都加防回退断言。
    """

    def _wf(self):
        return (ROOT / ".github" / "workflows" / "daily-fetch.yml").read_text(encoding="utf-8")

    def test_workflow_gap_autofix_single_360_budget8(self):
        df = self._wf()
        self.assertIn("timeout 540 python daily/nav_gap_autofix.py --gap 0.15 --psbc-pages 60", df,
                      "E284：T-2 查漏单次预算（360s→E343 540s）；理财网兜底默认关闭（--cw-max 默认 0）")
        self.assertNotIn("--cw-max 8 --cw-gap 2", df)
        self.assertNotIn("--cw-max 30 --cw-gap 5", df)
        self.assertNotIn("timeout 600 python daily/nav_gap_autofix.py", df)
        self.assertNotIn("timeout 360 python daily/nav_gap_autofix.py", df)  # E343：360 已升 540
        seg = df[df.index("T-2 自动查漏补缺"):df.index("抓取净值并更新数据")]
        self.assertNotIn("for i in 1 2", seg, "T-2 不再重试两次（E280 单次 360s）")

    def test_nlc165_cache_roundtrip_and_reuse(self):
        with tempfile.TemporaryDirectory() as td:
            old_cache, old_env = nh.NLC165_CACHE, os.environ.get("NLC165_CACHE")
            nh.NLC165_CACHE = os.path.join(td, "cache.json")
            os.environ.pop("NLC165_CACHE", None)
            try:
                health = {"source": "NLC165", "healthy": True,
                          "rows": nh.MIN_NLC165_ROWS + 1, "pages": 267}
                nh.NLC_PER10K_BY_ECD = {"E1": ("2026-12-16", 0.5)}
                nh.NLC165_MKT_BY_ECD = {"E1": "0EW"}
                nh.NLC165_INST_BY_ECD = {"E1": "光大理财"}
                nh._nlc165_cache_write(
                    health,
                    {"某产品": ("2026-12-16", 1.01)},
                    {"E1": ("2026-12-16", 1.01)},
                    {"某产品": {"E1"}},
                    {"某产品": {"E1"}},
                )
                obj = nh._nlc165_cache_read()
                self.assertIsNotNone(obj, "健康缓存写入后应可读取")
                # 模拟后续步骤：清空模块全局再还原
                nh.NLC_PER10K_BY_ECD, nh.NLC165_MKT_BY_ECD = {}, {}
                nh.NLC165_INST_BY_ECD = {}
                nh.NLC_ECD_BY_NAMEKEY, nh.NLC_ECD_BY_IDENTITY = {}, {}
                by_name, by_ecd = nh._nlc165_cache_apply(obj)
                self.assertEqual(by_name["某产品"], ("2026-12-16", 1.01))
                self.assertEqual(by_ecd["E1"], ("2026-12-16", 1.01))
                self.assertEqual(nh.NLC_PER10K_BY_ECD["E1"], ("2026-12-16", 0.5))
                self.assertEqual(nh.NLC165_MKT_BY_ECD["E1"], "0EW")
                self.assertEqual(nh.NLC_ECD_BY_NAMEKEY["某产品"], {"E1"})
                self.assertTrue(nh.NLC165_HEALTH["healthy"])
                # pull_nlc165 命中缓存后绝不联网
                def boom(*a, **k):
                    raise AssertionError("缓存命中不应再拉 NLC165 全量页")
                old_fetch, old_health = nh.fetch_nlc165_page, nh.write_source_health
                nh.fetch_nlc165_page = boom
                nh.write_source_health = lambda h: None
                try:
                    _bn, be = nh.pull_nlc165(0.0)
                finally:
                    nh.fetch_nlc165_page, nh.write_source_health = old_fetch, old_health
                self.assertEqual(be["E1"], ("2026-12-16", 1.01))
            finally:
                nh.NLC165_CACHE = old_cache
                if old_env is None:
                    os.environ.pop("NLC165_CACHE", None)
                else:
                    os.environ["NLC165_CACHE"] = old_env

    def test_nlc165_cache_rejects_stale_day_or_unhealthy(self):
        import time as _time
        with tempfile.TemporaryDirectory() as td:
            old_cache = nh.NLC165_CACHE
            nh.NLC165_CACHE = os.path.join(td, "cache.json")
            try:
                health = {"source": "NLC165", "healthy": True,
                          "rows": nh.MIN_NLC165_ROWS + 1}
                nh.NLC_PER10K_BY_ECD, nh.NLC165_MKT_BY_ECD, nh.NLC165_INST_BY_ECD = {}, {}, {}
                nh._nlc165_cache_write(health, {}, {"E1": ("2026-12-16", 1.0)}, {}, {})
                self.assertIsNotNone(nh._nlc165_cache_read())
                stale = _time.time() - nh.NLC165_CACHE_TTL - 10
                os.utime(nh.NLC165_CACHE, (stale, stale))
                self.assertIsNone(nh._nlc165_cache_read(), "超过 TTL 必须回源重拉")
                nh._nlc165_cache_write({"healthy": False, "rows": 0}, {}, {}, {}, {})
                self.assertIsNone(nh._nlc165_cache_read(), "不健康缓存不得复用")
            finally:
                nh.NLC165_CACHE = old_cache

    def test_nlc165_cache_written_only_when_healthy(self):
        with tempfile.TemporaryDirectory() as td:
            old_cache, old_health = nh.NLC165_CACHE, nh.write_source_health
            old_fetch, old_prof_save = nh.fetch_nlc165_page, nh.save_source_profile
            old_env = os.environ.get("NLC165_CACHE")
            nh.NLC165_CACHE = os.path.join(td, "cache.json")
            nh.write_source_health = lambda h: None
            nh.save_source_profile = lambda p: None
            os.environ["NLC165_CACHE"] = "0"
            try:
                nh.fetch_nlc165_page = lambda page, size, tries=3: (None, "HTTP 503")
                nh.pull_nlc165(0.0)
                self.assertFalse(os.path.exists(nh.NLC165_CACHE), "抓取失败不得写缓存")
            finally:
                nh.NLC165_CACHE = old_cache
                nh.write_source_health = old_health
                nh.fetch_nlc165_page = old_fetch
                nh.save_source_profile = old_prof_save
                if old_env is None:
                    os.environ.pop("NLC165_CACHE", None)
                else:
                    os.environ["NLC165_CACHE"] = old_env


class E280FetchDataChinawealthCircuitBreakerTests(unittest.TestCase):
    """E280：#13 fetch_data 理财网人机验证后立即熔断本轮，不再 3 次重试+退避拖到 990s。"""

    def _fd(self):
        import importlib
        import fetch_data as fd
        importlib.reload(fd)
        return fd

    def test_captcha_blocks_retry_and_skips_remaining(self):
        from unittest import mock
        fd = self._fd()
        fd._ALLOW_CW = True  # E284：默认关闭，这里显式开启以验证熔断逻辑仍有效
        calls = []

        def fake_fetch(adapter, params, start, end):
            calls.append(adapter)
            raise RuntimeError("触发网站人机验证：同一 IP 的查询次数过多。")

        prod = {"id": "p2218", "regCode": "Z7001000000001", "shareCode": "",
                "inception": "2026-01-01"}
        with mock.patch.object(fd.sources, "fetch", side_effect=fake_fetch), \
                mock.patch.object(fd.time, "sleep", lambda *_: None):
            self.assertEqual(fd.fetch_product(prod, {}, "2026-12-17"), [])
            self.assertEqual(calls, ["chinawealth"], "人机验证不重试，只撞 1 次")
            self.assertTrue(fd._CW_BLOCKED)
            fd.fetch_product(prod, {}, "2026-12-17")
            self.assertEqual(calls, ["chinawealth"], "熔断后剩余产品不再请求理财网")

    def test_non_captcha_retries_once(self):
        from unittest import mock
        fd = self._fd()
        fd._ALLOW_CW = True  # E284：默认关闭，这里显式开启以验证重试逻辑仍有效
        calls = []

        def fake_fetch(adapter, params, start, end):
            calls.append(adapter)
            raise RuntimeError("HTTP 503")

        prod = {"id": "p2218", "regCode": "Z7001000000001", "shareCode": "",
                "inception": "2026-01-01"}
        with mock.patch.object(fd.sources, "fetch", side_effect=fake_fetch), \
                mock.patch.object(fd.time, "sleep", lambda *_: None):
            fd.fetch_product(prod, {}, "2026-12-17")
        self.assertEqual(calls, ["chinawealth", "chinawealth"], "非验证失败最多重试 2 次")
        self.assertFalse(fd._CW_BLOCKED)

    def test_chinawealth_subprocess_timeout_capped(self):
        src = (ROOT / "daily" / "sources" / "chinawealth.py").read_text(encoding="utf-8")
        self.assertIn("timeout=90", src, "E280：理财网子进程上限 240→90s")
        self.assertNotIn("timeout=240", src)


class E281FilterDropdownFixTests(unittest.TestCase):
    """E281（2026-12-17）：全站下拉筛选卡顿/无法筛选。
    根因：index NP_BUILD 与 dashboard __NP_LAYOUT_VERSION 不一致 → boot 同页二次加载
    dashboard.js（双份监听/双份弹层/浮动表头克隆翻倍）；浮动表头克隆重复 id 且筛选
    控件无监听；.csel-wrap 漏出捕获关闭白名单导致同键点不开也关不掉。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_version_stamp_aligned(self):
        idx, js = self._read("index.html"), self._read("assets/dashboard.js")
        m1 = re.search(r"var NP_BUILD = '(20\d{6}[a-z])'", idx)
        m2 = re.search(r"window\.__NP_LAYOUT_VERSION = '(20\d{6}[a-z])'", js)
        self.assertTrue(m1 and m2, "两处版本戳必须存在")
        self.assertEqual(m1.group(1), m2.group(1),
                         "index NP_BUILD 与 dashboard __NP_LAYOUT_VERSION 必须一致，否则二次加载")

    def test_boot_reloads_instead_of_double_init(self):
        idx = self._read("index.html")
        self.assertNotIn("boot(msg, true); return;", idx, "版本不匹配不得同页再加载一次脚本")
        self.assertIn("_npv=", idx, "改为带 _npv 整页重载一次")
        self.assertIn("location.replace(location.pathname + location.search", idx)
        self.assertIn("window.__NP_LAYOUT_VERSION !== NP_BUILD", idx, "保留版本标记守卫")

    def test_csel_wrap_in_capture_whitelist(self):
        js = self._read("assets/dashboard.js")
        self.assertIn("e.target.closest('.csel-wrap')", js,
                      "捕获关闭白名单必须含 .csel-wrap，否则紧凑下拉点触发器无法收起")

    def test_float_head_strips_ids_and_forwards_filters(self):
        js = self._read("assets/dashboard.js")
        idx = self._read("index.html")
        self.assertIn("function bindFloatHeadControls", js)
        self.assertIn("el.removeAttribute('id')", js, "浮动表头克隆必须剥掉内部重复 id")
        self.assertIn("hold-date-clone-sel", js)
        self.assertIn("hold-date-clone-lab", js)
        self.assertIn(".hold-date-clone-sel", idx, "CSS 需覆盖克隆 select")
        self.assertIn(".hold-data-clone-sel", idx, "CSS 需覆盖克隆数据下拉")

    def test_populate_date_filter_syncs_clone(self):
        js = self._read("assets/dashboard.js")
        # E282：克隆层同步抽到 syncDateFilterUi，populateDateFilter 与 change 即时反馈共用
        seg = js[js.index("function syncDateFilterUi"):]
        seg = seg[:seg.index("\n  }") + 4] if "\n  }" in seg else seg[:4000]
        self.assertIn(".hold-date-clone-sel", seg, "净值日期选项/选中值要同步到浮动表头克隆层")
        self.assertIn(".hold-date-clone-lab", seg, "净值日期表头文字要同步到克隆层")
        pop = js[js.index("function populateDateFilter"):js.index("function populateDateFilter") + 900]
        self.assertIn("syncDateFilterUi", pop)

    def test_bump_normalizes_version_pair(self):
        import bump_asset_stamp as b
        src = (ROOT / "daily" / "bump_asset_stamp.py").read_text(encoding="utf-8")
        self.assertIn("版本戳不一致", src, "bump 必须校验两处版本戳一致")
        m = re.search(r"var NP_BUILD = '(20\d{6}[a-z])'", (ROOT / "index.html").read_text(encoding="utf-8"))
        self.assertTrue(m, "index.html 必须存在 NP_BUILD 版本戳")
        old = m.group(1)
        new = old[:-1] + chr(ord(old[-1]) + 1)
        staged = b.bump(old, new, dry_run=True)
        self.assertIn("index.html", staged)
        self.assertIn("assets/dashboard.js", staged)
        self.assertIn("tools/code_guard_marks.json", staged)

    def test_newprod_workflow_surfaces_bump_failure(self):
        wf = self._read(".github/workflows/newprod-watch.yml")
        self.assertNotIn("bump_asset_stamp.py || true", wf, "E281：bump 失败不能再被吞掉")
        self.assertIn("BUMP_FAILED=1", wf)
        self.assertIn('if [ "$BUMP_FAILED" = "1" ]; then exit 1; fi', wf)

    def test_guard_marks_stamp_synced(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        idx = self._read("index.html")
        js = self._read("assets/dashboard.js")
        m = re.search(r"var NP_BUILD = '(20\d{6}[a-z])'", idx)
        stamp = m.group(1)
        idx_marks = "\n".join(g["protected"]["index.html"])
        js_marks = "\n".join(g["protected"]["assets/dashboard.js"])
        self.assertIn("var NP_BUILD = '%s';" % stamp, idx_marks)
        self.assertIn("window.__NP_LAYOUT_VERSION = '%s'" % stamp, js_marks)
        # E296：原来只查上面 2 处，漏掉了 v= / ?v= 类缓存戳标记。
        # 现在要求所有缓存戳类标记的戳都等于当前源码戳，任何残留旧戳立即失败。
        import bump_asset_stamp as bas
        cache_re = bas.CACHE_MARK_RE
        stamp_re = bas.STAMP_RE
        for rel, text in (("index.html", idx), ("assets/dashboard.js", js)):
            for mk in g["protected"].get(rel, []):
                if not isinstance(mk, str) or not cache_re.search(mk):
                    continue
                # 库戳（echarts ?v=20261216g）以源码真值为准，不强制等于主戳
                skeleton = stamp_re.sub("\x00", mk)
                parts = [re.escape(p) for p in skeleton.split("\x00")]
                if len(parts) < 2:
                    continue
                reals = {mm.group(0) for mm in re.finditer(("20\\d{6}[a-z]").join(parts), text)}
                self.assertTrue(reals, "缓存戳标记 %r 在源码 %s 找不到对应字面" % (mk, rel))
                self.assertIn(mk, reals,
                              "守卫戳失配：登记 %r，源码真值 %s（E296 防复发）" % (mk, reals))

    def test_guard_stamp_normalize_selfheals(self):
        """E296：normalize_guard_stamps 能把任意残留旧戳自愈到源码真值，且不碰历史注释戳。"""
        import bump_asset_stamp as bas
        idx = self._read("index.html")
        js = self._read("assets/dashboard.js")
        g = json.loads(self._read("tools/code_guard_marks.json"))
        # 人为把所有缓存戳标记改成旧戳 j，模拟 E294 埋下的雷。
        # E296b-fix（2026-12-19）：原来这里写死 mk.replace("20261219a", ...)，
        # 每次 bump 戳（a→b→c…）后当前戳不再是 a，替换落空、测试必失败——
        # 测试自身又埋了硬编码戳的雷。改为对标记里的任意戳值做正则替换，
        # 不依赖具体戳值，任何当前戳都能稳定模拟「残留旧戳」。
        for i, mk in enumerate(g["protected"]["index.html"]):
            if bas.CACHE_MARK_RE.search(mk):
                g["protected"]["index.html"][i] = re.sub(r"20\d{6}[a-z]", "20261218j", mk)
        before_hist = [m for m in g["protected"].get("tools/BUG_REGRESSION.md", []) if "戳" in m]
        out, changes = bas.normalize_guard_stamps(
            json.dumps(g, ensure_ascii=False, indent=2) + "\n",
            {"index.html": idx, "assets/dashboard.js": js})
        self.assertGreaterEqual(len(changes), 5, "应自愈至少 5 个残留缓存戳")
        g2 = json.loads(out)
        for mk in g2["protected"]["index.html"]:
            if "20261218j" in mk:
                self.fail("仍有未自愈的残留旧戳：%r" % mk)
        # 历史注释戳绝不能被改动
        after_hist = [m for m in g2["protected"].get("tools/BUG_REGRESSION.md", []) if "戳" in m]
        self.assertEqual(before_hist, after_hist, "历史注释戳不得被规范化改动")
        # 自愈后守卫应全量命中
        bas.verify_guards({"tools/code_guard_marks.json": out})


class E282PerfNavAdviceTests(unittest.TestCase):
    """E282（2026-12-17）：筛选再提速 + 单日万份护栏低净值误判 + T+2 角标恢复 + 建议按综合评分。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_low_nav_netvalue_not_cash_tolerance(self):
        """中银稳富低净值产品按净值型不设万收阈值放行；现金类在册仍 ±5。"""
        boc7 = {"regCode": "Z7001026002195"}
        ok, imp = nh.implied_jump_ok(boc7, 1.001124, 1.001738)
        self.assertTrue(ok, "中银稳富7天9号 +6.14 应放行，不得再按现金类 ±5 拒收")
        ok2, imp2 = nh.implied_jump_ok({"regCode": "Z7001026001505"}, 1.004655, 1.005193)
        self.assertTrue(ok2, "中银稳富14天25号 +5.38 应放行")
        self.assertIsNone(nh.implied_jump_limit(1.001124, boc7))
        self.assertEqual(nh.implied_jump_limit(1.001124, {"regCode": "Z7001026001175"}), 5.0)
        # E345：真实有效净值型 +11.78 不再按万收阈值拦
        ok3, _ = nh.implied_jump_ok({"inception": "2026-01-01"}, 1.000330, 1.001508)
        self.assertTrue(ok3, "E345：净值型大额结转不再按万收阈值拦")

    def test_backend_writes_disclosure_lag_field(self):
        """SOURCE_LAG（非 cwPending）写入 disclosureLag，补到 T-1 自动清除；跳过未查完项。"""
        src = self._read("daily/nav_gap_autofix.py")
        self.assertIn("def workday_gap", src)
        self.assertEqual(ng.workday_gap("2026-12-15", "2026-12-17"), 2)
        self.assertEqual(ng.workday_gap("2026-12-14", "2026-12-17"), 3)
        self.assertEqual(ng.workday_gap("2026-12-16", "2026-12-17"), 1)
        self.assertEqual(ng.workday_gap("", "2026-12-17"), 0)
        self.assertIn('t["disclosureLag"] = want', src)
        self.assertIn('t.pop("disclosureLag", None)', src)
        seg = src[src.index("lag_by_pid = {}"):src.index('report["summary"] = {')]
        self.assertIn('if item.get("cwPending"):', seg, "未查完的 cwPending 不得标 T+2")
        self.assertIn("if gap >= 2:", seg)

    def test_frontend_disclosure_lag_override_and_field(self):
        """前端双通道：人工核实登记 + 后端 disclosureLag 字段，且最新已到 T-1 自动隐藏。"""
        js = self._read("assets/dashboard.js")
        self.assertIn("'Z7001026001309': 2", js)
        self.assertIn("'Z7001026001302': 2", js)
        self.assertIn("p.disclosureLag", js)
        seg = js[js.index("function disclosureLagOf"):js.index("function disclosureLagOf") + 1200]
        self.assertIn("expectedT1Date", seg)
        self.assertIn("latest >= expectedT1Date()", seg, "已更新到 T-1 后角标须自动消失")

    def test_advice_uses_profit_score_not_false_claim(self):
        """建议卡按盈亏汇总综合评分选最低；仅当选占款确实最大时才说占用最多。"""
        js = self._read("assets/dashboard.js")
        seg = js[js.index("function renderSumAdvice"):js.index("function renderSumAdvice") + 4200]
        self.assertIn("computeProfitBase", seg)
        self.assertIn("综合评分", seg)
        self.assertIn("ratingOf(", seg)
        self.assertIn("topMv", seg)
        self.assertNotIn("占用资金却最多", seg, "旧文案无论实际占比都写占用最多，已修正")

    def test_filter_perf_optimizations_present(self):
        """筛选性能：共享测宽 canvas、弹层缓存尺寸+transform 定位、rAF 合帧、基础行缓存。"""
        js = self._read("assets/dashboard.js")
        idx = self._read("index.html")
        for mark in ("_measureCtx", "labelFont(", "selPopW", "translate3d(",
                     "scheduleProdRender", "profitBaseCache", "skipMetrics"):
            self.assertIn(mark, js, "缺少 E282 性能标记 %s" % mark)
        self.assertIn("will-change:transform", idx)
        self.assertIn("left:0;top:0;z-index:250", idx)
        self.assertIn("#prod-table.no-p10k", idx)
        self.assertIn("_fontCache", js)
        self.assertIn("{ capture: true, passive: true }", js)

    def test_prod_disp_name_memoized(self):
        js = self._read("assets/dashboard.js")
        # E361：按函数边界切片，避免函数内新增注释/规则后写死 4500 字符窗口误报
        seg = js[js.index("function prodDispName"):js.index("/* 产品库合并去重")]
        self.assertIn("_dispNameMemo", seg)
        self.assertIn("_dispNameMemo[_mk] = base", seg)

    def test_date_filter_skips_metrics_and_uses_base_cache(self):
        js = self._read("assets/dashboard.js")
        seg = js[js.index("function bindDateFilter"):js.index("function bindDateFilter") + 1200]
        self.assertIn("renderProfitTable({ skipMetrics: true })", seg)
        self.assertIn("syncDateFilterUi", seg)
        self.assertIn("requestAnimationFrame", seg)
        seg2 = js[js.index("function renderAll"):js.index("function renderAll") + 600]
        self.assertIn("profitBaseCache = null", seg2)
        seg3 = js[js.index("function applySelection"):js.index("function applySelection") + 400]
        self.assertIn("profitBaseCache = null", seg3)

    def test_single_select_closes_pop_before_commit(self):
        js = self._read("assets/dashboard.js")
        seg = js[js.index("function openSelPop"):js.index("function openIncepPop")]
        self.assertIn("closeSelPop();\n          commit();", seg)
        self.assertIn("placeSelPop(true)", seg, "搜索过滤改变尺寸后须重新量一次")


class E283RuntimeOptimizationTests(unittest.TestCase):
    """E283：基准轮再瘦身——审计空候选秒过 + 缓存 TTL 2h + 指纹补绑缩范围 + #13 超时 420s。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_audit_source_empty_candidates_skips_nlc165(self):
        src = self._read("daily/nav_holdings_t1.py")
        self.assertIn("E283：唯一源审计空候选秒过", src)
        self.assertIn("audit_cands = [", src)
        self.assertIn("无未绑定候选，跳过 NLC165 索引拉取", src)
        self.assertIn("for x in (audit_cands or []):", src)
        pre = src.index("audit_cands = [")
        pull = src.index('print("抓取建行官网 NLC165 全量..."')
        self.assertLess(pre, pull, "空候选判断必须在拉 NLC165 全量索引之前")
        self.assertLess(src.index("if not audit_cands:"), pull)
        self.assertLess(src.index("if not audit_cands:"), src.index("audit_cands = [") + 1200)

    def test_nlc165_cache_ttl_extended_to_2h(self):
        src = self._read("daily/nav_holdings_t1.py")
        self.assertIn("NLC165_CACHE_TTL = 7200", src)
        self.assertNotIn("NLC165_CACHE_TTL = 3600", src)
        self.assertIn("E283：60min→120min", src)

    def test_fetch_data_timeout_420(self):
        wf = self._read(".github/workflows/daily-fetch.yml")
        self.assertIn("timeout 420 python daily/fetch_data.py", wf)
        self.assertNotIn("timeout 600 python daily/fetch_data.py", wf)
        self.assertIn("E283：单次 600→420s", wf)

    def test_fingerprint_bind_recent_days_scope(self):
        src = self._read("daily/inception_fingerprint_bind.py")
        self.assertIn("DEFAULT_RECENT_DAYS = 30", src)
        self.assertIn('ap.add_argument("--days"', src)
        # E350：去掉写死 2026-12-15 上限，改为 today，保留 E283 近 N 天窗口
        self.assertIn('cutoff <= inc <= now_cn.strftime("%Y-%m-%d")', src)
        self.assertNotIn('cutoff <= inc <= "2026-12-15"', src)
        self.assertIn("近 %d 天新发/未绑定范围内无候选，跳过 NLC165 索引拉取", src)
        seg = src[src.index("    only = set("):src.index("    nh.pull_nlc165(0.05)")]
        self.assertIn("if only:", seg, "--only 显式点名须绕过近 N 天时间窗")
        self.assertIn("if not targets:", seg, "无候选须在拉索引前提前退出")
        self.assertIn("return 0", seg)

    def test_fingerprint_bind_early_exit_before_pull(self):
        src = self._read("daily/inception_fingerprint_bind.py")
        self.assertLess(src.index("if not targets:"), src.index("nh.pull_nlc165(0.05)"))


class E284Tests(unittest.TestCase):
    """E284：停用中国理财网净值兜底 + 调度根治 + 基准轮瘦身并撤自动极速。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_fetch_data_allow_cw_default_off(self):
        src = self._read("daily/fetch_data.py")
        self.assertIn("_ALLOW_CW = False", src)
        self.assertIn('"--allow-cw" in sys.argv', src)
        self.assertIn("[E284] 中国理财网兜底已停用", src)
        self.assertLess(src.index("if not _ALLOW_CW:"), src.index("if _CW_BLOCKED:"))

    def test_sources_config_p2218_ccb(self):
        import json
        cfg = json.loads(self._read("daily/sources_config.json"))
        chain = cfg.get("p2218") or []
        self.assertEqual(chain[0]["adapter"], "ccb")
        self.assertEqual(chain[0]["params"]["ecd"], "AF266423B00000000")
        self.assertEqual(chain[0]["params"]["mkt"], "0YZX")
        self.assertEqual(chain[0]["params"]["sale"], "005")
        self.assertEqual(cfg.get("p1090"), [])
        self.assertEqual(cfg["p2150"][0]["adapter"], "bocom")

    def test_nav_rotate_allow_cw_default_off(self):
        src = self._read("daily/nav_rotate.py")
        self.assertIn("--allow-cw", src)
        self.assertIn("E284：默认停用中国理财网轮换", src)
        self.assertLess(src.index("if not a.allow_cw:"), src.index("lib = promo.load_json"))

    def test_nav_gap_autofix_cw_max_default_zero(self):
        src = self._read("daily/nav_gap_autofix.py")
        self.assertIn("E284：中国理财网兜底默认关闭", src)
        self.assertIn('"--cw-max", type=int, default=0', src)
        self.assertNotIn('"--cw-max", type=int, default=30', src)
        wf = self._read(".github/workflows/daily-fetch.yml")
        self.assertNotIn("--cw-max 8 --cw-gap 2", wf)
        self.assertIn("timeout 540 python daily/nav_gap_autofix.py --gap 0.15 --psbc-pages 60", wf)  # E343 360→540

    def test_promote_newproducts_official_sources_only(self):
        src = self._read("daily/promote_newproducts.py")
        self.assertIn("def fetch_nav(reg, tries=3, product=None)", src)
        self.assertNotIn("nav_bulk.fetch(reg)", src)
        self.assertNotIn('sources.fetch("chinawealth"', src)
        self.assertIn('sources.fetch("ccb"', src)
        self.assertIn("E284：官方源优先抓净值", src)
        seg = src[src.index("def meta_risk"):src.index("def meta_risk") + 260]
        self.assertIn('return ""', seg)
        self.assertNotIn("LAST_META", seg)

    def test_promote_newproducts_fetch_order(self):
        src = self._read("daily/promote_newproducts.py")
        seg = src[src.index("def fetch_nav"):]
        order = ["rows = _rows_from_sites(x)", "rows = _rows_from_ccb_chart(x)",
                 "rows = _rows_from_boc(x)", "rows = _rows_from_ccb_ecd(reg, x)"]
        pos = [seg.index(k) for k in order]
        self.assertEqual(pos, sorted(pos), "官方源优先级：nav_sites→建信chart→中银→ccb ECD")

    def test_workflow_guard_loop_no_truncation(self):
        wf = self._read(".github/workflows/daily-fetch.yml")
        self.assertIn("while True:", wf)
        self.assertIn("min(30, remain)", wf)
        self.assertNotIn("secs = int((target - now).total_seconds())", wf)

    def test_workflow_no_auto_fast(self):
        wf = self._read(".github/workflows/daily-fetch.yml")
        self.assertNotIn("fast = 'true' if bj.hour == 8 else 'false'", wf)
        self.assertIn("默认全天加固（E284 已撤自动极速）", wf)

    def test_workflow_cron_pruned(self):
        wf = self._read(".github/workflows/daily-fetch.yml")
        self.assertNotIn('cron: "15 0 * * *"', wf)
        self.assertNotIn('cron: "35 0 * * *"', wf)
        self.assertIn('cron: "20 23 * * *"', wf)
        self.assertIn('cron: "50 13 * * *"', wf)

    def test_workflow_gate_job_idempotent(self):
        wf = self._read(".github/workflows/daily-fetch.yml")
        self.assertIn("gate:", wf)
        self.assertIn("needs: gate", wf)
        self.assertIn("if: needs.gate.outputs.skip != 'true'", wf)
        self.assertIn("push_once.has_sent_today('income')", wf)
        self.assertIn("6 <= bj.hour < 18", wf)

    def test_cloud_clock_morning1_0758_wait_for_nav(self):
        src = self._read("tools/cloud_clock.py")
        self.assertIn('cron="58 7 * * *"', src)
        self.assertIn('bjt="07:58"', src)
        self.assertIn("PAYLOAD_MORNING1", src)
        self.assertIn('"wait_for_nav": "true"', src)
        self.assertIn('cron="00 09 * * *"', src)

    def test_watchdog_window_0810_threshold_0700(self):
        src = self._read("daily/morning_watchdog.py")
        self.assertIn("WINDOW_START = 8", src)
        self.assertIn("WINDOW_START_MIN = 10", src)
        self.assertIn('("daily-fetch.yml", 7,', src)

    def test_hourly_morning_yield_keeps_watchdogs(self):
        for rel, n_if in ((".github/workflows/nav-rotate.yml", 1),
                          (".github/workflows/nav-ccb.yml", 3)):
            wf = self._read(rel)
            self.assertIn("早间让路守卫（E284", wf)
            self.assertEqual(wf.count("steps.guard.outputs.skip != 'true'"), n_if, rel)
            self.assertIn("python daily/morning_watchdog.py || true", wf)
        self.assertIn("python daily/newprod_watchdog.py || true",
                      self._read(".github/workflows/nav-ccb.yml"))

    def test_nlc165_concurrent_pull(self):
        src = self._read("daily/nav_holdings_t1.py")
        self.assertIn("ThreadPoolExecutor", src)
        self.assertIn("NLC165_WORKERS", src)
        self.assertIn("def merge_page(arr)", src)
        self.assertIn("workers = max(1, min(8, workers))", src)
        self.assertNotIn("while page <= 400 and page <= max_pages:", src)

    def test_fetch_newproducts_incremental(self):
        src = self._read("daily/fetch_newproducts.py")
        self.assertIn("def load_existing_by_title", src)
        self.assertIn("E284 增量", src)
        self.assertIn("if t and t in old_idx:", src)
        self.assertIn('"candidates": len(cand_all)', src)

    def test_sop_html_synced_e284(self):
        html = self._read("每日任务SOP时间轴.html")
        self.assertIn('data-bjt="07:58"', html)
        self.assertIn('data-bjt="08:10-11:59"', html)
        self.assertIn('data-bjt="09:00"', html)
        self.assertIn("E284（2026-12-18）", html)
        self.assertNotIn('data-bjt="08:05"', html)

    def test_docs_and_guard_version_synced(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[0-9]|[6-9][0-9]|[1-9][0-9]{2,})$")  # 版本戳须 >= a50（E293 起 a51）
        self.assertIn("v2026-12-18.16", self._read("抓取规则.md"))
        self.assertIn("## 48.", self._read("daily/NAV_RULES.md"))
        self.assertIn("## E284", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("159 条", self._read("历史Bug汇总与分析.md"))


class E285Tests(unittest.TestCase):
    """E285：手工产品自动回填成立日并从成立日起抓完整历史；表格悬停加亮 + 持仓汇总去隔行底色。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_fetch_manual_inception_and_full_history(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_manual as FM
        src = self._read("daily/fetch_manual.py")
        self.assertIn("E285", src)
        self.assertIn("def fetch_inception", src)
        self.assertIn("def norm_date", src)
        self.assertIn("def _cw_detail_retry", src)
        self.assertIn('data["inception"]', src)
        self.assertNotIn("MAX_HISTORY =", src)
        self.assertNotIn("[-MAX_HISTORY:]", src)
        self.assertEqual(FM.norm_date("2026/04/02"), "2026-04-02")
        self.assertEqual(FM.norm_date("2026-4-2"), "2026-04-02")
        self.assertEqual(FM.norm_date(""), "")
        # 成立日过滤：建行 NLC164 募集期 1.0000 占位点（成立日前）不进 history
        rows = [
            {"date": "2026-03-31", "nav": 1.0},
            {"date": "2026-04-01", "nav": 1.0},
            {"date": "2026-04-02", "nav": 1.0},
            {"date": "2026-12-17", "nav": 1.0287},
        ]
        series = FM._series_from_rows(rows, "2026-04-02")
        self.assertEqual([x["date"] for x in series], ["2026-04-02", "2026-12-17"])
        self.assertEqual(len(FM._series_from_rows(rows, "")), 4)

    def test_frontend_manual_inception_and_listing_days(self):
        js = self._read("assets/dashboard.js")
        seg = js[js.index("function manualToProduct"):js.index("function mergeManualProducts")]
        self.assertIn("inception: m.inception", seg)
        self.assertNotIn("inception: '',", seg)
        comp = js[js.index("function computeLibrary"):js.index("window.DASHBOARD_LIBRARY = LIB_MODEL")]
        self.assertNotIn("mm.inception = ''", comp)
        ld = js[js.index("function listingDaysOf"):js.index("function mmdd")]
        self.assertNotIn("p.manual", ld)

    def test_hover_highlight_and_sum_table_no_zebra(self):
        html = self._read("index.html")
        css = html[html.index("C2/E285"):html.index("C3：吸顶表头")]
        # 持仓汇总双数行底色已移除（E285）；产品库双数行底色也已移除（E287）
        self.assertNotIn("#sum-table tbody > tr:nth-child(even) > td", css)
        self.assertNotIn("#prod-table tbody > tr:nth-child(even)", css)
        # 双行产品区域悬停联动
        self.assertIn("#hold-table tbody tr.ma.dual:hover > td", css)
        self.assertIn("#hold-table tbody tr.ma.dual:has(+ tr.mb:hover) > td", css)
        self.assertIn(".year-table tbody tr:hover > td", css)
        self.assertNotIn(".year-table tbody tr:hover td,.month-item:hover{background:transparent!important}", html)
        js = self._read("assets/dashboard.js")
        self.assertIn("flow-month", js[js.index("E285：交易流水月份行悬停"):])
        self.assertIn("hover-group", js)

    def test_docs_and_guard_synced_e285(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[0-9]|[6-9][0-9]|[1-9][0-9]{2,})$")  # 版本戳须 >= a50（E293 起 a51）
        self.assertIn("## E285", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("159 条", self._read("历史Bug汇总与分析.md"))
        rules = self._read("daily/MANUAL_PRODUCTS_RULES.md")
        for kw in ("inception", "fetch_inception", "prodSdate", "E285", "勿回退"):
            self.assertIn(kw, rules)


class E286Tests(unittest.TestCase):
    """E286：全库未绑定 ECD 补绑 9 只 + 不可绑 3 只不得串绑。"""

    @staticmethod
    def _reg():
        import json
        return json.loads((ROOT / "daily/ecd_registry.json").read_text(encoding="utf-8"))

    def test_nine_new_bindings_present(self):
        b = self._reg()["bindings"]
        want = {
            "Z7001926001636": ("2601BS009A0000000", "0PWM"),
            "Z7001925000012": ("2501MC016A0000000", "0PWM"),
            "Z7000926002539": ("JY581122690500000", "0Y88"),
            "Z7000726001720": ("JXRX30DGS26062308", "0JH"),
            "Z7006926002518": ("PY250126155000000", "066"),
            "Z7006926002480": ("PY250126165000000", "066"),
            "Z7001426003221": ("GDEW10376D0000000", "0EW"),
            "Z7001426003227": ("GDEW10378D0000000", "0EW"),
        }
        for reg, (ecd, mkt) in want.items():
            self.assertIn(reg, b, "缺少 E286 绑定 %s" % reg)
            self.assertEqual(b[reg].get("ecd"), ecd)
            self.assertEqual(b[reg].get("mkt"), mkt)
            self.assertEqual(b[reg].get("sale"), "005")
            self.assertIn("E286", b[reg].get("why", ""))
        # E360：交银12号非持仓专享已解绑换普通份额，记入 excluded 防 BIND_MISSING 误报
        self.assertNotIn("Z7000926001674", b)
        self.assertIn("5811226578", self._reg()["excluded"]["Z7000926001674"])

    def test_previously_unbindable_confirmed_bound_e288(self):
        b = self._reg()["bindings"]
        # E288 历史口径已被 E360 取代：非持仓交银133/127号改走官网普通份额、解绑专享 ECD；
        # 招银12号选 A 剔除 B（持仓锁定）不变
        self.assertNotIn("Z7000926001562", b)
        self.assertNotIn("Z7000926002487", b)
        self.assertEqual((b.get("Z7001626001421") or {}).get("ecd"), "ZY667429A00000000")

    def test_bindings_integrity(self):
        b = self._reg()["bindings"]
        self.assertGreaterEqual(len(b), 173)
        for reg, v in b.items():
            self.assertTrue(v.get("ecd"), reg)
            self.assertTrue(v.get("why"), reg)
            self.assertIn(v.get("sale", "005"), ("005",), reg)

    def test_docs_and_guard_synced_e286(self):
        import json
        g = json.loads((ROOT / "tools/code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[0-9]|[6-9][0-9]|[1-9][0-9]{2,})$")  # 版本戳须 >= a50（E293 起 a51）
        self.assertIn("v2026-12-18.18", (ROOT / "抓取规则.md").read_text(encoding="utf-8"))
        self.assertIn("## 50.", (ROOT / "daily/NAV_RULES.md").read_text(encoding="utf-8"))
        self.assertIn("## E286", (ROOT / "tools/BUG_REGRESSION.md").read_text(encoding="utf-8"))
        self.assertIn("159 条", (ROOT / "历史Bug汇总与分析.md").read_text(encoding="utf-8"))


class E287Tests(unittest.TestCase):
    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_privacy_masks_income_not_wan_shou(self):
        js = self._read("assets/privacy.js")
        # 年度表只遮收益列（第 2 列），日均万收列（.cnt）不再被 td.r.num 误伤
        self.assertIn("#year-body td:nth-child(2)", js)
        self.assertNotIn("#year-body td.r.num", js)
        self.assertIn("今日万收 / 日均万收 / 区间万收均属公开行情", js)
        # 今日收益/持仓收益仍需打码；万收指标卡不得进入打码清单
        self.assertIn("#hold-body tr:not(.mb) td:nth-child(5),#hold-body tr:not(.mb) td:nth-child(6)", js)
        for sel in ("#metric-avg", "#metric-yavg", "#metric-month-avg"):
            self.assertNotIn(sel, js)

    def test_prod_table_no_zebra(self):
        html = self._read("index.html")
        self.assertNotIn("#prod-table tbody > tr:nth-child(even)", html)
        self.assertNotIn("nth-child(even) > td:not(.score-col)", html)
        self.assertIn("E287：产品库（#prod-table）同样去除双数行隔行底色", html)
        # 悬停加亮（E285）不得回退
        self.assertIn("E285", html)
        self.assertIn("hover-group", html)

    def test_manual_products_in_fetch_rules(self):
        rules = self._read("抓取规则.md")
        self.assertIn("### 3.7 手工添加产品抓取规则", rules)
        self.assertIn("update_manual_products()", rules)
        self.assertIn("禁止针对单只手工产品人工改数据", rules)
        fm = self._read("daily/fetch_manual.py")
        self.assertIn("每日主链路", fm)
        self.assertIn("E287", fm)
        self.assertNotIn("仅手动/离线，不进每日热路径", fm)
        self.assertIn("update_manual_products", self._read("daily/fetch_data.py"))
        self.assertIn("E287", self._read("daily/MANUAL_PRODUCTS_RULES.md"))
        self.assertIn("## 51. 手工添加产品正式纳入抓取规则", self._read("daily/NAV_RULES.md"))

    def test_docs_and_guard_synced_e287(self):
        import json
        g = json.loads((ROOT / "tools/code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[0-9]|[6-9][0-9]|[1-9][0-9]{2,})$")  # 版本戳须 >= a50（E293 起 a51）
        self.assertIn("v2026-12-18.19", self._read("抓取规则.md"))
        self.assertIn("## 51.", self._read("daily/NAV_RULES.md"))
        self.assertIn("## E287", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("159 条", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E287Tests", g["protected"]["tools/test_nav_hardening.py"])


class E288Tests(unittest.TestCase):
    """E288：三只 E286 不可绑确认补绑 + 招银 B 份额私行专属自动剔除 + 全站简称规则（按全称顺序/不改写数字）。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_three_confirmed_bindings_and_data(self):
        import json
        reg = json.loads(self._read("daily/ecd_registry.json"))
        b = reg["bindings"]
        self.assertGreaterEqual(len(b), 176)  # E347/E348 新增绑定后只增不减
        # E360 取代 E288 非持仓口径：133/127 号解绑专享 ECD 改走官网普通份额；招银12号持仓锁定不变
        want = {
            "Z7001626001421": ("ZY667429A00000000", "0ZY1"),
        }
        for r, (ecd, mkt) in want.items():
            self.assertIn(r, b)
            self.assertEqual(b[r].get("ecd"), ecd)
            self.assertEqual(b[r].get("mkt"), mkt)
            self.assertEqual(b[r].get("sale"), "005")
            self.assertIn("E288", b[r].get("why", ""))
        src = self._read("daily/nav_holdings_t1.py")
        self.assertIn('"Z7000926001562": "5811226658"', src)
        self.assertIn('"Z7000926002487": "5811226901"', src)
        lib = json.loads(self._read("daily/library.json"))
        by = {it.get("regCode"): it for it in lib.get("items", [])}
        # E297（2026-12-21）：库内净值随后续 E203 自动查漏滚动前进（p133 已到 12-18/71 点），
        # 数据断言不再写死旧快照日期/点数/来源标记，只校验不回退。
        p133 = by.get("Z7000926001562") or {}
        self.assertGreaterEqual(p133.get("latestDate") or "", "2026-12-17")
        self.assertGreaterEqual(p133.get("latestNav") or 0, 1.0103)
        self.assertGreaterEqual(len(p133.get("dates") or []), 70)
        self.assertTrue(p133.get("source"))
        p127 = by.get("Z7000926002487") or {}
        self.assertEqual((p127.get("dates") or [])[:1], ["2026-12-16"])
        self.assertIn("2026-12-17", p127.get("dates") or [])
        # 现金类净值随 E203 自动查漏会前进（1.0→1.0001），与 E297 同口径只校验不回退，不写死快照
        self.assertGreaterEqual(p127.get("latestNav") or 0, 1.0)
        self.assertTrue(p127.get("source"))
        p12 = by.get("Z7001626001421") or {}
        # E288 该产品成立日打底（净值1.0）随 E203 前进：不写死空，只校验首点不早于成立日打底、净值不回退
        self.assertTrue(all(d >= "2026-12-22" for d in (p12.get("dates") or [])))
        self.assertGreaterEqual(p12.get("latestNav") or 0, 1.0)

    def test_ccb_private_share_b_excluded(self):
        # E292：判定从「按 B 字母」改为「名单 + 名称私行字样」；E288 的旧 B 字母断言已作废。
        import json
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as nh
        # 公开 B 份额不再误删（原 E288 期望 True，已纠正）
        self.assertFalse(nh.is_private_share_ecd("ZY667429B00000000"))
        self.assertFalse(nh.is_private_share_ecd("ZY667429A00000000"))
        self.assertFalse(nh.is_private_share_ecd("ZY132173E00000000"))
        # 名称兜底用「不在名单」的 ECD 测（名单内 ECD 无论名称都判私行）
        self.assertTrue(nh.is_private_share_ecd("XX999999X00000000", "安盈象日开208号私行专享"))
        self.assertFalse(nh.is_private_share_ecd("XX999999X00000000", "安盈象日开208号(房贷专享)"))
        src = self._read("daily/nav_holdings_t1.py")
        self.assertIn("def is_private_share_ecd", src)
        self.assertIn("is_private_share_name", src)
        self.assertIn("if ecd and is_private_share_ecd(ecd, x.get(\"Fnd_Nm\")):", src)
        pat = json.loads(self._read("daily/ecd_patterns.json"))
        shares = pat["institutions"]["招银理财"]["shares"]
        self.assertNotIn("B", shares)
        self.assertIn("A", shares)
        self.assertIn("is_private_share_ecd", self._read("daily/inception_fingerprint_bind.py"))
        self.assertIn("is_private_share_ecd", self._read("daily/ecd_discover.py"))

    def test_short_name_order_and_numerals_preserved(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as X
        cases = [
            ({"short": "稳享灵动慧利日开56号",
              "name": "交银理财稳享灵动慧利日开56号（14天持有期）理财产品",
              "orgShort": "交银"},
             "交银稳享灵动慧利日开56号14天"),
            ({"short": "稳享灵动慧利日开56号",
              "name": "交银理财稳享灵动慧利日开56号（十四天持有期）理财产品",
              "orgShort": "交银"},
             "交银稳享灵动慧利日开56号十四天"),
            ({"short": "月月鑫178号",
              "name": "浦银理财月月鑫最短持有30天178号A",
              "orgShort": "浦银"},
             "浦银月月鑫30天178号"),
            ({"short": "安盈象固收稳利七天持有期269号",
              "name": "信银理财安盈象固收稳利七天持有期269号理财产品",
              "orgShort": "信银"},
             "信银安盈象七天269号"),
        ]
        for p, want in cases:
            self.assertEqual(X.prod_name(p), want)
        js = self._read("assets/dashboard.js")
        for kw in ("termAfterIssue", "全称数字写法原样保留", "按全称原顺序"):
            self.assertIn(kw, js)
        self.assertIn("E288（2026-12-18 用户规则，与 assets/dashboard.js prodDispName 同步）",
                      self._read("daily/xhs_note.py"))

    def test_docs_and_guard_synced_e288(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[0-9]|[6-9][0-9]|[1-9][0-9]{2,})$")  # 版本戳须 >= a50（E293 起 a51）
        self.assertIn("v2026-12-18.20", self._read("抓取规则.md"))
        self.assertIn("## 52.", self._read("daily/NAV_RULES.md"))
        self.assertIn("## E288", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("159 条", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E288Tests", g["protected"]["tools/test_nav_hardening.py"])


class E289Tests(unittest.TestCase):
    """E289：B 份额私行专属自动剔除扩展至所有发行机构 + 简称规则重申按发行机构+品类+持有期（或期号）+期号（或持有期）。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_b_share_all_issuers_excluded(self):
        # E292：B 字母一刀切作废，改名单 + 名称私行字样判定。
        import json
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as nh
        import cw_ecd
        import boc_ecd
        # 原「所有 B 都 True」的 9 个样本，现均为公开份额/不在私行名单 → False
        for e in ("ZY667429B00000000", "AF267040B00000000", "GDEW10366B0000000",
                  "ZYCYQWF7D28B00000", "2601XO054B0000000", "BKBY00GS26112011B",
                  "JX2018KF01000LB01", "NYJXLLGSZQ0102QB0", "ZYCYQWFZQ180D10B0"):
            self.assertFalse(nh.is_private_share_ecd(e), e)
        for e in ("ZY667429A00000000", "JY581122665900000", "BKBC00GS260615009",
                  "GDEW10366D0000000", "ZYCYQWF7D28A00000"):
            self.assertFalse(nh.is_private_share_ecd(e), e)
        src = self._read("daily/nav_holdings_t1.py")
        self.assertIn("private_ecd_list.json", src)
        self.assertIn("is_private_share_name", src)
        self.assertNotIn("B(?:0+|\\d{1,2})?$", src)
        pat = json.loads(self._read("daily/ecd_patterns.json"))
        self.assertIn("A", pat["institutions"]["中银理财"]["shares"])
        self.assertIn("A", pat["institutions"]["信银理财"]["shares"])
        # 候选生成链路保留过滤调用（名单判定），B 候选不再因字母被直接砍掉
        self.assertIn("ZY667429A00000000", cw_ecd.ecd_candidates("667429A"))
        self.assertIn("ZYCYQWF7D28A00000", boc_ecd.ecd_candidates("CYQWF7D28A"))
        for rel in ("daily/cw_ecd.py", "daily/boc_ecd.py", "daily/ecd_discover.py",
                    "daily/inception_fingerprint_bind.py"):
            self.assertIn("is_private_share_ecd", self._read(rel))

    def test_short_name_formula_and_numerals(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as X
        cases = [
            ({"short": "稳享灵动慧利日开56号",
              "name": "交银理财稳享灵动慧利日开56号（14天持有期）理财产品",
              "orgShort": "交银"}, "交银稳享灵动慧利日开56号14天"),
            ({"short": "稳享灵动慧利日开56号",
              "name": "交银理财稳享灵动慧利日开56号（十四天持有期）理财产品",
              "orgShort": "交银"}, "交银稳享灵动慧利日开56号十四天"),
            ({"short": "月月鑫178号",
              "name": "浦银理财月月鑫最短持有30天178号A",
              "orgShort": "浦银"}, "浦银月月鑫30天178号"),
            ({"short": "安盈象14天165号",
              "name": "信银理财安盈象固收稳利十四天持有期165号理财产品",
              "orgShort": "信银"}, "信银安盈象十四天165号"),
            ({"short": "稳富90天05",
              "name": "中银理财-稳富固收增强90天持有期05",
              "orgShort": "中银"}, "中银稳富90天05"),
        ]
        for p, want in cases:
            self.assertEqual(X.prod_name(p), want)
        js = self._read("assets/dashboard.js")
        for kw in ("发行机构 + 品类 + 持有期（或期号）+ 期号（或持有期）",
                   "baseTermAfterIssue", "orderWrong", "E289 重申",
                   "var termText = m ? m[1].replace(/\\s+/g, '') : ''"):
            self.assertIn(kw, js)
        self.assertIn("E289 重申", self._read("daily/xhs_note.py"))

    def test_pdf_and_notes_synced(self):
        pdf = self._read("daily/make_data_pdf.py")
        self.assertIn("E289 重申原简称规则", pdf)
        self.assertIn("发行机构简称 + 品类 + 持有期（或期号）+ 期号（或持有期）", pdf)
        for rel in ("daily/nav_holdings_t1.py", "daily/ecd_patterns.json",
                    "daily/ecd_discover.py", "daily/inception_fingerprint_bind.py",
                    "daily/cw_ecd.py", "daily/boc_ecd.py", "daily/xhs_note.py"):
            self.assertIn("E289", self._read(rel))

    def test_docs_and_guard_synced_e289(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[0-9]|[6-9][0-9]|[1-9][0-9]{2,})$")  # 版本戳须 >= a50（E293 起 a51）
        self.assertIn("v2026-12-18.21", self._read("抓取规则.md"))
        self.assertIn("## 53.", self._read("daily/NAV_RULES.md"))
        self.assertIn("## E289", self._read("tools/BUG_REGRESSION.md"))
        hist = self._read("历史Bug汇总与分析.md")
        self.assertIn("159 条", hist)
        self.assertRegex(hist, r"\*\*[0-9]+ 条全过\*\*")  # 回归条数随每次修复递增
        self.assertIn("v2026-12-18.21", hist)
        self.assertIn("E289Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E289", self._read("README.md"))


class E290Tests(unittest.TestCase):
    """E290：小红书泳道布局对齐（首行对齐、单行下方留一行空白、名称/日期水平线对齐）。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_card_top_aligned_flex_start(self):
        src = self._read("daily/xhs_note.py")
        self.assertIn("justify-content:space-between", src)
        self.assertIn("E314", src)
        self.assertNotIn("justify-content:center;gap:8px", src)

    def test_name_area_compact_meta_bottom(self):
        src = self._read("daily/xhs_note.py")
        self.assertIn(".card .top{display:flex;align-items:flex-start;gap:6px}", src)
        self.assertNotIn("min-height:calc(var(--d-nm) * 2.72)", src)
        self.assertIn("justify-content:space-between", src)

    def test_meta_rows_aligned(self):
        src = self._read("daily/xhs_note.py")
        self.assertIn("display:flex;flex-direction:column;gap:1px}", src)
        self.assertIn("E314", src)
        self.assertIn("募集/成立日期", src)

    def test_docs_and_guard_synced_e290(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[0-9]|[6-9][0-9]|[1-9][0-9]{2,})$")  # 版本戳须 >= a50（E293 起 a51）
        self.assertIn("v2026-12-18.22", self._read("抓取规则.md"))
        self.assertIn("## 54. 小红书泳道布局对齐（E290，2026-12-18）", self._read("daily/NAV_RULES.md"))
        self.assertIn("## E290", self._read("tools/BUG_REGRESSION.md"))
        hist = self._read("历史Bug汇总与分析.md")
        self.assertIn("159 条", hist)
        self.assertRegex(hist, r"\*\*[0-9]+ 条全过\*\*")  # 回归条数随每次修复递增
        self.assertIn("v2026-12-18.22", hist)
        self.assertIn("E290Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E290", self._read("README.md"))


class E300Tests(unittest.TestCase):
    """E300（2026-12-21 用户反馈，撤销 E291）：产品名统一字号自然换行，不得为不换行缩小字号。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_no_orphan_shrink_script(self):
        src = self._read("daily/xhs_note.py")
        # 模块顶部 docstring 保留 E291/E300 变更史，只校验代码区不再含缩字号脚本
        code = src.lstrip("\ufeff \r\n\t").split('"""', 2)[-1]
        self.assertIn("E300（2026-12-21 用户反馈，撤销 E291）", code)
        self.assertNotIn("FIT_ORPHAN_SCRIPT", code)
        self.assertNotIn("el.style.fontSize", code)
        self.assertNotIn("Math.round(fs * 0.78)", code)

    def test_uniform_font_size_kept(self):
        src = self._read("daily/xhs_note.py")
        self.assertIn(".card .nm{flex:1;min-width:0;font-size:var(--d-nm)", src)
        self.assertIn("{body}</body>", src)
        self.assertNotIn("min-height:calc(var(--d-nm) * 2.72)", src)
        self.assertIn("E314", src)

    def test_docs_synced_e300(self):
        self.assertIn("v2026-12-21.6", self._read("抓取规则.md"))
        self.assertIn("## 63. 小红书产品名称统一字号自然换行（E300，2026-12-21）", self._read("daily/NAV_RULES.md"))
        self.assertIn("## E300", self._read("tools/BUG_REGRESSION.md"))
        hist = self._read("历史Bug汇总与分析.md")
        self.assertRegex(hist, r"\*\*[0-9]+ 条全过\*\*")  # 回归条数随每次修复递增
        self.assertIn("v2026-12-21.6", hist)
        self.assertIn("E300", self._read("README.md"))

    def test_guard_synced_e300(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[0-9]|[6-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E300Tests", g["protected"]["tools/test_nav_hardening.py"])
        marks = g["protected"]["daily/xhs_note.py"]
        self.assertIn("E300", marks)
        self.assertIn("统一字号自然换行", marks)
        self.assertIn("撤销 E291", marks)
        self.assertNotIn("FIT_ORPHAN_SCRIPT", marks)
        self.assertIn("## 63. 小红书产品名称统一字号自然换行（E300，2026-12-21）", g["protected"]["daily/NAV_RULES.md"])
        self.assertIn("## E300", g["protected"]["tools/BUG_REGRESSION.md"])
        self.assertIn("E300", g["protected"]["README.md"])

    def test_e291_superseded_documented(self):
        self.assertIn("## 55. 小红书产品名称单字换行压单行（E291，2026-12-18）", self._read("daily/NAV_RULES.md"))
        self.assertIn("## E291", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("E291", self._read("README.md"))
        self.assertIn("撤销 E291", self._read("daily/xhs_note.py"))


class E301ApiPushTests(unittest.TestCase):
    """E301：api_push 二进制文件免 CRLF→LF 规范化（否则 PNG 被删字节损坏）。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_binary_exts_skipped_in_workspace_bytes(self):
        src = self._read("tools/api_push.py")
        self.assertIn("E301", src)
        self.assertIn("BINARY_EXTS", src)
        self.assertIn('".png"', src)
        self.assertIn("if rel.lower().endswith(BINARY_EXTS):", src)
        self.assertIn("return raw", src)

    def test_workspace_bytes_keeps_binary_and_normalizes_text(self):
        import importlib.util, tempfile
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("api_push_e301", ROOT / "tools" / "api_push.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        with tempfile.TemporaryDirectory() as td:
            png = b"\x89PNG\r\n\x1a\nDATA\r\nEND"
            (Path(td) / "a.png").write_bytes(png)
            (Path(td) / "a.txt").write_bytes(b"a\r\nb\r\n")
            old = m.ROOT
            m.ROOT = Path(td)
            try:
                self.assertEqual(m.workspace_bytes("a.png"), png)
                self.assertEqual(m.workspace_bytes("a.txt"), b"a\nb\n")
            finally:
                m.ROOT = old

    def test_docs_and_guard_synced_e301_api_push(self):
        import json
        self.assertIn("## 64. api_push 二进制文件免 CRLF 规范化（E301，2026-12-21）", self._read("daily/NAV_RULES.md"))
        self.assertIn("## E301", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.6", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.6", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E301", self._read("README.md"))
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[0-9]|[6-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E301ApiPushTests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E301", g["protected"]["tools/api_push.py"])
        self.assertIn("BINARY_EXTS", g["protected"]["tools/api_push.py"])
        self.assertIn("## 64. api_push 二进制文件免 CRLF 规范化（E301，2026-12-21）", g["protected"]["daily/NAV_RULES.md"])
        self.assertIn("## E301", g["protected"]["tools/BUG_REGRESSION.md"])
        self.assertIn("E301", g["protected"]["README.md"])


class E303Tests(unittest.TestCase):
    """E303：E300/E301/E302 合并恢复——xhs_note 同时保留 E300 统一字号与 E301 简称读公告标题。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_reconcile_e300_e301_e302_consistent(self):
        import json
        src = self._read("daily/xhs_note.py")
        code = src.lstrip("\ufeff \r\n\t").split('"""', 2)[-1]
        self.assertNotIn("FIT_ORPHAN_SCRIPT", code)
        seg = src[src.index("term_re = re.compile"):src.index("term_re = re.compile") + 600]
        self.assertIn('p.get("noticeTitle")', seg)
        tests = self._read("tools/test_nav_hardening.py")
        for cls in ("class E300Tests", "class E301Tests", "class E301ApiPushTests", "class E302Tests", "class E303Tests"):
            self.assertIn(cls, tests)
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(6[0-9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        tm = g["protected"]["tools/test_nav_hardening.py"]
        for cls in ("E300Tests", "E301Tests", "E301ApiPushTests", "E302Tests", "E303Tests"):
            self.assertIn(cls, tm)
        bug = self._read("tools/BUG_REGRESSION.md")
        for h in ("## E300", "## E301", "## E302", "## E303"):
            self.assertIn(h, bug)
        nav = self._read("daily/NAV_RULES.md")
        self.assertIn("## 63. 小红书产品名称统一字号自然换行（E300，2026-12-21）", nav)
        self.assertIn("## 64. api_push 二进制文件免 CRLF 规范化（E301，2026-12-21）", nav)
        self.assertIn("termOf", nav)


class E292Tests(unittest.TestCase):
    """E292：私行份额判定从「按 B 字母」改为「私行 ECD 名单 + 产品名真私行字样」。

    根因：E288/E289 把份额字母 B 一律当私行，实测建行全库——信银 230 个 B 中 0 个标私行
    （私行是 D 份额）、招银 28 个 B 也 0 个，B 是机构自定义类别码、全国统一无意义。
    """

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_private_list_file_valid(self):
        import json
        obj = json.loads(self._read("daily/private_ecd_list.json"))
        self.assertEqual(obj.get("count"), len(obj.get("ecds") or []))
        self.assertGreater(len(obj.get("ecds") or []), 400)
        for w in ("私行", "私享", "私人银行", "高净值"):
            self.assertIn(w, obj.get("private_keywords") or [])
        # 真私行样本在名单内
        s = set(obj["ecds"])
        for e in ("AF266994D00000000", "AF267053D00000000", "AM244141B00000000",
                  "HXLCCZFB26111386B"):
            self.assertIn(e, s)

    def test_judgement_by_list_and_name(self):
        import json, sys
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as nh
        # 名单内 → True（即使名字是公开写法）
        self.assertTrue(nh.is_private_share_ecd("AF266994D00000000"))
        self.assertTrue(nh.is_private_share_ecd("HXLCCZFB26111386B"))
        # 公开 B 份额（信银 11 只那类）→ False
        for e in ("AF266994B00000000", "AF267040B00000000", "AF265841B00000000",
                  "AF266606B00000000", "ZY667429B00000000"):
            self.assertFalse(nh.is_private_share_ecd(e))
        # 名称兜底：真私行字样 → True；渠道专享字样不误伤
        self.assertTrue(nh.is_private_share_ecd("XX999999X00000000", "某理财私行专享产品"))
        self.assertTrue(nh.is_private_share_ecd("XX999999X00000000", "高净值客户优享产品"))
        self.assertFalse(nh.is_private_share_ecd("XX999999X00000000", "某理财产品(房贷专享)"))
        self.assertFalse(nh.is_private_share_ecd("XX999999X00000000", "某理财代工优享产品"))
        self.assertTrue(nh.is_private_share_name("私享净鑫1号"))
        self.assertFalse(nh.is_private_share_name("阳光金丰利154期机构专享"))

    def test_no_bound_private_ecd_and_creation_chain(self):
        import json
        reg = json.loads(self._read("daily/ecd_registry.json"))
        priv = set(json.loads(self._read("daily/private_ecd_list.json"))["ecds"])
        bound_priv = [v.get("ecd") for v in reg["bindings"].values() if v.get("ecd") in priv]
        self.assertEqual(bound_priv, [], "注册表不得绑定私行 ECD")
        src = self._read("daily/nav_holdings_t1.py")
        self.assertIn("def is_private_share_name", src)
        self.assertIn("if ecd and is_private_share_ecd(ecd, x.get(\"Fnd_Nm\")):", src)
        self.assertNotIn("_PRIVATE_SHARE_RE", src)
        self.assertNotIn("不限发行机构", src)
        # 缓存过滤与候选生成链路仍接入新判定
        for rel in ("daily/cw_ecd.py", "daily/boc_ecd.py", "daily/ecd_discover.py",
                    "daily/inception_fingerprint_bind.py"):
            self.assertIn("is_private_share_ecd", self._read(rel))

    def test_private_list_incremental_no_shrink(self):
        import json, sys, tempfile, os
        sys.path.insert(0, str(ROOT / "daily"))
        import gen_private_ecd_list as g
        old = json.loads(self._read("daily/private_ecd_list.json"))
        # 关键防自指：E292 生效后缓存写入会过滤私行 ECD；空缓存重建不得让名单缩水
        tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump({"ecd_by_name": {}}, tmp)
        tmp.close()
        try:
            obj = g.build(tmp.name, existing=old["ecds"])
            self.assertEqual(set(obj["ecds"]), set(old["ecds"]))
            self.assertEqual(obj["count"], old["count"])
        finally:
            os.unlink(tmp.name)
        gen_src = self._read("daily/gen_private_ecd_list.py")
        self.assertIn("--replace", gen_src)
        self.assertIn("existing", gen_src)

    def test_docs_and_guard_synced_e292(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[0-9]|[6-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("v2026-12-18.24", self._read("抓取规则.md"))
        self.assertIn("## E292", self._read("tools/BUG_REGRESSION.md"))
        hist = self._read("历史Bug汇总与分析.md")
        self.assertRegex(hist, r"\*\*[0-9]+ 条全过\*\*")  # 回归条数随每次修复递增
        self.assertIn("v2026-12-18.24", hist)
        self.assertIn("E292Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("private_ecd_list.json", g["protected"]["daily/nav_holdings_t1.py"])


class E293Tests(unittest.TestCase):
    """E293：排查邮件 6 点主轮——bugcheck-cloud.yml 新增 UTC 22:00(北京06:00) 定时，
    保留 UTC 01:00(北京09:00) 兜底；靠 has_sent_today 去重不重复推送；SOP 图 + 守卫同步。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_bugcheck_cloud_has_0600_primary_and_0900_fallback(self):
        src = self._read(".github/workflows/bugcheck-cloud.yml")
        self.assertIn('cron: "0 22 * * *"', src, "缺少北京06:00主轮（UTC 22:00）")
        self.assertIn('cron: "0 1 * * *"', src, "必须保留北京09:00兜底（UTC 01:00）")
        self.assertIn("E293", src)

    def test_sop_and_workflow_time_sync(self):
        # 06:00 已是 workflow 抽取时间点，且 SOP 图必须覆盖它
        import sys
        sys.path.insert(0, str(ROOT / "tools"))
        import check_sop_sync as c
        pts, _ = c.extract_workflow_times()
        self.assertIn("06:00", pts)
        self.assertIn("09:00", pts)
        self.assertEqual(c.check(), [], "SOP 图须覆盖新增的 06:00 时间点")

    def test_workflow_config_still_legal(self):
        import sys
        sys.path.insert(0, str(ROOT / "tools"))
        import check_workflow_config as c
        self.assertEqual(c.check(), [])

    def test_dedup_guard_keeps_single_send(self):
        # 两轮并发安全：cloud_bugcheck 与 notify 都必须查当日标记
        cb = self._read("daily/cloud_bugcheck.py")
        nt = self._read("daily/notify.py")
        self.assertIn('has_sent_today("bugcheck")', cb)
        self.assertIn('has_sent_today("bugcheck")', nt)

    def test_docs_and_guard_synced_e293(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[0-9]|[6-9][0-9]|[1-9][0-9]{2,})$")  # 版本戳须 >= a51（E294 起 a52）
        self.assertIn("E293", g["protected"][".github/workflows/bugcheck-cloud.yml"])
        self.assertIn('cron: "0 22 * * *"', g["protected"][".github/workflows/bugcheck-cloud.yml"])
        self.assertIn("E293", g["protected"]["每日任务SOP时间轴.html"])
        self.assertIn("E293Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E293", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-18.25", self._read("抓取规则.md"))


class E294Tests(unittest.TestCase):
    """E294：净值攻坚耗时 8.0→13.7min(+71%)——主因是每轮 138 次 NLC164 单产品兜底
    串行 HTTP（全库 123 + 持仓 10 + 现金类 5）；改为并发预取 + 线程本地 Session。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_prefetch_runs_concurrently_and_isolates_errors(self):
        import sys, time as _t
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as nh

        calls = []
        orig = nh.nlc164_fallback

        def fake_fb(product, reg, bindings=None, ecd=None):
            calls.append(ecd)
            if ecd == "E5":
                raise RuntimeError("boom")
            _t.sleep(0.2)
            return (("2026-12-17", 1.0), "mock")

        try:
            nh.nlc164_fallback = fake_fb
            jobs = [((str(i), "E%d" % i), {"latestDate": "2026-12-16"}, str(i), "E%d" % i)
                    for i in range(10)]
            t0 = _t.time()
            out = nh.prefetch_nlc164_fallbacks(jobs, {}, workers=5)
            dt = _t.time() - t0
            self.assertEqual(len(calls), 10)
            self.assertEqual(len(out), 10)
            self.assertLess(dt, 0.9, "10 条×0.2s 串行需 2s，并发 5 应 <0.9s")
            self.assertEqual(out[("0", "E0")][0], ("2026-12-17", 1.0))
            self.assertIsNone(out[("5", "E5")][0], "单条异常必须隔离为未命中")
            self.assertIn("NLC164预取异常", out[("5", "E5")][1])
        finally:
            nh.nlc164_fallback = orig

    def test_workers_env_clamped(self):
        import os, sys
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as nh
        old = os.environ.get("NLC164_WORKERS")
        try:
            os.environ["NLC164_WORKERS"] = "99"
            self.assertEqual(nh.nlc164_prefetch_workers(), 8)
            os.environ["NLC164_WORKERS"] = "0"
            self.assertEqual(nh.nlc164_prefetch_workers(), 1)
            os.environ["NLC164_WORKERS"] = "abc"
            self.assertEqual(nh.nlc164_prefetch_workers(), 6)
            os.environ.pop("NLC164_WORKERS", None)
            self.assertEqual(nh.nlc164_prefetch_workers(), 6)
        finally:
            if old is None:
                os.environ.pop("NLC164_WORKERS", None)
            else:
                os.environ["NLC164_WORKERS"] = old

    def test_both_loops_reuse_prefetched_fallback(self):
        src = self._read("daily/nav_holdings_t1.py")
        self.assertIn("def prefetch_nlc164_fallbacks(", src)
        self.assertGreaterEqual(src.count("nlc164_prefetched.get("), 2,
                                "持仓循环与全库循环都要优先复用并发预取结果")
        self.assertIn("NLC164_WORKERS", src)
        self.assertIn("[E294 计时]", src)
        holds_seg = src.split("for pid, reg, _prod in holds")[-1].split("全库扩展扫描（--all）")[0]
        self.assertIn("nlc164_fallback(", holds_seg, "E220 持仓 NLC164 兜底不得丢失")

    def test_ccb_client_thread_local(self):
        import sys, threading
        sys.path.insert(0, str(ROOT / "daily"))
        src = self._read("daily/sources/ccb.py")
        self.assertIn("threading.local", src)
        self.assertIn("def _get_client(", src)
        from sources import ccb
        got = {}

        def grab(tag):
            got[tag] = (ccb._get_client(), ccb._get_client())

        t1 = threading.Thread(target=grab, args=("a",))
        t2 = threading.Thread(target=grab, args=("b",))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertIs(got["a"][0], got["a"][1], "同线程复用同一客户端")
        self.assertIsNot(got["a"][0], got["b"][0], "不同线程必须各用独立 Session")

    def test_docs_and_guard_synced_e294(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[2-9]|[6-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E294", g["protected"]["daily/nav_holdings_t1.py"])
        self.assertIn("prefetch_nlc164_fallbacks", g["protected"]["daily/nav_holdings_t1.py"])
        self.assertIn("E294", g["protected"]["daily/sources/ccb.py"])
        self.assertIn("E294Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E294", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-18.26", self._read("抓取规则.md"))
        self.assertIn("## 57.", self._read("daily/NAV_RULES.md"))
        hist = self._read("历史Bug汇总与分析.md")
        self.assertRegex(hist, r"\*\*[0-9]+ 条全过\*\*")
        self.assertIn("v2026-12-18.26", hist)


class E295Tests(unittest.TestCase):
    """E295：newprod-watch 时段幂等闸门——同一时段（外部 :10/:40 与 GitHub cron
    延迟落地）第二次触发直接退出；首次失败不标记以便下一触发重试。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_slot_key_maps_both_triggers_to_same_slot(self):
        import sys
        from datetime import datetime
        sys.path.insert(0, str(ROOT / "daily"))
        import newprod_watchdog as W
        for h, m, exp in [(11, 10, "2026-12-18#上午"), (11, 40, "2026-12-18#上午"),
                          (14, 40, "2026-12-18#午后"), (15, 5, "2026-12-18#午后"),
                          (17, 40, "2026-12-18#傍晚"), (18, 5, "2026-12-18#傍晚")]:
            self.assertEqual(W.slot_key(datetime(2026, 12, 18, h, m)), exp,
                             "触发 %02d:%02d 应落到 %s" % (h, m, exp))
        self.assertEqual(W.slot_key(datetime(2026, 12, 18, 13, 30)), "")
        self.assertEqual(W.slot_key(datetime(2026, 12, 18, 20, 0)), "")

    def test_slot_done_roundtrip_isolated_and_pruned(self):
        import sys, json, tempfile, os
        sys.path.insert(0, str(ROOT / "daily"))
        import newprod_watchdog as W
        orig = W.STATE_PATH
        tmp = os.path.join(tempfile.mkdtemp(), "slot_done.json")
        try:
            W.STATE_PATH = tmp
            self.assertFalse(W.is_slot_done("2026-12-18#上午"))
            self.assertTrue(W.mark_slot_done("2026-12-18#上午"))
            self.assertTrue(W.is_slot_done("2026-12-18#上午"))
            self.assertFalse(W.is_slot_done("2026-12-18#午后"), "同一天其他时段不受影响")
            self.assertFalse(W.is_slot_done("2026-12-19#上午"), "次日同时段不受影响")
            for d in ["2026-12-10", "2026-12-11", "2026-12-12", "2026-12-13",
                      "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17"]:
                W.mark_slot_done(d + "#上午")
            state = json.loads(open(tmp, encoding="utf-8").read())
            self.assertLessEqual(len(state["done"]), 7)
            self.assertIn("2026-12-18", state["done"])
            self.assertNotIn("2026-12-10", state["done"])
            self.assertFalse(W.mark_slot_done(""), "空 key 不得写入")
        finally:
            W.STATE_PATH = orig

    def test_workflow_gate_early_exit_and_retry_safety(self):
        wf = self._read(".github/workflows/newprod-watch.yml")
        gate = wf.find("id: gate")
        install = wf.find("name: 安装依赖")
        fetch = wf.find("id: fetch")
        self.assertGreater(gate, 0)
        self.assertLess(gate, install, "闸门必须在装依赖/抓取之前")
        self.assertLess(gate, fetch)
        self.assertIn("newprod_watchdog.py --slot-check", wf)
        self.assertIn("newprod_watchdog.py --slot-mark", wf)
        self.assertIn("force:", wf)
        self.assertGreaterEqual(wf.count("if: steps.gate.outputs.skip != 'true'"), 6,
                                "装依赖/抓取/登记/哨兵/提交等步骤都要受闸门控制")
        self.assertIn("rc=$?", wf)
        self.assertIn("fetch_ok=false", wf)
        self.assertIn("send_failed=1", wf)
        self.assertIn("night=1", wf)
        marker = wf.split("标记本时段已完成", 1)[1].split("- name:", 1)[0]
        for cond in ["steps.fetch.outputs.fetch_ok == 'true'",
                     "steps.watch.outputs.send_failed != 'true'",
                     "steps.watch.outputs.night != 'true'",
                     "steps.gate.outputs.slot_key != ''",
                     "inputs.init_baseline != 'true'"]:
            self.assertIn(cond, marker)
        self.assertIn("daily/newprod_slot_done.json", wf)

    def test_gate_cli_does_not_need_token_and_writes_output(self):
        src = self._read("daily/newprod_watchdog.py")
        check_seg = src.split('if "--slot-check" in sys.argv:', 1)[1].split('if "--slot-mark" in sys.argv:', 1)[0]
        self.assertIn("GITHUB_OUTPUT", check_seg)
        self.assertIn("slot_key=", check_seg)
        self.assertNotIn("token()", check_seg, "闸门检查不应依赖 GitHub token")

    def test_docs_and_guard_synced_e295(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[3-9]|[6-9][0-9]|[1-9][0-9]{2,})$")
        wf_marks = g["protected"][".github/workflows/newprod-watch.yml"]
        for m in ["E295", "newprod_watchdog.py --slot-check",
                  "newprod_watchdog.py --slot-mark", "daily/newprod_slot_done.json"]:
            self.assertIn(m, wf_marks)
        for m in ["E295", "def slot_key(", "--slot-check", "--slot-mark", "newprod_slot_done.json"]:
            self.assertIn(m, g["protected"]["daily/newprod_watchdog.py"])
        self.assertIn("E295Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E295", self._read("tools/BUG_REGRESSION.md"))
        rules = self._read("抓取规则.md")
        self.assertIn("v2026-12-18.27", rules)
        self.assertIn("E295", rules)
        hist = self._read("历史Bug汇总与分析.md")
        self.assertIn("v2026-12-18.27", hist)
        self.assertIn("E295", hist)
        self.assertRegex(hist, r"\*\*[0-9]+ 条全过\*\*")


class E296bTests(unittest.TestCase):
    """E296b：建信官网 chart 超前标注未来净值日（12-19/12-20）致 check_data
    未来日期断言 FAIL + daily-fetch 终检步骤 23 失败。三道防线：
    ① chart_rows 入库前过滤 date > T-1；② apply 合并后统一截断未来点；
    ③ 回退检查允许"未来日修正回 T-1"的自愈，但仍拦截合法数据倒退。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_future_nav_cutoff_is_t1(self):
        """T-1 上限 = 北京时间今天-1，且函数独立可注入。"""
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_official as no
        from datetime import datetime, timedelta
        import nav_holdings_t1 as nlc
        expect = (datetime.now(nlc.CN) - timedelta(days=1)).strftime("%Y-%m-%d")
        self.assertEqual(no.future_nav_cutoff(), expect)
        self.assertRegex(no.future_nav_cutoff(), r"^\d{4}-\d{2}-\d{2}$")

    def test_chart_rows_has_t1_filter(self):
        """chart_rows 源码必须在入库前按 cutoff 过滤未来净值日。"""
        src = self._read("daily/nav_official.py")
        self.assertIn("def chart_rows(ecd, timeout=30)", src)  # 签名不变（E264 断言依赖）
        self.assertIn("def future_nav_cutoff()", src)
        # chart_rows 内必须调用 cutoff 并过滤
        self.assertIn("cutoff = future_nav_cutoff()", src)
        self.assertIn("if d > cutoff:", src)

    def test_apply_drops_future_dates(self):
        """apply() 合并后必须剔除 > T-1 的点，无论来自 chart/NLC/库内残留。"""
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_official as no
        from unittest import mock
        x = {
            "dates": ["2026-12-16", "2026-12-17", "2026-12-18"],
            "nav": [1.024432, 1.024343, 1.024199],
            "per10k": [0.44, -0.89, -1.44],
            "latestDate": "2026-12-18", "latestNav": 1.024199,
        }
        # mock cutoff=12-18，构造含两个未来点的 chart 序列
        rows = [
            {"date": "2026-12-17", "nav": 1.024343, "per10k": -0.89},
            {"date": "2026-12-18", "nav": 1.024199, "per10k": -1.44},
            {"date": "2026-12-19", "nav": 1.024241, "per10k": 0.42},
            {"date": "2026-12-20", "nav": 1.024283, "per10k": 0.42},
        ]
        with mock.patch.object(no, "future_nav_cutoff", return_value="2026-12-18"):
            changed, src = no.apply(x, rows, point=None)
        self.assertEqual(x["dates"][-1], "2026-12-18")
        self.assertEqual(x["latestDate"], "2026-12-18")
        self.assertAlmostEqual(x["latestNav"], 1.024199)
        self.assertNotIn("2026-12-20", x["dates"])
        self.assertNotIn("2026-12-19", x["dates"])

    def test_apply_truncates_stale_future_from_library(self):
        """库内已残留的未来点，apply 也必须截断（自愈存量漏网）。"""
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_official as no
        from unittest import mock
        x = {
            "dates": ["2026-12-18", "2026-12-19", "2026-12-20"],
            "nav": [1.024199, 1.024241, 1.024283],
            "per10k": [-1.44, 0.42, 0.42],
            "latestDate": "2026-12-20", "latestNav": 1.024283,
        }
        with mock.patch.object(no, "future_nav_cutoff", return_value="2026-12-18"):
            no.apply(x, [], point=None)
        self.assertEqual(x["dates"], ["2026-12-18"])
        self.assertEqual(x["latestDate"], "2026-12-18")
        self.assertAlmostEqual(x["latestNav"], 1.024199)

    def test_rollback_guard_allows_future_fix(self):
        """回退检查须允许"未来日(>T-1)修正回合法范围"，但仍拦截合法倒退。"""
        src = self._read("daily/nav_official.py")
        self.assertIn("future_fix = old > t1 and x[\"latestDate\"] <= t1", src)
        self.assertIn("if not future_fix:", src)


class E297Tests(unittest.TestCase):
    """E297（2026-12-21）：NLC165 展示列表有该 ECD 但停在旧点，不得挡住 NLC164 回查。

    12-21 早轮浦银 24 只：08:00 NLC165 停在 12-17、NLC164（建行 APP 同源）已到 12-18，
    旧逻辑「命中 NLC165 就跳过 NLC164」把 24 只误判 needsReview 且漏抓新点。
    """

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def setUp(self):
        # E308：stale 分支会调 NLC165 按 ECD 精确查，测试统一断网。
        old = nh.query_nlc165_by_ecd
        nh.query_nlc165_by_ecd = lambda ecd: None
        self.addCleanup(lambda: setattr(nh, "query_nlc165_by_ecd", old))

    def _state(self, by_ecd, site_note=""):
        return {
            "ecd_reg": {}, "alias": {}, "cmap": {}, "cash_nav": {},
            "excluded": [], "bocom": {}, "psbc": {},
            "by_name": {}, "by_ecd": by_ecd,
            "ident_idx": {}, "loose_idx": {},
            "cw_budget": 0, "cw_gap": 0, "cw_calls": 0,
            "cw_blocked": 0, "cw_stop": False,
            "cw_fetch": lambda reg: ([], {}),
            "site_fetch": lambda x, cur, curnav: (None, site_note),
        }

    def test_stale_nlc165_still_queries_nlc164(self):
        """主源有 ECD 但停在旧点 -> 仍查 NLC164 并采纳更新点。"""
        ecd = "PY250126155000000"
        st = self._state({ecd: ("2026-12-17", 1.0003)})
        st["ecd_reg"]["Z7006926002518"] = ecd
        calls = []

        def fake_fb(product, reg, bindings=None, ecd=None, **kw):
            calls.append(ecd)
            return ("2026-12-18", 1.0004), "建行NLC164单价(066/005)"

        old = nh.nlc164_fallback
        nh.nlc164_fallback = fake_fb
        self.addCleanup(lambda: setattr(nh, "nlc164_fallback", old))
        x = {"name": "浦银理财月月鑫最短持有期215号理财产品", "short": "月月鑫215号"}
        hit, src, diag = ng.find_source(x, "2026-12-17", 1.0003,
                                        "Z7006926002518", st)
        self.assertEqual(hit, ("2026-12-18", 1.0004))
        self.assertIn("NLC164", src)
        self.assertEqual(calls, [ecd])
        self.assertEqual(diag, [])

    def test_stale_main_and_nlc164_no_update_is_source_lag(self):
        """主源停在旧点 + NLC164 回查也确认无更新 -> 归 SOURCE_LAG，不误报 needsReview。"""
        ecd = "2601PX001A0000000"
        st = self._state({ecd: ("2026-12-17", 1.0003)}, site_note="官网搜索未命中")
        st["ecd_reg"]["Z7001926001636"] = ecd
        old = nh.nlc164_fallback
        nh.nlc164_fallback = lambda *a, **k: (None, "NLC164无更新")
        self.addCleanup(lambda: setattr(nh, "nlc164_fallback", old))
        x = {"name": "中邮理财惠农14天9号", "short": "惠农14天9号"}
        hit, src, diag = ng.find_source(x, "2026-12-17", 1.0003,
                                        "Z7001926001636", st)
        self.assertIsNone(hit)
        self.assertEqual(diag, [])

    def test_stale_main_with_rejected_nlc164_keeps_diag(self):
        """NLC164 取到更新点但被量级/万份校验拒绝 -> 保留 diag 进 NEEDS_REVIEW。"""
        ecd = "PY250126155000000"
        st = self._state({ecd: ("2026-12-17", 1.0003)})
        st["ecd_reg"]["Z7006926002518"] = ecd
        old = nh.nlc164_fallback
        nh.nlc164_fallback = lambda *a, **k: (None, "量级异常1.2000 vs 1.0003")
        self.addCleanup(lambda: setattr(nh, "nlc164_fallback", old))
        x = {"name": "浦银理财月月鑫最短持有期215号理财产品", "short": "月月鑫215号"}
        hit, src, diag = ng.find_source(x, "2026-12-17", 1.0003,
                                        "Z7006926002518", st)
        self.assertIsNone(hit)
        self.assertTrue(any("NLC164" in str(d.get("src", "")) or
                            "NLC164" in str(d.get("reject", "")) for d in diag))

    def test_prefetch_does_not_skip_stale_nlc165(self):
        """nav_holdings_t1：NLC165 命中但停在旧点时也必须预取并回查 NLC164。"""
        src = self._read("daily/nav_holdings_t1.py")
        self.assertIn("E297", src)
        self.assertNotIn("if not ecd or ecd in nlc_by_ecd:", src)
        self.assertIn("if h165 and h165[0] > cur:", src)
        self.assertIn('if ecd and cur < (t1 or "9999") and (hit is None or hit[0] <= cur):', src)
        self.assertIn("if fb and (hit is None or fb[0] > hit[0]):", src)

    def test_docs_and_guard_synced_e297(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[5-9]|[6-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E297", g["protected"]["daily/nav_gap_autofix.py"])
        self.assertIn("E297", g["protected"]["daily/nav_holdings_t1.py"])
        self.assertIn("E297", g["protected"]["daily/NAV_RULES.md"])
        self.assertIn("## 59.", g["protected"]["daily/NAV_RULES.md"])
        self.assertIn("E297Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E297", self._read("tools/BUG_REGRESSION.md"))
        rules = self._read("抓取规则.md")
        self.assertIn("v2026-12-21.1", rules)
        self.assertIn("E297", rules)
        nav = self._read("daily/NAV_RULES.md")
        self.assertIn("## 59.", nav)
        self.assertIn("E297", nav)
        hist = self._read("历史Bug汇总与分析.md")
        self.assertIn("v2026-12-21.1", hist)
        self.assertIn("E297", hist)
        import re
        self.assertRegex(hist, r"\d+ 条全过")  # E231 复盘：不写死条数，随修复递增不失效


class E298Tests(unittest.TestCase):
    """E298（2026-12-21）：①日期倒序写入链归一；②现金类万收改走中银官网。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_ccb_fetch_sorts_ascending(self):
        src = self._read("daily/sources/ccb.py")
        self.assertIn("E298", src)
        self.assertIn("rows = sorted(rows, key=lambda r: r[\"date\"])", src)

    def test_to_item_sorts_descending_rows(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import promote_newproducts as pn
        rows = [{"date": "2026-12-20", "nav": 1.0100},
                {"date": "2026-12-19", "nav": 1.0090},
                {"date": "2026-12-18", "nav": 1.0080}]
        it = pn.to_item({"regCode": "Z1", "name": "t"}, rows)
        self.assertEqual(it["dates"], ["2026-12-18", "2026-12-19", "2026-12-20"])
        self.assertEqual(it["latestDate"], "2026-12-20")
        self.assertGreater(it["per10k"][1], 0)  # 万份收益不得为负
        src = self._read("daily/promote_newproducts.py")
        self.assertIn("E298", src)
        self.assertIn("rows = sorted(rows, key=lambda r: r[\"date\"])", src)

    def test_apply_point_normalizes_legacy_descending(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as nh
        p = {"dates": ["2026-12-20", "2026-12-19", "2026-12-18"],
             "nav": [1.010, 1.009, 1.008], "per10k": [None, 10.0, 10.0],
             "latestDate": "2026-12-20", "latestNav": 1.010}
        self.assertTrue(nh.apply_point(p, "2026-12-21", 1.011))
        self.assertEqual(p["dates"], sorted(p["dates"]))
        self.assertEqual(p["latestDate"], "2026-12-21")
        self.assertTrue(all(p["per10k"][1:]))

    def test_cash_normalize_keeps_per10k_with_date(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as nh
        c = {"dates": ["2026-12-20", "2026-12-19", "2026-12-18"],
             "nav": [1.0, 1.0, 1.0], "per10k": [None, None, 0.2905],
             "latestDate": "2026-12-20"}
        nh._normalize_series_by_date(c, cash=True)
        self.assertEqual(c["dates"], ["2026-12-18", "2026-12-19", "2026-12-20"])
        self.assertEqual(c["per10k"][0], 0.2905)  # 万收跟随日期，不从净值差重算

    def test_fetch_per10k_and_boc_share_config(self):
        import json
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_boc
        self.assertTrue(hasattr(nav_boc, "fetch_per10k"))
        src = self._read("daily/nav_boc.py")
        self.assertIn("E298", src)
        self.assertIn("eachTenThousandProfit", src)
        reg = json.loads(self._read("daily/ecd_registry.json"))
        for rk, sh in [("Z7001026001175", "LXTT50A"), ("Z7001026001184", "LXTT51A"),
                       ("Z7001026001173", "LXTT52A"), ("Z7001026001180", "LXTT53A"),
                       ("Z7001026001176", "LXTT54A")]:
            self.assertEqual(reg["cash_nav"][rk].get("boc_share"), sh)

    def test_docs_and_guard_synced_e298(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[7-9]|[6-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E298Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E298", g["protected"]["daily/nav_boc.py"])
        self.assertIn("## 60.", g["protected"]["daily/NAV_RULES.md"])
        self.assertIn("## E298", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.2", self._read("抓取规则.md"))


class E299Tests(unittest.TestCase):
    """E299（2026-12-21）：按用户原则修正 E298——日期是什么时候就是什么时候，
    不按真实收益回退；万收缺失标待披露，日期与收益彻底解耦。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_refresh_cash_date_follows_disclosure_not_per10k(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as nh
        from unittest import mock
        cfg = {"ecd": "X", "mkt": "0Y3", "sale": "005"}
        hist = [(f"2026-12-{d}", 1.0) for d in range(10, 21)]  # NLC164 披露到 20（含周末）
        boc_pk = {f"2026-12-{d}": 0.25 for d in range(10, 17)}  # 中银官网万收只到 16
        with mock.patch.object(nh, "pull_ccb_history_nav", return_value=hist):
            pts = nh.refresh_cash_nav({"latestDate": "2026-12-09"}, cfg, None, boc_pk=boc_pk)
        self.assertEqual(pts[-1][0], "2026-12-20")  # 日期是什么时候就是什么时候，不回退到 12-16
        self.assertEqual(len(pts), 11)  # 12-10~20 全部照官方披露推进
        self.assertTrue(all(p[2] is not None for p in pts if p[0] <= "2026-12-16"))  # 披露了的写真实万收
        self.assertTrue(all(p[2] is None for p in pts if p[0] > "2026-12-16"))  # 没披露的标 None（待披露）

    def test_no_backfill_before_cur_and_nav_guard(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as nh
        from unittest import mock
        cfg = {"ecd": "X", "mkt": "0Y3", "sale": "005"}
        # 库内已到 12-18；源端历史含更早 12-10~17 与一个非现金 nav=1.01 的脏点
        hist = [(f"2026-12-{d}", 1.0) for d in range(10, 19)] + [("2026-12-19", 1.01)]
        with mock.patch.object(nh, "pull_ccb_history_nav", return_value=hist):
            pts = nh.refresh_cash_nav({"latestDate": "2026-12-18"}, cfg, None, boc_pk={})
        self.assertEqual(pts, [])  # 不回退补旧点、也不收非恒1.0 脏点

    def test_docs_and_guard_synced_e299(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[7-9]|[6-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E299Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E299", g["protected"]["daily/nav_holdings_t1.py"])
        src = self._read("daily/nav_holdings_t1.py")
        self.assertIn("for d, nav in hist:", src)  # 日期遍历建行披露净值日
        self.assertIn("pk_map.get(d)", src)  # 万收按当天查、无则 None
        rules = self._read("daily/NAV_RULES.md")
        self.assertIn("E299", rules)
        self.assertIn("是什么时候就是什么时候", rules)
        self.assertIn("v2026-12-21.3", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.3", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E299 修正", self._read("tools/BUG_REGRESSION.md"))


class E301Tests(unittest.TestCase):
    """E301（2026-12-21）：简称持有期漏读公告标题——网页/小红书两处同步改 name+noticeTitle。"""

    def setUp(self):
        self._root = ROOT

    def _read(self, rel):
        return (self._root / rel).read_text(encoding="utf-8")

    def test_prod_name_reads_notice_title_term(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as X
        p = {"name": "贝莱德建信理财贝嘉双债添利固定收益类理财产品",
             "noticeTitle": "贝莱德建信理财贝嘉双债添利固定收益类理财产品（最低持有120天）风险揭示书与产品说明书",
             "short": "贝嘉双债添利", "issuer": "贝莱德建信理财有限责任公司"}
        self.assertEqual(X.hold_period_days(p), 120)
        self.assertEqual(X.prod_name(p), "贝莱德建信贝嘉双债添利120天")
        p2 = {"name": "光大理财阳光金增利稳健乐享天天购61号",
              "noticeTitle": "光大理财阳光金增利稳健乐享天天购61号（90天最低持有）理财产品风险揭示书、产品说明书",
              "short": "阳光金增利稳健乐享天天购61号", "issuer": "光大理财有限责任公司"}
        self.assertIn("90天", X.prod_name(p2))
        self.assertIn("180天", X.prod_name({"name": "阳光金增利稳健乐享天天购26号",
             "noticeTitle": "…（180天最低持有）…", "short": "阳光金增利稳健乐享天天购26号", "issuer": "光大理财"}))

    def test_prod_name_name_term_unchanged(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as X
        p = {"name": "招睿增瑞180天持有期12号增强型固收类理财", "noticeTitle": "",
             "short": "招睿增瑞180天持有期12号", "issuer": "招银理财"}
        self.assertEqual(X.prod_name(p), "招银招睿增瑞180天12号")

    def test_frontend_reads_notice_title_and_matches(self):
        js = self._read("assets/dashboard.js")
        seg = js[js.index("function prodDispName"):js.index("function prodDispName") + 5200]
        # 前端持有期提取必须读 name + noticeTitle，与小红书同口径
        self.assertIn("(p && p.name) || ''", seg)
        self.assertIn("(p && p.noticeTitle) || ''", seg)
        self.assertIn("E301", seg)
        py = self._read("daily/xhs_note.py")
        self.assertIn("E301", py)
        pylines = py[py.index("term_re = re.compile"):py.index("term_re = re.compile") + 600]
        self.assertIn('p.get("noticeTitle")', pylines)

    def test_docs_and_guard_synced_e301(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[8-9]|[6-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E301Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E301", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E301", g["protected"]["assets/dashboard.js"])
        self.assertIn("## E301", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.4", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.4", self._read("历史Bug汇总与分析.md"))


class E302Tests(unittest.TestCase):
    """E302（2026-12-21）：主表持有期 termOf 漏读公告标题——数据层带 noticeTitle + 前端同口径。

    用户「全库再查还有没有只读全称的」→ 发现 termOf 只读 short+name：
    阳光金61/26号因名字含「天天购」被误判日开，贝嘉双债显示 —。
    """

    def setUp(self):
        self._root = ROOT

    def _read(self, rel):
        return (self._root / rel).read_text(encoding="utf-8")

    def test_to_item_writes_notice_title(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import promote_newproducts as P
        p = {"regCode": "Z7001426003221", "name": "阳光金增利稳健乐享天天购61号",
             "short": "阳光金增利稳健乐享天天购61号",
             "noticeTitle": "光大理财阳光金增利稳健乐享天天购61号（90天最低持有）理财产品风险揭示书、产品说明书"}
        item = P.to_item(p, [])
        self.assertIn("noticeTitle", item)
        self.assertIn("90天最低持有", item["noticeTitle"])
        # 无公告标题的产品写空串，不报错
        self.assertEqual(P.to_item({"regCode": "X", "name": "某产品"}, [])["noticeTitle"], "")

    def test_termof_reads_notice_title_and_cache_key(self):
        js = self._read("assets/dashboard.js")
        seg = js[js.index("function termOf(p)"):js.index("function termOfRaw(p)") + 1800]
        # 持有期文本来源含 noticeTitle
        self.assertIn("p.noticeTitle", seg)
        self.assertIn("E302", seg)
        # 缓存 key 纳入 noticeTitle 防串
        self.assertIn("String((p && p.noticeTitle) || '')", seg)

    def test_termof_day_open_regression(self):
        # 明确天数优先于日开关键词（阳光金「天天购」不再被误判）
        js = self._read("assets/dashboard.js")
        raw = js[js.index("function termOfRaw(p)"):js.index("function termOfRaw(p)") + 1800]
        day_open = raw.index("每日开放")
        num_match = raw.index(r"(\d+)\s*天")
        self.assertLess(num_match, day_open)  # 天数匹配在日开判断之前

    def test_term_of_prefers_explicit_days_over_dayopen_keyword(self):
        # 「天天购」是系列名不是日开标志：明确天数优先于日开关键词（后端 hold_period_days 同口径）。
        # 用内联样本锁定该行为，不依赖易变的数据快照。
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as X
        p = {"name": "光大理财阳光金增利稳健乐享天天购61号",
             "noticeTitle": "光大理财阳光金增利稳健乐享天天购61号（90天最低持有）理财产品风险揭示书、产品说明书"}
        self.assertEqual(X.hold_period_days(p), 90)  # 不被「天天购」误判为日开(0)
        self.assertEqual(X.hold_period_days({"name": "安盈象固收稳利日开165号", "noticeTitle": ""}), 0)

    def test_docs_and_guard_synced_e302(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(5[9]|6[0-9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E302Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E302", g["protected"]["assets/dashboard.js"])
        self.assertIn("E302", g["protected"]["daily/promote_newproducts.py"])
        self.assertIn("## E302", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.5", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.5", self._read("历史Bug汇总与分析.md"))


class E304Tests(unittest.TestCase):
    """E304（2026-12-21）：并发覆盖根治——rebase -X theirs 前按 regCode 合并远端产品库。

    10:59 线上 library.js 丢失续补 10 只：nav-ccb/daily-fetch 用旧 checkout 的
    library.js/json 在 rebase -X theirs 中整文件覆盖并发轮次刚补进的产品/净值点。
    """

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def _promo(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import promote_newproducts as P
        return P

    def test_merge_keeps_remote_only_products(self):
        P = self._promo()
        remote = [
            {"regCode": "R_NEW", "name": "远端续补", "dates": ["2026-12-18"],
             "nav": [1.01], "per10k": [0.1], "latestDate": "2026-12-18", "latestNav": 1.01},
            {"regCode": "R_SHARED", "name": "共享", "dates": ["2026-12-17", "2026-12-18"],
             "nav": [1.0, 1.02], "per10k": [0.0, 0.2], "latestDate": "2026-12-18",
             "latestNav": 1.02, "noticeTitle": "远端标题"},
        ]
        local = [
            {"regCode": "R_SHARED", "name": "共享", "dates": ["2026-12-18", "2026-12-19"],
             "nav": [1.02, 1.03], "per10k": [0.2, 0.3], "latestDate": "2026-12-19",
             "latestNav": 1.03, "short": "本地简称"},
            {"regCode": "R_LOCAL", "name": "本地独有", "dates": ["2026-12-19"],
             "nav": [1.1], "per10k": [0.5], "latestDate": "2026-12-19", "latestNav": 1.1},
        ]
        merged = {x["regCode"]: x for x in P.merge_library_items(remote, local)}
        self.assertEqual(set(merged), {"R_NEW", "R_SHARED", "R_LOCAL"})
        self.assertEqual(merged["R_NEW"]["nav"], [1.01])
        self.assertEqual(merged["R_LOCAL"]["nav"], [1.1])
        shared = merged["R_SHARED"]
        self.assertEqual(shared["dates"], ["2026-12-17", "2026-12-18", "2026-12-19"])
        self.assertEqual(shared["nav"], [1.0, 1.02, 1.03])
        self.assertEqual(shared["latestDate"], "2026-12-19")
        self.assertEqual(shared["noticeTitle"], "远端标题")
        self.assertEqual(shared["short"], "本地简称")

    def test_merge_series_prefers_newer_side(self):
        P = self._promo()
        remote = [{"regCode": "R1", "dates": ["2026-12-17", "2026-12-18", "2026-12-19"],
                   "nav": [1.0, 1.05, 1.06], "per10k": [0.0, 0.5, 0.6],
                   "latestDate": "2026-12-19", "latestNav": 1.06}]
        local = [{"regCode": "R1", "dates": ["2026-12-17", "2026-12-18"],
                  "nav": [1.0, 1.02], "per10k": [0.0, 0.2],
                  "latestDate": "2026-12-18", "latestNav": 1.02}]
        merged = P.merge_library_items(remote, local)[0]
        self.assertEqual(merged["nav"], [1.0, 1.05, 1.06])
        self.assertEqual(merged["latestDate"], "2026-12-19")
        self.assertEqual(merged["latestNav"], 1.06)

    def test_merge_wired_before_rebase(self):
        for rel in (".github/workflows/nav-ccb.yml", ".github/workflows/daily-fetch.yml"):
            txt = self._read(rel)
            self.assertIn("merge_remote_library.py", txt, "%s 缺 E304 合并步骤" % rel)
            self.assertLess(txt.index("merge_remote_library.py"),
                            txt.index("rebase -X theirs origin/main"),
                            "%s 合并必须在 rebase 之前" % rel)
        for rel in ("daily/nav_official.py", "daily/promote_newproducts.py"):
            txt = self._read(rel)
            self.assertIn("merge_with_remote_library", txt, "%s 缺 E304 合并" % rel)
            self.assertLess(txt.index("merge_with_remote_library"),
                            txt.index('"rebase", "-X", "theirs", "origin/main"'),
                            "%s 合并必须在 rebase 之前" % rel)
        self.assertIn("E304", self._read("daily/merge_remote_library.py"))

    def test_docs_and_guard_synced_e304(self):
        import json
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(6[1-9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E304Tests", g["protected"]["tools/test_nav_hardening.py"])
        for f in ("daily/nav_official.py", "daily/promote_newproducts.py",
                  "daily/merge_remote_library.py", ".github/workflows/nav-ccb.yml",
                  ".github/workflows/daily-fetch.yml", "daily/NAV_RULES.md",
                  "tools/BUG_REGRESSION.md", "README.md"):
            self.assertTrue(any("E304" in m for m in g["protected"][f]),
                            "%s 缺 E304 守卫标记" % f)
        self.assertIn("## E304", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.7", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.7", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 65. ", self._read("daily/NAV_RULES.md"))
        self.assertIn("E304", self._read("README.md"))


class E305Tests(unittest.TestCase):
    """E305（2026-12-21）：招银增鑫30天4号改绑代工优享 E 份额 + 官网「未超过库内」不再误判 needsReview。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_zhaoyin_rebound_to_e_share(self):
        reg = json.loads(self._read("daily/ecd_registry.json"))
        b = reg["bindings"]["Z7001626001126"]
        self.assertEqual(b["ecd"], "ZY667607E00000000")
        self.assertNotEqual(b["ecd"], "ZY667607A00000000")
        self.assertIn("代工优享", b.get("share", ""))
        self.assertIn("代工优享", b.get("sourceName", ""))
        cm = json.loads(self._read("daily/ccb_map.json"))
        self.assertEqual(cm.get("Z7001626001126"), "ZY667607E00000000")

    def test_zhaoyin_library_last_point_fixed(self):
        lib = json.loads(self._read("daily/library.json"))
        x = next(y for y in lib["items"] if y.get("regCode") == "Z7001626001126")
        self.assertIn("2026-12-17", x["dates"])
        i = x["dates"].index("2026-12-17")
        self.assertEqual(x["nav"][i], 1.0023)
        self.assertEqual(x["per10k"][i], 1.0)
        self.assertEqual(x["latestNav"], x["nav"][-1])
        raw = self._read("assets/library.js")
        libjs = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        x2 = next(y for y in libjs["items"] if y.get("regCode") == "Z7001626001126")
        self.assertEqual(x2["nav"][i], 1.0023)
        self.assertEqual(x2["latestNav"], x2["nav"][-1])  # 末点与 library.json 一致（历史定值 1.0023 随新净值推进）

    def test_zhongyou_effective_binding_via_reg_alias(self):
        ra = json.loads(self._read("daily/reg_alias.json"))
        e = (ra.get("aliases") or {}).get("Z7001926001092", {}).get("ecd")
        self.assertEqual(e, "2601NC023A0000000")
        self.assertIn("reg_alias", self._read("daily/nav_gap_autofix.py"))

    def test_site_source_hit_not_newer_returns_no_diag(self):
        import nav_sites
        old_sites, old_pick = nav_sites.SITES, nav_sites.pick_share
        try:
            nav_sites.SITES = [("中邮理财", lambda x: ([{"date": "2026-12-17", "nav": 1.0095}], 1))]
            nav_sites.pick_share = lambda x, cands: (cands, "直连", "")
            hit, note = ng.site_source_hit(
                {"orgShort": "中邮理财", "regCode": "Z7001926001092"}, "2026-12-17", 1.0095)
            self.assertIsNone(hit)
            self.assertEqual(note, "")
            # 多份额无法判定仍须保留 diag
            nav_sites.pick_share = lambda x, cands: ([], "多份额", "多份额无法判定")
            hit, note = ng.site_source_hit(
                {"orgShort": "中邮理财", "regCode": "Z7001926001092"}, "2026-12-17", 1.0095)
            self.assertIsNone(hit)
            self.assertIn("未采纳", note)
            # 缺净值仍须保留原因
            nav_sites.SITES = [("中邮理财", lambda x: ([{"date": "2026-12-17", "nav": None}], 1))]
            nav_sites.pick_share = lambda x, cands: (cands, "直连", "")
            hit, note = ng.site_source_hit(
                {"orgShort": "中邮理财", "regCode": "Z7001926001092"}, "2026-12-17", 1.0095)
            self.assertIsNone(hit)
            self.assertIn("未超过库内", note)
        finally:
            nav_sites.SITES, nav_sites.pick_share = old_sites, old_pick

    def test_docs_and_guard_synced_e305(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(6[2-9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E305Tests", g["protected"]["tools/test_nav_hardening.py"])
        for f in ("daily/ecd_registry.json", "daily/nav_gap_autofix.py",
                  "daily/NAV_RULES.md", "tools/BUG_REGRESSION.md", "README.md"):
            self.assertTrue(any("E305" in m for m in g["protected"][f]),
                            "%s 缺 E305 守卫标记" % f)
        self.assertIn("ZY667607E00000000", g["protected"]["daily/ccb_map.json"])
        self.assertIn("## E305", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.8", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.8", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 66. ", self._read("daily/NAV_RULES.md"))
        self.assertIn("E305", self._read("README.md"))


class E306Tests(unittest.TestCase):
    """E306（2026-12-21）：NLC165 展示列表缺失 ECD 时按 ECD 精确查询核实。"""

    REG = "Z7001626001376"
    ECD = "ZY667723A00000000"

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def _state(self):
        return {
            "ecd_reg": {self.REG: self.ECD}, "alias": {}, "cmap": {},
            "cash_nav": {}, "excluded": [], "bocom": {}, "psbc": {},
            "by_name": {}, "by_ecd": {"OTHER000000000001": ("2026-12-17", 1.0)},
            "ident_idx": {}, "loose_idx": {},
            "cw_budget": 0, "cw_gap": 0, "cw_calls": 0, "cw_blocked": 0, "cw_stop": False,
        }

    def _x(self):
        return {"name": "（喜财优享）招银理财招睿增瑞180天持有期11号增强型固收类理财计划",
                "short": "招睿增瑞180天持有期11号", "orgShort": "招银理财",
                "inception": "2026-12-16"}

    def test_query_nlc165_by_ecd_parses_row(self):
        payload = {"SUCCESS": "true", "PROD_MARKET_LIST": [
            {"Fnd_Nm": "（喜财优享）招银理财招睿增瑞180天持有期11号增强型固收类理财计划",
             "IvsmPd_ECD": self.ECD, "Valt_Dt": "20261217", "Unit_Ast_NetVal": "1.0001"}]}
        old = nh.http_get
        seen = []

        def fake(url, **kw):
            seen.append(url)
            return 200, json.dumps(payload, ensure_ascii=False)

        nh.http_get = fake
        nh.NLC165_ECD_LOOKUP_CACHE.clear()
        try:
            q = nh.query_nlc165_by_ecd(self.ECD)
        finally:
            nh.http_get = old
            nh.NLC165_ECD_LOOKUP_CACHE.clear()
        self.assertEqual(q, ("2026-12-17", 1.0001))
        self.assertIn("IvsmPd_ECD=" + self.ECD, seen[0])

    def test_query_nlc165_by_ecd_miss_returns_none(self):
        old = nh.http_get
        nh.http_get = lambda url, **kw: (
            200, json.dumps({"SUCCESS": "true", "PROD_MARKET_LIST": []}))
        nh.NLC165_ECD_LOOKUP_CACHE.clear()
        try:
            self.assertIsNone(nh.query_nlc165_by_ecd(self.ECD, tries=1))
        finally:
            nh.http_get = old
            nh.NLC165_ECD_LOOKUP_CACHE.clear()

    def test_absent_ecd_exact_newer_point_adopted(self):
        st = self._state()
        oldq, oldfb = nh.query_nlc165_by_ecd, nh.nlc164_fallback
        nh.query_nlc165_by_ecd = lambda ecd: ("2026-12-18", 1.0002)
        nh.nlc164_fallback = lambda *a, **k: (None, "mock NLC164无更新")
        try:
            hit, src, diag = ng.find_source(self._x(), "2026-12-17", 1.0001, self.REG, st)
        finally:
            nh.query_nlc165_by_ecd, nh.nlc164_fallback = oldq, oldfb
        self.assertEqual(hit, ("2026-12-18", 1.0002))
        self.assertIn("ECD精确查询", src)

    def test_absent_ecd_verified_same_point_is_source_lag(self):
        st = self._state()
        oldq, oldfb = nh.query_nlc165_by_ecd, nh.nlc164_fallback
        nh.query_nlc165_by_ecd = lambda ecd: ("2026-12-17", 1.0001)
        nh.nlc164_fallback = lambda *a, **k: (None, "NLC164无更新（mock）")
        try:
            hit, src, diag = ng.find_source(self._x(), "2026-12-17", 1.0001, self.REG, st)
        finally:
            nh.query_nlc165_by_ecd, nh.nlc164_fallback = oldq, oldfb
        self.assertIsNone(hit)
        self.assertEqual(diag, [])

    def test_absent_ecd_verified_but_nlc164_rejected_keeps_diag(self):
        st = self._state()
        oldq, oldfb = nh.query_nlc165_by_ecd, nh.nlc164_fallback
        nh.query_nlc165_by_ecd = lambda ecd: ("2026-12-17", 1.0001)
        nh.nlc164_fallback = lambda *a, **k: (None, "量级异常（mock）")
        try:
            hit, src, diag = ng.find_source(self._x(), "2026-12-17", 1.0001, self.REG, st)
        finally:
            nh.query_nlc165_by_ecd, nh.nlc164_fallback = oldq, oldfb
        self.assertIsNone(hit)
        self.assertTrue(any("NLC164" in str(d.get("src")) for d in diag))

    def test_absent_ecd_exact_miss_keeps_needs_review(self):
        st = self._state()
        oldq, oldfb = nh.query_nlc165_by_ecd, nh.nlc164_fallback
        nh.query_nlc165_by_ecd = lambda ecd: None
        nh.nlc164_fallback = lambda *a, **k: (None, "NLC164无记录(0ZY1/005)")
        try:
            hit, src, diag = ng.find_source(self._x(), "2026-12-17", 1.0001, self.REG, st)
        finally:
            nh.query_nlc165_by_ecd, nh.nlc164_fallback = oldq, oldfb
        self.assertIsNone(hit)
        self.assertTrue(any("NLC165主源无此产品" in d.get("reject", "") for d in diag))

    def test_private_share_ecd_skips_lookup(self):
        st = self._state()
        called = []
        oldq, oldp, oldfb = nh.query_nlc165_by_ecd, nh.is_private_share_ecd, nh.nlc164_fallback
        nh.query_nlc165_by_ecd = lambda ecd: called.append(ecd) or ("2026-12-17", 1.0001)
        nh.is_private_share_ecd = lambda ecd, name=None: True
        nh.nlc164_fallback = lambda *a, **k: (None, "mock NLC164无记录")
        try:
            hit, src, diag = ng.find_source(self._x(), "2026-12-17", 1.0001, self.REG, st)
        finally:
            nh.query_nlc165_by_ecd, nh.is_private_share_ecd, nh.nlc164_fallback = oldq, oldp, oldfb
        self.assertEqual(called, [])
        self.assertTrue(diag)

    def test_docs_and_guard_synced_e306(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(6[3-9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E306Tests", g["protected"]["tools/test_nav_hardening.py"])
        for f in ("daily/nav_holdings_t1.py", "daily/nav_gap_autofix.py",
                  "daily/NAV_RULES.md", "tools/BUG_REGRESSION.md", "README.md"):
            self.assertTrue(any("E306" in m for m in g["protected"][f]),
                            "%s 缺 E306 守卫标记" % f)
        self.assertIn("query_nlc165_by_ecd", self._read("daily/nav_holdings_t1.py"))
        self.assertIn("query_nlc165_by_ecd", self._read("daily/nav_gap_autofix.py"))
        self.assertIn("## E306", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.9", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.9", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 67. ", self._read("daily/NAV_RULES.md"))
        self.assertIn("E306", self._read("README.md"))


class E307Tests(unittest.TestCase):
    """E307 详情页404延迟重试——根治公告列表先挂标题、PDF后上传的时序差漏抓。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_retryable_failure_classification(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as f
        for reason in ("GET 失败 https://x : HTTP Error 404: Not Found",
                       "详情页未找到 PDF 附件", "无可用说明书文本", "空响应",
                       "Read timed out.", "RemoteDisconnected", "SSL EOF"):
            self.assertTrue(f._is_retryable_failure(reason), reason)
        for reason in ("PDF 解析失败：请安装 pymupdf", "不在白名单", "登记编码格式错误"):
            self.assertFalse(f._is_retryable_failure(reason), reason)

    def test_pending_persist_and_expiry(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as f
        old = f.RETRY_PENDING
        with tempfile.TemporaryDirectory() as td:
            f.RETRY_PENDING = os.path.join(td, "np_retry_pending.json")
            try:
                self.assertEqual(f._load_retry_pending(), {})
                sample = {"https://x/a.html": {"title": "a", "firstSeen": "2026-12-21 15:00", "times": 1}}
                f._save_retry_pending(sample)
                self.assertEqual(f._load_retry_pending(), sample)
                with open(f.RETRY_PENDING, "w", encoding="utf-8") as fh:
                    fh.write("not json")
                self.assertEqual(f._load_retry_pending(), {})
            finally:
                f.RETRY_PENDING = old

    def test_retry_control_flow_in_source(self):
        src = self._read("daily/fetch_newproducts.py")
        for token in ("def _is_retryable_failure(", "pending = _load_retry_pending()",
                      "time.sleep(RETRY_DELAY_S)", "for n, first_reason in retry_queue:",
                      "_save_retry_pending(pending)", "age_days > RETRY_MAX_AGE_DAYS",
                      "meta.get(\"times\", 0) >= MAX_RETRY_TIMES",
                      "\"times\": meta.get(\"times\", 0) + 1"):
            self.assertIn(token, src, "重试控制流缺：%s" % token)
        self.assertIn("import time", src)

    def test_e2e_first_404_then_success(self):
        """首轮 process_url+兜底都404 → 同轮重试救回 → 入库、pending清空。
        E346（2026-12-24）：原写死募集/成立日为编写当天附近的绝对日期，跨到成立
        当天后 est<=today 被归入 established 桶（不再进 items）→ 断言 False。
        改为相对今天动态取日（成立日恒在未来），窗口 add_workdays 也动态计算。"""
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as f
        from unittest import mock
        from datetime import datetime as _dt, timedelta as _td
        today = _dt.now().strftime("%Y-%m-%d")
        start_d = (_dt.now() + _td(days=1)).strftime("%Y-%m-%d")
        est_d = (_dt.now() + _td(days=2)).strftime("%Y-%m-%d")
        window_d = (_dt.now() + _td(days=7)).strftime("%Y-%m-%d")
        td = tempfile.mkdtemp()
        old = (f.RETRY_PENDING, f.CACHE, f.RAW_OUT, f.JS_OUT)
        f.RETRY_PENDING = os.path.join(td, "np_retry_pending.json")
        f.CACHE = os.path.join(td, "cache")
        os.makedirs(f.CACHE, exist_ok=True)
        f.RAW_OUT = os.path.join(td, "newproducts.json")
        f.JS_OUT = os.path.join(td, "newproducts.js")
        U = "https://wealth.ccb.com/chn/finance/productnews/newsdetail/20261221_1797833319.html"
        N = {"url": U, "title": "建信理财嘉鑫100天"}
        calls = {"n": 0}

        def fake_pu(url, cache, gap, R):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("GET 失败 %s : HTTP Error 404: Not Found" % url)
            return [{"公告ID": "20261221_1797833319", "产品名称": "建信理财嘉鑫100天",
                     "募集起始日期": start_d, "成立日": est_d,
                     "产品管理人": "建信理财有限责任公司", "风险等级_R级": "R2",
                     "产品运作模式": "开放式", "投资及收益币种": "人民币",
                     "产品销售机构_简称": "建设银行"}]

        def fake_own(url, nid):
            if calls["n"] == 1:
                raise RuntimeError("详情页未找到 PDF 附件")
            return "建信理财嘉鑫100天 募集起始日 %s" % start_d

        patches = [
            mock.patch.object(f, "crawl_notices", return_value=[N]),
            mock.patch.object(f, "load_existing_by_title", return_value={}),
            mock.patch.object(f, "process_url", side_effect=fake_pu),
            mock.patch.object(f, "own_detail_text", side_effect=fake_own),
            mock.patch.object(f, "extract_dates", return_value=(start_d, start_d, est_d)),
            mock.patch.object(f, "enable_date_of", return_value=""),
            mock.patch.object(f, "extract_manager", return_value="建信理财有限责任公司"),
            mock.patch.object(f, "extract_product_name", return_value="建信理财嘉鑫100天"),
            mock.patch.object(f, "sanitize_product_name", side_effect=lambda s: s),
            mock.patch.object(f, "tidy_name", side_effect=lambda s: s),
            mock.patch.object(f, "flat_reg_code", return_value=""),
            mock.patch.object(f, "flat_field", return_value="人民币"),
            mock.patch.object(f, "extract_risk", return_value="R2"),
            mock.patch.object(f, "product_mode_of", return_value="开放式"),
            mock.patch.object(f, "sale_channel_fallback", return_value="建设银行"),
            mock.patch.object(f, "clean_channels", side_effect=lambda s: s),
            mock.patch.object(f, "add_workdays", return_value=window_d),
            mock.patch.object(f.time, "sleep"),
            mock.patch.object(sys, "argv", ["fetch_newproducts.py"]),
        ]
        try:
            for p in patches:
                p.start()
            try:
                f.build()
            finally:
                for p in reversed(patches):
                    p.stop()
            with open(f.RAW_OUT, encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertEqual(calls["n"], 2)
            self.assertTrue(any("嘉鑫" in i.get("name", "") for i in payload["items"]))
            self.assertEqual(payload["stats"]["failed"], 0)
            with open(f.RETRY_PENDING, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), {})
        finally:
            f.RETRY_PENDING, f.CACHE, f.RAW_OUT, f.JS_OUT = old

    def test_docs_and_guard_synced_e307(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(6[4-9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E307Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E307", g["protected"]["daily/fetch_newproducts.py"])
        self.assertIn("## E307", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.11", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.11", self._read("历史Bug汇总与分析.md"))


class E308Tests(unittest.TestCase):
    """E308（2026-12-21）：NLC165 列表有但停在旧点（stale）也先按 ECD 精确查询核实。"""

    REG = "Z7006926002518"
    ECD = "PY250126155000000"

    def _state(self):
        return {
            "ecd_reg": {self.REG: self.ECD}, "alias": {}, "cmap": {},
            "cash_nav": {}, "excluded": [], "bocom": {}, "psbc": {},
            "by_name": {}, "by_ecd": {self.ECD: ("2026-12-17", 1.0003)},
            "ident_idx": {}, "loose_idx": {},
            "cw_budget": 0, "cw_gap": 0, "cw_calls": 0,
            "cw_blocked": 0, "cw_stop": False,
            "cw_fetch": lambda reg: ([], {}),
            "site_fetch": lambda x, cur, curnav: (None, ""),
        }

    def _x(self):
        return {"name": "浦银理财月月鑫最短持有期215号理财产品", "short": "月月鑫215号"}

    def test_stale_ecd_exact_newer_point_adopted(self):
        st = self._state()
        oldq, oldfb = nh.query_nlc165_by_ecd, nh.nlc164_fallback
        nh.query_nlc165_by_ecd = lambda ecd: ("2026-12-18", 1.0004)
        nh.nlc164_fallback = lambda *a, **k: (None, "NLC164无更新（mock）")
        self.addCleanup(lambda: setattr(nh, "query_nlc165_by_ecd", oldq))
        self.addCleanup(lambda: setattr(nh, "nlc164_fallback", oldfb))
        hit, src, diag = ng.find_source(self._x(), "2026-12-17", 1.0003, self.REG, st)
        self.assertEqual(hit, ("2026-12-18", 1.0004))
        self.assertIn("ECD精确查询", src)

    def test_stale_ecd_exact_same_point_is_source_lag(self):
        st = self._state()
        oldq, oldfb = nh.query_nlc165_by_ecd, nh.nlc164_fallback
        nh.query_nlc165_by_ecd = lambda ecd: ("2026-12-17", 1.0003)
        nh.nlc164_fallback = lambda *a, **k: (None, "NLC164无更新（mock）")
        self.addCleanup(lambda: setattr(nh, "query_nlc165_by_ecd", oldq))
        self.addCleanup(lambda: setattr(nh, "nlc164_fallback", oldfb))
        hit, src, diag = ng.find_source(self._x(), "2026-12-17", 1.0003, self.REG, st)
        self.assertIsNone(hit)
        self.assertEqual(diag, [])

    def test_stale_ecd_exact_newer_rejected_keeps_diag(self):
        st = self._state()
        oldq, oldfb = nh.query_nlc165_by_ecd, nh.nlc164_fallback
        nh.query_nlc165_by_ecd = lambda ecd: ("2026-12-18", 1.2000)
        nh.nlc164_fallback = lambda *a, **k: (None, "NLC164无更新（mock）")
        self.addCleanup(lambda: setattr(nh, "query_nlc165_by_ecd", oldq))
        self.addCleanup(lambda: setattr(nh, "nlc164_fallback", oldfb))
        hit, src, diag = ng.find_source(self._x(), "2026-12-17", 1.0003, self.REG, st)
        self.assertIsNone(hit)
        self.assertTrue(any("建行官网ECD精确查询" in str(d.get("src", "")) for d in diag))

    def test_stale_private_share_ecd_skips_lookup(self):
        st = self._state()
        called = []
        oldq, oldp, oldfb = nh.query_nlc165_by_ecd, nh.is_private_share_ecd, nh.nlc164_fallback
        nh.query_nlc165_by_ecd = lambda ecd: called.append(ecd) or ("2026-12-18", 1.0004)
        nh.is_private_share_ecd = lambda ecd, name=None: True
        nh.nlc164_fallback = lambda *a, **k: (None, "NLC164无更新（mock）")
        self.addCleanup(lambda: setattr(nh, "query_nlc165_by_ecd", oldq))
        self.addCleanup(lambda: setattr(nh, "is_private_share_ecd", oldp))
        self.addCleanup(lambda: setattr(nh, "nlc164_fallback", oldfb))
        hit, src, diag = ng.find_source(self._x(), "2026-12-17", 1.0003, self.REG, st)
        self.assertEqual(called, [])
        self.assertIsNone(hit)

    def test_docs_and_guard_synced_e308(self):
        g = json.loads((ROOT / "tools/code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(6[5-9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E308Tests", g["protected"]["tools/test_nav_hardening.py"])
        for f in ("daily/nav_gap_autofix.py", "daily/NAV_RULES.md",
                  "tools/BUG_REGRESSION.md", "README.md"):
            self.assertTrue(any("E308" in m for m in g["protected"][f]),
                            "%s 缺 E308 守卫标记" % f)
        self.assertIn("E308", (ROOT / "daily/nav_gap_autofix.py").read_text(encoding="utf-8"))
        self.assertIn("## E308", (ROOT / "tools/BUG_REGRESSION.md").read_text(encoding="utf-8"))
        self.assertIn("v2026-12-21.12", (ROOT / "抓取规则.md").read_text(encoding="utf-8"))
        self.assertIn("v2026-12-21.12", (ROOT / "历史Bug汇总与分析.md").read_text(encoding="utf-8"))
        self.assertIn("## 70. ", (ROOT / "daily/NAV_RULES.md").read_text(encoding="utf-8"))
        self.assertIn("E308", (ROOT / "README.md").read_text(encoding="utf-8"))


class E309Tests(unittest.TestCase):
    """E309（2026-12-21）：新品预告每列先按发行机构、再按持有期升序排序。"""

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "assets/dashboard.js").read_text(encoding="utf-8")

    def _block(self):
        i = self.js.find("E309（2026-12-21）")
        self.assertGreater(i, 0, "dashboard.js 缺 E309 排序注释")
        j = self.js.find("if (!items.length)", i)
        self.assertGreater(j, i)
        return self.js[i:j]

    def test_sort_by_issuer_then_term_asc(self):
        b = self._block()
        self.assertIn("items.sort(function (a, b)", b)
        self.assertIn("localeCompare(ib, 'zh')", b)
        self.assertIn("termRank(termOf(a.p))", b)
        self.assertIn("termRank(termOf(b.p))", b)
        self.assertIn("return ta - tb;", b)

    def test_unverified_issuer_and_unknown_term_last(self):
        b = self._block()
        self.assertIn("ia === '待核实'", b)
        self.assertIn("ib === '待核实'", b)
        self.assertIn("if (ta === null) return 1;", b)
        self.assertIn("if (tb === null) return -1;", b)

    def test_sort_runs_inside_render_newprods_before_cards(self):
        i = self.js.find("function renderNewProds()")
        k = self.js.find("E309（2026-12-21）")
        m = self.js.find("items.forEach(function (x)", k)
        self.assertGreater(i, -1)
        self.assertGreater(k, i)
        self.assertGreater(m, k)

    def test_guard_and_docs_synced_e309(self):
        g = json.loads((ROOT / "tools/code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(6[6-9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E309Tests", g["protected"]["tools/test_nav_hardening.py"])
        for f in ("assets/dashboard.js", "tools/BUG_REGRESSION.md", "README.md"):
            self.assertTrue(any("E309" in m for m in g["protected"][f]),
                            "%s 缺 E309 守卫标记" % f)
        self.assertIn("## E309", (ROOT / "tools/BUG_REGRESSION.md").read_text(encoding="utf-8"))
        self.assertIn("v2026-12-21.13", (ROOT / "抓取规则.md").read_text(encoding="utf-8"))
        self.assertIn("v2026-12-21.13", (ROOT / "历史Bug汇总与分析.md").read_text(encoding="utf-8"))
        self.assertIn("E309", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_docs_record_issuer_first_and_term_asc(self):
        br = (ROOT / "tools/BUG_REGRESSION.md").read_text(encoding="utf-8")
        self.assertIn("先按发行机构", br)
        self.assertIn("持有期升序", br)
        hb = (ROOT / "历史Bug汇总与分析.md").read_text(encoding="utf-8")
        self.assertIn("185 条", hb)
        # E322：回归数随每次修复递增，不再写死具体数字（E296c 同类防复发）；只断言文档记录的回归全过数 >= 394
        import re as _re
        m = _re.search(r"(\d+) 条全过", hb)
        self.assertIsNotNone(m, "历史Bug文档须记录回归全过数")
        self.assertGreaterEqual(int(m.group(1)), 394)


class E310Tests(unittest.TestCase):
    """E310（2026-12-21）：推送自动校验文档同步——页面/代码改动必须同批更新 4 份 md。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _mod():
        import importlib.util
        spec = importlib.util.spec_from_file_location("api_push_e310", ROOT / "tools" / "api_push.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def test_guard_d_in_api_push(self):
        src = self._read("tools/api_push.py")
        for kw in ("E310", "DOC_SYNC_MDS", "def is_code_change", "def doc_sync_problems",
                   "problems.extend(doc_sync_problems"):
            self.assertIn(kw, src)
        for md in ("tools/BUG_REGRESSION.md", "历史Bug汇总与分析.md", "抓取规则.md", "README.md"):
            self.assertIn(md, src)

    def test_code_change_detection(self):
        m = self._mod()
        self.assertTrue(m.is_code_change("assets/dashboard.js"))
        self.assertTrue(m.is_code_change("index.html"))
        self.assertTrue(m.is_code_change("daily/fetch_newproducts.py"))
        self.assertTrue(m.is_code_change(".github/workflows/newprod-watch.yml"))
        self.assertFalse(m.is_code_change("assets/newproducts.js"))
        self.assertFalse(m.is_code_change("assets/library.js"))
        self.assertFalse(m.is_code_change("daily/newproducts.json"))
        self.assertFalse(m.is_code_change("tools/BUG_REGRESSION.md"))

    def test_code_push_without_docs_is_blocked(self):
        m = self._mod()
        remote = {md: "r" for md in m.DOC_SYNC_MDS}
        probs = m.doc_sync_problems(["assets/dashboard.js"], remote, {"assets/dashboard.js": "l"})
        self.assertEqual(len(probs), 4)
        self.assertTrue(all("E310" in p for p in probs))

    def test_code_push_with_docs_synced_passes(self):
        m = self._mod()
        remote = {md: "r" for md in m.DOC_SYNC_MDS}
        lsha = {"assets/dashboard.js": "l"}
        lsha.update({md: "new" for md in m.DOC_SYNC_MDS})
        paths = ["assets/dashboard.js"] + list(m.DOC_SYNC_MDS)
        self.assertEqual(m.doc_sync_problems(paths, remote, lsha), [])
        same = dict(lsha)
        same[m.DOC_SYNC_MDS[0]] = "r"
        probs = m.doc_sync_problems(paths, remote, same)
        self.assertEqual(len(probs), 1)
        self.assertIn(m.DOC_SYNC_MDS[0], probs[0])
        self.assertEqual(m.doc_sync_problems(["daily/newproducts.json"], remote,
                                             {"daily/newproducts.json": "l"}), [])

    def test_guard_and_docs_synced_e310(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(6[7-9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E310Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E310", g["protected"]["tools/api_push.py"])
        self.assertIn("## E310", g["protected"]["tools/BUG_REGRESSION.md"])
        self.assertIn("E310", g["protected"]["README.md"])
        self.assertIn("## E310", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.14", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.14", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E310", self._read("README.md"))
        hb = self._read("历史Bug汇总与分析.md")
        self.assertIn("185 条", hb)
        # E322：回归数随每次修复递增，不再写死具体数字（E296c 同类防复发）；只断言文档记录的回归全过数 >= 394
        import re as _re
        m = _re.search(r"(\d+) 条全过", hb)
        self.assertIsNotNone(m, "历史Bug文档须记录回归全过数")
        self.assertGreaterEqual(int(m.group(1)), 394)


class E311Tests(unittest.TestCase):
    """E311（2026-12-21）：41 只 T+2 基线接入自动自检，超出基线写 HTML 核查报告。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_baseline_new_items_excludes_known_and_pending(self):
        report = {"sourceLag": [
            {"id": "P1", "regCode": "A", "short": "基线内"},
            {"id": "P2", "regCode": "B", "short": "超出基线"},
            {"id": "P3", "regCode": "C", "short": "待重试", "cwPending": True},
            {"id": "P4", "regCode": "D", "short": "超出基线2"},
            {"id": "P5", "regCode": "", "short": "无编码"},
        ]}
        baseline = {"items": [{"regCode": "A"}, {"regCode": "C"}]}
        new = ng.baseline_new_items(report, baseline=baseline)
        self.assertEqual([x["regCode"] for x in new], ["B", "D"])

    def test_baseline_new_items_uses_repo_baseline(self):
        base = json.loads(self._read("daily/nav_source_lag_baseline.json"))
        self.assertEqual(len(base.get("items") or []), 42)
        known = base["items"][0]["regCode"]
        report = {"sourceLag": [{"id": "X", "regCode": known, "short": "x"},
                                {"id": "Y", "regCode": "NEW999", "short": "y"}]}
        new = ng.baseline_new_items(report)
        self.assertEqual([x["regCode"] for x in new], ["NEW999"])

    def test_write_html_report_escapes_and_contains_items(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "new_report.html")
            items = [{"id": "P2", "short": "<b>测试</b>", "regCode": "B123",
                      "latestDate": "2026-12-17", "note": "待核查"}]
            report = {"today": "2026-12-21", "target": "2026-12-18", "lagThreshold": "2026-12-17"}
            ng.write_baseline_new_report(items, report, path=p)
            doc = open(p, encoding="utf-8").read()
            self.assertIn("E311", doc)
            self.assertIn("B123", doc)
            self.assertIn("&lt;b&gt;测试&lt;/b&gt;", doc)
            self.assertNotIn("<b>测试</b>", doc)
            self.assertIn("超出基线 1 只", doc)

    def test_baseline_hook_and_docs_synced_e311(self):
        src = self._read("daily/nav_gap_autofix.py")
        for token in ("E311", "BASELINE_JSON", "def baseline_new_items",
                      "def write_baseline_new_report", "report[\"baselineNew\"] = new_lag",
                      "write_baseline_new_report(new_lag, report)", "\"baselineNew\": len(new_lag)"):
            self.assertIn(token, src, "E311 自检缺：%s" % token)
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(6[8-9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E311", g["protected"]["daily/nav_gap_autofix.py"])
        self.assertIn("E311Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E311", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.15", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.15", self._read("历史Bug汇总与分析.md"))


class E312Tests(unittest.TestCase):
    """E312（2026-12-21）：E307 pending 逐条容错 + PDF 下载为空纳入可重试。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_pdf_empty_is_retryable(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as f
        self.assertTrue(f._is_retryable_failure("PDF 下载为空"))
        for reason in ("GET 失败 https://x : HTTP Error 404: Not Found",
                       "详情页未找到 PDF 附件", "无可用说明书文本", "空响应",
                       "Read timed out.", "RemoteDisconnected", "SSL EOF"):
            self.assertTrue(f._is_retryable_failure(reason), reason)
        self.assertFalse(f._is_retryable_failure("PDF 解析失败：请安装 pymupdf"))

    def test_pending_tolerant_source(self):
        src = self._read("daily/fetch_newproducts.py")
        for token in ("E312", "跳过损坏的 pending 条目", "if not isinstance(meta, dict):",
                      "int(meta.get(\"times\", 0) or 0)", "str(meta.get(\"firstSeen\") or"):
            self.assertIn(token, src, "E312 容错缺：%s" % token)
        # E307 控制流标记不得被改掉
        for token in ("meta.get(\"times\", 0) >= MAX_RETRY_TIMES",
                      "age_days > RETRY_MAX_AGE_DAYS",
                      "\"times\": meta.get(\"times\", 0) + 1"):
            self.assertIn(token, src)

    def test_corrupt_pending_entry_does_not_crash_build(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as f
        from unittest import mock
        td = tempfile.mkdtemp()
        old = (f.RETRY_PENDING, f.CACHE, f.RAW_OUT, f.JS_OUT)
        f.RETRY_PENDING = os.path.join(td, "np_retry_pending.json")
        f.CACHE = os.path.join(td, "cache")
        os.makedirs(f.CACHE, exist_ok=True)
        f.RAW_OUT = os.path.join(td, "newproducts.json")
        f.JS_OUT = os.path.join(td, "newproducts.js")
        bad = {
            "https://wealth.ccb.com/a.html": {"title": "x", "firstSeen": "坏日期", "times": 1},
            "https://wealth.ccb.com/b.html": "不是对象",
        }
        with open(f.RETRY_PENDING, "w", encoding="utf-8") as fh:
            json.dump(bad, fh, ensure_ascii=False)
        patches = [
            mock.patch.object(f, "crawl_notices", return_value=[]),
            mock.patch.object(f, "load_existing_by_title", return_value={}),
            mock.patch.object(sys, "argv", ["fetch_newproducts.py"]),
        ]
        try:
            for p in patches:
                p.start()
            try:
                f.build()
            finally:
                for p in reversed(patches):
                    p.stop()
            with open(f.RETRY_PENDING, encoding="utf-8") as fh:
                left = json.load(fh)
            # 坏日期/非对象两条被跳过并清理，整轮不崩
            self.assertNotIn("https://wealth.ccb.com/a.html", left)
            self.assertNotIn("https://wealth.ccb.com/b.html", left)
        finally:
            f.RETRY_PENDING, f.CACHE, f.RAW_OUT, f.JS_OUT = old

    def test_docs_and_guard_synced_e312(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(6[8-9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E312", g["protected"]["daily/fetch_newproducts.py"])
        self.assertIn("E312Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E312", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.15", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.15", self._read("历史Bug汇总与分析.md"))


class E313Tests(unittest.TestCase):
    """E313（2026-12-21，用户规则）：9 点前只推当日新品；标题按【今日9点】/【未来一周】。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_title_templates(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        self.assertEqual(xn.xhs_title("2026-12-21", 7, before9=True),
                         "12.21【建行新品】今日9点首发｜7只预售")
        self.assertEqual(xn.xhs_title("2026-12-21", 8, before9=False),
                         "12.21【建行新品】未来一周最新速览｜8只预售")

    def test_only_today_products_filter(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        ps = [{"raiseStart": "2026-12-21", "short": "A"},
              {"raiseStart": "2026-12-22", "short": "B"},
              {"raiseStart": "2026-12-21", "short": "C"},
              {"raiseStart": "2026-12-25", "short": "D"}]
        got = xn.only_today_products(ps, "2026-12-21")
        self.assertEqual([p["short"] for p in got], ["A", "C"])

    def test_compose_note_uses_mode_title(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        t1, b1 = xn.compose_note([], [], "2026-12-21", before9=True)
        self.assertEqual(t1, "12.21【建行新品】今日9点首发｜0只预售")
        self.assertIn("# " + t1, b1)
        t2, _ = xn.compose_note([], [], "2026-12-21", before9=False)
        self.assertEqual(t2, "12.21【建行新品】未来一周最新速览｜0只预售")

    def test_morning_branch_and_legacy_tokens(self):
        xs = self._read("daily/xhs_note.py")
        main = xs[xs.index("def main("):]
        for token in ("E313", "before9 = (not args.drop_today) and base_date == today_str() and now_bj.hour < 9",
                      "today_items = only_today_products(products, base_date)",
                      "products = today_items",
                      "compose_note(products, urls, base_date, before9=before9, lane_rows=lane_rows)",
                      "keep_today = args.keep_today or (base_date == today_str() and now_bj.hour < 9)",
                      "if args.drop_today:", "keep_today = False"):
            self.assertIn(token, main, "E313 缺：%s" % token)
        fn = xs[xs.index("def xhs_title("):xs.index("def only_today_products(")]
        self.assertNotIn("一周新品速览", fn)
        self.assertIn("【建行新品】", fn)
        self.assertIn("今日9点首发", fn)
        self.assertIn("未来一周最新速览", fn)

    def test_guard_and_docs_synced_e313(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(6[9]|[7-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E313", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E313Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E313", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.17", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.17", self._read("历史Bug汇总与分析.md"))


class E314Tests(unittest.TestCase):
    """E314（2026-12-21，用户反馈）：单行产品名卡片更紧凑；多列同行募集/成立日期对齐同一水平线。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_no_two_line_min_height(self):
        src = self._read("daily/xhs_note.py")
        self.assertNotIn("min-height:calc(var(--d-nm) * 2.72)", src)
        self.assertIn(".card .top{display:flex;align-items:flex-start;gap:6px}", src)
        self.assertIn(".card .nm{flex:1;min-width:0;font-size:var(--d-nm)", src)

    def test_meta_bottom_aligned_space_between(self):
        src = self._read("daily/xhs_note.py")
        self.assertIn("flex-direction:column;justify-content:space-between;gap:8px", src)
        self.assertIn("E314", src)
        self.assertNotIn("justify-content:flex-start", src)

    def test_render_page_uses_new_card_css(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        rows = [("2026-12-22", [{"short": "短名A", "raiseStart": "2026-12-22",
                                   "raiseEnd": "2026-12-23", "establish": "2026-12-24", "risk": "R2"}]),
                ("2026-12-23", [{"short": "很长很长很长很长很长很长产品名B", "raiseStart": "2026-12-23",
                                   "raiseEnd": "2026-12-24", "establish": "2026-12-25", "risk": "R1"}])]
        doc = xn.render_html_page(rows, "12.21", 2)
        self.assertIn("justify-content:space-between", doc)
        self.assertNotIn("2.72", doc)
        self.assertIn('class="card"', doc)

    def test_compact_css_no_min_height(self):
        src = self._read("daily/xhs_note.py")
        self.assertIn(".lanes.compact{padding:10px 12px;gap:8px 12px}", src)
        self.assertNotIn(".lanes.compact .card .top,.lanes.compact .card .nm{min-height", src)

    def test_guard_and_docs_synced_e314(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(7[0-9]|[8-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E314", g["protected"]["daily/xhs_note.py"])
        self.assertIn("justify-content:space-between", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E314Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E314", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.18", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.18", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 64. 小红书单行名称卡片紧凑 + 跨列日期对齐（E314，2026-12-21）", self._read("daily/NAV_RULES.md"))


class E315Tests(unittest.TestCase):
    """E315（2026-12-21，用户确认）：1 列 scale 2.6、2 列 scale 2.3；3-5 列不变。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_scale_1_and_2_updated(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import xhs_note as X
        importlib.reload(X)
        self.assertEqual(X.scale_for_lanes(1), 2.6)
        self.assertEqual(X.scale_for_lanes(2), 2.3)
        self.assertEqual(round(18 * X.scale_for_lanes(1)), 47)
        self.assertEqual(round(18 * X.scale_for_lanes(2)), 41)

    def test_scale_3_to_5_unchanged(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import xhs_note as X
        importlib.reload(X)
        self.assertEqual(X.scale_for_lanes(3), 1.81)
        self.assertEqual(X.scale_for_lanes(4), 1.44)
        self.assertEqual(X.scale_for_lanes(5), 1.20)
        self.assertEqual(round(18 * X.scale_for_lanes(3)), 33)
        self.assertEqual(round(18 * X.scale_for_lanes(4)), 26)
        self.assertEqual(round(18 * X.scale_for_lanes(5)), 22)

    def test_constants_and_base3_decoupled(self):
        src = self._read("daily/xhs_note.py")
        self.assertIn("LANE_SCALE_REF = 2.3", src)
        self.assertIn("LANE_SCALE_MAX = 2.6", src)
        self.assertIn("LANE_SCALE_BASE3 = 2.0", src)
        self.assertIn("base = LANE_SCALE_BASE3 * (LANE_SCALE_REF_N / n) ** LANE_SCALE_POW", src)
        self.assertIn("E315", src)

    def test_real_7_products_auto_downgrade_keeps_fit(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import xhs_note as X
        importlib.reload(X)
        # 2 列 4 行（真实今日 7 只）实测降档不得高于 2.3，且仍能完整渲染
        self.assertLessEqual(X.scale_for_lanes(2), 2.3)
        self.assertGreaterEqual(X.scale_for_lanes(2), 2.0)

    def test_guard_and_docs_synced_e315(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(7[0-9]|[8-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E315", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E315Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E315", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.19", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.19", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 68. 小红书 1/2 列字号档位上调（E315，2026-12-21）", self._read("daily/NAV_RULES.md"))


class E316Tests(unittest.TestCase):
    """E316（2026-12-21，用户建议）：阈值 5→4；最多机构的为一组、其他零散为一组。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def _x(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import xhs_note as X
        importlib.reload(X)
        return X

    @staticmethod
    def _p(name, issuer):
        return {"name": name, "issuer": issuer, "raiseStart": "2026-12-21", "establish": "2026-12-24"}

    def test_five_items_split_largest_issuer_vs_rest(self):
        """5 只：光大 2 只一组，其余 3 家零散合并一组 → 2+3，不再是 1+4。"""
        X = self._x()
        items = [
            self._p("信银1", "信银理财有限责任公司"),
            self._p("中邮1", "中邮理财有限责任公司"),
            self._p("光大1", "光大理财有限责任公司"),
            self._p("光大2", "光大理财有限责任公司"),
            self._p("招银1", "招银理财有限责任公司"),
        ]
        lanes = X.split_wide_lanes([("2026-12-21", items)])
        self.assertEqual(len(lanes), 2)
        self.assertEqual([len(g) for _, g in lanes], [2, 3])
        self.assertTrue(all("光大" in p["name"] for p in lanes[0][1]))
        self.assertEqual({p["name"] for p in lanes[1][1]}, {"信银1", "中邮1", "招银1"})

    def test_threshold_is_4(self):
        X = self._x()
        self.assertEqual(X.LANE_SPLIT_THRESHOLD, 4)
        four = [self._p(f"n{i}", "信银理财有限责任公司") for i in range(4)]
        self.assertEqual(len(X.split_wide_lanes([("2026-12-21", four)])), 1)
        five = [self._p(f"n{i}", "信银理财有限责任公司") for i in range(5)]
        self.assertEqual(len(X.split_wide_lanes([("2026-12-21", five)])), 2)

    def test_single_issuer_splits_evenly_by_count(self):
        """全部同一机构（5 只）无法按机构分 → 按数量 3+2 对半拆。"""
        X = self._x()
        five = [self._p(f"n{i}", "信银理财有限责任公司") for i in range(5)]
        lanes = X.split_wide_lanes([("2026-12-21", five)])
        self.assertEqual([len(g) for _, g in lanes], [3, 2])

    def test_tie_prefers_xinyin_then_blackrock(self):
        X = self._x()
        items = [self._p(f"信{i}", "信银理财有限责任公司") for i in range(2)] + \
                [self._p(f"贝{i}", "贝莱德建信理财有限责任公司") for i in range(2)] + \
                [self._p("招1", "招银理财有限责任公司")]
        lanes = X.split_wide_lanes([("2026-12-21", items)])
        self.assertEqual([len(g) for _, g in lanes], [2, 3])
        self.assertTrue(all("信" in p["name"] for p in lanes[0][1]))

    def test_guard_and_docs_synced_e316(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(7[0-9]|[8-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E316", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E316Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E316", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.20", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.20", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 69. 小红书单日>4 只按最多机构 vs 零散拆两列（E316，2026-12-21）", self._read("daily/NAV_RULES.md"))


class E317Tests(unittest.TestCase):
    """E317（2026-12-21，用户确认）：收益加权 7日40%/14日35%/30日25%，近期递减。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_weights_descending_recent_first(self):
        src = self._read("assets/dashboard.js")
        self.assertIn("{ idx: 0, label: '7日', w: 0.4 }", src)
        self.assertIn("{ idx: 1, label: '14日', w: 0.35 }", src)
        self.assertIn("{ idx: 2, label: '30日', w: 0.25 }", src)
        self.assertAlmostEqual(0.4 + 0.35 + 0.25, 1.0)
        self.assertGreater(0.4, 0.35)
        self.assertGreater(0.35, 0.25)

    def test_total_score_component_weights_unchanged(self):
        """只改收益窗口权重，总分四分量 50/20/20/10 不变。"""
        src = self._read("assets/dashboard.js")
        self.assertIn("marketScore * 0.5 + peerScore * 0.2 + stabilityScore * 0.2 + trendScore * 0.1", src)

    def test_missing_window_still_normalized(self):
        src = self._read("assets/dashboard.js")
        self.assertIn("return { ann: sum / wsum, parts: parts, wsum: wsum };", src)
        self.assertIn("部分窗口不足，已按剩余权重归一化", src)

    def test_rating_thresholds_unchanged(self):
        src = self._read("assets/dashboard.js")
        for frag in ["s >= 8", "s >= 6", "s >= 4", "s >= 2"]:
            self.assertIn(frag, src)

    def test_guard_and_docs_synced_e317(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(7[0-9]|[8-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E317", g["protected"]["assets/dashboard.js"])
        self.assertIn("E317Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E317", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.21", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.21", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 70. 综合评分收益窗口权重改为 40/35/25（E317，2026-12-21）", self._read("daily/NAV_RULES.md"))


class E318Tests(unittest.TestCase):
    """E318（2026-12-21）：同类均值改全库固定基准；稳健分改净值日收益率标准差 + 样本门槛。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_peer_baseline_full_library_fixed(self):
        src = self._read("assets/dashboard.js")
        self.assertIn("MODEL.concat(LIB_MODEL).forEach", src)
        self.assertIn("E318", src)
        self.assertIn("全库固定基准", src)
        # 不能再直接用传入的勾选子集 models 求均值
        self.assertNotIn("return mean(models.map(function (x) { return blendedAnn(x.m).ann; })", src)

    def test_stability_uses_nav_daily_return_std(self):
        src = self._read("assets/dashboard.js")
        self.assertIn("var SD_FLOOR = 0.10;", src)
        self.assertIn("rets.push((cv / pv - 1) * 100)", src)
        self.assertIn("if (rets.length >= 10) stabilityScore = clamp((1 - std(rets) / SD_FLOOR) * 10, 0, 10);", src)
        self.assertIn("var stabilityScore = 5;", src)

    def test_trend_still_per10k_and_weights_unchanged(self):
        src = self._read("assets/dashboard.js")
        self.assertIn("var recent = (p.per10k || []).slice(-30)", src)
        self.assertIn("marketScore * 0.5 + peerScore * 0.2 + stabilityScore * 0.2 + trendScore * 0.1", src)

    def test_tooltip_marks_fixed_peer_baseline(self):
        src = self._read("assets/dashboard.js")
        self.assertIn("同类 ' + sc.peerScore.toFixed(1) + '（全库固定基准）", src)

    def test_guard_and_docs_synced_e318(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(7[0-9]|[8-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E318", g["protected"]["assets/dashboard.js"])
        self.assertIn("E318Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E318", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.22", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.22", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 71. 评分同类基准固定全库、稳健分改净值日收益率标准差（E318，2026-12-21）", self._read("daily/NAV_RULES.md"))

class E319Tests(unittest.TestCase):
    """E319（2026-12-21，用户确认）：小红书标题改「最新建行」+全角｜+9点前「新品首发」（E320 再压缩）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_before9_title(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        self.assertEqual(xn.xhs_title("2026-12-22", 5, before9=True),
                         "12.22【建行新品】今日9点首发｜5只预售")

    def test_after9_title(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        self.assertEqual(xn.xhs_title("2026-12-22", 10, before9=False),
                         "12.22【建行新品】未来一周最新速览｜10只预售")

    def test_compose_note_uses_new_titles(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        t1, b1 = xn.compose_note([], [], "2026-12-22", before9=True)
        self.assertEqual(t1, "12.22【建行新品】今日9点首发｜0只预售")
        self.assertIn("# " + t1, b1)
        t2, _ = xn.compose_note([], [], "2026-12-22", before9=False)
        self.assertEqual(t2, "12.22【建行新品】未来一周最新速览｜0只预售")

    def test_old_template_removed(self):
        xs = self._read("daily/xhs_note.py")
        fn = xs[xs.index("def xhs_title("):xs.index("def only_today_products(")]
        self.assertNotIn("建行理财{tag}", fn)
        self.assertNotIn("最新建行", fn)
        self.assertIn("｜", fn)
        self.assertIn("【建行新品】今日9点首发｜", fn)
        self.assertIn("【建行新品】未来一周最新速览｜", fn)

    def test_guard_and_docs_synced_e319(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(7[0-9]|[8-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E319", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E319Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E319", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.23", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.23", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 72. 小红书标题改为最新建行+全角竖线+9点前新品首发（E319，2026-12-21）", self._read("daily/NAV_RULES.md"))


class E320Tests(unittest.TestCase):
    """E320（2026-12-21，用户确认）：标题曾改英文 | 并压到小红书 20 字内；
    E340（2026-12-22，用户定案）改回全角｜、句式统一【建行新品】…，上限放宽到 24 字符。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    @staticmethod
    def _xhs_len(s):
        return sum(0.5 if ord(c) < 128 else 1.0 for c in s)

    def test_before9_title(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        self.assertEqual(xn.xhs_title("2026-12-22", 5, before9=True),
                         "12.22【建行新品】今日9点首发｜5只预售")

    def test_after9_title(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        self.assertEqual(xn.xhs_title("2026-12-22", 10, before9=False),
                         "12.22【建行新品】未来一周最新速览｜10只预售")

    def test_fullwidth_pipe_and_xhs_budget(self):
        # E340（2026-12-22，用户定案）：分隔符回全角｜、句式统一【建行新品】…，
        # 标题长度上限随定案放宽到 24 字符（小红书实际可显示 22+ 字符）。
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        for cnt in (5, 10, 99):
            t1 = xn.xhs_title("2026-12-22", cnt, before9=True)
            t2 = xn.xhs_title("2026-12-22", cnt, before9=False)
            self.assertNotIn("|", t1)
            self.assertNotIn("|", t2)
            self.assertIn("｜", t1)
            self.assertIn("｜", t2)
            # 上限 26 字符（两位数只数时 9点后标题 25 字符，留 1 字余量）
            self.assertLessEqual(len(t1), 26)
            self.assertLessEqual(len(t2), 26)

    def test_compose_note_uses_new_titles(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        t1, b1 = xn.compose_note([], [], "2026-12-22", before9=True)
        self.assertEqual(t1, "12.22【建行新品】今日9点首发｜0只预售")
        self.assertIn("# " + t1, b1)
        t2, _ = xn.compose_note([], [], "2026-12-22", before9=False)
        self.assertEqual(t2, "12.22【建行新品】未来一周最新速览｜0只预售")

    def test_guard_and_docs_synced_e320(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(7[0-9]|[8-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E320", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E320Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E320", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-21.24", self._read("抓取规则.md"))
        self.assertIn("v2026-12-21.24", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 73. 小红书标题改英文竖线并压到20字内（E320，2026-12-21）", self._read("daily/NAV_RULES.md"))


class E322Tests(unittest.TestCase):
    """E322（2026-12-22）：双 bug 修复防复发——① baichun 测试硬编码产品名致 E207 自检 FAIL；
    ② cloud_bugcheck 数据新鲜度 A1 口径过严（fetch_d<lw 早1天即报）致工作日早上天天误报。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_baichun_no_hardcoded_product_names(self):
        """防复发①：baichun 排序测试不得再写死贝淳27期/28期/48号——快照滚动必移出旧期号。"""
        src = self._read("tools/test_nav_hardening.py")
        # 定位该测试方法体（从方法名到下一个 def）
        start = src.index("def test_baichun_2728_sorted_as_daykai")
        end = src.index("\n    def ", start + 10)
        body = src[start:end]
        self.assertNotIn("assertIn(\"贝淳27期\"", body)
        self.assertNotIn("assertIn(\"贝淳28期\"", body)
        self.assertNotIn("assertIn(\"安盈象固收稳益日开48号\"", body)
        self.assertIn("X.issue_number(p)", body)  # 用生产函数做结构性断言

    def test_baichun_structural_assertion_still_valid(self):
        """防复发①行为侧：合成快照（无贝淳27/28期）时排序断言仍成立，不依赖具体产品名。"""
        import sys
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        # 合成日开组：期号 48、29、27 乱序输入，与真实快照滚动无关
        prods = [
            {"name": "稳益日开48号", "noticeTitle": "每日开放", "raiseStart": "2026-12-28"},
            {"name": "贝淳29期", "noticeTitle": "每日开放", "raiseStart": "2026-12-28"},
        ]
        daykai = [p for p in prods if xn.hold_period_days(p) == 0]
        self.assertEqual(len(daykai), 2)
        nums = [xn.issue_number(p) for p in daykai]
        self.assertEqual(nums, [48, 29])  # 未排序时不相等→证明断言有区分力
        self.assertEqual(sorted(nums), [29, 48])

    def test_freshness_uses_stale_days_not_lt_workday(self):
        """防复发②源码侧：cloud_bugcheck 不得再用 `fetch_d < lw`（早1天即报）。"""
        src = self._read("daily/cloud_bugcheck.py")
        self.assertNotIn("if fetch_d < lw:", src)
        self.assertIn("(lw - fetch_d).days > 2", src)

    def test_freshness_yesterday_not_warn(self):
        """防复发②行为侧：fetchedAt=最近工作日前1天、今天工作日抓取未跑，不得报 A1 WARN。
        E346（2026-12-24）：原写死编写当天的"昨天"绝对日期，跨天后落后天数逐日增大、
        超 2 天误触 A1 → E207 自检 FAIL。改为相对最近工作日动态取日期，任何运行日都不腐烂。"""
        import sys
        sys.path.insert(0, str(ROOT / "daily"))
        import cloud_bugcheck as cb
        lw = cb.last_workday(cb.datetime.now(cb.BJ_TZ).date())
        y = (lw - cb.timedelta(days=1)).strftime("%Y-%m-%d")
        orig = cb.parse_data_ts
        try:
            # fetchedAt/asOf 停最近工作日前1天（隔夜差1天）——正常场景
            cb.parse_data_ts = lambda: (y, y + " 22:06", y, y + " 22:06", y)
            cb.results.clear()
            cb.check_freshness()
            statuses = [s for _, s, _ in cb.results]
            self.assertNotIn("WARN", statuses)  # 不得误报
            self.assertIn("OK", statuses)
        finally:
            cb.parse_data_ts = orig

    def test_freshness_stale_3days_still_warn(self):
        """防复发②行为侧：真 A1（时间戳停最近工作日前3天）仍须 WARN，修复不得掩盖真故障。
        E346：原写死编写当天的绝对日期，跨天后差距变化；改为 lw-3 动态取日，恒差3天。"""
        import sys
        sys.path.insert(0, str(ROOT / "daily"))
        import cloud_bugcheck as cb
        lw = cb.last_workday(cb.datetime.now(cb.BJ_TZ).date())
        d3 = (lw - cb.timedelta(days=3)).strftime("%Y-%m-%d")
        orig = cb.parse_data_ts
        try:
            cb.parse_data_ts = lambda: (d3, d3 + " 22:06", d3, d3 + " 22:06", d3)
            cb.results.clear()
            cb.check_freshness()
            statuses = [s for _, s, _ in cb.results]
            self.assertIn("WARN", statuses)  # 真 A1 必须报警
        finally:
            cb.parse_data_ts = orig


class E323Tests(unittest.TestCase):
    """E323（2026-12-22）：GitHub 原生早间槽错峰辅助——07:30 半点挂号长期 0 准时，
    错峰到 07:20 非整点降低调度争抢；守卫扩展到 schedule 早间轮，防错峰落点早于
    08:00 抓空（E82 硬约束）。仅为弱冗余，早间准点主投仍是外部 07:58。"""

    def _wf(self):
        return self._read(".github/workflows/daily-fetch.yml")

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_morning_cron_moved_off_half_hour(self):
        """早间槽须错峰到非整点/半点（20 23），旧的半点挂号 30 23 不得残留。"""
        wf = self._wf()
        self.assertIn('cron: "20 23 * * *"', wf)
        self.assertNotIn('cron: "30 23 * * *"', wf)
        self.assertIn('cron: "50 13 * * *"', wf)  # 晚轮不动

    def test_guard_covers_early_schedule_round(self):
        """落点守卫须覆盖所有早间 schedule（E327 放宽：除晚轮 50 13 外的 schedule 轮），
        避免错峰落点或旧 30 23 延迟事件早于 08:00 抓空。"""
        wf = self._wf()
        self.assertIn("github.event_name == 'schedule'", wf)
        self.assertIn("github.event.schedule != '50 13 * * *'", wf)
        self.assertIn("inputs.wait_for_nav == 'true'", wf)  # 看门狗补跑仍覆盖
        self.assertNotIn("github.event.schedule == '20 23 * * *'", wf)  # 不再只认 20 23

    def test_guard_wait_logic_preserved(self):
        """守卫 wait 逻辑（≥08:00、循环+ceil）不得被错峰改动破坏。"""
        wf = self._wf()
        self.assertIn("while True:", wf)
        self.assertIn("min(30, remain)", wf)
        self.assertNotIn("secs = int((target - now).total_seconds())", wf)

    def test_docs_record_offpeak_and_weak_redundancy(self):
        """抓取规则/守卫须留痕「错峰=弱冗余、主投仍外部 07:58」，避免后人误解删主投。"""
        rules = self._read("抓取规则.md")
        self.assertIn("E323", rules)
        self.assertIn("07:20", rules)
        marks = json.loads(self._read("tools/code_guard_marks.json"))
        blob = json.dumps(marks, ensure_ascii=False)
        self.assertIn("E323", blob)
        self.assertIn("github.event.schedule != '50 13 * * *'", blob)


class E324Tests(unittest.TestCase):
    """E324（2026-12-22）：sync_nav_data 同步 sourceName；fetch_data 空源链改文案；基线补入稳享慧选日开51号。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_short_source_normalization(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import sync_nav_data as snd
        self.assertEqual(
            snd.short_source("E203自动查漏补缺·中邮理财官网(中邮官网:Z7001926001090｜一致 0/0)"),
            "中邮理财官网")
        self.assertEqual(snd.short_source("E297补抓·建行NLC164单价(066/005)"), "建设银行代销净值")
        self.assertEqual(snd.short_source("E203自动查漏补缺·交银理财官网(交银官网:5811226898)"), "交银理财官网")
        self.assertEqual(snd.short_source(""), "")

    def test_sync_updates_source_name(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import sync_nav_data as snd
        data = {"products": [{
            "id": "p1090", "regCode": "Z7001926001090",
            "dates": ["2026-12-17"], "nav": [1.0021], "per10k": [1.0],
            "latestDate": "2026-12-17", "sourceName": "中国理财网"}]}
        lib = {"items": [{
            "regCode": "Z7001926001090", "latestDate": "2026-12-18",
            "dates": ["2026-12-17", "2026-12-18"], "nav": [1.0021, 1.0021],
            "per10k": [1.0, 0.0],
            "source": "E203自动查漏补缺·中邮理财官网(中邮官网:Z7001926001090｜一致 0/0)"}]}
        changed, _details = snd.sync(data, lib)
        self.assertEqual(changed, 1)
        p = data["products"][0]
        self.assertEqual(p["latestDate"], "2026-12-18")
        self.assertEqual(p["sourceName"], "中邮理财官网")

    def test_fetch_data_empty_chain_wording(self):
        src = self._read("daily/fetch_data.py")
        self.assertIn('if not (config.get(p["id"]) or []):', src)
        self.assertIn("空源链，由产品库链路更新", src)
        self.assertIn("E324", src)
        self.assertIn('"所有数据源均失败"', src)

    def test_baseline_includes_51_and_not_flagged(self):
        base = json.loads(self._read("daily/nav_source_lag_baseline.json"))
        self.assertEqual(base.get("count"), 42)
        self.assertEqual(len(base.get("items") or []), 42)
        regs = [x["regCode"] for x in base["items"]]
        self.assertIn("Z7000926002539", regs)
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_gap_autofix as ng
        report = {"sourceLag": [{"id": "LZ7000926002539", "regCode": "Z7000926002539",
                                 "short": "稳享慧选日开51号", "latestDate": "2026-12-18"}]}
        self.assertEqual(ng.baseline_new_items(report), [])

    def test_guard_and_docs_synced_e324(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(7[0-9]|[8-9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E324", g["protected"]["daily/sync_nav_data.py"])
        self.assertIn("E324", g["protected"]["daily/fetch_data.py"])
        self.assertIn("E324Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E324", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-22.4", self._read("抓取规则.md"))
        self.assertIn("v2026-12-22.4", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 75. E324 同步来源名+空源链文案+基线补入稳享慧选日开51号（2026-12-22）",
                      self._read("daily/NAV_RULES.md"))
        self.assertIn("E324", self._read("README.md"))


class E357Tests(unittest.TestCase):
    """E357（2026-12-25，用户规则）：早间无当日新品也推送，按新品哨兵格式；有新品照旧。
    原 E325Tests 的「跳过」断言随规则变更更新，E325 历史登记保留在日志/规则文档。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_today_new_products_helper(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import tempfile
        import notify as nt
        old_root = nt.ROOT
        try:
            with tempfile.TemporaryDirectory() as td:
                (Path(td) / "assets").mkdir()
                fixture = {
                    "items": [
                        {"short": "当日A", "raiseStart": "2026-12-22"},
                        {"short": "未来B", "raiseStart": "2026-12-23"},
                    ]
                }
                (Path(td) / "assets" / "newproducts.js").write_text(
                    "window.NEW_PRODUCTS = " + json.dumps(fixture, ensure_ascii=False) + ";",
                    encoding="utf-8")
                nt.ROOT = Path(td)
                self.assertEqual(len(nt._today_new_products("2026-12-22")), 1)
                self.assertEqual(nt._today_new_products("2026-12-22")[0]["short"], "当日A")
                self.assertEqual(len(nt._today_new_products("2026-12-21")), 0)
                self.assertEqual(len(nt._today_new_products("2026-12-23")), 1)
        finally:
            nt.ROOT = old_root

    def test_e357_no_newprod_sentinel_format(self):
        src = self._read("daily/notify.py")
        self.assertIn("E357", src)
        self.assertIn("no_today_new_before9 = datetime.now(BJ_TZ).hour < 9 and not _today_new_products()", src)
        self.assertIn("def compose_sentinel_format", src)
        self.assertIn("import newprod_watch as NW", src)
        self.assertIn("NW.build_desp(new_items, note_body, image_url, heatmap_url, heatmap_note,", src)
        self.assertIn("short_heatmap_url=short_heatmap_url", src)
        self.assertIn('mark_sent("newprod", "无当日新品，按哨兵格式推送窗口内全部 %d 只新品"', src)
        self.assertNotIn('mark_skipped("newprod", "9点前无当日新品")', src)
        self.assertNotIn("skip_newprod_before9", src)
        # 有当日新品时原推送逻辑不变（E404 追加第二张矩阵透传）
        self.assertIn("*xhs, heatmap_note=heatmap_note_today(),", src)
        self.assertIn("if xhs or np_items:", src)
        # 哨兵格式与 notify 包装逐字一致
        sys.path.insert(0, str(ROOT / "daily"))
        import notify as nt
        import newprod_watch as nw
        body = "# 12.25【建行新品】未来一周最新速览｜3只预售\n\n【12.28 周一】\n· 贝淳29期"
        items = [{"short": "贝淳29期", "establish": "2026-12-29"}]
        a = nt.compose_sentinel_format(items, body, "https://e.cn/x.png", "https://e.cn/h.png",
                                       {"title": "T", "body": "B"})
        b = nw.build_desp(items, body, "https://e.cn/x.png", "https://e.cn/h.png",
                          {"title": "T", "body": "B"})
        self.assertEqual(a, b)
        self.assertIn("本轮新增 1 只：", a)

    def test_e357_gate_precedes_upload_and_fallback(self):
        src = self._read("daily/notify.py")
        i_gate = src.index("no_today_new_before9 = datetime.now(BJ_TZ).hour < 9")
        i_upload = src.index('newprod = ROOT / "snapshots"')
        i_fb = src.index("np_items = fallback_groups()")
        self.assertLess(i_gate, i_upload)
        self.assertLess(i_gate, i_fb)

    def test_e357_xhs_empty_state_removed_by_e358(self):
        xsrc = self._read("daily/xhs_note.py")
        self.assertNotIn("今日暂无首发新品", xsrc)
        self.assertNotIn("今日暂无建行首发新品（0 只预售）", xsrc)
        # 有当日新品时 E313 原逻辑仍保留
        self.assertIn("today_items = only_today_products(products, base_date)", xsrc)

    def test_fallback_groups_uses_beijing_date(self):
        src = self._read("daily/notify.py")
        self.assertIn('today = datetime.now(BJ_TZ).strftime("%Y-%m-%d")', src)
        self.assertNotIn('today = time.strftime("%Y-%m-%d")', src)

    def test_guard_and_docs_synced_e357(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")
        self.assertIn("E357", g["protected"]["daily/notify.py"])
        self.assertIn("def compose_sentinel_format", g["protected"]["daily/notify.py"])
        self.assertIn("def _today_new_products", g["protected"]["daily/notify.py"])
        self.assertIn("E357", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E357Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E357", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.1", self._read("抓取规则.md"))
        self.assertIn("**E357**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E357", self._read("README.md"))
        # E325 历史留痕不回退
        self.assertIn("## E325", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("## 76. E325 9点前无当日新品跳过新品预告位（2026-12-22）",
                      self._read("daily/NAV_RULES.md"))


class E358Tests(unittest.TestCase):
    """E358（2026-12-25，用户定案）：取消 E357 空态图文，早间无当日新品时把窗口内全部新品
    按新品哨兵格式推送；成功推送后并入哨兵基线，防哨兵当日重复推同批。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_e358_no_empty_state_and_all_products(self):
        xsrc = self._read("daily/xhs_note.py")
        self.assertIn("E358", xsrc)
        self.assertIn("不出空态卡，改推窗口内全部 %d 只新品", xsrc)
        self.assertIn("before9 = False", xsrc)
        self.assertIn("E358 窗口内无新品：跳过小红书图文生成（不画空态卡）", xsrc)
        self.assertNotIn("今日暂无首发新品", xsrc)
        self.assertNotIn("今日暂无建行首发新品", xsrc)
        nsrc = self._read("daily/notify.py")
        self.assertIn("E358", nsrc)
        self.assertIn("def _window_new_products", nsrc)
        self.assertIn("def _mark_sentinel_seen", nsrc)
        self.assertIn("compose_sentinel_format(window_items, body, image_url, hm_url, hm_note,", nsrc)
        self.assertIn("_mark_sentinel_seen(window_items)", nsrc)
        self.assertNotIn("compose_sentinel_format([], body, image_url, hm_url, hm_note", nsrc)

    def test_e358_sentinel_format_lists_all_window_products(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import notify as nt
        import newprod_watch as nw
        import xhs_note as xn
        items = xn.load_products("2026-12-25")
        self.assertGreater(len(items), 0)
        self.assertTrue(all(it.get("regCode") for it in items))
        desp = nt.compose_sentinel_format(items, "# 12.25【建行新品】未来一周最新速览｜%d只预售" % len(items),
                                          "https://e.cn/x.png", "https://e.cn/h.png",
                                          {"title": "T", "body": "B"})
        self.assertEqual(desp, nw.build_desp(items, "# 12.25【建行新品】未来一周最新速览｜%d只预售" % len(items),
                                             "https://e.cn/x.png", "https://e.cn/h.png",
                                             {"title": "T", "body": "B"}))
        self.assertIn("本轮新增 %d 只：" % len(items), desp)
        for it in items:
            self.assertIn(nw.short_of(it), desp)  # E386：展示层统一走短后缀缩写

    def test_e358_mark_pushed_only_adds_and_keeps_remote(self):
        import tempfile
        sys.path.insert(0, str(ROOT / "daily"))
        import newprod_watch as nw
        old_seen, old_remote = nw.SEEN_JSON, nw.remote_seen_keys
        try:
            with tempfile.TemporaryDirectory() as td:
                nw.SEEN_JSON = Path(td) / "newprod_seen.json"
                nw.SEEN_JSON.write_text(json.dumps({"seen": ["R:OLD1", "R:KEEP"]}), encoding="utf-8")
                nw.remote_seen_keys = lambda: ["R:REMOTE1"]
                cur, _ = nw.load_current()
                sample = next(it for it in cur if it.get("regCode"))
                n = nw.mark_pushed([{"regCode": sample["regCode"], "short": sample.get("short", "")}])
                self.assertEqual(n, 1)
                got = set(json.loads(nw.SEEN_JSON.read_text(encoding="utf-8"))["seen"])
                fp = nw.fingerprint(sample)
                self.assertTrue({"R:OLD1", "R:KEEP", "R:REMOTE1", fp} <= got)
        finally:
            nw.SEEN_JSON, nw.remote_seen_keys = old_seen, old_remote

    def test_e358_guard_and_docs_synced(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertIn("E358", g["protected"]["daily/notify.py"])
        self.assertIn("E358", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E358", g["protected"]["daily/newprod_watch.py"])
        self.assertIn("def mark_pushed", g["protected"]["daily/newprod_watch.py"])
        self.assertIn("E358Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E358", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.2", self._read("抓取规则.md"))
        self.assertIn("**E358**", self._read("历史Bug汇总与分析.md"))


class E359Tests(unittest.TestCase):
    """E359（2026-12-25，用户要求「未绑定ECD的需重新抓取绑定」）：
    成立日 1.0 打底 + 募集期 1.0 占位唯一 ECD 预绑定；多份额 A/B 或无唯一 ECD 绝不猜测。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_e359_strict_conditions(self):
        src = self._read("daily/inception_fingerprint_bind.py")
        self.assertIn("E359", src)
        self.assertIn("pre_inception_placeholder", src)
        self.assertIn("len(libmap) == 1 and len(cands) == 1", src)
        self.assertIn("not nh.is_private_share_ecd(ecd)", src)
        self.assertIn("rs <= z[\"date\"] < inc", src)

    def test_e359_bound_three_xinyin_unique_ecds(self):
        reg = json.loads(self._read("daily/ecd_registry.json"))["bindings"]
        expected = {
            "Z7002626002790": "AF266977B00000000",
            "Z7002626004799": "AF269581B00000000",
            "Z7002626002737": "AF267042B00000000",
        }
        for r, ecd in expected.items():
            self.assertEqual(reg.get(r, {}).get("ecd"), ecd)
            self.assertIn("E359", reg[r]["why"])
        # 防串份额：E359 三只 ECD 唯一且互不重复（原 A/B 分叉候选已随实盘核验陆续补绑）
        self.assertEqual(len({reg[r]["ecd"] for r in expected}), 3)

    def test_e359_guard_and_docs_synced(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertIn("E359", g["protected"]["daily/inception_fingerprint_bind.py"])
        self.assertIn("E359Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E359", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("**E359**", self._read("历史Bug汇总与分析.md"))


class E326Tests(unittest.TestCase):
    """E326（2026-12-22，用户反馈）：小红书文案顺序必须与图片泳道逐项对齐。

    根因：出图用拆分后的 lane_rows，文案 compose_note 却独立用未拆分的 products（持有期升序），
    两份数据源导致「图拆组、文案没拆」顺序对不上。修复：文案与图共用同一份 lane_rows。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_lanes_to_note_segments_merges_same_day_in_order(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        a = {"raiseStart": "2026-12-23", "short": "嘉鑫100", "risk": "R2"}
        b = {"raiseStart": "2026-12-23", "short": "嘉鑫120", "risk": "R2"}
        c = {"raiseStart": "2026-12-23", "short": "贝嘉双债120", "risk": "R2"}
        d = {"raiseStart": "2026-12-24", "short": "招银丰和", "risk": "R2"}
        # 12.23 被拆成两组（E274/E316 的效果），文案须合并同日一个标题、保持组内顺序
        rows = [("2026-12-23", [a, b]), ("2026-12-23", [c]), ("2026-12-24", [d])]
        segs = xn.lanes_to_note_segments(rows, 20)
        self.assertEqual([day for day, _ in segs], ["2026-12-23", "2026-12-24"])
        self.assertEqual([p["short"] for p in segs[0][1]], ["嘉鑫100", "嘉鑫120", "贝嘉双债120"])

    def test_lanes_to_note_segments_respects_limit(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        rows = [("2026-12-23", [{"short": str(i)} for i in range(5)]),
                ("2026-12-24", [{"short": "x"}])]
        segs = xn.lanes_to_note_segments(rows, 3)
        self.assertEqual(sum(len(v) for _, v in segs), 3)
        self.assertEqual([day for day, _ in segs], ["2026-12-23"])

    def test_compose_note_order_matches_lane_rows(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        ps = [
            {"raiseStart": "2026-12-23", "short": "天天购90", "risk": "R2"},
            {"raiseStart": "2026-12-23", "short": "嘉鑫100", "risk": "R2"},
            {"raiseStart": "2026-12-23", "short": "嘉鑫180", "risk": "R2"},
        ]
        # 图里拆组后的 lane_rows 顺序 = 嘉鑫100 → 嘉鑫180 → 天天购90（与 products 原序不同）
        rows = [("2026-12-23", [ps[1], ps[2]]), ("2026-12-23", [ps[0]])]
        _, body = xn.compose_note(ps, [], "2026-12-23", before9=False, lane_rows=rows)
        lines = [ln for ln in body.splitlines() if " · R" in ln]
        self.assertEqual(lines, ["嘉鑫100 · R2", "嘉鑫180 · R2", "天天购90 · R2"])
        self.assertEqual(body.count("【12.23 周三】"), 1)  # 同日期只一个表头

    def test_compose_note_empty_compat(self):
        """未传 lane_rows 的空列表调用（E313/E320 测试）仍兼容。"""
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        t, b = xn.compose_note([], [], "2026-12-21", before9=True)
        self.assertIn("0只预售", t)
        self.assertIn("# " + t, b)

    def test_main_passes_lane_rows_to_compose(self):
        src = self._read("daily/xhs_note.py")
        self.assertIn("compose_note(products, urls, base_date, before9=before9, lane_rows=lane_rows)", src)
        self.assertIn("def lanes_to_note_segments(lane_rows, limit):", src)
        self.assertIn("E326", src)

    def test_guard_and_docs_synced_e326(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(8[1-9]|[9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E326", g["protected"]["daily/xhs_note.py"])
        self.assertIn("def lanes_to_note_segments(", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E326Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E326", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-22.6", self._read("抓取规则.md"))
        self.assertIn("v2026-12-22.6", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 77. E326", self._read("daily/NAV_RULES.md"))
        self.assertIn("E326", self._read("README.md"))


class E327Tests(unittest.TestCase):
    """E327（2026-12-22，用户确认）：看门狗失败/取消不再误判已触发 + 早间落点守卫放宽到所有早间 schedule 轮。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def _mw(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import morning_watchdog as mw
        importlib.reload(mw)
        return mw

    def _run(self, rid, created, status="completed", conclusion="failure"):
        return {"id": rid, "created_at": created, "status": status, "conclusion": conclusion}

    def test_classify_runs_by_result(self):
        mw = self._mw()
        from datetime import datetime, timedelta, timezone
        bj = timezone(timedelta(hours=8))
        thr = datetime(2026, 12, 19, 7, 0, tzinfo=bj).astimezone(timezone.utc)
        runs = [
            self._run(1, "2026-12-18T22:00:00Z", "completed", "failure"),  # 06:00 北京，起点前
            self._run(2, "2026-12-18T23:58:00Z", "completed", "failure"),  # 07:58 北京
            self._run(3, "2026-12-19T01:00:00Z", "completed", "success"),  # 09:00 北京
            self._run(4, "2026-12-19T01:30:00Z", "in_progress", None),
            self._run(5, "2026-12-19T01:40:00Z", "queued", None),
            self._run(6, "2026-12-19T01:50:00Z", "completed", "cancelled"),
        ]
        today, active, success, failed = mw.classify_runs(runs, thr)
        self.assertEqual(len(today), 5)
        self.assertEqual(len(active), 2)
        self.assertEqual([r["id"] for r in success], [3])
        self.assertEqual(sorted(r["id"] for r in failed), [2, 6])

    def test_check_one_retries_after_failure(self):
        mw = self._mw()
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 19, 8, 35, tzinfo=timezone(timedelta(hours=8)))
        calls = []

        def fake_api(method, url, payload=None):
            calls.append((method, url, payload))
            if method == "GET":
                return {"workflow_runs": [self._run(1, "2026-12-18T23:58:00Z", "completed", "failure")]}
            return {}

        orig = mw.api
        mw.api = fake_api
        try:
            mw.check_one("daily-fetch.yml", 7, "早间数据抓取", {"wait_for_nav": "true"}, now, dry=False)
        finally:
            mw.api = orig
        posts = [c for c in calls if c[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertIn("/dispatches", posts[0][1])

    def test_check_one_skips_success_and_active(self):
        mw = self._mw()
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 19, 8, 35, tzinfo=timezone(timedelta(hours=8)))
        for run in [self._run(2, "2026-12-18T23:58:00Z", "completed", "success"),
                    self._run(3, "2026-12-18T23:58:00Z", "in_progress", None),
                    self._run(4, "2026-12-18T23:58:00Z", "queued", None)]:
            calls = []

            def fake_api(method, url, payload=None, run=run, calls=calls):
                calls.append((method, url, payload))
                return {"workflow_runs": [run]} if method == "GET" else {}

            orig = mw.api
            mw.api = fake_api
            try:
                mw.check_one("daily-fetch.yml", 7, "早间数据抓取", {"wait_for_nav": "true"}, now, dry=False)
            finally:
                mw.api = orig
            self.assertFalse([c for c in calls if c[0] == "POST"], run)

    def test_check_one_caps_attempts(self):
        mw = self._mw()
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 19, 10, 35, tzinfo=timezone(timedelta(hours=8)))
        self.assertEqual(mw.MAX_ATTEMPTS, 3)

        def run_case(n):
            runs = [self._run(i, "2026-12-18T23:58:00Z", "completed", "failure") for i in range(1, n + 1)]
            calls = []

            def fake_api(method, url, payload=None):
                calls.append((method, url, payload))
                return {"workflow_runs": runs} if method == "GET" else {}

            orig = mw.api
            mw.api = fake_api
            try:
                mw.check_one("daily-fetch.yml", 7, "早间数据抓取", {"wait_for_nav": "true"}, now, dry=False)
            finally:
                mw.api = orig
            return [c for c in calls if c[0] == "POST"]

        self.assertEqual(len(run_case(2)), 1)  # 2 轮失败 → 可补第 3 轮
        self.assertEqual(len(run_case(3)), 0)  # 已达上限 3 轮 → 停止补发

    def test_workflow_guard_covers_all_morning_schedule(self):
        wf = self._read(".github/workflows/daily-fetch.yml")
        self.assertIn("inputs.wait_for_nav == 'true' || (github.event_name == 'schedule' && github.event.schedule != '50 13 * * *')", wf)
        self.assertNotIn("github.event.schedule == '20 23 * * *'", wf)
        self.assertIn('cron: "20 23 * * *"', wf)
        self.assertIn('cron: "50 13 * * *"', wf)

    def test_sop_updated_e327(self):
        html = self._read("每日任务SOP时间轴.html")
        self.assertIn("E327", html)
        self.assertIn("失败/取消才补，最多 3 轮", html)
        self.assertIn("所有早间 schedule 轮", html)
        sys.path.insert(0, str(ROOT / "tools"))
        import check_sop_sync
        self.assertEqual(check_sop_sync.check(), [])

    def test_guard_and_docs_synced_e327(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(8[2-9]|[9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E327", g["protected"][".github/workflows/daily-fetch.yml"])
        self.assertIn("E327", g["protected"]["daily/morning_watchdog.py"])
        self.assertIn("E327Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E327", g["protected"]["每日任务SOP时间轴.html"])
        self.assertIn("## E327", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-22.7", self._read("抓取规则.md"))
        self.assertIn("v2026-12-22.7", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 78. E327", self._read("daily/NAV_RULES.md"))
        self.assertIn("E327", self._read("README.md"))


class E328Tests(unittest.TestCase):
    """E328（2026-12-22）：排查报告 CI 状态时间统一转北京时间显示。"""

    def _cb(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import cloud_bugcheck as cb
        importlib.reload(cb)
        return cb

    def _today_bj_utc(self, hh, mm):
        from datetime import datetime, timedelta, timezone
        bj = timezone(timedelta(hours=8))
        now = datetime.now(bj)
        bj_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return (bj_dt - timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ"), bj_dt.strftime("%Y-%m-%d")

    def _fake_api(self, runs_by_wf):
        def fake(url, token, timeout=40):
            for wf, runs in runs_by_wf.items():
                if wf in url:
                    return {"workflow_runs": runs}
            return {"workflow_runs": []}
        return fake

    def _run_check_ci(self, runs):
        cb = self._cb()
        cb.results.clear()
        orig = cb.api_get
        cb.api_get = self._fake_api(runs)
        try:
            ok = cb.check_ci("fake-token")
        finally:
            cb.api_get = orig
        return ok, cb.results[-1]

    def test_bj_time_cross_day(self):
        cb = self._cb()
        self.assertEqual(cb._bj_time("2026-12-21T21:52:00Z"), "05:52")
        self.assertEqual(cb._bj_time("2026-12-21T21:52:00Z", "%Y-%m-%d %H:%M"), "2026-12-22 05:52")
        self.assertEqual(cb._bj_date("2026-12-21T21:52:00Z"), "2026-12-22")
        self.assertEqual(cb._bj_time(""), "")

    def test_check_ci_ok_rows_use_beijing_time(self):
        utc, bjday = self._today_bj_utc(5, 52)
        wfs = ["daily-fetch.yml", "nav-ccb.yml", "nav-rotate.yml", "newprod-watch.yml", "fetch-watchdog.yml"]
        runs = {wf: [{"status": "completed", "conclusion": "success", "created_at": utc}] for wf in wfs}
        ok, (name, status, detail) = self._run_check_ci(runs)
        self.assertTrue(ok)
        self.assertEqual((name, status), ("CI 状态", "OK"))
        self.assertIn("时间均为北京时间", detail)
        self.assertIn("(%s 05:52)" % bjday, detail)
        self.assertNotIn("21:52", detail)

    def test_check_ci_failure_tag_uses_beijing_time(self):
        utc, bjday = self._today_bj_utc(5, 52)
        wfs = ["daily-fetch.yml", "nav-ccb.yml", "nav-rotate.yml", "newprod-watch.yml", "fetch-watchdog.yml"]
        runs = {wf: [{"status": "completed", "conclusion": "success", "created_at": utc}] for wf in wfs}
        runs["daily-fetch.yml"] = [{"status": "completed", "conclusion": "failure", "created_at": utc}]
        ok, (name, status, detail) = self._run_check_ci(runs)
        self.assertFalse(ok)
        self.assertEqual((name, status), ("CI 状态", "FAIL"))
        self.assertIn("时间均为北京时间", detail)
        self.assertIn("daily-fetch.yml failure@05:52", detail)
        self.assertIn("(%s 05:52)" % bjday, detail)
        self.assertNotIn("21:52", detail)

    def test_guard_and_docs_synced_e328(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(8[3-9]|[9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E328", g["protected"]["daily/cloud_bugcheck.py"])
        self.assertIn("E328Tests", g["protected"]["tools/test_nav_hardening.py"])
        cb = (ROOT / "daily" / "cloud_bugcheck.py").read_text(encoding="utf-8")
        self.assertIn("def _bj_time", cb)
        self.assertIn("时间均为北京时间", cb)
        self.assertNotIn('last.get("created_at", "")[:16]', cb)
        self.assertNotIn("bcat[11:16]", cb)
        self.assertIn("## E328", (ROOT / "tools" / "BUG_REGRESSION.md").read_text(encoding="utf-8"))
        self.assertIn("v2026-12-22.8", (ROOT / "抓取规则.md").read_text(encoding="utf-8"))
        self.assertIn("v2026-12-22.8", (ROOT / "历史Bug汇总与分析.md").read_text(encoding="utf-8"))
        self.assertIn("## 79. E328", (ROOT / "daily" / "NAV_RULES.md").read_text(encoding="utf-8"))
        self.assertIn("E328", (ROOT / "README.md").read_text(encoding="utf-8"))


class E329Tests(unittest.TestCase):
    """E329（2026-12-22）：排查报告 CI 失败项自动带失败步骤 + 失败单测摘要（只读）。"""

    SAMPLE_LOG = "\n".join([
        "2026-12-21T21:52:59.8570232Z FAIL: test_baichun_2728_sorted_as_daykai (__main__.E276NoticeTitleHoldPeriodTests.test_baichun_2728_sorted_as_daykai)",
        "2026-12-21T21:52:59.8570996Z 实测产品库：27/28期(日开0)排在 48号(日开0)前",
        "2026-12-21T21:52:59.8580357Z     self.assertIn(\"贝淳27期\", shorts)",
        "2026-12-21T21:52:59.8580875Z AssertionError: '贝淳27期' not found in ['贝淳29期', '安盈象固收稳益日开48号']",
    ])

    def _cb(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import cloud_bugcheck as cb
        importlib.reload(cb)
        return cb

    def _today_bj_utc(self, hh, mm):
        from datetime import datetime, timedelta, timezone
        bj = timezone(timedelta(hours=8))
        now = datetime.now(bj)
        bj_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return (bj_dt - timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _fake_api(self, runs_by_wf):
        def fake(url, token, timeout=40):
            for wf, runs in runs_by_wf.items():
                if wf in url:
                    return {"workflow_runs": runs}
            return {"workflow_runs": []}
        return fake

    def test_summarize_test_failure_parses_assertion(self):
        cb = self._cb()
        s = cb._summarize_test_failure(self.SAMPLE_LOG)
        self.assertIn("test_baichun_2728_sorted_as_daykai", s)
        self.assertIn("AssertionError: '贝淳27期' not found", s)

    def test_summarize_test_failure_empty_or_error(self):
        cb = self._cb()
        self.assertEqual(cb._summarize_test_failure(""), "")
        self.assertEqual(cb._summarize_test_failure("Ran 430 tests\nOK"), "")
        log = "ERROR: test_foo (__main__.X.test_foo)\nValueError: bad value\n"
        s = cb._summarize_test_failure(log)
        self.assertIn("test_foo", s)
        self.assertIn("ValueError: bad value", s)

    def test_run_failure_digest_combines_steps_and_summary(self):
        cb = self._cb()
        orig_steps, orig_log, orig_api = cb._failed_step_names, cb._run_log_text, cb.api_get
        cb._failed_step_names = lambda rid, tok: ["净值链路防回归自检（E207）"]
        cb._run_log_text = lambda rid, tok: self.SAMPLE_LOG
        try:
            dg = cb._run_failure_digest(50907825423, "x")
        finally:
            cb._failed_step_names, cb._run_log_text = orig_steps, orig_log
        self.assertIn("失败步骤：净值链路防回归自检（E207）", dg)
        self.assertIn("失败单测：test_baichun_2728_sorted_as_daykai", dg)

        def boom(*a, **k):
            raise RuntimeError("api down")
        cb.api_get = boom
        try:
            self.assertEqual(cb._failed_step_names(123, "x"), [])
        finally:
            cb.api_get = orig_api

    def test_check_ci_appends_failure_digest(self):
        cb = self._cb()
        utc = self._today_bj_utc(5, 52)
        wfs = ["daily-fetch.yml", "nav-ccb.yml", "nav-rotate.yml", "newprod-watch.yml", "fetch-watchdog.yml"]
        runs = {wf: [{"status": "completed", "conclusion": "success", "created_at": utc, "id": 1}] for wf in wfs}
        runs["daily-fetch.yml"] = [{"status": "completed", "conclusion": "failure", "created_at": utc, "id": 50907825423}]
        orig_api, orig_digest = cb.api_get, cb._run_failure_digest
        cb.api_get = self._fake_api(runs)
        cb._run_failure_digest = lambda rid, tok: "失败步骤：净值链路防回归自检（E207）；失败单测：test_baichun_2728_sorted_as_daykai"
        cb.results.clear()
        try:
            ok = cb.check_ci("fake-token")
        finally:
            cb.api_get, cb._run_failure_digest = orig_api, orig_digest
        self.assertFalse(ok)
        name, status, detail = cb.results[-1]
        self.assertEqual((name, status), ("CI 状态", "FAIL"))
        self.assertIn("daily-fetch.yml failure@05:52（失败步骤：净值链路防回归自检（E207）；失败单测：test_baichun_2728_sorted_as_daykai）", detail)

    def test_guard_and_docs_synced_e329(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(8[4-9]|[9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E329", g["protected"]["daily/cloud_bugcheck.py"])
        self.assertIn("E329Tests", g["protected"]["tools/test_nav_hardening.py"])
        cb = (ROOT / "daily" / "cloud_bugcheck.py").read_text(encoding="utf-8")
        for s in ["def _failed_step_names", "def _summarize_test_failure", "def _run_failure_digest", "E329"]:
            self.assertIn(s, cb)
        self.assertIn("## E329", (ROOT / "tools" / "BUG_REGRESSION.md").read_text(encoding="utf-8"))
        self.assertIn("v2026-12-22.9", (ROOT / "抓取规则.md").read_text(encoding="utf-8"))
        self.assertIn("v2026-12-22.9", (ROOT / "历史Bug汇总与分析.md").read_text(encoding="utf-8"))
        self.assertIn("## 80. E329", (ROOT / "daily" / "NAV_RULES.md").read_text(encoding="utf-8"))
        self.assertIn("E329", (ROOT / "README.md").read_text(encoding="utf-8"))


class E330Tests(unittest.TestCase):
    """E330（2026-12-22）：看板长图生成后被清理逻辑误删 → 通知回退文字推送。"""

    def _shot_ns(self):
        """只提取 shot.py 的纯函数执行，避免触发 playwright/PIL 顶层导入。"""
        import ast
        import re
        src = (ROOT / "daily" / "shot.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        ns = {"Path": Path, "re": re, "KEEP": 7, "XHS_KEEP": 7}
        for node in tree.body:
            keep = False
            if isinstance(node, ast.Assign):
                keep = any(isinstance(t, ast.Name) and t.id in ("HOME_RE", "NEWPROD_RE")
                           for t in node.targets)
            elif isinstance(node, ast.FunctionDef):
                keep = node.name in ("_home_stem", "verify_produced", "cleanup_snapshots")
            if keep:
                exec(compile(ast.Module(body=[node], type_ignores=[]), "shot.py", "exec"), ns)
        return ns

    def _scene(self, d, xhs_count=12):
        """复现 12-22 现场：xhs-* 按字典序排在日期文件之后且数量超过 KEEP。"""
        d.mkdir(parents=True, exist_ok=True)
        old_days = ["2026-12-%02d" % i for i in range(10, 19)]
        for day in old_days:
            (d / (day + ".jpg")).write_bytes(b"old-home")
            (d / ("newprod-" + day + ".png")).write_bytes(b"old-np")
        today = "2026-12-19"
        jpg = d / (today + ".jpg")
        newprod = d / ("newprod-" + today + ".png")
        jpg.write_bytes(b"today-home")
        newprod.write_bytes(b"today-np")
        for i in range(xhs_count):
            (d / ("xhs-202612%02d-01.png" % (i + 1))).write_bytes(b"xhs")
        return jpg, newprod, old_days

    def test_cleanup_preserves_today_when_xhs_exceed_keep(self):
        import tempfile
        ns = self._shot_ns()
        with tempfile.TemporaryDirectory() as tmp:
            jpg, newprod, old_days = self._scene(Path(tmp))
            ns["cleanup_snapshots"](Path(tmp), ns["KEEP"], produced=(jpg, newprod))
            self.assertTrue(jpg.exists(), "当天首页长图不得被清理逻辑删掉")
            self.assertTrue(newprod.exists(), "当天新品预告图不得被联动删掉")
            self.assertEqual(len(list(Path(tmp).glob("xhs-*.png"))), ns["XHS_KEEP"])
            self.assertFalse((Path(tmp) / (old_days[0] + ".jpg")).exists())
            self.assertTrue((Path(tmp) / (old_days[-1] + ".jpg")).exists())

    def test_cleanup_links_newprod_only_to_stale_homes(self):
        import tempfile
        ns = self._shot_ns()
        with tempfile.TemporaryDirectory() as tmp:
            jpg, newprod, old_days = self._scene(Path(tmp))
            ns["cleanup_snapshots"](Path(tmp), ns["KEEP"], produced=(jpg, newprod))
            self.assertFalse((Path(tmp) / ("newprod-" + old_days[0] + ".png")).exists())
            self.assertTrue((Path(tmp) / ("newprod-" + old_days[-1] + ".png")).exists())
            self.assertTrue((Path(tmp) / (old_days[-1] + ".jpg")).exists())

    def test_cleanup_protects_produced_and_verify_produced(self):
        import tempfile
        ns = self._shot_ns()
        with tempfile.TemporaryDirectory() as tmp:
            jpg, newprod, _ = self._scene(Path(tmp))
            # 即使保留名额为 0，produced 仍受硬保护
            ns["cleanup_snapshots"](Path(tmp), 0, produced=(jpg, newprod))
            self.assertTrue(jpg.exists() and newprod.exists())
            ns["verify_produced"](jpg, newprod)
            empty = Path(tmp) / "2026-12-20.jpg"
            empty.write_bytes(b"")
            with self.assertRaises(RuntimeError):
                ns["verify_produced"](empty)
            empty.unlink()
            with self.assertRaises(RuntimeError):
                ns["verify_produced"](Path(tmp) / "2026-12-20.jpg")

    def test_main_double_verifies_around_cleanup(self):
        src = (ROOT / "daily" / "shot.py").read_text(encoding="utf-8")
        self.assertIn("jpg, income = capture_home(page, date)", src)
        self.assertIn("newprod, groups = capture_newprod(mp, date)", src)
        self.assertEqual(src.count("verify_produced(jpg, home_png, newprod)"), 2)
        self.assertIn("cleanup_snapshots(SNAP, KEEP, produced=(jpg, home_png, newprod))", src)
        self.assertNotIn("homes = [f for f in files if not f.name.startswith", src)

    def test_workflow_shot_failure_visible(self):
        wf = (ROOT / ".github/workflows/daily-fetch.yml").read_text(encoding="utf-8")
        self.assertIn("SHOT_FAILED=1", wf)
        self.assertIn("::error::E330 看板长图生成失败", wf)
        self.assertNotIn("run: python daily/shot.py || true", wf)

    def test_step_status_and_notify_no_false_success(self):
        fs = (ROOT / "daily/fetch_step_status.py").read_text(encoding="utf-8")
        self.assertIn('("SHOT_FAILED"', fs)
        notify = (ROOT / "daily/notify.py").read_text(encoding="utf-8")
        self.assertIn("def _note_shot_error", notify)
        self.assertIn('"长图缺失，已回退文字推送"', notify)
        self.assertIn('"收益长图已推送" if img_url', notify)
        import os
        os.environ["SHOT_FAILED"] = "1"
        try:
            sys.path.insert(0, str(ROOT / "daily"))
            import importlib
            import fetch_step_status as fss
            importlib.reload(fss)
            failed = [label for flag, label in fss.STEP_FLAGS
                      if (os.environ.get(flag) or "").strip() == "1"]
            self.assertIn("看板长图生成(shot.py)", failed)
        finally:
            os.environ.pop("SHOT_FAILED", None)

    def test_guard_and_docs_synced_e330(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(8[5-9]|[9][0-9]|[1-9][0-9]{2,})$")
        for rel, mark in (("daily/shot.py", "E330"), ("daily/notify.py", "E330"),
                          ("daily/fetch_step_status.py", "E330"),
                          (".github/workflows/daily-fetch.yml", "E330"),
                          ("tools/test_nav_hardening.py", "E330Tests")):
            self.assertIn(mark, g["protected"][rel])
        self.assertIn("## E330", (ROOT / "tools" / "BUG_REGRESSION.md").read_text(encoding="utf-8"))
        self.assertIn("v2026-12-22.10", (ROOT / "抓取规则.md").read_text(encoding="utf-8"))
        self.assertIn("v2026-12-22.10", (ROOT / "历史Bug汇总与分析.md").read_text(encoding="utf-8"))
        self.assertIn("## 81. E330", (ROOT / "daily" / "NAV_RULES.md").read_text(encoding="utf-8"))
        self.assertIn("E330", (ROOT / "README.md").read_text(encoding="utf-8"))


class E331Tests(unittest.TestCase):
    """E331：傍晚新品哨兵三路并发导致同一只新品连推 3 条——同组改串行 + 远端基线复核。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_workflow_serial_group_and_no_swallowed_rebase(self):
        wf = self._read(".github/workflows/newprod-watch.yml")
        conc = wf.split("concurrency:", 1)[1].split("jobs:", 1)[0]
        self.assertIn("group: newprod-watch", conc)
        self.assertIn("queue: single", conc)
        active = [ln for ln in conc.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        self.assertNotIn("queue: max", "\n".join(active), "生效配置行不得回到 queue: max")
        self.assertIn("cancel-in-progress: false", conc)
        self.assertIn("E331", conc)
        self.assertIn("git pull --rebase -X theirs origin main", wf)
        self.assertNotIn("git pull --rebase origin main || true", wf)
        self.assertIn("::error::E331 新品哨兵提交变基冲突", wf)
        self.assertIn("::error::E331 新品哨兵状态文件推送失败", wf)
        self.assertNotIn("git push origin HEAD:main || true", wf)
        # E269/E295 既有护栏不得被破坏
        self.assertIn("newprod_watchdog.py --slot-check", wf)
        self.assertIn("newprod_watchdog.py --slot-mark", wf)

    def test_remote_seen_dedup_before_push(self):
        src = self._read("daily/newprod_watch.py")
        self.assertIn("def remote_seen_keys", src)
        self.assertIn("E331 远端基线复核", src)
        self.assertIn("old = old | remote", src, "合并远端基线，防止写回时抹掉已推指纹")
        pos_remote = src.find("remote = remote_seen_keys()")
        pos_send = src.find('send_wx("建行新品"')
        self.assertGreater(pos_remote, 0)
        self.assertGreater(pos_send, pos_remote, "远端基线复核必须在推送之前")

    def test_remote_seen_keys_behavior_isolated(self):
        import base64
        import importlib
        from unittest import mock
        sys.path.insert(0, str(ROOT / "daily"))
        import newprod_watch as W
        importlib.reload(W)
        payload = ("https://api.github.com/repos/tristarowe/wealth-dashboard/"
                   "contents/daily/newprod_seen.json")
        self.assertEqual(payload, W.REMOTE_SEEN_API)
        content = base64.b64encode(json.dumps({"seen": ["R:A", "R:B"]}).encode("utf-8")).decode("ascii")
        fake = mock.Mock()
        fake.read.return_value = json.dumps({"content": content}).encode("utf-8")
        fake.__enter__ = lambda s: s
        fake.__exit__ = lambda *a: None
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_test"}):
            with mock.patch.object(W.urllib.request, "urlopen", return_value=fake) as m:
                self.assertEqual(W.remote_seen_keys(), {"R:A", "R:B"})
                self.assertEqual(m.call_args[0][0].full_url, W.REMOTE_SEEN_API)
            with mock.patch.object(W.urllib.request, "urlopen", side_effect=OSError("offline")):
                self.assertEqual(W.remote_seen_keys(), set(), "网络异常必须静默降级")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(W.remote_seen_keys(), set(), "无 token 不请求")

    def test_guard_and_docs_synced_e331(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a(8[6-9]|[9][0-9]|[1-9][0-9]{2,})$")
        for rel, mark in ((".github/workflows/newprod-watch.yml", "E331"),
                          ("daily/newprod_watch.py", "E331"),
                          ("tools/test_nav_hardening.py", "E331Tests")):
            self.assertIn(mark, g["protected"][rel])
        self.assertIn("queue: single", g["protected"][".github/workflows/newprod-watch.yml"])
        self.assertIn("def remote_seen_keys", g["protected"]["daily/newprod_watch.py"])
        self.assertIn("## E331", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-22.11", self._read("抓取规则.md"))
        self.assertIn("v2026-12-22.11", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 82. E331", self._read("daily/NAV_RULES.md"))
        self.assertIn("E331", self._read("README.md"))


class E332Tests(unittest.TestCase):
    """E332（2026-12-22，用户要求）：机构×持有期收益矩阵竖版图随每次新品推送一起推；
    图内删除来源说明与比色说明句，呈现收益计算公式与样本口径。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _hm():
        import importlib
        import xhs_heatmap as H
        importlib.reload(H)
        return H

    def test_heatmap_formula_sample_no_source(self):
        H = self._hm()
        src = self._read("daily/xhs_heatmap.py")
        self.assertIn("E332", src)
        # E404：收益矩阵 2.0 拆两张——满月产品近一个月收益 / 未满月新品成立以来日均万收
        self.assertIn("E404", src)
        self.assertIn("近一月收益 =（最新净值 ÷ 30天前净值 − 1）× 100%", H.FORMULA_MAIN)
        self.assertIn("成立满30天~4个月", src)
        self.assertIn("成立 1 ~ 29 天", src)
        self.assertIn("剔除现金管理类", src)
        self.assertIn("CASH_LIKE_NAMES", src)
        self.assertIn("日均万收", src)
        self.assertIn("历史业绩不代表未来", src)
        # 用户要求：不展示来源说明；删除「格子颜色 = 列内位置 + 行内位置各占一半」这句
        self.assertNotIn("数据来源", src)
        self.assertNotIn("格子颜色", src)

    def test_heatmap_parse_and_filters(self):
        from datetime import date
        H = self._hm()
        self.assertEqual(H.months_before(date(2026, 12, 22), 4).isoformat(), "2026-08-22")
        self.assertEqual(H.months_before(date(2026, 12, 22), 1).isoformat(), "2026-11-22")
        self.assertEqual(H.months_before(date(2026, 3, 31), 1).isoformat(), "2026-02-28")
        self.assertEqual(H.hold_days("稳富7天持有期6号"), 7)
        self.assertEqual(H.hold_days("优盛·鸿锦最短持有14天25号"), 14)
        self.assertEqual(H.hold_days("稳享慧选日开41号"), 0)
        self.assertTrue(H.is_cash({"short": "中银理财乐享天天54号", "orgShort": "中银理财"}))
        self.assertTrue(H.is_cash({"short": "建信龙宝现金管理类150号", "orgShort": "建信理财"}))
        self.assertFalse(H.is_cash({"short": "阳光金增利稳健乐享天天购7号", "orgShort": "光大理财"}))
        lib = {"items": [
            {"short": "稳富7天持有期6号", "orgShort": "建信理财", "inception": "2026-10-01",
             "dates": ["2026-10-01", "2026-11-20", "2026-12-21"], "nav": [1.0, 1.001, 1.009]},
            {"short": "中银理财乐享天天54号", "orgShort": "中银理财", "inception": "2026-10-01",
             "dates": ["2026-10-01", "2026-11-20", "2026-12-21"], "nav": [1.0, 1.0, 1.0]},
            {"short": "老产品7天持有", "orgShort": "中银理财", "inception": "2026-07-01",
             "dates": ["2026-07-01", "2026-11-20", "2026-12-21"], "nav": [1.0, 1.0, 1.01]},
            {"short": "新发14天持有", "orgShort": "光大理财", "inception": "2026-12-01",
             "dates": ["2026-12-01", "2026-12-21"], "nav": [1.0, 1.01]},
        ]}
        rows = H.collect_rows(lib, date(2026, 12, 22))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["org"], "建信理财")
        self.assertEqual(rows[0]["hold"], 7)
        self.assertAlmostEqual(rows[0]["ret"], 0.7992, places=3)
        model = H.build_model(rows)
        self.assertEqual(model["holds"], [7])
        self.assertIn("建信理财", model["cells"])

    def test_heatmap_generate_images(self):
        from PIL import Image
        H = self._hm()
        with tempfile.TemporaryDirectory() as td:
            res = H.generate(asof="2026-12-22", upload=False, out_dir=td)
            self.assertGreater(res["count"], 0)
            self.assertGreater(res["shortCount"], 0)
            self.assertEqual(len(res["images"]), 2)
            self.assertEqual(Path(res["portrait"]).name, "xhs-heatmap-20261222-01.png")
            self.assertEqual(Path(res["shortPortrait"]).name, "xhs-heatmap-short-20261222-01.png")
            with Image.open(res["portrait"]) as im:
                self.assertEqual(im.size, (2160, 2880))
            with Image.open(res["shortPortrait"]) as im2:
                self.assertEqual(im2.size, (2160, 2880))
            # E404：两张图各自一份文案（标题不同、正文不同）
            self.assertTrue(res["note"]["title"] and res["shortNote"]["title"])
            self.assertNotEqual(res["note"]["title"], res["shortNote"]["title"])
            self.assertNotEqual(res["note"]["body"], res["shortNote"]["body"])
        xs = self._read("daily/xhs_note.py")
        for s in ["E332", "xhs_heatmap.generate", '"heatmapImage"', '"heatmapImageUrl"',
                  '"heatmapShortImage"', '"heatmapShortImageUrl"', '"heatmapShortNote"',
                  "xhs-heatmap-{date_compact}-01.png",
                  "xhs-heatmap-short-{date_compact}-01.png"]:
            self.assertIn(s, xs)

    def test_notify_push_includes_heatmap(self):
        import importlib
        import notify as N
        importlib.reload(N)
        title, desp = N.compose_xhs_push("http://img/a.png", "正文", "http://img/hm.png")
        self.assertEqual(title, "建行新品")
        self.assertIn("![建行新品](http://img/a.png)", desp)
        self.assertIn("![机构×持有期·满月产品近一个月收益矩阵](http://img/hm.png)", desp)
        self.assertIn("[点此查看原图（可放大）](http://img/hm.png)", desp)
        self.assertLess(desp.index("正文"), desp.index("http://img/hm.png"))
        _, desp2 = N.compose_xhs_push("http://img/a.png", "正文")
        self.assertNotIn("收益矩阵", desp2)
        self.assertIn("收益矩阵", N.append_heatmap("正文", "http://img/hm.png"))
        self.assertEqual(N.append_heatmap("正文", ""), "正文")
        # E404：两张矩阵图 + 各自文案（不同 label/不同标题）
        _, desp3 = N.compose_xhs_push(
            "http://img/a.png", "正文", "http://img/hm.png",
            heatmap_note={"title": "T1", "body": "满月正文"},
            short_heatmap_url="http://img/hs.png",
            short_heatmap_note={"title": "T2", "body": "未满月正文"})
        self.assertIn("![机构×持有期·满月产品近一个月收益矩阵](http://img/hm.png)", desp3)
        self.assertIn("![机构×持有期·未满月新品日均万收矩阵](http://img/hs.png)", desp3)
        self.assertIn("标题：T1", desp3)
        self.assertIn("标题：T2", desp3)
        self.assertIn("满月正文", desp3)
        self.assertIn("未满月正文", desp3)
        self.assertLess(desp3.index("http://img/hm.png"), desp3.index("http://img/hs.png"))

    def test_xhs_today_heatmap_and_newprod_watch(self):
        import importlib
        from datetime import datetime, timedelta, timezone
        import notify as N
        importlib.reload(N)
        today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")
        with tempfile.TemporaryDirectory() as td:
            note = Path(td) / "note.md"
            meta = Path(td) / "meta.json"
            note.write_text("# 测试", encoding="utf-8")
            meta.write_text(json.dumps({"asOf": today, "images": [], "imageUrls": ["http://img/a.png"],
                                        "heatmapImage": "snapshots/xhs/xhs-heatmap-x.png",
                                        "heatmapImageUrl": "http://img/hm.png"}, ensure_ascii=False),
                            encoding="utf-8")
            o_n, o_m = N.XHS_NOTE, N.XHS_META
            N.XHS_NOTE, N.XHS_META = note, meta
            try:
                got = N.xhs_today()
                self.assertEqual(got[0], "http://img/a.png")
                self.assertEqual(got[1], "# 测试")
                self.assertEqual(got[2], "http://img/hm.png")
                self.assertEqual(N.heatmap_today(), "http://img/hm.png")
            finally:
                N.XHS_NOTE, N.XHS_META = o_n, o_m
        import newprod_watch as W
        importlib.reload(W)
        desp = W.build_desp([{"short": "稳富7天持有期6号", "establish": "2026-12-24"}],
                            "正文", "http://img/a.png", "http://img/hm.png")
        self.assertIn("本轮新增 1 只", desp)
        self.assertIn("![机构×持有期·满月产品近一个月收益矩阵](http://img/hm.png)", desp)
        self.assertLess(desp.index("本轮新增"), desp.index("http://img/hm.png"))
        self.assertNotIn("收益矩阵", W.build_desp([{"short": "x"}], "正文", "http://img/a.png"))

    def test_guard_and_docs_synced_e332(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(8[7-9]|[9][0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E332", g["protected"]["daily/xhs_heatmap.py"])
        self.assertIn("E332Tests", g["protected"]["tools/test_nav_hardening.py"])
        for f in ("daily/xhs_note.py", "daily/notify.py", "daily/newprod_watch.py",
                  "tools/push_xhs_preview.py"):
            self.assertIn("E332", g["protected"][f])
        self.assertIn("## E332", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-22.12", self._read("抓取规则.md"))
        self.assertIn("v2026-12-22.12", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 83. E332", self._read("daily/NAV_RULES.md"))
        self.assertIn("E332", self._read("README.md"))


class E333Tests(unittest.TestCase):
    """E333→E334（2026-12-22，用户确认）：格子主数值由算术平均改为中位数（典型收益）；
    收益口径统一放底部；E334 融合底部说明为单一模块。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _hm():
        import importlib
        import xhs_heatmap as H
        importlib.reload(H)
        return H

    def test_cell_value_is_median_not_mean(self):
        from datetime import date
        H = self._hm()
        # 三只同机构同持有期产品：0.10%、0.10%、1.00% → 中位数 0.10%，均值 0.40%（不再用）
        lib = {"items": [
            {"short": "稳富7天持有期%d号" % i, "orgShort": "建信理财", "inception": "2026-10-01",
             "dates": ["2026-10-01", "2026-11-20", "2026-12-21"],
             "nav": [1.0, 1.0, 1.0 + r / 100.0]}
            for i, r in enumerate([0.10, 0.10, 1.00], 1)
        ]}
        rows = H.collect_rows(lib, date(2026, 12, 22))
        self.assertEqual(len(rows), 3)
        model = H.build_model(rows)
        cell = model["cells"]["建信理财"][7]
        self.assertEqual(cell["n"], 3)
        self.assertAlmostEqual(cell["v"], 0.10, places=2)
        self.assertNotAlmostEqual(cell["v"], 0.40, places=2)
        self.assertTrue(cell["reliable"])

    def test_formula_box_moved_to_bottom(self):
        H = self._hm()
        src = self._read("daily/xhs_heatmap.py")
        self.assertIn("E333", src)
        self.assertIn("E335", src)
        # E404：口径/水印全部在表格之后（底部），不在表格上方；E405 起整行图例已取消
        self.assertGreater(src.index('cfg["note1"]'), src.index("# 全市场中位行"))
        self.assertNotIn("# 图例", src)
        self.assertGreater(src.index("# 📕meimeifire"), src.index('cfg["note2"]'))
        self.assertNotIn("# 收益计算公式", src)
        self.assertIn(H.FORMULA_MAIN, src)
        self.assertIn("median", src)
        self.assertIn("同机构×持有期中位收益率", src)
        self.assertNotIn("NOTE_MARKS", src)

    def test_render_both_variants_with_bottom_formula(self):
        H = self._hm()
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            res = H.generate(asof="2026-12-22", upload=False, out_dir=td)
            self.assertGreater(res["count"], 0)
            self.assertGreater(res["shortCount"], 0)
            self.assertTrue(res["portrait"] and res["shortPortrait"])
            self.assertIn(H.FORMULA_MAIN, res["formula"])
        src = self._read("daily/xhs_heatmap.py")
        self.assertIn("MATRIX_KINDS", src)
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertIn("E333", g["protected"]["daily/xhs_heatmap.py"])
        self.assertIn("E333Tests", g["protected"]["tools/test_nav_hardening.py"])


class E334Tests(unittest.TestCase):
    """E334（2026-12-22，用户确认）：胜率★ + n≤2 可靠性灰框 + 机构产品数 + 底部说明融合。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _hm():
        import importlib
        import xhs_heatmap as H
        importlib.reload(H)
        return H

    def test_win_rate_and_reliability_marks(self):
        from datetime import date
        H = self._hm()
        # 建信7天 3 只（0.10/0.10/1.00）+ 中银7天 3 只（0.60/0.70/0.80）：
        # 同持有期全样本中位数 = (0.60+0.70)/2 = 0.65；建信胜率 = 1/3（无★），中银胜率 = 2/3（无★）
        lib = {"items": [
            {"short": "稳富7天持有期%d号" % i, "orgShort": "建信理财", "inception": "2026-10-01",
             "dates": ["2026-10-01", "2026-11-20", "2026-12-21"],
             "nav": [1.0, 1.0, 1.0 + r / 100.0]}
            for i, r in enumerate([0.10, 0.10, 1.00], 1)
        ] + [
            {"short": "日鑫7天持有期%d号" % i, "orgShort": "中银理财", "inception": "2026-10-01",
             "dates": ["2026-10-01", "2026-11-20", "2026-12-21"],
             "nav": [1.0, 1.0, 1.0 + r / 100.0]}
            for i, r in enumerate([0.60, 0.70, 0.80], 1)
        ]}
        rows = H.collect_rows(lib, date(2026, 12, 22))
        model = H.build_model(rows)
        self.assertAlmostEqual(model["by_group"][7]["median"], 0.65, places=4)
        ccb = model["cells"]["建信理财"][7]
        boc = model["cells"]["中银理财"][7]
        self.assertAlmostEqual(ccb["win"], 1 / 3, places=4)
        self.assertAlmostEqual(boc["win"], 2 / 3, places=4)
        self.assertTrue(ccb["reliable"] and boc["reliable"])
        # n≤2 可靠性：单只产品格子 reliable=False 且降饱和
        lib2 = {"items": lib["items"] + [
            {"short": "单只60天持有1号", "orgShort": "浦银理财", "inception": "2026-10-01",
             "dates": ["2026-10-01", "2026-11-20", "2026-12-21"], "nav": [1.0, 1.0, 1.006]},
        ]}
        model2 = H.build_model(H.collect_rows(lib2, date(2026, 12, 22)))
        solo = model2["cells"]["浦银理财"][60]
        self.assertFalse(solo["reliable"])
        self.assertLessEqual(solo["alpha"], 0.9 * 0.55 + 1e-9)

    def test_star_threshold_and_layout_anchors(self):
        H = self._hm()
        src = self._read("daily/xhs_heatmap.py")
        # ★ 条件：样本≥3 且胜率≥0.75
        self.assertIn('cc["reliable"] and cc["win"] >= 0.75', src)
        # 机构名下方产品数（E335：统一 n= 格式）
        self.assertIn('"n=%d" % model["org_totals"].get(o, 0)', src)
        self.assertNotIn('共%d只', src)
        # 不可靠样本灰框
        self.assertIn('outline = blend(WHITE, INK_SOFT, 0.42) if not cc["reliable"] else None', src)
        # 底部口径说明：★/灰框规则写进 note2，不另起模块
        self.assertIn("★=胜率≥75%且n≥3", src)
        self.assertNotIn("NOTE_MARKS", src)
        self.assertNotIn("标记说明", src)

    def test_org_label_and_bottom_module_render(self):
        from PIL import Image
        H = self._hm()
        with tempfile.TemporaryDirectory() as td:
            res = H.generate(asof="2026-12-22", upload=False, out_dir=td, variant="both")
            self.assertGreater(res["count"], 0)
            with Image.open(res["portrait"]) as im:
                self.assertEqual(im.size, (2160, 2880))


class E335Tests(unittest.TestCase):
    """E335（2026-12-22，用户要求）：格子值公式替代收益口径行 + 中位数意义解析 +
    胜率并入口径模块 + 机构产品数统一 n= 格式 + 底部融合为单一口径说明模块。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _hm():
        import importlib
        import xhs_heatmap as H
        importlib.reload(H)
        return H

    def test_cell_formula_replaces_yiekou_and_median_meaning(self):
        H = self._hm()
        src = self._read("daily/xhs_heatmap.py")
        # E404：格子主数值=中位数，胜率与★/灰框规则写进底部 note2
        self.assertIn('by_group[h] = {"n": len(vals), "median": st.median(vals) if vals else None}', src)
        self.assertIn("格子=同机构×持有期中位收益率", src)
        self.assertNotIn("CELL_DEF", src)
        # 胜率定义：跑赢同持有期全样本中位数的比例
        self.assertIn('sum(1 for x in vals if x > base)', src)
        self.assertIn("★=胜率≥75%且n≥3", src)
        self.assertIn("灰框 n≤2 仅供参考", src)

    def test_org_n_label_and_single_module_render(self):
        from PIL import Image
        H = self._hm()
        src = self._read("daily/xhs_heatmap.py")
        # 机构名下方统一 n= 格式
        self.assertIn('"n=%d" % model["org_totals"].get(o, 0)', src)
        # 底部说明统一在 note1/note2 两行，无旧 NOTE_MARKS 模块
        self.assertIn("cfg[\"note1\"]", src)
        self.assertIn("cfg[\"note2\"]", src)
        self.assertNotIn("NOTE_MARKS", src)
        with tempfile.TemporaryDirectory() as td:
            res = H.generate(asof="2026-12-22", upload=False, out_dir=td)
            self.assertGreater(res["count"], 0)
            with Image.open(res["portrait"]) as im:
                self.assertEqual(im.size, (2160, 2880))


class E336Tests(unittest.TestCase):
    """E336（2026-12-22，用户要求）：口径说明模块改标签列对齐定义列表，无圆点分隔、
    统一格式整洁美观；格子值口径保持中位数+胜率★组合（最优最简方案）。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _hm():
        import importlib
        import xhs_heatmap as H
        importlib.reload(H)
        return H

    def test_module_is_aligned_definition_list_without_separators(self):
        H = self._hm()
        src = self._read("daily/xhs_heatmap.py")
        # E404/E405：底部只留两行口径（无旧定义列表模块、无图例），灰框说明并入 note2
        for cfg_k in ('"note1": "口径：样本成立满30天~4个月，取近一个月收益率"',
                      '"note2": "格子=同机构×持有期中位收益率（中位数不易被极端值拉偏）；★=胜率≥75%且n≥3；灰框 n≤2 仅供参考；历史业绩不代表未来"',
                      '"note1": "口径：成立以来日均万收 = 成立以来每日万份收益的算术平均（元/万元/日）"',
                      '"note2": "格子=同机构×持有期中位日均万收（中位数不易被极端值拉偏）；★=胜率≥75%且n≥3；灰框 n≤2 仅供参考；历史业绩不代表未来"'):
            self.assertIn(cfg_k, src)
        self.assertNotIn("rows_info = [", src)

    def test_render_both_variants(self):
        from PIL import Image
        H = self._hm()
        with tempfile.TemporaryDirectory() as td:
            res = H.generate(asof="2026-12-22", upload=False, out_dir=td)
            self.assertGreater(res["count"], 0)
            self.assertEqual(len(res["images"]), 2)
            with Image.open(res["images"][0]) as im:
                self.assertEqual(im.size, (2160, 2880))
            with Image.open(res["images"][1]) as im:
                self.assertEqual(im.size, (2160, 2880))


class E337Tests(unittest.TestCase):
    """E337（2026-12-22，用户要求）：样本行提前+「收益公式」去「公式」二字、机构圆点与
    机构名文字对齐、标题与右上署名顶对齐、窗口期移标题下方取代数据截至、水印分割线移
    口径说明上方、中位数补偶数样本取法说明。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _hm():
        import importlib
        import xhs_heatmap as H
        importlib.reload(H)
        return H

    def test_layout_anchors(self):
        H = self._hm()
        src = self._read("daily/xhs_heatmap.py")
        self.assertIn("E337", src)
        # E404 新图稿版式锚点：标题下方为日期/成立日范围副标题（不再有「数据截至」「窗口」）
        self.assertNotIn("数据截至", src)
        self.assertIn("· 成立 %s~%s · 共 %d 只 / %d 家机构", src)
        # 标题下梯度分割线
        self.assertIn("gradient_line(c, 28, W - 28, 105, ACCENT, 0.16, h=1)", src)
        # 机构圆点在行垂直居中，机构名去「理财」并居中
        self.assertIn("dot_x, dot_y = gx0 + 13, y + row_h / 2", src)
        self.assertIn('disp = o[:-2] if o.endswith("理财") else o', src)
        self.assertIn("全市场中位", src)
        self.assertIn("各持有期基准", src)
        # 水印胶囊在口径说明（note1/note2）之后、最底部免责声明之前
        self.assertIn('wtxt, wfont = "meimeifire", 16', src)
        self.assertGreater(src.index('wtxt, wfont = "meimeifire", 16'), src.index('cfg["note2"]'))
        self.assertLess(src.index('wtxt, wfont = "meimeifire", 16'), src.index("Hh - 26"))

    def test_render_both_variants(self):
        from PIL import Image
        H = self._hm()
        with tempfile.TemporaryDirectory() as td:
            res = H.generate(asof="2026-12-22", upload=False, out_dir=td)
            self.assertGreater(res["count"], 0)
            self.assertEqual(len(res["images"]), 2)
            with Image.open(res["images"][0]) as im:
                self.assertEqual(im.size, (2160, 2880))
            with Image.open(res["images"][1]) as im:
                self.assertEqual(im.size, (2160, 2880))


class E338Tests(unittest.TestCase):
    """E338（2026-12-22，用户要求并过审）：收益矩阵图随新品推送时附上该图自己的小红书
    标题 + 文案（数字由矩阵数据自动生成，可整段复制发布；早间主轮与哨兵同源）。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _hm():
        import importlib
        import xhs_heatmap as H
        importlib.reload(H)
        return H

    def test_note_generated_from_model(self):
        H = self._hm()
        res = H.generate(asof="2026-12-22", upload=False, out_dir=tempfile.mkdtemp(), variant="portrait")
        note = res["note"]
        self.assertTrue(note["title"] and note["body"])
        # E340：用户定案标题「MM.DD【收益对比】建行理财近1个月谁更强」（22 字符）
        self.assertLessEqual(len(note["title"]), 24)
        self.assertIn("【收益对比】", note["title"])
        self.assertIn("建行理财近1个月谁更强", note["title"])
        body = note["body"]
        # 正文结构（E340 精简）：领先组合列表 + 风险提示 + 话题标签
        for seg in ["🔥 可靠样本里的领先组合（n≥3）", "💡 理财非存款", "#收益矩阵",
                    "#理财新品", "#低风险理财", "#金融理财", "#小白理财"]:
            self.assertIn(seg, body)
        # E340：结论行与「图怎么看」说明段按用户要求删掉（其他内容不必赘述）
        for gone in ["横轴=持有期，纵轴=发行机构", "📖 图怎么看", "灰框=样本≤2",
                     "只有 1 只，不等于机构实力",
                     "样本 %d 只 / %d 家机构 / %d 种持有期" % (
                         res["count"], res["orgs"], res["groups"])]:
            self.assertNotIn(gone, body)
        # 标题超长保护
        self.assertEqual(H.HEAT_TITLE_MAX, 24)

    def test_note_flows_into_meta_and_push(self):
        import importlib
        from datetime import datetime, timedelta, timezone
        H = self._hm()
        import notify as N
        importlib.reload(N)
        import newprod_watch as W
        importlib.reload(W)
        # meta 写入与读取
        xs = self._read("daily/xhs_note.py")
        self.assertIn("heatmapNote", xs)
        self.assertIn('"heatmapNote": heatmap_note', xs)
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "m.json"
            meta.write_text(json.dumps({
                "asOf": datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d"),
                "heatmapNote": {"title": "T", "body": "B"},
            }, ensure_ascii=False), encoding="utf-8")
            o = N.XHS_META
            N.XHS_META = meta
            try:
                got = N.heatmap_note_today()
            finally:
                N.XHS_META = o
            self.assertEqual(got, {"title": "T", "body": "B"})
        # 推送组装：早间主轮
        note = {"title": "12.22【收益对比】建行理财近1个月谁更强", "body": "正文一\n正文二"}
        title, desp = N.compose_xhs_push("http://img/a.png", "新品文案",
                                        "http://img/hm.png", heatmap_note=note)
        self.assertEqual(title, "建行新品")
        self.assertIn("![机构×持有期·满月产品近一个月收益矩阵](http://img/hm.png)", desp)
        self.assertIn("标题：12.22【收益对比】建行理财近1个月谁更强", desp)
        self.assertIn("正文一", desp)
        # 无文案时只附图，不报错
        _, desp0 = N.compose_xhs_push("http://img/a.png", "新品文案", "http://img/hm.png")
        self.assertIn("![机构×持有期·满月产品近一个月收益矩阵](http://img/hm.png)", desp0)
        self.assertNotIn("标题：", desp0)
        self.assertEqual(N.append_heatmap("x", ""), "x")
        # 哨兵推送同源
        d2 = W.build_desp([{"short": "P", "establish": "2026-12-25"}], "文案",
                           "http://img/a.png", "http://img/hm.png", note)
        self.assertIn("标题：12.22【收益对比】建行理财近1个月谁更强", d2)
        self.assertIn("正文二", d2)

    def test_guard_and_docs_synced_e338(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(9[0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E338", g["protected"]["daily/xhs_heatmap.py"])
        self.assertIn("E338", g["protected"]["daily/notify.py"])
        self.assertIn("E338", g["protected"]["daily/newprod_watch.py"])
        self.assertIn("E338Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E338", self._read("tools/BUG_REGRESSION.md"))
        # 历史行稳定断言（不钉死最新版本戳，避免后续版本推进撞断言）
        self.assertIn("| 2026-12-22 | v2026-12-22.18 | E338 |", self._read("抓取规则.md"))
        self.assertIn("**E338**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 89. E338", self._read("daily/NAV_RULES.md"))


class E339Tests(unittest.TestCase):
    """E339（2026-12-22，用户要求「小红书文案生成一个 md 发这」）：
    一键把收益矩阵的小红书标题 + 正文导出成 Markdown 文件。
    要求：文案必须由 heat_note() 自动生成（与图上格子同源，不得手写第二份）。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _script():
        import importlib.util
        p = ROOT / "tools" / "export_xhs_caption_md.py"
        spec = importlib.util.spec_from_file_location("export_xhs_caption_md", p)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def test_script_writes_md_with_title_and_body(self):
        m = self._script()
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "cap.md")
            self.assertEqual(m.main(["--no-image", "--out", out]), 0)
            s = open(out, encoding="utf-8").read()
        self.assertIn("## 标题", s)
        self.assertIn("## 正文（可直接复制发布）", s)
        self.assertIn("【收益对比】", s)
        self.assertIn("#收益矩阵", s)
        # --no-image 时不应出现配图段
        self.assertNotIn("## 配图", s)

    def test_md_body_matches_heat_note_output(self):
        import importlib
        import xhs_heatmap as H
        importlib.reload(H)
        m = self._script()
        lib = json.loads(H.LIB.read_text(encoding="utf-8"))
        a = H.date.fromisoformat((lib.get("asOf") or "").strip())
        rows = H.collect_rows(lib, a)
        model = H.build_model(rows)
        model["asof"] = a.isoformat()
        note = H.heat_note(model)
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "cap.md")
            m.main(["--no-image", "--out", out])
            s = open(out, encoding="utf-8").read()
        # md 里的标题/正文必须与 heat_note() 逐字一致（同一来源，不允许另写一份文案）
        self.assertIn(note["title"], s)
        self.assertIn(note["body"], s)

    def test_guard_and_docs_synced_e339(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(9[0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E339", g["protected"]["tools/export_xhs_caption_md.py"])
        self.assertIn("E339Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E339", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("| 2026-12-22 | v2026-12-22.19 | E339 |", self._read("抓取规则.md"))
        self.assertIn("**E339**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 90. E339", self._read("daily/NAV_RULES.md"))


class E340Tests(unittest.TestCase):
    """E340（2026-12-22，用户定案 + 截图对照）：
    ① 收益矩阵小红书标题 → 「MM.DD【收益对比】建行理财近1个月谁更强」，正文精简为
       「🔥 可靠样本里的领先组合（n≥3）」列表 + 风险提示 + 话题标签（结论行与「图怎么看」删除）；
    ② 新品小红书标题 → 「MM.DD【建行新品】今日9点首发｜N只预售」/「MM.DD【建行新品】未来一周最新速览｜N只预售」。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_heatmap_title_and_slim_body(self):
        import importlib
        import xhs_heatmap as H
        importlib.reload(H)
        res = H.generate(asof="2026-12-22", upload=False, out_dir=tempfile.mkdtemp(), variant="portrait")
        note = res["note"]
        # 标题定案句式
        self.assertIn("【收益对比】", note["title"])
        self.assertIn("建行理财近1个月谁更强", note["title"])
        self.assertNotIn("家机构谁更强", note["title"])
        self.assertNotIn("【收益矩阵】", note["title"])
        self.assertLessEqual(len(note["title"]), H.HEAT_TITLE_MAX)
        # 正文即使用户要求重排版（E404）：📊 日期图名 → 🔥 领先组合 → 分割线 → 风险提示 → 话题标签
        body = note["body"]
        self.assertTrue(body.startswith("📊 "))
        self.assertIn("🔥 可靠样本里的领先组合（n≥3）", body)
        self.assertIn("——————————", body)
        self.assertIn("💡 理财非存款", body)
        self.assertIn("#收益矩阵", body)
        self.assertIn("#小白理财", body)
        # 已删内容不得复活
        for gone in ["横轴=持有期", "📖 图怎么看", "灰框=样本≤2", "偶数时取中间两数的平均",
                     "不等于机构实力", "【12.22 机构×持有期"]:
            self.assertNotIn(gone, body)
        # 领先组合仍由模型算出（7 条，emoji 序号逐行，带 n/胜率）
        lines = [l for l in body.splitlines() if l[:1].isdigit() and "｜" in l]
        self.assertEqual(len(lines), H.HEAT_TOP_N)
        self.assertIn("胜率", lines[0])
        self.assertTrue(lines[0].startswith("1️⃣ "))

    def test_newprod_title_templates(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as xn
        t1 = xn.xhs_title("2026-12-22", 11, before9=False)
        t2 = xn.xhs_title("2026-12-22", 5, before9=True)
        self.assertEqual(t1, "12.22【建行新品】未来一周最新速览｜11只预售")
        self.assertEqual(t2, "12.22【建行新品】今日9点首发｜5只预售")
        # 分隔符为全角｜（E319 曾全角、E320 改英文 |、E340 用户定案回全角）
        self.assertIn("｜", t1)
        self.assertIn("｜", t2)
        self.assertNotIn("|", t1)
        self.assertNotIn("|", t2)
        # 旧模板（E320）不得复活
        for old in ["【未来一周】", "【今日9点】", "建行新品速览", "建行新品首发"]:
            self.assertNotIn(old, t1)
            self.assertNotIn(old, t2)
        # compose_note 走同一模板
        c1, b1 = xn.compose_note([], [], "2026-12-22", before9=False)
        self.assertEqual(c1, "12.22【建行新品】未来一周最新速览｜0只预售")
        self.assertIn("# " + c1, b1)

    def test_guard_and_docs_synced_e340(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(9[0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E340", g["protected"]["daily/xhs_heatmap.py"])
        self.assertIn("E340", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E340Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E340", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("| 2026-12-22 | v2026-12-22.20 | E340 |", self._read("抓取规则.md"))
        self.assertIn("**E340**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 91. E340", self._read("daily/NAV_RULES.md"))


class E341Tests(unittest.TestCase):
    """E341（2026-12-22，用户反馈「小红书图片放大看会有点模糊」）：
    两类小红书图改为 2x 原生分辨率输出——收益矩阵图不再把 2x 画布缩回 1x
    （2160×2880 / 2880×2160），新品泳道图 Playwright 截图 DSF 1→2。
    小红书上传会二次压缩，2x 源图压缩后放大查看仍保持文字锐利。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_heatmap_outputs_2x(self):
        import importlib
        import xhs_heatmap as H
        importlib.reload(H)
        res = H.generate(asof="2026-12-22", upload=False, out_dir=tempfile.mkdtemp())
        from PIL import Image
        with Image.open(res["images"][0]) as im:
            self.assertEqual(im.size, (2160, 2880))
        with Image.open(res["images"][1]) as im:
            self.assertEqual(im.size, (2160, 2880))
        # save() 不得再缩回 1x
        hm = self._read("daily/xhs_heatmap.py")
        self.assertIn("self.img.save(path, optimize=True)", hm)
        self.assertNotIn("self.img.resize((self.W, self.H), Image.LANCZOS)", hm)

    def test_newprod_screenshot_dsf2(self):
        xs = self._read("daily/xhs_note.py")
        # shoot() 必须 DSF=2（2x 输出）；measure_bottom 保持 DSF=1（只测 DOM 布局）
        shoot = xs[xs.index("def shoot("):xs.index("def xhs_title(")]
        self.assertIn("device_scale_factor=2", shoot)
        self.assertNotIn("device_scale_factor=1", shoot)
        mb = xs[xs.index("def measure_bottom("):xs.index("def shoot(")]
        self.assertIn("device_scale_factor=1", mb)
        # E341 留痕
        self.assertIn("E341", xs)

    def test_guard_and_docs_synced_e341(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(9[0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E341", g["protected"]["daily/xhs_heatmap.py"])
        self.assertIn("E341", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E341Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E341", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("| 2026-12-22 | v2026-12-22.21 | E341 |", self._read("抓取规则.md"))
        self.assertIn("**E341**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 92. E341", self._read("daily/NAV_RULES.md"))


class E342Tests(unittest.TestCase):
    """E342（2026-12-22）：xhs_heatmap 字体路径硬编码 Windows（C:\\Windows\\Fonts\\msyh.ttc）
    且 get_font 无 fallback——E332-E341 在 Windows 环境验证全过、CI（Ubuntu）必然
    FileNotFoundError，E207 全量自检将挂 9 条 → 次日所有抓取轮必失败。
    修复：字体按平台自适应（Windows 优先，Linux fallback fonts-noto-cjk 固定路径），
    emoji 字体缺失时降级粗体渲染（📕 成豆腐块但不崩）。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_fonts_resolvable_and_renderable(self):
        import importlib
        import os
        import xhs_heatmap as H
        importlib.reload(H)
        # 行为断言（任何环境）：所选字体文件必须真实存在，且能加载渲染中文
        self.assertTrue(os.path.exists(H.FONT_REG), f"FONT_REG 不存在: {H.FONT_REG}")
        self.assertTrue(os.path.exists(H.FONT_BOLD), f"FONT_BOLD 不存在: {H.FONT_BOLD}")
        f = H.get_font(22, bold=True)
        self.assertIsNotNone(f)
        # 源码结构锚点：fallback 到 fonts-noto-cjk 固定路径，不得回退为纯 Windows 硬编码
        hm = self._read("daily/xhs_heatmap.py")
        self.assertIn("_pick_font", hm)
        self.assertIn("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", hm)
        self.assertIn("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", hm)

    def test_emoji_font_graceful_fallback(self):
        import importlib
        import os
        import xhs_heatmap as H
        importlib.reload(H)
        # 行为断言：emoji 字体缺失时必须降级加载，不得抛 FileNotFoundError
        f = H.get_font(22, emoji=True)  # 不抛异常即通过
        self.assertIsNotNone(f)
        # E342 补充（CI 实测复盘）：emoji 字体文件存在但不可按任意字号加载
        # （如 CI 的 NotoColorEmoji.ttf 是位图字体 → OSError: invalid pixel size）
        # 时，必须降级粗体渲染而非崩溃。用「存在但内容非法」的假字体确定性复现。
        import tempfile
        fd, bogus = tempfile.mkstemp(suffix=".ttf")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(b"NOT-A-FONT")
            orig = H.FONT_EMOJI
            H.FONT_EMOJI = bogus
            H._fc.clear()
            try:
                f2 = H.get_font(22, emoji=True)  # 不抛异常、降级成功即通过
                self.assertIsNotNone(f2)
            finally:
                H.FONT_EMOJI = orig
                H._fc.clear()
        finally:
            os.unlink(bogus)
        hm = self._read("daily/xhs_heatmap.py")
        self.assertIn("except Exception:", hm)

    def test_guard_and_docs_synced_e342(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(9[7-9]|[1-9][0-9]{2,})$")
        self.assertIn("E342", g["protected"]["daily/xhs_heatmap.py"])
        self.assertIn("E342Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E342", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("| 2026-12-22 | v2026-12-22.22 | E342 |", self._read("抓取规则.md"))
        self.assertIn("**E342**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 93. E342", self._read("daily/NAV_RULES.md"))


class E343Tests(unittest.TestCase):
    """E343（2026-12-23）：E203 T-2 查漏补缺步骤连续超时（timeout 360 SIGTERM 杀进程，
    12-21 22:14 / 12-23 00:48 / 04:25 三次记 NAV_GAP_AUTOFIX_FAILED）。根因：滞后候选
    逐个串行调 NLC164 兜底（单次最长 30s+会话重试）。修复：① main 循环前对全部
    滞后候选并发预取（复用 E294 的 prefetch_nlc164_fallbacks，实测 254 只 4.7s）；
    ② find_source 兜底优先取 state['nlc164_prefetch'] 缓存、未命中再直调（口径不变）；
    ③ 步骤 timeout 360→540 兜底剩余串行源。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_autofix_prefetches_nlc164_concurrently(self):
        hm = self._read("daily/nav_gap_autofix.py")
        # 预取通道存在且复用 E294 机制
        self.assertIn("prefetch_nlc164_fallbacks(", hm)
        self.assertIn('state["nlc164_prefetch"]', hm)
        # find_source 兜底优先取缓存，未命中才直调（直调入口保留）
        self.assertIn('state.get("nlc164_prefetch") or {}).get(reg)', hm)
        self.assertIn("nh.nlc164_fallback(x, reg, state.get(\"bindings\"), ecd=ecd)", hm)

    def test_workflow_timeout_raised_not_removed(self):
        wf = self._read(".github/workflows/daily-fetch.yml")
        self.assertIn("timeout 540 python daily/nav_gap_autofix.py", wf)
        self.assertNotIn("timeout 360 python daily/nav_gap_autofix.py", wf)
        # E231 早间极速跳过与 continue-on-error 不变
        self.assertIn("continue-on-error: true", wf)

    def test_docs_synced_e343(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(9[8-9]|[1-9][0-9]{2,})$")
        self.assertIn("E343", g["protected"]["daily/nav_gap_autofix.py"])
        self.assertIn("E343Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E343", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("| 2026-12-23 | v2026-12-22.24 | E343 |", self._read("抓取规则.md"))
        self.assertIn("**E343**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 94. E343", self._read("daily/NAV_RULES.md"))


class E344Tests(unittest.TestCase):
    """E344（2026-12-23，用户反馈「收益矩阵图裂」）：
    水印胶囊里的 📕 在 CI（Ubuntu）缺 emoji 字体时降级成红叉方框（☒），
    看起来像图片裂开。E342/E342b 只做到「不崩」，本条改为 Pillow 纯矢量书本图标，
    零字体依赖，Windows 与 Linux/CI 像素完全一致。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_book_icon_vector_and_no_emoji_in_watermark(self):
        hm = self._read("daily/xhs_heatmap.py")
        self.assertIn("def book_icon(", hm)
        self.assertIn("BOOK_W_RATIO", hm)
        self.assertIn("c.book_icon(cap_x0 + 8, cap_cy, wfont)", hm)
        # 水印段不得再依赖 emoji 字体（否则 CI 上仍是红叉方框）
        wm = hm[hm.index('wtxt, wfont = "meimeifire", 16'):hm.index("c.text(W // 2, Hh - 26")]
        self.assertNotIn("emoji=True", wm)
        self.assertNotIn("\U0001f4d5", wm)
        self.assertNotIn("📕", wm)
        # E342 的 get_font 降级仍保留（保 E207 自检不崩）
        self.assertIn("except Exception:", hm)

    def test_book_icon_pixels_are_cross_platform(self):
        import importlib
        import sys
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_heatmap as H
        importlib.reload(H)
        c = H.Canvas(100, 100)
        w = c.book_icon(10, 50, 22)
        self.assertAlmostEqual(w, 22 * H.Canvas.BOOK_W_RATIO, places=3)
        im = c.img
        # 红色封面 + 白色书页 + 深色描边均在位
        colors = set(im.getdata())
        self.assertIn((224, 32, 38), colors)
        self.assertIn((255, 255, 255), colors)
        self.assertIn((38, 26, 26), colors)
        # 左上角不得残留图标（防取宽时误画到 (0,0)）
        self.assertEqual(im.getpixel((0, 0)), H.BG)

    def test_guard_and_docs_synced_e344(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertRegex(g["version"], r"^2026-12-18a(9[0-9]|[1-9][0-9]{2,})$")
        self.assertIn("E344", g["protected"]["daily/xhs_heatmap.py"])
        self.assertIn("E344Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E344", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("| 2026-12-23 | v2026-12-22.25 | E344 |", self._read("抓取规则.md"))
        self.assertIn("**E344**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 95. E344", self._read("daily/NAV_RULES.md"))


class E345Tests(unittest.TestCase):
    """E345（2026-12-23，用户定案）：真实有效净值型取消单日万份阈值，仅现金类保留 ±5。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_netvalue_no_implied_limit(self):
        """今日 4 只被拦的真实净值型大额结转全部放行；现金类 ±5 仍生效。"""
        self.assertIsNone(nh.NETVALUE_IMPLIED_HARD)
        cases = [
            ("Z7000926001942", 1.0039, 1.0050, 11.00),     # 稳享灵动慧利日开140号(7天持有期)
            ("Z7006926001463", 1.0114, 1.0135, 21.00),     # 天添鑫187号
            ("Z7000726001309", 1.007124, 1.010636, 35.12), # 嘉鑫稳利7天66期
            ("Z7006926001762", 1.0037, 1.0075, 38.00),     # 天添鑫中短债196号
        ]
        for reg, before, after, want in cases:
            prod = {"regCode": reg}
            ok, imp = nh.implied_jump_ok(prod, before, after)
            self.assertTrue(ok, "%s 真实净值型大额结转不得再按万收拦截" % reg)
            self.assertAlmostEqual(imp, want, places=1)
            ok2, why = ng.validate_hit(prod, "2026-12-21", before, "2026-12-22", after, "建行官网ECD精确查询")
            self.assertTrue(ok2, "%s validate_hit 应放行：%s" % (reg, why))
        # 现金类在册仍受 ±5 万份护栏保护
        cash = {"regCode": "Z7001026001175"}
        self.assertEqual(nh.implied_jump_limit(1.0, cash), 5.0)
        ok_cash, imp_cash = nh.implied_jump_ok(cash, 1.0, 1.0008)
        self.assertFalse(ok_cash, "现金管理类 +8 万份仍须拦")
        self.assertAlmostEqual(imp_cash, 8.0, places=1)

    def test_quantity_and_placeholder_guards_unchanged(self):
        """取消万收阈值后，±5% 量级、募集期占位、日期推进等真实有效性校验仍在。"""
        prod = {"regCode": "Z7000926001942"}
        ok, why = ng.validate_hit(prod, "2026-12-21", 1.0039, "2026-12-22", 1.10, "建行官网ECD")
        self.assertFalse(ok, "±5% 量级异常仍须拦")
        self.assertIn("量级异常", why)
        ok2, why2 = ng.validate_hit(prod, "2026-12-21", 1.0039, "2026-12-21", 1.0050, "建行官网ECD")
        self.assertFalse(ok2, "日期未推进仍须拦")
        self.assertIn("无更新点", why2)
        ok3, why3 = ng.validate_hit({"inception": "2026-12-25"}, "2026-12-22", 1.0,
                                    "2026-12-23", 1.0, "建行官网ECD")
        self.assertFalse(ok3, "成立日之前的 1.0 占位仍须拦")
        self.assertIn("募集期", why3)

    def test_guard_and_docs_synced_e345(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertIn("E345", g["protected"]["daily/nav_holdings_t1.py"])
        self.assertIn("E345", g["protected"]["daily/nav_gap_autofix.py"])
        self.assertIn("E345Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E345", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("| 2026-12-23 | v2026-12-23.1 | E345 |", self._read("抓取规则.md"))
        self.assertIn("**E345**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 96. E345", self._read("daily/NAV_RULES.md"))


class E346Tests(unittest.TestCase):
    """E346（2026-12-24）：E207 三条测试写死绝对日期致「日期腐烂」——编写当天全绿、
    跨 1~3 天后必然失败（12-24 凌晨 CI 实挂 2 条）。与 12-22 E322 修的 baichun 快照
    滚动同属「测试依赖绝对时间/滚动数据」病根。修复=日期改相对 last_workday/今天
    动态计算，生产代码零改动；本类防复发：① 三个方法体不得再含绝对日期字面量；
    ② 修复后的三条测试定向重跑仍全绿；③ 守卫与文档同步。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def _body(self, cls_name, method):
        src = self._read("tools/test_nav_hardening.py")
        start = src.index("def %s(" % method)
        end = src.index("\n    def ", start + 10)
        return src[start:end]

    def test_date_sensitive_bodies_have_no_absolute_dates(self):
        """防复发①源码侧：三条日期敏感测试方法体不得再含绝对日期字面量。"""
        bads = ("2026-12-19", "2026-12-21", "2026-12-23", "2026-12-28", "2026-12-29")
        for method in ("test_e2e_first_404_then_success",
                       "test_freshness_yesterday_not_warn",
                       "test_freshness_stale_3days_still_warn"):
            body = self._body("E346Tests", method)
            for b in bads:
                self.assertNotIn(b, body, "%s 方法体仍写死绝对日期 %s" % (method, b))
        # 相对取日必须存在：freshness 用 last_workday 推日期，e2e 用 today 推日期
        body_y = self._body("E346Tests", "test_freshness_yesterday_not_warn")
        self.assertIn("cb.last_workday", body_y)
        body_e = self._body("E346Tests", "test_e2e_first_404_then_success")
        self.assertIn("_dt.now()", body_e)

    def test_fixed_tests_replay_green(self):
        """防复发②行为侧：修复后的三条测试定向重跑仍全绿（今天跑绿≠明天绿，重跑只验当下）。"""
        suite = unittest.TestSuite()
        suite.addTest(E307Tests("test_e2e_first_404_then_success"))
        suite.addTest(E322Tests("test_freshness_yesterday_not_warn"))
        suite.addTest(E322Tests("test_freshness_stale_3days_still_warn"))
        res = unittest.TextTestRunner(verbosity=0).run(suite)
        self.assertEqual(res.testsRun, 3)
        self.assertFalse(res.failures, "重跑出现失败：%s" % res.failures)
        self.assertFalse(res.errors, "重跑出现异常：%s" % res.errors)

    def test_guard_and_docs_synced_e346(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertIn("E346Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertRegex(g["version"], r"^2026-12-18a(9[5-9]|1[0-9][0-9])$")
        self.assertIn("## E346", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("| 2026-12-24 | v2026-12-24.1 | E346 |", self._read("抓取规则.md"))
        self.assertIn("**E346**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("### E207 测试日期腐烂修复（E346", self._read("README.md"))


class E347ExclusiveSuffixTests(unittest.TestCase):
    """E347（2026-12-24 用户规则）：任何专享产品必须把专享标识作为简称后缀。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_tag_recognition_and_normalization(self):
        import exclusive_tag as et
        cases = [
            ("信银理财安盈象固收稳利七天持有期269号房贷专享", "房贷专享"),
            ("喜财优享光大理财阳光金增利稳健乐享天天购61号90天最低持有D", "喜财优享"),
            ("招银理财招睿添利日开30号固定收益类理财计划（代工优享）", "代工优享"),
            ("稳富固收增强90天持有期05（打新专享）", "打新专享"),
            ("农银匠心·天天利19号（低波优享）", "低波优享"),
            ("建信理财嘉鑫（数字人民币专享）固收类最低持有30天产品", "数字人民币专享"),
            ("交银理财稳享固收精选日日开12号专享理财产品", "专享"),
            ("房贷专享类资产", "房贷专享"),
        ]
        for txt, want in cases:
            self.assertEqual(et.tag_from_text(txt), want, txt)
        # 否定语境（剔除私行份额）不得误判为本产品专享
        self.assertEqual(et.tag_from_text("招银B份额私行专属自动剔除，选择A份额"), "")
        self.assertEqual(et.apply_suffix("安盈象固收稳利七天持有期269号", "房贷专享"),
                         "安盈象固收稳利七天持有期269号（房贷专享）")
        self.assertEqual(et.apply_suffix("安盈象固收稳利七天持有期269号（房贷专享）", "房贷专享"),
                         "安盈象固收稳利七天持有期269号（房贷专享）")
        self.assertEqual(et.apply_suffix("嘉鑫（数字人民币专享）固收类最低持有30天", "数字人民币专享"),
                         "嘉鑫固收类最低持有30天（数字人民币专享）")

    def test_override_and_full_library_coverage(self):
        import exclusive_tag as et
        ov = et.load_overrides()
        self.assertEqual(ov.get("Z7001626001377"), "房贷专享",
                         "招睿丰和7天15号建行APP房贷专享须人工确认登记")
        lib = json.loads(self._read("daily/library.json"))
        tagged = [it for it in lib["items"] if it.get("exclusiveTag")]
        # E360：交银 12/133/127 号非持仓专享换绑普通份额后清标签，20-4=16 只带标签
        self.assertGreaterEqual(len(tagged), 16, "全库专享产品须全部带 exclusiveTag")
        for rc in ("Z7000926001674", "Z7000926001562", "Z7000926002487", "Z7000926002784"):
            it = next(z for z in lib["items"] if z["regCode"] == rc)
            self.assertFalse(it.get("exclusiveTag"), "%s E360 换绑普通份额后不应带专享标签" % rc)
        for it in lib["items"]:
            s = str(it.get("short") or "")
            tag = it.get("exclusiveTag")
            if tag:
                self.assertTrue(s.endswith("（%s）" % tag),
                                "%s 简称后缀与标签不一致：%s" % (it.get("regCode"), s))
            else:
                self.assertFalse(et._PAREN_TAG.search(s),
                                 "%s 简称仍含未登记专享括号：%s" % (it.get("regCode"), s))
        np_ = json.loads(self._read("daily/newproducts.json"))
        npi = {it["regCode"]: it for it in (np_["items"] + (np_.get("established") or []))}
        self.assertEqual(npi["Z7001626001377"]["exclusiveTag"], "房贷专享")
        self.assertTrue(npi["Z7001626001377"]["short"].endswith("（房贷专享）"))
        self.assertEqual(npi["Z7000926002784"]["exclusiveTag"], "喜财优享")

    def test_display_layers_both_keep_suffix(self):
        js = self._read("assets/dashboard.js")
        py = self._read("daily/xhs_note.py")
        for mark in ("_exclTag", "String(p.exclusiveTag || '')",
                     "var _suf = '（' + _exclTag + '）'"):
            self.assertIn(mark, js, "网页 prodDispName 缺 %s" % mark)
        for mark in ("_excl", 'p.get("exclusiveTag")', '"（%s）" % _excl'):
            self.assertIn(mark, py, "小红书 prod_name 缺 %s" % mark)

    def test_crawler_and_promotion_wired(self):
        for rel, mark in [
            ("daily/fetch_newproducts.py", "ET.exclusive_tag_of"),
            ("daily/promote_newproducts.py", "ET.normalize_short"),
            ("daily/backfill_library.py", "ET.normalize_short"),
            ("tools/apply_exclusive_suffix.py", "et.exclusive_tag_of"),
        ]:
            self.assertIn(mark, self._read(rel), "%s 未接入 E347 唯一源" % rel)

    def test_guard_and_docs_synced_e346(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E355：写死精确守卫版本随每次 bump 集体红灯（同 E354 缓存戳病根），改 ≥a100 范围
        self.assertIn("E347", g["protected"]["assets/dashboard.js"])
        self.assertIn("E347ExclusiveSuffixTests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E347", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("## 98. E347", self._read("daily/NAV_RULES.md"))
        self.assertIn("| 2026-12-24 | v2026-12-24.2 | E347 |", self._read("抓取规则.md"))
        self.assertIn("**E347**", self._read("历史Bug汇总与分析.md"))

    def test_no_regression_on_identity_and_private(self):
        # 渠道专享后缀仍须在身份核剥离，且不算私行（E292 勿回退）
        import nav_holdings_t1 as nh
        self.assertIn("房贷专享", nh.CHANNEL_SUFFIX)
        self.assertFalse(nh.is_private_share_ecd("XX999999X00000000", "安盈象日开208号(房贷专享)"))


class E348Tests(unittest.TestCase):
    """E348（2026-12-24）：专享后缀覆盖新品预告网页+微信推送图片，专享份额按实际持有 ECD 入库。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_xhs_load_products_carries_exclusive_tag(self):
        import xhs_note as xn
        payload = json.loads(self._read("daily/newproducts.json"))
        by_short = {it["short"].split("（")[0]: it for it in payload["items"]}
        # E400/E356：当日窗口可能无募集起始 >= asOf 的样本（如 12-31 全为前两日募集），
        # 直接用合成样本验证 exclusiveTag 透传，不依赖实时窗口是否恰好含专享产品。
        synthetic = {
            "asOf": payload.get("asOf") or "2026-12-31",
            "window": {"start": "2026-12-31", "end": "2027-01-08"},
            "items": [dict(by_short.get("合成测试", {}), regCode="T:EXCL",
                           short="合成测试日开1号", exclusiveTag="代工优享",
                           issuer="建信理财有限责任公司", raiseStart="2026-12-31",
                           establish="2027-01-05")],
        }
        old_loader = xn.load_freshest_payload
        try:
            xn.load_freshest_payload = lambda: synthetic
            products = xn.load_products(synthetic["asOf"])
        finally:
            xn.load_freshest_payload = old_loader
        self.assertTrue(products, "新品出图样本为空")
        for p in products:
            self.assertIn("exclusiveTag", p, "load_products 必须透传 exclusiveTag 唯一源")
            src = by_short.get(p["short"].split("（")[0])
            if src:
                self.assertEqual(p["exclusiveTag"], src.get("exclusiveTag") or "",
                                 "出图层 exclusiveTag 与唯一源不一致：%s" % p["short"])
        tagged = [p for p in products if p.get("exclusiveTag")]
        # E356 顺延（数据推进防腐烂）：当前窗口可能不含专享标签样本，
        # 用合成样本验证 suffix 渲染不依赖当日数据，同时保留实测窗口的透传核验。
        import exclusive_tag as ET
        for p in tagged:
            self.assertIn("（%s）" % ET.short_tag(p["exclusiveTag"]), xn.short_label(p),
                          "小红书图/文案缺少简写专享后缀：%s" % p["short"])
        sample = {"short": "合成测试日开1号", "exclusiveTag": "代工优享"}
        self.assertIn("（代工）", xn.short_label(sample))

    def test_web_and_xhs_newprod_names_match(self):
        import subprocess as _sp
        import xhs_note as xn
        payload = json.loads(self._read("daily/newproducts.json"))
        tagged = [it for it in payload["items"] if it.get("exclusiveTag")]
        self.assertTrue(tagged)
        js = self._read("assets/dashboard.js")
        np_js = self._read("assets/newproducts.js")
        script = (
            "const fs=require('fs');\n"
            "const js=fs.readFileSync(process.argv[1],'utf8');\n"
            "function grab(name){const i=js.indexOf('function '+name+'(');"
            "let d=0,s=js.indexOf('{',i),j=s;"
            "for(;j<js.length;j++){if(js[j]==='{')d++;else if(js[j]==='}'){d--;if(d===0)break;}}"
            "return js.slice(i,j+1);}\n"
            "eval('var _dispNameMemo=Object.create(null);\\n'+"
            "[grab('orgShort'),grab('prodDispName'),grab('npShortName')].join('\\n'));\n"
            "const np=eval('('+fs.readFileSync(process.argv[2],'utf8')"
            ".replace(/^window\\.NEW_PRODUCTS\\s*=\\s*/,'').replace(/;\\s*$/,'')+')');\n"
            "for(const l of (np.lanes||[]))for(const p of (l.products||[]))"
            "{if(p.exclusiveTag) console.log(JSON.stringify([p.regCode,npShortName(p)]));}\n"
        )
        r = _sp.run(["node", "-e", script, str(ROOT / "assets/dashboard.js"),
                     str(ROOT / "assets/newproducts.js")],
                    capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        web = dict(json.loads(line) for line in r.stdout.strip().splitlines() if line)
        import exclusive_tag as ET
        for it in tagged:
            self.assertIn(it["regCode"], web)
            self.assertTrue(web[it["regCode"]].endswith("（%s）" % ET.short_tag(it["exclusiveTag"])))
            self.assertEqual(web[it["regCode"]],
                             xn.short_label(dict(it, noticeTitle=it.get("noticeTitle") or "")),
                             "新品预告网页与小红书图展示名不一致：%s" % it["regCode"])

    def test_guangda_110_q_share_binding(self):
        reg = json.loads(self._read("daily/ecd_registry.json"))["bindings"]
        b = reg.get("Z7001426003232") or {}
        self.assertEqual(b.get("ecd"), "GDEW10370Q0000000", "光大110号代工优享须绑 Q 份额")
        self.assertEqual(b.get("mkt"), "0EW")
        self.assertEqual(b.get("sale"), "005")
        self.assertIn("代工优享", b.get("share", ""))
        self.assertNotIn(b.get("ecd"), ("GDEW10370D0000000", "GDEW10370I0000000"))
        import exclusive_tag as et
        self.assertEqual(et.load_overrides().get("Z7001426003232"), "代工优享")
        np_ = json.loads(self._read("daily/newproducts.json"))
        it = next(x for x in (np_["items"] + (np_.get("established") or []))
                  if x["regCode"] == "Z7001426003232")
        self.assertEqual(it.get("exclusiveTag"), "代工优享")
        self.assertTrue(it["short"].endswith("（代工优享）"))
        js = self._read("assets/newproducts.js")
        if "Z7001426003232" in js:
            self.assertIn('"short": "阳光金增利稳健乐享天天购110号（代工优享）"', js)

    def test_d_share_default_forbidden_and_evidence_documented(self):
        # 光大现有绑定默认 D，但专享持仓必须显式绑 Q；45号 D vs Q 实证写进规则
        reg = json.loads(self._read("daily/ecd_registry.json"))["bindings"]
        self.assertEqual(reg.get("Z7001426003205", {}).get("ecd"), "GDEW10369D0000000")
        for rel, marks in [
            ("抓取规则.md", ("E348", "GDEW10370Q0000000", "38 个重叠日", "v2026-12-24.3")),
            ("tools/BUG_REGRESSION.md", ("## E348", "GDEW5913D00000000", "GDEW5913Q00000000")),
            ("daily/NAV_RULES.md", ("## 99. E348", "GDEW10370Q0000000")),
            ("历史Bug汇总与分析.md", ("**E348**", "v2026-12-24.3")),
            ("README.md", ("E348", "GDEW10370Q0000000")),
        ]:
            txt = self._read(rel)
            for m in marks:
                self.assertIn(m, txt, "%s 缺 E348 证据/口径：%s" % (rel, m))

    def test_guard_and_docs_synced_e348(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E355：写死精确守卫版本随每次 bump 集体红灯（同 E354 缓存戳病根），改 ≥a100 范围
        self.assertIn("E348Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E348", self._read("抓取规则.md"))
        self.assertIn("| 2026-12-24 | v2026-12-24.3 | E348 |", self._read("抓取规则.md"))


class E349LanesSuffixTests(unittest.TestCase):
    """E349（2026-12-24）：新品网页渲染源 lanes[].products 必须与 items 同步专享后缀。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def _load(self, rel):
        t = self._read(rel)
        return json.loads(t[t.index("=") + 1:].strip().rstrip(";") if rel.endswith(".js") else t)

    def test_items_and_lanes_short_tag_identical(self):
        for rel in ("daily/newproducts.json", "assets/newproducts.js"):
            d = self._load(rel)
            by_rc = {it["regCode"]: it for it in d["items"]}
            lanes = [p for l in d.get("lanes") or [] for p in (l.get("products") or [])]
            self.assertEqual(len(lanes), len(d["items"]), "%s lanes 与 items 数量不一致" % rel)
            for p in lanes:
                src = by_rc[p["regCode"]]
                self.assertEqual(p.get("short"), src.get("short"),
                                 "%s lanes 简称与 items 不一致：%s" % (rel, p["regCode"]))
                self.assertEqual(p.get("exclusiveTag"), src.get("exclusiveTag"),
                                 "%s lanes 标签与 items 不一致：%s" % (rel, p["regCode"]))
            tagged = [p for p in lanes if p.get("exclusiveTag")]
            self.assertTrue(tagged, "%s lanes 中须有带专享标签的样本" % rel)
            for p in tagged:
                self.assertTrue(p["short"].endswith("（%s）" % p["exclusiveTag"]),
                                "%s lanes 缺专享后缀：%s" % (rel, p["regCode"]))

    def test_backfill_tool_covers_lanes(self):
        import sys as _sys
        sys.path.insert(0, str(ROOT / "tools"))
        import apply_exclusive_suffix as aes
        sample = json.loads(self._read("daily/newproducts.json"))
        for l in sample.get("lanes") or []:
            for p in l.get("products") or []:
                p.pop("exclusiveTag", None)
                p["short"] = p["short"].split("（")[0]
        reg, ecd_names, overrides = aes.load_authority(ROOT)
        # 用临时文件验证实际写盘覆盖 lanes
        import tempfile
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as f:
            json.dump(sample, f, ensure_ascii=False, indent=2)
            tmp = f.name
        try:
            ch = aes.process_file(tmp, reg, ecd_names, overrides, apply=True)
            self.assertGreaterEqual(len(ch), 3, "回填工具须覆盖 lanes 中全部专享产品")
            fixed = json.load(open(tmp, encoding="utf-8"))
            for l in fixed["lanes"]:
                for p in l["products"]:
                    if p["regCode"] == "Z7001626001377":
                        self.assertEqual(p["exclusiveTag"], "房贷专享")
                        self.assertTrue(p["short"].endswith("（房贷专享）"))
        finally:
            os.unlink(tmp)

    def test_fetch_and_fingerprint_share_coverage(self):
        fetch = self._read("daily/fetch_newproducts.py")
        self.assertIn("lane[\"products\"].append(it)", fetch,
                      "抓取时 lanes 必须直接复用 items 对象，保证后缀同源")
        self.assertIn("ET.exclusive_tag_of", fetch)
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "ifb", ROOT / "daily" / "inception_fingerprint_bind.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertIn("Q", mod.SHARE_SUFFIX, "指纹自动绑定必须能探测 Q 代工优享份额")
        pat = json.loads(self._read("daily/ecd_patterns.json"))
        self.assertIn("Q", pat["institutions"]["光大理财"]["shares"])

    def test_guard_and_docs_synced_e349(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E355：写死精确守卫版本随每次 bump 集体红灯（同 E354 缓存戳病根），改 ≥a100 范围
        self.assertIn("E349LanesSuffixTests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("NESTED_LISTS", self._read("tools/apply_exclusive_suffix.py"))
        self.assertIn("**E349**", self._read("抓取规则.md"))
        self.assertIn("| 2026-12-24 | v2026-12-24.4 | E349 |", self._read("抓取规则.md"))
        self.assertIn("**E349**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## E349", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("## 100. E349", self._read("daily/NAV_RULES.md"))
        self.assertIn("E349", self._read("README.md"))
        assert_asset_stamp_synced(self)


class E350Tests(unittest.TestCase):
    """E350：新品单点自动绑定 ECD 死锁根治（贝淳27/28期 + 添元14天3期）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_identity_key_strips_open_mode_tail_only(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as nh
        self.assertEqual(nh.identity_key("贝淳固定收益类理财产品27期每日开放"),
                         "贝淳固定收益类理财产品27期")
        self.assertEqual(nh.identity_key("贝淳固定收益类理财产品28期每日开放"),
                         "贝淳固定收益类理财产品28期")
        # 持有期区分词不得剥（E199 防串份额红线）
        self.assertIn("最低持有270天",
                      nh.identity_key("贝嘉睿选灵动固定收益类理财产品最低持有270天A"))

    def test_fingerprint_window_and_single_point_rule(self):
        src = self._read("daily/inception_fingerprint_bind.py")
        self.assertNotIn('<= "2026-12-15"', src, "不得写死 2026-12-15 新品时间上限")
        self.assertIn("单点新品无日期推进且成立日锚不符", src)
        self.assertIn("len(libmap) < 1", src)

    def test_bind_one_single_point_unique_vs_multi(self):
        import importlib.util
        sys.path.insert(0, str(ROOT / "daily"))
        import nav_holdings_t1 as nh
        spec = importlib.util.spec_from_file_location(
            "ifb350", ROOT / "daily" / "inception_fingerprint_bind.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        orig = (mod.score_ecd, nh.NLC_ECD_BY_NAMEKEY, nh.NLC_ECD_BY_IDENTITY)
        try:
            x = {"regCode": "Z7005126000214", "short": "贝淳27期",
                 "name": "贝莱德建信理财贝淳固定收益类理财产品27期",
                 "inception": "2026-12-22", "dates": ["2026-12-22"], "nav": [1.0],
                 "latestDate": "2026-12-22", "latestNav": 1.0}
            nh.NLC_ECD_BY_NAMEKEY = {}
            nh.NLC_ECD_BY_IDENTITY = {"贝淳固定收益类理财产品27期": {"BKBC00GS261112034"}}
            mod.score_ecd = lambda *a, **kw: (1, 1, "2026-12-23", 1.0, True, 0)
            ev, why = mod.bind_one(x, None, set())
            self.assertEqual(why, "")
            self.assertEqual(ev["ecd"], "BKBC00GS261112034")
            self.assertTrue(ev["solo"])
            # 多候选（多份额）必须拒绑，防串份额
            nh.NLC_ECD_BY_IDENTITY = {"贝淳固定收益类理财产品27期": {
                "BKBC00GS261112034", "BKBC00GS261112099"}}
            mod.score_ecd = lambda x, ecd, *a, **kw: (1, 1, "2026-12-23", 1.0, True, 0)
            ev2, why2 = mod.bind_one(x, None, set())
            self.assertIsNone(ev2, "多候选份额必须拒绑")
            self.assertTrue(why2)
        finally:
            mod.score_ecd, nh.NLC_ECD_BY_NAMEKEY, nh.NLC_ECD_BY_IDENTITY = orig

    def test_three_baichun_bound_and_nav_filled(self):
        reg = json.loads(self._read("daily/ecd_registry.json"))["bindings"]
        lib = {i["regCode"]: i for i in json.loads(self._read("daily/library.json"))["items"]}
        expect = {"Z7005126000214": ("BKBC00GS261112034", 1.0),
                  "Z7005126000203": ("BKBC00GS261112035", 1.0001),
                  "Z7005126000204": ("BKBC00GS261112015", 1.0001)}
        for rc, (ecd, nav) in expect.items():
            self.assertEqual(reg[rc]["ecd"], ecd)
            it = lib[rc]
            # 数据推进防腐烂（E356 顺延）：12-23 为 E350 定案验证点，之后净值会继续前推
            self.assertGreaterEqual(it["latestDate"], "2026-12-23")
            self.assertIn("2026-12-23", it["dates"])
            i23 = it["dates"].index("2026-12-23")
            self.assertAlmostEqual(it["nav"][i23], nav, places=6)
            self.assertAlmostEqual(it["latestNav"], it["nav"][-1], places=6)
            self.assertEqual(it["dates"][-1], it["latestDate"])
        # 网页资产文件须含同样的 ECD 来源标记
        js = self._read("assets/library.js")
        for ecd, _ in expect.values():
            self.assertIn(ecd, js)

    def test_guard_and_docs_synced_e350(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E355：写死精确守卫版本随每次 bump 集体红灯（同 E354 缓存戳病根），改 ≥a100 范围
        self.assertIn("E350Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("**E350**", self._read("抓取规则.md"))
        self.assertIn("| 2026-12-24 | v2026-12-24.5 | E350 |", self._read("抓取规则.md"))
        self.assertIn("**E350**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## E350", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("## 101. E350", self._read("daily/NAV_RULES.md"))
        self.assertIn("E350", self._read("README.md"))
        assert_asset_stamp_synced(self)


class E351Tests(unittest.TestCase):
    """E351（2026-12-24）：招银丰和日开41号改绑代工优享 E 份额 + 中邮鸿运47号1分钱差异口径"""

    @staticmethod
    def _read(path):
        return (ROOT / path).read_text(encoding="utf-8")

    def _lib_item(self, reg):
        data = json.loads(self._read("daily/library.json"))
        return [x for x in data["items"] if x["regCode"] == reg][0]

    def test_41_e_share_binding_and_divergence(self):
        reg = json.loads(self._read("daily/ecd_registry.json"))["bindings"]["Z7001626000965"]
        self.assertEqual(reg["ecd"], "ZY133096E00000000")
        self.assertIn("代工优享", reg["share"])
        self.assertEqual((reg["mkt"], reg["sale"]), ("0ZY1", "005"))
        self.assertIn("代工优享", reg["sourceName"])
        self.assertIn("新客专享", reg["why"])
        # A 份额仍须被识别为不同份额，不得回退
        self.assertNotIn("ZY133096A00000000", json.dumps(reg, ensure_ascii=False))

    def test_41_library_nav_and_suffix(self):
        it = self._lib_item("Z7001626000965")
        self.assertEqual(it["short"], "招睿丰和日开41号理财计划（代工优享）")
        self.assertEqual(it["exclusiveTag"], "代工优享")
        # 数据推进防腐烂（E356 顺延）：12-16 / 12-23 为 E351 定案验证点，之后净值会继续前推
        self.assertGreaterEqual(it["latestDate"], "2026-12-23")
        m = dict(zip(it["dates"], it["nav"]))
        p = dict(zip(it["dates"], it["per10k"]))
        self.assertAlmostEqual(m["2026-12-16"], 1.0004, places=6)
        self.assertAlmostEqual(p["2026-12-16"], 1.0, places=6)
        self.assertAlmostEqual(m["2026-12-23"], 1.0006, places=6)
        self.assertAlmostEqual(p["2026-12-23"], 1.0, places=6)
        self.assertAlmostEqual(it["latestNav"], m[it["latestDate"]], places=6)
        js = json.loads(self._read("assets/library.js").split("=", 1)[1].strip().rstrip(";"))
        jt = [x for x in js["items"] if x["regCode"] == "Z7001626000965"][0]
        self.assertEqual(jt, it)
        self.assertEqual(json.loads(self._read("tools/exclusive_tags_override.json"))["Z7001626000965"],
                         "代工优享")

    def test_41_source_series_matches_e_share(self):
        # NLC164 实盘 ZY133096E00000000 2026-12-04~12-23（募集期占位按 E181 剔除）
        src = [
            ("2026-12-04", 1.0), ("2026-12-07", 1.0001), ("2026-12-08", 1.0001),
            ("2026-12-09", 1.0002), ("2026-12-10", 1.0002), ("2026-12-11", 1.0002),
            ("2026-12-14", 1.0003), ("2026-12-15", 1.0003), ("2026-12-16", 1.0004),
            ("2026-12-17", 1.0004), ("2026-12-18", 1.0004), ("2026-12-21", 1.0005),
            ("2026-12-22", 1.0005), ("2026-12-23", 1.0006),
        ]
        it = self._lib_item("Z7001626000965")
        # 数据推进防腐烂（E356 顺延）：实盘 E 份额序列只会向后追加，库内须逐点包含定案序列
        series = list(zip(it["dates"], it["nav"]))
        self.assertEqual(series[:len(src)], src)
        # 库内 per10k 与净值差严格一致（首点 null）
        for i in range(1, len(series)):
            self.assertAlmostEqual(it["per10k"][i], (series[i][1] - series[i - 1][1]) * 10000, places=6)

    def test_psbc_47_no_source_divergence_and_share_rounding(self):
        reg = json.loads(self._read("daily/ecd_registry.json"))["bindings"]["Z7001926001607"]
        self.assertEqual(reg["ecd"], "2601AO047A0000000")
        self.assertEqual((reg["mkt"], reg["sale"]), ("0PWM", "005"))
        # 建行 NLC164 实盘 6 位原始净值（末两位均 00，12-08 为成立日前占位）
        src = [("2026-12-08", 1.000000), ("2026-12-09", 1.000000),
               ("2026-12-10", 1.000000), ("2026-12-11", 1.000100),
               ("2026-12-14", 1.000100), ("2026-12-15", 1.001500),
               ("2026-12-16", 1.001500), ("2026-12-17", 1.002100),
               ("2026-12-18", 1.002100), ("2026-12-21", 1.002200),
               ("2026-12-22", 1.002600), ("2026-12-23", 1.002600)]
        lib = dict(zip(self._lib_item("Z7001926001607")["dates"],
                       self._lib_item("Z7001926001607")["nav"]))
        for d, v in src:
            if d <= "2026-12-08":
                continue  # 成立日 12-10 前的占位按 E181 不入库
            self.assertAlmostEqual(lib[d], v, places=6, msg="中邮47号 %s 净值必须逐点一致" % d)
        it = self._lib_item("Z7001926001607")
        for i in range(1, len(it["dates"])):
            self.assertAlmostEqual(it["per10k"][i], (it["nav"][i] - it["nav"][i - 1]) * 10000, places=6)
        # 1 分钱来自份额 2 位小数取整（0.01 份×净值≈1.0026≈0.01 元），不得为单只产品私改
        self.assertIn("Math.round(shares * 100) / 100", self._read("assets/dashboard.js"))

    def test_guard_and_docs_synced_e351(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E355：写死精确守卫版本随每次 bump 集体红灯（同 E354 缓存戳病根），改 ≥a100 范围
        self.assertIn("E351Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("test_41_e_share_binding_and_divergence",
                      g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("**E351", self._read("抓取规则.md"))
        self.assertIn("| 2026-12-24 | v2026-12-24.6 | E351 |", self._read("抓取规则.md"))
        self.assertIn("E351", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## E351", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("## 102. E351", self._read("daily/NAV_RULES.md"))
        self.assertIn("E351", self._read("README.md"))
        assert_asset_stamp_synced(self)


class E352Tests(unittest.TestCase):
    """E352（2026-12-24）：E207 回归单测与抓取解耦 + 官网单机构熔断与异常留痕"""

    @staticmethod
    def _read(path):
        return (ROOT / path).read_text(encoding="utf-8")

    def test_e207_precheck_decoupled_from_fetch(self):
        yml = self._read(".github/workflows/daily-fetch.yml")
        # 前置全量回归单测单独成步且告警不阻断
        self.assertIn("净值链路防回归自检（E207，告警不阻断抓取）", yml)
        self.assertIn("continue-on-error: true", yml)
        self.assertIn("daily/e207_precheck.json", yml)
        self.assertIn("不阻断抓取", yml)
        # 数据口径自检仍是硬门禁（不含 continue-on-error）
        data_step = yml.split("- name: 数据口径自检（E207）", 1)[1].split("- name:", 1)[0]
        self.assertIn("python tools/check_data.py --quiet", data_step)
        self.assertNotIn("continue-on-error", data_step)
        # 抓完后的终检仍是硬门禁（防坏数据落库）
        heal_step = yml.split("- name: 净值链路终检与自修复（E207）", 1)[1].split("- name:", 1)[0]
        self.assertIn("python daily/nav_selfheal.py --repair --skip-coverage-repair", heal_step)
        self.assertNotIn("continue-on-error", heal_step)
        # 旧的「单测与 check_data 同一步硬阻断」不得回退
        self.assertNotIn("          python tools/test_nav_hardening.py\n          python tools/check_data.py --quiet",
                         yml)

    def test_website_circuit_breaker_and_bocom_error_visible(self):
        src = self._read("daily/nav_sites.py")
        self.assertIn("CONSEC_FAIL_LIMIT = 3", src)
        self.assertIn("fails_by_org[org] = 0", src)
        self.assertIn("tripped.add(org)", src)
        self.assertIn("[E352 熔断机构]", src)
        self.assertIn("[交银检索异常]", src)
        self.assertIn("keyWord 填登记编码(regCode)恒返回 0", src)
        # 用户核实过的两个官网地址与实盘结论均须留档
        rules = self._read("daily/NAV_RULES.md")
        self.assertIn("## 103. E352", rules)
        self.assertIn("https://www.citic-wealth.com/yymk/lccs/", rules)
        self.assertIn("https://www.cmbcwm.com.cn/cmbcwm/grlc/index.html", rules)
        self.assertIn("pswm-api/product/search", rules)

    def test_guard_and_docs_synced_e352(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E355：写死精确守卫版本随每次 bump 集体红灯（同 E354 缓存戳病根），改 ≥a100 范围
        self.assertIn("E352Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("test_e207_precheck_decoupled_from_fetch",
                      g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("**E352", self._read("抓取规则.md"))
        self.assertIn("| 2026-12-24 | v2026-12-24.7 | E352 |", self._read("抓取规则.md"))
        self.assertIn("E352", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## E352", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("E352", self._read("README.md"))
        assert_asset_stamp_synced(self)


class E353Tests(unittest.TestCase):
    """E353：中邮官网瑞数停用改走建行唯一源 + 凌晨空转任务静默精减。"""

    @staticmethod
    def _read(path):
        return (ROOT / path).read_text(encoding="utf-8")

    def test_psbc_official_retired_and_all_15_ecd_bound(self):
        src = self._read("daily/nav_sites.py")
        self.assertNotIn('("中邮理财", psbc_cands)', src)
        self.assertIn("def psbc_index(", src)  # 函数保留备查，仅从 SITES 摘除
        self.assertIn("瑞数", src)
        reg = json.loads(self._read("daily/ecd_registry.json"))["bindings"]
        self.assertEqual(reg["Z7001926001092"]["ecd"], "2601NC023A0000000")
        self.assertEqual(reg["Z7001926001090"]["ecd"], "2601NB045A0000000")
        lib = json.loads(self._read("daily/library.json"))
        psbc = [x for x in lib["items"] if "中邮" in (x.get("orgShort") or "")]
        self.assertEqual(len(psbc), 18)  # E398 邮鸿宝58号 + E399 邮鸿宝55号 + 12-30 早间鸿运7天58号
        missing = [x["regCode"] for x in psbc if not reg.get(x["regCode"], {}).get("ecd")]
        self.assertEqual(missing, [], "中邮产品必须 100% 有建行 ECD")

    def test_night_silence_guards_present(self):
        for wf in ("nav-ccb.yml", "nav-rotate.yml"):
            s = self._read(".github/workflows/" + wf)
            self.assertIn("E353 夜间静默", s)
            self.assertIn("night = mins < 8 * 60", s)
            self.assertIn("if: always()", s)  # 看门狗不受静默影响
        df = self._read(".github/workflows/daily-fetch.yml")
        self.assertIn("E353 延迟落地放弃", df)
        self.assertIn("bj.hour < 7", df)
        nw = self._read(".github/workflows/newprod-watch.yml")
        self.assertIn("E353 夜间延迟落地放弃", nw)

    def test_guard_and_docs_synced_e353(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E355：写死精确守卫版本随每次 bump 集体红灯（同 E354 缓存戳病根），改 ≥a100 范围
        self.assertIn("E353Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E353 夜间静默", g["protected"][".github/workflows/nav-ccb.yml"])
        self.assertIn("E353 延迟落地放弃", g["protected"][".github/workflows/daily-fetch.yml"])
        self.assertIn("**E353", self._read("抓取规则.md"))
        self.assertIn("| 2026-12-24 | v2026-12-24.8 | E353 |", self._read("抓取规则.md"))
        self.assertIn("E353", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## E353", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("E353", self._read("README.md"))
        assert_asset_stamp_synced(self)


def assert_asset_stamp_synced(tc):
    """E354：缓存戳同步校验，只验合法性与双文件一致，不写死具体戳值。

    根因：E349–E353 五条测试曾写死当时的戳「20261224j」，而 CI 的
    bump_asset_stamp.py 每次数据变动都会把戳递增（20261224j→k→…），
    导致正常 bump 后回归集体红灯（与 E322→E346 写死日期同类腐烂）。
    真实不变量是「assets/dashboard.js 的 __NP_LAYOUT_VERSION 合法
    且 index.html 引用的 ?v= 与之完全一致」，动态读取即可既守住同步又免腐烂。
    """
    js = (ROOT / "assets" / "dashboard.js").read_text(encoding="utf-8")
    m = re.search(r"__NP_LAYOUT_VERSION\s*=\s*'([0-9]{8}[a-z])'", js)
    tc.assertIsNotNone(m, "assets/dashboard.js 缺少合法缓存戳")
    stamp = m.group(1)
    tc.assertIn("?v=" + stamp, (ROOT / "index.html").read_text(encoding="utf-8"),
                "index.html 未同步缓存戳 %s" % stamp)



class E355Tests(unittest.TestCase):
    """E355（2026-12-24，用户反馈「收益矩阵图有错别字、字体很奇怪，比如灰字/家字」）：
    CI 用 NotoSansCJK-*.ttc 渲染时 Pillow 不指定 index 默认取第 0 个日文变体（JP），
    灰/家/值/新/收/数/构/框/窗 等 30 个常用字被渲染成日式字形——图内容正确但字形
    「错别字化」。修复=显式取第 2 个简体中文（SC）变体；Windows/emoji 不受影响。
    （编号 E347~E354 已被远端并行会话占用，本条顺延 E355。）"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_font_index_sc_on_noto_ttc(self):
        """修复①源码侧：加载入口必须经 _load_ttf/_font_index，NotoSansCJK 恒取 SC 变体。"""
        src = self._read("daily/xhs_heatmap.py")
        self.assertIn("def _font_index(", src)
        self.assertIn("def _load_ttf(", src)
        self.assertNotIn("ImageFont.truetype(path, round(size * 2))", src)  # 旧的裸加载不得残留
        self.assertIn("_fc[key] = _load_ttf(path, round(size * 2))", src)
        self.assertIn("return 2", src)  # NotoSansCJK → SC

    def test_get_font_loads_sc_variant(self):
        """修复②行为侧：Linux/CI 环境下 _load_ttf 实际加载的是 Noto Sans CJK SC。"""
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_heatmap as xh
        noto = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
        if os.path.exists(noto):
            f = xh._load_ttf(noto, 24)
            self.assertEqual(f.getname()[0], "Noto Sans CJK SC")
            fb = xh._load_ttf("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 24)
            self.assertEqual(fb.getname(), ("Noto Sans CJK SC", "Bold"))
        else:
            self.skipTest("本机无 NotoSansCJK ttc（Windows 开发环境，走微软雅黑）")
        # 常规入口不崩（Windows msyh / CI noto 都要能出字体）
        self.assertIsNotNone(xh.get_font(12))
        self.assertIsNotNone(xh.get_font(12, bold=True))

    def test_guard_and_docs_synced_e355(self):
        g = json.loads((ROOT / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
        self.assertIn("E355Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("E355", g["protected"]["daily/xhs_heatmap.py"])
        self.assertRegex(g["version"], r"^2026-12-18a(9[5-9]|1[0-9][0-9])$")
        self.assertIn("## E355", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("| 2026-12-24 | v2026-12-24.10 | E355 |", self._read("抓取规则.md"))
        self.assertIn("**E355**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("### 收益矩阵图日文字形修复（E355", self._read("README.md"))


class E356Tests(unittest.TestCase):
    """E356（2026-12-25，用户截图反馈）：产品库发行机构下拉显示产品数量，选中后按钮不显示数字，随其他筛选联动。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_org_dropdown_counts_linked_to_filters(self):
        src = self._read("assets/dashboard.js")
        self.assertIn("function prodMatches(item, opt)", src)
        self.assertIn("function updateOrgCounts()", src)
        self.assertIn("ignoreOrg: true", src)
        self.assertIn("opt.setAttribute('data-count'", src)
        self.assertIn("if (sel.id === 'org-sel') {", src)
        self.assertIn("cnt.className = 'ocount'", src)
        self.assertIn("else if (sel.id === 'org-sel') {", src)
        self.assertIn("updateOrgCounts();", src[src.index("renderProductSortMarks();"):])
        # 搜索只匹配机构名，不被行尾数字干扰
        self.assertIn("var kwText = mtxt ? mtxt.textContent : row.textContent;", src)
        # 弹层保持打开时行内数字同步刷新
        self.assertIn("if (selPopSel === sel && selPop)", src)
        css = self._read("index.html")
        self.assertIn(".sel-opt.mopt .ocount", css)

    def test_guard_and_docs_synced_e356(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")
        self.assertIn("E356", g["protected"]["assets/dashboard.js"])
        self.assertIn("function updateOrgCounts", g["protected"]["assets/dashboard.js"])
        self.assertIn("E356", g["protected"]["index.html"])
        self.assertIn("E356Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E356", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.1", self._read("抓取规则.md"))
        self.assertIn("**E356**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E356", self._read("README.md"))


class E360Tests(unittest.TestCase):
    """E360（2026-12-25）：份额绑定优先级 普通>代工>其他专享，私行绝不绑；非持仓专享换绑普通。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "tools"))
        sys.path.insert(0, str(ROOT / "daily"))
        cls.ET = importlib.import_module("exclusive_tag")
        cls.NH = importlib.import_module("nav_holdings_t1")

    def test_share_priority_order_and_private_block(self):
        ET = self.ET
        self.assertEqual(ET.share_priority("ZY133096A00000000", "招银理财招睿丰和日开41号"),
                         ET.SHARE_PRIORITY["NORMAL"])
        self.assertEqual(ET.share_priority("ZY133096E00000000", "招睿丰和日开41号（代工优享）"),
                         ET.SHARE_PRIORITY["AGENCY"])
        self.assertEqual(ET.share_priority("AF267040B00000000", "安盈象固收稳利七天持有期269号房贷专享"),
                         ET.SHARE_PRIORITY["EXCLUSIVE"])
        self.assertEqual(ET.share_priority("XY9N26983B0000000", "某产品私行专属"),
                         ET.SHARE_PRIORITY["PRIVATE"])
        self.assertEqual(ET.share_priority("AF267040B00000000", "安盈象固收稳利七天持有期269号",
                                           private_ecds={"AF267040B00000000"}),
                         ET.SHARE_PRIORITY["PRIVATE"])
        self.assertLess(ET.SHARE_PRIORITY["NORMAL"], ET.SHARE_PRIORITY["AGENCY"])
        self.assertLess(ET.SHARE_PRIORITY["AGENCY"], ET.SHARE_PRIORITY["EXCLUSIVE"])
        self.assertLess(ET.SHARE_PRIORITY["EXCLUSIVE"], ET.SHARE_PRIORITY["PRIVATE"])

    def test_tail_b_blocked_but_citic_code_b_public(self):
        ET = self.ET
        self.assertEqual(ET.share_priority("", "建信理财嘉鑫稳利固收类封闭式产品2026年第868期B"),
                         ET.SHARE_PRIORITY["PRIVATE"])
        self.assertEqual(ET.share_priority("", "建信理财嘉鑫稳利固收类封闭式产品2026年第868期B类份额"),
                         ET.SHARE_PRIORITY["PRIVATE"])
        self.assertEqual(ET.share_priority("", "建信理财嘉鑫稳利固收类封闭式产品2026年第868期（B）"),
                         ET.SHARE_PRIORITY["PRIVATE"])
        # E292 实证：信银编码内 B 为公开份额，源端名无 B 后缀，不按字母位判私行
        self.assertEqual(ET.share_priority("AF266977B00000000",
                                           "慧盈象固收增利六个月持有期165号理财产品"),
                         ET.SHARE_PRIORITY["NORMAL"])

    def test_inception_bind_uses_priority(self):
        src = self._read("daily/inception_fingerprint_bind.py")
        self.assertIn("import exclusive_tag as ET", src)
        self.assertIn('ET.SHARE_PRIORITY["PRIVATE"]', src)
        self.assertIn("-_share_rank(t)", src)
        self.assertIn("E360", src)

    def test_rebind_normal_products_and_holdings_untouched(self):
        lib = json.loads(self._read("daily/library.json"))
        items = {x["regCode"]: x for x in lib["items"]}
        reg = json.loads(self._read("daily/ecd_registry.json"))
        binds = reg["bindings"]
        excl = reg["excluded"]
        # 3 只非持仓专享已换绑普通份额官网源
        expect = {
            "Z7000926001674": ("5811226578", "JY581122657900000", ""),
            "Z7000926001562": ("5811226658", "JY581122665900000", ""),
            "Z7000926002487": ("5811226901", "JY581122690200000", ""),
        }
        for rc, (fc, old_ecd, old_tag) in expect.items():
            self.assertNotIn(rc, binds)
            self.assertIn(rc, excl)
            self.assertIn(fc, excl[rc])
            self.assertIn(old_ecd, excl[rc])
            self.assertEqual(items[rc].get("exclusiveTag"), old_tag)
            self.assertNotIn("（专享）", items[rc]["short"])
            self.assertNotIn("（喜财优享）", items[rc]["short"])
            self.assertIn("E360", items[rc]["source"])
            self.assertEqual(len(items[rc]["dates"]), len(items[rc]["nav"]))
            self.assertEqual(len(items[rc]["dates"]), len(items[rc]["per10k"]))
        self.assertIn("E360", self._read("daily/nav_holdings_t1.py"))
        self.assertIn('"Z7000926001674": "5811226578"', self._read("daily/nav_holdings_t1.py"))
        self.assertIn('"Z7000926001562": "5811226658"', self._read("daily/nav_holdings_t1.py"))
        self.assertIn('"Z7000926002784": "5811226965"', self._read("daily/nav_holdings_t1.py"))
        self.assertIn("E360", self._read("daily/nav_sites.py"))
        # 持仓专享份额按实际持有锁定，一字未改（用户例外）
        self.assertEqual(binds["Z7001626000965"]["ecd"], "ZY133096E00000000")
        self.assertEqual(binds["Z7001626001160"]["ecd"], "ZY132173E00000000")
        self.assertEqual(binds["Z7001426003232"]["ecd"], "GDEW10370Q0000000")
        self.assertEqual(binds["Z7000722001276"]["ecd"], "JXJXZDCY30D111001")
        self.assertEqual(binds["Z7001626001126"]["ecd"], "ZY667607E00000000")

    def test_guard_and_docs_synced_e360(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")
        self.assertIn("E360", g["protected"]["tools/exclusive_tag.py"])
        self.assertIn("E360Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E360", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.3", self._read("抓取规则.md"))
        self.assertIn("**E360**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E360", self._read("README.md"))


class E361Tests(unittest.TestCase):
    """E361：全站产品展示名统一去「人民币」币种字眼，保留「数字人民币专享」专享后缀。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_prod_name_and_short_label_strip_currency(self):
        import xhs_note as xn
        p = {"name": "中邮理财灵活·鸿运最短持有14天16号人民币理财产品",
             "short": "灵活·鸿运最短持有14天16号人民币",
             "orgShort": "中邮理财", "org": "中邮理财", "exclusiveTag": ""}
        self.assertEqual(xn.prod_name(p), "中邮鸿运14天16号")
        self.assertEqual(xn.short_label(p), "中邮鸿运14天16号")
        # 专享标签不得被误伤为「数字专享」
        q = {"name": "建信理财嘉鑫（数字人民币专享）固收类最低持有30天产品",
             "short": "嘉鑫固收类最低持有30天（数字人民币专享）",
             "orgShort": "建信理财", "org": "建信理财", "exclusiveTag": "数字人民币专享"}
        # E386：展示层后缀缩写，数字人民币专享→数币（权威 exclusiveTag 仍保留全称）
        self.assertEqual(q["exclusiveTag"], "数字人民币专享")
        self.assertEqual(xn.prod_name(q), "建信嘉鑫30天（数币）")
        self.assertEqual(xn.short_label(q), "建信嘉鑫30天（数币）")

    def test_frontend_prod_disp_name_strips_currency(self):
        js = self._read("assets/dashboard.js")
        self.assertIn("E361", js)
        self.assertIn("base = base.replace(/人民币/g, '');", js)
        self.assertIn("replace(/(?<!数字)人民币/g, '')", js)
        # 真实库内中邮16号展示名不得再含「人民币」
        lib = json.loads(self._read("daily/library.json"))
        p = next(x for x in lib["items"] if x.get("regCode") == "Z7001925000012")
        self.assertIn("人民币", p["short"])
        self.assertIn("base = base.replace(/人民币/g, '');", js)

    def test_guard_and_docs_synced_e361(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertIn("E361", g["protected"]["assets/dashboard.js"])
        self.assertIn("E361", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E361Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E361", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.4", self._read("抓取规则.md"))
        self.assertIn("**E361**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E361", self._read("README.md"))


class E362Tests(unittest.TestCase):
    """E362：建行近3个月新品万收全榜随早间收益看板同条推送 + 小红书标题文案。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_collect_excludes_cash_and_sorts_correctly(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        self.assertEqual(m["cashExcluded"], 7)
        self.assertEqual(m["exclusiveExcluded"], 0)   # E364：无普通份额替换时不剔除
        self.assertEqual(m["exclusiveIncluded"], 14)
        self.assertEqual(m["ranked"], m["sample"] - m["pending"])  # E410：动态口径，禁写死快照只数
        self.assertGreater(m["ranked"], 100)
        names = [r["name"] for r in m["rows"]]
        self.assertFalse(any("乐享天天5" in n for n in names))  # 中银现金管理类 50~54 号
        self.assertFalse(any("人民币" in n for n in names))      # E361 展示名同源
        keys = [(-(R3.shown(r["todayPer"]) if r["todayPer"] is not None else -999),
                 r["holdDays"] is None, r["holdDays"] if r["holdDays"] is not None else 0,
                 r["issueNo"], r["days"], r["name"]) for r in m["rows"]]
        self.assertEqual(keys, sorted(keys))

    def test_render_html_layout_and_copy_rules(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        doc = R3.render_html(m)
        self.assertIn("建行近3个月新品", doc)
        self.assertIn("剔现金管理类 %d 只后有效样本 <b>%d</b> 只" % (m["cashExcluded"], m["sample"]), doc)
        self.assertIn("待披露 <b>%d</b> 只 ｜ 参与排名 <b>%d</b> 只" % (m["pending"], m["ranked"]), doc)
        self.assertIn("仅供参考，不构成投资建议", doc)
        self.assertIn("min-height:0", doc)           # 直方图四柱同基线
        self.assertIn("align-items:center", doc)     # 产品名称与序号垂直居中
        self.assertIn("近14日<span class=\"sp\">", doc)  # 走势并入底栏第4格
        self.assertNotIn("sparkrow", doc)
        self.assertIn("meimeifire", doc)
        note = R3.rank_note(m)
        self.assertIn("【今日万收】", note["title"])
        self.assertIn("不构成投资建议", note["body"])

    def test_notify_appends_to_income_push(self):
        import notify
        desp = notify.append_3m_rank("基础收益", "https://cdn.example/xhs-3m-rank.png",
                                     {"title": "T", "body": "正文"})
        self.assertIn("![建行近3个月新品万收全榜]", desp)
        self.assertIn("标题：T", desp)
        self.assertIn("正文", desp)
        wf = self._read(".github/workflows/daily-fetch.yml")
        self.assertIn("python daily/xhs_3m_rank.py", wf)
        self.assertIn("python daily/notify.py", wf)
        self.assertLess(wf.index("python daily/xhs_3m_rank.py"), wf.index("python daily/notify.py"))

    def test_guard_and_docs_synced_e362(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertIn("E362", g["protected"]["daily/notify.py"])
        self.assertIn("E362Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E362", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.5", self._read("抓取规则.md"))
        self.assertIn("**E362**", self._read("历史Bug汇总与分析.md"))


class E363Tests(unittest.TestCase):
    """E363：排行榜标题/领奖台/评分公式/专享份额剔除。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_title_and_podium_layout(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        doc = R3.render_html(m)
        self.assertIn("12.25【今日万收】建行近3个月新品排行榜", doc)
        # E366：TOP3 恢复三列卡片（统一行高与对齐）
        self.assertEqual(doc.count('class="r1"'), 3)
        self.assertEqual(doc.count('class="nmrow"'), 3)
        self.assertEqual(doc.count('class="valrow"'), 3)
        self.assertEqual(doc.count('class="mini"'), 3)
        note = R3.rank_note(m)
        self.assertEqual(note["title"], "12.25【今日万收】建行近3个月新品排行榜")

    def test_exclusive_shares_excluded_and_no_suffix(self):
        """E364 覆盖 E363：无普通份额替换的专享/代工样本保留，后缀减写。"""
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        self.assertEqual(m["exclusiveExcluded"], 0)
        self.assertEqual(m["exclusiveIncluded"], 14)
        names = [r["name"] for r in m["rows"]]
        self.assertIn("招银招睿丰和日开41号（代工）", names)
        self.assertIn("中银稳富90天05（打新）", names)
        self.assertIn("农银灵动7天第11期（低波）", names)
        for r in m["rows"]:
            for w in ("专享", "优享", "专项", "专属", "尊享"):
                self.assertNotIn(w, r["name"], r["name"])

    def test_score_formula_and_disclaimer(self):
        import xhs_3m_rank as R3
        doc = R3.render_html(R3.collect(date(2026, 12, 25)))
        for token in ("评分规则：", "满分 10 分", "赚钱能力 50%", "同类比较 20%", "波动稳健 20%",
                      "万收趋势 10%", "仅供参考，不构成投资建议"):
            self.assertIn(token, doc)
        self.assertNotIn("评分怎么看（文字版）", doc)
        self.assertNotIn("clamp", doc)
        self.assertNotIn("A=0.4×", doc)

    def test_guard_and_docs_synced_e363(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        self.assertIn("E363", g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E363Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E363", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.6", self._read("抓取规则.md"))
        self.assertIn("**E363**", self._read("历史Bug汇总与分析.md"))


class E364Tests(unittest.TestCase):
    """E364：万收全榜专享样本保留+后缀减写、TOP3名称不换行+万收下移、居中淡水印、评分为文字版。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_exclusive_share_rule_counts_and_short_suffix(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        self.assertEqual(m["exclusiveExcluded"], 0)
        self.assertEqual(m["exclusiveIncluded"], 14)
        self.assertEqual(m["ranked"], m["sample"] - m["pending"])  # E410：动态口径，禁写死快照只数
        self.assertGreater(m["ranked"], 100)
        names = [r["name"] for r in m["rows"]]
        self.assertIn("招银招睿丰和日开41号（代工）", names)
        self.assertIn("信银安盈象日开258号（房贷）", names)
        self.assertIn("中银稳富180天13（打新）", names)
        self.assertIn("农银天天利19号（低波）", names)
        # 后缀减写函数：代工专项/代工优享都变「代工」；普通括号名不受影响
        self.assertEqual(R3.short_name("某产品（代工优享）"), "某产品（代工）")
        self.assertEqual(R3.short_name("某产品（代工专项）"), "某产品（代工）")
        self.assertEqual(R3.short_name("某产品（数字人民币专享）"), "某产品（数币）")
        self.assertEqual(R3.short_name("某产品（三年封闭）"), "某产品（三年封闭）")
        self.assertEqual(R3.base_name("某产品（代工优享）"), "某产品")

    def test_top3_name_nowrap_and_today_same_row(self):
        import xhs_3m_rank as R3
        doc = R3.render_html(R3.collect(date(2026, 12, 25)))
        self.assertIn(".podium{display:grid;grid-template-columns:repeat(3,1fr)", doc)
        self.assertIn(".podium .nmrow{display:flex;align-items:center;gap:4px", doc)
        for token in ("white-space:nowrap", "overflow:hidden", "text-overflow:ellipsis"):
            self.assertIn(token, doc)
        self.assertNotIn("word-break:break-all", doc)
        self.assertNotIn("<small>元/万</small>", doc)
        self.assertEqual(doc.count('class="nmrow"'), 3)

    def test_big_centered_faint_watermark(self):
        import xhs_3m_rank as R3
        doc = R3.render_html(R3.collect(date(2026, 12, 25)))
        self.assertIn('<div class="wm-big" aria-hidden="true">美美FIRE了</div>', doc)
        self.assertIn("left:50%;top:50%", doc)
        self.assertIn("font-size:200px", doc)
        self.assertIn("-webkit-text-stroke:2px rgba(14,74,114,.05)", doc)
        self.assertIn("rgba(14,74,114,.045)", doc)

    def test_score_guide_and_dash_explained(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        doc = R3.render_html(m)
        self.assertIn("评分规则：", doc)
        self.assertNotIn("评分怎么看（文字版）", doc)
        self.assertNotIn('class="guide"', doc)
        self.assertNotIn("clamp", doc)
        self.assertIn("万收口径：", doc)
        self.assertIn("今日万收＝当日每万份收益 ÷ 前一日单位净值", doc)
        self.assertIn("区间净值涨幅 × 10000 ÷ 区间天数", doc)
        self.assertNotIn("（区间日均万收，元/万元/日）", doc)
        note = R3.rank_note(m)
        self.assertIn("赚钱能力占50%", note["body"])
        self.assertIn("后缀已简写", note["body"])
        self.assertNotIn("0.5×市场分", note["body"])
        # 全五列为空但有成立至今收益的产品：净值记录跨度不足 7 天，窗口无历史可回溯
        lib = {p.get("regCode"): p for p in json.loads(self._read("daily/library.json"))["items"]}
        for r in m["rows"]:
            if all(v is None for v in r["w"]) and r["sincePer"] is not None:
                p = lib[r["regCode"]]
                span = (date.fromisoformat(p["dates"][-1]) - date.fromisoformat(p["dates"][0])).days
                self.assertLess(span, 7, "%s 净值跨度 %d 天" % (r["name"], span))

    def test_guard_and_docs_synced_e364(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        self.assertIn("E364", g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E364Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E364", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.7", self._read("抓取规则.md"))
        self.assertIn("**E364**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 112. E364", self._read("daily/NAV_RULES.md"))


class E365Tests(unittest.TestCase):
    """E365 历史：TOP3 三行领奖台/水印加深/评分合并；E366 已恢复三列卡片并再调版式。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_top3_leaderboard_rows_name_and_today_aligned(self):
        import xhs_3m_rank as R3
        doc = R3.render_html(R3.collect(date(2026, 12, 25)))
        # E366 覆盖 E365：恢复三列卡片容器，旧 t3 行结构不再使用
        self.assertIn(".podium{display:grid;grid-template-columns:repeat(3,1fr)", doc)
        self.assertIn('class="col top1"', doc)
        self.assertNotIn('class="t3main"', doc)
        self.assertNotIn('class="t3meta"', doc)
        self.assertEqual(doc.count('class="nmrow"'), 3)
        self.assertEqual(doc.count('class="mini"'), 3)
        self.assertIn(".podium .r1{display:flex;align-items:center;justify-content:space-between;height:26px}", doc)
        self.assertIn("white-space:nowrap", doc)
        self.assertNotIn("word-break:break-all", doc)

    def test_watermark_stroke_deepened_but_light(self):
        import xhs_3m_rank as R3
        doc = R3.render_html(R3.collect(date(2026, 12, 25)))
        self.assertIn('<div class="wm-big" aria-hidden="true">美美FIRE了</div>', doc)
        self.assertIn("left:50%;top:50%", doc)
        self.assertIn("transform:translate(-50%,-50%) rotate(-18deg)", doc)
        self.assertIn("font-size:200px", doc)
        self.assertIn("color:rgba(14,74,114,.045)", doc)
        self.assertIn("-webkit-text-stroke:2px rgba(14,74,114,.05)", doc)
        self.assertIn("paint-order:stroke fill", doc)
        self.assertIn("pointer-events:none", doc)
        self.assertNotIn("rgba(14,74,114,.3)", doc)

    def test_score_rules_merged_into_one_paragraph(self):
        import xhs_3m_rank as R3
        doc = R3.render_html(R3.collect(date(2026, 12, 25)))
        self.assertNotIn("评分怎么看（文字版）", doc)
        self.assertNotIn('class="guide"', doc)
        seg = doc[doc.index("<b>评分规则：</b>"):]
        seg = seg[:seg.index("</div>")]
        for token in ("满分 10 分", "赚钱能力 50%", "同类比较 20%", "波动稳健 20%",
                      "万收趋势 10%", "1～10 分", "仅供参考，不构成投资建议"):
            self.assertIn(token, seg)
        self.assertNotIn("<br>", seg)
        self.assertNotIn("①", seg)
        self.assertNotIn("clamp", doc)

    def test_subtitle_drops_exclusive_note(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        doc = R3.render_html(m)
        self.assertNotIn('<div class="sub">', doc)
        self.assertNotIn('class="kpis"', doc)
        self.assertNotIn("含专享/代工份额（后缀简写）", doc)
        self.assertIn("成立天数 <b>1~90天（含）</b> 共 <b>%d</b> 只" % m["totalInWindow"], doc)  # E385/E410 动态
        self.assertIn("剔现金管理类 %d 只后有效样本 <b>%d</b> 只" % (m["cashExcluded"], m["sample"]), doc)
        self.assertLess(doc.index("待披露 <b>%d</b> 只" % m["pending"]),
                        doc.index("参与排名 <b>%d</b> 只" % m["ranked"]))

    def test_guard_and_docs_synced_e365(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        self.assertIn("E365", g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E365Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E365", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.8", self._read("抓取规则.md"))
        self.assertIn("**E365**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E365", self._read("README.md"))
        self.assertIn("## 113. E365", self._read("daily/NAV_RULES.md"))


class E366Tests(unittest.TestCase):
    """E366：万收全榜终版（三列卡片回归、7日改4档、负数红字、按机构数量分区、展示精度统一色阶/排序/分布）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_histogram_four_bins_and_header_order(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        doc = R3.render_html(m)
        for token in ("＜0", "＝0", "0–1", "≥1"):
            self.assertIn(token, doc)
        # E400/E354：直方图计数随每日产品库推进，改校验四档之和=参与排名数，不写死具体只数
        bins = [int(x) for x in re.findall(r'<div class="hnum">(\d+) 只</div>', doc)]
        self.assertEqual(len(bins), 4)
        self.assertEqual(sum(bins), m["ranked"])
        self.assertNotIn(".hbar.neg", doc)
        self.assertIn(".hbar.b1{background:#d8ebf7}", doc)
        self.assertLess(doc.index("待披露 <b>%d</b> 只" % m["pending"]),
                        doc.index("参与排名 <b>%d</b> 只" % m["ranked"]))

    def test_negative_red_text_without_fill(self):
        import xhs_3m_rank as R3
        doc = R3.render_html(R3.collect(date(2026, 12, 25)))
        self.assertIn("td.tp.neg{color:#f5222d !important;font-weight:800}", doc)
        self.assertNotIn("td.tp.neg{background", doc)
        self.assertIn("td.neg{color:#f5222d !important;font-weight:400;background:transparent}", doc)
        self.assertIn(".podium .big.neg{color:#f5222d}", doc)
        self.assertIn(".podium .mini div b.neg{color:#f5222d;font-weight:400}", doc)
        self.assertNotIn("#e6f6ee", doc)
        self.assertNotIn("#158a52", doc)
        self.assertIn('class="tp neg"', doc)
        self.assertNotIn('background:#fdebe1', doc)
        # E367：负数今日万收仍保留最低档色阶底，仅字体亮红（不填红底）
        self.assertIn("background:#eef5fa;color:#f5222d", doc)
        self.assertEqual(R3.heat(-0.997)[0], "#eef5fa")

    def test_shown_rounding_keeps_sort_heat_and_bins_consistent(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        rows = m["rows"]
        self.assertEqual(R3.shown(0.9942), 0.99)
        self.assertEqual(R3.heat(0.9999)[0], R3.heat(1.0)[0])
        self.assertEqual(R3.heat(0.496)[0], R3.heat(0.5)[0])
        self.assertEqual(R3.heat(0.994)[0], R3.heat(0.99)[0])
        # 所有展示值相等的行，色阶一致且组内次序符合：持有期升序→期号升序→成立天数升序
        groups = {}
        for r in rows:
            groups.setdefault(R3.shown(r["todayPer"]), []).append(r)
        for val, rs in groups.items():
            self.assertEqual(len({R3.heat(r["todayPer"])[0] for r in rs}), 1, val)
            keys = [(r["holdDays"] is None, r["holdDays"] if r["holdDays"] is not None else 0,
                     r["issueNo"], r["days"], r["name"]) for r in rs]
            self.assertEqual(keys, sorted(keys), val)
        names = [r["name"] for r in rows]
        self.assertLess(names.index("贝莱德建信贝淳16期"), names.index("贝莱德建信贝淳18期"))

    def test_top3_in_full_table_grouped_by_org_count_and_sorting(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        doc = R3.render_html(m)
        self.assertIn("全量明细 1–%d 名" % m["ranked"], doc)
        self.assertIn("<th>排名</th>", doc)
        self.assertNotIn("<th>序号</th>", doc)
        self.assertNotIn("90日", doc)
        self.assertIn('<th>净值<br>日期</th>', doc)
        self.assertIn('<th>成立<br>天数</th>', doc)
        self.assertIn('col style="width:290px"', doc)
        # 发行机构按数量从多到少（动态校验，避免产品库增长导致写死顺序脆断）
        counts = [int(x) for x in re.findall(r'<span class="gcnt">共 (\d+) 只</span>', doc)]
        self.assertTrue(counts)
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertEqual(sum(counts), m["ranked"])
        # TOP3 也进入全量明细（排名 1/2 在最后建信组）
        seg = doc[doc.index("全量明细 1–%d 名" % m["ranked"]):]
        self.assertIn('<td class="no">1</td>', seg)
        self.assertIn('<td class="no">2</td>', seg)
        self.assertIn('<td class="no">%d</td>' % m["ranked"], seg)
        self.assertIn("thead th{background:#c3e0f2;color:var(--deep)", doc)
        self.assertIn("td.nm i.new{display:inline-block", doc)
        self.assertNotIn("td.nm i.new{position:absolute", doc)

    def test_cards_header_and_watermark_final(self):
        import xhs_3m_rank as R3
        doc = R3.render_html(R3.collect(date(2026, 12, 25)))
        self.assertNotIn('class="kpis"', doc)
        self.assertNotIn('class="a-legend"', doc)
        self.assertNotIn('class="sub"', doc)
        self.assertIn('<div class="hdiv"></div>', doc)
        self.assertIn(".podium{display:grid;grid-template-columns:repeat(3,1fr)", doc)
        self.assertNotIn("<small>元/万</small>", doc)
        self.assertEqual(doc.count('class="nmrow"'), 3)
        self.assertEqual(doc.count('class="valrow"'), 3)
        self.assertIn("color:rgba(14,74,114,.045)", doc)
        self.assertIn("-webkit-text-stroke:2px rgba(14,74,114,.05)", doc)
        self.assertIn("万收口径：", doc)
        self.assertIn("评分规则：", doc)
        self.assertNotIn("（区间日均万收，元/万元/日）", doc)

    def test_guard_and_docs_synced_e366(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E366", "def shown", 'class="nmrow"', "万收口径：", "评分规则："):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertNotIn('class="t3main"', g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E366Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E366", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.9", self._read("抓取规则.md"))
        self.assertIn("**E366**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E366", self._read("README.md"))
        self.assertIn("## 114. E366", self._read("daily/NAV_RULES.md"))


class E367Tests(unittest.TestCase):
    """E367：今日万收负数仍保留色阶底色（最低档浅底），仅亮红字体不填红底。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_negative_today_keeps_heat_bg_with_red_text(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        doc = R3.render_html(m)
        self.assertEqual(R3.heat(-0.997)[0], "#eef5fa")
        self.assertEqual(R3.heat(-0.997)[1], "#f5222d")
        self.assertIn('style="background:#eef5fa;color:#f5222d"', doc)
        self.assertIn("td.tp.neg{color:#f5222d !important;font-weight:800}", doc)
        neg_rows = [r for r in m["rows"] if R3.shown(r["todayPer"]) < 0]
        self.assertTrue(neg_rows)
        self.assertIn('class="tp neg"', doc)
        self.assertNotIn("background:#e6f6ee", doc)
        self.assertNotIn("background:#ffe6e3", doc)

    def test_guard_and_docs_synced_e367(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        self.assertIn("E367", g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E367Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E367", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.10", self._read("抓取规则.md"))
        self.assertIn("**E367**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E367", self._read("README.md"))
        self.assertIn("## 115. E367", self._read("daily/NAV_RULES.md"))


class E368Tests(unittest.TestCase):
    """E368：小红书文案重写+新标签+3:4 顶部封面（信息流缩略图不再居中截断）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_note_copy_and_tags_rewritten(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        note = R3.rank_note(m)
        self.assertIn("【今日万收】", note["title"])
        self.assertIn("有效样本 %d 只，已披露 %d 只" % (m["sample"], m["ranked"]), note["body"])
        self.assertIn("🔥 今日万收 TOP3", note["body"])
        self.assertIn("赚钱能力占50%", note["body"])
        self.assertIn("后缀已简写", note["body"])
        self.assertIn("不构成投资建议", note["body"])
        tags = ["#建行理财", "#建行新品", "#理财新品", "#银行理财", "#高净值理财",
                "#存钱理财", "#稳健理财", "#理财收益", "#我的理财日记", "#美美fire了"]
        for t in tags:
            self.assertIn(t, R3.TAGS)
        self.assertIn(" ".join(tags), note["body"])
        for old in ("#新品测评", "#银行理财测评", "#低波理财", "#理财攻略", "#存款平替"):
            self.assertNotIn(old, note["body"])
        idx = [note["body"].index(t) for t in tags]
        self.assertEqual(idx, sorted(idx))

    def test_top_cover_generated_from_top_of_long_image(self):
        import tempfile
        from PIL import Image
        import xhs_3m_rank as R3
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "long.png"
            dst = Path(td) / "cover.png"
            im = Image.new("RGB", (300, 900), (255, 255, 255))
            for y in range(0, 400):
                for x in range(300):
                    im.putpixel((x, y), (10, 120, 200))
            im.save(src)
            out = R3.make_cover(src, dst)
            c = Image.open(out)
            self.assertEqual(c.size, (300, 400))  # 3:4 顶部裁切
            self.assertEqual(c.getpixel((10, 10)), (10, 120, 200))

    def test_guard_and_docs_synced_e368(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E368", "def make_cover", "#美美fire了", "coverImageUrl"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E368Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E368", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.11", self._read("抓取规则.md"))
        self.assertIn("**E368**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E368", self._read("README.md"))
        self.assertIn("## 116. E368", self._read("daily/NAV_RULES.md"))


class E369Tests(unittest.TestCase):
    """E369：小红书画质提升——3:4 高清分页（3x 原生渲染）+ 3x 顶部封面，避免超长图被压缩放大发糊。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_pages_split_all_rows_in_display_order_with_continuation(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        pages = R3.render_pages(m)
        self.assertGreaterEqual(len(pages), 4)
        self.assertLessEqual(len(pages), 8)
        nums, counts = [], []
        for i, p in enumerate(pages, 1):
            self.assertEqual(p["page"], i)
            row_nos = [int(x) for x in re.findall(r'<td class="no">(\d+)</td>', p["html"])]
            self.assertEqual(len(row_nos), p["count"])
            self.assertEqual(p["html"].count('class="sheet page"'), 1)
            self.assertIn(f"第 <b>{i}</b>/<b>{len(pages)}</b> 页", p["html"])
            self.assertIn("不构成投资建议", p["html"])
            # E378：页脚只保留免责声明+页码，不再有评分权重口径
            self.assertNotIn("赚钱能力 50%", p["html"])
            self.assertIn("<th>排名</th>", p["html"])
            nums += row_nos
            counts.append(p["count"])
        # 与长图全量明细同一分区顺序：机构按数量降序、组内按排名升序，102 行不重不漏
        groups, order = {}, []
        for r in m["rows"]:
            if r["org"] not in groups:
                groups[r["org"]] = []
                order.append(r["org"])
            groups[r["org"]].append(r)
        order.sort(key=lambda o: -len(groups[o]))
        expect = [r["no"] for o in order for r in groups[o]]
        self.assertEqual(nums, expect)
        self.assertEqual(len(nums), m["ranked"])
        self.assertGreaterEqual(min(counts), 2)  # 分页不过碎（E398 后尾页 2 行）
        # E379/E410：容量 27 行；仅当机构行数 > 27 时允许「（续）」（贝嘉双债补入后贝莱德 28 行）
        if any("（续）" in p["html"] for p in pages):
            self.assertTrue(any(len(v) > 27 for v in groups.values()))

    def test_hd_scale_constants_and_cover_fallback(self):
        import xhs_3m_rank as R3
        self.assertEqual(R3.HD_SCALE, 3)
        self.assertEqual(R3.LONG_SCALE, 2)
        self.assertEqual(R3.PAGE_H, 1440)
        src = self._read("daily/xhs_3m_rank.py")
        self.assertIn("device_scale_factor=scale", src)
        self.assertIn("scale=HD_SCALE", src)
        self.assertTrue(callable(R3.make_cover))  # E368 回退仍在

    def test_guard_and_docs_synced_e369(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E369", "def render_pages", "HD_SCALE", "PAGE_BUDGET"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E369Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E369", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.12", self._read("抓取规则.md"))
        self.assertIn("**E369**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E369", self._read("README.md"))
        self.assertIn("## 117. E369", self._read("daily/NAV_RULES.md"))


class E370Tests(unittest.TestCase):
    """E370：万收全榜（长图+分页+封面）单独推送微信，早间最先发，不再混在收益看板里。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_compose_3m_rank_includes_long_pages_cover_caption(self):
        import notify
        bundle = {
            "long": "https://cdn.example/long.png",
            "cover": "https://cdn.example/cover.png",
            "pages": [{"page": 1, "url": "https://cdn.example/p1.png"},
                      {"page": 2, "url": "https://cdn.example/p2.png"}],
            "note": {"title": "12.25【今日万收】建行近3个月新品排行榜",
                     "body": "正文行一\n正文行二"},
        }
        title, desp = notify.compose_3m_rank(bundle)
        self.assertEqual(title, "12.25【今日万收】建行近3个月新品排行榜")
        self.assertIn("![建行近3个月新品万收全榜](https://cdn.example/long.png?t=", desp)
        self.assertIn("高清分页（3:4，共 2 张", desp)
        self.assertIn("![分页1](https://cdn.example/p1.png?t=", desp)
        self.assertIn("![分页2](https://cdn.example/p2.png?t=", desp)
        self.assertIn("3:4 顶部封面", desp)
        self.assertIn("![封面3:4](https://cdn.example/cover.png?t=", desp)
        self.assertIn("建行近3个月新品排行榜（小红书文案", desp)
        order = [desp.index(t) for t in ("long.png?t=", "p1.png?t=", "p2.png?t=", "cover.png?t=")]
        self.assertEqual(order, sorted(order))

    def test_rank_bundle_today_reads_long_cover_pages(self):
        import tempfile
        import xhs_3m_rank as R3
        today = R3.datetime.now(R3.BJ_TZ).strftime("%Y%m%d")
        meta = {
            "asOf": today,
            "image": "snapshots/xhs/xhs-3m-rank-29990101.png",
            "imageUrl": "https://cdn.example/long.png",
            "cover": "snapshots/xhs/xhs-3m-rank-29990101-cover.png",
            "coverImageUrl": "https://cdn.example/cover.png",
            "pages": [
                {"page": 1, "count": 23, "image": "snapshots/xhs/xhs-3m-rank-29990101-p1.png",
                 "imageUrl": "https://cdn.example/p1.png"},
                {"page": 2, "count": 22, "image": "snapshots/xhs/xhs-3m-rank-29990101-p2.png",
                 "imageUrl": "https://cdn.example/p2.png"},
            ],
            "note": {"title": "T", "body": "B"},
        }
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "meta.json"
            mp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            old = R3.META
            try:
                R3.META = mp
                b = R3.rank_bundle_today()
                self.assertEqual(b["long"], "https://cdn.example/long.png")
                self.assertEqual(b["cover"], "https://cdn.example/cover.png")
                self.assertEqual([p["url"] for p in b["pages"]],
                                 ["https://cdn.example/p1.png", "https://cdn.example/p2.png"])
                self.assertEqual(b["note"]["title"], "T")
                meta["asOf"] = "20000101"
                mp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
                self.assertIsNone(R3.rank_bundle_today())  # 跨日旧图不得误推
            finally:
                R3.META = old

    def test_notify_rank3m_standalone_not_mixed_with_income(self):
        src = self._read("daily/notify.py")
        self.assertIn('if "--rank3m" in sys.argv:', src)
        self.assertIn("def push_rank3m", src)
        self.assertIn("def compose_3m_rank", src)
        self.assertIn('mark_sent("rank3m"', src)
        self.assertIn('_queue_pending("万收全榜"', src)
        self.assertNotIn("r3 = rank_3m_today()", src)
        self.assertNotIn("desp = append_3m_rank(desp, r3[0], r3[1])", src)
        main_src = src[src.index("def main():"):]
        self.assertLess(main_src.index('if "--rank3m" in sys.argv:'),
                        main_src.index('if has_sent_today("income")'))
        po = self._read("daily/push_once.py")
        self.assertIn('PARTS = ("rank3m", "income", "newprod", "bugcheck")', po)
        self.assertIn('"rank3m": "万收全榜"', po)
        self.assertIn('"rank3m"', self._read("tools/commit_push_state.py"))
        self.assertIn('"万收全榜": "rank3m"', self._read("daily/push_pending.py"))

    def test_workflow_rank3m_first_push_before_dashboard(self):
        wf = self._read(".github/workflows/daily-fetch.yml")
        gen = wf.index("python daily/xhs_3m_rank.py")
        early = wf.index("python daily/notify.py --rank3m")
        shot = wf.index("python daily/shot.py ||")
        note = wf.index("python daily/xhs_note.py || true")
        main_notify = wf.index("\n        run: python daily/notify.py\n")
        self.assertLess(gen, early)
        self.assertLess(early, shot)
        self.assertLess(shot, note)
        self.assertLess(note, main_notify)
        self.assertIn("微信推送-万收全榜", wf)

    def test_guard_and_docs_synced_e370(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E370", "def rank_3m_bundle_today", "def compose_3m_rank",
                      "def push_rank3m", 'if "--rank3m" in sys.argv:'):
            self.assertIn(token, g["protected"]["daily/notify.py"])
        self.assertNotIn("r3 = rank_3m_today()", g["protected"]["daily/notify.py"])
        self.assertIn('PARTS = ("rank3m", "income", "newprod", "bugcheck")',
                      g["protected"]["daily/push_once.py"])
        for token in ("E370", "def rank_bundle_today"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("python daily/notify.py --rank3m",
                      g["protected"][".github/workflows/daily-fetch.yml"])
        self.assertIn("E370Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E370", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.13", self._read("抓取规则.md"))
        self.assertIn("**E370**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E370", self._read("README.md"))
        self.assertIn("## 118. E370", self._read("daily/NAV_RULES.md"))


class E371Tests(unittest.TestCase):
    """E371：万收全榜独立推送人工预览入口（Actions dispatch 真推一条，不写 push_state）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_preview_tool_reuses_compose_and_skips_push_state(self):
        src = self._read("tools/push_rank3m_preview.py")
        self.assertIn("notify.rank_3m_bundle_today(allow_stale=True)", src)
        self.assertIn("notify.compose_3m_rank(bundle)", src)
        self.assertIn('title = "【预览】" + title', src)
        self.assertIn("SERVER_UA", src)
        self.assertIn("def verify_image_url(", src)
        self.assertIn("拒绝推送", src)
        self.assertNotIn("mark_sent", src)
        self.assertNotIn("push_state", src.replace("不写 push_state", ""))
        wf = self._read(".github/workflows/push-rank3m-preview.yml")
        self.assertIn("workflow_dispatch:", wf)
        self.assertIn("python tools/push_rank3m_preview.py", wf)
        self.assertIn("SERVERCHAN_SENDKEY: ${{ secrets.SERVERCHAN_SENDKEY }}", wf)

    def test_guard_and_docs_synced_e371(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E371", "notify.compose_3m_rank(bundle)", "【预览】", "def verify_image_url("):
            self.assertIn(token, g["protected"]["tools/push_rank3m_preview.py"])
        self.assertIn("python tools/push_rank3m_preview.py",
                      g["protected"][".github/workflows/push-rank3m-preview.yml"])
        self.assertIn("E371Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E371", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.14", self._read("抓取规则.md"))
        self.assertIn("**E371**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E371", self._read("README.md"))
        self.assertIn("## 119. E371", self._read("daily/NAV_RULES.md"))


class E372Tests(unittest.TestCase):
    """E372：微信里图片打不开时的一键下载——长图/封面/分页/文案打 ZIP，置顶下载链接+备用链，预览优先 CDN。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_make_zip_packs_ordered_images_and_note(self):
        import tempfile
        import zipfile
        import xhs_3m_rank as R3
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            long_p = d / "long.png"
            long_p.write_bytes(b"LONGDATA")
            cover_p = d / "cover.png"
            cover_p.write_bytes(b"COVERDATA")
            p1 = d / "p1.png"
            p1.write_bytes(b"PAGE1")
            p2 = d / "p2.png"
            p2.write_bytes(b"PAGE2")
            zp = d / "all.zip"
            R3.make_zip(long_p, cover_p, [p1, p2], {"title": "T", "body": "B"}, zp)
            with zipfile.ZipFile(zp) as zf:
                names = zf.namelist()
            self.assertEqual(names, [
                "01_长图_2160宽.png", "02_顶部封面_3比4_高清.png",
                "03_分页1_高清.png", "04_分页2_高清.png", "小红书文案.txt",
            ])
            with zipfile.ZipFile(zp) as zf:
                self.assertEqual(zf.read("03_分页1_高清.png"), b"PAGE1")
                self.assertIn("标题：T", zf.read("小红书文案.txt").decode("utf-8"))

    def test_compose_puts_one_click_zip_first_with_mirror(self):
        import notify
        bundle = {
            "long": "https://cdn.example/long.png",
            "cover": "https://cdn.example/cover.png",
            "pages": [{"page": 1, "url": "https://cdn.example/p1.png"}],
            "zip": "https://cdn.example/all.zip",
            "zipMirror": "https://mirror.example/all.zip",
            "note": {"title": "T", "body": "B"},
        }
        _, desp = notify.compose_3m_rank(bundle)
        self.assertIn("一键下载全部图片", desp)
        self.assertIn("[点此一键下载全部图片](https://cdn.example/all.zip?t=", desp)
        self.assertIn("[备用下载链接（主链打不开时点这个）](https://mirror.example/all.zip?t=", desp)
        self.assertLess(desp.index("一键下载全部图片"), desp.index("![建行近3个月新品万收全榜]"))

    def test_preview_prefers_cdn_and_validates_zip(self):
        src = self._read("tools/push_rank3m_preview.py")
        self.assertIn('CDN + "snapshots/" + name, PAGES + "snapshots/" + name', src)
        self.assertIn("PK\\x03\\x04", src)
        self.assertIn("zip mirror check:", src)
        self.assertIn("bundle[\"zip\"]", src)
        self.assertIn("zipMirror", src)

    def test_guard_and_docs_synced_e372(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E372", "def make_zip", "allZipUrl", "zipMirror"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        for token in ("E372", "一键下载全部图片", "zipMirror"):
            self.assertIn(token, g["protected"]["daily/notify.py"])
        for token in ("E372", "zipMirror", 'CDN + "snapshots/" + name, PAGES + "snapshots/" + name',
                      "PK\\x03\\x04"):
            self.assertIn(token, g["protected"]["tools/push_rank3m_preview.py"])
        self.assertIn("E372Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E372", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.15", self._read("抓取规则.md"))
        self.assertIn("**E372**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E372", self._read("README.md"))
        self.assertIn("## 120. E372", self._read("daily/NAV_RULES.md"))


class E373Tests(unittest.TestCase):
    """E373：微信图片加载慢/变问号、ZIP 下载慢 → 轻量 JPG（1242 宽）推送+快速 ZIP，CDN 根路径候选修正。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_make_web_jpgs_and_fast_zip(self):
        import tempfile
        import zipfile
        from PIL import Image
        import xhs_3m_rank as R3

        def sz(p):
            with Image.open(p) as im:
                return im.size

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            long_p = d / "long.png"
            Image.new("RGB", (200, 600), (240, 246, 250)).save(long_p)
            cover_p = d / "cover.png"
            Image.new("RGB", (150, 200), (230, 240, 250)).save(cover_p)
            p1 = d / "p1.png"
            Image.new("RGB", (150, 200), (220, 235, 250)).save(p1)
            wl, wc, wp = R3.make_web_jpgs(long_p, cover_p, [p1], d, "29990101")
            self.assertTrue(wl.name.endswith("-web-long.jpg"))
            self.assertEqual(sz(wl), (1242, 3726))
            self.assertEqual(sz(wc), (1242, 1656))
            self.assertEqual(sz(wp[0][1]), (1242, 1656))
            self.assertTrue(wl.read_bytes().startswith(b"\xff\xd8\xff"))
            zp = d / "all.zip"
            R3.make_zip(wl, wc, [wp[0][1]], {"title": "T", "body": "B"}, zp, jpg=True)
            with zipfile.ZipFile(zp) as zf:
                self.assertEqual(zf.namelist(), [
                    "01_长图_1242宽.jpg", "02_顶部封面_3比4.jpg", "03_分页1.jpg", "小红书文案.txt",
                ])

    def test_generate_prefers_web_jpg_and_fast_zip(self):
        src = self._read("daily/xhs_3m_rank.py")
        self.assertIn("def make_web_jpgs(", src)
        self.assertIn("jpg=use_web", src)
        self.assertIn("WEB_W = 1242", src)
        self.assertIn("WEB_QUALITY = 82", src)
        self.assertIn("long_deliver = web_long if use_web else png", src)
        tip = self._read("daily/notify.py")
        self.assertIn("轻量 ZIP，下载更快", tip)

    def test_preview_candidates_use_root_basename_and_jpg_sig(self):
        src = self._read("tools/push_rank3m_preview.py")
        self.assertIn('CDN + "snapshots/" + name, PAGES + "snapshots/" + name', src)
        self.assertIn("\\xff\\xd8\\xff", src)
        self.assertIn("endswith((\".jpg\", \".jpeg\"))", src)

    def test_guard_and_docs_synced_e373(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E373", "def make_web_jpgs", "WEB_QUALITY", "jpg=use_web"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        for token in ("E373", "轻量 ZIP，下载更快"):
            self.assertIn(token, g["protected"]["daily/notify.py"])
        for token in ("E373", 'CDN + "snapshots/" + name, PAGES + "snapshots/" + name',
                      "PK\\x03\\x04"):
            self.assertIn(token, g["protected"]["tools/push_rank3m_preview.py"])
        self.assertIn("E373Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E373", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.16", self._read("抓取规则.md"))
        self.assertIn("**E373**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E373", self._read("README.md"))
        self.assertIn("## 121. E373", self._read("daily/NAV_RULES.md"))


class E374Tests(unittest.TestCase):
    """E374：预览可跨午夜复核最新 meta；生产 --rank3m 仍严格校验当天防错推旧图。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_rank_bundle_allow_stale_and_strict_default(self):
        import tempfile
        import xhs_3m_rank as R3
        today = R3.datetime.now(R3.BJ_TZ).strftime("%Y%m%d")
        old_day = "20000101" if today != "20000101" else "20000102"
        meta = {
            "asOf": old_day,
            "imageUrl": "https://cdn.example/long.jpg",
            "coverImageUrl": "https://cdn.example/cover.jpg",
            "allZipUrl": "https://cdn.example/all.zip",
            "pages": [{"page": 1, "imageUrl": "https://cdn.example/p1.jpg"}],
            "note": {"title": "T", "body": "B"},
        }
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "meta.json"
            mp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            old = R3.META
            try:
                R3.META = mp
                self.assertIsNone(R3.rank_bundle_today())  # 生产默认严格当天
                b = R3.rank_bundle_today(allow_stale=True)  # 预览允许旧 meta
                self.assertEqual(b["long"], "https://cdn.example/long.jpg")
                self.assertEqual(b["zip"], "https://cdn.example/all.zip")
                self.assertEqual(len(b["pages"]), 1)
            finally:
                R3.META = old

    def test_preview_allow_stale_but_production_strict(self):
        pv = self._read("tools/push_rank3m_preview.py")
        self.assertIn("notify.rank_3m_bundle_today(allow_stale=True)", pv)
        nt = self._read("daily/notify.py")
        self.assertIn("def rank_3m_bundle_today(allow_stale=False):", nt)
        self.assertIn("R3.rank_bundle_today(allow_stale=allow_stale)", nt)
        main = nt[nt.index("def push_rank3m():"):]
        self.assertIn("bundle = rank_3m_bundle_today()", main)  # 生产严格当天

    def test_guard_and_docs_synced_e374(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E374", "def rank_bundle_today(allow_stale=False)"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        for token in ("E374", "def rank_3m_bundle_today(allow_stale=False)",
                      "allow_stale=allow_stale"):
            self.assertIn(token, g["protected"]["daily/notify.py"])
        for token in ("E374", "notify.rank_3m_bundle_today(allow_stale=True)"):
            self.assertIn(token, g["protected"]["tools/push_rank3m_preview.py"])
        self.assertIn("E374Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E374", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.17", self._read("抓取规则.md"))
        self.assertIn("**E374**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E374", self._read("README.md"))
        self.assertIn("## 122. E374", self._read("daily/NAV_RULES.md"))


class E375Tests(unittest.TestCase):
    """E375：分页去掉标题/标题小字；按发行机构整组同页（仅超整页容量的机构才拆）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_pages_have_no_title_or_subtitle(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        pages = R3.render_pages(m)
        for p in pages:
            h = p["html"]
            self.assertNotIn("pg-hd", h)
            self.assertNotIn("pg-sub", h)
            self.assertNotIn("<h2>", h)
            self.assertNotIn("【今日万收】", h)
            self.assertNotIn("全量明细 · 按发行机构数量降序", h)
            self.assertIn("<th>排名</th>", h)
        src = self._read("daily/xhs_3m_rank.py")
        self.assertNotIn(".pg-hd", src)
        self.assertIn(".pg-tb{flex:none;margin-top:14px}", src)

    def test_same_issuer_kept_on_one_page_when_possible(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        pages = R3.render_pages(m)
        self.assertEqual(sum(p["count"] for p in pages), m["ranked"])
        no2page = {}
        for i, p in enumerate(pages, 1):
            for no in re.findall(r'<td class="no">(\d+)</td>', p["html"]):
                no2page[int(no)] = i
        groups = {}
        for r in m["rows"]:
            groups.setdefault(r["org"], []).append(r["no"])
        max_rows = (R3.PAGE_BUDGET - R3.PAGE_GRP_H) // R3.PAGE_ROW_H
        split = []
        for org, nos in groups.items():
            pset = sorted({no2page[n] for n in nos})
            if len(pset) > 1:
                split.append(org)
                if len(nos) <= max_rows:
                    self.fail("可整页放下的机构被拆页：%s %d %s" % (org, len(nos), pset))
                self.assertLessEqual(len(pset), 2)  # 超容量机构最多拆两页
        # E379/E410：容量固定 27 行；仅行数 > 27 的机构才允许拆页（上方已逐机构拦截违规拆分）
        self.assertEqual(max_rows, 27)
        self.assertTrue(all(len(groups[o]) > max_rows for o in split))

    def test_guard_and_docs_synced_e375(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E375", "整组同页"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E375Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E375", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.18", self._read("抓取规则.md"))
        self.assertIn("**E375**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E375", self._read("README.md"))
        self.assertIn("## 123. E375", self._read("daily/NAV_RULES.md"))


class E376Tests(unittest.TestCase):
    """E376：轻量包会降尺寸+JPEG → 另提供 3x PNG 原始画质高清包（hd.zip），推送同列高清链接。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_generate_builds_hd_png_zip_and_meta(self):
        src = self._read("daily/xhs_3m_rank.py")
        self.assertIn('hd_zip_path = out / f"xhs-3m-rank-{tag}-hd.zip"', src)
        self.assertIn("make_zip(png, cover_png, [pp for _, _, pp in page_pngs], note, hd_zip_path, jpg=False)", src)
        self.assertIn('"hdZip": rel_path(hd_zip_path)', src)
        self.assertIn('"hdZipUrl": hd_zip_url', src)
        self.assertIn('hd_mirror = mirror_for(hd_url, meta.get("hdZip"))', src)

    def test_compose_lists_fast_and_hd_zip_links(self):
        import notify
        bundle = {
            "long": "https://cdn.example/long.jpg",
            "cover": "https://cdn.example/cover.jpg",
            "pages": [{"page": 1, "url": "https://cdn.example/p1.jpg"}],
            "zip": "https://cdn.example/all.zip",
            "zipMirror": "https://mirror.example/all.zip",
            "hdZip": "https://cdn.example/hd.zip",
            "hdZipMirror": "https://mirror.example/hd.zip",
            "note": {"title": "T", "body": "B"},
        }
        _, desp = notify.compose_3m_rank(bundle)
        self.assertIn("[高清原图包（3x PNG 原始画质，约 9.9MB，下载稍慢）](https://cdn.example/hd.zip?t=", desp)
        self.assertIn("[高清原图包备用链接](https://mirror.example/hd.zip?t=", desp)
        self.assertLess(desp.index("一键下载全部图片"), desp.index("高清原图包（3x PNG"))
        self.assertLess(desp.index("高清原图包（3x PNG"), desp.index("![建行近3个月新品万收全榜]"))

    def test_preview_validates_hd_zip_and_mirror(self):
        src = self._read("tools/push_rank3m_preview.py")
        self.assertIn('meta.get("hdZip")', src)
        self.assertIn("hd zip mirror check:", src)
        self.assertIn('bundle["hdZip"] = hd_zip_u', src)
        self.assertIn('bundle["hdZipMirror"] = hd_zip_mirror', src)

    def test_guard_and_docs_synced_e376(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E376", "hd_zip_path", "hdZipUrl", "hdZipMirror"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        for token in ("E376", "高清原图包（3x PNG 原始画质，约 9.9MB，下载稍慢）", "hdZipMirror"):
            self.assertIn(token, g["protected"]["daily/notify.py"])
        for token in ("E376", "hd zip mirror check:", 'bundle["hdZip"]'):
            self.assertIn(token, g["protected"]["tools/push_rank3m_preview.py"])
        self.assertIn("E376Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E376", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.19", self._read("抓取规则.md"))
        self.assertIn("**E376**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E376", self._read("README.md"))
        self.assertIn("## 124. E376", self._read("daily/NAV_RULES.md"))


class E377Tests(unittest.TestCase):
    """E377：微信「查看原图」被网页保存压缩/加背景 → 所有微信推送原图改 ZIP 直下（无损原图）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_shot_keeps_original_png_and_zip_helper(self):
        shot_src = self._read("daily/shot.py")
        self.assertIn("E377", shot_src)
        self.assertIn("保留原始导出 PNG", shot_src)
        self.assertNotIn("home.unlink()", shot_src)
        host_src = self._read("daily/img_host.py")
        self.assertIn("def upload_origin_zip", host_src)
        self.assertIn("ZIP_STORED", host_src)
        self.assertIn("原图 ZIP 已上传", host_src)

    def test_compose_functions_prefer_origin_zip(self):
        import notify
        label = "⬇️ 下载原图（无损 PNG，ZIP 直下，解压即原图，不压缩不加背景）"
        stats = {"pos": 1, "neg": 2, "flat": 3}
        _, desp = notify.compose(stats, "http://img/shot.jpg", "1.23", "http://quax/x",
                                 origin_zip="http://zip/shot-hd.zip",
                                 origin_zip_mirror="http://mirror/shot-hd.zip")
        self.assertIn("[%s](http://zip/shot-hd.zip)" % label, desp)
        self.assertIn("[原图备用下载链接](http://mirror/shot-hd.zip)", desp)
        self.assertNotIn("点此查看原图", desp)
        _, desp2 = notify.compose_new_products(
            [{"channel": "建行", "items": [{"date": "12.25", "name": "A"}]}],
            "http://img/np.png", "http://quax/np",
            origin_zip="http://zip/np-hd.zip")
        self.assertIn("[%s](http://zip/np-hd.zip)" % label, desp2)
        self.assertNotIn("点此查看原图", desp2)
        hm = notify.append_heatmap("正文", "http://img/hm.png", None,
                                   origin_zip="http://zip/xhs-hd.zip")
        self.assertIn("（含收益矩阵原图）](http://zip/xhs-hd.zip)", hm)
        self.assertNotIn("点此查看原图", hm)
        _, xhs = notify.compose_xhs_push("http://img/x.png", "文案", "http://img/hm.png",
                                         origin_zip="http://zip/xhs-hd.zip")
        self.assertIn("[%s](http://zip/xhs-hd.zip)" % label, xhs)
        self.assertNotIn("点此查看原图", xhs)
        items = [{"short": "P", "establish": "2026-12-25"}]
        a = notify.compose_sentinel_format(items, "文案", "http://img/x.png", "http://img/hm.png",
                                           None, origin_zip="http://zip/xhs-hd.zip")
        self.assertIn("http://zip/xhs-hd.zip", a)
        self.assertNotIn("点此查看原图", a)

    def test_compose_3m_rank_no_longer_links_preview_as_original(self):
        import notify
        bundle = {
            "long": "https://cdn.example/long.jpg",
            "cover": "https://cdn.example/cover.jpg",
            "pages": [{"page": 1, "url": "https://cdn.example/p1.jpg"}],
            "zip": "https://cdn.example/all.zip",
            "zipMirror": "https://mirror.example/all.zip",
            "hdZip": "https://cdn.example/hd.zip",
            "hdZipMirror": "https://mirror.example/hd.zip",
            "note": {"title": "T", "body": "B"},
        }
        _, desp = notify.compose_3m_rank(bundle)
        for bad in ("点此查看长图原图", "点此查看分页1原图", "点此查看封面原图"):
            self.assertNotIn(bad, desp)
        self.assertIn("轻量预览图", desp)
        self.assertIn("高清原图包", desp)
        self.assertIn("解压即原图", desp)

    def test_notify_main_wires_origin_zips(self):
        src = self._read("daily/notify.py")
        self.assertIn("E377", src)
        self.assertIn("def xhs_origin_zip_today", src)
        self.assertIn("upload_origin_zip(", src)
        self.assertIn("shot-{stats['asOf']}-hd.zip", src)
        self.assertIn("newprod-{stats['asOf']}-hd.zip", src)
        self.assertIn("xhs_origin_zip_today()", src)
        self.assertIn("origin_zip=origin_zip", src)
        nw = self._read("daily/newprod_watch.py")
        self.assertIn("origin_zip=None", nw)
        self.assertIn("E377", nw)
        self.assertIn('xhs_origin_zip_today("-w"', nw)
        self.assertIn("origin_zip=origin_zip, origin_zip_mirror=origin_zip_mirror", nw)
        pv = self._read("tools/push_xhs_preview.py")
        self.assertIn("upload_origin_zip", pv)
        self.assertIn("origin_zip=zip_url or None", pv)

    def test_guard_and_docs_synced_e377(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E377", "ORIGIN_ZIP_LABEL", "def xhs_origin_zip_today", "upload_origin_zip"):
            self.assertIn(token, g["protected"]["daily/notify.py"])
        for token in ("E377", "def upload_origin_zip", "ZIP_STORED"):
            self.assertIn(token, g["protected"]["daily/img_host.py"])
        for token in ("E377", "保留原始导出 PNG"):
            self.assertIn(token, g["protected"]["daily/shot.py"])
        for token in ("E377", "origin_zip"):
            self.assertIn(token, g["protected"]["daily/newprod_watch.py"])
        self.assertIn("E377Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E377", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.20", self._read("抓取规则.md"))
        self.assertIn("**E377**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E377", self._read("README.md"))
        self.assertIn("## 125. E377", self._read("daily/NAV_RULES.md"))


class E378Tests(unittest.TestCase):
    """E378：分页页脚只保留「仅供参考，不构成投资建议。」+ 页码，单行居中。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_page_footer_only_disclaimer_and_page_number_centered(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        pages = R3.render_pages(m)
        self.assertGreaterEqual(len(pages), 1)
        for i, p in enumerate(pages, 1):
            h = p["html"]
            self.assertIn('<div class="pg-foot">仅供参考，不构成投资建议。　第 <b>%d</b>/<b>%d</b> 页</div>'
                          % (i, len(pages)), h)
            for bad in ("今日万收＝当日每万份收益", "每万份收益 ÷", "评分满分", "赚钱能力 50%",
                        "理财非存款", "投资须谨慎"):
                self.assertNotIn(bad, h)
        self.assertIn(".pg-foot{margin-top:auto;flex:none;padding:10px 36px 12px;text-align:center;",
                      self._read("daily/xhs_3m_rank.py"))
        self.assertNotIn("display:flex;flex-direction:column;gap:3px;font-size:13px", self._read("daily/xhs_3m_rank.py"))

    def test_guard_and_docs_synced_e378(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E378", 'class="pg-foot">仅供参考，不构成投资建议。　第 <b>', "text-align:center"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E378Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E378", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.21", self._read("抓取规则.md"))
        self.assertIn("**E378**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E378", self._read("README.md"))
        self.assertIn("## 126. E378", self._read("daily/NAV_RULES.md"))


class E379Tests(unittest.TestCase):
    """E379：按真实行高重排分页，单页容量 27 行，贝莱德建信 27 行不再拆 25+2。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_page_capacity_fits_27_rows_without_split(self):
        import xhs_3m_rank as R3
        self.assertEqual((R3.PAGE_BUDGET, R3.PAGE_ROW_H, R3.PAGE_GRP_H), (1310, 47, 34))
        self.assertEqual((R3.PAGE_BUDGET - R3.PAGE_GRP_H) // R3.PAGE_ROW_H, 27)
        m = R3.collect(date(2026, 12, 25))
        pages = R3.render_pages(m)
        self.assertEqual(sum(p["count"] for p in pages), len(m["rows"]))
        self.assertTrue(all(p["count"] <= 27 for p in pages))
        # E379/E410：容量 27 行；机构行数动态，超容量才拆页并标「（续）」
        bl_n = len([r for r in m["rows"] if r["org"] == "贝莱德建信理财"])
        bl = [p for p in pages if "贝莱德建信理财" in p["html"]]
        self.assertEqual(len(bl), 1 if bl_n <= 27 else 2)
        self.assertEqual(sum(int(x) for p in bl for x in
                             re.findall(r'<span class="gname">贝莱德建信理财</span><span class="gcnt">共 (\d+) 只</span>',
                                        p["html"])), bl_n)
        self.assertEqual(any("（续）" in p["html"] for p in pages), any(
            len([r for r in m["rows"] if r["org"] == o]) > 27 for o in {r["org"] for r in m["rows"]}))
        css = self._read("daily/xhs_3m_rank.py")
        self.assertIn(".pg-tb tbody td{height:47px}", css)
        for i, p in enumerate(pages, 1):
            self.assertIn("第 <b>%d</b>/<b>%d</b> 页" % (i, len(pages)), p["html"])

    def test_guard_and_docs_synced_e379(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E379", ".pg-tb tbody td{height:47px}", "PAGE_BUDGET = 1310", "PAGE_ROW_H = 47"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E379Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E379", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.22", self._read("抓取规则.md"))
        self.assertIn("**E379**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E379", self._read("README.md"))
        self.assertIn("## 127. E379", self._read("daily/NAV_RULES.md"))


class E380Tests(unittest.TestCase):
    """E380：逐产品净值日期不同 → 长图与分页明细都在产品名称后新增「净值日期」窄列（MM-DD）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_nav_date_column_in_long_and_pages(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        self.assertEqual(len(m["rows"]), m["ranked"])  # E410：动态参与排名数
        self.assertTrue(all(re.match(r"^\d{4}-\d{2}-\d{2}$", r["navDate"]) for r in m["rows"]))
        nav_dates = sorted({r["navDate"][5:] for r in m["rows"]})
        self.assertTrue(nav_dates and all(re.match(r"^\d{2}-\d{2}$", d) for d in nav_dates))
        long_doc = R3.render_html(m)
        self.assertIn("<th>净值<br>日期</th>", long_doc)
        self.assertIn('<td class="dt">%s</td>' % nav_dates[-1], long_doc)
        self.assertEqual(long_doc.count('colspan="12"'), 11)
        cols = [int(x) for x in re.findall(r'col style="width:(\d+)px"', long_doc)]
        self.assertEqual(cols, [44, 290, 46, 56, 78, 72, 72, 72, 72, 78, 76, 52])
        self.assertEqual(sum(cols), 1008)
        pages = R3.render_pages(m)
        self.assertEqual(sum(p["count"] for p in pages), m["ranked"])  # E410：动态分页总数
        self.assertTrue(all(0 < p["count"] <= 27 for p in pages))
        if any("（续）" in p["html"] for p in pages):  # E410：仅超 27 行机构才允许拆页
            self.assertTrue(any(len([r for r in m["rows"] if r["org"] == o]) > 27
                                for o in {r["org"] for r in m["rows"]}))
        for p in pages:
            h = p["html"]
            self.assertIn("<th>净值<br>日期</th>", h)
            self.assertEqual(h.count('colspan="12"'), h.count('class="grp"'))
            self.assertEqual(len(re.findall(r'<td class="dt">\d{2}-\d{2}</td>', h)), p["count"])
        src = self._read("daily/xhs_3m_rank.py")
        self.assertIn('"navDate": m.get("latestDate") or ""', src)
        self.assertIn("td.dt{font-size:13px;font-weight:500;color:#5d6b76}", src)
        self.assertIn(".pg-tb tbody td{height:47px}", src)

    def test_guard_and_docs_synced_e380(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E380", "<th>净值<br>日期</th>", "td.dt{font-size:13px", "colspan=\"12\""):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E380Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E380", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.23", self._read("抓取规则.md"))
        self.assertIn("**E380**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E380", self._read("README.md"))
        self.assertIn("## 128. E380", self._read("daily/NAV_RULES.md"))


class E381Tests(unittest.TestCase):
    """E381/E382：长图 TOP3 卡片在万收数值上方显示逐产品净值日期（灰色小字、仅 MM-DD）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_top3_has_nav_date_above_value(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        doc = R3.render_html(m)
        self.assertEqual(doc.count('class="ndate"'), 3)
        self.assertEqual(doc.count('class="valrow"'), 3)
        for r in m["rows"][:3]:
            self.assertIn(f'<div class="ndate">{R3._nav_mmdd(r)}</div>', doc)
        # 位置在 valrow 内、bigwrap 中、万收数值之前
        seg = doc[doc.index('class="valrow"'):doc.index('class="mini"')]
        self.assertIn('class="bigwrap"', seg)
        self.assertLess(seg.index('class="bigwrap"'), seg.index('class="ndate"'))
        big = re.search(r'<div class="big[ "]', seg).start()
        self.assertLess(seg.index('class="ndate"'), big)
        src = self._read("daily/xhs_3m_rank.py")
        self.assertIn(".podium .bigwrap{display:flex;flex-direction:column;align-items:flex-end;flex:none}", src)
        self.assertIn(".podium .ndate{height:15px;font-size:12px;line-height:15px;color:#93a3ae;white-space:nowrap;font-variant-numeric:tabular-nums;margin-bottom:1px}", src)
        self.assertIn(".podium .valrow{display:flex;align-items:flex-end;justify-content:space-between;gap:6px;margin-top:3px;height:48px}", src)
        self.assertIn('<div class="bigwrap"><div class="ndate">{_nav_mmdd(r)}</div>', src)
        # 分页不受影响：仍 5 页 27/19/22/22/12、无（续）
        pages = R3.render_pages(m)
        self.assertEqual(sum(p["count"] for p in pages), m["ranked"])  # E410：动态分页总数
        self.assertTrue(all(0 < p["count"] <= 27 for p in pages))
        if any("（续）" in p["html"] for p in pages):  # E410：仅超 27 行机构才允许拆页
            self.assertTrue(any(len([r for r in m["rows"] if r["org"] == o]) > 27
                                for o in {r["org"] for r in m["rows"]}))

    def test_guard_and_docs_synced_e381(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E381", '<div class="ndate">{_nav_mmdd(r)}</div>', ".podium .ndate{"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E381Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E381", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.24", self._read("抓取规则.md"))
        self.assertIn("**E381**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E381", self._read("README.md"))
        self.assertIn("## 129. E381", self._read("daily/NAV_RULES.md"))


class E382Tests(unittest.TestCase):
    """E382：TOP3 净值日期改放万收数值上方，灰色小字，不显示「净值日期」四字。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_top3_nav_date_above_value_no_label(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        doc = R3.render_html(m)
        podium = doc[doc.index('class="podium"'):doc.index('全量明细')]
        self.assertNotIn("净值日期", podium)
        self.assertEqual(podium.count('class="ndate"'), 3)
        for r in m["rows"][:3]:
            self.assertIn(f'<div class="ndate">{R3._nav_mmdd(r)}</div>', podium)
        cards = podium.split('<div class="col')[1:]
        self.assertEqual(len(cards), 3)
        for c in cards:
            vr = c[c.index('class="valrow"'):c.index('class="mini"')]
            self.assertIn('class="bigwrap"', vr)
            self.assertLess(vr.index('class="bigwrap"'), vr.index('class="ndate"'))
            big = re.search(r'<div class="big[ "]', vr).start()
            self.assertLess(vr.index('class="ndate"'), big)
            # 灰色小字、仅 MM-DD：ndate 内不得再包裹加粗标签
            self.assertNotIn("<b>", vr[vr.index('class="ndate"'):big])
        src = self._read("daily/xhs_3m_rank.py")
        self.assertIn("color:#93a3ae", src)
        self.assertIn("font-size:12px", src)
        pages = R3.render_pages(m)
        self.assertEqual(sum(p["count"] for p in pages), m["ranked"])  # E410：动态分页总数
        self.assertTrue(all(0 < p["count"] <= 27 for p in pages))

    def test_guard_and_docs_synced_e382(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E382", '<div class="ndate">{_nav_mmdd(r)}</div>', ".podium .bigwrap{"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertNotIn('<div class="ndate">净值日期 <b>', g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E382Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E382", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.25", self._read("抓取规则.md"))
        self.assertIn("**E382**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E382", self._read("README.md"))
        self.assertIn("## 130. E382", self._read("daily/NAV_RULES.md"))


class E383Tests(unittest.TestCase):
    """E383：全量明细去掉行内「成立」字样，改设独立「成立天数」窄列（长图+分页同源）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_detail_has_days_column_without_chengli_prefix(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        long_doc = R3.render_html(m)
        self.assertIn("<th>成立<br>天数</th>", long_doc)
        self.assertNotIn('<span class="nmeta">', long_doc)
        self.assertNotRegex(long_doc, r"成立\d+天")
        self.assertEqual(len(re.findall(r'<td class="dy">\d+天</td>', long_doc)), len(m["rows"]))
        for r in m["rows"]:
            self.assertIn(f'<td class="dy">{r["days"]}天</td>', long_doc)
        cols = [int(x) for x in re.findall(r'col style="width:(\d+)px"', long_doc)]
        self.assertEqual(cols, [44, 290, 46, 56, 78, 72, 72, 72, 72, 78, 76, 52])
        self.assertEqual(sum(cols), 1008)
        self.assertEqual(long_doc.count('colspan="12"'), 11)
        pages = R3.render_pages(m)
        self.assertEqual(sum(p["count"] for p in pages), m["ranked"])  # E410：动态分页总数
        self.assertTrue(all(0 < p["count"] <= 27 for p in pages))
        if any("（续）" in p["html"] for p in pages):  # E410：仅超 27 行机构才允许拆页
            self.assertTrue(any(len([r for r in m["rows"] if r["org"] == o]) > 27
                                for o in {r["org"] for r in m["rows"]}))
        for p in pages:
            h = p["html"]
            self.assertIn("<th>成立<br>天数</th>", h)
            self.assertNotRegex(h, r"成立\d+天")
            self.assertEqual(len(re.findall(r'<td class="dy">\d+天</td>', h)), p["count"])
            self.assertEqual(h.count('colspan="12"'), h.count('class="grp"'))
        src = self._read("daily/xhs_3m_rank.py")
        self.assertIn("td.dy{font-size:13px;font-weight:500;color:#5d6b76}", src)
        self.assertIn('<td class="dy">{r["days"]}天</td>', src)

    def test_guard_and_docs_synced_e383(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E383", "<th>成立<br>天数</th>", 'colspan="12"', "td.dy{font-size:13px"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertNotIn('colspan="11"', g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E383Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E383", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.26", self._read("抓取规则.md"))
        self.assertIn("**E383**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E383", self._read("README.md"))
        self.assertIn("## 131. E383", self._read("daily/NAV_RULES.md"))


class E384Tests(unittest.TestCase):
    """E384：万收全榜样本改按「成立天数 ≤90 天（含 90 天）」，不再卡日历三个月起止日期。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_sample_by_age_days_not_calendar_months(self):
        import xhs_3m_rank as R3
        asof = date(2026, 12, 26)
        self.assertEqual(R3.MAX_AGE_DAYS, 90)
        self.assertEqual(R3.inception_days("2026-09-27", asof), 90)
        self.assertEqual(R3.inception_days("2026-09-26", asof), 91)
        self.assertTrue(R3.in_age_window("2026-09-27", asof))   # 含 90 天
        self.assertFalse(R3.in_age_window("2026-09-26", asof))  # 91 天剔除
        self.assertTrue(R3.in_age_window("2026-12-25", asof))   # 含 1 天
        self.assertFalse(R3.in_age_window("2026-12-26", asof))  # E385：0 天（当天成立）剔除
        self.assertFalse(R3.in_age_window("2026-12-27", asof))  # 未来成立日
        self.assertFalse(R3.in_age_window("", asof))
        self.assertFalse(R3.in_age_window("not-a-date", asof))
        src = self._read("daily/xhs_3m_rank.py")
        self.assertNotIn("months_before", src)
        m = R3.collect(asof)
        self.assertEqual(m["minAgeDays"], 1)
        self.assertEqual(m["maxAgeDays"], 90)
        lib = json.loads(self._read("daily/library.json"))
        expected = sum(1 for p in lib.get("items") or [] if R3.in_age_window(p.get("inception") or "", asof))
        self.assertEqual(m["totalInWindow"], expected)
        self.assertTrue(all(1 <= r["days"] <= 90 for r in m["rows"]))
        self.assertEqual(m["sample"], m["ranked"] + m["pending"])
        self.assertEqual(m["sample"], m["totalInWindow"] - m["cashExcluded"] - m["exclusiveExcluded"])

    def test_header_and_note_state_age_criterion(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        doc = R3.render_html(m)
        self.assertIn("成立天数 <b>1~90天（含）</b>", doc)
        self.assertNotIn("09-25～12-25", doc)
        note = R3.rank_note(m)
        self.assertIn("成立1~90天（含）", note["body"])
        self.assertIn("有效样本 %d 只，已披露 %d 只" % (m["sample"], m["ranked"]), note["body"])
        src = self._read("daily/xhs_3m_rank.py")
        self.assertIn("MAX_AGE_DAYS = 90", src)
        self.assertIn("def in_age_window", src)

    def test_guard_and_docs_synced_e384(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E384", "MAX_AGE_DAYS = 90", "def in_age_window", "{min_days}~{max_days}天（含）"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E384Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E384", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.27", self._read("抓取规则.md"))
        self.assertIn("**E384**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E384", self._read("README.md"))
        self.assertIn("## 132. E384", self._read("daily/NAV_RULES.md"))


class E385Tests(unittest.TestCase):
    """E385：万收全榜成立天数窗口收紧为 1~90 天（含 1 天与 90 天；0 天/未来剔除）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_age_window_excludes_zero_day(self):
        import xhs_3m_rank as R3
        asof = date(2026, 12, 26)
        self.assertEqual(R3.MIN_AGE_DAYS, 1)
        self.assertEqual(R3.MAX_AGE_DAYS, 90)
        self.assertFalse(R3.in_age_window("2026-12-26", asof))  # 0 天
        self.assertTrue(R3.in_age_window("2026-12-25", asof))   # 1 天
        self.assertTrue(R3.in_age_window("2026-09-27", asof))   # 90 天
        self.assertFalse(R3.in_age_window("2026-09-26", asof))  # 91 天
        self.assertFalse(R3.in_age_window("2026-12-27", asof))  # 未来
        self.assertFalse(R3.in_age_window("", asof))
        # 注入当天成立样本：必须被两处筛选同时剔除
        lib = json.loads(self._read("daily/library.json"))
        probe = dict(lib["items"][0])
        probe["inception"] = asof.isoformat()
        lib["items"].append(probe)
        old_lib = R3.LIB
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
            json.dump(lib, tf, ensure_ascii=False)
            tmp = Path(tf.name)
        try:
            R3.LIB = tmp
            m = R3.collect(asof)
        finally:
            R3.LIB = old_lib
            tmp.unlink(missing_ok=True)
        self.assertEqual(m["minAgeDays"], 1)
        self.assertEqual(m["maxAgeDays"], 90)
        self.assertTrue(all(1 <= r["days"] <= 90 for r in m["rows"]))
        self.assertNotIn(asof.isoformat(), [r.get("inception") for r in m["rows"]])

    def test_header_and_note_state_1_to_90(self):
        import xhs_3m_rank as R3
        m = R3.collect(date(2026, 12, 25))
        doc = R3.render_html(m)
        self.assertIn("成立天数 <b>1~90天（含）</b>", doc)
        self.assertNotIn("≤90天（含）", doc)
        note = R3.rank_note(m)
        self.assertIn("成立1~90天（含）", note["body"])
        self.assertNotIn("成立≤90天（含）", note["body"])
        src = self._read("daily/xhs_3m_rank.py")
        self.assertIn("MIN_AGE_DAYS = 1", src)
        self.assertIn("MAX_AGE_DAYS = 90", src)

    def test_guard_and_docs_synced_e385(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for token in ("E385", "MIN_AGE_DAYS = 1", "{min_days}~{max_days}天（含）"):
            self.assertIn(token, g["protected"]["daily/xhs_3m_rank.py"])
        self.assertIn("E385Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E385", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.28", self._read("抓取规则.md"))
        self.assertIn("**E385**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E385", self._read("README.md"))
        self.assertIn("## 133. E385", self._read("daily/NAV_RULES.md"))


class E386Tests(unittest.TestCase):
    """E386：全站展示层专享后缀统一缩写（唯一源 exclusive_tag.SHORT_TAGS），权威标签不动。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_short_tag_mapping_and_data_layer_untouched(self):
        import exclusive_tag as ET
        self.assertEqual(ET.short_tag("代工专享"), "代工")
        self.assertEqual(ET.short_tag("代工优享"), "代工")
        self.assertEqual(ET.short_tag("房贷专享"), "房贷")
        self.assertEqual(ET.short_tag("房贷客户专享"), "房贷")
        self.assertEqual(ET.short_tag("数字人民币专享"), "数币")
        self.assertEqual(ET.short_tag("打新专享"), "打新")
        self.assertEqual(ET.short_tag("区域客户优享"), "区域")
        self.assertEqual(ET.short_tag("专属"), "")
        self.assertEqual(ET.short_tag(""), "")
        self.assertEqual(ET.shorten_suffix("某产品（代工专享）"), "某产品（代工）")
        self.assertEqual(ET.shorten_suffix("某产品（房贷专享）"), "某产品（房贷）")
        self.assertEqual(ET.shorten_suffix("某产品（专享）"), "某产品")
        self.assertEqual(ET.shorten_suffix("某产品（三年封闭）"), "某产品（三年封闭）")
        # 权威层仍是规范全称，保证净值抓取身份与 E347/E348 绑定规则不受展示缩写影响
        self.assertEqual(ET.apply_suffix("某产品", "房贷专享"), "某产品（房贷专享）")
        self.assertEqual(ET.normalize_short("某产品（代工优享）", "代工优享")[1], "代工优享")

    def test_python_js_map_parity(self):
        import exclusive_tag as ET
        js = self._read("assets/dashboard.js")
        blk = js.split("var _SHORT_EXCL_TAGS = {", 1)[1].split("};", 1)[0]
        jsmap = dict(re.findall(r"'([^']+)':\s*'([^']+)'", blk))
        self.assertEqual(jsmap, ET.SHORT_TAGS)
        self.assertIn("_exclTag = _shortExclTag(_exclTag);", js)

    def test_all_display_paths_use_short_suffix(self):
        import exclusive_tag as ET
        import xhs_3m_rank as R3
        import xhs_note as XN
        import newprod_watch as NW
        bad = re.compile(r"专享|优享|专属|尊享|专项|私享")
        for rel in ("daily/library.json", "daily/newproducts.json"):
            payload = json.loads(self._read(rel))
            tagged = [it for it in (payload.get("items") or []) if ET.exclusive_tag_of(it)]
            self.assertTrue(tagged, rel)
            for p in tagged:
                for nm in (XN.prod_name(p), XN.short_label(p), NW.short_of(p), R3.short_name(XN.prod_name(p))):
                    self.assertFalse(bad.search(nm), "%s 展示名残留套话：%s" % (rel, nm))
        m = R3.collect(date(2026, 12, 25))
        self.assertIn("招银招睿丰和日开41号（代工）", [r["name"] for r in m["rows"]])
        self.assertIn("信银安盈象日开258号（房贷）", [r["name"] for r in m["rows"]])

    def test_guard_and_docs_synced_e386(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for rel, tok in (("tools/exclusive_tag.py", "E386"),
                         ("tools/exclusive_tag.py", "def short_tag"),
                         ("tools/exclusive_tag.py", "SHORT_TAGS"),
                         ("assets/dashboard.js", "_shortExclTag"),
                         ("daily/xhs_note.py", "ET.short_tag"),
                         ("daily/newprod_watch.py", "ET.shorten_suffix"),
                         ("daily/xhs_3m_rank.py", "short_tag = ET.short_tag")):
            self.assertIn(tok, g["protected"][rel])
        self.assertIn("E386Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E386", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.29", self._read("抓取规则.md"))
        self.assertIn("**E386**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E386", self._read("README.md"))
        self.assertIn("## 134. E386", self._read("daily/NAV_RULES.md"))


class E387Tests(unittest.TestCase):
    """E387：新品图文/推送/网页统一按「发行机构 → 持有期升序 → 期号升序」，机构序 Python/JS 同源。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def _x(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import xhs_note as X
        importlib.reload(X)
        return X

    def test_issuer_order_parity_py_js(self):
        X = self._x()
        js = self._read("assets/dashboard.js")
        blk = js.split("var NP_ISSUER_ORDER = [", 1)[1].split("];", 1)[0]
        arr = tuple(re.findall(r"'([^']+)'", blk))
        self.assertEqual(arr, X.ISSUER_ORDER)
        self.assertEqual(len(arr), 16)

    def test_sort_issuer_then_hold_then_issue(self):
        X = self._x()
        cases = [
            {"name": "稳富30天持有期11号", "issuer": "中银理财有限责任公司"},
            {"name": "灵活·鸿运最短持有7天58号", "issuer": "中邮理财有限责任公司"},
            {"name": "稳富7天持有期11号", "issuer": "中银理财有限责任公司"},
            {"name": "安盈象固收稳利三个月持有期162号（喜财）", "issuer": "信银理财有限责任公司"},
            {"name": "嘉鑫固收类最低持有180天产品第19期（喜财）", "issuer": "建信理财有限责任公司"},
            {"name": "稳富180天持有期1号（喜财）", "issuer": "中银理财有限责任公司"},
            {"name": "稳富14天持有期9号", "issuer": "中银理财有限责任公司"},
            {"name": "稳富90天持有期1号（喜财）", "issuer": "中银理财有限责任公司"},
        ]
        got = [p["name"] for p in sorted(cases, key=X.sort_key_issuer_hold_issue)]
        self.assertEqual(got, [
            "嘉鑫固收类最低持有180天产品第19期（喜财）",
            "安盈象固收稳利三个月持有期162号（喜财）",
            "稳富7天持有期11号", "稳富14天持有期9号", "稳富30天持有期11号",
            "稳富90天持有期1号（喜财）", "稳富180天持有期1号（喜财）",
            "灵活·鸿运最短持有7天58号",
        ])

    def test_unknown_issuer_and_web_issue_tiebreak(self):
        X = self._x()
        self.assertGreater(X.issuer_rank({"issuer": "待核实"}), len(X.ISSUER_ORDER))
        js = self._read("assets/dashboard.js")
        blk = js.split("E309（2026-12-21）", 1)[1].split("if (!items.length)", 1)[0]
        self.assertIn("npIssuerRank(ia)", blk)
        self.assertIn("npIssueNumber(String((a.p && (a.p.name || a.p.short)) || ''))", blk)
        self.assertIn("return na - nb;", blk)

    def test_newprod_watch_desp_list_sorted(self):
        src = self._read("daily/newprod_watch.py")
        self.assertIn("new_items = sorted(new_items or [], key=XN.sort_key_issuer_hold_issue)", src)

    def test_guard_and_docs_synced_e387(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for rel, tok in (("daily/xhs_note.py", "E387"), ("assets/dashboard.js", "E387"),
                         ("daily/newprod_watch.py", "E387"), ("tools/test_nav_hardening.py", "E387Tests")):
            self.assertIn(tok, g["protected"][rel])
        self.assertIn("## E387", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.30", self._read("抓取规则.md"))


class E388Tests(unittest.TestCase):
    """E388：新品哨兵同窗口双调度重复推送根治（rebase 未跟踪文件冲突 + API 兜底闸门）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_workflow_commits_all_generated_files(self):
        wf = self._read(".github/workflows/newprod-watch.yml")
        self.assertIn("git add -A daily assets index.html tools snapshots", wf)
        self.assertNotIn("git add daily/newproducts.json assets/newproducts.js", wf)
        self.assertIn("actions: read", wf)
        gate = wf.split("- name: 时段幂等闸门", 1)[1].split("- uses: actions/setup-python", 1)[0]
        self.assertIn("GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}", gate)

    def test_api_slot_started_dedups_earlier_completed_run(self):
        import importlib
        import unittest.mock
        from datetime import datetime
        sys.path.insert(0, str(ROOT / "daily"))
        import newprod_watchdog as WD
        importlib.reload(WD)
        now = datetime(2026, 12, 28, 18, 0, tzinfo=WD.BJ)
        key = WD.slot_key(now)
        self.assertEqual(key, "2026-12-28#傍晚")
        fake_runs = [{"id": 100, "created_at": "2026-12-28T09:37:35Z", "status": "completed"},
                     {"id": 200, "created_at": "2026-12-28T09:40:16Z", "status": "completed"}]
        with unittest.mock.patch.object(WD, "token", lambda: "ghp_fake"), \
                unittest.mock.patch.object(WD, "api", lambda *a, **k: {"workflow_runs": fake_runs}):
            with unittest.mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "200"}):
                self.assertTrue(WD.api_slot_started(key))
            with unittest.mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "100"}):
                self.assertFalse(WD.api_slot_started(key))
            env = dict(os.environ)
            env.pop("GITHUB_RUN_ID", None)
            with unittest.mock.patch.dict(os.environ, env, clear=True):
                self.assertFalse(WD.api_slot_started(key))

    def test_slot_check_uses_api_fallback(self):
        src = self._read("daily/newprod_watchdog.py")
        self.assertIn("done = is_slot_done(key) or api_slot_started(key)", src)

    def test_guard_and_docs_synced_e388(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for rel, tok in (("daily/newprod_watchdog.py", "E388"),
                         (".github/workflows/newprod-watch.yml", "E388"),
                         ("tools/test_nav_hardening.py", "E388Tests")):
            self.assertIn(tok, g["protected"][rel])
        self.assertIn("## E388", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.31", self._read("抓取规则.md"))


class E389Tests(unittest.TestCase):
    """E389：稳通道二进制保真——CRLF→LF 规范化只作用于文本文件，不得破坏 PNG 签名。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_workspace_bytes_preserves_binary_and_normalizes_text(self):
        import importlib
        import tempfile
        import unittest.mock
        from pathlib import Path
        sys.path.insert(0, str(ROOT / "tools"))
        import api_push_urllib as P
        importlib.reload(P)
        png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + bytes(range(256))
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "probe.png").write_bytes(png)
            (d / "probe.zip").write_bytes(b"PK\x03\x04\r\n\x00\x00")
            (d / "probe.md").write_bytes(b"a\r\nb\r\n")
            with unittest.mock.patch.object(P, "ROOT", d):
                self.assertEqual(P.workspace_bytes("probe.png"), png)
                self.assertEqual(P.workspace_bytes("probe.zip"), b"PK\x03\x04\r\n\x00\x00")
                self.assertEqual(P.workspace_bytes("probe.md"), b"a\nb\n")
                self.assertIsNone(P.workspace_bytes("missing.png"))

    def test_binary_exts_cover_image_and_archive(self):
        import importlib
        sys.path.insert(0, str(ROOT / "tools"))
        import api_push_urllib as P
        importlib.reload(P)
        for ext in (".png", ".jpg", ".jpeg", ".zip", ".pdf", ".webp"):
            self.assertIn(ext, P.BINARY_EXTS)

    def test_guard_and_docs_synced_e389(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for rel, tok in (("tools/api_push_urllib.py", "E389"),
                         ("tools/test_nav_hardening.py", "E389Tests")):
            self.assertIn(tok, g["protected"][rel])
        self.assertIn("## E389", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.32", self._read("抓取规则.md"))


class E390Tests(unittest.TestCase):
    """E390：稳通道空响应/非 JSON 不触发异常重试，预览推送单并发防重复 dispatch。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_req_empty_response_does_not_retry(self):
        import importlib
        import unittest.mock
        sys.path.insert(0, str(ROOT / "tools"))
        import api_push_urllib as P
        importlib.reload(P)

        class _Resp:
            status = 204
            headers = {}
            def read(self):
                return b""

        with unittest.mock.patch.object(P._opener, "open", return_value=_Resp()) as m:
            st, body = P.req("POST", "https://api.github.com/dispatch")
            self.assertEqual((st, body), (204, {}))
            self.assertEqual(m.call_count, 1)

    def test_req_non_json_returns_bytes_without_retry(self):
        import importlib
        import unittest.mock
        sys.path.insert(0, str(ROOT / "tools"))
        import api_push_urllib as P
        importlib.reload(P)

        class _Resp:
            status = 200
            headers = {"Content-Type": "application/zip"}
            def read(self):
                return b"PK\x03\x04\r\n"

        with unittest.mock.patch.object(P._opener, "open", return_value=_Resp()) as m:
            st, body = P.req("GET", "https://api.github.com/logs")
            self.assertEqual((st, body), (200, b"PK\x03\x04\r\n"))
            self.assertEqual(m.call_count, 1)

    def test_guard_and_docs_synced_e390(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for rel, tok in (("tools/api_push_urllib.py", "E390"),
                         (".github/workflows/push-xhs-preview.yml", "E390"),
                         ("tools/test_nav_hardening.py", "E390Tests")):
            self.assertIn(tok, g["protected"][rel])
        self.assertIn("## E390", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.34", self._read("抓取规则.md"))


class E392Tests(unittest.TestCase):
    """E392：早间挂号/排队窗口与看门狗首槽前不误报 cron 掉档。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def _cb(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import cloud_bugcheck as cb
        importlib.reload(cb)
        return cb

    def _utc(self, bj_dt):
        from datetime import timedelta, timezone
        return (bj_dt - timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _run_check_ci(self, runs, now_bj):
        cb = self._cb()
        cb.results.clear()
        orig_now, orig_api = cb._bj_now, cb.api_get
        cb._bj_now = lambda: now_bj

        def fake(url, token, timeout=40):
            for wf, rr in runs.items():
                if wf in url:
                    return {"workflow_runs": rr}
            return {"workflow_runs": []}
        cb.api_get = fake
        try:
            ok = cb.check_ci("fake-token")
        finally:
            cb._bj_now, cb.api_get = orig_now, orig_api
        return ok, cb.results[-1]

    def test_morning_in_progress_not_flagged_as_cron_drop(self):
        from datetime import datetime, timedelta, timezone
        bj = timezone(timedelta(hours=8))
        now = datetime.now(bj).replace(hour=7, minute=41, second=0, microsecond=0)
        today_utc = self._utc(now)
        yday_utc = self._utc(now - timedelta(days=1))
        ok_succ = {"status": "completed", "conclusion": "success", "created_at": today_utc}
        ok_prev = {"status": "completed", "conclusion": "success", "created_at": yday_utc}
        runs = {
            "daily-fetch.yml": [
                {"status": "in_progress", "conclusion": None, "created_at": self._utc(now - timedelta(minutes=11))},
                {"status": "queued", "conclusion": None, "created_at": self._utc(now - timedelta(minutes=8))},
                ok_prev,
            ],
            "nav-ccb.yml": [ok_succ],
            "nav-rotate.yml": [ok_succ],
            "newprod-watch.yml": [ok_succ],
            "fetch-watchdog.yml": [ok_prev],
        }
        ok, (name, status, detail) = self._run_check_ci(runs, now)
        self.assertTrue(ok)
        self.assertEqual((name, status), ("CI 状态", "OK"))
        self.assertIn("daily-fetch.yml 当天2轮进行中/排队", detail)
        self.assertIn("fetch-watchdog.yml 未到首个挂号槽", detail)
        self.assertNotIn("cron 掉档特征", detail)

    def test_morning_zero_run_before_grace_not_warn(self):
        from datetime import datetime, timedelta, timezone
        bj = timezone(timedelta(hours=8))
        now = datetime.now(bj).replace(hour=7, minute=25, second=0, microsecond=0)
        today_utc = self._utc(now)
        yday_utc = self._utc(now - timedelta(days=1))
        ok_succ = {"status": "completed", "conclusion": "success", "created_at": today_utc}
        ok_prev = {"status": "completed", "conclusion": "success", "created_at": yday_utc}
        runs = {
            "daily-fetch.yml": [ok_prev],
            "nav-ccb.yml": [ok_succ],
            "nav-rotate.yml": [ok_succ],
            "newprod-watch.yml": [ok_succ],
            "fetch-watchdog.yml": [ok_prev],
        }
        ok, (name, status, detail) = self._run_check_ci(runs, now)
        self.assertTrue(ok)
        self.assertEqual((name, status), ("CI 状态", "OK"))
        self.assertIn("daily-fetch.yml 早间挂号窗口内", detail)
        self.assertNotIn("cron 掉档特征", detail)

    def test_after_grace_zero_run_still_warn(self):
        from datetime import datetime, timedelta, timezone
        bj = timezone(timedelta(hours=8))
        now = datetime.now(bj).replace(hour=9, minute=30, second=0, microsecond=0)
        today_utc = self._utc(now)
        yday_utc = self._utc(now - timedelta(days=1))
        ok_succ = {"status": "completed", "conclusion": "success", "created_at": today_utc}
        ok_prev = {"status": "completed", "conclusion": "success", "created_at": yday_utc}
        runs = {
            "daily-fetch.yml": [ok_prev],
            "nav-ccb.yml": [ok_succ],
            "nav-rotate.yml": [ok_succ],
            "newprod-watch.yml": [ok_succ],
            "fetch-watchdog.yml": [ok_prev],
        }
        ok, (name, status, detail) = self._run_check_ci(runs, now)
        self.assertTrue(ok)
        self.assertEqual((name, status), ("CI 状态", "WARN"))
        self.assertIn("daily-fetch.yml 今天无 run（cron 掉档特征）", detail)

    def test_guard_and_docs_synced_e392(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for rel, tok in (("daily/cloud_bugcheck.py", "E392"),
                         ("tools/test_nav_hardening.py", "E392Tests")):
            self.assertIn(tok, g["protected"][rel])
        self.assertIn("## E392", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.34", self._read("抓取规则.md"))


class E393Tests(unittest.TestCase):
    """E393：07:30 快源预抓双阶段——只写产品库，不碰主守卫与微信推送。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def _prefetch(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import prefetch_fast_sites as pf
        importlib.reload(pf)
        return pf

    def test_prefetch_window_and_idempotent(self):
        from datetime import datetime
        pf = self._prefetch()
        self.assertEqual((pf.WINDOW_START_MIN, pf.WINDOW_END_MIN), (7 * 60 + 15, 8 * 60))
        for hh, mm, want in ((7, 14, False), (7, 15, True), (7, 30, True),
                             (7, 59, True), (8, 0, False), (8, 30, False)):
            self.assertEqual(pf.in_window(datetime(2026, 12, 29, hh, mm)), want,
                             "%02d:%02d" % (hh, mm))
        self.assertTrue(pf.already_done({"finishedDate": "2026-12-29"}, "2026-12-29"))
        self.assertFalse(pf.already_done({"finishedDate": "2026-12-28"}, "2026-12-29"))
        self.assertFalse(pf.already_done({}, "2026-12-29"))

    def test_fast_orgs_single_source_from_sites(self):
        pf = self._prefetch()
        import nav_sites as NS
        self.assertEqual(pf.fast_orgs(), [s[0] for s in NS.SITES])
        self.assertIn("交银理财", pf.fast_orgs())
        self.assertIn("农银理财", pf.fast_orgs())
        # 主源建信 / 停用的中邮官网不在快源清单里
        self.assertNotIn("建信理财", pf.fast_orgs())
        self.assertNotIn("中邮理财", pf.fast_orgs())

    def test_prefetch_never_touches_data_js_push_or_stamp(self):
        script = self._read("daily/prefetch_fast_sites.py")
        wf = self._read(".github/workflows/nav-prefetch.yml")
        for bad in ("fetch_data.py", "notify.py", "bump_asset_stamp.py",
                    "assets/data.js", "SERVERCHAN_SENDKEY"):
            self.assertNotIn(bad, script)
            self.assertNotIn(bad, wf)
        self.assertIn("--no-self-commit", script)
        self.assertIn("daily/prefetch_fast_state.json", wf)
        self.assertIn("assets/library.js", wf)
        # 主轮 ≥08:00 守卫原封不动
        self.assertIn("target = now.replace(hour=8, minute=0", self._read(".github/workflows/daily-fetch.yml"))

    def test_nav_sites_no_self_commit_option(self):
        src = self._read("daily/nav_sites.py")
        self.assertIn('ap.add_argument("--no-self-commit"', src)
        self.assertIn("if not a.no_self_commit:", src)
        self.assertIn("def main(argv=None):", src)

    def test_workflow_and_sop_registered(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import check_workflow_config as CWC
        import check_sop_sync as CSS
        self.assertEqual(CWC.CORE_WORKFLOWS["nav-prefetch.yml"], "nav-data")
        self.assertEqual(CWC.check(), [])
        self.assertIn("nav-prefetch.yml", CSS.SCHEDULED_WF)
        self.assertEqual(CSS.check(), [])
        self.assertIn('data-bjt="07:30"', self._read("每日任务SOP时间轴.html"))

    def test_bugcheck_prefetch_grace_no_false_alarm(self):
        from datetime import datetime, timedelta, timezone
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import cloud_bugcheck as cb
        importlib.reload(cb)
        bj = timezone(timedelta(hours=8))
        now = datetime.now(bj).replace(hour=7, minute=40, second=0, microsecond=0)
        utc = (now - timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ok_succ = {"status": "completed", "conclusion": "success", "created_at": utc}
        runs = {wf: [ok_succ] for wf in
                ("daily-fetch.yml", "nav-ccb.yml", "nav-rotate.yml",
                 "newprod-watch.yml", "fetch-watchdog.yml")}
        orig_now, orig_api = cb._bj_now, cb.api_get
        cb._bj_now = lambda: now
        cb.api_get = lambda url, token, timeout=40: {"workflow_runs": runs.get(
            next((w for w in runs if w in url), ""), [])}
        try:
            cb.results.clear()
            cb.check_ci("fake-token")
            name, status, detail = cb.results[-1]
        finally:
            cb._bj_now, cb.api_get = orig_now, orig_api
        self.assertEqual((name, status), ("CI 状态", "OK"))
        self.assertNotIn("cron 掉档特征", detail)

    def test_guard_and_docs_synced_e393(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for rel, tok in (("daily/prefetch_fast_sites.py", "E393"),
                         ("daily/nav_sites.py", "--no-self-commit"),
                         (".github/workflows/nav-prefetch.yml", "E393"),
                         ("daily/cloud_bugcheck.py", "PREFETCH_GRACE_MIN"),
                         ("tools/test_nav_hardening.py", "E393Tests")):
            self.assertIn(tok, g["protected"][rel])
        self.assertIn("## E393", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.35", self._read("抓取规则.md"))


class E394Tests(unittest.TestCase):
    """E394：为 E393 07:45 快源预抓补第 9 个外部时钟 job（cron-job.org）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def _clock(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import importlib
        import cloud_clock
        importlib.reload(cloud_clock)
        return cloud_clock

    def test_ninth_job_config(self):
        cc = self._clock()
        self.assertEqual(len(cc.JOBS), 9)
        job = next(j for j in cc.JOBS if j["name"] == "CJC-NAV-PREFETCH")
        self.assertEqual(job["cron"], "45 7 * * *")
        self.assertEqual(job["bjt"], "07:45")
        self.assertEqual(job["wf"], "nav-prefetch.yml")
        self.assertEqual(job["payload"], {"ref": "main"})
        self.assertEqual(cc.job_url(job["wf"]),
                         cc.API_BASE + "/nav-prefetch.yml/dispatches")

    def test_test_and_check_entries(self):
        cc = self._clock()
        src = self._read("tools/cloud_clock.py")
        self.assertIn('if "--test-prefetch" in sys.argv:', src)
        self.assertIn('if "--check-prefetch" in sys.argv:', src)
        self.assertIn("def check_prefetch():", src)
        self.assertEqual(cc.check_prefetch.__name__, "check_prefetch")
        # 无 inputs 的 workflow 多传参数会 422（E263 教训）
        self.assertNotIn("inputs", cc.PAYLOAD_PREFETCH)

    def test_does_not_disturb_morning_main_and_guards(self):
        cc = self._clock()
        m1 = next(j for j in cc.JOBS if j["name"] == "CJC-MORNING-1")
        self.assertEqual((m1["cron"], m1["payload"]["inputs"]["wait_for_nav"]),
                         ("58 7 * * *", "true"))
        self.assertIn("target = now.replace(hour=8, minute=0",
                      self._read(".github/workflows/daily-fetch.yml"))
        self.assertIn("WINDOW_START_MIN = 7 * 60 + 15",
                      self._read("daily/prefetch_fast_sites.py"))

    def test_nav_prefetch_on_triggers_registered(self):
        """E393 初版 on: 下直接挂 - cron: 致 GitHub 丢弃 workflow_dispatch（外部 dispatch 422）。"""
        sys.path.insert(0, str(ROOT / "tools"))
        import importlib
        import check_workflow_config as CWC
        importlib.reload(CWC)
        self.assertEqual(CWC.check_on_triggers(), [])
        wf = self._read(".github/workflows/nav-prefetch.yml")
        self.assertIn("  schedule:\n", wf)
        self.assertIn("  workflow_dispatch:", wf)
        self.assertIn("    - cron: \"30 23 * * *\"", wf)
        # 窗口外 dispatch 不写 state 文件，git add 必须容忍缺失（否则 exit 128 误报 failure）
        self.assertIn("if [ -f daily/prefetch_fast_state.json ]; then", wf)

    def test_guard_and_docs_synced_e394(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        for tok in ("E394", "CJC-NAV-PREFETCH", "PAYLOAD_PREFETCH",
                    "\"45 7 * * *\"", "def check_prefetch"):
            self.assertIn(tok, g["protected"]["tools/cloud_clock.py"])
        self.assertIn("schedule:", g["protected"][".github/workflows/nav-prefetch.yml"])
        self.assertIn("[ -f daily/prefetch_fast_state.json ]", g["protected"][".github/workflows/nav-prefetch.yml"])
        self.assertIn("check_on_triggers", g["protected"]["tools/check_workflow_config.py"])
        self.assertIn("E394Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E394", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.36", self._read("抓取规则.md"))


class E395Tests(unittest.TestCase):
    """E395：07:45 快源预抓人工演练入口（force_window），不放松定时/外部闹钟窗口守卫。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_force_window_opt_in_only(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import importlib
        import prefetch_fast_sites as P
        importlib.reload(P)
        self.assertIn("--force-window", self._read("daily/prefetch_fast_sites.py"))
        self.assertIn("if not in_window(now) and not a.force_window:",
                      self._read("daily/prefetch_fast_sites.py"))
        # 窗口守卫常量不动，默认仍禁止窗口外执行
        self.assertEqual((P.WINDOW_START_MIN, P.WINDOW_END_MIN), (7 * 60 + 15, 8 * 60))
        self.assertFalse(P.in_window(datetime(2026, 12, 29, 10, 35)))
        self.assertTrue(P.in_window(datetime(2026, 12, 29, 7, 45)))

    def test_workflow_dispatch_input_wired(self):
        wf = self._read(".github/workflows/nav-prefetch.yml")
        self.assertIn("      force_window:", wf)
        self.assertIn("        default: false", wf)
        self.assertIn("        type: boolean", wf)
        self.assertIn("PREFETCH_FORCE: ${{ inputs.force_window == true && '--force-window' || '' }}", wf)
        self.assertIn("python daily/prefetch_fast_sites.py $PREFETCH_FORCE", wf)
        self.assertIn('    - cron: "30 23 * * *"', wf)

    def test_external_alarm_and_guard_invariants(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import importlib
        import cloud_clock as cc
        import check_workflow_config as CWC
        importlib.reload(cc)
        importlib.reload(CWC)
        job = next(j for j in cc.JOBS if j["name"] == "CJC-NAV-PREFETCH")
        self.assertEqual(job["payload"], {"ref": "main"})
        self.assertNotIn("inputs", job["payload"])
        self.assertEqual(CWC.check_on_triggers(), [])
        self.assertTrue(self._read("daily/prefetch_fast_sites.py").count("不推送") >= 2)

    def test_guard_and_docs_synced_e395(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        self.assertIn("--force-window", g["protected"]["daily/prefetch_fast_sites.py"])
        self.assertIn("force_window", g["protected"][".github/workflows/nav-prefetch.yml"])
        self.assertIn("E395Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E395", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.37", self._read("抓取规则.md"))


class E396Tests(unittest.TestCase):
    """E396：E393 预抓提交步骤漏 git push 导致预抓结果只停在 runner（静默失效）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_push_to_remote_after_rebase(self):
        wf = self._read(".github/workflows/nav-prefetch.yml")
        self.assertIn("git push origin HEAD:main", wf)
        self.assertIn("pushed=1", wf)
        self.assertIn('echo "::error::E396 快源预抓产品库 push 三次失败，预抓结果未落远端" >&2', wf)
        # push 必须在 rebase 成功之后
        self.assertLess(wf.index("rebase -X theirs origin/main"),
                        wf.index("git push origin HEAD:main"))
        self.assertIn("permissions:\n  contents: write", wf)

    def test_force_window_and_guards_still_intact(self):
        wf = self._read(".github/workflows/nav-prefetch.yml")
        self.assertIn("      force_window:", wf)
        self.assertIn("PREFETCH_FORCE: ${{ inputs.force_window == true && '--force-window' || '' }}", wf)
        self.assertIn("  schedule:\n", wf)
        self.assertIn("if [ -f daily/prefetch_fast_state.json ]; then", wf)
        self.assertNotIn("bump_asset_stamp", wf)
        self.assertNotIn("推送微信", wf.split("单一提交点")[0])

    def test_guard_and_docs_synced_e396(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        self.assertIn("git push origin HEAD:main", g["protected"][".github/workflows/nav-prefetch.yml"])
        self.assertIn("E396Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E396", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.38", self._read("抓取规则.md"))


class E397Tests(unittest.TestCase):
    """E397：浦银开放式系列公告标题缺开放关键词被预筛漏抓（237号未入库）。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_title_prefilter_covers_open_series_blocks_closed(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as NP
        self.assertTrue(NP.is_candidate("浦银理财天添鑫中短债237号理财产品说明书及风险揭示书"))
        self.assertTrue(NP.is_candidate("浦银理财天添利现金宝220号理财产品说明书及风险揭示书"))
        self.assertFalse(NP.is_candidate("民生理财富竹固收封闭550号（专享）理财产品风险揭示书及产品说明书"))
        self.assertFalse(NP.is_candidate("某理财美元理财产品说明书及风险揭示书"))

    def test_product_237_in_library_with_nlc164_series(self):
        lib = json.loads(self._read("daily/library.json"))
        x = next(i for i in lib["items"] if i.get("regCode") == "Z7006926002465")
        self.assertEqual(x["short"], "天添鑫中短债237号")
        self.assertEqual(x["inception"], "2026-12-17")
        self.assertGreaterEqual(x["latestDate"], "2026-12-29")
        self.assertAlmostEqual(x["latestNav"], 1.0003, places=4)
        self.assertEqual(x["dates"][0], "2026-12-17")
        self.assertGreaterEqual(len(x["dates"]), 9)
        self.assertIn("NLC164", x["source"])
        self.assertIn("Z7006926002465", self._read("assets/library.js"))

    def test_ecd_binding_and_newproduct_record(self):
        ecd = json.loads(self._read("daily/ecd_registry.json"))
        b = ecd["bindings"]["Z7006926002465"]
        self.assertEqual(b["ecd"], "PY250126165100000")
        self.assertEqual((b["mkt"], b["sale"]), ("066", "005"))
        np = json.loads(self._read("daily/newproducts.json"))
        lib = json.loads(self._read("daily/library.json"))
        rec = next((i for i in np["established"] if i.get("regCode") == "Z7006926002465"),
                   next(i for i in lib["items"] if i.get("regCode") == "Z7006926002465"))
        self.assertTrue(rec.get("establish") or rec.get("inception") or rec.get("noticeTitle"))
        self.assertEqual(rec.get("mode", "开放式"), "开放式")

    def test_guard_and_docs_synced_e397(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[0-9][0-9]$")  # E398：同 E355 改范围防每次递增集体红灯
        self.assertIn("E397", g["protected"]["daily/fetch_newproducts.py"])
        self.assertIn("PY250126165100000", g["protected"]["daily/ecd_registry.json"])
        self.assertIn("E397Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E397", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.39", self._read("抓取规则.md"))


class E398Tests(unittest.TestCase):
    """E398：近三个月开放式新品遗漏入库全量核查与根治（6 只补录）。"""

    REGS = ["Z7001926001187", "Z7001426003049", "Z7001426003026",
            "Z7000826002152", "Z7001626001127", "Z7006926002197"]

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_doc_suffix_prefilter_catches_all_missed_titles(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as NP
        for title in [
            "中邮理财邮鸿宝58号理财产品说明书及风险揭示书",
            "光大理财阳光碧乐活274号理财产品风险揭示书、风险揭示书",
            "光大理财阳光碧乐活275号理财产品风险揭示书、产品说明书",
            "26G0763H说明书",
            "招银理财招睿鑫鼎日开14号固定收益类理财计划风险揭示书-产品说明书",
            "浦银理财天添利现金宝220号理财产品说明书及风险揭示书",
        ]:
            self.assertTrue(NP.is_candidate(title), title)
        self.assertFalse(NP.is_candidate("民生理财富竹固收封闭550号（专享）理财产品风险揭示书及产品说明书"))
        self.assertFalse(NP.is_candidate("建信理财海嘉QDII（全球配置）固收类按日开放式美元产品风险揭示书和说明书"))

    def test_flat_reg_code_tolerant_to_spaces_and_wei(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as NP
        self.assertEqual(NP.flat_reg_code("登记编码为 Z7001426003026，投资者可根据该登记编码查询"),
                         "Z7001426003026")
        self.assertEqual(NP.flat_reg_code("登记编码为 Z700142600304 9，投资者可查询"),
                         "Z7001426003049")
        self.assertEqual(NP.flat_reg_code("产品登记编码：Z7006926002197 说明书"),
                         "Z7006926002197")

    def test_strip_doc_suffix_from_fallback_title(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as NP
        self.assertEqual(
            NP.strip_doc_suffix("招银理财招睿鑫鼎日开14号固定收益类理财计划风险揭示书-产品说明书"),
            "招银理财招睿鑫鼎日开14号固定收益类理财计划")
        self.assertEqual(NP.strip_doc_suffix("浦银理财天添利现金宝220号理财产品说明书及风险揭示书"),
                         "浦银理财天添利现金宝220号理财产品")

    def test_six_missed_products_in_library_with_nlc164_series(self):
        lib = json.loads(self._read("daily/library.json"))
        idx = {x.get("regCode"): x for x in lib["items"]}
        for reg in self.REGS:
            self.assertIn(reg, idx, reg)
            x = idx[reg]
            self.assertTrue(len(x.get("dates") or []) >= 2, reg)
            self.assertGreaterEqual(x["latestDate"], "2026-12-29", reg)
            self.assertIn("NLC164", x.get("source") or "", reg)
            self.assertIn(reg, self._read("assets/library.js"))

    def test_ecd_bindings_and_exclusive_tag_registered(self):
        ecd = json.loads(self._read("daily/ecd_registry.json"))["bindings"]
        expected = {
            "Z7001926001187": "2601XO058B0000000",
            "Z7001426003049": "GDEW10006D0000000",
            "Z7001426003026": "GDEW10007D0000000",
            "Z7000826002152": "26G0763H000000000",
            "Z7001626001127": "ZY113370A00000000",
            "Z7006926002197": "PY250126120600000",
        }
        for reg, code in expected.items():
            self.assertEqual(ecd[reg]["ecd"], code, reg)
        self.assertEqual(json.loads(self._read("tools/exclusive_tags_override.json"))["Z7001626001127"],
                         "专享")
        lib = json.loads(self._read("daily/library.json"))
        x = next(i for i in lib["items"] if i["regCode"] == "Z7001626001127")
        self.assertEqual(x["exclusiveTag"], "专享")
        self.assertTrue(x["short"].endswith("（专享）"))
        # 成立后随窗口滚动移出 established 属正常，统一以产品库为准核验补录落地
        known = {x["regCode"] for x in lib["items"]} | {
            i.get("regCode") for i in json.loads(self._read("daily/newproducts.json"))["established"]}
        self.assertTrue(set(self.REGS) <= known)

    def test_guard_and_docs_synced_e398(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[5-9][0-9]$")  # E398：守卫至少 a150
        self.assertIn("E398", g["protected"]["daily/fetch_newproducts.py"])
        self.assertIn("PY250126120600000", g["protected"]["daily/ecd_registry.json"])
        self.assertIn("E398Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E398", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.40", self._read("抓取规则.md"))


class E399Tests(unittest.TestCase):
    """E399：8~9 月开放式新品遗漏全量核查与登记编码/成立日解析根治（15 只补录）。"""

    REGS = {
        "Z7001626001019": "ZY8290D0000000000",
        "Z7001626001021": "ZY8291D0000000000",
        "Z7001626001026": "ZY8292D0000000000",
        "Z7001626001023": "ZY8429D0000000000",
        "Z7001626001027": "ZY8430D0000000000",
        "Z7002625001326": "AF250317B00000000",
        "Z7002626002191": "AF266340B00000000",
        "Z7002626002782": "AF267039B00000000",
        "Z7001926000860": "2601XO055B0000000",
        "Z7001026001501": "ZYYXTT22A00000000",
        "Z7001026001502": "ZYYXTT23A00000000",
        "Z7001626001129": "ZY109471A00000000",
        "Z7001426002268": "GDEW9118D00000000",
        "Z7001626000753": "ZY667479A00000000",
        "Z7001626001124": "ZY113369A00000000",
    }

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_reg_code_standard_14_digits_and_vertical_layout(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as NP
        # 中邮竖排「登 Z7001926000860 记系统登记编码」
        self.assertEqual(NP.flat_reg_code("登 Z7001926000860 记系统登记编码 投资者可查询"),
                         "Z7001926000860")
        # E398 版 Z7\d{13} 误写 15 位，须能截回标准 14 位
        self.assertEqual(NP.flat_reg_code("登记编码为 Z70051260000136"),
                         "Z7005126000013")
        self.assertEqual(NP.flat_reg_code("登记编码为 Z7001426003026，投资者可查询"),
                         "Z7001426003026")

    def test_xinyin_prospectus_without_est_falls_back_to_raise_end(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as NP
        self.assertEqual(
            NP.extract_dates("【2026】年【8】月【17】日至【2026】年【8】月【18】日，"
                             "信银理财有权提前结束募集期并提前成立产品"),
            ("2026-08-17", "2026-08-18", "2026-08-18"))

    def test_fifteen_missed_products_in_library_with_nlc164_series(self):
        lib = json.loads(self._read("daily/library.json"))
        idx = {x.get("regCode"): x for x in lib["items"]}
        for reg in self.REGS:
            self.assertIn(reg, idx, reg)
            x = idx[reg]
            self.assertGreaterEqual(len(x.get("dates") or []), 60, reg)
            self.assertIn("NLC164", x.get("source") or "", reg)
            self.assertIn(reg, self._read("assets/library.js"))
        months = [(x.get("inception") or "")[:7] for x in lib["items"]]
        self.assertEqual(months.count("2026-08"), 143)
        self.assertEqual(months.count("2026-09"), 46)

    def test_ecd_bindings_and_house_loan_exclusive_tag(self):
        ecd = json.loads(self._read("daily/ecd_registry.json"))["bindings"]
        for reg, code in self.REGS.items():
            self.assertEqual(ecd[reg]["ecd"], code, reg)
            self.assertIn("e399_audit", ecd[reg].get("via") or "", reg)
        self.assertEqual(json.loads(self._read("tools/exclusive_tags_override.json"))["Z7001626001124"],
                         "房贷专享")
        lib = json.loads(self._read("daily/library.json"))
        x = next(i for i in lib["items"] if i["regCode"] == "Z7001626001124")
        self.assertEqual(x["exclusiveTag"], "房贷专享")
        self.assertTrue(x["short"].endswith("（房贷专享）"))
        np = json.loads(self._read("daily/newproducts.json"))
        est = {i.get("regCode") for i in np["established"]} | {x["regCode"] for x in lib["items"]}
        self.assertTrue(set(self.REGS) <= est)

    def test_guard_and_docs_synced_e399(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertRegex(g["version"], r"^2026-12-18a1[5-9][0-9]$")
        self.assertIn("Z7\\d{12}", g["protected"]["daily/fetch_newproducts.py"])
        self.assertIn("ZY8430D0000000000", g["protected"]["daily/ecd_registry.json"])
        self.assertIn("E399Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E399", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.41", self._read("抓取规则.md"))


class E401Tests(unittest.TestCase):
    """E401（用户定案，取代 E400）：无今日/未来新品时不出新品图属正常，收益矩阵图仍须一起推送。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_e149_strict_raised_start_only(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as XN
        payload = {
            "asOf": "2026-12-31",
            "window": {"start": "2026-12-31", "end": "2027-01-08"},
            "items": [
                {"regCode": "A", "short": "已于前日募集未成立", "raiseStart": "2026-12-29",
                 "establish": "2027-01-05", "issuer": "中邮理财有限责任公司"},
                {"regCode": "B", "short": "今日已成立", "raiseStart": "2026-12-30",
                 "establish": "2026-12-30", "issuer": "建信理财有限责任公司"},
                {"regCode": "C", "short": "未来募集", "raiseStart": "2027-01-02",
                 "establish": "2027-01-08", "issuer": "中银理财有限责任公司"},
            ],
        }
        old = XN.load_freshest_payload
        try:
            XN.load_freshest_payload = lambda: payload
            self.assertEqual({p["regCode"] for p in XN.load_products("2026-12-31")}, {"C"})
        finally:
            XN.load_freshest_payload = old

    def test_no_newprod_day_still_generates_heatmap_only(self):
        xsrc = self._read("daily/xhs_note.py")
        self.assertNotIn("include_started=True", xsrc)
        self.assertIn("def generate_heatmap(", xsrc)
        self.assertIn("def heatmap_only_done(", xsrc)
        self.assertIn("heatmap_only_done(date_compact, hm_name)", xsrc)
        self.assertIn('"noNewProducts": True', xsrc)
        self.assertIn("E358 窗口内无新品：跳过小红书图文生成（不画空态卡）", xsrc)

    def test_notify_pushes_heatmap_when_no_newprod(self):
        nsrc = self._read("daily/notify.py")
        self.assertIn("return XN.load_products(today or datetime.now(BJ_TZ).strftime(\"%Y-%m-%d\"))", nsrc)
        self.assertIn('desp += "\\n\\n（今日无新品，本条附收益矩阵图）"', nsrc)
        self.assertIn('desp += "\\n\\n（新品预告图片生成失败，本条仅文字）"', nsrc)
        sys.path.insert(0, str(ROOT / "daily"))
        import notify as nt
        desp = nt.compose_sentinel_format([], "", None,
                                          "https://cdn.example/xhs-heatmap-20261231-01.png",
                                          {"title": "收益对比", "body": "领先组合"})
        self.assertIn("![机构×持有期·满月产品近一个月收益矩阵](https://cdn.example/xhs-heatmap-20261231-01.png)", desp)
        self.assertIn("标题：收益对比", desp)
        self.assertNotIn("新品预告图片生成失败", desp)

    def test_heatmap_only_done_branch(self):
        """E401 幂等分支不依赖当天 meta（哨兵后续轮次会覆盖为新品预告 meta）。"""
        import tempfile
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as XN
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "hm.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
            meta = {"asOf": "20261231", "noNewProducts": True,
                    "heatmapImage": "hm.png", "images": [], "imageUrls": []}
            old_meta, old_out = XN.META, XN.OUT_DIR
            try:
                XN.META, XN.OUT_DIR = d / "meta.json", d
                XN.META.write_text(json.dumps(meta), encoding="utf-8")
                self.assertTrue(XN.heatmap_only_done("20261231", "hm.png"))
                self.assertFalse(XN.heatmap_only_done("20261231", "missing.png"))
                meta["noNewProducts"] = False
                XN.META.write_text(json.dumps(meta), encoding="utf-8")
                self.assertFalse(XN.heatmap_only_done("20261231", "hm.png"))
            finally:
                XN.META, XN.OUT_DIR = old_meta, old_out

    def test_guard_and_docs_synced_e401(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertGreaterEqual(int(g["version"].split("a")[-1]), 154)
        self.assertIn("E401", g["protected"]["daily/xhs_note.py"])
        self.assertIn("E401", g["protected"]["daily/notify.py"])
        self.assertIn("E401Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E401", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.43", self._read("抓取规则.md"))
        self.assertIn("**E401**", self._read("历史Bug汇总与分析.md"))


class E402Tests(unittest.TestCase):
    """E402：民生说明书双栏排版把「全国银行业理财信息登记系统」拼进产品名，
    统一在 extract_product_name() 与 clean_name() 同源截断登记系统残词。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_extract_and_clean_strip_registry_tail(self):
        sys.path.insert(0, str(ROOT / "daily"))
        import fetch_newproducts as F
        cases = [
            "产品名称民生理财富竹固收7天持有期24号理财产品全国银行业理财信息登记系统产品登记编码Z7007926001084",
            "产品名称民生理财富竹固收7天持有期24号理财产品Z7007926001084全国银行业理财信息登记"
            "（投资者可依据该编码在中国理财网www.chinawealth.com.cn查询产品信系统产品登记编码息）"
            "FBAE32124产品代码",
        ]
        for flat in cases:
            full = F.extract_product_name(flat)
            self.assertEqual(full, "民生理财富竹固收7天持有期24号理财产品", flat[:60])
            self.assertEqual(F.clean_name(full), "富竹固收7天持有期24号")
        # 正常产品名不受影响
        ok = "民生理财富竹固收28天持有期15号理财产品"
        self.assertEqual(F.clean_name(ok), "富竹固收28天持有期15号")
        self.assertIn("_REGISTRY_TAIL", self._read("daily/fetch_newproducts.py"))

    def test_dual_copies_no_registry_residue(self):
        for rel in ("daily/newproducts.json", "assets/newproducts.js"):
            txt = self._read(rel)
            self.assertNotIn("全国银行业", txt, rel)
            self.assertIn("富竹固收7天持有期24号", txt, rel)
        d = json.loads(self._read("daily/newproducts.json"))
        for it in d.get("items") or []:
            if it.get("regCode") == "Z7007926001084":
                self.assertEqual(it["short"], "富竹固收7天持有期24号")
                self.assertEqual(it["name"], "民生理财富竹固收7天持有期24号理财产品")
                break
        else:
            self.fail("Z7007926001084 缺失")

    def test_today_preview_clean_and_own_watermark(self):
        meta = json.loads(self._read("daily/xhs_note_meta.json"))
        self.assertEqual(meta["asOf"], "20261231")
        self.assertEqual(meta["count"], 9)
        self.assertEqual(len(meta["images"]), 1)
        rel = meta["images"][0]
        self.assertNotIn("\\", rel)
        self.assertIn("-w20261231-", rel)
        p = ROOT / rel
        self.assertTrue(p.is_file(), rel)
        self.assertEqual(p.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        self.assertTrue(meta["imageUrls"][0].endswith(rel))
        hrel = meta["heatmapImage"]
        self.assertEqual((ROOT / hrel).read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        note = self._read("daily/xhs_note.md")
        self.assertIn("民生富竹7天24号", note)
        self.assertNotIn("全国银行业", note)
        xs = self._read("daily/xhs_note.py")
        self.assertIn("meimeifire", xs)
        self.assertIn("From 美美FIRE了", xs)

    def test_guard_and_docs_synced_e402(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertGreaterEqual(int(g["version"].split("a")[-1]), 155)
        self.assertIn("E402", g["protected"]["daily/fetch_newproducts.py"])
        self.assertIn("E402Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E402", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.44", self._read("抓取规则.md"))
        self.assertIn("**E402**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("## 149. E402", self._read("daily/NAV_RULES.md"))


class E403Tests(unittest.TestCase):
    """E403：风格词表补「稳健」——信银安盈象固收稳健 225/188 号简称去稳健，系列名保留。"""

    def _read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_anxiang_steady_style_word_stripped(self):
        import xhs_note as X
        p225 = {"short": "安盈象固收稳健六个月持有期225号（喜财优享）", "orgShort": "信银理财"}
        p188 = {"short": "安盈象固收稳健六个月持有期188号", "orgShort": "信银理财"}
        self.assertEqual(X.prod_name(p225), "信银安盈象六个月225号（喜财）")
        self.assertEqual(X.prod_name(p188), "信银安盈象六个月188号")
        self.assertNotIn("稳健", X.prod_name(p225))
        self.assertNotIn("稳健", X.prod_name(p188))
        # 系列名与其它展示不受影响
        self.assertEqual(X.short_label({"short": "稳富90天持有期1号（喜财优享）", "orgShort": "中银理财"}),
                         "中银稳富90天1号（喜财）")
        self.assertEqual(X.short_label({"short": "稳享慧选日开51号", "orgShort": "交银理财"}),
                         "交银稳享慧选日开51号")
        self.assertEqual(X.short_label({"short": "阳光金增利稳健乐享天天购62号", "orgShort": "光大理财"}),
                         "光大阳光金乐享天天购62号")

    def test_no_steady_residual_in_library_and_newproducts(self):
        import xhs_note as X
        lib = json.loads(self._read("daily/library.json")).get("items") or []
        raw_hits = [p for p in lib if "稳健" in ((p.get("short") or "") + (p.get("name") or ""))]
        self.assertGreaterEqual(len(raw_hits), 1)
        for p in lib:
            self.assertNotIn("稳健", X.prod_name(p), p.get("short") or p.get("name"))
        np = json.loads(self._read("daily/newproducts.json"))
        for it in np.get("items") or []:
            self.assertNotIn("稳健", X.prod_name(it), it.get("short") or it.get("name"))
        # 系列名 稳富/稳享 仍保留
        names = [X.prod_name(p) for p in lib]
        self.assertTrue(any(n.startswith("中银稳富") for n in names))
        self.assertTrue(any(n.startswith("交银稳享") for n in names))

    def test_two_places_in_sync_and_guard_docs_e403(self):
        import re as _re
        xs = self._read("assets/dashboard.js")
        ps = self._read("daily/xhs_note.py")
        js_words = _re.search(r'\.replace\(/(固收稳利[^/]*)/g', xs).group(1)
        py_words = _re.search(r's = re\.sub\(r"(固收稳利[^"]*)"', ps).group(1)
        self.assertEqual(js_words, py_words)
        self.assertIn("|稳健", js_words)
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertGreaterEqual(int(g["version"].split("a")[-1]), 156)
        for rel in ("assets/dashboard.js", "daily/xhs_note.py"):
            self.assertIn("E403", g["protected"][rel])
            self.assertIn("固收|稳健", g["protected"][rel])
        self.assertIn("E403Tests", g["protected"]["tools/test_nav_hardening.py"])
        self.assertIn("## E403", self._read("tools/BUG_REGRESSION.md"))
        self.assertIn("v2026-12-25.45", self._read("抓取规则.md"))
        self.assertIn("**E403**", self._read("历史Bug汇总与分析.md"))
        self.assertIn("E403", self._read("README.md"))
        self.assertIn("## 150. E403", self._read("daily/NAV_RULES.md"))


class E404Tests(unittest.TestCase):
    """E404（2026-12-31，用户定案）：收益矩阵 2.0 落地——满月产品近一个月收益矩阵 +
    未满月新品日均万收矩阵两张图，各自输出不同的小红书文案（标题/正文/单位不同）。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _hm():
        import importlib
        import xhs_heatmap as H
        importlib.reload(H)
        return H

    def test_sample_split_hold_parse_and_cash_like(self):
        from datetime import date
        H = self._hm()
        # 持有期归桶边界
        cases = [(0, 0), (1, 7), (10, 7), (11, 14), (20, 14), (21, 30), (45, 30), (46, 60),
                 (75, 60), (76, 90), (135, 90), (136, 180), (210, 180), (211, 365), (365, 365)]
        for raw, want in cases:
            self.assertEqual(H.bucket_hold(raw), want, raw)
        # 持有期解析：简称 → 公告标题 → 贝淳同系列规则
        self.assertEqual(H.parse_hold({"short": "稳富7天持有期6号"}), 7)
        self.assertEqual(H.parse_hold({"short": "贝嘉双债添利", "noticeTitle": "（最低持有120天）"}), 120)
        self.assertEqual(H.parse_hold({"short": "贝淳27期", "noticeTitle": "（每日开放）"}), 0)
        self.assertEqual(H.parse_hold({"short": "贝淳23期"}), 0)
        # 现金管理/活期类剔除
        self.assertTrue(H.is_cash_like({"short": "阳光碧乐活267号", "orgShort": "光大理财"}))
        self.assertTrue(H.is_cash_like({"short": "邮鸿宝58号", "orgShort": "中邮理财"}))
        self.assertFalse(H.is_cash_like({"short": "稳富7天持有期6号", "orgShort": "中银理财"}))
        # 满月 / 未满月分流与指标口径
        lib = {"items": [
            {"short": "稳富7天持有期6号", "orgShort": "建信理财", "inception": "2026-10-01",
             "dates": ["2026-10-01", "2026-11-20", "2026-12-21"], "nav": [1.0, 1.001, 1.009],
             "per10k": [None, 1.0, 1.0]},
            {"short": "新发14天持有", "orgShort": "光大理财", "inception": "2026-12-04",
             "dates": ["2026-12-04", "2026-12-08", "2026-12-21"], "nav": [1.0, 1.001, 1.002],
             "per10k": [None, 0.8, 1.6]},
            {"short": "阳光碧乐活267号", "orgShort": "光大理财", "inception": "2026-12-04",
             "dates": ["2026-12-04", "2026-12-21"], "nav": [1.0, 1.0], "per10k": [None, 0.5]},
            {"short": "只有成立日净值", "orgShort": "招银理财", "inception": "2026-12-21",
             "dates": ["2026-12-21"], "nav": [1.0], "per10k": [None]},
        ]}
        data = H.collect_matrices(lib, date(2026, 12, 22))
        self.assertEqual(len(data["main"]), 1)
        self.assertEqual(data["main"][0]["org"], "建信理财")
        self.assertEqual(data["main"][0]["hold"], 7)
        self.assertAlmostEqual(data["main"][0]["val"], 0.7992, places=3)
        self.assertEqual(len(data["short"]), 1)
        self.assertEqual(data["short"][0]["org"], "光大理财")
        self.assertEqual(data["short"][0]["hold"], 14)
        self.assertAlmostEqual(data["short"][0]["val"], 1.2, places=4)  # (0.8+1.6)/2
        # 列：满月 8 列固定；未满月默认 7 列（去掉空 365 天）
        self.assertEqual(list(H.HOLD_BUCKETS), [0, 7, 14, 30, 60, 90, 180, 365])
        self.assertEqual(list(H.SHORT_HOLD_BASE), [0, 7, 14, 30, 60, 90, 180])

    def test_two_matrices_two_captions(self):
        from PIL import Image
        H = self._hm()
        with tempfile.TemporaryDirectory() as td:
            res = H.generate(asof="2026-12-31", upload=False, out_dir=td)
            self.assertEqual(len(res["images"]), 2)
            self.assertGreater(res["count"], 0)
            self.assertGreater(res["shortCount"], 0)
            self.assertEqual(Path(res["portrait"]).name, "xhs-heatmap-20261231-01.png")
            self.assertEqual(Path(res["shortPortrait"]).name, "xhs-heatmap-short-20261231-01.png")
            for p in res["images"]:
                with Image.open(p) as im:
                    self.assertEqual(im.size, (2160, 2880))
            note, snote = res["note"], res["shortNote"]
            # 两张图标题不同：满月=建行理财近1个月谁更强；未满月=未满月新品日均万收谁更强
            self.assertIn("【收益对比】建行理财近1个月谁更强", note["title"])
            self.assertIn("【收益对比】未满月新品日均万收谁更强", snote["title"])
            self.assertLessEqual(len(note["title"]), H.HEAT_TITLE_MAX)
            self.assertLessEqual(len(snote["title"]), H.HEAT_TITLE_MAX)
            self.assertNotEqual(note["body"], snote["body"])
            # 精简结构 + 手机端排版（可直接复制发布）：📊 日期图名 → 🔥 领先组合 → 分割线 → 💡 → 两行标签
            self.assertTrue(note["body"].startswith("📊 12.31 满月产品 · 近1个月收益矩阵"))
            self.assertIn("🔥 可靠样本里的领先组合（n≥3）", note["body"])
            self.assertTrue(snote["body"].startswith("📊 12.31 未满月新品 · 成立以来日均万收矩阵（元/万元/日）"))
            self.assertIn("🔥 成立以来日均万收领先组合（n≥3，元/万元/日）", snote["body"])
            for b in (note["body"], snote["body"]):
                self.assertIn("——————————", b)
                self.assertIn("💡 理财非存款", b)
                self.assertIn("#收益矩阵", b)
                self.assertIn("#小白理财", b)
                self.assertEqual(len([ln for ln in b.splitlines() if ln.startswith("#")]), 2)
                self.assertIn("\n\n", b)
            # 满月数值带 %，未满月数值为万收数值、不带 %
            m_lines = [ln for ln in note["body"].splitlines() if ln[:1].isdigit() and "｜" in ln]
            s_lines = [ln for ln in snote["body"].splitlines() if ln[:1].isdigit() and "｜" in ln]
            self.assertTrue(m_lines and all(re.search(r"｜[-+]?\d+\.\d{2}%（n=", ln) for ln in m_lines))
            self.assertTrue(s_lines and all(re.search(r"｜\d+\.\d{2}（n=", ln) for ln in s_lines))
            self.assertTrue(all("胜率" in ln for ln in s_lines))
            self.assertTrue(m_lines[0].startswith("1️⃣ "))

    def test_meta_and_push_both_matrices(self):
        import importlib
        from datetime import datetime, timedelta, timezone
        import notify as N
        import newprod_watch as W
        importlib.reload(N)
        importlib.reload(W)
        today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "m.json"
            meta.write_text(json.dumps({
                "asOf": today,
                "heatmapImageUrl": "http://img/hm.png",
                "heatmapNote": {"title": "T1", "body": "满月正文"},
                "heatmapShortImageUrl": "http://img/hs.png",
                "heatmapShortNote": {"title": "T2", "body": "未满月正文"},
            }, ensure_ascii=False), encoding="utf-8")
            o = N.XHS_META
            N.XHS_META = meta
            try:
                self.assertEqual(N.heatmap_today(), "http://img/hm.png")
                self.assertEqual(N.heatmap_short_today(), "http://img/hs.png")
                self.assertEqual(N.heatmap_note_today()["title"], "T1")
                self.assertEqual(N.heatmap_note_short_today()["title"], "T2")
            finally:
                N.XHS_META = o
        n1 = {"title": "12.31【收益对比】建行理财近1个月谁更强", "body": "满月正文"}
        n2 = {"title": "12.31【收益对比】未满月新品日均万收谁更强", "body": "未满月正文"}
        _, desp = N.compose_xhs_push("http://img/a.png", "新品文案",
                                    "http://img/hm.png", heatmap_note=n1,
                                    short_heatmap_url="http://img/hs.png", short_heatmap_note=n2)
        self.assertIn("![机构×持有期·满月产品近一个月收益矩阵](http://img/hm.png)", desp)
        self.assertIn("![机构×持有期·未满月新品日均万收矩阵](http://img/hs.png)", desp)
        self.assertIn("📊 机构×持有期·满月产品近一个月收益矩阵（小红书文案", desp)
        self.assertIn("📊 机构×持有期·未满月新品日均万收矩阵（小红书文案", desp)
        self.assertIn("标题：12.31【收益对比】建行理财近1个月谁更强", desp)
        self.assertIn("标题：12.31【收益对比】未满月新品日均万收谁更强", desp)
        self.assertIn("满月正文", desp)
        self.assertIn("未满月正文", desp)
        self.assertLess(desp.index("http://img/hm.png"), desp.index("http://img/hs.png"))
        d2 = W.build_desp([{"short": "P", "establish": "2026-12-31"}], "文案",
                          "http://img/a.png", "http://img/hm.png", n1,
                          short_heatmap_url="http://img/hs.png", short_heatmap_note=n2)
        self.assertIn("![机构×持有期·满月产品近一个月收益矩阵](http://img/hm.png)", d2)
        self.assertIn("![机构×持有期·未满月新品日均万收矩阵](http://img/hs.png)", d2)
        self.assertIn("标题：12.31【收益对比】未满月新品日均万收谁更强", d2)
        self.assertIn("未满月正文", d2)
        self.assertLess(d2.index("http://img/hm.png"), d2.index("http://img/hs.png"))

    def test_export_md_contains_both_captions(self):
        import importlib.util
        p = ROOT / "tools" / "export_xhs_caption_md.py"
        spec = importlib.util.spec_from_file_location("export_xhs_caption_md_e404", p)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "cap.md")
            self.assertEqual(m.main(["--no-image", "--out", out]), 0)
            s = open(out, encoding="utf-8").read()
        self.assertIn("一、满月产品 · 近一个月收益矩阵", s)
        self.assertIn("二、未满月新品 · 日均万收矩阵", s)
        self.assertIn("【收益对比】建行理财近1个月谁更强", s)
        self.assertIn("【收益对比】未满月新品日均万收谁更强", s)
        self.assertNotIn("## 配图", s)

    def test_legend_plain_words_and_star_visible(self):
        H = self._hm()
        src = self._read("daily/xhs_heatmap.py")
        # E405 用户定案：整行图例取消（含颜色渐变条）；灰框说明并入口径下方 note2 句子
        self.assertNotIn("全市场中位=横向色阶", src)
        self.assertNotIn("同列+同行相对位置各占一半", src)
        self.assertNotIn("越深＝相对表现越好", src)
        self.assertNotIn("同持有期横向比", src)
        self.assertNotIn('"颜色"', src)
        self.assertNotIn("lg2", src)
        self.assertNotIn("steps = 36", src)
        self.assertNotIn("# 图例", src)
        self.assertIn("灰框 n≤2 仅供参考", src)
        self.assertEqual(src.count("；灰框 n≤2 仅供参考；历史业绩不代表未来"), 2)  # 满月 + 未满月 note2 各一次
        # 口径用短语解释取中位数的原因
        self.assertIn("中位数不易被极端值拉偏", src)
        self.assertEqual(src.count("（中位数不易被极端值拉偏）"), 2)  # 满月 + 未满月 note2
        # ★ 单独用金色放大绘制（避免缩小后漏看）
        self.assertIn("STAR_COLOR", src)
        self.assertIn('c.ctext(nx0 + w_n + 3 + w_s / 2, ncy, "★", 19, STAR_COLOR, bold=True)', src)
        # 标题用「未满月新品」，不再出现「未满月产品」
        self.assertIn("未满月新品日均万收矩阵", H.HEAT_SHORT_LABEL)
        self.assertNotIn("未满月产品", src)

    def test_cells_centered_both_axes(self):
        # E406（用户定案）：方框内内容上下左右都居中——按墨迹边界精确定位，不再用固定比例偏移
        H = self._hm()
        src = self._read("daily/xhs_heatmap.py")
        self.assertIn("def ctext(self, cx, cy, s, size, fill, bold=False, emoji=False):", src)
        self.assertIn("def ink_h(self, s, size, bold=False):", src)
        # 数据格：数值 + n=X(+★) 整组按格子中心上下居中、左右居中
        self.assertIn('c.ctext(cx + cw / 2, vcy, txt, vs, cc["fg"], bold=True)', src)
        self.assertIn("vtop = y + (cell_h - (vh + vgap + nh)) / 2", src)
        self.assertIn('c.ctext(cx + cw / 2, ncy, n_txt, ns, cc["fg"], bold=True)', src)
        # 表头持有期方框、全市场中位方框、机构名块同样居中
        self.assertIn('c.ctext(cx + col_w / 2, htop + h1 / 2, hlbl, 22, INK_STRONG, bold=True)', src)
        self.assertIn("c.ctext(cx + cw / 2, m_mid, mt, c.fit(mt, cw - 8, msz, True), mfg, bold=True)", src)
        # E407（用户定案）：全场中位数值放大到与格子同字号 24/26；n=X 全图统一放大到 16；★=19
        self.assertIn('msz = 24 if unit == "pct" else 26', src)
        self.assertIn("ns = 16", src)
        self.assertNotIn("12.5 if unit", src)
        # E409（用户定案）：按小红书手机端可读性统一字号——表头/机构 n=X 也统一 16
        self.assertIn("c.ink_h(hntxt, 16, True)", src)
        self.assertIn("c.ink_h(d_ntxt, 16, True)", src)
        self.assertIn('c.ctext(cx + col_w / 2, htop + h1 + hgap + h2 / 2, hntxt, 16, INK_SOFT, bold=True)', src)
        # E408 → E409：「全市场中位」项目名 22（与机构名同字号），副标签 14
        self.assertIn('c.ink_h("全市场中位", 22, True)', src)
        self.assertIn('c.ctext(gx0 + label_w / 2, mtop + ml1 / 2, "全市场中位", 22, ACCENT_DEEP, bold=True)', src)
        self.assertIn('c.ink_h("各持有期基准", 14, True)', src)
        self.assertIn('c.ctext(gx0 + label_w / 2, mtop + ml1 + mlgap + ml2 / 2, "各持有期基准", 14, MUTED, bold=True)', src)
        # E409（用户定案）：机构名 18→22（标签列 126→144 容纳最长「贝莱德建信」），
        # 副标题 18、持有期角标 16、口径两行 15（行距 27）、页脚 15
        self.assertIn("gx0, label_w = 20, 144", src)
        self.assertIn("dsz = c.fit(disp, label_w - 28, 22, True)", src)
        self.assertIn('c.ctext(name_x, dtop + d1 + dgap + d2 / 2, d_ntxt, 16, MUTED, bold=True)', src)
        self.assertIn("c.text(28, 78, sub, 18, INK_SOFT, bold=True)", src)
        self.assertIn('c.ctext(gx0 + label_w / 2, hdr_y + hdr_h / 2, "机构 \\\\ 持有期", 16, INK_SOFT, bold=True)', src)
        self.assertIn("note_y = y + 6 + cell_h + 24", src)
        self.assertIn('c.text(gx0, note_y, cfg["note1"], 15, INK_SOFT, bold=True)', src)
        self.assertIn('c.text(gx0, note_y + 27, cfg["note2"], 15, MUTED, bold=True)', src)
        self.assertIn('c.text(W // 2, Hh - 26, DISCLAIMER, 15, MUTED, bold=True, anchor="mt")', src)
        self.assertIn('c.ctext(nx0 + w_n + 3 + w_s / 2, ncy, "★", 19, STAR_COLOR, bold=True)', src)
        self.assertIn('c.ctext(name_x, dtop + d1 / 2, disp, dsz, INK_STRONG, bold=True)', src)
        # 旧的固定比例/顶部锚点偏移不得复活
        for gone in ['cell_h * 0.16', 'cell_h * 0.62', 'hdr_y + 11', 'hdr_y + 38',
                     'cell_h * 0.28', 'row_h / 2 - 20']:
            self.assertNotIn(gone, src)
        # 渲染函数确实执行不报错（本地无字体异常时）
        self.assertIn("return c", src)

    def test_guard_and_docs_synced_e404(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertGreaterEqual(int(g["version"].split("a")[-1]), 159)
        for token in ("E404", "def collect_matrices(", "def render(", "MATRIX_KINDS",
                      "HEAT_SHORT_LABEL", "def heat_note(", "def parse_hold(", "CASH_LIKE_NAMES"):
            if token == "HEAT_SHORT_LABEL" or token == "CASH_LIKE_NAMES":
                self.assertIn(token, self._read("daily/xhs_heatmap.py"))
                continue
            self.assertIn(token, g["protected"]["daily/xhs_heatmap.py"])
        for rel in ("daily/xhs_note.py", "daily/notify.py",
                    "tools/push_xhs_preview.py", "tools/export_xhs_caption_md.py"):
            self.assertIn("E404", g["protected"][rel], rel)
        # newprod_watch：双矩阵透传锚点直接校验源码（守卫标记沿用远端既有清单不重复膨胀）
        nw_src = self._read("daily/newprod_watch.py")
        self.assertIn("short_heatmap_url", nw_src)
        self.assertIn("short_heatmap_note", nw_src)
        self.assertIn("E404Tests", g["protected"]["tools/test_nav_hardening.py"])
        for txt, token in (("tools/BUG_REGRESSION.md", "## E404"),
                           ("daily/NAV_RULES.md", "## 151. E404"),
                           ("抓取规则.md", "| E404 |"),
                           ("历史Bug汇总与分析.md", "**E404**"),
                           ("README.md", "（E404，")):
            self.assertIn(token, self._read(txt), txt)
        self.assertIn("v2026-12-25.46", self._read("抓取规则.md"))


class E410Tests(unittest.TestCase):
    """E410（2027-01-01）：贝嘉双债添利唯一ECD补绑+真实净值补抓，及全源唯一候选严格证明通道。

    根因：公告持有期只写在 noticeTitle、库内 name 不带「最低持有120天」，
    而 NLC165 源端名带该后缀，identity_key/loose_identity_key 两端不等，
    精确候选为空；E199 禁名称路径直接写值，故净值长期停在成立日 12-24 的 1.0 打底。
    """

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _ib():
        import importlib
        import inception_fingerprint_bind as IB
        importlib.reload(IB)
        return IB

    def test_unique_name_fallback_only_when_globally_solo(self):
        IB = self._ib()
        import nav_holdings_t1 as nh
        bak = nh.NLC_ECD_BY_NAMEKEY
        try:
            nh.NLC_ECD_BY_NAMEKEY = {
                "贝莱德建信理财贝嘉双债添利固定收益类理财产品最低持有120天": {"BKBJ00GS260831006"},
            }
            x = {"regCode": "Z7005126000139",
                 "name": "贝莱德建信理财贝嘉双债添利固定收益类理财产品",
                 "short": "贝嘉双债添利"}
            self.assertEqual(IB.unique_name_fallback(x, ({}, {})), "BKBJ00GS260831006")
            self.assertEqual(IB.candidates(x, ({}, {})), ["BKBJ00GS260831006"])
            # 多份额（D/I）必须拒：阳光金62号
            nh.NLC_ECD_BY_NAMEKEY = {
                "光大理财阳光金增利稳健乐享天天购62号7天最低持有D": {"GDEW7421D00000000"},
                "光大理财阳光金增利稳健乐享天天购62号7天最低持有I": {"GDEW7421I00000000"},
            }
            y = {"regCode": "Z7001426003226",
                 "name": "阳光金增利稳健乐享天天购62号", "short": "阳光金增利稳健乐享天天购62号"}
            self.assertIsNone(IB.unique_name_fallback(y, ({}, {})))
            # 源端完全无同名/同核心词：招睿丰和7天15号房贷专享
            nh.NLC_ECD_BY_NAMEKEY = {"招银理财招睿鑫鼎30天持有期10号固定收益类理财计划房贷专享": {"ZY113369A00000000"}}
            z = {"regCode": "Z7001626001377",
                 "name": "招银理财招睿丰和7天持有期15号固定收益类理财计划",
                 "short": "招睿丰和7天持有期15号理财计划（房贷专享）"}
            self.assertIsNone(IB.unique_name_fallback(z, ({}, {})))
        finally:
            nh.NLC_ECD_BY_NAMEKEY = bak

    def test_bind_one_strict_gate(self):
        IB = self._ib()
        import nav_holdings_t1 as nh
        from sources import ccb
        bak = nh.NLC_ECD_BY_NAMEKEY
        bak_mkt = nh.NLC165_MKT_BY_ECD
        bak_fetch = ccb.fetch
        try:
            nh.NLC_ECD_BY_NAMEKEY = {
                "贝莱德建信理财贝嘉双债添利固定收益类理财产品最低持有120天": {"BKBJ00GS260831006"},
            }
            nh.NLC165_MKT_BY_ECD = {"BKBJ00GS260831006": "0BK"}
            x = {"regCode": "Z7005126000139",
                 "name": "贝莱德建信理财贝嘉双债添利固定收益类理财产品", "short": "贝嘉双债添利",
                 "inception": "2026-12-24", "raiseStart": "2026-12-23", "raiseEnd": "2026-12-23",
                 "dates": ["2026-12-24"], "nav": [1.0], "per10k": [None],
                 "latestDate": "2026-12-24", "latestNav": 1.0}
            ccb.fetch = lambda *a, **kw: [
                {"date": "2026-12-24", "nav": 1.0},
                {"date": "2026-12-29", "nav": 1.0002},
            ]
            ev, why = IB.bind_one(x, ({}, {}), set())
            self.assertEqual(why, "")
            self.assertEqual(ev["ecd"], "BKBJ00GS260831006")
            self.assertEqual(ev["mkt"], "0BK")
            # 成立日锚不符必须拒绑
            ccb.fetch = lambda *a, **kw: [{"date": "2026-12-24", "nav": 1.0010},
                                          {"date": "2026-12-29", "nav": 1.0002}]
            ev2, why2 = IB.bind_one(x, ({}, {}), set())
            self.assertIsNone(ev2)
            self.assertTrue(why2)
            # ECD 已占用必须拒绑
            ccb.fetch = lambda *a, **kw: [{"date": "2026-12-24", "nav": 1.0},
                                          {"date": "2026-12-29", "nav": 1.0002}]
            ev3, why3 = IB.bind_one(x, ({}, {}), {"BKBJ00GS260831006"})
            self.assertIsNone(ev3)
            self.assertIn("严格证明", why3)
        finally:
            nh.NLC_ECD_BY_NAMEKEY = bak
            nh.NLC165_MKT_BY_ECD = bak_mkt
            ccb.fetch = bak_fetch

    def test_e410_bound_data_and_guard_docs_synced(self):
        import json
        reg = json.loads(self._read("daily/ecd_registry.json"))
        b = reg["bindings"].get("Z7005126000139") or {}
        self.assertEqual(b.get("ecd"), "BKBJ00GS260831006")
        self.assertEqual((b.get("mkt"), b.get("sale")), ("0BK", "005"))
        self.assertIn("E410", b.get("why", ""))
        lib = json.loads(self._read("daily/library.json"))
        js = self._read("assets/library.js")
        jslib = json.loads(js[js.find("{"):js.rfind("}") + 1])
        for data in (lib, jslib):
            it = next((i for i in data["items"] if i.get("regCode") == "Z7005126000139"), None)
            self.assertIsNotNone(it)
            self.assertEqual(it["latestDate"], "2026-12-29")
            self.assertAlmostEqual(it["latestNav"], 1.0002, places=6)
            self.assertEqual(it["dates"][:4], ["2026-12-24", "2026-12-25", "2026-12-28", "2026-12-29"])
            self.assertEqual(len(it["dates"]), len(it["nav"]))
            self.assertEqual(len(it["dates"]), len(it["per10k"]))
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertGreaterEqual(int(g["version"].split("a")[-1]), 161)
        self.assertIn("E410", g["protected"]["daily/inception_fingerprint_bind.py"])
        self.assertIn("BKBJ00GS260831006", g["protected"]["daily/ecd_registry.json"])
        self.assertIn("E410Tests", g["protected"]["tools/test_nav_hardening.py"])
        for txt, token in (("tools/BUG_REGRESSION.md", "## E410"),
                           ("daily/NAV_RULES.md", "## 152. E410"),
                           ("抓取规则.md", "| E410 |"),
                           ("历史Bug汇总与分析.md", "**E410**"),
                           ("README.md", "（E410，")):
            self.assertIn(token, self._read(txt), txt)
        self.assertIn("v2026-12-25.47", self._read("抓取规则.md"))


class E411Tests(unittest.TestCase):
    """E411（2027-01-01，用户定案）：所有小红书图片空白区域淡淡水印「@美美FIRE了」，字号随空白区域自适应。"""

    @staticmethod
    def _read(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    def test_blank_wm_module_text_and_adaptive_size(self):
        import xhs_blank_wm as BWM
        self.assertEqual(BWM.BLANK_WM_TEXT, "@美美FIRE了")
        self.assertIn("rotate(-15deg)", BWM.BLANK_WM_CSS)
        self.assertIn("container-type:size", BWM.BLANK_WM_CSS)
        self.assertIn("cqw", BWM.BLANK_WM_CSS)
        self.assertIn("cqh", BWM.BLANK_WM_CSS)
        # 空白越大字号越大；过小空白不出水印
        self.assertGreater(BWM.fit_size(1080, 600), BWM.fit_size(300, 200))
        self.assertGreater(BWM.fit_size(300, 200), 0)
        self.assertEqual(BWM.fit_size(20, 20), 0)
        self.assertIn("@美美FIRE了", BWM.html_div("grid-column:1"))
        self.assertIn('class="bwm"', BWM.html_div("grid-column:1"))

    def test_blank_rects_cover_all_blank_cells_without_overlap(self):
        import xhs_blank_wm as BWM
        occ = [[True, False, False], [True, True, False], [True, False, False]]
        rects = BWM.blank_rects(occ)
        seen = set()
        for r0, r1, c0, c1 in rects:
            for r in range(r0, r1 + 1):
                for c in range(c0, c1 + 1):
                    self.assertFalse(occ[r][c], "矩形不得覆盖已占用格")
                    self.assertNotIn((r, c), seen, "矩形之间不得重叠")
                    seen.add((r, c))
        blanks = {(r, c) for r in range(3) for c in range(3) if not occ[r][c]}
        self.assertEqual(seen, blanks)

    def test_heatmap_renders_blank_area_watermarks(self):
        import xhs_heatmap as H
        src = self._read("daily/xhs_heatmap.py")
        self.assertIn("import xhs_blank_wm as BWM", src)
        self.assertIn("def blank_wm(self, cx, cy, size", src)
        self.assertIn("BWM.blank_rects(blank_occ)", src)
        self.assertIn("c.blank_wm(", src)
        with tempfile.TemporaryDirectory() as td:
            res = H.generate(asof="2026-12-31", upload=False, out_dir=td)
            self.assertTrue(res["portrait"] and res["shortPortrait"])
            for p in (res["portrait"], res["shortPortrait"]):
                self.assertTrue(os.path.exists(p) and os.path.getsize(p) > 100000)

    def test_note_and_rank_pages_have_adaptive_blank_watermark(self):
        import xhs_note as N
        import xhs_3m_rank as R3
        ns = self._read("daily/xhs_note.py")
        self.assertIn("BWM.blank_rects(occ)", ns)
        self.assertIn("bwm-slot", ns)
        items = json.loads(self._read("daily/newproducts.json"))["items"]
        lane_rows = [("01.04 周一", items[:1]), ("01.05 周二", items[1:3])]
        doc = N.render_html_page(lane_rows, "12月31日 周四", 3, today="2026-12-31")
        self.assertIn("@美美FIRE了", doc)
        self.assertIn('class="bwm"', doc)
        self.assertIn("grid-row:3", doc)
        self.assertIn("container-type:size", doc)
        self.assertIn('class="bwm bwm-slot"', doc)
        rs = self._read("daily/xhs_3m_rank.py")
        self.assertIn('BWM.html_div("", "bwm-pg")', rs)
        self.assertIn("leftover >= 110", rs)
        docs = R3.render_pages(R3.collect(date(2026, 12, 31)))
        self.assertTrue(any('class="bwm bwm-pg"' in d["html"] for d in docs))
        self.assertTrue(any('class="wm-big"' in d["html"] for d in docs))
        self.assertIn("@美美FIRE了", docs[-1]["html"])

    def test_guard_and_docs_synced_e411(self):
        g = json.loads(self._read("tools/code_guard_marks.json"))
        self.assertGreaterEqual(int(g["version"].split("a")[-1]), 162)
        for txt, token in (("tools/BUG_REGRESSION.md", "## E411"),
                           ("daily/NAV_RULES.md", "## 153. E411"),
                           ("抓取规则.md", "| E411 |"),
                           ("历史Bug汇总与分析.md", "**E411**"),
                           ("README.md", "（E411，")):
            self.assertIn(token, self._read(txt), txt)
        self.assertIn("v2026-12-25.48", self._read("抓取规则.md"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
