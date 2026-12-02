"""
Places the exported tree meshes in Unreal at the sites recovered from the course boundaries.

    py "<path>/unreal_place_trees.py" --sites D:/.../tree_sites.json --content-root /Game/Extracted

Run from the Unreal Editor's Python console (Output Log -> Cmd -> Python, or the `py` console command).

What is recovered and what is chosen, stated plainly because the difference matters later. Recovered: every
XY position, from GZOBHazardLineComponent out-of-bounds polygons that cross-check against the pak's own
absolute coordinates. Chosen by this script: which species stands on each site, the trunk yaw, the size
jitter, and the ground height when tracing is off. Aberdeen's real tree instances cooked out empty, so no
tool can recover the artist's originals - this builds a plausible tree line, and the actor labels and folder
say so, so nobody mistakes it for shipped content later.

Why plain StaticMeshActors rather than one HISM component. Editor Python can spawn an actor from a mesh in a
single documented call that either works or raises; adding instanced components to a spawned actor takes a
longer path with more ways to fail silently, and silent failure is what cost a whole afternoon on the ribbon
meshes. A few hundred actors is nothing for the editor, they are individually selectable while the placement
is still being judged, and converting them to foliage afterwards is a single editor operation
(select all -> Foliage mode -> add to a foliage type). Deleting them is one folder delete.

Nothing is placed until --commit is passed. The default is a dry run that reports what it would do.
"""

import argparse
import json
import math
import sys

try:
    import unreal
except ImportError:
    sys.exit("run this inside the Unreal Editor's Python environment")

SCRIPT_VERSION = "2026-08-19.1"

# Trees are found by FOLDER first and name second. The Golfzon libraries file them under paths like
# .../Objects/Natural/trees/hill_tree/, and the mesh names are opaque (SM_hill_tree_small_grey_green_8296),
# so guessing names finds almost nothing while the folder is unambiguous. Learned the hard way: a name-token
# list built from the export log matched 1 of the meshes actually present.
TREE_FOLDERS = ("tree", "trees", "foliage", "vegetation")
# Name substrings that still identify a tree when it sits outside those folders.
TREE_TOKENS = ("_tree", "tree_", "birch", "oak", "pine", "maple", "zelkova", "cedar", "spruce", "willow")
# Names that look like trees but are not: furniture, debris, and the flat cards used for distant scenery.
NOT_TREES = ("bench_tree", "treehouse", "stump", "_log", "branch", "leaf",
             "billboard", "card", "impostor", "shadow", "decal")

FOLDER = "Extracted/Trees (derived from OB boundaries, not shipped instances)"


def parse_args():
    argv = sys.argv[1:]
    p = argparse.ArgumentParser(prog="unreal_place_trees.py")
    p.add_argument("--sites", required=True, help="tree_sites.json from ob_tree_sites.py")
    p.add_argument("--content-root", default="/Game/Extracted",
                   help="where the imported meshes live (default /Game/Extracted)")
    p.add_argument("--species", action="append", default=[],
                   help="asset name (or substring) to use, repeatable. Default: every tree mesh found "
                        "under the content root")
    p.add_argument("--commit", action="store_true",
                   help="actually spawn. Without this the script only reports what it would place")
    p.add_argument("--trace", action="store_true",
                   help="line trace down onto the landscape for each trunk height instead of using the "
                        "boundary Z. More accurate, much slower, and needs the landscape loaded")
    p.add_argument("--scale-min", type=float, default=0.85)
    p.add_argument("--scale-max", type=float, default=1.25)
    p.add_argument("--limit", type=int, default=0, help="place only the first N sites")
    p.add_argument("--z-offset", type=float, default=0.0,
                   help="raise or lower every trunk by this many uu, for when the boundary Z sits slightly "
                        "off the ground")
    return p.parse_args(argv)


def spread(index, salt):
    """
    Deterministic 0..1 from a site index.

    Not random: this script will be run, judged, deleted and run again, and trees that jump between runs make
    it impossible to tell a real change from noise.
    """
    h = ((index + 1) * 2654435761 + salt * 40503) & 0xFFFFFFFF
    return h / float(0xFFFFFFFF)


def package_of(path):
    """
    The package name for an asset path.

    list_assets returns ObjectPaths ('/Game/X/SM_Y.SM_Y'), and passing those to load_asset triggers a
    deprecation warning per asset - hundreds of lines of log noise that buries the real output.
    """
    return path.split(".")[0]


def is_tree(path):
    """Whether an asset path looks like a tree: its folder says so, or failing that its name does."""
    lowered = package_of(path).lower()
    name = lowered.rsplit("/", 1)[-1]
    if any(bad in name for bad in NOT_TREES):
        return False
    folders = lowered.split("/")[:-1]
    if any(token in folder for folder in folders for token in TREE_FOLDERS):
        return True
    return any(token in name for token in TREE_TOKENS)


def find_species(content_root, wanted, log):
    """[(asset name, StaticMesh)] for the tree meshes to use, in a stable order."""
    if not unreal.EditorAssetLibrary.does_directory_exist(content_root):
        sys.exit(f"content root {content_root} does not exist - check where the meshes were imported")
    found, folders = [], {}
    for path in unreal.EditorAssetLibrary.list_assets(content_root, recursive=True, include_folder=False):
        package = package_of(path)
        name = package.rsplit("/", 1)[-1]
        # NOT_TREES applies even to an explicit --species: naming a folder means the trees in it, not the
        # billboard cards and debris filed alongside them.
        if any(bad in name.lower() for bad in NOT_TREES):
            continue
        if wanted:
            if not any(w.lower() in package.lower() for w in wanted):
                continue
        elif not is_tree(path):
            continue
        asset = unreal.EditorAssetLibrary.load_asset(package)
        if isinstance(asset, unreal.StaticMesh):
            found.append((name, asset))
            folders[package.rsplit("/", 1)[0]] = folders.get(package.rsplit("/", 1)[0], 0) + 1
    found.sort(key=lambda pair: pair[0])
    if not found:
        sys.exit(f"no tree static meshes found under {content_root}"
                 + (f" matching {wanted}" if wanted else
                    " - pass --species with a folder or name fragment, e.g. --species trees/"))
    log(f"species  : {len(found)} tree meshes across {len(folders)} folders")
    # Print the folders rather than a truncated name list: the names are opaque hashes, the folders are how
    # a human tells a tree library from a props library.
    for folder, count in sorted(folders.items(), key=lambda kv: -kv[1])[:12]:
        log(f"           {count:>4}  {folder}")
    return found


def ground_z(x, y, fallback):
    """
    Landscape height under (x, y) by line trace, or `fallback` when nothing is hit.

    The boundary Z is already close - those vertices sit on the ground - but the trunk is pushed 6 m sideways
    from the edge, so on a dune face the two can differ by metres.
    """
    world = unreal.EditorLevelLibrary.get_editor_world()
    start = unreal.Vector(x, y, fallback + 100000.0)
    end = unreal.Vector(x, y, fallback - 100000.0)
    hit = unreal.SystemLibrary.line_trace_single(
        world, start, end, unreal.TraceTypeQuery.TRACE_TYPE_QUERY1,
        False, [], unreal.DrawDebugTrace.NONE, True, unreal.LinearColor.RED,
        unreal.LinearColor.GREEN, 0.0)
    if hit:
        return hit.to_tuple()[4].z if hasattr(hit, "to_tuple") else hit.impact_point.z
    return None


def main():
    args = parse_args()
    print(f"version  : {SCRIPT_VERSION}")

    with open(args.sites, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    sites = data.get("Sites") or []
    if not sites:
        sys.exit(f"{args.sites} has no Sites")
    if args.limit:
        sites = sites[:args.limit]
    print(f"sites    : {len(sites):,} from {data.get('Umap')}")
    print(f"provenance: {data.get('Note')}")

    species = find_species(args.content_root, args.species, print)

    if not args.commit:
        print(f"dry run  : would place {len(sites):,} actors in folder '{FOLDER}'")
        print(f"           species cycled deterministically across {len(species)} meshes, "
              f"scale {args.scale_min}-{args.scale_max}, yaw 0-360")
        print(f"           re-run with --commit to place them")
        return 0

    traced, fell_back, placed = 0, 0, 0
    with unreal.ScopedSlowTask(len(sites), "Placing recovered tree line") as task:
        task.make_dialog(True)
        for index, site in enumerate(sites):
            if task.should_cancel():
                print(f"cancelled: {placed:,} actors placed before cancel")
                break
            task.enter_progress_frame(1)

            name, mesh = species[index % len(species)]
            x = float(site["WorldX"])
            y = float(site["WorldY"])
            z = float(site.get("WorldZ", 0.0))
            if args.trace:
                hit_z = ground_z(x, y, z)
                if hit_z is None:
                    fell_back += 1
                else:
                    z = hit_z
                    traced += 1
            z += args.z_offset

            actor = unreal.EditorLevelLibrary.spawn_actor_from_object(
                mesh, unreal.Vector(x, y, z), unreal.Rotator(0.0, 0.0, spread(index, 1) * 360.0))
            if actor is None:
                continue
            scale = args.scale_min + spread(index, 2) * (args.scale_max - args.scale_min)
            actor.set_actor_scale3d(unreal.Vector(scale, scale, scale))
            actor.set_actor_label(f"Tree_{index:04d}_{name}")
            actor.set_folder_path(FOLDER)
            placed += 1

    print(f"placed   : {placed:,} tree actors in folder '{FOLDER}'")
    if args.trace:
        print(f"traced   : {traced:,} onto the landscape, {fell_back:,} fell back to the boundary Z "
              f"(nothing under them - check those before trusting their height)")
    print("note     : positions come from the shipped OB boundaries; species, yaw, scale and spacing were "
          "chosen by the tool, not recovered from the paks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
