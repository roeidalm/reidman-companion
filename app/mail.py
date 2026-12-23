"""Optional Gmail reader. Fetch bodies only for a unique, active college reference."""

import base64
import re
import time
import urllib.error
from email.utils import getaddresses
from html.parser import HTMLParser
from urllib.parse import urlencode

from . import desk, store, tickets

API = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
SECRET = re.compile(
    r"קוד (?:ה?אימות|כניסה|חד[־ -]?פעמי)|סיסמ[אה]|\b(?:otp|verification code|password)\b", re.I
)
BLOCKED = {"SENT", "DRAFT", "TRASH", "SPAM"}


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


def parts(node, depth=0):
    if depth > 8 or node.get("filename") or node.get("body", {}).get("attachmentId"):
        return
    if any(
        h["name"].lower() == "content-disposition" and h["value"].lower().startswith("attachment")
        for h in node.get("headers", [])
    ):
        return
    kind = node.get("mimeType", "")
    if kind.startswith("multipart/"):
        for child in node.get("parts", []):
            yield from parts(child, depth + 1)
    if kind not in ("text/plain", "text/html"):
        return
    encoded = node.get("body", {}).get("data", "")
    if not encoded or len(encoded) > 300000:
        return
    text = base64.urlsafe_b64decode(encoded + "===").decode("utf-8")
    if kind == "text/html":
        parser = PlainText()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    if text:
        yield kind, text


def identify(message, wanted):
    if BLOCKED.intersection(message.get("labelIds", [])):
        return None
    headers = {}
    for header in message["payload"].get("headers", []):
        headers.setdefault(header["name"].lower(), []).append(header["value"])
    senders = getaddresses(headers.get("from", []))
    if len(senders) != 1 or len(headers.get("subject", [])) != 1:
        return None
    domain = senders[0][1].lower().rpartition("@")[2]
    if not re.fullmatch(r"(?:[a-z0-9-]+\.)*reidman\.co\.il", domain):
        return None
    auth = headers.get("authentication-results", [""])[0].strip().lower()
    if not auth.startswith("mx.google.com;") or not re.search(
        r"\bdmarc=pass\b[^;]*\bheader\.from=" + re.escape(domain) + r"(?=[;\s]|$)", auth
    ):
        return None
    subject = headers["subject"][0]
    if SECRET.search(subject):
        return None
    ref = tickets.match(subject, wanted)
    return (ref, subject) if ref else None


def reply(message, wanted, match):
    if identify(message, wanted) != match:
        raise ValueError()
    ref, subject = match
    bodies = dict(parts(message["payload"]))
    text = bodies.get("text/plain") or bodies.get("text/html")
    if not text or SECRET.search(text) or desk.refs(text) - {ref}:
        return None
    state = tickets.status_label(subject + "\n" + text)
    if not state and re.search(r"^(?:תשובה ל|מענה ל|התקבל מענה|re:)", subject.strip(), re.I):
        state = "answered"
    return ref, "gmail", state, text[:5000]


def run(conn, uid, data):
    from . import cloud

    wanted = tickets.targets(conn, uid)
    if not wanted:
        return 0
    tokens = cloud.request(
        cloud.TOKEN,
        fields=dict(**cloud.client(conn, uid), refresh_token=data["refresh"], grant_type="refresh_token"),
    )
    token = tokens["access_token"]
    cloud.check_owner(conn, uid, token)
    if tokens.get("refresh_token"):
        data["refresh"] = tokens["refresh_token"]
        cloud.save(conn, uid, "gmail", data)
        conn.commit()
    # Bound each pass. Rotate across batches for large inboxes and skip unchanged messages.
    refs = sorted(wanted)
    start = data.get("offset", 0) % len(refs)
    batch = refs[start : start + 12]
    data["offset"] = start + len(batch) if start + len(batch) < len(refs) else 0
    query = (
        "from:reidman.co.il newer_than:90d -in:sent -in:drafts {"
        + " ".join(f'subject:"{ref}"' for ref in batch)
        + "}"
    )
    signature = store.digest(str([(ref, wanted[ref]) for ref in batch]))
    pages = data.setdefault("pages", {})
    params = dict(q=query, maxResults=100, fields="messages(id),nextPageToken")
    if signature in pages:
        params["pageToken"] = pages[signature]
    try:
        results = cloud.request(API + "/messages?" + urlencode(params), token=token)
    except urllib.error.HTTPError as exc:
        if exc.code != 400 or signature not in pages:
            raise
        del pages[signature]
        cloud.save(conn, uid, "gmail", data)
        return 1
    issues = 0
    known = data.get("seen", [])
    records = []
    until = time.monotonic() + 30
    reads = 0
    for item in results.get("messages", []):
        mid = item["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", mid):
            raise ValueError()
        digest = store.digest(signature + ":" + mid)
        if digest in known:
            continue
        if reads >= 8 or time.monotonic() >= until:
            issues += 1
            break
        reads += 1
        url = API + "/messages/" + mid
        params = urlencode(
            dict(
                format="metadata",
                metadataHeaders=["From", "Subject", "Authentication-Results"],
                fields="id,labelIds,payload/headers",
            ),
            doseq=True,
        )
        meta = cloud.request(url + "?" + params, token=token)
        match = identify(meta, {ref: wanted[ref] for ref in batch})
        if match:
            params = urlencode(dict(format="full", fields="id,labelIds,payload"))
            message = cloud.request(url + "?" + params, token=token)
            try:
                record = reply(message, wanted, match)
            except ValueError:
                record = None
            if record:
                records.append(record)
            else:
                issues += 1
        known.append(digest)
    else:
        pages.pop(signature, None)
        if results.get("nextPageToken"):
            pages[signature] = results["nextPageToken"]
            issues += 1
    data["pages"] = dict(list(pages.items())[-50:])
    data["seen"] = known[-500:]
    conn.execute("BEGIN IMMEDIATE")
    active = tickets.targets(conn, uid)
    tickets.persist(conn, uid, {ref: key for ref, key in wanted.items() if active.get(ref) == key}, records)
    cloud.save(conn, uid, "gmail", data)
    return issues
