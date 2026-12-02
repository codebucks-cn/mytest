"""
Reports what the level's landscape is made of, before hand-editing its material to add grass.

    py "<path>/unreal_landscape_report.py"

Run from the Unreal Editor's Python console. Read-only - this script never writes anything.

Why this exists. The last step of the grass pass is manual surgery on the material that currently draws the
whole course, and two facts decide how to do it. Neither is visible without looking:

  1. Whether the landscape material is a Material or a Material Instance. A Landscape Grass Output node
     cannot be added to an instance - the graph belongs to its parent - and opening an instance by
     double-clicking it gives a parameter panel, not a graph, which is a confusing place to get stuck.

  2. What the landscape's layer names actually are. The grass types were named from the exported weightmap
     PNGs (FAIRWAY, LIGHTROUGH, ...). A Landscape Layer Sample node matches by name against the material's
     layer parameters, so a mismatch produces grass that silently never generates - the worst failure mode
     available, because everything looks correctly wired.
"""

import sys

try:
    import unreal
except ImportError:
    sys.exit("run this inside the Unreal Editor's Python environment")

SCRIPT_VERSION = "2026-08-20.2"


def safe_get(target, field):
    try:
        return target.get_editor_property(field)
    except Exception:
        return None


def level_actors():
    """Every actor in the open level, whichever API this build prefers."""
    try:
        subsystem = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        return subsystem.get_all_level_actors()
    except Exception:
        return unreal.EditorLevelLibrary.get_all_level_actors()


def landscape_actors(actors=None):
    """Every landscape and landscape proxy in the open level."""
    actors = level_actors() if actors is None else actors
    kinds = tuple(k for k in (getattr(unreal, "Landscape", None),
                              getattr(unreal, "LandscapeProxy", None),
                              getattr(unreal, "LandscapeStreamingProxy", None)) if k is not None)
    return [a for a in actors if isinstance(a, kinds)]


def probe_api(log):
    """
    Which landscape-creation and instance-scattering APIs THIS engine build exposes to Python.

    Asked because the answer decides the whole approach and cannot be looked up reliably: the function the
    Import dialog calls (ALandscape::Import) is C++ only, but several neighbouring entry points come and go
    between 5.x releases, and a build that happens to expose one of them turns the remaining UI step into a
    script. Guessing from documentation has already cost a round trip; dir() on the running editor has not.

    Prints, and returns (landscape_api, scatter_api) - whether a landscape can be built from a heightmap by
    script at all, and whether the fallback (scatter instances over the static-mesh ground we already have)
    is available.
    """
    log("api      : what this engine build exposes to Python")

    def probe(owner, name, label):
        present = owner is not None and hasattr(owner, name)
        log(f"           {'yes' if present else 'no ':<3}  {label}")
        return present

    landscape = getattr(unreal, "Landscape", None)
    proxy = getattr(unreal, "LandscapeProxy", None)
    # The two render-target importers are the only scripted way into an EXISTING landscape's height and
    # weight data. They cannot create one - the actor has no components until it has been imported once -
    # so on their own they turn the UI step into "New > Create" (a flat landscape, no file browsing and no
    # layer rows) instead of removing it.
    height_rt = probe(proxy, "landscape_import_heightmap_from_render_target",
                      "LandscapeProxy.landscape_import_heightmap_from_render_target")
    weight_rt = probe(proxy, "landscape_import_weightmap_from_render_target",
                      "LandscapeProxy.landscape_import_weightmap_from_render_target")
    creator = None
    for owner_name, method in (("LandscapeSubsystem", "import_landscape"),
                               ("LandscapeEditorSubsystem", "import_landscape"),
                               ("LandscapeEditorUtilities", "import_landscape"),
                               ("Landscape", "import_from_file"),
                               ("Landscape", "import_"),
                               ("Landscape", "import")):
        owner = getattr(unreal, owner_name, None)
        if owner is not None and hasattr(owner, method):
            creator = f"{owner_name}.{method}"
            break
    log(f"           {'yes' if creator else 'no ':<3}  a create-landscape-from-heightmap entry point"
        + (f" ({creator})" if creator else " (ALandscape::Import is C++ only)"))

    # Anything named like an import on the landscape classes, in case this build spells it differently than
    # any of the names guessed above. Cheap, and it is the one question a fixed list cannot answer.
    extra = []
    for owner_name in ("Landscape", "LandscapeProxy", "LandscapeSubsystem", "LandscapeEditorSubsystem"):
        owner = getattr(unreal, owner_name, None)
        if owner is None:
            continue
        for name in dir(owner):
            if "import" in name.lower() and not name.startswith("_"):
                entry = f"{owner_name}.{name}"
                if entry not in extra:
                    extra.append(entry)
    if extra:
        log("           every import-ish entry point found, for reference:")
        for entry in sorted(extra):
            log(f"             {entry}")

    hism = getattr(unreal, "HierarchicalInstancedStaticMeshComponent", None)
    scatter = hism is not None and hasattr(unreal, "Transform")
    log(f"           {'yes' if scatter else 'no ':<3}  HierarchicalInstancedStaticMeshComponent "
        f"(the fallback: scatter grass instances over the mesh ground, no landscape needed)")
    log("")
    return (bool(creator) or (height_rt and weight_rt and landscape is not None)), scatter


def explain_no_landscape(actors, log):
    """
    What IS in this level, when no landscape is.

    'No landscape found' has three quite different causes - wrong level open, nothing loaded, or a terrain
    built from static meshes rather than a UE Landscape - and they need opposite responses. A class histogram
    tells them apart in one look, so the report answers the question instead of raising it.
    """
    log(f"actors   : {len(actors)} in the open level, and none of them is a Landscape")
    if not actors:
        log("           an empty level means nothing is loaded. Open the course level (File > Open Level) "
            "and re-run")
        return
    kinds = {}
    for actor in actors:
        name = type(actor).__name__
        kinds[name] = kinds.get(name, 0) + 1
    log("           what is here:")
    for name, count in sorted(kinds.items(), key=lambda kv: -kv[1])[:14]:
        log(f"           {count:>6}  {name}")
    suspects = []
    for actor in actors:
        try:
            label = actor.get_actor_label()
        except Exception:
            continue
        if any(token in label.lower() for token in ("landscape", "terrain", "ground", "heightmap")):
            suspects.append(f"{label}  [{type(actor).__name__}]")
    if suspects:
        log("           actors named like terrain:")
        for entry in suspects[:10]:
            log(f"           {entry}")
        log("           if those are StaticMeshActors, this level's ground is meshes, not a UE Landscape - "
            "and landscape grass cannot drive it. See the note below")
    log("")
    log("what this means for grass. Landscape grass generates from a LANDSCAPE's weightmaps and cannot be "
        "driven by static-mesh ground, so the LGT_ grass types have nothing to grow on until a real "
        "Landscape exists in this level. The data for one is already exported - a full-extent 16-bit "
        "heightmap and a weightmap per layer - and the material to import it against is built by "
        "unreal_landscape_material.py. Creating the landscape has no API (ALandscape::Import is C++ only), "
        "but FILLING one does - so the manual part is only the empty landscape:")
    log("  1. Landscape mode (mode dropdown, top-left of the viewport) > New > Create New.")
    log("     Assign the landscape material FIRST so the layer rows appear, then click Create on every")
    log("     layer row (that makes the LayerInfo assets - no files to browse for), set the section size,")
    log("     component count, scale and location printed by unreal_landscape_material.py, and leave")
    log("     'Enable Edit Layers' OFF. Nothing here needs a heightmap file.")
    log("  2. Re-run unreal_import_level.py. Once a Landscape exists, it pushes the real heightmap and")
    log("     every weightmap in through render targets, byte-exact, with no dialog involved.")
    log("Once it exists, hide the chunk StaticMeshActors above - they occupy the same space as the new "
        "landscape and will hide its grass behind z-fighting terrain.")
    log("")
    probe_api(log)


def describe_material(material, log):
    """Print what kind of material this is and, for an instance, where its graph really lives."""
    if material is None:
        log("           material : NONE - the landscape has no material, which is why it may look grey")
        return None
    name = material.get_name()
    if isinstance(material, (getattr(unreal, "MaterialInstanceConstant", ()),
                             getattr(unreal, "MaterialInstance", ()))):
        parent = safe_get(material, "parent")
        base = None
        try:
            base = material.get_base_material()
        except Exception:
            pass
        log(f"           material : {name}  (a Material INSTANCE - it has no graph of its own)")
        log(f"           parent   : {parent.get_name() if parent else '?'}")
        log(f"           edit here: {base.get_name() if base else '?'}  <- add the grass node to THIS asset")
        return base or parent
    log(f"           material : {name}  (a Material - add the grass node directly to this asset)")
    return material


def layer_names(landscape):
    """The landscape's painted layer names, however this build exposes them."""
    found = []
    for field in ("editor_layer_settings", "target_layers"):
        settings = safe_get(landscape, field)
        if not settings:
            continue
        for entry in settings:
            info = safe_get(entry, "layer_info_object") or entry
            name = safe_get(info, "layer_name")
            if name is None:
                name = safe_get(entry, "layer_name")
            if name is not None and str(name) not in found:
                found.append(str(name))
        if found:
            break
    return found


def main():
    print(f"version  : {SCRIPT_VERSION}")
    everything = level_actors()
    actors = landscape_actors(everything)
    if not actors:
        explain_no_landscape(everything, print)
        # 0, not 1: this script only reports, and in the Unreal console a non-zero exit surfaces as a
        # SystemExit traceback that reads like the script crashed - which buries the diagnosis that IS
        # the output. Nothing consumes the exit code here.
        return 0
    print(f"landscape: {len(actors)} landscape actor(s) in this level")

    graphs, all_layers = [], []
    for actor in actors:
        print(f"  {actor.get_actor_label()}  [{type(actor).__name__}]")
        material = safe_get(actor, "landscape_material")
        graph = describe_material(material, print)
        if graph is not None and graph.get_path_name() not in [g.get_path_name() for g in graphs]:
            graphs.append(graph)
        hole = safe_get(actor, "landscape_hole_material")
        if hole is not None:
            print(f"           hole mat : {hole.get_name()}")
        for name in layer_names(actor):
            if name not in all_layers:
                all_layers.append(name)

    print()
    if all_layers:
        print(f"layers   : {len(all_layers)} on the landscape - {', '.join(sorted(all_layers))}")
        expected = ["FAIRWAY", "FAIRWAYBUNKER", "GREEN", "HEAVYROUGH", "LIGHTROUGH"]
        upper = {name.upper(): name for name in all_layers}
        missing = [name for name in expected if name not in upper]
        if missing:
            print(f"MISMATCH : the grass types expect {', '.join(missing)}, which the landscape does not "
                  f"have under that name. A Landscape Layer Sample matches by name, so those entries would "
                  f"generate nothing. Compare against the list above before wiring")
        else:
            print("match    : every layer the grass types need exists on the landscape, spelled the same")
            for name in expected:
                if upper[name] != name:
                    print(f"           note: the landscape spells it {upper[name]!r}, not {name!r} - use the "
                          f"landscape's spelling in the Layer Sample node")
    else:
        print("layers   : could not read the layer list from this build. Check them in the Landscape mode "
              "Paint tab instead - the target layer names are listed there")

    print()
    print(f"edit     : {len(graphs)} material graph(s) to change:")
    for graph in graphs:
        print(f"           {graph.get_path_name()}")
    print()
    print("Then, once, in that material:")
    print("  1. Add a 'Landscape Grass Output' node (right-click, search 'grass output').")
    print("  2. On the node's details, expand 'Grass Types' and add one entry per layer below.")
    print("  3. Set each entry's Grass Type asset, and type its Name to match the layer.")
    print("  4. Add a 'Landscape Layer Sample' node per layer, set Parameter Name to the layer name,")
    print("     and connect its output to that entry's input pin on the grass output node.")
    print("  5. Apply, Save. Grass generates where the layer is painted; nothing is stored in the level.")
    print()
    print("note     : the grass output node is a leaf - it does not touch the pins that draw the course, so "
          "adding it cannot make the existing material render differently. If you want a safety net anyway, "
          "duplicate the material first and point the landscape at the copy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
