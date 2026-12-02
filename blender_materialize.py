"""
Re-link materials on extracted .glb meshes and re-export them with textures, using Blender.

CUE4Parse writes each mesh's material *names* into the glTF but binds no images - an extracted
`SM_Palm.glb` arrives with a slot called `MI_PalmTree` and nothing in it. The pixels are all present in
the `--types texture` output; only the wiring is missing. This script reconnects them and writes new
.glb (and optionally .fbx) files that carry their textures with them.

This is the DCC path, and it is a sibling of unreal_import_level.py, not a replacement: use it when the
course has to leave Unreal - handed to an artist, opened in Blender, rendered elsewhere. For getting the
course into Unreal, unreal_import_level.py is the better route, because it builds real editable Material
assets instead of the material instances glTF import fabricates from a .glb's embedded textures.

Which textures a material gets is decided by unreal_import_level.py's own resolution, imported from it
rather than reimplemented here. That is deliberate: this file used to carry its own copy, and the copy
never learned the one thing that mattered - that most of this game's material *instances* list only a
normal map in their sidecar, and the base colour has to be recovered from the normal's file name (see
diffuse_beside_normal there). Two copies of a heuristic means the bug gets fixed in one of them.

Blender is not needed to decide any of that; it is needed only to open the .glb, wire the nodes and
write it back out.

Run it as:
    blender --background --factory-startup --python blender_materialize.py -- \
        --mesh-root <out_gui>/meshes --tex-root <out_gui>/textures --out <dir> \
        [--formats glb,fbx] [--filter SM_Palm]

--mesh-root and --tex-root are a GolfzonExport output's meshes/ and textures/ folders. Material sidecars
are found anywhere under --mesh-root, which is why it is the whole tree rather than one folder: a
sidecar sits at its material's package path, not next to the mesh using it.
"""

import argparse
import os
import sys
import time
import types

import addon_utils
import bpy

# unreal_import_level.py is the single source of truth for "which texture belongs in which channel". It
# is written for the editor and imports `unreal` at the top, so a stub goes in first - nothing reached
# from here touches it, since the functions used below are plain os/json code. Importing it also runs
# nothing: its main() is guarded by __name__ == "__main__".
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.modules.setdefault("unreal", types.ModuleType("unreal"))
try:
    import unreal_import_level as resolver
except ImportError as exc:  # noqa: BLE001
    sys.exit(f"unreal_import_level.py must sit next to this script (import failed: {exc})")


def parse_args():
    argv = sys.argv
    argv = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(prog="blender_materialize.py")
    p.add_argument("--mesh-root", required=True, help="a GolfzonExport output's meshes/ folder")
    p.add_argument("--tex-root", required=True, help="a GolfzonExport output's textures/ folder")
    p.add_argument("--out", required=True, help="destination root; relative paths are mirrored")
    p.add_argument("--formats", default="glb", help="comma-separated: glb, fbx")
    p.add_argument("--filter", action="append", default=[],
                   help="only process meshes whose path contains this, repeatable")
    p.add_argument("--limit", type=int, default=0, help="stop after this many meshes (for a quick look)")
    p.add_argument("--vertex-color", choices=("drop", "keep"), default="drop",
                   help="what to do with the mesh's COLOR_0 channel. drop (default) removes it, because "
                        "glTF multiplies it into base colour and UE bakes non-colour data there - a mesh "
                        "with black vertex colours renders black however it is textured. keep leaves it")
    p.add_argument("--alpha", choices=("auto", "always", "never"), default="auto",
                   help="when to connect the diffuse's alpha channel. auto (default) links it only for "
                        "cut-out-looking names - foliage, fences, decals - because this game keeps gloss "
                        "in the alpha of ordinary textures, and linking that renders solid walls "
                        "transparent. 'never' if anything still looks see-through, 'always' to restore "
                        "the old behaviour")
    p.add_argument("--keep-metallic", action="store_true",
                   help="keep each material's imported Metallic value instead of forcing it to 0. The "
                        "value is not a measurement: CUE4Parse writes an empty pbrMetallicRoughness block "
                        "for any material it could not resolve, and glTF reads that as metallicFactor 1, "
                        "which hides the texture behind a mirror (and renders black with nothing to "
                        "reflect). See wire(). Pass this only for genuinely metal meshes")
    args = p.parse_args(argv)
    args.format_list = [f.strip().lower() for f in args.formats.split(",") if f.strip()]
    return args


# Names whose alpha channel is a cut-out shape rather than data. Everything else keeps its alpha
# unconnected, however many channels the file has.
CUTOUT_NAME_HINTS = ("leaf", "leaves", "tree", "plant", "grass", "foliage", "branch", "bush", "fern",
                     "ivy", "flower", "weed", "net", "fence", "wire", "chain", "rail", "decal", "card",
                     "billboard", "cloth", "flag", "banner", "hair", "moss")


def png_has_alpha(path):
    """
    True when a .png really carries an alpha channel, read from its IHDR colour-type byte.

    Reading 26 bytes instead of decoding the image: this runs per material over hundreds of meshes, and
    the only question is whether the channel exists at all.
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(26)
    except OSError:
        return False
    if len(head) < 26 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return False
    # 4 = greyscale+alpha, 6 = RGBA. 0/2/3 have no alpha channel.
    return head[25] in (4, 6)


def wants_alpha(mode, material_name, diffuse):
    """
    Whether to connect the diffuse's alpha to the BSDF.

    Connecting it unconditionally is what turned this game's clubhouse walls black: the wall's base
    colour is RGBA, but its alpha holds gloss rather than a cut-out shape, so linking it made the walls
    transparent and what showed through was the unlit inside of the roof - a black slab with the wall's
    exact silhouette. Foliage genuinely needs the link (palm fronds render as solid cards without it), so
    the default is to link it only where the name says cut-out and the file actually has the channel.
    """
    if mode == "never" or not diffuse:
        return False
    if diffuse.lower().endswith(".png") and not png_has_alpha(diffuse):
        return False
    if mode == "always":
        return True
    haystack = f"{material_name} {os.path.basename(diffuse)}".lower()
    return any(hint in haystack for hint in CUTOUT_NAME_HINTS)


def drop_vertex_colours():
    """
    Removes every colour attribute from the imported meshes, returning how many were dropped.

    UE meshes routinely bake data into the vertex colour channel - ambient occlusion, wind weights,
    blend masks - and CUE4Parse carries it through into the .glb as COLOR_0. glTF's own spec says
    COLOR_0 MULTIPLIES base colour, so a viewer that honours it renders a wall whose vertex colours are
    black as black, whatever texture is bound. That is invisible in Unreal, where vertex colour does
    nothing unless a material samples it, which is why a mesh can look right there and dead black here.

    Dropping it is right for re-texturing: nothing downstream reads those channels, and keeping them
    means the base colour is multiplied by data that was never meant to be a colour. --vertex-color keep
    restores them for anyone who does want the raw channel.
    """
    dropped = 0
    for obj in bpy.data.objects:
        mesh = getattr(obj, "data", None)
        # 4.x spells this color_attributes; 3.x had vertex_colors. Both are removed the same way.
        for collection_name in ("color_attributes", "vertex_colors"):
            collection = getattr(mesh, collection_name, None)
            if not collection:
                continue
            while len(collection):
                collection.remove(collection[0])
                dropped += 1
    return dropped


def mat_is_metallic(mat, threshold=0.5):
    """True if this imported material would render as metal, so the fix can be counted and reported."""
    if not mat.use_nodes or mat.node_tree is None:
        return False
    bsdf = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None or "Metallic" not in bsdf.inputs:
        return False
    socket = bsdf.inputs["Metallic"]
    # A linked Metallic came from a real texture and is left to whatever wire() decides, not judged here.
    return not socket.is_linked and socket.default_value > threshold


# Side of the generated solid-colour swatch. Any power of two works; 4 rather than 1 only because a
# 1x1 image is the kind of edge case importers occasionally special-case, and 64 bytes is free.
SWATCH_SIZE = 4

# Used when nothing at all was found, in linear space (~0.74 sRGB). Explicitly neutral, because "no
# texture" and "black paint" are otherwise indistinguishable, and CUE4Parse writes a dark base-colour
# factor for materials it could not resolve.
NEUTRAL_GREY = (0.5, 0.5, 0.5)


def solid_colour_image(name, colour):
    """
    A tiny opaque image of one flat colour, or None if Blender would not make one.

    Why a texture instead of just setting the Base Color socket: measured on the real export, Blender's
    glTF exporter does NOT write an unlinked Base Color default_value into baseColorFactor. Setting the
    socket to M_Ocean_Cheaper's dark teal produced `"baseColorFactor": [1, 1, 1, 0.6]` - the alpha it took,
    the RGB it replaced with glTF's own default, so the water rendered white. A *linked* image texture does
    export, reliably: it is the same path the 181 textured materials on this course already take. So the
    colour is baked into a 4x4 swatch and linked, which needs no assumption about exporter internals.

    `image.pixels` is always scene-linear in Blender, and the sidecar's floats are UE FLinearColor, so the
    values go in unconverted; the sRGB tag describes how the file gets encoded on the way out, not what
    these numbers are.
    """
    try:
        image = bpy.data.images.new(f"{name}_BaseColor", SWATCH_SIZE, SWATCH_SIZE, alpha=False)
        image.colorspace_settings.name = "sRGB"
        image.pixels = [colour[0], colour[1], colour[2], 1.0] * (SWATCH_SIZE * SWATCH_SIZE)
        # Generated images have no file on disk; packing is what lets the exporter embed the bytes.
        image.pack()
        return image
    except Exception:  # noqa: BLE001
        return None


def wire(mat, diffuse, normal, use_alpha, keep_metallic=False, constants=None):
    """Binds base colour and normal onto the material's Principled BSDF.

    Also forces Metallic to 0 unless told otherwise, which is not cosmetic tuning - it is undoing a bad
    default. Confirmed by reading the exported files: CUE4Parse writes `"pbrMetallicRoughness": {}` for a
    material it could not resolve, because a UE material has no glTF-style metallic scalar to copy from. An
    empty block means glTF's own defaults, and glTF's default metallicFactor is **1.0** - so every
    unresolved material arrives as fully metallic white. That is the worst available guess:

      * metal has no diffuse response, so any texture bound to Base Color below becomes invisible - the
        mesh renders as a mirror of its surroundings instead (this is what made SM_Water_Plane a blown-out
        white sheet, and it made the mid-grey fallback further down a no-op),
      * with nothing bright around it - indoors, or in Unreal before reflection captures are built - a
        mirror renders BLACK, which is indistinguishable from a broken export.

    Course geometry is buildings, terrain, foliage and props; essentially none of it is metal. Zero is both
    the safer default and the more honest one, since the 1.0 was never a measurement. --keep-metallic
    restores the file's own value for the rare mesh that really is chrome.
    """
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        out = next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"), None) or \
            nt.nodes.new("ShaderNodeOutputMaterial")
        nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

    if not keep_metallic and "Metallic" in bsdf.inputs:
        bsdf.inputs["Metallic"].default_value = 0.0

    if diffuse:
        t = nt.nodes.new("ShaderNodeTexImage")
        t.image = bpy.data.images.load(diffuse, check_existing=True)
        t.image.colorspace_settings.name = "sRGB"
        nt.links.new(t.outputs["Color"], bsdf.inputs["Base Color"])
        # Foliage cut-outs live in the diffuse alpha; without this palm fronds render as solid cards.
        # See wants_alpha for why this is not done for everything that has an alpha channel.
        if use_alpha and "Alpha" in bsdf.inputs:
            nt.links.new(t.outputs["Alpha"], bsdf.inputs["Alpha"])
            # Blender 4.2 replaced the old blend_method enum ('CLIP' among them) with a smaller set plus
            # a separate render_method, so this raises on newer builds. The alpha link above is the part
            # that matters; the blend mode is a viewport nicety and must not take the mesh down with it.
            try:
                mat.blend_method = "CLIP"
            except (TypeError, AttributeError):
                pass
    else:
        # No texture. Two possibilities, and they deserve different answers:
        #
        #   * the sidecar recorded the colour as a PARAMETER - which is how this game paints water, glass
        #     and anything else whose look is a runtime shader rather than a painted map. That is real
        #     data, so use it (see material_constants: the floats are linear, which is what this socket
        #     wants).
        #   * nothing was found at all -> mid grey, explicitly, because "no texture" and "black paint" are
        #     otherwise indistinguishable. CUE4Parse writes a dark base-colour factor into the .glb for
        #     materials it could not resolve, and leaving that renders an untextured wall as a black slab,
        #     which reads as a broken export rather than as one missing channel.
        colour = (constants or {}).get("colour") or NEUTRAL_GREY
        if "Base Color" in bsdf.inputs:
            # Set as well as swatched, so the material reads correctly for anyone opening it in Blender
            # itself - the swatch exists for the exporter's benefit, not Blender's.
            bsdf.inputs["Base Color"].default_value = (colour[0], colour[1], colour[2], 1.0)
        # Swatched whether the colour is real data or the neutral fallback: both are equally lost if the
        # exporter replaces them with white, and a course full of white slabs is exactly as unhelpful as a
        # course full of black ones.
        swatch = solid_colour_image(mat.name, colour)
        if swatch is not None:
            t = nt.nodes.new("ShaderNodeTexImage")
            t.image = swatch
            nt.links.new(t.outputs["Color"], bsdf.inputs["Base Color"])

    # Translucency, also from the sidecar rather than guessed: a material flagged IsTranslucent with an
    # Opacity scalar is one the game draws see-through, and forcing it opaque is as wrong as the reverse.
    # Only applied when no cut-out alpha was linked above, which owns the socket if present.
    if constants and constants.get("translucent") and not use_alpha and "Alpha" in bsdf.inputs:
        opacity = constants.get("opacity")
        if opacity is not None:
            bsdf.inputs["Alpha"].default_value = max(0.0, min(1.0, opacity))
            try:
                mat.blend_method = "BLEND"
            except (TypeError, AttributeError):
                pass

    if normal:
        t = nt.nodes.new("ShaderNodeTexImage")
        t.image = bpy.data.images.load(normal, check_existing=True)
        # Non-Color, not sRGB: a normal map run through the sRGB curve gives subtly wrong lighting
        # everywhere rather than an obvious failure.
        t.image.colorspace_settings.name = "Non-Color"
        nm = nt.nodes.new("ShaderNodeNormalMap")
        nt.links.new(t.outputs["Color"], nm.inputs["Color"])
        nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])


def main():
    args = parse_args()
    for mod in ("io_scene_gltf2", "io_scene_fbx"):
        addon_utils.enable(mod, default_set=False, persistent=False)

    mesh_root = os.path.abspath(args.mesh_root)
    tex_root = os.path.abspath(args.tex_root)
    out_root = os.path.abspath(args.out)

    # Same two indexes the Unreal importer builds, in the same order of preference: textures beside the
    # mesh win, then the texture stage's own output fills the gaps.
    material_index = resolver.index_files(mesh_root, {".json"})
    texture_index = resolver.index_files(mesh_root, {".png", ".tga", ".jpg"})
    if os.path.isdir(tex_root):
        for stem, path in resolver.index_files(tex_root, {".png", ".tga", ".jpg"}).items():
            texture_index.setdefault(stem, path)
    print(f"resolution from unreal_import_level.py v{resolver.SCRIPT_VERSION}")
    print(f"indexed {len(material_index)} material sidecar(s) and {len(texture_index)} texture(s)")

    targets = []
    for dirpath, _dirs, files in os.walk(mesh_root):
        for name in files:
            if not name.lower().endswith(".glb"):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, mesh_root)
            if args.filter and not any(k.lower() in rel.lower() for k in args.filter):
                continue
            targets.append((full, rel))
    targets.sort(key=lambda t: t[1].lower())
    if args.limit:
        targets = targets[: args.limit]
    print(f"{len(targets)} mesh(es) to materialize")
    print()

    started = time.time()
    ok = failed = demetalled = from_parameter = 0
    tally = {}

    for full, rel in targets:
        try:
            bpy.ops.wm.read_factory_settings(use_empty=True)
            bpy.ops.import_scene.gltf(filepath=full)
            notes = []
            dropped = drop_vertex_colours() if args.vertex_color == "drop" else 0
            for mat in [m for m in bpy.data.materials if m.users]:
                # The slot name IS the material name here, the same string the Unreal importer matches
                # sidecars against - glTF carries it through from CUE4Parse unchanged.
                base, normal, how = resolver.material_textures(
                    mat.name, material_index, texture_index, os.path.dirname(full),
                    lambda message: print(f"       {message.strip()}"))
                use_alpha = wants_alpha(args.alpha, mat.name, base)
                was_metal = mat_is_metallic(mat)
                # Only read when there is no texture to bind - it is a second open() per material, and a
                # material with a real albedo has no use for a flat colour parameter.
                constants = resolver.material_constants(mat.name, material_index) if base is None else None
                wire(mat, base, normal, use_alpha, keep_metallic=args.keep_metallic,
                     constants=constants)
                tally[how] = tally.get(how, 0) + 1
                if was_metal and not args.keep_metallic:
                    demetalled += 1
                bits = [b for b, v in (("diffuse", base), ("normal", normal),
                                       ("alpha", use_alpha)) if v]
                # "metal-fixed" is worth saying per material: it is the difference between a mesh that
                # shows its texture and one that renders as a mirror or a black slab.
                if was_metal:
                    bits.append("kept-metallic" if args.keep_metallic else "metal-fixed")
                if constants and constants.get("colour"):
                    bits.append("param-colour")
                    from_parameter += 1
                if constants and constants.get("translucent") and not use_alpha \
                        and constants.get("opacity") is not None:
                    bits.append(f"translucent@{constants['opacity']:g}")
                notes.append(f"{mat.name}[{how}:{'+'.join(bits) or '-'}]")

            dest = os.path.join(out_root, os.path.splitext(rel)[0])
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            written = []
            for fmt in args.format_list:
                if fmt == "glb":
                    bpy.ops.export_scene.gltf(filepath=dest + ".glb", export_format="GLB",
                                              use_selection=False)
                elif fmt == "fbx":
                    bpy.ops.export_scene.fbx(filepath=dest + ".fbx", use_selection=False,
                                             object_types={"ARMATURE", "MESH"}, add_leaf_bones=False,
                                             bake_anim=False, path_mode="COPY",
                                             embed_textures=False, axis_forward="-Z", axis_up="Y")
                written.append(f"{fmt}={os.path.getsize(dest + '.' + fmt):,}B")
            ok += 1
            print(f"[ ok ] {rel}")
            print(f"       {'  '.join(notes)}"
                  + (f"  (dropped {dropped} vertex-colour layer(s))" if dropped else ""))
            print(f"       {'  '.join(written)}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"[fail] {rel}")
            print(f"       {type(exc).__name__}: {exc}")

    print()
    # Read this line, not the mesh count. 'sidecar' means the game told us which texture to use;
    # 'sidecar-normal-only' means only a normal was listed and no base colour could be recovered, so
    # that slot is white with bumps; 'folder' is a filename guess; 'none' is untextured.
    print("material sources: " + ", ".join(f"{k}={v}" for k, v in sorted(tally.items())))
    if from_parameter:
        print(f"{from_parameter} material(s) had no base-colour texture and were coloured from the "
              f"sidecar's own colour parameter instead - that is recorded data, not a guess")
    if demetalled:
        print(f"metallic forced to 0 on {demetalled} material(s) that arrived fully metallic - those would "
              f"otherwise render as mirrors, or black with nothing to reflect (see wire())")
    print(f"materialized {ok}, failed {failed} in {time.time() - started:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
