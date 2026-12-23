import html
import os
import re
from io import BytesIO

from docx import Document
from lxml import etree, html as lxml_html
from lxml.html.defs import block_tags

import log


# Полная VK-ссылка
VK_WALL_RE = re.compile(
    r'https?://(?:[\w-]+\.)*vk\.(?:ru|com)/[^\s<>"\']*wall-?\d+_\d+',
    re.IGNORECASE
)

# Фрагмент вида wall-188414783_53864
VK_WALL_FRAGMENT_RE = re.compile(
    r'wall(-?\d+)_(\d+)',
    re.IGNORECASE
)


def html_to_text(value):
    """Сохраняем границы строк и адрес ссылок с подписью вместо URL."""
    if not value.strip():
        return ""
    try:
        root = lxml_html.fragment_fromstring(value, create_parent="div")
    except etree.ParserError as error:
        # lxml не создаёт корневой элемент для одного DOCTYPE.
        if str(error) == "Document is empty":
            return ""
        raise
    for node in root.iterdescendants():
        if node.tag == "a":
            link = VK_WALL_RE.search(node.get("href", ""))
            if link and not VK_WALL_RE.search(node.text_content()):
                node.text = link.group() + " " + (node.text or "")
        if node.tag in block_tags or node.tag == "br":
            node.text = "\n" + (node.text or "")
            node.tail = "\n" + (node.tail or "")
    return root.text_content()


def resolve_email_links(links):
    """Несколько разных постов для одного DOCX нельзя выбирать по порядку писем."""
    by_document = {}
    for link in links:
        posts = by_document.setdefault(link["document"], {})
        post = VK_WALL_FRAGMENT_RE.search(link["url"]).group().lower()
        posts.setdefault(post, link)

    result = {}
    for filename, posts in by_document.items():
        if len(posts) == 1:
            result[filename] = next(iter(posts.values()))
        else:
            log.block(f"Неоднозначная привязка VK: {filename}", level="WARNING")
    return result


def _link_labels(text):
    """Каждая подпись завершает пару. Не переносим ссылку через посторонний текст."""
    pending = set()
    for line in text.splitlines():
        links = list(VK_WALL_RE.finditer(line))
        if not links:
            label = " ".join(line.split())
            if label and pending:
                yield pending, label
                pending = set()
            continue

        for index, link in enumerate(links):
            pending.add(link.group())
            end = links[index + 1].start() if index + 1 < len(links) else len(line)
            suffix = line[link.end():end]
            # Параметры ссылки не входят в идентификатор поста.
            suffix = re.sub(r"^[?#]\S*", "", suffix)
            label = " ".join(suffix.split()).strip(" :-–—,;")
            if label:
                yield pending, label
                pending = set()


def _unquote_label(label):
    label = label.rstrip(" .,:;!?…")
    for left, right in ("«»", "“”", "„“", '""', "''", "‘’"):
        if label.startswith(left) and label.endswith(right):
            return label[1:-1].strip()
    return label


def extract_vk_links(email_data, documents):
    """Явная пара: wall-ссылка и подпись на той же или следующей строке."""
    names = {}
    for document in documents:
        filename = document["filename"]
        for alias in (filename, os.path.splitext(filename)[0]):
            key = " ".join(alias.casefold().split())
            if key:
                names.setdefault(key, set()).add(filename)

    sources = (
        ("Subject", email_data.get("subject", "")),
        ("text/plain", email_data.get("text", "")),
        ("text/html", html_to_text(email_data.get("html", ""))),
    )
    pairs = {}
    for source, text in sources:
        for urls, label in _link_labels(text):
            label = label.casefold()
            # Сначала проверяем буквальное имя, включая его собственную пунктуацию.
            if label not in names:
                label = _unquote_label(label)
            candidates = names.get(label, set())
            if len(candidates) == 1 and len(urls) == 1:
                filename, = candidates
                url, = urls
                pairs[filename, url] = {"document": filename, "url": url, "source": source}
            elif candidates or sum(part.strip() in names for part in re.split(r"[,;/]", label)) > 1:
                log.block(f"Неоднозначная привязка VK в {source}", level="WARNING")

    return list(pairs.values())


def normalize_vk_url(value):
    """
    Превращает найденный wall-фрагмент в полноценную VK-ссылку.
    Если полноценная ссылка уже есть, оставляет её как есть.
    """

    value = html.unescape(value).strip()

    match = VK_WALL_RE.search(value)

    if match:
        return match.group(0)

    match = VK_WALL_FRAGMENT_RE.search(value)

    if match:
        owner_id = match.group(1)
        post_id = match.group(2)

        return (
            f"https://vk.ru/wall"
            f"{owner_id}_{post_id}"
        )

    return None


def extract_vk_links_from_docx(documents):
    """
    Новый механизм.

    Ищет VK wall-ссылки непосредственно внутри каждого DOCX.

    Проверяются два варианта:

    1. Видимый текст документа.
    2. Настоящие внешние hyperlink-адреса DOCX.

    Второй вариант важен, потому что Word может показывать
    пользователю текст ссылки, а настоящий URL хранить отдельно
    в relationships документа.

    Возвращает:

    [
        {
            "document": "уборка.docx",
            "url": "https://vk.ru/wall-188414783_53864",
            "source": "docx",
        }
    ]
    """

    results = []
    seen = set()

    for document_data in documents:
        filename = document_data["filename"]
        data = document_data["data"]

        document = Document(
            BytesIO(data)
        )

        # ---------------------------------------------------------
        # 1. Поиск VK wall в видимом тексте DOCX
        # ---------------------------------------------------------

        text_parts = []

        for element in document.element.body.iter():
            tag = element.tag

            if not isinstance(tag, str):
                continue

            # w:t = обычный текстовый узел Word
            if tag.endswith("}t"):
                if element.text:
                    text_parts.append(element.text)

        visible_text = "\n".join(text_parts)

        for match in VK_WALL_RE.finditer(visible_text):
            url = normalize_vk_url(
                match.group(0)
            )

            if not url:
                continue

            key = (
                filename.lower(),
                url.lower(),
            )

            if key not in seen:
                seen.add(key)

                results.append({
                    "document": filename,
                    "url": url,
                    "source": "docx",
                })

        # ---------------------------------------------------------
        # 2. Поиск URL настоящих DOCX hyperlinks
        # ---------------------------------------------------------

        for element in document.element.body.iter():
            tag = element.tag

            if not isinstance(tag, str):
                continue

            # w:hyperlink
            if not tag.endswith("}hyperlink"):
                continue

            # r:id
            rel_id = None

            for attribute_name, attribute_value in element.attrib.items():
                if attribute_name.endswith("}id"):
                    rel_id = attribute_value
                    break

            if not rel_id:
                continue

            relationship = document.part.rels.get(rel_id)

            if relationship is None:
                continue

            target = relationship.target_ref

            if not target:
                continue

            url = normalize_vk_url(target)

            if not url:
                continue

            key = (
                filename.lower(),
                url.lower(),
            )

            if key not in seen:
                seen.add(key)

                results.append({
                    "document": filename,
                    "url": url,
                    "source": "docx hyperlink",
                })

    return results