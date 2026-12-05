from pathlib import Path
import os
import runpy
import site
import sys

REPO = str(Path(__file__).resolve().parents[4])
SITE = os.path.join(REPO, ".venv", "Lib", "site-packages")
SCRIPTS = os.path.join(REPO, ".venv", "Scripts")
BACKEND = os.path.join(REPO, "backend")

args = sys.argv[1:]
while args and "=" in args[0] and not args[0].startswith("-"):
    env_key, env_val = args.pop(0).split("=", 1)
    if env_key.isidentifier():
        os.environ[env_key] = env_val
    else:
        break

if not args:
    sys.stderr.write(
        "用法: python runvenv.py [KEY=VAL ...] <模块名或.py脚本路径> [参数...]\n"
    )
    sys.exit(2)

site.addsitedir(SITE)
os.environ["PATH"] = SCRIPTS + os.pathsep + os.environ.get("PATH", "")
os.environ["PYTHONPATH"] = BACKEND + os.pathsep + SITE
os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("MIGRATION_DATABASE_USER", "agent_migrator")
os.environ.setdefault("CONVERSATION_SUMMARY_MODE", "off")
os.environ.setdefault("CONVERSATION_STATE_MODE", "off")
sys.path.insert(0, BACKEND)

target = args[0]
is_script_path = target.endswith(".py") or ("/" in target) or ("\\" in target)
if is_script_path:
    candidate = Path(target)
    if not candidate.is_absolute() and not candidate.exists():
        repo_candidate = Path(REPO) / candidate
        if repo_candidate.exists():
            candidate = repo_candidate
    if not candidate.exists():
        sys.stderr.write(f"找不到脚本文件: {target}\n")
        sys.exit(2)
    resolved = str(candidate.resolve())
    sys.path.insert(0, str(candidate.resolve().parent))
    sys.argv = [resolved, *args[1:]]
    runpy.run_path(resolved, run_name="__main__")
else:
    sys.argv = args
    runpy.run_module(target, run_name="__main__", alter_sys=True)

