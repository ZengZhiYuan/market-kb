"""给已校验落盘的钉钉原件补全下载名称。"""

from io import BytesIO
from pathlib import Path

from app.upload_validation import FILE_CONTENT_TYPES, matches_format


def _signature_extension(path: Path) -> str:
    with path.open("rb") as stream:
        head = stream.read(16)
        frame = head
        # 带 ID3v2 标签的音频在标签之后才有编码帧；只移动文件指针，不把标签或整段录音载入内存。
        if len(head) >= 10 and head[:3] == b"ID3" and head[3] in (2, 3, 4) and max(head[6:10]) < 128:
            tag_size = 0
            for byte in head[6:10]:
                tag_size = (tag_size << 7) | byte
            footer_size = 10 if head[3] == 4 and head[5] & 0x10 else 0
            stream.seek(10 + tag_size + footer_size)
            frame = stream.read(7)
    if head.startswith(b"OggS\x00"):
        # Ogg 是容器，编码可能是 Opus、Vorbis 等，下载保留容器扩展名。
        return ".ogg"
    if head.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")):
        return ".silk"
    if head.startswith(b"fLaC"):
        return ".flac"
    if head.startswith(b"#!AMR-WB\n"):
        return ".awb"

    # 复用上传校验器已有的唯一签名。文本和 ZIP 容器需要额外信息才能区分具体文档格式。
    for suffix in (".amr", ".wav", ".webp", ".png", ".jpg", ".gif", ".pdf"):
        if matches_format(BytesIO(head), FILE_CONTENT_TYPES[suffix], len(head)):
            return suffix

    # ADTS 的同步字与 MPEG 音频帧部分重合，还需要核对层、版本和采样率。
    if len(frame) >= 7 and frame[0] == 0xff and (frame[1] & 0xf6) == 0xf0 and ((frame[2] >> 2) & 15) < 13:
        return ".aac"
    if len(frame) >= 4 and frame[0] == 0xff and (frame[1] & 0xe6) == 0xe2 and (frame[1] & 0x18) != 0x08:
        if frame[2] >> 4 not in (0, 15) and (frame[2] & 0x0c) != 0x0c:
            return ".mp3"
    if head[4:8] == b"ftyp" and head[8:12] in (b"M4A ", b"M4B "):
        return ".m4a" if head[8:12] == b"M4A " else ".m4b"
    return ".bin"


def download_filename(original_name: str, path: Path) -> str:
    # 上游名称仅作展示。下载回执中的 payload 是服务指定的临时名，只取其明确的格式后缀。
    name = Path(original_name.replace("\\", "/")).name or "钉钉附件"
    generic = {"", ".bin", ".dat", ".tmp"}
    suffix = Path(name).suffix
    if suffix.lower() not in generic:
        return name
    extension = path.suffix if path.suffix.lower() not in generic else _signature_extension(path)
    return name.removesuffix(suffix) + extension
