"""The privileged helper's action catalogue, as the proto declares it (#248).

Every request message in ``HelperRequest``'s oneof carries an ``action`` option
(``helper.proto``): the unit that hosts it, the Linux capabilities it needs,
the paths it writes and whether it is disruptive. That declaration is the one
source; this module reads it from the generated descriptors, and the helper's
``build.rs`` reads the same file for the Rust registry, so nothing is declared
twice. Pure: no I/O beyond importing the generated module.
"""

from __future__ import annotations

from dataclasses import dataclass

from spark_pulse.agent import helper_pb2

#: The units, by the ``Unit`` enum's names.
SERVE = "SERVE"
ACTIONS = "ACTIONS"
CACHES = "CACHES"

#: Every unit, in the order they are walked, and the systemd service each runs
#: as. The one list the control plane reads for "every unit": the currency
#: check, the status report, the restart advice. Held to the helper's own
#: (``helper/src/units.rs``) by ``tests/test_helper_units.py``.
UNITS = (SERVE, ACTIONS, CACHES)
SERVICES = {
    SERVE: "spark-pulse-helper",
    ACTIONS: "spark-pulse-actions",
    CACHES: "spark-pulse-caches",
}
ANY = "UNIT_UNSPECIFIED"

#: The platforms, by the ``Platform`` enum's names.
LINUX = "LINUX"
DARWIN = "DARWIN"
ANY_PLATFORM = "ANY_PLATFORM"


def units_on(platform: str) -> tuple[str, ...]:
    """The units a node runs, by the platform it reports (``linux/arm64``,
    ``darwin/arm64``): a Mac has only ``actions`` (#532). Unknown is Linux's."""
    return (ACTIONS,) if platform.startswith("darwin/") else UNITS


@dataclass(frozen=True)
class ActionDecl:
    """One request message's declaration."""

    name: str  # the request message name, e.g. WriteKernelKnobs
    field: str  # its member of the HelperRequest oneof
    capability: str
    unit: str  # SERVE, ACTIONS, CACHES, or UNIT_UNSPECIFIED (any unit)
    capabilities: tuple[str, ...]
    write_paths: tuple[str, ...]
    disruptive: bool
    platform: str = LINUX
    #: Seconds the helper lets the action run; 0 for plumbing.
    timeout_seconds: int = 0

    def hosted_by(self, unit: str) -> bool:
        return self.unit in (unit, ANY)

    def on(self, platform: str) -> bool:
        return self.platform in (platform, ANY_PLATFORM)


def actions() -> list[ActionDecl]:
    """Every request in the oneof with its declaration, in field order."""
    oneof = helper_pb2.HelperRequest.DESCRIPTOR.oneofs_by_name["action"]
    unit_names = helper_pb2.Unit.DESCRIPTOR.values_by_number
    platform_names = helper_pb2.Platform.DESCRIPTOR.values_by_number
    declarations = []
    for member in oneof.fields:
        message = member.message_type
        options = message.GetOptions()
        if not options.HasExtension(helper_pb2.action):
            raise ValueError(f"{message.name} carries no `action` option")
        spec = options.Extensions[helper_pb2.action]
        declarations.append(
            ActionDecl(
                name=message.name,
                field=member.name,
                capability=spec.capability,
                unit=unit_names[spec.unit].name,
                capabilities=tuple(spec.capabilities),
                write_paths=tuple(spec.write_paths),
                disruptive=spec.disruptive,
                platform=platform_names[spec.platform].name,
                timeout_seconds=spec.timeout_seconds,
            )
        )
    return declarations


def longest_timeout() -> int:
    """The longest any action may run, in seconds: what a caller waits for."""
    return max(a.timeout_seconds for a in actions())


def hosted_by(unit: str, platform: str = LINUX) -> list[ActionDecl]:
    """What ``unit`` hosts on a node of ``platform``."""
    return [a for a in actions() if a.hosted_by(unit) and a.on(platform)]


def unit_for(request_name: str) -> str:
    """The unit that hosts the named request; ``KeyError`` for an unknown one."""
    for declaration in actions():
        if declaration.name == request_name:
            return declaration.unit
    raise KeyError(request_name)
