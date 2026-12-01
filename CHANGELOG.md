# Changelog

Every release lists what changed and, under **Breaking changes**, what you
need to adjust in your project when you update. Breaking changes ship without
deprecated aliases or fallbacks.

## 0.11.0

### Breaking changes

- Lot manifests in the known layouts (version 7 and 18) now read the
  household at its fixed offset, so households whose name or description
  key is 0 are found. This adds the households without a lot that region
  descriptions list to `WorldData.lot_resources`; `lot_registry()` lists
  no new lots because those manifests have no lot. The
  static cache version is now `source-resolved-10`; existing caches are
  rebuilt on first use.
- `CollectedPackageData.tuning_modules` holds every module tuning block,
  not only the relationship and lot trait modules.

### Added

- `copy_tray_sims` prepares Tray Sims for starter households: complete Sim
  data, stable new IDs per namespace, rewritten links between copied Sims,
  and a report of dropped links (`TraySimCopy`, `DroppedLink`).
  `TraySimCopy.content` and `tray_sim_requirements` report the packs and
  custom content each copied Sim needs (`TraySimContent`,
  `TraySimRequirements`, `CAS_PART_TYPE_ID`, `SKIN_TONE_TYPE_ID`).
- `starter_household_override(..., add_members=...)` adds Sims to an
  existing household together with the other edits, and checks the
  eight-member limit. Version 1 records are supported.
- `new_starter_household` creates a new household record and its text.
- `move_starter_households` places households as one checked plan: swaps,
  chains, no lot (through the region description), apartments, rentals,
  university housing, and new households. `HOME_VENUE_IDS` lists the home
  venues.
- `marker_trait` creates a hidden trait without effects that stays on
  unplayed Sims (`MarkerTrait`, `MARKER_TRAIT_TEMPLATE_ID`,
  `TRAIT_TUNING_TYPE_ID`).
- Public tuning reading: `TuningElement.resolved()`,
  `CombinedTuning.resolved_module()`, `resolve_references`, and
  `CollectedPackageData.tuning()` and `.module()`.
- `docs/lot-starting-builds.md`: where world lots store their starting
  building, the blueprint format, and an in-game test showing that a Mods
  package cannot replace it.

### Fixed

- `parse_premade_household` reads trait IDs stored one per field (wire
  type 0) as well as packed, and `StarterMemberEdit.trait_ids` keeps the
  encoding a record uses.

## 0.10.0

### Breaking changes

- `starter_household_override(..., sim_traits=...)` is removed. Pass
  `members={sim_id: StarterMemberEdit(trait_ids=[...])}` instead.
- `CollectedPackageData.relationship_modules` is renamed `tuning_modules`,
  and the `include_relationships` argument of `collect_package_data` is
  renamed `include_modules`. The mapping now also holds the lot trait module.
- `PremadeComposite` and `PremadeCompositeResult` are replaced by the shared
  `IndexedArtwork` and `ArtworkIndexResult` from `sims4_sdk.artwork_index`
  (still re-exported by `sims4_sdk.premade_artwork`). Fields are unchanged,
  plus a `shared` flag.
- The static cache version is now `source-resolved-9`; existing caches are
  rebuilt on first use.

### Added

- `StarterMemberEdit` for starter household members: trait list, skills (raw
  XP, merged), current careers, and primary aspiration track.
  `starter_household_override` also takes an inline `description`.
- `starter_household_text` sets the household name and description players
  see, through the lot manifest and new string tables.
- `relationship_loot` builds a loot that sets exact friendship and romance
  values and adds relationship bits, for use with
  `premade_relationship_override`.
- Lot traits and challenges: `LotTrait`, `Catalog.lot_traits`,
  `Catalog.lot_trait`, `Catalog.find_lot_traits`, and
  `Catalog.initial_lot_trait_ids`. `initial_lot_traits_override` changes the
  traits lots start with in a new save; it rewrites the module tuning and its
  compiled SimData (`LOT_TRAITS_SIMDATA_KEY`), which the game reads.
- `WorldLot.lot_trait_ids` and `WorldLot.house_description_id`;
  `SaveZone.lot_trait_ids` from the save's zone data.
- `LotThumbnailIndex` and `Sims4Workspace.lot_thumbnails()` for the static
  lot previews the game ships, with shared placeholder detection.
- `StringTable.to_bytes`, `SkillCurve.xp_for_level`, and `ACTION_TUNING_TYPE_ID`.
