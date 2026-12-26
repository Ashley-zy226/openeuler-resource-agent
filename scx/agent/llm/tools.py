"""Small function schema subset. Only explicitly exported capabilities are callable."""

import inspect
import json
import re
from copy import deepcopy

from ..registry import Registry

from .provider import strict_json


class InvalidTool(ValueError):
    pass


def choice(*values):
    return {"type": "string", "enum": list(values)}


class ToolBox:
    def __init__(self):
        self.registry = Registry()
        self.specs = {}

    def register(self, name, description, fields, fn):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name):
            raise ValueError("Invalid tool name")
        for rule in fields.values():
            if (
                rule["type"] != "string"
                or not rule.get("enum")
                or not all(isinstance(x, str) for x in rule["enum"])
            ):
                raise ValueError("Only enumerated string arguments are enabled")
        self.registry.register(name, fn)
        self.specs[name] = {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": deepcopy(fields),
                    "required": list(fields),
                    "additionalProperties": False,
                },
            },
        }

    def session(self):
        local = ToolBox()
        for name, spec in self.specs.items():
            fn = spec["function"]
            local.register(
                name,
                fn["description"],
                fn["parameters"]["properties"],
                self.registry[name],
            )
        return local

    def manifest(self):
        return deepcopy(list(self.specs.values()))

    def validate(self, call):
        if call.name not in self.specs:
            raise InvalidTool("unknown_tool")
        try:
            args = strict_json(call.arguments)
        except (ValueError, RecursionError):
            raise InvalidTool("invalid_json") from None
        props = self.specs[call.name]["function"]["parameters"]["properties"]
        if not isinstance(args, dict) or set(args) != set(props):
            raise InvalidTool("wrong_fields")
        if any(args[k] not in rule["enum"] for k, rule in props.items()):
            raise InvalidTool("invalid_choice")
        return args

    async def invoke(self, name, args):
        fn = self.registry[name]
        value = fn(**args)
        if inspect.isawaitable(value):
            value = await value
        if (
            not isinstance(value, dict)
            or len(json.dumps(value, allow_nan=False)) > 8192
        ):
            raise InvalidTool("invalid_tool_output")
        return value
