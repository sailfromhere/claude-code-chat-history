"""Token/cost rollup: rates, cache multipliers, unknown-model handling."""
import os
import tempfile
import unittest

from fixtures import cd, make_session, assistant_usage, user_msg, write_jsonl

M = 1_000_000


class TestUsage(unittest.TestCase):
    def test_input_output_at_list_price(self):
        # opus-4-8 = $5/MTok in, $25/MTok out.
        s = make_session([assistant_usage("claude-opus-4-8", input=M, output=M)])
        self.assertEqual(s.tok_in, M)
        self.assertEqual(s.tok_out, M)
        self.assertAlmostEqual(s.cost_usd, 5.0 + 25.0, places=6)
        self.assertTrue(s.cost_complete)

    def test_cache_read_multiplier(self):
        # cache read ≈ 0.1× input rate → $0.50 for 1M opus cache-read tokens.
        s = make_session([assistant_usage("claude-opus-4-8", cache_read=M)])
        self.assertAlmostEqual(s.cost_usd, 0.5, places=6)
        self.assertEqual(s.tok_cache_read, M)

    def test_cache_write_multiplier(self):
        # cache write ≈ 1.25× input rate → $6.25 for 1M opus cache-write tokens.
        s = make_session([assistant_usage("claude-opus-4-8", cache_write=M)])
        self.assertAlmostEqual(s.cost_usd, 6.25, places=6)

    def test_sonnet_rate(self):
        s = make_session([assistant_usage("claude-sonnet-4-6", input=M, output=M)])
        self.assertAlmostEqual(s.cost_usd, 3.0 + 15.0, places=6)

    def test_unknown_model_marks_incomplete_but_counts_tokens(self):
        s = make_session([assistant_usage("claude-future-9", input=M, output=M)])
        self.assertFalse(s.cost_complete)
        self.assertEqual(s.cost_usd, 0.0)   # no price → no cost added
        self.assertEqual(s.tok_in, M)       # tokens still tallied

    def test_synthetic_model_skipped_without_marking_incomplete(self):
        s = make_session([assistant_usage("<synthetic>", input=M)])
        self.assertTrue(s.cost_complete)
        self.assertEqual(s.cost_usd, 0.0)

    def test_dated_model_id_prices_via_prefix(self):
        # Official ids elsewhere carry a -YYYYMMDD suffix; a dated id must match
        # its base model's price instead of counting as unpriced.
        s = make_session([assistant_usage("claude-haiku-4-5-20251001", input=M, output=M)])
        self.assertTrue(s.cost_complete)
        self.assertAlmostEqual(s.cost_usd, 1.0 + 5.0, places=6)

    def test_prefix_match_requires_dash_boundary(self):
        # "claude-sonnet-55" must NOT match "claude-sonnet-5" pricing.
        s = make_session([assistant_usage("claude-sonnet-55", input=M)])
        self.assertFalse(s.cost_complete)
        self.assertEqual(s.cost_usd, 0.0)

    def test_multiple_models_sum(self):
        s = make_session([
            assistant_usage("claude-opus-4-8", input=M),
            assistant_usage("claude-haiku-4-5", input=M),
        ])
        # opus $5 + haiku $1 = $6
        self.assertAlmostEqual(s.cost_usd, 6.0, places=6)

    def _cost(self, model, **kw):
        s = make_session([assistant_usage(model, **kw)])
        self.assertTrue(s.cost_complete, model)
        return s.cost_usd

    def test_current_model_rates(self):
        # (input, output, cache read) $/MTok from the public pricing page, 2026-12-29.
        for model, want in {
            "claude-fable-5-2": (8, 40, 0.20),
            "claude-fable-5-1": (10, 50, 0.25),
            "claude-fable-5": (10, 50, 1.00),
            "claude-mythos-5-2": (8, 40, 0.20),
            "claude-mythos-5-1": (10, 50, 0.25),
            "claude-mythos-5": (10, 50, 1.00),
            "claude-opus-4-5": (5, 25, 0.50),
            "claude-sonnet-4-5": (3, 15, 0.30),
            "claude-haiku-4-5": (1, 5, 0.10),
            "claude-opus-5-6": (4, 20, 0.20),
            "claude-opus-5-5": (4, 20, 0.20),
            "claude-opus-5": (5, 25, 0.50),
            "claude-sonnet-5-6": (2, 10, 0.10),
            "claude-sonnet-5-5": (2, 10, 0.10),
            "claude-sonnet-5": (2, 10, 0.20),
        }.items():
            with self.subTest(model=model):
                got = (self._cost(model, input=M), self._cost(model, output=M),
                       self._cost(model, cache_read=M))
                for g, w in zip(got, want):
                    self.assertAlmostEqual(g, w, places=6)

    def test_newer_minor_version_is_not_priced_as_its_predecessor(self):
        # Only a date suffix may prefix-match: an unlisted 5-9 has unknown rates.
        s = make_session([assistant_usage("claude-sonnet-5-9", input=M)])
        self.assertFalse(s.cost_complete)
        self.assertEqual(s.cost_usd, 0.0)

    def test_one_hour_cache_writes_cost_double_input(self):
        # 0.4M at 5m (1.25x) + 0.6M at 1h (2x), on $4 input.
        got = self._cost("claude-opus-5-6", cache_write=M, cache_write_1h=600_000)
        self.assertAlmostEqual(got, 0.4 * 5 + 0.6 * 8, places=6)

    def test_haiku_5_5_long_prompt_tier(self):
        # The threshold counts all input, cache included, and is exclusive.
        at = self._cost("claude-haiku-5-5", input=50_000, cache_read=50_000, output=1000)
        over = self._cost("claude-haiku-5-5", input=50_001, cache_read=50_000, output=1000)
        written = self._cost("claude-haiku-5-5", input=50_001, cache_write=50_000)
        self.assertAlmostEqual(written, (50_001 * .5 + 50_000 * .625) / M, places=9)
        self.assertAlmostEqual(at, (50_000 * .1 + 50_000 * .01 + 1000 * .5) / M, places=9)
        self.assertAlmostEqual(over, (50_001 * .5 + 50_000 * .05 + 1000 * 2.5) / M, places=9)

    def test_fast_mode_doubles_rates(self):
        self.assertAlmostEqual(
            self._cost("claude-opus-5-5", input=M, output=M, speed="fast"), 48.0, places=6)

    def test_repeated_usage_for_one_response_counts_once(self):
        # Claude Code writes one line per content block, each repeating the usage.
        s = make_session([
            assistant_usage("claude-opus-5-6", output=M, msg_id="msg_a"),
            assistant_usage("claude-opus-5-6", output=M, msg_id="msg_a"),
            assistant_usage("claude-opus-5-6", output=M, msg_id="msg_b"),
        ])
        self.assertEqual(s.tok_out, 2 * M)
        self.assertAlmostEqual(s.cost_usd, 40.0, places=6)

    def test_last_usage_wins_when_lines_of_one_response_differ(self):
        # An earlier line may hold a partial count from mid-stream.
        s = make_session([assistant_usage("claude-opus-5-6", output=n, msg_id="msg_a")
                          for n in (10, 500)])
        self.assertEqual(s.tok_out, 500)

    def test_malformed_usage_never_crashes_the_render(self):
        for field, bad in [("input_tokens", v) for v in
                           ("x", [1], float("nan"), float("inf"), -5, True, 10**400)] + [
                          ("cache_creation", "x"), ("cache_creation", [1]),
                          ("cache_creation", {"ephemeral_1h_input_tokens": "x"}),
                          ("cache_creation", {"ephemeral_1h_input_tokens": float("nan")})]:
            with self.subTest(field=field, bad=str(bad)[:20]):
                e = assistant_usage("claude-opus-5-6", output=M)
                e["message"]["usage"][field] = bad
                s = make_session([e])
                self.assertEqual(s.tok_in, 0)
                self.assertAlmostEqual(s.cost_usd, 20.0, places=6)

    def test_unusable_message_ids_are_counted_separately(self):
        for bad in ([1], {"a": 1}, "", None, 7):
            with self.subTest(bad=bad):
                es = [assistant_usage("claude-opus-5-6", output=5) for _ in range(2)]
                for e in es:
                    e["message"]["id"] = bad
                self.assertEqual(make_session(es).tok_out, 10)

    def test_one_hour_writes_above_the_reported_total(self):
        s = make_session([assistant_usage("claude-opus-5-6", cache_write=0, cache_write_1h=M)])
        self.assertEqual(s.tok_cache_write, M)
        self.assertAlmostEqual(s.cost_usd, 8.0, places=6)

    def test_replies_count_responses_not_lines(self):
        s = make_session([assistant_usage("claude-opus-5-6", msg_id=i)
                          for i in ("msg_a", "msg_a", "msg_b", None, None)])
        self.assertEqual(s.n_asst, 4)  # a, b, and two without an id


class TestSubagentUsage(unittest.TestCase):
    def _load(self, d, sub_lines, rel="agent-1.jsonl", parent="p1"):
        write_jsonl(d, "p1.jsonl", [
            user_msg("hi"), assistant_usage("claude-opus-5-6", output=M, msg_id="msg_a")],
            session_id="p1")
        rel = os.path.join(parent, "subagents", rel)
        os.makedirs(os.path.dirname(os.path.join(d, "proj", rel)), exist_ok=True)
        write_jsonl(d, rel, sub_lines, session_id=parent)
        return cd.load_sessions(d)

    def test_subagent_usage_is_added_to_the_parent_only(self):
        for rel in ("agent-1.jsonl", "workflows/w1/agent-1.jsonl"):
            with self.subTest(rel), tempfile.TemporaryDirectory() as d:
                sub = [user_msg("SUBAGENT PROMPT"),
                       assistant_usage("claude-haiku-4-5", output=M, msg_id="msg_s"),
                       assistant_usage("claude-haiku-4-5", output=M, msg_id="msg_s")]
                sessions = self._load(d, sub, rel)
                self.assertEqual(len(sessions), 1)
                s = sessions[0]
                self.assertAlmostEqual(s.cost_usd, 20.0 + 5.0, places=6)
                self.assertEqual((s.n_user, s.n_asst, len(s.entries)), (1, 1, 2))
                page = cd._session_page(s)
                self.assertNotIn("SUBAGENT PROMPT", page)
                self.assertIn("ncludes subagents", page)

    def test_new_subagent_usage_rerenders_the_page(self):
        with tempfile.TemporaryDirectory() as d:
            fps = [cd._session_render_fp(self._load(
                d, [assistant_usage("claude-opus-5-6", output=n, msg_id="msg_s")])[0])
                for n in (5, 6)]
        self.assertNotEqual(*fps)

    def test_subagents_without_a_parent_transcript_are_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            s, = self._load(d, [assistant_usage("claude-opus-5-6", output=M)], parent="gone")
            self.assertAlmostEqual(s.cost_usd, 20.0, places=6)

    def test_malformed_subagent_lines_are_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            bad = {"type": "assistant", "message": "x"}
            s, = self._load(d, [bad, dict(bad, message=None), dict(bad, message={"usage": 3})])
            self.assertAlmostEqual(s.cost_usd, 20.0, places=6)


if __name__ == "__main__":
    unittest.main()
