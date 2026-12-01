# Lot starting builds (research notes)

These notes answer the request to start new saves with Tray builds on
chosen lots. **The SDK does not offer this: on game build 1.129.39.1030 a
Mods package cannot replace a lot's starting build** (see "In-game test").
The format findings come from an installed game (base game plus the pack
data under `Delta`) in December 2026.

## Where a world lot's building lives

The lot manifest (`0x729F6C4F`) names the lot's `lot_template_id` (a u64 at
byte 90 of the 162-byte layout, byte 54 of the 94-byte one). No resource
uses that ID as its instance, group, or low word. Instead, the world's
`.world` file under `Worlds/Areas` holds two group 0 resources per lot, both
at instance `fnv1_64("1-%08x" % lot_template_id)`:

| Type | Content |
| --- | --- |
| `0x12952634` | Architecture: a u32 length, then an `LDNB` record bundle (walls, floors, roofs, terrain paint, lot settings; the venue is the `0xE6BBD7DE` record). The SDK already reads the venue from it (`core/lot_architecture.py`). |
| `0x91568FD8` | Objects, as **text-format protobuf** (`lot_objects { id: … quat_pos { translation … orientation … } level … parent_id … slot_hash … object_state_idx … parent_type … parent_location … scale … object_def_guid64 … geo_state_id … }`). Empty for empty lots. |

All 107 installed `.world` files have one object resource for each
architecture resource (1,046 pairs). 8 architecture instances occur in two
files, so the key alone does not always identify one resource; the world
file does. No `.package` contains either type, and `Data/Client/Resource.cfg`
lists no `.world` files.

A played save stores each zone's current architecture (field 2) and binary
objects (field 3) in its type 6 zone record. In the one save checked, 27 of
59 zones still have architecture byte-identical to the `.world` LDNB, which
supports that new saves copy the `.world` pair. Only a fresh save can prove
it.

## Tray and Gallery blueprints

The 51 blueprints the game ships (`0x3924DE26`) decode the same way, and
Tray `.blueprint` files are expected to match (no Tray lot was available to
check):

1. u32 version (1), u32 length (total size − 8), then a raw **Snappy** block.
2. Inside: u32 magic `0xFEA1BAAD`, u32 version (2), u32 length, a binary
   protobuf with one field 2 entry per object, a table (u32 1, u32 count,
   count × (u64, u64), u32 0), then an `LDNB` bundle.
3. Every blueprint `LDNB` has 23 of the 24 record types of Brook Bungalow's
   world architecture (only `0xA691F240` is missing); some add up to ten more.

## Blueprint object fields

Matching 1,331 objects of 25 game blueprints with the same lots' world
objects (by object type) gives this mapping to the `lot_objects` text:

| Blueprint field | World field | Notes |
| --- | --- | --- |
| 3.1 / 3.2 | `translation` / `orientation` | all match within 0.01 |
| 5 | `level` | all match |
| 6 | `parent_id` | IDs differ; the parent's type matches |
| 7 | `slot_hash` | all match |
| 9 | `object_state_idx` | all match |
| 10 | `parent_type` | all match (0 or 1) |
| 12 | `light_color` | present on the same objects |
| 13 | `scale` | all match |
| 14 | `light_dimmer_value` | all match |
| 15 | `object_def_guid64` | used to pair the objects |

Unknown: field 16 (not `geo_state_id`, which is 0 for most world
objects), `parent_location` (blueprint field 11 is always 0), fields 19,
21 and 22, the second value of the u64-pair table, and the `0xA691F240`
architecture record (one 8-byte value, in 1,042 of 1,046 world lots).

In a save, each zone's type 6 record holds the architecture `LDNB` (field
2, without a length prefix) and the objects (field 3, one 3.1 entry per
object; 3.1.30 is the object definition ID). New saves contain such a
record for every zone, visited or not.

## In-game test

Three Mods packages replaced Brook Bungalow's two world resources under
their own keys (`0x12952634` and `0x91568FD8`, group 0, instance
`0x963966C4E4917BAB`): objects only (264 objects cut to 128 plus a new
bed), architecture only (Parkshore's, same 40×30 size), and a converted
Slipshod Mesquite blueprint (both resources). In each new save, Brook
Bungalow still had its 264 original objects and its original architecture,
and the map showed the original house. **The game ignores these overrides
in Mods packages.** Changing files in the game install or another loading
route were not tried, so Tray builds still have to be placed from the
Gallery; the converter could not be tested because the game never read
its output.
