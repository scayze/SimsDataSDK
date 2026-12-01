"""Tray Sims in starter households and household placement plans."""

import struct

import pytest

from sims4_sdk.catalog.lot_registry import LotRegistry, WorldLot
from sims4_sdk.catalog.worlds import WorldData, parse_lot_manifest, parse_premade_household
from sims4_sdk.core import ResourceKey
from sims4_sdk.core.resource_types import (
    LOT_MANIFEST_TYPE_ID, PREMADE_HOUSEHOLD_TYPE_ID, REGION_DESCRIPTION_TYPE_ID, STRING_TABLE_TYPE_ID,
)
from sims4_sdk.core.fnv import fnv1_32, fnv1_64
from sims4_sdk.core.stbl import StringTable
from sims4_sdk.mods import (
    DroppedLink,
    ModPackageError,
    StarterMemberEdit,
    copy_tray_sims,
    marker_trait,
    move_starter_households,
    new_starter_household,
    starter_household_override,
)
from sims4_sdk.save.protobuf import iter_fields
from test_worlds import _bytes_field, _fixed64_field, _varint_field

MOM, DAD, KID, CAT = 0x1111, 0x2222, 0x3333, 0x4444
OUTSIDER = 0x9999


def _relationship(target):
    return _bytes_field(1, _fixed64_field(1, target) + _bytes_field(3, b"\x05\x06"))


def _sim(sim_id, name, *, spouse=None, relationships=(), parents=(), traits_packed=True,
         pregnancy=(), steady=(), extra=b""):
    traits = (_bytes_field(1, bytes([10, 11])) if traits_packed
              else _varint_field(1, 10) + _varint_field(1, 11))
    attributes = (_bytes_field(1, b"".join(_relationship(target) for target in relationships))
                  + _bytes_field(10, traits)
                  + _bytes_field(14, b"".join(_bytes_field(1, _varint_field(1, kind) + _fixed64_field(2, parent))
                                              for kind, parent in parents))
                  + (_bytes_field(8, _bytes_field(2, struct.pack(f"<{len(pregnancy)}Q", *pregnancy)))
                     if pregnancy else b""))
    message = (_fixed64_field(1, sim_id) + _fixed64_field(2, 77) + _varint_field(3, 5)
               + _fixed64_field(4, 0xAAAA) + _bytes_field(5, name.encode())
               + _bytes_field(18, b"genetics-blob") + _bytes_field(25, b"Zone"))
    if spouse:
        message += _fixed64_field(15, spouse)
    message += _bytes_field(30, attributes) + _bytes_field(
        47, _fixed64_field(19, 0xAAAA) + _fixed64_field(20, 1234) + _varint_field(5, 1))
    if steady:
        message += _bytes_field(72, _bytes_field(1, struct.pack(f"<{len(steady)}Q", *steady)))
    return message + extra


def _tray_household():
    sims = [
        _sim(MOM, "Mom", spouse=DAD, relationships=(DAD, KID, OUTSIDER), pregnancy=(MOM, DAD),
             steady=(DAD,)),
        _sim(DAD, "Dad", spouse=MOM, relationships=(MOM, KID), pregnancy=(MOM, DAD), steady=(MOM,)),
        _sim(KID, "Kid", relationships=(MOM, DAD), parents=((0, MOM), (1, DAD)), traits_packed=False),
        _sim(CAT, "Cat", relationships=(MOM,)),
    ]
    family = (_varint_field(2, 0xAAAA) + _bytes_field(3, b"Tray Family") + _varint_field(4, 5000)
              + b"".join(_bytes_field(6, sim) for sim in sims) + _bytes_field(11, b"From the Tray"))
    payload = _bytes_field(1, family)
    trailer = b"\x01\0\0\0\0" + b"\xff\xd8\xff\xe0 image bytes"  # Some files store images here.
    body = struct.pack("<II", 0, len(payload)) + payload + trailer
    return struct.pack("<II", 2, len(body) + 4) + body


def _starter(*member_ids, version=2, household_id=0xB0B):
    members = b"".join(_bytes_field(6, _fixed64_field(1, sim_id) + _fixed64_field(4, household_id)
                                    + _bytes_field(5, b"Old")) for sim_id in member_ids)
    house = (_varint_field(1, 12282225454) + _varint_field(2, household_id) + _bytes_field(3, b"Straud")
             + _varint_field(4, 100) + members + _varint_field(8, 555) + _fixed64_field(26, 469187))
    payload = (_bytes_field(1, house) + _varint_field(2, 0) + _varint_field(3, member_ids[0])
               + _varint_field(5, 555))
    header = struct.pack("<I", version) + (bytes(8) if version == 2 else b"")
    return (ResourceKey(PREMADE_HOUSEHOLD_TYPE_ID, 0, household_id),
            header + struct.pack("<I", len(payload)) + payload)


def _member(record, sim_id):
    household = next(value for number, wire, value in iter_fields(record[16:] if record[:4] == b"\x02\0\0\0"
                                                                   else record[8:]) if number == 1)
    for number, wire, value in iter_fields(household):
        if number == 6 and int.from_bytes(next(v for n, w, v in iter_fields(value) if n == 1), "little") == sim_id:
            return {n: v for n, w, v in iter_fields(value)}
    raise KeyError(sim_id)


def test_parser_reads_unpacked_trait_ids():
    _, record = _starter(1)
    _, edited = starter_household_override(
        ResourceKey(PREMADE_HOUSEHOLD_TYPE_ID, 0, 1), record,
        add_members=copy_tray_sims(_tray_household(), namespace="t", sim_ids=[KID]).members)
    kid = parse_premade_household(edited).members[1]
    assert kid.trait_ids == [10, 11]


def test_copy_tray_sims_remaps_links_and_reports_dropped_ones():
    copy = copy_tray_sims(_tray_household(), namespace="my_mod:straud", sim_ids=[MOM, KID])
    again = copy_tray_sims(_tray_household(), namespace="my_mod:straud", sim_ids=[MOM, KID])
    assert copy.sim_ids == again.sim_ids and copy.members == again.members
    assert set(copy.sim_ids) == {MOM, KID} and len(set(copy.sim_ids.values())) == 2
    assert (copy.household_name, copy.household_description, copy.funds) == (
        "Tray Family", "From the Tray", 5000)
    mom, kid = copy.sim_ids[MOM], copy.sim_ids[KID]
    assert set(copy.dropped_links) == {
        DroppedLink(mom, "spouse", DAD), DroppedLink(mom, "relationship", DAD),
        DroppedLink(mom, "relationship", OUTSIDER), DroppedLink(kid, "relationship", DAD),
        DroppedLink(kid, "family", DAD), DroppedLink(mom, "pregnancy", DAD), DroppedLink(mom, "steady", DAD),
    }
    both = copy_tray_sims(_tray_household(), namespace="my_mod:straud", sim_ids=[MOM, DAD])
    mom_fields = {n: v for n, w, v in iter_fields(both.members[0])}
    assert struct.unpack("<Q", mom_fields[72][2:])[0] == both.sim_ids[DAD]
    pregnancy = next(v for n, w, v in iter_fields(mom_fields[30]) if n == 8)
    assert struct.unpack("<2Q", pregnancy[2:]) == (both.sim_ids[MOM], both.sim_ids[DAD])
    record = _bytes_field(1, b"".join(_bytes_field(6, member) for member in copy.members))
    parsed = parse_premade_household(struct.pack("<II", 0, len(record)) + record)
    mom_member, kid_member = parsed.members
    assert (mom_member.sim_id, mom_member.spouse_id) == (mom, None)
    assert [relation.target_id for relation in mom_member.relationships] == [kid]
    assert [relation.target_id for relation in kid_member.relationships] == [mom]
    assert [(relation.relation_type, relation.target_id) for relation in kid_member.relations] == [(0, mom)]
    fields = {number: value for number, wire, value in iter_fields(copy.members[0])}
    assert 2 not in fields and 3 not in fields and 25 not in fields and 72 not in fields
    assert not any(n == 8 for n, w, v in iter_fields(fields[30]))  # Pregnancy needs both parents.
    assert int.from_bytes(fields[4], "little") == 0xAAAA  # Kept until it joins a household.
    assert fields[18] == b"genetics-blob"  # Looks are copied as they are.
    assert {number for number, _, _ in iter_fields(fields[47])} == {19, 5}  # No template ID.

    with pytest.raises(ModPackageError, match="not in this Tray household"):
        copy_tray_sims(_tray_household(), namespace="x", sim_ids=[OUTSIDER])
    assert copy_tray_sims(_tray_household(), namespace="other").sim_ids[MOM] != mom


@pytest.mark.parametrize("version", [0, 1, 2])
def test_added_members_join_an_existing_household_with_edits(version):
    copy = copy_tray_sims(_tray_household(), namespace="my_mod:straud", sim_ids=[MOM, DAD, KID])
    key, record = _starter(0x500, version=version)
    _, edited = starter_household_override(
        key, record, funds=999, add_members=copy.members,
        members={0x500: StarterMemberEdit(aspiration_track_id=5),
                 copy.sim_ids[KID]: StarterMemberEdit(trait_ids=[12, 13])})
    parsed = parse_premade_household(edited)
    assert parsed.funds == 999
    assert [member.sim_id for member in parsed.members] == [0x500, *copy.sim_ids.values()]
    assert parsed.members[0].aspiration_track_id == 5
    assert parsed.members[3].trait_ids == [12, 13]
    # Unpacked trait lists keep their encoding.
    kid = _member(edited, copy.sim_ids[KID])
    assert [wire for number, wire, _ in iter_fields(next(v for n, w, v in iter_fields(kid[30]) if n == 10))] == [0, 0]
    # Added Sims take the household ID the record's members carry.
    assert int.from_bytes(kid[4], "little") == 0xB0B
    gameplay = {n: v for n, w, v in iter_fields(kid[47])}
    assert int.from_bytes(gameplay[19], "little") == 0xB0B

    full = copy_tray_sims(_tray_household(), namespace="other")
    key, crowded = _starter(*range(1, 6))
    with pytest.raises(ModPackageError, match="at most 8"):
        starter_household_override(key, crowded, add_members=full.members)
    with pytest.raises(ModPackageError, match="unique"):
        starter_household_override(key, record, add_members=[copy.members[0], copy.members[0]])
    with pytest.raises(ModPackageError, match="version 3"):
        starter_household_override(key, b"\x03" + record[1:], funds=1)


def _manifest(world, instance, household_id=0, *, name_key=0, description_key=0, marker=None,
              lot_description=0):
    data = bytearray(162)
    struct.pack_into("<II", data, 0, 18, 0x10 + instance)
    struct.pack_into("<Q", data, 106, lot_description)
    if household_id:
        data[83] = 2 if marker is None else marker
        struct.pack_into("<IIQ", data, 114, name_key or 3, description_key or 4, household_id)
    key = ResourceKey(LOT_MANIFEST_TYPE_ID, 0, instance)
    world.lot_resources[key] = parse_lot_manifest(bytes(data), instance=instance,
                                                  household_ids={household_id} - {0})
    return key


def _region(world, region_id, manifests):
    data = bytearray(140)
    struct.pack_into("<I", data, 0, 12)
    data[128] = len(manifests)
    body = struct.pack(f"<{len(manifests)}Q", *manifests) + b"\x01"
    data = bytes(data[:129]) + body
    key = ResourceKey(REGION_DESCRIPTION_TYPE_ID, 0, region_id)
    world.geography[key] = data
    return key


def _world():
    world = WorldData()
    lots = []
    for index, household in enumerate((0x601, 0x602, 0, 0x604), start=1):
        key = _manifest(world, index, household, lot_description=300 + index)
        venue = 28614 if index != 4 else 16874
        lots.append(WorldLot(200 + index, name=f"Lot {index}", region_id=98, venue_id=venue,
                             manifest_key=key, starter_household_id=household or None,
                             occupancy="occupied" if household else "vacant"))
    _manifest(world, 50, 0x650)  # Households without a lot.
    _manifest(world, 51, 0x651)
    _region(world, 98, [50])
    _region(world, 99, [51])
    _, template = _starter(0x700, household_id=0x700)
    world.add_household(0x700, template)
    world.household_resources[ResourceKey(PREMADE_HOUSEHOLD_TYPE_ID, 0, 0x700)] = world.households[0x700]
    return world, LotRegistry(lots)


def _occupant(resources, world, key):
    data = resources.get(key, world.lot_resources[key].raw if key in world.lot_resources else None)
    return struct.unpack_from("<Q", data, 122)[0]


def test_plan_swaps_chains_and_moves_households_off_their_lot():
    world, registry = _world()
    lot1, lot2, lot3, library = registry.lots
    resources = move_starter_households(world, registry, {0x601: lot2, 0x602: lot1})
    assert set(resources) == {lot1.manifest_key, lot2.manifest_key}
    assert _occupant(resources, world, lot1.manifest_key) == 0x602
    assert _occupant(resources, world, lot2.manifest_key) == 0x601

    resources = move_starter_households(world, registry, {0x601: lot2, 0x602: lot3})
    assert _occupant(resources, world, lot1.manifest_key) == 0
    assert resources[lot1.manifest_key][83] == 0
    assert (_occupant(resources, world, lot2.manifest_key), _occupant(resources, world, lot3.manifest_key)) == (
        0x601, 0x602)

    resources = move_starter_households(world, registry, {0x601: None, 0x650: lot1})
    region = ResourceKey(REGION_DESCRIPTION_TYPE_ID, 0, 98)
    listed = struct.unpack_from(f"<{resources[region][128]}Q", resources[region], 129)
    assert 50 not in listed and len(listed) == 1
    assert resources[region].endswith(b"\x01")
    lotless = ResourceKey(LOT_MANIFEST_TYPE_ID, 0, listed[0])
    assert _occupant(resources, world, lotless) == 0x601
    assert _occupant(resources, world, lot1.manifest_key) == 0x650

    with pytest.raises(ModPackageError, match="both end up"):
        move_starter_households(world, registry, {0x601: lot3, 0x602: lot3})
    with pytest.raises(ModPackageError, match="stays occupied"):
        move_starter_households(world, registry, {0x601: lot2})
    with pytest.raises(ModPackageError, match="not a home lot"):
        move_starter_households(world, registry, {0x601: library})


def test_new_household_on_a_lot_and_without_one():
    world, registry = _world()
    lot3 = registry.lots[2]
    copy = copy_tray_sims(_tray_household(), namespace="my_mod:alto")
    on_lot = new_starter_household(world, copy, namespace="my_mod:alto", funds=1234,
                                   member_edits={copy.sim_ids[KID]: StarterMemberEdit(aspiration_track_id=9)})
    again = new_starter_household(world, copy, namespace="my_mod:alto", funds=1234,
                                  member_edits={copy.sim_ids[KID]: StarterMemberEdit(aspiration_track_id=9)})
    assert on_lot == again
    record = parse_premade_household(on_lot.resources[0][1])
    assert (record.name, record.funds, len(record.members)) == ("Tray Family", 1234, 4)
    assert record.members[2].aspiration_track_id == 9
    payload = {n: v for n, w, v in iter_fields(on_lot.resources[0][1][16:])}
    household_message = {n: v for n, w, v in iter_fields(payload[1]) if n != 6}
    assert household_message[2] == on_lot.household_id
    assert (household_message[1], household_message[8], household_message[26]) == (12282225454, 0, bytes(8))
    assert (payload[3], payload[5]) == (copy.sim_ids[MOM], 0)
    tables = [resource for resource in on_lot.resources if resource[0].type_id == STRING_TABLE_TYPE_ID]
    assert StringTable.parse(tables[0][1])[on_lot.name_key] == "Tray Family"

    lotless = new_starter_household(world, copy_tray_sims(_tray_household(), namespace="b"),
                                    namespace="my_mod:second", name="Alto Parents", region_id=99)
    resources = move_starter_households(world, registry, {on_lot.household_id: lot3,
                                                          lotless.household_id: None},
                                        new_households=[on_lot, lotless])
    assert on_lot.record_key in resources and lotless.record_key in resources
    assert _occupant(resources, world, lot3.manifest_key) == on_lot.household_id
    name_key = struct.unpack_from("<I", resources[lot3.manifest_key], 114)[0]
    assert name_key == on_lot.name_key and resources[lot3.manifest_key][83] == 2
    region = resources[ResourceKey(REGION_DESCRIPTION_TYPE_ID, 0, 99)]
    (kept, listed) = struct.unpack_from("<2Q", region, 129)
    assert region[128] == 2 and kept == 51 and _occupant(resources, world, ResourceKey(LOT_MANIFEST_TYPE_ID, 0, listed)) == (
        lotless.household_id)

    with pytest.raises(ModPackageError, match="need a destination"):
        move_starter_households(world, registry, {0x601: None}, new_households=[on_lot])


def _trait_simdata(name):
    """A schemaless one-table DATA resource named after the trait."""
    data = bytearray(b"DATA" + struct.pack("<I", 0x100))
    data += struct.pack("<ii", 16, 1)  # table headers at byte 24, one table
    data += struct.pack("<ii", 0, 0)  # no schemas
    table = len(data)
    data += bytes(28)
    row = len(data)
    data += b"\x01\0\0\0"
    name_at = len(data)
    data += name.encode() + b"\0"
    struct.pack_into("<iIiIIiI", data, table, name_at - table, fnv1_32(name), -0x80000000, 3, 1,
                     row - (table + 20), 1)
    return bytes(data)


def test_marker_trait_copies_a_hidden_template_without_effects():
    from sims4_sdk.core.combined_tuning import CombinedTuning
    from sims4_sdk.core.data_tables import DataTables
    from sims4_sdk.core.resource_types import SIMDATA_TYPE_ID, TRAIT_TUNING_TYPE_ID
    import xml.etree.ElementTree as ET

    template = CombinedTuning.from_xml(
        '<R><g><L x="1"><E>ADULT</E><E>ELDER</E></L></g>'
        '<I c="Trait" i="trait" m="traits.traits" n="trait_Hidden_Template" s="211942">'
        '<r n="ages" x="1"/><T n="icon">2f7d0004:00000000:30f0846c783606f9</T>'
        '<E n="trait_type">HIDDEN</E><L n="buffs"><T>1</T></L></I></R>').entries[0]
    key = ResourceKey(SIMDATA_TYPE_ID, 0x005FDD0C, 211942)
    trait = marker_trait("my_mod:trait_Overhaul_Marker", template, (key, _trait_simdata("trait_Hidden_Template")))
    assert trait.trait_id == fnv1_64("my_mod:trait_Overhaul_Marker")
    (tuning_key, xml), (simdata_key, simdata) = trait.resources
    assert tuning_key == ResourceKey(TRAIT_TUNING_TYPE_ID, 0, trait.trait_id)
    assert simdata_key == ResourceKey(SIMDATA_TYPE_ID, 0x005FDD0C, trait.trait_id)
    root = ET.fromstring(xml)
    assert root.get("s") == str(trait.trait_id)
    assert [child.get("n") for child in root] == ["ages", "icon", "trait_type", "min_lod_value"]
    assert [item.text for item in root.find("L[@n='ages']")] == ["ADULT", "ELDER"]
    assert root.findtext("E[@n='min_lod_value']") == "MINIMUM"
    table = DataTables.parse(simdata).tables[0]
    assert (table.name, table.name_hash) == ("my_mod:trait_Overhaul_Marker", fnv1_32("my_mod:trait_Overhaul_Marker"))

    with pytest.raises(ModPackageError, match="does not belong"):
        marker_trait("x", template, (key, _trait_simdata("other")))


def test_copied_sims_report_their_content_and_packs(tmp_path):
    from types import SimpleNamespace

    from conftest import build_package
    from sims4_sdk.installation import PackageInfo
    from sims4_sdk.mods import CAS_PART_TYPE_ID, SKIN_TONE_TYPE_ID, tray_sim_requirements

    outfit = _bytes_field(1, _bytes_field(5, _bytes_field(1, struct.pack("<2Q", 0xA1, 0xB2))))
    body = _bytes_field(28, _bytes_field(5, _bytes_field(1, _bytes_field(1, bytes([0xC3, 0x01])))))
    extra = _varint_field(10, 0x5E) + _bytes_field(21, outfit) + body
    sim = _sim(MOM, "Mom", extra=extra)
    payload = _bytes_field(1, _bytes_field(6, sim))
    copy = copy_tray_sims(struct.pack("<II", 0, len(payload)) + payload, namespace="c")
    content = copy.content[0]
    assert content.sim_id == copy.sim_ids[MOM]
    assert (content.cas_part_ids, content.skin_tone_id, content.trait_ids) == ((0xA1, 0xB2, 0xC3), 0x5E, (10, 11))

    def package(name, resources):
        path = tmp_path / name
        path.write_bytes(build_package([{"type": kind, "group": 0, "instance": instance, "data": b"x"}
                                        for kind, instance in resources]))
        return path

    packages = [
        PackageInfo(package("base.package", [(CAS_PART_TYPE_ID, 0xA1), (SKIN_TONE_TYPE_ID, 0x5E)]), pack="BASE"),
        PackageInfo(package("ep12.package", [(CAS_PART_TYPE_ID, 0xA1), (CAS_PART_TYPE_ID, 0xB2)]), pack="EP12"),
    ]
    sources = {10: SimpleNamespace(pack="BASE", is_mod=False), 11: SimpleNamespace(pack="EP06", is_mod=False)}
    report = tray_sim_requirements(copy, packages, sources, installed_packs=["EP12"])
    assert report.packs[content.sim_id] == {"BASE": (0xA1, 0x5E, 10), "EP06": (11,), "EP12": (0xB2,),
                                            "MISSING": (0xC3,)}
    assert report.unavailable_packs == ("EP06",)
