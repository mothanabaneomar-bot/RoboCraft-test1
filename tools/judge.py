"""Windows owner setup and live-only entry point. No changes to the application or OAuth policy."""
import ctypes as c
from ctypes import wintypes as w
from getpass import getpass
import json
import os
from pathlib import Path
import re
import sys
from uuid import uuid4
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import run_app as app
import pharmacy
from judge_env import read_env, SHEETS
import judge_samples_today as daily
from demo_batch3 import oauth
from robocraft_agent import gemini, openrouter

HOME = Path(os.environ["LOCALAPPDATA"]) / "RoboCraft-test1" / "judge"
PROFILE = HOME / "profile.dpapi"
LABELS = ("RoboCraft-S", "RoboCraft-M", "RoboCraft-L", "RoboCraft-A",
          "RoboCraft-Conflict", "RoboCraft Demo Supplier Offers")
FIELDS_BY_LABEL = dict(zip(LABELS, SHEETS, strict=True))
MENU = ("RoboCraft-S", "RoboCraft-M", "RoboCraft-L", "RoboCraft-Conflict")
ARCHIVED = tuple(label for label in LABELS if label not in MENU)


class Stop(Exception):
    pass


class Blob(c.Structure):
    _fields_ = [("size", w.DWORD), ("data", c.c_void_p)]


def protect(raw, decrypt=False):
    # CryptProtectData defaults to CurrentUser. UI forbidden, no machine scope.
    source = c.create_string_buffer(raw)
    data = Blob(len(raw), c.addressof(source))
    out = Blob()
    api = c.windll.crypt32
    fn = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not fn(c.byref(data), None, None, None, None, 1, c.byref(out)):
        raise Stop("تعذر فتح المخزن. استخدم حساب Windows والجهاز اللذين أجريا الإعداد.")
    try:
        return c.string_at(out.data, out.size)
    finally:
        c.memset(out.data, 0, out.size)
        c.windll.kernel32.LocalFree(c.c_void_p(out.data))


def save(profile):
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = HOME / (uuid4().hex + ".dpapi")
    tmp.write_bytes(protect(json.dumps(profile).encode()))
    tmp.replace(PROFILE)


def read():
    return json.loads(protect(PROFILE.read_bytes(), True)) if PROFILE.exists() else {}


def access(profile, label):
    sheet = profile["sheets"].get(label)
    if not sheet:
        raise Stop("لم يجهز المالك هذا الجدول. شغّل SETUP_PRIVATE لإكماله.")
    config = dict(profile["google"], spreadsheet=sheet)
    for name in ("send", "sheets", "inbox"):
        file = Path(config["oauth_clients"][name])
        if not file.is_file():
            raise Stop("ملف OAuth غير متاح للدور " + name)
        client = json.loads(file.read_text("utf-8-sig")).get("installed", {})
        if not all(client.get(k) for k in ("client_id", "client_secret", "redirect_uris")) or (
                client.get("auth_uri") not in ("https://accounts.google.com/o/oauth2/auth",
                                                "https://accounts.google.com/o/oauth2/v2/auth")
                or client.get("token_uri") != "https://oauth2.googleapis.com/token"):
            raise Stop("راجع عميل Google Desktop للدور " + name)
    # The accepted GoogleAccess constructor takes a path. No keys or OAuth tokens in this file.
    path = HOME / (uuid4().hex + ".json")
    try:
        with path.open("x", encoding="utf8") as stream:
            json.dump(config, stream)
        return app.GoogleAccess(path)
    finally:
        path.unlink(missing_ok=True)


def setup():
    if not sys.stdin.isatty():
        raise Stop("استخدم نافذة محلية تفاعلية.")
    p = read()
    values = {}
    source = ROOT / ".env"
    if source.is_file() and input("Import .env for missing fields only? Type IMPORT or Enter for manual: ") == "IMPORT":
        try:
            values = read_env(source)
        except (ValueError, OSError):
            raise Stop("ملف .env غير صالح. راجع الأسماء والتكرار والترميز وفق .env.example.")
        print("القيم المحفوظة لها الأولوية. الاستيراد يملأ الحقول الناقصة فقط.")
    if not p:
        sender = values.get("GMAIL_SENDER") or input("Pharmacy Gmail: ").strip()
        target = values.get("GMAIL_RECIPIENT") or input("Authorized supplier test Gmail: ").strip()
        clients = {k: values.get("OAUTH_" + k.upper()) or
                   str(Path(input("Desktop OAuth JSON path (" + k + "): ").strip().strip('"')).resolve())
                   for k in ("sheets", "send", "inbox")}
        p = dict(google=dict(operator_sid=app.operator_sid(), pharmacy=app.TENANT, synthetic_demo_only=True,
                             sender=sender, recipient=target, demo_recipients=[target], oauth_clients=clients),
                 sheets={})
    g = p["google"]
    print("Pharmacy -> supplier:", g["sender"], "->", g["recipient"])
    if not p.get("approved"):
        if input("Owner: confirm these demo accounts, real Google access and free Gemini without billing. Type READY: ") != "READY":
            raise Stop("لم يتم تأكيد إعداد المالك.")
        p["approved"] = True
    copies = p.setdefault("judge_sheets", {})
    print("Dedicated JUDGE copies only. See samples/README.md. Existing original bindings are kept for recovery.")
    for number, label in enumerate(MENU, 1):
        field = FIELDS_BY_LABEL[label]
        if label not in copies:
            value = values.get(field, "") if values else getpass(f"{number}. JUDGE - {label} ID or Sheets URL (Enter = skip): ").strip()
            if not value:
                continue
            m = re.fullmatch(r"https://docs\.google\.com/spreadsheets/d/([\w-]+)(?:/.*)?", value)
            value = m[1] if m else value
            if (not re.fullmatch(r"[a-zA-Z0-9_-]{12,200}", value) or value in p["sheets"].values()
                    or value in copies.values()):
                raise Stop("معرّف غير صالح أو مكرر.")
            copies[label] = value
        access(dict(p, sheets=copies), label)
    configured = sum(label in copies for label in MENU)
    if not configured:
        raise Stop("يلزم جدول واحد على الأقل.")
    if not p.get("gemini"):
        key = values.get("GEMINI_API_KEY") or getpass("Gemini key (hidden): ").strip()
        gemini.GeminiREST(key, free_project_confirmed=True)
        p["gemini"] = key
    if not p.get("router"):
        key = values.get("OPENROUTER_COMPETITION_API_KEY", "") if values else getpass("OpenRouter competition key (hidden, optional, inactive): ").strip()
        if key:
            if not openrouter.KEY.fullmatch(key):
                raise Stop("راجع صيغة مفتاح OpenRouter. لم يفعّل الإنفاق.")
            p["router"] = key
    save(p)
    if values:
        print("اكتمل الحفظ المشفّر. أزل ملف .env النصي من مجلد المشروع بعد التحقق.")
    print("تم حفظ الإعداد للحساب الحالي. عدد الجداول:", configured, "/", len(MENU))
    print("لا اتصال الآن. يتطلب العرض بيان اليوم وعروضًا سارية وتفويض Google.")
    input("Enter to close ")


def launch():
    p = read()
    if not p.get("approved") or not p.get("gemini"):
        raise Stop("الإعداد الخاص غير مكتمل. شغّل SETUP_PRIVATE.bat بحساب المالك.")
    print("LIVE + GOOGLE | بريد حقيقي بعد الاعتماد الشخصي فقط")
    print("تُجهّز نسخة اليوم محليًا للمساحات الجديدة. عروض Google تتطلب إعداد نسخة JUDGE.")
    copies = p.get("judge_sheets", {})
    for i, label in enumerate(MENU, 1):
        print(i, label, " " if label in copies else "(JUDGE not configured)")
    choice = input("اختر 1–4، أو Enter للصغيرة S، أو R لاستعادة مساحة مؤرشفة، أو Q للإلغاء: ").strip() or "1"
    if choice.lower() == "q":
        return
    recovery = choice.upper() == "R"
    if not recovery and choice not in ("1", "2", "3", "4"):
        raise Stop("اختر رقمًا من 1 إلى 4.")
    labels = ARCHIVED if recovery else (MENU[int(choice)-1],)
    connections = {}
    google = None
    for label in labels:
        if label in p["sheets"]:
            old = access(p, label)
            connections[old.binding()] = old
        if label in copies:
            google = access(dict(p, sheets=copies), label)
            connections[google.binding()] = google
    base = ROOT / "private" / "app-workspaces"
    previous = []
    for meta in base.glob("judge-*/workspace.json"):
        record = json.loads(meta.read_text("utf8"))
        connection = connections.get(record.get("google"))
        if connection and record.get("mode") == "live-google":
            previous.append((record["created_at"], meta.parent, connection))
    previous.sort(reverse=True)
    resume = None
    if previous:
        for i, (stamp, path, _) in enumerate(previous, 1):
            print(i, stamp, path.name)
        pick = input("اختر رقم المساحة المؤرشفة لاستعادتها: " if recovery else
                     "استعادة المساحة برقمها، أو N لتجربة مستقلة إن لم توجد طلبية معلقة: ").strip()
        if pick in [str(i+1) for i in range(len(previous))]:
            resume, google = previous[int(pick)-1][1:]
        elif recovery or pick.upper() != "N":
            raise Stop("لم تُحدّد مساحة.")
    if not resume:
        if recovery:
            raise Stop("لا توجد مساحة مؤرشفة مطابقة للإعداد المحفوظ.")
        if not google:
            raise Stop("جهّز نسخة JUDGE واربطها عبر SETUP_PRIVATE. راجع samples/README.md.")
        now = app.utcnow().astimezone(app.AMMAN)
        try:
            book, days, digest = daily.prepare(ROOT, label, now.date())
        except (ValueError, OSError):
            raise Stop("راجع بصمة العينة الأصلية وملف اليوم ومساحة القرص. لم يتم استبدال أي ملف مختلف.") from None
        print(book)
        hour = 4 if days == 30 else 11
        if now.hour < hour:
            raise Stop(f"وقت قطع هذه العينة لم يحن بعد. أعد التشغيل بعد {hour}:00 بتوقيت عمّان.")
    transport = gemini.GeminiREST(p["gemini"], free_project_confirmed=True)
    del p

    def obtain(path, role):
        print("Google:", role, google.recipient if role == "inbox" else google.sender, flush=True)
        return oauth(path, role)

    google.consent(obtain)
    folder = resume or base / ("judge-" + uuid4().hex)
    if resume:
        host, _ = app.reopen(folder, mode="live-google", google=google, transport=transport)
        try:
            server, token = pharmacy.make_server(host, 0)
            server.application = host
        except Exception:
            host.close()
            raise
    else:
        if app.utcnow().astimezone(app.AMMAN).date() != now.date():
            raise Stop("تغير اليوم خلال التفويض. أعد التشغيل لإنشاء مصنف اليوم.")
        try:
            os.startfile(str(book.parent))
        except OSError:
            print(book.parent)
        durations = "7 أو 14 أو 30" if days == 30 else "7"
        server, token = pharmacy.intake(folder, mode="live-google", google=google, transport=transport,
                                        judge30=digest if days == 30 else None,
                                        label=f"Live + Google | إرسال حقيقي بعد موافقتك. اختر {book.name} وحدد {durations} يومًا.")
    try:
        print("Workspace:", folder, flush=True)
        print("Ctrl+C لإيقاف الخادم. لا تبدأ مساحة جديدة لإعادة محاولة إرسال معلّق.")
        if not webbrowser.open(f"http://127.0.0.1:{server.server_address[1]}/#token={token}"):
            raise Stop("تعذر فتح المتصفح الافتراضي. تحقق من إعداداته.")
        server.serve_forever()
    finally:
        server.server_close()
        if server.application:
            server.application.close()


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["setup"]:
            setup()
        elif sys.argv[1:] == ["start"]:
            launch()
        else:
            raise Stop("Use SETUP_PRIVATE.bat or START_ROBOCRAFT.bat")
    except KeyboardInterrupt:
        pass
    except Stop as exc:
        sys.exit(str(exc))
    except app.WorkspaceError as exc:
        sys.exit(str(exc.code) + " | راجع حساب Windows وملفات OAuth وموافقات Google.")
    except Exception:
        sys.exit("تعذر التشغيل. راجع الاعتماديات والإعداد الخاص وصيغة المفاتيح، دون نشرها.")
