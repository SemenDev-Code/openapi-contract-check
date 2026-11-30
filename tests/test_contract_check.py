import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


def run_check(before, after):
    return subprocess.run(
        [sys.executable, str(ROOT / "contract_check.py"), str(before), str(after)],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


def document(paths, **extra):
    return {
        "openapi": "3.1.0",
        "info": {"title": "Test API", "version": "1.0.0"},
        "paths": paths,
        **extra,
    }


def parameter(name="limit", location="query", required=False):
    return {"name": name, "in": location, "required": required, "schema": {"type": "string"}}


def operation(**extra):
    return {"responses": {"200": {"description": "OK"}}, **extra}


class ContractCheckTests(unittest.TestCase):
    def compare(self, before, after):
        with tempfile.TemporaryDirectory() as temp:
            before_file = Path(temp) / "before.json"
            after_file = Path(temp) / "after.json"
            before_file.write_text(json.dumps(before), encoding="utf-8")
            after_file.write_text(json.dumps(after), encoding="utf-8")
            return run_check(before_file, after_file)

    def test_unchanged_and_additive_examples_exit_zero(self):
        before = EXAMPLES / "before.json"
        for after in (before, EXAMPLES / "additive.json"):
            with self.subTest(after=after.name):
                result = run_check(before, after)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "No breaking changes found by the configured checks.\n")
                self.assertEqual(result.stderr, "")

    def test_breaking_example_reports_all_rules_in_stable_order(self):
        result = run_check(EXAMPLES / "before.json", EXAMPLES / "breaking.json")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                'PARAMETER_NOW_REQUIRED GET /shipments [query "warehouse"]',
                "REQUEST_BODY_NOW_REQUIRED POST /shipments",
                "SUCCESS_RESPONSE_REMOVED POST /shipments [202]",
                "OPERATION_REMOVED DELETE /shipments/{shipmentId}",
            ],
        )
        self.assertEqual(result.stderr, "")

    def test_operation_override_and_parameter_location_determine_requiredness(self):
        before = document({"/orders": {
            "parameters": [parameter(required=True), parameter(location="header", required=True)],
            "get": operation(parameters=[parameter()]),
            "post": operation(),
        }})
        after = document({"/orders": {
            "parameters": [parameter(required=True), parameter(location="header", required=True)],
            "get": operation(),
            "post": operation(parameters=[parameter()]),
        }})
        result = self.compare(before, after)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, 'PARAMETER_NOW_REQUIRED GET /orders [query "limit"]\n')

    def test_path_and_parameter_refs_use_local_json_pointers(self):
        paths = {"/orders": {"$ref": "#/components/pathItems/Orders"}}
        components = {
            "pathItems": {"Orders": {"get": operation(parameters=[{"$ref": "#/x-refs/0"}])}},
            "parameters": {"Limit": parameter(required=True)},
        }
        after = document(paths, components=components, **{
            "x-refs": [{"$ref": "#/x-params/limit~1%20items~0"}],
            "x-params": {"limit/ items~": {"$ref": "#/components/parameters/Limit"}},
        })
        result = self.compare(document({"/orders": {"get": operation()}}), after)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, 'PARAMETER_NOW_REQUIRED GET /orders [query "limit"]\n')

    def test_newly_required_body_can_be_a_local_reference(self):
        result = self.compare(
            document({"/orders": {"post": operation()}}),
            document(
                {"/orders": {"post": operation(requestBody={"$ref": "#/components/requestBodies/Order"})}},
                components={"requestBodies": {"Order": {"required": True, "content": {"application/json": {}}}}},
            ),
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "REQUEST_BODY_NOW_REQUIRED POST /orders\n")

    def test_reserved_request_headers_are_ignored_by_openapi(self):
        before = document({"/orders": {"get": operation()}})
        after = document({"/orders": {"get": operation(parameters=[
            parameter(name, "header", required=True)
            for name in ("Accept", "content-Type", "Authorization")
        ])}})
        result = self.compare(before, after)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_wildcard_and_default_do_not_preserve_an_explicit_response_contract(self):
        before = document({"/orders": {"get": operation(responses={
            "200": {"description": "OK"},
            "299": {"description": "Last successful code"},
            "2XX": {"description": "Success"},
            "404": {"description": "Missing"},
        })}})
        after = document({"/orders": {"get": operation(responses={
            "200": {"description": "OK"},
            "2XX": {"description": "Success"},
            "default": {"description": "Other"},
        })}})
        result = self.compare(before, after)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "SUCCESS_RESPONSE_REMOVED GET /orders [299]\n")

    def test_unusable_refs_exit_two_with_context(self):
        for ref, message in (
            ("https://example.org/order.json", "same-document JSON Pointer"),
            ("other.json#/Order", "same-document JSON Pointer"),
            ("#/missing", "unresolved"),
            ("#/x-parameters/Bad", "cyclic"),
        ):
            with self.subTest(ref=ref):
                after = document(
                    {"/orders": {"get": operation(parameters=[{"$ref": ref}])}},
                    **{"x-parameters": {"Bad": {"$ref": "#/x-parameters/Bad"}}},
                )
                result = self.compare(document({}), after)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("after.json", result.stderr)
                self.assertIn("GET /orders parameters[0]", result.stderr)
                self.assertIn(message, result.stderr)

    def test_path_ref_with_inline_operation_exits_two(self):
        after = document(
            {"/orders": {"$ref": "#/components/pathItems/Orders", "get": operation()}},
            components={"pathItems": {"Orders": {"get": operation()}}},
        )
        result = self.compare(document({}), after)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("inline fields", result.stderr)
        self.assertIn("/orders", result.stderr)

    def test_invalid_shapes_exit_two(self):
        for after, message in (
            (document([], openapi="3.0.3"), "3.1.x"),
            (document([]), "paths"),
            (document({"/orders": {"$ref": "#"}}), "Path Item"),
            (document({"/orders": {"get": operation(parameters=[parameter(required="yes")])}}), "boolean"),
            (document({"/orders": {"get": operation(parameters=[parameter(), parameter()])}}), "duplicate parameter"),
            (document({"/orders": {"get": operation(responses={"2O0": {}})}}), "response code"),
        ):
            with self.subTest(message=message):
                result = self.compare(document({}), after)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(message, result.stderr)

    def test_bad_json_exits_two(self):
        with tempfile.TemporaryDirectory() as temp:
            after = Path(temp) / "bad.json"
            for contents, message in (
                ("{", "invalid JSON"),
                ('{"paths": {}, "paths": {}}', "duplicate JSON key"),
                ('{"paths": NaN}', "invalid JSON value"),
            ):
                with self.subTest(contents=contents):
                    after.write_text(contents, encoding="utf-8")
                    result = run_check(EXAMPLES / "before.json", after)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("bad.json", result.stderr)
                    self.assertIn(message, result.stderr)

    def test_missing_file_exits_two(self):
        result = run_check(EXAMPLES / "before.json", EXAMPLES / "missing.json")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("missing.json", result.stderr)


if __name__ == "__main__":
    unittest.main()
