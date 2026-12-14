import os
import re
import shutil
import subprocess
import tempfile

from docx import Document
from io import BytesIO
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


def extract_title_and_content(data):
    """
    Получает title из первой непустой строки DOCX (Enter или Shift+Enter)
    и конвертирует документ Pandoc в HTML.
    """

    document = Document(
        BytesIO(data)
    )

    lines = [
        line.strip()
        for paragraph in document.paragraphs
        for line in paragraph.text.splitlines()
        if line.strip()
    ]

    if not lines:
        raise ValueError(
            "Документ не содержит текста."
        )

    title = normalize_html_whitespace(lines[0])

    html_content = convert_docx_to_html(data)

    if not html_content:
        raise ValueError(
            "Pandoc не вернул HTML."
        )

    return title, html_content



    """
    Упрощённо удаляет HTML-теги для построения excerpt.
    """

    text = re.sub(
        r"<br\s*/?>",
        "\n",
        html_content,
        flags=re.IGNORECASE
    )

    text = re.sub(
        r"</p\s*>",
        "\n\n",
        text,
        flags=re.IGNORECASE
    )

    text = re.sub(
        r"\s+",
        " ",
        text
    )

    # HTML entities
    import html

    text = html.unescape(text)

    text = re.sub(
        r"[ \t]+",
        " ",
        text
    )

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


def _html_line_parts(element):
    """Текстовые фрагменты и структурные переносы в порядке чтения."""
    if element.text:
        yield element.text
    for child in element:
        if child.tag == "br":
            yield child
        elif child.tag in ("img", "svg", "math", "object", "iframe", "video", "audio"):
            # Не считать нетекстовое содержимое пустым разделителем.
            yield "\ufffc"
        else:
            yield from _html_line_parts(child)
        if child.tail:
            yield child.tail


def remove_html_title(html_content, title):
    """Удаляет первую непустую строку, сохраняя HTML после её границы."""
    root = lxml_html.fragment_fromstring(html_content, create_parent="div")
    if (root.text or "").strip():
        raise ValueError("Не удалось сопоставить заголовок с HTML.")

    for block in list(root):
        if block.tag not in ("p", "h1", "h2", "h3", "h4", "h5", "h6"):
            raise ValueError("Не удалось сопоставить заголовок с HTML.")

        parts = []
        boundary = None
        for part in _html_line_parts(block):
            if isinstance(part, str):
                if boundary is None:
                    parts.append(part)
                elif part.strip():
                    break
            elif boundary is not None or "".join(parts).strip():
                # Захватываем также пустые строки между заголовком и телом.
                boundary = part
            else:
                parts.clear()

        first_line = normalize_html_whitespace("".join(parts))
        if not first_line:
            root.remove(block)
            continue
        if first_line != title:
            raise ValueError("Не удалось сопоставить заголовок с HTML.")

        if boundary is None:
            root.remove(block)
        else:
            # Удаляем префикс до br, но сохраняем его предков и хвосты:
            # перенос может быть внутри strong/em/a, продолжающихся в теле.
            ancestors = list(boundary.iterancestors())
            node = boundary
            while node is not block:
                parent = node.getparent()
                parent.text = None
                for sibling in list(parent)[:parent.index(node)]:
                    parent.remove(sibling)
                node = parent
            boundary.drop_tag()
            for ancestor in ancestors:
                if ancestor is block:
                    break
                if not len(ancestor) and not (ancestor.text or "").strip():
                    ancestor.drop_tag()
            if block.text:
                block.text = block.text.lstrip()
            if not len(block) and not (block.text or "").strip():
                root.remove(block)

        return "".join(lxml_html.tostring(child, encoding="unicode") for child in root)

    raise ValueError("Не удалось сопоставить заголовок с HTML.")


def read_docx(data):
    """
    Возвращает title, HTML и excerpt.
    """

    title, html_content = extract_title_and_content(
        data
    )

    # Удаляем только заголовок, а не весь первый абзац Word.
    html_content = remove_html_title(html_content, title)

    if not html_content.strip():
        raise ValueError(
            "После title нет текста."
        )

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
