#!/usr/bin/env python3
"""Run the offline regression scripts in isolated processes, without live credentials."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRET_KEYS = {"DATABASE_URL", "REDIS_URL", "BOT_TOKEN", "WEBHOOK_URL", "WEBHOOK_SECRET",
               "GOOGLE_SERVICE_ACCOUNT_JSON", "ADMIN_IDS", "GROQ_API_KEY", "LLM_API_KEY",
               "OPENAI_API_KEY", "SENTRY_DSN", "GOOGLE_APPLICATION_CREDENTIALS"}
KEY_PREFIXES = ("LLM_", "GROQ_", "OPENAI_", "DEEPSEEK_", "OPENROUTER_")

def main() -> int:
    scripts = sorted((ROOT / "scripts").glob("test_*.py"))
    if not scripts:
        print("No regression scripts found", file=sys.stderr)
        return 2
    passed, failed, skipped_checks = 0, [], 0
    base = {k: v for k, v in os.environ.items()
            if k not in SECRET_KEYS and not k.startswith(KEY_PREFIXES)}
    base.update({key: "" for key in SECRET_KEYS})
    base.update({"GOOGLE_ENABLED": "false", "PYTHONDONTWRITEBYTECODE": "1",
                 "PYTHON_DOTENV_DISABLED": "1", "KNOWLEDGE_PATH": str(ROOT / "knowledge.md")})
    for script in scripts:
        with tempfile.TemporaryDirectory(prefix="nlbot-test-") as work:
            env = dict(base, DATABASE_PATH=str(Path(work) / "test.sqlite3"))
            try:
                result = subprocess.run([sys.executable, str(script)], cwd=ROOT, env=env,
                                        capture_output=True, text=True, timeout=60)
                output = result.stdout + result.stderr
                skips = len(re.findall(r"(?im)^\s*SKIP\b", output))
                skipped_checks += skips
                if result.returncode:
                    failed.append(script.name)
                    print(f"FAIL {script.name}\n{output}", flush=True)
                else:
                    passed += 1
                    print(f"PASS {script.name}" + (f" ({skips} integration checks skipped)" if skips else ""), flush=True)
            except subprocess.TimeoutExpired:
                failed.append(script.name)
                print(f"FAIL {script.name} (60s timeout)", flush=True)
    print(f"\n{passed}/{len(scripts)} scripts passed; {skipped_checks} reported integration checks skipped.")
    if failed:
        print("Failed:", ", ".join(failed), file=sys.stderr)
    return int(bool(failed))

if __name__ == "__main__":
    raise SystemExit(main())
