import os
import sys

import imageio_ffmpeg
import pytest
from PIL import Image

# Add the parent directory to the sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from video import frames_to_mp4, grid, _target_size


def make_frames(tmp_path, n, size=(64, 48)):
    paths = []
    for i in range(n):
        path = tmp_path / f'{i:03d}.png'
        Image.new('RGB', size, (i * 20 % 255, 100, 150)).save(path)
        paths.append(str(path))
    return paths


@pytest.mark.parametrize('size, width, expected', [
    ((2000, 1800), 1200, (1200, 1080)),
    ((2000, 1800), None, (2000, 1800)),
    ((101, 51), None, (100, 50)),
    ((100, 50), 400, (100, 50)),
])
def test_target_size(size, width, expected):
    assert _target_size(size, width) == expected


def test_frames_to_mp4(tmp_path):
    frames = make_frames(tmp_path, 8)
    output = str(tmp_path / 'out.mp4')
    size = frames_to_mp4(frames, output, fps=4)
    assert size == (64, 48)
    n_frames, _ = imageio_ffmpeg.count_frames_and_secs(output)
    assert n_frames == 8
    assert not os.path.exists(f'{output}.part.mp4')


def test_frames_to_mp4_odd_and_mixed_sizes(tmp_path):
    frames = make_frames(tmp_path, 3, size=(65, 49))
    extra = tmp_path / 'other.png'
    Image.new('RGB', (30, 30)).save(extra)
    frames.append(str(extra))
    output = str(tmp_path / 'out.mp4')
    assert frames_to_mp4(frames, output, fps=2) == (64, 48)
    n_frames, _ = imageio_ffmpeg.count_frames_and_secs(output)
    assert n_frames == 4


def test_frames_to_mp4_no_frames(tmp_path):
    with pytest.raises(ValueError):
        frames_to_mp4([], str(tmp_path / 'out.mp4'))


def test_frames_to_mp4_broken_frame_leaves_no_file(tmp_path):
    frames = make_frames(tmp_path, 2)
    broken = tmp_path / 'broken.png'
    broken.write_bytes(b'not a png')
    output = str(tmp_path / 'out.mp4')
    with pytest.raises(Exception):
        frames_to_mp4(frames + [str(broken)], output)
    assert not os.path.exists(output)
    assert not os.path.exists(f'{output}.part.mp4')


def test_frames_to_mp4_from_generator_of_images(tmp_path):
    frames = (Image.new('RGB', (64, 48), (i * 40, 0, 0)) for i in range(5))
    output = str(tmp_path / 'out.mp4')
    assert frames_to_mp4(frames, output, fps=4) == (64, 48)
    n_frames, _ = imageio_ffmpeg.count_frames_and_secs(output)
    assert n_frames == 5


def test_grid(tmp_path):
    red = Image.new('RGB', (40, 30), 'red')
    blue = tmp_path / 'blue.png'
    Image.new('RGB', (80, 60), 'blue').save(blue)
    image = grid([[red, str(blue)], [red]], (20, 15))
    assert image.size == (40, 30)
    assert image.getpixel((5, 5)) == (255, 0, 0)
    assert image.getpixel((25, 5)) == (0, 0, 255)  # scaled to the panel
    assert image.getpixel((5, 20)) == (255, 0, 0)
    assert image.getpixel((25, 20)) == (255, 255, 255)  # empty cell


def test_grid_keeps_aspect_ratio_and_row_gap():
    wide = Image.new('RGB', (40, 10), 'red')
    image = grid([[wide], [wide]], (20, 15), row_gap=2)
    assert image.size == (20, 32)
    assert image.getpixel((10, 2)) == (255, 0, 0)  # 20x5 at the top
    assert image.getpixel((10, 10)) == (255, 255, 255)  # rest of the cell
    assert image.getpixel((10, 18)) == (255, 0, 0)  # second row
