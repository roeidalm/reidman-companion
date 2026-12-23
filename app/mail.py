"""Preview a single user-selected EML without mailbox access or remote rendering."""

import base64
import re
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser

from . import desk, tickets

SECRET = re.compile(
    r"קוד (?:ה?אימות|כניסה|חד[־ -]?פעמי)|סיסמ[אה]|\b(?:otp|verification code|password)\b", re.I
)


class PlainText(HTMLParser):
    """Extract visible text without rendering remote HTML, links or images."""

    def __init__(self):
        super().__init__()
        self.skip = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head", "blockquote"):
            self.skip += 1
        elif not self.skip and tag in ("br", "div", "p", "li", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head", "blockquote"):
            self.skip = max(0, self.skip - 1)

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def preview(content, reference):
    message = BytesParser(policy=policy.default).parsebytes(base64.b64decode(content, validate=True))
    if message.defects or len(message.get_all("From", [])) != 1 or len(message.get_all("Subject", [])) != 1:
        raise ValueError()
    addresses = message["From"].addresses
    if len(addresses) != 1 or not re.fullmatch(
        r"(?:[a-z0-9-]+\.)*reidman\.co\.il", addresses[0].domain.lower()
    ):
        raise ValueError()
    body = message.get_body(preferencelist=("plain", "html"))
    if body is None or body.get_filename() or body.is_attachment():
        raise ValueError()
    text = body.get_content()
    if body.get_content_type() == "text/html":
        parser = PlainText()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    combined = str(message["Subject"]) + "\n" + text
    refs = desk.refs(combined)
    if not text or SECRET.search(combined) or len(refs) != 1:
        raise ValueError()
    ref = refs.pop()
    if reference and ref != reference.upper():
        raise ValueError()
    return dict(
        reference=ref, body=text[:5000], truncated=len(text) > 5000, state=tickets.status_label(combined)
    )
