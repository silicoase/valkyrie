import subprocess
import sys
import tomllib
from pathlib import Path

FLOOR = (0, 163, 2)


def main() -> int:
    failed = 0
    for path in subprocess.check_output(["git", "ls-files", "*uv.lock"], text=True).split():
        for package in tomllib.loads(Path(path).read_text())["package"]:
            if package["name"] == "fastapi" and tuple(map(int, package["version"].split("."))) < FLOOR:
                print(f"{path}: fastapi {package['version']} is below {'.'.join(map(str, FLOOR))}")
                failed = 1
    return failed


if __name__ == "__main__":
    sys.exit(main())
