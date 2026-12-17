"""
Output validation: the contract check between System 1 and System 2.

Runs on the JSON event after the classifier built it and before it is sent to Slack.
An event that breaks the contract "nv.supply.signal/v1" is never delivered; the
reasons are printed so the cause can be fixed. Standard library only.

Two validators
  validate_llm_result  the JSON the LLM returned (category, severity, confidence,
                       recommended_action), checked BEFORE it is trusted
  validate_event       the full event that goes to Slack

Checks on the event
  schema               must equal the contract name
  event_id             16 lowercase hex characters
  ts                   UTC time like 2026-12-17T14:42:00Z
  source, headline     non-empty text
  category             one of the known labels
  confidence, severity numbers from 0 to 1
  level                high / medium / low, and consistent with severity
  recommended_action   non-empty text
"""
import re
import time

from llm_transform import SCHEMA, LABELS

REQUIRED = ["schema", "event_id", "ts", "source", "headline", "category",
            "confidence", "severity", "level", "recommended_action"]
_HEX16 = re.compile(r"^[0-9a-f]{16}$")


def level_for(severity):
    """Same thresholds as build_event: >= 0.65 high, >= 0.4 medium, else low."""
    return "high" if severity >= 0.65 else "medium" if severity >= 0.4 else "low"


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_event(ev):
    """Return a list of problems. An empty list means the event is valid."""
    if not isinstance(ev, dict):
        return ["event is not a JSON object"]
    errors = [f"missing field: {k}" for k in REQUIRED if k not in ev]
    if errors:
        return errors
    if ev["schema"] != SCHEMA:
        errors.append(f"schema must be {SCHEMA!r}, got {ev['schema']!r}")
    if not (isinstance(ev["event_id"], str) and _HEX16.match(ev["event_id"])):
        errors.append("event_id must be 16 lowercase hex characters")
    try:
        time.strptime(str(ev["ts"]), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        errors.append("ts must look like 2026-12-17T14:42:00Z")
    for k in ("source", "headline", "recommended_action"):
        if not (isinstance(ev[k], str) and ev[k].strip()):
            errors.append(f"{k} must be non-empty text")
    if ev["category"] not in LABELS:
        errors.append(f"unknown category: {ev['category']!r}")
    for k in ("confidence", "severity"):
        if not (_number(ev[k]) and 0 <= ev[k] <= 1):
            errors.append(f"{k} must be a number from 0 to 1")
    if ev["level"] not in ("high", "medium", "low"):
        errors.append(f"level must be high, medium or low, got {ev['level']!r}")
    elif _number(ev["severity"]) and ev["level"] != level_for(ev["severity"]):
        errors.append(f"level {ev['level']!r} does not match severity {ev['severity']}")
    return errors


LLM_KEYS = ("category", "severity", "confidence", "recommended_action")
MAX_ACTION_CHARS = 200


def validate_llm_result(obj):
    """Return a list of problems with the LLM's JSON. An empty list means it can be trusted."""
    if not isinstance(obj, dict):
        return ["reply is not a JSON object"]
    errors = [f"missing key: {k}" for k in LLM_KEYS if k not in obj]
    if errors:
        return errors
    if obj["category"] not in LABELS:
        errors.append(f"category must be one of the allowed labels, got {obj['category']!r}")
    for k in ("severity", "confidence"):
        if not (_number(obj[k]) and 0 <= obj[k] <= 1):
            errors.append(f"{k} must be a number from 0 to 1, got {obj[k]!r}")
    action = obj["recommended_action"]
    if not (isinstance(action, str) and action.strip()):
        errors.append("recommended_action must be non-empty text")
    elif len(action) > MAX_ACTION_CHARS:
        errors.append(f"recommended_action is longer than {MAX_ACTION_CHARS} characters")
    return errors
