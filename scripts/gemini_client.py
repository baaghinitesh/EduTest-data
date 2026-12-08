"""
gemini_client.py — 3 Gemini Flash keys + Mistral/Groq fallback.

GitHub Secret names (exact):
  GEMINI_API_KEY    → K1 — researcher + generation fallback
  GEMINI_API_KEY_1  → K2 — researcher fallback + generation fallback
  GEMINI_API_KEY2   → K3 — generation primary (dedicated generator key)
  MISTRAL_API_KEY   → Mistral small — optional fallback

Active Gemini models:
  MODEL_PRIMARY = "gemini-3.8-flash"       (Tier 1: highest quality MCQ generation)
  MODEL_LITE    = "gemini-3.5-flash-lite"  (Tier 2: high-RPM/RPD research, fallback & JSON structuring)

Circuit-breaking, pacing & hard time budget:
  404 / NOT_FOUND / model unavailable → mark model dead across all keys immediately
  401 / 403 / API_KEY_INVALID         → mark key dead immediately
  503 / UNAVAILABLE                   → 1 short retry (10s), then rotate immediately;
                                        if 2 keys hit 503 on the same model in one pass,
                                        skip remaining keys on that congested model for this pass
  RPM (429 short wait ≤ 90s)          → safe_sleep and retry on SAME key+model
  RPD (429 long wait > 90s / RESOURCE_EXHAUSTED) → mark key+model exhausted, rotate
  RunTimeoutError                     → propagated immediately so caller saves draft & exits cleanly
"""
import os, time, re
from google import genai
from google.genai import types

from json_utils import extract_json
from run_budget import RunTimeoutError, check_budget, safe_sleep

MODEL_PRIMARY = "gemini-3.8-flash"       # Tier 1 — best reasoning/quality Flash
MODEL_LITE    = "gemini-3.5-flash-lite"  # Tier 2 — high RPM/RPD + fast JSON structuring

# Backwards-compatible aliases
MODEL_FLASH_25 = MODEL_PRIMARY
MODEL_FLASH_20 = MODEL_LITE

GROQ_GEN_PRIMARY  = "openai/gpt-oss-120b"
GROQ_GEN_FALLBACK = "qwen/qwen3.8-27b"

RPM_FLASH   = 10
RPM_LITE    = 16
MAX_RETRIES = 2

KEY_K1 = "GEMINI_API_KEY"
KEY_K2 = "GEMINI_API_KEY_1"
KEY_K3 = "GEMINI_API_KEY2"

_clients        = {}
_last_call      = {}
_cooldown_until = {}   # (key_env, model) -> epoch seconds
_research_seq   = 0

_rpd_exhausted: set = set()
_model_exhausted: dict = {}

_INTER_KEY_SLEEP = 0.25
_MAX_SLEEP_CAP   = 60


class GeminiError(Exception):
    pass


class GeminiQuotaError(GeminiError):
    """Raised only when ALL keys (Gemini + Mistral + Groq) are truly exhausted."""
    pass


# ── Internal helpers ──────────────────────────────────────────────────────────

def _get_client(key_env):
    if key_env not in _clients:
        api_key = os.environ.get(key_env, "").strip()
        if not api_key:
            raise GeminiError(f"Secret '{key_env}' not set or empty")
        _clients[key_env] = genai.Client(api_key=api_key)
    return _clients[key_env]


def _rate_limit(key_env, model):
    rpm = RPM_LITE if model == MODEL_LITE else RPM_FLASH
    bucket = f"{key_env}:{model}"
    cooldown = _cooldown_until.get((key_env, model), 0.0) - time.time()
    if cooldown > 0:
        wait_cd = min(cooldown, 12.0)
        safe_sleep(wait_cd, f"Gemini cooldown {key_env}/{model}")
    min_gap = 60.0 / rpm + 0.2
    elapsed = time.time() - _last_call.get(bucket, 0.0)
    if elapsed < min_gap:
        wait = min_gap - elapsed
        safe_sleep(wait, "Gemini rate limit")
    _last_call[bucket] = time.time()


def _in_cooldown(key_env, model):
    return time.time() < _cooldown_until.get((key_env, model), 0.0)


def _set_cooldown(key_env, model, seconds=12.0):
    _cooldown_until[(key_env, model)] = max(
        _cooldown_until.get((key_env, model), 0.0),
        time.time() + seconds,
    )


def _parse_retry_delay(err_str):
    """Parse retry-after seconds from a 429 error message."""
    m = re.search(r"retry.{0,20}after[:\s]+(\d+\.?\d*)\s*s", err_str, re.IGNORECASE)
    if not m:
        m = re.search(r"try again in\s+(?:(\d+)h\s*)?(?:(\d+)m\s*)?(\d+\.?\d*)s",
                      err_str, re.IGNORECASE)
        if m:
            h    = int(m.group(1) or 0)
            mins = int(m.group(2) or 0)
            secs = float(m.group(3) or 0)
            total = h * 3600 + mins * 60 + secs
            return total, total > 90
    if m:
        secs = float(m.group(1))
        return secs, secs > 90
    return 25.0, False


def _extract_json(text):
    return extract_json(text, error_cls=GeminiError)


def _mark_model_dead(key_env, model):
    _model_exhausted[(key_env, model)] = True
    if (_model_exhausted.get((key_env, MODEL_PRIMARY)) and
            _model_exhausted.get((key_env, MODEL_LITE))):
        _rpd_exhausted.add(key_env)
        print(f"  [Gemini] Both models exhausted/unavailable — marking {key_env} done")


def _call(model, tracker, key_env, prompt, expect_json, max_tokens, fast_fail_503=True):
    """
    Call one Gemini key+model combination with fast 503 failover and budget checks.
    When fast_fail_503=True, 503 UNAVAILABLE sets a 12s cooldown on this (key, model)
    and returns immediately so caller can rotate to healthy keys with zero 10s stalls.
    """
    check_budget(f"Gemini/{tracker}")

    if key_env in _rpd_exhausted:
        raise GeminiQuotaError(f"{key_env} already exhausted this run")

    if _model_exhausted.get((key_env, model)):
        raise GeminiQuotaError(f"{key_env}/{model} already exhausted/unavailable this run")

    client   = _get_client(key_env)
    last_err = None

    config_kwargs = {
        "temperature": 0.1 if expect_json else 0.7,
        "max_output_tokens": max_tokens,
    }
    if expect_json:
        config_kwargs["response_mime_type"] = "application/json"
        config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level="low")

    for attempt in range(1, MAX_RETRIES + 1):
        check_budget(f"Gemini/{tracker} attempt {attempt}")
        try:
            _rate_limit(key_env, model)
            resp = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(**config_kwargs),
            )
            text = (resp.text or "").strip()
            if not text:
                raise GeminiError("Empty response from model")
            return text if not expect_json else _extract_json(text)

        except (GeminiQuotaError, RunTimeoutError):
            raise
        except Exception as e:
            last_err = e
            s = str(e)
            s_lower = s.lower()
            print(f"  [Gemini/{tracker}] attempt {attempt}/{MAX_RETRIES}: {s[:120]}")

            if "404" in s or "not_found" in s_lower or "no longer available" in s_lower:
                for k in (KEY_K1, KEY_K2, KEY_K3):
                    _mark_model_dead(k, model)
                raise GeminiQuotaError(f"Model {model} unavailable (404)")

            if any(x in s_lower for x in ["401", "403", "api_key_invalid", "permission_denied"]):
                _rpd_exhausted.add(key_env)
                raise GeminiQuotaError(f"Auth/permission error on {key_env}")

            if "400" in s and "thinking" in s_lower and "thinking_config" in config_kwargs:
                config_kwargs.pop("thinking_config", None)
                continue

            if any(x in s for x in ["429", "RESOURCE_EXHAUSTED", "quota"]):
                wait_secs, is_rpd = _parse_retry_delay(s)
                if is_rpd or "RESOURCE_EXHAUSTED" in s:
                    _mark_model_dead(key_env, model)
                    raise GeminiQuotaError(f"RPD exhausted on {tracker}/{model} ({key_env})")
                wait_secs = min(wait_secs, _MAX_SLEEP_CAP)
                if fast_fail_503 and wait_secs > 10:
                    _set_cooldown(key_env, model, wait_secs)
                    raise GeminiError(f"RPM busy ({wait_secs:.0f}s) on {tracker}/{model} — rotating")
                print(f"  [Gemini/{tracker}] RPM hit — sleeping {wait_secs:.0f}s then retrying")
                safe_sleep(wait_secs, f"Gemini/{tracker} RPM")
                continue

            if any(x in s for x in ["503", "UNAVAILABLE", "overloaded"]):
                _set_cooldown(key_env, model, 12.0)
                if fast_fail_503 or attempt >= MAX_RETRIES:
                    raise GeminiError(f"503 UNAVAILABLE on {tracker}/{model}")
                safe_sleep(6, f"Gemini/{tracker} 503")
                continue

            if attempt < MAX_RETRIES:
                safe_sleep(2 * attempt, f"Gemini/{tracker} retry")

    raise GeminiError(f"{tracker} failed after {MAX_RETRIES} attempts: {last_err}")


def _available(key_env):
    return bool(os.environ.get(key_env, "").strip()) and key_env not in _rpd_exhausted


def _model_available(key_env, model):
    if not os.environ.get(key_env, "").strip():
        return False
    if key_env in _rpd_exhausted:
        return False
    return not _model_exhausted.get((key_env, model), False)


def all_gemini_exhausted():
    keys = [KEY_K1, KEY_K2, KEY_K3]
    configured = [k for k in keys if os.environ.get(k, "").strip()]
    if not configured:
        return True

    def _key_fully_exhausted(k):
        if k in _rpd_exhausted:
            return True
        return (_model_exhausted.get((k, MODEL_PRIMARY), False) and
                _model_exhausted.get((k, MODEL_LITE), False))

    return all(_key_fully_exhausted(k) for k in configured)


def all_keys_exhausted():
    import mistral_client as _mc
    import groq_client as _gq
    gemini_done  = all_gemini_exhausted()
    mistral_done = not _mc.available() or _mc._is_exhausted()
    groq_done    = _gq.all_groq_exhausted()
    return gemini_done and mistral_done and groq_done


# ── Unified Call Helpers ──────────────────────────────────────────────────────

def _call_gemini_unified(key_env, model, prompt, tracker, max_tokens, expect_json=False):
    return _call(model, tracker, key_env, prompt, expect_json, max_tokens, fast_fail_503=True)


def _call_mistral_unified(key_env, model, prompt, max_tokens, expect_json=False):
    import mistral_client
    if not mistral_client.available():
        raise GeminiQuotaError("Mistral is not configured or already exhausted")
    return mistral_client.generate_questions(prompt, max_tokens=max_tokens, model=model)


def _call_groq_unified(key_env, model, prompt, max_tokens, expect_json=False):
    import groq_client
    if not groq_client.is_model_available(key_env, model):
        raise GeminiQuotaError(f"Groq {key_env}/{model} unavailable or exhausted")
    if expect_json:
        system = (
            "You are an expert exam question setter. Return ONLY a valid JSON object "
            'matching {"questions": [...]}. Every option text must be distinct.'
        )
    else:
        system = "You are an expert MCQ question setter. Generate high-quality questions exactly as instructed."
    raw = groq_client._call_one(
        key_env,
        system,
        prompt,
        max_tokens=min(max_tokens, 6500),
        model=model,
        expect_json=expect_json,
    )
    if expect_json:
        return groq_client._extract_json(raw)
    return raw


def _try_key_model_unified(client_type, key_env, model, prompt, tracker_label, max_tokens, expect_json=False):
    """
    Attempt to run the prompt with a specific key and model.
    Returns (result, is_exhausted_error, is_overloaded_503).
    """
    import mistral_client
    import groq_client

    check_budget(f"UnifiedGen/{client_type}/{key_env}")

    if client_type == "gemini":
        if not _model_available(key_env, model):
            return None, True, False
    elif client_type == "groq":
        if not groq_client.is_model_available(key_env, model):
            return None, True, False
    elif client_type == "mistral":
        if not mistral_client.available():
            return None, True, False

    print(f"  [UnifiedGen] Trying {client_type}/{key_env} model={model}...")

    try:
        if client_type == "gemini":
            res = _call_gemini_unified(key_env, model, prompt, tracker_label, max_tokens, expect_json=expect_json)
        elif client_type == "mistral":
            res = _call_mistral_unified(key_env, model, prompt, max_tokens, expect_json=expect_json)
        elif client_type == "groq":
            res = _call_groq_unified(key_env, model, prompt, max_tokens, expect_json=expect_json)
        else:
            raise ValueError(f"Unknown client type: {client_type}")

        has_payload = (
            (isinstance(res, list) and len(res) >= 1)
            or (isinstance(res, dict) and bool(res))
            or (isinstance(res, str) and len(res) > 80)
        )
        if has_payload:
            print(f"  [UnifiedGen] ✅ Success with {client_type}/{key_env} model={model}")
            return res, False, False
        print(f"  [UnifiedGen] ⚠️ Success but response too short with {client_type}/{key_env}")
        return None, False, False

    except RunTimeoutError:
        raise
    except (GeminiQuotaError, mistral_client.MistralQuotaError) as e:
        print(f"  [UnifiedGen] 🛑 Quota/unavailable for {client_type}/{key_env} model={model}: {e}")
        if client_type == "gemini":
            _mark_model_dead(key_env, model)
        elif client_type == "mistral":
            mistral_client._exhausted = True
        return None, True, False

    except Exception as e:
        s = str(e)
        s_lower = s.lower()
        print(f"  [UnifiedGen] ❌ Error with {client_type}/{key_env} model={model}: {s[:150]}")
        is_503 = ("503" in s or "unavailable" in s_lower or "overloaded" in s_lower)
        is_permanent = (
            "RESOURCE_EXHAUSTED" in s
            or "quota" in s_lower
            or "tpd exhausted" in s_lower
            or "402" in s
            or "404" in s
            or "401" in s
            or "403" in s
            or "not available" in s_lower
            or "does not exist" in s_lower
            or "decommissioned" in s_lower
        )

        if is_permanent:
            if client_type == "gemini":
                _mark_model_dead(key_env, model)
            elif client_type == "groq":
                if groq_client.is_model_available(key_env, model):
                    groq_client._tpd_exhausted.add(key_env)
            elif client_type == "mistral":
                mistral_client._exhausted = True
            return None, True, False

        return None, False, is_503


# ── Public API ────────────────────────────────────────────────────────────────

def research(prompt, max_tokens=1500):
    """
    Research step — rotates starting key across calls and uses 3.5-Flash-Lite
    first so 3.8-Flash RPD is preserved for MCQ generation.
    Returns text or empty string (never raises unless RunTimeoutError).
    """
    global _research_seq
    check_budget("research")

    lite_keys = [
        ("gemini", KEY_K1, MODEL_LITE, "research_k1_lite"),
        ("gemini", KEY_K2, MODEL_LITE, "research_k2_lite"),
        ("gemini", KEY_K3, MODEL_LITE, "research_k3_lite"),
    ]
    shift = _research_seq % len(lite_keys)
    lite_rotated = lite_keys[shift:] + lite_keys[:shift]

    primary_keys = [
        ("gemini", KEY_K1, MODEL_PRIMARY, "research_k1_38"),
        ("gemini", KEY_K2, MODEL_PRIMARY, "research_k2_38"),
        ("gemini", KEY_K3, MODEL_PRIMARY, "research_k3_38"),
    ]
    primary_rotated = primary_keys[shift:] + primary_keys[:shift]
    _research_seq += 1

    attempts = lite_rotated + primary_rotated + [
        ("groq", "GROQ_API_KEY",  GROQ_GEN_PRIMARY, "research_groq1_oss"),
        ("groq", "GROQ_API_KEY2", GROQ_GEN_PRIMARY, "research_groq2_oss"),
        ("groq", "GROQ_API_KEY",  GROQ_GEN_FALLBACK, "research_groq1_qwen"),
        ("groq", "GROQ_API_KEY2", GROQ_GEN_FALLBACK, "research_groq2_qwen"),
        ("mistral", "MISTRAL_API_KEY", "mistral-small-latest", "research_mistral"),
    ]

    import mistral_client
    import groq_client

    def _can_try(client_type, key_env, model):
        if not os.environ.get(key_env, "").strip():
            return False
        if client_type == "gemini":
            return _model_available(key_env, model)
        if client_type == "groq":
            return groq_client.is_model_available(key_env, model)
        if client_type == "mistral":
            return mistral_client.available()
        return False

    for client_type, key_env, model, label in attempts:
        check_budget("research loop")
        if not _can_try(client_type, key_env, model):
            continue
        if _INTER_KEY_SLEEP > 0:
            safe_sleep(_INTER_KEY_SLEEP, "research pacing")

        res, _, _ = _try_key_model_unified(
            client_type, key_env, model, prompt, label, max_tokens
        )
        if res and len(res) > 50:
            print(f"  [Research] ✅ Success with {client_type}/{key_env} model={model}")
            return res

    print("  [Research] All keys failed — using empty context")
    return ""


def generate_questions_for_chunk(prompt, chunk_index=0, max_tokens=8192, expect_json=False):
    """
    Generate questions for ONE chunk (up to 20Q).
    Rotates Tier 1 (gemini-3.8-flash + Groq gpt-oss-120b) then
    Tier 2 (gemini-3.5-flash-lite + Groq qwen3.8-27b + Mistral), skipping keys in
    temporary 503/TPM cooldown cleanly first before retrying in a subsequent pass.
    """
    check_budget("generate_questions_for_chunk")

    tier1 = [
        ("gemini", KEY_K1, MODEL_PRIMARY, "gen_k1_38"),
        ("gemini", KEY_K2, MODEL_PRIMARY, "gen_k2_38"),
        ("gemini", KEY_K3, MODEL_PRIMARY, "gen_k3_38"),
        ("groq", "GROQ_API_KEY",  GROQ_GEN_PRIMARY, "gen_groq1_oss"),
        ("groq", "GROQ_API_KEY2", GROQ_GEN_PRIMARY, "gen_groq2_oss"),
    ]

    tier2 = [
        ("gemini", KEY_K1, MODEL_LITE, "gen_k1_lite"),
        ("gemini", KEY_K2, MODEL_LITE, "gen_k2_lite"),
        ("gemini", KEY_K3, MODEL_LITE, "gen_k3_lite"),
        ("groq", "GROQ_API_KEY",  GROQ_GEN_FALLBACK, "gen_groq1_qwen"),
        ("groq", "GROQ_API_KEY2", GROQ_GEN_FALLBACK, "gen_groq2_qwen"),
        ("mistral", "MISTRAL_API_KEY", "mistral-small-latest", "gen_mistral"),
    ]

    def is_set(key_env):
        return bool(os.environ.get(key_env, "").strip())

    t1_active = [item for item in tier1 if is_set(item[1])]
    t2_active = [item for item in tier2 if is_set(item[1])]

    if t1_active:
        shift1 = chunk_index % len(t1_active)
        t1_active = t1_active[shift1:] + t1_active[:shift1]
    if t2_active:
        shift2 = chunk_index % len(t2_active)
        t2_active = t2_active[shift2:] + t2_active[:shift2]

    attempts = t1_active + t2_active

    if not attempts:
        raise GeminiQuotaError("No generation keys are configured in the environment!")

    MAX_PASSES = 3
    last_err = "No keys available"

    for pass_idx in range(MAX_PASSES):
        check_budget(f"Generate pass {pass_idx + 1}")
        if pass_idx > 0:
            print(f"  [Generate] Pass {pass_idx + 1}/{MAX_PASSES} — retrying transient/non-exhausted keys...")

        transient_keys_available = False
        pass_503_counts = {}  # model -> count of 503 failures in this pass

        for client_type, key_env, model, label in attempts:
            check_budget(f"Generate {label}")

            if client_type == "gemini":
                if not _model_available(key_env, model):
                    continue
                if pass_idx == 0 and _in_cooldown(key_env, model):
                    transient_keys_available = True
                    continue
                if pass_503_counts.get(model, 0) >= 2:
                    # Skip remaining keys on a currently-overloaded Gemini model in this pass
                    transient_keys_available = True
                    continue
            elif client_type == "groq":
                import groq_client
                if not groq_client.is_model_available(key_env, model):
                    continue
                if pass_idx == 0 and groq_client.is_in_cooldown(key_env, model):
                    transient_keys_available = True
                    continue
            elif client_type == "mistral":
                import mistral_client
                if not mistral_client.available():
                    continue

            transient_keys_available = True

            if _INTER_KEY_SLEEP > 0:
                safe_sleep(_INTER_KEY_SLEEP, "inter-key pacing")

            res, is_exhausted, is_503 = _try_key_model_unified(
                client_type, key_env, model, prompt, label, max_tokens, expect_json=expect_json
            )

            if res:
                return res
            if is_503 and client_type == "gemini":
                pass_503_counts[model] = pass_503_counts.get(model, 0) + 1
            if not is_exhausted:
                last_err = f"Transient failure on {client_type}/{key_env}"

        if not transient_keys_available:
            print("  [Generate] All keys are permanently exhausted/unavailable. Skipping further passes.")
            break

        if pass_idx < MAX_PASSES - 1:
            wait_time = 12 if pass_idx == 0 else 20
            print(f"  [Generate] Pass {pass_idx + 1} failed. Sleeping {wait_time}s before next pass...")
            safe_sleep(wait_time, "between generation passes")

    if all_keys_exhausted():
        raise GeminiQuotaError("All 6 generation keys are fully exhausted (daily limits hit).")
    raise GeminiError(f"All keys/models failed in this run. Last error: {last_err}")


def structure_with_flash(prompt, max_tokens=8192):
    """
    Fallback JSON structurer — tries gemini-3.5-flash-lite first (high RPM/RPD),
    then gemini-3.8-flash.
    """
    check_budget("structure_with_flash")
    attempts = [
        ("struct_k1_lite", KEY_K1, MODEL_LITE),
        ("struct_k2_lite", KEY_K2, MODEL_LITE),
        ("struct_k3_lite", KEY_K3, MODEL_LITE),
        ("struct_k1_38",   KEY_K1, MODEL_PRIMARY),
        ("struct_k2_38",   KEY_K2, MODEL_PRIMARY),
        ("struct_k3_38",   KEY_K3, MODEL_PRIMARY),
    ]
    for tracker, key_env, model in attempts:
        check_budget(f"StructureFlash/{tracker}")
        if not _model_available(key_env, model):
            continue
        try:
            result = _call(model, tracker, key_env, prompt, True, max_tokens)
            if isinstance(result, list):
                result = [x for x in result if isinstance(x, dict)]
            if result:
                print(f"  [StructureFlash] ✅ {tracker} ({model})")
                return result
        except RunTimeoutError:
            raise
        except Exception as e:
            print(f"  [StructureFlash] {tracker} failed ({e}) — trying next")

    raise GeminiError("Flash structuring failed on all keys (3.5-Flash-Lite + 3.8-Flash)")


def generate_material_content(system_prompt, user_prompt, expect_json=False, max_tokens=4096):
    """
    Unified multi-provider text/JSON generator for Notes, Formulas, and Study Resources.
    Rotates across free daily Gemini keys + Groq before falling back to Mistral (monthly quota).
    """
    global _research_seq
    check_budget("generate_material_content")
    import groq_client
    import mistral_client

    lite_keys = [
        ("gemini", KEY_K1, MODEL_LITE, "mat_k1_lite"),
        ("gemini", KEY_K2, MODEL_LITE, "mat_k2_lite"),
        ("gemini", KEY_K3, MODEL_LITE, "mat_k3_lite"),
    ]
    shift = _research_seq % len(lite_keys)
    _research_seq += 1

    attempts = (
        lite_keys[shift:] + lite_keys[:shift]
        + [
            ("groq", "GROQ_API_KEY",  GROQ_GEN_PRIMARY,  "mat_groq1_oss"),
            ("groq", "GROQ_API_KEY2", GROQ_GEN_PRIMARY,  "mat_groq2_oss"),
            ("groq", "GROQ_API_KEY",  GROQ_GEN_FALLBACK, "mat_groq1_qwen"),
            ("groq", "GROQ_API_KEY2", GROQ_GEN_FALLBACK, "mat_groq2_qwen"),
            ("gemini", KEY_K1, MODEL_PRIMARY, "mat_k1_38"),
            ("gemini", KEY_K2, MODEL_PRIMARY, "mat_k2_38"),
            ("gemini", KEY_K3, MODEL_PRIMARY, "mat_k3_38"),
            ("mistral", "MISTRAL_API_KEY", "mistral-small-latest", "mat_mistral"),
        ]
    )

    combined_prompt = f"{system_prompt}\n\n{user_prompt}".strip()
    for client_type, key_env, model, label in attempts:
        check_budget(f"material/{label}")
        if not os.environ.get(key_env, "").strip():
            continue
        try:
            if client_type == "gemini":
                if not _model_available(key_env, model):
                    continue
                res = _call(model, label, key_env, combined_prompt, expect_json, max_tokens)
                if res:
                    print(f"  [MaterialGen] ✅ {label} ({model})")
                    return res
            elif client_type == "groq":
                if not groq_client.is_model_available(key_env, model):
                    continue
                text = groq_client._call_one(
                    key_env, system_prompt, user_prompt,
                    max_tokens=min(max_tokens, 6000), model=model, expect_json=expect_json
                )
                res = groq_client._extract_json(text) if expect_json else text
                if res:
                    print(f"  [MaterialGen] ✅ {label} ({model})")
                    return res
            elif client_type == "mistral":
                if not mistral_client.available():
                    continue
                res = mistral_client._call(
                    system_prompt, user_prompt, expect_json=expect_json, max_tokens=max_tokens, model=model
                )
                if res:
                    print(f"  [MaterialGen] ✅ {label} ({model})")
                    return res
        except RunTimeoutError:
            raise
        except (GeminiQuotaError, mistral_client.MistralQuotaError) as e:
            print(f"  [MaterialGen] {label} quota/unavailable: {str(e)[:100]}")
        except Exception as e:
            print(f"  [MaterialGen] {label} failed: {str(e)[:100]}")

    if all_keys_exhausted():
        raise GeminiQuotaError("All keys exhausted during material generation")
    raise GeminiError("Material generation failed across all available providers")
