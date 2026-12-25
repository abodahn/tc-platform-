# -*- coding: utf-8 -*-
"""
Arabic and Turkish for the messages the maintenance module flashes at people.

Most of this module already speaks three languages: fifty of its fifty-one
flash() calls pass an m_* key that app.js resolves from app/static/i18n. The
fifteen sentences here are the ones that did not, because they carry runtime
data — a ticket number, a report reference, an exception name, a list of what
is still missing — and a bare key cannot carry a value: t() in app.js is an
exact lookup, so "m_report_send_failed (timeout)" resolves to nothing and the
reader gets the raw key.

So these are translated on the server instead, keyed by their English text, the
same way app/approvals/messages.py does it. A message with a value in it is
translated as a TEMPLATE and formatted afterwards —

    flash(_msg("Could not send this report (%s).") % err)

— which is an exact match on a fixed string, rather than a guess at how much of
an already-formatted sentence was the fixed part.

tests_messages_i18n.py fails when a flash() literal in the routes has no entry
here, so a message added next month cannot ship English-only unnoticed.

Wording is plain on purpose: these appear at the moment something has gone
wrong, which is the worst moment to make somebody parse a formal sentence.
"""

# English source (a TEMPLATE where the message carries data) -> {"ar", "tr"}
MESSAGES = {
    "Safety fault - act now": {"ar": "عطل خطر على السلامة - اتحرك دلوقتي", "tr": "Güvenlik arızası - hemen harekete geçin"},
    "Repair test failed": {"ar": "فشل اختبار الإصلاح", "tr": "Onarım testi başarısız"},
    "%s failed its test: %s": {"ar": "فشل اختبار %s: %s", "tr": "%s testte başarısız oldu: %s"},
    "Reported again from QR": {"ar": "بلاغ تاني من كود المكنة", "tr": "QR'dan tekrar bildirildi"},
    "%s (%s): reported again from the machine sticker": {"ar": "%s (%s): العامل بلّغ تاني من استيكر المكنة", "tr": "%s (%s): makine etiketinden tekrar bildirildi"},
    "%s (%s): reported again from the machine sticker - the machine is stopped": {"ar": "%s (%s): العامل بلّغ تاني من استيكر المكنة - المكنة واقفة", "tr": "%s (%s): makine etiketinden tekrar bildirildi - makine duruyor"},
    "Write 1 to 3 shift start times, like 07:00,15:00,23:00.": {"ar": "اكتب من 1 لـ 3 مواعيد لبداية الورديات، زي 07:00,15:00,23:00.", "tr": "07:00,15:00,23:00 gibi 1 ile 3 arası vardiya başlangıç saati yazın."},
    "Type DELETE to confirm.": {"ar": "اكتب DELETE للتأكيد.", "tr": "Onaylamak için DELETE yazın."},
    "Nothing was saved. Choose Pass or Fail.": {"ar": "ماتحفظش حاجة. اختار نجح أو فشل.", "tr": "Hiçbir şey kaydedilmedi. Geçti veya Kaldı seçin."},
    "Choose Approve, Return or Reject.": {"ar": "اختار اعتماد أو إرجاع أو رفض.", "tr": "Onayla, İade veya Reddet'i seçin."},
    "A place needs a code and a name.": {"ar": "المكان لازم يكون له كود واسم.", "tr": "Bir yerin kodu ve adı olmalı."},
    "A place with this code already exists.": {"ar": "فيه مكان بنفس الكود ده.", "tr": "Bu koda sahip bir yer zaten var."},
    "This place was removed from the list. Press Save to bring it back.": {"ar": "المكان ده اتشال من القايمة قبل كده. دوس حفظ عشان يرجع.", "tr": "Bu yer listeden kaldırılmıştı. Geri getirmek için Kaydet'e basın."},
    "Reported again": {"ar": "بلاغ تاني على نفس المكنة", "tr": "Tekrar bildirildi"},
    "%s (%s): another worker reported this machine again": {"ar": "%s (%s): عامل تاني بلّغ عن نفس المكنة", "tr": "%s (%s): başka bir çalışan bu makineyi tekrar bildirdi"},
    "%s (%s): another worker reported this machine again - the machine is stopped": {"ar": "%s (%s): عامل تاني بلّغ عن نفس المكنة - المكنة واقفة", "tr": "%s (%s): başka bir çalışan bu makineyi tekrar bildirdi - makine duruyor"},
    "Spare request resumed": {"ar": "تم استئناف طلب قطع الغيار", "tr": "Yedek parça talebi devam ediyor"},
    "%s: stock arrived, the request is back in the flow": {"ar": "%s: وصل المخزون وتم استئناف إجراءات الطلب", "tr": "%s: stok geldi, talep sürece geri döndü"},
    "Work order assigned": {"ar": "تم إسناد أمر العمل", "tr": "İş emri atandı"},
    "Spare request awaiting approval": {"ar": "طلب قطع غيار بانتظار الموافقة", "tr": "Yedek parça talebi onay bekliyor"},
    "Spare request rejected": {"ar": "تم رفض طلب قطع الغيار", "tr": "Yedek parça talebi reddedildi"},
    "Spare request returned": {"ar": "تمت إعادة طلب قطع الغيار للتوضيح", "tr": "Yedek parça talebi açıklama için iade edildi"},
    "Spare request approved": {"ar": "تمت الموافقة على طلب قطع الغيار", "tr": "Yedek parça talebi onaylandı"},
    # --- parts / store / PM notices (fix lane D) ---
    "Spare part not in stock": {"ar": "القطعة مش موجودة في المخزن", "tr": "Yedek parça stokta yok"},
    "%s: the part is not in the store. It is being bought; you will be told when it arrives.": {
        "ar": "%s: القطعة مش موجودة في المخزن. بيتم شراؤها، وهنبلغك أول ما توصل.",
        "tr": "%s: parça depoda yok. Satın alınıyor; geldiğinde size bildirilecek.",
    },
    "%s was sent back with a question: %s": {
        "ar": "%s رجع لك بسؤال: %s",
        "tr": "%s bir soruyla geri gönderildi: %s",
    },
    "%s approved. The store will issue the parts.": {
        "ar": "تمت الموافقة على %s. المخزن هيصرف القطع.",
        "tr": "%s onaylandı. Depo parçaları verecek.",
    },
    "Spare parts issued": {"ar": "تم صرف قطع الغيار", "tr": "Yedek parçalar verildi"},
    "%s: parts issued. Collect them from the store and confirm receiving.": {
        "ar": "%s: القطع اتصرفت. استلمها من المخزن وأكّد الاستلام.",
        "tr": "%s: parçalar verildi. Depodan alın ve teslim aldığınızı onaylayın.",
    },
    "Parts returned to store": {"ar": "قطع رجعت للمخزن", "tr": "Parçalar depoya iade edildi"},
    "%s: %s x %s returned by the technician. Please check the shelf.": {
        "ar": "%s: الفني رجّع %s عدد %s. راجع الرف من فضلك.",
        "tr": "%s: teknisyen %s x %s iade etti. Lütfen rafı kontrol edin.",
    },
    "Spare request cancelled": {"ar": "تم إلغاء طلب قطع الغيار", "tr": "Yedek parça talebi iptal edildi"},
    "%s was cancelled. Do not issue it.": {
        "ar": "تم إلغاء %s. متصرفوش.",
        "tr": "%s iptal edildi. Vermeyin.",
    },
    "Preventive maintenance due": {"ar": "صيانة وقائية مطلوبة", "tr": "Önleyici bakım zamanı"},
    "%s: %s is due on %s.": {
        "ar": "%s: %s ميعادها يوم %s.",
        "tr": "%s: %s için tarih %s.",
    },
    "Spare request still waiting": {"ar": "طلب قطع الغيار لسه مستني", "tr": "Yedek parça talebi hâlâ bekliyor"},
    "%s is still waiting for approval.": {
        "ar": "%s لسه مستني الموافقة.",
        "tr": "%s hâlâ onay bekliyor.",
    },
    "%s is approved and still waiting to be issued.": {
        "ar": "%s متوافق عليه ولسه مستني الصرف من المخزن.",
        "tr": "%s onaylandı ve hâlâ depodan verilmeyi bekliyor.",
    },
    "%s: parts were issued. Please confirm you received them.": {
        "ar": "%s: القطع اتصرفت. أكّد إنك استلمتها من فضلك.",
        "tr": "%s: parçalar verildi. Lütfen teslim aldığınızı onaylayın.",
    },
    # ticket timeline lines written by the system (seeded into the |ut cache: services._system_text)
    "Purchase request still open: %s. Cancel it in Procurement if the part is no longer needed.": {
        "ar": "طلب الشراء لسه مفتوح: %s. لو القطعة مش محتاجينها خلاص، الغيه من المشتريات.",
        "tr": "Satın alma talebi hâlâ açık: %s. Parçaya artık gerek yoksa Satın Alma'dan iptal edin.",
    },
    "%s cancelled": {"ar": "تم إلغاء %s", "tr": "%s iptal edildi"},
    "Ticket closed": {"ar": "تم إغلاق التذكرة", "tr": "Talep kapatıldı"},
    "Spare part arrived": {"ar": "وصلت قطعة الغيار", "tr": "Yedek parça geldi"},
    "Parts arrived": {"ar": "وصلت قطع الغيار", "tr": "Parçalar geldi"},
    "Suggested spare-part pre-orders": {"ar": "طلبات مسبقة مقترحة لقطع الغيار", "tr": "Önerilen yedek parça ön siparişleri"},
    "Pre-order suggestions to review: %s (high-risk machines: %s).": {
        "ar": "اقتراحات طلب مسبق للمراجعة: %s (ماكينات عالية الخطورة: %s).",
        "tr": "İncelenecek ön sipariş önerisi: %s (yüksek riskli makine: %s).",
    },
    "%s assigned to you": {"ar": "تم إسناد %s إليك", "tr": "%s size atandı"},
    "%s needs your approval": {"ar": "%s يحتاج إلى موافقتك", "tr": "%s onayınızı bekliyor"},
    "%s returned for clarification": {"ar": "تمت إعادة %s للتوضيح", "tr": "%s açıklama için iade edildi"},
    "%s approved": {"ar": "تمت الموافقة على %s", "tr": "%s onaylandı"},
    "%s has been closed": {"ar": "تم إغلاق %s", "tr": "%s kapatıldı"},
    "%s received (%s) — ticket #%s is waiting on it; raise or re-approve the spare request.": {
        "ar": "تم استلام %s (%s) — التذكرة رقم %s تنتظر هذه القطعة؛ أنشئ طلب قطع الغيار أو أعد الموافقة عليه.",
        "tr": "%s teslim alındı (%s) — #%s numaralı talep bu parçayı bekliyor; yedek parça talebi oluşturun veya yeniden onaylayın.",
    },
    "Goods received on %s for ticket #%s — collect from the warehouse.": {
        "ar": "تم استلام البضائع بموجب %s للتذكرة رقم %s — يرجى استلامها من المخزن.",
        "tr": "%s kapsamında #%s numaralı talep için mallar teslim alındı — depodan teslim alın.",
    },
    "%s added, %s updated, %s unchanged, %s rejected.": {
        "ar": "%s مضافة، %s محدَّثة، %s دون تغيير، %s مرفوضة.",
        "tr": "%s eklendi, %s güncellendi, %s değişmedi, %s reddedildi.",
    },
    "Cannot send yet. Still needed: %s": {
        "ar": "لا يمكن الإرسال الآن. ما زال مطلوباً: %s",
        "tr": "Henüz gönderilemez. Hâlâ gerekli: %s",
    },
    "Choose a file to import.": {
        "ar": "اختر ملفاً للاستيراد.",
        "tr": "İçe aktarmak için bir dosya seçin.",
    },
    "Could not record that decision (%s).": {
        "ar": "تعذّر تسجيل القرار (%s).",
        "tr": "Karar kaydedilemedi (%s).",
    },
    "Could not send this report (%s).": {
        "ar": "تعذّر إرسال هذا التقرير (%s).",
        "tr": "Bu rapor gönderilemedi (%s).",
    },
    "Import failed (%s). Nothing was written — fix the file and run it again.": {
        "ar": "فشل الاستيراد (%s). لم يُكتب أي شيء — صحّح الملف وأعد التشغيل.",
        "tr": "İçe aktarma başarısız (%s). Hiçbir şey yazılmadı — dosyayı düzeltip yeniden çalıştırın.",
    },
    "Report approved.": {
        "ar": "تمت الموافقة على التقرير.",
        "tr": "Rapor onaylandı.",
    },
    "Report rejected.": {
        "ar": "تم رفض التقرير.",
        "tr": "Rapor reddedildi.",
    },
    "Saved as a draft. Not sent yet. %s": {
        "ar": "تم الحفظ كمسودة. لم يُرسل بعد. %s",
        "tr": "Taslak olarak kaydedildi. Henüz gönderilmedi. %s",
    },
    "Saved as a draft. Still needed: %s": {
        "ar": "تم الحفظ كمسودة. ما زال مطلوباً: %s",
        "tr": "Taslak olarak kaydedildi. Hâlâ gerekli: %s",
    },
    "Sent to Engineering for signature.": {
        "ar": "أُرسل إلى الهندسة للتوقيع.",
        "tr": "İmza için Mühendisliğe gönderildi.",
    },
    "Sent to Engineering for signature. %s": {
        "ar": "أُرسل إلى الهندسة للتوقيع. %s",
        "tr": "İmza için Mühendisliğe gönderildi. %s",
    },
    "This machine already has an open ticket (%s). Tick 'create anyway' if this is a separate fault.": {
        "ar": "لهذه الماكينة تذكرة مفتوحة بالفعل (%s). إن كان هذا عطلاً آخر، فعلّم «إنشاء على أي حال».",
        "tr": "Bu makinenin zaten açık bir talebi var (%s). Bu ayrı bir arızaysa «yine de oluştur» kutusunu işaretleyin.",
    },
    # refusal codes from the spare / approval services (routes/maintenance.py _REFUSALS)
    "This approval was already decided (maybe a double tap). Nothing was changed.": {
        "ar": "الموافقة دي اتاخد فيها قرار خلاص (يمكن الزرار اتداس مرتين). ماحصلش أي تغيير.",
        "tr": "Bu onay zaten verilmiş (belki iki kez dokunuldu). Hiçbir şey değişmedi.",
    },
    "This record no longer exists. Refresh the page.": {
        "ar": "السجل ده مبقاش موجود. اعمل تحديث للصفحة.",
        "tr": "Bu kayıt artık yok. Sayfayı yenileyin.",
    },
    "This spare part no longer exists.": {
        "ar": "قطعة الغيار دي مبقتش موجودة.",
        "tr": "Bu yedek parça artık yok.",
    },
    "A quantity on this request is not valid.": {
        "ar": "فيه كمية في الطلب ده مش صحيحة.",
        "tr": "Bu talepteki bir miktar geçerli değil.",
    },
    "That ticket does not exist.": {
        "ar": "التذكرة دي مش موجودة.",
        "tr": "Bu iş emri yok.",
    },
    "Something went wrong and nothing was saved. Please try again.": {
        "ar": "حصلت مشكلة وماتحفظش حاجة. جرّب تاني لو سمحت.",
        "tr": "Bir sorun oldu ve hiçbir şey kaydedilmedi. Lütfen tekrar deneyin.",
    },
    "Enter a valid number (0 or more).": {
        "ar": "اكتب رقم صحيح (صفر أو أكتر).",
        "tr": "Geçerli bir sayı girin (0 veya daha fazla).",
    },
    "Stock cannot go below the %s reserved for approved requests. Issue or cancel those requests first.": {
        "ar": "الرصيد مينفعش يقل عن %s محجوزين لطلبات متوافق عليها. اصرف الطلبات دي أو الغيها الأول.",
        "tr": "Stok, onaylı talepler için ayrılan %s miktarın altına inemez. Önce bu talepleri çıkışa verin veya iptal edin.",
    },
    "Enter a valid number.": {
        "ar": "اكتب رقم صحيح.",
        "tr": "Geçerli bir sayı girin.",
    },
    "That value is outside the allowed range. Nothing was changed.": {
        "ar": "القيمة دي برّه الحدود المسموحة. مفيش حاجة اتغيرت.",
        "tr": "Bu değer izin verilen aralığın dışında. Hiçbir şey değiştirilmedi.",
    },
    "This setting does not exist. Refresh the page.": {
        "ar": "الإعداد ده مش موجود. اعمل تحديث للصفحة.",
        "tr": "Bu ayar mevcut değil. Sayfayı yenileyin.",
    },
}


# The DOAM-mandatory fields, by the label eng_justification.REQUIRED_FIELDS gives
# them. These are not sentences — they are the names of the boxes still to fill
# in, and they reach the reader twice: joined into "Still needed: ..." on the
# report page, and again in the refusal when submitting. Left in English they
# turned an otherwise Arabic refusal back into English at the only part that
# says what to actually do.
FIELD_LABELS = {
    "alternatives considered": {
        "ar": "البدائل التي جرى بحثها",
        "tr": "değerlendirilen alternatifler",
    },
    "asset / machine": {
        "ar": "الأصل / الماكينة",
        "tr": "varlık / makine",
    },
    "criticality": {
        "ar": "درجة الأهمية",
        "tr": "kritiklik",
    },
    "description": {
        "ar": "الوصف",
        "tr": "açıklama",
    },
    "downtime or risk if not actioned": {
        "ar": "التوقف أو الخطر إن لم يُنفَّذ",
        "tr": "yapılmazsa duruş veya risk",
    },
    "quantity on hand": {
        "ar": "الكمية الموجودة في المخزن",
        "tr": "mevcut miktar",
    },
    "request type": {
        "ar": "نوع الطلب",
        "tr": "talep türü",
    },
    "root cause": {
        "ar": "السبب الجذري",
        "tr": "kök neden",
    },
    "store stock check": {
        "ar": "التحقق من رصيد المخزن",
        "tr": "depo stok kontrolü",
    },
}

# Arabic separates a list with its own comma. Using "," there is the kind of
# detail that makes a translated sentence still read as translated.
_SEP = {"ar": "، ", "tr": ", ", "en": ", "}


def labels(text, lang):
    """The "still needed" field list, in `lang`.

    Takes either the joined string the service returns ("root cause, criticality")
    or a list of labels, and gives back a joined string with each label
    translated. A label nobody has translated passes through in English rather
    than disappearing out of the list — an incomplete list is worse than an
    English one, because the reader would go and fill in the wrong boxes.
    """
    items = text if isinstance(text, (list, tuple)) else str(text or "").split(", ")
    items = [i.strip() for i in items if str(i).strip()]
    if lang in (None, "", "en"):
        return ", ".join(items)
    out = [(FIELD_LABELS.get(i, {}) or {}).get(lang) or i for i in items]
    return _SEP.get(lang, ", ").join(out)

# The service answers a refusal with a CODE — "already_submitted", "not_pending"
# — because a code is what the callers branch on. The two routes that had no
# branch for a given code printed it raw inside an otherwise translated
# sentence: «تعذّر إرسال هذا التقرير (already_submitted).» An Arabic reader got a
# fluent sentence ending in an English identifier that told them nothing about
# what to do. These are the sentences those codes mean.
CODE_REASONS = {
    "already_submitted": {
        "en": "This report has already been sent for signature.",
        "ar": "سبق إرسال هذا التقرير للتوقيع.",
        "tr": "Bu rapor imza için zaten gönderildi.",
    },
    "incomplete": {
        "en": "Some required fields are still blank.",
        "ar": "ما زالت بعض الحقول المطلوبة فارغة.",
        "tr": "Bazı zorunlu alanlar hâlâ boş.",
    },
    "not_found": {
        "en": "That report no longer exists.",
        "ar": "لم يعد هذا التقرير موجوداً.",
        "tr": "Bu rapor artık mevcut değil.",
    },
    "not_pending": {
        "en": "This report is not waiting for a signature.",
        "ar": "هذا التقرير ليس في انتظار توقيع.",
        "tr": "Bu rapor imza beklemiyor.",
    },
    # DOAM §3.4 — no person may approve a transaction that names them as
    # requestor. The rule is named, because "you cannot" alone reads as a bug.
    "self_approval_blocked": {
        "en": "You raised this report, so you cannot also sign it. Segregation of duties applies.",
        "ar": "أنت من كتب هذا التقرير، فلا يمكنك توقيعه. يجب الفصل بين من يطلب ومن يوقّع.",
        "tr": "Bu raporu siz açtınız, bu yüzden imzalayamazsınız. Görevler ayrılığı gereği.",
    },
}


def reason(code, lang):
    """The sentence a refusal code means, or None if this code has none.

    None rather than the code itself, so the caller keeps its "(%s)" fallback: a
    code nobody has written a sentence for should still reach the screen. Silently
    swallowing it would turn a new refusal into a message that says nothing at
    all, which is worse than one that says something only IT understands.
    """
    row = CODE_REASONS.get(str(code or "").split(":", 1)[0].strip())
    if not row:
        return None
    return row.get(lang or "en") or row.get("en")

def translate(text, lang):
    """`text` in `lang`, or the English original when there is no translation.

    Exact match only. Messages that carry a value are translated before they are
    formatted, so there is nothing to guess at: an m_* key, or any sentence
    nobody has translated yet, passes through untouched and still reaches the
    reader rather than vanishing.
    """
    if not text or lang in (None, "", "en"):
        return text
    row = MESSAGES.get(str(text).strip())
    if not row:
        return text
    return row.get(lang) or text
