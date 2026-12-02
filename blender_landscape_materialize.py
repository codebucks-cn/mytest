"""
Put a real terrain material onto chunked Landscape .glb meshes, so they arrive in Unreal (or anywhere
else) already textured instead of needing a material graph rebuilt around them.

Two sources of base colour, in order of preference:

  1. **The course-wide baked terrain texture** (`T_<map>_BaseTexture`), addressed through UV0 remapped
     from landscape quad space by the manifest's `QuadExtent`. This is the image the game itself renders
     the terrain with, so it carries the large-scale colour an artist painted - which is why it is
     preferred and why it needs no bake: it is already one Image Texture, the only shape glTF can carry,
     so the export is exact. Needs the level manifest (`--manifest` or `--level-root`).
  2. **A weight-blend of the chunk's own layer weightmaps** (below), used when there is no baked texture.
     This is a reconstruction, not a recovery: the layer textures are *detail* textures, and blending them
     gives the terrain the average colour of a few tiles of grass and sand. It is how Aberdeen came out
     sandy tan. Better than flat grey, worse than the real thing.

Either way the chunk's own `NormalMap_DX.png` is wired on UV1. That one is exact - the same pass produced
both the mesh and the image.

`Program.cs`'s `ExportLandscapeChunked` forces materials off for every chunk (see the comment next to
`chunkOptions.ExportMaterials = false`) because CUE4Parse's material exporter re-decodes the landscape's
full material and every one of its layer textures on *every* chunk call - measured ~300x slower than
skipping it. Each chunk still gets real per-layer weightmap PNGs (`<Layer>_LayerInfo.png`, one per
layer actually painted in that chunk) and a second UV channel (TEXCOORD_1) that maps the mesh onto
those weightmap images. This script blends the two: run the Landscape stage ONCE with materials enabled
(so the real material JSON + textures exist somewhere under the output), then run this over the chunk
.glb files to build a real multi-layer material per chunk from the weightmaps it already has.

The hard part is matching a weightmap's layer name (e.g. "Cliff_LYR_b_LayerInfo") to the material's own
texture *parameter* name (e.g. "Cliff_LYR_2 - Albedo") - on the one course map this was built and tested
against (ScreenGolf's Practice_park1), those names do NOT line up cleanly. Some weightmap layers
("Layer_Google_LayerInfo", "Auto_LYR_LayerInfo") have no plausible material counterpart at all. Rather
than guess, matching here is a conservative token-overlap heuristic - stripped of generic words like
"Layer"/"LYR"/"Auto"/"Landscape" - and every match (or lack of one) is reported per chunk per layer so a
human can sanity-check it. Blender was removed from the machine this was written on (Intel HD 4600 is
blocklisted by Blender 4.5), so none of this has been visually verified - treat the first result as a
draft, not a finished pipeline.

Run it as:
    blender --background --factory-startup --python blender_landscape_materialize.py -- \
        --landscape-root <out>/landscape --tex-root <out>/textures --out <dir> \
        --manifest <out>/level/.../<map>.level.json \
        [--uv-scale 1.0] [--filter Practice_park1] [--baked-flip-v]

GolfzonExport.exe runs this for you as the "Materialize landscape (Blender)" stage, which fills in all
four paths from the output folder it already knows.

The level manifest is what makes route 1 above possible: the baked texture is found by the map name from
`Umap`, and placed by `Landscapes[].QuadExtent`. Without it the script says so and falls back to route 2.
Name one with `--manifest`, or point `--level-root` at the Level stage's output and let it search.
--landscape-root is the Landscape stage's own --out (chunk .glb files plus their sibling
`<chunk>/*_LayerInfo.png` weightmap folders and, from ONE chunk run with materials on, a
`<material>.json` + real layer textures somewhere under the same tree).
--tex-root is the ordinary --types texture stage's --out, used to resolve the material json's
"Textures" package-path references to actual exported .png files (same technique as
blender_materialize.py's index_textures/resolve).
"""

import argparse
import json
import os
import re
import sys
import time

import addon_utils
import bpy

# Generic words that appear in almost every layer/parameter name here and would otherwise make two
# unrelated layers look related just by sharing one of these.
STOPWORDS = {"lyr", "layer", "layerinfo", "auto", "landscape"}

NON_WEIGHTMAP_FILES = {"heightmap.png", "normalmap_dx.png"}


def parse_args():
    argv = sys.argv
    argv = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(prog="blender_landscape_materialize.py")
    p.add_argument("--landscape-root", required=True, help="Landscape stage output (chunk .glb + weightmaps)")
    p.add_argument("--tex-root", required=True, help="Textures stage output, for resolving material json refs")
    p.add_argument("--out", required=True, help="destination root; relative paths are mirrored")
    p.add_argument("--manifest", default=None,
                   help="the .level.json, read for Umap + Landscapes[].QuadExtent so the course-wide "
                        "baked terrain texture can be found and addressed (see find_baked())")
    p.add_argument("--level-root", default=None,
                   help="the Level stage's --out, searched for .level.json instead of naming one with "
                        "--manifest. This is what GolfzonExport.exe passes, since it cannot know the "
                        "manifest's file name at plan time. With several maps in one output, each chunk "
                        "takes the manifest whose folder it sits closest to")
    p.add_argument("--baked", default=None,
                   help="explicit path to the course-wide baked terrain texture, overriding the search")
    p.add_argument("--no-baked", action="store_true",
                   help="ignore the baked terrain texture and always weight-blend the layers instead")
    p.add_argument("--baked-flip-v", action="store_true",
                   help="flip the baked texture vertically. The mapping already accounts for glTF's and "
                        "Blender's opposite V conventions - both detected or derived rather than assumed - "
                        "but which way up the game stores the image is recorded nowhere, so if the course "
                        "comes out mirrored top-to-bottom, pass this")
    p.add_argument("--no-bake", action="store_true",
                   help="do not flatten the result into a baked image. Only useful for inspecting the "
                        "node graph by hand - see bake_blend() for why the .glb needs the bake")
    p.add_argument("--uv-scale", type=float, default=1.0,
                   help="multiplier on each layer's own material Tiling scalar (default 1.0, tune if "
                        "the blend looks stretched or too tight - the base assumption, unverified, is "
                        "100 Unreal units per landscape quad)")
    p.add_argument("--filter", action="append", default=[],
                   help="only process chunks whose path contains this, repeatable")
    p.add_argument("--bake-size", type=int, default=2048,
                   help="resolution (square) of the baked blend texture for chunks with more than one "
                        "matched layer - see bake_blend()'s docstring for why baking is needed at all")
    return p.parse_args(argv)


def normalize(text):
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def tokens(text):
    # Split CamelCase boundaries before the usual underscore/space split, then drop stopwords and
    # pure-digit tokens (an index suffix like "_1" vs "_2" must not look like a match).
    text = re.sub(r"(?<!^)(?=[A-Z])", " ", text)
    words = re.split(r"[\s_\-]+", text.lower())
    return {w for w in words if w and w not in STOPWORDS and not w.isdigit()}


# Same list, and the same reasoning, as unreal_import_level.py's LANDSCAPE_BAKED_SUFFIXES. The two must
# agree, or a Blender-materialized chunk and an Unreal-rebuilt one would be coloured by different images.
BAKED_SUFFIXES = ("_basetexture", "_base_texture", "_colormap", "_color_map", "_diffusemap")


def read_manifest(path):
    """(umap, quad_extent) from a .level.json, or (None, None)."""
    if not path or not os.path.isfile(path):
        return None, None
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    extent = None
    for entry in data.get("Landscapes") or []:
        extent = entry.get("QuadExtent")
        if extent:
            break
    return data.get("Umap"), extent


def find_manifests(level_root):
    """Every .level.json under the Level stage's output, as (path, rel-dir) pairs."""
    found = []
    if not level_root or not os.path.isdir(level_root):
        return found
    for dirpath, _d, files in os.walk(level_root):
        for f in files:
            if f.lower().endswith(".level.json"):
                full = os.path.join(dirpath, f)
                found.append((full, os.path.relpath(dirpath, level_root).replace("\\", "/").lower()))
    found.sort()
    return found


def pick_map(chunk_rel_dir, maps):
    """Whichever loaded map this chunk sits closest to in the mirrored pak tree, or None.

    One map per run is the normal case and short-circuits. When an output holds several, the manifest and
    the chunk both live at their own package's path under their own stage root, so the length of the shared
    leading path is the only signal available - the same proximity rule pick_material_json() uses.
    """
    if not maps:
        return None
    if len(maps) == 1:
        return maps[0]
    chunk_parts = chunk_rel_dir.replace("\\", "/").lower().split("/")
    best, best_len = None, -1
    for entry in maps:
        parts = entry["rel"].split("/")
        shared = 0
        for a, b in zip(chunk_parts, parts):
            if a != b:
                break
            shared += 1
        if shared > best_len:
            best, best_len = entry, shared
    return best


def find_baked(tex_root, umap):
    """
    The course-wide baked terrain texture for this map, or None.

    Why it beats blending the layers: the layer textures are *detail* textures - a couple of metres of
    grass, sand or rock - and nothing in cooked data says what large-scale colour the artist painted over
    them. A blend therefore renders the terrain the *average* colour of its detail textures, which is
    exactly how Aberdeen came out sandy tan. The baked texture is one image covering the whole course, at
    the colour the game itself renders.

    The map's own name must appear in the file name, or a bare *_BaseTexture match would happily pick up
    some prop's baked texture and paint the course with it.
    """
    if not tex_root or not umap or not os.path.isdir(tex_root):
        return None
    stem = os.path.splitext(os.path.basename(umap))[0].lower()
    if len(stem) < 3:
        return None
    best = None
    for dirpath, _d, files in os.walk(tex_root):
        for f in files:
            if not f.lower().endswith(".png"):
                continue
            low = os.path.splitext(f)[0].lower()
            if stem not in low or not any(low.endswith(sfx) for sfx in BAKED_SUFFIXES):
                continue
            # Shortest name wins, same rule as the layer match: the plainest name is the main texture.
            if best is None or len(f) < len(os.path.basename(best)):
                best = os.path.join(dirpath, f)
    return best


def uv_bounds(mesh_obj, uv_name):
    """(umin, umax, vmin, vmax) of one UV layer, or None if it has no data."""
    layer = mesh_obj.data.uv_layers[uv_name]
    us = [d.uv[0] for d in layer.data]
    vs = [d.uv[1] for d in layer.data]
    if not us:
        return None
    return min(us), max(us), min(vs), max(vs)


def baked_mapping(bounds, extent, flip_v, report):
    """
    ((scale_u, scale_v), (loc_u, loc_v)) placing this chunk on the course-wide baked texture, or None.

    UV0 is the only channel that means the same thing in every chunk: CUE4Parse writes it as absolute
    landscape quad coordinates (vertX * scaleFactor + SectionBaseX), whereas UV1 is normalised against
    only the components that one chunk happened to be exported with. So the remap is landscape-wide, taken
    from the manifest's QuadExtent, and every chunk gets identical arithmetic - which is what makes their
    sampled colours line up into one continuous course instead of N unrelated squares.

    Two V conventions sit between a quad coordinate and a pixel, and getting either wrong yields a
    plausible-looking but wrong terrain, so neither is assumed:
      * glTF stores V top-down and Blender's importer rewrites it as 1-v. Whether that happened is
        *detected* rather than guessed: quad coordinates are large positive numbers, so a flipped V
        arrives strongly negative and the two cases cannot be mistaken for each other.
      * Blender samples images from the bottom-left where Unreal samples from the top-left, inverting the
        result once more. That one is arithmetic, not a guess.
    What genuinely is unknowable from the data is which way up the game stores the baked image - hence
    --baked-flip-v.
    """
    width = extent.get("Width") or 0
    height = extent.get("Height") or 0
    if width <= 0 or height <= 0:
        report.append("(QuadExtent has no usable size - baked texture skipped)")
        return None
    min_x = extent.get("MinX") or 0
    min_y = extent.get("MinY") or 0
    vmin, vmax = bounds[2], bounds[3]

    # Detect what the importer did to V, with a quad of slack for rounding.
    if (min_y - 1.0) <= vmin and vmax <= (min_y + height + 1.0):
        scale_v, loc_v = 1.0 / height, -min_y / height
    elif (min_y - 1.0) <= (1.0 - vmax) and (1.0 - vmin) <= (min_y + height + 1.0):
        report.append("V-flipped-on-import")
        scale_v, loc_v = -1.0 / height, (1.0 - min_y) / height
    else:
        report.append("(UV0 V range %.1f..%.1f falls outside QuadExtent %d..%d either way round - baked "
                      "texture skipped; these chunks and that manifest are probably from different runs)"
                      % (vmin, vmax, min_y, min_y + height))
        return None

    # Blender's image origin is bottom-left, Unreal's is top-left: invert once.
    scale_v, loc_v = -scale_v, 1.0 - loc_v
    if flip_v:
        scale_v, loc_v = -scale_v, 1.0 - loc_v
    return (1.0 / width, scale_v), (-min_x / width, loc_v)


def index_textures(tex_root):
    """basename (lowercased, no extension) -> full path. Same technique as blender_materialize.py."""
    by_name = {}
    for dirpath, _d, files in os.walk(tex_root):
        for f in files:
            if not f.lower().endswith((".png", ".tga", ".jpg")):
                continue
            by_name.setdefault(os.path.splitext(f)[0].lower(), os.path.join(dirpath, f))
    return by_name


def find_material_jsons(landscape_root):
    found = []
    for dirpath, _d, files in os.walk(landscape_root):
        for f in files:
            if f.lower().endswith(".json"):
                found.append(os.path.join(dirpath, f))
    return found


def pick_material_json(chunk_dir, jsons):
    """The material json's location has nothing to do with the chunk file's own folder (see the
    module docstring - it lives under the material's own package path). The best signal available is
    proximity: pick whichever json shares the longest common ancestor with the chunk."""
    if not jsons:
        return None
    if len(jsons) == 1:
        return jsons[0]
    best, best_len = None, -1
    for j in jsons:
        common = os.path.commonpath([chunk_dir, os.path.dirname(j)])
        if len(common) > best_len:
            best, best_len = j, len(common)
    return best


def resolve_ref(ref, by_name):
    """A "Textures" value is "<package path>.<export name>" - only the export name (after the last
    dot) survives into the exported filename, same rule blender_materialize.py's resolve() uses."""
    if not isinstance(ref, str):
        return None
    stem = ref.replace("\\", "/").rsplit("/", 1)[-1].split(".")[-1].lower()
    return by_name.get(stem)


def diffuse_base(key):
    """Textures whose key names albedo/diffuse are trusted as real base-color maps; anything else
    (RoughTexture, PM_Diffuse's sibling PM_Normals, topobg, ...) is left alone rather than guessed at -
    several of this material's parameter names describe what a human eventually painted with, not
    what channel the map actually is."""
    low = key.lower()
    idx = min((i for i in (low.find("albedo"), low.find("diffuse")) if i != -1), default=None)
    if idx is None:
        return None
    prefix = key[:idx].rstrip(" -_")
    return prefix or None


def tiling_for(key):
    low = key.lower()
    if "far" in low or "tiling" not in low:
        return None
    prefix = key[: low.find("tiling")].rstrip(" -_")
    return prefix or None


def load_material_data(json_path, tex_by_name):
    """Returns a list of {prefix, path, tiling} diffuse candidates from one material json."""
    with open(json_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    tiling_by_prefix = {}
    for key, value in ((data.get("Parameters") or {}).get("Scalars") or {}).items():
        prefix = tiling_for(key)
        if prefix is not None:
            tiling_by_prefix.setdefault(normalize(prefix), float(value))

    candidates = []
    for key, ref in (data.get("Textures") or {}).items():
        prefix = diffuse_base(key)
        if prefix is None:
            continue
        path = resolve_ref(ref, tex_by_name)
        if path is None:
            continue
        candidates.append({
            "prefix": prefix,
            "path": path,
            "tiling": tiling_by_prefix.get(normalize(prefix), 1.0),
        })
    return candidates


def match_layer(layer_name, candidates):
    """Best token-overlap candidate for one weightmap layer, or None. Ties broken by candidate order
    (i.e. whichever appeared first in the material json) so the result is at least deterministic."""
    base = re.sub(r"_layerinfo$", "", layer_name, flags=re.IGNORECASE)
    layer_tokens = tokens(base)
    if not layer_tokens:
        return None, set()
    best, best_score, best_shared = None, 0, set()
    for cand in candidates:
        shared = layer_tokens & tokens(cand["prefix"])
        if len(shared) > best_score:
            best, best_score, best_shared = cand, len(shared), shared
    return (best, best_shared) if best_score > 0 else (None, set())


def strip_unused_data(mesh_obj):
    """CUE4Parse's own Gltf.cs writer (SharpGLTF's VertexColorXTextureX vertex type) always emits 8 UV
    channels and a vertex-color channel per vertex regardless of how many the source mesh actually
    populates - confirmed on a real chunk: the landscape converter (MeshConverter.cs) only ever fills
    TEXCOORD_0 (world-position UV) and TEXCOORD_1 (weightmap UV), so channels 2-7 are dead padding
    duplicated from the others, and COLOR_0 is never written at all for landscapes (just an allocated,
    unfilled buffer). At ~4.1M vertices/chunk that dead weight alone measured ~215MB of a ~546MB chunk.
    build_material() below never reads vertex colors and only ever wires up the first two UV maps, so
    everything past that is pure waste to carry through Blender's import/export round-trip - strip it
    before export rather than after, since the .glb size otherwise doesn't shrink at all despite none
    of this data being used."""
    mesh = mesh_obj.data
    # Removing collection items via a pre-snapshotted Python list of objects (list(mesh.uv_layers)[2:])
    # corrupts Blender's underlying CustomData layer indices - found by testing: the exporter later
    # died with "UV map 'UVMap.007' not found" even though mesh.uv_layers no longer listed it, meaning
    # the RNA-level removal silently left the true layer 7 as an orphaned, unnamed CustomData entry
    # instead. Removing by name in reverse order (last first, re-looking up the collection each call)
    # is the safe pattern and was verified to export cleanly.
    extra_names = [uv.name for uv in mesh.uv_layers][2:]
    for name in reversed(extra_names):
        mesh.uv_layers.remove(mesh.uv_layers[name])
    for attr in list(mesh.color_attributes):
        mesh.color_attributes.remove(attr)


def bake_blend(mesh_obj, mat, uv_names, bake_size, report):
    """Flattens a multi-texture Mix blend into one baked image and rewires the material onto it.

    Confirmed by direct testing (not just suspected): Blender's glTF exporter has no representation
    for a procedural node blend of two Image Texture nodes via ShaderNodeMix - glTF's material model
    only knows a single baseColorTexture. Rather than erroring, the exporter silently grabs *some*
    Image Texture node reachable from Base Color and exports that alone as if it were the whole
    material - in the reproduced case it picked the weight-mask texture (the thing meant to control
    the blend, not appear in it), dropping both real diffuse textures and the blend entirely. Every
    "textured" chunk in the first real run was silently wrong for exactly this reason - matching
    layers correctly did not help, since the export step threw the result away regardless.

    Baking sidesteps this: render the node graph's already-correct Base Color output into one flat
    image (Cycles DIFFUSE bake, color pass only - no lighting/shadow baked in, this is not a lightmap),
    targeting the mesh's own weightmap UV (uv_names[1], already a real per-chunk 0-1 parameterization
    matching the weightmap PNGs' own resolution) so the baked image aligns with the geometry exactly
    like the live blend did. The rebuilt material is then a single Image Texture on that one UV set -
    exactly the shape confirmed above to export correctly, since it needs no glTF extension beyond
    what a plain baseColorTexture already provides.
    """
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 4
    scene.render.bake.use_pass_direct = False
    scene.render.bake.use_pass_indirect = False
    scene.render.bake.use_pass_color = True
    scene.cycles.bake_type = "DIFFUSE"

    # Bake samples whatever material is actually assigned to the mesh's material slots, not whichever
    # node_tree happens to be passed in here - build_material() only assigns `mat` to mesh_obj *after*
    # it returns, so without this the mesh was still wearing its original imported (flat, textureless)
    # material at bake time. That silently baked the wrong material - "FINISHED", no exception, but a
    # uniformly black result, same failure shape as the missing active_render flag above.
    mesh_obj.data.materials.clear()
    mesh_obj.data.materials.append(mat)

    mesh = mesh_obj.data
    # Both flags are needed - .active only affects the UV editor's current layer, but bake specifically
    # samples whichever layer has .active_render set. Missing this the first time around left the bake
    # writing to no UV space at all: it "succeeded" (FINISHED, no exception) but produced a uniformly
    # black image, since nothing told it where on the target image the mesh's surface actually lands.
    mesh.uv_layers.active = mesh.uv_layers[uv_names[1]]
    mesh.uv_layers[uv_names[1]].active_render = True

    nt = mat.node_tree
    bake_image = bpy.data.images.new(f"{mesh_obj.name}_baked", bake_size, bake_size, alpha=False)
    bake_node = nt.nodes.new("ShaderNodeTexImage")
    bake_node.image = bake_image
    for n in nt.nodes:
        n.select = False
    bake_node.select = True
    nt.nodes.active = bake_node

    for o in bpy.context.view_layer.objects:
        o.select_set(False)
    mesh_obj.select_set(True)
    bpy.context.view_layer.objects.active = mesh_obj

    try:
        bpy.ops.object.bake(type="DIFFUSE")
    except RuntimeError as exc:
        report.append(f"(bake failed: {exc} - keeping first layer only, no blend)")
        return False

    bake_image.pack()

    for n in list(nt.nodes):
        if n.type not in ("BSDF_PRINCIPLED", "OUTPUT_MATERIAL"):
            nt.nodes.remove(n)
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    uv1 = nt.nodes.new("ShaderNodeUVMap")
    uv1.uv_map = uv_names[1]
    final_tex = nt.nodes.new("ShaderNodeTexImage")
    final_tex.image = bake_image
    nt.links.new(uv1.outputs["UV"], final_tex.inputs["Vector"])
    nt.links.new(final_tex.outputs["Color"], bsdf.inputs["Base Color"])
    return True


def wire_normal(mat, weightmap_dir, uv_names, report):
    """The chunk's own NormalMap_DX.png on UV1, if the landscape stage wrote one.

    Unlike the base colour this needs no reconstruction and no guessing: the same pass that produced the
    chunk mesh produced this image, in that chunk's own UV1 space, so it is exact.
    """
    path = None
    for candidate in os.listdir(weightmap_dir) if os.path.isdir(weightmap_dir) else []:
        if candidate.lower() == "normalmap_dx.png":
            path = os.path.join(weightmap_dir, candidate)
            break
    if path is None or len(uv_names) < 2:
        return False

    nt = mat.node_tree
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    uv1 = nt.nodes.new("ShaderNodeUVMap")
    uv1.uv_map = uv_names[1]
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = bpy.data.images.load(path, check_existing=True)
    tex.image.colorspace_settings.name = "Non-Color"
    tex.extension = "EXTEND"
    nt.links.new(uv1.outputs["UV"], tex.inputs["Vector"])
    normal_map = nt.nodes.new("ShaderNodeNormalMap")
    normal_map.uv_map = uv_names[1]
    nt.links.new(tex.outputs["Color"], normal_map.inputs["Color"])
    nt.links.new(normal_map.outputs["Normal"], bsdf.inputs["Normal"])
    report.append("normal")
    return True


def wire_baked(mat, baked, extent, uv_names, mesh_obj, flip_v, report):
    """Base colour from the course-wide baked texture through a remapped UV0. True if it got wired."""
    if not baked or not extent or not uv_names:
        return False
    bounds = uv_bounds(mesh_obj, uv_names[0])
    if bounds is None:
        report.append("(UV0 has no data - baked texture skipped)")
        return False
    mapping = baked_mapping(bounds, extent, flip_v, report)
    if mapping is None:
        return False
    (scale_u, scale_v), (loc_u, loc_v) = mapping

    nt = mat.node_tree
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    uv0 = nt.nodes.new("ShaderNodeUVMap")
    uv0.uv_map = uv_names[0]
    remap = nt.nodes.new("ShaderNodeMapping")
    remap.vector_type = "POINT"
    remap.inputs["Scale"].default_value = (scale_u, scale_v, 1.0)
    remap.inputs["Location"].default_value = (loc_u, loc_v, 0.0)
    nt.links.new(uv0.outputs["UV"], remap.inputs["Vector"])

    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = bpy.data.images.load(baked, check_existing=True)
    tex.image.colorspace_settings.name = "sRGB"
    # EXTEND, not REPEAT: a chunk edge that lands a rounding error outside 0-1 should clamp to the border
    # pixel, not wrap round and paint the far side of the course onto it.
    tex.extension = "EXTEND"
    nt.links.new(remap.outputs["Vector"], tex.inputs["Vector"])
    nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])

    # The sampled window, logged because it is the one number that says whether the remap is right: every
    # chunk must land inside 0-1, and the N chunks together must tile the whole image without overlapping.
    u0, u1 = bounds[0] * scale_u + loc_u, bounds[1] * scale_u + loc_u
    v0, v1 = bounds[2] * scale_v + loc_v, bounds[3] * scale_v + loc_v
    report.append("baked=%s uv[%.3f..%.3f]x[%.3f..%.3f]%s"
                  % (os.path.basename(baked), min(u0, u1), max(u0, u1), min(v0, v1), max(v0, v1),
                     " V-FLIPPED" if flip_v else ""))
    if not (-0.01 <= min(u0, u1) and max(u0, u1) <= 1.01 and -0.01 <= min(v0, v1) and max(v0, v1) <= 1.01):
        report.append("(WARNING: that window is outside the image - the remap is wrong)")
    return True


def build_material(name, weightmap_dir, candidates, uv_scale, bake_size, report, uv_names, mesh_obj,
                   baked=None, extent=None, baked_flip_v=False, do_bake=True):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")

    # The baked course texture first: it is the real thing, where the layer blend below is a
    # reconstruction. It needs no bake either - it is already a single Image Texture, the one shape glTF
    # can carry - so on this path the export is exact rather than resampled.
    if wire_baked(mat, baked, extent, uv_names, mesh_obj, baked_flip_v, report):
        wire_normal(mat, weightmap_dir, uv_names, report)
        return mat, True

    weightmap_files = sorted(
        f for f in os.listdir(weightmap_dir)
        if f.lower().endswith(".png") and f.lower() not in NON_WEIGHTMAP_FILES
        and not f.lower().startswith("guid_")
    ) if os.path.isdir(weightmap_dir) else []

    resolved = []
    for f in weightmap_files:
        layer_name = os.path.splitext(f)[0]
        cand, shared = match_layer(layer_name, candidates)
        if cand is None:
            report.append(f"{layer_name}[no-match]")
            continue
        resolved.append((os.path.join(weightmap_dir, f), cand))
        report.append(f"{layer_name}[{'+'.join(sorted(shared))}->{cand['prefix']}]")

    if not resolved or not uv_names:
        if resolved and not uv_names:
            report.append("(mesh has no UV layers at all - blending skipped)")
        bsdf.inputs["Base Color"].default_value = (0.5, 0.5, 0.5, 1.0)
        return mat, False

    # Blending more than one layer needs the mesh's own second UV channel (TEXCOORD_1, the
    # weightmapUV CUE4Parse writes) - without it there is nothing to mask by, so fall back to just
    # the first resolved layer's diffuse with no blend, same as a single-candidate chunk.
    if len(uv_names) < 2 and len(resolved) > 1:
        report.append(f"(only {len(uv_names)} UV channel(s) on this mesh - blending skipped)")
        resolved = resolved[:1]

    uv0 = nt.nodes.new("ShaderNodeUVMap")
    uv0.uv_map = uv_names[0]
    uv1 = None
    if len(resolved) > 1:
        uv1 = nt.nodes.new("ShaderNodeUVMap")
        uv1.uv_map = uv_names[1]

    prev_color = None
    for wpath, cand in resolved:
        mapping = nt.nodes.new("ShaderNodeMapping")
        # Unverified assumption, see --uv-scale help: TEXCOORD_0 here is in landscape quads, not
        # metres, and the material's own Tiling scalars (e.g. 0.003) look tuned for a world-position
        # UV in centimetres - so scale quads -> cm by the engine's default 100 uu/quad first.
        scale = cand["tiling"] * 100.0 * uv_scale
        mapping.inputs["Scale"].default_value = (scale, scale, 1.0)
        nt.links.new(uv0.outputs["UV"], mapping.inputs["Vector"])

        diffuse_tex = nt.nodes.new("ShaderNodeTexImage")
        diffuse_tex.image = bpy.data.images.load(cand["path"], check_existing=True)
        diffuse_tex.image.colorspace_settings.name = "sRGB"
        diffuse_tex.extension = "REPEAT"
        nt.links.new(mapping.outputs["Vector"], diffuse_tex.inputs["Vector"])

        if prev_color is None:
            prev_color = diffuse_tex.outputs["Color"]
            continue

        weight_tex = nt.nodes.new("ShaderNodeTexImage")
        weight_tex.image = bpy.data.images.load(wpath, check_existing=True)
        weight_tex.image.colorspace_settings.name = "Non-Color"
        weight_tex.extension = "CLIP"
        nt.links.new(uv1.outputs["UV"], weight_tex.inputs["Vector"])

        # ShaderNodeMixRGB was replaced by the generic ShaderNodeMix in Blender 4.x; this targets 4.5.
        mix = nt.nodes.new("ShaderNodeMix")
        mix.data_type = "RGBA"
        nt.links.new(weight_tex.outputs["Color"], mix.inputs["Factor"])
        nt.links.new(prev_color, mix.inputs["A"])
        nt.links.new(diffuse_tex.outputs["Color"], mix.inputs["B"])
        prev_color = mix.outputs["Result"]

    nt.links.new(prev_color, bsdf.inputs["Base Color"])

    if len(resolved) > 1 and do_bake:
        bake_blend(mesh_obj, mat, uv_names, bake_size, report)

    # After the bake, which strips every node but the BSDF and the output.
    wire_normal(mat, weightmap_dir, uv_names, report)
    return mat, True


def main():
    args = parse_args()
    if not addon_utils.enable("io_scene_gltf2", default_set=False, persistent=False):
        raise RuntimeError("could not enable io_scene_gltf2")

    landscape_root = os.path.abspath(args.landscape_root)
    out_root = os.path.abspath(args.out)
    tex_by_name = index_textures(os.path.abspath(args.tex_root))
    print(f"indexed {len(tex_by_name)} texture(s) under {args.tex_root}")

    jsons = find_material_jsons(landscape_root)
    print(f"found {len(jsons)} material json(s) under {args.landscape_root}")

    manifests = [(os.path.abspath(args.manifest), "")] if args.manifest \
        else find_manifests(os.path.abspath(args.level_root) if args.level_root else None)
    maps = []
    for path, rel in manifests:
        umap, extent = read_manifest(path)
        baked = None if args.no_baked else (args.baked or find_baked(os.path.abspath(args.tex_root), umap))
        if baked and not extent:
            print(f"{os.path.basename(path)}: found {os.path.basename(baked)}, but this manifest carries "
                  f"no QuadExtent so it cannot be placed - falling back to the layer blend. Re-run the "
                  f"Level stage with a build that records QuadExtent.")
            baked = None
        maps.append({"path": path, "rel": rel, "umap": umap, "extent": extent, "baked": baked})
        print(f"map {umap or os.path.basename(path)}: "
              + (f"baked {os.path.basename(baked)}, quads {extent}" if baked
                 else "no baked terrain texture - layer blend"))
    if not maps:
        print("no .level.json found (pass --manifest or --level-root) - every chunk falls back to the "
              "layer blend, which is the single biggest thing affecting how the course looks.")
    print()

    targets = []
    for dirpath, _d, files in os.walk(landscape_root):
        for f in files:
            if not f.lower().endswith(".glb"):
                continue
            full = os.path.join(dirpath, f)
            rel = os.path.relpath(full, landscape_root)
            if args.filter and not any(k.lower() in rel.lower() for k in args.filter):
                continue
            targets.append((full, rel))
    targets.sort(key=lambda t: t[1].lower())
    print(f"{len(targets)} chunk(s) to materialize")
    print()

    started = time.time()
    ok = textured = failed = from_baked = 0
    json_cache = {}

    for full, rel in targets:
        chunk_dir = os.path.dirname(full)
        chunk_map = pick_map(os.path.dirname(rel), maps)
        try:
            jpath = pick_material_json(chunk_dir, jsons)
            candidates = []
            if jpath is not None:
                if jpath not in json_cache:
                    json_cache[jpath] = load_material_data(jpath, tex_by_name)
                candidates = json_cache[jpath]

            bpy.ops.wm.read_factory_settings(use_empty=True)
            bpy.ops.import_scene.gltf(filepath=full)
            mesh_obj = next((o for o in bpy.context.scene.objects if o.type == "MESH"), None)
            if mesh_obj is None:
                raise RuntimeError("no mesh object after import")

            weightmap_dir = os.path.splitext(full)[0]
            strip_unused_data(mesh_obj)
            uv_names = [uv.name for uv in mesh_obj.data.uv_layers]
            report = []
            mat, has_textures = build_material(
                os.path.splitext(os.path.basename(full))[0], weightmap_dir, candidates,
                args.uv_scale, args.bake_size, report, uv_names, mesh_obj,
                baked=chunk_map["baked"] if chunk_map else None,
                extent=chunk_map["extent"] if chunk_map else None,
                baked_flip_v=args.baked_flip_v, do_bake=not args.no_bake)
            mesh_obj.data.materials.clear()
            mesh_obj.data.materials.append(mat)
            if has_textures:
                textured += 1
            if any(r.startswith("baked=") for r in report):
                from_baked += 1

            dest = os.path.join(out_root, os.path.splitext(rel)[0] + ".glb")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            bpy.ops.export_scene.gltf(filepath=dest, export_format="GLB", use_selection=False)

            ok += 1
            print(f"[ ok ] {rel}  (json: {os.path.relpath(jpath, landscape_root) if jpath else 'none'})")
            print(f"       {'  '.join(report) if report else '(no weightmaps found)'}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"[fail] {rel}")
            print(f"       {type(exc).__name__}: {exc}")

    print()
    print(f"materialized {ok} ({from_baked} from the course-wide baked texture, "
          f"{textured - from_baked} from a layer blend, {ok - textured} flat grey), "
          f"failed {failed} in {time.time() - started:.1f}s")
    if ok and not from_baked and any(m["baked"] for m in maps):
        print("  a baked texture was found but no chunk used it - see the per-chunk lines above for why")
    return 0


if __name__ == "__main__":
    sys.exit(main())
