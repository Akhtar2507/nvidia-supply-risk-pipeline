"""
Input validation: the first gate before System 1 (the classifier).

Takes raw lines of text (stdin, a file, a feed later) and returns clean headlines
that are safe to classify, hash into an event_id and post to Slack.
Standard library only.

Rules
  1. Remove control characters and collapse repeated whitespace.
  2. Reject empty text.
  3. Reject text that is too short to be a headline (fewer than MIN_CHARS).
  4. Truncate very long text to MAX_CHARS (Slack and the classifier both have limits).
  5. Reject text with no letters at all (for example "-----" or "12345").
Rejected lines are reported with a reason, never silently dropped.
"""
import re

MIN_CHARS = 8
MAX_CHARS = 300

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")   # keeps \t and \n, which are collapsed below
_SPACES = re.compile(r"\s+")


def clean_headline(text):
    """Return the headline with control characters removed and whitespace collapsed."""
    text = _CONTROL.sub("", str(text))
    return _SPACES.sub(" ", text).strip()


def validate_headline(text):
    """Return (ok, cleaned_text, reason). reason is "" when ok is True."""
    cleaned = clean_headline(text)
    if not cleaned:
        return False, "", "empty"
    if len(cleaned) < MIN_CHARS:
        return False, cleaned, f"too short (< {MIN_CHARS} characters)"
    if not any(ch.isalpha() for ch in cleaned):
        return False, cleaned, "no letters"
    if len(cleaned) > MAX_CHARS:
        cleaned = cleaned[:MAX_CHARS - 1].rstrip() + "\u2026"
    return True, cleaned, ""


def read_headlines(lines, source="stdin", log=print):
    """Validate an iterable of raw lines. Returns a list of (headline, source)."""
    good, rejected = [], 0
    for n, raw in enumerate(lines, 1):
        if not str(raw).strip():
            continue                                  # blank lines are not an error
        ok, text, reason = validate_headline(raw)
        if ok:
            good.append((text, source))
        else:
            rejected += 1
            log(f"  skip   input line {n}: {reason}")
    if rejected:
        log(f"  input check: {len(good)} accepted, {rejected} rejected")
    return good
