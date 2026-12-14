"""Per-API-key cumulative credit limit (累计总额度).

A key may declare ``credit_limit``: lifetime credit spend on usage.jsonl that
the key may consume before the gateway stops forwarding its requests (402).
Zero or absent means unlimited, so an install that predates the field keeps
behaving exactly as before. Spend is folded from the same ledger the analytics
page reads, keyed by the key id every usage row already carries.

No network: the usage log and settings file are synthesised in a temp dir.

    python tests/_test_key_credit_limit.py
"""
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 网关模块在 wb/ 子目录
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wb"))
_TMP = tempfile.mkdtemp(prefix="wb-keycredit-")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP

import wb_proxy as P
import wb_settings as S

P.ACCOUNTS_DIR = os.path.join(_TMP, "accounts")
os.makedirs(P.ACCOUNTS_DIR, exist_ok=True)


def reset_cache():
    with P._key_credit_lock:
        P._key_credit_state.update(
            {"totals": None, "offset": 0, "key": None, "tail": None, "at": 0.0})


def row(key, credit, at=None, outcome="completed"):
    return {
        "at": at if at is not None else time.time(),
        "model": "gpt-6-astra", "key": key, "credit": credit,
        "total_tokens": 100, "outcome": outcome, "realm": "intl",
    }


def write_rows(rows):
    with io.open(P.USAGE_LOG, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    reset_cache()


class CreditLimitFieldTests(unittest.TestCase):
    def test_clean_entry_keeps_and_validates_limit(self):
        cleaned = S._clean_key_entry(
            {"id": "k1", "name": "x", "key": "sk-1", "credit_limit": 50})
        self.assertEqual(cleaned["credit_limit"], 50.0)
        # Garbage, negatives and an absent field all mean unlimited.
        self.assertEqual(S._clean_key_entry(
            {"key": "sk-1", "credit_limit": "abc"})["credit_limit"], 0.0)
        self.assertEqual(S._clean_key_entry(
            {"key": "sk-1", "credit_limit": -5})["credit_limit"], 0.0)
        self.assertEqual(S._clean_key_entry(
            {"key": "sk-1"})["credit_limit"], 0.0)

    def test_set_and_read_round_trip(self):
        d = tempfile.mkdtemp(prefix="wb-keycredit-round-")
        S.set_api_keys(d, [{"id": "k1", "name": "x", "key": "sk-alpha",
                            "credit_limit": 80.5}])
        self.assertEqual(S.api_keys(d)[0]["credit_limit"], 80.5)
        # A row written before the field existed stays unrestricted.
        S.set_api_keys(d, [{"id": "k1", "name": "x", "key": "sk-alpha"}])
        self.assertEqual(S.api_keys(d)[0]["credit_limit"], 0.0)

    def test_retired_entry_keeps_the_limit(self):
        d = tempfile.mkdtemp(prefix="wb-keycredit-retire-")
        S.set_api_keys(d, [{"id": "k1", "name": "x", "key": "sk-alpha",
                            "credit_limit": 40}])
        S.set_api_keys(d, [])
        tomb = S.api_keys(d, include_deleted=True)[0]
        self.assertEqual(tomb["credit_limit"], 40)
        self.assertIsNone(S.match_api_key(d, "sk-alpha"))


class CumulativeFoldTests(unittest.TestCase):
    def setUp(self):
        reset_cache()

    def test_folds_all_time_by_key_and_skips_aborted(self):
        now = time.time()
        write_rows([
            row("k1", 10.5, at=now - 86400 * 30),   # a month ago still counts
            row("k1", 4.5),
            row("k2", 7.0),
            row("k1", 99.0, outcome="client_aborted"),
            row("", 3.0),                            # keyless is not a bucket
        ])
        totals = P.key_credit_totals(ttl=0)
        self.assertAlmostEqual(totals.get("k1", 0), 15.0)
        self.assertAlmostEqual(totals.get("k2", 0), 7.0)
        self.assertNotIn("", totals)

    def test_incremental_resume_from_offset(self):
        write_rows([row("k1", 5.0)])
        self.assertAlmostEqual(P.key_credit_totals(ttl=0).get("k1", 0), 5.0)
        with io.open(P.USAGE_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row("k1", 6.0)) + "\n")
        self.assertAlmostEqual(P.key_credit_totals(ttl=0).get("k1", 0), 11.0)

    def test_rewrite_invalidates_cached_prefix(self):
        write_rows([row("k1", 5.0)])
        self.assertAlmostEqual(P.key_credit_totals(ttl=0).get("k1", 0), 5.0)
        # copytruncate style: shorter content under the same offset.
        write_rows([row("k1", 1.0)])
        self.assertAlmostEqual(P.key_credit_totals(ttl=0).get("k1", 0), 1.0)


class FakeRequest(object):
    _key_quota_error = P.Handler._key_quota_error

    def __init__(self, key_entry):
        self.key_entry = key_entry


class QuotaErrorTests(unittest.TestCase):
    def setUp(self):
        reset_cache()

    def test_no_key_or_unlimited_passes(self):
        self.assertEqual(FakeRequest(None)._key_quota_error(), "")
        self.assertEqual(FakeRequest({"id": "k1", "credit_limit": 0})._key_quota_error(), "")

    def test_below_limit_passes_and_reaching_limit_blocks(self):
        write_rows([row("k1", 40.0)])
        self.assertEqual(
            FakeRequest({"id": "k1", "name": "甲", "credit_limit": 50})._key_quota_error(), "")
        write_rows([row("k1", 50.0)])
        msg = FakeRequest({"id": "k1", "name": "甲", "credit_limit": 50})._key_quota_error()
        self.assertTrue(msg)
        self.assertIn("甲", msg)
        self.assertIn("累计额度", msg)

    def test_another_key_is_not_affected(self):
        write_rows([row("k1", 50.0)])
        self.assertEqual(
            FakeRequest({"id": "k2", "credit_limit": 10})._key_quota_error(), "")

    def test_unreadable_ledger_fails_open(self):
        write_rows([row("k1", 50.0)])
        with mock.patch.object(P, "key_credit_totals", return_value=None):
            self.assertEqual(
                FakeRequest({"id": "k1", "credit_limit": 1})._key_quota_error(), "")

    def test_hint_is_not_the_upstream_credit_exhausted_one(self):
        msg = "API Key「甲」的累计额度已用尽（已消费 50.00 / 1.00 积分）。"
        hint = P.gateway_hint(402, msg)
        self.assertIn("key", hint.lower())
        self.assertNotIn("at upstream", hint)


class FakeSaveRequest(object):
    _handle_settings_save = P.Handler._handle_settings_save

    def __init__(self, payload):
        self.payload = payload
        self.answering = []

    def _payload_or_error(self, allow_list=False):
        return self.payload

    def _error(self, status, message, kind=""):
        self.answering.append(("error", status, message))
        return status, message

    def _json(self, status, payload):
        self.answering.append(("json", status, payload))
        return status, payload


class SaveAndViewModelTests(unittest.TestCase):
    def setUp(self):
        self.old_dir = P.ACCOUNTS_DIR
        P.ACCOUNTS_DIR = tempfile.mkdtemp(prefix="wb-keycredit-save-")
        P.API_KEY = None
        P.API_KEY_FILE_SET = False

    def tearDown(self):
        shutil.rmtree(P.ACCOUNTS_DIR, ignore_errors=True)
        P.ACCOUNTS_DIR = self.old_dir

    def test_save_omitted_field_keeps_stored_value(self):
        S.set_api_keys(P.ACCOUNTS_DIR, [
            {"id": "k1", "name": "x", "key": "sk-alpha", "credit_limit": 60}])
        req = FakeSaveRequest({"api_keys": [
            {"id": "k1", "name": "x", "key": "", "enabled": True}]})
        req._handle_settings_save()
        self.assertFalse([e for e in req.answering if e[0] == "error"])
        self.assertEqual(S.api_keys(P.ACCOUNTS_DIR)[0]["credit_limit"], 60.0)

        # An explicit value replaces it; an explicit zero clears it.
        req = FakeSaveRequest({"api_keys": [
            {"id": "k1", "name": "x", "key": "", "enabled": True, "credit_limit": 90}]})
        req._handle_settings_save()
        self.assertEqual(S.api_keys(P.ACCOUNTS_DIR)[0]["credit_limit"], 90.0)
        req = FakeSaveRequest({"api_keys": [
            {"id": "k1", "name": "x", "key": "", "enabled": True, "credit_limit": 0}]})
        req._handle_settings_save()
        self.assertEqual(S.api_keys(P.ACCOUNTS_DIR)[0]["credit_limit"], 0.0)

    def test_runtime_view_exposes_credit_limit(self):
        S.set_api_keys(P.ACCOUNTS_DIR, [
            {"id": "k1", "name": "x", "key": "sk-alpha", "credit_limit": 70}])
        view = P.runtime_settings_view()
        row = [k for k in (view.get("api_keys") or []) if k.get("id") == "k1"][0]
        self.assertEqual(row["credit_limit"], 70.0)

    def test_analytics_key_row_carries_credit_limit(self):
        S.set_api_keys(P.ACCOUNTS_DIR, [
            {"id": "k1", "name": "x", "key": "sk-alpha", "credit_limit": 70}])
        write_rows([row("k1", 2.0)])
        data = P._compute_usage_analytics_uncached()
        by_key = {k["key"]: k for k in data["keys"]}
        self.assertEqual(by_key["k1"]["credit_limit"], 70.0)
        self.assertAlmostEqual(by_key["k1"]["all_time"]["credit"], 2.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
