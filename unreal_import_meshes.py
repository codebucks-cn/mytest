"""
Imports exported .glb meshes into the project, mirroring their pak folder structure.

    py "<path>/unreal_import_meshes.py" --mesh-root D:/.../out_gui/meshes_textured --filter Trees/Grass

Run from the Unreal Editor's Python console. Reports by default; --commit imports.

Why this exists. The mesh stage writes every referenced mesh to disk, but only part of that ever reached the
project - Aberdeen's grass FoliageTypes name six meshes that were exported and never imported, so the
landscape grass pass had densities and layer masks ready and nothing to draw. This closes that gap without
hand-importing folder by folder.

The destination path matters more than it looks. Grass and tree meshes are found later by FOLDER
(.../Grass_wind/, .../trees/), because the mesh names are opaque, so flattening everything into one directory
would break discovery for every tool downstream. Everything after 'Content/' in the source path is preserved
under --dest.

Prefer --mesh-root pointing at meshes_textured over meshes: same meshes, with their materials already
applied. A grass blade imported without its material is an untextured grey card, which looks like a bug in
the grass system rather than a missing texture.
"""

import argparse
import os
import sys

try:
    import unreal
except ImportError:
    sys.exit("run this inside the Unreal Editor's Python environment")

SCRIPT_VERSION = "2026-08-19.1"


def parse_args():
    p = argparse.ArgumentParser(prog="unreal_import_meshes.py")
    p.add_argument("--mesh-root", required=True,
                   help="output of --types mesh; prefer the meshes_textured variant")
    p.add_argument("--dest", default="/Game/Extracted", help="content root to import under")
    p.add_argument("--filter", action="append", default=[],
                   help="only import paths containing this, repeatable (e.g. --filter Trees/Grass). "
                        "Without it every .glb under the root is imported, which can be thousands")
    p.add_argument("--replace", action="store_true", help="re-import assets that already exist")
    p.add_argument("--limit", type=int, default=0, help="import at most N meshes")
    p.add_argument("--commit", action="store_true", help="actually import; otherwise only report")
    return p.parse_args(sys.argv[1:])


def content_relative(path, mesh_root):
    """
    The path under /Game to import a source file to, preserving its folder structure.

    Everything up to and including 'Content/' is pak plumbing (U1Project/Content/...); everything after is
    the structure that downstream folder-based discovery depends on.
    """
    relative = os.path.relpath(path, mesh_root).replace("\\", "/")
    parts = relative.split("/")
    for index, part in enumerate(parts):
        if part.lower() == "content":
            parts = parts[index + 1:]
            break
    return "/".join(parts[:-1]), os.path.splitext(parts[-1])[0]


def discover(mesh_root, filters, limit):
    """[(source file, destination folder, asset name)] for the .glb files to import."""
    if not os.path.isdir(mesh_root):
        sys.exit(f"{mesh_root} is not a directory")
    found = []
    for folder, _dirs, files in os.walk(mesh_root):
        for name in files:
            if not name.lower().endswith(".glb"):
                continue
            path = os.path.join(folder, name)
            comparable = path.replace("\\", "/")
            if filters and not any(f.replace("\\", "/").lower() in comparable.lower() for f in filters):
                continue
            sub, asset = content_relative(path, mesh_root)
            found.append((path, sub, asset))
    found.sort(key=lambda row: (row[1], row[2]))
    return found[:limit] if limit else found


def build_task(source, destination, replace):
    task = unreal.AssetImportTask()
    task.set_editor_property("filename", source)
    task.set_editor_property("destination_path", destination)
    task.set_editor_property("automated", True)          # no modal dialogs; one would stall the whole batch
    task.set_editor_property("replace_existing", replace)
    task.set_editor_property("save", True)
    return task


def main():
    args = parse_args()
    print(f"version  : {SCRIPT_VERSION}")
    rows = discover(args.mesh_root, args.filter, args.limit)
    if not rows:
        sys.exit(f"no .glb found under {args.mesh_root}"
                 + (f" matching {args.filter}" if args.filter else ""))

    folders = {}
    for _source, sub, _asset in rows:
        folders[sub] = folders.get(sub, 0) + 1
    print(f"found    : {len(rows)} .glb across {len(folders)} folders")
    for sub, count in sorted(folders.items(), key=lambda kv: -kv[1])[:12]:
        print(f"           {count:>4}  {args.dest}/{sub}")

    pending, existing = [], []
    for source, sub, asset in rows:
        package = f"{args.dest}/{sub}/{asset}"
        if unreal.EditorAssetLibrary.does_asset_exist(package) and not args.replace:
            existing.append(package)
        else:
            pending.append((source, f"{args.dest}/{sub}", asset, package))
    print(f"status   : {len(pending)} to import, {len(existing)} already present "
          f"({'--replace to re-import' if existing else 'nothing skipped'})")

    if not args.commit:
        print(f"dry run  : re-run with --commit to import {len(pending)}")
        for _source, _folder, _asset, package in pending[:12]:
            print(f"           would create {package}")
        return 0
    if not pending:
        print("nothing  : everything is already imported")
        return 0

    tasks = [build_task(source, folder, args.replace) for source, folder, _asset, _pkg in pending]
    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks(tasks)

    # Verify against the asset registry rather than trusting the task list: a glTF import that silently does
    # nothing (missing importer plugin, unsupported extension) still returns tasks without complaint, and a
    # false success here would send the grass pass hunting for meshes that are not there.
    created, failed = [], []
    for (_source, _folder, _asset, package) in pending:
        if unreal.EditorAssetLibrary.does_asset_exist(package):
            created.append(package)
        else:
            failed.append(package)
    print(f"imported : {len(created)} assets")
    for package in failed[:12]:
        print(f"FAILED   : {package}")
    if failed:
        print(f"note     : {len(failed)} did not appear in the asset registry. If all of them failed, the "
              f"glTF/Interchange importer plugin is probably disabled - check Edit > Plugins for 'glTF "
              f"Importer' and restart the editor")
    return 0


if __name__ == "__main__":
    sys.exit(main())
