import math
import struct
import zlib
from pathlib import Path


def create_png(width: int, height: int, pixels: list[tuple[int, int, int, int]]) -> bytes:
    """Creates a raw RGBA PNG from a list of (R, G, B, A) pixels."""
    raw_data = bytearray()
    for y in range(height):
        raw_data.append(0)  # filter type 0 (None)
        for x in range(width):
            r, g, b, a = pixels[y * width + x]
            raw_data.extend([r, g, b, a])

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)

    png = bytearray(b'\x89PNG\r\n\x1a\n')
    # IHDR
    png.extend(chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0)))
    # IDAT
    compressed = zlib.compress(bytes(raw_data), level=9)
    png.extend(chunk(b'IDAT', compressed))
    # IEND
    png.extend(chunk(b'IEND', b''))
    return bytes(png)

# Samples per pixel edge; averaging them smooths the edges.
SUPERSAMPLE = 8
# Below this size the download arrow would be a blob, so only the play triangle is drawn.
MIN_ARROW_SIZE = 32


def in_triangle(x: float, y: float, left: float, right: float, center_y: float, half_height: float) -> bool:
    """Whether (x, y) is inside a triangle pointing right."""
    return left <= x <= right and abs(y - center_y) <= half_height * (right - x) / (right - left)


def in_glyph(x: float, y: float, with_arrow: bool) -> bool:
    """Whether (x, y), as fractions of the icon size, is inside the white play (and download) mark."""
    if not with_arrow:
        return in_triangle(x, y, 0.36, 0.80, 0.5, 0.28)
    if in_triangle(x, y, 0.27, 0.68, 0.44, 0.25):
        return True
    in_shaft = abs(x - 0.70) <= 0.035 and 0.56 <= y <= 0.72
    # The arrow head is the same triangle turned to point down.
    return in_shaft or in_triangle(y, x, 0.69, 0.82, 0.70, 0.115)


def generate_icon(size: int) -> bytes:
    """Draws the app icon: a white mark on a violet to cyan disc with a transparent outside."""
    pixels: list[tuple[int, int, int, int]] = []
    radius = 0.5 if size < MIN_ARROW_SIZE else 0.48
    with_arrow = size >= MIN_ARROW_SIZE
    offsets = [(i + 0.5) / SUPERSAMPLE for i in range(SUPERSAMPLE)]

    for y in range(size):
        for x in range(size):
            disc = glyph = 0
            for oy in offsets:
                for ox in offsets:
                    u, v = (x + ox) / size, (y + oy) / size
                    if math.hypot(u - 0.5, v - 0.5) <= radius:
                        disc += 1
                        glyph += in_glyph(u, v, with_arrow)
            if not disc:
                pixels.append((0, 0, 0, 0))
                continue

            factor = (x + y) / (2.0 * size)
            white = glyph / disc
            r, g, b = (
                round(start + (end - start) * factor + (255 - start - (end - start) * factor) * white)
                for start, end in ((99, 6), (102, 182), (241, 212))
            )
            pixels.append((r, g, b, round(255 * disc / SUPERSAMPLE**2)))

    return create_png(size, size, pixels)

def create_ico(images: dict[int, bytes]) -> bytes:
    """Packs PNG images (keyed by edge size) into a Windows ICO container."""
    header = struct.pack('<HHH', 0, 1, len(images))  # reserved, type 1 = icon, count
    entries = bytearray()
    data = bytearray()
    offset = len(header) + 16 * len(images)
    for size, png in sorted(images.items()):
        # Width/height of 0 means 256 in the ICO directory format.
        dim = 0 if size >= 256 else size
        entries.extend(struct.pack('<BBBBHHII', dim, dim, 0, 0, 1, 32, len(png), offset + len(data)))
        data.extend(png)
    return header + bytes(entries) + bytes(data)


def main() -> None:
    root = Path(__file__).parent

    icons_dir = root / "extension" / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)
    for s in [16, 32, 48, 128]:
        path = icons_dir / f"icon{s}.png"
        path.write_bytes(generate_icon(s))
        print(f"Generated {path} ({s}x{s})")

    favicon_sizes = [16, 32, 48]
    favicon = root / "server" / "static" / "favicon.ico"
    favicon.write_bytes(create_ico({s: generate_icon(s) for s in favicon_sizes}))
    print(f"Generated {favicon} ({', '.join(f'{s}x{s}' for s in favicon_sizes)})")


if __name__ == "__main__":
    main()
