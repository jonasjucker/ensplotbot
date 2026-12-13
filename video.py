import itertools
import os

import imageio_ffmpeg
from PIL import Image

from logger_config import logger


def _even(value):
    return value - value % 2


def _target_size(size, width=None):
    w, h = size
    if width and width < w:
        h = round(h * width / w)
        w = width
    # H.264 with yuv420p requires even dimensions
    return _even(w), _even(h)


def grid(rows, cell_size, background='white', row_gap=0):
    """Tile images into a grid, row by row.

    `rows` is a list of rows, each a list of images (PIL images or paths).
    Every image is scaled to fit its cell of `cell_size`, keeping its
    aspect ratio, and placed at the top of the cell. Rows are `row_gap`
    pixels apart. Rows may be shorter than the widest row, the rest stays
    `background`.
    """
    w, h = cell_size
    columns = max(len(row) for row in rows)
    canvas = Image.new('RGB',
                       (columns * w, len(rows) * (h + row_gap) - row_gap),
                       background)
    for r, row in enumerate(rows):
        for c, image in enumerate(row):
            panel = Image.open(image) if isinstance(image, str) else image
            panel = panel.convert('RGB')
            scale = min(w / panel.width, h / panel.height)
            size = (round(panel.width * scale), round(panel.height * scale))
            if panel.size != size:
                panel = panel.resize(size, Image.LANCZOS)
            canvas.paste(panel,
                         (c * w + (w - size[0]) // 2, r * (h + row_gap)))
    return canvas


def _open(frame):
    if isinstance(frame, Image.Image):
        return frame
    with Image.open(frame) as img:
        img.load()
        return img


def frames_to_mp4(frames, output, fps=4, width=None):
    """Encode images into an H.264 MP4.

    `frames` is an iterable of image paths or PIL images; a generator keeps
    only one frame in memory at a time. All frames are scaled to the size of
    the first frame (optionally downscaled to `width`). The video is written
    to a temporary file first and moved into place once complete, so a
    half-written file is never picked up. Returns (width, height) of the
    video.
    """
    frames = iter(frames)
    try:
        first = _open(next(frames))
    except StopIteration:
        raise ValueError('No frames to encode')
    size = _target_size(first.size, width)

    tmp = f'{output}.part.mp4'
    writer = imageio_ffmpeg.write_frames(
        tmp,
        size,
        fps=fps,
        codec='libx264',
        pix_fmt_in='rgb24',
        pix_fmt_out='yuv420p',
        macro_block_size=1,
        # x264 by default runs many threads and looks 40 frames ahead, each
        # holding its own copies of the frames: for a 2000x2000 video that
        # are more than 700 MB. One thread and a short lookahead keep it
        # around 250 MB, the video is only slightly larger.
        output_params=[
            '-crf', '23', '-threads', '1', '-rc-lookahead', '5', '-movflags',
            '+faststart'
        ],
        ffmpeg_log_level='error',
    )
    count = 0
    try:
        writer.send(None)
        for frame in itertools.chain([first], frames):
            img = _open(frame).convert('RGB')
            if img.size != size:
                img = img.resize(size, Image.LANCZOS)
            writer.send(img.tobytes())
            count += 1
    except Exception:
        writer.close()
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    writer.close()
    os.replace(tmp, output)
    logger.debug(f'Video with {count} frames written to {output}')
    return size
