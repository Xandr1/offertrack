import re
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]


def read(relative_path: str) -> str:
    return (REPO_ROOT / relative_path).read_text(encoding="utf-8")


def resource_block(terraform: str, resource_type: str, name: str, keyword: str = "resource") -> str:
    declaration = (
        rf'{keyword} "{re.escape(resource_type)}" "{re.escape(name)}"'
        if keyword == "resource"
        else rf'{keyword} "{re.escape(resource_type)}"'
    )
    start_match = re.search(
        rf'^{declaration} \{{$',
        terraform,
        flags=re.MULTILINE,
    )
    if start_match is None:
        raise AssertionError(f"Terraform {keyword} {resource_type}.{name} is missing")

    depth = 0
    start = start_match.start()
    for index in range(start_match.end() - 1, len(terraform)):
        if terraform[index] == "{":
            depth += 1
        elif terraform[index] == "}":
            depth -= 1
            if depth == 0:
                return terraform[start : index + 1]
    raise AssertionError(f"Terraform resource {resource_type}.{name} is unbalanced")


def assignment_block(terraform: str, name: str) -> str:
    start_match = re.search(rf"^  {re.escape(name)} = \{{$", terraform, flags=re.MULTILINE)
    if start_match is None:
        raise AssertionError(f"Terraform local {name} is missing")

    depth = 0
    start = start_match.start()
    for index in range(start_match.end() - 1, len(terraform)):
        if terraform[index] == "{":
            depth += 1
        elif terraform[index] == "}":
            depth -= 1
            if depth == 0:
                return terraform[start : index + 1]
    raise AssertionError(f"Terraform local {name} is unbalanced")
