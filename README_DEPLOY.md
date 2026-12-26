# Telegram Top-up Bot — deployment files

ضع ملف البوت الحالي باسم `main.py` في نفس مجلد هذه الملفات.

## 1) المتطلبات

`requirements.txt` يثبت المكتبات المطلوبة، بما فيها `python-dotenv` التي يستعملها الكود.

## 2) تعديل مسار قاعدة البيانات في main.py

استبدل جزء إنشاء اتصال SQLite الحالي بهذا:

```python
DB_PATH = os.getenv(
    "DB_PATH",
    os.path.join(os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "."), "orders_api.db")
)
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
db = sqlite3.connect(DB_PATH, timeout=30)
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA busy_timeout=30000")
```

هذا يسمح باستعمال `DB_PATH=/var/data/orders_api.db` على Render، أو مسار Volume على Railway.

## 3) متغيرات البيئة

- `BOT_TOKEN`: توكن بوت Telegram
- `ADMIN_ID`: رقم Telegram ID للأدمن
- `ALLOWED_IDS`: أرقام مسموح لها، مفصولة بفواصل، مثال `111,222`
- `API_KEY`: مفتاح OneClickDz — استعمل Sandbox أولاً
- `DB_PATH`: مسار قاعدة البيانات (Render: `/var/data/orders_api.db`)
- `SUPPORT`: نص الدعم (اختياري)
- `OFFERS`: نص العروض (اختياري)

لا ترفع ملف `.env` أو مفاتيح API إلى GitHub.

## 4) Render

1. ارفع `main.py` وهذه الملفات إلى GitHub.
2. في Render اختر **New → Blueprint** واربط المستودع.
3. راجع `render.yaml` وأدخل الأسرار يدوياً.
4. هذا الإعداد للتجربة على الخطة المجانية. انتبه: خدمة Render المجانية قد تنام بعد عدم النشاط، وملف SQLite داخلها ليس تخزيناً دائماً وقد يضيع عند إعادة النشر أو استبدال النسخة. لا تستخدمها لحسابات وأرصدة حقيقية. للتشغيل المستمر وحفظ البيانات، انتقل إلى خطة مدفوعة مع Persistent Disk واضبط `DB_PATH=/var/data/orders_api.db` مع قرص مركّب على `/var/data`.
5. تحقق من سجل التشغيل، ثم افتح رابط الخدمة وتأكد أن صفحة الصحة ترجع `OK`.

## 5) Railway لاحقاً

1. أنشئ مشروعاً جديداً واربط نفس GitHub repository.
2. أضف Volume، مثلاً mount path `/data`.
3. أضف متغير `DB_PATH=/data/orders_api.db`.
4. أضف نفس متغيرات البيئة السرية.
5. أمر التشغيل: `python main.py`.

## تنبيهات قبل تشغيل أموال حقيقية

- اختبر Sandbox فقط حتى تتأكد من دورة الطلب كاملة.
- الكود الحالي لا يخصم رصيد الزبون ولا يسجل الربح تلقائياً عند الشحن؛ لا تعتبر الأرصدة المحفوظة محاسبة مكتملة.
- لا تشغّل نسختين من البوت بالتوكن نفسه في الوقت نفسه؛ قد ينتج تعارض polling وتكرار معالجة.
- اختبر حالات نجاح API، رفضه، انتهاء المهلة، ورد API غير مفهوم. لا تعاود إرسال طلب شحن تلقائياً عند نتيجة مجهولة؛ تحقق بالـ `ref` أولاً.
- قبل الإنتاج، اختبر استعادة قاعدة البيانات من نسخة احتياطية.
