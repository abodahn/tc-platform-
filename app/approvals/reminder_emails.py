# -*- coding: utf-8 -*-
"""
Overdue-approval reminder emails (owner request 2026-11-28), EN / AR / TR.

services.run_escalations() sends these on its existing level-1 (48h) and
level-2 (96h) stamps:
  day2()     the person whose turn it is: waiting > 2 days, holding up the rest
  day4()     whose turn it is: 4 days, the next rung has been told
  heads_up() the NEXT rung's signers: it is held before you
Each builder returns (subject, html, text) and reuses the branded shell of the
account emails. Stage names come from the ladder's own translations.
"""
from html import escape

from app.accounts.emails import _shell, _i
from app.approvals import constants as C
from app.approvals import i18n_text as T


def stage_name(stage, lang):
    """The stage as the ladder screen names it in `lang` (English: the DOAM label)."""
    if lang in ("ar", "tr"):
        return T.STAGE_LABEL[lang].get(stage) or C.stage_label(stage)
    return C.stage_label(stage)


def _chain(stages, lang):
    names = [stage_name(s, lang) for s in stages]
    return (" ← " if lang == "ar" else " → ").join(names)


def _sign_cta(lang):
    return _i(lang, "Sign now", "وقّع الآن", "Şimdi imzala")


def _build(lang, subject, heading, sentence, url, extra="", cta=None):
    cta = cta or _i(lang, "Open the request", "افتح الطلب", "Talebi aç")
    body = (f'<p style="font-size:16px;line-height:1.6;margin:0 0 12px"><b>{escape(sentence)}</b></p>'
            + (f"<p>{escape(extra)}</p>" if extra else ""))
    if not url:
        body += "<p>" + escape(_i(lang, "Open the TC Platform to review.",
                                  "افتح منصة TC للمراجعة.", "İncelemek için TC Platform'u açın.")) + "</p>"
    html = _shell(lang, heading, body, cta if url else None, url or None)
    text = "\n\n".join(x for x in (sentence, extra, (cta + ": " + url) if url else "") if x)
    return subject, html, text + "\n\n— TC Platform"


def day2(lang, pr_no, title, stage, later_stages, url):
    st, who = stage_name(stage, lang), f"{pr_no} — {title}"
    if later_stages:
        ch = _chain(later_stages, lang)
        sentence = _i(lang,
            f"{who} has been waiting with you for more than 2 days at {st}. "
            f"Every day it waits holds up the people after you: {ch}.",
            f"{who} مستني عندك من أكتر من يومين في مرحلة {st}. "
            f"كل يوم تأخير بيعطّل اللي بعدك في دورة الموافقة: {ch}.",
            f"{who}, {st} aşamasında 2 günden fazladır sizde bekliyor. "
            f"Beklediği her gün sizden sonrakileri geciktiriyor: {ch}.")
    else:
        sentence = _i(lang,
            f"{who} has been waiting with you for more than 2 days at {st}. "
            f"Every day it waits holds up the request.",
            f"{who} مستني عندك من أكتر من يومين في مرحلة {st}. كل يوم تأخير بيعطّل الطلب.",
            f"{who}, {st} aşamasında 2 günden fazladır sizde bekliyor. "
            f"Beklediği her gün talebi geciktiriyor.")
    subject = _i(lang, f"Action needed: {pr_no} waiting with you for more than 2 days",
                 f"مطلوب إجراء: {pr_no} مستني عندك من أكتر من يومين",
                 f"İşlem gerekli: {pr_no} 2 günden fazladır sizde bekliyor")
    heading = _i(lang, "Approval waiting for more than 2 days", "موافقة متأخرة أكتر من يومين",
                 "Onay 2 günden fazladır bekliyor")
    return _build(lang, subject, heading, sentence, url, cta=_sign_cta(lang))


def day4(lang, pr_no, title, stage, days, informed_stages, url):
    st, who = stage_name(stage, lang), f"{pr_no} — {title}"
    if informed_stages:
        nx = _chain(informed_stages, lang)
        told = _i(lang,
            f"The people after you in the approval cycle ({nx}) have been informed "
            f"that it is held up at your step.",
            f"اللي بعدك في دورة الموافقة ({nx}) اتبلّغوا إن الطلب واقف عند خطوتك.",
            f"Onay sürecinde sizden sonrakiler ({nx}), talebin sizin adımınızda "
            f"beklediği konusunda bilgilendirildi.")
    else:
        told = _i(lang, "The procurement administrators have been informed that it is held up at your step.",
                  "مسؤولين المشتريات اتبلّغوا إن الطلب واقف عند خطوتك.",
                  "Satın alma yöneticileri, talebin sizin adımınızda beklediği konusunda bilgilendirildi.")
    sentence = _i(lang, f"{who} has now waited {days} days with you at {st}. ",
                  f"{who} بقاله {days} أيام مستني عندك في مرحلة {st}. ",
                  f"{who} artık {days} gündür {st} aşamasında sizde bekliyor. ") + told
    subject = _i(lang, f"Urgent: {pr_no} has waited {days} days with you",
                 f"عاجل: {pr_no} بقاله {days} أيام مستني عندك",
                 f"Acil: {pr_no} {days} gündür sizde bekliyor")
    heading = _i(lang, f"Approval waiting {days} days", f"موافقة متأخرة {days} أيام",
                 f"Onay {days} gündür bekliyor")
    return _build(lang, subject, heading, sentence, url, cta=_sign_cta(lang))


def heads_up(lang, pr_no, title, stage, days, url):
    st, who = stage_name(stage, lang), f"{pr_no} — {title}"
    sentence = _i(lang, f"{who} is held at {st} for {days} days; it will reach you after that signature.",
                  f"{who} واقف عند {st} بقاله {days} أيام؛ هيوصلك بعد التوقيع ده.",
                  f"{who} {days} gündür {st} aşamasında bekliyor; o imzadan sonra size gelecek.")
    subject = _i(lang, f"Heads-up: {pr_no} is held at {st}", f"للعلم: {pr_no} واقف عند {st}",
                 f"Bilginize: {pr_no} {st} aşamasında bekliyor")
    heading = _i(lang, "A request coming to you is held up", "طلب جاي لك متأخر",
                 "Size gelecek bir talep bekliyor")
    return _build(lang, subject, heading, sentence, url)


def sign_prompt(lang, message, url):
    """'New request to sign' (whose turn it is): the bell's own text in `lang`,
    with a Sign now button to the signature panel."""
    from app.approvals.notif_text import localise
    title, msg = localise("New request to sign", message, lang)
    return _build(lang, "[TC Platform] " + title, title, msg, url, cta=_sign_cta(lang))


def leave_deputy(lang, name, start, end, waiting, note, url):
    """To the deputy when a signer sets their leave (services.start_leave).
    waiting=None means the leave starts later: no "now", no count."""
    if waiting is None:
        sentence = _i(lang,
            f"{name} will be on leave from {start} to {end} and has handed their procurement "
            f"approvals to you. From {start}, requests waiting on {name} come to you.",
            f"{name} هيكون في إجازة من {start} لحد {end} وحوّل لك موافقات المشتريات بتاعته. "
            f"من {start} الطلبات اللي مستنية {name} هتوصلك إنت.",
            f"{name}, {start} - {end} tarihleri arasında izinde olacak ve satın alma onaylarını "
            f"size devretti. {start} tarihinden itibaren {name} adına bekleyen talepler size gelecek.")
        extra = note or ""
    else:
        sentence = _i(lang,
            f"{name} is on leave from {start} to {end} and has handed their procurement "
            f"approvals to you. Requests waiting on {name} now come to you.",
            f"{name} في إجازة من {start} لحد {end} وحوّل لك موافقات المشتريات بتاعته. "
            f"الطلبات اللي مستنية {name} هتوصلك إنت.",
            f"{name}, {start} - {end} tarihleri arasında izinde ve satın alma onaylarını "
            f"size devretti. {name} adına bekleyen talepler artık size gelecek.")
        extra = _i(lang, f"Waiting now: {waiting}.", f"المستني دلوقتي: {waiting}.",
                   f"Şu an bekleyen: {waiting}.") + (f" — {note}" if note else "")
    subject = _i(lang, f"You are covering approvals for {name} until {end}",
                 f"إنت بتغطي موافقات {name} لحد {end}",
                 f"{end} tarihine kadar {name} adına onay veriyorsunuz")
    heading = _i(lang, "You are the deputy", "إنت النائب", "Vekil sizsiniz")
    return _build(lang, subject, heading, sentence, url, extra)
