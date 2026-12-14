"""
Garments IO — every UI string as key: (en, ar, tr). The hub keys live here; each
lane adds its own in app/gio/<lane>/i18n.py (I18N dict). all_keys() merges them.
scripts/gio_i18n_sync.py splices the merge into app/static/i18n/{en,ar,tr}.json.
Arabic: plain Egyptian-friendly MSA a floor supervisor reads at a glance.
"""
import importlib

from app.gio.constants import LANES

I18N = {
    # --- navigation / hub ---
    "nav.gio": ("Garments IO", "Garments IO", "Garments IO"),
    "nav.g_gio": ("Garments IO", "Garments IO", "Garments IO"),
    "nav.gio_home": ("Overview", "نظرة عامة", "Genel bakış"),
    "nav.gio_setup": ("Lines & thresholds", "الخطوط والحدود", "Hatlar ve eşikler"),
    "gio.title": ("Garments IO", "Garments IO", "Garments IO"),
    "gio.eyebrow": ("Floor to shipment, one place", "من الصالة للشحن في مكان واحد", "Üretimden sevkiyata tek yerde"),
    "gio.sub": ("Production, quality, packing and machines — live, per line, per operator.",
                "الإنتاج والجودة والتعبئة والماكينات — لحظياً، لكل خط ولكل عامل.",
                "Üretim, kalite, paketleme ve makineler — canlı, hat ve operatör bazında."),
    "gio.today": ("Today", "النهارده", "Bugün"),
    "gio.live": ("Live", "مباشر", "Canlı"),
    "gio.asof": ("As of", "حتى", "İtibarıyla"),
    "gio.howto": ("How to use", "طريقة الاستخدام", "Nasıl kullanılır"),
    "gio.kpi.last_day": ("Last production day", "آخر يوم إنتاج", "Son üretim günü"),
    "gio.kpi.down_old": ("old tickets", "بلاغات قديمة", "eski kayıt"),
    "gio.open": ("Open", "افتح", "Aç"),
    "gio.save": ("Save", "حفظ", "Kaydet"),
    "gio.cancel": ("Cancel", "إلغاء", "İptal"),
    "gio.back": ("Back", "رجوع", "Geri"),
    "gio.none": ("Nothing yet", "لسه مفيش", "Henüz yok"),
    "gio.all_lines": ("All lines", "كل الخطوط", "Tüm hatlar"),
    "gio.line": ("Line", "الخط", "Hat"),
    "gio.order": ("Order", "الأوردر", "Sipariş"),
    "gio.style": ("Style", "الموديل", "Model"),
    "gio.operator": ("Operator", "العامل", "Operatör"),
    "gio.operation": ("Operation", "العملية", "Operasyon"),
    "gio.bundle": ("Bundle", "البندل", "Demet"),
    "gio.qty": ("Qty", "الكمية", "Adet"),
    "gio.pcs": ("pcs", "قطعة", "adet"),
    "gio.min": ("min", "دقيقة", "dk"),
    "gio.date": ("Date", "التاريخ", "Tarih"),
    "gio.status": ("Status", "الحالة", "Durum"),
    "gio.actions": ("Actions", "إجراءات", "İşlemler"),
    "gio.alerts": ("Needs attention now", "محتاج تتصرف دلوقتي", "Şimdi ilgilenilmesi gerekenler"),
    "gio.alerts_none": ("All quiet — no open alerts on the floor.", "كله تمام — مفيش تنبيهات مفتوحة في الصالة.",
                        "Her şey yolunda — açık uyarı yok."),
    "gio.kpi.output": ("Output today", "إنتاج النهارده", "Bugünkü üretim"),
    "gio.kpi.target": ("Target", "المستهدف", "Hedef"),
    "gio.kpi.achievement": ("Achievement", "نسبة التحقيق", "Gerçekleşme"),
    "gio.kpi.efficiency": ("Efficiency", "الكفاءة", "Verimlilik"),
    "gio.kpi.oee": ("OEE", "OEE", "OEE"),
    "gio.kpi.dhu": ("DHU", "عيوب لكل 100", "DHU"),
    "gio.kpi.rft": ("Right first time", "سليم من أول مرة", "İlk seferde doğru"),
    "gio.kpi.down": ("Machines down", "ماكينات واقفة", "Duran makineler"),
    "gio.kpi.wip": ("WIP", "تحت التشغيل", "Yarı mamul"),
    # --- hub groups ---
    "gio.group.floor": ("On the floor", "في الصالة", "Üretim alanında"),
    "gio.group.engineering": ("Line engineering", "هندسة الخطوط", "Hat mühendisliği"),
    "gio.group.quality": ("Quality", "الجودة", "Kalite"),
    "gio.group.packing": ("Finishing & shipping", "التشطيب والشحن", "Bitim ve sevkiyat"),
    "gio.group.management": ("Management", "الإدارة", "Yönetim"),
    "gio.group.machines": ("Machines", "الماكينات", "Makineler"),
    "gio.group.setup": ("Setup", "الإعدادات", "Ayarlar"),
    # --- setup (foundation) ---
    "gio.setup.title": ("Garments IO setup", "إعدادات Garments IO", "Garments IO ayarları"),
    "gio.setup.lines": ("Lines", "الخطوط", "Hatlar"),
    "gio.setup.lines_sub": ("How each production line is run: garment type, scanning or manual entry, and who supervises it.",
                            "كل خط شغال إزاي: نوع القطعة، مسح ولا إدخال يدوي، ومين المشرف.",
                            "Her hat nasıl çalışır: ürün tipi, tarama veya elle giriş, sorumlu şef."),
    "gio.setup.factory": ("Factory", "المصنع", "Fabrika"),
    "gio.setup.garment": ("Garment", "نوع القطعة", "Ürün tipi"),
    "gio.setup.capture": ("Output capture", "تسجيل الإنتاج", "Üretim kaydı"),
    "gio.setup.supervisor": ("Supervisor (username)", "المشرف (اسم المستخدم)", "Şef (kullanıcı adı)"),
    "gio.setup.order": ("Order on screen", "الترتيب", "Sıra"),
    "gio.setup.active": ("Active", "شغال", "Aktif"),
    "gio.setup.thresholds": ("Alert thresholds", "حدود التنبيهات", "Uyarı eşikleri"),
    "gio.setup.thresholds_sub": ("When the floor should warn a supervisor. Change only with the production manager.",
                                 "إمتى السيستم ينبّه المشرف. ماتغيّرهاش غير مع مدير الإنتاج.",
                                 "Sistem şefi ne zaman uyarmalı. Yalnızca üretim müdürüyle değiştirin."),
    "gio.capture.manual": ("Manual (hourly form)", "يدوي (فورم كل ساعة)", "Elle (saatlik form)"),
    "gio.capture.scan": ("Scan (bundles × operations)", "مسح (بندل × عملية)", "Tarama (demet × operasyon)"),
    "gio.garment.jeans": ("Jeans / trousers", "جينز / بنطلون", "Kot / pantolon"),
    "gio.garment.shirt": ("Shirt", "قميص", "Gömlek"),
    "gio.garment.jacket": ("Jacket", "جاكيت", "Ceket"),
    "gio.garment.tee": ("T-shirt / knit", "تيشيرت / تريكو", "Tişört / örme"),
    "gio.garment.other": ("Other", "أخرى", "Diğer"),
    "gio.set.smv_deviation_pct": ("SMV deviation alert (% over standard)", "تنبيه تجاوز الوقت القياسي (% فوق SMV)",
                                  "SMV sapma uyarısı (% üzeri)"),
    "gio.set.dhu_line_alert": ("Line DHU alert (per hour)", "تنبيه عيوب الخط (في الساعة)", "Hat DHU uyarısı (saatlik)"),
    "gio.set.defect_repeat_alert": ("Same defect repeated (per hour)", "نفس العيب يتكرر (في الساعة)",
                                    "Aynı hata tekrarı (saatlik)"),
    "gio.set.operator_dhu_alert": ("Operator DHU alert (today)", "تنبيه عيوب العامل (النهارده)", "Operatör DHU uyarısı (bugün)"),
    "gio.set.bottleneck_wip_pcs": ("Bottleneck: WIP piling before an operation (pcs)", "عنق زجاجة: تراكم قدام عملية (قطعة)",
                                   "Darboğaz: operasyon önünde biriken (adet)"),
    "gio.set.target_efficiency_pct": ("Planned efficiency when no history (%)", "الكفاءة المخططة لو مفيش تاريخ (%)",
                                      "Geçmiş yoksa planlanan verim (%)"),
    "gio.set.labour_cost_per_min": ("Labour cost per paid minute (EGP)", "تكلفة العمالة للدقيقة المدفوعة (جنيه)",
                                    "Ödenen dakika başı işçilik (EGP)"),
    "gio.set.overhead_cost_per_min": ("Overhead per paid minute (EGP)", "مصاريف عامة للدقيقة المدفوعة (جنيه)",
                                      "Ödenen dakika başı genel gider (EGP)"),
    "gio.set.response_sla_min": ("Maintenance response target (min)", "هدف استجابة الصيانة (دقيقة)",
                                 "Bakım müdahale hedefi (dk)"),
    "gio.set.tv_rotate_sec": ("TV: seconds per screen", "التلفزيون: ثواني لكل شاشة", "TV: ekran başı saniye"),
    "gio.set.tv_public": ("TV links work without login", "روابط التلفزيون تشتغل من غير تسجيل دخول",
                          "TV bağlantıları girişsiz çalışır"),
    # --- messages ---
    "gio.msg.saved": ("Saved.", "اتحفظ.", "Kaydedildi."),
    "gio.err.no_line": ("That line does not exist.", "الخط ده مش موجود.", "Bu hat yok."),
    "gio.err.bad_value": ("A value is not valid — check the highlighted field.", "فيه قيمة مش صحيحة — راجع الخانة.",
                          "Geçersiz bir değer var — alanı kontrol edin."),
    "gio.err.network": ("No connection — try again.", "مفيش اتصال — جرّب تاني.", "Bağlantı yok — tekrar deneyin."),
    "gio.err.auth": ("Your session expired — reload the page and sign in again.",
                     "الجلسة انتهت — اعمل تحديث للصفحة وسجّل دخول تاني.",
                     "Oturum süresi doldu — sayfayı yenileyip tekrar giriş yapın."),
    "gio.scan.camera": ("Camera", "الكاميرا", "Kamera"),
    "gio.scan.stop": ("Stop camera", "إيقاف الكاميرا", "Kamerayı durdur"),
    "gio.scan.starting": ("Starting camera…", "بنشغّل الكاميرا…", "Kamera açılıyor…"),
    "gio.scan.point": ("Point the camera at the code.", "وجّه الكاميرا على الكود.", "Kamerayı koda tutun."),
    "gio.scan.denied": ("Camera is blocked. Allow it for this site, or type / scan the code into the box.",
                        "الكاميرا مقفولة. اسمح بيها للموقع ده، أو اكتب الكود / امسحه في الخانة.",
                        "Kamera engellendi. Bu site için izin verin ya da kodu kutuya yazın / okutun."),
    "gio.scan.no_camera": ("No camera found. Type or scan the code into the box.",
                           "مفيش كاميرا. اكتب الكود أو امسحه في الخانة.",
                           "Kamera bulunamadı. Kodu kutuya yazın veya okutun."),
    "gio.err.forbidden": ("You do not have permission for this.", "مش معاك صلاحية للحاجة دي.", "Bunun için yetkiniz yok."),
}


def all_keys():
    out = dict(I18N)
    for name in LANES:
        try:
            mod = importlib.import_module(f"app.gio.{name}.i18n")
        except ModuleNotFoundError as e:
            if e.name in (f"app.gio.{name}", f"app.gio.{name}.i18n"):
                continue
            raise
        for k, v in getattr(mod, "I18N", {}).items():
            out[k] = v
    return out
