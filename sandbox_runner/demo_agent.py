import os
import subprocess
from pathlib import Path


def main():
    prompt = os.environ["SANDBOX_TASK"].strip()
    print("Demo agent: recording the task in AGENT_NOTES.md.")
    path = Path("AGENT_NOTES.md")
    if path.is_symlink():
        raise RuntimeError("Refusing to write task notes through a symlink.")
    with path.open("a", encoding="utf-8") as notes:
        notes.write("\n## Sandbox task\n\n" + prompt + "\n")

    if list(Path(".").glob("test*.py")) or Path("tests").is_dir():
        args = ["python", "-m", "unittest", "discover"]
        if Path("tests").is_dir():
            args.extend(["-s", "tests"])
        print("Demo agent: running unittest discovery.")
        subprocess.run(args, check=True)
    else:
        print("Demo agent: no Python unittest layout found.")
    print("Demo agent: change ready.")


if __name__ == "__main__":
    main()
