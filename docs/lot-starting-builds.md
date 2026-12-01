# Lot starting builds (research notes)

These notes answer the first step of the request to start new saves with
Tray builds on chosen lots. **The SDK does not offer this yet.** Nothing
below has been tested in game; the findings come from reading an installed
game (base game plus the packs under `Delta`) in December 2026.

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

## Feasibility

A Tray build could become a lot's starting build only by **converting** it:

- **Architecture:** prefix the blueprint's `LDNB` with its length. Unknown:
  whether `0xA691F240` is required, whether the extra record types are
  accepted, and how lot size, rotation, terrain, the venue record and the
  u64-pair table must be adjusted.
- **Objects:** turn the blueprint's binary objects into the `lot_objects`
  text format. The field numbers differ from saves (position is field 3 in
  blueprints, 5 in saves; the definition ID may be field 15) and some
  blueprint data (such as field 21) may have no text equivalent.
- **Loading:** it is unproven that a Mods package can override resources
  that ship inside `.world` files.

Before any converter is written, test in a fresh save that a Mods package
with a small edit of one lot's `0x91568FD8` resource (same key) changes the
lot. If the game ignores it, this route is closed and Tray builds still have
to be placed from the Gallery. If it works, decode a real Tray `.blueprint`
of the same lot size and compare it with the world pair.
