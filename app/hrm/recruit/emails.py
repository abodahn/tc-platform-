"""Lane D emails (P1.3 offer / apology, P1.4 welcome / hiring manager / transport).
English and Arabic; the candidate's language picks one (anything else -> English).
Sent through the platform SMTP helper (Brevo); a missing relay or address is
reported back as 'skipped', never raised. Bodies are never logged.
"""
TEMPLATES = {
    "offer": {
        "en": ("Job offer: {position}",
               "Dear {name},\n\nWe are pleased to offer you the position of {position} at {company}.\n"
               "Joining date: {joining_date}\nProbation: {probation_months} months\n{pay_line}"
               "This offer is valid until {valid_until}.\n\nPlease reply to confirm whether you accept.\n\n"
               "Recruitment team, {company}"),
        "ar": ("عرض وظيفي: {position}",
               "السيد/السيدة {name}،\n\nيسعدنا أن نعرض عليك وظيفة {position} في {company}.\n"
               "تاريخ الالتحاق: {joining_date}\nفترة الاختبار: {probation_months} أشهر\n{pay_line}"
               "هذا العرض سارٍ حتى {valid_until}.\n\nبرجاء الرد بقبول العرض أو رفضه.\n\n"
               "فريق التوظيف، {company}"),
    },
    "apology": {
        "en": ("Your application: {position}",
               "Dear {name},\n\nThank you for your interest in the {position} position and for the time you "
               "gave us. After careful consideration we will not be moving forward with your application "
               "this time. We have kept your details in our candidate database and may contact you about "
               "future openings.\n\nRecruitment team, {company}"),
        "ar": ("بخصوص طلبك: {position}",
               "السيد/السيدة {name}،\n\nنشكرك على اهتمامك بوظيفة {position} وعلى الوقت الذي منحتنا إياه. "
               "بعد دراسة متأنية لن نستكمل طلبك هذه المرة. احتفظنا ببياناتك في قاعدة المرشحين وقد نتواصل "
               "معك عند توفر فرص مناسبة.\n\nفريق التوظيف، {company}"),
    },
    "welcome": {
        "en": ("Welcome to {company}",
               "Dear {name},\n\nWelcome to {company}! Your first working day is {joining_date}.\n"
               "Please prepare these documents and bring them on your first day:\n{documents}\n\n"
               "Recruitment team, {company}"),
        "ar": ("مرحباً بك في {company}",
               "السيد/السيدة {name}،\n\nمرحباً بك في {company}! أول يوم عمل لك هو {joining_date}.\n"
               "برجاء تجهيز المستندات التالية وإحضارها في أول يوم:\n{documents}\n\n"
               "فريق التوظيف، {company}"),
    },
    "hm_first_day": {
        "en": ("New joiner: {name} starts on {joining_date}",
               "Hello,\n\n{name} joins your team as {position} on {joining_date}. Please prepare the first "
               "day, inform Administration & IT of the equipment needed, and plan to assign a buddy in the "
               "first week.\n\nRecruitment team"),
        "ar": ("موظف جديد: {name} يبدأ يوم {joining_date}",
               "مرحباً،\n\nينضم {name} إلى فريقك في وظيفة {position} يوم {joining_date}. برجاء التجهيز لأول "
               "يوم، وإبلاغ الإدارة وتقنية المعلومات بالمعدات المطلوبة، وتعيين Buddy خلال الأسبوع الأول.\n\n"
               "فريق التوظيف"),
    },
    "transport": {
        "en": ("Transport for a new joiner from {joining_date}",
               "Hello,\n\nA new employee starts on {joining_date}.\nName: {name}\nMobile: {mobile}\n"
               "City / area: {city}\nPlease arrange transportation from the first working day.\n\n"
               "Recruitment team"),
        "ar": ("مواصلات لموظف جديد من {joining_date}",
               "مرحباً،\n\nيبدأ موظف جديد العمل يوم {joining_date}.\nالاسم: {name}\nالموبايل: {mobile}\n"
               "المدينة / المنطقة: {city}\nبرجاء ترتيب المواصلات من أول يوم عمل.\n\nفريق التوظيف"),
    },
    "interview": {
        "en": ("Interview: {position}",
               "Dear {name},\n\nYou are invited to an interview for the position of {position}.\n"
               "When: {when} (Cairo time)\nHow: {mode}\nWhere / link: {place}\n\n"
               "Please reply to this message if the time does not suit you.\n\nRecruitment team, {company}"),
        "ar": ("مقابلة عمل: {position}",
               "السيد/السيدة {name}،\n\nندعوك لمقابلة عمل لوظيفة {position}.\nالموعد: {when} (بتوقيت القاهرة)\n"
               "الطريقة: {mode}\nالمكان / الرابط: {place}\n\nبرجاء الرد على هذه الرسالة إذا كان الموعد غير مناسب لك.\n\n"
               "فريق التوظيف، {company}"),
    },
    "interview_changed": {
        "en": ("New interview time: {position}",
               "Dear {name},\n\nYour interview for the position of {position} has moved.\nNew time: {when} (Cairo time)\n"
               "How: {mode}\nWhere / link: {place}\n\nRecruitment team, {company}"),
        "ar": ("موعد جديد للمقابلة: {position}",
               "السيد/السيدة {name}،\n\nتم تغيير موعد مقابلتك لوظيفة {position}.\nالموعد الجديد: {when} (بتوقيت القاهرة)\n"
               "الطريقة: {mode}\nالمكان / الرابط: {place}\n\nفريق التوظيف، {company}"),
    },
    "interview_cancelled": {
        "en": ("Interview cancelled: {position}",
               "Dear {name},\n\nYour interview for the position of {position} on {when} is cancelled. We will contact you "
               "if a new time is set.\n\nRecruitment team, {company}"),
        "ar": ("إلغاء المقابلة: {position}",
               "السيد/السيدة {name}،\n\nتم إلغاء مقابلتك لوظيفة {position} يوم {when}. سنتواصل معك عند تحديد موعد جديد.\n\n"
               "فريق التوظيف، {company}"),
    },
}

MODE = {"onsite": ("في مقر الشركة", "at our office"), "online": ("أونلاين", "online"), "phone": ("مكالمة هاتفية", "by phone")}
COMPANY = "T&C Garments"


class _Safe(dict):
    def __missing__(self, key):
        return "—"


def build(kind, lang, **values):
    """(subject, body) in the reader's language. Values are plain text; a value
    can never inject a placeholder (format_map runs once, on the template only)."""
    tpl = TEMPLATES[kind].get(lang if lang in ("en", "ar") else "en")
    vals = _Safe({k: ("—" if v in (None, "") else str(v)) for k, v in values.items()})
    vals.setdefault("company", COMPANY)
    return tpl[0].format_map(vals), tpl[1].format_map(vals)


def send(kind, lang, to, **values):
    """'sent' | 'skipped' (no SMTP relay, no address, or the relay refused)."""
    if not to or "@" not in str(to):
        return "skipped"
    subject, body = build(kind, lang, **values)
    try:
        from app.services.alerts import send_email_to
        return "sent" if send_email_to([str(to).strip()], subject, body) else "skipped"
    except Exception:
        return "skipped"
