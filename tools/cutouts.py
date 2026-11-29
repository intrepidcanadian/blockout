#!/usr/bin/env python3
"""Cut subjects out of reference images for Blockout's cutout objects.

    python3 tools/cutouts.py <src> [<src> ...] --out <dir> [--kind unit|building|player] [--model isnet-general-use]

Each <src> is an image or a folder of images (.png .jpg .jpeg .webp, not recursive). For each image it:

  1. removes the background with rembg (https://github.com/danielgatis/rembg),
  2. splits what is left into connected parts,
  3. finds a scale figure if there is one (a small, dark, human-shaped silhouette standing beside the subject,
     as in the studio unit renders) and measures the subject against it (the figure is taken as --ref-height m),
  4. writes the subject cropped to its bounds as a transparent PNG, with the scale figure removed.

Player turnaround sheets (--kind player) are split into one PNG per view: the full-body views along the top
(body-1, body-2, ... left to right) and the head views below them (head-1, ...).

Everything is listed in <out>/manifest.json, which "canvas import" reads to give each cutout its real height:

    { "cutouts": [ { "file": "unit/zergling.png", "name": "zergling", "kind": "unit", "source": "...",
                     "height": 1.1, "lift": 0, "scaleRef": true, "px": [w, h] } ] }

A player's body views also get an angle: which side of them the view shows, as the bearing of the camera from their
front (0 front, 90 their left side, -90 their right, 180 their back, ±45 three-quarter; null when unsure), read from
where the face is. "canvas import" uses these to swap a player's card to the view that matches the camera.

height is metres (null when there was nothing to measure against), lift is how far above the scale figure's feet
the subject's lowest point is (m; a flyer hovers), scaleRef says whether a figure was found. A contact sheet
<out>/<kind>/_preview.jpg shows every cutout on a checkerboard so bad cuts are easy to spot.

Where the measurement is missing or wrong (a scale figure in colour or in deep shadow is not found), set the height
by hand in <out>/overrides.json: { "valkyrie": { "height": 9 } }. Overrides survive reruns. CUTOUT_DEBUG=1 prints
each scale-figure candidate and why it was kept or not.

The originals are never changed. Rerunning skips images whose cutouts are newer than the source (--force redoes them).
"""

import argparse, json, os, re, sys, time
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage

EXTS = {'.png', '.jpg', '.jpeg', '.webp'}


def slug(s):
    return re.sub(r'[^a-z0-9]+', '-', s.lower()).strip('-')[:40] or 'cutout'


def components(alpha, min_frac):
    """Connected parts of the opaque area, biggest first: dicts with mask slice info."""
    solid = alpha > 127
    lab, n = ndimage.label(solid, structure=np.ones((3, 3)))
    if not n:
        return lab, []
    areas = ndimage.sum(solid, lab, range(1, n + 1))
    boxes = ndimage.find_objects(lab)
    total = solid.size
    out = []
    for i, (a, b) in enumerate(zip(areas, boxes), start=1):
        if a < total * min_frac:
            continue
        y0, y1, x0, x1 = b[0].start, b[0].stop, b[1].start, b[1].stop
        out.append({'label': i, 'area': int(a), 'box': (x0, y0, x1, y1), 'w': x1 - x0, 'h': y1 - y0})
    out.sort(key=lambda c: -c['area'])
    return lab, out


def is_scale_figure(c, rgb, lab, total, main):
    """A human scale figure: tall, narrow and small next to the subject. Either a flat silhouette (one dark or grey
    tone) or, when it is in colour, a person standing on the same floor as the subject."""
    if c['area'] > total * 0.06 or c['h'] < 20 or c['area'] * 3 > main['area']:
        return False
    aspect = c['h'] / max(1, c['w'])
    fill = c['area'] / max(1, c['w'] * c['h'])
    if not (2.2 <= aspect <= 6.5 and 0.25 <= fill <= 0.8):
        return False
    x0, y0, x1, y1 = c['box']
    px = rgb[y0:y1, x0:x1][lab[y0:y1, x0:x1] == c['label']].astype(float)
    with np.errstate(all='ignore'):  # numpy on Accelerate warns spuriously in matmul
        lum = px @ [0.299, 0.587, 0.114]
    if (lum.mean() < 45 and lum.std() < 22) or (lum.mean() < 110 and lum.std() < 12):
        return True
    H = rgb.shape[0]
    return 2.6 <= aspect <= 4.5 and 0.4 <= fill <= 0.75 and abs(y1 - main['box'][3]) < H * 0.08


def find_scale_figure(rgba, lab, comps):
    """Find the scale figure. Returns (figure dict or None, label image, components), the figure under a label of
    its own so crop_rgba can leave it out.

    First a flat dark silhouette, looked for in the original picture (rembg keeps the original colours), so it is
    found whether the background removal kept it, dropped it or merged it into the subject: near-uniform pixels well
    darker than the backdrop, in a person's shape, standing on the floor with mostly backdrop round it (a dark,
    flat panel inside the subject has the subject all round it). Then a figure in colour that rembg cut out as a
    part of its own (is_scale_figure)."""
    rgb, alpha = rgba[..., :3], rgba[..., 3]
    total, H = alpha.size, alpha.shape[0]
    solid = alpha > 127
    with np.errstate(all='ignore'):
        lum = rgb.astype(float) @ [0.299, 0.587, 0.114]
    # Silhouettes are flat and darker than the backdrop round them: near black (most), or a flat mid grey (some).
    # Floor shadows are soft and the subject's dark parts textured, and the shape and placement rules drop the rest.
    mean = ndimage.uniform_filter(lum, 5)
    std = np.sqrt(np.maximum(ndimage.uniform_filter(lum * lum, 5) - mean * mean, 0))
    W, edge = alpha.shape[1], 4
    dbg = os.environ.get('CUTOUT_DEBUG')
    best = None
    for dark in (ndimage.binary_closing((lum < 35) & (std < 6), iterations=2),
                 ndimage.binary_closing((lum < ndimage.maximum_filter(ndimage.uniform_filter(lum, 9), 151) - 35) & (std < 4), iterations=2)):
        dlab, dcomps = components(np.where(dark, 255, 0), 0.00005)
        floor = np.nonzero(solid)[0].max() + 1  # the subject's lowest point (shadows reach further)
        for c in dcomps:
            x0, y0, x1, y1 = c['box']
            if c['h'] < 30 or c['area'] > total * 0.06 or y1 < floor - H * 0.2:  # tiny, huge, or not on the floor (things in front reach lower)
                continue
            if x0 < edge or y0 < edge or x1 > W - edge or y1 > H - edge:  # vignetting at the frame edge
                continue
            aspect, fill = c['h'] / max(1, c['w']), c['area'] / max(1, c['w'] * c['h'])
            me = dlab == c['label']
            ring = ndimage.binary_dilation(me, iterations=10) & ~ndimage.binary_dilation(me, iterations=3)
            inside = (solid & ~dark)[ring].mean()  # how much of its surroundings is the subject
            contrast = lum[ring].mean() - lum[me].mean()
            if dbg:
                print('   cand', c['box'], 'asp', round(aspect, 2), 'fill', round(fill, 2), 'inside', round(inside, 2), 'contrast', round(contrast))
            person = 2.2 <= aspect <= 6.5 and 0.3 <= fill <= 0.85
            small_free = inside < 0.1 and 1.8 <= aspect <= 6.5 and fill >= 0.2  # a small figure standing clear
            if not (person or small_free) or inside > 0.4 or contrast < 25:
                continue
            c['score'] = c['h'] * (1 - inside)  # the tallest, freest standing one
            if best is None or c['score'] > best['score']:
                best, best_lab = c, dlab
    if best:
        region = ndimage.binary_dilation(best_lab == best['label'], iterations=3)
        lab = lab.copy()
        new = lab.max() + 1
        lab[region & solid] = new
        for c in comps:  # a part that is mostly the figure (its rim, when the figure was cut out on its own) goes too
            if (lab == c['label']).sum() < c['area'] * 0.5:
                lab[lab == c['label']] = new
        fig = {**best, 'label': int(new)}
        return fig, lab, comps + [fig]
    figs = [c for c in comps[1:] if is_scale_figure(c, rgb, lab, total, comps[0])]
    if figs:
        return max(figs, key=lambda c: c['h']), lab, comps
    return None, lab, comps


def crop_rgba(rgba, lab, labels, pad=2):
    keep = np.isin(lab, labels)
    ys, xs = np.nonzero(keep)
    y0, y1 = max(0, ys.min() - pad), min(rgba.shape[0], ys.max() + 1 + pad)
    x0, x1 = max(0, xs.min() - pad), min(rgba.shape[1], xs.max() + 1 + pad)
    out = rgba[y0:y1, x0:x1].copy()
    # parts that were not kept (the scale figure, specks) become clear; soft edges of kept parts stay
    dropped = ndimage.binary_dilation((lab > 0) & ~keep, iterations=5)  # with its soft rim
    grown = ndimage.binary_dilation(keep, iterations=3) & ~(dropped & ~keep)
    out[..., 3] = np.where(grown[y0:y1, x0:x1], out[..., 3], 0)
    return Image.fromarray(out, 'RGBA'), (int(x0), int(y0), int(x1), int(y1))


def cut_single(rgba, kind, ref_h):
    lab, comps = components(rgba[..., 3], 0.0004)
    if not comps:
        return []
    fig, lab, comps = find_scale_figure(rgba, lab, comps)
    keep = [c['label'] for c in comps if c is not fig]
    img, (x0, y0, x1, y1) = crop_rgba(rgba, lab, keep)
    entry = {'img': img, 'view': None, 'height': None, 'lift': 0, 'scaleRef': bool(fig)}
    if fig:
        ppm = fig['h'] / ref_h
        entry['height'] = round((y1 - y0) / ppm, 2)
        feet = fig['box'][3]
        lift = (feet - y1) / ppm
        entry['lift'] = round(lift, 2) if lift > 0.3 else 0
    return [entry]


def split_touching(lab, c, min_frac):
    """Views on a sheet often touch: T-posed hands meet, a hat brim reaches the next figure's legs, head shots meet
    at the shoulders. Erode the part until it falls into pieces, keep the pieces of a real view's size as seeds, and
    give every pixel of the part to its nearest seed. Returns the parts (relabelled in lab), or [c] if it is one."""
    x0, y0, x1, y1 = c['box']
    me = lab[y0:y1, x0:x1] == c['label']
    for it in (3, 6, 10, 15, 22, 30, 42):
        er = ndimage.binary_erosion(me, iterations=it)
        slab, n = ndimage.label(er, structure=np.ones((3, 3)))
        if n < 2:
            continue
        areas = ndimage.sum(er, slab, range(1, n + 1))
        keep = [i + 1 for i, a in enumerate(areas) if a >= max(areas.max() * 0.2, lab.size * min_frac * 0.25)]
        if len(keep) < 2:
            continue
        seeds = np.where(np.isin(slab, keep), slab, 0)
        # every pixel of the part goes to its nearest seed
        _, (iy, ix) = ndimage.distance_transform_edt(seeds == 0, return_indices=True)
        owner = np.where(me, seeds[iy, ix], 0)
        out = []
        for k in keep:
            part = owner == k
            ys, xs = np.nonzero(part)
            new = lab.max() + 1
            lab[y0:y1, x0:x1][part] = new
            out.append({'label': int(new), 'area': int(part.sum()), 'box': (x0 + int(xs.min()), y0 + int(ys.min()), x0 + int(xs.max()) + 1, y0 + int(ys.max()) + 1),
                        'w': int(xs.max() + 1 - xs.min()), 'h': int(ys.max() + 1 - ys.min())})
        return out
    return [c]


def split_columns(lab, c):
    """Head shots that meet along broad shoulders: split where the columns of the top half are empty."""
    x0, y0, x1, y1 = c['box']
    if c['w'] < c['h'] * 1.2:
        return [c]
    occ = (lab[y0:y0 + int(c['h'] * 0.55), x0:x1] == c['label']).any(axis=0)
    cuts, run = [], None
    for x, o in enumerate(occ):
        if not o and run is None:
            run = x
        elif o and run is not None:
            if run > 0:
                cuts.append((run + x) // 2)
            run = None
    if not cuts:  # two heads overlapping: cut at a clear valley between two tops in the middle of the part
        cols = (lab[y0:y0 + int(c['h'] * 0.55), x0:x1] == c['label']).sum(axis=0)
        lo, hi = int(c['w'] * 0.3), int(c['w'] * 0.7)
        cut = lo + int(np.argmin(cols[lo:hi]))
        if cols[cut] < 0.5 * min(cols[:cut].max(), cols[cut:].max()):
            cuts = [cut]
    out, edges, pieces = [], [0, *cuts, c['w']], []
    for a, b in zip(edges, edges[1:]):
        part = np.zeros_like(lab, dtype=bool)
        part[y0:y1, x0 + a:x0 + b] = lab[y0:y1, x0 + a:x0 + b] == c['label']
        if b - a >= c['w'] * 0.1 and part.any():
            pieces.append(part)
    if len(pieces) < 2:
        return [c]
    for part in pieces:
        ys, xs = np.nonzero(part)
        new = lab.max() + 1
        lab[part] = new
        out.append({'label': int(new), 'area': int(part.sum()), 'box': (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1),
                    'w': int(xs.max() + 1 - xs.min()), 'h': int(ys.max() + 1 - ys.min())})
    return out


def face_cues(rgba):
    """Where the face is in a body view: (skin share of the head, skin centre's offset from the head's centre as a
    share of its width, + toward the right of the picture). The head is everything above the neck (the narrowest row
    in the top third)."""
    a = rgba[..., 3] > 127
    ys, xs = np.nonzero(a)
    y0, H = ys.min(), ys.max() + 1 - ys.min()
    widths = a[y0:y0 + H].sum(axis=1)
    lo, hi = int(H * 0.06), max(int(H * 0.06) + 1, int(H * 0.35))
    neck = lo + int(np.argmin(widths[lo:hi]))
    head = a[y0:y0 + neck]
    rgb = rgba[y0:y0 + neck, :, :3].astype(int)
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    skin = head & (r > 95) & (r > g) & (g > b) & (r - b > 20) & (r - g < 100)
    hx, sx = np.nonzero(head)[1], np.nonzero(skin)[1]
    if not len(hx):
        return 0, 0
    return len(sx) / len(hx), ((sx.mean() - hx.mean()) / (hx.max() - hx.min() + 1)) if len(sx) else 0


def view_angles(imgs):
    """Which side each body view of a sheet shows, as the bearing of the camera from the figure's front (0 front,
    90 its left side, -90 its right side, 180 its back, ±45 three-quarter), or None when it can't tell. Read from the
    face: a back view shows almost no skin, a profile shows the face off to the side it faces. The first view is
    taken as the front and, on a sheet of three or more, the last as the back unless it plainly shows a face in profile."""
    out = []
    for i, img in enumerate(imgs):
        skin, off = face_cues(np.array(img))
        last = len(imgs) >= 3 and i == len(imgs) - 1
        if i == 0 and abs(off) < 0.12:
            out.append(0)
        elif (last and (skin < 0.4 or abs(off) < 0.1)) or (skin < 0.12 and abs(off) < 0.12):
            out.append(180)
        elif abs(off) >= 0.06:  # facing the right of the picture: the camera sees its right side
            out.append((-1 if off > 0 else 1) * (90 if abs(off) >= 0.12 else 45))
        else:
            out.append(None)
    return out


def cut_sheet(rgba, ref_h):
    """A turnaround sheet: the views along the top (body-1, body-2, ... left to right) and the head shots under them
    (head-1, ...). Sheets order their views differently, so the names are positions, not angles. The tallest body view
    is taken as ref_h; the others are scaled with it (a T-pose or waist-up view is shorter on the sheet)."""
    alpha = rgba[..., 3]
    lab, comps = components(alpha, 0.004)
    if not comps:
        return []
    H, W = alpha.shape
    parts = []
    for c in comps:
        merged = c['w'] > c['h'] * 1.2 or c['area'] > alpha.size * 0.12 or (c['box'][1] < H * 0.35 and c['box'][3] > H * 0.75 and c['w'] > W * 0.25)
        parts += [q for p in split_touching(lab, c, 0.004) for q in split_columns(lab, p)] if merged else [c]
    parts = [p for p in parts if p['area'] >= alpha.size * 0.003]
    bodies = sorted([p for p in parts if p['box'][1] < H * 0.35], key=lambda p: p['box'][0])
    heads = sorted([p for p in parts if p['box'][1] >= H * 0.35], key=lambda p: p['box'][0])
    tallest = max([p['h'] for p in bodies], default=1)
    heads = sorted(heads + [p for p in bodies if p['h'] < tallest * 0.4], key=lambda p: p['box'][0])  # a head shot up top
    bodies = [p for p in bodies if p['h'] >= tallest * 0.4]
    out = []
    for name, group in (('body', bodies), ('head', heads)):
        for i, c in enumerate(group):
            img, _ = crop_rgba(rgba, lab, [c['label']])
            height = round(ref_h * c['h'] / tallest, 2) if name == 'body' else None
            out.append({'img': img, 'view': f'{name}-{i + 1}', 'height': height, 'lift': 0, 'scaleRef': False})
    body = [p for p in out if p['view'].startswith('body')]
    for p, angle in zip(body, view_angles([p['img'] for p in body])):
        p['angle'] = angle
    if not out:  # not a sheet after all: keep everything as one cutout
        img, _ = crop_rgba(rgba, lab, [c['label'] for c in comps])
        out.append({'img': img, 'view': None, 'height': ref_h, 'lift': 0, 'scaleRef': False})
    return out


def checker(w, h, s=16):
    y, x = np.mgrid[0:h, 0:w]
    v = np.where(((x // s) + (y // s)) % 2, 205, 245).astype(np.uint8)
    return Image.fromarray(np.dstack([v, v, v]), 'RGB')


def contact_sheet(paths, dest, cell=220, cols=6):
    if not paths:
        return
    rows = (len(paths) + cols - 1) // cols
    sheet = checker(cols * cell, rows * cell)
    for i, p in enumerate(paths):
        im = Image.open(p)
        im.thumbnail((cell - 10, cell - 10))
        x, y = (i % cols) * cell + (cell - im.width) // 2, (i // cols) * cell + (cell - im.height) // 2
        sheet.paste(im, (x, y), im)
    sheet.save(dest, quality=85)


def apply_overrides(manifest, out):
    """Heights set by hand in <out>/overrides.json, by cutout name: { "valkyrie": { "height": 9, "lift": 0 } }.
    They win over what was measured, and survive reruns. Returns whether any applied."""
    path = out / 'overrides.json'
    if not path.exists():
        return False
    fix, hit = json.loads(path.read_text()), False
    for e in manifest['cutouts']:
        for k in ('height', 'lift', 'angle'):
            if k in fix.get(e['name'], {}):
                e[k], e['override'], hit = fix[e['name']][k], True, True
    return hit


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('src', nargs='+')
    ap.add_argument('--out', required=True, help='output folder (gets <kind>/ subfolders and manifest.json)')
    ap.add_argument('--kind', default='unit', help='unit, building, player, creature, ... (player splits turnaround sheets)')
    ap.add_argument('--model', default='isnet-general-use', help='rembg model (isnet-general-use, birefnet-general, u2net, ...)')
    ap.add_argument('--ref-height', type=float, default=1.8, help='height of the scale figure, and of players (m)')
    ap.add_argument('--force', action='store_true', help='redo cutouts that are already up to date')
    a = ap.parse_args()

    from rembg import remove, new_session  # imported late so --help works without it
    session = new_session(a.model)

    out = Path(a.out).expanduser().resolve()
    (out / a.kind).mkdir(parents=True, exist_ok=True)
    mpath = out / 'manifest.json'
    manifest = json.loads(mpath.read_text()) if mpath.exists() else {'cutouts': []}
    srcs = []
    for s in a.src:
        p = Path(s).expanduser().resolve()
        srcs += sorted(f for f in p.iterdir() if f.suffix.lower() in EXTS) if p.is_dir() else [p]

    written = []
    for f in srcs:
        base = slug(f.stem)
        done = [e for e in manifest['cutouts'] if e['source'] == str(f)]
        if done and not a.force and all((out / e['file']).exists() and (out / e['file']).stat().st_mtime >= f.stat().st_mtime for e in done):
            written += [out / e['file'] for e in done]
            print(f'= {f.name} (up to date)')
            continue
        t = time.time()
        try:
            src = Image.open(f).convert('RGB')
            rgba = np.array(remove(src, session=session).convert('RGBA'))
            rgba[..., :3] = np.array(src)  # rembg blanks the colour where it is clear; the figure search needs it
        except Exception as e:  # a bad file should not stop the batch
            print(f'! {f.name}: {e}', file=sys.stderr)
            continue
        parts = cut_sheet(rgba, a.ref_height) if a.kind == 'player' else cut_single(rgba, a.kind, a.ref_height)
        manifest['cutouts'] = [e for e in manifest['cutouts'] if e['source'] != str(f)]
        for e in done:  # views that are no longer produced
            (out / e['file']).unlink(missing_ok=True)
        for p in parts:
            name = f"{base}-{p['view']}" if p['view'] else base
            rel = f'{a.kind}/{name}.png'
            p['img'].save(out / rel, optimize=True)
            written.append(out / rel)
            manifest['cutouts'].append({'file': rel, 'name': name, 'kind': a.kind, 'view': p['view'], 'source': str(f),
                                        'height': p['height'], 'lift': p['lift'], 'scaleRef': p['scaleRef'], 'px': list(p['img'].size),
                                        **({'angle': p['angle']} if 'angle' in p else {})})
        info = ', '.join(f"{p['view'] or base} {p['height']} m" if p['height'] else (p['view'] or base) for p in parts)
        print(f'+ {f.name} → {info} ({time.time() - t:.1f}s)', flush=True)
        manifest['cutouts'].sort(key=lambda e: e['file'])
        apply_overrides(manifest, out)
        mpath.write_text(json.dumps(manifest, indent=1))
    if apply_overrides(manifest, out):
        mpath.write_text(json.dumps(manifest, indent=1))
    contact_sheet([w for w in written if w.parent.name == a.kind], out / a.kind / '_preview.jpg')
    print(f'{len(written)} cutouts in {out / a.kind}, manifest {mpath}')


if __name__ == '__main__':
    main()
