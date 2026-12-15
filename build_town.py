#!/usr/bin/env python3
"""
Builds a Minecraft Bedrock world from OpenStreetMap geometry.

Input:
  map.osm.xml
  input world directory (extracted from .mcworld)

Output:
  Teykovo.mcworld

This is a first-pass procedural conversion. OSM footprints and road geometry
are placed at an approximate scale; it does not reproduce satellite imagery.
"""

from __future__ import annotations

import math
import os
import sys
import zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict

import amulet
from amulet.api.block import Block

OSM_FILE = "map.osm.xml"
OUTPUT_FILE = "Teykovo.mcworld"
DIMENSION = "minecraft:overworld"

# Centre of Teykovo. Approximate scale: 1 block = 2 metres.
CENTER_LAT = 56.8585
CENTER_LON = 40.5403
METRES_TO_BLOCKS = 0.5
GROUND_Y = 64

# Amulet's universal block palette translates these to the target world format.
PALETTE_VERSION = ("bedrock", (1, 21, 0))


def project(lat: float, lon: float) -> tuple[int, int]:
    x = (lon - CENTER_LON) * 111320.0 * math.cos(math.radians(CENTER_LAT))
    z = (CENTER_LAT - lat) * 111320.0
    return round(x * METRES_TO_BLOCKS), round(z * METRES_TO_BLOCKS)


def raster_line(a: tuple[int, int], b: tuple[int, int]):
    x1, z1 = a
    x2, z2 = b
    dx, dz = abs(x2 - x1), abs(z2 - z1)
    sx = 1 if x1 < x2 else -1
    sz = 1 if z1 < z2 else -1
    err = dx - dz
    while True:
        yield x1, z1
        if x1 == x2 and z1 == z2:
            break
        e2 = 2 * err
        if e2 > -dz:
            err -= dz
            x1 += sx
        if e2 < dx:
            err += dx
            z1 += sz


def point_in_polygon(poly, x: float, z: float) -> bool:
    inside = False
    j = len(poly) - 1
    for i, (xi, zi) in enumerate(poly):
        xj, zj = poly[j]
        if ((zi > z) != (zj > z)):
            cross_x = (xj - xi) * (z - zi) / ((zj - zi) or 1e-12) + xi
            if x < cross_x:
                inside = not inside
        j = i
    return inside


def read_osm():
    root = ET.parse(OSM_FILE).getroot()
    nodes = {
        node.attrib["id"]: (float(node.attrib["lat"]), float(node.attrib["lon"]))
        for node in root.findall("node")
    }

    roads = []
    buildings = []
    for way in root.findall("way"):
        tags = {tag.attrib["k"]: tag.attrib["v"] for tag in way.findall("tag")}
        refs = [nd.attrib["ref"] for nd in way.findall("nd")]
        coords = [project(*nodes[ref]) for ref in refs if ref in nodes]
        if len(coords) < 2:
            continue

        if "building" in tags and len(coords) >= 4:
            if coords[0] == coords[-1]:
                coords = coords[:-1]
            if len(coords) >= 3:
                buildings.append((coords, tags))

        highway = tags.get("highway")
        if highway and highway not in {
            "footway", "path", "steps", "bridleway", "cycleway",
            "pedestrian", "corridor"
        }:
            roads.append((coords, highway, tags))

    return roads, buildings


def main(world_dir: str):
    if not os.path.isdir(world_dir):
        raise SystemExit(f"World directory not found: {world_dir}")
    if not os.path.isfile(OSM_FILE):
        raise SystemExit(f"OSM file not found: {OSM_FILE}")

    roads, buildings = read_osm()
    if not roads and not buildings:
        raise SystemExit("OSM file contains no usable road or building geometry.")

    print(f"OSM loaded: {len(roads)} road ways, {len(buildings)} building footprints")

    level = amulet.load_level(world_dir)
    block_ids = {}

    def block_id(name: str):
        if name not in block_ids:
            block_ids[name] = level.block_palette.get_add_block(
                Block("universal_minecraft", name)
            )
        return block_ids[name]

    blocks = {
        "grass": block_id("grass_block"),
        "dirt": block_id("dirt"),
        "asphalt": block_id("gray_concrete"),
        "brick": block_id("bricks"),
        "stone": block_id("stone_bricks"),
        "white": block_id("white_concrete"),
        "wood": block_id("oak_planks"),
        "glass": block_id("glass"),
        "roof": block_id("brick_stairs"),
    }

    # Cache chunks, and create the minimum terrain footprint needed by OSM.
    chunks = {}

    def get_chunk(cx: int, cz: int):
        key = (cx, cz)
        if key not in chunks:
            if level.has_chunk(cx, cz, DIMENSION):
                chunks[key] = level.get_chunk(cx, cz, DIMENSION)
            else:
                chunks[key] = level.create_chunk(cx, cz, DIMENSION)
            chunks[key].changed = True
        return chunks[key]

    def set_block(x: int, y: int, z: int, palette_id: int):
        cx, cz = x // 16, z // 16
        chunk = get_chunk(cx, cz)
        chunk.blocks[x - cx * 16, y, z - cz * 16] = palette_id

    all_points = [p for coords, _, _ in roads for p in coords]
    all_points += [p for poly, _ in buildings for p in poly]
    min_x = min(p[0] for p in all_points) - 12
    max_x = max(p[0] for p in all_points) + 12
    min_z = min(p[1] for p in all_points) - 12
    max_z = max(p[1] for p in all_points) + 12

    # Lay a continuous grass/dirt base only in the mapped OSM bounding rectangle.
    # This can be a large region; process in chunk-sized units.
    for cx in range(min_x // 16, max_x // 16 + 1):
        for cz in range(min_z // 16, max_z // 16 + 1):
            chunk = get_chunk(cx, cz)
            for lx in range(16):
                for lz in range(16):
                    chunk.blocks[lx, GROUND_Y - 1, lz] = blocks["dirt"]
                    chunk.blocks[lx, GROUND_Y, lz] = blocks["grass"]

    # Roads follow OSM centre lines, with width based on road class.
    road_count = 0
    for coords, highway, tags in roads:
        width = 5 if highway in {"motorway", "trunk", "primary", "secondary"} else 3
        if highway in {"residential", "unclassified", "service"}:
            width = 3
        radius = max(1, width // 2)
        for start, end in zip(coords, coords[1:]):
            for x, z in raster_line(start, end):
                for ox in range(-radius, radius + 1):
                    for oz in range(-radius, radius + 1):
                        if ox * ox + oz * oz <= radius * radius + 1:
                            set_block(x + ox, GROUND_Y + 1, z + oz, blocks["asphalt"])
        road_count += 1

    # Construct building footprints with varied heights and wall materials.
    material_cycle = [blocks["brick"], blocks["stone"], blocks["white"], blocks["wood"]]
    building_count = 0
    for poly, tags in buildings:
        xs = [p[0] for p in poly]
        zs = [p[1] for p in poly]
        width = max(xs) - min(xs)
        depth = max(zs) - min(zs)
        if width < 1 or depth < 1 or width > 180 or depth > 180:
            continue

        try:
            floors = int(float(tags.get("building:levels", "0")))
        except ValueError:
            floors = 0
        if floors <= 0:
            kind = tags.get("building", "")
            floors = 5 if kind in {"apartments", "residential"} and max(width, depth) > 8 else 2
        floors = max(1, min(floors, 10))
        wall_height = floors * 3
        wall = material_cycle[building_count % len(material_cycle)]

        for x in range(min(xs), max(xs) + 1):
            for z in range(min(zs), max(zs) + 1):
                if not point_in_polygon(poly, x + 0.5, z + 0.5):
                    continue

                # Solid walls, with regular window bands on the outer facade.
                for y in range(GROUND_Y + 2, GROUND_Y + 1 + wall_height):
                    on_edge = (
                        x == min(xs) or x == max(xs) or
                        z == min(zs) or z == max(zs)
                    )
                    if on_edge and y % 3 == 0 and (x + z) % 2 == 0:
                        set_block(x, y, z, blocks["glass"])
                    else:
                        set_block(x, y, z, wall)

                set_block(x, GROUND_Y + 2 + wall_height, z, blocks["roof"])

        building_count += 1

    # Persist changes and export a standard Bedrock .mcworld ZIP.
    level.save()
    level.close()

    with zipfile.ZipFile(OUTPUT_FILE, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for root, _, files in os.walk(world_dir):
            for filename in files:
                full_path = os.path.join(root, filename)
                archive.write(full_path, os.path.relpath(full_path, world_dir))

    print(
        f"World generated: {road_count} road ways, "
        f"{building_count} building footprints, {len(chunks)} chunks."
    )
    print(f"Output: {OUTPUT_FILE}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python build_town.py <extracted_world_directory>")
    main(sys.argv[1])
