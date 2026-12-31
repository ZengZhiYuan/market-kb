"""Generate only the reviewed ACK artifacts for the tag verified by Jenkins."""
import argparse
import re
from pathlib import Path


SOURCE = Path(__file__).resolve().parent
FILES = {
    "00-employee-dws-pvc.yaml": 0,
    "00-dws-check.yaml": 1,
    "01-rds-check.yaml": 1,
    "02-rds-migrate.yaml": 1,
    "03-runtime-grants.sql": 0,
    "scai-market-kb.yaml": 3,
    "README.md": 0,
}


def render(tag: str, build: str, output: Path) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", tag) or not re.fullmatch(r"[0-9]{1,15}", build):
        raise ValueError("Invalid image tag or build number")
    files = {}
    for name, count in FILES.items():
        text = (SOURCE / name).read_text(encoding="utf-8")
        if name.endswith(".yaml"):
            images = re.findall(r"^\s*image:\s*(\S+)", text, re.MULTILINE)
            if len(images) != count or any(not image.endswith("/scai-ai/scai-market-kb:__KB_TAG__") for image in images):
                raise ValueError(f"Unexpected image references in {name}")
            if "kind: Job" in text and text.count("__KB_BUILD__") != 1:
                raise ValueError(f"Expected one Job name in {name}")
        files[name] = text.replace("__KB_BUILD__", build).replace("__KB_TAG__", tag)
    output.mkdir(parents=True, exist_ok=False)
    for name, content in files.items():
        (output / name).write_text(content, encoding="utf-8", newline="\n")
    print(f"ACK release {tag}, build {build}, output {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("build")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    render(args.tag, args.build, args.output)
