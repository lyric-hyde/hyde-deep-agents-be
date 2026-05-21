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


if __name__ == "__main__":
    unittest.main()
