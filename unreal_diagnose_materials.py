"""
Reports what an imported level's assets ACTUALLY contain, from inside the editor.

Written because "no textures" survived four rounds of fixes that each looked right in the import log:
the log can only say what the importer *tried* to do. This reads the project back and answers, for one
mesh, the three questions that separate the remaining possibilities:

  1. Did the textures get imported at all?          -> Texture2D count under the content root
  2. Which material is each mesh slot pointing at?  -> ours (M_*) or glTF import's (MI_*)
  3. Does that material reference any texture?      -> asset-registry dependencies of its package

Run it in the editor with the Cmd dropdown on "Cmd":
    py "<...>/unreal_diagnose_materials.py" --content-root /Game/Extracted

Add --mesh <name substring> to inspect a particular mesh; without it the first few are sampled.
"""

import argparse
import sys
import unreal


def parse_args():
    argv = sys.argv[1:] if len(sys.argv) > 1 else []
    p = argparse.ArgumentParser(prog="unreal_diagnose_materials.py")
    p.add_argument("--content-root", default="/Game/Extracted",
                   help="where the import put its assets (default /Game/Extracted)")
    p.add_argument("--mesh", default=None,
                   help="only meshes whose name contains this (case-insensitive)")
    p.add_argument("--limit", type=int, default=3, help="how many meshes to report (default 3)")
    return p.parse_args(argv)


def classify(root):
    """Asset paths under root, grouped by class name."""
    by_class = {}
    for path in unreal.EditorAssetLibrary.list_assets(root, recursive=True):
        asset = None
        try:
            asset = unreal.EditorAssetLibrary.load_asset(path)
        except Exception:
            pass
        name = type(asset).__name__ if asset is not None else "unloadable"
        by_class.setdefault(name, []).append(path)
    return by_class


def texture_dependencies(material):
    """
    Texture packages the material's own package depends on, or None if that cannot be determined.

    Asset-registry dependencies rather than walking material expressions: the expression list is not
    reliably exposed to Python across versions, while dependencies are, and "does this material pull in
    any texture at all" is exactly the question worth answering.
    """
    try:
        registry = unreal.AssetRegistryHelpers.get_asset_registry()
        package = material.get_outermost().get_name()
        deps = registry.get_dependencies(package, unreal.AssetRegistryDependencyOptions())
        if deps is None:
            return None
        found = []
        for dep in deps:
            text = str(dep)
            if "/Texture" in text or "texture" in text.lower():
                found.append(text)
        return found
    except Exception as exc:
        unreal.log_warning(f"[diagnose] dependency lookup unavailable: {type(exc).__name__}: {exc}")
        return None


def main():
    args = parse_args()

    def out(message):
        unreal.log(f"[diagnose] {message}")

    out(f"content root: {args.content_root}")
    by_class = classify(args.content_root)
    if not by_class:
        out("NOTHING under that content root - wrong --content-root, or the import never ran")
        return 1
    for name, paths in sorted(by_class.items(), key=lambda kv: -len(kv[1])):
        out(f"  {len(paths):5} x {name}")

    textures = by_class.get("Texture2D", [])
    if not textures:
        out("NO Texture2D assets imported. Every material will be flat, whatever the log said - the "
            "textures never made it into the project. That is the bug to chase, not the material graph.")
    else:
        out(f"sample texture: {textures[0]}")

    meshes = by_class.get("StaticMesh", [])
    if args.mesh:
        meshes = [m for m in meshes if args.mesh.lower() in m.lower()]
    if not meshes:
        out("no StaticMesh matched")
        return 1

    for path in meshes[: args.limit]:
        out(f"mesh {path}")
        mesh = unreal.EditorAssetLibrary.load_asset(path)
        try:
            slots = list(mesh.get_editor_property("static_materials") or [])
        except Exception as exc:
            out(f"  could not read slots: {type(exc).__name__}")
            continue

        for index, slot in enumerate(slots):
            material = None
            try:
                material = slot.material_interface
            except Exception:
                pass
            name = material.get_path_name() if material is not None else "<none>"
            # MI_* is what glTF import fabricates from the .glb's material names - white, textureless.
            # M_* is ours. Which one is here decides whether assignment worked at all.
            whose = "OURS" if "/M_" in name else ("gltf-import" if "/MI_" in name else "?")
            out(f"  slot {index} '{slot.material_slot_name}' -> {name}  [{whose}]")

            if material is not None:
                deps = texture_dependencies(material)
                if deps is None:
                    out("      (texture dependencies unavailable in this build)")
                elif deps:
                    out(f"      references {len(deps)} texture(s), e.g. {deps[0]}")
                else:
                    out("      references NO textures - the graph has no working Texture Sample")
    return 0


if __name__ == "__main__":
    _code = main()
    if _code:
        sys.exit(_code)
