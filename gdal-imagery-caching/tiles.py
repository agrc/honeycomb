"""Web Mercator tile math, source footprints, warping and lossless reduction."""

import math

import numpy as np
from osgeo import gdal, ogr, osr

gdal.UseExceptions()
ogr.UseExceptions()
osr.UseExceptions()

HALF_WORLD = 20037508.342789244
TILE = 256
MAX_ZOOM = 20
CHUNK_ZOOM = 14
# Warp z20 pixels in z17-sized blocks (8x8 tiles) to amortize per-warp overhead.
BLOCK_ZOOM = 17
# Reduce tasks own z8 subtrees (z13..z8); the single top task builds z7..z0.
SPLIT_ZOOM = 8
# Candidate halo so resampling kernels near tile edges see neighbouring sources.
HALO_METRES = 2.0
EDGE_POINTS = 64
RESAMPLING = "average"


def tile_bounds(z, x, y):
    size = 2 * HALF_WORLD / (1 << z)
    left = -HALF_WORLD + x * size
    top = HALF_WORLD - y * size
    return left, top - size, left + size, top


def children(z, x, y):
    return [(z + 1, 2 * x + dx, 2 * y + dy) for dy in (0, 1) for dx in (0, 1)]


def ancestor(z, x, y, zoom):
    shift = z - zoom
    return zoom, x >> shift, y >> shift


def morton(x, y):
    key = 0
    for bit in range(32):
        key |= ((x >> bit) & 1) << (2 * bit) | ((y >> bit) & 1) << (2 * bit + 1)
    return key


def _web_mercator():
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def validity(dataset):
    """Describe how GDAL's warper will decide which source pixels are valid."""
    bands = [dataset.GetRasterBand(i) for i in range(1, dataset.RasterCount + 1)]
    if bands[-1].GetColorInterpretation() == gdal.GCI_AlphaBand:
        return "alpha"
    flags = bands[0].GetMaskFlags()
    if flags & gdal.GMF_PER_DATASET and not flags & (gdal.GMF_ALL_VALID | gdal.GMF_ALPHA):
        return "mask"
    if any(band.GetNoDataValue() is not None for band in bands):
        return "nodata"
    return "none"


def footprint(dataset):
    """Return the raster extent as a densified EPSG:3857 polygon."""
    spatial_ref = dataset.GetSpatialRef()
    transform = dataset.GetGeoTransform(can_return_null=True)
    if spatial_ref is None or transform is None:
        raise ValueError("Source has no georeferencing")
    if transform[2] or transform[4] or transform[1] <= 0 or transform[5] >= 0:
        raise ValueError("Source must be a north-up raster")
    if dataset.RasterCount not in (3, 4) or any(
        dataset.GetRasterBand(i).DataType != gdal.GDT_Byte
        for i in range(1, dataset.RasterCount + 1)
    ):
        raise ValueError("Source must be 3-band RGB or 4-band RGBA Byte imagery")
    width, height = dataset.RasterXSize, dataset.RasterYSize
    pixels = [(i / EDGE_POINTS * width, 0) for i in range(EDGE_POINTS)]
    pixels += [(width, i / EDGE_POINTS * height) for i in range(EDGE_POINTS)]
    pixels += [(width - i / EDGE_POINTS * width, height) for i in range(EDGE_POINTS)]
    pixels += [(0, height - i / EDGE_POINTS * height) for i in range(EDGE_POINTS)]
    points = [
        (transform[0] + px * transform[1], transform[3] + py * transform[5])
        for px, py in pixels
    ]
    source = spatial_ref.Clone()
    source.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    convert = osr.CoordinateTransformation(source, _web_mercator())
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for x, y, *_ in convert.TransformPoints(points):
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("Source footprint cannot be projected to EPSG:3857")
        ring.AddPoint_2D(x, y)
    ring.CloseRings()
    polygon = ogr.Geometry(ogr.wkbPolygon)
    polygon.AddGeometry(ring)
    minx, maxx, miny, maxy = polygon.GetEnvelope()
    if not (-HALF_WORLD <= minx < maxx <= HALF_WORLD and -HALF_WORLD <= miny < maxy <= HALF_WORLD):
        raise ValueError("Source footprint is outside the Web Mercator grid")
    return polygon


def _box(minx, miny, maxx, maxy):
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for x, y in ((minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy), (minx, miny)):
        ring.AddPoint_2D(x, y)
    box = ogr.Geometry(ogr.wkbPolygon)
    box.AddGeometry(ring)
    return box


def covering_tiles(polygon, zoom, halo=HALO_METRES):
    """Yield tiles whose halo-expanded bounds intersect the footprint polygon."""
    minx, maxx, miny, maxy = polygon.GetEnvelope()
    n = 1 << zoom
    size = 2 * HALF_WORLD / n
    x0 = max(0, math.floor((minx - halo + HALF_WORLD) / size))
    x1 = min(n - 1, math.floor((maxx + halo + HALF_WORLD) / size))
    y0 = max(0, math.floor((HALF_WORLD - maxy - halo) / size))
    y1 = min(n - 1, math.floor((HALF_WORLD - miny + halo) / size))
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            left, bottom, right, top = tile_bounds(zoom, x, y)
            if polygon.Intersects(_box(left - halo, bottom - halo, right + halo, top + halo)):
                yield x, y


def warp_block(datasets, z, x, y, zoom):
    """Warp sources into an RGBA array covering tile z/x/y at the given zoom.

    Later datasets overwrite earlier ones only where their alpha band, per-dataset
    mask or (all-bands) nodata marks pixels valid. Sources without any of these
    are valid across their whole extent, so genuine black pixels stay opaque.
    """
    pixels = TILE << (zoom - z)
    result = gdal.Warp(
        "",
        datasets,
        format="MEM",
        outputBounds=tile_bounds(z, x, y),
        width=pixels,
        height=pixels,
        dstSRS="EPSG:3857",
        resampleAlg=RESAMPLING,
        dstAlpha=True,
        outputType=gdal.GDT_Byte,
        warpOptions=["UNIFIED_SRC_NODATA=YES"],
        multithread=False,
    )
    if result is None or result.RasterCount != 4:
        raise RuntimeError(f"Warp failed for {z}/{x}/{y}")
    return result.ReadAsArray()


def split(block):
    """Split a (4, 2n, 2n) array into four quadrants in children() order."""
    half = block.shape[1] // 2
    return [
        block[:, dy * half:(dy + 1) * half, dx * half:(dx + 1) * half]
        for dy in (0, 1) for dx in (0, 1)
    ]


def combine(quadrants):
    """Mosaic four (4, n, n) arrays (or None) and halve to one alpha-weighted tile."""
    present = [q for q in quadrants if q is not None]
    if not present:
        return None
    size = present[0].shape[1]
    mosaic = np.zeros((4, 2 * size, 2 * size), dtype=np.uint8)
    for (dy, dx), quadrant in zip(((0, 0), (0, 1), (1, 0), (1, 1)), quadrants):
        if quadrant is not None:
            mosaic[:, dy * size:(dy + 1) * size, dx * size:(dx + 1) * size] = quadrant
    return halve(mosaic)


def halve(rgba):
    """2x2 alpha-weighted average so transparent pixels do not darken edges."""
    alpha = rgba[3].astype(np.uint32)
    weight = alpha[0::2, 0::2] + alpha[1::2, 0::2] + alpha[0::2, 1::2] + alpha[1::2, 1::2]
    out = np.empty((4, *weight.shape), dtype=np.uint8)
    for band in range(3):
        weighted = rgba[band].astype(np.uint32) * alpha
        total = (
            weighted[0::2, 0::2] + weighted[1::2, 0::2]
            + weighted[0::2, 1::2] + weighted[1::2, 1::2]
        )
        out[band] = np.where(weight > 0, (total + weight // 2) // np.maximum(weight, 1), 0)
    out[3] = (weight + 2) // 4
    return out


def is_empty(rgba):
    return rgba is None or not rgba[3].any()


def encode(rgba, *, lossless=False):
    """Encode a tile: None when empty, JPEG when fully opaque, PNG otherwise."""
    if is_empty(rgba):
        return None
    opaque = not lossless and bool((rgba[3] == 255).all())
    bands = 3 if opaque else 4
    memory = gdal.GetDriverByName("MEM").Create("", TILE, TILE, bands, gdal.GDT_Byte)
    for band in range(bands):
        memory.GetRasterBand(band + 1).WriteArray(rgba[band])
    if not opaque:
        memory.GetRasterBand(4).SetColorInterpretation(gdal.GCI_AlphaBand)
    path = f"/vsimem/tile-{id(memory)}.{'jpg' if opaque else 'png'}"
    driver = gdal.GetDriverByName("JPEG" if opaque else "PNG")
    options = ["QUALITY=85"] if opaque else []
    try:
        driver.CreateCopy(path, memory, options=options)
        handle = gdal.VSIFOpenL(path, "rb")
        try:
            gdal.VSIFSeekL(handle, 0, 2)
            size = gdal.VSIFTellL(handle)
            gdal.VSIFSeekL(handle, 0, 0)
            # GDAL returns a bytearray, which google-cloud-storage rejects.
            data = bytes(gdal.VSIFReadL(1, size, handle))
        finally:
            gdal.VSIFCloseL(handle)
    finally:
        _unlink(path)
        _unlink(path + ".aux.xml")
    return data, "image/jpeg" if opaque else "image/png"


def decode(data):
    """Decode a lossless RGBA PNG tile into a (4, 256, 256) array."""
    path = f"/vsimem/decode-{id(data)}.png"
    gdal.FileFromMemBuffer(path, data)
    try:
        dataset = gdal.Open(path)
        if dataset.RasterCount != 4 or dataset.RasterXSize != TILE or dataset.RasterYSize != TILE:
            raise ValueError("Expected a 256x256 RGBA tile")
        array = dataset.ReadAsArray()
        dataset = None
        return array
    finally:
        _unlink(path)


def _unlink(path):
    if gdal.VSIStatL(path) is not None:
        gdal.Unlink(path)
