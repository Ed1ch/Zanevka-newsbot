import os
import re
import shutil
import subprocess
import tempfile

from lxml import html as lxml_html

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


def normalize_html_whitespace(html_content):
    """
    Убирает физические переводы строк и лишние пробелы
    из HTML, не изменяя структуру тегов.
    """

    return re.sub(
        r"\s+",
        " ",
        html_content
    ).strip()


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
    """
    Преобразует HTML в обычный текст для excerpt.
    """

    import html

    text = html_content

    # Абзацы превращаем в разделители текста.
    text = re.sub(
        r"<p\b[^>]*>",
        "",
        text,
        flags=re.IGNORECASE
    )

    text = re.sub(
        r"</p\s*>",
        "\n\n",
        text,
        flags=re.IGNORECASE
    )

    # Переносы строк HTML.
    text = re.sub(
        r"<br\s*/?>",
        "\n",
        text,
        flags=re.IGNORECASE
    )

    # Удаляем остальные HTML-теги.
    text = re.sub(
        r"<[^>]+>",
        "",
        text
    )

    # HTML entities: &quot;, &amp;, &nbsp; и т.д.
    text = html.unescape(text)

    # Неразрывные пробелы превращаем в обычные.
    text = text.replace(
        "\xa0",
        " "
    )

    # Убираем лишние пробелы.
    text = re.sub(
        r"[ \t]+",
        " ",
        text
    )

    # Нормализуем пустые строки.
    text = re.sub(
        r"\n\s*\n+",
        "\n\n",
        text
    )

    return text.strip()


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


MEDIA_TAGS = ("img", "svg", "math", "object", "iframe", "video", "audio")


def _html_line_parts(element):
    """Сохраняем адрес каждого фрагмента, чтобы удалить только нужную строку."""
    if element.text:
        yield element, "text"
    for child in element:
        if child.tag == "br" or child.tag in MEDIA_TAGS:
            yield child, None
        else:
            yield from _html_line_parts(child)
        if child.tail:
            yield child, "tail"


def _html_lines(block):
    fields = []
    media = []
    for node, field in _html_line_parts(block):
        if field:
            fields.append((node, field))
        elif node.tag == "br":
            yield fields, media, node
            fields, media = [], []
        else:
            media.append(node)
    yield fields, media, None


def extract_title_and_content(data):
    """Выделяет первую текстовую строку и тело из одного результата Pandoc."""
    html_content = convert_docx_to_html(data)
    if not html_content.strip():
        raise ValueError("Документ не содержит текста.")

    root = lxml_html.fragment_fromstring(html_content, create_parent="div")
    title = None
    has_body = False
    for block in list(root):
        if block.tag not in ("p", "h1", "h2", "h3", "h4", "h5", "h6"):
            if title:
                has_body = True
                break
            if any(getattr(node, field).strip()
                   for node, field in _html_line_parts(block) if field):
                raise ValueError(f"Неподдерживаемый блок заголовка <{block.tag}>.")
            continue

        # Откладываем удаление узлов до конца обхода: br может быть
        # внутри ссылки или форматирования, продолжающегося в теле.
        remove = []
        wrappers = set()
        for fields, media, boundary in _html_lines(block):
            text = normalize_html_whitespace("".join(
                getattr(node, field) for node, field in fields
            ))
            if title and (text or media):
                has_body = True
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

        # drop_tree переносит хвост узла к соседу или родителю.
        for node in reversed(remove):
            wrappers.add(node.getparent())
            node.drop_tree()
        # Убираем лишь опустевшие обёртки удалённых фрагментов.
        for node in wrappers:
            while node is not block and not len(node) and not (node.text or "").strip():
                parent = node.getparent()
                if parent is None:
                    break
                node.drop_tag()
                node = parent
        if block.text:
            block.text = block.text.lstrip()
        if not len(block) and not (block.text or "").strip():
            root.remove(block)
        if has_body:
            break

    if not title:
        raise ValueError("Документ не содержит текста.")
    if not has_body:
        raise ValueError("После title нет текста.")

    return title, "".join(lxml_html.tostring(child, encoding="unicode") for child in root)


def read_docx(data):
    """Возвращает title, HTML и excerpt."""
    title, html_content = extract_title_and_content(data)

    # Убираем физические переводы строк
    # и лишние пробелы из HTML.
    html_content = normalize_html_whitespace(
        html_content
    )

    excerpt = build_excerpt(
        html_content
    )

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


def build_news(documents, images):

    news_list = []

    for document in documents:

        doc_filename = document["filename"]

        try:
            parsed = read_docx(
                document["data"]
            )
        except Exception as exc:
            raise RuntimeError(f"Ошибка разбора DOCX {doc_filename}: {exc}") from exc

        doc_base = os.path.splitext(
            doc_filename
        )[0]

        news_images = find_matching_images(
            doc_filename,
            images
        )

        news_images = natural_image_sort(
            news_images
        )

        featured_image = None
        gallery_images = []

        if len(news_images) == 1:

            featured_image = save_image(
                news_images[0],
                doc_base
            )

        elif len(news_images) > 1:

            featured_image = save_image(
                news_images[0],
                doc_base
            )

            for image in news_images:

                path = save_image(
                    image,
                    doc_base
                )

                gallery_images.append(
                    path
                )

        news_list.append({

            "document_filename":
                document["filename"],

            "title":
                parsed["title"],

            "excerpt":
                parsed["excerpt"],

            "content":
                parsed["content"],

            "featured_image":
                featured_image,

            "gallery_images":
                gallery_images,

            "gallery_columns":
                3,
        })

    return news_list
