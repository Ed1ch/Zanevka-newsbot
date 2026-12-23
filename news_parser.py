import os
import re
import shutil
import subprocess
import tempfile
from html import escape
from itertools import chain

from lxml import html as lxml_html
from lxml.html.defs import block_tags

from eml_parser import save_image


# Числительные прописью игнорируются при сопоставлении имён.
# Список можно дополнять по результатам тестирования.
NUMBER_WORDS = {
    "ноль", "один", "одна", "одно", "два", "две",
    "три", "четыре", "пять", "шесть", "семь",
    "восемь", "девять", "десять", "одиннадцать",
    "двенадцать", "тринадцать", "четырнадцать",
    "пятнадцать", "шестнадцать", "семнадцать",
    "восемнадцать", "девятнадцать", "двадцать",
    "тридцать", "сорок", "пятьдесят", "шестьдесят",
    "семьдесят", "восемьдесят", "девяносто",
    "сто", "двести", "триста", "четыреста",
    "пятьсот", "шестьсот", "семьсот",
    "восемьсот", "девятьсот", "тысяча",
    "тысячи", "тысяч",
}


def normalize_match_words(filename):
    """
    Приводит имя файла к набору значимых слов для сопоставления.

    Правила нормализации изолированы здесь, чтобы их можно было
    расширять по результатам ручного тестирования.
    """
    base = os.path.splitext(filename)[0].casefold().replace("ё", "е")

    base = re.sub(r"[_-]+", " ", base)
    base = re.sub(r"\d+", " ", base)
    base = re.sub(r"[^a-zа-яё\s]", " ", base)
    base = re.sub(r"\s+", " ", base).strip()

    return {
        word
        for word in base.split()
        if word not in NUMBER_WORDS
    }


def get_numeric_only_name(filename):
    """
    Возвращает имя как число, если до расширения находятся только цифры.
    """
    base = os.path.splitext(filename)[0].strip()

    if re.fullmatch(r"\d+", base):
        return base

    return None


def names_match(document_filename, image_filename):
    """
    Определяет, относится ли изображение к документу.

    Для текстовых имён все слова документа должны присутствовать
    в нормализованном имени изображения. Для чисто числовых имён
    используется точное сравнение числа.
    """
    doc_words = normalize_match_words(document_filename)
    image_words = normalize_match_words(image_filename)

    if doc_words:
        return doc_words.issubset(image_words)

    doc_number = get_numeric_only_name(document_filename)
    image_number = get_numeric_only_name(image_filename)

    return (
        doc_number is not None
        and image_number is not None
        and doc_number == image_number
    )


def find_matching_images(document_filename, images):
    """
    Выбирает изображения для документа по тем же правилам,
    которые используются в тестовом стенде.
    """
    return [
        image
        for image in images
        if names_match(document_filename, image["filename"])
    ]


def check_pandoc():
    """
    Проверяет наличие Pandoc в PATH.
    """

    if not shutil.which("pandoc"):
        raise RuntimeError(
            "Pandoc не найден.\n"
            "Установите Pandoc и убедитесь, что он доступен "
            "из командной строки.\n\n"
            "Windows: pandoc.org/installing.html\n"
            "Debian: sudo apt install pandoc"
        )


def convert_docx_to_html(data):
    """
    Конвертирует DOCX в HTML через Pandoc.
    """

    check_pandoc()

    with tempfile.NamedTemporaryFile(
        suffix=".docx",
        delete=False
    ) as temp_file:

        temp_path = temp_file.name

        temp_file.write(data)

    try:

        result = subprocess.run(
            [
                "pandoc",
                temp_path,
                "--from=docx",
                "--to=html",
                "--wrap=none",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

        if result.returncode != 0:

            error = result.stderr.strip()

            raise RuntimeError(
                "Ошибка Pandoc при конвертации DOCX:\n"
                + error
            )

        return result.stdout.strip()

    finally:

        try:
            os.remove(temp_path)
        except OSError:
            pass


def html_to_plain_text(html_content):
    """Разделяем строки, сохраняя слитное написание внутри inline-тегов."""
    if not html_content.strip():
        return ""
    root = lxml_html.fragment_fromstring(html_content, create_parent="div")
    return " ".join(text for text, *_ in _html_lines(root) if text)


def build_excerpt(html_content):
    """
    Берёт первое предложение из текста статьи.
    """

    plain_content = html_to_plain_text(
        html_content
    )

    if not plain_content:
        return ""

    match = re.search(
        r".+?(?:[.!?]+(?:[»”\"]+)?(?:\s|$))",
        plain_content,
        flags=re.DOTALL
    )

    if match:
        return match.group(0).strip()

    return plain_content


MEDIA_TAGS = {"img", "picture", "svg", "math", "object", "embed", "iframe", "video", "audio"}
# В lxml ins и del считаются блоками даже внутри слова.
BLOCK_TAGS = (block_tags - {"ins", "del"}) | {
    "article", "aside", "details", "figure", "figcaption", "footer", "header",
    "main", "nav", "section", "summary",
}


def _html_line_parts(element):
    """Блоки ограничивают строки с обеих сторон. Хвост относится к родителю."""
    if element.text:
        yield element, "text"
    for child in element:
        if child.tag == "br" or child.tag in MEDIA_TAGS:
            yield child, None
        elif isinstance(child.tag, str):
            if child.tag in BLOCK_TAGS:
                yield None, None
            yield from _html_line_parts(child)
            if child.tag in BLOCK_TAGS:
                yield None, None
        if child.tail:
            yield child, "tail"


def _html_lines(root):
    fields = []
    media = []
    for node, field in chain(_html_line_parts(root), [(None, None)]):
        if field:
            fields.append((node, field))
        elif node is None or node.tag == "br":
            text = "".join(getattr(n, key) for n, key in fields)
            yield " ".join(text.split()), fields, media, node
            fields, media = [], []
        else:
            media.append(node)


def extract_title_and_content(data):
    """Выделяет первую текстовую строку и тело из одного результата Pandoc."""
    html_content = convert_docx_to_html(data)
    if not html_content.strip():
        raise ValueError("Документ не содержит текста.")

    root = lxml_html.fragment_fromstring(html_content, create_parent="div")
    title = None
    remove = []
    wrappers = set()
    for text, fields, media, boundary in _html_lines(root):
        if title and (text or media):
            break
        if not text and media:
            continue
        if text:
            title = text
        for node, field in fields:
            wrappers.add(node if field == "text" else node.getparent())
            setattr(node, field, None)
        remove.extend(media)
        if boundary is not None:
            remove.append(boundary)
    else:
        if not title:
            raise ValueError("Документ не содержит текста.")
        raise ValueError("После title нет текста.")

    # br может быть внутри ссылки, продолжающейся в теле. Сначала
    # удаляем фрагменты, затем только опустевшие из-за этого обёртки.
    for node in reversed(remove):
        wrappers.add(node.getparent())
        node.drop_tree()
    for node in wrappers:
        while node is not root and not len(node) and not (node.text or "").strip():
            # Пустая ячейка сохраняет позицию остальных столбцов.
            if node.tag in ("th", "td"):
                break
            parent = node.getparent()
            if parent is None:
                break
            node.drop_tree()
            node = parent

    # Сериализуем также текст на уровне корня с HTML-экранированием.
    content = escape(root.text or "", quote=False) + "".join(
        lxml_html.tostring(child, encoding="unicode") for child in root
    )
    return title, content


def read_docx(data):
    """Возвращает title, HTML и excerpt."""
    title, html_content = extract_title_and_content(data)
    excerpt = build_excerpt(html_content)

    return {
        "title": title,
        "excerpt": excerpt,
        "content": html_content,
    }


def natural_image_sort(images):

    def sort_key(image):

        filename = image["filename"]

        base = os.path.splitext(
            filename
        )[0]

        match = re.search(
            r"(\d+)$",
            base
        )

        if match:
            number = int(
                match.group(1)
            )
        else:
            number = 0

        return number

    return sorted(
        images,
        key=sort_key
    )


def match_batch_images(documents, images):
    return {
        doc["filename"]: find_matching_images(doc["filename"], images)
        for doc in documents
    }


def build_news(documents, images_by_document):

    news_list = []
    saved = {}

    for document in documents:

        doc_filename = document["filename"]

        try:
            parsed = read_docx(
                document["data"]
            )
        except Exception as exc:
            raise RuntimeError(f"Ошибка разбора DOCX {doc_filename}: {exc}") from exc

        paths = []
        for image in natural_image_sort(images_by_document[doc_filename]):
            filename = image["filename"]
            if filename not in saved:
                saved[filename] = save_image(image)
            paths.append(saved[filename])

        news_list.append({

            "document_filename":
                document["filename"],

            "title":
                parsed["title"],

            "excerpt":
                parsed["excerpt"],

            "content":
                parsed["content"],

            "featured_image": paths[0] if paths else None,
            "gallery_images": paths if len(paths) > 1 else [],
        })

    return news_list
