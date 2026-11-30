# OpenAPI Contract Check

Catch a short list of API contract changes before a client discovers them. The command compares two OpenAPI 3.1 JSON documents and names the affected method and route.

## Try the fixtures

Requires Python 3.12 or later and uses the standard library.

```sh
python contract_check.py examples/before.json examples/additive.json
python contract_check.py examples/before.json examples/breaking.json
```

The additive fixture passes. The second command exits with status `1`. For example, `GET /shipments` now requires the `warehouse` query parameter. The output identifies it as `PARAMETER_NOW_REQUIRED`.

| Status | Meaning |
| --- | --- |
| `0` | No breaking change found by these checks |
| `1` | At least one breaking change |
| `2` | Unreadable or unsupported input |

## What it checks

- A path and HTTP method were removed.
- An effective parameter became required. Operation parameters take precedence over matching path parameters.
- A request body became mandatory.
- An explicit `2xx` response code was dropped from a retained operation.

The reader resolves same-document JSON Pointer references for path items, parameters, and request bodies. Referenced documents outside the file are unsupported. This tool checks the rules above and leaves schema compatibility, response-body shape, auth, and media types to other checks. See the [OpenAPI 3.1 specification](https://spec.openapis.org/oas/v3.1) for the contract format.

For a pull request check, pass the baseline contract from the target branch and the proposed contract to the command. The included [workflow](.github/workflows/checks.yml) uses sample files to exercise both exit paths. Run `python -m unittest discover -s tests -v` locally.
