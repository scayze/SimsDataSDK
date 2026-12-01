"""Build the save-independent static catalog from game/DLC/mod packages."""

from __future__ import annotations

import hashlib
from copy import deepcopy
import os
import pickle
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable, Optional

from ..core import (
    COMBINED_TUNING_TYPE_ID,
    DBPF,
    LOT_MANIFEST_TYPE_ID,
    PREMADE_HOUSEHOLD_TYPE_ID,
    TUNING_TYPE_ID,
    CombinedTuning,
    ResourceEntry,
    TuningElement,
)
from ..installation import Installation, PackageInfo, SIMINFO_TYPE_ID
from ..export import Serializable
from ..core.fnv import fnv1_32
from .models import (
    Aspiration,
    AspirationCategory,
    AspirationObjective,
    AspirationTrack,
    Career,
    CareerLevel,
    CareerTrack,
    Catalog,
    Milestone,
    Preference,
    RelationshipBit,
    StatisticDefinition,
    Trait,
    TuningCandidate,
    TuningSource,
)
from .strings import load_strings
from .diagnostics import ExtractionIssue
from .simdata_statistics import STATISTIC_SIMDATA_GROUP, statistic_from_simdata
from ..core.resource_types import (
    LOT_DESCRIPTION_TYPE_ID, REGION_DESCRIPTION_TYPE_ID, STREET_DESCRIPTION_TYPE_ID,
    SIMDATA_TYPE_ID, SIM_TEMPLATE_TYPE_ID,
)
from .values import TuningView
from .relationships import (
    FRIENDSHIP_TRACK_ID,
    ROMANCE_TRACK_ID,
    RelationshipTuningData,
    extract_relationship_tuning,
    has_interval_data,
)
from .lot_traits import extract_initial_lot_traits, extract_lot_traits
from .worlds import WorldData

__all__ = [
    "build_catalog",
    "collect_package_data",
    "extract_catalog",
    "resolve_catalog", "resolve_world_resources", "resolve_relationship_tuning", "WorldResource",
    "default_cache_dir",
    "cache_key",
]

ProgressCallback = Optional[Callable[[str], None]]

CACHE_VERSION = "source-resolved-10"

_MODEL_CLASSES = frozenset(
    {
        "Trait",
        "Preference",
        "Aspiration",
        "AspirationTrack",
        "AspirationCategory",
        "Career",
        "TunableCareerTrack",
        "CareerLevel",
        "DevelopmentalMilestone",
        "RelationshipBit",
        "Skill",
        "TunableSkill",
        "Statistic",
    }
)
# Individual XML tuning in mods may use the FNV-1 hash of its class as the
# resource type. Restrict this list to observed types; unknown types are not
# interpreted by guessing from arbitrary package bytes.
_MOD_XML_TYPES = frozenset(fnv1_32(name.lower()) for name in (
    "Trait", "Skill", "TunableSkill", "Statistic", "Career", "TunableCareerTrack",
    "Aspiration", "Milestone", "DevelopmentalMilestone", "Preference",
    "RelationshipBit", "OccultTrait", "Occult",
)) | {SIM_TEMPLATE_TYPE_ID}
#: Resource types the catalog build reads; everything else is skipped without
#: being materialised.
_GEOGRAPHY_TYPES = frozenset({LOT_DESCRIPTION_TYPE_ID, REGION_DESCRIPTION_TYPE_ID, STREET_DESCRIPTION_TYPE_ID})
_SCANNED_TYPES = _GEOGRAPHY_TYPES | frozenset(
    {
        COMBINED_TUNING_TYPE_ID,
        TUNING_TYPE_ID,
        PREMADE_HOUSEHOLD_TYPE_ID,
        LOT_MANIFEST_TYPE_ID,
        SIMINFO_TYPE_ID,
        SIMDATA_TYPE_ID,
    }
)

#: Module tuning kept whole so packages can override it.

_DAY_NAMES = ("SUNDAY", "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY")


def default_cache_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / ".cache"
    return root / "sims4-sdk" / "cache"


def cache_key(
    installation: Installation,
    packages: Iterable[PackageInfo],
    locale: str,
    *,
    strings_packages: Optional[Iterable[PackageInfo]] = None,
) -> str:
    digest = hashlib.sha256()
    digest.update(CACHE_VERSION.encode("utf-8"))
    digest.update(str(installation.install_dir).encode("utf-8"))
    digest.update(locale.encode("utf-8"))
    digest.update(str(installation.include_mods).encode("utf-8"))
    for label, sources in (("packages", packages), ("strings", strings_packages or ())):
        digest.update(label.encode("utf-8"))
        for info in sources:
            try:
                stat = info.path.stat()
                stamp = f"{stat.st_mtime_ns}:{stat.st_size}"
            except OSError:
                stamp = "missing"
            digest.update(f"{info.path}|{info.pack}|{info.is_mod}|{stamp}".encode("utf-8"))
    return digest.hexdigest()[:32]


def build_catalog(
    installation: Installation,
    packages: Optional[list[PackageInfo]] = None,
    *,
    use_cache: bool = True,
    cache_dir: str | Path | None = None,
    progress: ProgressCallback = None,
) -> Catalog:
    """Build (or load) the static catalog.

    Parameters
    ----------
    packages:
        Optional subset of packages to scan.  Strings are still loaded from the
        normal string packages so display names resolve.
    use_cache:
        Load/save a pickled catalog keyed by package mtimes and sizes.
    """
    selected = packages if packages is not None else installation.packages
    strings_packages = installation.string_packages
    key = cache_key(installation, selected, installation.locale, strings_packages=strings_packages)
    directory = Path(cache_dir) if cache_dir is not None else default_cache_dir()
    cache_file = directory / f"catalog-{key}.pkl"

    if use_cache and cache_file.exists():
        try:
            with cache_file.open("rb") as handle:
                cached = pickle.load(handle)
            if isinstance(cached, Catalog):
                if progress:
                    progress(f"loaded cached catalog {cache_file.name}")
                return cached
        except Exception:
            # Corrupt cache: fall through and rebuild.
            pass

    if progress:
        progress(f"loading strings for {installation.locale}")
    diagnostics: list[ExtractionIssue] = []
    strings = load_strings(installation, packages=strings_packages, diagnostics=diagnostics)
    if progress:
        progress(f"loaded {len(strings):,} strings")

    if progress:
        progress(f"scanning {len(selected)} tuning packages")
    collected = collect_package_data(selected, progress=progress, include_world=False)
    entries, sources = collected.entries, collected.sources
    if progress:
        progress(f"extracted {len(entries):,} tuning entries")

    catalog = extract_catalog(
        entries, sources, strings, relationship_tuning=resolve_relationship_tuning(collected)
    )
    catalog.tuning_overrides = collected.tuning_overrides
    add_simdata_statistics(catalog, collected, strings)
    catalog.diagnostics.extend(diagnostics)
    catalog.diagnostics.extend(collected.diagnostics)

    if progress:
        progress("linking catalog entries")
    catalog.finalize()

    if use_cache:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            with cache_file.open("wb") as handle:
                pickle.dump(catalog, handle, protocol=pickle.HIGHEST_PROTOCOL)
            if progress:
                progress(f"wrote cache {cache_file.name}")
        except OSError:
            pass

    return catalog


# ----------------------------------------------------------------------
# tuning collection
# ----------------------------------------------------------------------
@dataclass
class WorldResource(Serializable):
    """A supported world resource and the package entry it came from."""

    source: TuningSource
    data: bytes

    def to_dict(self, **options) -> dict:
        return {"source": self.source.to_dict(), "data": self.data.hex()}


@dataclass
class CollectedPackageData:
    """Tuning plus world resources collected from one package pass."""

    entries: dict[int, TuningElement] = field(default_factory=dict)
    sources: dict[int, TuningSource] = field(default_factory=dict)
    tuning_overrides: dict[int, list[TuningCandidate]] = field(default_factory=dict)
    simdata_statistics: dict[int, StatisticDefinition] = field(default_factory=dict)
    world_resources: list[WorldResource] = field(default_factory=list)
    tuning_modules: dict[str, CombinedTuning] = field(
        default_factory=dict, repr=False
    )
    relationship_track_sources: dict[int, TuningElement] = field(
        default_factory=dict, repr=False
    )
    #: SimInfo instance -> (package, index entry), collected in the same pass so
    #: pre-made Sim extraction does not have to re-open every package.
    siminfo_index: dict[int, tuple[PackageInfo, ResourceEntry]] = field(
        default_factory=dict, repr=False
    )
    diagnostics: list[ExtractionIssue] = field(default_factory=list)

    def tuning(self, key: int | str) -> Optional[TuningElement]:
        """Find the winning tuning by instance ID or name (exact, then case-insensitive).

        Call :meth:`TuningElement.resolved` for standalone XML with every
        reference inlined.
        """
        if isinstance(key, int):
            return self.entries.get(key)
        exact = [entry for entry in self.entries.values() if entry.name == key]
        if not exact:
            folded = key.casefold()
            exact = [entry for entry in self.entries.values() if entry.name.casefold() == folded]
        return exact[0] if len(exact) == 1 else None

    def module(self, name: str) -> Optional[ET.Element]:
        """Return a module tuning block (``<M n=...>``) with references inlined.

        Every module of the scanned packages is available, such as
        ``sims.dynasty.dynasty_tuning`` or ``careers.career_tuning``; the last
        package that defines a module wins, as in the game.
        """
        combined = self.tuning_modules.get(name)
        return None if combined is None else combined.resolved_module(name)


def add_simdata_statistics(catalog: Catalog, data: CollectedPackageData,
                           strings: dict[int, str]) -> None:
    """Add supported DATA-only definitions; never displace tuning XML."""
    for instance, definition in data.simdata_statistics.items():
        if instance in data.entries:
            continue
        raw = definition.display_name_raw
        label = strings.get(int(raw, 16)) if raw else None
        catalog.statistics[instance] = replace(deepcopy(definition), display_name=label)


def collect_package_data(
    packages: Iterable[PackageInfo],
    *,
    progress: ProgressCallback = None,
    include_world: bool = True,
    include_modules: bool = True,
    include_siminfo: bool = True,
) -> CollectedPackageData:
    """Open every package once and collect tuning and world resources."""
    data = CollectedPackageData()
    # Several packs ship the same Combined Tuning blob in both their
    # ``SimulationPreload`` and ``SimulationDeltaBuild0`` packages.  Parsing
    # the DATA tables is the most expensive part of a cold build, so reuse the
    # parsed object when the raw bytes are identical.
    combined_cache: dict[bytes, CombinedTuning] = {}

    def add_tuning(tuning: TuningElement, source: TuningSource) -> None:
        instance = tuning.instance_id
        previous = data.entries.get(instance)
        if previous is not None:
            history = data.tuning_overrides.get(instance)
            if history is None:
                history = [TuningCandidate(previous.name, previous.cls, data.sources[instance])]
                data.tuning_overrides[instance] = history
            history.append(TuningCandidate(tuning.name, tuning.cls, source))
        data.entries[instance] = tuning
        data.sources[instance] = source

    for info in packages:
        if progress:
            progress(f"  {info.label}: {info.path.name}")
        try:
            package = DBPF(info.path)
        except Exception as exc:
            data.diagnostics.append(ExtractionIssue.from_exception(
                "package_open", exc, package_path=str(info.path), recoverable=True
            ))
            continue

        source = TuningSource(
            package=str(info.path.name),
            pack=info.pack,
            is_mod=info.is_mod,
            path=str(info.path),
        )

        combined_blobs: list[tuple[bytes, TuningSource]] = []
        # One pass over the index: the entry lists are millions of rows long, so
        # filtering them once saves a full scan per resource type.
        scanned_types = _SCANNED_TYPES | _MOD_XML_TYPES if info.is_mod else _SCANNED_TYPES
        for entry in package.iter_entries_for_types(scanned_types):
            type_id = entry.key.type_id
            entry_source = replace(source, resource_key=entry.key)
            if type_id == COMBINED_TUNING_TYPE_ID:
                try:
                    combined_blobs.append((DBPF.read_entry(package.path, entry), entry_source))
                except Exception as exc:
                    data.diagnostics.append(ExtractionIssue.from_exception(
                        "resource_read", exc, package_path=str(info.path), resource_key=entry.key,
                        recoverable=True,
                    ))
                    continue
            elif type_id == TUNING_TYPE_ID or (info.is_mod and type_id in _MOD_XML_TYPES):
                # Individual tuning XML resources (common in mods).
                try:
                    raw = DBPF.read_entry(package.path, entry)
                    text = raw.decode("utf-8-sig", errors="replace")
                    try:
                        combined = CombinedTuning.from_xml(text)
                    except Exception:
                        # Some mods ship several top-level <I> elements.
                        combined = CombinedTuning.from_xml(f"<root>{text}</root>")
                except Exception as exc:
                    data.diagnostics.append(ExtractionIssue.from_exception(
                        "tuning_read", exc, package_path=str(info.path), resource_key=entry.key,
                        recoverable=True,
                    ))
                    continue
                if include_modules:
                    for module_name in combined.modules:
                        data.tuning_modules[module_name] = combined
                for tuning in combined:
                    try:
                        if tuning.instance_id == 0 and len(combined.entries) == 1:
                            # An individual resource's key identifies its single
                            # definition when the optional XML s attribute is absent.
                            tuning._instance_id = entry.key.instance
                        if tuning.instance_id == 0:
                            raise ValueError("tuning has no instance ID")
                        add_tuning(tuning, entry_source)
                    except (ValueError, TypeError) as exc:
                        data.diagnostics.append(ExtractionIssue.from_exception(
                            "tuning_identity", exc, package_path=str(info.path),
                            resource_key=entry.key, recoverable=True,
                        ))
            elif type_id == PREMADE_HOUSEHOLD_TYPE_ID:
                if include_world:
                    try:
                        raw = DBPF.read_entry(package.path, entry)
                    except Exception as exc:
                        data.diagnostics.append(ExtractionIssue.from_exception(
                            "resource_read", exc, package_path=str(info.path), resource_key=entry.key,
                            recoverable=True,
                        ))
                    else:
                        data.world_resources.append(WorldResource(entry_source, raw))
            elif type_id == LOT_MANIFEST_TYPE_ID or type_id in _GEOGRAPHY_TYPES:
                if include_world:
                    try:
                        raw = DBPF.read_entry(package.path, entry)
                    except Exception as exc:
                        data.diagnostics.append(ExtractionIssue.from_exception(
                            "resource_read", exc, package_path=str(info.path), resource_key=entry.key,
                            recoverable=True,
                        ))
                    else:
                        data.world_resources.append(WorldResource(entry_source, raw))
            elif type_id == SIMINFO_TYPE_ID:
                if include_siminfo:
                    data.siminfo_index[entry.key.instance] = (info, entry)
            elif type_id == SIMDATA_TYPE_ID:
                # Retail statistics occupy a dedicated resource group. Mods
                # can use arbitrary groups, so examine all their SimData.
                if entry.is_null:
                    continue
                if not info.is_mod and entry.key.group != STATISTIC_SIMDATA_GROUP:
                    continue
                try:
                    raw = DBPF.read_entry(package.path, entry)
                    if (info.is_mod and entry.key.group != STATISTIC_SIMDATA_GROUP
                            and raw.startswith(b"DATA")
                            and not any(name in raw for name in
                                        (b"Skill\x00", b"TunableSkill\x00", b"Statistic\x00"))):
                        # Schema names are NUL-terminated DATA strings. This is
                        # only a prefilter; classification still uses schemas.
                        continue
                    definition = statistic_from_simdata(
                        raw, entry.key.instance, entry_source)
                except Exception as exc:
                    data.diagnostics.append(ExtractionIssue.from_exception(
                        "simdata_statistic", exc, package_path=str(info.path),
                        resource_key=entry.key, recoverable=True))
                    continue
                if definition is not None:
                    data.simdata_statistics[entry.key.instance] = definition

        # Combined tuning (the main source for retail packages) is applied after
        # the per-entry XML so that it wins within a package.
        for raw, entry_source in combined_blobs:
            content_key = hashlib.blake2b(raw, digest_size=16).digest()
            combined = combined_cache.get(content_key)
            if combined is None:
                try:
                    combined = CombinedTuning.parse(raw)
                except Exception as exc:
                    data.diagnostics.append(ExtractionIssue.from_exception(
                        "combined_tuning", exc, package_path=str(info.path),
                        resource_key=entry_source.resource_key, recoverable=True,
                    ))
                    continue
                combined_cache[content_key] = combined
            for tuning in combined:
                add_tuning(tuning, entry_source)
            if include_modules:
                for module_name in combined.modules:
                    data.tuning_modules[module_name] = combined
                for track_id in (FRIENDSHIP_TRACK_ID, ROMANCE_TRACK_ID):
                    element = combined.find_by_instance_id(track_id)
                    if element is not None and has_interval_data(element):
                        data.relationship_track_sources[track_id] = element

    # Retail packages frequently repeat entire combined tuning blobs. Keep
    # their candidates only for mod overrides and premade Sims, so most
    # retail repeats are discarded while Sim pack ambiguity stays visible.
    data.tuning_overrides = {
        instance: candidates for instance, candidates in data.tuning_overrides.items()
        if any(candidate.source.is_mod or candidate.tuning_class == "PremadeSimTemplate"
               for candidate in candidates)
    }
    return data


def resolve_world_resources(data: CollectedPackageData) -> WorldData:
    """Parse and link the collected household and lot resources."""
    world = WorldData()
    for resource in data.world_resources:
        key = resource.source.resource_key
        if key.type_id == PREMADE_HOUSEHOLD_TYPE_ID:
            world.add_household(key.instance, resource.data, resource.source)
        elif key.type_id == LOT_MANIFEST_TYPE_ID:
            world.add_lot(key.instance, resource.data, resource.source)
        elif key.type_id in _GEOGRAPHY_TYPES:
            if resource.data:
                world.geography[key] = resource.data
            else:
                world.geography.pop(key, None)
    return world.finalize()


def resolve_relationship_tuning(data: CollectedPackageData) -> RelationshipTuningData:
    """Interpret collected relationship modules and track tuning."""
    if data.tuning_modules:
        return extract_relationship_tuning(
            data.tuning_modules,
            data.entries,
            track_sources=data.relationship_track_sources,
        )
    return RelationshipTuningData()


# ----------------------------------------------------------------------
# model extraction
# ----------------------------------------------------------------------
def extract_catalog(
    entries: dict[int, TuningElement],
    sources: dict[int, TuningSource],
    strings: dict[int, str],
    *,
    relationship_tuning: Optional[RelationshipTuningData] = None,
    lot_traits_module: Optional[CombinedTuning] = None,
) -> Catalog:
    """Extract supported tuning fields without linking catalog records."""
    catalog = Catalog(strings=strings)
    _build_models(catalog, entries, sources, strings)
    _build_aspiration_objectives(catalog, entries, sources, strings)
    catalog.lot_traits = extract_lot_traits(entries, sources, strings)
    catalog.initial_lot_trait_ids = extract_initial_lot_traits(lot_traits_module)
    if relationship_tuning is not None:
        catalog.relationship_defaults = relationship_tuning.defaults
        catalog.premade_relationships = relationship_tuning.pairs
        catalog.family_fixups = relationship_tuning.family_fixups
        catalog.relationship_track_ranges = relationship_tuning.track_ranges
        catalog.steady_bit_id = relationship_tuning.steady_bit_id
        catalog.engagement_bit_id = relationship_tuning.engagement_bit_id
        catalog.marriage_bit_id = relationship_tuning.marriage_bit_id
        catalog.family_trope_ids = relationship_tuning.family_trope_ids
        catalog.romance_trope_ids = relationship_tuning.romance_trope_ids
    return catalog


def resolve_catalog(source: Catalog) -> Catalog:
    """Return a linked catalog while preserving the extracted records."""
    return deepcopy(source).finalize()


def _build_models(
    catalog: Catalog,
    entries: dict[int, TuningElement],
    sources: dict[int, TuningSource],
    strings: dict[int, str],
) -> None:
    for instance_id, entry in entries.items():
        source = sources.get(instance_id)
        cls = entry.cls
        catalog.tuning_names[instance_id] = entry.name
        catalog.tuning_classes[instance_id] = cls
        if cls not in _MODEL_CLASSES:
            continue
        try:
            view = TuningView(entry, strings)
            if cls == "Trait":
                catalog.traits[instance_id] = _build_trait(entry, view, source)
            elif cls == "Preference":
                catalog.preferences[instance_id] = _build_preference(entry, view, source)
            elif cls == "Aspiration":
                catalog.aspirations[instance_id] = _build_aspiration(entry, view, source)
            elif cls == "AspirationTrack":
                catalog.aspiration_tracks[instance_id] = _build_aspiration_track(
                    entry, view, source
                )
            elif cls == "AspirationCategory":
                catalog.aspiration_categories[instance_id] = _build_aspiration_category(
                    entry, view, source
                )
            elif cls == "Career":
                catalog.careers[instance_id] = _build_career(entry, view, source)
            elif cls == "TunableCareerTrack":
                catalog.career_tracks[instance_id] = _build_career_track(
                    entry, view, source
                )
            elif cls == "CareerLevel":
                catalog.career_levels[instance_id] = _build_career_level(
                    entry, view, source
                )
            elif cls == "DevelopmentalMilestone":
                catalog.milestones[instance_id] = _build_milestone(entry, view, source)
            elif cls == "RelationshipBit":
                catalog.relationship_bits[instance_id] = _build_relationship_bit(
                    entry, view, source
                )
            elif cls in {"Skill", "TunableSkill", "Statistic"}:
                catalog.statistics[instance_id] = _build_statistic(entry, view, source)
        except Exception as exc:  # keep one bad definition from aborting the scan
            catalog.errors.append(f"{entry.name} ({entry.cls}): {exc}")
            catalog.diagnostics.append(ExtractionIssue.from_exception(
                "catalog_model", exc, package_path=source.path if source else None,
                resource_key=source.resource_key if source else None, tuning_id=instance_id,
            ))


def _build_aspiration_objectives(catalog, entries, sources, strings) -> None:
    objective_ids = {oid for aspiration in catalog.aspirations.values()
                     for oid in aspiration.objective_ids}
    for oid in objective_ids:
        entry = entries.get(oid)
        if entry is None or entry.cls != "Objective":
            continue
        view = TuningView(entry, strings)
        test_type, payload = view.variant("objective_test")
        test = view.child("objective_test")
        expanded = _expanded_test(view, test) if test is not None else None
        skill_id, skill_level = _objective_skill_threshold(view, test_type, payload, entries)
        catalog.aspiration_objectives[oid] = AspirationObjective(
            id=oid, name=entry.name, display_text=view.text("display_text"),
            tooltip=view.text("tooltip"), test_type=test_type,
            test_xml=ET.tostring(expanded, encoding="unicode") if expanded is not None else None,
            skill_id=skill_id, skill_level=skill_level, source=sources.get(oid),
            test_tree=_test_tree(expanded) if expanded is not None else None,
        )


def _expanded_test(view, element, depth=0):
    # Retain unresolved references and their keys when resolution fails or cycles.
    if element.tag == "r":
        resolved = view.resolve(element) if depth < 32 else None
        if resolved is None or resolved.tag == "r":
            return deepcopy(element)
        expanded = _expanded_test(view, resolved, depth + 1)
        if element.get("n") is not None:
            expanded.set("n", element.get("n"))
        expanded.tail = element.tail
        return expanded
    result = ET.Element(element.tag, {k: v for k, v in element.attrib.items() if k != "x"})
    result.text = element.text
    result.tail = element.tail
    for child in element:
        result.append(_expanded_test(view, child, depth + 1))
    return result


def _test_tree(element):
    return {
        "tag": element.tag,
        "attributes": dict(element.attrib),
        "text": element.text,
        "tail": element.tail,
        "children": [_test_tree(child) for child in element],
    }


def _objective_skill_threshold(view, test_type, payload, entries):
    if test_type != "statistic" or payload is None:
        return None, None
    def child(parent, name):
        return next((item for item in parent if item.get("n") == name), None)
    stat_id = view.number_of(child(payload, "stat"))
    skill = entries.get(stat_id)
    if skill is None or skill.cls not in {"Skill", "TunableSkill"}:
        return None, None
    threshold = view.resolve(child(payload, "threshold"))
    if threshold is None or threshold.tag != "V" or threshold.get("t") != "value_threshold":
        return None, None
    threshold_data = view.resolve(child(threshold, "value_threshold"))
    if threshold_data is None:
        return None, None
    level = view.number_of(child(threshold_data, "value"))
    skill_view = TuningView(skill, view.strings)
    level_data = skill_view.resolved_child("level_data")
    if level is None or level_data is None:
        return None, None
    levels = set()
    for item in level_data:
        item = skill_view.resolve(item)
        if item is not None:
            levels.add(skill_view.number_of(child(item, "key")))
    return (stat_id, level) if level in levels else (None, None)


def _build_statistic(entry: TuningElement, view: TuningView, source) -> StatisticDefinition:
    label_field = next((name for name in ("stat_name", "display_name")
                        if view.raw_text(name) is not None), None)
    raw = view.raw_text(label_field) if label_field else None
    label = raw
    if raw and raw.lower().startswith("0x"):
        try:
            label = view.strings.get(int(raw, 16))
        except ValueError:
            label = None
    return StatisticDefinition(
        id=entry.instance_id, name=entry.name, tuning_class=entry.cls,
        is_skill=True if entry.cls in {"Skill", "TunableSkill"} else None,
        display_name=label, display_name_raw=raw, display_name_field=label_field,
        icon=view.raw_text("icon"),
        ages=view.list_enums("ages") if view.resolved_child("ages") is not None else None,
        skill_level_type=view.raw_text("skill_level_type"), source=source,
    )


def _build_trait(entry: TuningElement, view: TuningView, source) -> Trait:
    trait_type = view.enum("trait_type") or entry.tuning_type
    conflicting = view.list_numbers("conflicting_traits")
    if not conflicting:
        conflicting = view.list_numbers("opposite_traits")
    return Trait(
        id=entry.instance_id,
        name=entry.name,
        display_name=view.text("display_name")
        or view.text("display_name_gender_neutral")
        or entry.name,
        description=view.text("trait_description"),
        trait_type=trait_type,
        ages=view.list_enums("ages"),
        species=view.list_enums("species"),
        occults=view.list_enums("occults"),
        ui_category=view.variant("ui_category")[0],
        is_hidden=trait_type.upper() == "HIDDEN",
        icon=view.text("icon"),
        conflicting_trait_ids=conflicting,
        source=source,
    )


def _build_preference(entry: TuningElement, view: TuningView, source) -> Preference:
    return Preference(
        id=entry.instance_id,
        name=entry.name,
        display_name=view.text("display_name")
        or view.text("display_name_gender_neutral")
        or entry.name,
        description=view.text("trait_description"),
        preference_type=view.enum("trait_type") or "PREFERENCE",
        item=view.text("preference_item") or view.raw_text("preference_item"),
        ages=view.list_enums("ages"),
        species=view.list_enums("species"),
        conflicting_trait_ids=view.list_numbers("conflicting_traits"),
        source=source,
    )


def _build_aspiration(entry: TuningElement, view: TuningView, source) -> Aspiration:
    return Aspiration(
        id=entry.instance_id,
        name=entry.name,
        display_name=view.text("display_name") or entry.name,
        description=view.text("descriptive_text") or view.text("description"),
        valid_ages=view.list_enums("aspiration_valid_age_type"),
        objective_ids=view.list_numbers("objectives"),
        icon=view.text("icon"),
        source=source,
    )


def _build_aspiration_track(
    entry: TuningElement, view: TuningView, source
) -> AspirationTrack:
    return AspirationTrack(
        id=entry.instance_id,
        name=entry.name,
        display_name=view.text("display_text") or entry.name,
        description=view.text("description_text"),
        category_id=view.number("category"),
        aspiration_ids=_aspiration_ids(view),
        primary_trait_id=view.number("primary_trait"),
        reward_id=view.number("reward"),
        icon=view.text("icon"),
        source=source,
    )


def _aspiration_ids(view: TuningView) -> list[int]:
    element = view.resolved_child("aspirations")
    if element is None:
        return []
    ids: list[int] = []
    for item in element:
        resolved = view.resolve(item)
        if resolved is None:
            continue
        if resolved.tag == "U":
            value_element = next(
                (child for child in resolved if child.get("n") == "value"), None
            )
            number = view.number_of(value_element)
        else:
            number = view.number_of(resolved)
        if number is not None:
            ids.append(number)
    return ids


def _build_aspiration_category(
    entry: TuningElement, view: TuningView, source
) -> AspirationCategory:
    return AspirationCategory(
        id=entry.instance_id,
        name=entry.name,
        display_name=view.text("display_text") or entry.name,
        sort_order=view.number("ui_sort_order"),
        source=source,
    )


def _build_career(entry: TuningElement, view: TuningView, source) -> Career:
    return Career(
        id=entry.instance_id,
        name=entry.name,
        start_track_id=view.number("start_track"),
        category=view.raw_text("career_category"),
        source=source,
    )


def _build_career_track(
    entry: TuningElement, view: TuningView, source
) -> CareerTrack:
    return CareerTrack(
        id=entry.instance_id,
        name=entry.name,
        display_name=view.text("career_name") or entry.name,
        description=view.text("career_description"),
        level_ids=view.list_numbers("career_levels"),
        icon=view.text("icon"),
        source=source,
    )


def _build_career_level(
    entry: TuningElement, view: TuningView, source
) -> CareerLevel:
    pay_type, pay_payload = view.variant("pay_type")
    pay_per_hour = view.number_of(pay_payload)
    work_days, work_start, work_duration = _work_schedule(view)
    return CareerLevel(
        id=entry.instance_id,
        name=entry.name,
        title=view.text("title") or entry.name,
        description=view.text("title_description"),
        pay_per_hour=pay_per_hour,
        pay_type=pay_type,
        aspiration_id=view.number("aspiration"),
        promotion_reward_id=view.number("promotion_reward"),
        work_days=work_days,
        work_start_time=work_start,
        work_duration=work_duration,
        source=source,
    )


def _work_schedule(view: TuningView) -> tuple[list[str], Optional[int], Optional[int]]:
    element = view.resolved_child("work_schedule")
    if element is None:
        return [], None, None
    entries = element.find("L") if element.tag == "U" else element
    if entries is None:
        return [], None, None
    first = next(iter(entries), None)
    if first is None:
        return [], None, None
    first = view.resolve(first)
    if first is None:
        return [], None, None

    days: list[str] = []
    day_container = next((c for c in first if c.get("n") == "days_available"), None)
    day_container = view.resolve(day_container)
    if day_container is not None:
        for child in day_container:
            name = (child.get("n") or "").split(" ", 1)[-1]
            if name not in _DAY_NAMES:
                continue
            if view.flag_of(child):
                days.append(name)

    start = next((c for c in first if c.get("n") == "start_time"), None)
    duration = next((c for c in first if c.get("n") == "duration"), None)
    return days, view.number_of(start), view.number_of(duration)


def _build_milestone(entry: TuningElement, view: TuningView, source) -> Milestone:
    primary_type, _ = view.variant("is_primary_milestone")
    return Milestone(
        id=entry.instance_id,
        name=entry.name,
        display_name=view.text("name") or entry.name,
        description=view.text("unlocked_text") or view.text("unlocked_text_no_context"),
        category=view.raw_text("category") or view.text("category"),
        ages=view.list_enums("ages"),
        repeatable=view.flag("repeatable"),
        is_primary=primary_type not in (None, "False", "false"),
        goal_id=view.number("goal"),
        icon=view.text("icon"),
        unlocked_text=view.text("unlocked_text"),
        source=source,
    )


def _build_relationship_bit(
    entry: TuningElement, view: TuningView, source
) -> RelationshipBit:
    return RelationshipBit(
        id=entry.instance_id,
        name=entry.name,
        display_name=view.text("display_name") or entry.name,
        description=view.text("bit_description"),
        depth=view.number("depth"),
        visible=view.flag("visible", default=True),
        icon=view.text("icon"),
        triggered_track_id=view.number("triggered_track"),
        source=source,
    )
