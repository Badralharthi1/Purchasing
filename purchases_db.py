# -*- coding: utf-8 -*-
"""
حفظ طلبات الشراء في جدول purchases مع رقم طلب لا يتكرر.

كان رقم الطلب الجديد يُحسب من النسخة المحمّلة في ذاكرة المستخدم، فإذا رفع
مستخدمان طلبين في الوقت نفسه قد يأخذان الرقم نفسه. هنا يُقرأ أكبر رقم من الجدول
نفسه لحظة الحفظ، ثم يُتحقق بعد الإضافة: إن ظهر الرقم نفسه في صف أقدم من صفّنا
أخذ صفّنا رقماً جديداً (الصف الأقدم يحتفظ برقمه، فلا يغيّر المستخدمان رقمهما معاً).
"""

import re


def _to_int(value):
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _read_ids(ws):
    """يعيد (رقم عمود id، قائمة القيم من الصف الثاني فما بعد)."""
    headers = [str(h).strip() for h in ws.row_values(1)]
    col = headers.index("id") + 1 if "id" in headers else 1
    return col, ws.col_values(col)[1:]


def _next_id(values):
    nums = [n for n in (_to_int(v) for v in values) if n is not None]
    return max(nums, default=0) + 1


def append_purchase(ws, row):
    """
    يضيف صف طلب جديد إلى ورقة purchases ويعيد رقم الطلب النهائي.
    row قاموس مرتب حسب أعمدة الجدول؛ تُكتب قيمة row["id"] فيه بالرقم النهائي.
    """
    col, values = _read_ids(ws)
    row["id"] = _next_id(values)
    resp = ws.append_row(list(row.values()))

    # تحقق بعد الإضافة من أن أحداً لم يأخذ الرقم نفسه في اللحظة نفسها
    try:
        updated = resp["updates"]["updatedRange"]  # مثل: purchases!A15:S15
        my_row = int(re.search(r"![A-Z]+(\d+)", updated).group(1))
        _, values = _read_ids(ws)
        older_same = [i + 2 for i, v in enumerate(values)
                      if _to_int(v) == row["id"] and i + 2 < my_row]
        if older_same:
            new_id = _next_id(values)
            ws.update_cell(my_row, col, new_id)
            row["id"] = new_id
    except Exception:
        # الحفظ نفسه تم؛ فشل التحقق لا يلغي الطلب
        pass
    return row["id"]
