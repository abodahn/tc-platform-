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
    "HR request approved": ("تم اعتماد طلب الموارد البشرية", "İK talebi onaylandı"),
    "HR step with nobody to act": ("خطوة موارد بشرية لا يوجد من ينفذها", "Kimsenin yürütemediği İK adımı"),
    "HR steps are late": ("خطوات موارد بشرية متأخرة", "Geciken İK adımları"),
    "HR steps need a push": ("خطوات موارد بشرية تحتاج إلى متابعة", "Takip gerektiren İK adımları"),
    "HR or payroll role changed": ("تغيّر دور في الموارد البشرية أو الرواتب", "İK veya bordro rolü değişti"),
    "Account link requested": ("طلب ربط حساب بموظف", "Hesap bağlantısı istendi"),
    "HR role requested": ("طلب دور في الموارد البشرية", "İK rolü istendi"),
    "Scheduled HR setting not applied": ("لم يُطبَّق إعداد الموارد البشرية المجدول", "Planlanan İK ayarı uygulanmadı"),
    "HR approvals delegated to you": ("فُوِّضت إليك موافقات الموارد البشرية", "İK onayları size devredildi"),
    "Your HR approvals were delegated": ("تم تفويض موافقاتك في الموارد البشرية", "İK onaylarınız devredildi"),
    "Benefit enrolment": ("الاشتراك في المزايا", "Yan hak kaydı"),
    "Benefit enrolment request": ("طلب اشتراك في المزايا", "Yan hak kayıt talebi"),
    "Job change approved": ("تم اعتماد تغيير الوظيفة", "Görev değişikliği onaylandı"),
    "Job change sent back": ("أُعيد طلب تغيير الوظيفة", "Görev değişikliği geri gönderildi"),
    "Job change rejected": ("تم رفض طلب تغيير الوظيفة", "Görev değişikliği reddedildi"),
    "Job change withdrawn": ("تم سحب طلب تغيير الوظيفة", "Görev değişikliği geri çekildi"),
    "New team member": ("عضو جديد في فريقك", "Ekibinizde yeni çalışan"),
    "Merit proposals open": ("باب مقترحات الزيادة مفتوح", "Liyakat önerileri açık"),
    "Merit proposals handed in": ("تم تسليم مقترحات الزيادة", "Liyakat önerileri teslim edildi"),
    "Compensation review": ("مراجعة التعويضات", "Ücret incelemesi"),
    "Merit proposals returned": ("أُعيدت مقترحات الزيادة", "Liyakat önerileri geri gönderildi"),
    "Compliance action assigned to you": ("أُسند إليك إجراء امتثال", "Size bir uyum aksiyonu atandı"),
    "Compliance action overdue": ("إجراء امتثال متأخر", "Uyum aksiyonu gecikti"),
    "Ethics channel": ("قناة الأخلاقيات", "Etik kanalı"),
    "Resignation withdrawal requested": ("طلب سحب استقالة", "İstifayı geri çekme talebi"),
    "Document expiring": ("مستند على وشك الانتهاء", "Belgenin süresi doluyor"),
    "Agreed salary to confirm": ("راتب متفق عليه بانتظار التأكيد", "Onaylanacak anlaşılan maaş"),
    "Payment account to confirm": ("حساب صرف بانتظار التأكيد", "Onaylanacak ödeme hesabı"),
    "Your payment account is being changed": ("جارٍ تغيير حساب صرف راتبك", "Ödeme hesabınız değiştiriliyor"),
    "Your payment account was changed": ("تم تغيير حساب صرف راتبك", "Ödeme hesabınız değiştirildi"),
    "Payment account not changed": ("لم يتغير حساب الصرف", "Ödeme hesabı değişmedi"),
    "Pay import to confirm": ("ملف استيراد به بيانات رواتب بانتظار التأكيد", "Onaylanacak ücret içe aktarımı"),
    "Raise limit change to confirm": ("تغيير حد الزيادة بانتظار التأكيد", "Onaylanacak zam sınırı değişikliği"),
    "Raise limit change decided": ("تم البت في تغيير حد الزيادة", "Zam sınırı değişikliği karara bağlandı"),
    "Working without a contract": ("يعمل بدون عقد سارٍ", "Geçerli sözleşmesi olmadan çalışıyor"),
    "Item in your custody": ("عهدة مسلّمة إليك", "Size zimmetlenen eşya"),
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
    "Penalty days recorded": ("سُجلت أيام جزاء", "Ceza günleri kaydedildi"),
    "Penalty days withdrawn": ("أُلغيت أيام جزاء", "Ceza günleri geri alındı"),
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
    "Attendance month closed for payroll": ("أُغلق شهر الحضور وسُلِّم للرواتب", "Devam ayı bordro için kapatıldı"),
    "Attendance month reopened": ("أُعيد فتح شهر الحضور", "Devam ayı yeniden açıldı"),
    "Advance for a cancelled trip": ("سلفة لرحلة ملغاة", "İptal edilen seyahat için avans"),
    "Trip booked": ("تم حجز الرحلة", "Seyahat rezerve edildi"),
    "Passport expiring": ("جواز السفر على وشك الانتهاء", "Pasaportun süresi doluyor"),
    "Trip cancelled": ("أُلغيت الرحلة", "Seyahat iptal edildi"),
    "Serious safety incident": ("حادث سلامة خطير", "Ciddi güvenlik olayı"),
    "Work injury: record the absence": ("إصابة عمل: سجّل الغياب", "İş kazası: devamsızlığı kaydedin"),
    "Safety action done": ("تم تنفيذ إجراء السلامة", "Güvenlik aksiyonu tamamlandı"),
    "Safety incident closed": ("أُغلق حادث السلامة", "Güvenlik olayı kapatıldı"),
    "Violation reported": ("تم الإبلاغ عن مخالفة", "İhlal bildirildi"),
    "Dismissal referral: open the exit": ("إحالة للفصل: افتح إجراءات إنهاء الخدمة", "İşten çıkarma kararı: çıkış işlemini başlatın"),
    "Penalty days rejected": ("رُفضت أيام الجزاء", "Ceza günleri reddedildi"),
    "Improvement plan failed": ("لم تنجح خطة تحسين الأداء", "Performans planı başarısız oldu"),
}

# body patterns: (English regex, Arabic, Turkish); groups carried over as \g<n>
BODIES = [
    (r"(\d+) HR steps waiting for you are late, the oldest since (\S+)",
     r"خطوات الموارد البشرية المتأخرة لديك: \g<1>، وأقدمها منذ \g<2>",
     r"Sizi bekleyen \g<1> İK adımı gecikti; en eskisi \g<2> tarihinden beri"),
    (r"(\d+) HR steps are late by more than twice their time, the oldest since (\S+)",
     r"خطوات الموارد البشرية التي تجاوزت ضعف مدتها: \g<1>، وأقدمها منذ \g<2>",
     r"\g<1> İK adımı süresinin iki katını aştı; en eskisi \g<2> tarihinden beri"),
    (r"(\S+) changed the role of (\S+): (\S+) -> (\S+)", r"غيّر \g<1> دور \g<2>: من \g<3> إلى \g<4>",
     r"\g<1>, \g<2> kullanıcısının rolünü değiştirdi: \g<3> -> \g<4>"),
    (r"(\S+) asks to link the account (\S+) to employee (\S+)", r"يطلب \g<1> ربط الحساب \g<2> بالموظف \g<3>",
     r"\g<1>, \g<2> hesabının \g<3> çalışanına bağlanmasını istiyor"),
    (r"(\S+) changed the HR permissions of (\S+)", r"غيّر \g<1> صلاحيات الموارد البشرية لـ \g<2>",
     r"\g<1>, \g<2> kullanıcısının İK yetkilerini değiştirdi"),
    (r"(\S+) asks for the role (\S+) for (\S+): (.+)", r"يطلب \g<1> منح الدور \g<2> للمستخدم \g<3>: \g<4>",
     r"\g<1>, \g<3> için \g<2> rolünü istiyor: \g<4>"),
    (r"(\S+): the employee asks to stay", r"\g<1>: الموظف يطلب البقاء", r"\g<1>: çalışan kalmak istiyor"),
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
    (r"(\S+) · (\S+) from (\d{4}-\d\d-\d\d): (.+)", r"\g<1> · \g<2> اعتبارًا من \g<3>: \g<4>",
     r"\g<1> · \g<2>, \g<3> tarihinden itibaren: \g<4>", {2: "hrm.chg.k."}),
    (r"(\S+) · joined your team", r"انضم \g<1> إلى فريقك", r"\g<1> ekibinize katıldı"),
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
    (r"(\S+) · agreed salary waiting for payroll", r"\g<1> · الراتب المتفق عليه بانتظار تأكيد الرواتب",
     r"\g<1> · anlaşılan maaş bordro onayını bekliyor"),
    (r"(\S+) · new payment account waiting for a second person", r"\g<1> · حساب صرف جديد بانتظار شخص ثانٍ",
     r"\g<1> · yeni ödeme hesabı ikinci bir kişiyi bekliyor"),
    (r"New account \((.+)\) waits for a second check\. Tell HR if you did not ask for this\.",
     r"الحساب الجديد (\g<1>) بانتظار مراجعة ثانية. أبلغ الموارد البشرية إن لم تطلب ذلك.",
     r"Yeni hesap (\g<1>) ikinci bir kontrolü bekliyor. Bunu siz istemediyseniz İK'ya bildirin."),
    (r"Your pay goes to (.+) from (\S+)\. Tell HR if you did not ask for this\.",
     r"يُحوَّل راتبك إلى \g<1> اعتبارًا من \g<2>. أبلغ الموارد البشرية إن لم تطلب ذلك.",
     r"Maaşınız \g<2> tarihinden itibaren \g<1> hesabına yatırılacak. Bunu siz istemediyseniz İK'ya bildirin."),
    (r"The new account \((.+)\) was not accepted; your pay goes where it went before\.",
     r"لم يُقبل الحساب الجديد (\g<1>)، وراتبك يُصرف كما كان.", r"Yeni hesap (\g<1>) kabul edilmedi; maaşınız eskisi gibi ödenir."),
    (r"Import (\d+) carries pay data and waits for a second person", r"ملف الاستيراد \g<1> به بيانات رواتب وبانتظار شخص ثانٍ",
     r"\g<1> numaralı içe aktarım ücret verisi içeriyor ve ikinci bir kişiyi bekliyor"),
    (r"(\S+) asks to change the raise limit from (\S+)% to (\S+)%", r"يطلب \g<1> تغيير حد الزيادة من \g<2>% إلى \g<3>%",
     r"\g<1>, zam sınırını %\g<2> değerinden %\g<3> değerine değiştirmek istiyor"),
    (r"The change to (\S+)% was confirmed", r"تم تأكيد التغيير إلى \g<1>%", r"%\g<1> değişikliği onaylandı"),
    (r"The change to (\S+)% was refused", r"رُفض التغيير إلى \g<1>%", r"%\g<1> değişikliği reddedildi"),
    (r"(\S+) · contract ended (\S+) and was not renewed", r"\g<1> · انتهى العقد في \g<2> ولم يُجدَّد",
     r"\g<1> · sözleşme \g<2> tarihinde bitti ve yenilenmedi"),
    (r"(\d+) x (.+): confirm that you received it", r"\g<1> × \g<2>: أكِّد أنك استلمتها", r"\g<1> x \g<2>: teslim aldığınızı onaylayın"),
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
    (r"(\S+) penalty day\(s\) will be deducted from your pay of (\S+)", r"سيُخصم من أجر شهر \g<2> عدد أيام جزاء: \g<1>",
     r"\g<2> ücretinizden \g<1> günlük ceza kesilecek"),
    (r"(\S+) penalty day\(s\) of (\S+) will not be deducted", r"لن تُخصم أيام الجزاء لشهر \g<2> (عددها \g<1>)",
     r"\g<2> ayına ait \g<1> günlük ceza kesilmeyecek"),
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
    (r"(\S+) was cancelled because the employee left: cancel its bookings",
     r"أُلغيت \g<1> لأن الموظف ترك العمل: ألغِ حجوزاتها", r"\g<1>, çalışan ayrıldığı için iptal edildi: rezervasyonlarını iptal edin"),
    (r"(\S+) was settled against your travel advance", r"تمت تسوية \g<1> من سلفة السفر الخاصة بك",
     r"\g<1> seyahat avansınızdan mahsup edildi"),
    (r"(\S+): employee (\S+), (\S+) days lost", r"\g<1>: الموظف \g<2>، \g<3> يوم غياب بسبب الإصابة",
     r"\g<1>: çalışan \g<2>, \g<3> gün iş göremezlik"),
    (r"(\S+): employee (\S+), days not known yet", r"\g<1>: الموظف \g<2>، عدد الأيام غير معروف بعد",
     r"\g<1>: çalışan \g<2>, gün sayısı henüz bilinmiyor"),
    (r"(\S+): action (\d+) is done", r"\g<1>: تم تنفيذ الإجراء \g<2>", r"\g<1>: \g<2> numaralı aksiyon tamamlandı"),
    (r"(\S+) is closed", r"تم إغلاق \g<1>", r"\g<1> kapatıldı"),
    (r"(\S+) was reported by a line manager", r"أبلغ مدير مباشر عن \g<1>", r"\g<1> bir yönetici tarafından bildirildi"),
    (r"(\S+): the decision is final", r"\g<1>: أصبح القرار نهائيًا", r"\g<1>: karar kesinleşti"),
    (r"Manual penalty (\S+): no reason given", r"جزاء يدوي \g<1>: لم يُذكر سبب", r"Manuel ceza \g<1>: neden belirtilmedi"),
    (r"Manual penalty (\S+): (.+)", r"جزاء يدوي \g<1>: \g<2>", r"Manuel ceza \g<1>: \g<2>"),
    (r"(\S+) (\d{4}-\d\d): no reason given", r"\g<1> \g<2>: لم يُذكر سبب", r"\g<1> \g<2>: neden belirtilmedi"),
    (r"(\S+) closed as failed: decide the next step", r"أُغلقت \g<1> دون نجاح: حدّد الخطوة التالية",
     r"\g<1> başarısız olarak kapatıldı: sonraki adıma karar verin"),
    (r"Your passport expires on (\S+)", r"ينتهي جواز سفرك في \g<1>", r"Pasaportunuzun süresi \g<1> tarihinde doluyor"),
]
_BODIES = [(re.compile(b[0], re.S), b[1], b[2], b[3] if len(b) > 3 else {}) for b in BODIES]
# workflow._ring / _flush: "<process title> <number> — your action is needed" / "... was rejected: <typed reason>"
_WF = [(re.compile(r"(.+) — your action is needed()", re.S), "{} — مطلوب إجراء منك{}", "{} — işleminiz gerekiyor{}"),
       (re.compile(r"(.+) — nobody can act on this step, move it to someone()", re.S),
        "{} — لا يوجد من يستطيع تنفيذ هذه الخطوة، انقلها إلى شخص آخر{}",
        "{} — bu adımı yürütebilecek kimse yok, başka birine aktarın{}"),
       (re.compile(r"(.+?) was rejected(.*)", re.S), "تم رفض {}{}", "{} reddedildi{}"),
       (re.compile(r"(.+) was approved()", re.S), "تم اعتماد {}{}", "{} onaylandı{}")]
_WF_TITLES = ("HR approval waiting", "HR request rejected", "HR request approved", "HR step with nobody to act")


def _process_title(en, lang):
    """A workflow process title in `lang` from the hrm.proc.<key> i18n keys, keeping the record number
    after it; as stored if unknown."""
    from app.hrm.engage.services import tx
    from app.hrm import workflow as wf
    keys = {d.get("title"): k for k, d in getattr(wf, "PROCESSES", {}).items()}
    k = keys.get(en) or next((k[len("hrm.proc."):] for k, v in _en().items()
                              if k.startswith("hrm.proc.") and v == en), None)
    base, _, ref = en.rpartition(" ")
    if not k and base:
        name = _process_title(base, lang) if any(v == base for v in _en().values()) else base
        return f"{name} {ref}"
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
        if m and title in _WF_TITLES:
            return (t[col] if t else title), (ar if col == 0 else tr).format(_process_title(m.group(1), lang), m.group(2))
    for rx, ar, tr, coded in _BODIES:
        m = rx.fullmatch(s)
        if m:
            g = {i: _coded(m.group(i), coded[i], lang) if i in coded else m.group(i) for i in range(1, rx.groups + 1)}
            body = re.sub(r"\\g<(\d+)>", lambda x: g[int(x.group(1))], ar if col == 0 else tr)
            return (t[col] if t else title), body
    return (t[col] if t else title), message
