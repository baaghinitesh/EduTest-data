"""
json_utils.py — Robust JSON extraction with truncated-array recovery.
"""
import json
import re


_WRAPPER_KEYS = ("questions", "items", "data", "results")


def _unwrap_dict(obj):
    """If obj is a wrapper dict like {'questions': [...]}, return the inner list."""
    if isinstance(obj, dict):
        for key in _WRAPPER_KEYS:
            val = obj.get(key)
            if isinstance(val, list):
                return val
    return obj


_LATEX_ESCAPES_RE = re.compile(
    r"(?<!\\)\\(?="
    r"(?:frac|dfrac|tfrac|sqrt|sum|prod|int|lim|sin|cos|tan|cot|sec|csc|log|ln|"
    r"text|textbf|mathrm|mathbf|mathbb|mathcal|times|div|cdot|pm|mp|neq|leq|geq|"
    r"approx|equiv|propto|infty|partial|nabla|triangle|angle|degree|circ|"
    r"alpha|beta|gamma|delta|theta|lambda|mu|nu|pi|rho|sigma|tau|phi|omega|Delta|Theta|Omega|"
    r"left|right|rightarrow|leftarrow|Rightarrow|leftrightarrow|vec|hat|bar|underline|overline|"
    r"binom|forall|exists|in|notin|subset|cup|cap)"
    r"\b)"
)
_INVALID_JSON_ESCAPE_RE = re.compile(r'(?<!\\)\\(?!["\\/bfnrtu])')


def _repair_json_escapes(text):
    """Escape unescaped LaTeX/backslash sequences that break strict json.loads."""
    if not text or "\\" not in text:
        return text
    # First double backslashes before common LaTeX commands starting with f/t/n/r/b
    # (e.g. \frac, \theta, \times, \text, \neq, \right, \beta, \rho).
    fixed = _LATEX_ESCAPES_RE.sub(r"\\\\", text)
    # Then double any remaining backslash not followed by a valid JSON escape char.
    fixed = _INVALID_JSON_ESCAPE_RE.sub(r"\\\\", fixed)
    return fixed


def _recover_array_objects(text, array_start):
    """
    Scan inside an unclosed or partially valid JSON array starting at `array_start` ('[')
    and recover every complete JSON object before truncation (skipping single bad objects).
    """
    decoder = json.JSONDecoder()
    pos = array_start + 1
    n = len(text)
    recovered = []

    last_skipped_inner = False
    while pos < n:
        while pos < n and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= n:
            break
        if text[pos] == "]":
            if last_skipped_inner:
                next_q = text.find("{", pos + 1)
                if next_q != -1:
                    pos = next_q
                    last_skipped_inner = False
                    continue
            break
        if text[pos] != "{":
            next_obj = text.find("{", pos)
            if next_obj == -1:
                break
            pos = next_obj
        try:
            obj, end_pos = decoder.raw_decode(text, pos)
            if isinstance(obj, dict):
                if "letter" in obj and "question" not in obj and len(obj) <= 6:
                    last_skipped_inner = True
                else:
                    last_skipped_inner = False
                    recovered.append(obj)
            pos = end_pos
        except json.JSONDecodeError:
            next_obj = text.find("{", pos + 1)
            if next_obj == -1:
                break
            pos = next_obj
            last_skipped_inner = True

    return recovered


def extract_json(text, error_cls=ValueError):
    """
    Extract JSON array or object from raw LLM text.
    - Strips markdown code fences.
    - Repairs unescaped LaTeX backslashes (\frac, \theta, \times, etc.).
    - Unwraps {'questions': [...]} wrapper dicts used in json_object mode.
    - Uses json.JSONDecoder.raw_decode (string/escape aware).
    - Recovers complete question objects if a JSON array was truncated.
    """
    cleaned = re.sub(r"```(?:json)?\s*", "", text or "")
    cleaned = re.sub(r"```", "", cleaned).strip()
    if not cleaned:
        raise error_cls("Empty JSON response")

    for candidate in (cleaned, _repair_json_escapes(cleaned)):
        if not candidate:
            continue
        try:
            return _unwrap_dict(json.loads(candidate))
        except json.JSONDecodeError:
            pass

    decoder = json.JSONDecoder()
    for candidate in (_repair_json_escapes(cleaned), cleaned):
        if not candidate:
            continue
        arr_idx = candidate.find("[")
        obj_idx = candidate.find("{")

        # If a JSON object appears before any '[', try decoding it first (e.g. {"questions": [...]}).
        if obj_idx != -1 and (arr_idx == -1 or obj_idx < arr_idx):
            try:
                obj, _ = decoder.raw_decode(candidate, obj_idx)
                return _unwrap_dict(obj)
            except json.JSONDecodeError:
                pass

        # Try every '[' candidate that could be an outer questions list (not an inner options list
        # when a previous outer array already exists or when dicts lack question keys).
        for match in re.finditer(r"\[", candidate):
            idx = match.start()
            try:
                obj, _ = decoder.raw_decode(candidate, idx)
                unwrapped = _unwrap_dict(obj)
                if isinstance(unwrapped, list):
                    # Do not mistake inner "options": [{letter, text}] for the top-level questions array
                    if unwrapped and all(isinstance(x, dict) and "letter" in x and "question" not in x for x in unwrapped):
                        continue
                    return unwrapped
            except json.JSONDecodeError:
                recovered = _recover_array_objects(candidate, idx)
                if recovered and not all("letter" in x and "question" not in x for x in recovered):
                    return recovered

        if obj_idx != -1:
            try:
                obj, _ = decoder.raw_decode(candidate, obj_idx)
                return _unwrap_dict(obj)
            except json.JSONDecodeError:
                pass

    raise error_cls("No valid JSON found in model response")
