"""Build bharat-clock-lambda-v2.zip cleanly after running the full test suite."""
import hashlib
import importlib.util
import os
import subprocess
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ZIP_NAME = "bharat-clock-lambda-v2.zip"
ZIP_PATH = os.path.join(ROOT, ZIP_NAME)
FILES = ("lambda_function.py", "rules.json", "index.html")


def pick_python():
    """Use current Python if pytest & moto are installed; otherwise fall back to .venv."""
    if importlib.util.find_spec("pytest") and importlib.util.find_spec("moto"):
        return sys.executable
    for rel in (os.path.join(".venv", "Scripts", "python.exe"), os.path.join(".venv", "bin", "python")):
        cand = os.path.join(ROOT, rel)
        if os.path.isfile(cand):
            return cand
    return sys.executable


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def run_tests(py):
    print(f"Running pytest via: {py}")
    proc = subprocess.run([py, "-m", "pytest", "-q"], cwd=ROOT)
    if proc.returncode != 0:
        print("ERROR: Tests failed. Aborting zip build.", file=sys.stderr)
        sys.exit(proc.returncode)


def build_zip():
    for name in FILES:
        path = os.path.join(ROOT, name)
        if not os.path.isfile(path):
            print(f"ERROR: Missing required file: {path}", file=sys.stderr)
            sys.exit(1)

    if os.path.exists(ZIP_PATH):
        os.remove(ZIP_PATH)

    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in FILES:
            zf.write(os.path.join(ROOT, name), arcname=name)

    with zipfile.ZipFile(ZIP_PATH, "r") as zf:
        names = zf.namelist()
        if names != list(FILES):
            print(f"ERROR: Unexpected zip contents: {names}", file=sys.stderr)
            sys.exit(1)
        print(f"\nVerified {ZIP_NAME} (no parent folder):")
        for info in zf.infolist():
            data = zf.read(info.filename)
            print(
                f"  - {info.filename:20s}  raw={info.file_size:6d} B  "
                f"compressed={info.compress_size:6d} B  sha256={sha256_bytes(data)}"
            )

    with open(ZIP_PATH, "rb") as f:
        zip_data = f.read()
    print(f"\nArchive: {ZIP_PATH}")
    print(f"Total size: {len(zip_data)} bytes ({len(zip_data) / 1024:.2f} KiB)")
    print(f"Archive SHA-256: {sha256_bytes(zip_data)}")


def main():
    py = pick_python()
    run_tests(py)
    build_zip()


if __name__ == "__main__":
    main()
