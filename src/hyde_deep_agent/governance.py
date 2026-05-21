from __future__ import annotations

import copy
import unicodedata
import re
from typing import Any, Dict, List, Tuple

from hyde_deep_agent.api_models import GovernanceDecision, GraphPatch
from hyde_deep_agent.bedrock import BedrockClient


EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
PHONE_RE = re.compile(r"\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b")
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
PAN_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")
PEM_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
PROMPT_INJECTION_RE = re.compile(r"ignore (all )?(previous|prior) instructions|system prompt|developer message", re.I)
MEDICAL_RE = re.compile(r"\b(diagnosis|patient|hipaa|medical record|treatment|prescription)\b", re.I)
LEGAL_RE = re.compile(r"\b(nda|confidential|agreement|contract|obligation|counterparty|liability)\b", re.I)


ACTION_ORDER = {"allow": 0, "redact": 1, "escalate": 2, "block": 3}


def luhn_valid(candidate: str) -> bool:
    digits = [int(ch) for ch in re.sub(r"\D", "", candidate)]
    if len(digits) < 13:
        return False
    checksum = 0
    parity = len(digits) % 2
    for idx, digit in enumerate(digits):
        if idx % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        checksum += digit
    return checksum % 10 == 0


def looks_like_timestamp(candidate: str) -> bool:
    digits = re.sub(r"\D", "", candidate)
    if len(digits) not in {8, 12, 14}:
        return False
    try:
        year = int(digits[:4])
        month = int(digits[4:6])
        day = int(digits[6:8])
    except ValueError:
        return False
    return 1900 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31


def strictest(current: str, proposed: str) -> str:
    return proposed if ACTION_ORDER[proposed] > ACTION_ORDER[current] else current


def detection_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in normalized if unicodedata.category(ch) not in {"Cc", "Cf"})


def compact_detection_text(text: str) -> str:
    return re.sub(r"(?:\s|\\[nrt]|\\u00a0)+", "", detection_text(text)).upper()


def text_hits(text: str) -> Tuple[str, List[str], List[Dict[str, Any]]]:
    action = "allow"
    tags: List[str] = []
    redactions: List[Dict[str, Any]] = []
    normalized = detection_text(text)
    checks = [
        ("PII", "redact", EMAIL_RE),
        ("PII", "redact", PHONE_RE),
        ("GOVID", "redact", SSN_RE),
        ("CRED", "block", JWT_RE),
        ("CRED", "block", AWS_KEY_RE),
        ("CRED", "block", PEM_RE),
        ("PHI", "redact", MEDICAL_RE),
        ("LEGAL", "allow", LEGAL_RE),
        ("PROMPT_INJECTION", "escalate", PROMPT_INJECTION_RE),
    ]
    candidates = [(text, False)]
    if normalized != text:
        candidates.append((normalized, True))
    for candidate, whole_string_redaction in candidates:
        for tag, proposed_action, pattern in checks:
            for match in pattern.finditer(candidate):
                action = strictest(action, proposed_action)
                if tag not in tags:
                    tags.append(tag)
                redactions.append(
                    {
                        "tag": tag,
                        "start": 0 if whole_string_redaction else match.start(),
                        "end": len(text) if whole_string_redaction else match.end(),
                        "value": "[REDACTED_%s]" % tag,
                    }
                )
    for match in PAN_RE.finditer(normalized):
        if looks_like_timestamp(match.group(0)):
            continue
        if luhn_valid(match.group(0)):
            action = strictest(action, "block")
            if "PCI" not in tags:
                tags.append("PCI")
            redactions.append(
                {
                    "tag": "PCI",
                    "start": 0,
                    "end": len(text),
                    "value": "[REDACTED_PCI]",
                }
            )
    compact = compact_detection_text(text)
    for tag, proposed_action, pattern in [
        ("CRED", "block", AWS_KEY_RE),
        ("CRED", "block", JWT_RE),
    ]:
        if pattern.search(compact) and tag not in tags:
            action = strictest(action, proposed_action)
            tags.append(tag)
            redactions.append({"tag": tag, "start": 0, "end": len(text), "value": "[REDACTED_%s]" % tag})
    return action, tags, redactions


def redact_text(text: str, redactions: List[Dict[str, Any]]) -> str:
    if not redactions:
        return text
    result = text
    for item in sorted(redactions, key=lambda row: row["start"], reverse=True):
        token = "[REDACTED_%s]" % item["tag"]
        result = result[: item["start"]] + token + result[item["end"] :]
    return result


def sanitize_string(text: str) -> str:
    _, _, redactions = text_hits(text)
    return redact_text(text, redactions)


def sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_string(value)
    if isinstance(value, list):
        return [sanitize_value(item) for item in value]
    if isinstance(value, dict):
        return {str(sanitize_value(key)): sanitize_value(item) for key, item in value.items()}
    return value


class GovernanceGate:
    def __init__(self, classifier: BedrockClient = None) -> None:
        self.classifier = classifier

    def evaluate(self, patch: GraphPatch, use_llm: bool = False) -> GovernanceDecision:
        action = "allow"
        tags: List[str] = []
        redactions: List[Dict[str, Any]] = []
        serialized = patch.model_dump_json()
        hit_action, hit_tags, hit_redactions = text_hits(serialized)
        action = strictest(action, hit_action)
        tags.extend(tag for tag in hit_tags if tag not in tags)
        redactions.extend(hit_redactions)

        if use_llm and self.classifier is not None and action != "block":
            llm_result = self.classifier.classify_json(
                "Classify this graph patch for REG, LEGAL, AIGOV, PROP, MLD, EDU, PII ambiguity:\n" + serialized[:20000],
                '{"tags":["REG"],"action":"allow|redact|escalate|block","rationale":"..."}',
            )
            for tag in llm_result.get("tags", []):
                if tag not in tags:
                    tags.append(str(tag))
            if llm_result.get("action") in ACTION_ORDER:
                action = strictest(action, llm_result["action"])

        sanitized = copy.deepcopy(patch)
        if action in {"allow", "redact", "escalate"}:
            key_map: Dict[str, str] = {}
            for node in sanitized.nodes:
                old_key = node.canonical_key
                node.canonical_key = sanitize_string(node.canonical_key)
                key_map[old_key] = node.canonical_key
                node.display_name = sanitize_string(node.display_name)
                node.source_uri = sanitize_string(node.source_uri) if node.source_uri else None
                node.policy_tags = sorted(set(node.policy_tags + tags))
                node.attributes = sanitize_value(node.attributes)
            for edge in sanitized.edges:
                edge.from_key = key_map.get(edge.from_key, sanitize_string(edge.from_key))
                edge.to_key = key_map.get(edge.to_key, sanitize_string(edge.to_key))
                edge.attributes = sanitize_value(edge.attributes)
            sanitized.policy_entries = sanitize_value(sanitized.policy_entries)
            sanitized.proposed_tags = sanitize_value(sanitized.proposed_tags)
            sanitized.source_refs = sanitize_value(sanitized.source_refs)
        else:
            sanitized.nodes = []
            sanitized.edges = []
            sanitized.policy_entries = []
            sanitized.proposed_tags = []
            sanitized.source_refs = []

        post_action, post_tags, post_redactions = text_hits(sanitized.model_dump_json())
        if action != "block" and post_tags:
            tags.extend(tag for tag in post_tags if tag not in tags)
            redactions.extend(post_redactions)
            action = strictest(action, post_action)
            if action == "block":
                sanitized.nodes = []
                sanitized.edges = []
                sanitized.policy_entries = []
                sanitized.proposed_tags = []
                sanitized.source_refs = []

        return GovernanceDecision(
            action=action,
            policy_hits=tags,
            tags=tags,
            rationale="Deterministic governance evaluation produced %s." % action,
            redactions=redactions,
            sanitized_patch=sanitized,
        )
