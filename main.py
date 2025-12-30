import os
import asyncio
import calendar
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ConversationHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

import gspread
from google.oauth2.service_account import Credentials


# =======================
# ENV + CONFIG
# =======================
load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")  # required for auto notifications
TIMEZONE = os.getenv("TIMEZONE", "Asia/Kolkata")
TZ = ZoneInfo(TIMEZONE)

SERVICE_ACCOUNT_FILE = "credentials/gopal-routine-bot-f770087e10c7.json"
SHEET_NAME = "Mindset"
SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "").strip()  # optional, recommended for Railway

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

gc = None
sheet = None

RAW_HEADERS = []
HEADER_TO_COL = {}  # normalized header -> col index (1-based)


# =======================
# SMALL UTILITIES
# =======================
def _norm(s: str) -> str:
    return " ".join((s or "").strip().lower().split())


def col_to_a1(col: int) -> str:
    s = ""
    while col > 0:
        col, r = divmod(col - 1, 26)
        s = chr(65 + r) + s
    return s


def now_tz() -> datetime:
    return datetime.now(TZ)


def today_date_str() -> str:
    return now_tz().strftime("%Y-%m-%d")


def today_day_name() -> str:
    n = now_tz()
    return calendar.day_name[n.weekday()]


# =======================
# GOOGLE SHEETS
# =======================
def init_sheets():
    global gc, sheet
    creds = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
    gc = gspread.authorize(creds)

    if SHEET_ID:
        sheet = gc.open_by_key(SHEET_ID).sheet1
        print("[INFO] Opened sheet by ID.")
    else:
        sheet = gc.open(SHEET_NAME).sheet1
        print("[INFO] Opened sheet by NAME.")

    print("[INFO] Connected to Google Sheet:", SHEET_NAME)


def refresh_header_map():
    global RAW_HEADERS, HEADER_TO_COL
    RAW_HEADERS = sheet.row_values(1)
    HEADER_TO_COL = {}
    for i, h in enumerate(RAW_HEADERS, start=1):
        if h and h.strip():
            HEADER_TO_COL[_norm(h)] = i


def ensure_headers(headers: list[str]):
    """
    Adds missing headers at the end of row 1.
    Use only for the extra Done? columns (safe).
    """
    refresh_header_map()
    existing = set(HEADER_TO_COL.keys())
    missing = [h for h in headers if _norm(h) not in existing]
    if not missing:
        return

    new_headers = RAW_HEADERS + missing
    last_col = col_to_a1(len(new_headers))
    sheet.update(f"A1:{last_col}1", [new_headers])
    refresh_header_map()
    print("[INFO] Added missing headers:", missing)


def resolve_header(header_name: str) -> str | None:
    """
    Finds an existing header by:
      1) exact normalized match
      2) prefix normalized match (handles long descriptive headers)
    Returns the raw header text.
    """
    refresh_header_map()
    target = _norm(header_name)

    if target in HEADER_TO_COL:
        return RAW_HEADERS[HEADER_TO_COL[target] - 1]

    for raw in RAW_HEADERS:
        if raw and _norm(raw).startswith(target):
            return raw

    return None


def get_or_create_today_row() -> int:
    """
    Finds today's date in column A. If not found, appends a new row with Date + Day.
    Returns row index (1-based).
    """
    date_str = today_date_str()
    dates = sheet.col_values(1)  # col A

    for idx, val in enumerate(dates, start=1):
        if val == date_str:
            return idx

    sheet.append_row([date_str, today_day_name()], value_input_option="USER_ENTERED")
    return len(sheet.col_values(1))


def update_today_by_header(header_name: str, value: str):
    raw = resolve_header(header_name)
    if not raw:
        raise ValueError(f"Header not found: {header_name}")

    refresh_header_map()
    r = get_or_create_today_row()
    c = HEADER_TO_COL[_norm(raw)]
    sheet.update_cell(r, c, value)


# =======================
# TASKS (auto reminders + completion checks)
# =======================
@dataclass(frozen=True)
class Task:
    task_id: str
    start_hhmm: str
    end_hhmm: str
    title: str
    start_text: str
    done_header: str  # column to write Y/N


TASKS = [
    Task(
        task_id="morning_mindset",
        start_hhmm="06:00",
        end_hhmm="07:00",
        title="Wake, health, and mindset",
        start_text=(
            "*6:00–7:00* — Wake, health, and mindset\n\n"
            "- Hydration\n"
            "- Light exercise or walk\n"
            "- 5–10 minutes tactical breathing\n"
            "- Write top 3 outcomes for the day"
        ),
        done_header="Morning Mindset Done? (Y/N)",
    ),
    Task(
        task_id="deep_thinking",
        start_hhmm="07:00",
        end_hhmm="08:00",
        title="Deep thinking: Design the business",
        start_text=(
            "*7:00–8:00* — Deep thinking: “Design the business”\n\n"
            "- No phone, no WhatsApp\n"
            "- Think/write: margins, new customer segments, new designs, automation, systems\n"
            "- Question: “What can I change today that increases long‑term profit by 1%?”"
        ),
        done_header="Deep Thinking Done? (Y/N)",
    ),
    Task(
        task_id="deep_work",
        start_hhmm="08:00",
        end_hhmm="11:00",
        title="Deep work block",
        start_text=(
            "*8:00–11:00* — Deep work block\n\n"
            "- Do your 40‑sec Power Ritual first\n"
            "- Focus cycles (e.g., 50 min work + 10–15 min break)\n"
            "- Priority: high‑value clients, margin improvement, process fixes"
        ),
        done_header="Deep Work Block Done? (Y/N)",
    ),
    Task(
        task_id="factory_review",
        start_hhmm="11:00",
        end_hhmm="13:30",
        title="Factory and team review",
        start_text=(
            "*11:00–13:30* — Factory and team review\n\n"
            "- Yesterday’s output, defects, rejections, delays\n"
            "- Implement 1–2 fixes today\n"
            "- Talk to supervisors about real problems on the floor"
        ),
        done_header="Factory Review Done? (Y/N)",
    ),
    Task(
        task_id="lunch_reset",
        start_hhmm="13:30",
        end_hhmm="14:30",
        title="Lunch + short reset",
        start_text=(
            "*13:30–14:30* — Lunch + reset\n\n"
            "- Eat\n"
            "- Short walk\n"
            "- 5 minutes tactical breathing"
        ),
        done_header="Lunch Reset Done? (Y/N)",
    ),
    Task(
        task_id="growth_block",
        start_hhmm="14:30",
        end_hhmm="17:30",
        title="Growth block",
        start_text=(
            "*14:30–17:30* — Growth block\n\n"
            "- Prospect new buyers (domestic + export)\n"
            "- Improve sampling & catalogue\n"
            "- Build channels: agents, B2B platforms\n"
            "- Brand story & marketing"
        ),
        done_header="Growth Block Done? (Y/N)",
    ),
    Task(
        task_id="finance_review",
        start_hhmm="17:30",
        end_hhmm="18:00",
        title="Finance review",
        start_text=(
            "*17:30–18:00* — Finance review\n\n"
            "- Cash position, receivables, payables\n"
            "- Profitability by key lines/machines\n"
            "- One micro-decision to improve cash or margin"
        ),
        done_header="Finance Review Done? (Y/N)",
    ),
    Task(
        task_id="skill_strategy",
        start_hhmm="19:30",
        end_hhmm="21:00",
        title="Skill & strategy upgrade",
        start_text=(
            "*19:30–21:00* — Skill & strategy\n\n"
            "- Industry: trends, machinery, automation\n"
            "- Business: systems, negotiation, leadership\n"
            "- Wealth: capital allocation, risk management"
        ),
        done_header="Skill & Strategy Done? (Y/N)",
    ),
    Task(
        task_id="shutdown_review",
        start_hhmm="21:00",
        end_hhmm="21:30",
        title="Shutdown review",
        start_text=(
            "*21:00–21:30* — Shutdown review\n\n"
            "- What worked today?\n"
            "- What broke?\n"
            "- Top 3 priorities for tomorrow\n"
            "- Do your power ritual to switch OFF stress"
        ),
        done_header="Shutdown Review Done? (Y/N)",
    ),
]
TASK_BY_ID = {t.task_id: t for t in TASKS}


def parse_hhmm_today(hhmm: str) -> datetime:
    n = now_tz()
    h, m = map(int, hhmm.split(":"))
    return n.replace(hour=h, minute=m, second=0, microsecond=0)


def check_time_for_task(task: Task) -> str:
    end_dt = parse_hhmm_today(task.end_hhmm)
    check_dt = end_dt - timedelta(minutes=1)
    return check_dt.strftime("%H:%M")


def make_done_keyboard(task_id: str) -> InlineKeyboardMarkup:
    keyboard = [[
        InlineKeyboardButton("Yes", callback_data=f"done|{task_id}|Y"),
        InlineKeyboardButton("No", callback_data=f"done|{task_id}|N"),
    ]]
    return InlineKeyboardMarkup(keyboard)


async def scheduler_loop(app):
    if not CHAT_ID:
        print("[WARN] TELEGRAM_CHAT_ID not set. Auto notifications disabled.")
        return

    sent_start = set()  # (date, task_id)
    sent_check = set()  # (date, task_id)

    while True:
        n = now_tz()
        hhmm = n.strftime("%H:%M")
        date_str = n.strftime("%Y-%m-%d")

        if hhmm == "00:00":
            sent_start.clear()
            sent_check.clear()

        for t in TASKS:
            if hhmm == t.start_hhmm and (date_str, t.task_id) not in sent_start:
                try:
                    await app.bot.send_message(chat_id=int(CHAT_ID), text=t.start_text, parse_mode="Markdown")
                    sent_start.add((date_str, t.task_id))
                except Exception as e:
                    print(f"[ERROR] Start send failed {t.task_id}: {e}")

            chk = check_time_for_task(t)
            if hhmm == chk and (date_str, t.task_id) not in sent_check:
                try:
                    await app.bot.send_message(
                        chat_id=int(CHAT_ID),
                        text=f"Completion check: *{t.start_hhmm}–{t.end_hhmm}* — {t.title}\n\nCompleted?",
                        parse_mode="Markdown",
                        reply_markup=make_done_keyboard(t.task_id),
                    )
                    sent_check.add((date_str, t.task_id))
                except Exception as e:
                    print(f"[ERROR] Check send failed {t.task_id}: {e}")

        await asyncio.sleep(20)


async def done_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    try:
        _, task_id, yn = query.data.split("|")
        t = TASK_BY_ID[task_id]
        update_today_by_header(t.done_header, yn)
        await query.edit_message_text(f"Logged: {t.title} = {yn}")
    except Exception as e:
        await query.edit_message_text(f"Error while logging: {e}")


# =======================
# USER-FRIENDLY /log MENU (ConversationHandler)
# =======================
LOG_CAT, LOG_FIELD, LOG_VALUE = range(3)

CATEGORIES = [
    ("mindset", "Mindset"),
    ("execution", "Execution"),
    ("operations", "Factory KPIs"),
    ("money", "Sales & Money"),
    ("notes", "Notes"),
]

@dataclass(frozen=True)
class FieldDef:
    key: str
    label: str
    header: str
    ftype: str  # "text" | "number" | "yn"
    category: str


FIELDS: list[FieldDef] = [
    # Mindset
    FieldDef("am_power", "AM Power Ritual", "AM Power Ritual (Y/N)", "yn", "mindset"),
    FieldDef("event_rituals", "Event Power Rituals", "Event Power Rituals (count)", "number", "mindset"),
    FieldDef("breathing", "Tactical Breathing Sessions", "Tactical Breathing Sessions (count)", "number", "mindset"),
    FieldDef("mantra", "Command Mantra Used?", "Command Mantra Used? (Y/N)", "yn", "mindset"),
    FieldDef("anchor", "Anchor Touch Used?", "Anchor Touch Used? (Y/N)", "yn", "mindset"),
    FieldDef("sleep", "Sleep Hours", "Sleep Hours", "number", "mindset"),

    # Execution
    FieldDef("deep_work_done", "Deep Work Block Done?", "Deep Work Block Done? (Y/N)", "yn", "execution"),
    FieldDef("growth_done", "Growth Block Done?", "Growth Block Done? (Y/N)", "yn", "execution"),
    FieldDef("learning", "Learning Time (minutes)", "Learning Time (minutes)", "number", "execution"),
    FieldDef("distraction", "Distraction Level (1-5)", "Distraction Level (1-5)", "number", "execution"),

    # Operations (these match your long headers by prefix, so short header works)
    FieldDef("planned_prod", "Planned Production", "Planned Production (pcs/mtrs)", "number", "operations"),
    FieldDef("actual_prod", "Actual Production", "Actual Production (pcs/mtrs)", "number", "operations"),
    FieldDef("ontime", "On-Time Orders %", "On-Time Orders %", "number", "operations"),
    FieldDef("defect", "Defect Rate %", "Defect Rate %", "number", "operations"),
    FieldDef("util", "Machine Utilization %", "Machine Utilization %", "number", "operations"),
    FieldDef("yield", "Material Yield %", "Material Yield %", "number", "operations"),

    # Money
    FieldDef("sales", "Sales Booked Today (₹)", "Sales Booked Today (₹)", "number", "money"),
    FieldDef("dispatch", "Dispatch / Invoiced Today (₹)", "Dispatch / Invoiced Today (₹)", "number", "money"),
    FieldDef("collections", "Collections Received (₹)", "Collections Received (₹)", "number", "money"),
    FieldDef("margin", "Gross Margin %", "Gross Margin % (today's major orders)", "number", "money"),
    FieldDef("debtors", "Debtor Days", "Debtor Days (rolling)", "number", "money"),
    FieldDef("cash", "Cash in Bank EOD (₹)", "Cash in Bank EOD (₹)", "number", "money"),

    # Notes
    FieldDef("win", "Biggest Win Today", "Biggest Win Today", "text", "notes"),
    FieldDef("problem", "Biggest Problem Today", "Biggest Problem Today", "text", "notes"),
    FieldDef("fix", "One Permanent Fix Decided", "One Permanent Fix Decided", "text", "notes"),
    FieldDef("priorities", "Top 3 Priorities Tomorrow", "Top 3 Priorities Tomorrow", "text", "notes"),
]

FIELD_BY_KEY = {f.key: f for f in FIELDS}


def kb_categories() -> InlineKeyboardMarkup:
    rows = []
    for cat_key, cat_label in CATEGORIES:
        rows.append([InlineKeyboardButton(cat_label, callback_data=f"logcat|{cat_key}")])
    rows.append([InlineKeyboardButton("Cancel", callback_data="logcancel")])
    return InlineKeyboardMarkup(rows)


def kb_fields_for_category(cat_key: str) -> InlineKeyboardMarkup:
    fields = [f for f in FIELDS if f.category == cat_key]
    rows = []
    row = []
    for f in fields:
        row.append(InlineKeyboardButton(f.label, callback_data=f"logfield|{f.key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        InlineKeyboardButton("Back", callback_data="logback"),
        InlineKeyboardButton("Cancel", callback_data="logcancel"),
    ])
    return InlineKeyboardMarkup(rows)


def kb_yn(field_key: str) -> InlineKeyboardMarkup:
    rows = [[
        InlineKeyboardButton("Y", callback_data=f"logyn|{field_key}|Y"),
        InlineKeyboardButton("N", callback_data=f"logyn|{field_key}|N"),
    ], [
        InlineKeyboardButton("Back", callback_data="logback"),
        InlineKeyboardButton("Cancel", callback_data="logcancel"),
    ]]
    return InlineKeyboardMarkup(rows)


async def log_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Select a category:", reply_markup=kb_categories())
    return LOG_CAT


async def log_category_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    _, cat_key = q.data.split("|", 1)
    context.user_data["log_category"] = cat_key
    await q.edit_message_text("Select a field:", reply_markup=kb_fields_for_category(cat_key))
    return LOG_FIELD


async def log_back_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.edit_message_text("Select a category:", reply_markup=kb_categories())
    return LOG_CAT


async def log_cancel_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.edit_message_text("Logging cancelled.")
    context.user_data.pop("log_category", None)
    context.user_data.pop("log_field", None)
    return ConversationHandler.END


async def log_cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Logging cancelled.")
    context.user_data.pop("log_category", None)
    context.user_data.pop("log_field", None)
    return ConversationHandler.END


async def log_field_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    _, field_key = q.data.split("|", 1)

    f = FIELD_BY_KEY[field_key]
    context.user_data["log_field"] = field_key

    if f.ftype == "yn":
        await q.edit_message_text(f"{f.label}: choose Y/N", reply_markup=kb_yn(field_key))
        return LOG_FIELD

    await q.edit_message_text(
        f"Send value for:\n{f.label}\n\n"
        "Tip: send just the number/text.\n"
        "Use /skip to keep empty.\n"
        "Use /cancel to stop logging."
    )
    return LOG_VALUE


async def log_yn_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    _, field_key, yn = q.data.split("|", 2)
    f = FIELD_BY_KEY[field_key]
    try:
        update_today_by_header(f.header, yn)
        # After logging, show fields again (same category)
        cat_key = context.user_data.get("log_category", "mindset")
        await q.edit_message_text(f"Saved: {f.label} = {yn}\n\nSelect next field:", reply_markup=kb_fields_for_category(cat_key))
        return LOG_FIELD
    except Exception as e:
        await q.edit_message_text(f"Error saving: {e}")
        return ConversationHandler.END


async def log_value_msg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    field_key = context.user_data.get("log_field")
    if not field_key:
        await update.message.reply_text("No field selected. Type /log to start again.")
        return ConversationHandler.END

    f = FIELD_BY_KEY[field_key]
    value = (update.message.text or "").strip()

    try:
        update_today_by_header(f.header, value)
        cat_key = context.user_data.get("log_category", "mindset")
        await update.message.reply_text(f"Saved: {f.label} = {value}\n\nSelect next field:", reply_markup=kb_fields_for_category(cat_key))
        return LOG_FIELD
    except Exception as e:
        await update.message.reply_text(f"Error saving: {e}")
        return ConversationHandler.END


async def log_skip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cat_key = context.user_data.get("log_category", "mindset")
    await update.message.reply_text("Skipped. Select next field:", reply_markup=kb_fields_for_category(cat_key))
    return LOG_FIELD


# =======================
# BASIC COMMANDS
# =======================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Bot is running.\n\n"
        "Commands:\n"
        "/today - schedule\n"
        "/test <task_id> - test a task now\n"
        "/log - user-friendly logging menu\n"
        "/cancel - cancel logging\n"
        "/id - show chat id"
    )


async def id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Your chat id: `{update.effective_chat.id}`", parse_mode="Markdown")


async def today_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = ["Today schedule:\n"]
    for t in TASKS:
        lines.append(f"{t.start_hhmm}–{t.end_hhmm}  {t.title}  (id: {t.task_id})")
    await update.message.reply_text("\n".join(lines))


async def test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /test <task_id>\nExample: /test deep_work")
        return

    task_id = context.args[0].strip()
    if task_id not in TASK_BY_ID:
        await update.message.reply_text("Unknown task_id. Use /today to see ids.")
        return

    t = TASK_BY_ID[task_id]
    await update.message.reply_text(t.start_text, parse_mode="Markdown")
    await update.message.reply_text(
        f"Completion check: *{t.start_hhmm}–{t.end_hhmm}* — {t.title}\n\nCompleted?",
        parse_mode="Markdown",
        reply_markup=make_done_keyboard(t.task_id),
    )


# =======================
# POST INIT
# =======================
async def post_init(app):
    init_sheets()
    refresh_header_map()

    # Ensure only Done headers exist (adds them if missing)
    ensure_headers([t.done_header for t in TASKS])

    # Ensure today's row exists
    _ = get_or_create_today_row()

    # Start scheduler
    asyncio.create_task(scheduler_loop(app))


# =======================
# MAIN
# =======================
def main():
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN missing in .env")

    application = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .concurrent_updates(True)
        .build()
    )

    # Basic commands
    application.add_handler(CommandHandler("start", start_cmd))
    application.add_handler(CommandHandler("help", start_cmd))
    application.add_handler(CommandHandler("id", id_cmd))
    application.add_handler(CommandHandler("today", today_cmd))
    application.add_handler(CommandHandler("test", test_cmd))

    # Auto completion (buttons)
    application.add_handler(CallbackQueryHandler(done_callback, pattern=r"^done\|"))

    # /log conversation (menu)
    log_conv = ConversationHandler(
        entry_points=[CommandHandler("log", log_entry)],
        states={
            LOG_CAT: [
                CallbackQueryHandler(log_category_cb, pattern=r"^logcat\|"),
                CallbackQueryHandler(log_cancel_cb, pattern=r"^logcancel$"),
            ],
            LOG_FIELD: [
                CallbackQueryHandler(log_field_cb, pattern=r"^logfield\|"),
                CallbackQueryHandler(log_yn_cb, pattern=r"^logyn\|"),
                CallbackQueryHandler(log_back_cb, pattern=r"^logback$"),
                CallbackQueryHandler(log_cancel_cb, pattern=r"^logcancel$"),
            ],
            LOG_VALUE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, log_value_msg),
                CommandHandler("skip", log_skip),
                CommandHandler("cancel", log_cancel_cmd),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", log_cancel_cmd),
            CallbackQueryHandler(log_cancel_cb, pattern=r"^logcancel$"),
        ],
        allow_reentry=True,
    )
    application.add_handler(log_conv)

    print("Bot started. Press Ctrl+C to stop.")
    application.run_polling()


if __name__ == "__main__":
    main()
