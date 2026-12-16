"""Build a synthetic library of originals + degraded copies for testing.

    python tests/make_testset.py <source_images_dir> <out_dir>
"""
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PIL import Image, ImageEnhance, ImageOps  # noqa: E402
from photodedupe.imaging import open_image, to_rgb  # noqa: E402

src_dir, out = sys.argv[1], sys.argv[2]
shutil.rmtree(out, ignore_errors=True)
for d in ("originals", "copies/exact", "copies/web", "copies/edited", "heic"):
    os.makedirs(os.path.join(out, d), exist_ok=True)

srcs = sorted(f for f in os.listdir(src_dir) if f.lower().endswith(".heic"))
for f in srcs:
    name = os.path.splitext(f)[0].replace(" ", "_")
    im = to_rgb(open_image(os.path.join(src_dir, f)))
    o = os.path.join(out, "originals", name + ".jpg")
    im.save(o, quality=95)
    shutil.copyfile(os.path.join(src_dir, f), os.path.join(out, "heic", name + ".heic"))
    shutil.copyfile(o, os.path.join(out, "copies/exact", name + "_copy.jpg"))
    im.save(os.path.join(out, "copies/web", name + "_q40.jpg"), quality=40)
    im.resize((im.width // 2, im.height // 2)).save(os.path.join(out, "copies/web", name + "_half.jpg"), quality=80)
    im.resize((im.width // 4, im.height // 4)).save(os.path.join(out, "copies/web", name + "_quarter.webp"), quality=70)
    im.save(os.path.join(out, "copies/edited", name + ".png"))
    im.rotate(90, expand=True).save(os.path.join(out, "copies/edited", name + "_rot90.jpg"), quality=85)
    ImageOps.mirror(im).save(os.path.join(out, "copies/edited", name + "_mirror.jpg"), quality=85)
    ImageOps.grayscale(im).save(os.path.join(out, "copies/edited", name + "_gray.jpg"), quality=85)
    ImageEnhance.Brightness(im).enhance(1.15).save(os.path.join(out, "copies/edited", name + "_bright.jpg"), quality=85)
    w, h = im.size
    im.crop((int(w * .03), int(h * .03), int(w * .97), int(h * .97))).save(
        os.path.join(out, "copies/edited", name + "_crop3.jpg"), quality=85)
print(f"{len(srcs)} originals -> {out}")
