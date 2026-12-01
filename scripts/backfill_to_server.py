"""
backfill_to_server.py — Publish existing CDN JSON tests, notes, formulas, and resources to MongoDB.
Used by .github/workflows/generate-content.yml when backfill=true.
"""
import os
import sys
import json
import glob

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import publish_to_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    if not publish_to_server._configured():
        print("ERROR: EDUTEST_ADMIN_EMAIL / EDUTEST_ADMIN_PASSWORD not set.")
        sys.exit(1)

    test_files = sorted(glob.glob(os.path.join(ROOT, "data", "admin", "*", "tests", "*.json")))
    mat_files = []
    for folder in ("notes", "formulas", "resources"):
        mat_files.extend(sorted(glob.glob(os.path.join(ROOT, "data", "admin", "*", folder, "*.json"))))

    print(f"Found {len(test_files)} test(s) and {len(mat_files)} material(s) to backfill.")

    ok_mat = 0
    for fp in mat_files:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            rel = os.path.relpath(fp, ROOT).replace("\\", "/")
            if publish_to_server.publish_material(data, rel):
                ok_mat += 1
        except Exception as e:
            print(f"  [Backfill] Material error {fp}: {e}")

    ok_test = 0
    for fp in test_files:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            rel = os.path.relpath(fp, ROOT).replace("\\", "/")
            if publish_to_server.publish_test(data, rel):
                ok_test += 1
        except Exception as e:
            print(f"  [Backfill] Test error {fp}: {e}")

    print(f"Backfill complete: {ok_mat}/{len(mat_files)} materials, {ok_test}/{len(test_files)} tests.")


if __name__ == "__main__":
    main()
