# Mod packages and new-save overrides

`sims4_sdk.mods.write_package(path, resources)` builds a DBPF 2.1 package from
`(ResourceKey, bytes)` pairs. Use a new `.package` path in an existing directory
on a filesystem that supports hard links. The writer publishes the completed
package atomically and raises `FileExistsError` if the destination is taken.
Copy the result into the game's Mods folder and enable custom content and mods.
The package produced by this example requires no script or in-game command.

```python
from xml.etree import ElementTree as ET

from sims4_sdk import ResourceKey, Sims4Workspace
from sims4_sdk.catalog.lot_traits import LOT_TRAITS_MODULE, LOT_TRAITS_SIMDATA_KEY
from sims4_sdk.catalog.relationships import RELATIONSHIPS_MODULE
from sims4_sdk.catalog.worlds import StarterCareer, parse_premade_household
from sims4_sdk.skill_discovery import discover_skill_curves
from sims4_sdk.mods import (
    StarterMemberEdit,
    initial_lot_traits_override,
    premade_relationship_override,
    premade_template_override,
    relationship_loot,
    starter_household_override,
    starter_household_text,
    write_package,
)

ws = Sims4Workspace(include_mods=False)
static = ws.static_data()
collected = ws.extract_static().collected
key = ResourceKey(0xB3C438F0, 0, 0x01D9A0186BAD30CD)  # BFF
starter = ws.installation.find_resource(*key)
member = parse_premade_household(starter).members[0]
lot = next(lot for lot in ws.lot_registry().lots
           if lot.starter_household_id == key.instance)
manifest = static.world.lot_resources[lot.manifest_key]
curves = discover_skill_curves(ws.installation.packages)
painting = curves.for_skill(ws.catalog.statistic(16700))
bella = collected.entries[469189]
loot_key, loot = relationship_loot("my_mod:Bella_Nancy_Rivals",
                                   friendship=-40, bit_ids=[])

write_package("new-save.package", [
    starter_household_override(key, starter, funds=76543, members={
        member.sim_id: StarterMemberEdit(
            skills={16700: painting.xp_for_level(4)},
            careers=[StarterCareer(career_id=27930, track_id=27936, track_level=2)],
            aspiration_track_id=27896,
        ),
    }),
    *starter_household_text((lot.manifest_key, manifest.raw),
                            name="Best Friends", description="Two friends, one house."),
    premade_template_override(bella, {
        "_traits": ET.fromstring('<U><L n="explicit"><T>16857</T></L>'
                                 '<T n="num_random">0</T></U>'),
    }),
    (loot_key, loot),
    premade_relationship_override(collected.tuning_modules[RELATIONSHIPS_MODULE], {
        (469189, 468090): loot_key.instance,  # Bella, Nancy
    }),
    *initial_lot_traits_override(
        collected.tuning_modules[LOT_TRAITS_MODULE],
        ws.installation.find_resource(*LOT_TRAITS_SIMDATA_KEY),
        {lot.house_description_id: [ws.catalog.lot_trait("zoneModifier_lotTrait_Homey").id]},
    ),
])
```

The IDs above are illustrative; look them up in `ws.catalog` for your build.

- **Starter households** use the resource's full key. The helper updates
  funds, the inline name and description, and existing members. `members`
  maps the member's stored `sim_id` (from
  `parse_premade_household(starter).members`) to a `StarterMemberEdit`:
  - `trait_ids` replaces the complete trait list. Preserve age, species,
    preference, and other internal traits.
  - `skills` maps skill IDs to raw XP, the unit the record stores. Unlisted
    skills stay; `None` removes one. Convert levels with
    `SkillCurve.xp_for_level`. Base game skills store 100 XP for level 1.
  - `careers` replaces the current careers (an empty list removes them).
    `track_level` is 0-based; `display_level` defaults to `track_level + 1`.
    Career history and the other fields of an existing entry for the same
    career are kept.
  - `aspiration_track_id` sets the primary aspiration track.
- **Displayed household text** comes from the lot manifest (the house
  description), not the household record: only two shipped records carry an
  inline description at all. `starter_household_text` points the manifest at
  new strings and returns the edited manifest plus one string table per
  locale. To move a household and rename it, pass the destination manifest
  returned by `move_starter_household`.
- **Sim and household tuning** takes a source `TuningElement` and a mapping of
  top-level tunable names to XML nodes. This supports fields such as
  `_skills`, `career_level`, `primary_aspiration`, `occult`, and a tuning
  household's `_household_members` and `_household_relationship`. Copy the
  shape and value types from the installed game. Use the group for the target
  resource, with group 0 as the default.
- **Cross-household relationships** use ordered Sim template ID pairs and a
  relationship loot ID. A `None` value removes that pair. The helper writes
  the full relationship module and preserves other pairs and family fixups.
  Use an existing loot or build one with `relationship_loot`, which sets exact
  friendship and romance values (-100 to 100) and adds relationship bits. The
  module only accepts Sim templates (`PremadeSimTemplate`), so this cannot
  link Sims of classic households that have no template; those start without
  cross-household relationships.
- **Starting lot traits** for a new save come from the
  `INITIAL_ZONE_MODIFIERS` module tuning, keyed by house description ID
  (`WorldLot.house_description_id`). The game assigns them from the compiled
  client copy of that module (`LOT_TRAITS_SIMDATA_KEY`), not from the XML, so
  `initial_lot_traits_override` takes both and returns the XML plus the
  rebuilt SimData under both keys the game ships it at. It replaces the
  complete list for each listed lot and keeps every other lot. Read the
  defaults from `Catalog.initial_lot_trait_ids` and the available traits and
  challenges from `Catalog.lot_traits`.

## Tray Sims, new households, and placement plans

```python
from pathlib import Path

from sims4_sdk import Sims4Workspace
from sims4_sdk.mods import (
    StarterMemberEdit, copy_tray_sims, move_starter_households,
    new_starter_household, starter_household_override, write_package,
)

ws = Sims4Workspace(include_mods=False)
world = ws.static_data().world
registry = ws.lot_registry()
tray = ws.user_dir / "Tray"

# Add three Tray vampires to an existing household, with edits in the same call.
vampires = copy_tray_sims((tray / "0x00000000!0x0efc162432e70119.householdbinary").read_bytes(),
                          namespace="my_mod:straud_vampires")
straud = registry.lot("Straud Mansion").starter_household_id
key = next(key for key in world.household_resources if key.instance == straud)
resources = dict([starter_household_override(
    key, world.household_resources[key].raw, funds=50000, add_members=vampires.members,
    members={vampires.sim_ids[tray_id]: StarterMemberEdit(skills={16700: 1540.0})
             for tray_id in vampires.sim_ids},
)])
print(vampires.dropped_links)  # Links to Tray Sims that were not copied.

# A new household on a vacant lot, one without a lot, and a household moved off its lot.
couple = new_starter_household(world, copy_tray_sims(couple_bytes, namespace="my_mod:alto"),
                               namespace="my_mod:alto", funds=20000)
parents = new_starter_household(world, copy_tray_sims(parents_bytes, namespace="my_mod:alto_parents"),
                                namespace="my_mod:alto_parents", name="Alto",
                                region_id=registry.lot("Brook Bungalow").region_id)
resources.update(move_starter_households(world, registry, {
    couple.household_id: registry.lot("Brook Bungalow"),
    parents.household_id: None,
    registry.lot("Pancakes' Place").starter_household_id: None,  # Moves out, keeps no lot.
}, new_households=[couple, parents]))
write_package("households.package", resources.items())
```

- **`copy_tray_sims`** copies each Sim's message from a `.householdbinary`
  as it is: appearance, genetics, outfits, body, voice, traits, likes,
  skills, careers, aspiration and pets. Every Sim gets an ID derived from
  `namespace` and its Tray ID, so the same project exports the same package.
  Spouse, fiance, steady, relationship, genealogy and pregnancy links
  between copied Sims follow the new IDs; links to other Sims are dropped
  and listed in `dropped_links`. Cached zone, world and lot names and the
  premade template ID are removed. Other played-save data in the gameplay
  message (field 47) is kept.
- **`starter_household_override(..., add_members=...)`** appends the copied
  Sims; `members` edits apply to them too, so one override carries all
  changes to a record. Added Sims take the household ID that the record's
  members store. A household holds at most eight Sims and pets. Records of
  version 0, 1 and 2 are supported; others raise `ModPackageError`.
- **`new_starter_household`** builds a record from the layout of a game
  record (its household ID, last played Sim and history links point at the
  new household) plus string tables for the name and description. It is
  only loaded once a plan places it.
- **`move_starter_households`** checks the whole end state of a plan:
  swaps, chains, moving onto a lot another move frees, moving apartment,
  rental and university households, and `None` for no lot. A household
  without a lot is listed in its world's region description through a lot
  manifest copied from another household without a lot in the same world,
  and still shows in Manage Households. It refuses two households on one
  lot, a lot that stays occupied, and destinations that are not home lots
  (`HOME_VENUE_IDS`). It returns each changed manifest and region
  description once, keyed by resource key; region overrides keep every
  listed ID and combine all changes to a region.
- **Sim IDs in game:** the IDs are stable in the package, but the game gives
  every Sim of a starter household a new ID when it creates a save (this
  happens to the game's own premade Sims too). Find copied Sims in a save by
  name, or through their household's `premade_household_id`.
- **Packs and custom content:** `copy.content` lists each Sim's CAS parts
  (all outfits and body data), skin tone, traits and skills, and
  `tray_sim_requirements(copy, ws.installation.packages,
  ws.extract_static().collected.sources, installed_packs=[...])` groups them
  by pack (`BASE`, a pack code, `MOD`, or `MISSING`). The game ships every
  pack's data in `Delta`, but in a new save a Sim keeps only content from
  packs the player owns: without them it loses those traits and skills and
  appears without that hair or clothing. Pass the codes of the installed
  pack folders (`iter_pack_root_folders`) to get `unavailable_packs`.

## Marker traits

```python
from sims4_sdk import ResourceKey
from sims4_sdk.core.resource_types import SIMDATA_TYPE_ID
from sims4_sdk.mods import MARKER_TRAIT_TEMPLATE_ID, marker_trait

collected = ws.extract_static().collected  # Also used for tuning below.
template = collected.tuning(MARKER_TRAIT_TEMPLATE_ID)
# Trait SimData lives in group 0x005FDD0C.
simdata_key = ResourceKey(SIMDATA_TYPE_ID, 0x005FDD0C, MARKER_TRAIT_TEMPLATE_ID)
trait = marker_trait("my_mod:trait_PRSO_Marker", template,
                     (simdata_key, ws.installation.find_resource(*simdata_key)))
resources.update(trait.resources)
# Then StarterMemberEdit(trait_ids=[*member.trait_ids, trait.trait_id])
```

The trait copies only `ages`, `species`, `icon` and `trait_type` from a
hidden template and sets `min_lod_value` to `MINIMUM`, so it stays on Sims
of unplayed households. The SimData is the template's, renamed.

## Reading tuning

`collected.tuning(id_or_name)` returns a `TuningElement`, and
`TuningElement.resolved()` a standalone copy with every reference inlined.
`collected.module(name)` does the same for any module tuning block, such as
`dynasty.dynasty_tunings`; `CombinedTuning.resolved_module(name)` and
`resolve_references` are the lower-level forms.

Export against the intended game patch and installed packs. Overrides of the
same resource key can conflict, including two packages that edit different
pairs in the relationship module. Combine changes for each resource before
exporting and test the package using a fresh save. For game verification, see
the [startup smoke test](../examples/startup_smoke/README.md). The smoke test
covers member edits, household text, generated loots, and starting lot
traits.
