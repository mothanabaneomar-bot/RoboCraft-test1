"""Bounded Google REST calls for the host's synthetic offers and demonstration inbox."""
import base64
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from hashlib import sha256
from http.client import HTTPSConnection, HTTPException
import json
import re
from time import perf_counter_ns
from urllib.parse import quote, urlencode

from robocraft.ingestion import MAX_BYTES, MAX_COLS, MAX_ROWS
from .contracts import Rejection


SCOPE = "https://www.googleapis.com/auth/"
SCOPES = dict(sheets=SCOPE + "spreadsheets.readonly", send=SCOPE + "gmail.send",
              sender_metadata=SCOPE + "gmail.metadata", inbox=SCOPE + "gmail.readonly")
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
ADDRESS = re.compile(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
GOOGLE_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
# A bounded, query-safe subset of RFC 5322 dot-atom Message-IDs.
ID_ATOM = r"[A-Za-z0-9_+=-]+"
RFC_ID = re.compile(rf"<{ID_ATOM}(?:\.{ID_ATOM})*@{ID_ATOM}(?:\.{ID_ATOM})*>")
SUBJECT = "RoboCraft demonstration order "
BODY = "Synthetic demonstration only. No purchase or payment is authorized."


class GoogleFailure(Rejection):
    def __init__(self, code, *, before_submission=False, transient=False):
        super().__init__(code)
        self.before_submission = before_submission
        self.transient = transient


@dataclass(frozen=True)
class LocalOnly:
    """A workspace-bound HTTP double. Never resolve a host or call an authorization callback."""
    connection: object


def request(role, host, path, token, audit, operation, body=None):
    """Explicit connect distinguishes pre-request failures. Never redirect or retry a POST."""
    started = perf_counter_ns()
    outcome = "INVALID_RESPONSE"
    local = type(token) is LocalOnly
    conn = token.connection if local else HTTPSConnection(host, timeout=8)
    submitted = False
    stage = "authorization"
    try:
        access = "private.test-token." + role if local else token(role)
        if not isinstance(access, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", access):
            raise GoogleFailure("AUTH_REQUIRED", before_submission=True)
        data = json.dumps(body).encode() if body is not None else None
        stage = "connect"
        conn.connect()
        submitted = True
        stage = "request"
        conn.request("POST" if data else "GET", path, data,
                     {"Authorization": "Bearer " + access, "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            code = {401:"AUTH_REQUIRED", 403:"ACCESS_DENIED", 404:"SOURCE_NOT_FOUND",
                    429:"RATE_LIMITED"}.get(response.status, "PROVIDER_ERROR")
            # A status code alone is never used to authorize a second submission.
            raise GoogleFailure(code, transient=response.status in (408,429) or response.status >= 500)
        raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise GoogleFailure("RESPONSE_TOO_LARGE")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise GoogleFailure("INVALID_RESPONSE")
        outcome = "OK"
        return result
    except GoogleFailure as exc:
        outcome = exc.code
        raise
    except (OSError, HTTPException) as exc:
        outcome = "TIMEOUT" if isinstance(exc, TimeoutError) else "CONNECTION_FAILED"
        raise GoogleFailure(outcome, before_submission=not submitted, transient=True) from None
    except (ValueError, UnicodeError, RecursionError):
        raise GoogleFailure(outcome) from None
    finally:
        conn.close()
        audit(operation, outcome, perf_counter_ns() - started, stage)


@dataclass(frozen=True)
class GoogleDemo:
    pharmacy: str
    spreadsheet: str
    companions: object
    sender: str
    recipient: str
    token: object

    def __post_init__(self):
        if (not GOOGLE_ID.fullmatch(self.spreadsheet) or not ADDRESS.fullmatch(self.sender)
                or not ADDRESS.fullmatch(self.recipient) or self.sender.lower() == self.recipient.lower()):
            raise Rejection("DEMO_CONFIGURATION_INVALID")

    def offers(self, audit):
        params = urlencode(dict(ranges="'offers'", fields="spreadsheetId,sheets(properties(sheetId,title),data(startRow,startColumn,rowData(values(userEnteredValue))))"))
        result = request("sheets", "sheets.googleapis.com", "/v4/spreadsheets/" + self.spreadsheet + "?" + params,
                         self.token, audit, "sheets.get")
        try:
            tab, = result["sheets"]
            grid, = tab["data"]
            if (result["spreadsheetId"] != self.spreadsheet or tab["properties"]["title"] != "offers"
                    or grid.get("startRow", 0) or grid.get("startColumn", 0)):
                raise ValueError
            sheet_id = tab["properties"].get("sheetId", 0)
            if type(sheet_id) is not int or sheet_id < 0:
                raise ValueError
            rows = []
            for row in grid["rowData"]:
                values = []
                for cell in row.get("values", []):
                    literal = cell.get("userEnteredValue", {})
                    if literal and (set(literal) != {"stringValue"} or type(literal["stringValue"]) is not str):
                        raise Rejection("PLAIN_TEXT_OFFERS_REQUIRED")
                    values.append(literal.get("stringValue", ""))
                while values and values[-1] == "":
                    values.pop()
                if len(values) > MAX_COLS or len(rows) > MAX_ROWS:
                    raise Rejection("SHEET_LIMIT_EXCEEDED")
                rows.append(values)
            if len(rows) < 2 or not rows[0]:
                raise Rejection("OFFERS_MISSING")
            width = len(rows[0])
            return sheet_id, [r + [""] * (width-len(r)) for r in rows]
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            if isinstance(exc, Rejection):
                raise
            raise GoogleFailure("INVALID_SHEET_RESPONSE") from None

    def submit(self, envelope, audit):
        raw = message(self.sender, self.recipient, **envelope).as_bytes(policy=policy.SMTP)
        result = request("send", "gmail.googleapis.com", "/gmail/v1/users/" + quote(self.sender, safe="") + "/messages/send",
                         self.token, audit, "gmail.send", {"raw":base64.urlsafe_b64encode(raw).decode("ascii")})
        provider_id = result.get("id")
        if type(provider_id) is not str or not GOOGLE_ID.fullmatch(provider_id):
            raise GoogleFailure("MISSING_PROVIDER_ID")
        return provider_id

    def _gmail_get(self, role, path, audit, operation):
        return request(role, "gmail.googleapis.com", "/gmail/v1/users/me/" + path, self.token, audit, operation)

    def _check_mailbox(self, role, address, audit, operation, failure):
        mailbox = self._gmail_get(role, "profile?fields=emailAddress", audit, operation).get("emailAddress")
        if not isinstance(mailbox, str) or mailbox.lower() != address.lower():
            raise GoogleFailure(failure)

    def _sent_message_id(self, provider_id, audit):
        if not isinstance(provider_id, str) or not GOOGLE_ID.fullmatch(provider_id):
            raise GoogleFailure("ACCEPTED_PROVIDER_ID_REQUIRED")
        role = "sender_metadata"
        self._check_mailbox(role, self.sender, audit, "gmail.sender_profile", "SENDER_IDENTITY_MISMATCH")
        params = urlencode(dict(format="metadata", metadataHeaders="Message-ID",
                                fields="id,labelIds,payload(headers(name,value))"))
        sent = self._gmail_get(role, "messages/" + provider_id + "?" + params, audit, "gmail.sent_metadata")
        if sent.get("id") != provider_id:
            raise GoogleFailure("SENT_RESOURCE_MISMATCH")
        labels = sent.get("labelIds")
        if not isinstance(labels, list) or "SENT" not in labels:
            raise GoogleFailure("SENT_LABEL_REQUIRED")
        try:
            header, = sent["payload"]["headers"]
            mid = header["value"]
            if (set(sent) != {"id","labelIds","payload"} or set(sent["payload"]) != {"headers"}
                    or header["name"].lower() != "message-id" or not isinstance(mid, str)
                    or len(mid) > 998 or not RFC_ID.fullmatch(mid)):
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError):
            raise GoogleFailure("INVALID_SENT_MESSAGE_ID") from None
        return mid

    def receipt(self, envelope, provider_id, audit):
        mid = self._sent_message_id(provider_id, audit)
        if mid.lower().endswith("@robocraft.invalid>") and mid != message_id(envelope["dispatch"]):
            raise GoogleFailure("DISPATCH_IDENTITY_CONFLICT")
        self._check_mailbox("inbox", self.recipient, audit, "gmail.profile", "INBOX_IDENTITY_MISMATCH")
        params = urlencode(dict(labelIds="INBOX", q="rfc822msgid:" + mid[1:-1], maxResults=2,
                                fields="messages(id),nextPageToken"))
        listed = self._gmail_get("inbox", "messages?" + params, audit, "gmail.list")
        matches = listed.get("messages", [])
        if not isinstance(matches, list):
            raise GoogleFailure("INVALID_RESPONSE")
        if len(matches) > 1 or listed.get("nextPageToken"):
            raise GoogleFailure("AMBIGUOUS_INBOX_MATCH")
        if not matches:
            return None
        try:
            identifier = matches[0]["id"]
            if not GOOGLE_ID.fullmatch(identifier):
                raise ValueError
            result = self._gmail_get("inbox", "messages/" + identifier + "?format=raw&fields=id,labelIds,internalDate,raw",
                                     audit, "gmail.get")
            if result["id"] != identifier or not isinstance(result["labelIds"], list) or "INBOX" not in result["labelIds"]:
                raise ValueError
            msg = BytesParser(policy=policy.default).parsebytes(base64.b64decode(result["raw"], altchars=b"-_", validate=True))
            verify_message(msg, self.sender, self.recipient, envelope, mid)
            received = datetime.fromtimestamp(int(result["internalDate"])/1000, UTC)
            return dict(provider_id=identifier, received_at=received, message_id_sha256=sha256(mid.encode("ascii")).hexdigest(),
                        sender_provider_id_sha256=sha256(provider_id.encode("ascii")).hexdigest(),
                        attachment_sha256=sha256(envelope["attachment"]).hexdigest())
        except GoogleFailure:
            raise
        except (TypeError, ValueError, KeyError, IndexError, AttributeError, OverflowError, OSError):
            raise GoogleFailure("INBOX_CONTENT_MISMATCH") from None


def message_id(dispatch):
    return "<" + dispatch + "@robocraft.invalid>"


def message(sender, recipient, *, dispatch, order, attachment):
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"], msg["To"] = sender, recipient
    msg["Subject"], msg["Message-ID"] = SUBJECT + order, message_id(dispatch)
    msg.set_content(BODY)
    msg.add_attachment(attachment, maintype="application", subtype=MIME.split("/")[1], filename=order + ".xlsx")
    msg.set_boundary("robocraft-" + dispatch)
    return msg


def verify_message(msg, sender, recipient, envelope, final_message_id):
    order = envelope["order"]
    for field, expected in (("To", recipient), ("From", sender)):
        headers = msg.get_all(field, [])
        if (len(headers) != 1 or headers[0].defects or len(headers[0].addresses) != 1
                or headers[0].addresses[0].addr_spec.lower() != expected.lower()):
            raise ValueError
    for field, expected in (("Subject", SUBJECT + order),
                            ("Message-ID", final_message_id)):
        headers = msg.get_all(field, [])
        if len(headers) != 1 or headers[0].defects or str(headers[0]) != expected:
            raise ValueError
    if msg.get_all("cc") or msg.get_all("bcc") or msg.get_content_type() != "multipart/mixed":
        raise ValueError
    boundary = msg.get_boundary() or ""
    if boundary.startswith("robocraft-") and boundary != "robocraft-" + envelope["dispatch"]:
        raise ValueError
    body, attachment = msg.iter_parts()
    if (body.get_content_type() != "text/plain" or body.get_content().rstrip("\r\n") != BODY
            or attachment.get_content_type() != MIME or attachment.get_filename() != order + ".xlsx"
            or attachment.get_content_disposition() != "attachment"
            or attachment.get_payload(decode=True) != envelope["attachment"]):
        raise ValueError

