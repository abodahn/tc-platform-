# -*- coding: utf-8 -*-
"""HR bell rows in the READER's language.

HR code stores one English row per person (module 'hrm'); the stored rows are never
rewritten. Like app/approvals/notif_text.py for procurement, the bell / live feed / push
translate them on the way out, keyed by the English title / body PATTERN, with the variable
parts (references, dates, names) carried over as they are. A row that matches no pattern
(or one lane H already wrote in the reader's language) is shown as stored."""
import re

# exact titles: English -> (Arabic, Turkish)
TITLES = {
    "HR approval waiting": ("موافقة موارد بشرية بانتظارك", "Bekleyen İK onayı"),
    "HR request rejected": ("تم رفض طلب الموارد البشرية", "İK talebi reddedildi"),
    "Scheduled HR setting not applied": ("لم يُطبَّق إعداد الموارد البشرية المجدول", "Planlanan İK ayarı uygulanmadı"),
    "HR approvals delegated to you": ("فُوِّضت إليك موافقات الموارد البشرية", "İK onayları size devredildi"),
    "Your HR approvals were delegated": ("تم تفويض موافقاتك في الموارد البشرية", "İK onaylarınız devredildi"),
    "Benefit enrolment": ("الاشتراك في المزايا", "Yan hak kaydı"),
    "Benefit enrolment request": ("طلب اشتراك في المزايا", "Yan hak kayıt talebi"),
    "Job change approved": ("تم اعتماد تغيير الوظيفة", "Görev değişikliği onaylandı"),
    "Merit proposals open": ("باب مقترحات الزيادة مفتوح", "Liyakat önerileri açık"),
    "Merit proposals handed in": ("تم تسليم مقترحات الزيادة", "Liyakat önerileri teslim edildi"),
    "Compensation review": ("مراجعة التعويضات", "Ücret incelemesi"),
    "Merit proposals returned": ("أُعيدت مقترحات الزيادة", "Liyakat önerileri geri gönderildi"),
    "Compliance action assigned to you": ("أُسند إليك إجراء امتثال", "Size bir uyum aksiyonu atandı"),
    "Compliance action overdue": ("إجراء امتثال متأخر", "Uyum aksiyonu gecikti"),
    "Ethics channel": ("قناة الأخلاقيات", "Etik kanalı"),
    "Document expiring": ("مستند على وشك الانتهاء", "Belgenin süresi doluyor"),
    "Contract expiring": ("عقد على وشك الانتهاء", "Sözleşmenin süresi doluyor"),
    "Data correction request": ("طلب تصحيح بيانات", "Veri düzeltme talebi"),
    "Employee file activated": ("تم تفعيل ملف الموظف", "Çalışan dosyası etkinleştirildi"),
    "HR case decided": ("تم البت في قضية الموارد البشرية", "İK vakası karara bağlandı"),
    "HR appeal decided": ("تم البت في التظلم", "İK itirazı karara bağlandı"),
    "New grievance": ("شكوى جديدة", "Yeni şikâyet"),
    "ER case assigned": ("أُسندت إليك قضية علاقات عمل", "Çalışan ilişkileri vakası atandı"),
    "ER case: the employee answered": ("قضية علاقات العمل: ردّ الموظف", "Çalışan ilişkileri vakası: çalışan yanıt verdi"),
    "HR case update": ("تحديث على قضية الموارد البشرية", "İK vakası güncellemesi"),
    "HR case: action needed": ("قضية الموارد البشرية: مطلوب إجراء", "İK vakası: işlem gerekiyor"),
    "HR case closed": ("أُغلقت قضية الموارد البشرية", "İK vakası kapatıldı"),
    "ER case: no answer yet": ("قضية علاقات العمل: لا يوجد رد بعد", "Çalışan ilişkileri vakası: henüz yanıt yok"),
    "Hearing tomorrow": ("جلسة استماع غدًا", "Duruşma yarın"),
    "Exit completed": ("اكتمل إنهاء الخدمة", "Çıkış tamamlandı"),
    "Expense claim approved": ("تم اعتماد مطالبة المصروفات", "Masraf talebi onaylandı"),
    "Expense claim to settle": ("مطالبة مصروفات للتسوية", "Ödenecek masraf talebi"),
    "Expense claim": ("مطالبة مصروفات", "Masraf talebi"),
    "Expense claim paid": ("تم دفع مطالبة المصروفات", "Masraf talebi ödendi"),
    "Training assigned": ("تم إسناد تدريب إليك", "Eğitim atandı"),
    "Training seat confirmed": ("تم تأكيد مقعد التدريب", "Eğitim yeri onaylandı"),
    "Training request approved": ("تم اعتماد طلب التدريب", "Eğitim talebi onaylandı"),
    "Training invitation": ("دعوة إلى تدريب", "Eğitim daveti"),
    "Certificate expired": ("انتهت صلاحية الشهادة", "Sertifikanın süresi doldu"),
    "Certificate expiring": ("شهادة على وشك الانتهاء", "Sertifikanın süresi doluyor"),
    "Certificates expiring": ("شهادات على وشك الانتهاء", "Sertifikaların süresi doluyor"),
    "Training class cancelled": ("أُلغي فصل التدريب", "Eğitim oturumu iptal edildi"),
    "Skill certificate expired": ("انتهت صلاحية شهادة المهارة", "Beceri sertifikasının süresi doldu"),
    "Skill certificate expiring": ("شهادة المهارة على وشك الانتهاء", "Beceri sertifikasının süresi doluyor"),
    "New joiner": ("موظف جديد", "Yeni katılan"),
    "You are a buddy": ("أنت مرافق لموظف جديد", "Yeni bir çalışana rehbersiniz"),
    "Probation form due": ("نموذج فترة الاختبار مستحق", "Deneme süresi formunun zamanı geldi"),
    "Advance approved": ("تم اعتماد السلفة", "Avans onaylandı"),
    "Advance disbursed": ("تم صرف السلفة", "Avans ödendi"),
    "Payroll input batch to check": ("دفعة مدخلات رواتب للمراجعة", "Kontrol edilecek bordro girdi grubu"),
    "Payroll adjustment to check": ("تسوية رواتب للمراجعة", "Kontrol edilecek bordro düzeltmesi"),
    "Penalty days to check": ("أيام جزاء للمراجعة", "Kontrol edilecek ceza günleri"),
    "Payroll rule version to decide": ("إصدار قاعدة رواتب بانتظار القرار", "Karar bekleyen bordro kuralı sürümü"),
    "Payroll run to lock": ("مسير رواتب بانتظار القفل", "Kilitlenecek bordro çalışması"),
    "Payslip ready": ("قسيمة الراتب جاهزة", "Bordro pusulası hazır"),
    "Appeal decided": ("تم البت في التظلم", "İtiraz karara bağlandı"),
    "Your appraisal is ready": ("تقييمك جاهز", "Değerlendirmeniz hazır"),
    "Performance improvement plan": ("خطة تحسين الأداء", "Performans geliştirme planı"),
    "Lifecycle decision due": ("قرار دورة حياة الموظف مستحق", "Yaşam döngüsü kararının zamanı geldi"),
    "Appraisal appeal": ("تظلم من التقييم", "Değerlendirme itirazı"),
    "PIP to activate": ("خطة تحسين أداء بانتظار التفعيل", "Etkinleştirilecek performans geliştirme planı"),
    "Lifecycle decision overdue": ("قرار دورة حياة الموظف متأخر", "Yaşam döngüsü kararı gecikti"),
    "Performance improvement plan closed": ("أُغلقت خطة تحسين الأداء", "Performans geliştirme planı kapatıldı"),
    "IT equipment for a new joiner": ("أجهزة تقنية لموظف جديد", "Yeni katılan için BT ekipmanı"),
    "New employee referral": ("ترشيح موظف جديد", "Yeni çalışan tavsiyesi"),
    "Internal application": ("طلب توظيف داخلي", "İç başvuru"),
    "Offer validity ended": ("انتهت صلاحية العرض الوظيفي", "Teklifin geçerliliği sona erdi"),
    "Interview scheduled": ("تم تحديد موعد مقابلة", "Mülakat planlandı"),
    "Offer waiting for approval": ("عرض وظيفي بانتظار الاعتماد", "Onay bekleyen teklif"),
    "Candidate called back from a talent pool": ("إعادة التواصل مع مرشح من مجموعة المواهب",
                                                 "Yetenek havuzundan bir aday geri çağrıldı"),
    "Safety incident reported": ("تم الإبلاغ عن حادث سلامة", "Güvenlik olayı bildirildi"),
    "Safety action assigned to you": ("أُسند إليك إجراء سلامة", "Size bir güvenlik aksiyonu atandı"),
    "Safety action overdue": ("إجراء سلامة متأخر", "Güvenlik aksiyonu gecikti"),
    "Your HR request was approved": ("تم اعتماد طلبك لدى الموارد البشرية", "İK talebiniz onaylandı"),
    "New attendance exception to explain": ("استثناء حضور جديد يحتاج إلى توضيح", "Açıklanacak yeni devam istisnası"),
    "Advance for a cancelled trip": ("سلفة لرحلة ملغاة", "İptal edilen seyahat için avans"),
    "Trip booked": ("تم حجز الرحلة", "Seyahat rezerve edildi"),
    "Passport expiring": ("جواز السفر على وشك الانتهاء", "Pasaportun süresi doluyor"),
    "Trip cancelled": ("أُلغيت الرحلة", "Seyahat iptal edildi"),
    # recruitment, onboarding and probation
    "Recruitment opened a request for you": ("فتح التوظيف طلب تعيين باسمك", "İşe alım sizin adınıza bir talep açtı"),
    "Interview moved": ("تغيّر موعد المقابلة", "Mülakatın zamanı değişti"),
    "Interview cancelled": ("أُلغيت المقابلة", "Mülakat iptal edildi"),
    "Offer approved: send it to the candidate": ("تم اعتماد العرض: أرسله إلى المرشح", "Teklif onaylandı: adaya gönderin"),
    "Offer returned for correction": ("أُعيد العرض للتصحيح", "Teklif düzeltme için geri gönderildi"),
    "New hire did not join": ("الموظف الجديد لم يلتحق بالعمل", "Yeni çalışan işe başlamadı"),
    "Exit opened after a failed probation": ("فُتح ملف إنهاء خدمة بعد عدم اجتياز فترة الاختبار",
                                             "Başarısız deneme süresinden sonra çıkış dosyası açıldı"),
    "Onboarding plan cancelled": ("أُلغيت خطة التهيئة", "İşe alıştırma planı iptal edildi"),
    "Probation evaluation assigned to you": ("تقييم فترة اختبار مطلوب منك", "Size bir deneme süresi değerlendirmesi atandı"),
    "Evaluation awaiting manager review": ("تقييم بانتظار مراجعة المدير", "Değerlendirme yönetici incelemesi bekliyor"),
    "Evaluation pending HR review": ("تقييم بانتظار قرار الموارد البشرية", "Değerlendirme İK kararını bekliyor"),
    "Evaluation returned for correction": ("أُعيد التقييم للتصحيح", "Değerlendirme düzeltme için geri gönderildi"),
    "Evaluation not confirmed": ("لم يتم التثبيت", "Çalışan onaylanmadı"),
    "Evaluation approved": ("تم اعتماد التقييم", "Değerlendirme onaylandı"),
    "Probation extended": ("تم تمديد فترة الاختبار", "Deneme süresi uzatıldı"),
    "Probation overdue": ("تجاوزت فترة الاختبار موعدها", "Deneme süresi gecikti"),
    "Probation due soon": ("فترة الاختبار تنتهي قريبًا", "Deneme süresi yakında bitiyor"),
    "Evaluation stalled": ("تقييم متوقف", "Değerlendirme beklemede kaldı"),
    "Probation not confirmed: open the exit": ("لم يُثبَّت الموظف: افتح ملف إنهاء الخدمة", "Çalışan onaylanmadı: çıkış dosyasını açın"),
    "You are confirmed in your job": ("تم تثبيتك في وظيفتك", "İşinizde asıl kadroya geçtiniz"),
}

# body patterns: (English regex, Arabic, Turkish); groups carried over as \g<n>
BODIES = [
    (r"(.+) was changed meanwhile; your change to (.+) was not applied",
     r"تم تغيير \g<1> في هذه الأثناء؛ لم يُطبَّق تغييرك إلى \g<2>",
     r"\g<1> bu arada değiştirildi; \g<2> olarak yaptığınız değişiklik uygulanmadı"),
    (r"(\S+) delegated HR approvals to you (.+)", r"فوّض \g<1> موافقات الموارد البشرية إليك \g<2>",
     r"\g<1> İK onaylarını size devretti \g<2>"),
    (r"(\S+) delegated your HR approvals to (\S+) (.+)", r"فوّض \g<1> موافقاتك في الموارد البشرية إلى \g<2> \g<3>",
     r"\g<1>, İK onaylarınızı \g<2> kişisine devretti \g<3>"),
    (r"You are enrolled in (.+) from (\S+)", r"أنت مشترك في \g<1> اعتبارًا من \g<2>",
     r"\g<2> tarihinden itibaren \g<1> planına kayıtlısınız"),
    (r"An employee asked to join (.+)", r"طلب موظف الانضمام إلى \g<1>", r"Bir çalışan \g<1> planına katılmak istedi"),
    (r"Your enrolment in (.+) is confirmed from (\S+)", r"تم تأكيد اشتراكك في \g<1> اعتبارًا من \g<2>",
     r"\g<1> kaydınız \g<2> tarihinden itibaren onaylandı"),
    (r"Your enrolment in (.+) was waived", r"تم التنازل عن اشتراكك في \g<1>", r"\g<1> kaydınızdan feragat edildi"),
    (r"Your enrolment in (.+) ends on (\S+)", r"ينتهي اشتراكك في \g<1> في \g<2>",
     r"\g<1> kaydınız \g<2> tarihinde sona eriyor"),
    (r"(\S+) · (\S+) from (\S+)", r"\g<1> · \g<2> اعتبارًا من \g<3>", r"\g<1> · \g<2>, \g<3> tarihinden itibaren",
     {2: "hrm.chg.k."}),
    (r"(\S+) (.+): propose raises for your team", r"\g<1> \g<2>: اقترح الزيادات لفريقك",
     r"\g<1> \g<2>: ekibiniz için zam önerin"),
    (r"(\S+): a manager submitted (\d+) proposal\(s\)", r"\g<1>: قدّم مدير \g<2> مقترح", r"\g<1>: bir yönetici \g<2> öneri sundu"),
    (r"(\S+): your salary review is applied from (\S+)", r"\g<1>: تُطبَّق مراجعة راتبك اعتبارًا من \g<2>",
     r"\g<1>: maaş incelemeniz \g<2> tarihinden itibaren uygulanıyor"),
    (r"(\S+): HR sent the proposals back for revision", r"\g<1>: أعادت الموارد البشرية المقترحات للمراجعة",
     r"\g<1>: İK önerileri düzeltme için geri gönderdi"),
    (r"Due (\S+)", r"الاستحقاق \g<1>", r"Son tarih \g<1>"),
    (r"Was due (\S+)", r"كان مستحقًا في \g<1>", r"Son tarihi \g<1> idi"),
    (r"(\d+) new ethics report\(s\) or replies", r"\g<1> بلاغ أو رد جديد في قناة الأخلاقيات",
     r"\g<1> yeni etik bildirimi veya yanıt"),
    (r"(\S+) · contract ends (\S+)", r"\g<1> · ينتهي العقد في \g<2>", r"\g<1> · sözleşme \g<2> tarihinde bitiyor"),
    (r"(\S+) · file activated", r"\g<1> · تم تفعيل الملف", r"\g<1> · dosya etkinleştirildi"),
    (r"(\S+): (.+) expires (\S+)", r"\g<1>: ينتهي \g<2> في \g<3>", r"\g<1>: \g<2> \g<3> tarihinde sona eriyor"),
    (r"(\S+): the decision is ready", r"\g<1>: القرار جاهز", r"\g<1>: karar hazır"),
    (r"(\S+): the appeal was decided", r"\g<1>: تم البت في التظلم", r"\g<1>: itiraz karara bağlandı"),
    (r"(\S+) was raised from self-service", r"\g<1> قُدِّمت من الخدمة الذاتية", r"\g<1> self servisten açıldı"),
    (r"(\S+) is now yours", r"\g<1> أصبحت مسندة إليك", r"\g<1> artık sizde"),
    (r"(\S+) has an answer", r"\g<1>: وصل رد", r"\g<1> için yanıt var"),
    (r"(\S+): a new message from HR", r"\g<1>: رسالة جديدة من الموارد البشرية", r"\g<1>: İK'dan yeni bir mesaj"),
    (r"(\S+): please read the notice and give your answer", r"\g<1>: يُرجى قراءة الإخطار وتقديم ردك",
     r"\g<1>: lütfen bildirimi okuyun ve yanıtınızı verin"),
    (r"(\S+): closed, see the reason", r"\g<1>: أُغلقت، راجع السبب", r"\g<1>: kapatıldı, nedenine bakın"),
    (r"(\S+): the answer window has passed", r"\g<1>: انتهت مهلة الرد", r"\g<1>: yanıt süresi doldu"),
    (r"(\S+) · exit completed", r"\g<1> · اكتمل إنهاء الخدمة", r"\g<1> · çıkış tamamlandı"),
    (r"(\S+) approved; Finance will settle it", r"تم اعتماد \g<1>؛ ستسوّيه الإدارة المالية",
     r"\g<1> onaylandı; Finans ödemeyi yapacak"),
    (r"(\S+) approved: send to payroll or pay directly", r"تم اعتماد \g<1>: أرسله إلى الرواتب أو ادفعه مباشرة",
     r"\g<1> onaylandı: bordroya gönderin veya doğrudan ödeyin"),
    (r"(\S+) will be paid with the (\S+) salary", r"سيُدفع \g<1> مع راتب \g<2>", r"\g<1>, \g<2> maaşıyla ödenecek"),
    (r"(\S+) has been paid", r"تم دفع \g<1>", r"\g<1> ödendi"),
    (r"(\S+) was paid with your salary", r"تم دفع \g<1> مع راتبك", r"\g<1> maaşınızla ödendi"),
    (r"A seat opened: you are confirmed", "توفّر مقعد: تم تأكيدك", "Bir yer açıldı: katılımınız onaylandı"),
    (r"(\d+) training certificates expire within (\d+) days or have expired",
     r"\g<1> شهادة تدريب تنتهي خلال \g<2> يومًا أو انتهت",
     r"\g<1> eğitim sertifikasının süresi \g<2> gün içinde doluyor veya doldu"),
    (r"(\S+) · day 90 = (\S+)", r"\g<1> · اليوم 90 = \g<2>", r"\g<1> · 90. gün = \g<2>"),
    (r"(\S+) approved, waiting for Finance to disburse", r"تم اعتماد \g<1>، بانتظار الصرف من الإدارة المالية",
     r"\g<1> onaylandı, Finansın ödemesi bekleniyor"),
    (r"(\S+) disbursed; repayments from (\S+)", r"تم صرف \g<1>؛ السداد اعتبارًا من \g<2>",
     r"\g<1> ödendi; geri ödemeler \g<2> itibarıyla"),
    (r"(\S+) batch for (\S+) waiting for a checker", r"دفعة \g<1> لفترة \g<2> بانتظار المراجع",
     r"\g<2> dönemi için \g<1> grubu kontrol edeni bekliyor"),
    (r"Adjustment for (.+) waiting for a checker", r"تسوية لـ \g<1> بانتظار المراجع",
     r"\g<1> için düzeltme kontrol edeni bekliyor"),
    (r"Manual penalty for (\S+) waiting for a checker", r"جزاء يدوي لفترة \g<1> بانتظار المراجع",
     r"\g<1> için manuel ceza kontrol edeni bekliyor"),
    (r"(\S+) v(\d+) proposed \(blocked until activated\)", r"اقتُرح \g<1> الإصدار \g<2> (موقوف حتى التفعيل)",
     r"\g<1> v\g<2> önerildi (etkinleştirilene kadar engelli)"),
    (r"Payroll (\S+) approved - lock it before disbursement", r"تم اعتماد رواتب \g<1> - اقفلها قبل الصرف",
     r"\g<1> bordrosu onaylandı - ödemeden önce kilitleyin"),
    (r"Your payslip for (\S+) is ready", r"قسيمة راتبك لفترة \g<1> جاهزة", r"\g<1> bordro pusulanız hazır"),
    (r"Your appraisal appeal was decided", "تم البت في تظلمك من التقييم", "Değerlendirme itirazınız karara bağlandı"),
    (r"Read your appraisal and acknowledge it", "اقرأ تقييمك وأقرّ باستلامه", "Değerlendirmenizi okuyun ve onaylayın"),
    (r"A performance improvement plan was opened for you", "فُتحت لك خطة لتحسين الأداء",
     "Sizin için bir performans geliştirme planı açıldı"),
    (r"Your performance improvement plan was closed", "أُغلقت خطة تحسين أدائك", "Performans geliştirme planınız kapatıldı"),
    (r"(\S+) appealed their review", r"تظلّم \g<1> من تقييمه", r"\g<1> değerlendirmesine itiraz etti"),
    (r"A performance improvement plan for (\S+) needs HR", r"خطة تحسين أداء لـ \g<1> تحتاج إلى الموارد البشرية",
     r"\g<1> için performans geliştirme planı İK'yı bekliyor"),
    (r"(\S+): due (\S+)", r"\g<1>: الاستحقاق \g<2>", r"\g<1>: son tarih \g<2>"),
    (r"(\S+): was due (\S+)", r"\g<1>: كان مستحقًا في \g<2>", r"\g<1>: son tarihi \g<2> idi"),
    (r"(\S+) belongs to (\S+), which is cancelled: recover or settle it", r"\g<1> تخص \g<2> الملغاة: استردها أو سوِّها",
     r"\g<1>, iptal edilen \g<2> seyahatine ait: geri alın veya kapatın"),
    (r"(\S+) is approved and booked", r"تم اعتماد \g<1> وحجزها", r"\g<1> onaylandı ve rezerve edildi"),
    (r"A traveller's passport is about to expire", "جواز سفر أحد المسافرين على وشك الانتهاء",
     "Bir yolcunun pasaportunun süresi dolmak üzere"),
    (r"(\S+) was cancelled by travel HR", r"ألغت إدارة السفر \g<1>", r"\g<1> seyahat İK tarafından iptal edildi"),
    (r"Your passport expires on (\S+)", r"ينتهي جواز سفرك في \g<1>", r"Pasaportunuzun süresi \g<1> tarihinde doluyor"),
    # probation cases
    (r"Evaluate (.+) before (\S+)\.", r"قيّم \g<1> قبل \g<2>.", r"\g<1> için değerlendirmeyi \g<2> tarihinden önce yapın."),
    (r"An evaluation for (.+) was submitted for manager review\.", r"أُرسل تقييم \g<1> لمراجعة المدير.",
     r"\g<1> için değerlendirme yönetici incelemesine gönderildi."),
    (r"Probation evaluation for (.+) awaits the HR decision\.", r"تقييم فترة اختبار \g<1> بانتظار قرار الموارد البشرية.",
     r"\g<1> için deneme süresi değerlendirmesi İK kararını bekliyor."),
    (r"Manager forwarded the evaluation for (.+)\.", r"أحال المدير تقييم \g<1>.", r"Yönetici \g<1> değerlendirmesini iletti."),
    (r"HR returned the evaluation for (.+?)\. Reason: (.+)", r"أعادت الموارد البشرية تقييم \g<1>. السبب: \g<2>",
     r"İK, \g<1> değerlendirmesini geri gönderdi. Neden: \g<2>"),
    (r"HR did not confirm (.+?)\. Reason: (.+)", r"لم تثبّت الموارد البشرية \g<1>. السبب: \g<2>",
     r"İK, \g<1> için onay vermedi. Neden: \g<2>"),
    (r"HR approved the probation evaluation for (.+)\.", r"اعتمدت الموارد البشرية تقييم فترة اختبار \g<1>.",
     r"İK, \g<1> için deneme süresi değerlendirmesini onayladı."),
    (r"(.+): evaluate again before (\S+)\.", r"\g<1>: أعد التقييم قبل \g<2>.", r"\g<1>: \g<2> tarihinden önce yeniden değerlendirin."),
    (r"(.+) is (\d+) day\(s\) past the probation end date\.", r"\g<1>: مرّ \g<2> يوم على نهاية فترة الاختبار.",
     r"\g<1>: deneme süresinin bitiminden bu yana \g<2> gün geçti."),
    (r"(.+)'s probation ends in (\d+) day\(s\)\.", r"\g<1>: تنتهي فترة الاختبار خلال \g<2> يوم.",
     r"\g<1>: deneme süresi \g<2> gün içinde bitiyor."),
    (r"The evaluation for (.+) has been pending (\d+) day\(s\)\.", r"تقييم \g<1> معلّق منذ \g<2> يوم.",
     r"\g<1> değerlendirmesi \g<2> gündür bekliyor."),
    (r"Your probation period ended successfully\.", r"انتهت فترة اختبارك بنجاح.", r"Deneme süreniz başarıyla tamamlandı."),
]
_BODIES = [(re.compile(b[0], re.S), b[1], b[2], b[3] if len(b) > 3 else {}) for b in BODIES]
# workflow._flush: "<process title> — your action is needed" / "<process title> was rejected"
_WF = [(re.compile(r"(.+) — your action is needed", re.S), "{} — مطلوب إجراء منك", "{} — işleminiz gerekiyor"),
       (re.compile(r"(.+) was rejected", re.S), "تم رفض {}", "{} reddedildi")]


def _process_title(en, lang):
    """A workflow process title in `lang` from the hrm.proc.<key> i18n keys; as stored if unknown."""
    from app.hrm.engage.services import tx
    from app.hrm import workflow as wf
    keys = {d.get("title"): k for k, d in getattr(wf, "PROCESSES", {}).items()}
    k = keys.get(en) or next((k[len("hrm.proc."):] for k, v in _en().items()
                              if k.startswith("hrm.proc.") and v == en), None)
    return tx(f"hrm.proc.{k}", lang) if k else en


def _en():
    from app.hrm.engage.services import tx, _I18N
    tx("hrm.proc.p11_requisition", "en")           # loads the cache
    return _I18N.get("en") or {}


def _coded(code, prefix, lang):
    """A stored code word (e.g. a job-change kind) through its i18n key; as stored if there is none."""
    from app.hrm.engage.services import tx
    v = tx(prefix + code, lang)
    return code if v == prefix + code else v


def localise(title, message, lang):
    """(title, message) in `lang` ('ar' / 'tr'); unchanged for English or an unknown pattern."""
    if lang not in ("ar", "tr"):
        return title, message
    col = 0 if lang == "ar" else 1
    t = TITLES.get((title or "").strip())
    s = (message or "").strip()
    for rx, ar, tr in _WF:
        m = rx.fullmatch(s)
        if m and title in ("HR approval waiting", "HR request rejected"):
            return (t[col] if t else title), (ar if col == 0 else tr).format(_process_title(m.group(1), lang))
    for rx, ar, tr, coded in _BODIES:
        m = rx.fullmatch(s)
        if m:
            g = {i: _coded(m.group(i), coded[i], lang) if i in coded else m.group(i) for i in range(1, rx.groups + 1)}
            body = re.sub(r"\\g<(\d+)>", lambda x: g[int(x.group(1))], ar if col == 0 else tr)
            return (t[col] if t else title), body
    return (t[col] if t else title), message
