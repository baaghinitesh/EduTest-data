"""
Shared Cloudflare D1 REST Client for EduTest-data GitHub Actions Automation.
Uses parameterized queries against Account #3 D1 shards via CLOUDFLARE_D1_ACCOUNT_ID + CLOUDFLARE_D1_API_TOKEN.
"""
import os
import json
import time
import urllib.request
import urllib.error
from typing import Any, Dict, List, Optional


D1_ENV_MAP = {
    "pg_core_hub": "CLOUDFLARE_D1_CORE_HUB_DB_ID",
    "pg_tests_and_materials": "CLOUDFLARE_D1_TESTS_MATERIALS_DB_ID",
    "pg_questions_school_1": "CLOUDFLARE_D1_Q_SCHOOL_1_DB_ID",
    "pg_questions_school_2": "CLOUDFLARE_D1_Q_SCHOOL_2_DB_ID",
    "pg_questions_comp_stem": "CLOUDFLARE_D1_Q_COMP_STEM_DB_ID",
    "pg_questions_comp_govt": "CLOUDFLARE_D1_Q_COMP_GOVT_DB_ID",
}

QUESTION_SHARDS = [
    "pg_questions_school_1",
    "pg_questions_school_2",
    "pg_questions_comp_stem",
    "pg_questions_comp_govt",
]


def is_d1_configured() -> bool:
    return bool(
        os.environ.get("CLOUDFLARE_D1_ACCOUNT_ID")
        and os.environ.get("CLOUDFLARE_D1_API_TOKEN")
        and os.environ.get("CLOUDFLARE_D1_CORE_HUB_DB_ID")
    )


def query_d1(shard_name: str, sql: str, params: Optional[List[Any]] = None, retries: int = 2) -> List[Dict[str, Any]]:
    account_id = os.environ.get("CLOUDFLARE_D1_ACCOUNT_ID", "").strip()
    token = os.environ.get("CLOUDFLARE_D1_API_TOKEN", "").strip()
    env_var = D1_ENV_MAP.get(shard_name)
    db_id = os.environ.get(env_var, "").strip() if env_var else ""

    if not account_id or not token or not db_id:
        raise RuntimeError(f"Missing D1 credentials or database ID for shard '{shard_name}'")

    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/d1/database/{db_id}/query"
    body = json.dumps({"sql": sql, "params": params or []}).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if not data.get("success"):
                    raise RuntimeError(f"D1 query error: {data.get('errors')}")
                res_list = data.get("result") or []
                return res_list[0].get("results", []) if res_list else []
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
            if attempt >= retries:
                raise RuntimeError(f"D1 request failed on {shard_name}: {exc}") from exc
            time.sleep(1.5 * (attempt + 1))

    return []
