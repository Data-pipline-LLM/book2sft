"""Shared genre-neutral source/quality guidance; no genre quotas."""
import re

GENRE_GUIDANCE = """GENRE-NEUTRAL LEARNING VALUE:
Assess what THIS passage can teach, not whether its topic is prestigious, abstract,
philosophical, factual nonfiction or difficult. No genre or task family is inherently
more valuable than another. A complete, useful, straightforward question may be
excellent; difficulty, complexity, length and quality are separate.
- Narrative/novels: events, character relations, chronology, viewpoint, stated
  motivations and evidenced consequences; treat claims as true within the named
  story, not real-world facts. Do not invent plot, motives or future events.
- Humor/satire: context, contrast, wordplay, irony, setup and punchline supported by
  actual text; identify what is said versus meant only when evidence warrants it.
  Do not literalize a joke or assert ungrounded author intent. If necessary use an
  existing passage-input task and preserve the relevant wording.
- Poetry/literature: wording, imagery, perspective, form and supported reading;
  distinguish possible interpretations from stated facts.
- History, economics, science, technical and practical books: definitions,
  events, quantitative relations, mechanisms, examples or actions as evidenced.
  Prices, dates, places, addresses and names can be substantive within the content;
  only incidental publication/catalog/contact metadata is low-value.
- Philosophy/religion: preserve attribution, definitions, explicit arguments,
  distinctions and qualifications; do not invent complexity.
Select genuinely distinct supported targets throughout the anchor. Do not force
a task, difficulty level, count, or unsupported interpretation. Evaluate the
answer against its actual task and input contract, not against another genre.
"""

# Line patterns for publication metadata, not domain vocabulary. Anchor generic
# labels to the start of a metadata line; keep distinctive book identifiers.
BIBLIO_LINE_RE = re.compile(
    r"(?:^\s*(?:ISBN|شابک|فیپا|شماره\s*کتابشناسی|کتابشناسی\s*ملی|"
    r"شمارگان|طراح\s*جلد|رده\s*بندی\s*(?:کنگره|دیوئی)|نویسنده|مترجم|"
    r"ویراستار|ناشر|چاپ|author|editor|publisher|edition)\s*[:：]|"
    r"\bISBN\s*[-:0-9۰-۹]|شابک\s*[-:۰-۹0-9])", re.I
)
CONTACT_LINE_RE = re.compile(
    r"(?:^\s*(?:all rights reserved|copyright|صندوق\s*پستی)|"
    r"^\s*(?:آدرس|نشانی|تلفن|ایمیل|قیمت|بها)\s*(?:ناشر|کتاب|انتشارات|چاپخانه)\s*[:：]|"
    r"^\s*(?:آدرس|نشانی|تلفن|دورنگار|فکس|ایمیل|پست\s*الکترونیک|وب\s*سایت|"
    r"چاپخانه|لیتوگرافی|صحافی|مرکز\s*پخش)\s*[:：])", re.I
)
# Explicit reference to the source publication, not just price or contact words.
PUBLICATION_QUESTION_RE = re.compile(
    r"(?:"
    r"(?:شابک|ISBN|شماره\s*کتابشناسی|شمارگان|قیمت|بهای?|ناشر|"
    r"چاپخانه|طراح\s*جلد|تیراژ)\s*(?:(?:این|همین)\s*کتاب|"
    r"کتاب\s*(?:حاضر|فعلی)|نسخه\s*(?:حاضر|فعلی))"
    r"|(?:آدرس|نشانی|شماره\s*تلفن|تلفن|ایمیل|فکس|وب\s*سایت)\s*"
    r"(?:ناشر|انتشارات|چاپخانه)\s*(?:این|همین)\s*کتاب"
    r")", re.I
)
