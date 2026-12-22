"""WCAG contrast measurement for the browser tests."""

# Contrast ratio of an element's text against the colours behind it, opacity included.
# A linear gradient counts as its first colour: the lightest stop of our buttons, the tint of our banners.
CONTRAST_JS = r"""el => {
  const parse = s => { const m = s.match(/[\d.]+/g).map(Number); return [m[0], m[1], m[2], m[3] ?? 1]; };
  const over = (a, b) => [0, 1, 2].map(i => a[i] * a[3] + b[i] * (1 - a[3]));
  const lum = c => { const f = c.map(v => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * f[0] + 0.7152 * f[1] + 0.0722 * f[2]; };
  const chain = []; for (let e = el; e; e = e.parentElement) chain.unshift(e);
  let bg = [0, 0, 0], opacity = 1;
  for (const e of chain) {
    const s = getComputedStyle(e);
    bg = over(parse(s.backgroundColor), bg);
    if (s.backgroundImage.startsWith('linear-gradient')) bg = over(parse(s.backgroundImage.match(/rgba?\([^)]*\)/)[0]), bg);
    opacity *= s.opacity;
  }
  const color = parse(getComputedStyle(el).color); color[3] *= opacity;
  const [hi, lo] = [lum(over(color, bg)), lum(bg)].sort((a, b) => b - a);
  return (hi + 0.05) / (lo + 0.05);
}"""
