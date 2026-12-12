from collections.abc import Iterator, Sequence

from aiogram.types import MessageEntity

_SECTION = "▸ "
_MESSAGE_LIMIT = 4000


def report_label(value: str, *, limit: int = 120) -> str:
    label = " ".join(value.split())
    return label if len(label) <= limit else f"{label[:limit - 1]}…"


def report_section(title: str) -> str:
    return f"{_SECTION}{title}"


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def report_entities(text: str) -> list[MessageEntity]:
    entities = []
    offset = 0
    for line in text.split("\n"):
        length = _units(line)
        if length and (offset == 0 or line.startswith(_SECTION)):
            entities.append(MessageEntity(type="bold", offset=offset, length=length))
        offset += length + 1
    return entities


def _break_block(block: str, limit: int) -> Iterator[str]:
    while _units(block) > limit:
        # UTF-16 offsets may consume two units for an emoji. Slice at a code point.
        end = len(block.encode("utf-16-le")[:2 * limit].decode("utf-16-le", errors="ignore"))
        split = max(block.rfind("\n", 0, end + 1), block.rfind(" ", 0, end + 1))
        if split > 0:
            yield block[:split]
            block = block[split + 1:]
        else:
            yield block[:end]
            block = block[end:]
    if block:
        yield block


def report_pages(blocks: Sequence[str]) -> Iterator[str]:
    """Pack complete report blocks where possible and repeat the title on later pages."""
    if not blocks:
        return
    title, _, context = blocks[0].partition("\n")
    continuation = f"{report_label(title, limit=100)} · ادامه"
    if context and _units(context) <= 360:
        continuation += f"\n{context}"
    continuation += "\n\n"
    limit = _MESSAGE_LIMIT - _units(continuation) - 1
    body = ""
    for block in blocks:
        if not block:
            body += "\n" if body and not body.endswith("\n") else ""
            continue
        for part in _break_block(block, limit):
            separator = "\n" if body and not body.endswith("\n\n") else ""
            if body and _units(body + separator + part) > _MESSAGE_LIMIT:
                yield body.rstrip("\n")
                body = continuation
                separator = ""
            body += separator + part
    if body:
        yield body.rstrip("\n")
