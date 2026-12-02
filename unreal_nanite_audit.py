"""
Reports - and optionally fixes - the invalid material/Nanite combinations on the imported meshes.

    py "<path>/unreal_nanite_audit.py" --content-root /Game/Extracted
    py "<path>/unreal_nanite_audit.py" --content-root /Game/Extracted --commit

Run from the Unreal Editor's Python console. Reports by default; --commit applies the chosen --strategy.

Why this exists. Importing the course produced a wall of

    LogStaticMesh: Warning: Invalid material [MI_x] used on Nanite static mesh [SM_y].
    Only opaque or masked blend modes are currently supported, [BLEND_Translucent] blend mode was specified.

Nanite cannot draw a translucent material. The mesh still renders, but that material is dropped, which is why
foliage cut-outs come out wrong. It matters here because every glTF import lands with Nanite on by default,
and the grass and tree cards are exactly the meshes that carry alpha.

Two ways out, and the default is the conservative one:

  --strategy nanite-off  Turn Nanite off on the offending meshes. Translucency then works as authored, and
                         nothing about the materials changes. Foliage is small, alpha-heavy geometry that
                         Nanite helps least anyway, and it is what the original console build did.

  --strategy masked      Override the blend mode to Masked on the material, keeping Nanite. Cheaper and
                         sorts correctly - but only right if the material drives its cut-out through the
                         Opacity Mask input. If the alpha only reaches Opacity, Masked reads the unconnected
                         mask as 1.0 and the card turns into a solid rectangle. The report flags which
                         materials look safe; read it before using this.

Nothing is written without --commit.
"""

import argparse
import sys

try:
    import unreal
except ImportError:
    sys.exit("run this inside the Unreal Editor's Python environment")

SCRIPT_VERSION = "2026-08-19.1"

# Blend modes Nanite refuses. Matched as substrings of the enum's name so this survives the enum gaining
# entries (BLEND_TranslucentColoredTransmittance and friends arrived in 5.5).
NANITE_REJECTS = ("TRANSLUCENT", "ADDITIVE", "MODULATE", "ALPHACOMPOSITE", "ALPHAHOLDOUT")


def parse_args():
    p = argparse.ArgumentParser(prog="unreal_nanite_audit.py")
    p.add_argument("--content-root", default="/Game/Extracted", help="folder of imported assets to audit")
    p.add_argument("--filter", action="append", default=[],
                   help="only look at packages containing this, repeatable (e.g. --filter Trees/)")
    p.add_argument("--strategy", choices=("nanite-off", "masked"), default="nanite-off",
                   help="how --commit fixes an offender (default nanite-off, the safe one)")
    p.add_argument("--clip", type=float, default=0.333,
                   help="opacity mask clip value to set with --strategy masked (default 0.333)")
    p.add_argument("--limit", type=int, default=0, help="examine at most N meshes")
    p.add_argument("--commit", action="store_true", help="apply the fix; otherwise only report")
    return p.parse_args(sys.argv[1:])


def package_of(path):
    """Package name from an ObjectPath - load_asset warns on the '/Game/X/SM_Y.SM_Y' form."""
    return path.split(".")[0]


def enum_name(value):
    """A comparable name for an enum value, whichever way this build renders it."""
    for attribute in ("name", "value"):
        got = getattr(value, attribute, None)
        if isinstance(got, str):
            return got.upper()
    return str(value).upper()


def blend_mode_of(material):
    """
    (blend mode name, where it came from) for a material or material instance.

    An instance's base property override wins over its parent, which is also the hook --strategy masked
    writes to, so the two have to read the same field or the report and the fix disagree.
    """
    if isinstance(material, unreal.MaterialInstanceConstant) or isinstance(material, unreal.MaterialInstance):
        overrides = safe_get(material, "base_property_overrides")
        if overrides is not None and safe_get(overrides, "override_blend_mode"):
            return enum_name(safe_get(overrides, "blend_mode")), "instance override"
    base = material
    try:
        base = material.get_base_material() or material
    except Exception:
        pass
    mode = safe_get(base, "blend_mode")
    if mode is None:
        return "UNKNOWN", "not readable on this build"
    return enum_name(mode), f"parent {base.get_name()}"


def safe_get(target, field):
    try:
        return target.get_editor_property(field)
    except Exception:
        return None


def nanite_enabled(mesh):
    settings = safe_get(mesh, "nanite_settings")
    if settings is None:
        return None, None
    return bool(safe_get(settings, "enabled")), settings


def materials_of(mesh):
    """[(slot index, MaterialInterface)] for a static mesh, skipping empty slots."""
    slots = safe_get(mesh, "static_materials") or []
    out = []
    for index, slot in enumerate(slots):
        material = safe_get(slot, "material_interface")
        if material is not None:
            out.append((index, material))
    return out


def uses_opacity_mask(material):
    """
    Whether the material's cut-out is wired to Opacity Mask - the precondition for --strategy masked.

    Read from the base material's OpacityMask input. If the connection cannot be inspected on this build the
    answer is None, i.e. unknown, and the report says so rather than implying the switch is safe.
    """
    base = material
    try:
        base = material.get_base_material() or material
    except Exception:
        pass
    try:
        expressions = unreal.MaterialEditingLibrary.get_inputs_for_material_property(
            base, unreal.MaterialProperty.MP_OPACITY_MASK)
    except Exception:
        return None
    return bool(expressions)


def audit(content_root, filters, limit, log):
    """[(mesh, package, [(slot, material, mode, source, mask)])] for Nanite meshes with a rejected material."""
    if not unreal.EditorAssetLibrary.does_directory_exist(content_root):
        sys.exit(f"content root {content_root} does not exist")
    offenders, meshes_seen, nanite_seen = [], 0, 0
    for path in unreal.EditorAssetLibrary.list_assets(content_root, recursive=True, include_folder=False):
        package = package_of(path)
        if filters and not any(f.replace("\\", "/").lower() in package.lower() for f in filters):
            continue
        asset = unreal.EditorAssetLibrary.load_asset(package)
        if not isinstance(asset, unreal.StaticMesh):
            continue
        meshes_seen += 1
        if limit and meshes_seen > limit:
            break
        enabled, _settings = nanite_enabled(asset)
        if not enabled:
            continue
        nanite_seen += 1
        bad = []
        for slot, material in materials_of(asset):
            mode, source = blend_mode_of(material)
            if any(reject in mode for reject in NANITE_REJECTS):
                bad.append((slot, material, mode, source, uses_opacity_mask(material)))
        if bad:
            offenders.append((asset, package, bad))
    log(f"scanned  : {meshes_seen} static meshes, {nanite_seen} with Nanite enabled")
    log(f"offenders: {len(offenders)} Nanite meshes carrying a blend mode Nanite cannot draw")
    return offenders


def fix_nanite_off(mesh):
    """Disable Nanite on a mesh. Returns True if it changed."""
    enabled, settings = nanite_enabled(mesh)
    if not enabled or settings is None:
        return False
    try:
        settings.set_editor_property("enabled", False)
        mesh.set_editor_property("nanite_settings", settings)
    except Exception as error:
        print(f"WARNING  : {mesh.get_name()} - could not disable Nanite: {error}")
        return False
    return True


def fix_masked(material, clip):
    """Override the blend mode to Masked on a material instance. Returns True if it changed."""
    if not isinstance(material, (unreal.MaterialInstance, unreal.MaterialInstanceConstant)):
        print(f"WARNING  : {material.get_name()} is not a material instance - blend mode lives on the parent "
              f"material and changing it there would affect every mesh using it. Skipped")
        return False
    overrides = safe_get(material, "base_property_overrides")
    if overrides is None:
        print(f"WARNING  : {material.get_name()} exposes no base_property_overrides on this build")
        return False
    try:
        overrides.set_editor_property("override_blend_mode", True)
        overrides.set_editor_property("blend_mode", unreal.BlendMode.BLEND_MASKED)
        overrides.set_editor_property("override_opacity_mask_clip_value", True)
        overrides.set_editor_property("opacity_mask_clip_value", clip)
        material.set_editor_property("base_property_overrides", overrides)
    except Exception as error:
        print(f"WARNING  : {material.get_name()} - could not override blend mode: {error}")
        return False
    try:
        unreal.MaterialEditingLibrary.update_material_instance(material)
    except Exception:
        pass                        # the override is stored; the recompile happens on load if not now
    return True


def main():
    args = parse_args()
    print(f"version  : {SCRIPT_VERSION}")
    offenders = audit(args.content_root, args.filter, args.limit, print)
    if not offenders:
        print("clean    : nothing to do - no Nanite mesh here uses a blend mode Nanite rejects")
        return 0

    print()
    print(f"{'mesh':<40} {'material':<34} {'blend':<24} {'mask wired'}")
    unsafe = 0
    for _mesh, package, bad in offenders:
        for _slot, material, mode, source, mask in bad:
            if mask is False:
                unsafe += 1
            flag = {True: "yes", False: "NO", None: "unknown"}[mask]
            print(f"{package.rsplit('/', 1)[-1]:<40} {material.get_name():<34} {mode:<24} {flag}"
                  f"   [{source}]")

    if args.strategy == "masked" and unsafe:
        print()
        print(f"refusing : {unsafe} of these materials have nothing wired to Opacity Mask. Switching them to "
              f"Masked would draw a solid rectangle instead of a cut-out leaf. Use --strategy nanite-off, or "
              f"fix those materials by hand first")
        return 1

    if not args.commit:
        print()
        if args.strategy == "nanite-off":
            print(f"dry run  : would disable Nanite on {len(offenders)} meshes, leaving materials untouched")
        else:
            print(f"dry run  : would override the blend mode to Masked (clip {args.clip}) on the materials "
                  f"above, keeping Nanite on")
        print("           re-run with --commit")
        return 0

    changed, saved = 0, 0
    for mesh, _package, bad in offenders:
        if args.strategy == "nanite-off":
            if not fix_nanite_off(mesh):
                continue
            unreal.EditorAssetLibrary.save_loaded_asset(mesh)
            saved += 1
        else:
            # A material instance can be shared by several meshes, so fix each one once and let the save
            # count reflect assets touched rather than mesh/slot pairs.
            touched = [material for _slot, material, _m, _s, _k in bad if fix_masked(material, args.clip)]
            if not touched:
                continue
            for material in touched:
                unreal.EditorAssetLibrary.save_loaded_asset(material)
                saved += 1
        changed += 1

    print()
    print(f"fixed    : {changed} meshes via --strategy {args.strategy}, {saved} assets saved")
    if args.strategy == "nanite-off":
        print("note     : Nanite off means these meshes draw through the normal path with LODs. The glTF "
              "import gave them a single LOD, so distant foliage will not thin out - acceptable for a few "
              "hundred trees, worth revisiting if instance counts climb")
    return 0


if __name__ == "__main__":
    sys.exit(main())
