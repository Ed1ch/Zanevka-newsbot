"""Offline batch checks: python probe/check_batch.py. No real mail or WP calls."""

from base64 import b64decode
from email.message import EmailMessage
from html import escape
from io import BytesIO
import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import MagicMock, patch

import check_logging as harness
from docx import Document
from docx.shared import Cm
from lxml import etree, html as lxml_html
import eml_links
import image_manager
import integrity_check
import log
import mail_downloader as mail
import main
import news_parser
import prelaunch
import wordpress


def document_bytes(title="Заголовок", text="Содержимое новости."):
    document = Document()
    document.add_paragraph(title)
    document.add_paragraph(text)
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


def fake_docx_html(data):
    """Faithful plain paragraph/line-break fixture instead of a fixed title."""
    paragraphs = Document(BytesIO(data)).paragraphs
    return "".join(
        "<p>" + escape(paragraph.text).replace("\n", "<br />") + "</p>"
        for paragraph in paragraphs if paragraph.text.strip()
    )


def email_bytes(attachments=(), text="Материалы для публикации."):
    message = EmailMessage()
    message["Subject"] = "ЗГП"
    message["From"] = "sender@example.invalid"
    message["To"] = "news@example.invalid"
    message.set_content(text)
    for name, data in attachments:
        message.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return message.as_bytes()


class WordPressGalleryChecks(unittest.TestCase):
    def test_gallery_links_to_media_files(self):
        news = {
            "content": "<p>Body</p>",
            "gallery_media_ids": [123, 456],
            "vk_embed": "<iframe></iframe>",
        }
        with patch.object(wordpress, "GALLERY_COLUMNS", 4), \
                patch.object(wordpress, "GALLERY_SIZE", "medium"):
            self.assertEqual(
                wordpress.build_post_content(news),
                '<p>Body</p>\n\n'
                '[gallery columns="4" size="medium" link="file" ids="123,456"]'
                '\n\n<iframe></iframe>',
            )

    def test_no_gallery_without_media(self):
        self.assertEqual(
            wordpress.build_post_content({"content": "<p>Body</p>", "gallery_media_ids": []}),
            "<p>Body</p>",
        )


class FilenameMatchingChecks(unittest.TestCase):
    def test_yo_matching(self):
        for doc, image, expected in (
            ("ёлка.docx", "елка2.jpg", True),
            ("елка.docx", "ёлка3.jpg", True),
            ("ЁЛКА.docx", "Елка4.jpg", True),
            ("ёлка.docx", "музей.jpg", False),
            ("123.docx", "123.jpg", True),
            ("123.docx", "124.jpg", False),
        ):
            with self.subTest(doc=doc, image=image):
                self.assertEqual(news_parser.names_match(doc, image), expected)

    def test_yo_integrity_and_ambiguity(self):
        documents = [{"filename": "ёлка.docx"}]
        images = [{"filename": f"елка{i}.jpg"} for i in range(2, 6)]
        report = integrity_check.check_integrity(
            news_parser.match_batch_images(documents, images), images)
        self.assertFalse(report["incomplete"])
        self.assertEqual(report["matches"], [
            ("ёлка.docx", [image["filename"] for image in images]),
        ])
        self.assertEqual(report["unmatched_images"], [])
        self.assertEqual(report["ambiguous_images"], {})
        self.assertEqual(report["documents_without_media"], [])

        report = integrity_check.check_integrity(
            news_parser.match_batch_images(documents + [{"filename": "елка.docx"}], images), images)
        self.assertFalse(report["incomplete"])
        self.assertEqual(report["ambiguous_images"], {
            image["filename"]: ["ёлка.docx", "елка.docx"] for image in images
        })


class DocxParserChecks(unittest.TestCase):
    def parse(self, title, body, html):
        with patch.object(news_parser, "convert_docx_to_html", return_value=html):
            return news_parser.read_docx(document_bytes(title, body))

    def test_title_in_separate_paragraph(self):
        result = self.parse("Заголовок", "Тело новости.",
                            "<p><strong>Заголовок</strong></p><p>Тело новости.</p>")
        self.assertEqual(result["title"], "Заголовок")
        self.assertEqual(result["content"], "<p>Тело новости.</p>")
        self.assertEqual(result["excerpt"], "Тело новости.")

    def test_soft_break_in_formatted_paragraph_keeps_body_and_link(self):
        result = self.parse(
            "Заголовок\n\nТело новости.\nПодробнее", "",
            '<p><strong>Заголовок<br /><br />Тело новости.</strong>'
            '<br /><a href="https://example.invalid/report">Подробнее</a></p>')
        self.assertEqual(result["title"], "Заголовок")
        self.assertEqual(result["content"],
                         '<p><strong>Тело новости.</strong><br>'
                         '<a href="https://example.invalid/report">Подробнее</a></p>')
        self.assertEqual(result["excerpt"], "Тело новости.")

    def test_breaks_inside_title_formatting_keep_unformatted_body(self):
        result = self.parse("Длинный заголовок\n\nТело новости.", "",
                            "<p><strong>Длинный\nзаголовок<br /><br />\n</strong>"
                            "Тело новости.</p>")
        self.assertEqual(result["title"], "Длинный заголовок")
        self.assertEqual(result["content"], "<p>Тело новости.</p>")

    def test_leading_blank_lines_and_heading_element(self):
        result = self.parse("\nЗаголовок", "Тело новости.",
                            "<p> </p><h1><br />Заголовок</h1><p>Тело новости.</p>")
        self.assertEqual(result["title"], "Заголовок")
        self.assertEqual(result["content"], "<p>Тело новости.</p>")

    def test_title_only_reports_filename(self):
        with patch.object(news_parser, "convert_docx_to_html",
                          return_value="<p><strong>Заголовок<br /><br /></strong></p>"):
            with self.assertRaisesRegex(RuntimeError, r"broken\.docx: После title нет текста"):
                news_parser.build_news(
                    [{"filename": "broken.docx", "data": document_bytes("Заголовок\n\n", "")}],
                    {"broken.docx": []})

    def test_picture_before_title_with_real_pandoc(self):
        pixel = b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
            "+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        document = Document()
        paragraph = document.add_paragraph()
        paragraph.add_run().add_picture(BytesIO(pixel))
        paragraph.add_run("Салют")
        document.add_paragraph("Первое предложение. Второе.")
        stream = BytesIO()
        document.save(stream)
        data = stream.getvalue()

        with patch.object(news_parser, "convert_docx_to_html",
                          wraps=news_parser.convert_docx_to_html) as convert:
            news, = news_parser.build_news([{"filename": "салют.docx", "data": data}], {"салют.docx": []})
        convert.assert_called_once_with(data)
        self.assertEqual(news["title"], "Салют")
        self.assertEqual(news["content"], "<p>Первое предложение. Второе.</p>")
        self.assertEqual(news["excerpt"], "Первое предложение.")

    def test_long_paragraph_and_soft_break_with_real_pandoc(self):
        line = " ".join(["Длинный абзац с обычными пробелами."] * 8)
        parsed = news_parser.read_docx(document_bytes(text=line + "\nПродолжение"))
        paragraph = lxml_html.fragment_fromstring(parsed["content"])
        self.assertEqual(paragraph.text, line)
        self.assertEqual([child.tag for child in paragraph], ["br"])
        self.assertEqual(paragraph[0].tail.strip(), "Продолжение")

    def test_table_title_preserves_columns_with_real_pandoc(self):
        document = Document()
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "Заголовок"
        table.cell(0, 1).text = "Цена"
        table.cell(1, 0).text = "Книга"
        table.cell(1, 1).text = "100"
        stream = BytesIO()
        document.save(stream)
        parsed = news_parser.read_docx(stream.getvalue())
        self.assertEqual(parsed["title"], "Заголовок")
        rows = lxml_html.fragment_fromstring(parsed["content"]).xpath(".//tr")
        self.assertEqual([[cell.text_content().strip() for cell in row] for row in rows],
                         [["", "Цена"], ["Книга", "100"]])

    def test_nested_blocks_with_real_pandoc(self):
        for style in ("List Bullet", "List Number", "Quote", None):
            with self.subTest(style=style):
                document = Document()
                paragraph = document.add_paragraph("Салют 🎉", style)
                if style is None:
                    paragraph.paragraph_format.left_indent = Cm(2)
                paragraph.add_run(" сегодня").bold = True
                paragraph.add_run().add_break()
                paragraph.add_run("Первый абзац").italic = True
                document.add_paragraph("Второй абзац.")
                stream = BytesIO()
                document.save(stream)
                parsed = news_parser.read_docx(stream.getvalue())
                self.assertEqual(parsed["title"], "Салют 🎉 сегодня")
                self.assertIn("<em>Первый абзац</em>", parsed["content"])
                self.assertEqual(parsed["excerpt"], "Первый абзац Второй абзац.")
                if style is None:
                    self.assertIn("<blockquote>", parsed["content"])

    def test_nested_title_media_spacing_and_excerpt(self):
        result = self.parse("", "", '<section><ul><li><a href="/news"><img alt="alt">'
                            'Са<strong>лют</strong>  🎉<img src="title"><br>'
                            'Первая  часть</a></li><li>Вто<em>рая</em></li></ul>'
                            '<pre>Три   слова.\n  Далее</pre></section>')
        self.assertEqual(result["title"], "Салют 🎉")
        self.assertEqual(result["content"], '<section><ul><li><a href="/news">'
                         'Первая  часть</a></li><li>Вто<em>рая</em></li></ul>'
                         '<pre>Три   слова.\n  Далее</pre></section>')
        self.assertEqual(result["excerpt"], "Первая часть Вторая Три слова.")

    def test_body_requires_text_or_media_after_title(self):
        with self.assertRaisesRegex(ValueError, "После title"):
            self.parse("", "", "<div>Тема</div><ul><li><br>&nbsp;<!--пусто--></li></ul>")
        media = '<figure><img src="photo"></figure>'
        result = self.parse("", "", "<blockquote>Тема</blockquote>" + media)
        self.assertEqual(result["content"], media)
        self.assertEqual(result["excerpt"], "")

    def test_leading_nontext_figure_is_preserved(self):
        figure = '<figure><img src="first"></figure>'
        result = self.parse("Заголовок", "Тело.", figure + "<p>Заголовок</p><p>Тело.</p>")
        self.assertEqual(result["title"], "Заголовок")
        self.assertEqual(result["content"], figure + "<p>Тело.</p>")

    def test_leading_media_and_nested_link_survive_title_removal(self):
        result = self.parse("Исходный текст", "",
                            '<p><img src="first"></p><p><strong><em>Заголовок<br>'
                            '<a href="/news">Тело.</a></em></strong></p>')
        self.assertEqual(result["title"], "Заголовок")
        self.assertEqual(result["content"], '<p><img src="first"></p>'
                         '<p><strong><em><a href="/news">Тело.</a></em></strong></p>')

    def test_media_on_separate_lines_is_preserved(self):
        result = self.parse("", "", '<p><img src="first"><br>Заголовок<br><br>'
                            '<img src="second"><br>Тело.</p>')
        self.assertEqual(result["title"], "Заголовок")
        self.assertEqual(result["content"], '<p><img src="first"><br>'
                         '<img src="second"><br>Тело.</p>')
        self.assertEqual(result["excerpt"], "Тело.")

    def test_missing_text_or_body_reports_filename(self):
        for html, error in (
            ("", "Документ не содержит текста"),
            ('<p><img src="first"></p>', "Документ не содержит текста"),
            ('<p><img src="first"></p><p>Заголовок</p><p><br></p>', "После title нет текста"),
        ):
            with self.subTest(html=html), patch.object(
                    news_parser, "convert_docx_to_html", return_value=html):
                with self.assertRaisesRegex(RuntimeError, r"broken\.docx: " + error):
                    news_parser.build_news([{"filename": "broken.docx", "data": b""}], {"broken.docx": []})


class EmailVKChecks(unittest.TestCase):
    documents = [{"filename": name} for name in ("Турнир.docx", "Турнир юниоров.docx")]
    url = "https://vk.ru/wall-1_2"

    def test_mentions_and_explicit_labels(self):
        for key in ("subject", "text", "html"):
            for label in ("Турнир", "турнир.DOCX"):
                with self.subTest(key=key, label=label):
                    self.assertEqual(eml_links.extract_vk_links({key: label}, self.documents), [])
                    link, = eml_links.extract_vk_links({key: self.url + " — " + label}, self.documents)
                    self.assertEqual(link["document"], "Турнир.docx")
                    self.assertEqual(link["url"], self.url)

    def test_empty_html_alternative_keeps_plain_link(self):
        data = {"text": self.url + "\nТурнир.docx", "html": "<!DOCTYPE html>"}
        link, = eml_links.extract_vk_links(data, self.documents)
        self.assertEqual(link, {"document": "Турнир.docx", "url": self.url, "source": "text/plain"})
        with patch.object(lxml_html, "fragment_fromstring", side_effect=etree.ParserError("failure")):
            with self.assertRaisesRegex(etree.ParserError, "failure"):
                eml_links.extract_vk_links({**data, "html": "<p>Текст</p>"}, self.documents)

    def test_quoted_and_punctuated_exact_labels(self):
        for suffix, expected in (
            (" — «Турнир.docx»", "Турнир.docx"),
            ("\nТурнир.docx.", "Турнир.docx"),
            (' "Турнир".', "Турнир.docx"),
            (" “Турнир юниоров.docx”!", "Турнир юниоров.docx"),
        ):
            with self.subTest(suffix=suffix):
                link, = eml_links.extract_vk_links({"text": self.url + suffix}, self.documents)
                self.assertEqual(link["document"], expected)
        for suffix in (" «Турнир.docx» завтра.", "\nТурнир.docx.bak.", " «Турнирный»."):
            with self.subTest(suffix=suffix):
                self.assertEqual(eml_links.extract_vk_links({"text": self.url + suffix}, self.documents), [])

    def test_multiple_pairs_in_one_source(self):
        other = "https://vk.com/wall-3_4"
        text = f"{self.url}?from=feed Турнир.docx; {other} Турнир юниоров"
        links = eml_links.extract_vk_links({"text": text}, self.documents)
        self.assertEqual([(link["document"], link["url"]) for link in links],
                         [("Турнир.docx", self.url), ("Турнир юниоров.docx", other)])

    def test_html_link_and_longer_name(self):
        source = f'<p><a href="{self.url}">Турнир <b>юниоров.docx</b></a></p><p>Турнир</p>'
        link, = eml_links.extract_vk_links({"html": source}, self.documents)
        self.assertEqual(link["document"], "Турнир юниоров.docx")

    def test_no_distant_or_partial_matches(self):
        for suffix in ("про Турнир", "Турнирный", "Другое.docx\nТурнир", "Турнир.jpg"):
            with self.subTest(suffix=suffix):
                data = {"text": self.url + "\n" + suffix}
                self.assertEqual(eml_links.extract_vk_links(data, self.documents), [])
        self.assertEqual(eml_links.extract_vk_links(
            {"subject": self.url, "text": "Турнир.docx"}, self.documents), [])

    def test_ambiguous_label_warning_and_journal_failure(self):
        data = {"text": self.url + " Турнир.docx, Турнир юниоров.docx"}
        with patch.object(log, "block") as warning:
            self.assertEqual(eml_links.extract_vk_links(data, self.documents), [])
            warning.assert_called_once()
            warning.side_effect = log.LogWriteError("disk")
            with self.assertRaises(log.LogWriteError):
                eml_links.extract_vk_links(data, self.documents)


class BatchChecks(unittest.TestCase):
    def setUp(self):
        harness.LoggingChecks.setUp(self)
        self.box = {}
        self.seen = set()
        self.copied = []
        self.events = []
        self.refuse_unseen = None
        self.on_fetch = None
        self.stack.enter_context(patch.object(main, "OUTPUT_DIR", str(self.root / "extracted_images")))
        self.stack.enter_context(patch.object(mail, "IMAP_OUTPUT_DIR", str(self.root / "eml")))
        old_cwd = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old_cwd)
        self.connection.uid.side_effect = self.uid
        self.search = self.stack.enter_context(patch.object(mail, "search_unseen_news",
            side_effect=lambda _: [(uid, "ЗГП") for uid in sorted(self.box, key=int) if uid not in self.seen]))
        # Exercise real MIME/DOCX parsing and image matching; only Pandoc is substituted.
        self.stack.enter_context(patch.object(news_parser, "convert_docx_to_html",
            side_effect=fake_docx_html))
        self.posts = self.stack.enter_context(patch.object(main, "create_post",
            side_effect=lambda n: {"id": 100, "link": "https://example.invalid/news/100", "status": "draft"}))
        self.upload = self.stack.enter_context(patch.object(main, "upload_media", return_value={"wp_id": 42}))
        self.preview_upload = self.stack.enter_context(patch.object(main, "upload_media_bytes", return_value={"wp_id": 43}))
        self.default = self.stack.enter_context(patch.object(main, "get_default_media_id", return_value=77))

    def uid(self, command, uid, *args):
        if command == "fetch":
            if args[0] == "(FLAGS)":
                flags = b"\\Seen" if uid in self.seen else b""
                return "OK", [b"1 (UID " + uid.encode() + b" FLAGS (" + flags + b"))"]
            self.assertEqual(args[0], "(BODY.PEEK[])")
            if self.on_fetch is not None:
                self.on_fetch(uid)
            return "OK", [(b"1 (BODY[])", self.box[uid])]
        if command == "store":
            if args[1] == "(\\Seen)":
                if args[0] == "-FLAGS":
                    self.events.append(("unseen", uid))
                    if uid != self.refuse_unseen:
                        self.seen.discard(uid)
                else:
                    self.seen.add(uid)
            return "OK", []
        if command == "copy":
            self.copied.append(uid)
            return "OK", []
        raise AssertionError((command, uid, args))

    def add(self, uid, attachments=(), text="Материалы."):
        self.box[str(uid)] = email_bytes(attachments, text)

    def assert_clean(self):
        for folder in ("eml", "extracted_images"):
            directory = self.root / folder
            self.assertFalse(directory.exists() and any(directory.iterdir()))
        self.assertFalse(log._logger.handlers)
        lock = prelaunch.acquire_process_lock()
        self.assertIsNotNone(lock)
        prelaunch.release_process_lock(lock)

    def test_shared_matching_and_single_save_per_image(self):
        self.add(1, [("Ёлка.docx", document_bytes()), ("Елка.docx", document_bytes())])
        self.add(2, [("елка10.jpg", b"ten"), ("елка2.jpg", b"two")])
        with patch.object(news_parser, "names_match", wraps=news_parser.names_match) as match, \
                patch.object(news_parser, "save_image", wraps=news_parser.save_image) as save:
            prelaunch.main()
        self.assertEqual(match.call_count, 4)
        self.assertEqual(save.call_count, 2)
        self.assertEqual(self.posts.call_count, 2)
        for call in self.posts.call_args_list:
            news = call.args[0]
            self.assertEqual(news["featured_image"], news["gallery_images"][0])
            self.assertEqual([Path(p).name for p in news["gallery_images"]], ["елка2.jpg", "елка10.jpg"])
            self.assertNotIn("gallery_columns", news)
        self.assert_clean()

    def test_mixed_mentions_conflict_and_single_deferral(self):
        self.add(1, [("Турнир.docx", document_bytes()), ("Турнир.jpg", b"photo"),
                     ("Спорт.docx", document_bytes())],
                 text="Турнир.docx устраиваем завтра.\nhttps://vk.ru/wall-1_2 Спорт")
        self.add(2, text="https://vk.ru/wall-1_3\nСпорт.docx\nТурнир")
        with patch.object(main, "process_vk") as vk:
            prelaunch.main()
            self.assertTrue(prelaunch.DELAYED_PUBLISH_FILE.exists())
            self.posts.assert_not_called()
            self.upload.assert_not_called()
            self.default.assert_not_called()
            self.assertIn("Неоднозначная привязка VK", harness.LoggingChecks.text(self))
            prelaunch.main()
            vk.assert_not_called()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assertEqual([c.args[0]["featured_media_id"] for c in self.posts.call_args_list], [42, 77])
        self.assert_clean()

    def test_docx_and_photo_in_different_emails_share_one_batch(self):
        self.add(1, [("Уборка.docx", document_bytes())])
        self.add(2, [("Уборка_1.jpg", b"photo")])
        prelaunch.main()
        self.posts.assert_called_once()
        self.upload.assert_called_once()
        self.default.assert_not_called()
        self.assertEqual(self.copied, ["1", "2"])
        self.search.assert_called_once()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assert_clean()

    def test_deferred_batch_is_redownloaded_with_later_email(self):
        self.add(1, [("Уборка.docx", document_bytes())])
        original_open = Path.open

        def observe_flag(path, *args, **kwargs):
            if path == prelaunch.DELAYED_PUBLISH_FILE and args and args[0] == "x":
                self.assertEqual(self.seen, set())
                self.assertEqual(self.events, [("unseen", "1")])
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", autospec=True, side_effect=observe_flag):
            prelaunch.main()
        self.assertTrue(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.posts.assert_not_called()
        self.default.assert_not_called()
        self.assert_clean()
        self.add(2, [("Уборка_1.jpg", b"late photo")])
        prelaunch.main()
        self.posts.assert_called_once()
        self.assertEqual(self.copied, ["1", "2"])
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assert_clean()

    def test_repeat_uses_existing_default_once_for_two_news(self):
        self.add(1, [("Уборка.docx", document_bytes("Первая")),
                     ("Спорт.docx", document_bytes("Вторая"))])
        prelaunch.main()
        self.assertTrue(prelaunch.DELAYED_PUBLISH_FILE.exists())
        prelaunch.main()
        self.assertEqual(self.posts.call_count, 2)
        self.default.assert_called_once()
        self.upload.assert_not_called()
        for call in self.posts.call_args_list:
            self.assertEqual(call.args[0]["featured_media_id"], 77)
            self.assertEqual(call.args[0]["gallery_media_ids"], [])
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assert_clean()

    def test_duplicate_names_keep_first_bytes_without_postponement(self):
        self.add(1, [("Уборка.docx", document_bytes("Первая версия")), ("Уборка.jpg", b"first")])
        self.add(2, [("УБОРКА.DOCX", document_bytes("Вторая версия")), ("УБОРКА.JPG", b"different")])
        prelaunch.main()
        self.posts.assert_called_once()
        self.assertEqual(self.posts.call_args.args[0]["title"], "Первая версия")
        self.upload.assert_called_once()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        text = next(self.logs.glob("*.txt")).read_text(encoding="utf-8")
        self.assertEqual(text.count("Дубль вложения пропущен"), 2)
        self.assert_clean()

    def test_gallery_reuses_featured_upload(self):
        self.add(1, [("Уборка.docx", document_bytes()), ("Уборка_1.jpg", b"first"),
                     ("Уборка_2.jpg", b"second")])
        prelaunch.main()
        self.assertEqual(self.upload.call_count, 2)
        news = self.posts.call_args.args[0]
        self.assertEqual(len(news["gallery_media_ids"]), 2)
        self.assertEqual(news["featured_media_id"], news["gallery_media_ids"][0])
        self.assert_clean()

    def test_default_lookup_failure_skips_only_affected_news(self):
        self.add(1, [("Спорт.docx", document_bytes()), ("Уборка.docx", document_bytes()),
                     ("Уборка.jpg", b"photo")])
        prelaunch.DELAYED_PUBLISH_FILE.touch()
        self.default.side_effect = RuntimeError("default image not found")
        prelaunch.main()
        self.posts.assert_called_once()
        self.assertEqual(self.posts.call_args.args[0]["document_filename"], "Уборка.docx")
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assertEqual(self.copied, [])
        self.assert_clean()

    def test_orphan_photo_defers_once_then_publishes_available_news(self):
        self.add(1, [("Уборка.docx", document_bytes()), ("Уборка.jpg", b"photo"), ("Спорт.jpg", b"orphan")])
        prelaunch.main()
        self.posts.assert_not_called()
        self.assertTrue(prelaunch.DELAYED_PUBLISH_FILE.exists())
        prelaunch.main()
        self.posts.assert_called_once()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assert_clean()

    def test_vk_without_photo_does_not_defer_and_keeps_video_if_preview_missing(self):
        self.add(1, [("Видео.docx", document_bytes(text="https://vk.ru/wall-1_2")),
                     ("Уборка.docx", document_bytes()), ("Уборка.jpg", b"photo")])
        with patch.object(main, "get_vk_video_from_post", return_value={"player": "https://example.invalid/player"}):
            prelaunch.main()
        self.assertEqual(self.posts.call_count, 2)
        video, photo = [call.args[0] for call in self.posts.call_args_list]
        self.assertEqual(video["featured_media_id"], 77)
        self.assertIn("https://example.invalid/player", video["vk_embed"])
        self.assertEqual(photo["featured_media_id"], 42)
        self.default.assert_called_once()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assertEqual(self.copied, ["1"])
        self.assert_clean()

    def test_vk_failure_without_photo_uses_default_and_keeps_own_photo(self):
        self.add(1, [("Видео.docx", document_bytes(text="https://vk.ru/wall-1_2")),
                     ("Спорт.docx", document_bytes(text="https://vk.ru/wall-1_3")),
                     ("Спорт.jpg", b"photo"),
                     ("Уборка.docx", document_bytes(text="https://vk.ru/wall-1_4"))])
        with patch.object(main, "get_vk_video_from_post", side_effect=RuntimeError("VK fixture failure")):
            prelaunch.main()
        self.assertEqual(self.posts.call_count, 3)
        for call, media_id in zip(self.posts.call_args_list, [77, 42, 77]):
            news = call.args[0]
            self.assertEqual(news["featured_media_id"], media_id)
            self.assertFalse(news.get("vk_embed"))
        self.default.assert_called_once()
        self.assertEqual(self.copied, ["1"])
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assert_clean()

    def test_vk_preview_download_or_upload_failure_keeps_available_media(self):
        self.add(1, [("Видео.docx", document_bytes(text="https://vk.ru/wall-1_2")),
                     ("Спорт.docx", document_bytes(text="https://vk.ru/wall-1_3")),
                     ("Спорт.jpg", b"photo")])
        with patch.object(main, "get_vk_video_from_post", return_value={
                "player": "https://example.invalid/player", "preview": "https://example.invalid/preview"}), \
             patch.object(main, "download_vk_preview", side_effect=[
                 RuntimeError("preview download failed"), (b"preview", "image/jpeg", ".jpg")]):
            self.preview_upload.side_effect = RuntimeError("preview upload failed")
            prelaunch.main()
        self.assertEqual(self.posts.call_count, 2)
        for call, media_id in zip(self.posts.call_args_list, [77, 42]):
            self.assertEqual(call.args[0]["featured_media_id"], media_id)
            self.assertIn("https://example.invalid/player", call.args[0]["vk_embed"])
        self.default.assert_called_once()
        self.preview_upload.assert_called_once()
        self.assertEqual(self.copied, ["1"])
        self.assert_clean()

    def test_vk_fallback_does_not_swallow_log_write_error(self):
        self.add(1, [("Видео.docx", document_bytes(text="https://vk.ru/wall-1_2"))])
        with patch.object(main, "process_vk", side_effect=log.LogWriteError("disk fixture failure")):
            with self.assertRaises(log.LogWriteError):
                prelaunch.main()
        self.posts.assert_not_called()
        self.default.assert_not_called()
        self.assertEqual(self.copied, [])
        self.assert_clean()

    def test_vk_preview_replaces_default_and_docx_link_has_priority(self):
        self.add(1, [("Видео.docx", document_bytes(text="https://vk.ru/wall-1_2"))],
                 text="https://vk.ru/wall-3_4\nВидео.docx")
        with patch.object(main, "get_vk_video_from_post", return_value={"preview": "https://example.invalid/preview"}) as vk, \
             patch.object(main, "download_vk_preview", return_value=(b"preview", "image/jpeg", ".jpg")):
            prelaunch.main()
        vk.assert_called_once_with("https://vk.ru/wall-1_2")
        self.posts.assert_called_once()
        self.assertEqual(self.posts.call_args.args[0]["featured_media_id"], 43)
        self.default.assert_not_called()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assert_clean()

    def test_vk_reference_in_later_email_can_match_previous_docx(self):
        self.add(1, [("Видео.docx", document_bytes())])
        self.add(2, text="https://vk.ru/wall-3_4\nВидео.docx")
        with patch.object(main, "get_vk_video_from_post", return_value={"preview": "https://example.invalid/preview"}), \
             patch.object(main, "download_vk_preview", return_value=(b"preview", "image/jpeg", ".jpg")):
            prelaunch.main()
        self.posts.assert_called_once()
        self.default.assert_not_called()
        self.assert_clean()

    def test_email_text_boundaries_are_preserved(self):
        self.add(1, [("Видео.docx", document_bytes())], text="https://vk.ru/wall-3_4")
        self.add(2, text="Видео.docx")
        prelaunch.main()
        self.posts.assert_not_called()
        self.assertTrue(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assert_clean()

    def test_later_arrival_does_not_extend_snapshot(self):
        self.add(1, [("Уборка.docx", document_bytes()), ("Уборка.jpg", b"photo")])
        self.on_fetch = lambda _: self.add(2, [("Спорт.docx", document_bytes()), ("Спорт.jpg", b"photo")])
        prelaunch.main()
        self.assertEqual(self.posts.call_count, 1)
        self.assertEqual(self.seen, {"1"})
        self.assert_clean()

    def test_terminal_download_error_stops_whole_batch_and_cleans(self):
        self.add(1, [("Уборка.docx", document_bytes())])
        self.add(2, [("Уборка.jpg", b"photo")])
        self.add(3, [("Спорт.docx", document_bytes())])
        original = mail.download_by_uid
        calls = []

        def download(connection, uid):
            calls.append(uid)
            if uid == "2":
                raise OSError("download failed")
            return original(connection, uid)

        with patch.object(mail, "download_by_uid", side_effect=download), patch.object(mail.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "не удалось скачать UID 2"):
                prelaunch.main()
        self.assertEqual(calls, ["1"] + ["2"] * mail.IMAP_RETRY_COUNT)
        self.posts.assert_not_called()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assert_clean()

    def test_corrupt_eml_stops_preparation_without_delay(self):
        self.box["1"] = b"Subject: ZGP\nContent-Type: multipart/mixed; boundary=missing\n\ninvalid"
        with self.assertRaises(Exception):
            prelaunch.main()
        self.posts.assert_not_called()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assertEqual(self.seen, {"1"})
        self.assert_clean()

    def test_corrupt_base64_attachment_stops_preparation(self):
        self.box["1"] = (
            b'Subject: ZGP\r\nContent-Type: multipart/mixed; boundary="part"\r\n\r\n'
            b'--part\r\nContent-Type: application/octet-stream\r\n'
            b'Content-Disposition: attachment; filename="news.docx"\r\n'
            b'Content-Transfer-Encoding: base64\r\n\r\n!bad!\r\n--part--\r\n'
        )
        with self.assertRaises(Exception):
            prelaunch.main()
        self.posts.assert_not_called()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assert_clean()

    def test_unconfirmed_unseen_does_not_create_flag_or_publish(self):
        self.add(1, [("Уборка.docx", document_bytes())])
        self.refuse_unseen = "1"
        with self.assertRaisesRegex(RuntimeError, "не подтвердил UNSEEN"):
            prelaunch.main()
        self.posts.assert_not_called()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assert_clean()

    def test_flag_creation_failure_has_no_mail_rollback(self):
        self.add(1, [("Уборка.docx", document_bytes())])
        original = Path.open

        def fail_flag(path, *args, **kwargs):
            if path == prelaunch.DELAYED_PUBLISH_FILE and args and args[0] == "x":
                raise OSError("flag creation failed")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", autospec=True, side_effect=fail_flag):
            with self.assertRaisesRegex(OSError, "flag creation failed"):
                prelaunch.main()
        self.assertEqual(self.seen, set())
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.posts.assert_not_called()
        self.assert_clean()

    def test_repeat_flag_is_consumed_on_error_and_empty_mailbox(self):
        prelaunch.DELAYED_PUBLISH_FILE.touch()
        with patch.object(mail, "search_unseen_news", side_effect=OSError("IMAP down")):
            with self.assertRaisesRegex(OSError, "IMAP down"):
                prelaunch.main()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        prelaunch.DELAYED_PUBLISH_FILE.touch()
        prelaunch.main()
        self.assertFalse(prelaunch.DELAYED_PUBLISH_FILE.exists())
        self.assert_clean()

    def test_lock_is_held_through_pipeline_and_stale_file_is_harmless(self):
        Path(prelaunch.LOCK_FILE).touch()

        def run(**kwargs):
            self.assertIsNone(prelaunch.acquire_process_lock())
            return 0, 0, 0, 0

        with patch.object(main, "run_pipeline", side_effect=run):
            prelaunch.main()
        self.assert_clean()

    def test_legacy_script_entry_uses_prelaunch(self):
        for result in (None, 1):
            with patch.object(prelaunch, "main", return_value=result) as launch:
                with self.assertRaises(SystemExit) as exit:
                    runpy.run_path(str(harness.ROOT / "main.py"), run_name="__main__")
            self.assertEqual(exit.exception.code, result)
            launch.assert_called_once_with()

    def test_integrity_combinations(self):
        for with_image in (False, True):
            for with_vk in (False, True):
                with self.subTest(image=with_image, vk=with_vk):
                    images = [{"filename": "Уборка.jpg"}] if with_image else []
                    report = integrity_check.check_integrity(
                        {"Уборка.docx": images}, images, ["Уборка.docx"] if with_vk else [])
                    self.assertEqual(report["incomplete"], not with_image and not with_vk)

    def test_missing_flags_is_not_accepted_as_unseen(self):
        with patch.object(self.connection, "uid", return_value=("OK", [None])):
            with self.assertRaisesRegex(RuntimeError, "не вернул FLAGS"):
                mail.mark_email_unseen("1")

    def test_media_lookup_paginates_and_requires_exact_filename(self):
        first = MagicMock()
        first.json.return_value = [{"id": 1, "source_url": "https://example.invalid/s600xu_2x-1.webp"}]
        first.headers = {"X-WP-TotalPages": "2"}
        second = MagicMock()
        second.json.return_value = [{"id": 72, "source_url": "https://example.invalid/s600xu_2x.webp?x=1"}]
        second.headers = {"X-WP-TotalPages": "2"}
        with patch.object(image_manager.requests, "get", side_effect=[first, second]) as get:
            self.assertEqual(image_manager.get_default_media_id(), 72)
        self.assertEqual([c.kwargs["params"]["page"] for c in get.call_args_list], [1, 2])

    def test_media_lookup_raises_when_exact_file_is_absent(self):
        response = MagicMock()
        response.json.return_value = [{"id": 1, "source_url": "https://example.invalid/s600xu_2x-1.webp"}]
        response.headers = {"X-WP-TotalPages": "1"}
        with patch.object(image_manager.requests, "get", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "не найдена"):
                image_manager.get_default_media_id()


if __name__ == "__main__":
    unittest.main(verbosity=2)
