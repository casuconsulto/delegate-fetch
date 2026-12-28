"""kind adapter contract.

an adapter owns one source shape: its payload schema, its caps,
its error classification. adding an adapter widens scope — that is
an install decision, never a job decision. jobs carry only fields
the schema names; unknown fields are refused, so a job can never
smuggle cookies, credentials, or extra options past the schema.

run() returns a Result: artifact files (name, bytes, content_type)
plus metadata. artifacts are hashed by core, never by adapters.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..errors import permanent


@dataclass
class Artifact:
    name: str
    data: bytes
    content_type: str = "application/octet-stream"


@dataclass
class Result:
    artifacts: list
    metadata: dict = field(default_factory=dict)


@dataclass
class Context:
    caps: dict
    workdir: str
    progress: object = None      # callable(stage, fraction|None)
    cancelled: object = None     # callable() -> bool

    def cap(self, name, requested=None):
        """worker cap wins; a payload may only ask for less."""
        limit = self.caps[name]
        if requested is None:
            return limit
        return min(limit, requested)


class Adapter:
    kind = ""
    version = "1"
    description = ""
    # payload schema: field -> (type name, required, default)
    schema: dict = {}
    default_caps: dict = {}

    def available(self):
        """-> (bool, reason). unavailable = wall, route elsewhere."""
        return True, ""

    def source_key(self, payload) -> str:
        """breaker/exclusion identity for this payload's source."""
        return self.kind

    def validate(self, payload) -> dict:
        if not isinstance(payload, dict):
            raise permanent("payload must be an object")
        unknown = set(payload) - set(self.schema)
        if unknown:
            raise permanent(
                f"unknown field(s) for {self.kind}: "
                f"{', '.join(sorted(unknown))}")
        out = {}
        for name, (type_name, required, default) in self.schema.items():
            if name not in payload or payload[name] is None:
                if required:
                    raise permanent(f"{self.kind} requires {name}")
                if default is not None:
                    out[name] = default
                continue
            value = payload[name]
            if type_name == "str" and not isinstance(value, str):
                raise permanent(f"{name} must be a string")
            if type_name == "int" and (not isinstance(value, int)
                                       or isinstance(value, bool)):
                raise permanent(f"{name} must be an integer")
            out[name] = value
        return self.validate_values(out)

    def validate_values(self, payload) -> dict:
        return payload

    def run(self, payload, ctx: Context) -> Result:
        raise NotImplementedError

    def capability(self) -> dict:
        ok, reason = self.available()
        return {"kind": self.kind, "version": self.version,
                "description": self.description,
                "available": ok, "unavailable_reason": reason or None,
                "schema": {k: {"type": v[0], "required": v[1],
                               "default": v[2]}
                           for k, v in self.schema.items()},
                "caps": self.default_caps}
