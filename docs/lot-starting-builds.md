# Tray builds in a new game

Studio can let players assign local Library builds to specific world lots,
including lots with an existing house. A Studio-generated `.ts4script` can
install prepared building data before the first world map opens in the regular
**New Game** flow. Players use Create a Sim and choose a lot as usual, with
Studio closed.

## What worked in the game

On game build **1.130.87.1020**, a script installed the furnished Comfy Cubby
build at Crick Cabana before the first Willow Creek map. The map priced the lot
at §18,590, up from the stock §13,268. Furnished move-in left §1,410 from the
standard §20,000 starting funds. The replacement architecture, furniture, and
landscaping were present on first arrival. The lot was still named Crick
Cabana. The map and move-in dialog kept their stock art. Preview replacement
is outside the scope of this feature.

## Studio export

1. List the player's local Library with `workspace.tray_lots()` and the
   installed destinations with `workspace.lot_registry()`. Display the Tray
   title and any preview alongside the destination's world, size, and venue.
   The [lot registry guide](world-and-tray-lots.md) shows those APIs.
2. Store one assignment per physical `WorldLot.lot_id`. Keep the expected
   `world_id`, `lot_description_id`, and `lot_template_id` as checks against
   the destination in the game. Store the Tray identifier for display and
   diagnostics. Resolve the save's `zone_id` when the game creates the world,
   since two saves can assign different zone IDs to the same physical lot.
3. For an initial implementation, accept complete Tray lots with the same
   width, depth, and venue as a uniquely identified, vacant residential
   destination. Surface unknown dimensions, venues, or pack requirements for
   review. Validate required packs and custom content in the game profile used
   to prepare the build. Test rotations, occupied lots, apartments, and venue
   changes before offering them as supported options.

### Prepare a Tray build with the game

Studio can use the installed game to turn the selected Tray files into a
saved building during export. Studio runs a preparation job in a disposable
profile. The exported mod uses the resulting data in the player's real
New Game.

1. Make a preparation job with the Tray identifier, destination identifiers,
   expected game build, and a fresh output slot in the disposable profile.
   Stage the selected lot's `.trayitem`, `.blueprint`, and available
   `.bpi` files in its Tray directory. Keep only the selected blueprint in
   the job's Library initially so selection can require exactly one match.
   Include required packs and custom content in the preparation game.
2. Load a disposable donor world and resolve its destination `zone_id` from
   the same physical lot ID used by the assignment. A path for an editable
   lot is the game's Manage Worlds action
   `CallGameService("EditLotInBuildBuy", {householdId: "0", lotInstanceId: zoneId})`.
   The installed UI passes `NeighborhoodLotData.zoneInstanceId` to that call.
   The prototype successfully prepared Crick Cabana with a test household
   living on the destination and the lot already loaded in Live Mode. Give a
   staging household sufficient funds when using that path. Wait for
   `Zone.on_loading_screen_animation_finished` on the intended zone before
   requesting placement.
3. Use a client UI bridge in the preparation mod. The server script can send
   a named message using
   `Distributor.instance().add_op_with_no_owner(SendUIMessage("StudioPrepareLot"))`.
   The client listens after the in-game Game Tray widget initializes.
   `SendUIMessage` carries a name, so generate the client's job configuration
   at export or stage one blueprint per preparation run. In that client,
   use the same local Library query and placement service as the game:

   ```actionscript
   var filter:ExchangeFilter = new ExchangeFilter(
       ExchangeShareMode.LIBRARY, {type: ExchangeData.TYPE_BLUEPRINT}
   );
   filter.bIncludeModded = true;
   var items:Object = CommunicationManager.CallGameService(
       "GetTrayItems", filter.ToObjectMySaves()
   );
   // Select the sole staged blueprint, or match the exact expected local ID.
   // Stop on zero or multiple matches.
   CommunicationManager.CallGameService("BBApplyBlueprint", {
       blueprintId: selectedItem.id,
       bFurnished: true,
       bKeepVenueType: true
   });
   ```

   Use the game-returned ID directly. Keep the whole identifier as a string
   where applicable. The working one-lot bridge passed
   `"0x04080989289100ae"`, which is also the Tray filename instance for
   that fixture. Skip title-only matching when a Library contains duplicates.
4. On the script side, watch
   `build_buy.c_api_on_apply_blueprint_lot_begin(zone_id)` and
   `build_buy.c_api_on_apply_blueprint_lot_end(zone_id)`. Both callbacks
   arrived for the intended zone in the Live Mode test. Allow any in-game
   placement prompt to finish. Once the build is applied, request a save in
   the disposable slot with
   `save_to_new_slot(slot_id, slot_name, 0, False)` from
   `server_commands.persistence_commands`. Register the persistence service's
   `add_manual_save_complete_callback(callback)` before requesting it. That
   callback takes no arguments and fires for a successful manual save.
   Check for the expected output file and read its destination resource
   before marking the job complete. Use a deadline and retain the placement
   or save error when the job does not finish.
5. Extract the building bytes with the SDK reader below. Bundle only the
   selected build data and the destination assignment in the exported mod.
   Repeat per lot before adding batch preparation. An export can reuse a
   prepared result for the same Tray content, physical destination, game
   build, and required content.

The Live Mode bridge, placement callbacks, and game-written donor save were
verified together for Comfy Cubby. A separate probe resolved the selected lot
through `GetTrayItems`. Starting the disposable game from Studio, automatically
opening each editable destination, and joining those pieces into a batch job
are integration work. The simple fallback is to let the player place the build
furnished from My Library on the intended physical lot in a disposable save,
then select that save in Studio.

The saved building is a `FileSerialization_pb2.ZoneObjectData` protobuf.
Its DBPF resource type is `0x00000006`, group `0`, with the donor zone ID
as the instance. Use the complete resource so the game retains the saved
architecture and object data. The existing SDK can retrieve it directly:

```python
from sims4_sdk.core import DBPF, ResourceKey
from sims4_sdk.save import read_save


def read_donor_lot(donor_path, destination):
    donor = read_save(donor_path)
    matches = [
        zone for zone in donor.zones.values()
        if zone.lot_id == destination.lot_id
        and zone.world_id == destination.world_id
        and zone.lot_description_id == destination.lot_description_id
        and zone.lot_template_id == destination.lot_template_id
    ]
    if len(matches) != 1:
        raise ValueError("Expected one matching destination in the donor save")

    zone = matches[0]
    with DBPF(donor_path) as package:
        return package.read_resource(ResourceKey(0x06, 0, zone.zone_id))
```

## Apply the build during New Game

Compile the script using the Python bytecode version bundled with the target
game build. Include the assignments and building payloads in the `.ts4script`
export. The one-lot proof used a script mod for placement without a placement
dialog. Studio can still export its usual `.package` for starter households
and other tuning overrides.

Use the game's actual New Game transition to scope the work to a newly
generated world. In the proof, a wrapper on
`PersistenceService.get_save_game_data_proto()` saw all 59 new-save zones
before the first world selector opened. It called the original method, matched
Crick Cabana by physical lot ID `1064509568`, then passed the building to the
same native persistence operation used by the game's `Zone.save_zone()`:

```python
from protocolbuffers import FileSerialization_pb2
import persistence_module


def save_starting_build(zone, building_bytes):
    building = FileSerialization_pb2.ZoneObjectData()
    building.ParseFromString(building_bytes)
    building.zone_id = zone.zone_id
    return persistence_module.run_persistence_operation(
        persistence_module.PersistenceOpType.kPersistenceOpSaveZoneObjects,
        building, 0, None,
    )
```

The call returned `True` in the test. The next map reflected the replacement's
value, and an in-game save contained the replacement under the new zone ID.
The remap was verified for this building on the same physical lot. Support for
builds with additional embedded zone references requires checking those
references during preparation and remapping them where appropriate.

### Detect generation before applying

A follow-up trace on **1.130.87.1020** loaded an ordinary save, returned to
the main menu, started New Game in the same process, then saved and resumed
that game before move-in. The persistence hook observed these stages:

| Action | `SaveGameData.guid` | Zone count |
| --- | ---: | ---: |
| Process startup, empty persistence data | 0 | 0 |
| Startup read of the existing world | 2928017408 | 59 |
| New Game before Create a Sim completed | 3015442442 | 0 |
| After Create a Sim, before the first world selector | 3015442442 | 59 |

Both populated records lacked a slot ID and an active household in this
trace. Resuming the pre-move-in save reached the world selector with the
same household and produced no new empty-world GUID in the trace. The zone
count is specific to the installed worlds. The signal to use is the same
nonzero GUID going from empty to populated during world creation.

Implement a small state machine on the Python side:

1. Wrap `services.on_enter_main_menu()` to clear any pending generation ID.
   Keep the set of populated GUIDs already observed during this process.
   When entering the menu, also index the GUIDs of loadable saves in the
   active profile, including recovery copies. A narrow DBPF read of
   `SaveGameData` (type `0x0D`) is sufficient. The runtime can parse it
   with the game's `FileSerialization_pb2.SaveGameData` class. Take the
   snapshot before Create a Sim, while the scratch save still belongs to
   the previous session. If the save inventory is unavailable, skip
   automatic application for that transition.
2. Call the original `get_save_game_data_proto()` first. Remember a
   candidate generation GUID only if it is nonzero, the zone list is empty,
   and the GUID is absent from both sets in step 1. Ignore the initial
   all-zero read. Treat a populated GUID without its own prior empty phase
   as an existing world. A different populated GUID also invalidates a
   pending candidate.
3. On the first populated read for the candidate GUID, consume the candidate
   and mark that GUID handled **before** calling native persistence. This
   protects against re-entrant or repeated callbacks. Validate the unique
   zone for each configured destination and apply once per matched lot.
   Log failures per lot. Return the original protobuf. Keep the in-process
   handled set when the player returns to the main menu so another session
   can arm only a different GUID.

```python
class NewWorldGate:
    def __init__(self):
        self.saved_guids = None
        self.populated_guids = set()
        self.pending_guid = None

    def enter_main_menu(self, saved_guids):
        # None means inventory failed. An empty set means no saves were found.
        self.saved_guids = None if saved_guids is None else set(saved_guids)
        self.pending_guid = None

    def take_new_world(self, proto):
        if proto is None:
            return False
        guid = proto.guid
        if proto.zones:
            first_population = guid not in self.populated_guids
            self.populated_guids.add(guid)
            matches = guid != 0 and guid == self.pending_guid
            self.pending_guid = None
            return matches and first_population
        if (
            self.saved_guids is not None
            and guid != 0
            and guid not in self.saved_guids
            and guid not in self.populated_guids
        ):
            self.pending_guid = guid
        elif guid != 0:
            self.pending_guid = None
        return False
```

In the persistence wrapper, apply assignments only when
`gate.take_new_world(proto)` returns true. If Studio supports importing saves
while the game is open, recheck loadable saves on disk before applying.
Exclude the current session's mutable scratch slot from that second check.

This gate distinguishes the observed world generation from the observed
save loads. It is a build-specific lifecycle signal. The trace did not
test scenarios or other modes that may also generate a fresh world. If
Studio must restrict the feature to the literal New Game button, gate it
on the client's `MainMenu_CreateNewGame` branch as well. A client acknowledgment
before the persistence hook is still unverified, so the script-only route
should be described as applying to freshly generated worlds on validated
game builds.

## Player workflow and acceptance checks

The player selects a Library build and destination in Studio. If automatic
preparation is available, Studio runs the disposable game job during export.
The player can also supply a donor save. They put the exported `.ts4script`
into their Sims 4 Mods folder with **Script Mods Allowed** enabled. After
restarting the game they choose **New Game**, create a Sim, and move in at
the displayed furnished price.

Before shipping, verify two assignments in one new world, a second New Game
in the same session, cancellation from Create a Sim, and loading both a
normal save and a pre-move-in save with the mod installed. Check the lot price
on the first map before visiting either lot. Verify the furnished architecture
and objects on first arrival and after a save and reload. Test a failed
assignment alongside a valid one.
If the UI is meant to show the Tray title, verify the zone name on the first
map as well. If the export also contains existing starter-household or
lot-trait overrides, test their interaction with the new buildings.

## SDK and implementation boundaries

The donor-save route uses existing SDK APIs for browsing, validation inputs,
and extracting raw resources. Studio owns assignment validation and export.
The script mod owns the in-game New Game hook. The SDK can stay read-only for
this route.

A direct Tray-to-building converter is optional if Studio uses the game to
prepare the payloads. The SDK currently treats `.blueprint` contents as opaque.
The prototype inspection found an LDNB architecture bundle and an object
list in the Tray blueprint, with a different layout from the native saved
building and object records. A future SDK converter would need to produce
and validate complete `ZoneObjectData` against game-generated examples before
Studio could use it in place of donor saves.

The original lot-manifest experiments are useful controls. The lot manifest
instance identifies the house description, and its `lot_template_id` points
to the pair of building resources in the installed `.world` files.
Setting `pending_house_desc_id` on unvisited Brook Bungalow switched it to
Parkshore's stock building, with changes to the lot and description IDs.
A Mods package containing a new manifest and the copied building pair under
new keys changed the zone's template value but did not load the replacement
architecture. Overriding the existing building keys also failed in testing.
Calling the native map `PlaceBlueprint` service with a resolved local Tray
item and destination during initial home selection left the stock lot in
place. Saving `ZoneObjectData` through native persistence is the path verified
for placement before the map.
