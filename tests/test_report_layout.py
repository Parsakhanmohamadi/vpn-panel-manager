from app.services.report_layout import report_entities, report_pages, report_section


def test_report_entities_bold_headers_at_utf16_offsets():
    text = "📊 گزارش\nبازهٔ تهران\n\n" + report_section("پنل <Alpha> & β") + "\n📦 2.00 GB"
    encoded = text.encode("utf-16-le")
    bold = [
        encoded[entity.offset * 2:(entity.offset + entity.length) * 2].decode("utf-16-le")
        for entity in report_entities(text)
    ]
    assert bold == ["📊 گزارش", "▸ پنل <Alpha> & β"]


def test_report_pages_repeat_context_and_keep_multiline_blocks_in_order():
    heading = "📊 گزارش روزانه\nبازهٔ تهران • 2026-12-12 00:00 تا 2026-12-13 00:00"
    entries = [
        f"▸ پنل {number:03}\n📦 مصرف روز: 2.00 GB\n" + "🧾" * 100
        for number in range(45)
    ]
    pages = list(report_pages([heading, "", *entries, "", "مجموع هزینه: 4,800 تومان"]))
    assert len(pages) > 1
    assert all(len(page.encode("utf-16-le")) // 2 <= 4000 for page in pages)
    assert pages[0].startswith(f"{heading}\n\n")
    for page in pages[1:]:
        assert page.startswith("📊 گزارش روزانه · ادامه\nبازهٔ تهران")
    assert [
        line for page in pages for line in page.splitlines() if line.startswith("▸ پنل")
    ] == [entry.splitlines()[0] for entry in entries]
    assert all(sum(entry in page for page in pages) == 1 for entry in entries)
    assert pages[-1].endswith("مجموع هزینه: 4,800 تومان")


def test_report_pages_split_a_single_long_unbroken_line_without_losing_text():
    line = "🧾" * 3000
    pages = list(report_pages(["گزارش", line]))
    assert len(pages) > 1
    assert sum(page.count("🧾") for page in pages) == len(line)
    assert all(len(page.encode("utf-16-le")) // 2 <= 4000 for page in pages)
