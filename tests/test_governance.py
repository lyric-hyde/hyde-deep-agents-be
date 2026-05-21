import unittest

from hyde_deep_agent.api_models import GraphNode, GraphPatch
from hyde_deep_agent.governance import GovernanceGate


class GovernanceGateTests(unittest.TestCase):
    def test_timestamp_like_identifiers_do_not_trigger_pci_block(self) -> None:
        patch = GraphPatch(
            run_id="run-test",
            scout_name="verification",
            nodes=[
                GraphNode(
                    type="verification",
                    canonical_key="exhaustive-node-20260521111258",
                    display_name="Exhaustive Verification Node",
                    attributes={"verified_at": "20260521111258"},
                    policy_tags=["AIGOV"],
                    source_uri="data://home-ec2-user-data/20260521111258",
                )
            ],
            edges=[],
            policy_entries=[{"id": "policy-20260521111258", "effect": "allow"}],
            proposed_tags=["exhaustive-verification"],
            source_refs=["exhaustive://20260521111258"],
        )

        decision = GovernanceGate().evaluate(patch)

        self.assertNotEqual(decision.action, "block")
        self.assertNotIn("PCI", decision.tags)


if __name__ == "__main__":
    unittest.main()
