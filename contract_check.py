import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote


HTTP_METHODS = ("delete", "get", "head", "options", "patch", "post", "put", "trace")
PATH_ITEM_FIELDS = {*HTTP_METHODS, "description", "summary", "servers", "parameters"}
PARAMETER_LOCATIONS = ("path", "query", "header", "cookie")
RESERVED_HEADERS = {"accept", "authorization", "content-type"}
REF_ANNOTATIONS = {"$ref", "summary", "description"}

type JSONObject = dict[str, Any]
type Parameter = tuple[str, str]
type Route = tuple[str, str]


class InputError(ValueError):
    pass


@dataclass(frozen=True)
class Operation:
    required_parameters: frozenset[Parameter]
    body_required: bool
    success_codes: frozenset[str]


def json_object(pairs: list[tuple[str, Any]]) -> JSONObject:
    result = {}
    for key, value in pairs:
        if key in result:
            raise InputError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def invalid_constant(value: str) -> None:
    raise InputError(f"invalid JSON value {value}")


def as_object(value: Any, context: str) -> JSONObject:
    if not isinstance(value, dict):
        raise InputError(f"{context} must be an object")
    return value


def pointer_value(document: JSONObject, ref: str) -> Any:
    if re.search(r"%(?![0-9A-Fa-f]{2})", ref):
        raise ValueError("invalid percent escape")
    pointer = unquote(ref[1:], errors="strict")
    if not pointer:
        return document
    if not pointer.startswith("/") or re.search(r"~(?![01])", pointer):
        raise ValueError("invalid JSON Pointer")

    value = document
    for segment in pointer[1:].split("/"):
        key = segment.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            value = value[key]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", key):
            value = value[int(key)]
        else:
            raise ValueError("missing pointer segment")
    return value


def resolve_object(document: JSONObject, value: Any, context: str) -> JSONObject:
    item = as_object(value, context)
    visited = set()
    while "$ref" in item:
        if item.keys() - REF_ANNOTATIONS:
            raise InputError(f"{context} combines $ref with unsupported inline fields")
        ref = item["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#"):
            raise InputError(f"{context} requires a same-document JSON Pointer, got {ref!r}")
        if ref in visited:
            raise InputError(f"{context} has a cyclic reference {ref!r}")
        visited.add(ref)
        try:
            target = pointer_value(document, ref)
        except (KeyError, IndexError, ValueError) as error:
            raise InputError(f"{context} has an unresolved or invalid reference {ref!r}") from error
        item = as_object(target, f"{context} reference {ref!r}")
    return item


def required_flag(item: JSONObject, context: str) -> bool:
    required = item.get("required", False)
    if not isinstance(required, bool):
        raise InputError(f"{context}.required must be a boolean")
    return required


def parameters_at(document: JSONObject, owner: JSONObject, context: str) -> dict[Parameter, bool]:
    parameters = owner.get("parameters", [])
    if not isinstance(parameters, list):
        raise InputError(f"{context} parameters must be an array")

    result = {}
    for index, value in enumerate(parameters):
        parameter_context = f"{context} parameters[{index}]"
        parameter = resolve_object(document, value, parameter_context)
        location, name = parameter.get("in"), parameter.get("name")
        if location not in PARAMETER_LOCATIONS or not isinstance(name, str) or not name:
            raise InputError(f"{parameter_context} needs a valid location and a nonempty name")
        key = (location, name)
        if key in result:
            raise InputError(f"{parameter_context} is a duplicate parameter ({location}, {name!r})")
        required = required_flag(parameter, parameter_context)
        if location == "path" and not required:
            raise InputError(f"{parameter_context} is a path parameter and must be required")
        result[key] = required and not (location == "header" and name.lower() in RESERVED_HEADERS)
    return result


def explicit_success_codes(operation: JSONObject, context: str) -> frozenset[str]:
    responses = as_object(operation.get("responses", {}), f"{context} responses")
    for code in responses:
        if code != "default" and not code.startswith("x-") and not re.fullmatch(
            r"[1-5](?:[0-9]{2}|XX)", code
        ):
            raise InputError(f"{context} has an invalid response code {code!r}")
    return frozenset(code for code in responses if re.fullmatch(r"2[0-9]{2}", code))


def operations_in(document: JSONObject) -> dict[Route, Operation]:
    version = document.get("openapi")
    if not isinstance(version, str) or not re.fullmatch(r"3\.1\.[0-9]+", version):
        raise InputError("expected an OpenAPI 3.1.x document")
    paths = as_object(document.get("paths"), "paths")

    operations = {}
    for path, value in sorted(paths.items()):
        if path.startswith("x-"):
            continue
        if not path.startswith("/"):
            raise InputError(f"paths entry {path!r} must start with '/'")
        path_item = resolve_object(document, value, f"path {path}")
        for field in path_item:
            if field not in PATH_ITEM_FIELDS and not field.startswith("x-"):
                raise InputError(f"{path} Path Item has an unsupported field {field!r}")
        inherited = parameters_at(document, path_item, f"path {path}")
        for method in HTTP_METHODS:
            if method not in path_item:
                continue
            context = f"{method.upper()} {path}"
            operation = as_object(path_item[method], context)
            if "$ref" in operation:
                raise InputError(f"{context} uses an unsupported operation-level $ref")
            effective = inherited | parameters_at(document, operation, context)
            body_required = False
            if "requestBody" in operation:
                body_context = f"{context} requestBody"
                body = resolve_object(document, operation["requestBody"], body_context)
                as_object(body.get("content"), f"{body_context}.content")
                body_required = required_flag(body, body_context)
            operations[path, method] = Operation(
                required_parameters=frozenset(key for key, required in effective.items() if required),
                body_required=body_required,
                success_codes=explicit_success_codes(operation, context),
            )
    return operations


def read_contract(path: Path) -> dict[Route, Operation]:
    try:
        raw = path.read_text(encoding="utf-8-sig")
        document = json.loads(raw, object_pairs_hook=json_object, parse_constant=invalid_constant)
        return operations_in(as_object(document, "document"))
    except json.JSONDecodeError as error:
        raise InputError(f"{path}: invalid JSON: {error}") from error
    except (OSError, ValueError, RecursionError) as error:
        raise InputError(f"{path}: {error}") from error


def breaking_changes(before: dict[Route, Operation], after: dict[Route, Operation]) -> list[str]:
    findings = []
    for (path, method), previous in sorted(before.items()):
        current = after.get((path, method))
        route = f"{method.upper()} {path}"
        if current is None:
            findings.append(f"OPERATION_REMOVED {route}")
            continue

        for location, name in sorted(current.required_parameters - previous.required_parameters):
            findings.append(f"PARAMETER_NOW_REQUIRED {route} [{location} {json.dumps(name)}]")
        if current.body_required and not previous.body_required:
            findings.append(f"REQUEST_BODY_NOW_REQUIRED {route}")
        for code in sorted(previous.success_codes - current.success_codes):
            findings.append(f"SUCCESS_RESPONSE_REMOVED {route} [{code}]")
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="Check an OpenAPI 3.1 JSON contract for breaking changes.")
    parser.add_argument("before", type=Path, help="baseline description")
    parser.add_argument("after", type=Path, help="candidate description")
    args = parser.parse_args()
    try:
        findings = breaking_changes(read_contract(args.before), read_contract(args.after))
    except InputError as error:
        print(f"Input error: {error}", file=sys.stderr)
        return 2

    if findings:
        print("\n".join(findings))
        return 1
    print("No breaking changes found by the configured checks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
