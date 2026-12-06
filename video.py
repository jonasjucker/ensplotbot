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


def frames_to_mp4(frames, output, fps=4, width=None):
    """Encode a list of image files into an H.264 MP4.

    All frames are scaled to the size of the first frame (optionally
    downscaled to `width`). The video is written to a temporary file first
    and moved into place once complete, so a half-written file is never
    picked up. Returns (width, height) of the video.
    """
    if not frames:
        raise ValueError('No frames to encode')

    with Image.open(frames[0]) as first:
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
        output_params=['-crf', '23', '-movflags', '+faststart'],
        ffmpeg_log_level='error',
    )
    try:
        writer.send(None)
        for frame in frames:
            with Image.open(frame) as img:
                img = img.convert('RGB')
                if img.size != size:
                    img = img.resize(size, Image.LANCZOS)
                writer.send(img.tobytes())
    except Exception:
        writer.close()
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    writer.close()
    os.replace(tmp, output)
    logger.debug(f'Video with {len(frames)} frames written to {output}')
    return size
