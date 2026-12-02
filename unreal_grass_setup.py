"""
Builds LandscapeGrassType assets for the course, one per golf surface layer, from the exported FoliageTypes.

    py "<path>/unreal_grass_setup.py" --foliage-root D:/.../out_gui/foliage --landscape-root D:/.../out_gui/landscape

Run from the Unreal Editor's Python console. Audits by default; --commit creates the assets.

Why landscape grass and not instances. The exported FoliageTypes ask for up to 10,000 instances per 100 m
square, which over this 2.17 km course is tens of millions - spawning those as HISM would make the editor
unusable and is not how the original ran either. Unreal's landscape grass system generates grass on the GPU
from the landscape's own weightmap layers, with no instance data stored at all, and the original used the
same idea (GZMassiveGrassComponent driving FoliageTypes per surface). So the recovered data maps across
almost one to one: layer mask -> grass type, FoliageType Density -> GrassVariety density.

The units line up exactly, which is the reason this is worth doing rather than eyeballing: a FoliageType's
Density is instances per 1000x1000 uu, and a GrassVariety's density is instances per 10 m square, which is
the same 1000x1000 uu. The numbers transfer without a fudge factor.

What this does NOT do, deliberately. It does not edit the landscape material. Wiring a Landscape Grass
Output node means rewriting the graph that currently draws the whole course, the Python surface for material
graph surgery is thin, and a half-connected material is a black course. The manual steps are printed at the
end instead - four nodes, once, in the material editor.
"""

import argparse
import importlib.util
import json
import os
import sys

try:
    import unreal
except ImportError:
    sys.exit("run this inside the Unreal Editor's Python environment")

SCRIPT_VERSION = "2026-08-19.2"

# Grass meshes are found by folder first, then name - the same lesson the tree pass learned when a
# name-token list found 1 of the meshes actually present.
GRASS_FOLDERS = ("grass", "foliage", "vegetation", "plant")
GRASS_TOKENS = ("grass", "turf", "weed", "clover", "fescue", "sedge")
NOT_GRASS = ("billboard", "card", "impostor", "decal", "_lod", "collision", "wind_only")

OUTPUT_DIR = "/Game/Extracted/Grass"


def parse_args():
    p = argparse.ArgumentParser(prog="unreal_grass_setup.py")
    p.add_argument("--foliage-root", required=True, help="output of --types foliage")
    p.add_argument("--landscape-root", help="output of --types landscape, for the weightmap layer names")
    p.add_argument("--content-root", default="/Game/Extracted", help="where the imported meshes live")
    p.add_argument("--output-dir", default=OUTPUT_DIR, help=f"where to write the grass types ({OUTPUT_DIR})")
    p.add_argument("--map", action="append", default=[], metavar="TYPE=LAYER",
                   help="key a FoliageType to a layer by hand, repeatable. For the types whose names carry "
                        "no surface token - FT_LowGrass_Cut02 and friends - which the matcher cannot place "
                        "and must not guess at")
    p.add_argument("--density-scale", type=float, default=1.0,
                   help="multiply every recovered density by this (default 1.0). Start at 0.25 if the "
                        "viewport struggles; the shipped numbers are tuned for a console renderer")
    p.add_argument("--cull", type=int, default=10000,
                   help="end cull distance in uu (default 10000 = 100 m). Grass beyond this is not drawn")
    p.add_argument("--commit", action="store_true", help="create the assets; otherwise only report")
    return p.parse_args(sys.argv[1:])


def load_helpers():
    """foliage_plan's parsers, imported from beside this file so the tested readers are not duplicated."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "foliage_plan.py")
    if not os.path.isfile(path):
        sys.exit(f"foliage_plan.py must sit next to this script (looked in {os.path.dirname(path)})")
    spec = importlib.util.spec_from_file_location("foliage_plan", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def is_grass(path):
    lowered = path.split(".")[0].lower()
    name = lowered.rsplit("/", 1)[-1]
    if any(bad in name for bad in NOT_GRASS):
        return False
    folders = lowered.split("/")[:-1]
    if any(token in folder for folder in folders for token in GRASS_FOLDERS):
        return True
    return any(token in name for token in GRASS_TOKENS)


def find_meshes(content_root, log):
    """{lowercase asset name: StaticMesh} for every grass mesh in the project."""
    if not unreal.EditorAssetLibrary.does_directory_exist(content_root):
        sys.exit(f"content root {content_root} does not exist")
    meshes, folders = {}, {}
    for path in unreal.EditorAssetLibrary.list_assets(content_root, recursive=True, include_folder=False):
        package = path.split(".")[0]
        if not is_grass(package):
            continue
        asset = unreal.EditorAssetLibrary.load_asset(package)
        if isinstance(asset, unreal.StaticMesh):
            name = package.rsplit("/", 1)[-1]
            meshes[name.lower()] = asset
            parent = package.rsplit("/", 1)[0]
            folders[parent] = folders.get(parent, 0) + 1
    log(f"meshes   : {len(meshes)} grass static meshes across {len(folders)} folders")
    for folder, count in sorted(folders.items(), key=lambda kv: -kv[1])[:10]:
        log(f"           {count:>4}  {folder}")
    return meshes


def set_if_present(target, field, value, missing):
    """
    Assign a struct field, recording the ones this engine build does not expose.

    GrassVariety's fields have moved between engine versions (and several are PerPlatform wrappers). Setting
    them defensively means an older or newer build produces a slightly plainer grass type instead of an
    exception halfway through creating nine assets. `missing` may be None to attempt an assignment without
    recording a failure, for callers that have a fallback to try.
    """
    try:
        target.set_editor_property(field, value)
        return True
    except Exception:
        if missing is not None:
            missing.add(field)
        return False


def per_platform(kind, value):
    """A PerPlatform wrapper holding `value`, or None if this build has no such type."""
    factory = getattr(unreal, "PerPlatformFloat" if kind is float else "PerPlatformInt", None)
    if factory is None:
        return None
    value = kind(value)
    for attempt in (lambda: factory(default=value), lambda: factory(value)):
        try:
            return attempt()
        except Exception:
            continue
    try:
        wrapper = factory()
        wrapper.set_editor_property("default", value)
        return wrapper
    except Exception:
        return None


def set_number(target, field, value, kind, missing, wrapped):
    """
    Assign a numeric struct field, wrapping it if the engine declares it PerPlatform.

    UE 5.3 types GrassVariety's density as FPerPlatformFloat and its cull distances as FPerPlatformInt, so a
    bare number is refused. That silently cost the first run everything worth recovering: five grass types
    were created carrying the engine's default density instead of the shipped 500 to 10,000. Plain value
    first, since older builds take one, then the wrapper.
    """
    if set_if_present(target, field, kind(value), None):
        return True
    carrier = per_platform(kind, value)
    if carrier is not None and set_if_present(target, field, carrier, None):
        wrapped.add(field)
        return True
    missing.add(field)
    return False


def build_variety(mesh, density, scale_range, cull, missing, wrapped=None):
    wrapped = wrapped if wrapped is not None else set()
    variety = unreal.GrassVariety()
    set_if_present(variety, "grass_mesh", mesh, missing)
    set_number(variety, "grass_density", density, float, missing, wrapped)
    set_number(variety, "end_cull_distance", cull, int, missing, wrapped)
    set_number(variety, "start_cull_distance", int(cull * 0.75), int, missing, wrapped)
    set_if_present(variety, "random_rotation", True, missing)
    set_if_present(variety, "align_to_surface", True, missing)
    set_if_present(variety, "use_grid", True, missing)
    set_if_present(variety, "placement_jitter", 1.0, missing)
    low, high = scale_range
    set_if_present(variety, "scale_x", unreal.FloatInterval(low, high), missing)
    set_if_present(variety, "scale_y", unreal.FloatInterval(low, high), missing)
    set_if_present(variety, "scale_z", unreal.FloatInterval(low, high), missing)
    return variety


def disk_path(package):
    """
    Where a /Game package's .uasset file lives, or None if it cannot be worked out.

    Used to check that a save actually happened. unreal.EditorAssetLibrary.does_asset_exist is no help
    here - an asset created and never saved still exists as far as the registry is concerned, which is
    precisely the state this is meant to detect.
    """
    prefix = "/Game/"
    if not package.startswith(prefix):
        return None
    try:
        content = unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_content_dir())
    except Exception:
        return None
    return os.path.join(content, package[len(prefix):].replace("/", os.sep) + ".uasset")


def number_of(value):
    """The plain number inside a value that may be a PerPlatform wrapper, or None."""
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value.get_editor_property("default"))
    except Exception:
        return None


def readback_density(grass_type):
    """The density actually stored on a grass type's first variety, or None if it cannot be read."""
    try:
        varieties = grass_type.get_editor_property("grass_varieties") or []
        return number_of(varieties[0].get_editor_property("grass_density")) if varieties else None
    except Exception:
        return None


def plan(helpers, args, meshes, log):
    """[(layer, type name, mesh, density, scale range)] - one grass type per layer, densest type wins."""
    types = helpers.load_types(args.foliage_root)
    layers = helpers.weightmap_layers(args.landscape_root) if args.landscape_root else {}
    log(f"foliage  : {len(types)} exported FoliageTypes, {len(layers)} weightmap layers")
    if not layers:
        log("           no --landscape-root given, so layer matching is skipped and nothing can be keyed")
        return []
    # Print them: knowing there are nine is useless when deciding what to pass to --map.
    log(f"layers   : {', '.join(sorted(layers))}")

    # Hand mappings, checked against the real layer names so a typo fails loudly instead of silently
    # dropping the type it was meant to rescue.
    overrides = {}
    for entry in getattr(args, "map", []) or []:
        if "=" not in entry:
            sys.exit(f"--map needs TYPE=LAYER, got {entry!r}")
        type_name, layer_name = (part.strip() for part in entry.split("=", 1))
        match = next((l for l in layers if l.lower() == layer_name.lower()), None)
        if match is None:
            sys.exit(f"--map {entry}: no layer called {layer_name!r}. Available: {', '.join(sorted(layers))}")
        overrides[type_name.lower()] = match

    chosen = {}
    unmatched_layer, no_mesh, zero_density = [], [], []
    for name, props in types:
        density = float(props.get("Density") or 0.0)
        if density <= 0.0:
            zero_density.append(name)          # hand-painted, and its instances cooked out empty
            continue
        layer = overrides.get(name.lower())
        if layer is None:
            layer, _token = helpers.layer_for(name, layers.keys())
        if not layer:
            unmatched_layer.append(name)
            continue
        mesh_name = helpers.object_ref_name(props.get("Mesh") or props.get("StaticMesh") or {})
        mesh = meshes.get((mesh_name or "").lower())
        if mesh is None:
            no_mesh.append(f"{name} -> {mesh_name or '?'}")
            continue
        scale = helpers.range_of(props.get("ProceduralScale") or props.get("ScaleX") or {}, (0.8, 1.2))
        # One grass type per layer; if several types claim a layer, the densest is the dominant cover.
        if layer not in chosen or density > chosen[layer][2]:
            chosen[layer] = (name, mesh, density, scale)

    log(f"skipped  : {len(zero_density)} types with Density 0 (hand-painted, instances not in the paks), "
        f"{len(unmatched_layer)} with no matching layer, {len(no_mesh)} whose mesh is not imported")
    for entry in no_mesh[:6]:
        log(f"           missing mesh: {entry}")
    for entry in unmatched_layer[:6]:
        log(f"           no layer:     {entry}")
    return [(layer, name, mesh, density, scale) for layer, (name, mesh, density, scale) in sorted(chosen.items())]


def main():
    args = parse_args()
    print(f"version  : {SCRIPT_VERSION}")
    helpers = load_helpers()
    meshes = find_meshes(args.content_root, print)
    rows = plan(helpers, args, meshes, print)

    if not rows:
        print("nothing  : no layer could be paired with an imported mesh and a non-zero density.")
        print("           Import the grass meshes first, then re-run - the layers and densities are ready.")
        print("           e.g. unreal_import_meshes.py --mesh-root <out>/meshes_textured --commit "
              "--filter SM_grass_wind --filter SM_GrassLong --filter SM_LightRoughSide --filter SM_LowGrass")
        # A --commit that planned nothing is a failure, not a no-op: "created 0 assets" with exit 0 reads
        # like success. The two causes are both visible in the counts above - no FoliageType json under
        # --foliage-root (the GUI pipeline has no foliage stage, so those come from a separate
        # '--types foliage' run), or the meshes those types name are not in the project.
        return 1 if args.commit else 0

    print()
    print(f"{'layer':<22} {'from FoliageType':<38} {'per 100m2':>10} {'scale':>12}")
    for layer, name, mesh, density, scale in rows:
        print(f"{layer:<22} {name:<38} {density * args.density_scale:>10,.0f} "
              f"{scale[0]:>5.2f}-{scale[1]:<5.2f}")

    if not args.commit:
        print()
        print(f"dry run  : would create {len(rows)} LandscapeGrassType assets in {args.output_dir}")
        print("           re-run with --commit")
        return 0

    if not unreal.EditorAssetLibrary.does_directory_exist(args.output_dir):
        unreal.EditorAssetLibrary.make_directory(args.output_dir)

    missing, wrapped, created, unsaved = set(), set(), [], []
    for layer, name, mesh, density, scale in rows:
        asset_name = f"LGT_{layer}"
        package = f"{args.output_dir}/{asset_name}"
        if unreal.EditorAssetLibrary.does_asset_exist(package):
            grass_type = unreal.EditorAssetLibrary.load_asset(package)
        else:
            grass_type = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
                asset_name, args.output_dir, unreal.LandscapeGrassType, None)
        if grass_type is None:
            print(f"WARNING  : could not create {package}")
            continue
        wanted = density * args.density_scale
        variety = build_variety(mesh, wanted, scale, args.cull, missing, wrapped)
        try:
            grass_type.set_editor_property("grass_varieties", [variety])
        except Exception as error:
            print(f"WARNING  : {asset_name} varieties not set - {error}")
            continue
        saved = False
        try:
            saved = bool(unreal.EditorAssetLibrary.save_loaded_asset(grass_type))
        except Exception as error:
            print(f"WARNING  : {asset_name} save raised - {error}")
        # Whether the file exists is the only honest test of a save. The 2026-08-19 run reported five
        # assets created, with their densities read back and verified, while revision-control checkout
        # dialogs were quietly refusing every write - so nothing existed afterwards and the whole run had
        # to be repeated. The readback below cannot catch that: it reads the object still held in memory,
        # which is correct regardless of what reached disk.
        path = disk_path(package)
        if path is not None and not os.path.isfile(path):
            print(f"ERROR    : {asset_name} was built but is NOT on disk"
                  + (" (the editor reported no save)" if not saved else "")
                  + f" - expected {path}")
            unsaved.append(asset_name)
            continue

        # Read the density back. Density is the whole reason this tool exists, and it was once written as
        # the engine default without a word of complaint; a readback turns that into an error.
        landed = readback_density(grass_type)
        if landed is None:
            print(f"WARNING  : {asset_name} density could not be read back - verify it in the asset editor")
        elif abs(landed - wanted) > 0.5:
            print(f"WARNING  : {asset_name} wanted density {wanted:,.0f} but the asset holds {landed:,.0f}")
        created.append((layer, package))

    print()
    print(f"created  : {len(created)} LandscapeGrassType assets on disk")
    if unsaved:
        print(f"ERROR    : {len(unsaved)} asset(s) did not reach disk: {', '.join(unsaved)}")
        print("           Almost always revision control: if the editor showed 'Unable to Check Out From "
              "Revision Control', every write was refused. Turn it off for this project (Revision Control "
              "menu > Disconnect, or Editor Preferences > Loading & Saving > uncheck 'Prompt for Checkout "
              "on Asset Modification') and run this again. Nothing here is saved until that succeeds")
        return 1
    if wrapped:
        print(f"note     : {', '.join(sorted(wrapped))} are PerPlatform on this build and were set through "
              f"the wrapper")
    if missing:
        print(f"note     : this engine build does not expose {', '.join(sorted(missing))} - those settings "
              f"kept their defaults")

    print()
    print("NEXT - the landscape material, which is what actually grows these:")
    print("  unreal_landscape_material.py --info <landscape_maps>/.../landscape_info.json --commit")
    print("  It builds the Layer Blend and the Landscape Grass Output node, wiring one Landscape Layer")
    print("  Sample per layer below. Add --replace if the material already exists.")
    for layer, package in created:
        print(f"       layer '{layer}'  ->  {package}")
    print("  Then import the landscape (Landscape mode > New > Import from File) using the numbers that")
    print("  script prints. Grass appears where the layer is painted, with no instances stored.")
    print()
    print("note     : layer masks and densities are recovered from the paks; the cull distance, scale jitter "
          "and the one-type-per-layer choice are this tool's, not the original's")
    return 0


if __name__ == "__main__":
    sys.exit(main())
