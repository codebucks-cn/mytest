"""
Summarise a .level.json: what got recorded, what did not, and what is placing the things you cannot see.

Plain Python - no Unreal, no Blender, no dependencies. Run it against a manifest when the rebuilt level is
missing content that the mesh stage clearly exported:

    python level_summary.py <out_gui>/level/.../<map>.level.json

The four sections answer four different questions:

  Counts        - what the exporter thinks it found. `InstancedComponents: 0` on a course that obviously
                  has painted foliage is the signal that the trees are not being recorded as instances.
  Unresolved    - components the exporter SAW but could not record, grouped by class and reason. This is
                  the section that matters most for missing foliage: an InstancedStaticMeshComponent whose
                  mesh reference failed is logged here together with its instance count, so "3 components
                  we dropped" and "40,000 trees we dropped" are distinguishable.
  Blueprints    - by class, with counts. A course that places its vegetation through Blueprint actors will
                  show it here, and that content is NOT recoverable from cooked data: only the class name
                  and the transform survive, never the component tree the construction script builds.
  Placements    - the meshes actually placed, most-used first, plus a tally of how many placements look
                  like vegetation by name. If the tree meshes appear here, they ARE being placed and the
                  problem is elsewhere (scale, transform, or the import step).
"""

import argparse
import collections
import json
import os
import sys

# Substrings that mark a mesh as vegetation. Deliberately broad - this is a diagnostic tally, not a
# decision that changes any output, so a false positive costs nothing and a miss hides the answer.
FOLIAGE_HINTS = ("tree", "grass", "plant", "leaf", "leaves", "bush", "blackberry", "raspberry",
                 "foliage", "oak", "pine", "birch", "shrub", "fern", "flower", "weed")

# Class-name substrings the Level stage's switch reaches, one way or another: the four component cases plus
# the actor passes (lights/atmosphere, landscape, and anything ending _C as a Blueprint).
HANDLED_HINTS = ("staticmeshcomponent", "splinemeshcomponent", "decalcomponent", "landscapeproxy")

# Kept in step with LevelManifest.SkipClasses - realized-but-uninteresting classes, so they do not show up
# as suspects. Anything added there and not here shows as "NOT handled", which is a harmless false alarm.
SKIPPED_CLASSES = {"landscapecomponent", "landscapeheightfieldcollisioncomponent",
                   "landscapematerialinstanceconstant", "landscapesplinesegment",
                   "landscapesplinecontrolpoint", "landscapesplinescomponent", "texture2d", "model",
                   "materialinstancedynamic", "navigationsystemmoduleconfig"}


def parse_args():
    p = argparse.ArgumentParser(prog="level_summary.py")
    p.add_argument("manifest", help="a .level.json written by the Level stage")
    p.add_argument("--top", type=int, default=20, help="how many rows per ranked section (default 20)")
    p.add_argument("--dump", metavar="CLASS",
                   help="print the richest captured component of this class in full and stop - the way to "
                        "actually read what a runtime-generation class was configured with")
    return p.parse_args()


def mesh_name(entry):
    package = ((entry.get("Mesh") or {}).get("Package") or "?")
    return package.replace("\\", "/").rsplit("/", 1)[-1]


def looks_like_foliage(name):
    low = name.lower()
    return any(h in low for h in FOLIAGE_HINTS)


def section(title):
    print()
    print(title)
    print("-" * len(title))


def main():
    args = parse_args()
    if not os.path.isfile(args.manifest):
        sys.exit(f"not a file: {args.manifest}")
    with open(args.manifest, "r", encoding="utf-8") as handle:
        data = json.load(handle)

    print(f"manifest : {args.manifest}")
    print(f"umap     : {data.get('Umap')}")

    if args.dump:
        # Richest rather than first: components of the same class differ in how much they had overridden,
        # and a stripped-down one would understate what the class carries.
        def weight(entry):
            payload = (entry.get("Properties") or {})
            inner = payload.get("Properties") if isinstance(payload, dict) else None
            return len(inner) if isinstance(inner, dict) else 0

        pool = [e for e in (data.get("OtherComponents") or [])
                if str(e.get("Class") or "").lower() == args.dump.lower()]
        if not pool:
            classes = sorted({str(e.get("Class")) for e in (data.get("OtherComponents") or [])})
            sys.exit(f"no captured component of class {args.dump!r}. Available: {', '.join(classes)}")
        print()
        print(json.dumps(max(pool, key=weight), indent=2)[:200_000])
        return 0

    section("Counts")
    for key, value in (data.get("Counts") or {}).items():
        print(f"  {key:<20} {value}")

    # ---- Unresolved: grouped, and carrying the instance counts ------------------------------------
    unresolved = data.get("Unresolved") or []
    section(f"Unresolved ({len(unresolved)})")
    if not unresolved:
        print("  (none)")
    else:
        groups = collections.Counter()
        instances = collections.Counter()
        for entry in unresolved:
            key = (entry.get("Class") or "?", entry.get("Reason") or "?")
            groups[key] += 1
            instances[key] += entry.get("InstanceCount") or 0
        owners = collections.defaultdict(collections.Counter)
        templates = collections.defaultdict(collections.Counter)
        for entry in unresolved:
            key = (entry.get("Class") or "?", entry.get("Reason") or "?")
            # Written by newer builds of the Level stage only, so an older manifest just shows less.
            owner = entry.get("Outer")
            if owner:
                owners[key][str(owner).rsplit(".", 1)[-1]] += 1
            note = entry.get("Template")
            if note:
                templates[key][str(note)] += 1
        for (cls, reason), count in groups.most_common():
            lost = instances[(cls, reason)]
            tail = f"   <-- {lost:,} instance(s) lost" if lost else ""
            print(f"  {count:>5}x  {cls}  [{reason}]{tail}")
            # Where the template lookup stopped is the actionable half: "template package missing" is a
            # mounting problem, "not in <package>" is a name-matching one, and "is native" means the
            # component genuinely never had a mesh and nothing was lost.
            for note, n in templates[(cls, reason)].most_common(4):
                print(f"          {n:>4}x  {note}")
            for owner, n in owners[(cls, reason)].most_common(4):
                print(f"          owner: {n:>3}x  {owner}")

    # ---- Blueprints: the other place foliage hides -------------------------------------------------
    blueprints = data.get("Blueprints") or []
    section(f"Blueprints ({len(blueprints)}) - class + transform only, component trees are bytecode")
    if not blueprints:
        print("  (none)")
    else:
        by_class = collections.Counter(b.get("Class") or "?" for b in blueprints)
        for cls, count in by_class.most_common(args.top):
            flag = "  <-- vegetation?" if looks_like_foliage(str(cls)) else ""
            print(f"  {count:>5}x  {cls}{flag}")
        if len(by_class) > args.top:
            print(f"  ... and {len(by_class) - args.top} more class(es)")

    # ---- What actually got placed ------------------------------------------------------------------
    statics = data.get("StaticMeshes") or []
    instanced = data.get("InstancedMeshes") or []
    section(f"Placements: {len(statics)} static mesh(es), {len(instanced)} instanced component(s)")
    by_mesh = collections.Counter(mesh_name(e) for e in statics)
    for name, count in by_mesh.most_common(args.top):
        flag = "  <-- vegetation" if looks_like_foliage(name) else ""
        print(f"  {count:>5}x  {name}{flag}")
    if len(by_mesh) > args.top:
        print(f"  ... and {len(by_mesh) - args.top} more distinct mesh(es)")

    # ---- Components with no typed handler, kept as raw properties -----------------------------------
    #
    # Written by newer builds of the Level stage. These are the runtime-generation classes: their geometry
    # is built at load time so nothing can extract it, but the properties that drive them are here, and a
    # property count of zero versus fifty is the difference between "rebuildable by hand" and "not".
    others = data.get("OtherComponents") or []
    if others:
        section(f"Components with no typed handler ({len(others)}) - properties captured verbatim")
        by_cls = collections.Counter(o.get("Class") or "?" for o in others)
        # The captured blob is CUE4Parse's own UObject JSON, so its top level is Type/Name/Class/Outer/...
        # wrapper keys and the serialized UPROPERTYs sit one level down under "Properties". Counting the
        # top level gives every class the same 6-9 and says nothing; these are the names that matter.
        names = collections.defaultdict(collections.Counter)
        for other in others:
            payload = (other.get("Properties") or {})
            inner = payload.get("Properties") if isinstance(payload, dict) else None
            if isinstance(inner, dict):
                names[other.get("Class") or "?"].update(inner.keys())
        for cls, count in by_cls.most_common(args.top):
            seen = names.get(cls)
            if seen:
                shown = ", ".join(n for n, _ in seen.most_common(6))
                more = f" +{len(seen) - 6} more" if len(seen) > 6 else ""
                print(f"  {count:>5}x  {cls}\n            {shown}{more}")
            else:
                print(f"  {count:>5}x  {cls}\n            (no serialized properties - defaults only)")
        if len(by_cls) > args.top:
            print(f"  ... and {len(by_cls) - args.top} more class(es)")
        print()
        print("  --dump <Class> prints one of these in full")

    # ---- Instanced components that arrived with no instance array ----------------------------------
    #
    # These are recorded as one placement at the component's own transform (see LevelManifest's
    # InstancedWithoutInstanceData branch), which is better than nothing but is one tree where the game
    # had a forest. What they are matters: an instanced component holding a *tree* mesh with no instances
    # is a missing forest, while one holding a fence panel is a curiosity. In a cooked UE5 package the
    # transforms usually still exist - inside the instanced render-data blob CUE4Parse skips over - so this
    # list is the shortlist for what recovering that blob would actually buy.
    stripped = [e for e in statics if e.get("InstancedWithoutInstanceData")]
    if stripped:
        section(f"Instanced components with no instance array ({len(stripped)})")
        for name, count in collections.Counter(mesh_name(e) for e in stripped).most_common(args.top):
            flag = "  <-- vegetation" if looks_like_foliage(name) else ""
            print(f"  {count:>5}x  {name}{flag}")

    # ---- Every class in the package, and which of them the Level stage can actually do anything with ----
    #
    # This is the section that catches the failure no other one can see. The Level stage switches on the
    # deserialized C# type, so an export whose class CUE4Parse does not map to a known type comes back as a
    # plain UObject, matches no case, and is dropped without even reaching Unresolved. A class sitting here
    # with a big count and a "not handled" mark is content the manifest never mentions at all.
    #
    # The mark is decided by name, so read it as a lead and not a verdict: CUE4Parse walks the class's super
    # chain (through the .usmap when the class itself is unregistered), so a game-specific subclass whose
    # name shares nothing with its base still deserializes as that base and is handled after all.
    tally = data.get("ExportClassTally") or {}
    if tally:
        section(f"Export classes ({len(tally)} distinct) - what the package holds")
        for name, count in sorted(tally.items(), key=lambda kv: -kv[1])[:args.top]:
            mark = ""
            low = name.lower()
            if any(h in low for h in HANDLED_HINTS):
                mark = "  (handled)"
            elif low in SKIPPED_CLASSES:
                mark = "  (deliberately skipped)"
            elif "component" in low or low.startswith("bp_") or low.endswith("actor"):
                mark = "  <-- NOT handled by the Level stage"
            print(f"  {count:>5}x  {name}{mark}")
        if len(tally) > args.top:
            print(f"  ... and {len(tally) - args.top} more class(es)")

    foliage_placements = sum(c for n, c in by_mesh.items() if looks_like_foliage(n))
    foliage_meshes = sum(1 for n in by_mesh if looks_like_foliage(n))
    print()
    print(f"  vegetation-looking: {foliage_meshes} distinct mesh(es), "
          f"{foliage_placements:,} placement(s) of {len(statics):,}")
    if statics and not foliage_placements:
        print("  -> nothing vegetation-shaped is placed at all, so the trees are not in StaticMeshes;")
        print("     look at Unresolved and Blueprints above for where they went")
    return 0


if __name__ == "__main__":
    sys.exit(main())
