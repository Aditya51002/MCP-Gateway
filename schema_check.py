"""Checks an input with the schema of a tool, both from a stranger. outside.py starts it as a process of its own and stops it if it takes long.

Reads [schema, input] and writes "ok", or "no" with the place and the rule. Anything else, also nothing, means that the schema is not usable.
"""
import json
import sys
from contextlib import suppress

with suppress(ImportError):  # not on Windows
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024,) * 2)

from jsonschema import Draft202012Validator  # comes with mcp
from jsonschema.validators import validator_for
from referencing import Registry

schema, value = json.load(sys.stdin)
Validator = validator_for(schema, default=Draft202012Validator)
Validator.check_schema(schema)
# An empty registry: a reference to anything outside the schema is an error. Without it, the library would load it from the internet.
error = next(Validator(schema, registry=Registry()).iter_errors(value), None)
# The place is from the input and the rule is a word of JSON Schema: nothing of the server's text.
sys.stdout.write(f"no {error.json_path[:200]} ({error.validator})" if error else "ok")
