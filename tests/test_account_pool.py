from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import account_pool as ap
import agx_cli as ga


def _make_plus_state(email: str = "plus@example.com", gaia_id: str = "10001") -> dict:
    return {
        "logged_in": True,
        "email": email,
        "gaia_id": gaia_id,
        "bl": "boq_gemini-web-uiserver_20261120.16_p0",
        "snlm0e": "snlm0e_plus",
        "graphql_xsrf": "xsrf_plus_init",
        "cookie_source": {"mode": "chrome"},
        "available_models": [
            {
                "id": "1111111111111111",
                "title": "4 Hydrogen",
                "description": "Fast everyday help",
                "mode_category": "MODE_CATEGORY_FAST",
            },
            {
                "id": "2222222222222222",
                "title": "Auto",
                "description": "Automatic routing",
                "mode_category": "MODE_CATEGORY_AUTO",
            },
        ],
    }


def _make_pro_state(email: str = "pro@example.com", gaia_id: str = "20002") -> dict:
    return {
        "logged_in": True,
        "email": email,
        "gaia_id": gaia_id,
        "bl": "boq_gemini-web-uiserver_20261120.16_p0",
        "snlm0e": "snlm0e_pro",
        "graphql_xsrf": "xsrf_pro_init",
        "cookie_source": {"mode": "manual"},
        "available_models": [
            {
                "id": "1111111111111111",
                "title": "4 Hydrogen",
                "description": "Fast everyday help",
                "mode_category": "MODE_CATEGORY_FAST",
            },
            {
                "id": "3333333333333333",
                "title": "4 Neon",
                "description": "Pro coding & reasoning",
                "mode_category": "MODE_CATEGORY_PRO",
            },
            {
                "id": "2222222222222222",
                "title": "Auto",
                "description": "Automatic routing",
                "mode_category": "MODE_CATEGORY_AUTO",
            },
        ],
    }


def _make_ultra_state(email: str = "ultra@example.com", gaia_id: str = "30003") -> dict:
    return {
        "logged_in": True,
        "email": email,
        "gaia_id": gaia_id,
        "bl": "boq_gemini-web-uiserver_20261120.16_p0",
        "snlm0e": "snlm0e_ultra",
        "graphql_xsrf": "xsrf_ultra_init",
        "cookie_source": {"mode": "cdp"},
        "available_models": [
            {
                "id": "1111111111111111",
                "title": "4 Hydrogen",
                "description": "Fast everyday help",
                "mode_category": "MODE_CATEGORY_FAST",
            },
            {
                "id": "3333333333333333",
                "title": "4 Neon",
                "description": "Pro coding & reasoning",
                "mode_category": "MODE_CATEGORY_PRO",
            },
            {
                "id": "4444444444444444",
                "title": "4 Carbon",
                "description": "Ultra frontier Deep Think",
                "mode_category": "MODE_CATEGORY_ULTRA",
            },
        ],
    }


class AccountPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base_dir = Path(self._tmp.name).resolve()
        ap.invalidate_pool_cache()

    def tearDown(self) -> None:
        ap.invalidate_pool_cache()
        self._tmp.cleanup()

    def test_legacy_single_account_zero_pool_compatibility(self) -> None:
        (self.base_dir / "cookie.txt").write_text("__Secure-1PSID=legacy_tok\n", encoding="utf-8")
        (self.base_dir / "session_state.json").write_text(
            json.dumps(_make_plus_state("legacy@example.com")),
            encoding="utf-8",
        )

        self.assertFalse(ap.has_pool_accounts(self.base_dir))
        slots = ap.select_candidate_slots(
            requested_model="gemini-4-neon-xhigh",
            base_dir=self.base_dir,
        )
        self.assertEqual(len(slots), 1)
        self.assertTrue(slots[0].is_legacy_root)
        self.assertEqual(slots[0].name, "default")
        self.assertIn("__Secure-1PSID=legacy_tok", slots[0].cookie_str)
        self.assertEqual(slots[0].state["email"], "legacy@example.com")

        # 单账号无池模式下失败记录安全 no-op 返回 0.0，不凭空创建 accounts.json
        dur = ap.record_account_failure("default", "429", base_dir=self.base_dir)
        self.assertEqual(dur, 0.0)
        self.assertFalse((self.base_dir / "accounts.json").exists())

    def test_first_second_account_auto_adopts_existing_root_session(self) -> None:
        root_state = _make_plus_state("original@example.com", "101")
        root_state["last_conversation"] = {"conversation_id": "c_orig"}
        (self.base_dir / "cookie.txt").write_text("__Secure-1PSID=orig_cookie\n", encoding="utf-8")
        (self.base_dir / "session_state.json").write_text(
            json.dumps(root_state),
            encoding="utf-8",
        )

        # 直接添加第 2 个账号时，原根账号必须先被自动无损纳管为首个活跃槽位
        pro_slot = ap.upsert_account_slot(
            "work-pro",
            "__Secure-1PSID=pro_cookie",
            _make_pro_state("pro@work.com", "202"),
            make_active=False,
            base_dir=self.base_dir,
        )
        self.assertFalse(pro_slot.is_active)

        accounts = ap.list_accounts(self.base_dir)
        self.assertEqual([a["name"] for a in accounts], ["original@example.com", "work-pro"])
        self.assertTrue(accounts[0]["active"])
        self.assertEqual(accounts[0]["tier_badge"], "Plus")
        self.assertEqual(accounts[0]["cookie_source_mode"], "chrome")
        self.assertEqual(accounts[1]["tier_badge"], "Pro")
        self.assertEqual(accounts[1]["cookie_source_mode"], "manual")

        adopted_slot = ap.get_account_slot("original@example.com", base_dir=self.base_dir)
        self.assertIn("__Secure-1PSID=orig_cookie", adopted_slot.cookie_str)
        self.assertEqual(
            adopted_slot.state.get("last_conversation"),
            {"conversation_id": "c_orig"},
        )

    def test_crud_permissions_active_promotion_and_root_sync_isolation(self) -> None:
        s1 = ap.upsert_account_slot(
            "acct-plus",
            "__Secure-1PSID=c_plus",
            {**_make_plus_state(), "last_conversation": {"conversation_id": "conv_plus"}},
            base_dir=self.base_dir,
        )
        self.assertTrue(s1.is_active)
        self.assertTrue((self.base_dir / "session.env").is_file())
        if os.name != "nt":
            cfg_mode = stat.S_IMODE(os.stat(self.base_dir / "accounts.json").st_mode)
            dir_mode = stat.S_IMODE(os.stat(s1.account_dir).st_mode)
            self.assertEqual(cfg_mode, 0o600)
            self.assertEqual(dir_mode, 0o700)

        s2 = ap.upsert_account_slot(
            "acct-pro",
            "__Secure-1PSID=c_pro",
            {**_make_pro_state(), "last_conversation": {"conversation_id": "conv_pro"}},
            make_active=False,
            base_dir=self.base_dir,
        )
        self.assertFalse(s2.is_active)

        # 模拟请求中途 Failover 到非活跃槽位 s2：仅更新 s2 的 XSRF，绝不篡改 active、根文件或 s2 的 last_conversation
        failover_mutated = dict(s2.state)
        failover_mutated["graphql_xsrf"] = "xsrf_pro_refreshed"
        failover_mutated["last_conversation"] = {"conversation_id": "POLLUTED_FROM_PLUS"}
        ap.save_slot_runtime_state(
            s2,
            failover_mutated,
            persist_conversation=False,
            base_dir=self.base_dir,
        )

        s2_reloaded = ap.get_account_slot("acct-pro", base_dir=self.base_dir)
        self.assertEqual(s2_reloaded.state["graphql_xsrf"], "xsrf_pro_refreshed")
        self.assertEqual(
            s2_reloaded.state["last_conversation"],
            {"conversation_id": "conv_pro"},
        )
        root_disk = json.loads((self.base_dir / "session_state.json").read_text(encoding="utf-8"))
        self.assertEqual(root_disk["email"], "plus@example.com")

        # 删除当前活跃槽位 acct-plus -> 自动将剩余可用槽位 acct-pro 晋升为 active 并镜像同步根文件
        removed = ap.remove_account("acct-plus", base_dir=self.base_dir)
        self.assertTrue(removed["was_active"])
        self.assertEqual(removed["active"], "acct-pro")
        self.assertFalse(s1.account_dir.exists())

        root_after = json.loads((self.base_dir / "session_state.json").read_text(encoding="utf-8"))
        self.assertEqual(root_after["email"], "pro@example.com")
        self.assertIn("__Secure-1PSID=c_pro", (self.base_dir / "cookie.txt").read_text(encoding="utf-8"))

    def test_mixed_pool_model_routing_skips_plus_for_neon_and_carbon(self) -> None:
        # 复现并验证修复 PR #6 末尾误返 True 的核心漏洞：Plus 为当前 active，Pro 与 Ultra 为备用槽位
        ap.upsert_account_slot(
            "plus-main",
            "__Secure-1PSID=plus_tok",
            _make_plus_state(),
            make_active=True,
            base_dir=self.base_dir,
        )
        ap.upsert_account_slot(
            "pro-backup",
            "__Secure-1PSID=pro_tok",
            _make_pro_state(),
            make_active=False,
            base_dir=self.base_dir,
        )
        ap.upsert_account_slot(
            "ultra-backup",
            "__Secure-1PSID=ultra_tok",
            _make_ultra_state(),
            make_active=False,
            base_dir=self.base_dir,
        )

        plus_st = ap.get_account_slot("plus-main", base_dir=self.base_dir).state
        pro_st = ap.get_account_slot("pro-backup", base_dir=self.base_dir).state
        ultra_st = ap.get_account_slot("ultra-backup", base_dir=self.base_dir).state

        self.assertFalse(ap.account_supports_model(plus_st, "gemini-4-neon-xhigh"))
        self.assertFalse(ap.account_supports_model(plus_st, "gemini-2.5-pro"))
        self.assertFalse(ap.account_supports_model(plus_st, "gemini-4-carbon-max"))
        self.assertFalse(ap.account_supports_model(plus_st, "unknown-nonexistent-model"))
        self.assertFalse(ap.account_supports_model(plus_st, "", mode_id="3333333333333333"))
        self.assertTrue(ap.account_supports_model(plus_st, "gemini-4-hydrogen"))
        self.assertTrue(ap.account_supports_model(pro_st, "gemini-4-neon-xhigh"))
        self.assertFalse(ap.account_supports_model(pro_st, "gemini-4-carbon-max"))
        self.assertTrue(ap.account_supports_model(ultra_st, "gemini-4-carbon-max"))

        # 请求 gemini-4-neon-xhigh：必须精准跳过 active 的 plus-main，仅返回 Ultra 与 Pro
        neon_candidates = ap.select_candidate_slots(
            requested_model="gemini-4-neon-xhigh",
            base_dir=self.base_dir,
        )
        self.assertEqual([s.name for s in neon_candidates], ["ultra-backup", "pro-backup"])

        # 请求 gemini-4-carbon-max：仅返回 ultra-backup
        carbon_candidates = ap.select_candidate_slots(
            requested_model="gemini-4-carbon-max",
            base_dir=self.base_dir,
        )
        self.assertEqual([s.name for s in carbon_candidates], ["ultra-backup"])

        # 请求 gemini-4-hydrogen：当前未冷却的 active (plus-main) 排第一
        fast_candidates = ap.select_candidate_slots(
            requested_model="gemini-4-hydrogen",
            base_dir=self.base_dir,
        )
        self.assertEqual(
            [s.name for s in fast_candidates],
            ["plus-main", "ultra-backup", "pro-backup"],
        )

        # 请求跨协议旗舰别名 claude-opus-4-6：优先路由到 Ultra，同时若全池仅剩 Plus 也能优雅降级
        opus_candidates = ap.select_candidate_slots(
            requested_model="claude-opus-4-6",
            base_dir=self.base_dir,
        )
        self.assertEqual(opus_candidates[0].name, "ultra-backup")

        ap.set_account_enabled("pro-backup", False, base_dir=self.base_dir)
        ap.set_account_enabled("ultra-backup", False, base_dir=self.base_dir)
        opus_plus_only = ap.select_candidate_slots(
            requested_model="claude-opus-4-6",
            base_dir=self.base_dir,
        )
        self.assertEqual([s.name for s in opus_plus_only], ["plus-main"])

        # 全池仅 Plus 启用时显式请求 gemini-4-neon-xhigh -> 严格返回空列表并给出缺失诊断
        neon_none = ap.select_candidate_slots(
            requested_model="gemini-4-neon-xhigh",
            base_dir=self.base_dir,
        )
        self.assertEqual(neon_none, [])
        diag = ap.describe_unsatisfied_model_accounts(
            "gemini-4-neon-xhigh",
            base_dir=self.base_dir,
        )
        self.assertEqual(len(diag), 1)
        self.assertEqual(diag[0]["name"], "plus-main")

    def test_merge_pool_available_models_aggregates_and_deduplicates_in_tier_order(self) -> None:
        ap.upsert_account_slot("p1", "__Secure-1PSID=1", _make_plus_state(), base_dir=self.base_dir)
        ap.upsert_account_slot("u1", "__Secure-1PSID=2", _make_ultra_state(), base_dir=self.base_dir)

        merged = ap.merge_pool_available_models(self.base_dir)
        cats = [m["mode_category"] for m in merged]
        self.assertEqual(
            cats,
            [
                "MODE_CATEGORY_ULTRA",
                "MODE_CATEGORY_PRO",
                "MODE_CATEGORY_FAST",
                "MODE_CATEGORY_AUTO",
            ],
        )

    def test_exponential_backoff_persistence_earliest_fallback_and_zero_write_success(self) -> None:
        ap.upsert_account_slot("pro-1", "__Secure-1PSID=1", _make_pro_state("p1@e.com", "1"), make_active=True, base_dir=self.base_dir)
        ap.upsert_account_slot("pro-2", "__Secure-1PSID=2", _make_pro_state("p2@e.com", "2"), make_active=False, base_dir=self.base_dir)

        # 验证 429 指数退避序列：60 -> 120 -> 240 -> 480 -> 900 -> 900
        t0 = 1_800_000_000.0
        with mock.patch("account_pool.time.time", return_value=t0):
            d1 = ap.record_account_failure("pro-1", "429", base_dir=self.base_dir)
            d2 = ap.record_account_failure("pro-1", "1037", base_dir=self.base_dir)
            d3 = ap.record_account_failure("pro-1", "RESOURCE_EXHAUSTED", base_dir=self.base_dir)
            d4 = ap.record_account_failure("pro-1", "8", base_dir=self.base_dir)
            d5 = ap.record_account_failure("pro-1", "429", base_dir=self.base_dir)
            d6 = ap.record_account_failure("pro-1", "429", base_dir=self.base_dir)
        self.assertEqual([d1, d2, d3, d4, d5, d6], [60.0, 120.0, 240.0, 480.0, 900.0, 900.0])

        # 清空内存缓存模拟新短命 CLI 进程重载，冷却状态从 accounts.json 持久化恢复生效
        ap.invalidate_pool_cache()
        with mock.patch("account_pool.time.time", return_value=t0 + 10.0):
            cands = ap.select_candidate_slots(
                requested_model="gemini-4-neon",
                base_dir=self.base_dir,
            )
            self.assertEqual([s.name for s in cands], ["pro-2"])

            # pro-2 发生 503 冷却 25s（到期 t0+35 < pro-1 到期 t0+900）
            d_srv = ap.record_account_failure("pro-2", "503", base_dir=self.base_dir)
            self.assertEqual(d_srv, 25.0)

            # 全部处于冷却中：include_cooling_fallback=True 兜底返回最早到期的 1 个账号 pro-2
            fallback_cands = ap.select_candidate_slots(
                requested_model="gemini-4-neon",
                include_cooling_fallback=True,
                base_dir=self.base_dir,
            )
            self.assertEqual([s.name for s in fallback_cands], ["pro-2"])

            no_fallback = ap.select_candidate_slots(
                requested_model="gemini-4-neon",
                include_cooling_fallback=False,
                base_dir=self.base_dir,
            )
            self.assertEqual(no_fallback, [])

        # 请求成功清零冷却，且后续常态成功请求零磁盘写放大
        ap.record_account_success("pro-1", base_dir=self.base_dir)
        slot1 = ap.get_account_slot("pro-1", base_dir=self.base_dir)
        self.assertEqual(slot1.fail_count, 0)
        self.assertEqual(slot1.cooldown_until, 0.0)
        self.assertEqual(slot1.last_error_code, "")

        cfg_path = ap.get_pool_config_path(self.base_dir)
        before_stat = os.stat(cfg_path)
        with mock.patch("account_pool._write_registry_unlocked") as write_spy:
            ap.record_account_success("pro-1", base_dir=self.base_dir)
            write_spy.assert_not_called()
        after_stat = os.stat(cfg_path)
        self.assertEqual(before_stat.st_ino, after_stat.st_ino)

    def test_auth_failure_cooldown_and_manual_clear(self) -> None:
        ap.upsert_account_slot("a1", "__Secure-1PSID=1", _make_plus_state(), base_dir=self.base_dir)
        dur = ap.record_account_failure("a1", "1061", base_dir=self.base_dir)
        self.assertEqual(dur, 300.0)
        self.assertGreater(ap.list_accounts(self.base_dir)[0]["cooldown_remaining_sec"], 0.0)

        ap.clear_account_cooldown("a1", base_dir=self.base_dir)
        info = ap.list_accounts(self.base_dir)[0]
        self.assertEqual(info["cooldown_remaining_sec"], 0.0)
        self.assertEqual(info["fail_count"], 0)

    def test_path_canonicalization_and_traversal_rejection_cwe22(self) -> None:
        invalid_names = [
            "",
            "   ",
            ".",
            "..",
            "../etc/passwd",
            "..\\windows\\system32",
            "acct/sub",
            "acct\\sub",
            ".hidden",
            "-flag",
            "acct\x00null",
            "a" * 65,
            "CON",
            "nul.json",
        ]
        for bad in invalid_names:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ap.validate_account_name(bad)
                with self.assertRaises(ValueError):
                    ap.get_account_dir(bad, self.base_dir)

        # CWE-22 符号链接逃逸拦截契约测试
        if os.name != "nt":
            accounts_root = self.base_dir / "accounts"
            accounts_root.mkdir(parents=True, exist_ok=True)
            outside = Path(tempfile.mkdtemp())
            try:
                os.symlink(outside, accounts_root / "escape-link")
                with self.assertRaises(ValueError):
                    ap.get_account_dir("escape-link", self.base_dir)
            finally:
                outside.rmdir()

        # derive_account_name_from_state 自动去重递增 -2 / -3
        ap.upsert_account_slot("dup@example.com", "__Secure-1PSID=1", _make_plus_state("dup@example.com"), base_dir=self.base_dir)
        next_name = ap.derive_account_name_from_state({"email": "dup@example.com"}, base_dir=self.base_dir)
        self.assertEqual(next_name, "dup@example.com-2")

    def test_classify_failover_error_distinguishes_retriable_from_client_and_cancelled(self) -> None:
        self.assertEqual(ap.classify_failover_error(scotty_status=429), (True, "429"))
        self.assertEqual(ap.classify_failover_error(scotty_status=401), (True, "401"))
        self.assertEqual(ap.classify_failover_error(scotty_status=400), (False, ""))

        self.assertEqual(
            ap.classify_failover_error(
                result={"cancelled": True, "http_status": "429", "summary": {"errors": [{"code": 1037}]}},
            ),
            (False, ""),
        )
        self.assertEqual(
            ap.classify_failover_error(
                result={"http_status": "200", "summary": {"errors": [{"code": 1061.0}]}},
            ),
            (True, "1061"),
        )
        self.assertEqual(
            ap.classify_failover_error(
                result={
                    "http_status": "200",
                    "summary": {"errors": [{"extensions": {"status": {"code": "RESOURCE_EXHAUSTED"}}}]},
                },
            ),
            (True, "RESOURCE_EXHAUSTED"),
        )
        self.assertEqual(
            ap.classify_failover_error(result={"http_status": "503", "summary": {}}),
            (True, "503"),
        )
        self.assertEqual(
            ap.classify_failover_error(
                result={"http_status": "400", "summary": {"errors": [{"code": 3, "status": "INVALID_ARGUMENT"}]}},
            ),
            (False, ""),
        )

    def test_concurrent_rmw_failure_updates_do_not_lose_counts(self) -> None:
        ap.upsert_account_slot("shared", "__Secure-1PSID=1", _make_pro_state(), base_dir=self.base_dir)
        barrier = threading.Barrier(6)

        def _worker() -> None:
            barrier.wait()
            for _ in range(5):
                ap.record_account_failure("shared", "503", base_dir=self.base_dir)

        threads = [threading.Thread(target=_worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        slot = ap.get_account_slot("shared", base_dir=self.base_dir)
        self.assertEqual(slot.fail_count, 30)


if __name__ == "__main__":
    unittest.main()
