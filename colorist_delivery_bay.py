"""Colorist Delivery Bay - one master, every deliverable.

A finishing-room delivery node for ComfyUI. It takes one finished master and
emits a named set of platform-ready deliverables, the subject protected in
every crop:

  1. Protected crops. You mark the one region that cannot be lost (face,
     subject, key text). For each target aspect the node takes the largest
     crop of that aspect that fully contains the protect region, centered on
     it and clamped to the frame. The protect region is never cut.
  2. Pad, never chop. If an aspect cannot contain the protect region at all,
     the whole master is fitted inside the target with letterbox or pillarbox
     bars instead. Nothing important ever leaves the frame.
  3. Conformed finish (optional). With finish on, each deliverable is passed
     through Colorist Halation then Colorist Film Grain AFTER the resize, at
     its final pixel size, with identical settings and one shared seed. The
     grain matches across the whole set instead of drifting coarse on the
     small files and vanishing on the large ones. Requires the
     ComfyUI-ColoristFilmGrain pack; with finish off there is no dependency.
  4. Named set. Files are written as {slug}_{platform}_{WxH}.png into one
     output subfolder, ready to hand off. The node also returns a contact
     sheet of the whole set for preview in the graph.

Torch only. Loads with a restart.

Controls:
  protect_x/y/w/h  the must-keep rectangle on the master, in pixels.
  aspects          one deliverable per line, "platform:WIDTHxHEIGHT".
  pad_color        bar color when an aspect cannot contain the protect region.
  finish           off = clean set. on = conformed halation + grain per file.
  slug             the delivery name stem.
  subfolder        output folder under ComfyUI/output/.
"""

import os

import numpy as np
import torch
import torch.nn.functional as F

from PIL import Image

import folder_paths

_DEFAULT_ASPECTS = (
    "youtube:1920x1080\n"
    "ig-story:1080x1920\n"
    "square:1080x1080\n"
    "ig-portrait:1080x1350\n"
    "og-link:1200x630"
)

# The locked 35mm finish from the Colorist suite (the CS2 hero settings).
_FINISH_HALATION = {"threshold": 0.5, "strength": 1.4, "radius": 18.0}
_FINISH_GRAIN = {
    "grain_size": 0.65, "strength": 0.15, "shadow_bias": 0.0,
    "luma_amt": 0.85, "chroma_amt": 0.25, "blend_mode": "add",
    "grain_motion": 1.0,
}


def _parse_aspects(text):
    """'platform:WxH' lines -> [(platform, w, h)]. Raises with a clear message."""
    out = []
    for raw in text.replace(",", "\n").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            platform, size = line.split(":")
            w, h = size.lower().split("x")
            w, h = int(w), int(h)
        except ValueError:
            raise ValueError(
                f"Delivery Bay: cannot read aspect line '{line}'. "
                "Use platform:WIDTHxHEIGHT, one per line."
            )
        if w < 16 or h < 16:
            raise ValueError(
                f"Delivery Bay: aspect '{line}' has an invalid size. "
                "Width and height must be at least 16."
            )
        out.append((platform.strip(), w, h))
    if not out:
        raise ValueError("Delivery Bay: the aspects list is empty.")
    return out


def _protected_crop_box(iw, ih, px, py, pw, ph, tw, th):
    """Largest crop of aspect tw:th inside (iw, ih) that fully contains the
    protect rect, centered on it. Returns (x0, y0, w, h) or None if the
    protect rect cannot fit the aspect (caller pads instead)."""
    aspect = tw / th
    crop_w = min(iw, int(ih * aspect))
    crop_h = int(crop_w / aspect)
    if crop_h > ih:
        crop_h = ih
        crop_w = int(crop_h * aspect)
    if pw > crop_w or ph > crop_h:
        return None
    cx, cy = px + pw / 2.0, py + ph / 2.0
    x0 = int(round(min(max(cx - crop_w / 2.0, 0), iw - crop_w)))
    y0 = int(round(min(max(cy - crop_h / 2.0, 0), ih - crop_h)))
    # Centering is best effort; containment is the rule. Clamp back onto the
    # protect rect if the frame edge pushed us off it.
    x0 = min(max(x0, px + pw - crop_w), px)
    y0 = min(max(y0, py + ph - crop_h), py)
    x0 = int(min(max(x0, 0), iw - crop_w))
    y0 = int(min(max(y0, 0), ih - crop_h))
    return x0, y0, crop_w, crop_h


def _resize(img_bchw, tw, th):
    return F.interpolate(img_bchw, size=(th, tw), mode="bicubic", antialias=True).clamp(0, 1)


def _fit_and_pad(img_bchw, tw, th, pad_value):
    """Fit the whole frame inside (tw, th), letterboxed. Pad, never chop."""
    _, _, ih, iw = img_bchw.shape
    scale = min(tw / iw, th / ih)
    fw, fh = max(1, int(round(iw * scale))), max(1, int(round(ih * scale)))
    fitted = _resize(img_bchw, fw, fh)
    canvas = torch.full((1, 3, th, tw), pad_value, dtype=img_bchw.dtype, device=img_bchw.device)
    x0, y0 = (tw - fw) // 2, (th - fh) // 2
    canvas[:, :, y0:y0 + fh, x0:x0 + fw] = fitted
    return canvas


def _safe_name(text):
    """Filenames and folder names never carry path separators or parent refs."""
    cleaned = "".join(c for c in str(text) if c not in '\\/:*?"<>|').strip(". ")
    return cleaned or "delivery"


def _finish_chain():
    """Resolve the Colorist finish nodes from the live registry, so the
    dependency stays optional (a clean install works with finish off)."""
    from nodes import NODE_CLASS_MAPPINGS
    try:
        halation_cls = NODE_CLASS_MAPPINGS["ColoristHalation"]
        grain_cls = NODE_CLASS_MAPPINGS["ColoristFilmGrain"]
    except KeyError:
        raise RuntimeError(
            "Delivery Bay: finish is on but the Colorist nodes are not "
            "installed. Install ComfyUI-ColoristFilmGrain, or set finish off."
        )
    halation, grain = halation_cls(), grain_cls()

    def apply(img_bhwc, seed):
        try:
            out = getattr(halation, halation.FUNCTION)(image=img_bhwc, **_FINISH_HALATION)[0]
            out = getattr(grain, grain.FUNCTION)(image=out, seed=seed, **_FINISH_GRAIN)[0]
        except TypeError:
            raise RuntimeError(
                "Delivery Bay: the installed ComfyUI-ColoristFilmGrain version "
                "does not match the pinned finish settings. Update both packs together."
            )
        return out
    return apply


class ColoristDeliveryBay:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "protect_x": ("INT", {"default": 0, "min": 0, "max": 16384}),
                "protect_y": ("INT", {"default": 0, "min": 0, "max": 16384}),
                "protect_w": ("INT", {"default": 256, "min": 1, "max": 16384}),
                "protect_h": ("INT", {"default": 256, "min": 1, "max": 16384}),
                "aspects": ("STRING", {"default": _DEFAULT_ASPECTS, "multiline": True}),
                "pad_color": (["black", "white"],),
                "finish": (["off", "on"],),
                "slug": ("STRING", {"default": "master"}),
                "subfolder": ("STRING", {"default": "delivery"}),
                "seed": ("INT", {"default": 42, "min": 0, "max": 0xFFFFFFFFFFFFFFFF}),
            }
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("contact_sheet",)
    FUNCTION = "deliver"
    OUTPUT_NODE = True
    CATEGORY = "image/delivery"

    def deliver(self, image, protect_x, protect_y, protect_w, protect_h,
                aspects, pad_color, finish, slug, subfolder, seed):
        targets = _parse_aspects(aspects)
        if image.shape[0] > 1:
            raise ValueError(
                f"Delivery Bay: expected one master frame, got a batch of "
                f"{image.shape[0]}. Pick a frame first; per frame delivery is a v1.1 item."
            )
        src = image[0:1]                      # one master in (B, H, W, C)
        ih, iw = src.shape[1], src.shape[2]

        px = min(protect_x, iw - 1)
        py = min(protect_y, ih - 1)
        pw = min(protect_w, iw - px)
        ph = min(protect_h, ih - py)

        pad_value = 0.0 if pad_color == "black" else 1.0
        finish_fn = _finish_chain() if finish == "on" else None

        # output stays inside ComfyUI/output, names carry no path characters,
        # and a named delivery set deliberately overwrites its previous run
        out_base = folder_paths.get_output_directory()
        out_root = os.path.realpath(os.path.join(out_base, _safe_name(subfolder)))
        if os.path.commonpath([out_root, os.path.realpath(out_base)]) != os.path.realpath(out_base):
            raise ValueError("Delivery Bay: subfolder must stay inside the ComfyUI output directory.")
        os.makedirs(out_root, exist_ok=True)
        slug = _safe_name(slug)

        deliverables = []
        bchw = src.permute(0, 3, 1, 2)
        for platform, tw, th in targets:
            platform = _safe_name(platform)
            box = _protected_crop_box(iw, ih, px, py, pw, ph, tw, th)
            if box is None:
                final = _fit_and_pad(bchw, tw, th, pad_value)   # pad, never chop
            else:
                x0, y0, cw, ch = box
                final = _resize(bchw[:, :, y0:y0 + ch, x0:x0 + cw], tw, th)
            bhwc = final.permute(0, 2, 3, 1)
            if finish_fn is not None:
                bhwc = finish_fn(bhwc, seed)                    # one seed, whole set conforms

            name = f"{slug}_{platform}_{tw}x{th}.png"
            arr = (bhwc[0].cpu().numpy() * 255.0).round().astype(np.uint8)
            Image.fromarray(arr).save(os.path.join(out_root, name))
            deliverables.append((name, bhwc))

        # Contact sheet preview: every deliverable at one height, in delivery order.
        sheet_h, gap = 480, 12
        tiles = []
        for _, bhwc in deliverables:
            b = bhwc.permute(0, 3, 1, 2)
            w = max(1, int(round(b.shape[3] * sheet_h / b.shape[2])))
            tiles.append(_resize(b, w, sheet_h))
        total_w = sum(t.shape[3] for t in tiles) + gap * (len(tiles) - 1)
        sheet = torch.full((1, 3, sheet_h, total_w), 0.04, dtype=src.dtype, device=src.device)
        x = 0
        for t in tiles:
            sheet[:, :, :, x:x + t.shape[3]] = t
            x += t.shape[3] + gap
        return (sheet.permute(0, 2, 3, 1),)


NODE_CLASS_MAPPINGS = {"ColoristDeliveryBay": ColoristDeliveryBay}
NODE_DISPLAY_NAME_MAPPINGS = {"ColoristDeliveryBay": "Colorist Delivery Bay"}
