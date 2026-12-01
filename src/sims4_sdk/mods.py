"""Build package resources from existing new-save templates."""

from __future__ import annotations

import struct
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from math import isfinite
from typing import Optional

from .catalog.lot_registry import WorldLot
from .catalog.lot_traits import LOT_TRAITS_MODULE, LOT_TRAITS_SIMDATA_KEY, LOT_TRAITS_SIMDATA_TABLE
from .catalog.relationships import FRIENDSHIP_TRACK_ID, RELATIONSHIPS_MODULE, ROMANCE_TRACK_ID
from .catalog.worlds import LotRecord, StarterCareer, WorldData
from .core.combined_tuning import CombinedTuning, CombinedTuningError, TuningElement, resolve_references
from .core.data_tables import RELOFFSET_NULL, DataTableError, DataTables
from .core.dbpf import ResourceKey, write_package
from .core.fnv import fnv1_32, fnv1_64
from .core.resource_types import (
    ACTION_TUNING_TYPE_ID, LOT_MANIFEST_TYPE_ID, PREMADE_HOUSEHOLD_TYPE_ID, REGION_DESCRIPTION_TYPE_ID,
    SIM_TEMPLATE_TYPE_ID, SIMDATA_TYPE_ID, STRING_TABLE_TYPE_ID, TRAIT_TUNING_TYPE_ID, TUNING_TYPE_ID,
)
from .core.stbl import LOCALE_CODES, StringTable
from .exceptions import Sims4SDKError
from .save.protobuf import _encode_varint, _iter_field_spans, iter_fields

__all__ = [
    "ModPackageError",
    "write_package",
    "StarterMemberEdit",
    "starter_household_override",
    "premade_template_override",
    "premade_relationship_override",
    "relationship_loot",
    "initial_lot_traits_override",
    "move_starter_household",
    "move_starter_households",
    "starter_household_text",
    "copy_tray_sims",
    "TraySimCopy",
    "TraySimContent",
    "TraySimRequirements",
    "tray_sim_requirements",
    "DroppedLink",
    "new_starter_household",
    "NewStarterHousehold",
    "MAX_HOUSEHOLD_MEMBERS",
    "HOME_VENUE_IDS",
    "marker_trait",
    "MarkerTrait",
    "MARKER_TRAIT_TEMPLATE_ID",
]


class ModPackageError(Sims4SDKError, ValueError):
    """A template source or override is invalid."""


def move_starter_household(
    world: WorldData, origin: WorldLot, destination: WorldLot,
) -> tuple[tuple[ResourceKey, bytes], tuple[ResourceKey, bytes]]:
    """Relocate a baked premade household between two default residential lots.

    Pass lots from the clean registry and the corresponding static world data.
    Both version 18 manifests must be included in the exported package.
    """
    if origin.lot_id == destination.lot_id:
        raise ModPackageError("origin and destination must be distinct lots")
    if (origin.occupancy, destination.occupancy) != ("occupied", "vacant"):
        raise ModPackageError("the move needs an occupied origin and a vacant destination")
    resources: list[tuple[ResourceKey, bytes]] = []
    for lot in (origin, destination):
        if lot.zone_id is not None or lot.venue_id != 28614:
            raise ModPackageError("the move needs default lots with the Residential venue")
        key = lot.manifest_key
        record = world.lot_resources.get(key)
        if (key is None or key.type_id != LOT_MANIFEST_TYPE_ID or record is None
                or record.lot_description_id != lot.lot_description_id
                or record.lot_template_id != lot.lot_template_id):
            raise ModPackageError("lot manifest does not match the supplied world data")
        if len(record.raw) != 162 or record.raw[:4] != b"\x12\0\0\0":
            raise ModPackageError("moving households requires version 18 lot manifests")
        resources.append((key, record.raw))

    source_key, source = resources[0]
    target_key, target = resources[1]
    if (source_key == target_key or source[83] != 2 or target[83] != 0
            or not origin.starter_household_id
            or struct.unpack_from("<Q", source, 122)[0] != origin.starter_household_id
            or target[114:130] != bytes(16)):
        raise ModPackageError("expected a baked starter assignment and an unassigned destination")
    # The assignment marker and household name, description, and resource ID
    # travel together. The lot template and physical location stay in place.
    cleared = source[:83] + b"\0" + source[84:114] + bytes(16) + source[130:]
    occupied = target[:83] + b"\x02" + target[84:114] + source[114:130] + target[130:]
    return (source_key, cleared), (target_key, occupied)


def starter_household_text(
    manifest: tuple[ResourceKey, bytes],
    *,
    name: str | None = None,
    description: str | None = None,
    locales: Iterable[int] | None = None,
) -> list[tuple[ResourceKey, bytes]]:
    """Set the name and description players see for a placed starter household.

    The game shows the text that the lot manifest (the house description)
    references, not the household record's inline text. This returns the
    edited manifest followed by one string table per locale that holds the
    new text. ``locales`` are locale bytes from
    :data:`~sims4_sdk.core.stbl.LOCALE_CODES`; by default every locale gets
    the same text. To move the household too, pass the destination manifest
    returned by :func:`move_starter_household`.
    """
    key, data = manifest
    if key.type_id != LOT_MANIFEST_TYPE_ID or not isinstance(data, bytes):
        raise ModPackageError("expected a lot manifest resource key and its bytes")
    if name is None and description is None:
        raise ModPackageError("supply a household name or description")
    offset = LotRecord(key.instance, raw=data).household_block_offset
    if offset is None:
        raise ModPackageError("unsupported lot manifest layout")
    if not struct.unpack_from("<Q", data, offset + 8)[0]:
        raise ModPackageError("the lot manifest has no starter household")
    codes = sorted(set(LOCALE_CODES if locales is None else locales))
    if not codes or any(code not in LOCALE_CODES for code in codes):
        raise ModPackageError("locales must be known STBL locale codes")
    namespace = f"sims4_sdk:household_text:{key.group:08x}:{key.instance:016x}"
    strings = {}
    edited = bytearray(data)
    for position, label, value in ((0, "name", name), (4, "description", description)):
        if value is None:
            continue
        string_key = fnv1_32(f"{namespace}:{label}")
        strings[string_key] = _text(value, f"household {label}",
                                    allow_empty=label == "description").decode("utf-8")
        struct.pack_into("<I", edited, offset + position, string_key)
    table = StringTable.from_entries(strings).to_bytes()
    base = fnv1_64(namespace) & 0x00FFFFFFFFFFFFFF
    return [(key, bytes(edited))] + [
        (ResourceKey(STRING_TABLE_TYPE_ID, 0, code << 56 | base), table) for code in codes
    ]


def _replace_fields(data: bytes, replacements: Mapping[int, tuple[int, int | bytes]]) -> bytes:
    """Copy untouched fields and any footer byte-for-byte."""
    remainder = dict(replacements)
    output = bytearray()
    end = 0
    for number, wire, _, start, end in _iter_field_spans(data):
        if number not in replacements:
            output.extend(data[start:end])
            continue
        if wire != replacements[number][0]:
            raise ModPackageError(f"unexpected wire type for household field {number}")
        if number in remainder:
            output.extend(_encode_field(number, *remainder.pop(number)))
    for number, (wire, value) in remainder.items():
        output.extend(_encode_field(number, wire, value))
    output.extend(data[end:])
    return bytes(output)


def _encode_field(number, wire, value):
    key = _encode_varint(number << 3 | wire)
    if wire == 2:
        return key + _encode_varint(len(value)) + value
    if wire == 5:
        return key + struct.pack("<f", value)
    return key + _encode_varint(value)


def _message(data: bytes, number: int, *, required: bool = False) -> bytes:
    messages = [value for tag, wire, value in iter_fields(data) if tag == number and wire == 2]
    if len(messages) > 1 or (required and not messages):
        raise ModPackageError(f"expected one embedded message at field {number}")
    return messages[0] if messages else b""


@dataclass(frozen=True)
class StarterMemberEdit:
    """Changes to one member of a starter household record.

    Every field defaults to ``None``, which leaves that part of the member
    unchanged.

    * ``trait_ids`` replaces the complete trait list, including age, species,
      preference, and other non-personality IDs.
    * ``skills`` maps skill IDs to raw skill XP, the unit the record stores.
      Listed skills are set and ``None`` removes a skill; unlisted skills stay.
      Convert a level with :meth:`sims4_sdk.skills.SkillCurve.xp_for_level`.
    * ``careers`` replaces the member's current careers; an empty sequence
      removes them. ``display_level`` defaults to ``track_level + 1``. The
      career history is kept.
    * ``aspiration_track_id`` sets the primary aspiration track.
    """

    trait_ids: Optional[Sequence[int]] = None
    skills: Optional[Mapping[int, Optional[float]]] = None
    careers: Optional[Sequence[StarterCareer]] = None
    aspiration_track_id: Optional[int] = None


def _uint64(value, label: str) -> int:
    if type(value) is not int or not 0 < value < 2**64:
        raise ModPackageError(f"{label} must be a positive uint64")
    return value


def _skill_entry(skill_id: int, xp: float) -> bytes:
    return _encode_field(1, 0, skill_id) + _encode_field(2, 5, xp)


def _edit_skills(container: bytes, skills: Mapping[int, Optional[float]]) -> bytes:
    """Edit ``PersistableSkillTracker.skills`` in place, keeping its order."""
    for skill_id, xp in skills.items():
        _uint64(skill_id, "skill IDs")
        if xp is not None and (isinstance(xp, bool) or not isinstance(xp, (int, float))
                               or not isfinite(xp) or xp < 0):
            raise ModPackageError("skill XP must be a finite, non-negative number or None")
    remaining = dict(skills)
    output = bytearray()
    end = 0
    for number, wire, entry, start, end in _iter_field_spans(container):
        skill_id = next((value for tag, kind, value in iter_fields(entry) if (tag, kind) == (1, 0)),
                        None) if (number, wire) == (1, 2) else None
        if skill_id not in skills:
            output.extend(container[start:end])
            continue
        if skill_id not in remaining:
            continue  # Drop a duplicate entry for an edited skill.
        xp = remaining.pop(skill_id)
        if xp is not None:
            output.extend(_encode_field(1, 2, _replace_fields(entry, {2: (5, float(xp))})))
    output.extend(container[end:])
    for skill_id, xp in remaining.items():
        if xp is not None:
            output.extend(_encode_field(1, 2, _skill_entry(skill_id, float(xp))))
    return bytes(output)


def _career_entry(career: StarterCareer, previous: bytes) -> bytes:
    if not isinstance(career, StarterCareer):
        raise ModPackageError("careers must be StarterCareer values")
    _uint64(career.career_id, "career IDs")
    _uint64(career.track_id, "career track IDs")
    level = career.track_level if career.track_level is not None else 0
    if type(level) is not int or not 0 <= level < 2**32:
        raise ModPackageError("career track_level must be a 0-based uint32")
    display = career.display_level if career.display_level is not None else level + 1
    if type(display) is not int or not 0 < display < 2**32:
        raise ModPackageError("career display_level must be a positive uint32")
    return _replace_fields(previous, {1: (0, career.career_id), 2: (0, career.track_id),
                                      3: (0, level), 4: (0, display)})


def _edit_careers(container: bytes, careers: Sequence[StarterCareer]) -> bytes:
    """Replace ``PersistableSimCareers.careers``; history and other fields stay."""
    existing = {}
    output = bytearray()
    end = 0
    for number, wire, entry, start, end in _iter_field_spans(container):
        if (number, wire) == (1, 2):
            career_id = next((value for tag, kind, value in iter_fields(entry) if (tag, kind) == (1, 0)), None)
            existing.setdefault(career_id, entry)
        else:
            output.extend(container[start:end])
    output.extend(container[end:])
    if len({career.career_id for career in careers}) != len(careers):
        raise ModPackageError("a member can hold each career only once")
    # An existing entry for the same career keeps its other fields, such as
    # the company name and join time.
    entries = b"".join(_encode_field(1, 2, _career_entry(career, existing.get(career.career_id, b"")))
                       for career in careers)
    return entries + bytes(output)


def _set_traits(tracker: bytes, trait_ids: Sequence[int]) -> bytes:
    """Replace ``PersistableTraitTracker.trait_ids`` in the encoding the record uses.

    The game packs the list (one wire type 2 field). Other tools write one
    varint field per trait, which is equally valid; such records keep that
    form. Other tracker fields stay in place.
    """
    ids = list(dict.fromkeys(trait_ids))
    output = bytearray()
    unpacked = False
    position = None
    end = 0
    for number, wire, _, start, end in _iter_field_spans(tracker):
        if number != 1:
            output.extend(tracker[start:end])
            continue
        if wire not in (0, 2):
            raise ModPackageError("unexpected wire type for trait IDs")
        unpacked |= wire == 0
        if position is None:
            position = len(output)
    position = len(output) if position is None else position
    output.extend(tracker[end:])
    if unpacked:
        encoded = b"".join(_encode_field(1, 0, value) for value in ids)
    else:
        encoded = _encode_field(1, 2, b"".join(_encode_varint(value) for value in ids)) if ids else b""
    return bytes(output[:position] + encoded + output[position:])


def _edit_member(member: bytes, edit: StarterMemberEdit) -> bytes:
    gameplay_fields: dict[int, tuple[int, int | bytes]] = {}
    gameplay = _message(member, 30)
    if edit.trait_ids is not None:
        ids = tuple(_uint64(value, "trait IDs") for value in edit.trait_ids)
        gameplay_fields[10] = (2, _set_traits(_message(gameplay, 10), ids))
    if edit.careers is not None:
        gameplay_fields[12] = (2, _edit_careers(_message(gameplay, 12), tuple(edit.careers)))
    if edit.skills is not None:
        gameplay_fields[13] = (2, _edit_skills(_message(gameplay, 13), edit.skills))
    member_fields: dict[int, tuple[int, int | bytes]] = {}
    if gameplay_fields:
        member_fields[30] = (2, _replace_fields(gameplay, gameplay_fields))
    if edit.aspiration_track_id is not None:
        member_fields[34] = (0, _uint64(edit.aspiration_track_id, "aspiration track IDs"))
    return _replace_fields(member, member_fields)


def _edit_members(household: bytes, members: Mapping[int, StarterMemberEdit]) -> bytes:
    for sim_id, edit in members.items():
        _uint64(sim_id, "Sim IDs")
        if not isinstance(edit, StarterMemberEdit):
            raise ModPackageError("member edits must be StarterMemberEdit values")
    remaining = dict(members)
    output = bytearray()
    end = 0
    for number, wire, member, start, end in _iter_field_spans(household):
        sim_id = next((int.from_bytes(value, "little") for tag, kind, value in iter_fields(member)
                       if (tag, kind) == (1, 1)), None) if (number, wire) == (6, 2) else None
        if sim_id not in members:
            output.extend(household[start:end])
            continue
        if sim_id not in remaining:
            raise ModPackageError(f"duplicate household member with Sim ID {sim_id}")
        output.extend(_encode_field(6, 2, _edit_member(member, remaining.pop(sim_id))))
    if remaining:
        raise ModPackageError(f"Sim IDs do not belong to this household: {list(remaining)}")
    output.extend(household[end:])
    return bytes(output)


def starter_household_override(
    key: ResourceKey,
    source: bytes,
    *,
    name: str | None = None,
    description: str | None = None,
    funds: int | None = None,
    members: Mapping[int, StarterMemberEdit] | None = None,
    add_members: Sequence[bytes] = (),
) -> tuple[ResourceKey, bytes]:
    """Patch a version 0, 1 or 2 starter household record.

    ``name`` and ``description`` set the record's inline text. Placed
    households show the text from their lot manifest instead, so use
    :func:`starter_household_text` to change what players see.
    ``add_members`` appends Sim messages, usually
    :attr:`TraySimCopy.members` from :func:`copy_tray_sims`. ``members``
    maps Sim IDs to edits: the stored IDs from ``parse_premade_household``
    and the new IDs of added Sims.
    """
    if key.type_id != PREMADE_HOUSEHOLD_TYPE_ID:
        raise ModPackageError("expected a starter household resource key")
    if not isinstance(source, bytes):
        raise ModPackageError("expected the original starter household bytes")
    if name is None and description is None and funds is None and not members and not add_members:
        raise ModPackageError("supply a household name, description, funds, members, or member edits")
    header_size, payload, end = _household_payload(source)
    household = _edit_household(_message(payload, 1, required=True), name=name,
                                description=description, funds=funds,
                                members=members, add_members=add_members)
    updated = _replace_fields(payload, {1: (2, household)})
    return key, source[:header_size - 4] + struct.pack("<I", len(updated)) + updated + source[end:]


def _household_payload(source: bytes) -> tuple[int, bytes, int]:
    """Split a record into header size, payload and payload end.

    Versions 0 and 1 have an 8-byte header and version 2 a 16-byte header;
    the payload length is the header's last word.
    """
    version = int.from_bytes(source[:4], "little")
    header_size = {0: 8, 1: 8, 2: 16}.get(version)
    if header_size is None or len(source) < header_size:
        raise ModPackageError(f"unsupported starter household record version {version}")
    length = struct.unpack_from("<I", source, header_size - 4)[0]
    end = header_size + length
    if end > len(source):
        raise ModPackageError("truncated starter household payload")
    return header_size, source[header_size:end], end


def _edit_household(
    household: bytes,
    *,
    name: str | None,
    description: str | None,
    funds: int | None,
    members: Mapping[int, StarterMemberEdit] | None,
    add_members: Sequence[bytes],
    member_household_id: Optional[int] = None,
) -> bytes:
    fields: dict[int, tuple[int, int | bytes]] = {}
    if name is not None:
        fields[3] = (2, _text(name, "household name", allow_empty=False))
    if description is not None:
        fields[11] = (2, _text(description, "household description", allow_empty=True))
    if funds is not None:
        if type(funds) is not int or not 0 <= funds <= 0xFFFFFFFF:
            raise ModPackageError("household funds must be a uint32")
        fields[4] = (0, funds)
    household = _replace_fields(household, fields)
    if isinstance(add_members, (bytes, str)):
        raise ModPackageError("add_members must be a sequence of Sim messages")
    existing = [_sim_id(value) for number, wire, value in iter_fields(household) if (number, wire) == (6, 2)]
    added = []
    for member in add_members:
        if not isinstance(member, bytes):
            raise ModPackageError("added members must be Sim message bytes")
        try:
            added.append(_sim_id(member))
        except Sims4SDKError as exc:
            raise ModPackageError(f"invalid Sim message: {exc}") from exc
    if not all(added):
        raise ModPackageError("added members need a Sim ID")
    if len(set(existing + added)) != len(existing) + len(added):
        raise ModPackageError("Sim IDs in the household must be unique")
    if len(existing) + len(added) > MAX_HOUSEHOLD_MEMBERS:
        raise ModPackageError(f"a household holds at most {MAX_HOUSEHOLD_MEMBERS} Sims and pets, "
                              f"this one would have {len(existing) + len(added)}")
    if add_members:
        # Added Sims carry the household ID the existing members store, if any.
        if member_household_id is None:
            member_household_id = next(
                (_id_value(wire, value) for number, kind, member in iter_fields(household)
                 if (number, kind) == (6, 2)
                 for tag, wire, value in iter_fields(member) if tag == 4 and wire in (0, 1)), None)
        if member_household_id is not None:
            add_members = [_join_household(member, member_household_id) for member in add_members]
        household = _insert_members(household, list(add_members))
    if members:
        household = _edit_members(household, members)
    return household


def _join_household(member: bytes, household_id: int) -> bytes:
    """Store a household ID on a Sim, with the gameplay copy (47.19) that Tray Sims keep."""
    gameplay = _message(member, 47)
    if gameplay and any(number == 19 for number, _, _ in iter_fields(gameplay)):
        member = _replace_fields(member, {47: (2, _set_id_field(gameplay, 19, household_id))})
    return _set_id_field(member, 4, household_id)


def _insert_members(household: bytes, add_members: list[bytes]) -> bytes:
    """Add Sim messages after the last existing member, before any footer."""
    output = bytearray()
    position = None
    end = 0
    for number, wire, _, start, end in _iter_field_spans(household):
        output.extend(household[start:end])
        if (number, wire) == (6, 2):
            position = len(output)
    position = len(output) if position is None else position
    footer = household[end:]
    encoded = b"".join(_encode_field(6, 2, member) for member in add_members)
    return bytes(output[:position] + encoded + output[position:] + footer)


def _text(value, label: str, *, allow_empty: bool) -> bytes:
    if not isinstance(value, str) or (not allow_empty and not value.strip()) or "\x00" in value:
        raise ModPackageError(f"{label} must be {'' if allow_empty else 'non-empty '}text without NULs")
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ModPackageError(f"{label} must be valid Unicode") from exc


def _standalone(element, references):
    try:
        return resolve_references(element, references)
    except CombinedTuningError as exc:
        raise ModPackageError(str(exc)) from exc


def _xml(element: ET.Element) -> bytes:
    return ET.tostring(element, encoding="utf-8", xml_declaration=True)


def premade_template_override(
    source: TuningElement,
    fields: Mapping[str, ET.Element | None],
    *,
    group: int = 0,
) -> tuple[ResourceKey, bytes]:
    """Replace named top-level Sim or household template tunables.

    Supply complete tuning nodes such as `<V>`, `<U>` or `<L>`.
    The mapping key supplies the node's name, and None removes a node.
    """
    if (source.cls not in ("PremadeSimTemplate", "PremadeHouseholdTemplate")
            or source.tuning_type != "sim_template" or source.instance_id <= 0):
        raise ModPackageError("expected an existing premade Sim or household template")
    if not fields:
        raise ModPackageError("supply at least one template field")
    standalone = _standalone(source.element, source.references)
    for name, replacement in fields.items():
        if not name:
            raise ModPackageError("template field names must be non-empty")
        for child in list(standalone):
            if child.get("n") == name:
                standalone.remove(child)
        if replacement is not None:
            node = _standalone(replacement, source.references)
            node.set("n", name)
            standalone.append(node)
    return ResourceKey(SIM_TEMPLATE_TYPE_ID, group, source.instance_id), _xml(standalone)


def premade_relationship_override(
    source: CombinedTuning,
    pairs: Mapping[tuple[int, int], int | None],
    *,
    group: int = 0,
) -> tuple[ResourceKey, bytes]:
    """Set existing loot IDs for ordered pairs of premade Sim template IDs.

    A None value removes that ordered pair. Other entries and family fixups
    are retained from the supplied module.
    """
    module = source.find_module(RELATIONSHIPS_MODULE)
    if module is None or not pairs:
        raise ModPackageError("supply the premade relationship module and at least one pair")
    standalone = _standalone(module, source.references)
    relationship_map = standalone.find("./C[@n='PremadeSimRelationships']/L[@n='RELATIONSHIP_MAP']")
    if relationship_map is None:
        raise ModPackageError("premade relationship module has no RELATIONSHIP_MAP")
    instance = _module_instance(standalone, "premade relationship")
    for (a, b), loot in pairs.items():
        ids = (a, b) if loot is None else (a, b, loot)
        if a == b or any(type(value) is not int or not 0 < value < 2**64 for value in ids):
            raise ModPackageError("relationships require distinct Sim template IDs and a valid loot ID")
    remaining = dict(pairs)
    for row in list(relationship_map):
        try:
            pair = (int(row.findtext("./T[@n='sim_a']", ""), 0),
                    int(row.findtext("./T[@n='sim_b']", ""), 0))
        except ValueError:
            continue
        if pair in remaining:
            loot = remaining.pop(pair)
            if loot is None:
                relationship_map.remove(row)
            else:
                action = row.find("./T[@n='relationship_loot']")
                if action is None:
                    action = ET.SubElement(row, "T", n="relationship_loot")
                action.text = str(loot)
        elif pair in pairs:
            relationship_map.remove(row)
    for (a, b), loot in remaining.items():
        if loot is not None:
            row = ET.SubElement(relationship_map, "U")
            for name, value in (("sim_a", a), ("sim_b", b), ("relationship_loot", loot)):
                ET.SubElement(row, "T", n=name).text = str(value)
    return ResourceKey(TUNING_TYPE_ID, group, instance), _xml(standalone)


def relationship_loot(
    name: str,
    *,
    friendship: float | None = None,
    romance: float | None = None,
    bit_ids: Iterable[int] = (),
    group: int = 0,
) -> tuple[ResourceKey, bytes]:
    """Build a new relationship loot that sets exact track values and adds bits.

    The loot uses the shape of the game's premade loots: it sets each track
    from the Actor (``sim_a``) to the TargetSim (``sim_b``) and adds each bit
    the same way. Reference the returned instance ID from
    :func:`premade_relationship_override`. The instance ID is the FNV-64 hash
    of ``name``, so pick a name unique to your package.
    """
    if not isinstance(name, str) or not name.strip() or "\x00" in name:
        raise ModPackageError("loot name must be non-empty text without NULs")
    tracks = [(track, value) for track, value in ((FRIENDSHIP_TRACK_ID, friendship),
                                                  (ROMANCE_TRACK_ID, romance)) if value is not None]
    for _, value in tracks:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not -100 <= value <= 100:
            raise ModPackageError("relationship track values must be numbers from -100 to 100")
    bits = list(dict.fromkeys(_uint64(bit, "relationship bit IDs") for bit in bit_ids))
    if not tracks and not bits:
        raise ModPackageError("supply friendship, romance, or relationship bits")
    instance = fnv1_64(name)
    root = ET.Element("I", {"c": "LootActions", "i": "action", "m": "interactions.utils.loot",
                            "n": name, "s": str(instance)})
    actions = ET.SubElement(root, "L", n="loot_actions")
    for track, value in tracks:
        statistic = ET.SubElement(ET.SubElement(actions, "V", t="statistics"),
                                  "V", n="statistics", t="relationship_set")
        setting = ET.SubElement(statistic, "U", n="relationship_set")
        ET.SubElement(ET.SubElement(setting, "L", n="target_participant_type"), "E").text = "TargetSim"
        ET.SubElement(setting, "T", n="track").text = str(track)
        ET.SubElement(setting, "T", n="value").text = f"{value:g}"
    if bits:
        loot = ET.SubElement(ET.SubElement(actions, "V", t="relationship_bits_loot"),
                             "U", n="relationship_bits_loot")
        operations = ET.SubElement(loot, "L", n="bit_operations")
        for bit in bits:
            operation = ET.SubElement(operations, "U")
            ET.SubElement(operation, "T", n="bit").text = str(bit)
            for field_name, value in (("operation", "ADD"), ("recipients", "Actor"),
                                      ("targets", "TargetSim")):
                ET.SubElement(operation, "E", n=field_name).text = value
    ET.SubElement(root, "T", n="run_test_first").text = "True"
    return ResourceKey(ACTION_TUNING_TYPE_ID, group, instance), _xml(root)


def _module_instance(module: ET.Element, label: str) -> int:
    try:
        instance = int(module.get("s", ""), 0)
    except ValueError:
        instance = 0
    if instance <= 0:
        raise ModPackageError(f"{label} module has no valid instance ID")
    return instance


def _lot_traits_simdata(source: bytes, wanted: Mapping[int, list[int]]) -> bytes:
    """Rewrite the client's compiled ``INITIAL_ZONE_MODIFIERS`` table.

    The resource holds three tables: the module row with one vector, the
    mapping rows (``key`` and ``value``), and the trait IDs. Only the row data
    is rebuilt; schemas and names after it move as one block.
    """
    try:
        tables = DataTables.parse(source)
    except DataTableError as exc:
        raise ModPackageError(f"invalid lot trait SimData: {exc}") from exc
    if len(tables.tables) != 3:
        raise ModPackageError("unexpected lot trait SimData layout")
    module, rows, items = tables.tables
    columns = {column.name: column for column in tables.schemas[rows.schema_index].columns} \
        if rows.has_schema else {}
    module_columns = tables.schemas[module.schema_index].columns if module.has_schema else []
    if (module.name != LOT_TRAITS_SIMDATA_TABLE or module.row_count != 1
            or [(c.name, c.data_type) for c in module_columns] != [("INITIAL_ZONE_MODIFIERS", 14)]
            or set(columns) != {"key", "value"} or columns["key"].data_type != 7
            or columns["value"].data_type != 14 or items.has_schema or items.data_type not in (9, 18)):
        raise ModPackageError("unexpected lot trait SimData layout")

    mapping: dict[int, list[int]] = {}
    for row in tables.rows[1]:
        vector = row["value"]
        start = vector["startof_mDataOffset"] + vector["mDataOffset"]
        mapping[row["key"]] = [struct.unpack_from("<Q", source, start + 8 * index)[0]
                               for index in range(vector["mCount"])]
    for house, traits in wanted.items():
        if house > 0xFFFFFFFF:
            raise ModPackageError("house description IDs must fit in 32 bits")
        if traits:
            mapping[house] = traits
        else:
            mapping.pop(house, None)

    def align(position: int) -> int:
        return (position + 15) & ~15

    old_end = items.row_start + items.row_stride * items.row_count
    data_start = min(table.row_start for table in tables.tables)
    module_start = data_start
    rows_start = align(module_start + module.row_stride)
    items_start = align(rows_start + rows.row_stride * len(mapping))
    flat = [trait for traits in mapping.values() for trait in traits]
    new_end = items_start + 8 * len(flat)
    new_end += (old_end - new_end) % 16  # keep the moved block's alignment
    delta = new_end - old_end

    header = struct.unpack_from("<4sIiiii", source, 0)
    schema_target = 16 + header[4]
    table_pos = 8 + header[2]
    targets = [schema_target]
    for index, table in enumerate(tables.tables):
        position = table_pos + 28 * index
        name_offset, = struct.unpack_from("<i", source, position)
        if name_offset != RELOFFSET_NULL:
            targets.append(position + name_offset)
        if table.has_schema:
            targets.append(table.schema_offset_pos + table.schema_offset)
    if any(target < old_end for target in targets) or data_start < table_pos + 28 * 3:
        raise ModPackageError("unexpected lot trait SimData layout")

    output = bytearray(source[:data_start])
    output += bytes(new_end - data_start)
    struct.pack_into("<i", output, 16, header[4] + delta)
    for index, (table, start, count) in enumerate(
            ((module, module_start, 1), (rows, rows_start, len(mapping)), (items, items_start, len(flat)))):
        position = table_pos + 28 * index
        name_offset, = struct.unpack_from("<i", source, position)
        if name_offset != RELOFFSET_NULL:
            struct.pack_into("<i", output, position, name_offset + delta)
        if table.has_schema:
            struct.pack_into("<i", output, position + 8, table.schema_offset + delta)
        struct.pack_into("<iI", output, position + 20, start - (position + 20), count)
    field = module_start + module_columns[0].offset
    struct.pack_into("<iI", output, field, rows_start - field, len(mapping))
    element = 0
    for index, (house, traits) in enumerate(mapping.items()):
        row = rows_start + rows.row_stride * index
        struct.pack_into("<I", output, row + columns["key"].offset, house)
        field = row + columns["value"].offset
        target = items_start + 8 * element
        struct.pack_into("<iI", output, field, target - field, len(traits))
        for trait in traits:
            struct.pack_into("<Q", output, items_start + 8 * element, trait)
            element += 1
    output += source[old_end:]
    return bytes(output)


def initial_lot_traits_override(
    source: CombinedTuning,
    simdata: bytes,
    lots: Mapping[int, Iterable[int] | None],
    *,
    group: int = 0,
) -> list[tuple[ResourceKey, bytes]]:
    """Set the lot traits that lots start with in a new save.

    ``lots`` maps house description IDs (``WorldLot.house_description_id``)
    to complete lists of lot trait IDs from ``Catalog.lot_traits``. ``None``
    or an empty list leaves the lot without starting traits. Other lots keep
    their entries.

    The game assigns starting traits from the compiled client copy of the
    module, so pass its SimData too: the resource at
    :data:`~sims4_sdk.catalog.lot_traits.LOT_TRAITS_SIMDATA_KEY`. This returns
    the module tuning and the SimData under both keys the game ships it at.
    """
    module = source.find_module(LOT_TRAITS_MODULE)
    if module is None or not lots:
        raise ModPackageError("supply the lot trait module and at least one lot")
    if not isinstance(simdata, bytes):
        raise ModPackageError("expected the lot trait SimData bytes")
    standalone = _standalone(module, source.references)
    mapping = standalone.find("./C[@n='ZoneModifierTuning']/L[@n='INITIAL_ZONE_MODIFIERS']")
    if mapping is None:
        raise ModPackageError("lot trait module has no INITIAL_ZONE_MODIFIERS")
    instance = _module_instance(standalone, "lot trait")
    wanted: dict[int, list[int]] = {}
    for house, traits in lots.items():
        _uint64(house, "house description IDs")
        wanted[house] = list(dict.fromkeys(_uint64(trait, "lot trait IDs") for trait in traits or ()))
    compiled = _lot_traits_simdata(simdata, wanted)
    for row in list(mapping):
        try:
            house = int(row.findtext("./T[@n='key']", ""), 0)
        except ValueError:
            continue
        if house in wanted:
            mapping.remove(row)
    for house, traits in wanted.items():
        if traits:
            row = ET.SubElement(mapping, "U")
            ET.SubElement(row, "T", n="key").text = str(house)
            values = ET.SubElement(row, "L", n="value")
            for trait in traits:
                ET.SubElement(values, "T").text = str(trait)
    return [
        (ResourceKey(TUNING_TYPE_ID, group, instance), _xml(standalone)),
        (ResourceKey(SIMDATA_TYPE_ID, LOT_TRAITS_SIMDATA_KEY.group, instance), compiled),
        (LOT_TRAITS_SIMDATA_KEY, compiled),
    ]


# ----------------------------------------------------------------------
# Tray Sims in starter households
# ----------------------------------------------------------------------
#: Households hold at most eight Sims and pets.
MAX_HOUSEHOLD_MEMBERS = 8

# SimData fields that place a Sim in a played save (zone, world, cached
# household and lot names). Starter records leave them empty.
_TRAY_PLACEMENT_FIELDS = frozenset({2, 3, 22, 25})



@dataclass(frozen=True)
class DroppedLink:
    """A link from a copied Sim to a Sim that was not copied.

    ``sim_id`` is the copied Sim's new ID, ``target_id`` the Tray ID of the
    Sim the link pointed at. ``kind`` is one of ``spouse``, ``fiance``,
    ``steady``, ``relationship``, ``family`` (parents, grandparents and other
    genealogy entries), or ``pregnancy``.
    """

    sim_id: int
    kind: str
    target_id: int


@dataclass(frozen=True)
class TraySimContent:
    """Game content one copied Sim uses, by ID.

    ``cas_part_ids`` are CAS parts (resource type ``0x034AEECB``) from every
    outfit and from the Sim's body data; ``skin_tone_id`` is a skin tone
    resource (``0x0354796A``).
    """

    sim_id: int
    cas_part_ids: tuple[int, ...] = ()
    skin_tone_id: Optional[int] = None
    trait_ids: tuple[int, ...] = ()
    skill_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class TraySimCopy:
    """Tray Sims prepared for a starter household record.

    ``members`` are complete Sim messages, ready for the ``add_members``
    argument of :func:`starter_household_override` or
    :func:`new_starter_household`. ``sim_ids`` maps each copied Tray Sim ID
    to its new ID, which also keys :class:`StarterMemberEdit` values.
    """

    members: tuple[bytes, ...]
    sim_ids: Mapping[int, int]
    dropped_links: tuple[DroppedLink, ...] = ()
    content: tuple[TraySimContent, ...] = ()
    household_name: str = ""
    household_description: str = ""
    funds: Optional[int] = None


def _tray_family(data: bytes) -> bytes:
    """Return the household message of a ``.householdbinary`` file.

    Version 2 files have a 16-byte header whose last word is the payload
    length; some files store images after the payload.
    """
    candidates = [(16, 16 + int.from_bytes(data[12:16], "little"))] if data[:4] == b"\2\0\0\0" else []
    candidates += [(offset, len(data)) for offset in (16, 12, 8, 0)]
    for offset, stop in candidates:
        try:
            fields = list(iter_fields(data[offset:stop]))
            family = [value for number, wire, value in fields if (number, wire) == (1, 2)]
            if len(family) == 1 and any(number == 6 for number, _, _ in iter_fields(family[0])):
                return family[0]
        except Sims4SDKError:
            continue
    raise ModPackageError("not a Tray household file with Sims")


def _id_value(wire: int, value) -> Optional[int]:
    if wire == 0:
        return value
    if wire == 1:
        return int.from_bytes(value, "little")
    return None


def _encode_id(number: int, wire: int, value: int) -> bytes:
    if wire == 1:
        return _encode_varint(number << 3 | 1) + value.to_bytes(8, "little")
    return _encode_field(number, 0, value)


def _sim_id(member: bytes) -> Optional[int]:
    for number, wire, value in iter_fields(member):
        if number == 1 and wire in (0, 1):
            return _id_value(wire, value)
    return None


class _Remapper:
    """Rewrites links between copied Sims and records links that are dropped."""

    def __init__(self, sim_ids: Mapping[int, int]):
        self.sim_ids = sim_ids
        self.dropped: list[DroppedLink] = []
        self.owner = 0

    def _target(self, kind: str, old: int) -> Optional[int]:
        new = self.sim_ids.get(old)
        if new is None and old:
            self.dropped.append(DroppedLink(self.owner, kind, old))
        return new

    def ids(self, data: bytes, kinds: Mapping[int, str], *, packed_fixed64: bool = False) -> bytes:
        """Remap or drop scalar and packed ID fields of one message; 0 stays."""
        output = bytearray()
        end = 0
        for number, wire, value, start, end in _iter_field_spans(data):
            kind = kinds.get(number)
            if kind is None or (wire in (0, 1) and not _id_value(wire, value)):
                output.extend(data[start:end])
            elif wire in (0, 1):
                new = self._target(kind, _id_value(wire, value))
                if new is not None:
                    output.extend(_encode_id(number, wire, new))
            elif wire == 2:
                if packed_fixed64:
                    if len(value) % 8:
                        raise ModPackageError(f"invalid packed Sim IDs in field {number}")
                    old_ids = struct.unpack(f"<{len(value) // 8}Q", value)
                else:
                    from .catalog.worlds import _read_packed_varints

                    old_ids = _read_packed_varints(value)
                kept = [new for new in (self._target(kind, old) for old in old_ids) if new is not None]
                if kept:
                    encoded = (struct.pack(f"<{len(kept)}Q", *kept) if packed_fixed64
                               else b"".join(map(_encode_varint, kept)))
                    output.extend(_encode_field(number, 2, encoded))
            else:
                output.extend(data[start:end])
        output.extend(data[end:])
        return bytes(output)

    def entries(self, data: bytes, number: int, id_field: int, kind: str) -> bytes:
        """Remap repeated entry messages, dropping entries about other Sims."""
        output = bytearray()
        end = 0
        for field_number, wire, value, start, end in _iter_field_spans(data):
            if (field_number, wire) != (number, 2):
                output.extend(data[start:end])
                continue
            target = next((_id_value(kind_wire, raw) for tag, kind_wire, raw in iter_fields(value)
                           if tag == id_field and kind_wire in (0, 1)), None)
            if target is None:
                output.extend(data[start:end])
            elif self._target(kind, target) is not None:
                output.extend(_encode_field(number, 2, self.ids(value, {id_field: kind})))
        output.extend(data[end:])
        return bytes(output)

    def pregnancy(self, data: bytes) -> bytes:
        """Keep a pregnancy only when both parents are copied."""
        parents = [value for number, wire, value in iter_fields(data) if number == 2]
        kept = self.ids(data, {2: "pregnancy"}, packed_fixed64=True)
        remaining = [value for number, wire, value in iter_fields(kept) if number == 2]
        if parents and sum(map(len, remaining)) != sum(map(len, parents)):
            return b""
        return kept

    def steady(self, member: bytes) -> bytes:
        """Field 72 holds messages whose field 1 is packed fixed64 Sim IDs."""
        output = bytearray()
        end = 0
        for number, wire, value, start, end in _iter_field_spans(member):
            if (number, wire) != (72, 2):
                output.extend(member[start:end])
                continue
            try:
                edited = self.ids(value, {1: "steady"}, packed_fixed64=True)
            except Sims4SDKError:
                continue  # An unknown layout: drop the cached steady list.
            if any(tag == 1 for tag, _, _ in iter_fields(edited)):
                output.extend(_encode_field(72, 2, edited))
        output.extend(member[end:])
        return bytes(output)

    def member(self, member: bytes) -> bytes:
        old = _sim_id(member)
        self.owner = self.sim_ids[old]
        member = self.steady(self.ids(member, {1: "self", 15: "spouse", 68: "fiance"}))
        fields: dict[int, tuple[int, int | bytes]] = {}
        attributes = _message(member, 30)
        if attributes:
            edited: dict[int, tuple[int, int | bytes]] = {}
            if relationships := _message(attributes, 1):
                edited[1] = (2, self.entries(relationships, 1, 1, "relationship"))
            if genealogy := _message(attributes, 14):
                genealogy = self.entries(genealogy, 1, 2, "family")
                edited[14] = (2, self.entries(genealogy, 2, 1, "family"))
            if pregnancy := _message(attributes, 8):
                pregnancy = self.pregnancy(pregnancy)
                if pregnancy:
                    edited[8] = (2, pregnancy)
                else:
                    attributes = _drop_fields(attributes, {8})
            fields[30] = (2, _replace_fields(attributes, edited))
        gameplay = _message(member, 47)
        if gameplay:
            # A copied Sim has no premade Sim template of its own.
            fields[47] = (2, _drop_fields(gameplay, {20, 28}))
        member = _replace_fields(member, fields)
        return _drop_fields(member, _TRAY_PLACEMENT_FIELDS)


def _path_ids(data: bytes, path: Sequence[int], *, fixed64: bool) -> list[int]:
    """Collect IDs at a field path; every step may repeat, the last may be packed."""
    number, rest = path[0], path[1:]
    values: list[int] = []
    for tag, wire, value in iter_fields(data):
        if tag != number:
            continue
        if rest:
            if wire == 2:
                values.extend(_path_ids(value, rest, fixed64=fixed64))
        elif wire in (0, 1):
            values.append(_id_value(wire, value))
        elif wire == 2 and fixed64 and len(value) % 8 == 0:
            values.extend(struct.unpack(f"<{len(value) // 8}Q", value))
        elif wire == 2:
            from .catalog.worlds import _read_packed_varints

            values.extend(_read_packed_varints(value))
    return values


def _sim_content(member: bytes) -> TraySimContent:
    try:
        parts = (_path_ids(member, (21, 1, 5, 1), fixed64=True)  # Every outfit.
                 + _path_ids(member, (28, 5, 1, 1), fixed64=False)
                 + _path_ids(member, (28, 6, 1, 1), fixed64=False))
        skin = _path_ids(member, (10,), fixed64=False)
        traits = _path_ids(member, (30, 10, 1), fixed64=False)
        skills = _path_ids(member, (30, 13, 1, 1), fixed64=False)
    except Sims4SDKError as exc:
        raise ModPackageError(f"unreadable Sim data: {exc}") from exc
    return TraySimContent(
        _sim_id(member),
        tuple(dict.fromkeys(part for part in parts if part)),
        skin[0] if skin and skin[0] else None,
        tuple(dict.fromkeys(traits)),
        tuple(dict.fromkeys(skills)),
    )


def _drop_fields(data: bytes, numbers) -> bytes:
    output = bytearray()
    end = 0
    for number, _, _, start, end in _iter_field_spans(data):
        if number not in numbers:
            output.extend(data[start:end])
    output.extend(data[end:])
    return bytes(output)


def _set_id_field(data: bytes, number: int, value: int) -> bytes:
    """Set an ID field, keeping its wire type, or add it as fixed64."""
    wire = next((kind for tag, kind, _ in iter_fields(data) if tag == number and kind in (0, 1)), 1)
    output = bytearray()
    end = 0
    written = False
    for tag, _, _, start, end in _iter_field_spans(data):
        if tag != number:
            output.extend(data[start:end])
        elif not written:
            output.extend(_encode_id(number, wire, value))
            written = True
    footer = data[end:]
    if not written:
        output.extend(_encode_id(number, wire, value))
    return bytes(output + footer)


def _derived_id(namespace: str, label: str, value: int) -> int:
    return fnv1_64(f"{namespace}:{label}:{value:016x}") or 1


def copy_tray_sims(
    household: bytes,
    *,
    namespace: str,
    sim_ids: Iterable[int] | None = None,
) -> TraySimCopy:
    """Prepare Sims from a Tray household for a starter household record.

    ``household`` is the content of a ``.householdbinary`` file. Each Sim is
    copied completely (appearance, genetics, outfits, voice, traits, likes,
    skills, careers, aspiration, pets) with a new ID derived from
    ``namespace`` and its Tray ID, so the same project exports the same IDs.
    Pick a namespace unique to your package. ``sim_ids`` selects Tray Sims;
    by default all are copied.

    Spouse, fiance, steady, relationship, family, and pregnancy links
    between copied Sims are rewritten to the new IDs. Links to other Sims are
    dropped and reported in ``dropped_links``. Cached zone, world and lot
    names and the premade template ID are removed. The Sim's stored
    household ID (field 4, which starter Sims also carry) is kept until the
    Sim joins an existing household.
    """
    if not isinstance(household, bytes):
        raise ModPackageError("expected the bytes of a .householdbinary file")
    if not isinstance(namespace, str) or not namespace.strip() or "\x00" in namespace:
        raise ModPackageError("namespace must be non-empty text without NULs")
    family = _tray_family(household)
    members = [value for number, wire, value in iter_fields(family) if (number, wire) == (6, 2)]
    by_id: dict[int, bytes] = {}
    for member in members:
        sim_id = _sim_id(member)
        if not sim_id or sim_id in by_id:
            raise ModPackageError("Tray household has a Sim without a unique ID")
        by_id[sim_id] = member
    wanted = list(by_id) if sim_ids is None else list(dict.fromkeys(sim_ids))
    missing = [sim_id for sim_id in wanted if sim_id not in by_id]
    if missing or not wanted:
        raise ModPackageError(f"Sim IDs are not in this Tray household: {missing}")
    mapping = {sim_id: _derived_id(namespace, "sim", sim_id) for sim_id in wanted}
    if len(set(mapping.values())) != len(mapping):
        raise ModPackageError("derived Sim IDs collide; choose another namespace")
    remapper = _Remapper(mapping)
    copied = tuple(remapper.member(by_id[sim_id]) for sim_id in wanted)
    fields = list(iter_fields(family))
    text = {number: value.decode("utf-8", "replace") for number, wire, value in fields
            if wire == 2 and number in (3, 11)}
    funds = next((value for number, wire, value in fields if (number, wire) == (4, 0)), None)
    return TraySimCopy(copied, mapping, tuple(remapper.dropped), tuple(map(_sim_content, copied)),
                       household_name=text.get(3, ""), household_description=text.get(11, ""),
                       funds=funds)


@dataclass(frozen=True)
class NewStarterHousehold:
    """A new starter household record, ready to place with :func:`move_starter_households`.

    ``resources`` holds the household record and the string tables for its
    name and description. The household only appears in a new save once a
    plan places it on a lot or, with ``None``, without one.
    """

    household_id: int
    resources: tuple[tuple[ResourceKey, bytes], ...]
    name_key: int
    description_key: int
    region_id: Optional[int] = None

    @property
    def record_key(self) -> ResourceKey:
        return self.resources[0][0]


def _strings(namespace: str, texts: Mapping[str, str], locales) -> tuple[dict[str, int], list]:
    codes = sorted(set(LOCALE_CODES if locales is None else locales))
    if not codes or any(code not in LOCALE_CODES for code in codes):
        raise ModPackageError("locales must be known STBL locale codes")
    keys = {label: fnv1_32(f"{namespace}:{label}") for label in texts}
    table = StringTable.from_entries({keys[label]: value for label, value in texts.items()}).to_bytes()
    base = fnv1_64(namespace) & 0x00FFFFFFFFFFFFFF
    return keys, [(ResourceKey(STRING_TABLE_TYPE_ID, 0, code << 56 | base), table) for code in codes]


def _template_record(world: WorldData) -> tuple[ResourceKey, bytes]:
    """Pick a game record to copy the record layout from: version 2, smallest first."""
    candidates = sorted(
        ((len(record.raw), key, record.raw) for key, record in world.household_resources.items()
         if record.raw[:4] == b"\x02\0\0\0" and record.members),
        key=lambda item: (item[0], item[1]))
    if not candidates:
        raise ModPackageError("the world data has no version 2 starter household to copy the layout from")
    return candidates[0][1], candidates[0][2]


# Household fields that link the template record to its own played state
# (they are 0 in records such as the Straud template).
_HOUSEHOLD_LINKS = frozenset({8, 13, 26})


def new_starter_household(
    world: WorldData,
    members: TraySimCopy | Sequence[bytes],
    *,
    namespace: str,
    name: str | None = None,
    description: str | None = None,
    funds: int | None = None,
    member_edits: Mapping[int, StarterMemberEdit] | None = None,
    region_id: int | None = None,
    locales: Iterable[int] | None = None,
) -> NewStarterHousehold:
    """Create a starter household record for a new save.

    ``members`` are copied Tray Sims. ``name``, ``description`` and ``funds``
    default to the Tray household's. The household ID is derived from
    ``namespace``, so pick one unique to the household and your package; it
    stays the same across exports. ``region_id`` is the home world
    (``WorldLot.region_id``) used when the household has no lot. The record
    copies the layout of the smallest version 2 record in ``world`` (use
    clean game data), drops its members, points its household and
    last-played-Sim fields at the new household, and clears fields 8, 13
    and 26 that tie it to the template's own history.
    """
    copy = members if isinstance(members, TraySimCopy) else None
    added = list(copy.members if copy else members)
    if not added:
        raise ModPackageError("a new household needs at least one Sim")
    if not isinstance(namespace, str) or not namespace.strip() or "\x00" in namespace:
        raise ModPackageError("namespace must be non-empty text without NULs")
    name = name if name is not None else (copy.household_name if copy else None)
    description = description if description is not None else (copy.household_description if copy else "")
    funds = funds if funds is not None else (copy.funds if copy and copy.funds is not None else 20000)
    if name is None:
        raise ModPackageError("supply a household name")
    _text(name, "household name", allow_empty=False)
    _text(description, "household description", allow_empty=True)
    household_id = fnv1_64(f"{namespace}:household") or 1
    template_key, template = _template_record(world)
    header_size, payload, end = _household_payload(template)
    household = _message(payload, 1, required=True)
    template_id = template_key.instance
    # Keep the record's own fields but no members, and point fields that
    # held the template's household ID at the new one.
    kept = bytearray()
    stop = 0
    for number, wire, value, start, stop in _iter_field_spans(household):
        if number == 6:
            continue
        if number in _HOUSEHOLD_LINKS and wire in (0, 1):
            kept.extend(_encode_id(number, wire, 0))
        elif wire in (0, 1) and _id_value(wire, value) == template_id:
            kept.extend(_encode_id(number, wire, household_id))
        else:
            kept.extend(household[start:stop])
    kept.extend(household[stop:])
    household = _edit_household(bytes(kept), name=name, description=description, funds=funds,
                                members=member_edits, add_members=added)
    # The payload names the household's last played Sim, a member in every
    # game record, and field 5 mirrors household field 8.
    payload_fields: dict[int, tuple[int, int | bytes]] = {1: (2, household)}
    for number, wire, value in iter_fields(payload):
        if (number, wire) == (3, 0):
            payload_fields[3] = (0, _sim_id(added[0]))
        elif (number, wire) == (5, 0):
            payload_fields[5] = (0, 0)
    updated = _replace_fields(payload, payload_fields)
    record = (template[:header_size - 4] + struct.pack("<I", len(updated)) + updated
              + template[end:])
    keys, tables = _strings(f"sims4_sdk:new_household:{household_id:016x}",
                            {"name": name, "description": description}, locales)
    if region_id is not None:
        _uint64(region_id, "region IDs")
    return NewStarterHousehold(
        household_id,
        ((ResourceKey(PREMADE_HOUSEHOLD_TYPE_ID, template_key.group, household_id), record), *tables),
        keys["name"], keys["description"], region_id,
    )


# ----------------------------------------------------------------------
# household placement plans
# ----------------------------------------------------------------------
_REGION_COUNT_OFFSET = 128
_MANIFEST_MARKER = 83
_MANIFEST_BLOCK = 114
# Byte 83 travels with a household between lots, as in the tested single
# move. It is not an occupancy flag: occupied apartments store 0 and
# rentals 1. Baked households on ordinary lots store 2, which new or
# formerly lot-less households receive; lot-less manifests store 0.
_PLACED_MARKER = 2


def _region_manifests(data: bytes) -> list[int]:
    """Read the lot manifest IDs a version 12 region description lists."""
    if len(data) < _REGION_COUNT_OFFSET + 2 or int.from_bytes(data[:4], "little") != 12:
        raise ModPackageError("unsupported region description layout")
    count = data[_REGION_COUNT_OFFSET]
    if len(data) < _REGION_COUNT_OFFSET + 2 + 8 * count:
        raise ModPackageError("truncated region description")
    return list(struct.unpack_from(f"<{count}Q", data, _REGION_COUNT_OFFSET + 1))


def _write_region(data: bytes, manifests: Sequence[int]) -> bytes:
    if len(manifests) > 255:
        raise ModPackageError("a region description lists at most 255 households without a lot")
    old = data[_REGION_COUNT_OFFSET]
    tail = data[_REGION_COUNT_OFFSET + 1 + 8 * old:]
    return (data[:_REGION_COUNT_OFFSET] + bytes([len(manifests)])
            + struct.pack(f"<{len(manifests)}Q", *manifests) + tail)


def _manifest_block(data: bytes) -> tuple[int, bytes]:
    return data[_MANIFEST_MARKER], data[_MANIFEST_BLOCK:_MANIFEST_BLOCK + 16]


def _set_manifest_block(data: bytes, marker: int, block: bytes) -> bytes:
    return (data[:_MANIFEST_MARKER] + bytes([marker]) + data[_MANIFEST_MARKER + 1:_MANIFEST_BLOCK]
            + block + data[_MANIFEST_BLOCK + 16:])


def _is_v18(data: bytes) -> bool:
    return len(data) == 162 and data[:4] == b"\x12\0\0\0"


#: Venues a starter household can live on: both Residential venues, tiny
#: home and haunted house variants, Residential Rental (multi-unit), University
#: Housing, and penthouses. Apartment units use the Residential venue.
HOME_VENUE_IDS = frozenset({
    28614, 9199874835966321189, 229251, 252380, 341299, 208182, 149495, 227304, 365833,
})


def move_starter_households(
    world: WorldData,
    registry,
    moves: Mapping[int, WorldLot | None],
    *,
    new_households: Iterable[NewStarterHousehold] = (),
    home_venue_ids: Iterable[int] = HOME_VENUE_IDS,
) -> dict[ResourceKey, bytes]:
    """Check a whole plan of household placements and build its resources.

    ``moves`` maps starter household IDs (``WorldLot.starter_household_id``
    or :attr:`NewStarterHousehold.household_id`) to a destination lot from
    the clean ``registry``, or to ``None`` for no lot: the household stays
    in the save, in Manage Households, with its current world (or, for a new
    household, its ``region_id``) as home. Households that are not listed
    stay where they are, so swaps and chains work as long as the end state
    puts at most one household on each lot. Every new household must be
    listed.

    Returns every changed lot manifest and region description once, plus
    new lot manifests for households without a lot and the resources of
    ``new_households``, keyed by resource key. To also change a moved
    household's text, pass its destination manifest from the result to
    :func:`starter_household_text` and update the mapping with its output.
    """
    home_venues = frozenset(home_venue_ids)
    created = {household.household_id: household for household in new_households}
    if not moves:
        raise ModPackageError("supply at least one household move")
    unplaced = set(created) - set(moves)
    if unplaced:
        raise ModPackageError(f"new households need a destination or None: {sorted(unplaced)}")

    manifests: dict[ResourceKey, bytes] = {key: record.raw for key, record in world.lot_resources.items()}
    by_instance: dict[int, list[ResourceKey]] = {}
    for key in manifests:
        by_instance.setdefault(key.instance, []).append(key)
    regions: dict[ResourceKey, list[int]] = {}
    lotless_region: dict[int, ResourceKey] = {}
    for key, data in getattr(world, "geography", {}).items():
        if key.type_id != REGION_DESCRIPTION_TYPE_ID:
            continue
        try:
            regions[key] = _region_manifests(data)
        except ModPackageError:
            continue
        for manifest in regions[key]:
            lotless_region[manifest] = key

    # Where every starter household currently lives.
    homes: dict[int, ResourceKey] = {}
    for key, data in manifests.items():
        record = world.lot_resources[key]
        if record.household_id and _is_v18(data) and data[122:130] == record.household_id.to_bytes(8, "little"):
            homes.setdefault(record.household_id, key)
    lots_by_manifest = {lot.manifest_key: lot for lot in getattr(registry, "lots", ())
                        if lot.manifest_key is not None}

    original_regions = {key: list(value) for key, value in regions.items()}
    edited = dict(manifests)
    new_manifests: dict[ResourceKey, bytes] = {}
    occupied_at_end: dict[ResourceKey, int] = {}
    blocks: dict[int, tuple[int, bytes]] = {}
    for household_id in moves:
        _uint64(household_id, "household IDs")
        if household_id in created:
            household = created[household_id]
            blocks[household_id] = (_PLACED_MARKER, struct.pack("<IIQ", household.name_key,
                                                                household.description_key, household_id))
            continue
        origin = homes.get(household_id)
        if origin is None:
            raise ModPackageError(f"household {household_id} has no lot manifest to move from")
        blocks[household_id] = _manifest_block(manifests[origin])
        region = lotless_region.get(origin.instance)
        if region is not None:
            regions[region] = [item for item in regions[region] if item != origin.instance]
        else:
            edited[origin] = _set_manifest_block(edited[origin], 0, bytes(16))

    for household_id, destination in moves.items():
        marker, block = blocks[household_id]
        origin = homes.get(household_id)
        if origin is not None and origin.instance in lotless_region and destination is not None:
            marker = _PLACED_MARKER  # The game's lot-less manifests all store 0.
        if destination is None:
            origin = homes.get(household_id)
            region_key = lotless_region.get(origin.instance) if origin is not None else None
            if region_key is not None:
                regions[region_key].append(origin.instance)  # Stays without a lot.
                continue
            region_id = (created[household_id].region_id if household_id in created
                         else getattr(lots_by_manifest.get(origin), "region_id", None))
            region_key = next((key for key in regions if key.instance == region_id), None)
            if region_key is None:
                raise ModPackageError(f"no region description to list household {household_id} without a lot")
            template_key = next((key for manifest in original_regions[region_key]
                                 for key in by_instance.get(manifest, ())
                                 if _is_v18(manifests[key])), None)
            if template_key is None:
                # The manifest holds a per-world value (at byte 98), so copy
                # one from the same world.
                raise ModPackageError(f"world {region_id} lists no household without a lot to copy "
                                      "the manifest layout from")
            instance = fnv1_64(f"sims4_sdk:lotless:{household_id:016x}") or 1
            key = ResourceKey(LOT_MANIFEST_TYPE_ID, template_key.group, instance)
            new_manifests[key] = _set_manifest_block(manifests[template_key], 0, block)
            regions[region_key].append(instance)
            continue
        if not isinstance(destination, WorldLot):
            raise ModPackageError("destinations must be WorldLot values from the clean registry or None")
        key = destination.manifest_key
        if destination.zone_id is not None or key not in manifests or lots_by_manifest.get(key) is None:
            raise ModPackageError(f"{destination.name or destination.lot_id} is not a lot of the clean registry")
        if destination.venue_id not in home_venues or not _is_v18(manifests[key]):
            raise ModPackageError(f"{destination.name or destination.lot_id} is not a home lot")
        if key in occupied_at_end:
            raise ModPackageError(f"households {occupied_at_end[key]} and {household_id} "
                                  f"both end up on {destination.name or destination.lot_id}")
        occupied_at_end[key] = household_id
        edited[key] = _set_manifest_block(edited[key], marker, block)

    for key, household_id in occupied_at_end.items():
        if edited[key][122:130] != household_id.to_bytes(8, "little"):
            raise ModPackageError("internal error placing households")
    # A destination must be empty in the end state.
    staying = {key: record.household_id for key, record in world.lot_resources.items()
               if key in occupied_at_end and record.household_id and record.household_id not in moves}
    if staying:
        key, household_id = next(iter(staying.items()))
        lot = lots_by_manifest[key]
        raise ModPackageError(f"{lot.name or lot.lot_id} stays occupied by household {household_id}; "
                              "move that household too")

    result: dict[ResourceKey, bytes] = {}
    for household in created.values():
        result.update(household.resources)
    result.update((key, data) for key, data in edited.items() if data != manifests[key])
    result.update(new_manifests)
    geography = getattr(world, "geography", {})
    for key, listed in regions.items():
        if listed != original_regions[key]:
            result[key] = _write_region(geography[key], list(dict.fromkeys(listed)))
    return result


# ----------------------------------------------------------------------
# marker traits
# ----------------------------------------------------------------------
#: A base game hidden trait with only ``ages``, ``icon`` and ``trait_type``
#: (``trait_Freelancer_Career_Hidden_Unlocked_Meet``), valid for all ages.
MARKER_TRAIT_TEMPLATE_ID = 211942
_MARKER_FIELDS = ("ages", "species", "icon", "trait_type")


@dataclass(frozen=True)
class MarkerTrait:
    """A new hidden trait without gameplay effects, and its resources."""

    trait_id: int
    name: str
    resources: tuple[tuple[ResourceKey, bytes], ...]


def _rename_simdata(data: bytes, old_name: str, new_name: str) -> bytes:
    """Point the first table's name at a new string appended to the resource."""
    try:
        tables = DataTables.parse(data)
    except DataTableError as exc:
        raise ModPackageError(f"invalid trait SimData: {exc}") from exc
    if not tables.tables or tables.tables[0].name != old_name:
        raise ModPackageError("the SimData does not belong to the template trait")
    table = tables.tables[0]
    output = bytearray(data)
    while len(output) % 4:
        output.append(0)
    target = len(output)
    output += new_name.encode("utf-8") + b"\0"
    struct.pack_into("<i", output, table.name_offset_pos, target - table.name_offset_pos)
    # Keep the template's hashing convention for the table name.
    for transform in (str, str.lower):
        if table.name_hash == fnv1_32(transform(old_name)):
            struct.pack_into("<I", output, table.name_offset_pos + 4, fnv1_32(transform(new_name)))
            break
    return bytes(output)


def marker_trait(
    name: str,
    template: TuningElement,
    simdata: tuple[ResourceKey, bytes],
    *,
    group: int = 0,
) -> MarkerTrait:
    """Create a hidden trait that other mods and scripts can check for.

    The trait copies ``ages``, ``species``, ``icon`` and ``trait_type`` from
    a hidden template trait (:data:`MARKER_TRAIT_TEMPLATE_ID` is a good
    choice) and nothing else, so it has no gameplay effect. It sets
    ``min_lod_value`` to ``MINIMUM`` so it stays on Sims of households that
    have not been played. ``simdata`` is the template's SimData key and
    bytes; the copy goes under the new instance in the same group.

    The trait ID is the FNV-64 hash of ``name``, as in
    :func:`relationship_loot`; pick a name unique to your package. Give the
    trait to Sims with ``StarterMemberEdit.trait_ids``.
    """
    if not isinstance(name, str) or not name.strip() or "\x00" in name or not name.isprintable():
        raise ModPackageError("trait name must be non-empty printable text")
    if template.cls != "Trait" or template.tuning_type != "trait":
        raise ModPackageError("expected a trait tuning as the template")
    if (template.get_enum("trait_type") or "").upper() != "HIDDEN":
        raise ModPackageError("the template trait must be HIDDEN")
    key, data = simdata
    if key.type_id != SIMDATA_TYPE_ID or key.instance != template.instance_id or not isinstance(data, bytes):
        raise ModPackageError("expected the template trait's SimData key and bytes")
    trait_id = fnv1_64(name)
    source = _standalone(template.element, template.references)
    root = ET.Element("I", {"c": "Trait", "i": "trait", "m": source.get("m", "traits.traits"),
                            "n": name, "s": str(trait_id)})
    for field_name in _MARKER_FIELDS:
        root.extend(child for child in source if child.get("n") == field_name)
    ET.SubElement(root, "E", n="min_lod_value").text = "MINIMUM"
    return MarkerTrait(trait_id, name, (
        (ResourceKey(TRAIT_TUNING_TYPE_ID, group, trait_id), _xml(root)),
        (ResourceKey(SIMDATA_TYPE_ID, key.group, trait_id), _rename_simdata(data, template.name, name)),
    ))


#: CAS part and skin tone resource types.
CAS_PART_TYPE_ID = 0x034AEECB
SKIN_TONE_TYPE_ID = 0x0354796A


@dataclass(frozen=True)
class TraySimRequirements:
    """Which packs or custom content each copied Sim's content comes from.

    ``packs`` maps a new Sim ID to ``{pack: IDs}``. A pack is ``BASE``, a
    pack code such as ``EP12``, ``MOD`` for custom content, or ``MISSING``
    when no scanned package has the item. ``unavailable_packs`` lists pack
    codes the Sims need whose full pack folder is not installed: the game
    ships every pack's data in ``Delta`` folders, but a Sim only keeps
    content from packs the player owns. Without them, the Sim loses those
    traits and skills and is shown without those clothes or hair.
    """

    packs: Mapping[int, Mapping[str, tuple[int, ...]]]
    unavailable_packs: tuple[str, ...] = ()


def tray_sim_requirements(
    copy: TraySimCopy,
    packages: Iterable,
    tuning_sources: Mapping[int, object],
    *,
    installed_packs: Iterable[str] | None = None,
) -> TraySimRequirements:
    """Report the packs and custom content copied Tray Sims need.

    ``packages`` are :class:`~sims4_sdk.installation.PackageInfo` values,
    usually ``workspace.installation.packages`` (with mods for custom
    content). CAS parts and skin tones are looked up in their indexes; traits
    and skills in ``tuning_sources`` (``collected.sources``). Pass the
    installed pack codes as ``installed_packs`` (for example from
    :func:`sims4_sdk.paths.iter_pack_root_folders`) to fill
    ``unavailable_packs``.
    """
    from .core.dbpf import DBPF

    wanted = {CAS_PART_TYPE_ID: set(), SKIN_TONE_TYPE_ID: set()}
    for content in copy.content:
        wanted[CAS_PART_TYPE_ID].update(content.cas_part_ids)
        if content.skin_tone_id:
            wanted[SKIN_TONE_TYPE_ID].add(content.skin_tone_id)
    owners: dict[tuple[int, int], str] = {}
    for info in packages:
        try:
            package = DBPF(info.path)
        except (Sims4SDKError, OSError):
            continue
        label = "MOD" if info.is_mod else info.pack
        for entry in package.iter_entries_for_types(set(wanted)):
            identity = (entry.key.type_id, entry.key.instance)
            if entry.key.instance in wanted[entry.key.type_id] and not entry.is_null:
                # Prefer the base game, then the first pack that has it.
                if identity not in owners or label == "BASE":
                    owners[identity] = label

    def tuning_pack(instance: int) -> str:
        source = tuning_sources.get(instance)
        if source is None:
            return "MISSING"
        return "MOD" if getattr(source, "is_mod", False) else (getattr(source, "pack", None) or "MISSING")

    result: dict[int, dict[str, tuple[int, ...]]] = {}
    for content in copy.content:
        grouped: dict[str, list[int]] = {}
        items = [(owners.get((CAS_PART_TYPE_ID, part), "MISSING"), part) for part in content.cas_part_ids]
        if content.skin_tone_id:
            items.append((owners.get((SKIN_TONE_TYPE_ID, content.skin_tone_id), "MISSING"), content.skin_tone_id))
        items += [(tuning_pack(item), item) for item in (*content.trait_ids, *content.skill_ids)]
        for pack, item in items:
            grouped.setdefault(pack, []).append(item)
        result[content.sim_id] = {pack: tuple(ids) for pack, ids in sorted(grouped.items())}
    needed = {pack for packs in result.values() for pack in packs} - {"BASE", "MOD", "MISSING"}
    unavailable = () if installed_packs is None else tuple(sorted(needed - set(installed_packs)))
    return TraySimRequirements(result, unavailable)
