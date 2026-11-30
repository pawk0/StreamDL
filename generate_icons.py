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

def generate_icon(size: int) -> bytes:
    pixels: list[tuple[int, int, int, int]] = []
    center_x = size / 2.0
    center_y = size / 2.0
    radius = size * 0.46

    for y in range(size):
        for x in range(size):
            dx = x - center_x
            dy = y - center_y
            dist = math.sqrt(dx * dx + dy * dy)

            # Corner rounded rectangle / circle mask
            if dist <= radius:
                # Gradient background (Violet to Cyan)
                factor = (x + y) / (2.0 * size)
                r = int(99 + (6 - 99) * factor)
                g = int(102 + (182 - 102) * factor)
                b = int(241 + (212 - 241) * factor)
                a = 255

                # Draw Play triangle inside
                # Normalized coords in [-1, 1] relative to inner circle
                nx = (x - center_x) / (size * 0.35)
                ny = (y - center_y) / (size * 0.35)

                # Triangle pointing right: nx >= -0.5, ny >= -0.7*(nx + 0.8), ny <= 0.7*(nx + 0.8), nx <= 0.7
                if -0.35 <= nx <= 0.6 and abs(ny) <= 0.9 * (0.6 - nx):
                    r, g, b, a = 255, 255, 255, 255

                pixels.append((r, g, b, a))
            else:
                # Transparent outside
                pixels.append((0, 0, 0, 0))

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
    for s in [16, 48, 128]:
        path = icons_dir / f"icon{s}.png"
        path.write_bytes(generate_icon(s))
        print(f"Generated {path} ({s}x{s})")

    favicon_sizes = [16, 32, 48]
    favicon = root / "server" / "static" / "favicon.ico"
    favicon.write_bytes(create_ico({s: generate_icon(s) for s in favicon_sizes}))
    print(f"Generated {favicon} ({', '.join(f'{s}x{s}' for s in favicon_sizes)})")


if __name__ == "__main__":
    main()
