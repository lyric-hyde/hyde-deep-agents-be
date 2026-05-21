import unittest

from hyde_deep_agent.api_models import GraphNode, GraphPatch
from hyde_deep_agent.governance import GovernanceGate


class GovernanceHardeningTests(unittest.TestCase):
    def test_proposed_tags_are_sanitized_when_redacting(self) -> None:
        patch = GraphPatch(
            run_id="run-1",
            scout_name="scout",
            nodes=[GraphNode(type="fact", canonical_key="k", display_name="benign")],
            proposed_tags=["owner:victim@example.com"],
        )

        decision = GovernanceGate().evaluate(patch)

        self.assertEqual(decision.action, "redact")
        self.assertEqual(decision.sanitized_patch.proposed_tags, ["owner:[REDACTED_PII]"])

    def test_whitespace_obfuscated_aws_key_is_blocked(self) -> None:
        patch = GraphPatch(
            run_id="run-1",
            scout_name="scout",
            nodes=[
                GraphNode(
                    type="fact",
                    canonical_key="aws-key",
                    display_name="AKIA AAAA AAAA AAAA AAAA",
                )
            ],
        )

        decision = GovernanceGate().evaluate(patch)

        self.assertEqual(decision.action, "block")
        self.assertIn("CRED", decision.tags)

    def test_zero_width_obfuscated_aws_key_is_blocked(self) -> None:
        patch = GraphPatch(
            run_id="run-1",
            scout_name="scout",
            nodes=[
                GraphNode(
                    type="fact",
                    canonical_key="aws-key",
                    display_name="AKIA\u200bAAAAAAAAAAAAAAAA",
                )
            ],
        )

        decision = GovernanceGate().evaluate(patch)

        self.assertEqual(decision.action, "block")
        self.assertIn("CRED", decision.tags)

    def test_zero_width_obfuscated_email_is_redacted(self) -> None:
        patch = GraphPatch(
            run_id="run-1",
            scout_name="scout",
            nodes=[GraphNode(type="fact", canonical_key="owner", display_name="victim@\u200bexample.com")],
        )

        decision = GovernanceGate().evaluate(patch)

        self.assertEqual(decision.action, "redact")
        self.assertEqual(decision.sanitized_patch.nodes[0].display_name, "[REDACTED_PII]")


if __name__ == "__main__":
    unittest.main()
