# -*- coding: utf-8 -*-
"""
المساعد الذكي لنظام تتبع عمليات الشراء المباشر
------------------------------------------------
وكيل محادثة يعمل بـ Claude API، يقرأ نفس بيانات النظام (Google Sheets + دليل الأصناف)
ويجيب بالعربية، ويجهّز مسودات طلبات شراء لا تُحفظ إلا بعد ضغط المستخدم زر التأكيد.

الإعداد: أضف في Secrets على Streamlit Cloud:
    ANTHROPIC_API_KEY = "sk-ant-..."
    AGENT_MODEL = "claude-sonnet-5-5"   # اختياري
"""

import json
from datetime import datetime

import pandas as pd
import streamlit as st

from purchases_db import append_purchase

try:
    import anthropic
except ImportError:  # يظهر للمستخدم رسالة واضحة بدل انهيار التطبيق
    anthropic = None

DEFAULT_MODEL = "claude-sonnet-5-5"
MAX_TOOL_ROUNDS = 8
# تقليل تكلفة المحادثة الطويلة: عند تجاوز أحد الحدّين تُختصر المحادثة إلى آخر
# KEEP_TURNS أسئلة (السؤال وجوابه النصي فقط، بلا نتائج الأدوات القديمة).
MAX_HISTORY_TURNS = 12
MAX_HISTORY_CHARS = 150_000
KEEP_TURNS = 4
IMPORTANCE_OPTIONS = ["عالي جداً (حرج)", "عالي", "متوسط", "منخفض"]

# المرحلة -> (عمود وقت الدخول إليها، حد التنبيه الأصفر بالأيام، حد التأخير الأحمر)
# مطابقة لمنطق التلوين في app.py (style_delay_rows_by_screen)
STAGES = {
    "التخطيط بالمستشفى": (["created_at"], 1, 3),
    "التخطيط بالإمداد": (["reviewed_at", "created_at"], 1, 3),
    "لجنة الشراء الطارئ": (["approved_at", "created_at"], 7, 11),
    "الشركة القابضة": (["approved_at", "created_at"], 7, 11),
}

ALL_HOSPITAL_ROLES = {
    "مدير النظام (Admin)", "البحث الشامل", "عرض الداش بورد",
    "معتمد الطلبات", "اعتماد لجنة الشراء الطارئ", "اعتماد الشركة القابضة",
}


# ==================== الصلاحيات ونطاق البيانات ====================
def _scope():
    roles = set(st.session_state.get("user_roles", []))
    if roles & ALL_HOSPITAL_ROLES:
        return "all"
    if "مراجعة الطلبات" in roles:
        return "hospital"
    return "own"


def _scoped_orders():
    df = st.session_state.get("db_purchases", pd.DataFrame())
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.copy()
    scope = _scope()
    if scope == "hospital":
        df = df[df["hospital"] == st.session_state.user_hospital]
    elif scope == "own":
        df = df[df["requester"] == st.session_state.username]
    return df


def _days_in_stage(row):
    stage = STAGES.get(str(row.get("status", "")))
    if not stage:
        return None
    for col in stage[0]:
        val = str(row.get(col, "") or "").strip()
        if val and val != "nan":
            try:
                return (datetime.now() - datetime.strptime(val, "%Y-%m-%d %H:%M")).days
            except ValueError:
                continue
    return None


def _order_brief(row):
    days = _days_in_stage(row)
    out = {
        "رقم الطلب": int(row.get("id", 0)),
        "المستشفى": row.get("hospital", ""),
        "مقدم الطلب": row.get("requester", ""),
        "رقم البند": str(row.get("item_number", "")),
        "رقم نوبكو": str(row.get("nupco_number", "")),
        "اسم الصنف": row.get("item_name", ""),
        "الكمية": int(pd.to_numeric(row.get("quantity", 0), errors="coerce") or 0),
        "الإجمالي": round(float(pd.to_numeric(row.get("total_cost", 0), errors="coerce") or 0), 2),
        "الأهمية": row.get("importance_criteria", ""),
        "الحالة": row.get("status", ""),
        "تاريخ الإنشاء": row.get("created_at", ""),
    }
    if days is not None:
        out["أيام في المرحلة الحالية"] = days
    return out


# ==================== أدوات الوكيل ====================
def tool_search_catalog(query, limit=10):
    catalog = st.session_state.get("_agent_catalog", pd.DataFrame())
    if catalog.empty:
        return {"خطأ": "دليل الأصناف غير متاح"}
    terms = [t for t in str(query).lower().split() if t]
    if not terms:
        return {"نتائج": []}
    hay = (catalog["رقم البند"].str.lower() + " " + catalog["رقم نوبكو"].str.lower()
           + " " + catalog["اسم الصنف"].str.lower())
    mask = pd.Series(True, index=catalog.index)
    for t in terms:
        mask &= hay.str.contains(t, regex=False, na=False)
    hits = catalog[mask].head(min(int(limit), 25))
    return {
        "عدد النتائج المعروضة": len(hits),
        "نتائج": hits[["رقم البند", "رقم نوبكو", "اسم الصنف"]].to_dict("records"),
    }


def tool_search_orders(order_id=None, hospital=None, status=None, text=None,
                       requester=None, mine_only=False, limit=20):
    df = _scoped_orders()
    if df.empty:
        return {"نتائج": [], "ملاحظة": "لا توجد طلبات ضمن صلاحياتك"}
    if order_id is not None:
        df = df[df["id"].astype(int) == int(order_id)]
    if hospital:
        df = df[df["hospital"].astype(str).str.contains(hospital, regex=False, na=False)]
    if status:
        df = df[df["status"].astype(str).str.contains(status, regex=False, na=False)]
    if requester:
        df = df[df["requester"].astype(str).str.lower() == requester.lower()]
    if mine_only:
        df = df[df["requester"] == st.session_state.username]
    if text:
        t = text.lower()
        hay = (df["item_name"].astype(str) + " " + df["item_number"].astype(str) + " "
               + df["nupco_number"].astype(str)).str.lower()
        df = df[hay.str.contains(t, regex=False, na=False)]
    total = len(df)
    df = df.sort_values("id", ascending=False).head(min(int(limit), 50))
    return {"إجمالي المطابق": total, "نتائج": [_order_brief(r) for _, r in df.iterrows()]}


def tool_get_order(order_id):
    df = _scoped_orders()
    row = df[df["id"].astype(int) == int(order_id)] if not df.empty else df
    if row.empty:
        return {"خطأ": f"الطلب {order_id} غير موجود أو خارج صلاحياتك"}
    r = row.iloc[0]
    detail = _order_brief(r)
    detail.update({
        "كود السوق الإلكتروني": str(r.get("e_market_code", "")),
        "السعر الأفرادي": float(pd.to_numeric(r.get("unit_price", 0), errors="coerce") or 0),
        "السبب": r.get("reason", ""),
        "تاريخ المراجعة": r.get("reviewed_at", ""),
        "تاريخ الاعتماد": r.get("approved_at", ""),
        "ملاحظات المراجع": r.get("reviewer_notes", ""),
        "ملاحظات المعتمد": r.get("approver_notes", ""),
    })
    # طلبات سابقة لنفس الصنف
    all_df = _scoped_orders()
    same = all_df[(all_df["id"].astype(int) != int(order_id)) & (
        (all_df["nupco_number"].astype(str) == str(r.get("nupco_number", ""))) |
        (all_df["item_number"].astype(str) == str(r.get("item_number", ""))))]
    detail["طلبات أخرى لنفس الصنف"] = [_order_brief(x) for _, x in same.head(10).iterrows()]
    return detail


def tool_delayed_orders(hospital=None, include_warnings=True):
    df = _scoped_orders()
    if df.empty:
        return {"نتائج": []}
    if hospital:
        df = df[df["hospital"].astype(str).str.contains(hospital, regex=False, na=False)]
    late, warn = [], []
    for _, r in df.iterrows():
        stage = STAGES.get(str(r.get("status", "")))
        days = _days_in_stage(r)
        if not stage or days is None:
            continue
        if days >= stage[2]:
            late.append(_order_brief(r))
        elif include_warnings and days >= stage[1]:
            warn.append(_order_brief(r))
    key = lambda x: -x.get("أيام في المرحلة الحالية", 0)
    return {
        "قاعدة التأخير": "مراجعة المستشفى والإمداد: تنبيه من يوم، تأخير من 3 أيام. اللجنة الطارئة والقابضة: تنبيه من 7 أيام، تأخير بعد 10 أيام.",
        "متأخرة": sorted(late, key=key)[:30],
        "تنبيه": sorted(warn, key=key)[:30] if include_warnings else [],
    }


def tool_stats(hospital=None):
    df = _scoped_orders()
    if df.empty:
        return {"ملاحظة": "لا توجد بيانات"}
    if hospital:
        df = df[df["hospital"].astype(str).str.contains(hospital, regex=False, na=False)]
    cost = pd.to_numeric(df["total_cost"], errors="coerce").fillna(0)
    approved = df["status"] == "معتمد"
    return {
        "عدد الطلبات": int(len(df)),
        "حسب الحالة": df["status"].value_counts().to_dict(),
        "حسب المستشفى": df["hospital"].value_counts().to_dict(),
        "حسب الأهمية": df["importance_criteria"].value_counts().to_dict(),
        "إجمالي تكلفة المعتمد نهائياً": round(float(cost[approved].sum()), 2),
        "إجمالي تكلفة كل الطلبات": round(float(cost.sum()), 2),
        "أكثر الأصناف طلباً": df["item_name"].value_counts().head(10).to_dict(),
    }


def tool_draft_purchase_request(item_number, nupco_number, item_name, e_market_code,
                                unit_price, quantity, importance_criteria, reason=""):
    roles = st.session_state.get("user_roles", [])
    if "رفع طلبات" not in roles and "مدير النظام (Admin)" not in roles:
        return {"خطأ": "ليست لديك صلاحية رفع طلبات"}
    missing = [n for n, v in [("رقم البند", item_number), ("رقم نوبكو", nupco_number),
                              ("اسم الصنف", item_name), ("كود السوق الإلكتروني", e_market_code)]
               if not str(v or "").strip()]
    try:
        unit_price, quantity = float(unit_price), int(quantity)
    except (TypeError, ValueError):
        return {"خطأ": "السعر والكمية يجب أن تكون أرقاماً"}
    if unit_price <= 0:
        missing.append("السعر الأفرادي (أكبر من صفر)")
    if quantity <= 0:
        missing.append("الكمية (أكبر من صفر)")
    if importance_criteria not in IMPORTANCE_OPTIONS:
        return {"خطأ": f"معيار الأهمية يجب أن يكون أحد: {IMPORTANCE_OPTIONS}"}
    if missing:
        return {"خطأ": "حقول ناقصة", "الناقص": missing}
    draft = {
        "item_number": str(item_number).strip(), "nupco_number": str(nupco_number).strip(),
        "e_market_code": str(e_market_code).strip(), "item_name": str(item_name).strip(),
        "unit_price": unit_price, "quantity": quantity,
        "importance_criteria": importance_criteria, "reason": str(reason or ""),
    }
    st.session_state.agent_draft = draft
    return {"تم": "جُهّزت المسودة وتظهر للمستخدم مع زر تأكيد. لم تُحفظ بعد.",
            "الإجمالي": round(unit_price * quantity, 2)}


TOOL_FUNCS = {
    "search_catalog": tool_search_catalog,
    "search_orders": tool_search_orders,
    "get_order": tool_get_order,
    "delayed_orders": tool_delayed_orders,
    "stats": tool_stats,
    "draft_purchase_request": tool_draft_purchase_request,
}

TOOLS = [
    {"name": "search_catalog",
     "description": "البحث في دليل الأصناف (16 ألف صنف) برقم البند أو رقم نوبكو أو جزء من اسم الصنف. أسماء الأصناف بالإنجليزية غالباً، فترجم الكلمة العربية للإنجليزية قبل البحث (قفازات -> GLOVE).",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "كلمة أو أكثر؛ تُطابق كل الكلمات"},
         "limit": {"type": "integer", "default": 10}}, "required": ["query"]}},
    {"name": "search_orders",
     "description": "البحث في طلبات الشراء ضمن صلاحيات المستخدم، مع تصفية اختيارية.",
     "input_schema": {"type": "object", "properties": {
         "order_id": {"type": "integer"},
         "hospital": {"type": "string"},
         "status": {"type": "string", "description": "مثل: التخطيط بالمستشفى، التخطيط بالإمداد، لجنة الشراء الطارئ، الشركة القابضة، معتمد، مرفوض"},
         "text": {"type": "string", "description": "جزء من اسم الصنف أو رقم البند أو نوبكو"},
         "requester": {"type": "string"},
         "mine_only": {"type": "boolean", "description": "طلبات المستخدم الحالي فقط"},
         "limit": {"type": "integer", "default": 20}}}},
    {"name": "get_order",
     "description": "تفاصيل طلب واحد كاملة مع الملاحظات والتواريخ والطلبات الأخرى لنفس الصنف.",
     "input_schema": {"type": "object", "properties": {"order_id": {"type": "integer"}}, "required": ["order_id"]}},
    {"name": "delayed_orders",
     "description": "الطلبات المتأخرة أو القريبة من التأخير في مراحلها الحالية، مرتبة من الأقدم.",
     "input_schema": {"type": "object", "properties": {
         "hospital": {"type": "string"},
         "include_warnings": {"type": "boolean", "default": True}}}},
    {"name": "stats",
     "description": "إحصائيات عامة: أعداد الطلبات حسب الحالة والمستشفى والأهمية، والتكاليف، وأكثر الأصناف طلباً.",
     "input_schema": {"type": "object", "properties": {"hospital": {"type": "string"}}}},
    {"name": "draft_purchase_request",
     "description": "تجهيز مسودة طلب شراء جديد. لا تحفظ شيئاً: تظهر المسودة للمستخدم ليؤكدها بنفسه. لا تستدعها إلا بعد معرفة كل الحقول من المستخدم أو من دليل الأصناف؛ لا تخترع السعر ولا كود السوق.",
     "input_schema": {"type": "object", "properties": {
         "item_number": {"type": "string"}, "nupco_number": {"type": "string"},
         "item_name": {"type": "string"}, "e_market_code": {"type": "string"},
         "unit_price": {"type": "number"}, "quantity": {"type": "integer"},
         "importance_criteria": {"type": "string", "enum": IMPORTANCE_OPTIONS},
         "reason": {"type": "string"}},
         "required": ["item_number", "nupco_number", "item_name", "e_market_code",
                      "unit_price", "quantity", "importance_criteria"]}},
]


SYSTEM_RULES = """أنت "مساعد المشتريات"، وكيل ذكي داخل نظام تتبع عمليات الشراء المباشر.

مسار الطلب: التخطيط بالمستشفى ← التخطيط بالإمداد ← لجنة الشراء الطارئ ← الشركة القابضة ← معتمد (ويمكن الرفض في أي مرحلة).

قواعد:
- أجب بالعربية باختصار ووضوح، واستخدم جداول Markdown عند عرض أكثر من طلبين.
- اعتمد على الأدوات دائماً، ولا تخمّن أرقام طلبات أو أسعاراً أو حالات.
- لا تملك صلاحية اعتماد الطلبات أو رفضها أو تعديلها؛ وجّه المستخدم للشاشة المختصة.
- لطلب شراء جديد: ابحث في الدليل، ثم اسأل عن الناقص (السعر، الكمية، كود السوق، الأهمية، السبب)، ثم استدعِ draft_purchase_request، وأخبر المستخدم أن يراجع المسودة ويضغط زر التأكيد.
- إن لم تجد نتيجة، اقترح صيغة بحث أخرى."""


def _system_prompt():
    """
    يُبنى مرة واحدة لكل محادثة ويُحفظ، لأن أي تغيير فيه (مثل الدقيقة الحالية)
    يُبطل التخزين المؤقت للمحادثة كلها ويُبطل كتل التفكير السابقة.
    """
    session_info = (f"المستخدم: {st.session_state.username} — المستشفى: {st.session_state.user_hospital}\n"
                    f"صلاحياته: {', '.join(st.session_state.user_roles)}\n"
                    f"تاريخ اليوم: {datetime.now().strftime('%Y-%m-%d')}")
    return [
        {"type": "text", "text": SYSTEM_RULES},
        {"type": "text", "text": session_info, "cache_control": {"type": "ephemeral"}},
    ]


def _text_block(text):
    return [{"type": "text", "text": text}]


def _with_cache_breakpoint(messages):
    """
    نسخة من الرسائل مع علامة تخزين مؤقت على آخر كتلة، فيُقرأ ما سبقها من
    المحادثة من الذاكرة المؤقتة بسعر أقل في الجولة التالية. لا تُعدَّل المحادثة المحفوظة.
    """
    if not messages:
        return messages
    last = messages[-1]
    content = last["content"]
    if isinstance(content, str):
        content = _text_block(content)
    for i in range(len(content) - 1, -1, -1):
        if content[i].get("type") in ("text", "tool_result", "tool_use"):
            content = list(content)
            content[i] = {**content[i], "cache_control": {"type": "ephemeral"}}
            return messages[:-1] + [{**last, "content": content}]
    return messages


def _is_question(msg):
    """رسالة مستخدم نصية (سؤال) وليست نتائج أدوات."""
    if msg["role"] != "user":
        return False
    content = msg["content"]
    if isinstance(content, str):
        return True
    return any(b.get("type") == "text" for b in content)


def _plain_text(content):
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if b.get("type") == "text")


def _compact_history(messages):
    """
    إن طالت المحادثة: يُبقي آخر KEEP_TURNS أسئلة مع الجواب النصي لكل منها فقط،
    ويحذف نتائج الأدوات القديمة وكتل التفكير. يُعدِّل القائمة في مكانها ويعيد True إن اختصرها.
    يحدث هذا على دفعات (لا في كل سؤال) حتى يبقى التخزين المؤقت فعّالاً بين الاختصارات.
    """
    starts = [i for i, m in enumerate(messages) if _is_question(m)]
    too_long = len(json.dumps(messages, ensure_ascii=False, default=str)) > MAX_HISTORY_CHARS
    if len(starts) <= MAX_HISTORY_TURNS and not too_long:
        return False
    keep_from = starts[-KEEP_TURNS:] if starts else []
    compact = []
    for n, s in enumerate(keep_from):
        e = keep_from[n + 1] if n + 1 < len(keep_from) else len(messages)
        turn = messages[s:e]
        answer = ""
        for m in reversed(turn):
            if m["role"] == "assistant":
                answer = _plain_text(m["content"]).strip()
                break
        compact.append({"role": "user", "content": _text_block(_plain_text(turn[0]["content"]))})
        compact.append({"role": "assistant", "content": _text_block(answer or "—")})
    messages[:] = compact
    return True


# ==================== حلقة الوكيل ====================
def _run_agent(client, model, messages, system):
    """ينفّذ حلقة استدعاء الأدوات ويعيد النص النهائي. messages تُحدَّث في مكانها."""
    for _ in range(MAX_TOOL_ROUNDS):
        resp = client.messages.create(
            model=model, max_tokens=2048, system=system,
            tools=TOOLS, messages=_with_cache_breakpoint(messages),
        )
        messages.append({"role": "assistant", "content": [b.model_dump() for b in resp.content]})
        if resp.stop_reason != "tool_use":
            return "".join(b.text for b in resp.content if b.type == "text")
        results = []
        for block in resp.content:
            if block.type != "tool_use":
                continue
            try:
                out = TOOL_FUNCS[block.name](**(block.input or {}))
            except Exception as e:  # نعيد الخطأ للنموذج ليتصرف
                out = {"خطأ": str(e)}
            results.append({"type": "tool_result", "tool_use_id": block.id,
                            "content": json.dumps(out, ensure_ascii=False, default=str)})
        messages.append({"role": "user", "content": results})
    return "عذراً، احتجت خطوات أكثر من المسموح. جرّب تقسيم السؤال."


def _submit_draft(draft, get_worksheet):
    df_all = st.session_state.db_purchases
    row = {
        "id": 0,  # يحدده append_purchase من الجدول نفسه لحظة الحفظ "requester": st.session_state.username, "hospital": st.session_state.user_hospital,
        "item_number": draft["item_number"], "nupco_number": draft["nupco_number"],
        "e_market_code": draft["e_market_code"], "item_name": draft["item_name"],
        "unit_price": draft["unit_price"], "quantity": draft["quantity"],
        "total_cost": float(draft["unit_price"] * draft["quantity"]),
        "importance_criteria": draft["importance_criteria"], "reason": draft["reason"],
        "status": "التخطيط بالمستشفى", "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "reviewed_at": "", "approved_at": "", "reviewer_notes": "", "approver_notes": "",
        "edit_history": "أُنشئ عبر المساعد الذكي",
    }
    new_id = append_purchase(get_worksheet("purchases"), row)
    st.session_state.db_purchases = pd.concat([df_all, pd.DataFrame([row])], ignore_index=True)
    return new_id


# ==================== واجهة الشاشة ====================
def render_agent_screen(catalog_df, get_worksheet, refresh_purchases=None):
    st.header("🤖 المساعد الذكي للمشتريات")
    st.caption("اسأل عن الطلبات وحالاتها والمتأخر منها، أو ابحث في دليل الأصناف، أو اطلب تجهيز طلب شراء جديد.")

    if anthropic is None:
        st.error("مكتبة anthropic غير مثبتة. أضفها إلى requirements.txt.")
        return
    api_key = st.secrets.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        st.error("لم يُضبط مفتاح ANTHROPIC_API_KEY في إعدادات Secrets.")
        return

    st.session_state._agent_catalog = catalog_df
    st.session_state.setdefault("agent_api_messages", [])
    st.session_state.setdefault("agent_chat", [])

    c1, c2 = st.columns([3, 1])
    with c2:
        if st.button("🗑️ محادثة جديدة"):
            st.session_state.agent_api_messages = []
            st.session_state.agent_chat = []
            st.session_state.pop("agent_draft", None)
            st.session_state.pop("agent_system", None)
            st.rerun()

    if not st.session_state.agent_chat:
        st.info("أمثلة: «ما الطلبات المتأخرة؟» · «وين وصل طلب 25؟» · «ابحث عن قفازات جراحية» · «أبي أرفع طلب 100 علبة لانست»")

    for m in st.session_state.agent_chat:
        with st.chat_message(m["role"]):
            st.markdown(m["content"])

    # مسودة بانتظار التأكيد
    draft = st.session_state.get("agent_draft")
    if draft:
        with st.container(border=True):
            st.markdown("**📝 مسودة طلب شراء — راجعها قبل الإرسال**")
            st.markdown(
                f"- **الصنف:** {draft['item_name']}\n"
                f"- **رقم البند:** {draft['item_number']} · **نوبكو:** {draft['nupco_number']} · **كود السوق:** {draft['e_market_code']}\n"
                f"- **السعر:** {draft['unit_price']:,.2f} × **الكمية:** {draft['quantity']} = **{draft['unit_price'] * draft['quantity']:,.2f}**\n"
                f"- **الأهمية:** {draft['importance_criteria']}\n"
                f"- **السبب:** {draft['reason'] or '—'}"
            )
            b1, b2 = st.columns(2)
            if b1.button("✅ تأكيد وإرسال الطلب", key="agent_confirm"):
                new_id = _submit_draft(draft, get_worksheet)
                st.session_state.pop("agent_draft", None)
                msg = f"✅ تم إرسال الطلب رقم **{new_id}** إلى التخطيط بالمستشفى."
                st.session_state.agent_chat.append({"role": "assistant", "content": msg})
                st.session_state.agent_api_messages.append(
                    {"role": "user", "content": _text_block(f"[النظام] أكد المستخدم المسودة وحُفظت برقم {new_id}.")})
                st.session_state.agent_api_messages.append({"role": "assistant", "content": _text_block("تم.")})
                st.rerun()
            if b2.button("✖️ إلغاء المسودة", key="agent_cancel"):
                st.session_state.pop("agent_draft", None)
                st.rerun()

    prompt = st.chat_input("اكتب سؤالك هنا…")
    if prompt:
        st.session_state.agent_chat.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)
        msgs = st.session_state.agent_api_messages
        # اختصار المحادثة الطويلة؛ بعد الاختصار لا تبقى كتل تفكير قديمة فيمكن تحديث التعليمات
        if _compact_history(msgs) or not st.session_state.get("agent_system"):
            st.session_state.agent_system = _system_prompt()
        start = len(msgs)
        msgs.append({"role": "user", "content": _text_block(prompt)})
        with st.chat_message("assistant"):
            with st.spinner("أبحث في البيانات…"):
                # قراءة أحدث نسخة من الطلبات حتى يرى المساعد تعديلات المستخدمين الآخرين
                if refresh_purchases is not None:
                    try:
                        refresh_purchases()
                    except Exception:
                        pass  # نكمل بالنسخة المحمّلة إن تعذّر الاتصال بالجدول
                try:
                    client = anthropic.Anthropic(api_key=api_key)
                    model = st.secrets.get("AGENT_MODEL", DEFAULT_MODEL)
                    answer = _run_agent(client, model, msgs, st.session_state.agent_system)
                except Exception as e:
                    # نتراجع عن رسالة المستخدم وما بعدها حتى لا تبقى المحادثة في حالة غير صالحة
                    del msgs[start:]
                    answer = f"⚠️ تعذّر الاتصال بالمساعد: {e}"
            st.markdown(answer)
        st.session_state.agent_chat.append({"role": "assistant", "content": answer})
        if st.session_state.get("agent_draft"):
            st.rerun()
