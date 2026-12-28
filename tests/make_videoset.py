"""Build synthetic videos plus degraded, trimmed and edited copies (needs ffmpeg).

    python tests/make_videoset.py <source_images_dir> <out_dir> [scenes]

File names encode the truth: <scene>__<variant>.<ext>
"""
import os
import random
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PIL import ImageOps  # noqa: E402
from photodedupe.imaging import open_image, to_rgb  # noqa: E402

src, out = sys.argv[1], sys.argv[2]
shutil.rmtree(out, ignore_errors=True)
os.makedirs(out + "/stills")


def ff(*a):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-threads", "2", *map(str, a)], check=True)


names = [n for n in ("Big Sur Aerial", "Big Sur Coastline", "Big Sur Horizon", "Big Sur Mountains",
                     "Big Sur Night Grasses", "Big Sur Night Succulents", "Big Sur Road", "Big Sur Shore Rocks",
                     "Big Sur Waters Edge", "Catalina Clouds", "Catalina Coast", "Catalina Evening", "Catalina Rock",
                     "Catalina Shoreline", "Catalina Silhouette", "Catalina Sunset", "The Beach", "The Cliffs",
                     "The Lake", "The Desert") if os.path.exists(f"{src}/{n}.heic")]
for i, n in enumerate(names):
    ImageOps.fit(to_rgb(open_image(f"{src}/{n}.heic")), (1600, 1200)).save(f"{out}/stills/{i}.png")
rng = random.Random(3)
N = int(sys.argv[3]) if len(sys.argv) > 3 else 3  # scenes; about 30 s each
jobs = []
for s in range(N):  # each scene: 4 shots of 6 s, handheld-style pans over different stills
    shots = [rng.randrange(len(names)) for _ in range(4)]
    parts, inputs = [], []
    for k, im in enumerate(shots):
        inputs += ["-loop", 1, "-t", 6, "-r", 30, "-i", f"{out}/stills/{im}.png"]
        a, b, z = rng.uniform(.3, 1.2), rng.uniform(.3, 1.2), rng.uniform(0.35, 0.65)
        x0, y0 = rng.uniform(0, 6), rng.uniform(0, 6)
        parts.append(f"[{k}:v]crop=w={int(1600*z)//2*2}:h={int(900*z)//2*2}:x='(iw-ow)*(0.5+0.5*sin({a:.2f}*t+{x0:.2f}))'"
                     f":y='(ih-oh)*(0.5+0.5*sin({b:.2f}*t+{y0:.2f}))',scale=960:540,setsar=1,noise=alls=6:allf=t[v{k}]")
    fc = ";".join(parts) + ";" + "".join(f"[v{k}]" for k in range(4)) + "concat=n=4:v=1:a=0[v]"
    jobs.append((s, inputs, fc))


def make(job):
    s, inputs, fc = job
    base = f"{out}/s{s}__orig.mp4"
    ff(*inputs, "-f", "lavfi", "-t", 24, "-i", f"sine=frequency={300 + 60 * s}", "-filter_complex", fc, "-map", "[v]",
       "-map", "4:a", "-c:v", "libx264", "-preset", "veryfast", "-crf", 20, "-pix_fmt", "yuv420p", "-c:a", "aac",
       "-metadata", "creation_time=2011-07-04T10:00:00Z", base)
    shutil.copyfile(base, f"{out}/s{s}__exact.mp4")
    v = lambda name, *a: ff("-i", base, *a, f"{out}/s{s}__{name}")
    v("small.webm", "-vf", "scale=426:240", "-c:v", "libvpx", "-b:v", "250k", "-deadline", "realtime", "-c:a", "libopus")
    v("full_vp9.webm", "-c:v", "libvpx-vp9", "-b:v", "500k", "-deadline", "realtime", "-cpu-used", 8, "-an")
    v("full.wmv", "-c:v", "wmv2", "-b:v", "900k", "-c:a", "wmav2")
    v("full.avi", "-c:v", "mpeg4", "-vtag", "xvid", "-b:v", "900k", "-r", 15, "-c:a", "mp2")
    v("dv.avi", "-c:v", "msmpeg4", "-b:v", "700k", "-an")
    v("full.mpg", "-vf", "scale=720:480,setdar=16/9", "-r", "30000/1001", "-c:v", "mpeg2video", "-b:v", "2M", "-c:a", "mp2")
    v("full.mts", "-c:v", "libx264", "-preset", "veryfast", "-c:a", "ac3", "-f", "mpegts")
    v("phone.3gp", "-vf", "scale=352:288,setsar=1", "-r", 15, "-c:v", "h263", "-b:v", "250k", "-an")
    v("full.flv", "-c:v", "flv", "-b:v", "700k", "-an")
    v("hevc.mkv", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error", "-crf", 30, "-an")
    v("mjpeg.mov", "-vf", "scale=640:360", "-c:v", "mjpeg", "-q:v", 6, "-c:a", "pcm_s16le")
    v("bars.mp4", "-vf", "scale=960:540,pad=960:720:0:90", "-c:v", "libx264", "-preset", "veryfast", "-an")
    v("rot.mp4", "-vf", "transpose=1", "-c:v", "libx264", "-preset", "veryfast", "-an")
    v("mirror.mp4", "-vf", "hflip", "-c:v", "libx264", "-preset", "veryfast", "-an")
    v("gray.mp4", "-vf", "hue=s=0,eq=brightness=0.05", "-c:v", "libx264", "-preset", "veryfast", "-an")
    ff("-display_rotation", 90, "-i", base, "-c", "copy", f"{out}/s{s}__rotflag.mp4")
    x = ("-c:v", "libx264", "-preset", "veryfast", "-crf", 28, "-an")
    ff("-ss", 7.37, "-i", base, "-t", 9.1, *x, f"{out}/s{s}__trim-mid.mp4")
    ff("-ss", 0, "-i", base, "-t", 5.2, "-vf", "scale=426:240", "-c:v", "libvpx", "-b:v", "300k", "-deadline",
       "realtime", "-an", f"{out}/s{s}__trim-start.webm")
    ff("-ss", 20.61, "-i", base, "-t", 3.0, *x, f"{out}/s{s}__trim-short.mp4")
    v("trim-cutmiddle.mp4", "-vf", "select='lt(t,6.6)+gt(t,15.3)',setpts=N/30/TB", *x)
    # someone added a title card and a watermark
    ff("-f", "lavfi", "-t", 3, "-i", "testsrc2=s=960x540:r=30", "-i", base, "-filter_complex",
       "[0:v]setsar=1[t];[1:v]drawbox=x=780:y=470:w=150:h=50:color=white@0.7:t=fill,setsar=1[m];[t][m]concat=n=2:v=1[v]",
       "-map", "[v]", *x, f"{out}/s{s}__trim-titled.mp4")


with ThreadPoolExecutor(5) as ex:
    list(ex.map(make, jobs))
# old/awkward files
open(f"{out}/broken__orig.avi", "wb").write(os.urandom(200000))
ff("-f", "lavfi", "-t", 8, "-i", "color=black:s=640x480:r=30", "-c:v", "libx264", f"{out}/black1__orig.mp4")
ff("-f", "lavfi", "-t", 9, "-i", "color=black:s=640x480:r=30", "-c:v", "libx264", f"{out}/black2__orig.mp4")
data = open(f"{out}/s0__full.avi", "rb").read()
open(f"{out}/s0__truncated.avi", "wb").write(data[: len(data) * 6 // 10])
print(len(os.listdir(out)) - 1, "videos")
