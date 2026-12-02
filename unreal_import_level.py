"""
Rebuild an extracted level inside an Unreal project, from a GolfzonExport .level.json manifest.

Runs *inside* the Unreal editor (it imports `unreal`), targeting **UE 5.2 / 5.3**.

Point it at a GolfzonExport output folder and it derives the rest, since the exporter always writes
level/, meshes/, landscape/ and textures/ side by side:

  1. Editor GUI, Output Log with the Cmd dropdown left on **"Cmd"** (NOT "Python"): `py` is a console
     command that takes a script path, so in Python mode the same line is parsed as Python source and
     fails with "SyntaxError: invalid syntax".
         py "<...>/unreal_import_level.py" --out_gui C:/out_gui --level_name Practice_park1

     In "Python" mode, pass the arguments by hand instead - one line:
         import sys; sys.argv = ["unreal_import_level.py", "--out_gui", "C:/out_gui"]; exec(compile(open("<...>/unreal_import_level.py").read(), "unreal_import_level.py", "exec"), {"__name__": "__main__"})

  2. Headless:
         UnrealEditor-Cmd.exe <Project>.uproject -run=pythonscript ^
             -script="<...>/unreal_import_level.py --out_gui C:/out_gui"

--level_name is the map this run is for, as a bare name (Aberdeen_out_01). It picks the manifest under
<out_gui>/level AND the landscape under <out_gui>/landscape_maps, which matters because both folders
accumulate every map ever exported into them and the two must not disagree: filling a level built from
one map with another map's heights leaves every actor hanging at its own map's altitude over the wrong
ground. It can be left off - the name is then taken from the manifest's own Umap - so it is only needed
when <out_gui>/level itself holds more than one manifest.

There is no separate flag for the manifest file or for the landscape maps folder. Both are found from
--level_name, on purpose: every way of naming them apart is a way of naming two different maps.

The individual --manifest/--mesh-root/--landscape-root/--tex-root flags still work and still override
whatever --out_gui derived, for the case where one root should come from a different run. --manifest is
the escape hatch for a manifest outside an export folder; it does not scope the landscape, so a level
assembled that way is filled from whatever single landscape <out_gui>/landscape_maps holds.

UE 5.1 note (audited 2026-08-12, not yet run there): nothing in this file is 5.2-only. Every `unreal.*`
symbol it touches exists in 5.0+ (EditorActorSubsystem, LevelEditorSubsystem, EditorAssetLibrary,
MaterialEditingLibrary, AssetToolsHelpers/AssetImportTask, SplineMeshComponent/SplineMeshAxis,
SkyAtmosphere/VolumetricCloud/ExponentialHeightFog/PostProcessVolume), and the code is Python 3.9-clean
for 5.1's interpreter - no match statements, no `X | None` annotations. The open question was .glb
import, since 5.1 predates the mature Interchange glTF path this was written against: **answered on
2026-08-13, it works** - a `--limit 1` run on 5.1.1 imported the landscape chunk meshes and placed the
lighting/atmosphere actors. Had it not, the failure would have been quiet rather than loud
(`imported_object_paths` empty -> import_mesh returns None -> a level full of placements with no
geometry), which is why `--limit 1` and not `--dry-run` is the way to check: dry-run skips importing
entirely and so cannot tell you whether glTF import works at all.

Note when reading actor counts on a `--limit N` run: --limit caps the static-mesh and spline-mesh
placements only. Landscape chunks and the environment actors are never capped, so a big course's
`--limit 1` run still ends up with one actor per chunk plus six environment actors.

What it does, in order:
  * imports every distinct static mesh the manifest references (41 of them for ScreenGolf's
    Practice_park1, backing 3,657 placements - the ratio is why importing is cheap and placing is not),
  * builds a material per slot from the mesh stage's .json sidecars and assigns it, because the .glb
    itself carries material names and no textures at all,
  * creates (or opens) a level,
  * spawns a StaticMeshActor per static-mesh placement,
  * rebuilds each instanced (foliage/HISM) component as ONE actor carrying all of its instances - trees
    and ground cover run to tens of thousands of instances, which is unusable as one actor apiece,
  * spawns one actor carrying a SplineMeshComponent per spline-mesh placement, reapplying the spline
    deformation parameters so cart paths/fairway edging keep their shape instead of collapsing to
    straight copies of the source mesh,
  * imports the landscape's chunk meshes and places them at the Landscape actor's own transform, which
    is emphatically not identity (measured: location -204800,-204800,100 with scale 50,50,30),
  * spawns and configures the lighting/atmosphere actors,
  * logs everything it could not do rather than failing the whole run.

Deliberately NOT attempted, because cooked data does not contain what would be needed:
  * Blueprint actors. The manifest records their class and transform only; their construction script and
    component tree are compiled bytecode. They are logged so they can be rebuilt by hand.
  * The game's real material *graphs*. What gets built here is base colour + normal, which is what the
    extracted data supports; the original node networks are not recoverable from cooked packages.
  * A real Unreal Landscape actor. The terrain IS imported, correctly placed (as static chunk meshes at
    the Landscape actor's recorded transform) and now textured (see below), but it arrives as geometry -
    not a sculptable Landscape with paintable layers. Rebuilding that from the heightmap is a separate
    job.

The landscape's material is rebuilt rather than recovered, because the chunk .glb carries a material
name and nothing else (the landscape stage runs --no-materials on purpose - an Unreal landscape's
material is a per-layer blend, not a texture set on a mesh, so there is nothing for glTF to carry). What
gets built per chunk, from what the landscape stage did write:
  * normal from that chunk's NormalMap_DX.png, sampled with UV1. Exact - same pass generates both.
  * base colour by blending that chunk's *_LayerInfo.png weight masks (also UV1), each layer coloured by
    a texture matched from --tex-root by name (a 'Rough' layer finds T_rough01_BC) or, failing that, a
    flat colour per layer type (fairway/green/rough/bunker/water/cliff/...). So the masks are the game's
    real ones and land in the right places; the colours are an approximation of its look.
Per chunk and not one shared material because each chunk's masks are sized to its own extent and its
UV1 is normalised over exactly that extent, and because chunks differ in which layers they carry at all.
UV0 (landscape quad space) is what the matched detail textures tile against.

Run history: written blind (Unreal is not installed on the machine it was written on) and first executed
2026-08-13 on UE **5.1.1**, where a `--limit 1` pass imported terrain and placed the environment actors
successfully. That is the extent of what is confirmed - a full uncapped run, the material assignments and
the spline-mesh pass have not been eyeballed in an editor yet, so treat those as unverified rather than
broken. Every step is wrapped so a failure reports and continues rather than aborting, and --dry-run does
everything except touch the level.
"""

import argparse
import glob
import importlib.util
import json
import math
import os
import sys
import time

# Bumped whenever behaviour changes. Logged on every run because two hours went into diagnosing a
# "fix that did not work" that turned out to be an older copy of this file on the other machine -
# the run log named the manifest, the meshes and the textures, but never which script produced it.
SCRIPT_VERSION = "2026-08-26.4"

# FoliageType -> landscape layer pairings the name matcher cannot make on its own, applied by default so
# a fresh project needs no extra flags. GREEN is the important one: the greens' grass type is called
# FT_LowGrassSmall_Cut, which shares no token with the layer name, and without this the putting greens -
# the most looked-at surface on a golf course - come out bare.
DEFAULT_GRASS_MAPS = ["FT_LowGrassSmall_Cut=GREEN"]

# The grass work is done by the three scripts that already do it, called in order rather than copied in
# here. Each keeps its own tests and can still be run alone when something needs re-doing in isolation.
GRASS_STEP_SCRIPTS = ("unreal_import_meshes.py", "unreal_grass_setup.py", "unreal_landscape_material.py")

try:
    import unreal
except ImportError:
    # `unreal` is injected by the editor's embedded interpreter and exists nowhere else, so running this
    # under a system python.exe can only ever fail here. The bare ImportError traceback reads like a
    # missing dependency someone could pip install, which it is not - hence spelling out the two ways to
    # hand the script to Unreal instead.
    sys.exit(
        "unreal_import_level.py must be run by the Unreal editor's own Python, not python.exe.\n"
        "The `unreal` module is provided by the editor; there is nothing to install.\n"
        "\n"
        "  In the editor:  Window > Output Log, leave the dropdown on 'Cmd' (NOT 'Python' - `py` is a\n"
        "                  console command; in Python mode the same line is a SyntaxError), then\n"
        "      py \"<this script>\" --out_gui <out folder> --level_name <map>\n"
        "\n"
        "  Headless:\n"
        "      UnrealEditor-Cmd.exe <Project>.uproject -run=pythonscript \\\n"
        "          -script=\"<this script> --out_gui <out folder> --level_name <map>\"\n"
        "\n"
        "Either way the Python Editor Script Plugin must be enabled (Edit > Plugins > search 'Python')."
    )


# ---------------------------------------------------------------------------------------------------
# arguments
# ---------------------------------------------------------------------------------------------------

def parse_args():
    # Under -run=pythonscript, UE puts the script's own arguments in sys.argv after the script path.
    # In the editor's Python console argv[0] is the script too, so slicing off the first element is
    # right in both cases.
    argv = sys.argv[1:] if len(sys.argv) > 1 else []
    p = argparse.ArgumentParser(prog="unreal_import_level.py")
    # The shorthand: one path instead of four. GolfzonExport always writes its stages as
    # <out>/{level,meshes,landscape,textures}, so every root below is derivable from the output folder -
    # there is no reason to make anyone type all of them and no reason for them to disagree.
    p.add_argument("--out_gui", default=None,
                   help="a GolfzonExport output folder; derives --manifest, --mesh-root, "
                        "--landscape-root and --tex-root from its level/, meshes/, landscape/ and "
                        "textures/ subfolders. Any of those passed explicitly still wins.")
    p.add_argument("--level_name", default=None,
                   help="which map this run is for, as a bare name (e.g. Aberdeen_out_01). One name for "
                        "the whole run: it selects the manifest under <out_gui>/level AND the landscape "
                        "under <out_gui>/landscape_maps. Both folders accumulate a folder per map across "
                        "exports, and naming them separately is how a level got one map's actors over "
                        "another map's ground - so there is deliberately no way to point the two at "
                        "different maps. Optional: without it the name is taken from the manifest's own "
                        "Umap, so it only has to be typed when <out_gui>/level holds more than one")
    p.add_argument("--manifest", default=None,
                   help="a .level.json written by GolfzonExport --types level (not needed with --out_gui)")
    p.add_argument("--level-root", default=None,
                   help="the level stage's output root. Searched for material sidecars as well as the "
                        "manifest: ribbon materials belong to no mesh, so the mesh stage never writes "
                        "their sidecars and the level stage is where they can appear")
    p.add_argument("--mesh-root", default=None,
                   help="the mesh stage's output root; manifest Mesh.File paths are relative to this "
                        "(not needed with --out_gui)")
    p.add_argument("--landscape-root", default=None,
                   help="the landscape stage's output root; without it the terrain is skipped and only "
                        "props/splines are placed")
    p.add_argument("--tex-root", default=None,
                   help="the texture stage's output root, searched in addition to --mesh-root when "
                        "resolving a material's texture references (the mesh stage only writes the "
                        "textures its own materials resolved)")
    p.add_argument("--content-root", default="/Game/Extracted",
                   help="where imported assets go (default /Game/Extracted)")
    p.add_argument("--level", default=None,
                   help="level package to create and populate. Defaults to <content root>/<level_name> - "
                        "one level per map, named after the map, so importing a second course does not "
                        "land in the first one's level. Falls back to <content root>/RebuiltLevel when "
                        "there is no map name to use")
    p.add_argument("--existing-level", action="store_true",
                   help="populate the currently open level instead of creating --level")
    p.add_argument("--overwrite-level", action="store_true",
                   help="delete the level at --level first if one is already there. Without this a "
                        "second run of the same course stops rather than touching it, since the "
                        "existing level may have been edited by hand since the last import")
    p.add_argument("--materialized-root", default=None,
                   help="a Blender materialize stage's output (meshes_textured/). Mesh GEOMETRY is taken "
                        "from here when a file exists, falling back to --mesh-root. Defaults to "
                        "<out_gui>/meshes_textured when that folder is there")
    p.add_argument("--landscape-materialized-root", default=None,
                   help="a Blender landscape-materialize stage's output (landscape_textured/). A chunk "
                        "found here is imported from here and keeps the terrain material Blender put on "
                        "it, instead of having one rebuilt node by node from its weightmaps. Defaults to "
                        "<out_gui>/landscape_textured when that folder is there")
    p.add_argument("--no-landscape-materialized", action="store_true",
                   help="ignore landscape_textured/ and rebuild each chunk's terrain material here, even "
                        "where a materialized chunk exists")
    p.add_argument("--materials", choices=("auto", "sidecar", "glb"), default="auto",
                   help="where each mesh's materials come from. auto (default) decides per mesh: a mesh "
                        "taken from the materialized tree keeps the textures Blender embedded in it, "
                        "everything else gets Material assets built from the .json sidecars - so a "
                        "partial materialize run leaves no mesh untextured. sidecar or glb force one way "
                        "for every mesh")
    p.add_argument("--no-materials", action="store_true",
                   help="import geometry only - skip building and assigning materials")
    p.add_argument("--no-instancing", action="store_true",
                   help="place one actor per placement instead of drawing repeated meshes as instances. "
                        "Individually selectable actors, at the cost of editor responsiveness - a course "
                        "is thousands of copies of a few dozen meshes, and each actor costs the editor "
                        "per frame whether or not it is on screen")
    p.add_argument("--nanite", action="store_true",
                   help="enable Nanite on the imported static meshes (UE 5.0+; ignored where the build "
                        "has no Nanite API). Collapses the draw-call cost of what is left after "
                        "instancing, at the price of a rebuild per mesh during import")
    p.add_argument("--landscape-chunks", action="store_true",
                   help="also place the terrain as static-mesh chunks. Off by default: a course is a few "
                        "hundred chunk meshes at full terrain resolution, all of it resident in video "
                        "memory, and once the Landscape is created and filled they are pure cost - they "
                        "z-fight with it and hide its grass, so the next thing you do is hide them. Worth "
                        "it on a course's first import, as a reference for checking the component count "
                        "and the terrain colour before the Landscape exists")
    p.add_argument("--skip-landscape", action="store_true",
                   help="accepted and ignored - the chunk pass is off unless --landscape-chunks asks for "
                        "it. Kept so existing command lines still run")
    p.add_argument("--no-landscape-baked", action="store_true",
                   help="ignore the course-wide baked terrain texture (T_<map>_BaseTexture) and colour "
                        "the terrain from the per-layer weightmap blend instead. The baked texture is the "
                        "game's own terrain colour and normally the better answer; use this when the map "
                        "has none, or to compare the two")
    p.add_argument("--landscape-baked-flip-v", action="store_true",
                   help="flip V when sampling the baked terrain texture. Its vertical convention is not "
                        "recorded anywhere, so if the course reads as mirrored front-to-back, pass this")
    p.add_argument("--foliage-root", default=None,
                   help="output of --types foliage; defaults to <out_gui>/foliage. Holds the FoliageType "
                        "json the grass densities come from")
    p.add_argument("--skip-grass", action="store_true",
                   help="do not build the landscape grass (grass meshes, LandscapeGrassTypes, landscape "
                        "material)")
    p.add_argument("--grass-density-scale", type=float, default=0.25,
                   help="multiplies the densities recovered from the paks (default 0.25). The originals "
                        "are up to 10,000 per 100 m2, which is playable on the game's own renderer but "
                        "heavy in the editor")
    p.add_argument("--grass-cull", type=int, default=None,
                   help="how far grass is drawn, in uu (the grass step's own default is 10000 = 100 m). "
                        "Not recovered from the paks - the game culls close because its camera sits at "
                        "the ball. Raise it and the far field stops reading as flat pale terrain, at a "
                        "cost in instances: 30000 is 9x the area of 10000")
    p.add_argument("--grass-map", action="append", default=None, metavar="TYPE=LAYER",
                   help="pair a FoliageType with a layer the name matcher cannot place, repeatable. "
                        f"Defaults to {', '.join(DEFAULT_GRASS_MAPS)}")
    p.add_argument("--push-only", action="store_true",
                   help="do nothing except fill the landscape in the CURRENTLY OPEN level from the "
                        "exported heightmap and weightmaps. This is the second half of the two-run "
                        "sequence: the first run builds the assets and the material, you create an empty "
                        "landscape by hand, then this fills it - without re-importing or re-placing "
                        "anything, which would double every actor in the level")
    p.add_argument("--skip-landscape-push", action="store_true",
                   help="do not push the exported heightmap and weightmaps into the level's landscape "
                        "(by default they go in whenever a Landscape actor is there to receive them)")
    p.add_argument("--skip-foliage", action="store_true",
                   help="skip the instanced-mesh (foliage) pass - trees and ground cover. Worth having "
                        "for a fast structural check, since this pass is by far the most instances")
    p.add_argument("--skip-spline-meshes", action="store_true",
                   help="skip the spline-mesh pass; useful for a fast first check, but on a golf course "
                        "this is the majority of the visible detail")
    p.add_argument("--skip-ribbons", action="store_true",
                   help="skip the decal-ribbon pass. Those are GZDeferredRoad's serialized vertices - the "
                        "fairway/rough/green edges painted over the terrain, which the game itself "
                        "generates at load time and nothing else in this pipeline can recover")
    p.add_argument("--fix-ribbons", action="store_true",
                   help="convert the Ribbon_* actors already in the open level to mesh decals and place "
                        "nothing else. For a level that was imported before decals were the default: "
                        "re-running the whole import would add a second copy of every actor, and the "
                        "ribbons are the only thing that needs changing")
    p.add_argument("--ribbon-opacity", type=float, default=1.0,
                   help="how much of a ribbon decal lands on the ground, 0-1 (default 1). This is a "
                        "constant, not the texture's alpha: a game texture's alpha channel is whatever "
                        "that game put there, and reading it as coverage is what made the first decal "
                        "build invisible")
    p.add_argument("--ribbon-texture-alpha", action="store_true",
                   help="take ribbon decal opacity from the base texture's alpha instead of a constant. "
                        "Only for a texture known to carry a real coverage mask - otherwise the ribbons "
                        "vanish")
    p.add_argument("--ribbon-materials", action="store_true",
                   help="print what each ribbon material's sidecar actually holds - every texture key "
                        "and parameter - and do nothing else. An edge material's textures are gradients "
                        "and masks, so which key means what cannot be guessed from the names")
    p.add_argument("--ribbon-probe", action="store_true",
                   help="report how the ribbon vertices are laid out and do nothing else. Answers "
                        "whether the strips really are edge pairs, which is what decides whether a "
                        "ribbon draws as a solid band or as zebra stripes")
    p.add_argument("--ribbon-surface-meshes", action="store_true",
                   help="build the ribbons as ordinary surface meshes instead of mesh decals. Decals are "
                        "the default because that is what the game draws: a Deferred Decal domain "
                        "material is composited into the GBuffer, so it blends onto the terrain rather "
                        "than lying on it - no lip at grazing angles, no shadow, and it does not hide the "
                        "landscape grass underneath. Use this only to compare against the old behaviour")
    p.add_argument("--ribbon-z-offset", type=float, default=None,
                   help="raise rebuilt ribbons this many uu above the terrain (default 2 for mesh decals, "
                        "10 for surface meshes). They are decals "
                        "in the game and so sit exactly on ground that this pipeline rebuilds from "
                        "heightmaps - close, but not close enough to avoid z-fighting. Raise it if the "
                        "ribbons are patchy, lower it if they float on steep slopes")
    p.add_argument("--ribbon-single-sided", action="store_true",
                   help="emit ribbon triangles one way only, halving their triangle count. Off by default: "
                        "which vertex order Unreal treats as front-facing is a convention worth not "
                        "betting on, and a backface-culled ribbon is invisible in the lit viewport while "
                        "still drawing a selection outline - which looks like a broken material")
    p.add_argument("--ribbon-uv-tile", type=float, default=200.0,
                   help="uu of ribbon length per UV tile (default 200, which matches the observed ribbon "
                        "width and so keeps the texture square)")
    p.add_argument("--limit", type=int, default=0,
                   help="only place this many of each kind - for testing the round trip cheaply")
    p.add_argument("--dry-run", action="store_true",
                   help="import nothing and spawn nothing; just report what would happen")
    p.add_argument("--log", default=None,
                   help="where to write the run log (default <out_gui>/unreal_import.log, or beside the "
                        "manifest without --out_gui). Written as well as the editor's Output Log, which "
                        "buries this run's lines in engine noise and loses them when the editor exits.")
    p.add_argument("--no-log", action="store_true", help="do not write a log file")
    args = p.parse_args(argv)
    resolve_out_gui(args, p.error)
    resolve_level_name(args)
    return args


def map_name_of_manifest(manifest_path):
    """
    '.../Aberdeen_out_01.level.json' -> 'Aberdeen_out_01', or None.

    Only for the exporter's own '<map>.level.json' spelling. Anything else - a manifest renamed by hand,
    or pointed at through --manifest - returns None rather than a stem, because the stem would then be
    used to name the level and to pick the landscape, and 'scratch.json' is not a map.
    """
    if not manifest_path:
        return None
    base = os.path.basename(manifest_path)
    if not base.lower().endswith(".level.json"):
        return None
    return base[:-len(".level.json")] or None


def resolve_level_name(args):
    """
    Fills in --level_name from the manifest's file name.

    The file name rather than the Umap inside it, because this runs before the manifest is opened. Where
    the name cannot be had this way it is left None and taken from the Umap once the manifest is loaded,
    which is still before anything uses it.
    """
    if args.level_name is None:
        args.level_name = map_name_of_manifest(args.manifest)


def resolve_level_package(args, log):
    """
    --level defaults to <content root>/<level_name>: one level per map, named after the map.

    The old default was a single RebuiltLevel for every course, so a second import either stopped on
    --overwrite-level or poured its actors into the first course's level. Called once the manifest is
    loaded, so --level_name is final by now.
    """
    if args.level is not None:
        return
    root = args.content_root.rstrip("/")
    if args.level_name:
        args.level = f"{root}/{args.level_name}"
    else:
        args.level = f"{root}/RebuiltLevel"
        log("note: no map name could be worked out, so the level is the generic RebuiltLevel - pass "
            "--level_name to give it the map's name")


def find_level_json(level_root, name):
    """
    The manifest under level_root, or None with a reason.

    Searched recursively rather than joined: GolfzonExport mirrors the pak's own folder tree under
    level/, so a manifest sits at level/ScreenGolf/Content/Golf/Course/<course>/<course>.level.json -
    a path nobody should have to retype to name one file. Returns (path, error) so callers can report
    the ambiguous case, which is a real one: an --out (and so a level/) can accumulate several courses
    across runs, and silently picking one of them would import the wrong course.
    """
    matches = []
    for current, _dirs, files in os.walk(level_root):
        for file_name in files:
            if name is not None:
                if file_name.lower() == name.lower():
                    matches.append(os.path.join(current, file_name))
            elif file_name.lower().endswith(".level.json"):
                matches.append(os.path.join(current, file_name))

    if not matches:
        what = f"no manifest named '{name}'" if name else "no *.level.json"
        return None, f"{what} found under {level_root}"
    if len(matches) > 1:
        listed = "\n  ".join(sorted(matches))
        hint = "" if name else " - pass --level_name <map> to choose"
        return None, f"{len(matches)} manifests match{hint}:\n  {listed}"
    return matches[0], None


def resolve_out_gui(args, fail):
    """
    Fills in whichever of the four paths --out_gui implies and the caller did not pass explicitly.

    Explicit always wins, so --out_gui can be combined with a one-off override (e.g. meshes from a
    previous, more complete run) instead of being all-or-nothing.
    """
    # Derived rather than accepted as flags of their own. Both used to be passable directly, and every
    # way of naming the manifest and the landscape separately is a way of naming two different maps: the
    # level that came out with one map's actors floating over another map's ground was assembled by a
    # command line that named neither, and the fix is not a third flag to keep in step. One name, two
    # lookups, no way to make them disagree.
    args.landscape_maps_root = None

    if args.out_gui is None:
        if args.level_name is not None:
            fail("--level_name is looked up under <out_gui>/level and <out_gui>/landscape_maps, so it "
                 "needs --out_gui (use --manifest for a manifest outside an export folder)")
        if args.manifest is None or args.mesh_root is None:
            fail("--manifest and --mesh-root are required without --out_gui")
        return

    root = args.out_gui
    if not os.path.isdir(root):
        fail(f"--out_gui is not a directory: {root}")

    if args.manifest is None:
        level_root = os.path.join(root, "level")
        if not os.path.isdir(level_root):
            fail(f"no level/ folder in --out_gui ({root}) - re-run the export with the level step on, "
                 f"or pass --manifest directly")
        wanted = f"{args.level_name}.level.json" if args.level_name else None
        found, error = find_level_json(level_root, wanted)
        if found is None:
            fail(error)
        args.manifest = found

    # Only defaulted when the folder is actually there: a missing landscape/ or textures/ is a normal
    # partial export, and these two are optional downstream, so pointing them at nothing would trade a
    # clean skip for a confusing "not a directory" report.
    for attr, sub in (("mesh_root", "meshes"), ("level_root", "level"),
                      ("landscape_root", "landscape"), ("tex_root", "textures"),
                      ("materialized_root", "meshes_textured"),
                      ("landscape_materialized_root", "landscape_textured"),
                      ("foliage_root", "foliage"), ("landscape_maps_root", "landscape_maps")):
        if getattr(args, attr) is None:
            path = os.path.join(root, sub)
            if os.path.isdir(path):
                setattr(args, attr, path)

    if args.mesh_root is None:
        fail(f"no meshes/ folder in --out_gui ({root}) - pass --mesh-root explicitly")


# ---------------------------------------------------------------------------------------------------
# editor API access
#
# UE 5.2/5.3 has both the subsystems and the older EditorLevelLibrary. The subsystems are what these
# versions actually want you to use (EditorLevelLibrary is deprecated and emits warnings), so prefer
# them and fall back only if a build somehow lacks them.
# ---------------------------------------------------------------------------------------------------

def get_actor_subsystem():
    try:
        return unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    except Exception:
        return None


def get_level_subsystem():
    try:
        return unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    except Exception:
        return None


def spawn_actor(actor_subsystem, cls, location, rotation):
    if actor_subsystem is not None:
        return actor_subsystem.spawn_actor_from_class(cls, location, rotation)
    return unreal.EditorLevelLibrary.spawn_actor_from_class(cls, location, rotation)


# ---------------------------------------------------------------------------------------------------
# manifest -> unreal types
# ---------------------------------------------------------------------------------------------------

def vec(d):
    return unreal.Vector(float(d["X"]), float(d["Y"]), float(d["Z"]))


def vec2(pair):
    return unreal.Vector2D(float(pair[0]), float(pair[1]))


def rotator(transform):
    """Quaternion first: the manifest stores rotation as a quat precisely so nothing has to agree on an
    Euler axis order across two engines. RotationEuler is only a fallback for a malformed entry."""
    q = transform.get("Rotation")
    if q and len(q) == 4:
        return unreal.Quat(float(q[0]), float(q[1]), float(q[2]), float(q[3])).rotator()
    e = transform.get("RotationEuler") or {}
    return unreal.Rotator(float(e.get("X", 0.0)), float(e.get("Y", 0.0)), float(e.get("Z", 0.0)))


def content_path_for(package, content_root):
    """
    Maps a game mount path onto a destination path in this project.

    "ScreenGolf/Content/Res/mesh/road/SM_roads_a" -> "<content_root>/Res/mesh/road", "SM_roads_a".
    The "<Project>/Content/" prefix is dropped because it is the source game's project name and means
    nothing here; everything below it is kept so assets stay organised the way the game had them (and so
    two same-named meshes from different folders cannot collide).
    """
    parts = package.replace("\\", "/").strip("/").split("/")
    if len(parts) >= 2 and parts[1].lower() == "content":
        parts = parts[2:]
    if not parts:
        return content_root, "Unnamed"
    asset_name = parts[-1]
    folders = parts[:-1]
    dest = content_root.rstrip("/")
    if folders:
        dest = dest + "/" + "/".join(folders)
    return dest, asset_name


# ---------------------------------------------------------------------------------------------------
# asset import
# ---------------------------------------------------------------------------------------------------

# ---------------------------------------------------------------------------------------------------
# materials
#
# The .glb the mesh stage writes carries material *names* and nothing else - verified directly: its glTF
# json has "images": null, "textures": null and empty pbrMetallicRoughness blocks. So importing the glb
# alone yields correctly-placed, entirely untextured meshes, and materials have to be built here from the
# per-material .json sidecars the same stage writes alongside.
#
# Those sidecars are not uniformly useful either, measured across the 36 materials backing this course's
# 41 meshes: 23 list real texture references (6-15 each) and 13 are material *instances* that set nothing
# themselves and record "IsNull": true, having inherited their textures from a parent that cooked data
# does not resolve. Hence two tiers - the sidecar first, then a filename-convention guess from textures
# sitting in the mesh's own folder - and an honest count of which meshes got which.
# ---------------------------------------------------------------------------------------------------

DIFFUSE_KEY_HINTS = ("albedo", "diffuse", "basecolor", "base_color", "color")
NORMAL_KEY_HINTS = ("normal", "_n")
# Data textures that are not colour and look terrible wired into base colour. The landscape/water
# materials in this game carry plenty of them.
#
# The water group was added after M_Ocean_Cheaper came out as parallel navy-and-white bands: "wave"
# already rejected T_Ocean_Waves_Shore, but nothing rejected T_Ocean_Foam, so elimination picked the foam
# mask (the shortest surviving name) and wired it as base colour. A foam/flow/caustic map is a mask of
# where an effect appears, never the colour of anything, and every one of these words is unambiguous -
# none of the 181 materials that resolve correctly on this course contains any of them.
DATA_KEY_HINTS = ("flux", "height", "velocity", "mask", "wave", "detail", "noise", "rough", "spec",
                  "metal", "ao", "occlusion", "emissive", "opacity",
                  "foam", "flow", "caustic", "shore", "cubemap", "lut")


# Colour PARAMETER names worth reading when a material has no albedo texture at all. Keys are matched
# after the avoid list, and the shortest surviving name wins - the same "plainest name is the main one"
# rule the texture picker uses, so M_Ocean_Cheaper's "Colour" beats its "ColourDeep".
COLOUR_KEY_HINTS = ("colour", "color", "basecolor", "base_color", "diffuse", "albedo", "tint")
# Colours that exist to modify the base one rather than to be it.
COLOUR_KEY_AVOID = ("deep", "shadow", "spec", "fresnel", "emissive", "rim", "sub", "fog", "edge",
                    "foam", "back", "far", "top", "detail")


def material_constants(material_name, material_index):
    """
    {'colour': (r, g, b) | None, 'opacity': float | None, 'translucent': bool} from a sidecar's
    Parameters, or all-empty.

    Why this exists: some materials genuinely have no base-colour texture, and their colour is a scalar
    the artist typed rather than anything paintable. M_Ocean_Cheaper is the case that found it - its seven
    textures are foam masks, a cubemap, a wave normal and a noise curve, with no albedo among them, while
    `Parameters.Colors.Colour` holds the dark teal the sea actually is. Before this, the picker bound the
    foam mask as base colour and the ocean rendered as parallel white-and-navy bands.

    The RGB floats are UE's FLinearColor and are handed on unconverted, which is correct for anything
    working in linear space (Blender's Base Color, an Unreal Constant3Vector). The sidecar's own `Hex` is
    the sRGB form of the same colour - do not mix the two up, they differ by a factor of ~6 in the darks.
    """
    empty = {"colour": None, "opacity": None, "translucent": False}
    path = material_index.get(material_name.lower())
    if not path:
        return empty
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return empty
    if not isinstance(data, dict):
        return empty
    params = data.get("Parameters") or {}
    if not isinstance(params, dict):
        return empty

    colour, best_key = None, None
    for key, value in (params.get("Colors") or {}).items():
        if not isinstance(value, dict):
            continue
        low = key.lower()
        if any(a in low for a in COLOUR_KEY_AVOID):
            continue
        if not any(h in low for h in COLOUR_KEY_HINTS):
            continue
        try:
            rgb = (float(value.get("R", 0.0)), float(value.get("G", 0.0)), float(value.get("B", 0.0)))
        except (TypeError, ValueError):
            continue
        if best_key is None or len(key) < len(best_key):
            colour, best_key = rgb, key

    opacity = None
    for key, value in (params.get("Scalars") or {}).items():
        if key.lower() == "opacity":
            try:
                opacity = float(value)
            except (TypeError, ValueError):
                opacity = None
            break

    # BlendMode 2 is BLEND_Translucent, but IsTranslucent is the exporter's own already-decided answer,
    # so prefer it and treat the raw enum as a fallback.
    translucent = bool(params.get("IsTranslucent")) or params.get("BlendMode") == 2
    return {"colour": colour, "opacity": opacity, "translucent": translucent}


def index_files(root, extensions):
    """lowercased basename (no extension) -> full path, for every matching file under root."""
    found = {}
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            stem, ext = os.path.splitext(name)
            if ext.lower() in extensions:
                found.setdefault(stem.lower(), os.path.join(dirpath, name))
    return found


def texture_stem(ref):
    """The object name at the end of a sidecar texture value, lowercased, or ''."""
    if not isinstance(ref, str) or not ref:
        return ""
    return ref.replace("\\", "/").rsplit("/", 1)[-1].split(".")[-1].lower()


def pick_texture(textures, hints, avoid_data=True):
    """
    Best entry in a sidecar's Textures dict matching any hint, or None.

    Matched against the KEY first, then against the referenced texture's own NAME, and finally - for base
    colour only - by elimination. That last stage is the one that matters: this game names many sidecar
    keys after the texture itself, so a material's entries read T_props_35E1_35E1 and
    T_props_35E1_35E1_Normal. Only the second contains a hint word, so key matching alone found a normal
    map and no base colour - and every building in Aberdeen_in_02 rendered as flat white with a normal
    map on it. The plain, suffix-free name is the base colour; that is what elimination finds.
    """
    for key, ref in textures.items():
        low = key.lower()
        if avoid_data and any(d in low for d in DATA_KEY_HINTS):
            continue
        if any(h in low for h in hints):
            return ref

    # Second pass: the texture's own name. 'T_wall_n_35E1' is a normal even when its key is not.
    for key, ref in textures.items():
        stem = texture_stem(ref)
        if not stem:
            continue
        if avoid_data and any(d in stem for d in DATA_KEY_HINTS):
            continue
        if any(h in stem for h in hints):
            return ref
    return None


# Suffixes that mark a texture name as something other than base colour. Used to find base colour by
# elimination, so the list has to cover the naming this game actually uses (_n/_ddn for normals, _s for
# specular, _AMR/_ORM/_ARSD for packed data, and so on) rather than a tidy generic set.
NON_DIFFUSE_NAME_SUFFIXES = ("_n", "_normal", "_nrm", "_ddn", "_na", "_s", "_spec", "_r", "_rough",
                             "_m", "_metal", "_ao", "_o", "_amr", "_orm", "_ord", "_arsd", "_ars",
                             "_ard", "_arm", "_srm", "_rmao", "_msk", "_mask", "_opacity", "_alpha",
                             "_height", "_h", "_emissive", "_ss", "_translucency", "_piv", "_vec")

# The same idea, but matched ANYWHERE in the name rather than only at the end, because a map type can be
# named mid-string: M_Ocean_Cheaper's normal is `T_Water_Normal_Large`, which ends in "_large" and so
# sailed past the suffix list above and became that material's base colour - a wave normal rendered as
# the colour of the sea. Kept to markers that cannot plausibly appear in a real albedo name.
NON_DIFFUSE_NAME_WORDS = ("_normal", "_nrm", "_ddn", "_bump", "_disp")


def pick_diffuse_by_elimination(textures):
    """
    The most plausible base-colour entry when no name or key says so outright, or None.

    Rejects everything whose name marks it as another map type and prefers the shortest remaining name,
    because a material's base colour is normally the plain stem that the other maps suffix.
    """
    best_ref, best_stem = None, None
    for _key, ref in textures.items():
        stem = texture_stem(ref)
        if not stem:
            continue
        if any(d in stem for d in DATA_KEY_HINTS):
            continue
        if stem.endswith(NON_DIFFUSE_NAME_SUFFIXES) or any(w in stem for w in NON_DIFFUSE_NAME_WORDS):
            continue
        if best_stem is None or len(stem) < len(best_stem):
            best_ref, best_stem = ref, stem
    return best_ref


def resolve_texture_file(ref, texture_index):
    """
    A sidecar texture value is "<package path>.<object name>"; only the object name survives into the
    exported filename, which is why this matches on the basename rather than trying to rebuild the path.
    """
    if not isinstance(ref, str) or not ref:
        return None
    stem = ref.replace("\\", "/").rsplit("/", 1)[-1].split(".")[-1].lower()
    return texture_index.get(stem)


# Normal-map suffixes this game uses, longest first so '_normal' is stripped before '_n'.
NORMAL_NAME_SUFFIXES = ("_normal_directx", "_normal", "_nrm", "_ddn", "_na", "_n")


def diffuse_beside_normal(normal_path, texture_index):
    """
    The base colour that sits beside a normal map, found by removing the normal's suffix, or None.

    The last resort, and the one that matters most on Aberdeen_in_02: 106 of its 144 material slots list
    ONLY a normal in their sidecar - they are material instances whose parent graph did not survive
    cooking, so the diffuse the parent supplied is not in the instance's overrides. But the exporter did
    write the file: T_props_35E1_35E1_Normal.png sits next to T_props_35E1_35E1.png. Dropping the suffix
    and looking the name up is what recovers it. Materials with no base colour at all render black, which
    is what turned every building in the level into a dark slab.
    """
    stem = os.path.splitext(os.path.basename(normal_path))[0].lower()

    roots = []
    for suffix in NORMAL_NAME_SUFFIXES:
        if stem.endswith(suffix):
            roots.append(stem[: -len(suffix)])
            break
    # The marker is not always a suffix: this game also writes T_wall_n_35E1_35E1, where '_n_' sits in
    # the middle and the base colour is T_wall_35E1_35E1. Underscores on both sides keep it from firing
    # on names that merely start a word with n.
    for marker in ("_normal_", "_nrm_", "_ddn_", "_n_", "_na_"):
        if marker in stem:
            roots.append(stem.replace(marker, "_", 1))
            roots.append(stem.split(marker)[0])
            break

    # The root itself first (T_props_35E1_35E1_Normal -> T_props_35E1_35E1), then the root plus a
    # base-colour suffix (T_fence1_Normal_DirectX -> T_fence1 -> T_fence1_Base_Color).
    for root in roots:
        if not root:
            continue
        candidate = texture_index.get(root)
        if candidate:
            return candidate
        # '_a' (for albedo, as in T_Common_Plantago_A beside _N) goes last: it is the shortest and so the
        # most likely to collide, and the explicit spellings should win when both exist.
        for suffix in ("_base_color", "_basecolor", "_bc", "_d", "_albedo", "_diffuse", "_col", "_a"):
            candidate = texture_index.get(root + suffix)
            if candidate:
                return candidate
    return None


def material_textures(material_name, material_index, texture_index, mesh_dir, log):
    """
    (base_colour_file, normal_file, how) for one material name.

    `how` is reported per mesh rather than kept internal: "sidecar" means the game told us, "folder" means
    this guessed from filenames next to the mesh, and "none" means the mesh will import untextured. That
    distinction is the difference between a faithful import and a plausible-looking one, so it should not
    be invisible.
    """
    path = material_index.get(material_name.lower())
    if path:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception as exc:
            log(f"      material '{material_name}': unreadable sidecar ({type(exc).__name__})")
            data = {}
        textures = (data.get("Textures") or {}) if isinstance(data, dict) else {}
        if textures:
            base = resolve_texture_file(pick_texture(textures, DIFFUSE_KEY_HINTS), texture_index)
            if base is None:
                base = resolve_texture_file(pick_diffuse_by_elimination(textures), texture_index)
            normal = resolve_texture_file(pick_texture(textures, NORMAL_KEY_HINTS, avoid_data=False),
                                          texture_index)
            if base is None and normal:
                base = diffuse_beside_normal(normal, texture_index)
            # Reported separately: a slot with a normal but no base colour renders as flat white with
            # bumps, which looks like "textures are broken" rather than "one channel is missing", and
            # counting it plainly as "sidecar" is what hid this for several rounds.
            if base:
                return base, normal, "sidecar"
            if normal:
                return base, normal, "sidecar-normal-only"

    # Fallback: textures living in the mesh's own folder, by suffix convention. Deliberately narrow -
    # only _D/_A/_BaseColor style names count as colour, and anything matching a data-texture hint is
    # rejected outright, because binding a flux/height map as base colour produces a confidently wrong
    # result rather than an obviously missing one.
    if mesh_dir and os.path.isdir(mesh_dir):
        base = normal = None
        for name in sorted(os.listdir(mesh_dir)):
            stem, ext = os.path.splitext(name)
            if ext.lower() not in (".png", ".tga", ".jpg"):
                continue
            low = stem.lower()
            if normal is None and (low.endswith("_n") or low.endswith("_normal") or low.endswith("_na")):
                normal = os.path.join(mesh_dir, name)
                continue
            if any(d in low for d in DATA_KEY_HINTS):
                continue
            if base is None and (low.endswith("_d") or low.endswith("_a") or low.endswith("_basecolor")
                                 or low.endswith("_albedo")):
                base = os.path.join(mesh_dir, name)
        if base or normal:
            return base, normal, "folder"

    return None, None, "none"


# Words in a ribbon material's name that describe the EDGE rather than the surface it edges.
# 'MI_Edge_GreenBunkerSmooth' is a green bunker; 'Smooth' and 'Pattern' say how the strip was drawn,
# and no texture in the export is named after them.
RIBBON_EDGE_WORDS = ("edge", "smooth", "pattern", "line", "deferred", "decal", "inst")


def ribbon_surface_token(material_name):
    """'MI_Edge_GreenBunkerSmooth' -> 'greenbunker'. The surface name inside a ribbon material's name."""
    token = (material_name or "").lower()
    for prefix in ("mi_", "mat_", "m_"):
        if token.startswith(prefix):
            token = token[len(prefix):]
            break
    for word in RIBBON_EDGE_WORDS:
        token = token.replace(word, "")
    while "__" in token:
        token = token.replace("__", "_")
    return token.strip("_ ")


def normal_beside_diffuse(base_path, texture_index):
    """The normal map that sits beside a base colour, found by name, or None. Inverse of diffuse_beside_normal."""
    stem = os.path.splitext(os.path.basename(base_path))[0].lower()
    roots = [stem]
    for suffix in ("_bc", "_d", "_col", "_albedo", "_basecolor", "_diffuse"):
        if stem.endswith(suffix):
            roots.append(stem[: -len(suffix)])
            break
    for root in roots:
        for suffix in NORMAL_NAME_SUFFIXES:
            hit = texture_index.get(root + suffix)
            if hit:
                return hit
    return None


def ribbon_textures(material_name, material_index, texture_index, tex_root, log):
    """
    (base, normal, how) for a ribbon material, falling back to a name match when there is no sidecar.

    Ribbon materials are the one group this pipeline can never get a sidecar for. The exporter writes a
    material's .json as a side effect of exporting a mesh that uses it, and these materials are used by
    no mesh at all - the game hands them to a spline that generates its geometry at load time. So the
    lookup every other material goes through returns "none" for all nine of them, and the ribbons drew
    in Unreal's default grey: the near-black bands across the fairways.

    The texture stage did export the textures, though - it exports everything the level references,
    whether a mesh uses it or not. What is missing is only the mapping from material to texture, and a
    ribbon material's name says what surface it edges. That makes this the same name match the landscape
    layers already use, so it goes through the same function, keywords, head-noun rule and all.
    """
    base, normal, how = material_textures(material_name, material_index, texture_index, None, log)
    if base is not None or normal is not None:
        return base, normal, how

    token = ribbon_surface_token(material_name)
    if len(token) < 3:
        return None, None, how
    # Golf words the landscape-layer keywords do not know. An apron is the close-mown collar around a
    # green and is the same turf, so a green texture is right rather than merely better than grey.
    token = {"apron": "green", "collar": "green", "fringe": "green", "tee": "fairway"}.get(token, token)
    base = resolve_layer_texture(token, tex_root)
    if base is None:
        return None, None, how
    return base, normal_beside_diffuse(base, texture_index), f"name match on '{token}'"


def import_texture(source_file, dest_path, is_normal, is_mask=False):
    """
    Imports one texture and returns the asset, or None.

    `is_mask` matters for the landscape weightmaps: a weight is a linear number, not a colour, and
    importing one with sRGB on makes the engine gamma-decode it - a written 0.5 arrives as 0.21. Every
    partially-painted region of the terrain then blends far weaker than the game intended, which reads as
    the bottom layer showing through almost everywhere.
    """
    task = unreal.AssetImportTask()
    task.filename = source_file
    task.destination_path = dest_path
    task.automated = True
    task.replace_existing = True
    task.save = False
    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])

    for path in list(task.get_editor_property("imported_object_paths") or []):
        asset = unreal.EditorAssetLibrary.load_asset(path)
        if isinstance(asset, unreal.Texture):
            if is_normal:
                # Normal maps must not be treated as sRGB colour; getting this wrong is a subtle,
                # everything-looks-slightly-wrong failure rather than an obvious one.
                try:
                    asset.set_editor_property("srgb", False)
                    asset.set_editor_property("compression_settings",
                                              unreal.TextureCompressionSettings.TC_NORMALMAP)
                except Exception:
                    pass
            elif is_mask:
                try:
                    asset.set_editor_property("srgb", False)
                except Exception:
                    pass
            return asset
    return None


def material_is_decal(material):
    """True if `material` is already a Deferred Decal domain material."""
    wanted = getattr(unreal.MaterialDomain, "MD_DEFERRED_DECAL", None)
    if wanted is None:
        return False
    try:
        return material.get_editor_property("material_domain") == wanted
    except Exception:
        return False


def build_material(name, base_file, normal_file, dest_path, texture_cache, log, decal=False,
                   opacity=1.0, use_texture_alpha=False, rebuild=False):
    """
    Creates a Material with the given base colour / normal wired in, or returns None.

    A plain Material (not an instance of some master) because there is no master material to instance
    from - the game's own material graphs are not recoverable from cooked data, so this builds the
    minimum that displays the extracted textures correctly.

    `decal=True` builds it in the Deferred Decal domain instead - a mesh decal. The ribbons are the
    reason: the game draws them as projected decals, and a surface-domain mesh lying on the terrain
    writes depth, so it needs lifting clear of the ground (a visible lip at grazing angles) and it hides
    the landscape grass behind it. A decal-domain material is composited into the GBuffer instead, so it
    blends onto whatever it covers and occludes nothing.
    """
    asset_path = f"{dest_path}/{name}"
    if unreal.EditorAssetLibrary.does_asset_exist(asset_path):
        existing = unreal.EditorAssetLibrary.load_asset(asset_path)
        # `rebuild` is for a caller fixing a material it built itself. Domain equality is not enough
        # there: a decal whose opacity came out wrong is still a decal, so a domain check reuses it and
        # the fix silently does nothing.
        if rebuild and isinstance(existing, unreal.Material):
            log(f"      material '{name}': rebuilding from scratch")
            try:
                unreal.EditorAssetLibrary.delete_asset(asset_path)
            except Exception as exc:
                log(f"      material '{name}': delete refused ({type(exc).__name__}: {exc})")
            # Deleting an asset something still references can be refused rather than forced, and the
            # create below would then fail with no explanation at all. Said plainly instead: this is the
            # one failure that looks exactly like the bug it was meant to fix.
            if unreal.EditorAssetLibrary.does_asset_exist(asset_path):
                log(f"      material '{name}': could not be deleted - it is still referenced. Delete "
                    f"{asset_path} in the Content Browser and run this again")
                return None
        # A material built by an earlier run in the other domain is the wrong asset, not a reusable one:
        # the domain decides which render pass draws it, and the opacity pin only exists in one of them.
        elif isinstance(existing, unreal.Material) and bool(decal) != material_is_decal(existing):
            log(f"      material '{name}': rebuilding - the existing asset is "
                f"{'surface' if decal else 'decal'} domain and this pass wants "
                f"{'decal' if decal else 'surface'}")
            unreal.EditorAssetLibrary.delete_asset(asset_path)
        elif isinstance(existing, unreal.Material):
            # Reuse is silent no longer. Materials live in a shared /Game/<content-root>/Materials
            # folder keyed only by slot name, so one built by an earlier run - possibly before
            # --tex-root existed, or for a different course that happened to use the same slot name -
            # is reused forever, textures or not. That is invisible in the stats above, which count
            # what the *sidecar* offered rather than what the material ended up containing.
            log(f"      material '{name}': reusing existing asset (delete {dest_path} to rebuild)")
            return existing

    material = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
        name, dest_path, unreal.Material, unreal.MaterialFactoryNew())
    if material is None:
        return None

    def texture_for(path, is_normal):
        if path in texture_cache:
            return texture_cache[path]
        asset = import_texture(path, f"{dest_path}/Textures", is_normal)
        texture_cache[path] = asset
        return asset

    base_node = None
    if base_file:
        texture = texture_for(base_file, False)
        if texture is not None:
            node = unreal.MaterialEditingLibrary.create_material_expression(
                material, unreal.MaterialExpressionTextureSample, -400, 0)
            node.texture = texture
            unreal.MaterialEditingLibrary.connect_material_property(
                node, "RGB", unreal.MaterialProperty.MP_BASE_COLOR)
            base_node = node

    if normal_file:
        texture = texture_for(normal_file, True)
        if texture is not None:
            node = unreal.MaterialEditingLibrary.create_material_expression(
                material, unreal.MaterialExpressionTextureSample, -400, 300)
            node.texture = texture
            unreal.MaterialEditingLibrary.connect_material_property(
                node, "RGB", unreal.MaterialProperty.MP_NORMAL)

    if decal:
        make_decal_domain(material, base_node, name, log, opacity=opacity,
                          use_texture_alpha=use_texture_alpha)

    unreal.MaterialEditingLibrary.recompile_material(material)
    return material


def make_decal_domain(material, base_node, name, log, opacity=1.0, use_texture_alpha=False):
    """
    Turn a freshly built material into a mesh decal. True if the domain took.

    Opacity is where a decal differs from a surface: in the decal domain that pin is how much of the
    decal lands on the surface underneath, so 0 there is not a subtle difference - it is a decal that
    renders nothing at all, indistinguishable from a ribbon that failed to build.

    It is a constant, deliberately, and NOT the base texture's alpha. Wiring the alpha is what made the
    first decal build invisible: the assumption was that a texture with no authored alpha samples A as 1,
    but these PNGs all carry a real alpha channel, and a game texture's alpha is whatever that game put
    there - frequently zero, or a mask meaning something else entirely. Reading it as coverage turned
    nine ribbons off. `use_texture_alpha` is the opt-in for a texture known to have a real coverage mask.
    """
    domain = getattr(unreal.MaterialDomain, "MD_DEFERRED_DECAL", None)
    if domain is None:
        log(f"      material '{name}': this build has no Deferred Decal domain - leaving it as a surface "
            f"material, which needs a z-offset and will hide grass")
        return False
    try:
        material.set_editor_property("material_domain", domain)
    except Exception as exc:
        log(f"      material '{name}': could not set the decal domain ({type(exc).__name__}: {exc})")
        return False

    # DBM_TRANSLUCENT is the mode that writes colour, normal and roughness - i.e. it looks like paint on
    # the ground rather than replacing it. The others drop channels this material has.
    blend = getattr(unreal.DecalBlendMode, "DBM_TRANSLUCENT", None)
    if blend is not None:
        try:
            material.set_editor_property("decal_blend_mode", blend)
        except Exception:
            pass

    # A static mesh drawn with a decal-domain material is a "mesh decal", and some builds gate that
    # behind its own usage flag. Without the flag the engine refuses the combination and substitutes the
    # default material, so it is worth setting and harmless where the property does not exist.
    for field in ("used_with_mesh_decals", "used_with_static_lighting"):
        try:
            material.set_editor_property(field, True)
        except Exception:
            pass

    editing = unreal.MaterialEditingLibrary
    try:
        if use_texture_alpha and base_node is not None:
            editing.connect_material_property(base_node, "A", unreal.MaterialProperty.MP_OPACITY)
        else:
            solid = editing.create_material_expression(material, unreal.MaterialExpressionConstant,
                                                       -400, 200)
            solid.set_editor_property("r", float(opacity))
            editing.connect_material_property(solid, "", unreal.MaterialProperty.MP_OPACITY)
    except Exception as exc:
        log(f"      material '{name}': the decal opacity pin would not connect "
            f"({type(exc).__name__}: {exc}) - the decal will render invisible")
        return False
    return True


# Landscape layer name -> flat colour, used when no texture can be resolved for that layer. Not
# decoration: a golf course's layers are its fairways, greens, bunkers and rough, so colouring them
# apart turns a uniformly white terrain into one where you can see whether the *masks* landed in the
# right places - which is the thing worth checking before anyone invests in real layer textures.
LANDSCAPE_LAYER_COLOURS = [
    (("fairway",), (0.24, 0.44, 0.16)),
    (("green", "putt"), (0.28, 0.52, 0.18)),
    (("rough",), (0.20, 0.34, 0.12)),
    (("bunker", "sand"), (0.78, 0.70, 0.48)),
    (("water", "ocean", "lake"), (0.10, 0.24, 0.34)),
    (("cliff", "rock", "stone"), (0.42, 0.40, 0.37)),
    (("road", "path", "cart"), (0.38, 0.36, 0.34)),
    (("dirt", "ground", "soil", "mud"), (0.34, 0.26, 0.18)),
    # 'base' grouped with turf deliberately, and it is a guess rather than a reading of the data: a
    # layer named only BASE says nothing about its surface, but it is the bottom layer of a golf course,
    # which is grass everywhere the painted layers do not cover. Aberdeen's BASE covers most of the
    # course, so leaving it neutral grey made a green course look like a desert. The per-layer log line
    # names whatever texture this picks, so the guess is visible rather than silent.
    (("grass", "turf", "base"), (0.26, 0.42, 0.16)),
]

# UV0 on a landscape chunk is in landscape quad space (one unit per quad), so a detail texture sampled
# with it raw gets one tile per quad. At the measured 50-unit quad scale that is a tile every ~0.5 m;
# quartering it gives a ~2 m tile, which reads as ground rather than as noise.
LANDSCAPE_DETAIL_TILING = 0.25


def landscape_layer_name(png_path):
    """
    'Layer_Google_LayerInfo.png' -> 'Google', 'FAIRWAY_layerInfo.png' -> 'FAIRWAY'.

    Case-insensitive on the affixes, which is not fussiness: Aberdeen_in_02 spells it `_layerInfo`
    with a lower-case L, and a case-sensitive strip left every token as 'fairway_layerinfo' - matching
    no texture at all and turning nine correctly-named golf layers into flat colours.
    """
    name = os.path.splitext(os.path.basename(png_path))[0]
    for suffix in ("_LayerInfo",):
        if name.lower().endswith(suffix.lower()):
            name = name[: -len(suffix)]
    for prefix in ("LandscapeLayer_", "Layer_"):
        if name.lower().startswith(prefix.lower()):
            name = name[len(prefix):]
            break
    return name


def landscape_layer_colour(layer_name):
    lowered = layer_name.lower()
    for tokens, colour in LANDSCAPE_LAYER_COLOURS:
        if any(t in lowered for t in tokens):
            return colour
    # Unrecognised layers get a stable mid-grey rather than a random colour: an unexpected hue reads as
    # meaning something, and here it would mean nothing.
    return (0.45, 0.45, 0.45)


def resolve_layer_texture(layer_name, tex_root):
    """
    A base-colour texture for one landscape layer, matched by name under --tex-root, or None.

    Cooked data does not record which texture a landscape layer used - that lives in the layered
    material's graph, which is not recoverable - so this is a name match, not a lookup: a layer called
    'Rough' next to a 'T_rough01_BC.png' is almost certainly its texture, and when nothing matches the
    caller falls back to a flat colour rather than inventing one.
    """
    if not tex_root or not os.path.isdir(tex_root):
        return None

    token = layer_name.lower().replace("_lyr", "").replace("lyr", "").strip("_ ")
    if len(token) < 3:
        return None

    # Compound layer names need a second attempt. 'HEAVYROUGH' and 'LIGHTROUGH' are rough, 'FAIRWAYBUNKER'
    # is a bunker - but none of those strings appears in T_rough01_BC or T_greenbunker01_BC, so a plain
    # substring match on the whole token finds nothing. Falling back to the surface keywords we already
    # know about, and preferring the LAST one in the name, follows how these names compound in English:
    # the head noun is last, so FAIRWAYBUNKER is a kind of bunker rather than a kind of fairway.
    tokens = [token]
    keywords = [k for tokens_, _ in LANDSCAPE_LAYER_COLOURS for k in tokens_]
    hits = sorted(((token.rfind(k), k) for k in keywords if k in token), reverse=True)
    tokens.extend(k for _pos, k in hits)

    # Last resort, the synonyms from the same colour group: a 'MUD' layer has no T_mud* texture in
    # Aberdeen's set, but its group also covers dirt/ground/soil and T_Ground01_D is a far better answer
    # than a flat brown. Only reached once the layer's own name and its head noun have both missed.
    for group, _colour in LANDSCAPE_LAYER_COLOURS:
        if any(k in token for k in group):
            tokens.extend(k for k in group if k not in tokens)

    # Base-colour suffixes only. Matching a layer against its own normal or roughness map would wire a
    # blue-ish normal texture in as albedo, which looks like a bug in the blend rather than a bad match.
    base_suffixes = ("_bc", "_d", "_col", "_albedo", "_basecolor", "_diffuse")

    # Walked once and reused for every token: tex_root is the whole texture output (976 files on
    # Aberdeen), and re-walking it per token per layer per chunk turns a name match into real I/O.
    candidates = []
    for current, _dirs, files in os.walk(tex_root):
        for file_name in files:
            if not file_name.lower().endswith(".png"):
                continue
            stem = os.path.splitext(file_name)[0].lower()
            for suffix in base_suffixes:
                if stem.endswith(suffix):
                    # Matched against the stem WITHOUT its base-colour suffix. Leaving the suffix on is
                    # how a layer called 'BASE' matched HazardStake_BaseColor.png - "base" is a substring
                    # of "basecolor" - and painted an entire golf course with a hazard-stake texture. The
                    # suffix says what kind of map a file is; it is never part of the subject's name.
                    candidates.append((stem[: -len(suffix)], os.path.join(current, file_name)))
                    break

    # Tokens in order of confidence: the layer's own name first, then its head noun. Returning on the
    # first token that matches anything keeps an exact name from being beaten by a keyword.
    for candidate_token in tokens:
        best = None
        for stem, path in candidates:
            if candidate_token not in stem:
                continue
            # Shortest name wins: 'T_rough01_BC' over 'T_rough01_detail_overlay_BC', on the assumption
            # that the plainest name is the layer's main texture.
            if best is None or len(os.path.basename(path)) < len(os.path.basename(best)):
                best = path
        if best:
            return best
    return None


# Cooked names for a course-wide baked terrain texture, in the order they are preferred. Golfzon's maps
# ship T_<map>_BaseTexture; the others are here because the same idea is spelled differently across UE
# projects and matching a couple of extra names costs nothing.
LANDSCAPE_BAKED_SUFFIXES = ("_basetexture", "_base_texture", "_colormap", "_color_map", "_diffusemap")


def find_baked_landscape_texture(tex_root, umap_path):
    """
    The course-wide baked terrain texture for this map, or None.

    Why this beats the per-layer blend: the layer textures are *detail* textures - a 2 m tile of grass,
    sand or rock - and nothing in cooked data says what large-scale colour the artist painted over them.
    Blending them alone gives a terrain the average colour of its detail textures, which is why Aberdeen's
    course came out sandy tan: grass_summer_b_d's own mean is (127, 108, 74), a brown-olive, and mip
    averaging at distance shows exactly that. The baked texture is one image covering the whole course at
    the colour the game actually renders, so it carries the large-scale variation the blend cannot invent.

    The map's own name must appear in the file name: a bare *_BaseTexture match would happily pick up some
    prop's baked texture and paint the course with it.
    """
    if not tex_root or not os.path.isdir(tex_root) or not umap_path:
        return None
    stem = os.path.splitext(os.path.basename(umap_path))[0].lower()
    if len(stem) < 3:
        return None

    best = None
    for current, _dirs, files in os.walk(tex_root):
        for file_name in files:
            if not file_name.lower().endswith(".png"):
                continue
            lowered = os.path.splitext(file_name)[0].lower()
            if stem not in lowered:
                continue
            if not any(lowered.endswith(suffix) for suffix in LANDSCAPE_BAKED_SUFFIXES):
                continue
            path = os.path.join(current, file_name)
            # Shortest name wins, same rule as the layer match: the plainest name is the main texture.
            if best is None or len(file_name) < len(os.path.basename(best)):
                best = path
    return best


def build_landscape_chunk_material(name, chunk_dir, dest_path, tex_root, texture_cache, log,
                                   baked=None, quad_extent=None, flip_v=False):
    """
    A material for one landscape chunk, blending that chunk's own layer weightmaps, or None.

    Why per chunk and not one shared material: the landscape stage writes each chunk's weightmaps and
    normal map sized to that chunk's own extent, and the chunk mesh's UV1 is normalised 0-1 over exactly
    that extent (MeshConverter's `weightmapUv = (textureUv - min) * 1/(max-min+1)`, computed from the
    components in that one call). One shared material would sample every chunk's mask with another
    chunk's UVs. Chunks also differ in which layers they carry at all - Practice_park1's chunk 0 has one
    layer, others have five.

    UV1 for the masks and the normal map, UV0 (tiled) for detail textures, which is what UV0's quad-space
    range is for.

    Base colour has two possible sources. With a course-wide baked texture (see
    find_baked_landscape_texture) and the manifest's QuadExtent, UV0 is remapped to 0-1 across the whole
    landscape and that one image is sampled - the game's own terrain colour, and the only source of
    large-scale variation. Without either, the per-layer weightmap blend is used instead. The two are not
    combined: multiplying a baked colour by detail textures that already average brown would darken and
    muddy exactly the thing the baked texture is there to get right.
    """
    weightmaps = sorted(glob.glob(os.path.join(chunk_dir, "*_LayerInfo.png")))
    normal_map = os.path.join(chunk_dir, "NormalMap_DX.png")
    has_normal = os.path.isfile(normal_map)
    use_baked = bool(baked and quad_extent)
    if not weightmaps and not has_normal and not use_baked:
        log(f"      {name}: no weightmaps or normal map in {os.path.basename(chunk_dir)}/ - no material")
        return None

    asset_path = f"{dest_path}/{name}"
    if unreal.EditorAssetLibrary.does_asset_exist(asset_path):
        existing = unreal.EditorAssetLibrary.load_asset(asset_path)
        if isinstance(existing, unreal.Material):
            # Said out loud: silently reusing is why a second run into the same --content-root logged
            # "5/5 chunk(s) got a blended material" with no per-chunk detail beneath it, which reads as
            # the blend having been skipped rather than as it having been built on the previous run.
            log(f"      {name}: reusing existing material (delete it under {dest_path} to rebuild)")
            return existing

    material = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
        name, dest_path, unreal.Material, unreal.MaterialFactoryNew())
    if material is None:
        return None

    def expression(cls, x, y):
        return unreal.MaterialEditingLibrary.create_material_expression(material, cls, x, y)

    def texture_for(path, is_normal, is_mask=False):
        if path not in texture_cache:
            texture_cache[path] = import_texture(path, f"{dest_path}/Textures", is_normal, is_mask)
        return texture_cache[path]

    def uv_node(index, tiling, y):
        node = expression(unreal.MaterialExpressionTextureCoordinate, -1100, y)
        node.coordinate_index = index
        if tiling != 1.0:
            node.u_tiling = tiling
            node.v_tiling = tiling
        return node

    def sample(texture, uv, x, y):
        node = expression(unreal.MaterialExpressionTextureSample, x, y)
        node.texture = texture
        if uv is not None:
            unreal.MaterialEditingLibrary.connect_material_expressions(uv, "", node, "UVs")
        return node

    def resolve_layers():
        """
        The layers to blend, ORDERED: each is lerped over the ones before it, so whatever comes last wins
        wherever its weight is high. Aberdeen_in_02 has a scratch layer, TEMP01, that matches no texture
        and sorted last by filename - so its flat grey was painted over every correctly-textured layer
        beneath it, repainting the whole course grey. Textured layers therefore go last; the flat ones sit
        underneath and only show through where nothing textured has weight.

        Called only when the blend is actually going to be used: resolve_layer_texture walks the whole
        texture output once per layer, which is real I/O to throw away.
        """
        layers = [(weightmap, landscape_layer_name(weightmap),
                   resolve_layer_texture(landscape_layer_name(weightmap), tex_root))
                  for weightmap in weightmaps]
        layers.sort(key=lambda entry: entry[2] is not None)
        return layers

    def constant2(x, y, value_x, value_y):
        node = expression(unreal.MaterialExpressionConstant2Vector, x, y)
        node.r = value_x
        node.g = value_y
        return node

    def baked_base_colour():
        """
        Samples the course-wide baked texture through UV0 remapped to 0-1, or None.

        UV0 is the only channel that means the same thing in every chunk: MeshConverter writes it as
        absolute quad coordinates (vertX * scaleFactor + SectionBaseX), whereas UV1 is normalised against
        the batch of components that one chunk was exported from. So the remap is landscape-wide, from the
        manifest's QuadExtent, and every chunk gets the same arithmetic with the same numbers - which is
        what makes their sampled colours line up into one continuous course.

            uv = uv0 * (1/w, ±1/h) - (minX/w, ...)

        Flipping V is a sign on the scale plus a shifted offset (v' = 1 - (y-minY)/h), because which way
        up the baked image is is not recorded anywhere - see --landscape-baked-flip-v.
        """
        texture = texture_for(baked, False)
        if texture is None:
            return None
        width = quad_extent.get("Width") or 0
        height = quad_extent.get("Height") or 0
        if width <= 0 or height <= 0:
            log(f"      {name}: QuadExtent has no usable size - baked terrain texture skipped")
            return None
        min_x = quad_extent.get("MinX") or 0
        min_y = quad_extent.get("MinY") or 0

        scale_v = -1.0 / height if flip_v else 1.0 / height
        offset_v = -(min_y / height + 1.0) if flip_v else min_y / height

        uv = uv_node(0, 1.0, -700)
        scaled = expression(unreal.MaterialExpressionMultiply, -1000, -700)
        unreal.MaterialEditingLibrary.connect_material_expressions(uv, "", scaled, "A")
        unreal.MaterialEditingLibrary.connect_material_expressions(
            constant2(-1000, -560, 1.0 / width, scale_v), "", scaled, "B")
        shifted = expression(unreal.MaterialExpressionSubtract, -850, -700)
        unreal.MaterialEditingLibrary.connect_material_expressions(scaled, "", shifted, "A")
        unreal.MaterialEditingLibrary.connect_material_expressions(
            constant2(-1000, -620, min_x / width, offset_v), "", shifted, "B")
        return (sample(texture, shifted, -650, -700), "RGB")

    wired = []
    try:
        # --- base colour, source 1: the course-wide baked texture ------------------------------------
        # Preferred whenever it exists. The layer blend below is a reconstruction; this is the real thing.
        if use_baked:
            baked_colour = baked_base_colour()
            if baked_colour is not None:
                unreal.MaterialEditingLibrary.connect_material_property(
                    baked_colour[0], baked_colour[1], unreal.MaterialProperty.MP_BASE_COLOR)
                wired.append(f"baked={os.path.basename(baked)}"
                             + (" (V flipped)" if flip_v else ""))
            else:
                use_baked = False

        # --- base colour, source 2: weight-blend the layers, flat ones first, textured over them -----
        blend = None                      # (expression, output_name)
        resolved = [] if use_baked else resolve_layers()
        mask_uv = uv_node(1, 1.0, -200) if resolved else None
        detail_uv = None
        for i, (weightmap, layer, layer_texture_file) in enumerate(resolved):
            if layer_texture_file:
                texture = texture_for(layer_texture_file, False)
                if texture is None:
                    layer_texture_file = None
            if layer_texture_file:
                if detail_uv is None:
                    detail_uv = uv_node(0, LANDSCAPE_DETAIL_TILING, -400)
                colour = (sample(texture, detail_uv, -900, i * 260), "RGB")
                wired.append(f"{layer}={os.path.basename(layer_texture_file)}")
            else:
                node = expression(unreal.MaterialExpressionConstant3Vector, -900, i * 260)
                r, g, b = landscape_layer_colour(layer)
                node.constant = unreal.LinearColor(r, g, b, 1.0)
                colour = (node, "")
                wired.append(f"{layer}=flat")

            if blend is None:
                blend = colour
                continue

            # Later layers paint over earlier ones through their own weight, which is how a landscape
            # material stacks them; the R channel is enough because the exporter writes each weight into
            # all four (FColor(weight, weight, weight, weight)).
            mask = sample(texture_for(weightmap, False, is_mask=True), mask_uv, -650, i * 260)
            lerp = expression(unreal.MaterialExpressionLinearInterpolate, -350, i * 260)
            unreal.MaterialEditingLibrary.connect_material_expressions(blend[0], blend[1], lerp, "A")
            unreal.MaterialEditingLibrary.connect_material_expressions(colour[0], colour[1], lerp, "B")
            unreal.MaterialEditingLibrary.connect_material_expressions(mask, "R", lerp, "Alpha")
            blend = (lerp, "")

        if blend is not None:
            unreal.MaterialEditingLibrary.connect_material_property(
                blend[0], blend[1], unreal.MaterialProperty.MP_BASE_COLOR)

        # --- normal: the one channel that is unambiguously correct here ----------------------------
        # It is generated by the same pass that generates the mesh, at the chunk's own extent, so it
        # lines up with UV1 exactly. Even with every layer falling back to a flat colour, this alone
        # makes the terrain read as terrain instead of as flat shading.
        if has_normal:
            texture = texture_for(normal_map, True)
            if texture is not None:
                node = sample(texture, uv_node(1, 1.0, 500), -650, -400)
                unreal.MaterialEditingLibrary.connect_material_property(
                    node, "RGB", unreal.MaterialProperty.MP_NORMAL)
                wired.append("normal=NormalMap_DX")

        unreal.MaterialEditingLibrary.recompile_material(material)
    except Exception as exc:
        # A half-wired material still beats the white default, so keep whatever got connected.
        log(f"      {name}: material only partly built ({type(exc).__name__}: {exc})")

    if wired:
        log(f"      {name}: {', '.join(wired)}")
    return material


def apply_materials(mesh_asset, mesh_source_file, material_index, texture_index, content_root,
                    texture_cache, material_cache, stats, log):
    """
    Rebuilds and assigns a material per slot on an imported mesh.

    Slot names come from the imported mesh itself rather than the manifest, because the manifest only
    records *override* materials (which most placements do not have) - a mesh's own default materials
    live inside the asset, and the glb preserved their names, which is the only link back to the
    sidecars.
    """
    assigned = {}
    try:
        slots = list(mesh_asset.get_editor_property("static_materials") or [])
    except Exception:
        return assigned

    mesh_dir = os.path.dirname(mesh_source_file)
    for index, slot in enumerate(slots):
        try:
            slot_name = str(slot.material_slot_name)
        except Exception:
            continue
        if not slot_name:
            continue

        if slot_name in material_cache:
            material = material_cache[slot_name]
        else:
            base, normal, how = material_textures(slot_name, material_index, texture_index, mesh_dir, log)
            stats[how] = stats.get(how, 0) + 1
            if base is None and normal is None:
                material_cache[slot_name] = None
                continue
            dest, _ = content_path_for(f"x/Content/Materials/{slot_name}", content_root)
            try:
                material = build_material(slot_name, base, normal, dest, texture_cache, log)
            except Exception as exc:
                log(f"      material '{slot_name}' failed: {type(exc).__name__}: {exc}")
                material = None
            material_cache[slot_name] = material

        if material is not None:
            # No recompile here: build_material already did it once when the material was created, and
            # the cache means this loop revisits the same material for every mesh that uses it - the
            # harness measured 168 recompiles for 4 actual materials before this was removed.
            try:
                mesh_asset.set_material(index, material)
                assigned[index] = material
            except Exception as exc:
                log(f"      could not assign '{slot_name}' to slot {index}: {type(exc).__name__}")

    # Returned so the placement passes can set the same materials on each spawned COMPONENT as well.
    # Observed on Aberdeen_in_02: every actor rendered MI_Cry_Aber_clubhouseSubMtl_* - the materials
    # glTF import invents from the .glb's material names, white vector parameters with no textures -
    # even though these assignments reported no error. Whatever the component is picking up (an import
    # override, or the asset change not reaching already-referenced components), setting it per component
    # is the level that actually decides what gets drawn.
    return assigned


def import_static_mesh(source_file, dest_path, asset_name):
    """
    Imports one .glb and returns the StaticMesh asset, or None.

    Resolution is by *what actually got imported* (task.imported_object_paths) rather than by assuming
    the asset lands at dest_path/asset_name: glTF import goes through Interchange, which is free to name
    things after the mesh inside the file and to emit extra assets (materials, textures) alongside it.
    Guessing the path is how this silently returns None for meshes that imported perfectly well.
    """
    task = unreal.AssetImportTask()
    task.filename = source_file
    task.destination_path = dest_path
    task.destination_name = asset_name
    task.automated = True          # no modal import dialog - required for headless
    task.replace_existing = True
    task.save = False              # saved in one pass at the end instead of per asset

    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])

    imported = list(task.get_editor_property("imported_object_paths") or [])
    for path in imported:
        asset = unreal.EditorAssetLibrary.load_asset(path)
        if isinstance(asset, unreal.StaticMesh):
            return asset

    # Interchange sometimes reports the containing package rather than each object, so fall back to
    # scanning what now exists at the destination before giving up.
    for path in imported:
        for candidate in unreal.EditorAssetLibrary.list_assets(os.path.dirname(path), recursive=False):
            asset = unreal.EditorAssetLibrary.load_asset(candidate)
            if isinstance(asset, unreal.StaticMesh):
                return asset
    return None


def enable_nanite(mesh, log):
    """
    Turns Nanite on for one StaticMesh. Returns True if it took, False if this build cannot.

    Two routes because the API moved: 5.2+ has StaticMeshEditorSubsystem.set_nanite_settings, which
    applies the change and rebuilds; before that the settings struct is set on the asset directly and the
    mesh has to be rebuilt by hand. Whichever path runs, a build somewhere without either has to fail
    quietly per mesh rather than take the import down - Nanite is an optimisation, not the point.

    NOT verified in a running editor (no Unreal on the machine this was written on) - the flag is
    off by default for that reason, and the log says how many meshes it actually reported success for.
    """
    try:
        settings = mesh.get_editor_property("nanite_settings")
        if settings.get_editor_property("enabled"):
            return True
        settings.set_editor_property("enabled", True)
    except Exception as exc:
        log(f"    nanite: cannot read/modify nanite_settings ({type(exc).__name__}) - skipping")
        return False

    try:
        subsystem = unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem)
        subsystem.set_nanite_settings(mesh, settings, apply_changes=True)
        return True
    except Exception:
        pass

    try:
        mesh.set_editor_property("nanite_settings", settings)
        # build() is what makes the flag take effect on pre-5.2 builds; without it the setting is stored
        # and the mesh still renders the old way, which would report success and change nothing.
        try:
            mesh.build()
        except Exception:
            pass
        return True
    except Exception as exc:
        log(f"    nanite: could not apply ({type(exc).__name__})")
        return False


def mount_root_of(manifest):
    """
    The pak's mount root ('U1Project', 'ScreenGolf'), taken from the manifest's own Umap path, or None.

    Used to translate a `/Game/...` package path into the on-disk layout the mesh stage writes, since
    `/Game/` IS `<mount root>/Content/` - the same folder named two different ways.
    """
    umap = manifest.get("Umap") or ""
    head = umap.split("/", 1)[0]
    return head or None


def resolve_mesh_file(mesh_root, rel, mount_root, materialized_root=None):
    """
    The mesh file for a manifest-relative path, trying the `/Game/` alias, or None.

    A materialized root wins when it holds this mesh: blender_materialize.py mirrors the same relative
    layout, so the two trees are interchangeable file for file, and the materialized copy is the same
    geometry with its textures embedded. It is only a preference, not a switch - a partial materialize
    run (--limit, --filter) leaves most meshes only in the original tree, and those still import.

    Some placements record their mesh as `Game/Objects/AD/SM_ADBoard_0.glb` - a *package* path - while
    the mesh stage writes files under the *mount* path (`U1Project/Content/Objects/AD/...`). They name
    the same asset, so a straight join misses it. Observed on Aberdeen_in_02, where the meshes in
    question came in via blueprint components rather than via the map's own component list.
    """
    lowered = rel.replace("\\", "/").lstrip("/")
    alias = None
    if mount_root and lowered.lower().startswith("game/"):
        alias = f"{mount_root}/Content/{lowered[len('game/'):]}"

    for root in (materialized_root, mesh_root):
        if not root:
            continue
        direct = os.path.join(root, rel.replace("/", os.sep))
        if os.path.isfile(direct):
            return direct
        if alias:
            candidate = os.path.join(root, alias.replace("/", os.sep))
            if os.path.isfile(candidate):
                return candidate
    return None


def import_all_meshes(manifest, mesh_root, tex_root, content_root, no_materials, dry_run, log,
                      materialized_root=None, materials="auto", nanite=False):
    """package path -> StaticMesh, importing each distinct mesh exactly once."""
    # InstancedMeshes included: a foliage component references its mesh exactly like a static-mesh
    # placement does, and leaving it out here would import the terrain and props but none of the trees.
    entries = (list(manifest.get("StaticMeshes") or [])
               + list(manifest.get("SplineMeshes") or [])
               + list(manifest.get("InstancedMeshes") or []))
    wanted = {}
    for e in entries:
        mesh = e.get("Mesh") or {}
        pkg, rel = mesh.get("Package"), mesh.get("File")
        if pkg and rel:
            wanted.setdefault(pkg, rel)

    log(f"{len(wanted)} distinct mesh(es) referenced by {len(entries)} placement(s)")
    by_package = {}
    # slot index -> material, per mesh package. Threaded out to the placement passes so they can set the
    # same materials on each spawned component: the asset-level assignment alone was not what decided
    # what actually rendered.
    materials_by_package = {}
    missing, failed = [], []

    # Built once: both indexes are basename lookups over the whole output tree, because a material's
    # sidecar sits at the *material's* package path rather than next to the mesh that uses it (verified:
    # SM_roads_a.glb is in .../road/ while its M_roads.json is in .../road/1/), so a sibling-file lookup
    # would miss most of them.
    have_materialized = bool(materialized_root) and os.path.isdir(materialized_root)
    if have_materialized:
        log(f"materialized meshes: {materialized_root} (preferred over --mesh-root where present)")

    # A materialized .glb already carries its textures, so rebuilding materials over it would import the
    # same pixels a second time and throw the embedded ones away. An un-materialized one carries material
    # names and nothing else, so it MUST be rebuilt or it renders white. Under 'auto' that is decided per
    # mesh from where the file was actually found, which is what makes a partial materialize run
    # (--limit/--filter, or a mesh Blender failed on) come out fully textured either way.
    def wants_sidecar_materials(source):
        if no_materials:
            return False
        if materials == "sidecar":
            return True
        if materials == "glb":
            return False
        return not (have_materialized and source.startswith(materialized_root))

    # Indexes are still needed unless nothing can possibly be rebuilt.
    may_rebuild = not no_materials and materials != "glb"
    if materials == "glb" and not no_materials:
        log("materials: keeping what glTF import makes of the .glb's embedded textures (--materials glb) "
            "- no Material assets are built from the sidecars")
    elif materials == "auto" and have_materialized:
        log("materials: auto - materialized meshes keep their embedded textures, any mesh found only "
            "under --mesh-root gets Material assets built from its sidecars")

    material_index, texture_index = {}, {}
    if may_rebuild and not dry_run:
        material_index = index_files(mesh_root, {".json"})
        texture_index = index_files(mesh_root, {".png", ".tga", ".jpg"})
        if tex_root and os.path.isdir(tex_root):
            for stem, path in index_files(tex_root, {".png", ".tga", ".jpg"}).items():
                texture_index.setdefault(stem, path)
        log(f"indexed {len(material_index)} material sidecar(s) and {len(texture_index)} texture(s)")
    texture_cache, material_cache = {}, {}
    material_stats = {}

    mount_root = mount_root_of(manifest)
    aliased = 0
    # Counted so the log can prove which route each mesh took. Without it, "auto" is a silent decision
    # and a materialize run that produced nothing usable looks identical to one that worked.
    from_materialized = kept_embedded = nanite_on = 0
    for i, (pkg, rel) in enumerate(sorted(wanted.items()), 1):
        source = resolve_mesh_file(mesh_root, rel, mount_root, materialized_root)
        if source is None:
            missing.append(rel)
            continue
        if not source.endswith(rel.replace("/", os.sep)):
            aliased += 1
        if have_materialized and source.startswith(materialized_root):
            from_materialized += 1

        dest_path, asset_name = content_path_for(pkg, content_root)
        existing = f"{dest_path}/{asset_name}"

        asset = None
        if unreal.EditorAssetLibrary.does_asset_exist(existing):
            candidate = unreal.EditorAssetLibrary.load_asset(existing)
            if isinstance(candidate, unreal.StaticMesh):
                asset = candidate

        if asset is None:
            if dry_run:
                by_package[pkg] = None
                continue
            try:
                asset = import_static_mesh(source, dest_path, asset_name)
            except Exception as exc:
                failed.append(f"{rel}: {type(exc).__name__}: {exc}")
                continue
            if asset is None:
                failed.append(f"{rel}: imported but no StaticMesh found in the result")
                continue

        by_package[pkg] = asset
        if nanite and not dry_run and enable_nanite(asset, log):
            nanite_on += 1
        # Applied whether the mesh was just imported or was already present from an earlier run:
        # attaching this to the import branch alone meant a second run - or any pre-existing asset -
        # silently produced correctly placed but untextured meshes, with nothing in the log saying so.
        if not no_materials and not wants_sidecar_materials(source):
            kept_embedded += 1
        if wants_sidecar_materials(source) and not dry_run:
            materials_by_package[pkg] = apply_materials(
                asset, source, material_index, texture_index, content_root,
                texture_cache, material_cache, material_stats, log)

        if i % 10 == 0:
            log(f"  imported {i}/{len(wanted)}")

    if aliased:
        log(f"{aliased} mesh(es) found via the /Game/ -> {mount_root}/Content/ alias")
    if missing:
        log(f"WARNING: {len(missing)} mesh file(s) not found under --mesh-root - run the mesh stage first")
        # A `/Game/` path here means something specific, so say it rather than leaving it as "missing".
        # The extractor names an asset from its resolved object: when CUE4Parse finds the referenced
        # package in the mounted paks it resolves to an export and the name comes out as the *mount*
        # path (U1Project/Content/...), which is what all the meshes that DO import look like. Only when
        # the package cannot be found does it fall back to the import table's stored name - the cooked
        # `/Game/...` package path (Package.cs, ResolveImport -> ResolvedImportObject). So a surviving
        # `/Game/` path is the extractor saying "this asset is referenced but is not in these paks":
        # re-running the mesh stage cannot conjure it, and neither can a wider --filter.
        absent = [m for m in missing if m.replace("\\", "/").lower().startswith("game/")]
        if absent:
            log(f"    {len(absent)} of those are /Game/ paths, which means the extractor could not find "
                "the package in the paks at all - the reference is in the level but the asset is not "
                "shipped in them. Confirm with: GolfzonExport.exe --paks ... --list-files --filter "
                "\"**/<folder>/**\". Re-exporting will not help; the mesh has to come from elsewhere.")
        for m in missing[:20]:
            log(f"    missing: {m}")
        if len(missing) > 20:
            log(f"    ... and {len(missing) - 20} more")
    for f in failed:
        log(f"    import failed: {f}")

    if nanite:
        log(f"nanite: enabled on {nanite_on}/{len(by_package)} mesh(es)")
    if have_materialized:
        log(f"geometry: {from_materialized}/{len(by_package) + len(missing) + len(failed)} mesh(es) came "
            f"from the materialized tree" + (f", {kept_embedded} of them keeping their embedded textures"
                                             if kept_embedded else ""))
        if not from_materialized:
            log("WARNING: none of the level's meshes were found under --materialized-root - the "
                "materialize stage either has not run for these meshes or wrote them elsewhere, so this "
                "is the ordinary sidecar import")

    if material_stats:
        log("material sources: "
            + ", ".join(f"{k}={v}" for k, v in sorted(material_stats.items())))
        if material_stats.get("none"):
            log(f"WARNING: {material_stats['none']} material slot(s) got no texture at all - those "
                "meshes will import untextured (material instances whose parent cooked data does not "
                "resolve; see material_textures)")
        if material_stats.get("folder"):
            log(f"NOTE: {material_stats['folder']} material slot(s) were guessed from filenames in the "
                "mesh's folder, not stated by the game - check these visually")

    log(f"{len(by_package)} mesh(es) available for placement")
    return by_package, materials_by_package


# ---------------------------------------------------------------------------------------------------
# placement
# ---------------------------------------------------------------------------------------------------

def apply_component_materials(component, materials, log, what):
    """
    Repeats the mesh's material assignments on a spawned component.

    Redundant in principle - a component with no overrides draws the StaticMesh's own materials - and
    necessary in practice: on Aberdeen_in_02 every actor rendered the white MI_* materials that glTF
    import fabricates from the .glb's material names, despite the asset-level assignment reporting
    success. The component is the last word on what gets drawn, so it gets set explicitly.
    """
    if not materials:
        return
    for index, material in materials.items():
        if material is None:
            continue
        try:
            component.set_material(index, material)
        except Exception as exc:
            log(f"    {what}: could not set material on slot {index}: {type(exc).__name__}")
            return


# How many placements of the same mesh it takes before they are drawn as instances instead of actors.
# 2 rather than some larger number: the cost being avoided is per ACTOR (draw call, shadow caster,
# outliner row, transaction-buffer entry), so it starts paying at the second copy, and a one-off mesh
# stays a real actor that can be clicked and dragged in the viewport.
INSTANCING_MIN_COPIES = 2


def place_static_meshes_instanced(manifest, meshes, mesh_materials, actor_subsystem, limit, dry_run, log):
    """
    Places repeated static meshes as instances: one actor per distinct mesh, not one per placement.

    Aberdeen_in_02 is 6,132 placements of 57 distinct meshes - about 108 copies each - and as one actor
    apiece that is 6,132 draw calls, shadow casters, outliner rows and undo entries. The editor pays that
    per actor per frame whatever is on screen, which is why the UI itself went sluggish rather than just
    the framerate. The game draws these from instanced components; this does the same.

    Meshes placed only once stay ordinary actors (see INSTANCING_MIN_COPIES) - there is nothing to gain,
    and an actor stays individually selectable.

    Instance transforms are the recorded absolute ones and the host actor sits at the origin with an
    identity transform, so component space and world space coincide and the numbers need no conversion.
    """
    entries = list(manifest.get("StaticMeshes") or [])
    if limit:
        entries = entries[:limit]

    # Grouped in manifest order so a partial (--limit) run places the same things it would have anyway.
    groups = {}
    skipped = 0
    for e in entries:
        pkg = (e.get("Mesh") or {}).get("Package")
        if meshes.get(pkg) is None:
            skipped += 1
            continue
        groups.setdefault(pkg, []).append(e)

    placed_instances = placed_actors = placed_components = 0

    def actors_from_group(pkg, group, mesh):
        """One StaticMeshActor per placement - the path that works on every build."""
        nonlocal placed_actors, skipped
        for e in group:
            t = e["Transform"]
            try:
                actor = spawn_actor(actor_subsystem, unreal.StaticMeshActor,
                                    vec(t["Location"]), rotator(t))
                actor.static_mesh_component.set_static_mesh(mesh)
                apply_component_materials(actor.static_mesh_component, mesh_materials.get(pkg),
                                          log, f"static mesh '{e.get('Name')}'")
                actor.set_actor_scale3d(vec(t["Scale"]))
                label = e.get("Label") or e.get("Name")
                if label:
                    actor.set_actor_label(str(label))
                placed_actors += 1
            except Exception as exc:
                log(f"    static mesh '{e.get('Name')}' failed: {type(exc).__name__}: {exc}")
                skipped += 1

    # Set False the first time an instanced component cannot be created on this build. Everything then
    # falls back to individual actors: slower editor, but a level with the course in it. Deciding this
    # once rather than per mesh keeps one failure from filling the log with 44 copies of itself.
    instancing_available = True
    for pkg, group in groups.items():
        mesh = meshes[pkg]
        if dry_run:
            placed_instances += len(group)
            continue

        if len(group) < INSTANCING_MIN_COPIES or not instancing_available:
            actors_from_group(pkg, group, mesh)
            continue

        try:
            actor = spawn_actor(actor_subsystem, unreal.Actor, unreal.Vector(0, 0, 0),
                                unreal.Rotator(0, 0, 0))
            component = add_component(actor, unreal.HierarchicalInstancedStaticMeshComponent, log)
            if component is None:
                # The empty host actor would otherwise stay in the level as an invisible orphan.
                try:
                    actor.destroy_actor()
                except Exception:
                    pass
                instancing_available = False
                log("    instancing unavailable on this build (no way to add a component to a spawned "
                    "actor) - placing one actor per placement instead; the editor will be slower")
                actors_from_group(pkg, group, mesh)
                continue
            component.set_static_mesh(mesh)
            apply_component_materials(component, mesh_materials.get(pkg), log, f"instanced '{pkg}'")

            added = 0
            for e in group:
                t = e["Transform"]
                add_instance(component, unreal.Transform(vec(t["Location"]), rotator(t), vec(t["Scale"])))
                added += 1

            # Labelled by the mesh, since the individual placements' names do not survive instancing -
            # that is the trade being made, and the count says how many are in there.
            actor.set_actor_label(f"{pkg.rsplit('/', 1)[-1]}_x{added}")
            placed_instances += added
            placed_components += 1
        except Exception as exc:
            # This mesh only - a failure here says nothing about the next one, and the placements are
            # still worth having as plain actors.
            log(f"    instancing {pkg} failed: {type(exc).__name__}: {exc} - falling back to "
                f"{len(group)} individual actor(s)")
            actors_from_group(pkg, group, mesh)

    total = placed_instances + placed_actors
    log(f"static meshes: placed {total}, skipped {skipped} "
        f"({placed_instances} as instances across {placed_components} component(s), "
        f"{placed_actors} as individual actor(s))")
    if placed_instances:
        log("  instancing keeps the editor responsive but instances are not individually selectable - "
            "pass --no-instancing for one actor per placement")
    return total


def place_static_meshes(manifest, meshes, mesh_materials, actor_subsystem, limit, dry_run, log):
    entries = list(manifest.get("StaticMeshes") or [])
    if limit:
        entries = entries[:limit]
    placed = skipped = 0

    for e in entries:
        pkg = (e.get("Mesh") or {}).get("Package")
        mesh = meshes.get(pkg)
        if mesh is None:
            skipped += 1
            continue
        if dry_run:
            placed += 1
            continue

        t = e["Transform"]
        try:
            actor = spawn_actor(actor_subsystem, unreal.StaticMeshActor, vec(t["Location"]), rotator(t))
            actor.static_mesh_component.set_static_mesh(mesh)
            apply_component_materials(actor.static_mesh_component, mesh_materials.get(pkg),
                                      log, f"static mesh '{e.get('Name')}'")
            actor.set_actor_scale3d(vec(t["Scale"]))
            label = e.get("Label") or e.get("Name")
            if label:
                actor.set_actor_label(str(label))
            placed += 1
        except Exception as exc:
            log(f"    static mesh '{e.get('Name')}' failed: {type(exc).__name__}: {exc}")
            skipped += 1

    log(f"static meshes: placed {placed}, skipped {skipped}")
    return placed


_COMPONENT_ROUTE_NOTES = set()


def add_component(actor, component_class, log):
    """
    Adds a component of `component_class` to a spawned actor, or None if this build offers no way to.

    Three routes, because there is no single call that works across 5.x - and getting this wrong is not
    a visible error but a silently empty level: on UE 5.3 `Actor.add_component_by_class` does not exist,
    which skipped 6,174 of Aberdeen's 6,185 placements and left a scene with eleven objects in it.

      1. add_component_by_class - present on some builds (5.4+), and by far the simplest when it is.
      2. SubobjectDataSubsystem - the editor-scripting route Epic documents for 5.0+: gather the actor's
         subobject handles, add a new subobject under the root, then read the component back out of it.
      3. add_component - the older binding name, kept last as a long shot.

    Callers must handle None by falling back to something that always works (individual actors), rather
    than skipping the content.
    """
    try:
        component = actor.add_component_by_class(component_class, False, unreal.Transform(), False)
        if component is not None:
            return component
    except Exception:
        pass

    try:
        subsystem = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)
        handles = subsystem.k2_gather_subobject_data_for_instance(actor)
        if handles:
            params = unreal.AddNewSubobjectParams()
            params.set_editor_property("parent_handle", handles[0])
            params.set_editor_property("new_class", component_class)
            handle, failure = subsystem.add_new_subobject(params)
            # add_new_subobject reports trouble through its second return value rather than by raising,
            # so an unchecked call here would hand back an unusable handle.
            if failure and str(failure):
                raise RuntimeError(str(failure))
            subsystem.attach_subobject(handles[0], handle)
            data = subsystem.k2_find_subobject_data_from_handle(handle)
            component = unreal.SubobjectDataBlueprintFunctionLibrary.get_object(data)
            if component is not None:
                return component
    except Exception as exc:
        # Once per run: this is called for every mesh group, and 44 copies of the same line buries
        # everything else in the log.
        note = f"{type(exc).__name__}: {exc}"
        if note not in _COMPONENT_ROUTE_NOTES:
            _COMPONENT_ROUTE_NOTES.add(note)
            log(f"    component: SubobjectDataSubsystem route unavailable ({note})")

    try:
        return actor.add_component(component_class, False, unreal.Transform(), None)
    except Exception:
        return None


def add_instance(component, transform):
    """
    Adds one instance in component space. UE 5.1 takes (transform, world_space=False); older bindings
    take the transform alone, so the keyword is tried first and dropped if this build does not know it.
    """
    try:
        return component.add_instance(transform, False)
    except TypeError:
        return component.add_instance(transform)


def place_instanced_meshes(manifest, meshes, mesh_materials, actor_subsystem, limit, dry_run, log):
    """
    Places foliage and any other instanced component: one actor per component, carrying every instance.

    Not one actor per instance, which is what the static-mesh pass does. A course's foliage runs to tens
    of thousands of instances, and that many StaticMeshActors would take an age to spawn and cripple the
    editor afterwards - the game itself draws them from a single instanced component, so the rebuild
    does too. It is also what makes the instances' recorded transforms usable as-is: the manifest keeps
    them in component space, so the actor goes at the component's transform and each instance is added
    with world_space=False.
    """
    entries = list(manifest.get("InstancedMeshes") or [])
    if not entries:
        return 0
    if limit:
        entries = entries[:limit]

    placed_components = placed_instances = skipped = 0
    for e in entries:
        pkg = (e.get("Mesh") or {}).get("Package")
        mesh = meshes.get(pkg)
        instances = e.get("Instances") or []
        if mesh is None:
            log(f"    instanced '{e.get('Name')}': mesh {pkg} not available - "
                f"{len(instances)} instance(s) skipped")
            skipped += 1
            continue
        if dry_run:
            placed_components += 1
            placed_instances += len(instances)
            continue

        t = e["Transform"]
        try:
            actor = spawn_actor(actor_subsystem, unreal.Actor, vec(t["Location"]), rotator(t))
            actor.set_actor_scale3d(vec(t["Scale"]))
            component = add_component(actor, unreal.HierarchicalInstancedStaticMeshComponent, log)
            if component is None:
                log(f"    instanced '{e.get('Name')}': cannot create an instanced component on this "
                    f"build - {len(instances)} instance(s) skipped")
                try:
                    actor.destroy_actor()
                except Exception:
                    pass
                skipped += 1
                continue
            component.set_static_mesh(mesh)
            apply_component_materials(component, mesh_materials.get(pkg), log,
                                      f"instanced '{e.get('Name')}'")

            added = 0
            for i in instances:
                add_instance(component, unreal.Transform(vec(i["Location"]), rotator(i), vec(i["Scale"])))
                added += 1

            label = e.get("Label") or e.get("Name")
            if label:
                actor.set_actor_label(f"{label}_instances")
            placed_components += 1
            placed_instances += added
        except Exception as exc:
            log(f"    instanced '{e.get('Name')}' failed: {type(exc).__name__}: {exc}")
            skipped += 1

    log(f"instanced meshes: placed {placed_instances} instance(s) across {placed_components} "
        f"component(s), skipped {skipped} component(s)")
    return placed_instances


def place_spline_meshes(manifest, meshes, actor_subsystem, limit, dry_run, log):
    """
    One actor per spline mesh, each carrying a SplineMeshComponent.

    A SplineMeshComponent is not a mesh sitting at a transform - it deforms its source mesh along a
    single cubic hermite segment, so the segment endpoints/tangents/scales/rolls have to be restored or
    the result is an undeformed copy in roughly the right place. That is why these are not simply
    imported as StaticMeshActors: on this course they are 3,474 of 3,657 placements, mostly paths and
    edging that only read correctly when they actually curve.
    """
    entries = list(manifest.get("SplineMeshes") or [])
    if limit:
        entries = entries[:limit]
    placed = skipped = 0

    axis_map = {
        "X": unreal.SplineMeshAxis.X,
        "Y": unreal.SplineMeshAxis.Y,
        "Z": unreal.SplineMeshAxis.Z,
    }

    for i, e in enumerate(entries, 1):
        pkg = (e.get("Mesh") or {}).get("Package")
        mesh = meshes.get(pkg)
        if mesh is None:
            skipped += 1
            continue
        if dry_run:
            placed += 1
            continue

        t = e["Transform"]
        s = e.get("Spline") or {}
        try:
            actor = spawn_actor(actor_subsystem, unreal.Actor, vec(t["Location"]), rotator(t))
            actor.set_actor_scale3d(vec(t["Scale"]))

            component = add_component(actor, unreal.SplineMeshComponent, log)
            if component is None:
                log(f"    spline mesh '{e.get('Name')}': cannot create a spline component on this build")
                try:
                    actor.destroy_actor()
                except Exception:
                    pass
                skipped += 1
                continue
            component.set_static_mesh(mesh)

            # Endpoints first: set_start_and_end recomputes the deformation, so the per-end scale/roll/
            # offset calls below have to come after it or they get overwritten.
            component.set_start_and_end(
                vec(s["StartPos"]), vec(s["StartTangent"]),
                vec(s["EndPos"]), vec(s["EndTangent"]))
            component.set_start_scale(vec2(s["StartScale"]))
            component.set_end_scale(vec2(s["EndScale"]))
            component.set_start_offset(vec2(s["StartOffset"]))
            component.set_end_offset(vec2(s["EndOffset"]))
            component.set_start_roll(float(s["StartRoll"]))
            component.set_end_roll(float(s["EndRoll"]))
            component.set_forward_axis(axis_map.get(e.get("ForwardAxis", "X"), unreal.SplineMeshAxis.X))
            up = e.get("SplineUpDir")
            if up:
                component.set_spline_up_dir(vec(up))

            actor.set_actor_label(str(e.get("Name") or f"SplineMesh_{i}"))
            placed += 1
        except Exception as exc:
            log(f"    spline mesh '{e.get('Name')}' failed: {type(exc).__name__}: {exc}")
            skipped += 1

        if i % 250 == 0:
            log(f"  spline meshes {i}/{len(entries)}")

    log(f"spline meshes: placed {placed}, skipped {skipped}")
    return placed


# ---------------------------------------------------------------------------------------------------
# Decal ribbons - the course's painted edges
# ---------------------------------------------------------------------------------------------------

# Component classes whose serialized Vertices are a left/right edge strip along a path. Verified on
# Aberdeen_in_02's GZDeferredRoad: vertices alternate outer/inner edge of the same station (v0 and v1 sit
# exactly 200 uu apart across the path, v2/v3 are the next station ~30 uu further along), and they are in
# absolute WORLD space - the component's own transform must not be applied on top or everything doubles.
RIBBON_CLASSES = ("GZDeferredRoad",)


def object_ref_name(value):
    """
    The bare asset name out of a manifest object reference, or None.

    CUE4Parse writes these as {"ObjectName": "MaterialInstanceConstant'MI_Edge_Fairway'", "ObjectPath":
    "..."} - the class prefix and quotes are part of the string, so the name has to be cut out of it.
    """
    if not isinstance(value, dict):
        return None
    name = value.get("ObjectName")
    if not isinstance(name, str) or not name:
        return None
    if "'" in name:
        name = name.split("'")[1] if name.count("'") >= 2 else name.split("'")[-1]
    return name.rsplit(".", 1)[-1].strip() or None


def ribbon_strips(manifest, log):
    """
    material name -> list of vertex lists, one per ribbon, for every RIBBON_CLASSES component.

    Grouped by material because that is what a StaticMesh slot is: 934 separate one-strip meshes would be
    934 actors and 934 draw calls for what the game draws as a handful of decal passes.
    """
    strips, malformed, trimmed, no_material = {}, {}, 0, 0
    for entry in manifest.get("OtherComponents") or []:
        if entry.get("Class") not in RIBBON_CLASSES:
            continue
        props = serialized_properties(entry, "Properties")
        verts = props.get("Vertices")
        if not isinstance(verts, list) or len(verts) < 4:
            # Fewer than 4 vertices makes no quad at all. Counted per material, not just totalled: a
            # bare "100 skipped" cannot answer the only question worth asking about it - whether the
            # course lost a hundred stubs of cart-path edging or every one of its greens.
            lost = object_ref_name(props.get("DecalMaterial")) or "no DecalMaterial"
            malformed[lost] = malformed.get(lost, 0) + 1
            continue
        if len(verts) % 2:
            # An odd count is one unpaired vertex at the end of an otherwise good strip - the last
            # station has a left edge and no right edge. Dropping the whole ribbon for it cost 94 of
            # Aberdeen's 934 strips, which is a tenth of the fairway edging missing outright; dropping
            # the one vertex costs 30 uu off the end of that strip.
            verts = verts[:-1]
            trimmed += 1
        material = object_ref_name(props.get("DecalMaterial"))
        if material is None:
            no_material += 1
            material = "GZDeferredRoad"
        strips.setdefault(material, []).append(verts)

    if malformed:
        total = sum(malformed.values())
        log(f"  {total} ribbon(s) skipped - fewer than 4 vertices, so no quad to build:")
        for material, count in sorted(malformed.items(), key=lambda kv: -kv[1]):
            built = len(strips.get(material) or [])
            log(f"    {material}: {count} skipped"
                + (f", {built} built" if built else " - NONE of this material was built, so whatever it "
                                                    "draws is missing from the level entirely"))
    if trimmed:
        log(f"  {trimmed} ribbon(s) had an odd vertex count - built without the unpaired last vertex")
    if no_material:
        log(f"  {no_material} ribbon(s) have no DecalMaterial - grouped under 'GZDeferredRoad'")
    return strips


# Notes about which editor API worked, logged once per run rather than once per ribbon: at 934 strips a
# per-call note is a wall of identical lines, and the point of it is only "here is the route this build took".
_RIBBON_API_NOTES = set()


def note_once(message, log):
    if message in _RIBBON_API_NOTES:
        return
    _RIBBON_API_NOTES.add(message)
    log(f"    note: {message}")


def discard_asset(path, why, log):
    """Deletes a half-made asset and says why. An unbuilt StaticMesh is worse than no asset at all."""
    log(f"    {why}")
    try:
        if unreal.EditorAssetLibrary.does_asset_exist(path):
            unreal.EditorAssetLibrary.delete_asset(path)
            log(f"    removed the empty asset {path}")
    except Exception as exc:
        log(f"    could not remove the empty asset {path}: {type(exc).__name__} - delete it by hand, "
            "project validation will call it corrupt")


def claim_asset_path(folder, asset_name, log):
    """
    An asset path in `folder` that create_asset can use without asking anybody anything.

    create_asset on an existing path pops a modal "already exists - replace?" dialog, which is fatal to a
    headless run and merely awful in an interactive one: an import that stops on a dialog halfway through
    934 ribbons has to be babysat. A stale ribbon mesh is never wanted (it is this run's vertices or
    nothing), so the existing asset is deleted; if it cannot be - something in the open level still
    references it - a numbered name is used instead, which is worse but does not block.
    """
    path = f"{folder}/{asset_name}"
    if not unreal.EditorAssetLibrary.does_asset_exist(path):
        return asset_name

    try:
        if unreal.EditorAssetLibrary.delete_asset(path):
            log(f"    replaced the existing {path} from an earlier run")
            return asset_name
    except Exception as exc:
        log(f"    could not delete {path}: {type(exc).__name__}: {exc}")

    for suffix in range(2, 100):
        candidate = f"{asset_name}_{suffix}"
        if not unreal.EditorAssetLibrary.does_asset_exist(f"{folder}/{candidate}"):
            log(f"    {path} is in use and could not be deleted - writing {candidate} instead")
            return candidate
    return None


def ribbon_span(ribbons):
    """(width, depth, min z, max z) in world units over every vertex of a material's ribbons."""
    xs = [float(v.get("X", 0.0)) for r in ribbons for v in r]
    ys = [float(v.get("Y", 0.0)) for r in ribbons for v in r]
    zs = [float(v.get("Z", 0.0)) for r in ribbons for v in r]
    if not xs:
        return (0.0, 0.0, 0.0, 0.0)
    return (max(xs) - min(xs), max(ys) - min(ys), min(zs), max(zs))


def quad_faces_up(near, far):
    """
    True when winding (near-left, far-left, far-right) gives an upward normal.

    `near`/`far` are each (left, right) world positions. Only the Z of the cross product matters: these
    ribbons lie on the ground, so "correct" simply means the face points at the sky. A degenerate quad
    (zero-length cross product) returns True - it renders as nothing either way.
    """
    (near_left, near_right), (far_left, _far_right) = near, far
    along = [far_left[i] - near_left[i] for i in range(3)]
    across = [near_right[i] - near_left[i] for i in range(3)]
    return (along[0] * across[1] - along[1] * across[0]) >= 0.0


def report_ribbon_materials(manifest, args, log):
    """
    Prints what each ribbon material's sidecar actually contains: every texture key, every parameter.

    Written because the ribbons kept coming out wrong in a *different* way each round, and every round
    was a guess about data that was sitting on disk unread. The pipeline's normal rule - "the plainest
    texture name is the base colour" - is right for a prop and wrong for these: an edge material's job
    is to feather one surface into another, so its textures are gradients and masks, and a gradient
    wired into base colour is a grey band. Which key means what cannot be guessed from the name alone
    when the game names half of them after the texture file.
    """
    strips = ribbon_strips(manifest, log)
    if not strips:
        log("ribbon-materials: no ribbons in this manifest")
        return 0

    material_index = index_files(args.mesh_root, {".json"}) if args.mesh_root else {}
    if getattr(args, "level_root", None) and os.path.isdir(args.level_root):
        material_index.update(index_files(args.level_root, {".json"}))

    log(f"ribbon-materials: {len(strips)} material(s)")
    for material_name in sorted(strips):
        path = material_index.get(material_name.lower())
        if not path:
            log(f"  {material_name}: NO SIDECAR on disk")
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception as exc:
            log(f"  {material_name}: sidecar unreadable ({type(exc).__name__}: {exc})")
            continue
        log(f"  {material_name}: {path}")
        textures = (data.get("Textures") or {}) if isinstance(data, dict) else {}
        if not textures:
            log("    Textures: (none)")
        for key, ref in sorted(textures.items()):
            log(f"    texture  {key} = {ref}")
        # Parameters are where an edge material keeps the colour it feathers and how wide the feather
        # is. Printed whole rather than filtered: the point of this pass is to stop guessing.
        params = data.get("Parameters") if isinstance(data, dict) else None
        if isinstance(params, dict):
            for group in ("Colors", "Colours", "ScalarParameterValues", "VectorParameterValues",
                          "Scalars", "Vectors", "Switches"):
                value = params.get(group)
                if value:
                    log(f"    {group}: {json.dumps(value)[:400]}")
    return 0


def probe_ribbon_vertices(manifest, log, sample=6):
    """
    Reports how a ribbon's vertices are actually laid out, per material.

    Everything that builds ribbons assumes the serialized vertex list is edge PAIRS: v0 and v1 are the
    two sides of station 0, v2 and v3 of station 1, and a quad spans one pair to the next. If the game
    instead stores four vertices per station - an outer and an inner corner on each side - then pairing
    them off by twos makes every other quad a sliver across the strip and every other quad a band down
    it, which is exactly what a zebra pattern looks like. That guess cannot be settled by looking at the
    viewport, so this measures it: pairing by twos is right only if the gap WITHIN a pair is the ribbon's
    width and the gap BETWEEN pairs is the station spacing.
    """
    strips = ribbon_strips(manifest, log)
    if not strips:
        log("ribbon-probe: no ribbons in this manifest")
        return 0

    def distance(a, b):
        return math.sqrt(sum((float(a.get(k, 0.0)) - float(b.get(k, 0.0))) ** 2 for k in ("X", "Y", "Z")))

    def median(values):
        ordered = sorted(values)
        return ordered[len(ordered) // 2] if ordered else 0.0

    log(f"ribbon-probe: {sum(len(v) for v in strips.values())} strip(s) across {len(strips)} material(s)")
    for material_name, group in sorted(strips.items(), key=lambda kv: -len(kv[1])):
        within, between, counts = [], [], []
        for ribbon in group[:200]:
            counts.append(len(ribbon))
            for i in range(0, min(len(ribbon) - 2, 400), 2):
                within.append(distance(ribbon[i], ribbon[i + 1]))
                between.append(distance(ribbon[i], ribbon[i + 2]))
        if not within:
            continue
        w, b = median(within), median(between)
        log(f"  {material_name}: {len(group)} strip(s), vertex counts "
            f"{min(counts)}-{max(counts)}, median gap within a pair {w:.1f} uu, "
            f"to the next pair {b:.1f} uu")
        # 200 uu is 2 m. A ribbon narrower than that is not a fairway edge, it is one corner of one.
        if w < 20.0:
            log(f"    the two vertices of a 'pair' are {w:.1f} uu apart - too close to be the two sides "
                f"of a strip, so this ribbon does NOT store simple edge pairs. The zebra banding is "
                f"this: half the quads are slivers.")
        for ribbon in group[:1]:
            head = ", ".join(f"{distance(ribbon[i], ribbon[i + 1]):.1f}"
                             for i in range(min(len(ribbon) - 1, sample)))
            log(f"    first {sample} consecutive gaps: {head}")
    return 0


def build_ribbon_static_mesh(name, ribbons, folder, asset_name, material_name, z_offset, uv_tile, log,
                             double_sided=False):
    """
    One StaticMesh from a list of edge-pair strips, or None with a logged reason.

    Built through StaticMeshDescription rather than imported from a file, because the vertices are already
    in Unreal's own world space and units - writing them to a .glb would mean putting them through glTF's
    axis conversion and taking them back out again, which is two chances to get a course-sized offset
    wrong for no benefit.

    Returns (asset, origin, triangles). Positions are made relative to the group's centroid and the caller
    spawns the actor there: at Aberdeen's coordinates (~50,000 uu out) keeping absolute values in vertex
    data would spend most of a float32's precision on the offset.
    """
    if not hasattr(unreal, "StaticMeshDescription"):
        log("    StaticMeshDescription is not available on this build - ribbons cannot be built")
        return None, None, 0

    count = sum(len(r) for r in ribbons)
    origin = [
        sum(float(v.get(axis, 0.0)) for r in ribbons for v in r) / count
        for axis in ("X", "Y", "Z")
    ]

    try:
        asset_tools = unreal.AssetToolsHelpers.get_asset_tools()
        claimed = claim_asset_path(folder, asset_name, log)
        if claimed is None:
            log(f"    no free asset name for {folder}/{asset_name}")
            return None, None, 0
        mesh = asset_tools.create_asset(claimed, folder, unreal.StaticMesh, None)
        if mesh is None:
            log(f"    could not create the StaticMesh asset {folder}/{claimed}")
            return None, None, 0
        description = mesh.create_static_mesh_description()
        group = description.create_polygon_group()
        try:
            description.set_polygon_group_material_slot_name(group, material_name)
        except Exception:
            pass  # cosmetic: the slot still exists, it just carries the default name
    except Exception as exc:
        log(f"    ribbon mesh {folder}/{asset_name} could not be started: {type(exc).__name__}: {exc}")
        return None, None, 0

    # Some builds require the UV channel count to be declared before channel 0 can be written.
    for setter in ("set_num_uv_elements", "set_num_uvs"):
        function = getattr(description, setter, None)
        if function is None:
            continue
        try:
            function(1)
            break
        except Exception as exc:
            note_once(f"{setter}(1) failed ({type(exc).__name__}) - UVs may not survive", log)

    # Optional per-vertex extras are attempted once and then left alone. Getting this wrong the first time
    # cost nine corrupt assets: a UV or normal call that throws used to abandon the whole ribbon, so a
    # cosmetic API mismatch produced a StaticMesh with no source models at all - which Unreal reports as
    # "the Asset is corrupted and must be deleted", pointing at the wrong problem entirely. Geometry first;
    # a ribbon with default normals and no UVs is still a ribbon.
    optional = {"normal": True, "uv": True}
    polygon_route = None

    def add_triangle(corners):
        """True once a triangle exists, trying whichever polygon API this build exposes."""
        nonlocal polygon_route
        routes = [polygon_route] if polygon_route else ["create_polygon", "create_triangle"]
        for route in routes:
            function = getattr(description, route, None)
            if function is None:
                continue
            try:
                function(group, list(corners))
                if polygon_route is None:
                    polygon_route = route
                    note_once(f"ribbon triangles built via {route}", log)
                return True
            except Exception as exc:
                if polygon_route == route:
                    log(f"    ribbon triangle failed: {type(exc).__name__}: {exc}")
                    return False
                note_once(f"{route} unusable ({type(exc).__name__})", log)
        return False

    triangles = 0
    for ribbon in ribbons:
        stations = len(ribbon) // 2
        if stations < 2:
            continue

        # U runs along the ribbon by real distance so the material's tiling is uniform whatever the
        # station spacing; V is 0 on one edge and 1 on the other.
        distance, instances = 0.0, []
        # World positions kept alongside the instance ids, because winding has to be decided from the
        # actual geometry and MeshDescription will not hand a position back.
        corners_at = []
        previous = None
        for station in range(stations):
            left, right = ribbon[2 * station], ribbon[2 * station + 1]
            centre = [(float(left.get(a, 0.0)) + float(right.get(a, 0.0))) / 2.0 for a in ("X", "Y", "Z")]
            if previous is not None:
                distance += math.sqrt(sum((centre[i] - previous[i]) ** 2 for i in range(3)))
            previous = centre

            pair = []
            for side, corner in ((0.0, left), (1.0, right)):
                try:
                    vertex = description.create_vertex()
                    description.set_vertex_position(vertex, unreal.Vector(
                        float(corner.get("X", 0.0)) - origin[0],
                        float(corner.get("Y", 0.0)) - origin[1],
                        float(corner.get("Z", 0.0)) - origin[2] + z_offset))
                    instance = description.create_vertex_instance(vertex)
                except Exception as exc:
                    # Position is not optional - without it there is no mesh - so this one is fatal to
                    # the ribbon, and reported rather than counted.
                    log(f"    ribbon vertex failed: {type(exc).__name__}: {exc}")
                    pair = []
                    break

                if optional["normal"]:
                    try:
                        description.set_vertex_instance_normal(instance, unreal.Vector(0.0, 0.0, 1.0))
                    except Exception as exc:
                        optional["normal"] = False
                        note_once(f"vertex normals unavailable ({type(exc).__name__}) - Unreal will "
                                  "compute them at build", log)
                if optional["uv"]:
                    try:
                        description.set_vertex_instance_uv(
                            instance, unreal.Vector2D(distance / uv_tile, side), 0)
                    except Exception as exc:
                        optional["uv"] = False
                        note_once(f"ribbon UVs unavailable ({type(exc).__name__}) - the ribbon material "
                                  "will not tile correctly", log)
                pair.append(instance)

            if len(pair) != 2:
                instances = []
                break
            instances.append(pair)
            corners_at.append((
                [float(left.get(a, 0.0)) for a in ("X", "Y", "Z")],
                [float(right.get(a, 0.0)) for a in ("X", "Y", "Z")]))

        for station in range(len(instances) - 1):
            (a, b), (c, d) = instances[station], instances[station + 1]
            # Wind each quad so it faces UP. Which way the stored left/right order winds depends on the
            # direction the ribbon happens to run, so taking it as given produced downward-facing
            # triangles on roughly half of them - and a backface-culled ribbon is invisible in the lit
            # viewport while still showing a selection outline, which reads as "the material is broken"
            # rather than "the face points at the ground".
            if quad_faces_up(corners_at[station], corners_at[station + 1]):
                triples = ((a, c, d), (a, d, b))
            else:
                triples = ((a, d, c), (a, b, d))
            if double_sided:
                triples = triples + tuple(tuple(reversed(t)) for t in triples)
            for corners in triples:
                if add_triangle(corners):
                    triangles += 1

    asset_path = f"{folder}/{claimed}"
    if not triangles:
        # The empty asset must not be left behind: an unbuilt StaticMesh fails project validation as
        # corrupt, which is a far more alarming message than the real problem deserves.
        discard_asset(asset_path, f"{name}: no triangles built", log)
        return None, None, 0

    try:
        mesh.build_from_static_mesh_descriptions([description], False)
    except Exception as exc:
        discard_asset(asset_path, f"{name}: build failed: {type(exc).__name__}: {exc}", log)
        return None, None, 0

    # Trust the result only after asking the asset what it has. build_from_static_mesh_descriptions
    # reports failure by returning without raising, and the difference between that and success is
    # invisible until project validation calls the asset corrupt some minutes later.
    built = None
    for query in ("get_num_triangles", "get_num_lods"):
        function = getattr(mesh, query, None)
        if function is None:
            continue
        try:
            built = function(0) if query == "get_num_triangles" else function()
            break
        except Exception:
            built = None
    if built == 0:
        discard_asset(asset_path, f"{name}: build produced no geometry", log)
        return None, None, 0

    # Saved here so the file on disk matches what was built. Without this the geometry lives only in
    # memory until someone saves, and anything that inspects the .uasset first - project validation, a
    # cook, source control - sees the empty shell create_asset wrote.
    try:
        unreal.EditorAssetLibrary.save_loaded_asset(mesh)
    except Exception as exc:
        log(f"    {name}: built but not saved ({type(exc).__name__}) - save the level to keep it")

    return mesh, origin, triangles


def place_decal_ribbons(manifest, mesh_root, tex_root, content_root, actor_subsystem, no_materials,
                        dry_run, log, z_offset=10.0, uv_tile=200.0, double_sided=True, as_decals=True,
                        level_root=None, level_name=None):
    """
    Rebuilds GZDeferredRoad as static meshes: the fairway, rough and green edges painted over the terrain.

    These are the one large piece of this course that is neither an asset placement nor recoverable from
    the mesh stage. The game draws them as deferred decals generated at load time from a spline, so no
    mesh exists to export - but the generated vertices ARE serialized on the component, which makes them
    the only runtime-generated content here that comes back exactly rather than approximately.
    """
    strips = ribbon_strips(manifest, log)
    if not strips:
        return 0

    ribbons = sum(len(v) for v in strips.values())
    log(f"decal ribbons: {ribbons} strip(s) across {len(strips)} material(s)")
    if not level_name:
        log("  WARNING: no map name for this run, so the ribbon meshes go in the shared Ribbons folder. "
            "Importing a second map into this project would overwrite them and leave this map's fairways "
            "floating - pass --level_name")
    if dry_run:
        for material, group in sorted(strips.items(), key=lambda kv: -len(kv[1])):
            log(f"  would build {material}: {len(group)} strip(s), "
                f"{sum(len(r) // 2 for r in group)} station(s)")
        return 0

    # Indexed here rather than reusing the mesh pass's indexes: ribbons reference landscape edge materials
    # that no exported mesh uses, so the two passes do not want the same lookups, and this pass is skipped
    # entirely on courses with no ribbons.
    material_index, texture_index = {}, {}
    if not no_materials:
        material_index = index_files(mesh_root, {".json"})
        texture_index = index_files(mesh_root, {".png", ".tga", ".jpg"})
        # The level stage is the only place a ribbon material's own sidecar can appear - no mesh uses
        # these materials, so the mesh stage never writes them - and it outranks the mesh index.
        if level_root and os.path.isdir(level_root):
            material_index.update(index_files(level_root, {".json"}))
            for stem, path in index_files(level_root, {".png", ".tga", ".jpg"}).items():
                texture_index.setdefault(stem, path)
        if tex_root and os.path.isdir(tex_root):
            for stem, path in index_files(tex_root, {".png", ".tga", ".jpg"}).items():
                texture_index.setdefault(stem, path)

    texture_cache = {}
    placed = textured = 0
    for material_name, group in sorted(strips.items(), key=lambda kv: -len(kv[1])):
        # content_path_for returns (folder, asset name) - not a joined path. Splitting its first return
        # value again is how every ribbon material briefly tried to create one asset called "Ribbons",
        # which collided and popped a "replace existing object?" dialog mid-import.
        #
        # One folder per map, because these meshes are the one generated asset whose *geometry* is
        # map-specific under a map-independent name: every course has an MI_Edge_Fairway, and the
        # vertices are baked relative to that course's own centroid. Sharing SM_MI_Edge_Fairway meant
        # the second course imported deleted and rebuilt it, and the first course's actors - still
        # sitting at the first centroid - then drew the second course's strips, which is exactly the
        # "the other map's fairways are floating now" report.
        sub = f"Ribbons/{level_name}" if level_name else "Ribbons"
        folder, asset_name = content_path_for(f"x/Content/{sub}/SM_{material_name}", content_root)
        mesh, origin, triangles = build_ribbon_static_mesh(
            material_name, group, folder, asset_name, material_name, z_offset, uv_tile, log,
            double_sided=double_sided)
        if mesh is None:
            continue

        if not no_materials:
            base, normal, how = ribbon_textures(material_name, material_index, texture_index,
                                                tex_root, log)
            if base is not None or normal is not None:
                material_dest, _ = content_path_for(f"x/Content/Materials/{material_name}", content_root)
                try:
                    material = build_material(material_name, base, normal, material_dest, texture_cache,
                                              log, decal=as_decals)
                    if material is not None:
                        # Two-sided for the same reason the geometry is: a ribbon nobody can see is the
                        # one outcome worth spending a little rendering cost to rule out. Not for decals -
                        # they are composited rather than shaded, so a back face is not a black face.
                        if not as_decals:
                            try:
                                material.set_editor_property("two_sided", True)
                                unreal.MaterialEditingLibrary.recompile_material(material)
                            except Exception:
                                pass
                        mesh.set_material(0, material)
                        textured += 1
                except Exception as exc:
                    log(f"    material '{material_name}' failed: {type(exc).__name__}: {exc}")
            else:
                # Named plainly because "untextured" here means Unreal's default grey over grey-green
                # terrain, which is very close to invisible - and indistinguishable from a ribbon that
                # failed to render at all, which is the wrong thing to spend an evening debugging.
                log(f"    {material_name}: no sidecar textures and no texture whose name matches "
                    f"'{ribbon_surface_token(material_name)}' - ribbon will draw in Unreal's default "
                    "grey, which is hard to see against terrain")

        actor = spawn_actor(actor_subsystem, unreal.StaticMeshActor,
                            unreal.Vector(origin[0], origin[1], origin[2]), unreal.Rotator(0, 0, 0))
        if actor is None:
            continue
        try:
            component = actor.static_mesh_component
            component.set_static_mesh(mesh)
            # Decals sit flat on terrain that this pipeline rebuilt from heightmaps, so the two surfaces
            # are close but not identical; without a nudge the ribbon z-fights the ground in patches.
            #
            # A flat sheet a few centimetres over the ground must not cast a shadow or collide. The
            # shadow is the visible one: it lands on the terrain just beside the ribbon and reads as a
            # dark smear following every fairway edge, which looks like a broken material rather than
            # like a mesh that should never have been a shadow caster.
            for field, value in (("cast_shadow", False),
                                 ("collision_enabled",
                                  getattr(getattr(unreal, "CollisionEnabled", None),
                                          "NO_COLLISION", None))):
                if value is None:
                    continue
                try:
                    component.set_editor_property(field, value)
                except Exception:
                    pass
            actor.set_actor_label(f"Ribbon_{material_name}")
            placed += 1
            # Extent as well as counts: "934 strips, 370,000 triangles" says the data was read, while the
            # world-space span says whether it landed on the course or in a heap at one corner of it -
            # and those are different failures with the same symptom of seeing nothing.
            span = ribbon_span(group)
            log(f"  {material_name}: {len(group)} strip(s), {triangles} triangle(s), "
                f"spans {span[0]:,.0f} x {span[1]:,.0f} uu, z {span[2]:,.0f}..{span[3]:,.0f}")
        except Exception as exc:
            log(f"  {material_name} could not be placed: {type(exc).__name__}: {exc}")

    log(f"decal ribbons: placed {placed} {'mesh decal' if as_decals else 'mesh'}(es) from {ribbons} "
        f"strip(s), {textured} textured (z-offset {z_offset:g} uu)")
    if as_decals and textured < placed:
        log(f"decal ribbons: {placed - textured} had no texture, so they are still surface-domain meshes - "
            f"those are the ones that show a lip and hide grass")
    return placed


def convert_ribbons_to_decals(args, actor_subsystem, log):
    """
    Rebuild the materials of the Ribbon_* actors already in this level as mesh decals. Count converted.

    The Z offset is deliberately left alone. A decal writes no depth, so the lip that made the ribbons
    read as raised slabs is gone whether they sit 2 uu or 10 uu up, and 10 uu of parallax at golf-course
    scale is invisible - while moving them would make this destructive to run twice, since nothing in the
    level records what offset they were placed with.
    """
    try:
        actors = actor_subsystem.get_all_level_actors()
    except Exception as exc:
        log(f"fix-ribbons: could not read the level's actors ({type(exc).__name__}: {exc})")
        return 0
    ribbons = [a for a in actors
               if (a.get_actor_label() or "").startswith("Ribbon_") and hasattr(a, "static_mesh_component")]
    if not ribbons:
        log("fix-ribbons: no Ribbon_* actors in this level - nothing to convert")
        return 0
    log(f"fix-ribbons: {len(ribbons)} ribbon actor(s)")
    if args.dry_run:
        for actor in ribbons:
            log(f"  would convert {actor.get_actor_label()}")
        return 0

    material_index = index_files(args.mesh_root, {".json"}) if args.mesh_root else {}
    texture_index = index_files(args.mesh_root, {".png", ".tga", ".jpg"}) if args.mesh_root else {}
    # First, not last: a sidecar written beside the level is the game's own answer for these materials,
    # and it should beat the mesh stage's index rather than lose to a same-named file in it.
    if getattr(args, "level_root", None) and os.path.isdir(args.level_root):
        material_index.update(index_files(args.level_root, {".json"}))
        for stem, path in index_files(args.level_root, {".png", ".tga", ".jpg"}).items():
            texture_index.setdefault(stem, path)
    if args.tex_root and os.path.isdir(args.tex_root):
        for stem, path in index_files(args.tex_root, {".png", ".tga", ".jpg"}).items():
            texture_index.setdefault(stem, path)

    # --ribbon-surface-meshes turns this into the reverse conversion: decals back to opaque surfaces.
    # Worth having as one flag rather than two code paths, because the whole point of this entry point is
    # that a populated level cannot be re-imported to change its ribbons.
    as_decals = not args.ribbon_surface_meshes
    what = "now a mesh decal" if as_decals else "back to an opaque surface mesh"
    if as_decals:
        log(f"fix-ribbons: decal opacity "
            + ("from each base texture's alpha channel" if args.ribbon_texture_alpha
               else f"{args.ribbon_opacity:g}, a constant"))

    texture_cache, converted = {}, 0
    for actor in ribbons:
        # The label is the record of which game material this strip group came from - the mesh asset is
        # named after it too, but the label is what the ribbon pass set and what the outliner shows.
        material_name = (actor.get_actor_label() or "")[len("Ribbon_"):]
        component = actor.static_mesh_component
        try:
            for field, value in (("cast_shadow", False),
                                 ("collision_enabled",
                                  getattr(getattr(unreal, "CollisionEnabled", None),
                                          "NO_COLLISION", None))):
                if value is not None:
                    component.set_editor_property(field, value)
        except Exception:
            pass

        base, normal, how = ribbon_textures(material_name, material_index, texture_index,
                                            args.tex_root, log)
        if base is None and normal is None:
            log(f"  {material_name}: no sidecar textures, and nothing under --tex-root whose name "
                f"matches '{ribbon_surface_token(material_name)}' - left as it is. A decal with no "
                f"texture would be an invisible decal, which is worse than a visible wrong one")
            continue
        if how.startswith("name match"):
            # Said plainly per ribbon: this is the one texture in the pipeline that nothing in the data
            # confirms. If a fairway edge comes back sand-coloured, this line names the file to blame.
            log(f"  {material_name}: no sidecar - using {os.path.basename(base)} by {how}")
        dest, _ = content_path_for(f"x/Content/Materials/{material_name}", args.content_root)
        try:
            material = build_material(material_name, base, normal, dest, texture_cache, log,
                                      decal=as_decals, opacity=args.ribbon_opacity,
                                      use_texture_alpha=args.ribbon_texture_alpha, rebuild=True)
        except Exception as exc:
            log(f"  {material_name}: material rebuild failed: {type(exc).__name__}: {exc}")
            continue
        if material is None:
            continue
        try:
            # Set it on the component, not the mesh asset: the override is what this actor draws with, and
            # it takes effect without touching an asset another actor may share.
            component.set_material(0, material)
            converted += 1
            log(f"  {material_name}: {what} ({os.path.basename(base) if base else 'normal only'})")
        except Exception as exc:
            log(f"  {material_name}: could not assign the decal material: {type(exc).__name__}: {exc}")

    log(f"fix-ribbons: converted {converted} of {len(ribbons)} ribbon(s)")
    if converted and as_decals:
        log("The lip and the shadow go away immediately. Grass under them was never removed - it was "
            "hidden - so it reappears too.")
        log("If a ribbon is now INVISIBLE rather than wrong, the opacity is the suspect: re-run with "
            "--ribbon-opacity 1, or --ribbon-surface-meshes to put them back to opaque meshes.")
    return converted


def serialized_properties(entry, key):
    """The property dict the manifest embedded for an actor or its component, or {}."""
    blob = entry.get(key)
    if not isinstance(blob, dict):
        return {}
    props = blob.get("Properties")
    return props if isinstance(props, dict) else blob


# Structural or transform-carrying properties that must not be pushed back through
# set_editor_property: placement is already applied via the spawn transform, and the rest either name
# other objects (which do not exist in this project) or are engine bookkeeping.
ENVIRONMENT_PROPERTY_SKIP = {
    "RelativeLocation", "RelativeRotation", "RelativeScale3D", "RootComponent", "LightComponent",
    "AttachParent", "AttachSocketName", "ComponentTags", "Mobility", "SpawnCollisionHandlingMethod",
    "AssetUserData", "bIsCooked", "BodyInstance", "bStaticLightingBuiltGUID",
}


def apply_serialized_properties(target, props, log, label):
    """
    Pushes whatever the game actually serialized onto the freshly spawned actor/component.

    Cooked packages only store properties that differ from the class default, which cuts both ways:
    anything absent is genuinely at its default and correctly left alone, but it also means the
    properties that *are* present are exactly the deliberate, scene-defining ones - and are therefore
    the last thing to hardcode a guess about. Confirmed on this course's DirectionalLight: Intensity and
    LightColor are absent (defaults), while bUseTemperature, LightSourceAngle, ShadowAmount,
    IndirectLightingIntensity, BloomScale/BloomTint and the cloud/atmosphere shadow flags are all set.
    An earlier version of this function applied only Intensity and LightColor and so applied nothing at
    all here while silently dropping all ten of those.

    Each property is applied individually and failures are counted rather than raised: the manifest is a
    faithful dump of another engine build's properties, so some will not exist or will not be settable
    on this one, and that must not stop the rest.
    """
    applied, rejected = 0, []
    for name, value in props.items():
        if name in ENVIRONMENT_PROPERTY_SKIP:
            continue
        converted = convert_property_value(value)
        if converted is None:
            rejected.append(f"{name} (unsupported type)")
            continue
        try:
            target.set_editor_property(name, converted)
            applied += 1
        except Exception as exc:
            rejected.append(f"{name} ({type(exc).__name__})")

    if applied:
        log(f"      {label}: applied {applied} serialized property(ies)")
    if rejected:
        log(f"      {label}: could not apply {len(rejected)} - {', '.join(rejected[:6])}"
            + (" ..." if len(rejected) > 6 else ""))
    return applied


def convert_property_value(value):
    """
    Manifest JSON -> something set_editor_property will take, or None to skip.

    Colour structs are the one case worth special-handling: CUE4Parse writes them as {R,G,B,A}, and
    whether those are 0-255 bytes (FColor) or 0-1 floats (FLinearColor) has to be inferred, since the
    manifest keeps the serialized shape rather than normalising it. Any value above 1 means bytes.
    """
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        keys = set(value.keys())
        if {"R", "G", "B"}.issubset(keys):
            channels = [float(value.get(c, 0)) for c in ("R", "G", "B", "A")]
            if max(channels[:3]) > 1.0:
                channels = [c / 255.0 for c in channels]
            alpha = channels[3] if "A" in keys else 1.0
            if alpha > 1.0:
                alpha = 1.0
            return unreal.LinearColor(channels[0], channels[1], channels[2], alpha)
        if {"X", "Y", "Z"}.issubset(keys):
            return vec(value)
    return None


def place_environment(manifest, actor_subsystem, dry_run, log):
    """
    Lighting and atmosphere. These are one instance each but decide what the whole scene looks like, so
    getting them roughly right matters more per-actor than any single mesh.

    Whatever the game serialized is applied generically (see apply_serialized_properties) rather than a
    curated subset, because on real cooked data the curated subset was empty: the properties a course
    actually sets are not the ones you would guess. The manifest keeps the complete dump for each of
    these actors, so even a property this cannot push through set_editor_property stays recoverable by
    hand from the JSON.
    """
    entries = list(manifest.get("Environment") or [])
    class_map = {
        "DirectionalLight": unreal.DirectionalLight,
        "SkyLight": unreal.SkyLight,
        "SkyAtmosphere": unreal.SkyAtmosphere,
        "ExponentialHeightFog": unreal.ExponentialHeightFog,
        "VolumetricCloud": unreal.VolumetricCloud,
        "PostProcessVolume": unreal.PostProcessVolume,
        # Added after a real run reported it as "no direct equivalent": it has one, and on the U1Project
        # course it was the *only* Environment entry, so the whole environment pass placed 0 of 1
        # without it. Present since UE4, so a direct reference is as safe as the rest of this map.
        "WindDirectionalSource": unreal.WindDirectionalSource,
    }
    placed = 0

    for e in entries:
        cls = class_map.get(e.get("Class"))
        if cls is None:
            log(f"    environment '{e.get('Class')}' has no direct equivalent - recreate by hand")
            continue
        if dry_run:
            placed += 1
            continue

        t = e.get("Transform")
        location = vec(t["Location"]) if t else unreal.Vector(0, 0, 0)
        rotation = rotator(t) if t else unreal.Rotator(0, 0, 0)
        try:
            actor = spawn_actor(actor_subsystem, cls, location, rotation)
            actor.set_actor_label(str(e.get("Label") or e.get("Name") or e.get("Class")))
            log(f"    placed {e.get('Class')}")

            apply_serialized_properties(actor, serialized_properties(e, "Actor"), log, "actor")

            # The component is where nearly everything interesting on a light or fog actor lives; the
            # actor itself is mostly a shell holding it.
            component_props = serialized_properties(e, "Component")
            if component_props:
                component = (getattr(actor, "light_component", None)
                             or getattr(actor, "component", None)
                             or getattr(actor, "root_component", None))
                if component is not None:
                    apply_serialized_properties(component, component_props, log, "component")
                else:
                    log(f"      no component found on {e.get('Class')} - "
                        f"{len(component_props)} property(ies) not applied")

            placed += 1
        except Exception as exc:
            log(f"    environment '{e.get('Class')}' failed: {type(exc).__name__}: {exc}")

    log(f"environment: placed {placed}/{len(entries)}")
    return placed


def place_landscape(manifest, landscape_root, content_root, tex_root, no_materials, actor_subsystem,
                    dry_run, log, use_baked=True, flip_v=False, materialized_root=None):
    """
    Imports the landscape's chunk meshes and places them at the Landscape actor's own transform.

    The transform is the whole point of this pass. MeshConverter builds landscape vertices as
    (vertCoord + relLoc) - the Landscape actor's *local* space - so the chunks are not in world space and
    cannot just be dropped at the origin. On ScreenGolf's Practice_park1 that actor sits at
    (-204800, -204800, 100) with scale (50, 50, 30), so ignoring it would put the course 2 km away at a
    fiftieth of its size. Every chunk of one landscape shares that same local space, so they all get the
    same transform.

    This produces static geometry, not a real Unreal Landscape actor - see report_unreconstructable.

    Returns (chunks placed, whether the terrain was coloured by the course-wide baked texture); the
    closing report says something quite different about how trustworthy the result is depending on which
    of the two base-colour sources was used.
    """
    entries = list(manifest.get("Landscapes") or [])
    if not entries:
        return 0, False
    if not landscape_root:
        log(f"{len(entries)} landscape(s) in the manifest but no --landscape-root given - terrain skipped")
        return 0, False
    if not os.path.isdir(landscape_root):
        log(f"--landscape-root is not a directory: {landscape_root} - terrain skipped")
        return 0, False

    placed = 0
    materialised = 0
    from_materialized = 0
    texture_cache = {}

    if materialized_root and not os.path.isdir(materialized_root):
        log(f"landscape: --landscape-materialized-root is not a directory: {materialized_root} - "
            "rebuilding each chunk's material here instead")
        materialized_root = None

    # Found once for the whole map, not per chunk: it is one image every chunk shares, and the walk over
    # the texture output is not free.
    baked = None
    # Finding the file is not the same as using it: a manifest predating QuadExtent cannot remap UV0, so
    # the blend runs instead. Reporting `baked` rather than this told a run that had fallen back that its
    # terrain carried the game's own colour - the one thing the closing report exists to be honest about.
    baked_used = False
    # Looked up even when a materialized tree is in play: it is what any chunk MISSING from that tree
    # gets coloured by, and a partial materialize run is the normal case for an interrupted Blender pass.
    if use_baked and not no_materials:
        baked = find_baked_landscape_texture(tex_root, manifest.get("Umap"))
        if baked:
            log(f"landscape: baked terrain texture {os.path.basename(baked)} - used as base colour for "
                + ("any chunk not taken from landscape_textured/" if materialized_root else "every chunk")
                + ", in place of the per-layer blend")
        else:
            log("landscape: no course-wide baked terrain texture found under --tex-root; colouring the "
                "terrain from the per-layer weightmap blend, which can only reproduce detail-texture "
                "averages, not the painted large-scale colour")

    for entry in entries:
        prefix = entry.get("ChunkPathPrefix")
        if not prefix:
            log("    landscape entry has no ChunkPathPrefix - skipped")
            continue

        if entry.get("TransformMissing"):
            log(f"    landscape '{entry.get('Name')}' has no recorded transform - refusing to guess a "
                "placement; import its chunks by hand")
            continue

        # Glob rather than predict: the chunk count depends on the --landscape-chunk value the landscape
        # stage ran with, which the manifest deliberately does not record.
        pattern = os.path.join(landscape_root, prefix.replace("/", os.sep) + "_chunk*.glb")
        chunks = sorted(glob.glob(pattern))
        if not chunks:
            log(f"    no chunk files matching {prefix}_chunk*.glb under --landscape-root - "
                "run the Landscapes stage first")
            continue

        transform = entry.get("Transform") or {}
        location = vec(transform["Location"]) if transform.get("Location") else unreal.Vector(0, 0, 0)
        rotation = rotator(transform) if transform else unreal.Rotator(0, 0, 0)
        scale = vec(transform["Scale"]) if transform.get("Scale") else unreal.Vector(1, 1, 1)

        log(f"    landscape '{entry.get('Name')}': {len(chunks)} chunk(s), "
            f"{entry.get('ComponentCount')} component(s)")
        if baked and not entry.get("QuadExtent"):
            log("      this manifest has no QuadExtent, so UV0 cannot be remapped across the landscape "
                "and the baked texture is unusable - re-export the level with a current GolfzonExport to "
                "get the course's real terrain colour; falling back to the per-layer blend")
        if dry_run:
            placed += len(chunks)
            continue

        for chunk in chunks:
            rel = os.path.relpath(chunk, landscape_root).replace(os.sep, "/")
            package = os.path.splitext(rel)[0]

            # A materialized chunk is preferred outright, and not just as a convenience: it carries the
            # terrain texture as an actual image on the mesh, where the rebuild below can only approximate
            # one from a node graph. Per chunk rather than all-or-nothing, so a partial materialize run
            # still leaves every chunk textured somehow.
            source = chunk
            materialized_chunk = False
            if materialized_root:
                candidate = os.path.join(materialized_root, rel.replace("/", os.sep))
                if os.path.isfile(candidate):
                    source, materialized_chunk = candidate, True

            dest_path, asset_name = content_path_for(package, content_root + "/Landscape")
            try:
                existing = f"{dest_path}/{asset_name}"
                mesh = None
                if unreal.EditorAssetLibrary.does_asset_exist(existing):
                    candidate = unreal.EditorAssetLibrary.load_asset(existing)
                    if isinstance(candidate, unreal.StaticMesh):
                        mesh = candidate
                if mesh is None:
                    mesh = import_static_mesh(source, dest_path, asset_name)
                if mesh is None:
                    log(f"      chunk {asset_name}: imported but no StaticMesh found")
                    continue
                if materialized_chunk:
                    from_materialized += 1

                actor = spawn_actor(actor_subsystem, unreal.StaticMeshActor, location, rotation)
                component = actor.static_mesh_component
                component.set_static_mesh(mesh)

                # The chunk .glb carries a material *name* and nothing else - the landscape stage runs
                # with --no-materials because an Unreal landscape's material is a per-layer blend, not a
                # texture set on a mesh - so glTF import leaves a blank white instance behind. Build one
                # from the per-chunk weightmaps/normal map the stage did write, and set it on the
                # component rather than on the StaticMesh asset so re-running with different textures does
                # not permanently bake this into the imported mesh.
                if not no_materials and not materialized_chunk:
                    chunk_dir = os.path.splitext(chunk)[0]
                    if os.path.isdir(chunk_dir):
                        material = build_landscape_chunk_material(
                            f"M_{asset_name}", chunk_dir, dest_path, tex_root, texture_cache, log,
                            baked=baked, quad_extent=entry.get("QuadExtent"), flip_v=flip_v)
                        if material is not None:
                            component.set_material(0, material)
                            materialised += 1
                            if baked and entry.get("QuadExtent"):
                                baked_used = True
                    else:
                        log(f"      chunk {asset_name}: no {os.path.basename(chunk_dir)}/ beside the .glb "
                            "- no weightmaps to build a material from")

                actor.set_actor_scale3d(scale)
                actor.set_actor_label(asset_name)
                placed += 1
            except Exception as exc:
                log(f"      chunk {asset_name} failed: {type(exc).__name__}: {exc}")

    if placed and from_materialized:
        log(f"landscape: {from_materialized}/{placed} chunk(s) came from landscape_textured/ carrying the "
            "terrain material Blender already put on them - nothing was rebuilt for those. Pass "
            "--no-landscape-materialized to rebuild here instead")
    if placed and not no_materials and materialised:
        if baked_used:
            log(f"landscape: {materialised}/{placed} chunk(s) got a material coloured by the baked "
                f"{os.path.basename(baked)}; pass --landscape-baked-flip-v if the course reads mirrored, "
                "or --no-landscape-baked to colour it from the layer blend instead")
        else:
            log(f"landscape: {materialised}/{placed} chunk(s) got a blended material; layers with no "
                "texture match are flat colours - see LANDSCAPE_LAYER_COLOURS")
    log(f"landscape: placed {placed} chunk mesh(es)")

    # Which of the three colour sources the terrain actually ended up with, for the closing report. Named
    # rather than a bool because they are not equally trustworthy and the report says so.
    if not placed or no_materials:
        colour = None
    elif from_materialized and materialised:
        colour = "mixed"
    elif from_materialized:
        colour = "materialized"
    elif baked_used:
        colour = "baked"
    elif materialised:
        colour = "blend"
    else:
        colour = None
    return placed, colour


# ---------------------------------------------------------------------------------------------------
# landscape grass
#
# Landscape grass is the one part of this course that cannot be rebuilt by placing actors, because it is
# not made of actors: Unreal generates it on the GPU from a Landscape's weightmap layers, storing no
# instances at all. That is also how the original ran, and it is why it has to be built rather than
# imported - three assets have to exist and agree with each other before a single blade appears:
#
#   1. the grass MESHES the FoliageTypes name. They are referenced only by those types, never placed as
#      actors, so the level manifest does not mention them and the ordinary mesh import walks straight
#      past them. Six were missing on the client and the grass pass had nothing to draw.
#   2. a LandscapeGrassType per surface layer, carrying the density recovered from the paks.
#   3. a landscape MATERIAL whose Layer Blend names the exported layers and whose Landscape Grass Output
#      node feeds each grass type from a Layer Sample of the matching name.
#
# Then the Landscape itself is imported from the exported heightmap - the one step with no Python API in
# 5.3, so it stays a UI step, printed at the end with every number filled in.
# ---------------------------------------------------------------------------------------------------

def sibling_script(name, log):
    """A script next to this one, loaded as a module, or None with a reason logged."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
    if not os.path.isfile(path):
        log(f"grass: {name} is not beside this script ({os.path.dirname(path)}) - skipping that step")
        return None
    try:
        spec = importlib.util.spec_from_file_location(name[:-3], path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception as exc:
        log(f"grass: could not load {name}: {type(exc).__name__}: {exc}")
        return None


def run_sibling(name, argv, log):
    """
    Run a sibling script's main() with `argv`, returning its exit code (or None if it never ran).

    They are driven through main() rather than by importing their internals so that running them alone
    and running them from here execute the same code - the alternative is a second, untested path that
    quietly drifts from the one people actually use.
    """
    module = sibling_script(name, log)
    if module is None:
        return None
    saved = sys.argv
    sys.argv = [name] + list(argv)
    try:
        try:
            return module.main(list(argv))     # unreal_landscape_material.py takes argv
        except TypeError:
            return module.main()               # the others read sys.argv
    except SystemExit as exc:                  # argparse errors and sys.exit calls inside a step
        return exc.code if isinstance(exc.code, int) else 1
    except Exception as exc:
        log(f"grass: {name} failed: {type(exc).__name__}: {exc}")
        return 1
    finally:
        sys.argv = saved


def grass_mesh_filters(foliage_root, log):
    """
    Path filters for the meshes the FoliageTypes name, so only those get imported.

    Data-driven rather than a folder guess: the names come from the exported types themselves, so a
    course whose grass lives somewhere else still gets the right meshes. Types with Density 0 are
    skipped - they are hand-painted in the original and their instances did not survive cooking, so
    importing their meshes would add assets nothing can use.
    """
    helpers = sibling_script("foliage_plan.py", log)
    if helpers is None:
        return []
    try:
        types = helpers.load_types(foliage_root)
    except Exception as exc:
        log(f"grass: could not read the FoliageTypes in {foliage_root}: {type(exc).__name__}: {exc}")
        return []
    names = []
    for name, props in types:
        try:
            if float(props.get("Density") or 0.0) <= 0.0:
                continue
            mesh = helpers.object_ref_name(props.get("Mesh") or props.get("StaticMesh") or {})
        except Exception:
            continue
        if mesh and mesh not in names:
            names.append(mesh)
    return names


def find_landscape_info(landscape_maps_root, level_name=None):
    """
    (landscape_info.json for `level_name`, None), or (None, reason).

    Collected and disambiguated rather than taken first-found, for the same reason find_level_json is:
    landscape_maps/ mirrors the pak tree and accumulates a folder per map across runs, so "the first
    landscape_info.json under the root" is whatever order the filesystem happened to list. That is how a
    level built from Aberdeen_out_01 was filled with Aberdeen_in_02 heights on one run and Aberdeen_in_01
    on the next from the same command line - leaving the actors at one map's altitudes over another map's
    ground, which reads as floating geometry rather than as the wrong file.

    The name is matched against the path components, since the maps stage writes each map into a folder
    of its own name. A root holding exactly one landscape is used whatever it is called: one candidate is
    unambiguous, and exports made before the per-map folder existed still have to work.
    """
    if not landscape_maps_root or not os.path.isdir(landscape_maps_root):
        return None, f"no landscape_maps folder ({landscape_maps_root or 'not given'})"

    matches = []
    for folder, _dirs, files in os.walk(landscape_maps_root):
        for name in files:
            if name.lower() == "landscape_info.json":
                matches.append(os.path.join(folder, name))

    if not matches:
        return None, f"no landscape_info.json found under {landscape_maps_root}"

    if len(matches) == 1:
        return matches[0], None

    if not level_name:
        listed = "\n  ".join(sorted(matches))
        return None, (f"{len(matches)} landscapes under {landscape_maps_root} and no --level_name to "
                      f"choose between them - pass --level_name <map>:\n  {listed}")

    named = [m for m in matches if path_names_map(m, landscape_maps_root, level_name)]
    if not named:
        listed = "\n  ".join(sorted(matches))
        return None, (f"none of the {len(matches)} landscapes under {landscape_maps_root} are for "
                      f"'{level_name}' - run the Landscape maps stage for this map:\n  {listed}")
    if len(named) > 1:
        # Two folders of the same map name under one export: a re-export into a different mount root, or
        # a half-copied tree. Refused rather than resolved, because nothing here can tell which is the
        # newer one and picking the stale copy looks exactly like a correct run.
        listed = "\n  ".join(sorted(named))
        return None, (f"{len(named)} landscapes are named '{level_name}' under {landscape_maps_root} - "
                      f"delete the copy you do not want:\n  {listed}")
    return named[0], None


def path_names_map(info_path, root, level_name):
    """
    True when `level_name` is one of the folder names between `root` and this landscape_info.json.

    Whole components rather than a substring: the maps of a course are Aberdeen_in_01, Aberdeen_in_02 and
    Aberdeen_out_01, so a substring test would let a truncated name match more than one of them - and the
    caller treats two matches as ambiguous, turning a typo into a refusal instead of a wrong landscape.
    """
    folder = os.path.dirname(os.path.abspath(info_path))
    try:
        rel = os.path.relpath(folder, os.path.abspath(root))
    except ValueError:
        return False
    wanted = level_name.lower()
    return any(part.lower() == wanted for part in rel.replace(os.sep, "/").split("/"))


# ---------------------------------------------------------------------------------------------------------
# filling a landscape from the exported maps
#
# Creating a landscape is not scriptable - ALandscape::Import, the function behind the Import dialog, is C++
# only in 5.3 - but filling one is, through two functions the engine does expose to Python:
#
#     LandscapeProxy.landscape_import_heightmap_from_render_target(render_target, from_rg_channel)
#     LandscapeProxy.landscape_import_weightmap_from_render_target(render_target, layer_name)
#
# So the manual part shrinks to the one thing with no API - an EMPTY landscape of the right shape, which is
# Landscape mode > New > Create New and has no file paths in it at all - and everything that used to be
# typed into the Import dialog's nine weightmap rows happens here instead. That trade is the whole point:
# a wrong row in that dialog means deleting the landscape and starting over.
#
# The height survives byte-exact. The importer rebuilds each sample as (R << 8) + G from an 8-bit render
# target, so the material below splits the exported 16-bit value into those two bytes and the importer puts
# it back together. The exported value is already Unreal's own encoding (32768 = zero, 1/128 uu per unit),
# so nothing is rescaled, resampled or clamped anywhere along the way.
# ---------------------------------------------------------------------------------------------------------

# Throwaway textures and render targets go here - one folder, named for what it is, because these are
# multi-megabyte temporaries and the point is that they are obvious to find and delete.
PUSH_SCRATCH_DIR = "_PushScratch"

# Exports that arrive among the weightmaps without being landscape layers. Kept in step with
# unreal_landscape_material.py: if the two disagree about what a layer is, the material's layers and the
# pushed weightmaps drift apart, and grass looks correctly wired while sampling a mask that is not there.
PUSH_NOT_LAYERS = ("NormalMap_DX", "DataLayer")


def push_layer_of(filename):
    """The layer name a weightmap file spells, or None when the file is not a layer at all."""
    low = os.path.basename(filename).lower()
    if low.startswith("heightmap"):
        return None
    name = landscape_layer_name(filename)
    return None if name in PUSH_NOT_LAYERS else name


def read_push_plan(info_path):
    """
    (heightmap path, [(layer, weightmap path)], (width, height) or None) for a landscape_info.json.

    Paths come from the folder holding the json, not from inside it: the export gets copied between
    machines, so the only reliable root is where the file actually is.
    """
    with open(info_path, "r", encoding="utf-8") as handle:
        info = json.load(handle)
    folder = os.path.dirname(os.path.abspath(info_path))

    height = None
    for name in sorted(os.listdir(folder)):
        low = name.lower()
        if low.startswith("heightmap") and low.endswith(".png") and "preview" not in low:
            height = os.path.join(folder, name)
            break

    layers = []
    for name in sorted(os.listdir(folder)):
        if not name.lower().endswith(".png"):
            continue
        layer = push_layer_of(name)
        if layer:
            layers.append((layer, os.path.join(folder, name)))

    size = None
    heightmap = info.get("Heightmap") or {}
    if isinstance(heightmap, dict) and heightmap.get("Width") and heightmap.get("Height"):
        size = (int(heightmap["Width"]), int(heightmap["Height"]))
    return height, layers, size


def read_push_transform(info_path):
    """
    ((x, y, z), (sx, sy, sz)) the landscape must have, or None if the export does not say.

    ImportRecipe first: it carries full float precision, while the Transform block is rounded for reading
    (5.453117 against 5.4531168937683105). A rounded Z scale is a terrain whose every height is slightly
    wrong, which is invisible next to nothing and obvious next to the original.
    """
    try:
        with open(info_path, "r", encoding="utf-8") as handle:
            info = json.load(handle)
    except Exception:
        return None
    recipe = info.get("ImportRecipe") or {}
    if isinstance(recipe, dict) and "ScaleZ" in recipe and "LocationZ" in recipe:
        try:
            return ((float(recipe["LocationX"]), float(recipe["LocationY"]), float(recipe["LocationZ"])),
                    (float(recipe["ScaleX"]), float(recipe["ScaleY"]), float(recipe["ScaleZ"])))
        except Exception:
            pass
    transform = info.get("Transform") or {}
    location, scale = transform.get("Location") or {}, transform.get("Scale") or {}
    try:
        return ((float(location["X"]), float(location["Y"]), float(location["Z"])),
                (float(scale["X"]), float(scale["Y"]), float(scale["Z"])))
    except Exception:
        return None


def apply_push_transform(landscape, want, log):
    """
    Move and scale the landscape to the transform the original had.

    Creating the landscape is a manual step, so its location and scale are typed into a dialog by hand -
    six numbers, one of them 5.4531168937683105. Getting one wrong puts the terrain beside the course
    instead of under it. Unlike the creation itself this is scriptable, so it is not left to be typed:
    whatever was entered, the export's own numbers win.
    """
    location, scale = want
    try:
        had_location = landscape.get_actor_location()
        had_scale = landscape.get_actor_scale3d()
        log(f"push: landscape is at ({had_location.x:.1f}, {had_location.y:.1f}, {had_location.z:.3f}) "
            f"scale ({had_scale.x:g}, {had_scale.y:g}, {had_scale.z:.10g})")
    except Exception:
        had_location = had_scale = None

    moved = (had_location is None
             or max(abs(had_location.x - location[0]), abs(had_location.y - location[1]),
                    abs(had_location.z - location[2])) > 0.01
             or max(abs(had_scale.x - scale[0]), abs(had_scale.y - scale[1]),
                    abs(had_scale.z - scale[2])) > 1e-6)
    if not moved:
        log("push: its transform already matches the export")
        return False
    try:
        landscape.set_actor_scale3d(unreal.Vector(*scale))
        landscape.set_actor_location(unreal.Vector(*location), False, False)
    except Exception as exc:
        log(f"push: could not set the landscape's transform ({type(exc).__name__}: {exc}) - set it by "
            f"hand in the Details panel: location {location}, scale {scale}")
        return False
    log(f"push: moved the landscape to the export's own transform - location "
        f"({location[0]:g}, {location[1]:g}, {location[2]:.9g}), scale "
        f"({scale[0]:g}, {scale[1]:g}, {scale[2]:.17g})")
    return True


def find_landscape_actor(actor_subsystem, log):
    """The Landscape actor in the open level, or None."""
    kinds = tuple(k for k in (getattr(unreal, "Landscape", None),
                              getattr(unreal, "LandscapeProxy", None)) if k is not None)
    if not kinds:
        return None
    try:
        actors = actor_subsystem.get_all_level_actors()
    except Exception:
        try:
            actors = unreal.EditorLevelLibrary.get_all_level_actors()
        except Exception as exc:
            log(f"push: could not list the level's actors: {type(exc).__name__}: {exc}")
            return None
    found = [a for a in actors if isinstance(a, kinds)]
    if not found:
        return None
    if len(found) > 1:
        log(f"push: {len(found)} landscape actors in this level - filling "
            f"{found[0].get_actor_label()!r}")
    return found[0]


def landscape_vertex_count(landscape):
    """
    (verts x, verts y) of a landscape, or None if this build will not say.

    Measured from the components, not the bounds: bounds fold in the Z extent and the actor scale, and a
    landscape's cooked local box spans the height encoding's entire theoretical range - which already
    produced one confidently wrong measurement in this project. Component offsets are integers.
    """
    components = None
    for field in ("landscape_components", "components"):
        try:
            components = landscape.get_editor_property(field)
        except Exception:
            components = None
        if components:
            break
    if not components:
        return None
    max_x = max_y = quads = None
    for component in components:
        try:
            base_x = component.get_editor_property("section_base_x")
            base_y = component.get_editor_property("section_base_y")
            quads = component.get_editor_property("component_size_quads") or quads
        except Exception:
            return None
        max_x = base_x if max_x is None else max(max_x, base_x)
        max_y = base_y if max_y is None else max(max_y, base_y)
    if quads is None or max_x is None:
        return None
    return (max_x + quads + 1, max_y + quads + 1)


def landscape_target_layers(landscape):
    """The layer names this landscape has, which is what a weightmap can be pushed into."""
    names = []
    for field in ("editor_layer_settings", "target_layers"):
        try:
            settings = landscape.get_editor_property(field)
        except Exception:
            settings = None
        if not settings:
            continue
        for entry in settings:
            try:
                info = entry.get_editor_property("layer_info_object")
            except Exception:
                info = None
            holder = info if info is not None else entry
            try:
                name = holder.get_editor_property("layer_name")
            except Exception:
                name = None
            if name is not None and str(name) not in names:
                names.append(str(name))
        if names:
            break
    return names


# read_render_target_uv does not agree with itself across builds: some return the 0-1 float a LinearColor
# is meant to hold, this one returns 0-255 bytes in the same struct. Established once by the clear-and-read
# self test, because guessing per sample would misread a genuine dark value as the other convention.
PUSH_READBACK_SCALE = [255.0]


def probe_bytes(colour):
    """The (r, g, b) byte triple a readback colour represents, whichever convention this build uses."""
    scale = PUSH_READBACK_SCALE[0]
    return tuple(max(0, min(255, int(round(float(getattr(colour, ch)) * scale)))) for ch in "rgb")


def probe_render_target(target, log, label, decode16=False, black_ok=False):
    """
    Read a few texels back out of a render target and report them.

    This exists because every failure seen so far has been silent. A material that will not compile still
    draws - it just draws a constant - and both importers accept whatever they are handed, so the landscape
    ends up uniformly wrong and the log says "pushed". Four reads per map turn that into a number.

    Returns the list of (u, v, r, g, b) samples, and for decode16 also logs the 16-bit value each (r, g)
    pair rebuilds to, which is exactly what the heightmap importer will reconstruct.
    """
    rendering = getattr(unreal, "RenderingLibrary", None)
    if rendering is None or not hasattr(rendering, "read_render_target_uv"):
        return []
    world = unreal.EditorLevelLibrary.get_editor_world()
    spots = ((0.5, 0.5), (0.25, 0.25), (0.75, 0.75), (0.1, 0.9))
    samples = []
    for u, v in spots:
        try:
            colour = rendering.read_render_target_uv(world, target, u, v)
        except Exception as exc:
            log(f"push: could not read {label} back ({type(exc).__name__}: {exc}) - the maps are being "
                f"pushed unverified")
            return []
        samples.append((u, v) + probe_bytes(colour))
    if decode16:
        readable = ", ".join(f"({u},{v})={(r << 8) + g}" for u, v, r, g, _b in samples)
        log(f"push: {label} reads back as 16-bit {readable}")
    else:
        readable = ", ".join(f"({u},{v})={r}" for u, v, r, _g, _b in samples)
        log(f"push: {label} reads back as {readable}")

    # A constant everywhere means the material did not sample the texture. Black everywhere is a stronger
    # statement than that: it is the clear colour, so the draw contributed nothing at all. Worth separating,
    # because the two have different causes and the push that follows looks successful either way.
    if len({(r, g) for _u, _v, r, g, _b in samples}) == 1:
        if samples[0][2] == 0 and samples[0][3] == 0:
            if black_ok:
                # Four points cannot prove a weightmap empty. A fairway is a ribbon a few tens of metres
                # wide across four kilometres, so missing all four samples is the normal case, and warning
                # about it taught nothing except to ignore warnings.
                log(f"push: {label} is zero at all four sample points - normal for a layer that covers a "
                    f"narrow part of the course, and not evidence either way")
            else:
                log(f"push: WARNING - {label} is black everywhere, i.e. still the clear colour. The "
                    f"material drew nothing into the render target, so this map would flatten the "
                    f"landscape to zero")
        else:
            log(f"push: WARNING - every sample of {label} is identical. The material did not sample the "
                f"texture (a sampler-type mismatch stops it compiling and it draws a constant), so this "
                f"map would overwrite the landscape with one flat value")
    return samples


def probe_clear_path(target, log):
    """
    A known-answer test of the clear-and-read path, run once before any map is drawn.

    Every map reading back as exactly zero has two possible causes: the draw produced nothing, or the
    readback cannot see the render target at all. Both look identical in the log. Clearing to a pair of
    values nothing else here would produce and reading them straight back separates the two, which is
    otherwise a guess - and a wrong guess sends the next hour into the wrong half of the pipeline.
    """
    rendering = getattr(unreal, "RenderingLibrary", None)
    if rendering is None or not hasattr(rendering, "read_render_target_uv"):
        return
    try:
        world = unreal.EditorLevelLibrary.get_editor_world()
        rendering.clear_render_target2d(world, target,
                                        unreal.LinearColor(100.0 / 255.0, 200.0 / 255.0, 0.0, 1.0))
        colour = rendering.read_render_target_uv(world, target, 0.5, 0.5)
    except Exception as exc:
        log(f"push: the clear-and-read self test could not run ({type(exc).__name__}: {exc})")
        return

    # Which convention this build's readback uses, decided by the answer to a question with a known
    # answer rather than assumed. A 0-255 build read as 0-1 reports 25500 for 100 and every height decode
    # after it is nonsense.
    raw_r, raw_g = float(colour.r), float(colour.g)
    if max(raw_r, raw_g) > 1.5:
        PUSH_READBACK_SCALE[0] = 1.0
        log("push: this build's render target readback returns 0-255, not 0-1 - reading it that way")
    else:
        PUSH_READBACK_SCALE[0] = 255.0
    r, g, _b = probe_bytes(colour)
    log(f"push: clear-and-read self test - wrote (100,200), read back ({r},{g})")
    if (r, g) == (0, 0):
        log("push: WARNING - the render target reads back black immediately after being cleared to a "
            "colour, so the readback cannot see it. Every 'reads back as' line below is then meaningless "
            "rather than evidence about the material - ignore them and judge by the landscape itself")
    elif abs(r - 100) > 2 or abs(g - 200) > 2:
        log("push: WARNING - the values came back changed, so a gamma or format conversion is happening "
            "in the render target. Heights will be wrong by whatever curve that is")


def push_import_texture(path, scratch, log, greyscale_16=False):
    """
    A PNG on disk as a Texture2D with every helpful conversion switched off.

    sRGB, mip generation and compression each destroy the exactness this depends on: a height sample is a
    number, not a colour, and a weight of 128 has to stay 128. Set explicitly rather than trusting the
    factory's defaults for a greyscale PNG.
    """
    stem = os.path.splitext(os.path.basename(path))[0]
    name = "T_Push_" + "".join(c if (c.isalnum() or c == "_") else "_" for c in stem)
    package = f"{scratch}/{name}"
    if unreal.EditorAssetLibrary.does_asset_exist(package):
        unreal.EditorAssetLibrary.delete_asset(package)

    task = unreal.AssetImportTask()
    task.filename = path
    task.destination_path = scratch
    task.destination_name = name
    task.automated = True
    task.replace_existing = True
    task.save = False
    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])

    # Ask the task what it created rather than assuming the path. destination_name is advisory: this
    # engine build ignored it and named the asset after the file, so heightmap.png landed at
    # <scratch>/heightmap while the guessed <scratch>/T_Push_heightmap did not exist - reported as "did
    # not import" when the import had in fact worked perfectly.
    texture = None
    try:
        for created in (task.get_editor_property("imported_object_paths") or []):
            candidate = unreal.EditorAssetLibrary.load_asset(str(created))
            if candidate is not None:
                texture = candidate
                break
    except Exception:
        pass
    if texture is None:
        for guess in (package, f"{scratch}/{stem}"):
            if unreal.EditorAssetLibrary.does_asset_exist(guess):
                texture = unreal.EditorAssetLibrary.load_asset(guess)
                if texture is not None:
                    break
    if texture is None:
        log(f"push: {os.path.basename(path)} did not import")
        return None
    # The heightmap keeps its 16-bit greyscale format (TC_GRAYSCALE -> G16); forcing it to the 8-bit
    # uncompressed RGBA that suits the weightmaps would throw away half the precision this whole path
    # exists to preserve. The weightmaps are 8-bit to begin with and want the RGBA form, because a
    # single-channel texture sampled as colour is a sampler-type mismatch.
    compression = (unreal.TextureCompressionSettings.TC_GRAYSCALE if greyscale_16
                   else unreal.TextureCompressionSettings.TC_VECTOR_DISPLACEMENTMAP)
    for field, value in (("srgb", False),
                         ("mip_gen_settings", unreal.TextureMipGenSettings.TMGS_NO_MIPMAPS),
                         ("compression_settings", compression),
                         ("filter", unreal.TextureFilter.TF_NEAREST),
                         ("compression_none", True)):
        try:
            texture.set_editor_property(field, value)
        except Exception:
            pass                    # a build that spells one of these differently still gets the others
    try:
        texture.update_resource()
    except Exception:
        pass
    # The size is the one property of the imported texture worth printing: a zero or a surprise number here
    # means the PNG never really became a texture, and everything downstream would be reported as a
    # material problem instead.
    try:
        log(f"push: {os.path.basename(path)} imported as {texture.blueprint_get_size_x()} x "
            f"{texture.blueprint_get_size_y()}")
    except Exception:
        pass
    return texture


def make_push_render_target(width, height, scratch, log):
    """
    An 8-bit-per-channel render target the importers can read, with gamma defeated.

    Created transient where possible. Building one as an asset means setting size_x and size_y one after
    the other, and the editor evaluates the memory cost in between - so it puts up a modal "4336x256 will
    use 8.5Mb, are you sure?" warning about a shape that only exists between two statements, once per map,
    and waits for a human. create_render_target2d takes both dimensions at once and never asks.
    """
    rendering = getattr(unreal, "RenderingLibrary", None)
    if rendering is not None and hasattr(rendering, "create_render_target2d"):
        try:
            world = unreal.EditorLevelLibrary.get_editor_world()
            fmt = getattr(unreal.TextureRenderTargetFormat, "RTF_RGBA8", None)
            target = (rendering.create_render_target2d(world, width, height, fmt)
                      if fmt is not None else
                      rendering.create_render_target2d(world, width, height))
            if target is not None:
                try:
                    target.set_editor_property("target_gamma", 1.0)
                except Exception:
                    pass
                return target
        except Exception as exc:
            log(f"push: transient render target unavailable ({type(exc).__name__}: {exc}) - falling back "
                f"to an asset, which asks for confirmation once per map")

    name = f"RT_Push_{width}x{height}"
    package = f"{scratch}/{name}"
    if unreal.EditorAssetLibrary.does_asset_exist(package):
        target = unreal.EditorAssetLibrary.load_asset(package)
        if target is not None:
            return target
    target = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
        name, scratch, unreal.TextureRenderTarget2D, unreal.TextureRenderTargetFactoryNew())
    if target is None:
        log("push: could not create a render target")
        return None
    target.set_editor_property("size_x", width)
    target.set_editor_property("size_y", height)
    for field, value in (("render_target_format",
                          getattr(unreal.TextureRenderTargetFormat, "RTF_RGBA8", None)),
                         # 1.0, not the 2.2 default: the material writes byte values, not colours, and a
                         # gamma curve applied on the way in would corrupt every one of them.
                         ("target_gamma", 1.0),
                         ("srgb", False)):
        if value is None:
            continue
        try:
            target.set_editor_property(field, value)
        except Exception:
            pass
    try:
        target.update_resource()
    except Exception:
        pass
    return target


def build_push_materials(scratch, log):
    """
    (height material, weight material) - the two shaders that move a texture into a render target.

    Weight is a passthrough. Height is the trick: it splits each 16-bit sample into the two bytes the
    importer expects.

        k    = sample * 65535                    the original 16-bit value
        high = floor(k / 256 + eps)  -> R/255    eps only guards float error on exact multiples
        low  = k - high * 256        -> G/255    no eps here: the render target rounds, so a half-count
                                                 nudge would round the low byte up by one
    """
    editing = unreal.MaterialEditingLibrary
    tools = unreal.AssetToolsHelpers.get_asset_tools()

    def expr(material, klass, x, y):
        return editing.create_material_expression(material, klass, x, y)

    made, samplers = [], []
    for kind in ("Height", "Weight"):
        package = f"{scratch}/M_Push{kind}"
        if unreal.EditorAssetLibrary.does_asset_exist(package):
            unreal.EditorAssetLibrary.delete_asset(package)
        material = tools.create_asset(f"M_Push{kind}", scratch, unreal.Material,
                                      unreal.MaterialFactoryNew())
        if material is None:
            log(f"push: could not create M_Push{kind}")
            return None, None, None, None

        sample = expr(material, unreal.MaterialExpressionTextureSampleParameter2D, -800, 0)
        sample.set_editor_property("parameter_name", "Map")
        # The sampler type has to match the texture's channel count or the material does not compile - and
        # a material that does not compile still draws, it just draws a constant, which is why this is
        # explicit per map. The heightmap stays 16-bit single-channel (G16); the weightmaps are forced to
        # uncompressed RGBA on import.
        wanted = ("SAMPLERTYPE_LINEAR_GREYSCALE" if kind == "Height" else "SAMPLERTYPE_LINEAR_COLOR")
        for candidate in (wanted, "SAMPLERTYPE_LINEAR_COLOR"):
            value = getattr(unreal.MaterialSamplerType, candidate, None)
            if value is None:
                continue
            try:
                sample.set_editor_property("sampler_type", value)
                break
            except Exception:
                continue

        if kind == "Weight":
            editing.connect_material_property(sample, "R", unreal.MaterialProperty.MP_EMISSIVE_COLOR)
        else:
            k = expr(material, unreal.MaterialExpressionMultiply, -600, 0)
            editing.connect_material_expressions(sample, "R", k, "A")
            k.set_editor_property("const_b", 65535.0)

            over = expr(material, unreal.MaterialExpressionMultiply, -450, -120)
            editing.connect_material_expressions(k, "", over, "A")
            over.set_editor_property("const_b", 1.0 / 256.0)

            nudged = expr(material, unreal.MaterialExpressionAdd, -330, -120)
            editing.connect_material_expressions(over, "", nudged, "A")
            nudged.set_editor_property("const_b", 1.0 / 65536.0)

            high = expr(material, unreal.MaterialExpressionFloor, -210, -120)
            editing.connect_material_expressions(nudged, "", high, "")

            back = expr(material, unreal.MaterialExpressionMultiply, -210, 40)
            editing.connect_material_expressions(high, "", back, "A")
            back.set_editor_property("const_b", 256.0)

            low = expr(material, unreal.MaterialExpressionSubtract, -90, 40)
            editing.connect_material_expressions(k, "", low, "A")
            editing.connect_material_expressions(back, "", low, "B")

            r = expr(material, unreal.MaterialExpressionMultiply, 40, -120)
            editing.connect_material_expressions(high, "", r, "A")
            r.set_editor_property("const_b", 1.0 / 255.0)

            g = expr(material, unreal.MaterialExpressionMultiply, 40, 40)
            editing.connect_material_expressions(low, "", g, "A")
            g.set_editor_property("const_b", 1.0 / 255.0)

            rg = expr(material, unreal.MaterialExpressionAppendVector, 190, -40)
            editing.connect_material_expressions(r, "", rg, "A")
            editing.connect_material_expressions(g, "", rg, "B")

            zero = expr(material, unreal.MaterialExpressionConstant, 190, 90)
            zero.set_editor_property("r", 0.0)
            rgb = expr(material, unreal.MaterialExpressionAppendVector, 320, -40)
            editing.connect_material_expressions(rg, "", rgb, "A")
            editing.connect_material_expressions(zero, "", rgb, "B")
            editing.connect_material_property(rgb, "", unreal.MaterialProperty.MP_EMISSIVE_COLOR)

        # Domain, usage flag and shading model, in that order of importance:
        #
        #  - MD_UI: draw_material_to_render_target draws a canvas tile, and a canvas can only use the UI
        #    shader permutation. A Surface-domain material has no such permutation, so the tile draws
        #    nothing and the render target keeps its clear colour - which is exactly the black readback
        #    seen on the client, where every map came back as 0 rather than as a wrong constant. In the UI
        #    domain the emissive pin is the final colour, which is what this graph already writes to.
        #  - used_with_ui: without the usage flag the canvas substitutes the default material.
        #  - unlit, so nothing tone-maps the numbers on their way out.
        for field, value in (("material_domain", getattr(unreal.MaterialDomain, "MD_UI", None)),
                             ("used_with_ui", True),
                             ("shading_model", getattr(unreal.MaterialShadingModel, "MSM_UNLIT", None))):
            if value is None:
                continue
            try:
                material.set_editor_property(field, value)
            except Exception:
                if field == "material_domain":
                    log(f"push: could not set the User Interface domain on M_Push{kind} - if the maps read "
                        f"back black, this is why: a canvas draw has no shader for a Surface material")
                # used_with_ui is implied by the domain on newer builds and simply absent; not worth a line.
        made.append(material)
        samplers.append(sample)
    # No recompile here: a texture sample parameter with no texture assigned is a compile error, so the
    # first compile worth doing is the one after push_draw binds a real texture.
    return made[0], made[1], samplers[0], samplers[1]


def push_draw(texture, material, sample, target, log):
    """
    Render `texture` through `material` into `target`. True if it went through.

    The texture is bound on the sampler expression and the material recompiled, rather than being
    overridden on a dynamic instance at draw time. A texture sample parameter whose expression holds no
    texture is a compile error - "requires valid texture" - and the override comes too late to prevent it:
    the material is already rejected, and a rejected material draws nothing at all. That is what a whole
    run of black render targets was. Binding first means the thing being drawn is a material the compiler
    accepted. It costs one recompile per map, on graphs of a dozen nodes.
    """
    try:
        world = unreal.EditorLevelLibrary.get_editor_world()
        if sample is not None:
            sample.set_editor_property("texture", texture)
            unreal.MaterialEditingLibrary.recompile_material(material)
        unreal.RenderingLibrary.clear_render_target2d(world, target, unreal.LinearColor(0, 0, 0, 1))
        unreal.RenderingLibrary.draw_material_to_render_target(world, target, material)
        return True
    except Exception as exc:
        log(f"push: drawing into the render target failed: {type(exc).__name__}: {exc}")
        return False


def fill_landscape(args, actor_subsystem, log):
    """
    Push the exported heightmap and weightmaps into the landscape in this level.

    Returns (pushed count, landscape or None). A landscape that does not exist yet is not an error: it is
    the one step with no API, so the instructions for creating it are printed and the next run fills it.
    """
    info, why = find_landscape_info(args.landscape_maps_root, args.level_name)
    if info is None:
        log(f"push: {why}")
        log("push: the Landscape maps export stage writes landscape_info.json next to the heightmap and "
            "the weightmaps - this run fills nothing rather than guess which map's terrain to use")
        return 0, None

    landscape = find_landscape_actor(actor_subsystem, log)
    height_path, layers, size = read_push_plan(info)

    if landscape is None:
        # Not phrased as a failure. Everything scriptable is done at this point; this is the residue.
        log("")
        log("ONE STEP LEFT - this level has no Landscape yet, and creating one has no Python API in 5.3")
        log("(ALandscape::Import is C++ only). Make an EMPTY one - Landscape mode > New > Create New:")
        log("  1. Material FIRST - the layer rows stay empty until a material with named layers is set")
        log("  2. click + on every layer row > Weight-Blended Layer (normal) > Save")
        log("  3. section size, component count, scale and location as printed above; the resolution")
        log(f"     readout must say {size[0]} x {size[1]}" if size else
            "     readout must match the heightmap's pixel size")
        log("  4. leave 'Enable Edit Layers' OFF - the importers write elsewhere with it on")
        log("  5. Create. It appears flat and untextured; that is expected.")
        log("Then re-run this script: it fills in the heights and every layer's paint automatically.")
        return 0, None

    log("")
    log(f"push: filling {landscape.get_actor_label()!r} from {os.path.dirname(info)}")

    want = read_push_transform(info)
    if want is None:
        log("push: the export does not record the landscape's transform, so its position is left as "
            "created - if the terrain sits beside the course rather than under it, that is why")
    else:
        apply_push_transform(landscape, want, log)

    # These importers map render-target texel to landscape vertex 1:1 and silently ignore the overhang, so
    # a wrong size does not fail - it fills part of the landscape and leaves the rest flat, which reads as
    # a bad export rather than a wrong dialog field. Refuse instead.
    verts = landscape_vertex_count(landscape)
    if verts is None:
        log("push: this build would not report the landscape's vertex count, so the size check is "
            "skipped. If the result is flat in places, the landscape was created at the wrong size")
    else:
        log(f"push: landscape is {verts[0]} x {verts[1]} vertices")
        if size and tuple(size) != tuple(verts):
            log(f"push: REFUSED - the heightmap is {size[0]} x {size[1]}. The landscape has to match "
                f"exactly; delete it and create one whose section size x component count gives "
                f"{size[0]} x {size[1]} vertices")
            return 0, landscape

    have = landscape_target_layers(landscape)
    if have:
        log(f"push: landscape target layers: {', '.join(have)}")
        upper = {name.upper(): name for name in have}
        todo = [(upper[name.upper()], path) for name, path in layers if name.upper() in upper]
        absent = [name for name, _ in layers if name.upper() not in upper]
        log(f"push: {len(have)} target layer(s) on the landscape, {len(todo)} of {len(layers)} exported "
            f"weightmap(s) can be pushed")
        if absent:
            log(f"push: no target layer for {', '.join(absent)} - add it in Landscape mode > Paint (click "
                f"+ on the row) and re-run; grass for those layers cannot generate until then")
    else:
        # An unreadable layer list is not evidence of an empty one. The layer settings live on the actor in
        # some builds and in the landscape info in others, and reading the wrong one raises rather than
        # returning empty - which is how a project with nine correctly created layers reported none and
        # skipped every weightmap. So attempt them all and let the engine reject by name: a per-layer
        # failure message is real evidence, a property that would not open is not.
        log(f"push: could not read the landscape's target layer list on this build - attempting all "
            f"{len(layers)} exported layer(s) by name and reporting whatever the engine says")
        todo = list(layers)

    if args.dry_run:
        log(f"push: DRY RUN - would push the heightmap and {len(todo)} weightmap(s)")
        return 0, landscape

    scratch = f"{args.content_root.rstrip('/')}/{PUSH_SCRATCH_DIR}"
    height_material, weight_material, height_sample, weight_sample = build_push_materials(scratch, log)
    if height_material is None:
        return 0, landscape

    pushed = 0
    self_tested = []            # the clear-and-read test runs once, on whichever target is made first

    def checked(target):
        if target is not None and not self_tested:
            self_tested.append(True)
            probe_clear_path(target, log)
        return target

    if height_path:
        texture = push_import_texture(height_path, scratch, log, greyscale_16=True)
        if texture is not None:
            width, height = size if size else (texture.blueprint_get_size_x(),
                                               texture.blueprint_get_size_y())
            target = checked(make_push_render_target(width, height, scratch, log))
            if target is not None and push_draw(texture, height_material, height_sample, target, log):
                seen = probe_render_target(target, log, "heightmap", decode16=True)
                # A heightmap that reads back as zero everywhere is certainly wrong - this terrain's
                # median sample is 32369 - and writing it is the destructive act that flattened the
                # landscape twice. Refuse it and leave the existing heights alone. (Weightmaps get no
                # such rule: a layer that genuinely covers none of the four sample points is normal.)
                blank = bool(seen) and all((r, g) == (0, 0) for _u, _v, r, g, _b in seen)
                if blank:
                    log("push: REFUSED to write the heightmap - it is zero everywhere, which would "
                        "flatten the landscape. The existing heights are left untouched")
                else:
                    try:
                        landscape.landscape_import_heightmap_from_render_target(target, True)
                        log("push: heightmap pushed")
                        pushed += 1
                    except Exception as exc:
                        log(f"push: the heightmap import failed: {type(exc).__name__}: {exc}")
    else:
        log("push: no heightmap.png beside the landscape_info.json - heights left flat")

    for name, path in todo:
        texture = push_import_texture(path, scratch, log)
        if texture is None:
            continue
        target = checked(make_push_render_target(texture.blueprint_get_size_x(),
                                                texture.blueprint_get_size_y(), scratch, log))
        if target is None or not push_draw(texture, weight_material, weight_sample, target, log):
            continue
        probe_render_target(target, log, f"{name} weightmap", black_ok=True)
        try:
            landscape.landscape_import_weightmap_from_render_target(target, name)
            log(f"push: {name} pushed")
            pushed += 1
        except Exception as exc:
            log(f"push: {name} failed: {type(exc).__name__}: {exc}")

    try:
        unreal.EditorAssetLibrary.delete_directory(scratch)
    except Exception:
        log(f"push: {scratch} holds the temporary import textures - safe to delete")

    log(f"push: {pushed} map(s) written into {landscape.get_actor_label()}")
    return pushed, landscape


def build_grass(args, log, manifest=None):
    """
    Import the grass meshes, build the grass types, and build the landscape material.

    Returns True when the material was built, i.e. when the only thing left is the landscape import.
    Each step is reported rather than assumed: every one of them has failed silently at least once on
    the client, and a grass pass that reports success while growing nothing is worse than one that stops.
    """
    if not args.foliage_root or not os.path.isdir(args.foliage_root):
        log(f"grass: no foliage/ folder ({args.foliage_root or 'not given'}) - the FoliageType json is "
            f"where the densities and mesh names come from, so grass is skipped. Export it with "
            f"'GolfzonExport.exe --types foliage --out <dir>/foliage'")
        return False
    info, why = find_landscape_info(args.landscape_maps_root, args.level_name)
    if info is None:
        log(f"grass: {why}")
        log("grass: that is the Landscape maps stage's output, and it carries the layer names the "
            "material needs. Run that stage (it takes seconds) and re-run")
        return False

    log("")
    log("grass: building landscape grass")

    # 1. the meshes only the FoliageTypes reference.
    filters = grass_mesh_filters(args.foliage_root, log)
    if filters:
        log(f"grass: importing {len(filters)} mesh(es) the FoliageTypes name")
        argv = ["--mesh-root", args.materialized_root or args.mesh_root,
                "--dest", args.content_root]
        for name in filters:
            argv += ["--filter", name]
        if not args.dry_run:
            argv.append("--commit")
        code = run_sibling("unreal_import_meshes.py", argv, log)
        if code:
            log(f"grass: the mesh import reported a problem (exit {code}) - continuing, the next step "
                f"names any mesh that is still missing")
    else:
        log("grass: no FoliageType named a mesh with a non-zero density - nothing to import")

    # 2. one LandscapeGrassType per surface layer.
    #
    # Per map, like the ribbons and for the same reason: the layer names (Grass_01, Rough...) repeat
    # across courses while the mesh and density behind each one do not, and unreal_grass_setup.py writes
    # its varieties onto an LGT_ asset that already exists. Shared, the last course imported would
    # silently re-point every earlier course's grass.
    grass_dir = f"{args.content_root.rstrip('/')}/Grass"
    if args.level_name:
        grass_dir = f"{grass_dir}/{args.level_name}"
    argv = ["--foliage-root", args.foliage_root,
            "--content-root", args.content_root,
            "--output-dir", grass_dir,
            "--density-scale", str(args.grass_density_scale)]
    if args.grass_cull is not None:
        argv += ["--cull", str(args.grass_cull)]
    if args.landscape_root:
        argv += ["--landscape-root", args.landscape_root]
    else:
        # The layer names live in the weightmap file names, which the maps stage writes too - so a run
        # without the chunked landscape output can still key the grass types.
        argv += ["--landscape-root", os.path.dirname(info)]
    for pair in (args.grass_map if args.grass_map is not None else DEFAULT_GRASS_MAPS):
        argv += ["--map", pair]
    if not args.dry_run:
        argv.append("--commit")
    code = run_sibling("unreal_grass_setup.py", argv, log)
    if code:
        log(f"grass: no grass types were created (exit {code}) - the material would grow nothing, so it "
            f"is not built. The step above says which mesh or layer is missing")
        return False

    # 3. the material that grows them.
    #
    # --name because the default is M_<Landscape>_Landscape and the landscape actor is called Landscape_0
    # in every export, so every course would build M_Landscape_0_Landscape - and this step runs with
    # --replace, so importing a second course would rebuild the first course's landscape material around
    # the second course's layers and baked texture.
    argv = ["--info", info, "--grass-root", grass_dir,
            "--out", f"{args.content_root.rstrip('/')}/Landscape"]
    if args.level_name:
        argv += ["--name", f"M_{args.level_name}_Landscape"]

    # The same course-wide baked terrain texture the chunk meshes are coloured with, wired across the
    # Landscape too. Without it the landscape a hand-built Create New produces is flat layer swatches -
    # correct layers, correct grass, and nothing like the course - which reads as the landscape step
    # having made the ground worse than the chunk meshes it replaces.
    baked = None
    if not args.no_landscape_baked and manifest is not None:
        baked = find_baked_landscape_texture(args.tex_root, manifest.get("Umap"))
    if baked:
        log(f"grass: landscape base colour from {os.path.basename(baked)}")
        argv += ["--base-texture", baked]
        if args.landscape_baked_flip_v:
            argv.append("--base-texture-flip-v")
    elif not args.no_landscape_baked:
        log("grass: no course-wide baked terrain texture under --tex-root, so the landscape material "
            "colours the ground from the per-layer blend - flat swatches, not the course. Export the "
            "texture stage for this map (it writes T_<map>_BaseTexture.png) and re-run")
    if not args.dry_run:
        argv += ["--commit", "--replace"]
    code = run_sibling("unreal_landscape_material.py", argv, log)
    if code:
        log(f"grass: the landscape material was not built (exit {code})")
        return False
    return True


def report_unreconstructable(manifest, log, landscape_colour=None):
    """Says out loud what will be missing from the rebuilt level. Silence here would read as success."""
    blueprints = list(manifest.get("Blueprints") or [])
    if blueprints:
        log(f"{len(blueprints)} blueprint actor(s) NOT placed - class and transform only, rebuild by hand:")
        for b in blueprints:
            loc = (b.get("Transform") or {}).get("Location") or {}
            log(f"    {b.get('Class')} at ({loc.get('X')}, {loc.get('Y')}, {loc.get('Z')})")

    decals = list(manifest.get("Decals") or [])
    if decals:
        log(f"{len(decals)} decal(s) NOT placed - decal materials are not carried by .glb")

    unresolved = list(manifest.get("Unresolved") or [])
    if unresolved:
        log(f"{len(unresolved)} export(s) the extractor itself could not resolve:")
        for u in unresolved[:10]:
            log(f"    {u}")

    if manifest.get("Landscapes"):
        log("the landscape is imported as static chunk meshes, NOT as an Unreal Landscape actor - "
            "sculpting/layer painting will not work on it")
        if landscape_colour in ("materialized", "mixed"):
            log("  its material came from the Blender landscape-materialize step, so what colours the "
                "terrain is whatever that step reported using - the game's course-wide baked texture if "
                "it found one, its layer blend otherwise. Read that stage's log, not this one, for which."
                + (" Some chunks were materialized and some rebuilt here." if landscape_colour == "mixed"
                   else ""))
        elif landscape_colour == "baked":
            log("  its material is PART recovered: the normal map is the exporter's own and is exact, "
                "and base colour is the game's own course-wide baked texture. What is not recovered is "
                "the layered material's close-up detail, so the terrain reads correctly from a distance "
                "and soft underfoot.")
        else:
            log("  its material is REBUILT, not recovered: the normal map is the exporter's own and is "
                "exact, but base colour is this tool's weightmap blend - the game's layered material "
                "graph is not in cooked data, and which texture each layer used is matched by name or "
                "falls back to a flat colour. Expect the right shapes in the right places, not the "
                "game's look.")
    log("material graphs are NOT reconstructed - .glb carries textures, not Unreal material networks")


# ---------------------------------------------------------------------------------------------------

def open_log_file(args):
    """
    The log file handle, or None. Never raises: a log file that cannot be opened must not stop an import
    that would otherwise work.
    """
    if args.no_log:
        return None

    path = args.log or os.path.join(
        args.out_gui if args.out_gui else os.path.dirname(os.path.abspath(args.manifest)),
        "unreal_import.log")
    try:
        directory = os.path.dirname(os.path.abspath(path))
        if directory and not os.path.isdir(directory):
            os.makedirs(directory)
        # Line buffered and flushed per write: the editor's own Output Log is unusable for a run this
        # long (the engine's startup noise buries it and it is lost when the editor exits), and a crash
        # mid-import is exactly when the tail matters most - so nothing may sit in a buffer.
        handle = open(path, "w", encoding="utf-8")
        handle.write(f"# unreal_import_level.py\n")
        handle.write(f"# manifest: {args.manifest}\n")
        handle.flush()
        return handle
    except Exception as exc:
        unreal.log_error(f"[GolfzonImport] could not open log file {path}: "
                         f"{type(exc).__name__}: {exc} - continuing without one")
        return None


def main():
    args = parse_args()

    log_file = open_log_file(args) if os.path.isfile(args.manifest) else None

    def emit(message, is_error):
        line = f"[GolfzonImport] {message}"
        if is_error:
            unreal.log_error(line)
        else:
            unreal.log(line)
        if log_file is not None:
            try:
                # Errors are marked in the file too: reading a 3,000-line log, "one of these lines is a
                # failure" is not something to leave to the reader's eye.
                log_file.write(("ERROR " if is_error else "") + f"{message}\n")
                log_file.flush()
            except Exception:
                pass  # a broken log file must not take the import with it

    def log(message):
        emit(message, False)

    def log_error(message):
        emit(message, True)

    if not os.path.isfile(args.manifest):
        unreal.log_error(f"[GolfzonImport] manifest not found: {args.manifest}")
        return 2
    if not os.path.isdir(args.mesh_root):
        log_error(f"--mesh-root is not a directory: {args.mesh_root}")
        return 2

    with open(args.manifest, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)

    # First line of every run: which copy of this script is actually executing. Cheap insurance against
    # debugging a stale file on another machine.
    script_path = globals().get("__file__") or "<unknown>"
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(script_path)))
    except Exception:
        stamp = "unknown mtime"
    log(f"script   : v{SCRIPT_VERSION}  {os.path.abspath(script_path)}  (modified {stamp})")
    log(f"manifest : {args.manifest}")
    # Echoed because with --out_gui nobody typed these - and a silently missing landscape/ or textures/
    # is the difference between "no terrain in my level" and "terrain skipped, here is why".
    log(f"meshes   : {args.mesh_root}")
    log(f"landscape: {args.landscape_root or '(none)'}"
        + ("  chunks: placed (--landscape-chunks)" if args.landscape_chunks else "  chunks: not placed"))
    log(f"textures : {args.tex_root or '(none - mesh root only)'}")
    log(f"umap     : {manifest.get('Umap')}")

    # The name came from the manifest's file name, which the exporter writes after the map. The Umap
    # inside is the authority on what the contents actually are, so it is the fallback where the file
    # name gave nothing - and where the two disagree, that is said out loud rather than resolved: every
    # map-scoped lookup in this run keys off the name, and nothing here can tell which one is the mistake.
    umap_name = os.path.splitext(os.path.basename((manifest.get("Umap") or "").replace("\\", "/")))[0]
    if args.level_name is None and umap_name:
        args.level_name = umap_name
    elif umap_name and args.level_name and umap_name.lower() != args.level_name.lower():
        log(f"WARNING  : this manifest is named {args.level_name!r} but its Umap says {umap_name!r}. The "
            f"landscape, the grass and the level package all follow {args.level_name!r} - if that is "
            f"wrong, pass --level_name {umap_name}")

    resolve_level_package(args, log)
    log(f"level    : {args.level_name or '(no map name)'}  ->  {args.level}")

    log(f"counts   : {json.dumps(manifest.get('Counts') or {})}")
    if args.dry_run:
        log("DRY RUN - importing nothing, spawning nothing")

    # --push-only exists because the sequence is unavoidably two runs (create the landscape by hand in
    # between), and the second run must not repeat the first: re-importing is merely slow, but re-placing
    # is destructive - it would add a second copy of every actor to a level that already has them.
    if args.ribbon_materials or args.ribbon_probe:
        if args.ribbon_materials:
            report_ribbon_materials(manifest, args, log)
        if args.ribbon_probe:
            probe_ribbon_vertices(manifest, log)
        if log_file is not None:
            log(f"log written to {log_file.name}")
            try:
                log_file.close()
            except Exception:
                pass
        return 0

    if args.fix_ribbons:
        log("fix-ribbons: converting the ribbons already in this level to mesh decals, placing nothing")
        converted = convert_ribbons_to_decals(args, get_actor_subsystem(), log)
        if converted and not args.dry_run:
            level_subsystem = get_level_subsystem()
            if level_subsystem is not None:
                try:
                    level_subsystem.save_current_level()
                except Exception as exc:
                    log(f"note: could not save the level ({type(exc).__name__}: {exc}) - press Ctrl+S")
        if log_file is not None:
            log(f"log written to {log_file.name}")
            try:
                log_file.close()
            except Exception:
                pass
        return 0

    if args.push_only:
        log("push-only: filling the landscape in the currently open level, importing and placing nothing")
        pushed, _landscape = fill_landscape(args, get_actor_subsystem(), log)
        if pushed and not args.dry_run:
            level_subsystem = get_level_subsystem()
            if level_subsystem is not None:
                try:
                    level_subsystem.save_current_level()
                    log("saved the level - a landscape's heights and paint live in the level, not an asset")
                except Exception as exc:
                    log(f"note: could not save the level ({type(exc).__name__}: {exc}) - press Ctrl+S")
            log("")
            log("Now: delete the Landscape_0_chunk* static mesh actors (they sit in the same space as the")
            log("landscape and will hide its grass behind z-fighting terrain), then fly the camera down to")
            log("ground level - grass ends at 100 m by default, so from any height a correct course looks bare.")
        if log_file is not None:
            log(f"log written to {log_file.name}")
            try:
                log_file.close()
            except Exception:
                pass
        return 0

    level_subsystem = get_level_subsystem()
    if not args.existing_level and not args.dry_run:
        if level_subsystem is None:
            log_error("LevelEditorSubsystem unavailable; pass --existing-level and open a level yourself")
            return 1
        # Checked before calling, because new_level's own failure gives no reason - it returns False and
        # logs "Failed to validate the destination" to the editor log, which is not where anyone reading
        # this script's output is looking. An existing level is by far the most common cause (a second
        # run of the same course), and it has three sensible answers rather than one.
        if unreal.EditorAssetLibrary.does_asset_exist(args.level):
            if args.overwrite_level:
                log(f"deleting the existing level {args.level} (--overwrite-level)")
                try:
                    unreal.EditorAssetLibrary.delete_asset(args.level)
                except Exception as exc:
                    log_error(f"could not delete {args.level}: {type(exc).__name__}: {exc}")
                    return 1
            else:
                log_error(
                    f"a level already exists at {args.level}, and new_level will not overwrite it. "
                    "Either pass --overwrite-level to replace it, or --level <another path> to import "
                    "alongside it, or open it yourself and pass --existing-level to add to it.")
                return 1

        log(f"creating level {args.level}")
        try:
            created = level_subsystem.new_level(args.level)
        except Exception as exc:
            log_error(f"could not create level: {type(exc).__name__}: {exc}")
            return 1

        # new_level reports failure by returning False, not by raising - and ignoring that is how an
        # Aberdeen run on 2026-08-13 logged "creating level /Game/Extracted/Aberdeen_in_02" and then
        # poured 6,138 actors into the *unsaved Untitled* level that happened to be open, on top of a
        # previous run's 137. It fails quietly like this when the current level is dirty and the save it
        # prompts for does not go through. Refusing to continue is right: populating an arbitrary level
        # is worse than doing nothing, because the actors are unsaved and mixed in with whatever was
        # already there. `is False` rather than `not created` so a build that returns None is not
        # misread as a failure.
        if created is False:
            log_error(f"new_level('{args.level}') returned False - the level was NOT created, so this "
                      "run would have populated whatever level is currently open. Save or discard the "
                      "open level first, or pass --existing-level to populate it deliberately.")
            return 1

    meshes, mesh_materials = import_all_meshes(manifest, args.mesh_root, args.tex_root, args.content_root,
                               args.no_materials, args.dry_run, log,
                               materialized_root=args.materialized_root, materials=args.materials,
                               nanite=args.nanite)
    actor_subsystem = get_actor_subsystem()

    placer = place_static_meshes if args.no_instancing else place_static_meshes_instanced
    placer(manifest, meshes, mesh_materials, actor_subsystem, args.limit, args.dry_run, log)
    if args.skip_foliage:
        log("instanced meshes skipped by request - on a course that is most of the trees and ground cover")
    else:
        place_instanced_meshes(manifest, meshes, mesh_materials, actor_subsystem, args.limit,
                               args.dry_run, log)
    if args.skip_spline_meshes:
        log("spline meshes skipped by request - most of this course's visible detail is in them")
    else:
        place_spline_meshes(manifest, meshes, actor_subsystem, args.limit, args.dry_run, log)
    landscape_colour = None
    if not args.landscape_chunks:
        # The Landscape itself does not need these: its heights, its layers and the create-dialog recipe
        # all come from landscape_maps/landscape_info.json, which this run reads separately. The chunks are
        # a second, independent copy of the same terrain - so the default is not to pay for it twice.
        log("landscape chunks not placed - the Landscape gets its terrain from the heightmap and the "
            "weightmaps, not from these. Pass --landscape-chunks for the static-mesh terrain as well, "
            "which is worth having as a reference until this course's Landscape is created and filled")
    else:
        _placed, landscape_colour = place_landscape(
            manifest, args.landscape_root, args.content_root, args.tex_root,
            args.no_materials, actor_subsystem, args.dry_run, log,
            use_baked=not args.no_landscape_baked, flip_v=args.landscape_baked_flip_v,
            materialized_root=None if args.no_landscape_materialized
            else args.landscape_materialized_root)
    if args.skip_ribbons:
        log("decal ribbons skipped by request - on this game that is the course's painted edges")
    else:
        as_decals = not args.ribbon_surface_meshes
        # A mesh decal needs far less clearance than a surface mesh: it writes no depth of its own, so the
        # offset is only there to keep it from being culled by the terrain it is coplanar with. 10 uu of
        # lift is what made the ribbons read as raised slabs.
        z_offset = args.ribbon_z_offset
        if z_offset is None:
            z_offset = 1.0 if as_decals else 10.0
        place_decal_ribbons(manifest, args.mesh_root, args.tex_root, args.content_root, actor_subsystem,
                            args.no_materials, args.dry_run, log,
                            z_offset=z_offset, uv_tile=args.ribbon_uv_tile,
                            double_sided=not args.ribbon_single_sided, as_decals=as_decals,
                            level_root=args.level_root, level_name=args.level_name)
    place_environment(manifest, actor_subsystem, args.dry_run, log)

    # After the scene, because it builds assets rather than placing actors and its final instruction is
    # the last thing worth reading in the log.
    grass_ready = False
    if args.skip_grass:
        log("grass skipped by request - the course ground will have no grass on it")
    else:
        grass_ready = build_grass(args, log, manifest)

    # After the grass, because the material has to exist before a landscape can be created against it - and
    # a landscape created without it arrives unpainted, with every grass mask empty.
    pushed, landscape_actor = (0, None)
    if args.skip_landscape_push:
        log("landscape fill skipped by request - the landscape keeps whatever heights it already has")
    else:
        pushed, landscape_actor = fill_landscape(args, actor_subsystem, log)

    report_unreconstructable(manifest, log, landscape_colour)

    if not args.dry_run:
        try:
            unreal.EditorAssetLibrary.save_directory(args.content_root, only_if_is_dirty=True, recursive=True)
        except Exception as exc:
            log(f"note: could not save imported assets: {type(exc).__name__}: {exc}")
        if level_subsystem is not None:
            try:
                level_subsystem.save_current_level()
            except Exception as exc:
                log(f"note: could not save the level: {type(exc).__name__}: {exc}")

    if log_file is not None:
        # Last line rather than first: the path is only useful once there is something in the file, and
        # printing it at the end puts it where someone scrolling the Output Log will actually see it.
        log(f"log written to {log_file.name}")
        try:
            log_file.close()
        except Exception:
            pass

    # Repeated at the end on purpose: the steps above printed this hundreds of lines ago, and whatever is
    # left for a human to do is the only part of the log that needs acting on.
    if pushed:
        log("")
        log(f"NOTHING LEFT TO SCRIPT - {pushed} map(s) went into the landscape.")
        log("  1. Ctrl+S. A landscape's heights and paint live in the level, not in an asset, so none of")
        log("     this survives a restart until the level is saved.")
        log("  2. Delete the Landscape_0_chunk* static mesh actors - they sit in the same space as the")
        log("     landscape and will hide its grass behind z-fighting terrain.")
        log("  3. Fly the camera down to ground level: grass ends at 100 m by default, so from any height")
        log("     an entirely correct course looks bare.")
    elif grass_ready and landscape_actor is None:
        log("")
        log("The grass is built and waiting on a landscape to grow on - see the 'ONE STEP LEFT' block "
            "above for the five fields that need filling in, then re-run this script.")

    log("done")
    return 0


if __name__ == "__main__":
    # Only exit non-zero: raising SystemExit(0) inside the editor makes a successful run report itself
    # in the Output Log as though it had failed.
    _code = main()
    if _code:
        sys.exit(_code)
