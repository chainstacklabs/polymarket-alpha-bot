"""
Shared utilities for core pipeline.

Common helpers used across multiple pipeline steps.
"""

import json
import re


# A markdown code fence: ``` optionally followed by a language tag (json,
# JSON, javascript, ...), the body, then the closing ``` (missing when the
# reply was cut off).
_FENCE = re.compile(r"```[ \t]*[A-Za-z]*[ \t]*\r?\n?(.*?)(?:```|\Z)", re.DOTALL)


def extract_json_from_response(text: str) -> dict | None:
    """
    Extract and parse a JSON object from an LLM response.

    Handles common patterns:
    - JSON wrapped in a markdown code fence, with or without a language tag
      (```json, ```JSON, plain ```), closed or not
    - Raw JSON objects
    - JSON embedded in text

    Args:
        text: Raw LLM response text

    Returns:
        Parsed dict, or None if no JSON object could be parsed
    """
    text = text.strip()

    candidates = []
    fence = _FENCE.search(text)
    if fence:
        candidates.append(fence.group(1).strip())
    candidates.append(text)

    for candidate in candidates:
        # Try direct parse
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

        # Try to find a JSON object in the text
        match = re.search(r"\{[\s\S]*\}", candidate)
        if match:
            try:
                parsed = json.loads(match.group())
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass

    return None
