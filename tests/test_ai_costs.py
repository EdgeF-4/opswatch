import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from collectors.ai_costs import (
    AICostEvent,
    ExportRowError,
    UnknownExportFormat,
    parse_anthropic_csv,
    parse_export,
    parse_openai_export,
)
from opswatch.cost_governance import (
    PolicyError,
    RoutingPolicy,
    check_routing_policy,
    generate_markdown_report,
    main,
    parse_policy,
    write_reports,
)


FIXTURES = Path(__file__).with_name("fixtures")


class AnthropicCollectorTest(unittest.TestCase):
    def test_console_csv_variants_and_cache_tokens_are_normalized(self):
        events = parse_anthropic_csv(FIXTURES / "anthropic_usage.csv")

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0], AICostEvent(
            model="claude-opus-4-1",
            tokens_in=175,
            tokens_out=25,
            cost_usd=0.18,
            day="2026-07-14",
        ))
        self.assertEqual(events[1].tokens_in, 300)
        self.assertEqual(events[1].day, "2026-07-16")

    def test_missing_required_semantic_fails_loudly(self):
        with tempfile.TemporaryDirectory() as tmp:
            export = Path(tmp) / "unknown.csv"
            export.write_text(
                "date,model,input_tokens,output_tokens\n"
                "2026-07-14,claude-sonnet-4-5,10,5\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(UnknownExportFormat, "missing USD cost"):
                parse_anthropic_csv(export)


class OpenAICollectorTest(unittest.TestCase):
    def test_usage_export_column_variants_are_normalized(self):
        events = parse_openai_export(FIXTURES / "openai_usage.csv")

        self.assertEqual(events, [
            AICostEvent("gpt-5", 100, 100, 0.3, "2026-07-14"),
            AICostEvent("gpt-4.1-mini", 500, 100, 0.06, "2026-07-15"),
        ])

    def test_non_usd_export_fails_loudly(self):
        with tempfile.TemporaryDirectory() as tmp:
            export = Path(tmp) / "eur.csv"
            export.write_text(
                "date,model,input_tokens,output_tokens,amount,currency\n"
                "2026-07-14,gpt-5,10,5,1.2,EUR\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ExportRowError, "only USD"):
                parse_openai_export(export)

    def test_unknown_provider_fails_before_reading(self):
        with self.assertRaisesRegex(UnknownExportFormat, "unknown provider"):
            parse_export("does-not-exist.csv", "mystery")


class RoutingPolicyTest(unittest.TestCase):
    def test_policy_parser_and_wildcard_classification(self):
        policy = parse_policy(
            "routing:\n"
            "  frontier_models:\n"
            "    - claude-opus-*\n"
            "    - 'gpt-5*'\n"
            "  frontier_max_token_percent: 30\n"
        )
        self.assertTrue(policy.is_frontier("claude-opus-4-1"))
        self.assertTrue(policy.is_frontier("gpt-5.2"))
        self.assertFalse(policy.is_frontier("gpt-4.1-mini"))

    def test_unknown_policy_key_fails_loudly(self):
        with self.assertRaisesRegex(PolicyError, "unknown routing key"):
            parse_policy(
                "routing:\n"
                "  frontier_models:\n"
                "    - gpt-5*\n"
                "  frontier_max_token_percent: 30\n"
                "  frontier_max_cost_percent: 20\n"
            )

    def test_checker_flags_above_threshold_but_allows_exact_threshold(self):
        policy = RoutingPolicy(("frontier-*",), 30)
        exact = [
            AICostEvent("frontier-large", 20, 10, 3.0, "2026-07-14"),
            AICostEvent("workhorse-small", 50, 20, 1.0, "2026-07-14"),
        ]
        self.assertFalse(check_routing_policy(exact, policy).violated)

        over = exact + [
            AICostEvent("frontier-large", 10, 0, 1.0, "2026-07-14")
        ]
        result = check_routing_policy(over, policy)
        self.assertTrue(result.violated)
        self.assertAlmostEqual(result.frontier_token_percent, 40 / 110 * 100)


class CostGovernanceReportTest(unittest.TestCase):
    def setUp(self):
        self.policy = RoutingPolicy(("frontier-*",), 30)
        self.events = [
            AICostEvent("frontier-large", 30, 10, 4.0, "2026-07-13"),
            AICostEvent("workhorse-small", 50, 10, 6.0, "2026-07-13"),
            AICostEvent("workhorse-small", 80, 20, 2.0, "2026-07-20"),
        ]

    def test_daily_report_contains_spend_shares_mix_and_violation(self):
        report = generate_markdown_report(self.events, self.policy, "daily")

        self.assertIn("# Daily AI Cost Governance Report", report)
        self.assertIn("Policy violations: 1 of 2 periods.", report)
        self.assertIn("- Total spend: $10.000000", report)
        self.assertIn("| workhorse-small | $6.000000 | 60.00%", report)
        self.assertIn("Frontier vs workhorse routing mix", report)
        self.assertIn("| Frontier | 40 | 40.00% |", report)
        self.assertIn("Routing policy: VIOLATION", report)

    def test_weekly_report_uses_iso_week_boundaries(self):
        report = generate_markdown_report(self.events, self.policy, "weekly")

        self.assertIn("2026-07-13 to 2026-07-19 (ISO week 2026-W29)", report)
        self.assertIn("2026-07-20 to 2026-07-26 (ISO week 2026-W30)", report)

    def test_writer_emits_both_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            daily = Path(tmp) / "nested" / "daily.md"
            weekly = Path(tmp) / "nested" / "weekly.md"
            write_reports(self.events, self.policy, daily, weekly)
            self.assertTrue(daily.read_text(encoding="utf-8").startswith("# Daily"))
            self.assertTrue(weekly.read_text(encoding="utf-8").startswith("# Weekly"))

    def test_cli_writes_reports_and_returns_two_for_policy_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            daily = Path(tmp) / "daily.md"
            weekly = Path(tmp) / "weekly.md"
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                result = main([
                    "--anthropic", str(FIXTURES / "anthropic_usage.csv"),
                    "--openai", str(FIXTURES / "openai_usage.csv"),
                    "--policy", str(Path(__file__).parents[1] / "policy.yaml"),
                    "--daily-out", str(daily),
                    "--weekly-out", str(weekly),
                ])
            self.assertEqual(result, 2)
            self.assertTrue(daily.exists())
            self.assertTrue(weekly.exists())
            self.assertIn("wrote", stdout.getvalue())
            self.assertIn("policy violation", stderr.getvalue())


class CostGovernanceInstallTest(unittest.TestCase):
    def test_installer_copies_cli_dependencies(self):
        installer = (
            Path(__file__).parents[1] / "deploy" / "install.sh"
        ).read_text(encoding="utf-8")

        self.assertIn('cp -r "$SRC/opswatch" "$APP_DIR/"', installer)
        self.assertIn('cp -r "$SRC/collectors" "$APP_DIR/"', installer)
        self.assertIn('cp "$SRC/policy.yaml" "$APP_DIR/policy.yaml"', installer)


if __name__ == "__main__":
    unittest.main()
