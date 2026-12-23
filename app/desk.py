"""Reidman's public student form. No session reuse or private endpoints."""

import base64
import binascii
import io
import re
import zipfile
from contextlib import contextmanager
from urllib.parse import urlsplit

from . import campus
from .topics import TOPICS

FORM_SOURCE = "6"
FORM = f"https://land.reidman.co.il/service-ticket/?source={FORM_SOURCE}"
POLICY = "https://lp.reidman.co.il/privacypolicy"
ORIGIN = "https://land.reidman.co.il"
IDENTITY = ("firstName", "lastName", "email", "phone", "idNumber")
MAX_FILE = 2 * 1024 * 1024
FILE_TYPES = {
    "pdf": ("application/pdf", b"%PDF-"),
    "jpg": ("image/jpeg", b"\xff\xd8\xff"),
    "jpeg": ("image/jpeg", b"\xff\xd8\xff"),
    "png": ("image/png", b"\x89PNG\r\n\x1a\n"),
    "doc": ("application/msword", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),
    "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", b"PK\x03\x04"),
}
EXTRAS = {"fieldOfStudy": "מסלול", "academicYear": "שנה אקדמית", "courseName": "שם הקורס"}
# Select by the exact visible college label, never by a positional index on the site.
SUBJECTS = {
    "academic": (
        "מערכת לימוד",
        {
            "פטור": "פטור מקורס",
            "שיבוץ מקוון": "שיבוץ לקורס מקוון",
            "מעבר מסלול": "שינוי מסלול לימודים",
            "בירור על המערכת": "בירור לגבי מערכת הלימוד",
            "החלפת קורס": "שינוי קורס",
            "אחר": "אחר",
        },
    ),
    "exam": (
        "מבחנים, הגשת עבודות וציונים",
        {
            "מועדי ב׳ וג׳": "בירור לגבי מבחני מועד ב /ג",
            "בקשה למועד ג׳": "בקשה למועד ג",
            "ערעור": "ערעור על מבחן",
            "מועד א׳": "בירור לגבי מבחנים מועד א",
            "עבודת גמר": "עבודת גמר",
            "הארכת זמן": "בירור לגבי הארכת זמן בבחינה",
            "ציון בקורס": "בירור לגבי ציון קורס",
            "עבודה שנתית": "הגשת עבודות שנה א-ג",
            "תשלום על מועד ג׳": "תשלום למועד ג",
            "אחר": "אחר",
        },
    ),
    "register": (
        "רישום",
        {
            "הוספת קורס": "הרשמה לקורס",
            "הצטרפות ללימודים": None,
            "פגישת רישום": "תיאום פגישת רישום",
            "אחר": "אחר",
        },
    ),
    "diploma": ("תעודות", {"תעודת סיום": "תעודות סיום לימודים", "הנפקה חוזרת": "שחזור תעודה", "אחר": "אחר"}),
    "fees": (
        "שכר לימוד",
        {
            "הפסקת לימודים": None,
            "אופן תשלום": "תשלום שכר לימוד",
            "הקפאה": "הקפאת קורס/מסלול",
            "זיכוי": "בירור בנושא זיכוי שכר לימוד",
            "בירור חוב": "בירור בנושא חוב שכר לימוד",
            "אחר": "אחר",
        },
    ),
    "documents": (
        "אישורים",
        {
            "החייאה": "אישור השתתפות בקורס החייאה",
            "לימודים": "אישור לימודים",
            "אישור מפורט לגוף חיצוני": "אישור לימודים מפורט למוסדות",
            "עזרה ראשונה": "אישור השתתפות בקורס מגישי עזרה ראשונה",
            "אחר": "אחר",
        },
    ),
    "attendance": (
        "נוכחות",
        {"חריגה": "חריגה מנוכחות", "אישור אשפוז": "חיסור ואישור אישפוז", "השלמת שיעור": None},
    ),
    "support": (
        "תמיכה טכנית",
        {
            "איפוס סיסמה": None,
            "פרטי חשבון": "עדכון פרטים אישיים",
            "יישומון": "אפליקציה",
            "Moodle": "MOODLE",
            "בחינה מקוונת": "מבחן מקוון",
            "למידה מקוונת": "שיעורים מקוונים",
            "אחר": "אחר",
        },
    ),
    "clinic": ("קליניקה", {"תיאום טיפול": "תיאום טיפול בקליניקות המתמחים", "אחר": "אחר"}),
    "faculty": ("סגל ומרצים", {"יצירת קשר עם מרצה": "בירור פרטי התקשרות עם מרצה", "אחר": "אחר"}),
    "card": ("כרטיס סטודנט", {"הזמנה": None, "מעקב אחרי הזמנה": "בירור לגבי כרטיס שהוזמן ושולם"}),
    "maintenance": ("אחזקה", {"דיווח תקלה": "דיווח על תקלה"}),
}


class FormChanged(Exception):
    pass


def labels(category):
    key, _, choice = category.partition(":")
    if key not in SUBJECTS or choice not in TOPICS[key][1]:
        return None
    main, subs = SUBJECTS[key]
    sub = subs.get(choice)
    return (main, sub) if sub else None


def origin_ok(url):
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.netloc == "land.reidman.co.il"


@contextmanager
def browser_form():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as engine:
        browser = campus.browser(engine)
        try:
            page = campus.fresh(browser, {})

            # Keep analytics, third-party forms and foreign redirects out of the request.
            def route(req):
                if origin_ok(req.request.url):
                    req.continue_()
                else:
                    req.abort()

            page.context.route("**/*", route)
            response = page.goto(FORM, wait_until="domcontentloaded")
            if not response or not response.ok or page.url != FORM:
                raise FormChanged()
            page.locator("#teacher_ticket_form").wait_for(timeout=8000)
            page.wait_for_timeout(950)
            yield page
        finally:
            browser.close()


def field(page, name):
    return page.locator("#teacher_ticket_form #form-field-" + name)


def check_form(page):
    form = page.locator("#teacher_ticket_form")
    if page.url != FORM or form.count() != 1 or not form.is_visible():
        raise FormChanged()
    if not origin_ok(form.evaluate("f=>f.action")) or form.evaluate("f=>f.method") != "post":
        raise FormChanged()
    # The student app opens this public WebView. Its source is part of the
    # submitted form, so a stale page or duplicate field must stop the send.
    if not form.evaluate(
        """(f, expected) => {
        const fields = [...f.elements].filter(e => e.name === 'form_fields[source]');
        return fields.length === 1 && fields[0].type === 'hidden'
            && !fields[0].matches(':disabled') && fields[0].value === expected;
    }""",
        FORM_SOURCE,
    ):
        raise FormChanged()
    if page.get_by_text(
        re.compile(r"A problem was detected|בעיה בטופס|שגיאה בטופס", re.I)
    ).first.is_visible():
        raise FormChanged()
    if page.locator(
        "form iframe:visible, .g-recaptcha:visible, .cf-turnstile:visible, .h-captcha:visible"
    ).count():
        raise FormChanged()
    policy = form.locator("a:visible").filter(has_text="מדיניות הפרטיות")
    if policy.count() != 1 or policy.evaluate("e=>e.href").rstrip("/") != POLICY:
        raise FormChanged()
    button = form.locator("button[type=submit]:visible")
    if button.count() != 1 or button.inner_text().strip() != "שליחה" or not button.is_enabled():
        raise FormChanged()
    return button


def choices(page, key):
    return field(page, key).evaluate(
        "e=>[...e.options].filter(o=>o.value&&!o.disabled).map(o=>o.text.trim())"
    )


def attachment_options(page):
    upload = field(page, "fileUploadingField")
    if not upload.evaluate("""e=>e.name==='form_fields[fileUploadingField]' &&
        e.type==='file' && !e.disabled && !e.multiple && e.dataset.maxsize==='2'"""):
        raise FormChanged()
    label = page.locator('label[for="form-field-fileUploadingField"]').inner_text().lower()
    kinds = [ext for ext in FILE_TYPES if re.search(rf"\b{ext}\b", label)]
    if not kinds:
        raise FormChanged()
    return dict(extensions=kinds, max_bytes=MAX_FILE)


def attachment_buffer(options, attachment):
    if not attachment:
        return None
    ext = attachment.extension
    if not options or ext not in options["extensions"] or ext not in FILE_TYPES:
        raise ValueError()
    try:
        data = base64.b64decode(attachment.content, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError() from None
    mime, signature = FILE_TYPES[ext]
    if len(data) > min(MAX_FILE, options["max_bytes"]) or not data.startswith(signature):
        raise ValueError()
    if ext == "docx":
        # Inspect only the package directory. Never extract or run an attachment.
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as package:
                names = set(package.namelist())
                if not {"[Content_Types].xml", "word/document.xml"} <= names or any(
                    name.lower().endswith("vbaproject.bin") for name in names
                ):
                    raise ValueError()
        except (zipfile.BadZipFile, UnicodeError, NotImplementedError):
            raise ValueError() from None
    return dict(name=f"attachment.{ext}", mimeType=mime, buffer=data)


def attach(page, document):
    upload = field(page, "fileUploadingField")
    upload.set_input_files(document)
    if upload.evaluate("e=>[...e.files].map(f=>[f.name,f.size])") != [
        [document["name"], len(document["buffer"])]
    ] or not upload.evaluate("e=>e.validity.valid"):
        raise FormChanged()


def inspect_form(page, category):
    pair = labels(category)
    if not pair:
        raise FormChanged()
    check_form(page)
    for name, value in zip(("mainSubject", "subSubject"), pair, strict=True):
        select = field(page, name)
        select.wait_for(timeout=4500)
        select.select_option(label=value, timeout=4500)
        page.wait_for_timeout(250)
    check_form(page)
    visible = page.locator("#teacher_ticket_form").evaluate("""f=>[...f.elements]
        .filter(e=>e.getClientRects().length&&e.type!=='submit'&&e.type!=='hidden')
        .map(e=>[e.id.replace(/^form-field-/,''),e.required,e.type])""")
    fields = {name for name, _, _ in visible}
    required = set(IDENTITY) | {"description", "campus", "mainSubject", "subSubject"}
    if not required <= fields or len(visible) != len(fields):
        raise FormChanged()
    extras = []
    for key, mandatory, kind in visible:
        if key in required or (key == "fileUploadingField" and kind == "file" and not mandatory):
            continue
        if key not in EXTRAS or kind not in ("text", "select-one"):
            raise FormChanged()
        extras.append(
            dict(
                key=key,
                label=EXTRAS[key],
                required=mandatory,
                options=choices(page, key) if kind == "select-one" else [],
            )
        )
    return dict(
        url=FORM,
        topic=pair[0],
        reason=pair[1],
        campuses=choices(page, "campus"),
        extras=extras,
        attachments=attachment_options(page) if "fileUploadingField" in fields else None,
    )


def hold(route):
    route.abort()


def fill(page, model, contact, description):
    # Block background uploads while filling. Only submit() after the durable
    # dispatch record can release the completed request.
    page.route("**/*", hold)
    for key in IDENTITY:
        field(page, key).fill(contact[key])
    field(page, "campus").select_option(label=contact["campus"])
    for spec in model["extras"]:
        key = spec["key"]
        if value := contact["extras"].get(key):
            loc = field(page, key)
            if spec["options"]:
                loc.select_option(label=value)
            else:
                loc.fill(value)
    field(page, "description").fill(description)
    check_form(page)
    form = page.locator("#teacher_ticket_form")
    if not form.evaluate(
        "f=>[...f.elements].every(e=>!e.getClientRects().length||!e.validity||e.validity.valid)"
    ):
        raise FormChanged()
    for key, expected in (
        ("campus", contact["campus"]),
        ("mainSubject", model["topic"]),
        ("subSubject", model["reason"]),
    ):
        if field(page, key).evaluate("e=>e.selectedOptions[0]?.text.trim()") != expected:
            raise FormChanged()
    if field(page, "description").input_value() != description:
        raise FormChanged()
    for key in IDENTITY:
        if field(page, key).input_value() != contact[key]:
            raise FormChanged()
    for spec in model["extras"]:
        key = spec["key"]
        value = contact["extras"].get(key)
        if value:
            loc = field(page, key)
            actual = (
                loc.evaluate("e=>e.selectedOptions[0]?.text.trim()") if spec["options"] else loc.input_value()
            )
            if actual != value:
                raise FormChanged()


REF = re.compile(
    r"(?:מספר\s*(?:ה?פניי?ה|ה?בקשה|קריאה|אסמכת[אה])|(?:ה?פניי?ה|ה?בקשה|קריאה)\s*(?:מס(?:פר|['׳])|#)|אסמכת[אה]|ticket(?:\s+id)?)\s*[:#-]?\s*([a-zA-Z0-9][a-zA-Z0-9-]{2,35})(?![\w-])",
    re.I,
)


def refs(text):
    return {s.upper() for s in REF.findall(text) if any(ch.isdigit() for ch in s)}


def submit(page):
    # Exactly one click. Navigation failures and unrecognised success messages
    # leave an unresolved dispatch. No repeated clicks or background resends.
    button = check_form(page)
    sent = False

    def once(route):
        nonlocal sent
        req = route.request
        if not sent and req.method == "POST" and req.url == ORIGIN + "/wp-admin/admin-ajax.php":
            sent = True
            route.fallback()
        else:
            route.abort()

    page.unroute("**/*", hold)
    page.route("**/*", once)
    button.click(timeout=7000)
    confirmation = page.locator("#teacher_ticket_form .elementor-message-success:visible")
    confirmation.first.wait_for(timeout=18000)
    if not origin_ok(page.url) or confirmation.count() != 1:
        return None
    numbers = refs(confirmation.inner_text())
    return next(iter(numbers)) if len(numbers) == 1 else ""
