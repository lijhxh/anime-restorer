"""Validate output names and publish results without replacing existing files."""
import os
import re
from pathlib import Path

KNOWN_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp', '.mp4', '.mkv', '.mov', '.avi', '.webm', '.m4v'}
RESERVED = re.compile(r'^(CON|PRN|AUX|NUL|CLOCK\$|COM[1-9¹²³]|LPT[1-9¹²³])$', re.I)

def output_stem(value):
    value = (value or '').strip()
    if not value:
        return None
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', value):
        raise ValueError('输出文件名不能包含路径或字符：< > : " / \\ | ? *。')
    suffix = Path(value).suffix
    if suffix.lower() in KNOWN_SUFFIXES:
        value = value[:-len(suffix)]
    if not value or value in ('.', '..') or value.endswith(('.', ' ')):
        raise ValueError('输出文件名不能为空，也不能以空格或句点结尾。')
    if len(value.encode('utf-16-le')) // 2 > 120:
        raise ValueError('输出文件名过长，请缩短到 120 个字符以内。')
    if RESERVED.fullmatch(value.split('.')[0].rstrip(' ')):
        raise ValueError('此名称是 Windows 保留名称，请更换文件名。')
    return value

def publish_result(temporary, desired):
    """On Windows, rename atomically fails if the destination already exists."""
    desired = Path(desired)
    for number in range(1, 10001):
        candidate = desired if number == 1 else desired.with_name(f'{desired.stem} ({number}){desired.suffix}')
        try:
            if os.name == 'nt':
                os.rename(temporary, candidate)
            else:
                os.link(temporary, candidate)
                Path(temporary).unlink()
            return candidate
        except FileExistsError:
            continue
    raise ValueError('输出目录中同名文件过多，请换一个文件名。')
