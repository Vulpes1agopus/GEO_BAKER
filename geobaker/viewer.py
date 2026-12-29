"""Embed a lightweight sample of the actual published textures, usable on file://."""

import json
from base64 import b64encode
from importlib.resources import files

import numpy as np
from PIL import Image


def write_viewer(folder, metadata, quality):
    n = min(max(metadata["width"], metadata["height"]), 512)
    layers = {}
    for key in metadata["textures"]:
        with Image.open(folder / (key + ".png")) as image:
            pixels = np.asarray(image.resize((n, n), Image.Resampling.NEAREST))
            if metadata["textures"][key]["dtype"] == "uint16":
                pixels = pixels.astype("<u2")
            layers[key] = b64encode(pixels.tobytes()).decode("ascii")
    payload = {
        "n": n,
        "width": metadata["width"],
        "height": metadata["height"],
        "crs": metadata["crs"],
        "extent": metadata["grid_extent"],
        "box": metadata["bbox_wsen"],
        "enc": metadata["textures"],
        "spacing": metadata["pixel_m_at_center"],
        "quality": quality,
        "layers": layers,
    }
    template = files("geobaker").joinpath("viewer.html").read_text(encoding="utf8")
    (folder / "index.html").write_text(
        template.replace("__PAYLOAD__", json.dumps(payload)), encoding="utf8"
    )
