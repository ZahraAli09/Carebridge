"""Copy consultations saved as local files (data/cases/*.json) into Supabase.

Use it when cases were saved on your computer because Supabase was paused or unreachable.
Each case is uploaded with its form answers, chat messages and doctor review (if any),
keeping its original dates. Running it twice is safe: it updates rather than duplicates.

    python upload_local_cases.py            # show what would be uploaded (changes nothing)
    python upload_local_cases.py --upload   # upload
"""
import argparse
import json
import sys
from pathlib import Path

import config
import storage


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--upload", action="store_true", help="actually upload (otherwise just list)")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # Windows consoles
    files = sorted(Path(config.CASES_DIR).glob("*.json"))
    if not files:
        print(f"No local cases found in {config.CASES_DIR}")
        return
    if not (config.SUPABASE_URL and config.SUPABASE_KEY):
        raise SystemExit("Set SUPABASE_URL and SUPABASE_KEY in .env first.")

    cases = []
    for f in files:
        try:
            cases.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError) as e:
            print(f"  ✗ skipped {f.name}: {e}")
    print(f"Found {len(cases)} local case(s) in {config.CASES_DIR}:")
    for c in cases:
        p = c.get("profile") or {}
        print(f"  - {c['case_id']}  {c.get('status', '?'):<15} {p.get('chief_complaint') or '(no complaint)'}"
              f"  [{len(c.get('transcript') or [])} messages]  {c.get('created_at', '')[:16]}")
    if not args.upload:
        print("\nNothing uploaded. Run again with --upload to copy these into Supabase.")
        return

    config.STORAGE_BACKEND = "supabase"
    ok = 0
    for c in cases:
        c.setdefault("created_at", storage.now())
        c.setdefault("updated_at", c["created_at"])          # keep the original dates
        try:
            storage._upsert_case(c)
            storage._save_details(c)
            msgs = c.get("transcript") or []
            if storage.save_messages(c["case_id"], msgs, 0) != len(msgs):
                raise RuntimeError("messages were not saved")
            if not storage.load_case(c["case_id"]):
                raise RuntimeError("not found in Supabase after upload")
            ok += 1
            print(f"  ✓ {c['case_id']} uploaded")
        except Exception as e:
            print(f"  ✗ {c['case_id']} failed: {type(e).__name__}: {str(e)[:200]}")
    print(f"\nUploaded {ok} of {len(cases)}. Your local files were not changed.")
    if ok == len(cases):
        print("Check them in the doctor console or Supabase's Table Editor. After that you can delete the "
              f"{config.CASES_DIR} folder; the cases are safe in Supabase.")


if __name__ == "__main__":
    main()