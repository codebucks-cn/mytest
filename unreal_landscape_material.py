"""
Builds the landscape material the course needs BEFORE the heightmap can be imported.

    py "<path>/unreal_landscape_material.py" --info "<...>/landscape_info.json"          (dry run)
    py "<path>/unreal_landscape_material.py" --info "<...>/landscape_info.json" --commit

Run from the Unreal Editor's Python console.

Why this has to come first. Unreal's Landscape import dialog does not let you type layer names: it lists
one weightmap slot per layer it finds in the *material* you assign, and nothing else. Import a heightmap
with no material and the exported weightmaps have nowhere to go - the landscape arrives unpainted, every
grass type has an empty mask, and the only fix is to delete the landscape and import again. So the
material, with the layer names spelled exactly as the exported weightmap files spell them, is step one.

What it builds:

  * a Landscape Layer Blend node with one entry per exported layer, each a flat colour. Flat colours on
    purpose - this half of the material exists to carry layer names and grass, not to look like grass,
    and a legible per-layer colour is worth more than a wrong texture while checking that the weightmaps
    landed where they should.
  * with --base-texture, the course-wide baked terrain texture (T_<map>_BaseTexture, written by the
    texture stage) sampled across the whole landscape and wired to Base Color in place of that blend.
    This is the game's own terrain colour - the same image the chunk meshes already get - so a landscape
    built against this material looks like the course instead of a set of flat layer swatches. The blend
    stays in the graph behind it, because Unreal collects a material's landscape layer names by walking
    the nodes its outputs actually reference: disconnect the blend and the import dialog's layer rows
    disappear with it.
  * a Landscape Grass Output node with one entry per grass type found, each fed by a Landscape Layer
    Sample of the matching layer. This is the node that actually grows grass, and the reason the whole
    landscape detour exists: grass generates from a Landscape's weightmaps and cannot be driven by the
    static-mesh chunks the course currently uses as ground.

The layer names come from the exporter's own landscape_info.json, not from guesswork: a Layer Sample
matches by name, and a mismatch wires up perfectly while generating nothing.
"""

import argparse
import json
import os
import sys

try:
    import unreal
except ImportError:
    sys.exit("run this inside the Unreal Editor's Python environment")

SCRIPT_VERSION = "2026-08-26.1"

# Not landscape layers, though they arrive in the same folder from the same exporter stage: one is a
# normal map the exporter writes for shading, the other a data mask the game uses for its own purposes.
# Feeding either to a Layer Blend would create a layer nothing paints. Anything named heightmap* is
# excluded too - older exports listed the heightmap preview as a weightmap, and a landscape_info.json
# written by one of those is still on disk on the client.
NOT_LAYERS = ("NormalMap_DX", "DataLayer")
NOT_LAYER_PREFIXES = ("heightmap",)

# Distinct enough to tell apart at a glance when checking that a weightmap landed on the right layer.
LAYER_COLOURS = {
    "FAIRWAY": (0.15, 0.45, 0.10),
    "LIGHTROUGH": (0.25, 0.50, 0.15),
    "HEAVYROUGH": (0.18, 0.32, 0.10),
    "GREEN": (0.20, 0.60, 0.18),
    "FAIRWAYBUNKER": (0.85, 0.78, 0.55),
    "GREENBUNKER": (0.90, 0.84, 0.62),
    "MUD": (0.35, 0.26, 0.18),
    "BASE": (0.30, 0.35, 0.22),
    "TEMP01": (0.50, 0.50, 0.50),
}
DEFAULT_COLOUR = (0.40, 0.40, 0.40)


def layer_names(info):
    """The landscape's layer names, as the exported weightmap files spell them."""
    names = []
    for entry in info.get("Weightmaps") or []:
        stem = entry[:-4] if entry.lower().endswith(".png") else entry
        if stem in NOT_LAYERS or stem.lower().startswith(NOT_LAYER_PREFIXES):
            continue
        # The exporter names these <LAYER>_LayerInfo.png, and this game is inconsistent about the case
        # of that suffix (FAIRWAY_layerInfo, TEMP01_LayerInfo), so the split is case-insensitive.
        lower = stem.lower()
        if lower.endswith("_layerinfo"):
            stem = stem[: -len("_layerinfo")]
        if stem and stem not in names:
            names.append(stem)
    return names


def data_field(data, *names):
    """The first of `names` this build's FAssetData actually exposes, as a string."""
    for name in names:
        try:
            value = data.get_editor_property(name)
        except Exception:
            continue
        if value is None:
            continue
        # UE 5.1+ returns a TopLevelAssetPath for the class; older builds a plain FName.
        inner = getattr(value, "asset_name", None)
        return str(inner if inner is not None else value)
    return ""


def all_game_assets(log):
    """
    Every asset under /Game as registry entries - no loading, no class lookup.

    Deliberately not get_assets_by_class: that call takes an FName on older builds and a
    TopLevelAssetPath on newer ones, and when the argument shape is wrong it does not return the wrong
    answer, it raises - which a defensive wrapper turns into "nothing found". That is a false negative
    dressed as a finding, and it is what this script reported on the client while the assets existed.
    Listing a path and reading each entry's class name as a string cannot fail that way.
    """
    registry = unreal.AssetRegistryHelpers.get_asset_registry()
    for attempt in (lambda: registry.get_assets_by_path("/Game", True),
                    lambda: registry.get_assets_by_path("/Game", recursive=True)):
        try:
            data = attempt()
        except Exception as error:
            log(f"           registry query failed: {error}")
            continue
        if data is not None:
            return list(data)
    return []


def grass_paths(hint, log):
    """
    Every LandscapeGrassType asset in the project, preferring those under `hint`.

    When there are none, this reports what IS there instead of stopping at the absence: whether the
    folder exists, what classes live in it, and whether anything is named LGT_* under another class.
    Those three answers separate the causes that matter - wrong project open, assets never created,
    assets created somewhere else - and none of them is visible from "0 found".
    """
    assets = all_game_assets(log)
    if not assets:
        log("           the asset registry returned nothing under /Game at all - if this project really "
            "is empty, the grass assets were created in a different project")
        return []

    found, named, folder_classes = [], [], {}
    root = hint.rstrip("/")
    for data in assets:
        package = data_field(data, "package_name")
        class_name = data_field(data, "asset_class_path", "asset_class")
        name = data_field(data, "asset_name")
        if class_name == "LandscapeGrassType":
            found.append(package)
        elif name.upper().startswith("LGT_"):
            named.append(f"{name} [{class_name or '?'}] {package}")
        if package.startswith(root + "/"):
            folder_classes[class_name] = folder_classes.get(class_name, 0) + 1

    if found:
        preferred = sorted(p for p in found if p.startswith(root + "/"))
        if preferred:
            return preferred
        log(f"           none are under {hint} - using all {len(found)} found elsewhere in the project")
        return sorted(found)

    log(f"           no LandscapeGrassType among the {len(assets)} asset(s) under /Game")
    if folder_classes:
        summary = ", ".join(f"{count} {name or '?'}" for name, count in sorted(folder_classes.items()))
        log(f"           {hint} holds: {summary}")
    else:
        log(f"           {hint} holds nothing - that path is empty or does not exist in this project")
    for entry in named[:10]:
        log(f"           named like a grass type but is not one: {entry}")
    return []


def grass_assets(hint, log=print):
    """LandscapeGrassType assets keyed by the layer name they were built for."""
    found = {}
    for path in grass_paths(hint, log):
        asset = unreal.EditorAssetLibrary.load_asset(path)
        if asset is None:
            continue
        name = asset.get_name()
        # unreal_grass_setup.py names them LGT_<LAYER>; anything else is keyed by its whole name so a
        # renamed asset still gets a chance to match a layer rather than being silently dropped.
        key = name[4:] if name.upper().startswith("LGT_") else name
        found[key.upper()] = asset
    return found


def colour_for(name):
    return LAYER_COLOURS.get(name.upper(), DEFAULT_COLOUR)


def make_layer_blend(material, names, editing):
    """A Layer Blend node with one flat-colour entry per layer, wired to Base Color."""
    blend = editing.create_material_expression(material, unreal.MaterialExpressionLandscapeLayerBlend,
                                               -400, 0)
    entries = []
    for name in names:
        entry = unreal.LayerBlendInput()
        entry.set_editor_property("layer_name", name)
        red, green, blue = colour_for(name)
        # LB_WeightBlend is what a painted weightmap drives; the height-blend variants need a height
        # input this material does not have and would blend on nothing.
        entry.set_editor_property("blend_type", unreal.LandscapeLayerBlendType.LB_WEIGHT_BLEND)
        entry.set_editor_property("const_layer_input", unreal.Vector(red, green, blue))
        entries.append(entry)
    blend.set_editor_property("layers", entries)
    return blend


def make_base_fallback(material, blend, names, editing, log):
    """
    Wire the blend to Base Color through a fallback, so a vertex no layer paints is not black.

    Returns the expression left driving Base Color, so --base-texture can put itself in front of it.

    A Layer Blend in weight-blend mode divides by the total weight, so where every layer weighs nothing it
    outputs zero - pure black. That is not a hypothetical: the pushed weightmaps leave cart paths and the
    rims of bunkers unpainted, and they rendered as black bands through the middle of a green course.

        total = clamp(sum of every layer's weight, 0, 1)
        colour = lerp(BASE's colour, blend, total)

    So a fully painted vertex is unchanged, a bare one takes the base ground colour, and a partly painted
    one fades between the two rather than towards black. Degrades to wiring the blend straight to Base
    Color if this build lacks one of the nodes - a black seam is a cosmetic fault, and a material that
    fails to build is not.
    """
    try:
        total = None
        for index, name in enumerate(names):
            sample = editing.create_material_expression(
                material, unreal.MaterialExpressionLandscapeLayerSample, -1100, -400 + index * 90)
            sample.set_editor_property("parameter_name", name)
            if total is None:
                total = sample
                continue
            add = editing.create_material_expression(material, unreal.MaterialExpressionAdd,
                                                     -900, -400 + index * 90)
            editing.connect_material_expressions(total, "", add, "A")
            editing.connect_material_expressions(sample, "", add, "B")
            total = add

        clamp = editing.create_material_expression(material, unreal.MaterialExpressionClamp, -700, -300)
        editing.connect_material_expressions(total, "", clamp, "")

        ground = editing.create_material_expression(material,
                                                    unreal.MaterialExpressionConstant3Vector, -700, -180)
        red, green, blue = colour_for("BASE")
        ground.set_editor_property("constant", unreal.LinearColor(red, green, blue, 1.0))

        lerp = editing.create_material_expression(material,
                                                 unreal.MaterialExpressionLinearInterpolate, -200, -60)
        editing.connect_material_expressions(ground, "", lerp, "A")
        editing.connect_material_expressions(blend, "", lerp, "B")
        editing.connect_material_expressions(clamp, "", lerp, "Alpha")
        editing.connect_material_property(lerp, "", unreal.MaterialProperty.MP_BASE_COLOR)
        return lerp
    except Exception as error:
        log(f"           no unpainted-ground fallback on this build ({error}) - bare vertices will render "
            f"black; the layers themselves are unaffected")
        editing.connect_material_property(blend, "", unreal.MaterialProperty.MP_BASE_COLOR)
        return blend


def import_base_texture(path, dest, log):
    """
    A Texture2D for `path`, imported into `dest` if it is not already there, or None.

    Reused rather than re-imported when it exists: this is the same course-wide texture the chunk meshes
    already use, and re-importing it every run would churn a file that can be hundreds of megabytes.
    """
    if path.startswith("/Game/"):
        asset = unreal.EditorAssetLibrary.load_asset(path)
        if asset is None:
            log(f"WARNING  : no asset at {path}")
        return asset if isinstance(asset, unreal.Texture2D) else None

    name = os.path.splitext(os.path.basename(path))[0]
    package = f"{dest.rstrip('/')}/{name}"
    if unreal.EditorAssetLibrary.does_asset_exist(package):
        existing = unreal.EditorAssetLibrary.load_asset(package)
        if isinstance(existing, unreal.Texture2D):
            log(f"texture  : reusing {package}")
            return existing

    if not os.path.isfile(path):
        log(f"WARNING  : no such base texture file: {path}")
        return None
    task = unreal.AssetImportTask()
    task.set_editor_property("filename", path)
    task.set_editor_property("destination_path", dest.rstrip("/"))
    task.set_editor_property("automated", True)
    task.set_editor_property("replace_existing", True)
    task.set_editor_property("save", True)
    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])
    for imported in (task.get_editor_property("imported_object_paths") or []):
        asset = unreal.EditorAssetLibrary.load_asset(imported)
        if isinstance(asset, unreal.Texture2D):
            log(f"texture  : imported {imported}")
            return asset
    log(f"WARNING  : {os.path.basename(path)} imported nothing usable as a texture")
    return None


def make_baked_base_colour(material, behind, texture, quads_x, quads_y, flip_v, amount, editing, log):
    """
    Sample `texture` once across the whole landscape and wire it to Base Color. True when wired.

    The UVs cannot come from a TexCoord node: a landscape's mesh UVs are per-component, so a TexCoord
    would tile this image once per component instead of once across the course. LandscapeLayerCoords is
    the node that reads landscape-wide position, in quads from the landscape's own corner, so

        uv = coords * (1/quads_x, +-1/quads_y)     (+ (0,1) when V is flipped)

    puts 0-1 exactly across the terrain. The same arithmetic the chunk meshes get from UV0, without the
    MinX/MinY shift - a Landscape's coordinates start at its own origin, where a chunk's do not.

    `behind` is whatever was driving Base Color. It stays wired into the lerp's A input even at full
    strength, because Unreal reads a material's landscape layer names off the nodes its outputs actually
    reference - drop the layer blend out of the graph and the import dialog's layer rows go with it.
    """
    try:
        coords = editing.create_material_expression(
            material, unreal.MaterialExpressionLandscapeLayerCoords, -1400, -1000)
        try:
            coords.set_editor_property("mapping_scale", 1.0)
        except Exception:
            pass

        scale = editing.create_material_expression(material, unreal.MaterialExpressionConstant2Vector,
                                                   -1400, -860)
        scale.set_editor_property("r", 1.0 / quads_x)
        scale.set_editor_property("g", (-1.0 if flip_v else 1.0) / quads_y)
        scaled = editing.create_material_expression(material, unreal.MaterialExpressionMultiply,
                                                    -1150, -1000)
        editing.connect_material_expressions(coords, "", scaled, "A")
        editing.connect_material_expressions(scale, "", scaled, "B")

        uv = scaled
        if flip_v:
            # v' = 1 - y/quads. The negative scale alone would put the whole course off the image.
            one = editing.create_material_expression(material, unreal.MaterialExpressionConstant2Vector,
                                                     -1150, -860)
            one.set_editor_property("r", 0.0)
            one.set_editor_property("g", 1.0)
            shifted = editing.create_material_expression(material, unreal.MaterialExpressionAdd,
                                                         -950, -1000)
            editing.connect_material_expressions(scaled, "", shifted, "A")
            editing.connect_material_expressions(one, "", shifted, "B")
            uv = shifted

        sample = editing.create_material_expression(material, unreal.MaterialExpressionTextureSample,
                                                    -750, -1000)
        sample.set_editor_property("texture", texture)
        editing.connect_material_expressions(uv, "", sample, "UVs")

        alpha = editing.create_material_expression(material, unreal.MaterialExpressionConstant,
                                                   -500, -860)
        alpha.set_editor_property("r", max(0.0, min(1.0, amount)))
        lerp = editing.create_material_expression(
            material, unreal.MaterialExpressionLinearInterpolate, -300, -1000)
        editing.connect_material_expressions(behind, "", lerp, "A")
        editing.connect_material_expressions(sample, "RGB", lerp, "B")
        editing.connect_material_expressions(alpha, "", lerp, "Alpha")
        editing.connect_material_property(lerp, "", unreal.MaterialProperty.MP_BASE_COLOR)
        return True
    except Exception as error:
        log(f"WARNING  : the baked terrain texture could not be wired ({error}) - Base Color stays the "
            f"per-layer blend, which reads as flat swatches. The layers and grass are unaffected")
        return False


def make_grass_output(material, pairs, editing, log):
    """
    A Landscape Grass Output node with one entry per (layer, grass type), each fed by a Layer Sample.

    Returns the number of entries actually connected. The wiring is done defensively: the grass output's
    input pins are named after its own entries, so the pin names only exist once `grass_types` has been
    set, and a build whose Python bindings expose these types differently should degrade to "wire these
    five by hand" rather than throw halfway through and leave a half-built graph.
    """
    node = editing.create_material_expression(material, unreal.MaterialExpressionLandscapeGrassOutput,
                                              -400, 400)
    inputs = []
    for name, grass in pairs:
        entry = unreal.GrassInput()
        entry.set_editor_property("name", name)
        entry.set_editor_property("grass_type", grass)
        inputs.append(entry)
    node.set_editor_property("grass_types", inputs)

    connected = 0
    for index, (name, _grass) in enumerate(pairs):
        sample = editing.create_material_expression(material, unreal.MaterialExpressionLandscapeLayerSample,
                                                    -800, 400 + index * 120)
        sample.set_editor_property("parameter_name", name)
        if editing.connect_material_expressions(sample, "", node, name):
            connected += 1
        else:
            log(f"           could not connect the {name} layer sample to the grass output - connect it "
                f"by hand in the material")
    return node, connected


def main(argv):
    parser = argparse.ArgumentParser(prog="unreal_landscape_material.py", add_help=False)
    parser.add_argument("--info", required=True, help="landscape_info.json from the Landscape maps stage")
    parser.add_argument("--grass-root", default="/Game/Extracted/Grass",
                        help="where unreal_grass_setup.py put the LGT_ assets")
    parser.add_argument("--out", default="/Game/Extracted/Landscape",
                        help="content folder for the material")
    parser.add_argument("--name", default=None, help="material name (default M_<Landscape>_Landscape)")
    parser.add_argument("--base-texture", default=None, metavar="PNG",
                        help="the course-wide baked terrain texture (T_<map>_BaseTexture.png from the "
                             "texture stage), sampled across the whole landscape and wired to Base "
                             "Color. Without it the terrain is flat per-layer colours. A /Game/... path "
                             "is used as it is; a file is imported beside the material")
    parser.add_argument("--base-texture-flip-v", action="store_true",
                        help="flip V when sampling it - the image's vertical convention is recorded "
                             "nowhere, so pass this if the course reads mirrored front-to-back")
    parser.add_argument("--base-texture-blend", type=float, default=1.0, metavar="0-1",
                        help="how much of the baked texture shows over the layer blend (default 1, all of "
                             "it). Below 1 leaves the layer colours showing through, which is one way to "
                             "check that the weightmaps landed where they should")
    parser.add_argument("--commit", action="store_true", help="create the asset (otherwise dry run)")
    parser.add_argument("--replace", action="store_true",
                        help="delete and rebuild the material if it already exists")
    parser.add_argument("--allow-no-grass", action="store_true",
                        help="build the material even when no grass type matches any layer")
    args = parser.parse_args(argv)

    print(f"version  : {SCRIPT_VERSION}")
    try:
        with open(args.info, "r", encoding="utf-8") as handle:
            info = json.load(handle)
    except Exception as error:
        print(f"cannot read {args.info}: {error}")
        return 1

    names = layer_names(info)
    if not names:
        print("no layers in that landscape_info.json - it lists no weightmaps, so there is nothing to "
              "blend and no mask any grass could use")
        return 1

    recipe = info.get("ImportRecipe") or {}
    heightmap = info.get("Heightmap") or {}
    print(f"landscape: {info.get('Landscape')} from {info.get('Package')}")
    print(f"layers   : {len(names)} - {', '.join(names)}")

    grass = grass_assets(args.grass_root, print)
    pairs = [(name, grass[name.upper()]) for name in names if name.upper() in grass]
    missing = [name for name in names if name.upper() not in grass]
    print(f"grass    : {len(grass)} LandscapeGrassType asset(s) found, {len(pairs)} matching a layer")
    for key, asset in sorted(grass.items()):
        matched = "->" if key in (n.upper() for n in names) else "  "
        print(f"           {matched} {asset.get_name():<24} {asset.get_path_name()}")
    if missing:
        print(f"           no grass type for: {', '.join(missing)} - those layers blend colour only")
    if not pairs:
        print("WARNING  : no grass types matched any layer, so this material would grow nothing. Run "
              "unreal_grass_setup.py first, or point --grass-root at where its LGT_ assets went")

    material_name = args.name or f"M_{info.get('Landscape') or 'Course'}_Landscape"
    package = f"{args.out.rstrip('/')}/{material_name}"

    if not args.commit:
        print()
        if args.base_texture:
            print(f"dry run  : Base Color would come from {args.base_texture}")
        print(f"dry run  : would create {package} with {len(names)} blend layer(s) and "
              f"{len(pairs)} grass entr(y/ies). Re-run with --commit")
        print_import_recipe(recipe, heightmap, names)
        return 0

    # Committing a grass-less material is refused by default. It builds and validates perfectly, so
    # nothing complains - and then the landscape gets imported against it, at which point the only way
    # to add grass is to replace the material the landscape now references. Better to stop here.
    if not pairs and not args.allow_no_grass:
        print()
        print("ERROR    : refusing to build a material with no grass output - it is the one thing this "
              "material exists for. Create the grass types first (unreal_grass_setup.py --commit, with "
              "revision control disconnected so the assets actually save), then run this again. Pass "
              "--allow-no-grass if a layers-only material really is what you want")
        return 1

    # Before the material is touched, so a missing or unreadable texture is reported while the material
    # that already works is still there.
    base_texture = None
    if args.base_texture:
        base_texture = import_base_texture(args.base_texture, args.out.rstrip("/") + "/Textures", print)
        if base_texture is None:
            print("           continuing without it - Base Color will be the per-layer blend, which "
                  "reads as flat swatches rather than a golf course")

    editing = unreal.MaterialEditingLibrary
    tools = unreal.AssetToolsHelpers.get_asset_tools()
    if unreal.EditorAssetLibrary.does_asset_exist(package):
        if not args.replace:
            print(f"exists   : {package} already exists - pass --replace to rebuild it, or --name for a "
                  f"new one")
            return 1
        # Safe while the landscape has not been imported yet; afterwards the landscape keeps a reference
        # to this asset and would need its material reassigned, so say so rather than doing it silently.
        if not unreal.EditorAssetLibrary.delete_asset(package):
            print(f"failed   : could not delete the existing {package}")
            return 1
        print(f"replaced : deleted the previous {package} - if a landscape already used it, reassign its "
              f"Landscape Material after this")

    material = tools.create_asset(material_name, args.out.rstrip("/"), unreal.Material,
                                  unreal.MaterialFactoryNew())
    if material is None:
        print(f"failed   : could not create {package}")
        return 1

    blend = make_layer_blend(material, names, editing)
    behind = make_base_fallback(material, blend, names, editing, print)
    baked = False
    if base_texture is not None:
        quads_x = (heightmap.get("Width") or 0) - 1
        quads_y = (heightmap.get("Height") or 0) - 1
        if quads_x > 0 and quads_y > 0:
            baked = make_baked_base_colour(material, behind, base_texture, quads_x, quads_y,
                                           args.base_texture_flip_v, args.base_texture_blend, editing,
                                           print)
        else:
            print("WARNING  : this landscape_info.json records no heightmap size, so the baked texture "
                  "cannot be mapped across the landscape - Base Color stays the per-layer blend")
    connected = 0
    if pairs:
        # Guarded rather than trusted: unreal_grass_setup.py already found this engine build typing
        # FGrassVariety's fields as PerPlatform wrappers when the docs say plain numbers, so these
        # bindings get the same treatment. A material with correct layers and no grass output is still
        # worth saving - the five entries can be added by hand - while an exception here would abandon
        # a half-built asset and leave nothing.
        try:
            _node, connected = make_grass_output(material, pairs, editing, print)
        except Exception as error:
            print(f"           the grass output node could not be built on this engine build: {error}")
            print(f"           the layers are fine - add a Landscape Grass Output node by hand with "
                  f"{len(pairs)} entries: {', '.join(name for name, _ in pairs)}")

    editing.recompile_material(material)
    unreal.EditorAssetLibrary.save_loaded_asset(material)

    print()
    print(f"created  : {package}")
    print(f"           {len(names)} blend layer(s), {connected} of {len(pairs)} grass entr(y/ies) wired")
    if baked:
        print(f"           Base Color: {base_texture.get_name()} across the whole landscape"
              + (" (V flipped)" if args.base_texture_flip_v else "")
              + ("" if args.base_texture_blend >= 1.0 else
                 f", {args.base_texture_blend:g} of it over the layer blend")
              + ". If the course reads mirrored front-to-back, re-run with --base-texture-flip-v")
    else:
        print("           Base Color: flat per-layer colours - pass --base-texture "
              "<out_gui>/textures/.../T_<map>_BaseTexture.png for the course's own terrain colour")
    print_import_recipe(recipe, heightmap, names)
    return 0


def print_import_recipe(recipe, heightmap, names):
    """The numbers the Landscape import dialog asks for, so they are not looked up twice."""
    print()
    print("Now create an EMPTY landscape (Landscape mode > New > Create New - not Import from File):")
    print(f"  material       the material above, set FIRST so the layer rows appear")
    print(f"  section size   {recipe.get('SectionSize')} x {recipe.get('SectionSize')} quads, "
          f"{recipe.get('SectionsPerComponent')} section(s) per component")
    print(f"  components     {recipe.get('ComponentCountX')} x {recipe.get('ComponentCountY')}"
          f"   -> {heightmap.get('Width')} x {heightmap.get('Height')} vertices, which must match exactly")
    print(f"  scale          X {recipe.get('ScaleX')}  Y {recipe.get('ScaleY')}  Z {recipe.get('ScaleZ')}")
    print(f"  location       X {recipe.get('LocationX')}  Y {recipe.get('LocationY')}  "
          f"Z {recipe.get('LocationZ')}")
    print(f"  layers         click Create on each row: {', '.join(names)}")
    print("                 (that makes the LayerInfo assets - no files to browse for)")
    print("  edit layers    leave 'Enable Edit Layers' OFF")
    print()
    print("Then re-run unreal_import_level.py: once a Landscape exists it fills the heights and every")
    print("layer's paint automatically, byte-exact, with no dialog involved.")
    print(f"  it pushes {heightmap.get('File', 'heightmap.png')} "
          f"({heightmap.get('Width')} x {heightmap.get('Height')}, 16-bit) and all "
          f"{len(names)} weightmap(s) in.")
    print()
    print("Create New rather than Import from File on purpose: the dialog wants a file path in every one of "
          "those layer rows, and a single wrong row means deleting the landscape and starting again. "
          "Creating it empty has no file paths in it at all.")
    print("The Z scale is not a guess: the exporter writes Unreal's own height encoding, so that value "
          "reproduces the original terrain exactly. Changing it changes the course.")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
