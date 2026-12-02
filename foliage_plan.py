"""
Reads the FoliageType JSONs and the landscape weightmaps and says what a grass scatter would actually do.

Run this before scattering anything:

    python foliage_plan.py --foliage-root out_gui/foliage --landscape-root out_gui/landscape \
                           --level-root out_gui/level

This game's grass is not cooked as instances - a GZMassiveGrassComponent names a FoliageType and the
landscape, and the engine generates the instances at load time from the landscape weightmaps. Both inputs
survive, so the scatter is reconstructible; what does NOT survive is the exact positions, which come from a
runtime seed. So this is a faithful reconstruction of *what, where and how much*, and an invention of
*precisely which blade goes where*. That distinction is why this tool reports before it builds.

What it answers:

  which mesh   - the FoliageType's Mesh reference, and whether the mesh stage actually exported it
  which layer  - the weightmap layer the type scatters on, matched from the type's name, with the
                 evidence for the match printed so a wrong guess is visible rather than silent
  how many     - instance count from the type's own Density and the layer's painted area, which is the
                 number that decides whether this is a good idea before Unreal finds out for you

Plain Python, no Blender, no Unreal: it reads JSON and PNG headers only.
"""

import argparse
import glob
import json
import os
import struct
import sys
import zlib

# uu^2 that UE's foliage Density is quoted per: "instances per 1000x1000 units", i.e. per 100 m^2.
DENSITY_AREA = 1000.0 * 1000.0

# Course-surface tokens, longest first so HEAVYROUGH is not matched as ROUGH. A FoliageType's name is the
# only link back to the layer it belongs to - the component records the type and the landscape, never the
# layer - so this is a name match, and every one it makes gets printed with the token that made it.
SURFACE_TOKENS = (
    "heavyrough", "lightrough", "fairwayside", "greenbunker", "fairwaybunker",
    "fairway", "rough", "green", "bunker", "apron", "tee", "base", "water", "road",
)


def parse_args():
    p = argparse.ArgumentParser(prog="foliage_plan.py")
    p.add_argument("--foliage-root", required=True, help="output of --types foliage")
    p.add_argument("--landscape-root", help="output of --types landscape (chunk .glb + weightmap PNGs)")
    p.add_argument("--mesh-root", help="output of --types mesh, to confirm each type's mesh exported")
    p.add_argument("--level-root", help="output of --types level, for the landscape's quad scale")
    p.add_argument("--density-scale", type=float, default=1.0,
                   help="multiply every type's density by this (default 1). The honest number first, then "
                        "decide: 0.25 is a common compromise between looking right and running")
    return p.parse_args()


def png_size(path):
    """(width, height) from a PNG's IHDR, without decoding it."""
    with open(path, "rb") as handle:
        header = handle.read(24)
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", header[16:24])


def png_gray_coverage(path, threshold=0.25):
    """
    Fraction of a weightmap's pixels painted above `threshold`, or None if it cannot be read.

    Decoded here rather than estimated because painted area is what decides the instance count, and a
    layer that covers 4% of the course versus 40% is a ten-fold difference in the answer. Only the
    8-bit greyscale / RGB / RGBA non-interlaced cases are handled - which is what the texture stage
    writes - and anything else returns None rather than a wrong number.
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read()
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        pos, idat, width, height, depth, colour = 8, bytearray(), 0, 0, 0, 0
        while pos < len(data):
            length, kind = struct.unpack(">I4s", data[pos:pos + 8])
            body = data[pos + 8:pos + 8 + length]
            if kind == b"IHDR":
                width, height, depth, colour = struct.unpack(">IIBB", body[:10])
            elif kind == b"IDAT":
                idat += body
            elif kind == b"IEND":
                break
            pos += 12 + length
        if depth != 8 or colour not in (0, 2, 6) or not width:
            return None

        channels = {0: 1, 2: 3, 6: 4}[colour]
        raw = zlib.decompress(bytes(idat))
        stride = width * channels
        painted, cutoff = 0, int(threshold * 255)
        previous = bytearray(stride)
        offset = 0
        for _ in range(height):
            filter_type = raw[offset]
            line = bytearray(raw[offset + 1:offset + 1 + stride])
            offset += 1 + stride
            # PNG line filters. Only these five exist; anything else is a corrupt file.
            if filter_type == 1:
                for i in range(channels, stride):
                    line[i] = (line[i] + line[i - channels]) & 0xFF
            elif filter_type == 2:
                for i in range(stride):
                    line[i] = (line[i] + previous[i]) & 0xFF
            elif filter_type == 3:
                for i in range(stride):
                    left = line[i - channels] if i >= channels else 0
                    line[i] = (line[i] + ((left + previous[i]) >> 1)) & 0xFF
            elif filter_type == 4:
                for i in range(stride):
                    a = line[i - channels] if i >= channels else 0
                    b = previous[i]
                    c = previous[i - channels] if i >= channels else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    predictor = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                    line[i] = (line[i] + predictor) & 0xFF
            elif filter_type != 0:
                return None
            for i in range(0, stride, channels):
                if line[i] > cutoff:
                    painted += 1
            previous = line
        return painted / float(width * height)
    except Exception:
        return None


def layer_for(type_name, available):
    """
    (layer, token) the type scatters on, or (None, None).

    Longest token first, so FT_BaseHeavyRoughGrassWind matches HEAVYROUGH rather than ROUGH - which would
    put rough grass across the fairways, look plausible, and be wrong.
    """
    lowered = type_name.lower()
    for token in SURFACE_TOKENS:
        if token not in lowered:
            continue
        # Exact, then prefix, then substring. Without that ordering FT_LowGrass_Fairway matched the
        # FAIRWAYBUNKER layer - the first layer alphabetically that merely contains "fairway" - which
        # would have put fairway grass in the bunkers and nowhere else, at 0.006% of the intended area.
        candidates = sorted(available)
        for test in (lambda l: l.lower() == token,
                     lambda l: l.lower().startswith(token),
                     lambda l: token in l.lower()):
            for layer in candidates:
                if test(layer):
                    return layer, token
    return None, None


def object_ref_name(value):
    if not isinstance(value, dict):
        return None
    name = value.get("ObjectName") or ""
    if "'" in name:
        name = name.split("'")[1] if name.count("'") >= 2 else name.split("'")[-1]
    return name.rsplit(".", 1)[-1] or None


def range_of(value, fallback=(1.0, 1.0)):
    if not isinstance(value, dict):
        return fallback
    return (float(value.get("Min", fallback[0])), float(value.get("Max", fallback[1])))


def load_types(root):
    """[(name, properties)] for every FoliageType JSON under root."""
    found = []
    for path in sorted(glob.glob(os.path.join(root, "**", "*.json"), recursive=True)):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                blob = json.load(handle)
        except Exception:
            continue
        if "FoliageType" not in str(blob.get("Type", "")) and "GrassType" not in str(blob.get("Type", "")):
            continue
        found.append((blob.get("Name") or os.path.splitext(os.path.basename(path))[0],
                      blob.get("Properties") or {}))
    return found


def weightmap_layers(landscape_root):
    """layer name -> [png paths], over every chunk folder."""
    layers = {}
    if not landscape_root:
        return layers
    for path in glob.glob(os.path.join(landscape_root, "**", "*.png"), recursive=True):
        name = os.path.splitext(os.path.basename(path))[0]
        for suffix in ("_layerinfo", "_layer"):
            if name.lower().endswith(suffix):
                name = name[: -len(suffix)]
                break
        else:
            continue  # heightmaps and baked textures are not layer masks
        layers.setdefault(name, []).append(path)
    return layers


def landscape_area(level_root):
    """
    (quad width, quad height, uu per quad) for the course, from the level manifest.

    The quad scale comes from the Landscape actor's own transform: MeshConverter builds landscape
    vertices in quad units and the actor's scale turns them into world units, which is exactly the
    factor needed to turn a painted-pixel fraction into square metres.
    """
    if not level_root:
        return None
    for path in glob.glob(os.path.join(level_root, "**", "*.level.json"), recursive=True):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
        except Exception:
            continue
        for entry in manifest.get("Landscapes") or []:
            extent = entry.get("QuadExtent") or {}
            transform = entry.get("Transform") or {}
            scale = (transform.get("Scale") or {}).get("X") or 100.0
            if extent.get("Width"):
                return float(extent["Width"]), float(extent["Height"]), float(scale)
    return None


def main():
    args = parse_args()
    types = load_types(args.foliage_root)
    if not types:
        sys.exit(f"no FoliageType JSON found under {args.foliage_root} - run --types foliage first")

    layers = weightmap_layers(args.landscape_root)
    meshes = set()
    if args.mesh_root:
        for path in glob.glob(os.path.join(args.mesh_root, "**", "*.glb"), recursive=True):
            meshes.add(os.path.splitext(os.path.basename(path))[0].lower())

    geometry = landscape_area(args.level_root)
    if geometry:
        quads_x, quads_y, uu_per_quad = geometry
        course_uu2 = quads_x * uu_per_quad * quads_y * uu_per_quad
        print(f"landscape : {quads_x:,.0f} x {quads_y:,.0f} quads at {uu_per_quad:g} uu "
              f"= {quads_x * uu_per_quad / 100:,.0f} x {quads_y * uu_per_quad / 100:,.0f} m")
    else:
        course_uu2 = None
        print("landscape : unknown extent (pass --level-root) - instance counts cannot be estimated")

    print(f"layers    : {len(layers)} weightmap layer(s)"
          + (f" - {', '.join(sorted(layers))}" if layers else ""))
    print(f"types     : {len(types)} foliage type(s)")
    print()

    total = 0
    for name, props in types:
        mesh = object_ref_name(props.get("Mesh"))
        density = float(props.get("Density") or 0.0) * args.density_scale
        layer, token = layer_for(name, layers)
        scale_x, scale_y = range_of(props.get("ScaleX")), range_of(props.get("ScaleZ"))
        slope = (props.get("GroundSlopeAngle") or {}).get("Max")
        cull = (props.get("CullDistance") or {}).get("Max")

        print(f"{name}")
        have = mesh and mesh.lower() in meshes if args.mesh_root else None
        state = "" if have is None else ("  [exported]" if have else "  [MESH NOT EXPORTED]")
        print(f"    mesh     {mesh or '(none)'}{state}")
        print(f"    density  {density:g} per 100 m^2"
              + (f"  (x{args.density_scale:g})" if args.density_scale != 1.0 else "")
              + f"   scaleXY {scale_x[0]:g}-{scale_x[1]:g}  scaleZ {scale_y[0]:g}-{scale_y[1]:g}")
        if slope is not None or cull is not None:
            print(f"    limits   slope <= {slope:g} deg" if slope is not None else "    limits   ", end="")
            print(f"   cull {cull:,.0f} uu" if cull is not None else "")

        # Density 0 is not a gap in the data - it is the type saying "I am not scattered procedurally".
        # These are the hand-painted ones, whose instances lived on the InstancedFoliageActor and were
        # not cooked, so no amount of scattering brings them back. Said plainly per type because 30-odd
        # of Aberdeen's 50 are trees in exactly this state.
        if density <= 0:
            print("    scatter  no - Density 0, so this type is hand-placed, and its instances are not "
                  "in the cooked data")
            print()
            continue

        if layer is None:
            print("    layer    NOT MATCHED - nothing will scatter for this type")
            print()
            continue

        # Averaged over every chunk mask, not read from the first one. Chunks are equal-sized, so a plain
        # mean is the course-wide fraction; sampling one chunk and extrapolating reported 55% heavy rough
        # across 4.7 km2 on Aberdeen, which is one chunk's fraction wearing the whole course's clothes.
        measured = [c for c in (png_gray_coverage(p) for p in sorted(layers[layer])) if c is not None]
        coverage = sum(measured) / len(measured) if measured else None
        print(f"    layer    {layer}  (matched on '{token}', {len(layers[layer])} chunk mask(s))")
        if coverage is None or course_uu2 is None:
            print("    count    unknown - need both --landscape-root and --level-root")
        else:
            # Coverage is measured on one chunk's mask, so it is that chunk's fraction rather than the
            # whole course's. Called an estimate for exactly that reason.
            area_uu2 = course_uu2 * coverage
            count = int(area_uu2 / DENSITY_AREA * density)
            total += count
            print(f"    count    ~{count:,} instance(s)   "
                  f"({coverage * 100:.1f}% of the course painted, {area_uu2 / 1e4:,.0f} m^2)")
        print()

    if total:
        print(f"total     ~{total:,} instance(s) at density x{args.density_scale:g}")
        print("            Unreal handles this as HISM, but the editor will feel it. If that number is")
        print("            uncomfortable, --density-scale 0.25 is the usual first move.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
