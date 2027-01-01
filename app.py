import streamlit as st
import pandas as pd
from datetime import date, datetime
import gspread
import json
import tempfile
import os
import time
import datetime
from io import BytesIO
import numpy as np # Added globally for maximum speed
import calendar as _calendar

# ==========================================
# MASTER DATA ENGINE (Optimized for Speed & Multiple Users)
# ==========================================
# Memory fix: bounded cache (max_entries only, no ttl: manual Sync refresh, per staff workflow) so stale copies are evicted
# instead of accumulating forever on Streamlit Community Cloud (~1 GB limit).
# Only the two source frames are cached; the combined frame is built on
# demand below so the cache does not hold a third, duplicated copy.
# Load-failure reporting: a failed Sheet fetch must never look like
# "no records". Cached loaders return (data, error); callers report the
# error once per rerun via this helper. Genuinely empty tabs get a
# separate "loaded but empty" info message in load_module_data().
_LOAD_ERRORS_SHOWN = set()

def _report_load_error(key, label, error):
    if error and key not in _LOAD_ERRORS_SHOWN:
        _LOAD_ERRORS_SHOWN.add(key)
        st.warning(
            f"⚠️ Could not load {label} from Google Sheets — showing empty "
            f"data below. This does NOT mean there are no records. "
            f"Press 🔄 Sync to retry. Detail: {error}"
        )

@st.cache_data(max_entries=1)
def _get_daily_logs_cached():
    """Fetches daily screenings ONCE and shares it with Modules 1, 3, and 12."""
    try:
        aw = pd.DataFrame(spreadsheet.worksheet("daily_screenings_aw").get_all_records())
        sch = pd.DataFrame(spreadsheet.worksheet("daily_screenings_schools").get_all_records())

        if not aw.empty: aw['Location_Type'] = 'Anganwadi'
        if not sch.empty: sch['Location_Type'] = 'School'

        return aw, sch, None
    except Exception as e:
        return pd.DataFrame(), pd.DataFrame(), str(e)

def get_daily_logs():
    aw, sch, load_error = _get_daily_logs_cached()
    _report_load_error("daily_logs", "daily screening logs", load_error)
    for _label, _df in (("daily_screenings_aw", aw), ("daily_screenings_schools", sch)):
        if not _df.empty and not any("date" in str(c).lower() for c in _df.columns):
            _report_load_error(
                f"schema:{_label}", f"tab '{_label}' (no DATE column found)",
                "header check failed",
            )
    if aw.empty and sch.empty:
        return aw, sch, pd.DataFrame()
    return aw, sch, pd.concat([aw, sch], ignore_index=True)

# Existing callers use get_daily_logs.clear() after saving records.
get_daily_logs.clear = _get_daily_logs_cached.clear

@st.cache_data(max_entries=1)
def _get_cmtc_referral_cached():
    try:
        return pd.DataFrame(spreadsheet.worksheet("cmtc_referral").get_all_records()), None
    except Exception as e:
        return pd.DataFrame(), str(e)

def get_cmtc_referral_df():
    """Cached CMTC referral table (was re-fetched uncached on every rerun)."""
    df, load_error = _get_cmtc_referral_cached()
    _report_load_error("cmtc_referral", "CMTC referral table", load_error)
    return df

get_cmtc_referral_df.clear = _get_cmtc_referral_cached.clear

# ==========================================
# STATE REVIEW DASHBOARD ENGINE (Module 1)
# Pure helpers: no Sheet writes, no TTL. Old free-text disease names
# are cleaned HERE for analysis only; Sheet data is never modified.
# ==========================================
import re as _re

def _sr_norm_text(val):
    """Lowercase, strip punctuation/extra spaces for matching keys."""
    s = str(val or "").strip().lower()
    if s in ("nan", "none", "nat", "<na>"):
        return ""
    s = _re.sub(r"[^a-z0-9]+", " ", s)
    return _re.sub(r"\s+", " ", s).strip()

def _sr_normalize_team(val):
    s = str(val or "").strip().upper()
    m = _re.search(r"(1240315|1240309)", s)
    if m:
        return "TEAM-" + m.group(1)
    return s if s and s not in ("NAN", "NONE") else "UNASSIGNED"

def _sr_parse_dates(series):
    """Parse mixed ISO / DD-MM-YYYY / DD/MM/YYYY dates. NaT if invalid."""
    s = series.astype(str).str.strip()
    s = s.replace({"": None, "nan": None, "None": None, "NaT": None})
    try:
        return pd.to_datetime(s, errors="coerce", dayfirst=True, format="mixed")
    except (TypeError, ValueError):
        return pd.to_datetime(s, errors="coerce", dayfirst=True)

def _sr_child_key(name, dob, institution):
    """Unique-child key: normalized name + DOB + institution."""
    dob_s = str(dob or "").strip()
    parsed = _sr_parse_dates(pd.Series([dob_s])).iloc[0]
    dob_key = parsed.strftime("%Y-%m-%d") if pd.notna(parsed) else _sr_norm_text(dob_s)
    return "|".join([_sr_norm_text(name), dob_key, _sr_norm_text(institution)])

# Canonical condition -> category. Keys are _sr_norm_text() forms of
# old free-text variants staff typed before the strict 4D dropdown.
_SR_DISEASE_ALIASES = {
    "dc": "[Disease] Dental Conditions / Dental Caries",
    "dental caries": "[Disease] Dental Conditions / Dental Caries",
    "dental": "[Disease] Dental Conditions / Dental Caries",
    "dental conditions dental caries": "[Disease] Dental Conditions / Dental Caries",
    "disease dental conditions dental caries": "[Disease] Dental Conditions / Dental Caries",
    "skin": "[Disease] Skin Conditions",
    "skin disease": "[Disease] Skin Conditions",
    "skin infection": "[Disease] Skin Conditions",
    "skin conditions": "[Disease] Skin Conditions",
    "disease skin conditions": "[Disease] Skin Conditions",
    "acne": "[Disease] Skin Conditions",
    "krimi": "[Delay] Worms",
    "worms": "[Delay] Worms",
    "worm": "[Delay] Worms",
    "delay worms": "[Delay] Worms",
    "re": "[Delay] Refractive error",
    "refractive error": "[Delay] Refractive error",
    "delay refractive error": "[Delay] Refractive error",
    "mild anemia": "[Deficiency] Mild Anemia",
    "moderate anemia": "[Deficiency] Moderate Anemia",
    "severe anemia": "[Deficiency] Severe Anemia",
    "anemia": "[Deficiency] Anemia (grade not recorded)",
    "sam": "[Deficiency] Severe Acute Malnutrition (SAM)",
    "severe acute malnutrition sam": "[Deficiency] Severe Acute Malnutrition (SAM)",
    "deficiency severe acute malnutrition sam": "[Deficiency] Severe Acute Malnutrition (SAM)",
    "mam": "[Deficiency] Moderate Acute Malnutrition (MAM)",
    "moderate acute malnutrition mam": "[Deficiency] Moderate Acute Malnutrition (MAM)",
    "speech delay": "[Delay] Language Delay",
    "language delay": "[Delay] Language Delay",
    "delay language delay": "[Delay] Language Delay",
    "vision impairment": "[Delay] Vision Impairment",
    "vision impairment blindness": "[Delay] Vision Impairment",
    "delay vision impairment": "[Delay] Vision Impairment",
    "chd": "[Defect] Congenital Heart Disease",
    "congenital heart disease": "[Defect] Congenital Heart Disease",
    "defect congenital heart disease": "[Defect] Congenital Heart Disease",
    "cleft lip": "[Defect] Cleft Lip & Palate / Cleft Palate alone",
    "cleft palate": "[Defect] Cleft Lip & Palate / Cleft Palate alone",
    "cleft lip palate cleft palate alone": "[Defect] Cleft Lip & Palate / Cleft Palate alone",
    "defect cleft lip palate cleft palate alone": "[Defect] Cleft Lip & Palate / Cleft Palate alone",
    "club foot": "[Defect] Club Foot",
    "defect club foot": "[Defect] Club Foot",
    "down syndrome": "[Defect] Down's Syndrome",
    "downs syndrome": "[Defect] Down's Syndrome",
    "defect down s syndrome": "[Defect] Down's Syndrome",
    "congenital cataract": "[Defect] Congenital Cataract",
    "defect congenital cataract": "[Defect] Congenital Cataract",
    "neural tube defect": "[Defect] Neural Tube Defect",
    "defect neural tube defect": "[Defect] Neural Tube Defect",
    "congenital deafness": "[Defect] Congenital Deafness",
    "congenital blindness": "[Defect] Congenital Blindness",
    "hydrocephalus": "[Defect] Hydrocephalus",
    "squint": "[Disease] Squint eyes",
    "squint eyes": "[Disease] Squint eyes",
    "disease squint eyes": "[Disease] Squint eyes",
    "obesity": "[Deficiency] Obesity",
    "deficiency obesity": "[Deficiency] Obesity",
    "tobacco": "[Other] Substance Abuse",
    "tobacco addiction": "[Other] Substance Abuse",
    "other substance abuse": "[Other] Substance Abuse",
    "painful mensis": "[Other] Pain during menstruation",
    "painful menses": "[Other] Pain during menstruation",
    "pain during menstruation": "[Other] Pain during menstruation",
    "dysmenorrhea": "[Other] Pain during menstruation",
    "other pain during menstruation": "[Other] Pain during menstruation",
    "irregular menstruation": "[Other] Irregular menstruation",
    "irregular periods": "[Other] Irregular menstruation",
    "other irregular menstruation": "[Other] Irregular menstruation",
    "amenorrhoea": "[Other] Amenorrhoea",
    "amenorrhea": "[Other] Amenorrhoea",
    "delay in menstruation": "[Other] Delay in menstruation",
    "other delay in menstruation": "[Other] Delay in menstruation",
    "convulsive disorders": "[Disease] Convulsive Disorders",
    "disease convulsive disorders": "[Disease] Convulsive Disorders",
    "reactive airways disease": "[Disease] Reactive Airways Disease",
    "disease reactive airways disease": "[Disease] Reactive Airways Disease",
    "thalessemia": "[Deficiency] Thalassemia",
    "thalassemia": "[Deficiency] Thalassemia",
    "deficiency thalessemia": "[Deficiency] Thalassemia",
    "stunting": "[Deficiency] Stunting",
    "deficiency stunting": "[Deficiency] Stunting",
    "goiter": "[Deficiency] Goiter",
    "goitre": "[Deficiency] Goiter",
    "sickle cell anemia": "[Deficiency] Sickle Cell Anemia",
    "vitamin a deficiency bitot spots": "[Deficiency] Vitamin A Deficiency (Bitot Spots)",
    "vitamin d deficiency rickets": "[Deficiency] Vitamin D Deficiency (Rickets)",
    "rickets": "[Deficiency] Vitamin D Deficiency (Rickets)",
    "otitis media": "[Disease] Otitis Media",
    "disease otitis media": "[Disease] Otitis Media",
    "inguinal hernia": "[Disease] Inguinal hernia",
    "umbilical hernia": "[Disease] Umbilical hernia",
    "neuro motor impairment": "[Delay] Neuro-motor Impairment",
    "delay neuro motor impairment": "[Delay] Neuro-motor Impairment",
    "motor delay": "[Delay] Motor Delay",
    "cognitive delay": "[Delay] Cognitive Delay",
    "hearing impairment": "[Delay] Hearing Impairment",
    "cerebral palsy": "[Delay] Cerebral Palsy",
    "delay cerebral palsy": "[Delay] Cerebral Palsy",
}
_SR_NONE_TOKENS = {"", "0", "none", "nan", "normal", "no", "na", "null", "false", "healthy", "-"}

def _sr_category_of(condition):
    m = _re.match(r"\[(Defect|Deficiency|Disease|Delay|Other)\]", str(condition))
    return m.group(1) if m else "Other"

def _sr_normalize_disease_token(token):
    """One token -> canonical condition, None for no-disease, or
    '[Other] Unmapped: <original>' so nothing is silently dropped."""
    raw = str(token or "").strip()
    # Strip emoji / symbols staff or the app added (anemia grade dots).
    cleaned = _re.sub(r"[^\w\s\-\(\)\&\?/]", " ", raw, flags=_re.UNICODE)
    key = _sr_norm_text(cleaned.replace("?", " "))
    if key in _SR_NONE_TOKENS or key.startswith("normal child") or key in ("none10", "non"):
        return None
    if key in _SR_DISEASE_ALIASES:
        return _SR_DISEASE_ALIASES[key]
    # Already-canonical dropdown value, e.g. [Disease] Skin Conditions.
    # Clean the inner name too ([Disease] Nephrotic sundrome, trailing
    # spaces, CEREBRAL PALSY) via alias/keyword before keeping it as-is.
    m = _re.match(r"\[(Defect|Deficiency|Disease|Delay|Other)\]\s*(.+)", raw)
    if m:
        inner_key = _sr_norm_text(m.group(2))
        if inner_key in _SR_DISEASE_ALIASES:
            return _SR_DISEASE_ALIASES[inner_key]
        kw = _sr_keyword_conditions(inner_key)
        if kw:
            return kw[0]
        return f"[{m.group(1)}] {m.group(2).strip()}"
    kw = _sr_keyword_conditions(key)
    if kw:
        return kw[0]
    return f"[Other] Unmapped: {raw}"

def _sr_split_diseases(value):
    """Split combined entries and normalize each condition.

    Separators: + , ; / and the word 'and'. Protected phrases that contain
    a slash are kept whole: 'Cleft Lip & Palate / Cleft Palate alone',
    'Kidney stones/ disease', and history prefixes H/O, H/0.
    'DC/skin boil' -> dental + skin; '0 + Moderate Anemia' -> anemia.
    A token matching several keyword rules yields each condition once.
    """
    if value is None:
        return []
    text = str(value)
    protected = {
        "cleft lip & palate / cleft palate alone": "CLEFTLIPPALATE",
        "kidney stones/ disease": "KIDNEYSTONESDISEASE",
        "kidney stones / disease": "KIDNEYSTONESDISEASE",
    }
    low = text.lower()
    for phrase, placeholder in protected.items():
        if phrase in low:
            text = _re.sub(_re.escape(phrase), placeholder, text, flags=_re.I)
            low = text.lower()
    text = _re.sub(r"\bh\s*/\s*[o0]\b", "history", text, flags=_re.I)
    parts = _re.split(r"[+,;/]|\band\b", text, flags=_re.I)
    out = []
    for part in parts:
        part = part.replace("CLEFTLIPPALATE", "Cleft Lip & Palate / Cleft Palate alone")
        part = part.replace("KIDNEYSTONESDISEASE", "Kidney stones/ disease")
        if not part.strip():
            continue
        key = _sr_norm_text(part.replace("?", " "))
        if key in _SR_NONE_TOKENS or key.startswith("normal child"):
            continue
        # Exact alias / canonical first (single condition).
        cond = _sr_normalize_disease_token(part)
        if cond and not cond.startswith("[Other] Unmapped:"):
            # Still scan for a second distinct condition in the same
            # token, e.g. "CHD and convulsion" already split, but
            # "DC KRIMI" / "skin white patch" style combos remain.
            conds = [cond]
            for extra in _sr_keyword_conditions(key):
                if extra not in conds:
                    conds.append(extra)
            # Keyword scan can over-fire on canonical names (e.g. Skin
            # Conditions + boil); keep extras only for short free-text.
            if part.strip().startswith("["):
                conds = [cond]
        else:
            conds = _sr_keyword_conditions(key) or ([cond] if cond else [])
        for c in _sr_suppress_generic(conds):
            if c and c not in out:
                out.append(c)
    return out

def _sr_coverage_stats(target, screened):
    """Coverage for one team/location without hiding excess.

    Screened can exceed the current roster target (AW live: 6,180 screened
    vs 4,765 target). Raw % is kept for transparency, display coverage is
    capped at 100%, pending never goes below 0, and the surplus is shown
    separately as excess beyond roster instead of offsetting pending
    children in another location/team.
    """
    target = int(target or 0)
    screened = int(screened or 0)
    excess = max(screened - target, 0)
    pending = max(target - screened, 0)
    raw_pct = round(screened / target * 100, 1) if target else 0.0
    capped_pct = round(min(screened, target) / target * 100, 1) if target else 0.0
    return {"target": target, "screened": screened, "pending": pending,
            "excess": excess, "raw_pct": raw_pct, "capped_pct": capped_pct,
            "capped_screened": min(screened, target)}

# Second-pass keyword rules for old free-text variants. Ordered specific
# first; a token can yield several conditions (e.g. "CHD and convulsion").
_SR_KEYWORD_RULES = [
    (r"rheumatic heart", "[Disease] Rheumatic Heart Disease"),
    (r"down( s)? syndrom", "[Defect] Down's Syndrome"),
    (r"cleft|operated c ?lip|cl operated", "[Defect] Cleft Lip & Palate / Cleft Palate alone"),
    (r"club ?foot", "[Defect] Club Foot"),
    (r"hydrocephalus", "[Defect] Hydrocephalus"),
    (r"neural tube", "[Defect] Neural Tube Defect"),
    (r"retinopathy of prematurity|\brop\b", "[Defect] Retinopathy of Prematurity"),
    (r"congenital cataract|cataract", "[Defect] Congenital Cataract"),
    (r"congenital deaf|deaf and dumb|deafness", "[Defect] Congenital Deafness"),
    (r"congenital blind|blindness", "[Defect] Congenital Blindness"),
    (r"chd|congenital heart|cardiac|\bvsd\b|murm[eu]r|heart disease", "[Defect] Congenital Heart Disease"),
    (r"juvenile diabet|diabetes|insulin inj", "[Defect] Juvenile Diabetes"),
    (r"thal[ae]ss?emia|thal[ae]semia|thalesemia", "[Deficiency] Thalassemia"),
    (r"sickle", "[Deficiency] Sickle Cell Anemia"),
    (r"g6pd", "[Deficiency] G6PD"),
    (r"thyroid lump|goit[er]e?", "[Deficiency] Goiter"),
    (r"hypothyroid|thyroid", "[Deficiency] Hypothyroidism"),
    (r"severe anemia|severe anaemia", "[Deficiency] Severe Anemia"),
    (r"moderate anemia|moderate anaemia", "[Deficiency] Moderate Anemia"),
    (r"mild anemia|mild anaemia", "[Deficiency] Mild Anemia"),
    (r"anemia|anaemia|low hb|low hemoglobin|low haemoglobin|hb [0-9]|pall?or", "[Deficiency] Anemia (grade not recorded)"),
    (r"\bsam\b|severe acute malnutrition|severe underweight|\bsuw\b", "[Deficiency] Severe Acute Malnutrition (SAM)"),
    (r"\bmam\b|moderate acute malnutrition|moderate underweight|\bmuw\b", "[Deficiency] Moderate Acute Malnutrition (MAM)"),
    (r"stunting|short height|short stature", "[Deficiency] Stunting"),
    (r"obes|overweight", "[Deficiency] Obesity"),
    (r"underweight|low weight", "[Deficiency] Underweight"),
    (r"vitamin a|bitot", "[Deficiency] Vitamin A Deficiency (Bitot Spots)"),
    (r"vitamin d|rickets", "[Deficiency] Vitamin D Deficiency (Rickets)"),
    (r"dental|caries|premolar|\bdc\b", "[Disease] Dental Conditions / Dental Caries"),
    (r"skin|scabies|fungal|fungle|leucoderma|white patch|white disco|dadar|urticaria|acne|skin boil|boils?|rash|itching", "[Disease] Skin Conditions"),
    (r"worms?|krimi|kurmi|kirmi|krumi", "[Delay] Worms"),
    (r"refractive|\bre\b", "[Delay] Refractive error"),
    (r"squint", "[Disease] Squint eyes"),
    (r"ptosis", "[Disease] Ptosis"),
    (r"otitis", "[Disease] Otitis Media"),
    (r"convuls|epilep|seizure", "[Disease] Convulsive Disorders"),
    (r"cerebral ?palsy", "[Delay] Cerebral Palsy"),
    (r"\bgdd\b|developmental delay|development delay|global developmental|delayed development", "[Delay] Developmental Delay"),
    (r"intellectual|low iq|mental delay|mentally disable", "[Delay] Intellectual disability"),
    (r"learning delay|learning disorder", "[Delay] Learning Disorder"),
    (r"speech|language|lisp|stammer|stutter", "[Delay] Language Delay"),
    (r"neuro ?motor", "[Delay] Neuro-motor Impairment"),
    (r"motor delay|walking delay|locomotor|flat foot|hand deformity|foot deformity|deformity", "[Delay] Locomotor Impairment"),
    (r"vision impair|low vision", "[Delay] Vision Impairment"),
    (r"hearing|deaf", "[Delay] Hearing Impairment"),
    (r"autism|behavior|behaviour", "[Delay] Behavior Disorder (Autism)"),
    (r"adhd|hyperactive", "[Delay] Attention Deficit Hyperactivity Disorder (ADHD)"),
    (r"nephrotic", "[Disease] Nephrotic syndrome"),
    (r"kidney stone|renal stone|kidney disease|kidney inflam", "[Disease] Kidney stones/ disease"),
    (r"inguinal hernia", "[Disease] Inguinal hernia"),
    (r"umbilical hernia|raised umbilicus", "[Disease] Umbilical hernia"),
    (r"hernia", "[Disease] Hernia"),
    (r"appendix|appendic", "[Disease] APPENDIX"),
    (r"jaundice", "[Disease] Jaundice"),
    (r"tonsil", "[Disease] Tonsilitis"),
    (r"reactive airway|asthma|\brad\b", "[Disease] Reactive Airways Disease"),
    (r"pneumonia", "[Disease] Pneumonia"),
    (r"cancer", "[Disease] Cancer"),
    (r"polydactyly|extra finger", "[Disease] polydactyly"),
    (r"nasal polyp", "[Disease] NASAL POLYPS"),
    (r"deviated nasal|nasal septum", "[Disease] Deviated nasal septum"),
    (r"pterygium", "[Disease] Pterygium"),
    (r"\blbw\b|low birth|premature", "[Disease] LBW"),
    (r"gall ?bladder", "[Other] Gall bladder stones"),
    (r"tobacco|tobbaco|tabacco|tobeko|chopati|substance|addiction|vyasan", "[Other] Substance Abuse"),
    (r"dysmenorr|painful?l? mens|painful menses|menstrual pain", "[Other] Pain during menstruation"),
    (r"oligomen", "[Other] Irregular menstruation"),
    (r"amenorr|ammen|amenh|amenn", "[Other] Amenorrhoea"),
    (r"irregular mens|irregular period|pcod", "[Other] Irregular menstruation"),
    (r"delay in menstruation|delayed menstruation|delayed mens", "[Other] Delay in menstruation"),
    (r"menstruation|mensis|menses|menstrual", "[Other] Menstrual problem"),
    (r"fever|cold|cough|diarrh", "[Other] Fever / cold / cough"),
    (r"head ?ache|headche", "[Other] Headache"),
    (r"abdominal pain|abd pain|stomach ?ache|stomachache|stomache|stimache|stomachs", "[Other] Abdominal pain"),
    (r"mouth ulcer", "[Other] Mouth ulcer"),
    (r"eye allergy|eyes allergy|watering eye|eye watering|eye redness|eye swelling|eye problem|eye pblm", "[Other] Eye allergy / watering"),
]

def _sr_suppress_generic(conds):
    out = list(conds)
    # Suppress generic buckets when a specific one already matched.
    _suppress = [
        ("[Deficiency] Anemia (grade not recorded)",
         ("[Deficiency] Mild Anemia", "[Deficiency] Moderate Anemia",
          "[Deficiency] Severe Anemia")),
        ("[Other] Menstrual problem",
         ("[Other] Pain during menstruation", "[Other] Irregular menstruation",
          "[Other] Amenorrhoea", "[Other] Delay in menstruation")),
        ("[Disease] Hernia",
         ("[Disease] Inguinal hernia", "[Disease] Umbilical hernia")),
        ("[Delay] Hearing Impairment", ("[Defect] Congenital Deafness",)),
        ("[Delay] Vision Impairment", ("[Defect] Congenital Blindness",)),
    ]
    for generic, specifics in _suppress:
        if generic in out and any(c in out for c in specifics):
            out.remove(generic)
    return out

def _sr_keyword_conditions(key):
    """All canonical conditions keyword-matched in a normalized key."""
    # MUAC-only entries: <11.5 SAM, 11.5-12.4 MAM (standard cutoffs).
    m = _re.search(r"muac\s*(\d+(?:\.\d+)?)", key)
    out = []
    if m:
        try:
            v = float(m.group(1))
            out.append("[Deficiency] Severe Acute Malnutrition (SAM)" if v < 11.5
                       else "[Deficiency] Moderate Acute Malnutrition (MAM)")
        except ValueError:
            pass
    for pattern, condition in _SR_KEYWORD_RULES:
        if condition in out:
            continue
        if _re.search(pattern, key):
            # Avoid double-counting SAM/MAM already set from MUAC value.
            if out and "Acute Malnutrition" in condition and any(
                    "Acute Malnutrition" in c for c in out):
                continue
            out.append(condition)
    return _sr_suppress_generic(out)


_SR_MAJOR_DEFECT_KEYWORDS = (
    "cleft", "club foot", "congenital heart", "neural tube",
    "congenital cataract", "down", "hydrocephalus",
    "congenital deafness", "congenital blindness",
    "developmental dysplasia", "retinopathy of prematurity",
)

def _sr_is_major_defect(condition):
    c = str(condition).lower()
    return _sr_category_of(condition) == "Defect" and any(
        k in c for k in _SR_MAJOR_DEFECT_KEYWORDS)

@st.cache_data(max_entries=1)
def _get_cmtc_admissions_cached():
    try:
        return pd.DataFrame(spreadsheet.worksheet("cmtc_admissions").get_all_records()), None
    except Exception as e:
        return pd.DataFrame(), str(e)

def get_cmtc_admissions_df():
    """CMTC admissions, loaded only when Module 1 dashboard asks.
    Bounded cache, no TTL; cleared by manual Sync on Module 1."""
    df, load_error = _get_cmtc_admissions_cached()
    _report_load_error("cmtc_admissions", "CMTC admissions table", load_error)
    return df

get_cmtc_admissions_df.clear = _get_cmtc_admissions_cached.clear


def get_age(dob_str):
    try:
        birth = pd.to_datetime(dob_str, dayfirst=True)
        today = datetime.date.today()
        age_years = today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))
        
        if age_years < 1:
            months = (today.year - birth.year) * 12 + today.month - birth.month
            return f"{months} Months"
        return f"{age_years} Years"
    except:
        return "N/A"

# ==========================================
# UI DESIGN STUDIO & SECURITY
# ==========================================
def render_header(title, subtitle, icon, bg_color):
    """Creates a beautiful, colorful graphic banner for each module."""
    st.markdown(f"""
    <div style="background: linear-gradient(135deg, {bg_color} 0%, #2b323c 100%); 
                padding: 25px; 
                border-radius: 15px; 
                box-shadow: 0 4px 6px rgba(0,0,0,0.1); 
                margin-bottom: 25px;
                border-left: 8px solid white;">
        <h1 style="color: white; margin: 0; font-size: 32px;">
            <span style="font-size: 40px; margin-right: 15px;">{icon}</span>{title}
        </h1>
        <p style="color: #e2e8f0; font-size: 18px; margin-top: 8px; margin-bottom: 0;">{subtitle}</p>
    </div>
    """, unsafe_allow_html=True)

# Login gate is defined after the Sheet connection below
# (auth_gate), because per-user login reads the app_users tab.

# ==========================================
# GLOBAL PDF ENGINE: OFFICIAL RBSK FORMAT
# ==========================================
def generate_refer_card(data):
    # Imported here, not at module top, so reportlab is only loaded when a
    # referral card is actually generated (saves memory for every session).
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    buffer = BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    
    # 🚀 REGISTER THE GUJARATI FONT
    # Ensure 'NotoSansGujarati-Regular.ttf' is uploaded to your Streamlit folder
    try:
        pdfmetrics.registerFont(TTFont('Gujarati', 'NotoSansGujarati-Regular.ttf'))
        font_guj = 'Gujarati'
    except:
        # Fallback to English if the font file is missing
        font_guj = 'Helvetica'
        st.warning("⚠️ Gujarati font file not found! Falling back to English.")

    # --- HEADER SECTION ---
    c.setStrokeColor(colors.black)
    c.setLineWidth(2)
    c.rect(20, 20, width - 40, height - 40, stroke=1, fill=0) # Outer Border
    
    c.setFont(font_guj, 14)
    c.drawCentredString(width / 2.0, height - 50, "શાળા આરોગ્ય - રાષ્ટ્રીય બાળ સ્વાસ્થ્ય કાર્યક્રમ RBSK")
    c.setFont(font_guj, 16)
    c.drawCentredString(width / 2.0, height - 75, "સંદર્ભ કાર્ડ")
    c.line(20, height - 90, width - 20, height - 90)

    # --- SECTION 1: બાળકની વિગત (Child Demographics) ---
    c.setFont(font_guj, 12)
    c.setFillColor(colors.HexColor("#1e3a8a")) # Dark Blue for Section Headers
    c.drawString(30, height - 110, "બાળકની વિગત :")
    c.setFillColor(colors.black)
    
    c.setFont(font_guj, 11)
    y = height - 135
    
    # Left Column
    c.drawString(30, y, f"બાળકનું પુરું નામ : {data.get('Name', '')}")
    c.drawString(30, y - 25, f"બાળકની જન્મ તારીખ : {data.get('DOB', '')}")
    c.drawString(30, y - 50, f"પિતાનું નામ : {data.get('Parent_Name', '')}")
    c.drawString(30, y - 75, f"માતાનું નામ : {data.get('Mother', '')}")
    c.drawString(30, y - 100, f"ગામ/શહેર : {data.get('Village', '')}")
    
    # Right Column
    c.drawString(350, y, f"સ્ત્રી/પુરૂષ : {data.get('Gender', '')}")
    c.drawString(350, y - 25, f"ઉંમર : {data.get('Age', '')}")
    c.drawString(350, y - 50, f"મોબાઈલ નં. : {data.get('Contact_Num', '')}")
    c.drawString(350, y - 100, "તાલુકો : VISAVADAR")
    
    c.line(20, y - 115, width - 20, y - 115)

    # --- SECTION 2: શાળા/આંગણવાડી (Institution details) ---
    y = y - 135
    c.setFillColor(colors.HexColor("#1e3a8a"))
    c.drawString(30, y, "શાળા / આંગણવાડી ની વિગત :")
    c.setFillColor(colors.black)
    
    c.drawString(30, y - 25, f"શાળા/આંગણવાડીનું નામ : {data.get('Institution', '')}")
    c.drawString(30, y - 50, f"સ્થિતિ : {data.get('School_Status', '')}")
    
    c.line(20, y - 65, width - 20, y - 65)

    # --- SECTION 3: પ્રાથમિક તપાસણી (Screening Details) ---
    y = y - 85
    c.setFillColor(colors.HexColor("#b91c1c")) # Red for Clinical Header
    c.drawString(30, y, "પ્રાથમિક તપાસણીની વિગત (4D) :")
    c.setFillColor(colors.black)
    
    c.drawString(30, y - 25, f"તપાસણી તારીખ : {data.get('Date', '')}")
    c.drawString(30, y - 50, f"4D કન્ડીશન / બીમારી : {data.get('Clinical_Findings', '')}")
    c.drawString(30, y - 75, f"આપવામાં આવેલ પ્રાથમિક સારવાર : {data.get('Treatment_Given', '')}")
    c.drawString(30, y - 100, f"રીફર કરેલ સંસ્થા (Hospital) : {data.get('Referred_To', '')}")

    # --- STAMP & SIGNATURE ---
    stamp_y = y - 180
    stamp_x = 120
    
    # Seal Circle
    c.setStrokeColor(colors.blue)
    c.circle(stamp_x, stamp_y, 40, stroke=1, fill=0)
    c.setFont(font_guj, 9)
    c.drawCentredString(stamp_x, stamp_y, "RBSK SEAL")
    
    # Official Signature Image
    sign_path = "sign.jpg"
    if os.path.exists(sign_path):
        c.drawImage(sign_path, 360, stamp_y - 10, width=90, height=60, preserveAspectRatio=True, mask='auto')
        
    c.setStrokeColor(colors.black)
    c.line(340, stamp_y - 15, 520, stamp_y - 15)
    
    c.setFont(font_guj, 11)
    c.drawString(340, stamp_y - 30, f"મેડિકલ ઓફિસર : {data.get('MO_Name', '')}")
    c.drawString(340, stamp_y - 45, "મોબાઈલ હેલ્થ ટીમ (MHT-1)")

    c.save()
    buffer.seek(0)
    return buffer.getvalue()

# ==========================================
# DATABASE CONNECTION (Zero-Lag Optimized)
# ==========================================
@st.cache_resource(ttl=1800, max_entries=1)
def get_spreadsheet():
    creds_dict = json.loads(st.secrets["gcp_service_account"])
    client = gspread.service_account_from_dict(creds_dict)
    sheet_url = "https://docs.google.com/spreadsheets/d/1i5wAkI7k98E80qhHRe6xQOhF4Qj9Z0DH8wjPsQ7gRZc/edit?gid=2111634358#gid=2111634358"
    return client.open_by_url(sheet_url)

def sheet_write_with_retry(write_fn, description="sheet write"):
    """Run a Google Sheets write, retrying only quota (429) rejections.

    A 429 means Google rejected the request before processing it, so
    retrying cannot duplicate an append. Other errors (and the final
    429 after backoff) are re-raised for the caller's existing error
    handling. Backoff: 2s, 5s, 10s.
    """
    delays = [2, 5, 10]
    for attempt in range(len(delays) + 1):
        try:
            return write_fn()
        except Exception as e:
            msg = str(e)
            is_quota = ("429" in msg or "RESOURCE_EXHAUSTED" in msg
                        or "Quota exceeded" in msg)
            if not is_quota or attempt == len(delays):
                raise
            st.warning(
                f"🚦 Google quota limit hit during {description}; "
                f"retrying in {delays[attempt]}s (attempt {attempt + 2} of {len(delays) + 1})..."
            )
            time.sleep(delays[attempt])

# ==========================================
# LOGIN FOUNDATION v1 (per-user username + PIN)
# Users live in the "app_users" tab of the master Sheet; audit rows go
# to "app_audit_log". PINs are stored ONLY as salted PBKDF2 hashes.
# No TTL is added anywhere: sessions end only on Logout / browser close,
# never mid-entry. Legacy shared passwords remain as emergency fallback
# during rollout (set secret legacy_login_enabled = "false" to disable).
# ==========================================
import hashlib as _hashlib
import hmac as _hmac
import base64 as _base64
import secrets as _secrets
import uuid as _uuid

AUTH_USERS_TAB = "app_users"
AUTH_AUDIT_TAB = "app_audit_log"
AUTH_USER_FIELDS = [
    "username", "full_name", "role", "preset", "team", "pin_hash",
    "must_change_pin", "active", "failed_attempts", "locked_until",
    "last_login_at", "created_at", "updated_at",
]
AUTH_AUDIT_FIELDS = [
    "timestamp_ist", "username", "full_name", "role", "preset", "team",
    "session_id", "event", "module", "details",
]
AUTH_ACTIVITY_MODULE = "18. User Activity (Admin)"
AUTH_ALL_MODULES = [
    "1. Daily Tour Plan",
    "2. Child Screening",
    "3. 4D Defect Registry",
    "4. Visual Analysis",
    "5. HBNC Newborn Visit",
    "6. Success Story Builder",
    "7. Anemia Tracker",
    "8. School Directory",
    "9. Anganwadi Directory",
    "10. Staff Directory",
    "11. Annual FY Planner",
    "12. Automated State Report",
    "13. Offline Batch Sync",
    "14. TECHO Automation Control Centre",
    "15. Clinical Follow-up & IFA Command Centre",
    "16. CMTC Ward & Recovery Centre",
    "17. Facility Assessment & NQAS Readiness",
]
# Preset -> modules the preset may OPEN. Write/delete/export controls
# inside modules are enforced module-by-module in phase 2; v1 blocks
# module access + team switching and audits login/module use.
AUTH_PRESET_MODULES = {
    "Super Admin": AUTH_ALL_MODULES + [AUTH_ACTIVITY_MODULE],
    "MO": [
        "1. Daily Tour Plan", "2. Child Screening",
        "3. 4D Defect Registry", "4. Visual Analysis",
        "5. HBNC Newborn Visit", "7. Anemia Tracker",
        "8. School Directory", "9. Anganwadi Directory",
        "11. Annual FY Planner",
        "15. Clinical Follow-up & IFA Command Centre",
        "16. CMTC Ward & Recovery Centre",
    ],
    "ANM": [
        "1. Daily Tour Plan", "2. Child Screening",
        "5. HBNC Newborn Visit", "7. Anemia Tracker",
        "9. Anganwadi Directory",
        "15. Clinical Follow-up & IFA Command Centre",
    ],
    "Pharmacist": [
        "1. Daily Tour Plan", "2. Child Screening",
        "7. Anemia Tracker", "8. School Directory",
        "9. Anganwadi Directory", "15. Clinical Follow-up & IFA Command Centre",
    ],
    "CMTC": ["16. CMTC Ward & Recovery Centre"],
    "THO": [
        "1. Daily Tour Plan", "3. 4D Defect Registry",
        "4. Visual Analysis", "7. Anemia Tracker",
        "8. School Directory", "9. Anganwadi Directory",
        "10. Staff Directory", "12. Automated State Report",
        "16. CMTC Ward & Recovery Centre",
    ],
    "Viewer": [
        "1. Daily Tour Plan", "3. 4D Defect Registry",
        "4. Visual Analysis", "7. Anemia Tracker",
        "8. School Directory", "9. Anganwadi Directory",
        "10. Staff Directory",
    ],
}
# Seed roster (no PINs here; temporary PINs are entered by Nihar at
# setup time in the Admin Activity page / seed script, never in code).
AUTH_SEED_USERS = [
    ("nihar", "Nihar", "Super Admin", "Super Admin", "ALL"),
    ("sushmita315", "Dr Sushmita", "Team Staff", "MO", "1240315"),
    ("shobha315", "Shobha", "Team Staff", "ANM", "1240315"),
    ("shruti309", "Dr Shruti", "Team Staff", "MO", "1240309"),
    ("rinkal309", "Rinkal", "Team Staff", "Pharmacist", "1240309"),
    ("vaishali309", "Vaishali", "Team Staff", "ANM", "1240309"),
    ("priyanka", "Priyanka", "CMTC Staff", "CMTC", "CMTC"),
    ("drbhesaniya", "Dr Bhesaniya", "THO", "THO", "ALL"),
]
_AUTH_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
_AUTH_MAX_FAILURES = 5
_AUTH_LOCK_MINUTES = 15
_AUTH_PBKDF2_ITERATIONS = 200000


def _auth_now_ist():
    return datetime.datetime.now(_AUTH_IST)


def _auth_now_str():
    return _auth_now_ist().strftime("%Y-%m-%d %H:%M:%S")


def _auth_hash_pin(pin, salt=None, iterations=_AUTH_PBKDF2_ITERATIONS):
    """Salted PBKDF2-HMAC-SHA256 hash; plain PIN is never stored."""
    if salt is None:
        salt = _secrets.token_bytes(16)
    digest = _hashlib.pbkdf2_hmac(
        "sha256", str(pin).encode("utf-8"), salt, int(iterations))
    return "pbkdf2_sha256${}${}${}".format(
        int(iterations),
        _base64.b64encode(salt).decode("ascii"),
        _base64.b64encode(digest).decode("ascii"),
    )


def _auth_verify_pin(pin, stored):
    try:
        scheme, iterations, salt_b64, digest_b64 = str(stored).split("$")
        if scheme != "pbkdf2_sha256":
            return False
        salt = _base64.b64decode(salt_b64)
        expected = _base64.b64decode(digest_b64)
        digest = _hashlib.pbkdf2_hmac(
            "sha256", str(pin).encode("utf-8"), salt, int(iterations))
        return _hmac.compare_digest(digest, expected)
    except Exception:
        return False


def _auth_validate_new_pin(pin):
    """Return an error string, or '' when the PIN is acceptable."""
    pin = str(pin or "").strip()
    if len(pin) != 6 or not pin.isdigit():
        return "PIN must be exactly 6 digits. / PIN ૬ અંકનો હોવો જોઈએ."
    if len(set(pin)) == 1 or pin in ("123456", "654321", "112233"):
        return "PIN is too easy to guess. Choose another. / બીજો PIN પસંદ કરો."
    return ""


def _auth_truthy(value):
    return str(value).strip().lower() in ("true", "yes", "1", "y")


def _auth_allowed_modules(user):
    if not user:
        return []
    return list(AUTH_PRESET_MODULES.get(str(user.get("preset", "")), []))


def _auth_can_open(user, module):
    return module in _auth_allowed_modules(user)


def _auth_locked_team(user):
    """'TEAM-1240315' style lock for team staff, else None (both teams)."""
    team = str((user or {}).get("team", "")).strip()
    if team in ("1240315", "1240309"):
        return "TEAM-" + team
    return None


def _auth_can_switch_team(user):
    return str((user or {}).get("preset", "")) in (
        "Super Admin", "THO", "Viewer")


def _auth_can_view_state_review(user):
    return str((user or {}).get("preset", "")) in (
        "Super Admin", "THO", "Viewer")


def _auth_can_use_tour_plan(user):
    return str((user or {}).get("preset", "")) not in ("THO", "Viewer")


def _auth_legacy_role(user):
    """Map to the old role names existing module code understands."""
    preset = str((user or {}).get("preset", ""))
    if preset == "Super Admin":
        return "Admin"
    if preset == "CMTC":
        return "CMTC"
    return preset or "Staff"


def _auth_audit_row(user, session_id, event, module="", details="",
                    timestamp=None):
    user = user or {}
    return [
        timestamp or _auth_now_str(),
        str(user.get("username", "")),
        str(user.get("full_name", "")),
        str(user.get("role", "")),
        str(user.get("preset", "")),
        str(user.get("team", "")),
        str(session_id or ""),
        str(event),
        str(module or ""),
        str(details or "")[:300],
    ]


def _auth_buffer_add(buffer, row, last_module=""):
    """Append an audit row to the session buffer, deduping module opens.

    Returns (buffer, last_module). Pure helper so it can be unit-tested
    without Streamlit. Buffer is capped so a broken audit tab can never
    grow session memory without bound.
    """
    buffer = list(buffer or [])
    event = row[7] if len(row) > 7 else ""
    module = row[8] if len(row) > 8 else ""
    if event == "module_opened":
        if module == last_module:
            return buffer, last_module
        last_module = module
    buffer.append(row)
    if len(buffer) > 200:
        buffer = buffer[-200:]
    return buffer, last_module


def _auth_audit(event, module="", details="", user=None):
    """Queue an audit event in session; never raises, never blocks work."""
    try:
        if user is None:
            user = st.session_state.get("auth_user") or {}
        session_id = st.session_state.get("auth_session_id", "")
        row = _auth_audit_row(user, session_id, event, module, details)
        buffer, last_module = _auth_buffer_add(
            st.session_state.get("auth_audit_buffer", []), row,
            st.session_state.get("auth_last_module", ""))
        st.session_state["auth_audit_buffer"] = buffer
        st.session_state["auth_last_module"] = last_module
        if event in ("login_success", "login_failure", "logout",
                     "pin_changed") or len(buffer) >= 10:
            _auth_flush_audit()
    except Exception:
        pass


def _auth_flush_audit():
    """Batch-append buffered audit rows. Failure keeps the buffer (capped)
    and is swallowed: audit must never block screening entry or saves."""
    try:
        buffer = st.session_state.get("auth_audit_buffer", [])
        if not buffer:
            return True
        ws = get_spreadsheet().worksheet(AUTH_AUDIT_TAB)
        ws.append_rows(buffer, value_input_option="RAW")
        st.session_state["auth_audit_buffer"] = []
        return True
    except Exception:
        return False


def _auth_read_users():
    """Return (users_by_username, error). Missing tab is a clear error,
    not empty users, so bootstrap problems are visible to Admin."""
    try:
        ws = get_spreadsheet().worksheet(AUTH_USERS_TAB)
        records = ws.get_all_records()
    except Exception as e:
        return None, str(e)
    users = {}
    for rec in records:
        username = str(rec.get("username", "")).strip().lower()
        if username:
            rec = dict(rec)
            rec["username"] = username
            users[username] = rec
    return users, None


def _auth_update_user_fields(username, updates):
    """Best-effort cell updates for one user row. Returns True/False."""
    try:
        ws = get_spreadsheet().worksheet(AUTH_USERS_TAB)
        values = ws.get_all_values()
        if not values:
            return False
        header = [str(h).strip() for h in values[0]]
        col = {name: i + 1 for i, name in enumerate(header)}
        row_idx = None
        for i, row in enumerate(values[1:], start=2):
            if row and str(row[0]).strip().lower() == username:
                row_idx = i
                break
        if row_idx is None:
            return False
        cells = []
        for field, value in updates.items():
            if field in col:
                cells.append(gspread.Cell(
                    row=row_idx, col=col[field], value=str(value)))
        if cells:
            ws.update_cells(cells, value_input_option="RAW")
        return True
    except Exception:
        return False


def _auth_start_session(user, legacy=False):
    clean = {
        "username": str(user.get("username", "")),
        "full_name": str(user.get("full_name", "")),
        "role": str(user.get("role", "")),
        "preset": str(user.get("preset", "")),
        "team": str(user.get("team", "")),
        "legacy": bool(legacy),
        "must_change_pin": _auth_truthy(user.get("must_change_pin", "")),
    }
    st.session_state["auth_user"] = clean
    st.session_state["role"] = _auth_legacy_role(clean)
    st.session_state["password_correct"] = True
    st.session_state["auth_session_id"] = _uuid.uuid4().hex[:16]
    st.session_state["auth_last_module"] = ""
    _auth_audit(
        "login_success",
        details="legacy_shared_password" if legacy else "username_pin",
        user=clean)


def _auth_try_login(username, pin):
    """Attempt per-user login. Returns (ok, user_or_none, message)."""
    username = str(username or "").strip().lower()
    pin = str(pin or "").strip()
    generic = ("Username or PIN is wrong. / "
               "યુઝરનેમ અથવા PIN ખોટો છે.")
    if not username or not pin:
        return False, None, generic
    users, error = _auth_read_users()
    if users is None:
        _auth_audit("login_failure",
                    details="app_users_tab_unavailable",
                    user={"username": username})
        return False, None, (
            "User list is not ready yet. Please inform Dr Nihar. / "
            "યુઝર લિસ્ટ તૈયાર નથી, ડૉ. નિહારને જણાવો.")
    user = users.get(username)
    if user is None or not _auth_truthy(user.get("active", "TRUE")):
        time.sleep(1)
        _auth_audit("login_failure", details="unknown_or_inactive_user",
                    user={"username": username})
        return False, None, generic
    locked_until = str(user.get("locked_until", "")).strip()
    if locked_until:
        try:
            lock_dt = datetime.datetime.strptime(
                locked_until, "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=_AUTH_IST)
            if _auth_now_ist() < lock_dt:
                _auth_audit("login_failure", details="locked",
                            user=user)
                return False, None, (
                    "Too many wrong tries. Try again after some time, "
                    "or inform Dr Nihar. / થોડા સમય પછી ફરી પ્રયત્ન કરો.")
        except Exception:
            pass
    if not _auth_verify_pin(pin, user.get("pin_hash", "")):
        try:
            failures = int(float(user.get("failed_attempts") or 0)) + 1
        except Exception:
            failures = 1
        updates = {"failed_attempts": failures,
                   "updated_at": _auth_now_str()}
        if failures >= _AUTH_MAX_FAILURES:
            updates["locked_until"] = (
                _auth_now_ist() + datetime.timedelta(
                    minutes=_AUTH_LOCK_MINUTES)).strftime(
                        "%Y-%m-%d %H:%M:%S")
        _auth_update_user_fields(username, updates)
        time.sleep(1)
        _auth_audit("login_failure", details="wrong_pin", user=user)
        return False, None, generic
    _auth_update_user_fields(username, {
        "failed_attempts": 0, "locked_until": "",
        "last_login_at": _auth_now_str(), "updated_at": _auth_now_str(),
    })
    return True, user, ""


def _auth_legacy_enabled():
    try:
        return str(st.secrets.get(
            "legacy_login_enabled", "true")).strip().lower() not in (
                "false", "0", "no")
    except Exception:
        return True


def _auth_change_pin_screen(user):
    st.markdown("<br><br>", unsafe_allow_html=True)
    render_header("Set Your New PIN", "First login: choose your own PIN",
                  "🔑", "#1e293b")
    st.info(
        "Choose a new 6-digit PIN that only you know. / "
        "તમારો પોતાનો ૬ અંકનો નવો PIN પસંદ કરો.")
    new_pin = st.text_input("New 6-digit PIN / નવો PIN", type="password",
                            max_chars=6, key="auth_new_pin")
    confirm_pin = st.text_input(
        "Type new PIN again / PIN ફરી લખો", type="password",
        max_chars=6, key="auth_confirm_pin")
    if st.button("💾 Save New PIN / PIN સાચવો", type="primary",
                 use_container_width=True):
        error = _auth_validate_new_pin(new_pin)
        if error:
            st.error(error)
        elif str(new_pin).strip() != str(confirm_pin).strip():
            st.error("Both PINs do not match. / બંને PIN સરખા નથી.")
        else:
            ok = _auth_update_user_fields(user["username"], {
                "pin_hash": _auth_hash_pin(str(new_pin).strip()),
                "must_change_pin": "FALSE", "failed_attempts": 0,
                "locked_until": "", "updated_at": _auth_now_str(),
            })
            if not ok:
                st.error(
                    "PIN could not be saved. Please try again or "
                    "inform Dr Nihar.")
            else:
                user = dict(user)
                user["must_change_pin"] = False
                st.session_state["auth_user"] = user
                _auth_audit("pin_changed", user=user)
                st.success("PIN saved. Welcome! / PIN સાચવાઈ ગયો.")
                time.sleep(0.5)
                st.rerun()


def auth_gate():
    """Login gate. Returns True only when a user may enter the app."""
    user = st.session_state.get("auth_user")
    if user:
        if user.get("must_change_pin"):
            _auth_change_pin_screen(user)
            return False
        return True
    st.markdown("<br><br>", unsafe_allow_html=True)
    render_header("RBSK Secure Access",
                  "Login with your username and PIN", "🔒", "#1e293b")
    st.info(
        "Type your username and 6-digit PIN, then press Login. / "
        "તમારું યુઝરનેમ અને ૬ અંકનો PIN લખીને Login દબાવો. "
        "PIN ભૂલી ગયા હો તો ડૉ. નિહારને જણાવો.")
    username = st.text_input(
        "Username / યુઝરનેમ", key="auth_username",
        placeholder="example: shobha315")
    pin = st.text_input(
        "6-digit PIN / PIN", type="password", max_chars=6,
        key="auth_pin", placeholder="******",
        help="Tap the eye icon to see the PIN while typing.")
    if st.button("🔓 Login / લોગિન", type="primary",
                 use_container_width=True):
        ok, found_user, message = _auth_try_login(username, pin)
        if ok:
            _auth_start_session(found_user)
            st.rerun()
        else:
            st.error("🚫 " + message)
    if _auth_legacy_enabled():
        with st.expander("Emergency login (old shared password)"):
            st.caption(
                "Only during rollout if personal login fails. "
                "This use is recorded in the audit log.")
            legacy_pwd = st.text_input(
                "Old shared password", type="password",
                key="auth_legacy_pwd")
            if st.button("Emergency Login", use_container_width=True):
                admin_pwd = None
                cmtc_pwd = None
                try:
                    admin_pwd = st.secrets.get("password")
                    cmtc_pwd = st.secrets.get("cmtc_password")
                except Exception:
                    pass
                if admin_pwd and _hmac.compare_digest(
                        str(legacy_pwd), str(admin_pwd)):
                    _auth_start_session({
                        "username": "legacy-admin",
                        "full_name": "Legacy Admin (shared password)",
                        "role": "Super Admin", "preset": "Super Admin",
                        "team": "ALL",
                    }, legacy=True)
                    st.rerun()
                elif cmtc_pwd and _hmac.compare_digest(
                        str(legacy_pwd), str(cmtc_pwd)):
                    _auth_start_session({
                        "username": "legacy-cmtc",
                        "full_name": "Legacy CMTC (shared password)",
                        "role": "CMTC Staff", "preset": "CMTC",
                        "team": "CMTC",
                    }, legacy=True)
                    st.rerun()
                else:
                    time.sleep(1)
                    _auth_audit(
                        "login_failure",
                        details="legacy_wrong_password",
                        user={"username": "legacy"})
                    st.error("🚫 Incorrect password.")
    return False


def _auth_ensure_tabs():
    """Create app_users / app_audit_log tabs with headers if missing.
    Called only from the Super Admin setup button, never automatically."""
    created = []
    sheet = get_spreadsheet()
    titles = [ws.title for ws in sheet.worksheets()]
    if AUTH_USERS_TAB not in titles:
        ws = sheet.add_worksheet(title=AUTH_USERS_TAB, rows=100, cols=13)
        ws.update(range_name="A1", values=[AUTH_USER_FIELDS],
                  value_input_option="RAW")
        created.append(AUTH_USERS_TAB)
    if AUTH_AUDIT_TAB not in titles:
        ws = sheet.add_worksheet(title=AUTH_AUDIT_TAB, rows=5000, cols=10)
        ws.update(range_name="A1", values=[AUTH_AUDIT_FIELDS],
                  value_input_option="RAW")
        created.append(AUTH_AUDIT_TAB)
    return created


def _auth_seed_users(temp_pins, reset_existing=False):
    """Create/update seed users with temporary PINs entered by Nihar.
    Returns (created, reset, skipped) username lists."""
    users, error = _auth_read_users()
    if users is None:
        raise RuntimeError(
            "app_users tab not found. Create tabs first. " + str(error))
    ws = get_spreadsheet().worksheet(AUTH_USERS_TAB)
    created, reset, skipped = [], [], []
    now = _auth_now_str()
    for username, full_name, role, preset, team in AUTH_SEED_USERS:
        pin = str(temp_pins.get(username, "")).strip()
        if not pin:
            skipped.append(username)
            continue
        error = _auth_validate_new_pin(pin)
        if error:
            raise ValueError(f"{username}: {error}")
        if username in users and not reset_existing:
            skipped.append(username)
            continue
        if username in users:
            ok = _auth_update_user_fields(username, {
                "full_name": full_name, "role": role, "preset": preset,
                "team": team, "pin_hash": _auth_hash_pin(pin),
                "must_change_pin": "TRUE", "active": "TRUE",
                "failed_attempts": 0, "locked_until": "",
                "updated_at": now,
            })
            (reset if ok else skipped).append(username)
        else:
            ws.append_row([
                username, full_name, role, preset, team,
                _auth_hash_pin(pin), "TRUE", "TRUE", 0, "", "",
                now, now,
            ], value_input_option="RAW")
            created.append(username)
    return created, reset, skipped


def render_user_activity():
    """Super Admin only: basic activity view + first-time user setup."""
    render_header("User Activity", "Who logged in and what was opened",
                  "👥", "#1e293b")
    st.subheader("🛠️ First-time setup (Super Admin)")
    st.caption(
        "Step 1: create the app_users and app_audit_log tabs. "
        "Step 2: type a temporary 6-digit PIN for each person and save. "
        "Share each PIN privately; staff must change it on first login. "
        "Existing users are skipped unless reset is ticked.")
    if st.button("1️⃣ Create app_users + app_audit_log tabs"):
        try:
            created = _auth_ensure_tabs()
            if created:
                st.success("Created tabs: " + ", ".join(created))
            else:
                st.info("Both tabs already exist. Nothing changed.")
        except Exception as e:
            st.error(f"Could not create tabs: {e}")
    temp_pins = {}
    for username, full_name, role, preset, team in AUTH_SEED_USERS:
        temp_pins[username] = st.text_input(
            f"Temporary PIN for {full_name} ({username}, {preset}, "
            f"team {team})",
            type="password", max_chars=6, key=f"seed_pin_{username}")
    reset_existing = st.checkbox(
        "Reset PIN for users who already exist (use only for forgot PIN)")
    if st.button("2️⃣ Save users with temporary PINs", type="primary"):
        try:
            created, reset, skipped = _auth_seed_users(
                temp_pins, reset_existing=reset_existing)
            st.success(
                f"Created: {created or 'none'} | "
                f"Reset: {reset or 'none'} | "
                f"Skipped: {skipped or 'none'}")
            _auth_audit(
                "users_seeded",
                details=f"created={created};reset={reset}")
            _auth_flush_audit()
        except Exception as e:
            st.error(f"Could not save users: {e}")
    st.divider()
    st.subheader("📊 Recent activity")
    _auth_flush_audit()
    try:
        values = get_spreadsheet().worksheet(
            AUTH_AUDIT_TAB).get_all_values()
    except Exception:
        st.info(
            "app_audit_log tab not found yet. Create tabs above; "
            "activity will appear after logins.")
        return
    if len(values) < 2:
        st.info("No activity recorded yet.")
        return
    header = [str(h).strip() for h in values[0]]
    rows = values[1:][-5000:]
    df = pd.DataFrame(rows, columns=header[:len(rows[0])])
    for col in AUTH_AUDIT_FIELDS:
        if col not in df.columns:
            df[col] = ""
    today = _auth_now_ist().strftime("%Y-%m-%d")
    today_df = df[df["timestamp_ist"].astype(str).str.startswith(today)]
    logins_today = today_df[today_df["event"] == "login_success"]
    failed = df[df["event"] == "login_failure"]
    c1, c2, c3 = st.columns(3)
    c1.metric("Logins today", len(logins_today))
    c2.metric("Users active today",
              logins_today["username"].nunique() if len(logins_today) else 0)
    c3.metric("Failed logins (recent)", len(failed))
    st.markdown("#### Last login per user")
    success = df[df["event"] == "login_success"]
    if not success.empty:
        last_login = (success.sort_values("timestamp_ist")
                      .groupby("username", as_index=False)
                      .tail(1)[["username", "full_name", "preset",
                                "team", "timestamp_ist", "details"]]
                      .sort_values("timestamp_ist", ascending=False))
        st.dataframe(last_login, use_container_width=True)
    else:
        st.info("No successful logins recorded yet.")
    st.markdown("#### Modules opened (recent)")
    opened = df[df["event"] == "module_opened"]
    if not opened.empty:
        counts = (opened["module"].value_counts()
                  .rename_axis("module").reset_index(name="opens"))
        st.dataframe(counts, use_container_width=True)
    else:
        st.info("No module opens recorded yet.")
    st.markdown("#### Recent events")
    st.dataframe(df.tail(100).iloc[::-1], use_container_width=True)



# ==========================================
# MODULE 1 TOUR PLAN ENGINE (smart entry, Visit Briefing, diary PDF)
# Existing tour_plans columns are kept exactly (name, Date, Village,
# School, Anganwadi, tour_activity): no Sheet structure change.
# Staff identity comes from the login; legacy free-text rows are
# normalised for display/analysis only, never rewritten in the Sheet.
# No TTL anywhere; tour rows refresh via manual Sync / after a save.
# ==========================================

TOUR_TAB = "tour_plans"
TOUR_FIELDS = ["name", "Date", "Village", "School", "Anganwadi",
               "tour_activity"]
TOUR_ACTIVITIES = [
    "School Screening", "AW Screening", "HBNC", "Meeting", "Training",
    "Office Work", "Leave", "Holiday", "CMTC Visit", "Other",
]
# username -> tour identity. "legacy_name" is the exact name already
# used in tour_plans rows, so old entries stay attached to the person.
TOUR_STAFF = {
    "nihar": {"legacy_name": "Dr. Nihar", "full_name": "Dr. Nihar",
              "designation": "R.B.S.K. Medical Officer", "team": "ALL",
              "preset": "Super Admin"},
    "sushmita315": {"legacy_name": "Dr. Sushmita",
                    "full_name": "Dr. Sushmita",
                    "designation": "R.B.S.K. Medical Officer",
                    "team": "1240315", "preset": "MO"},
    "shobha315": {"legacy_name": "Shobhaben", "full_name": "Shobha",
                  "designation": "ANM", "team": "1240315",
                  "preset": "ANM"},
    "shruti309": {"legacy_name": "Dr.Shruti", "full_name": "Dr. Shruti",
                  "designation": "R.B.S.K. Medical Officer",
                  "team": "1240309", "preset": "MO"},
    "rinkal309": {"legacy_name": "Rinkalben", "full_name": "Rinkal",
                  "designation": "Pharmacist", "team": "1240309",
                  "preset": "Pharmacist"},
    "vaishali309": {"legacy_name": "Vaishaliben",
                    "full_name": "Vaishali", "designation": "ANM",
                    "team": "1240309", "preset": "ANM"},
    "priyanka": {"legacy_name": "Priyanka", "full_name": "Priyanka",
                 "designation": "CMTC Staff", "team": "CMTC",
                 "preset": "CMTC"},
    "drbhesaniya": {"legacy_name": "Dr. Bhesaniya",
                    "full_name": "Dr. Bhesaniya",
                    "designation": "Taluka Health Officer",
                    "team": "ALL", "preset": "THO"},
}
# Normalised legacy name variants -> username (old rows, spelling drift).
_TOUR_NAME_ALIASES = {
    "dr nihar": "nihar", "nihar": "nihar",
    "dr sushmita": "sushmita315", "sushmita": "sushmita315",
    "shobhaben": "shobha315", "shobha": "shobha315",
    "dr shruti": "shruti309", "shruti": "shruti309",
    "rinkalben": "rinkal309", "rinkal": "rinkal309",
    "vaishaliben": "vaishali309", "vaishali": "vaishali309",
    "priyanka": "priyanka",
    "dr bhesaniya": "drbhesaniya", "bhesaniya": "drbhesaniya",
}
# Diary PDF: Super Admin only (Nihar). He may generate for any staff.
TOUR_EDIT_RECENT_DAYS = 31


def _tour_username_for_name(name):
    return _TOUR_NAME_ALIASES.get(_sr_norm_text(name), "")


def _tour_staff_info(username):
    return TOUR_STAFF.get(str(username or "").strip().lower(), {})


def _tour_team_of_username(username):
    return _tour_staff_info(username).get("team", "")


def _tour_can_generate_diary(user, target_username=None):
    """Diary PDF: Super Admin only, for any staff member."""
    return str((user or {}).get("preset", "")) == "Super Admin"


def _tour_visible_teams(user, selected_team=""):
    """Teams whose tour rows this user may see. None means both teams."""
    locked = _auth_locked_team(user)
    if locked:
        return {locked.replace("TEAM-", "")}
    if selected_team in ("TEAM-1240315", "TEAM-1240309"):
        return {selected_team.replace("TEAM-", "")}
    return None


def _tour_row_visible(user, row_username, selected_team=""):
    teams = _tour_visible_teams(user, selected_team)
    if teams is None:
        return True
    return _tour_team_of_username(row_username) in teams


def _tour_parse_date(value):
    """Parse one tour date (DD-MM-YYYY legacy / ISO) -> date or None."""
    parsed = _sr_parse_dates(pd.Series([str(value or "").strip()])).iloc[0]
    return parsed.date() if pd.notna(parsed) else None


def _tour_can_edit(user, row_username, row_date, today=None):
    """Super Admin edits any entry; staff edit only their own recent
    entries (last 31 days or future-dated). THO/Viewer never edit."""
    preset = str((user or {}).get("preset", ""))
    if preset in ("THO", "Viewer", "CMTC"):
        return False
    if preset == "Super Admin":
        return True
    username = str((user or {}).get("username", "")).strip().lower()
    if not username or username != row_username:
        return False
    if row_date is None:
        return False
    today = today or datetime.date.today()
    return row_date >= today - datetime.timedelta(
        days=TOUR_EDIT_RECENT_DAYS)


def _tour_can_delete(user):
    return str((user or {}).get("preset", "")) == "Super Admin"


def _tour_classify_activity(raw):
    """Legacy free-text activity -> one canonical category.

    Canonical dropdown values classify to themselves. Blank legacy
    activity is 'Unrecorded' (578 of 733 live rows), never guessed.
    """
    text = str(raw or "").strip()
    if not text:
        return "Unrecorded"
    head = text.split(":")[0].strip()
    for activity in TOUR_ACTIVITIES:
        if head.lower() == activity.lower():
            return activity
    key = _sr_norm_text(text)
    if any(k in key for k in ("casual leave", "sick leave",
                              "maternity", "contract break",
                              "special leave")) or key in (
            "leave", "cl", "on leave"):
        return "Leave"
    if "holiday" in key or key in ("public holiday", "sunday"):
        return "Holiday"
    if "cmtc" in key:
        return "CMTC Visit"
    if "hbnc" in key or "newborn" in key:
        return "HBNC"
    if any(k in key for k in ("training", "workshop")):
        return "Training"
    if any(k in key for k in ("meeting", "meetnig", "review",
                              "sangam")):
        return "Meeting"
    if any(k in key for k in ("school screening", "school checkup",
                              "school visit", "school")):
        return "School Screening"
    if any(k in key for k in ("aw screening", "anganwadi", "awc",
                              "aw visit", "poshan")):
        return "AW Screening"
    if any(k in key for k in ("office", "opd", "data entry",
                              "report work", "vehicle repairing",
                              "vehicle repair")):
        return "Office Work"
    if "screening" in key or "checkup" in key:
        return "Other"
    return "Other"


_TOUR_FIELD_CATEGORIES = {"School Screening", "AW Screening", "HBNC",
                          "CMTC Visit"}
# One category per calendar day for diary/summary counts. Leave and
# Holiday win over a same-day field entry (the person was not on
# tour); a field visit wins over office/training paperwork.
_TOUR_DAY_PRIORITY = ["Leave", "Holiday", "School Screening",
                      "AW Screening", "HBNC", "CMTC Visit", "Training",
                      "Meeting", "Office Work", "Other", "Unrecorded"]


def _tour_day_counts(categories_by_date):
    """{date: [categories]} -> diary day counts (distinct dates)."""
    counts = {"tour_days": 0, "office_days": 0, "leave_days": 0,
              "holiday_days": 0, "training_meeting_days": 0,
              "other_days": 0, "recorded_days": 0}
    for _day, categories in (categories_by_date or {}).items():
        if not categories:
            continue
        counts["recorded_days"] += 1
        winner = next((c for c in _TOUR_DAY_PRIORITY
                       if c in categories), "Other")
        if winner in _TOUR_FIELD_CATEGORIES:
            counts["tour_days"] += 1
        elif winner == "Office Work":
            counts["office_days"] += 1
        elif winner == "Leave":
            counts["leave_days"] += 1
        elif winner == "Holiday":
            counts["holiday_days"] += 1
        elif winner in ("Training", "Meeting"):
            counts["training_meeting_days"] += 1
        else:
            counts["other_days"] += 1
    return counts


def _tour_find_duplicates(rows, candidate):
    """Existing rows that look like the candidate entry.

    rows/candidate are dicts with name, Date, Village, School,
    Anganwadi, tour_activity. Duplicate = same staff + same date +
    same village + (same activity category or same institution).
    """
    cand_user = _tour_username_for_name(candidate.get("name", ""))
    cand_date = _tour_parse_date(candidate.get("Date", ""))
    cand_village = _sr_norm_text(candidate.get("Village", ""))
    cand_school = _sr_norm_text(candidate.get("School", ""))
    cand_awc = _sr_norm_text(candidate.get("Anganwadi", ""))
    cand_category = _tour_classify_activity(
        candidate.get("tour_activity", ""))
    matches = []
    for row in rows or []:
        if _tour_username_for_name(row.get("name", "")) != cand_user:
            continue
        if _tour_parse_date(row.get("Date", "")) != cand_date:
            continue
        if _sr_norm_text(row.get("Village", "")) != cand_village:
            continue
        same_institution = (
            (cand_school and _sr_norm_text(
                row.get("School", "")) == cand_school)
            or (cand_awc and _sr_norm_text(
                row.get("Anganwadi", "")) == cand_awc))
        same_category = _tour_classify_activity(
            row.get("tour_activity", "")) == cand_category
        if same_institution or same_category:
            matches.append(row)
    return matches


def _tour_rows_frame(header, values):
    """Sheet values -> DataFrame with parsed date, username, team,
    category and the real Sheet row number (header is row 1)."""
    records = []
    for offset, values_row in enumerate(values or []):
        padded = (list(values_row) + [""] * len(TOUR_FIELDS))[
            :len(TOUR_FIELDS)]
        record = {field: str(padded[i] or "").strip()
                  for i, field in enumerate(TOUR_FIELDS)}
        record["_sheet_row"] = offset + 2
        record["_username"] = _tour_username_for_name(record["name"])
        record["_team"] = _tour_team_of_username(record["_username"])
        record["_date"] = _tour_parse_date(record["Date"])
        record["_category"] = _tour_classify_activity(
            record["tour_activity"])
        records.append(record)
    return pd.DataFrame(records)


def _brief_col(df, candidates):
    """First column whose normalised name matches a candidate."""
    if df is None or getattr(df, "empty", True):
        return None
    wanted = {_sr_norm_text(c) for c in candidates}
    for col in df.columns:
        if _sr_norm_text(col) in wanted:
            return col
    return None


def _brief_norm_series(df, col):
    if col is None:
        return pd.Series([""] * len(df), index=df.index)
    return df[col].astype(str).map(_sr_norm_text)


def _brief_fy_start(today=None):
    today = today or datetime.date.today()
    year = today.year if today.month >= 4 else today.year - 1
    return datetime.date(year, 4, 1)


def _briefing_aggregate(frames, village="", school="", awc="",
                        team_filter=None, today=None, cap=20):
    """Visit Briefing bird-view aggregation. Pure: frames in, dict out.

    Matching is normalised exact village/institution. Daily logs carry
    institution but no village, so a village-only selection first maps
    the village to its institutions from the master rosters.
    Unique child = name + DOB + institution (State Review key).
    No contact numbers are ever included.
    """
    today = today or datetime.date.today()
    fy_start = _brief_fy_start(today)
    frames = frames or {}
    aw_master = frames.get("aw_master")
    students = frames.get("students")
    daily_aw = frames.get("daily_aw")
    daily_sch = frames.get("daily_sch")
    referral = frames.get("cmtc_referral")
    hbnc = frames.get("hbnc")
    four_d = frames.get("four_d")
    tour = frames.get("tour")
    village_key = _sr_norm_text(village)
    school_key = _sr_norm_text(school)
    awc_key = _sr_norm_text(awc)

    def _team_filtered(df):
        if df is None or getattr(df, "empty", True) or not team_filter:
            return df
        team_col = _brief_col(df, ["TEAM"])
        if team_col is None:
            return df
        teams = df[team_col].astype(str).map(
            lambda v: _sr_normalize_team(v).replace("TEAM-", ""))
        return df[teams.isin(team_filter)]

    aw_master = _team_filtered(aw_master)
    students = _team_filtered(students)
    four_d = _team_filtered(four_d)

    # --- Roster (target) ---
    def _roster(df, village_cands, inst_cands, name_cands, dob_cands,
                inst_key):
        if df is None or getattr(df, "empty", True):
            return pd.DataFrame(), set(), set()
        village_col = _brief_col(df, village_cands)
        inst_col = _brief_col(df, inst_cands)
        name_col = _brief_col(df, name_cands)
        dob_col = _brief_col(df, dob_cands)
        mask = pd.Series([True] * len(df), index=df.index)
        if inst_key and inst_col is not None:
            mask &= _brief_norm_series(df, inst_col) == inst_key
        elif village_key and village_col is not None:
            mask &= _brief_norm_series(df, village_col) == village_key
        elif village_key or inst_key:
            mask &= False
        matched = df[mask]
        institutions = set()
        if inst_col is not None and not matched.empty:
            institutions = {v for v in _brief_norm_series(
                matched, inst_col) if v}
        keys = set()
        if name_col is not None and not matched.empty:
            for _, row in matched.iterrows():
                keys.add(_sr_child_key(
                    row.get(name_col, ""),
                    row.get(dob_col, "") if dob_col else "",
                    row.get(inst_col, "") if inst_col else ""))
        return matched, institutions, keys

    aw_roster, aw_institutions, aw_keys = _roster(
        aw_master, ["VILLAGE"], ["AWC Name"], ["Beneficiary Name"],
        ["DoB", "DOB"], awc_key)
    sch_roster, sch_institutions, sch_keys = _roster(
        students, ["Village"], ["School"], ["StudentName"],
        ["DOB", "DoB"], school_key)
    if school_key:
        aw_roster, aw_institutions, aw_keys = (
            pd.DataFrame(), set(), set())
    if awc_key:
        sch_roster, sch_institutions, sch_keys = (
            pd.DataFrame(), set(), set())
    target_aw = len(aw_keys) if aw_keys else len(aw_roster)
    target_sch = len(sch_keys) if sch_keys else len(sch_roster)
    roster_keys = aw_keys | sch_keys

    # --- Daily screening logs ---
    def _log_rows(df, inst_cands, name_cands, allowed_institutions,
                  inst_key):
        if df is None or getattr(df, "empty", True):
            return []
        inst_col = _brief_col(df, inst_cands)
        name_col = _brief_col(df, name_cands)
        dob_col = _brief_col(df, ["DOB", "DoB"])
        date_col = _brief_col(df, ["Screening Date", "Date"])
        disease_col = _brief_col(df, ["Diseases", "Disease"])
        status_col = _brief_col(df, ["Status"])
        if inst_col is None or name_col is None:
            return []
        inst_norm = _brief_norm_series(df, inst_col)
        if inst_key:
            mask = inst_norm == inst_key
        elif allowed_institutions:
            mask = inst_norm.isin(allowed_institutions)
        elif village_key:
            # No roster institution mapped this village; logs have no
            # village column, so nothing can be matched safely.
            return []
        else:
            mask = pd.Series([True] * len(df), index=df.index)
        rows = []
        for _, row in df[mask].iterrows():
            parsed = _tour_parse_date(
                row.get(date_col, "") if date_col else "")
            rows.append({
                "name": str(row.get(name_col, "")).strip(),
                "dob": str(row.get(dob_col, "")).strip() if dob_col
                       else "",
                "institution": str(row.get(inst_col, "")).strip(),
                "date": parsed,
                "diseases": str(row.get(disease_col, "")).strip()
                            if disease_col else "",
                "status": str(row.get(status_col, "")).strip()
                          if status_col else "",
                "key": _sr_child_key(
                    row.get(name_col, ""),
                    row.get(dob_col, "") if dob_col else "",
                    row.get(inst_col, "")),
            })
        return rows

    log_rows = []
    if not school_key:
        log_rows += _log_rows(
            daily_aw, ["Institute", "Institution", "Anganwadi"],
            ["Child Name"], aw_institutions, awc_key)
    if not awc_key:
        log_rows += _log_rows(
            daily_sch, ["Institution", "Institute", "School"],
            ["Student Name", "Child Name"], sch_institutions,
            school_key)

    fy_rows = [r for r in log_rows
               if r["date"] and fy_start <= r["date"] <= today]
    screened_keys = {r["key"] for r in fy_rows}
    screened = len(screened_keys)
    target = target_aw + target_sch
    pending = max(target - screened, 0)
    excess = max(screened - target, 0) if target else 0
    last_screening = max((r["date"] for r in log_rows if r["date"]),
                         default=None)

    # Latest record per child drives current condition lists.
    latest = {}
    for row in sorted(log_rows,
                      key=lambda r: r["date"] or datetime.date.min):
        latest[row["key"]] = row
    condition_children = {}
    major = []
    anemia = []
    sam_mam = []
    for row in latest.values():
        conditions = _sr_split_diseases(row["diseases"])
        status = row["status"].strip().upper()
        if status in ("SAM", "MAM") and not any(
                status in c for c in conditions):
            conditions.append(
                "[Deficiency] Severe Acute Malnutrition (SAM)"
                if status == "SAM" else
                "[Deficiency] Moderate Acute Malnutrition (MAM)")
        for condition in conditions:
            condition_children.setdefault(condition, set()).add(
                row["key"])
            entry = {"name": row["name"], "condition": condition,
                     "institution": row["institution"],
                     "date": row["date"]}
            if _sr_is_major_defect(condition):
                major.append(entry)
            if "Moderate Anemia" in condition or (
                    "Severe Anemia" in condition):
                anemia.append(entry)
            if "Acute Malnutrition" in condition:
                sam_mam.append(entry)
    top_conditions = sorted(
        ((cond, len(keys)) for cond, keys in condition_children.items()
         if not cond.startswith("[Other] Unmapped:")),
        key=lambda item: (-item[1], item[0]))[:10]

    # --- CMTC referral register (SAM/MAM pending follow-up) ---
    referral_pending = []
    if referral is not None and not getattr(referral, "empty", True):
        inst_col = _brief_col(referral, ["Anganwadi", "Institute"])
        name_col = _brief_col(referral, ["Child Name"])
        status_col = _brief_col(referral, ["Status"])
        current_col = _brief_col(referral, ["Current Status"])
        date_col = _brief_col(referral, ["Date"])
        if inst_col is not None and name_col is not None:
            inst_norm = _brief_norm_series(referral, inst_col)
            if awc_key:
                mask = inst_norm == awc_key
            elif aw_institutions:
                mask = inst_norm.isin(aw_institutions)
            elif village_key:
                mask = pd.Series([False] * len(referral),
                                 index=referral.index)
            else:
                mask = pd.Series([True] * len(referral),
                                 index=referral.index)
            for _, row in referral[mask].iterrows():
                status = str(row.get(status_col, "")).strip().upper() \
                    if status_col else ""
                current = str(row.get(current_col, "")).strip() \
                    if current_col else ""
                if status not in ("SAM", "MAM"):
                    continue
                if _sr_norm_text(current) in (
                        "recovered", "discharged", "admitted",
                        "normal", "reclassified normal"):
                    continue
                referral_pending.append({
                    "name": str(row.get(name_col, "")).strip(),
                    "status": status,
                    "institution": str(row.get(inst_col, "")).strip(),
                    "current_status": current or "Pending",
                    "date": _tour_parse_date(
                        row.get(date_col, "") if date_col else ""),
                })

    # --- HBNC previous visits (village based) ---
    hbnc_recent = []
    hbnc_followup = []
    if hbnc is not None and not getattr(hbnc, "empty", True):
        village_col = _brief_col(hbnc, ["Village Name", "Village"])
        name_col = _brief_col(hbnc, ["Child Name"])
        visit_col = _brief_col(hbnc, ["Visit Date", "Date"])
        dob_col = _brief_col(hbnc, ["DOB", "DoB"])
        disease_col = _brief_col(hbnc, ["Disease/Defect", "Disease"])
        if village_col is not None and name_col is not None:
            if village_key:
                mask = _brief_norm_series(
                    hbnc, village_col) == village_key
            else:
                mask = pd.Series([True] * len(hbnc), index=hbnc.index)
            for _, row in hbnc[mask].iterrows():
                visit = _tour_parse_date(
                    row.get(visit_col, "") if visit_col else "")
                dob = _tour_parse_date(
                    row.get(dob_col, "") if dob_col else "")
                entry = {
                    "name": str(row.get(name_col, "")).strip(),
                    "visit_date": visit, "dob": dob,
                    "disease": str(row.get(disease_col, "")).strip()
                               if disease_col else "",
                }
                hbnc_recent.append(entry)
                if dob and 0 <= (today - dob).days <= 42:
                    hbnc_followup.append(entry)
            hbnc_recent.sort(
                key=lambda e: e["visit_date"] or datetime.date.min,
                reverse=True)

    # --- 4D registry major defects for this place ---
    registry_major = []
    if four_d is not None and not getattr(four_d, "empty", True):
        village_col = _brief_col(four_d, ["VILLAGE", "Village"])
        inst_col = _brief_col(four_d, ["AW/SCHOOL NAME", "School",
                                       "Anganwadi"])
        name_col = _brief_col(four_d, ["NAME", "Child Name"])
        cond_col = _brief_col(four_d, ["4D", "Disease"])
        if name_col is not None and cond_col is not None:
            mask = pd.Series([True] * len(four_d), index=four_d.index)
            inst_key = school_key or awc_key
            if inst_key and inst_col is not None:
                mask &= _brief_norm_series(four_d, inst_col) == inst_key
            elif village_key and village_col is not None:
                mask &= _brief_norm_series(
                    four_d, village_col) == village_key
            elif village_key or inst_key:
                mask &= False
            seen = set()
            for _, row in four_d[mask].iterrows():
                for condition in _sr_split_diseases(
                        row.get(cond_col, "")):
                    if not _sr_is_major_defect(condition):
                        continue
                    key = (_sr_norm_text(row.get(name_col, "")),
                           condition)
                    if key in seen:
                        continue
                    seen.add(key)
                    registry_major.append({
                        "name": str(row.get(name_col, "")).strip(),
                        "condition": condition,
                        "institution": str(
                            row.get(inst_col, "")).strip()
                            if inst_col else "",
                        "date": None,
                    })

    # --- Previous tour visits to this place ---
    last_tour = None
    tour_visits = 0
    if tour is not None and not getattr(tour, "empty", True):
        for _, row in tour.iterrows():
            if village_key and _sr_norm_text(
                    row.get("Village", "")) != village_key:
                continue
            if school_key and _sr_norm_text(
                    row.get("School", "")) != school_key:
                continue
            if awc_key and _sr_norm_text(
                    row.get("Anganwadi", "")) != awc_key:
                continue
            tour_visits += 1
            day = row.get("_date")
            if day and (last_tour is None or day > last_tour):
                last_tour = day

    unscreened_keys = roster_keys - screened_keys
    unscreened_names = []
    for frame, name_cands, dob_cands, inst_cands in (
            (aw_roster, ["Beneficiary Name"], ["DoB", "DOB"],
             ["AWC Name"]),
            (sch_roster, ["StudentName"], ["DOB", "DoB"], ["School"])):
        if frame is None or getattr(frame, "empty", True):
            continue
        name_col = _brief_col(frame, name_cands)
        dob_col = _brief_col(frame, dob_cands)
        inst_col = _brief_col(frame, inst_cands)
        if name_col is None:
            continue
        for _, row in frame.iterrows():
            key = _sr_child_key(
                row.get(name_col, ""),
                row.get(dob_col, "") if dob_col else "",
                row.get(inst_col, "") if inst_col else "")
            if key in unscreened_keys:
                unscreened_names.append(
                    str(row.get(name_col, "")).strip())

    def _capped(entries):
        return entries[:cap], len(entries)

    major_all = major + [e for e in registry_major
                         if _sr_norm_text(e["name"]) not in {
                             _sr_norm_text(m["name"]) for m in major}]
    return {
        "village": village, "school": school, "awc": awc,
        "fy_start": fy_start,
        "target": target, "target_aw": target_aw,
        "target_school": target_sch,
        "screened_fy": screened, "pending": pending,
        "excess": excess,
        "coverage_pct": round(min(screened, target) / target * 100, 1)
                        if target else 0.0,
        "last_screening_date": last_screening,
        "last_tour_date": last_tour, "tour_visits": tour_visits,
        "top_conditions": top_conditions,
        "major_defects": _capped(major_all),
        "anemia_mod_severe": _capped(anemia),
        "sam_mam": _capped(sam_mam),
        "referral_pending": _capped(referral_pending),
        "hbnc_recent": _capped(hbnc_recent),
        "hbnc_followup": _capped(hbnc_followup),
        "unscreened_count": len(unscreened_keys),
        "unscreened_names": unscreened_names[:cap],
        "log_entries": len(log_rows),
    }


def _tour_monthly_summary(tour_frame, year, month):
    """Per-staff monthly counts from a _tour_rows_frame DataFrame."""
    summary = {}
    if tour_frame is None or getattr(tour_frame, "empty", True):
        return summary
    for _, row in tour_frame.iterrows():
        day = row.get("_date")
        if not day or day.year != year or day.month != month:
            continue
        username = row.get("_username") or _tour_username_for_name(
            row.get("name", ""))
        key = username or _sr_norm_text(row.get("name", "")) or "unknown"
        entry = summary.setdefault(key, {
            "username": username,
            "name": _tour_staff_info(username).get(
                "full_name", str(row.get("name", "")).strip()),
            "team": _tour_team_of_username(username),
            "entries": 0, "villages": set(), "institutions": set(),
            "categories_by_date": {},
        })
        entry["entries"] += 1
        if str(row.get("Village", "")).strip():
            entry["villages"].add(_sr_norm_text(row.get("Village", "")))
        for field in ("School", "Anganwadi"):
            if str(row.get(field, "")).strip():
                entry["institutions"].add(
                    _sr_norm_text(row.get(field, "")))
        entry["categories_by_date"].setdefault(day, []).append(
            row.get("_category") or _tour_classify_activity(
                row.get("tour_activity", "")))
    for entry in summary.values():
        entry.update(_tour_day_counts(entry.pop("categories_by_date")))
        entry["villages"] = len(entry["villages"])
        entry["institutions"] = len(entry["institutions"])
    return summary


def _tour_diary_rows(tour_frame, target_username, start_date, end_date):
    """Sorted diary rows for one staff member in a date range."""
    rows = []
    if tour_frame is None or getattr(tour_frame, "empty", True):
        return rows
    for _, row in tour_frame.iterrows():
        username = row.get("_username") or _tour_username_for_name(
            row.get("name", ""))
        if username != target_username:
            continue
        day = row.get("_date")
        if not day or not (start_date <= day <= end_date):
            continue
        rows.append({
            "date": day,
            "village": str(row.get("Village", "")).strip(),
            "school": str(row.get("School", "")).strip(),
            "awc": str(row.get("Anganwadi", "")).strip(),
            "activity_raw": str(row.get("tour_activity", "")).strip(),
            "category": row.get("_category") or
                        _tour_classify_activity(
                            row.get("tour_activity", "")),
        })
    rows.sort(key=lambda r: r["date"])
    return rows


def _tour_build_diary_pdf(rows, staff_username, month_title,
                          start_date, end_date, font_path=None,
                          seal_path=None, sign_path=None):
    """Official Gujarati tour diary PDF bytes. Pure: rows in, bytes out.

    Vehicle/km have no source column in tour_plans, so they are shown
    as an em dash for the officer to fill by hand; nothing is
    fabricated (old PDF printed RBSK VEHICLE / 0 for every row,
    including leave days).
    """
    from fpdf import FPDF
    info = _tour_staff_info(staff_username)
    full_name = info.get("full_name", staff_username)
    designation = info.get("designation", "R.B.S.K. Staff")
    team = info.get("team", "")
    team_label = ("Team " + team) if team in ("1240315", "1240309") \
        else "Visavadar Block"

    pdf = FPDF(unit="pt", format="A4")
    pdf.set_auto_page_break(auto=True, margin=36)
    # Gujarati conjuncts/matras (e.g. પ્રમાણપત્ર, ક્રમ, પ્રવાસ) need
    # HarfBuzz shaping, otherwise glyphs render broken/reordered.
    # uharfbuzz is already in requirements.txt; if it is ever missing
    # the diary must still generate (unshaped) instead of crashing.
    try:
        pdf.set_text_shaping(True)
    except Exception:
        pass
    pdf.add_page()
    font = "Helvetica"
    if font_path and os.path.exists(font_path):
        pdf.add_font("Gujarati", "", font_path)
        font = "Gujarati"

    def _text(size, value, align="L", height=15, bold=False):
        pdf.set_font(font, "B" if bold and font == "Helvetica" else "",
                     size)
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(0, height, str(value), align=align)
        pdf.set_x(pdf.l_margin)

    _text(14, "ટૂર ડાયરી / માસિક કામગીરી (એન.એચ.એમ.)", align="C",
          height=20)
    _text(11, "માહે : " + str(month_title), align="R")
    pdf.ln(6)
    for label, value in (
            ("કર્મચારી/અધિકારીશ્રીનું નામ :-", full_name.upper()),
            ("હોદ્દો :-", designation),
            ("ટીમ :-", team_label),
            ("હેડક્વાર્ટર :-", "VISAVADAR"),
            ("કચેરી :-", "TALUKA HEALTH OFFICE")):
        pdf.set_font(font, "", 11)
        pdf.set_x(pdf.l_margin)
        pdf.cell(200, 15, label)
        pdf.set_font("Helvetica", "B", 11)
        pdf.multi_cell(0, 15, str(value))
        pdf.set_x(pdf.l_margin)
    pdf.ln(10)

    # Sr, Date, Day, Village, School/Anganwadi, Activity, Vehicle, Km
    widths = [28, 62, 62, 105, 120, 105, 48, 32]
    headers = ["ક્રમ", "તારીખ", "વાર", "મુલાકાત લીધેલ ગામનું નામ",
               "શાળા / આંગણવાડી", "કરવામાં આવેલ કામગીરી",
               "મુસાફરીનું વાહન", "કિ.મી."]

    def _wrapped_height(text, width, size=9):
        pdf.set_font(font, "", size)
        lines = pdf.multi_cell(width, 11, str(text), dry_run=True,
                               output="LINES")
        return max(len(lines), 1) * 11 + 4

    def _draw_row(values, size=9, fill=False, header=False):
        height = max(_wrapped_height(v, w, size)
                     for v, w in zip(values, widths))
        if pdf.get_y() + height > pdf.h - 42:
            pdf.add_page()
            if not header:
                _draw_row(headers, size=10, fill=True, header=True)
        x0, y0 = pdf.l_margin, pdf.get_y()
        pdf.set_font(font, "", size)
        if fill:
            pdf.set_fill_color(220, 220, 220)
        x = x0
        for value, width in zip(values, widths):
            pdf.rect(x, y0, width, height,
                     style="DF" if fill else "D")
            pdf.set_xy(x, y0 + 2)
            pdf.multi_cell(width, 11, str(value), align="C")
            x += width
        pdf.set_xy(x0, y0 + height)

    _draw_row(headers, size=10, fill=True, header=True)
    categories_by_date = {}
    for index, row in enumerate(rows, start=1):
        categories_by_date.setdefault(row["date"], []).append(
            row["category"])
        institution = " / ".join(
            part for part in (row["school"], row["awc"]) if part) or "—"
        activity = row["activity_raw"]
        if not activity:
            activity = ("AW/SCHOOL VISIT" if institution != "—"
                        else "—")
        _draw_row([
            str(index),
            row["date"].strftime("%d-%m-%Y"),
            row["date"].strftime("%A").upper(),
            row["village"] or "—",
            institution,
            activity,
            "—", "—",
        ])
    pdf.ln(14)

    counts = _tour_day_counts(categories_by_date)
    total_days = (end_date - start_date).days + 1
    summary_lines = [
        ("માસના કુલ દિવસો", total_days),
        ("પ્રવાસના દિવસો", counts["tour_days"]),
        ("કચેરી કામગીરીના દિવસો", counts["office_days"]),
        ("તાલીમ / મીટિંગના દિવસો",
         counts["training_meeting_days"]),
        ("જાહેર રજાના દિવસો", counts["holiday_days"]),
        ("રજાના દિવસો (CL / માંદગી / અન્ય)", counts["leave_days"]),
        ("નોંધાયેલા કુલ દિવસો", counts["recorded_days"]),
    ]
    for label, value in summary_lines:
        pdf.set_font(font, "", 10)
        pdf.cell(260, 16, label)
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(80, 16, str(value), ln=True)
    pdf.ln(8)
    _text(12, "પ્રમાણપત્ર", align="C", height=18)
    pdf.set_font(font, "", 10)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(0, 15,
                   "આથી પ્રમાણપત્ર આપવામાં આવે છે કે ઉક્ત ડાયરીમાં "
                   "દર્શાવેલ કામગીરીના દિવસો, CL, માંદગીની રજા, ખાસ "
                   "રજા, પગાર વિનાની રજા તેમજ કરવાની થતી કામગીરી "
                   "તેમના દ્વારા સંતોષકારક રીતે કરવામાં આવેલ છે અને "
                   "તેમની કામગીરી તથા તમામ રજાની નોંધ આ કચેરીના "
                   "રેકોર્ડ / HRMS સાથે સુસંગત છે, જેની ખાતરી બદલ આ "
                   "પ્રમાણપત્ર આપવામાં આવે છે.", align="J")
    pdf.ln(24)
    y = pdf.get_y()
    if seal_path and os.path.exists(seal_path):
        pdf.image(seal_path, x=80, y=y, w=50)
    if sign_path and os.path.exists(sign_path):
        pdf.image(sign_path, x=420, y=y, w=70)
    pdf.set_font(font, "", 10)
    pdf.text(80, y + 60, "કચેરીનો સિક્કો")
    pdf.text(420, y + 60, "કર્મચારી/અધિકારીની સહી")
    return bytes(pdf.output())


@st.cache_data(max_entries=1)
def _tour_load_cached(_sync_generation=0):
    """tour_plans values once per Sync generation. (header, rows, error)
    A failed load returns an error, never a fake empty table."""
    try:
        values = get_spreadsheet().worksheet(TOUR_TAB).get_all_values()
    except Exception as e:
        return [], [], str(e)
    if not values:
        return [], [], None
    header = [str(h).strip() for h in values[0]]
    return header, values[1:], None


def _tour_load_frame():
    header, values, error = _tour_load_cached(
        _module_sync_generation("1. Daily Tour Plan"))
    if error:
        _report_load_error("tour_plans", "tour plan table", error)
        return pd.DataFrame(), error
    return _tour_rows_frame(header, values), None


def _tour_canonical_display(variant_counts):
    """One display name for case variants of the same place.

    Prefer a mixed/Title-case variant (school master is often ALL
    CAPS, Anganwadi master often lower case); otherwise Title Case
    the most common variant. Source Sheet values are never changed.
    """
    if not variant_counts:
        return ""
    def _score(item):
        name, count = item
        mixed = any(c.islower() for c in name) and any(
            c.isupper() for c in name)
        return (mixed, count)
    best = max(variant_counts.items(), key=_score)[0]
    if best.isupper() or best.islower():
        return best.title()
    return best


def _tour_place_options(df_aw, df_students):
    """Canonical village -> schools / Anganwadis from the
    (team-filtered) master rosters already loaded for Module 1.

    Villages are keyed by normalised name, so 'AMBALA' (school
    master) and 'ambala' (Anganwadi master) become ONE dropdown
    entry whose school and Anganwadi lists are merged. Institution
    names are likewise de-duplicated case-insensitively.
    """
    raw = {}

    def _add(village, kind, institution):
        village = str(village or "").strip()
        if not village:
            return
        entry = raw.setdefault(_sr_norm_text(village), {
            "variants": {}, "schools": {}, "awcs": {}})
        entry["variants"][village] = entry["variants"].get(village, 0) + 1
        institution = str(institution or "").strip()
        if institution:
            bucket = entry[kind].setdefault(
                _sr_norm_text(institution), {})
            bucket[institution] = bucket.get(institution, 0) + 1

    if df_aw is not None and not df_aw.empty:
        village_col = _brief_col(df_aw, ["VILLAGE"])
        awc_col = _brief_col(df_aw, ["AWC Name"])
        if village_col and awc_col:
            for _, row in df_aw.iterrows():
                _add(row.get(village_col, ""), "awcs",
                     row.get(awc_col, ""))
    if df_students is not None and not df_students.empty:
        village_col = _brief_col(df_students, ["Village"])
        school_col = _brief_col(df_students, ["School"])
        if village_col and school_col:
            for _, row in df_students.iterrows():
                _add(row.get(village_col, ""), "schools",
                     row.get(school_col, ""))
    villages = {}
    for entry in raw.values():
        display = _tour_canonical_display(entry["variants"])
        villages[display] = {
            "schools": {_tour_canonical_display(c)
                        for c in entry["schools"].values()},
            "awcs": {_tour_canonical_display(c)
                     for c in entry["awcs"].values()},
        }
    return villages


def _m1_allowed_views(can_view_state_review):
    """Module 1 views for this user. Staff never get the State
    Review option, so its code/data never run for them."""
    views = ["📅 Daily Tour Plan"]
    if can_view_state_review:
        views.append("🏆 State Review Dashboard")
    return views


def _briefing_load_frames(user, selected_team=""):
    """Lazy briefing sources; only called on the briefing button.
    Returns (frames, errors) so load failure is never shown as empty."""
    errors = []
    daily_aw, daily_sch, _combined = get_daily_logs()
    if daily_aw.empty and daily_sch.empty:
        errors.append("daily screening logs loaded empty or failed "
                      "(see warning above if shown)")
    hbnc, hbnc_error = load_tab(
        "hbnc_screenings",
        _sync_generation=_tab_sync_generation("hbnc_screenings"))
    if hbnc_error:
        errors.append("hbnc_screenings could not load: " + hbnc_error)
    four_d, four_d_error = load_tab(
        "4d_list", _sync_generation=_tab_sync_generation("4d_list"))
    if four_d_error:
        errors.append("4d_list could not load: " + four_d_error)
    tour_frame, tour_error = _tour_load_frame()
    if tour_error:
        errors.append("tour_plans could not load: " + tour_error)
    frames = {
        "aw_master": globals().get("df_aw_master", pd.DataFrame()),
        "students": globals().get("df_all_students", pd.DataFrame()),
        "daily_aw": daily_aw, "daily_sch": daily_sch,
        "cmtc_referral": get_cmtc_referral_df(),
        "hbnc": hbnc, "four_d": four_d, "tour": tour_frame,
    }
    return frames, errors


def _briefing_for_selection(user, selected_team, village, school, awc):
    frames, errors = _briefing_load_frames(user, selected_team)
    teams = _tour_visible_teams(user, selected_team)
    result = _briefing_aggregate(
        frames, village=village, school=school, awc=awc,
        team_filter=teams)
    result["load_errors"] = errors
    return result


def _render_briefing(result, compact=False):
    """Bird-view cards + capped follow-up lists. No contact numbers."""
    for error in result.get("load_errors", []):
        st.warning("⚠️ Briefing source issue: " + str(error))
    place = " / ".join(part for part in (
        result.get("village"), result.get("school"),
        result.get("awc")) if part) or "Selected place"
    st.markdown(f"#### 🔭 Visit Briefing — {place}")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Target children", result["target"])
    c2.metric("Screened this FY", result["screened_fy"])
    c3.metric("Pending", result["pending"])
    c4.metric("Coverage", f"{result['coverage_pct']}%")
    if result["excess"]:
        st.caption(f"Screened exceeds roster target by "
                   f"{result['excess']} (roster may be outdated).")
    st.caption(
        f"FY from {result['fy_start'].strftime('%d-%m-%Y')} · "
        f"AW target {result['target_aw']} · School target "
        f"{result['target_school']} · Last screening "
        f"{result['last_screening_date'] or '—'} · Last tour "
        f"{result['last_tour_date'] or '—'} "
        f"({result['tour_visits']} tour entries)")
    if result["top_conditions"]:
        st.markdown("**Top conditions (unique children, latest record)**")
        st.dataframe(pd.DataFrame(
            result["top_conditions"],
            columns=["Condition", "Children"]),
            use_container_width=True, hide_index=True)
    sections = [
        ("🚨 Major birth defects / major conditions",
         result["major_defects"]),
        ("🩸 Moderate / severe anemia", result["anemia_mod_severe"]),
        ("⚖️ SAM / MAM (latest screening)", result["sam_mam"]),
        ("🏥 CMTC referral pending", result["referral_pending"]),
        ("👶 HBNC follow-up watch (age ≤ 42 days)",
         result["hbnc_followup"]),
    ]
    if compact:
        sections = sections[:4]
    for title, (entries, total) in sections:
        with st.expander(f"{title}: {total}"):
            if not entries:
                st.info("None recorded for this selection.")
                continue
            display = []
            for entry in entries:
                display.append({
                    "Child": entry.get("name", ""),
                    "Detail": entry.get("condition")
                              or entry.get("status", ""),
                    "Institution": entry.get("institution", ""),
                    "Date": entry.get("date")
                            or entry.get("visit_date") or "",
                    "Current status": entry.get("current_status", ""),
                })
            st.dataframe(pd.DataFrame(display),
                         use_container_width=True, hide_index=True)
            if total > len(entries):
                st.caption(f"Showing {len(entries)} of {total}.")
    if not compact:
        entries, total = result["hbnc_recent"]
        with st.expander(f"👶 Previous HBNC visits: {total}"):
            if entries:
                st.dataframe(pd.DataFrame([{
                    "Child": e["name"], "Visit date": e["visit_date"],
                    "DOB": e["dob"], "Disease/Defect": e["disease"],
                } for e in entries]), use_container_width=True,
                    hide_index=True)
            else:
                st.info("No HBNC visits recorded for this village.")
        with st.expander(
                f"⏳ Not screened this FY: "
                f"{result['unscreened_count']}"):
            if result["unscreened_names"]:
                st.write(", ".join(result["unscreened_names"]))
                if result["unscreened_count"] > len(
                        result["unscreened_names"]):
                    st.caption("Showing first "
                               f"{len(result['unscreened_names'])} names.")
            else:
                st.info("No unscreened roster children found.")


def _tour_save_entry(candidate, user):
    """Append one tour row + audit. Returns True on success."""
    row = [candidate[field] for field in TOUR_FIELDS]
    sheet_write_with_retry(
        lambda: get_spreadsheet().worksheet(TOUR_TAB).append_row(
            row, value_input_option="RAW"),
        "tour plan save")
    _tour_load_cached.clear()
    _auth_audit("tour_saved", module="1. Daily Tour Plan",
                details=f"{candidate['name']} | {candidate['Date']} | "
                        f"{candidate['Village']} | "
                        f"{candidate['tour_activity']}", user=user)
    _auth_flush_audit()
    return True


def _tour_verify_sheet_row(sheet_row, original_values):
    """Re-read the Sheet and confirm the row still holds the values
    the user saw, so an edit/delete never hits a shifted row."""
    values = get_spreadsheet().worksheet(TOUR_TAB).get_all_values()
    index = int(sheet_row) - 1
    if index < 1 or index >= len(values):
        return False, "Row no longer exists. Press Sync and retry."
    current = (list(values[index]) + [""] * len(TOUR_FIELDS))[
        :len(TOUR_FIELDS)]
    current = [str(v or "").strip() for v in current]
    original = [str(original_values.get(field, "")).strip()
                for field in TOUR_FIELDS]
    if current != original:
        return False, ("This entry changed in the Sheet since it was "
                       "loaded. Press Sync and retry.")
    return True, ""


def render_tour_plan_tab(current_user, selected_team):
    """Module 1 Daily Tour Plan tab (smart entry + briefing + diary)."""
    username = str(current_user.get("username", "")).strip().lower()
    preset = str(current_user.get("preset", ""))
    can_entry = _auth_can_use_tour_plan(current_user)
    tour_frame, _tour_error = _tour_load_frame()
    df_aw = globals().get("df_aw", pd.DataFrame())
    df_students = globals().get("df_students", pd.DataFrame())
    places = _tour_place_options(df_aw, df_students)

    # ---------- Entry ----------
    selected_village = ""
    selected_school = ""
    selected_awc = ""
    if can_entry:
        st.markdown("#### 🗺️ Manage Daily Tour Plan")
        if preset == "Super Admin":
            staff_options = [u for u in TOUR_STAFF
                             if TOUR_STAFF[u]["preset"] not in
                             ("THO", "CMTC")]
            entry_username = st.selectbox(
                "Staff member", staff_options,
                index=staff_options.index("nihar")
                if "nihar" in staff_options else 0,
                format_func=lambda u: (
                    f"{TOUR_STAFF[u]['full_name']} "
                    f"({TOUR_STAFF[u]['preset']}, "
                    f"Team {TOUR_STAFF[u]['team']})"),
                key="tour_entry_staff")
        else:
            entry_username = username
            info = _tour_staff_info(username)
            st.info(f"👤 {info.get('full_name', username)} · "
                    f"{info.get('designation', preset)} · "
                    f"Team {info.get('team', '')} (auto-filled from "
                    f"your login)")
        c1, c2 = st.columns(2)
        with c1:
            tour_date = st.date_input("Tour Date", key="tour_entry_date")
            activity = st.selectbox("Activity", TOUR_ACTIVITIES,
                                    key="tour_entry_activity")
            activity_detail = st.text_input(
                "Detail (optional, e.g. meeting name)",
                key="tour_entry_detail")
        with c2:
            village_options = ["-- Select village --"] + sorted(
                places) + ["Other (type manually)"]
            village_choice = st.selectbox(
                "Village", village_options, key="tour_entry_village")
            if village_choice == "Other (type manually)":
                selected_village = st.text_input(
                    "Village name", key="tour_entry_village_manual")
            elif village_choice != "-- Select village --":
                selected_village = village_choice
            place = places.get(selected_village,
                               {"schools": set(), "awcs": set()})
            school_options = ["-- No school --"] + sorted(
                place["schools"]) + ["Other (type manually)"]
            school_choice = st.selectbox(
                "Target School (optional)", school_options,
                key="tour_entry_school")
            if school_choice == "Other (type manually)":
                selected_school = st.text_input(
                    "School name", key="tour_entry_school_manual")
            elif school_choice != "-- No school --":
                selected_school = school_choice
            awc_options = ["-- No Anganwadi --"] + sorted(
                place["awcs"]) + ["Other (type manually)"]
            awc_choice = st.selectbox(
                "Target Anganwadi (optional)", awc_options,
                key="tour_entry_awc")
            if awc_choice == "Other (type manually)":
                selected_awc = st.text_input(
                    "Anganwadi name", key="tour_entry_awc_manual")
            elif awc_choice != "-- No Anganwadi --":
                selected_awc = awc_choice

        if selected_village or selected_school or selected_awc:
            if st.button("🔭 Show Visit Briefing for this place",
                         key="tour_briefing_button"):
                with st.spinner("Building visit briefing..."):
                    st.session_state["tour_briefing_result"] = \
                        _briefing_for_selection(
                            current_user, selected_team,
                            selected_village, selected_school,
                            selected_awc)
                    st.session_state["tour_briefing_key"] = (
                        selected_village, selected_school, selected_awc)
            if st.session_state.get("tour_briefing_key") == (
                    selected_village, selected_school, selected_awc) \
                    and st.session_state.get("tour_briefing_result"):
                _render_briefing(
                    st.session_state["tour_briefing_result"])

        activity_value = activity
        if activity == "Other" and activity_detail.strip():
            activity_value = activity_detail.strip()
        elif activity_detail.strip():
            activity_value = f"{activity}: {activity_detail.strip()}"
        candidate = {
            "name": _tour_staff_info(entry_username).get(
                "legacy_name", entry_username),
            "Date": tour_date.strftime("%d-%m-%Y"),
            "Village": selected_village.strip(),
            "School": selected_school.strip(),
            "Anganwadi": selected_awc.strip(),
            "tour_activity": activity_value,
        }
        pending = st.session_state.get("tour_pending_duplicate")
        if st.button("💾 Save Tour Plan", type="primary",
                     key="tour_save_button"):
            if activity not in ("Leave", "Holiday", "Office Work") \
                    and not candidate["Village"]:
                st.error("⚠️ Please select a village for this activity.")
            else:
                existing = []
                if not tour_frame.empty:
                    existing = tour_frame.to_dict("records")
                duplicates = _tour_find_duplicates(existing, candidate)
                if duplicates:
                    st.session_state["tour_pending_duplicate"] = candidate
                    st.warning(
                        f"⚠️ {len(duplicates)} similar entry already "
                        f"exists for {candidate['name']} on "
                        f"{candidate['Date']} at "
                        f"{candidate['Village'] or '—'} "
                        f"({duplicates[0].get('tour_activity', '')}). "
                        f"Save again only if this is a second visit.")
                else:
                    try:
                        _tour_save_entry(candidate, current_user)
                        st.success(
                            f"✅ Tour Plan for "
                            f"{candidate['Village'] or activity} saved!")
                        st.rerun()
                    except Exception as e:
                        st.error(f"❌ Could not save! Error: {e}")
        if pending:
            pc1, pc2 = st.columns(2)
            with pc1:
                if st.button("Save anyway (second visit)",
                             key="tour_save_anyway"):
                    try:
                        _tour_save_entry(pending, current_user)
                        st.session_state.pop(
                            "tour_pending_duplicate", None)
                        st.success("✅ Tour Plan saved!")
                        st.rerun()
                    except Exception as e:
                        st.error(f"❌ Could not save! Error: {e}")
            with pc2:
                if st.button("Cancel", key="tour_save_cancel"):
                    st.session_state.pop("tour_pending_duplicate", None)
                    st.rerun()
    else:
        st.info("View-only access: tour entry is disabled for your "
                "role. You can view tour plans and monthly summary "
                "below, and use the State Review Dashboard view above.")
        # THO/Viewer briefing by village selection.
        village_options = ["-- Select village --"] + sorted(places)
        village_choice = st.selectbox(
            "Village for Visit Briefing", village_options,
            key="tour_viewer_village")
        if village_choice != "-- Select village --":
            if st.button("🔭 Show Visit Briefing",
                         key="tour_viewer_briefing_button"):
                with st.spinner("Building visit briefing..."):
                    st.session_state["tour_briefing_result"] = \
                        _briefing_for_selection(
                            current_user, selected_team, village_choice,
                            "", "")
                    st.session_state["tour_briefing_key"] = (
                        village_choice, "", "")
            if st.session_state.get("tour_briefing_key") == (
                    village_choice, "", "") and st.session_state.get(
                        "tour_briefing_result"):
                _render_briefing(
                    st.session_state["tour_briefing_result"])

    # ---------- Today / week view ----------
    st.divider()
    st.subheader("📅 Tour Plans")
    if tour_frame.empty:
        st.info("No tour plans loaded yet. If entries exist in the "
                "Sheet, press 🔄 Sync Latest Cloud Data.")
    else:
        visible = tour_frame[tour_frame["_username"].map(
            lambda u: _tour_row_visible(current_user, u,
                                        selected_team))].copy()
        today = datetime.date.today()
        week_start = today - datetime.timedelta(days=today.weekday())
        week_end = week_start + datetime.timedelta(days=6)
        view = st.radio(
            "Show", ["Today", "This week", "This month", "All"],
            index=1, horizontal=True, key="tour_view_range")
        if view == "Today":
            shown = visible[visible["_date"] == today]
        elif view == "This week":
            shown = visible[visible["_date"].map(
                lambda d: bool(d) and week_start <= d <= week_end)]
        elif view == "This month":
            shown = visible[visible["_date"].map(
                lambda d: bool(d) and d.year == today.year
                and d.month == today.month)]
        else:
            shown = visible
        fc1, fc2, fc3 = st.columns(3)
        with fc1:
            staff_filter = st.selectbox(
                "Staff", ["All visible staff"] + sorted(
                    {u for u in visible["_username"] if u}),
                format_func=lambda u: u if u == "All visible staff"
                else _tour_staff_info(u).get("full_name", u),
                key="tour_filter_staff")
        with fc2:
            activity_filter = st.selectbox(
                "Activity", ["All activities"] + TOUR_ACTIVITIES
                + ["Unrecorded"], key="tour_filter_activity")
        with fc3:
            search_word = st.text_input(
                "🔍 Search village / school / Anganwadi",
                key="tour_filter_search")
        if staff_filter != "All visible staff":
            shown = shown[shown["_username"] == staff_filter]
        if activity_filter != "All activities":
            shown = shown[shown["_category"] == activity_filter]
        if search_word.strip():
            needle = _sr_norm_text(search_word)
            shown = shown[shown.apply(
                lambda r: needle in _sr_norm_text(
                    f"{r['Village']} {r['School']} {r['Anganwadi']}"),
                axis=1)]
        shown = shown.sort_values(
            by=["_date", "name"], ascending=[False, True],
            na_position="last")
        st.caption(f"{len(shown)} entries"
                   + (" (showing first 200)" if len(shown) > 200
                      else ""))
        if shown.empty:
            st.info("No tour entries for this selection.")
        else:
            st.dataframe(
                shown.head(200)[["name", "Date", "Village", "School",
                                 "Anganwadi", "tour_activity",
                                 "_category"]].rename(columns={
                                     "_category": "Category"}),
                use_container_width=True, hide_index=True)

        # ---------- Edit / delete ----------
        editable = visible[visible.apply(
            lambda r: _tour_can_edit(current_user, r["_username"],
                                     r["_date"]), axis=1)]
        if can_entry and not editable.empty:
            with st.expander("✏️ Edit / delete an entry"):
                editable = editable.sort_values(
                    by="_date", ascending=False, na_position="last")
                options = list(editable["_sheet_row"])
                labels = {
                    int(r["_sheet_row"]): (
                        f"{r['Date']} · {r['name']} · "
                        f"{r['Village'] or '—'} · "
                        f"{r['tour_activity'] or '—'}")
                    for _, r in editable.iterrows()}
                chosen_row = st.selectbox(
                    "Entry", options,
                    format_func=lambda v: labels.get(int(v), str(v)),
                    key="tour_edit_row")
                original = editable[
                    editable["_sheet_row"] == chosen_row].iloc[0]
                original_values = {field: original[field]
                                   for field in TOUR_FIELDS}
                ec1, ec2 = st.columns(2)
                with ec1:
                    edit_date = st.date_input(
                        "Date", value=original["_date"] or today,
                        key="tour_edit_date")
                    edit_village = st.text_input(
                        "Village", value=original["Village"],
                        key="tour_edit_village")
                    edit_school = st.text_input(
                        "School", value=original["School"],
                        key="tour_edit_school")
                with ec2:
                    edit_awc = st.text_input(
                        "Anganwadi", value=original["Anganwadi"],
                        key="tour_edit_awc")
                    current_category = original["_category"]
                    edit_activity = st.selectbox(
                        "Activity", TOUR_ACTIVITIES,
                        index=TOUR_ACTIVITIES.index(current_category)
                        if current_category in TOUR_ACTIVITIES else 9,
                        key="tour_edit_activity")
                    edit_detail = st.text_input(
                        "Detail (optional)", key="tour_edit_detail")
                if st.button("💾 Save edit", key="tour_edit_save"):
                    ok, message = _tour_verify_sheet_row(
                        chosen_row, original_values)
                    if not ok:
                        st.error("❌ " + message)
                    else:
                        activity_value = edit_activity
                        if edit_activity == "Other" \
                                and edit_detail.strip():
                            activity_value = edit_detail.strip()
                        elif edit_detail.strip():
                            activity_value = (
                                f"{edit_activity}: "
                                f"{edit_detail.strip()}")
                        new_values = [
                            original["name"],
                            edit_date.strftime("%d-%m-%Y"),
                            edit_village.strip(), edit_school.strip(),
                            edit_awc.strip(), activity_value]
                        try:
                            ws = get_spreadsheet().worksheet(TOUR_TAB)
                            sheet_write_with_retry(
                                lambda: ws.update(
                                    range_name=(
                                        f"A{int(chosen_row)}:"
                                        f"F{int(chosen_row)}"),
                                    values=[new_values],
                                    value_input_option="RAW"),
                                "tour plan edit")
                            _tour_load_cached.clear()
                            _auth_audit(
                                "tour_edited",
                                module="1. Daily Tour Plan",
                                details=(
                                    f"row {int(chosen_row)} | "
                                    f"{original['name']} | "
                                    f"{original['Date']} -> "
                                    f"{new_values[1]} | "
                                    f"{new_values[2]} | "
                                    f"{activity_value}"),
                                user=current_user)
                            _auth_flush_audit()
                            st.success("✅ Entry updated!")
                            st.rerun()
                        except Exception as e:
                            st.error(f"❌ Could not edit! Error: {e}")
                if _tour_can_delete(current_user):
                    st.divider()
                    confirm_delete = st.checkbox(
                        "I confirm delete of this entry (Admin only)",
                        key="tour_delete_confirm")
                    if st.button("🗑️ Delete entry",
                                 key="tour_delete_button"):
                        if not confirm_delete:
                            st.warning("Tick the confirmation first.")
                        else:
                            ok, message = _tour_verify_sheet_row(
                                chosen_row, original_values)
                            if not ok:
                                st.error("❌ " + message)
                            else:
                                try:
                                    ws = get_spreadsheet().worksheet(
                                        TOUR_TAB)
                                    sheet_write_with_retry(
                                        lambda: ws.delete_rows(
                                            int(chosen_row)),
                                        "tour plan delete")
                                    _tour_load_cached.clear()
                                    _auth_audit(
                                        "tour_deleted",
                                        module="1. Daily Tour Plan",
                                        details=(
                                            f"row {int(chosen_row)} | "
                                            f"{original['name']} | "
                                            f"{original['Date']} | "
                                            f"{original['Village']} | "
                                            f"{original['tour_activity']}"),
                                        user=current_user)
                                    _auth_flush_audit()
                                    st.success("✅ Entry deleted!")
                                    st.rerun()
                                except Exception as e:
                                    st.error(
                                        f"❌ Could not delete! "
                                        f"Error: {e}")

    # ---------- Monthly summary (Admin / THO) ----------
    if preset in ("Super Admin", "THO"):
        st.divider()
        st.subheader("📊 Monthly Tour Summary")
        today = datetime.date.today()
        month_options = []
        year, month = today.year, today.month
        for _ in range(12):
            month_options.append((year, month))
            month -= 1
            if month == 0:
                month, year = 12, year - 1
        chosen_month = st.selectbox(
            "Month", month_options,
            format_func=lambda ym: datetime.date(
                ym[0], ym[1], 1).strftime("%B %Y"),
            key="tour_summary_month")
        summary = _tour_monthly_summary(
            tour_frame, chosen_month[0], chosen_month[1])
        if not summary:
            st.info("No tour entries in this month.")
        else:
            st.dataframe(pd.DataFrame([{
                "Staff": entry["name"], "Team": entry["team"],
                "Entries": entry["entries"],
                "Tour days": entry["tour_days"],
                "Office days": entry["office_days"],
                "Training/Meeting": entry["training_meeting_days"],
                "Leave": entry["leave_days"],
                "Holiday": entry["holiday_days"],
                "Villages": entry["villages"],
                "Institutions": entry["institutions"],
            } for entry in summary.values()]),
                use_container_width=True, hide_index=True)

    # ---------- Diary PDF (Super Admin only) ----------
    if _tour_can_generate_diary(current_user):
        st.divider()
        st.markdown("#### 🖨️ Monthly Tour Diary (Gujarati PDF)")
        st.caption("Restricted: Super Admin only.")
        diary_targets = [u for u in TOUR_STAFF
                         if TOUR_STAFF[u]["preset"] not in
                         ("THO", "CMTC")]
        dc1, dc2, dc3 = st.columns(3)
        with dc1:
            diary_target = st.selectbox(
                "Staff member", diary_targets,
                format_func=lambda u: (
                    f"{TOUR_STAFF[u]['full_name']} "
                    f"({TOUR_STAFF[u]['designation']})"),
                key="tour_diary_staff")
        with dc2:
            diary_month_title = st.text_input(
                "Report Month Title",
                value=datetime.date.today().strftime(
                    "%B %Y").upper(),
                key="tour_diary_month_title")
        with dc3:
            today = datetime.date.today()
            diary_range = st.date_input(
                "Date Range (Start - End)",
                [today.replace(day=1), today],
                key="tour_diary_range")
        if st.button("📄 Generate Gujarati Monthly Diary PDF",
                     type="primary", key="tour_diary_generate"):
            if not _tour_can_generate_diary(current_user,
                                            diary_target):
                st.error("🚫 You cannot generate a diary for this "
                         "staff member.")
            elif len(diary_range) != 2:
                st.warning("⚠️ Please select BOTH start and end date!")
            else:
                start_date, end_date = diary_range
                rows = _tour_diary_rows(tour_frame, diary_target,
                                        start_date, end_date)
                if not rows:
                    st.warning(
                        f"No tour data for "
                        f"{TOUR_STAFF[diary_target]['full_name']} "
                        f"between {start_date.strftime('%d-%m-%Y')} "
                        f"and {end_date.strftime('%d-%m-%Y')}.")
                else:
                    try:
                        pdf_bytes = _tour_build_diary_pdf(
                            rows, diary_target, diary_month_title,
                            start_date, end_date,
                            font_path="NotoSansGujarati-Regular.ttf",
                            seal_path="SEAL.jpeg",
                            sign_path="sign.jpg")
                        st.session_state["tour_diary_pdf"] = pdf_bytes
                        st.session_state["tour_diary_filename"] = (
                            f"Tour_Diary_{diary_target}_"
                            f"{start_date.strftime('%Y-%m-%d')}_to_"
                            f"{end_date.strftime('%Y-%m-%d')}.pdf")
                        _auth_audit(
                            "tour_diary_pdf",
                            module="1. Daily Tour Plan",
                            details=(
                                f"for {diary_target} | "
                                f"{start_date} to {end_date} | "
                                f"{len(rows)} rows"),
                            user=current_user)
                        _auth_flush_audit()
                        st.success(
                            f"✅ Diary generated for "
                            f"{TOUR_STAFF[diary_target]['full_name']} "
                            f"({len(rows)} entries).")
                    except Exception as e:
                        st.error(f"🚨 Error generating PDF: {e}")
        if st.session_state.get("tour_diary_pdf"):
            st.download_button(
                "⬇️ Download Official Tour Diary PDF",
                data=st.session_state["tour_diary_pdf"],
                file_name=st.session_state.get(
                    "tour_diary_filename", "Tour_Diary.pdf"),
                mime="application/pdf", key="tour_diary_download")



# Tabs whose code depends on a TEAM-like column (team filtering).
_TEAM_COLUMN_TABS = {"df_aw_master", "df_all_students"}

def _check_tab_schema(var_name, tab_name, df):
    """Warn (never stop) if a loaded tab's headers look renamed/broken.

    Checks only what the code actually depends on: non-blank, unique
    headers, and a TEAM-like column on the two master tabs. Exact
    expected header names are NOT hardcoded, so legitimate Sheet
    columns are never flagged.
    """
    if df.empty:
        return
    headers = [str(c).strip() for c in df.columns]
    problems = []
    if not any(headers):
        problems.append("all headers are blank")
    blanks = headers.count("")
    if blanks:
        problems.append(f"{blanks} blank header(s)")
    dupes = sorted({h for h in headers if h and headers.count(h) > 1})
    if dupes:
        problems.append(f"duplicate header(s): {', '.join(dupes)}")
    if var_name in _TEAM_COLUMN_TABS and not any(
        "team" in h.lower() for h in headers
    ):
        problems.append("no TEAM column found (team filtering will not work)")
    if problems:
        st.sidebar.warning(
            f"⚠️ Sheet tab '{tab_name}' header check: "
            + "; ".join(problems)
            + ". Please check the Google Sheet headers."
        )

# Lazy-load fix: previously load_all_data() fetched all 12 worksheets
# (incl. all students) on every cold start, before the menu was chosen --
# even for CMTC users who only need Module 16. Now each worksheet is
# fetched on demand, only when the selected module needs it, and cached
# per tab. max_entries=6 bounds retained frames (largest module needs 4);
# NO ttl is added, so there is no mid-session auto-refresh: data refreshes
# only via the manual "Sync Latest Cloud Data" button (which clears all
# data caches, exactly as before) or existing clears after saves.
# Login/session_state is untouched by this change.
# Note: "ANEMIA" (df_anemia) and "hbnc_screenings" (df_hbnc) were loaded
# at boot but never used by any module (Modules 5/7 fetch their own data),
# so they are no longer fetched at all; the names stay as empty frames.
TAB_SOURCES = {
    "df_4d": "4d_list",
    "df_directory": "ALL SCHOOL DETAILS",
    "df_aw_contacts": "aw_master_directory",
    "df_staff": "master_staff_directory",
    "df_aw_master": "aw new data",
    "df_all_students": "1240315 ALL STUDENTS NAMES",
    "df_q_perf": "Q_Performance",
    "df_q_loc": "Q_Location_4D",
    "df_q_demo": "Q_Demo_4D",
    "df_team_4d": "Team_4D_Report",
    "df_facility_mapping": "facility_mapping",
}

# Which boot worksheets each module actually uses (verified by tracing
# every df_* reference per module). Modules not listed / empty tuples
# fetch their own tabs inside the module, as they already did.
MODULE_TABS = {
    "1. Daily Tour Plan": ("df_aw_master", "df_all_students"),
    "2. Child Screening": ("df_aw_master", "df_all_students"),
    "3. 4D Defect Registry": ("df_4d", "df_directory", "df_aw_master"),
    "4. Visual Analysis": ("df_q_perf", "df_q_loc", "df_q_demo", "df_team_4d"),
    "5. HBNC Newborn Visit": ("df_facility_mapping",),
    "6. Success Story Builder": (),
    "7. Anemia Tracker": (),
    "8. School Directory": ("df_directory",),
    "9. Anganwadi Directory": ("df_aw_contacts", "df_aw_master"),
    "10. Staff Directory": ("df_staff",),
    "11. Annual FY Planner": ("df_aw_master", "df_all_students"),
    "12. Automated State Report": ("df_aw_master", "df_all_students"),
    "13. Offline Batch Sync": (),
    "14. TECHO Automation Control Centre": ("df_facility_mapping",),
    "15. Clinical Follow-up & IFA Command Centre": ("df_facility_mapping",),
    "16. CMTC Ward & Recovery Centre": (),
    "17. Facility Assessment & NQAS Readiness": ("df_aw_master", "df_all_students",
                      "df_facility_mapping", "df_directory"),
    "18. User Activity (Admin)": (),
}

def _load_tab_uncached(tab_name):
    """Fetch ONE worksheet (same parsing/429-retry as the old boot loader)."""
    sheet = get_spreadsheet()
    retries = 3
    for attempt in range(retries):
        try:
            df = pd.DataFrame(sheet.worksheet(tab_name).get_all_records()).astype(str)
            # Force all column headers to strings before stripping spaces,
            # so an integer header from Google Sheets cannot crash the app.
            df.columns = df.columns.astype(str).str.strip()
            time.sleep(1.5)  # Keeps Google from blocking us on tab fetches
            return df, None
        except Exception as e:
            error_msg = str(e)
            if '429' in error_msg or 'RESOURCE_EXHAUSTED' in error_msg:
                if attempt < retries - 1:
                    time.sleep(5)
                    continue
            return pd.DataFrame(), error_msg


@st.cache_data(max_entries=6)
def load_tab(tab_name, _sync_generation=0):
    """Cached tab fetch. _sync_generation is part of the cache key:
    bumping it refetches only that tab for this session."""
    return _load_tab_uncached(tab_name)


@st.cache_data(max_entries=6)
def _nb_load_tab(tab_name):
    """Module 5 tab fetch with its OWN shared cache.

    Registry/contacts are written by one login (Admin import, ANM
    contact) and read by another (ANM queue). A per-session
    generation bump cannot invalidate another session's cached copy,
    so Module 5 writes/Sync clear THIS cache explicitly
    (clear_module_caches) and every session refetches on next rerun.
    No TTL: refresh still happens only on write or manual Sync."""
    return _load_tab_uncached(tab_name)


try:
    spreadsheet = get_spreadsheet()
except Exception as e:
    if "429" in str(e) or "Quota exceeded" in str(e):
        st.error("🚦 Whoa there! Google is enforcing a speed limit. Please wait exactly 60 seconds and refresh the page!")
        st.stop()
    else:
        st.error(f"An error occurred while loading data: {e}")
        st.stop()

# Login gate: per-user username + PIN (legacy shared password is
# emergency fallback only). Nothing below renders before login.
if not auth_gate():
    st.stop()
current_user = st.session_state.get("auth_user", {})
current_role = _auth_legacy_role(current_user)

# Globals start empty and are filled by load_module_data() below, after
# the sidebar menu choice is known. df_aw / df_students are the
# team-filtered aliases of the master frames, exactly as before;
# df_aw_master / df_all_students themselves stay unfiltered.
df_4d = df_anemia = df_directory = df_aw_contacts = df_staff = pd.DataFrame()
df_aw_master = df_all_students = df_q_perf = df_q_loc = pd.DataFrame()
df_q_demo = df_team_4d = df_hbnc = pd.DataFrame()
df_facility_mapping = pd.DataFrame()
df_aw = df_students = df_schools = pd.DataFrame()
selected_team = "District Admin (All Teams)"
today_stats_placeholder = None

def _tab_sync_generation(tab_name):
    """Per-session generation counter for one worksheet tab."""
    return st.session_state.get("_tab_sync_generations", {}).get(tab_name, 0)

def _module_sync_generation(menu_choice):
    """Per-session generation counter for a module's own cached loaders."""
    return st.session_state.get("_module_sync_generations", {}).get(menu_choice, 0)

# ==========================================
# MODULE 2 CYCLE ENGINE (Phase 1)
# AW: Cycle 1 = 1 Apr-30 Sep, Cycle 2 = 1 Oct-31 Mar (twice/year).
# School: once/year, 1 Apr-31 Mar. Historical rows are never deleted;
# cycle windows only decide what counts as screened THIS cycle.
# ==========================================
def _m2_cycle_window(category, on_date=None):
    """Return dict(label, start, end, fy_label) for the active cycle."""
    on_date = on_date or datetime.date.today()
    is_aw = "Anganwadi" in str(category)
    if on_date.month >= 4:
        fy_start = datetime.date(on_date.year, 4, 1)
    else:
        fy_start = datetime.date(on_date.year - 1, 4, 1)
    fy_end = datetime.date(fy_start.year + 1, 3, 31)
    fy_label = "FY {}-{}".format(fy_start.year, str(fy_start.year + 1)[-2:])
    if not is_aw:
        return {"label": "School {}".format(fy_label),
                "start": fy_start, "end": fy_end, "fy_label": fy_label}
    if 4 <= on_date.month <= 9:
        return {"label": "AW Cycle 1 {}".format(fy_label),
                "start": fy_start,
                "end": datetime.date(fy_start.year, 9, 30),
                "fy_label": fy_label}
    cycle2_start = datetime.date(fy_start.year, 10, 1)
    return {"label": "AW Cycle 2 {}".format(fy_label),
            "start": cycle2_start, "end": fy_end, "fy_label": fy_label}


def _m2_parse_date(value):
    """Parse a Sheet date cell; return date or None (never guess)."""
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d",
                "%d-%m-%y", "%d/%m/%y"):
        try:
            return datetime.datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def _m2_in_cycle(value, window):
    parsed = value if isinstance(value, datetime.date) else _m2_parse_date(value)
    return bool(parsed and window["start"] <= parsed <= window["end"])


def _m2_allowed_views(user):
    """Module 2 views for a user; Pharmacist keeps full screening."""
    if "2. Child Screening" not in _auth_allowed_modules(user):
        return []
    return ["🩺 Child Screening", "🏫 Institution Coverage"]


# ==========================================
# MODULE 2 PERMISSIONS + AUDIT (Phase 2)
# Enforced in code BEFORE every write, not only by hiding UI.
# Super Admin: both teams, all actions incl. delete/export.
# MO/ANM/Pharmacist: full screening save/edit/register/absent/
# referral in OWN team only (Pharmacist explicitly allowed by
# Nihar 27 Dec 2026). Export: Admin + MO own team only.
# Delete screening/roster: Super Admin only, with confirmation.
# Edit: own-team entries from the last 31 days; Admin any date.
# THO/Viewer/CMTC: no Module 2 entry. Legacy Admin = full,
# legacy CMTC = none (disable legacy login after rollout).
# Audit details carry institution/date/classification label/count
# only: never child name, contact, or health values.
# ==========================================
M2_EDIT_RECENT_DAYS = 31
_M2_STAFF_PRESETS = ("MO", "ANM", "Pharmacist")
_M2_WRITE_ACTIONS = ("save", "edit", "register", "absent",
                     "absent_bulk", "referral")
_M2_CLASS_LABELS = ("SAM", "MAM", "Normal", "Not assessed",
                    "Severe Anemia", "Moderate Anemia", "Mild Anemia",
                    "Not done", "Invalid", "ABSENT", "SCREENED")


def _m2_preset(user):
    return str((user or {}).get("preset", "")).strip()


def _m2_team_id(value):
    """Normalise TEAM-1240315 / 1240315 / ALL to an id or ''."""
    text = str(value or "").strip().upper().replace("TEAM-", "")
    return text if text in ("1240315", "1240309") else ""


def _m2_user_team(user):
    return _m2_team_id((user or {}).get("team", ""))


def _m2_allowed_teams(user, selected_team=""):
    """Teams this user may act in. Admin: selected team or both.
    Staff: own team only, whatever the selector says. Others: none."""
    preset = _m2_preset(user)
    if preset == "Super Admin":
        chosen = _m2_team_id(selected_team)
        return {chosen} if chosen else {"1240315", "1240309"}
    if preset in _M2_STAFF_PRESETS:
        own = _m2_user_team(user)
        return {own} if own else set()
    return set()


def _m2_can_bulk_record(user):
    """Bulk record-based screening is Super Admin only (Nihar,
    30 Dec 2026). Staff keep normal Present screening entry."""
    return _m2_preset(user) == "Super Admin"


def _m2_can(user, action, team="", row_date=None, today=None):
    """Single permission gate for Module 2. Pure + unit-tested."""
    preset = _m2_preset(user)
    action = str(action or "").strip().lower()
    team_id = _m2_team_id(team)
    if preset == "Super Admin":
        return action in ("view", "export", "delete",
                          "bulk_record") + _M2_WRITE_ACTIONS
    if preset not in _M2_STAFF_PRESETS:
        return False
    own = _m2_user_team(user)
    if not own:
        return False
    # A named team must be the staff member's own team. An unnamed
    # team is resolved by the caller from the roster before writing;
    # _m2_guard_write refuses writes whose team cannot be proven.
    if team_id and team_id != own:
        return False
    if action == "view":
        return True
    if action == "export":
        return preset == "MO"
    if action in ("delete", "bulk_record"):
        return False
    if action not in _M2_WRITE_ACTIONS:
        return False
    if action == "edit":
        parsed = row_date if isinstance(row_date, datetime.date) \
            else _m2_parse_date(row_date)
        if parsed is None:
            return False
        today = today or datetime.date.today()
        return parsed >= today - datetime.timedelta(
            days=M2_EDIT_RECENT_DAYS)
    return True


def _m2_institution_teams(category, institution, aw_master=None,
                          student_master=None):
    """Teams owning this institution in the unfiltered masters.
    Normalised name match; returns a set of team ids (may be empty
    for a brand-new institution, or both teams if the same name
    exists in both - daily logs carry no team column, so that
    ambiguity must be resolved by team selection before writing)."""
    frame = aw_master if "Anganwadi" in str(category) \
        else student_master
    inst_col = "AWC Name" if "Anganwadi" in str(category) else "School"
    teams = set()
    if frame is None or getattr(frame, "empty", True):
        return teams
    if inst_col not in frame.columns:
        return teams
    team_col = next((c for c in frame.columns
                     if "team" in str(c).strip().lower()), None)
    if not team_col:
        return teams
    target = " ".join(str(institution or "").strip().lower().split())
    names = (frame[inst_col].astype(str).str.strip().str.lower()
             .str.replace(r"\s+", " ", regex=True))
    for value in frame.loc[names == target, team_col].unique():
        team_id = _m2_team_id(value)
        if team_id:
            teams.add(team_id)
    return teams


def _m2_context_team(user, selected_team, category, institution,
                     aw_master=None, student_master=None):
    """Resolve the one team a write belongs to, or '' if unproven.
    Staff: own team, and the institution must belong to it (or be
    new/unknown in the master). Admin: selected team, else the
    institution's unique master team; ambiguous both-team names
    require selecting a team first."""
    preset = _m2_preset(user)
    owners = _m2_institution_teams(category, institution,
                                   aw_master, student_master)
    if preset in _M2_STAFF_PRESETS:
        own = _m2_user_team(user)
        if owners and own not in owners:
            return ""
        return own
    if preset == "Super Admin":
        chosen = _m2_team_id(selected_team)
        if chosen:
            return chosen if not owners or chosen in owners else ""
        return owners.pop() if len(owners) == 1 else ""
    return ""


M2_SOURCE_PRESENT = "Present"
M2_SOURCE_AWW = "AWW Record"
M2_SOURCE_SCHOOL = "School Record"
M2_SOURCE_ABSENT = "Absent-Follow-up"
M2_SOURCE_PREVIOUS = "Previous Record"
# Rows screened before Entry_Source existed (blank/'Online Entry'):
# covered, but nobody recorded whether child was present or values
# came from a record. Never guess Present for them.
M2_SOURCE_UNKNOWN = "Screened (source not recorded)"
M2_RECORD_SOURCES = (M2_SOURCE_AWW, M2_SOURCE_SCHOOL)
M2_ENTRY_SOURCES = (M2_SOURCE_PRESENT, M2_SOURCE_AWW,
                    M2_SOURCE_SCHOOL, M2_SOURCE_ABSENT,
                    M2_SOURCE_PREVIOUS)


def _m2_record_source(category=""):
    """Record-based source for this institution type: Anganwadi
    values come from AWW/Poshan record, school values from school
    record. Never label a school entry as AWW Record."""
    return (M2_SOURCE_AWW if "Anganwadi" in str(category)
            else M2_SOURCE_SCHOOL)


def _m2_source_display(source, category=""):
    """User-facing label for a canonical entry source."""
    if source in M2_RECORD_SOURCES:
        return "Screened - " + _m2_record_source(category)
    return {
        M2_SOURCE_PRESENT: "Screened - Present",
        M2_SOURCE_ABSENT: "Absent - Follow-up",
        M2_SOURCE_PREVIOUS: "Previous Record (reference only)",
        M2_SOURCE_UNKNOWN: M2_SOURCE_UNKNOWN,
    }.get(source, M2_SOURCE_UNKNOWN)


def _m2_source_label(value="", status=""):
    """Canonical entry source. Absent status always wins; rows from
    before Entry_Source existed ('Online Entry'/blank) are
    'Screened (source not recorded)', never guessed Present."""
    text = " ".join(str(value or "").strip().lower().split()).replace(" - ", "-")
    if str(status or "").strip().upper() == "ABSENT" or \
            text in ("absent", "absent-follow-up", "absent follow-up"):
        return M2_SOURCE_ABSENT
    if text in ("present", "screened-present", "screened present"):
        return M2_SOURCE_PRESENT
    if text in ("aww record", "screened-aww record", "aww",
                "anganwadi worker record"):
        return M2_SOURCE_AWW
    if text in ("school record", "screened-school record",
                "school"):
        return M2_SOURCE_SCHOOL
    if text in ("previous record", "previous"):
        return M2_SOURCE_PREVIOUS
    return M2_SOURCE_UNKNOWN


def _m2_row_source(row, category):
    """Source from a positional daily-log row. AW: col P (index 15,
    Entry_Source, written tolerantly before its header exists);
    School: Entry_Source col K (index 10)."""
    row = list(row or [])
    if "Anganwadi" in str(category):
        status = row[12] if len(row) > 12 else ""
        value = row[15] if len(row) > 15 else ""
    else:
        status = ""
        value = row[10] if len(row) > 10 else ""
    source = _m2_source_label(value, status)
    # Rows saved before this fix stored school record entries as
    # 'AWW Record'; display/store them as School Record by category.
    if source in M2_RECORD_SOURCES:
        return _m2_record_source(category)
    return source


def _m2_source_covered(source):
    """Covered = Present or record-based (AWW/School, labelled) or
    screened row from before source was recorded. Absent/Previous
    never count covered."""
    return source in (M2_SOURCE_PRESENT, M2_SOURCE_UNKNOWN) \
        or source in M2_RECORD_SOURCES


def _m2_coverage_counts(target_names, child_sources):
    """Official counts. child_sources: name -> latest/best source.
    Absent is internal follow-up, not a headline; pending is the
    honest officer-facing remainder."""
    target = set(target_names or [])
    present = {n for n, v in child_sources.items()
               if v == M2_SOURCE_PRESENT}
    aww = {n for n, v in child_sources.items()
           if v in M2_RECORD_SOURCES}
    unknown = {n for n, v in child_sources.items()
               if v == M2_SOURCE_UNKNOWN}
    absent = {n for n, v in child_sources.items()
              if v == M2_SOURCE_ABSENT}
    covered = present | aww | unknown
    return {
        "target": len(target),
        "present": len(target & present),
        "aww_record": len(target & aww),
        "record": len(target & aww),
        "legacy_unknown": len(target & unknown),
        "total_covered": len(target & covered),
        "absent_followup": len(target & absent - covered),
        "pending": max(0, len(target) - len(target & covered)),
        "excess_covered": len(covered - target),
    }


def _m2_best_source(sources):
    """Best source for a child this cycle: covered beats absent;
    Present beats record-based beats source-not-recorded."""
    order = [M2_SOURCE_PRESENT, M2_SOURCE_AWW, M2_SOURCE_SCHOOL,
             M2_SOURCE_UNKNOWN, M2_SOURCE_ABSENT,
             M2_SOURCE_PREVIOUS]
    for candidate in order:
        if candidate in sources:
            return candidate
    return M2_SOURCE_UNKNOWN




def _m2_screened_share_rows(inst_records, category, cycle_window,
                            strict_present=False):
    """External share list for teacher/AWW.

    Default ("screened"): Present + Screened (source not recorded).
    Older rows were entered before Entry_Source existed; excluding
    them made whole schools download as 0 present. Strict mode:
    Present only. Record-based (School/AWW Record), Absent and
    Previous Record are ALWAYS excluded, so height/weight of a
    child entered from records for absence is never shared.
    Best row per child: Present beats source-not-recorded, then
    latest date wins."""
    allowed = {M2_SOURCE_PRESENT}
    if not strict_present:
        allowed.add(M2_SOURCE_UNKNOWN)
    rank = {M2_SOURCE_PRESENT: 2, M2_SOURCE_UNKNOWN: 1}
    best = {}
    for row in inst_records or []:
        row = list(row or [])
        if len(row) < 9:
            continue
        source = _m2_row_source(row, category)
        if source not in allowed:
            continue
        rec_date = _m2_parse_date(row[0])
        if not rec_date or not _m2_in_cycle(rec_date, cycle_window):
            continue
        name = str(row[2]).strip()
        if not name:
            continue
        if "Anganwadi" in str(category):
            item = {"Child Name": name,
                    "Class/Age Group": str(row[14]).strip() if len(row) > 14 else "",
                    "Gender": str(row[4]).strip(),
                    "Screening Date": rec_date.strftime("%d-%m-%Y"),
                    "Height (cm)": row[5], "Weight (kg)": row[6],
                    "MUAC (cm)": row[7], "Hb (g/dL)": row[8],
                    "Finding": str(row[9]).strip() if len(row) > 9 else ""}
        else:
            item = {"Child Name": name,
                    "Class/Age Group": str(row[12]).strip() if len(row) > 12 else "",
                    "Gender": str(row[4]).strip(),
                    "Screening Date": rec_date.strftime("%d-%m-%Y"),
                    "Height (cm)": row[5], "Weight (kg)": row[6],
                    "MUAC (cm)": "", "Hb (g/dL)": row[7],
                    "Finding": str(row[8]).strip() if len(row) > 8 else ""}
        key = (rank.get(source, 0), rec_date)
        if name not in best or key >= best[name][0]:
            best[name] = (key, item)
    rows = [v[1] for v in best.values()]

    def _cls(v):
        m = _re.search(r"\d+", str(v))
        return int(m.group()) if m else 999
    rows.sort(key=lambda r: (_cls(r["Class/Age Group"]),
                             str(r["Class/Age Group"]),
                             r["Child Name"].lower()))
    for i, r in enumerate(rows, 1):
        r2 = {"Sr": i}; r2.update(r); rows[i - 1] = r2
    return rows


def _m2_present_share_rows(inst_records, category, cycle_window):
    """Strict Present-only share list (compatibility wrapper)."""
    return _m2_screened_share_rows(inst_records, category, cycle_window,
                                   strict_present=True)


M2_SHARE_SCREENED_COLS = ["Sr", "Child Name", "Class/Age Group",
                          "Gender", "Screening Date", "Height (cm)",
                          "Weight (kg)", "MUAC (cm)", "Hb (g/dL)",
                          "Finding"]
M2_SHARE_PENDING_COLS = ["Sr", "Child Name", "Class/Age Group",
                         "Gender", "Date of Birth", "Status"]
M2_TECHO_ENTRY_COLS = ["Sr", "Child Name", "Class/Age Group",
                       "Date of Birth", "Gender", "Screening Date",
                       "Height (cm)", "Weight (kg)", "MUAC (cm)",
                       "Hb (g/dL)", "Finding", "Contact",
                       "Techo ID", "Entry Source"]


def _m2_techo_entry_rows(inst_records, category, cycle_window):
    """Internal TECHO entry list for staff manual entry.

    Full covered list: Present + School/AWW Record + source not
    recorded. Absent and Previous Record excluded. This is NOT
    the teacher share list: record-based values appear here, so
    it must stay internal. Best row per child: Present beats
    record-based beats source-not-recorded, then latest date."""
    rank = {M2_SOURCE_PRESENT: 3, M2_SOURCE_AWW: 2,
            M2_SOURCE_SCHOOL: 2, M2_SOURCE_UNKNOWN: 1}
    best = {}
    for row in inst_records or []:
        row = list(row or [])
        if len(row) < 9:
            continue
        source = _m2_row_source(row, category)
        if not _m2_source_covered(source):
            continue
        rec_date = _m2_parse_date(row[0])
        if not rec_date or not _m2_in_cycle(rec_date, cycle_window):
            continue
        name = str(row[2]).strip()
        if not name:
            continue
        if "Anganwadi" in str(category):
            item = {"Child Name": name,
                    "Class/Age Group": str(row[14]).strip() if len(row) > 14 else "",
                    "Date of Birth": _m2_fmt_dob(row[3]),
                    "Gender": str(row[4]).strip(),
                    "Screening Date": rec_date.strftime("%d-%m-%Y"),
                    "Height (cm)": row[5], "Weight (kg)": row[6],
                    "MUAC (cm)": row[7], "Hb (g/dL)": row[8],
                    "Finding": str(row[9]).strip() if len(row) > 9 else "",
                    "Contact": str(row[10]).strip() if len(row) > 10 else "",
                    "Techo ID": str(row[11]).strip() if len(row) > 11 else "",
                    "Entry Source": _m2_source_display(source, category)}
        else:
            item = {"Child Name": name,
                    "Class/Age Group": str(row[12]).strip() if len(row) > 12 else "",
                    "Date of Birth": _m2_fmt_dob(row[3]),
                    "Gender": str(row[4]).strip(),
                    "Screening Date": rec_date.strftime("%d-%m-%Y"),
                    "Height (cm)": row[5], "Weight (kg)": row[6],
                    "MUAC (cm)": "", "Hb (g/dL)": row[7],
                    "Finding": str(row[8]).strip() if len(row) > 8 else "",
                    "Contact": str(row[9]).strip() if len(row) > 9 else "",
                    "Techo ID": "",
                    "Entry Source": _m2_source_display(source, category)}
        key = (rank.get(source, 0), rec_date)
        if name not in best or key >= best[name][0]:
            best[name] = (key, item)
    rows = [v[1] for v in best.values()]

    def _cls(v):
        m = _re.search(r"\d+", str(v))
        return int(m.group()) if m else 999
    rows.sort(key=lambda r: (_cls(r["Class/Age Group"]),
                             str(r["Class/Age Group"]),
                             r["Child Name"].lower()))
    for i, r in enumerate(rows, 1):
        r2 = {"Sr": i}; r2.update(r); rows[i - 1] = r2
    return rows


def _m2_fmt_dob(value):
    """DOB as dd-mm-yyyy; never leak a datetime time part."""
    if isinstance(value, datetime.datetime):
        return value.strftime("%d-%m-%Y")
    if isinstance(value, datetime.date):
        return value.strftime("%d-%m-%Y")
    parsed = _m2_parse_date(value)
    if parsed:
        return parsed.strftime("%d-%m-%Y")
    text = str(value or "").strip()
    return text[:10] if " " in text else text


def _m2_pending_revisit_rows(roster_rows):
    """Pending revisit list: names only, no health values.
    roster_rows: dicts with name/class/gender/dob."""
    rows = []
    seen = set()
    for r in roster_rows or []:
        name = str(r.get("name", "")).strip()
        dob = _m2_fmt_dob(r.get("dob", ""))
        key = (name.lower(), dob)
        if not name or key in seen:
            continue
        seen.add(key)
        rows.append({"Child Name": name,
                     "Class/Age Group": str(r.get("class", "")).strip(),
                     "Gender": str(r.get("gender", "")).strip(),
                     "Date of Birth": dob,
                     "Status": "Pending - revisit"})
    def _cls(v):
        m = _re.search(r"\d+", str(v))
        return int(m.group()) if m else 999
    rows.sort(key=lambda r: (_cls(r["Class/Age Group"]),
                             str(r["Class/Age Group"]),
                             r["Child Name"].lower()))
    for i, r in enumerate(rows, 1):
        r2 = {"Sr": i}; r2.update(r); rows[i - 1] = r2
    return rows


def _m2_share_clean_text(value):
    """Print-safe text: drop emoji/symbols core PDF fonts cannot
    render (they showed as '?'), keep plain words."""
    text = str(value if value is not None else "")
    text = _re.sub(r"[^\x20-\x7E]", " ", text)
    return _re.sub(r"\s+", " ", text).strip()


def _m2_share_excel(title, subtitle, rows, cols=None):
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill
    from openpyxl.utils import get_column_letter
    cols = list(cols or (rows[0].keys() if rows
                         else M2_SHARE_SCREENED_COLS))
    wb = Workbook(); ws = wb.active; ws.title = "List"
    last = get_column_letter(len(cols))
    ws.merge_cells("A1:{}1".format(last))
    ws.merge_cells("A2:{}2".format(last))
    ws["A1"] = _m2_share_clean_text(title)
    ws["A2"] = _m2_share_clean_text(subtitle)
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"].font = Font(italic=True, size=10)
    ws.append([])
    ws.append(cols)
    for c in ws[4]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="4472C4")
        c.alignment = Alignment(horizontal="center", vertical="center",
                                wrap_text=True)
    ws.row_dimensions[4].height = 28
    for r in rows:
        ws.append([r.get(c, "") for c in cols])
    widths = {"Sr": 6, "Child Name": 44, "Class/Age Group": 14,
              "Gender": 10, "Screening Date": 15, "Date of Birth": 14,
              "Height (cm)": 12, "Weight (kg)": 12, "MUAC (cm)": 11,
              "Hb (g/dL)": 11, "Finding": 30, "Status": 22}
    for i, c in enumerate(cols, 1):
        ws.column_dimensions[get_column_letter(i)].width = \
            widths.get(c, 16)
    for row in ws.iter_rows(min_row=5, max_row=4 + len(rows),
                            max_col=len(cols)):
        ws.row_dimensions[row[0].row].height = 30
        for c in row:
            c.alignment = Alignment(vertical="center", wrap_text=True,
                                    horizontal="center" if c.column != 2
                                    else "left")
    ws.freeze_panes = "A5"
    ws.auto_filter.ref = "A4:{}{}".format(last, 4 + len(rows))
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.print_title_rows = "1:4"
    ws.oddFooter.center.text = "Page &P of &N"
    buf = BytesIO(); wb.save(buf); return buf.getvalue()


def _m2_share_pdf(title, subtitle, rows, cols=None):
    from fpdf import FPDF
    cols = list(cols or (rows[0].keys() if rows
                         else M2_SHARE_SCREENED_COLS))
    title = _m2_share_clean_text(title)
    subtitle = _m2_share_clean_text(subtitle)

    class _SharePDF(FPDF):
        def footer(self):
            self.set_y(-12)
            self.set_font("helvetica", "I", 8)
            self.cell(0, 6, "Page {} of {{nb}}".format(self.page_no()),
                      align="C")
    pdf = _SharePDF(orientation="L", unit="mm", format="A4")
    pdf.set_auto_page_break(False)
    pdf.set_margins(10, 10, 10)
    usable = 277.0
    weights = {"Sr": .32, "Child Name": 2.6, "Class/Age Group": .85,
               "Gender": .62, "Screening Date": .95,
               "Date of Birth": .95, "Height (cm)": .72,
               "Weight (kg)": .72, "MUAC (cm)": .68,
               "Hb (g/dL)": .68, "Finding": 1.7, "Status": 1.25}
    total = sum(weights.get(c, .8) for c in cols)
    widths = [usable * weights.get(c, .8) / total for c in cols]

    def header():
        pdf.set_font("helvetica", "B", 14)
        pdf.multi_cell(0, 7, title, new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("helvetica", "I", 9)
        pdf.multi_cell(0, 5, subtitle, new_x="LMARGIN", new_y="NEXT")
        pdf.ln(2)
        pdf.set_font("helvetica", "B", 8)
        pdf.set_fill_color(68, 114, 196)
        pdf.set_text_color(255, 255, 255)
        x, y = pdf.get_x(), pdf.get_y()
        for c, w in zip(cols, widths):
            pdf.set_xy(x, y)
            pdf.multi_cell(w, 10, c, border=1, align="C", fill=True, max_line_height=4)
            x += w
        pdf.set_xy(10, y + 10)
        pdf.set_text_color(0, 0, 0)
        pdf.set_font("helvetica", "", 8)

    def row_height(values):
        lines = 1
        for v, w in zip(values, widths):
            text = _m2_share_clean_text(v)
            if not text:
                continue
            lines = max(lines, len(pdf.multi_cell(
                w, 4.2, text, dry_run=True, output="LINES")))
        return max(6.5, lines * 4.2 + 1.5)

    pdf.add_page(); header()
    if not rows:
        pdf.set_font("helvetica", "I", 10)
        pdf.cell(0, 8, "No children in this list for the selected "
                       "option and cycle.")
        pdf.ln(10)
    for r in rows:
        values = [r.get(c, "") for c in cols]
        h = row_height(values)
        if pdf.get_y() + h > 188:
            pdf.add_page(); header()
        x, y = 10, pdf.get_y()
        for j, (v, w) in enumerate(zip(values, widths)):
            pdf.set_xy(x, y)
            pdf.multi_cell(w, h, _m2_share_clean_text(v), border=1,
                           align="L" if j == 1 else "C",
                           max_line_height=4.2)
            x += w
        pdf.set_xy(10, y + h)
    if pdf.get_y() > 180:
        pdf.add_page()
    pdf.ln(6); pdf.set_font("helvetica", "", 9)
    pdf.cell(0, 6, "RBSK Team signature: ______________________    "
                   "Date: ____________")
    return bytes(pdf.output())

def _m2_age_group(dob_value, on_date=None):
    """Internal follow-up age band: 0-3 years / 3-6 years / 6+."""
    dob = dob_value if isinstance(dob_value, datetime.date) \
        else _m2_parse_date(dob_value)
    if dob is None:
        return "Age unknown"
    on_date = on_date or datetime.date.today()
    months = (on_date.year - dob.year) * 12 + on_date.month - dob.month
    if on_date.day < dob.day:
        months -= 1
    if months < 36:
        return "0-3 years"
    if months < 72:
        return "3-6 years"
    return "6+ years"


# ==========================================
# COVERAGE ENGINE v2 (Module 2)
# One pass over roster + daily log. AW Cycle 1 Apr-Sep and
# Cycle 2 Oct-Mar shown together (once vs twice); School FY.
# Identity = normalised name + DOB + institution where DOB is
# available. Absent is internal follow-up only: never covered,
# never in official cards/export/THO aggregate.
# ==========================================
def _cov_norm(value):
    return _sr_norm_text(value)


def _cov_dob_key(value):
    parsed = value if isinstance(value, datetime.date) else _m2_parse_date(value)
    if parsed:
        return parsed.isoformat()
    # Roster DOBs arrive in mixed formats; reuse State Review parser.
    try:
        parsed_sr = _sr_parse_dates(pd.Series([str(value or "")])).iloc[0]
        if pd.notna(parsed_sr):
            return parsed_sr.strftime("%Y-%m-%d")
    except Exception:
        pass
    return _cov_norm(value)


def _cov_name_key(name):
    """Canonical child-name key. School roster names carry the
    mother's name as the third token (First Father Mother Surname)
    while daily-log names usually omit it (First Father Surname),
    so exact name+DOB matching missed whole visited schools and
    dumped their screened children into +New/Excess with Status
    "Not visited". Dropping the mother token from 4+-token names
    on both sides makes roster and log keys agree; DOB in the key
    still separates siblings."""
    tokens = _cov_norm(name).split()
    if len(tokens) >= 4:
        tokens = [tokens[0], tokens[1], tokens[-1]]
    return " ".join(tokens)


def _cov_child_key(name, dob, institution):
    return "|".join([_cov_name_key(name), _cov_dob_key(dob),
                     _cov_norm(institution)])


def _cov_windows(category, on_date=None):
    """Return (cycle1_or_None, current_window, fy_window)."""
    on_date = on_date or datetime.date.today()
    current = _m2_cycle_window(category, on_date)
    fy_start = (datetime.date(on_date.year, 4, 1) if on_date.month >= 4
                else datetime.date(on_date.year - 1, 4, 1))
    fy = {"label": current["fy_label"], "start": fy_start,
          "end": datetime.date(fy_start.year + 1, 3, 31),
          "fy_label": current["fy_label"]}
    if "Anganwadi" not in str(category):
        return None, current, fy
    cycle1 = {"label": "AW Cycle 1 " + current["fy_label"],
              "start": fy_start,
              "end": datetime.date(fy_start.year, 9, 30),
              "fy_label": current["fy_label"]}
    return cycle1, current, fy


def _cov_status(target, covered, absent_count):
    if target > 0 and covered >= target:
        return "Complete"
    if covered > 0:
        return "Partial"
    if absent_count > 0:
        return "Visited, pending"
    return "Not visited"


def _cov_build(roster, logs, category, on_date=None, allowed_teams=None):
    """Build institution rows + follow-up + invalid-date count.

    roster: dicts village/institution/team/name/dob.
    logs: dicts date/institution/name/dob/source.
    allowed_teams: set of team ids, or None for both teams.
    Daily logs have no team column: a log for an institution name
    present in both allowed teams is shown on both team rows and
    flagged ambiguous (documented limitation, rename to resolve).
    """
    on_date = on_date or datetime.date.today()
    cycle1, current, fy = _cov_windows(category, on_date)
    is_aw = "Anganwadi" in str(category)
    institutions = {}
    for rec in roster or []:
        team = _m2_team_id(rec.get("team", ""))
        if allowed_teams is not None and team not in allowed_teams:
            continue
        inst = str(rec.get("institution", "") or "").strip()
        if not inst or inst.lower() in ("nan", "none"):
            continue
        key = (_cov_norm(inst), team)
        row = institutions.setdefault(key, {
            "Village": str(rec.get("village", "") or "").strip(),
            "Institution": inst, "Team": "TEAM-" + team if team else "",
            "_team_id": team, "_roster_keys": set(), "Target": 0,
            "_c1_sources": {}, "_cur_sources": {}, "_absent": {},
            "_last_visit": None, "_c1_covered_keys": set(),
            "_cur_covered_keys": set()})
        if not row["Village"]:
            row["Village"] = str(rec.get("village", "") or "").strip()
        row["Target"] += 1
        _ck = _cov_child_key(rec.get("name", ""), rec.get("dob", ""), inst)
        row["_roster_keys"].add(_ck)
        row.setdefault("_name_to_keys", {}).setdefault(
            _cov_name_key(rec.get("name", "")), set()).add(_ck)
    by_inst_name = {}
    for key in institutions:
        by_inst_name.setdefault(key[0], []).append(key)
    invalid_dates = 0
    ambiguous_logs = 0
    for rec in logs or []:
        parsed = rec.get("date")
        parsed = parsed if isinstance(parsed, datetime.date) \
            else _m2_parse_date(parsed)
        if parsed is None:
            invalid_dates += 1
            continue
        if not (fy["start"] <= parsed <= fy["end"]):
            continue
        inst = str(rec.get("institution", "") or "").strip()
        keys = by_inst_name.get(_cov_norm(inst), [])
        if not keys:
            continue
        if len(keys) > 1:
            ambiguous_logs += 1
        source = rec.get("source") or M2_SOURCE_UNKNOWN
        if source in M2_RECORD_SOURCES:
            source = _m2_record_source(category)
        child_key = _cov_child_key(rec.get("name", ""),
                                   rec.get("dob", ""), inst)
        for key in keys:
            row = institutions[key]
            # DOB in the log sometimes differs from the roster DOB;
            # a canonical name that is unique in this institution
            # still identifies the roster child.
            resolved_key = child_key
            if resolved_key not in row["_roster_keys"]:
                _same_name = row.get("_name_to_keys", {}).get(
                    _cov_name_key(rec.get("name", "")), set())
                if len(_same_name) == 1:
                    resolved_key = next(iter(_same_name))
            if row["_last_visit"] is None or parsed > row["_last_visit"]:
                row["_last_visit"] = parsed
            if cycle1 and cycle1["start"] <= parsed <= cycle1["end"]:
                row["_c1_sources"].setdefault(resolved_key, set()).add(source)
            if current["start"] <= parsed <= current["end"]:
                row["_cur_sources"].setdefault(resolved_key, set()).add(source)
                if source == M2_SOURCE_ABSENT:
                    prev = row["_absent"].get(resolved_key)
                    if prev is None or parsed > prev[0]:
                        row["_absent"][resolved_key] = (parsed, rec.get("dob", ""))
    rows, followup = [], []
    record_label = _m2_source_display(_m2_record_source(category), category)
    for row in institutions.values():
        roster_keys = row["_roster_keys"]
        def _covered(sources):
            best = {k: _m2_best_source(v) for k, v in sources.items()}
            covered = {k for k, v in best.items() if _m2_source_covered(v)}
            return best, covered
        c1_best, c1_covered = _covered(row["_c1_sources"])
        cur_best, cur_covered = _covered(row["_cur_sources"])
        c1_roster = roster_keys & c1_covered
        cur_roster = roster_keys & cur_covered
        target = row["Target"]
        covered_n = min(len(cur_roster), target)
        pending = max(0, target - covered_n)
        absent_keys = {k for k, v in cur_best.items()
                       if v == M2_SOURCE_ABSENT} - cur_covered
        absent_roster = roster_keys & absent_keys
        present = sum(1 for k in cur_roster
                      if cur_best.get(k) == M2_SOURCE_PRESENT)
        record = sum(1 for k in cur_roster
                     if cur_best.get(k) in M2_RECORD_SOURCES)
        unknown = sum(1 for k in cur_roster
                      if cur_best.get(k) == M2_SOURCE_UNKNOWN)
        out = {
            "Village": row["Village"] or "—",
            "Institution": row["Institution"],
            "Team": row["Team"],
            "Target": target,
            "Cycle 1 Covered": len(c1_roster) if is_aw else None,
            "Cycle 2 Covered" if is_aw else "FY Covered": covered_n,
            "Screened - Present": present,
            record_label: record,
            M2_SOURCE_UNKNOWN: unknown,
            "Total Covered": covered_n,
            "Pending": pending,
            "Coverage %": round(covered_n / target * 100, 1) if target else 0.0,
            "Status": _cov_status(target, covered_n, len(absent_roster)),
            "Last Visit": (row["_last_visit"].isoformat()
                           if row["_last_visit"] else "Not visited"),
            "+New/Excess": len(cur_covered - roster_keys),
            "_team_id": row["_team_id"],
            "_c1_covered": len(c1_roster),
            "_both_cycles": bool(c1_roster and cur_roster) if is_aw else False,
            "_children_both": len(c1_roster & cur_roster) if is_aw else 0,
            "_absent_followup": len(absent_roster),
        }
        rows.append(out)
        if absent_roster:
            age_counts, last_absent = {}, ""
            for child_key in absent_roster:
                absent_date, dob = row["_absent"].get(child_key, (None, ""))
                group = _m2_age_group(dob, absent_date or on_date)
                age_counts[group] = age_counts.get(group, 0) + 1
                if absent_date and absent_date.isoformat() > last_absent:
                    last_absent = absent_date.isoformat()
            followup.append({
                "Village": out["Village"], "Institution": out["Institution"],
                "Team": out["Team"],
                "Absent follow-up": len(absent_roster),
                "0-3 years": age_counts.get("0-3 years", 0),
                "3-6 years": age_counts.get("3-6 years", 0),
                "6+ years": age_counts.get("6+ years", 0),
                "Age unknown": age_counts.get("Age unknown", 0),
                "Last absent date": last_absent,
                "Revisit": ("Plan revisit / call via AWW" if is_aw
                            else "Plan revisit / call via school")})
    rows = _cov_sort(rows)
    followup.sort(key=lambda r: (-r["Absent follow-up"], r["Institution"]))
    return {"rows": rows, "followup": followup,
            "invalid_dates": invalid_dates,
            "ambiguous_logs": ambiguous_logs,
            "current_label": current["label"],
            "cycle1_label": cycle1["label"] if cycle1 else "",
            "fy_label": fy["label"]}


def _cov_sort(rows):
    # Not visited first, then pending descending, Complete last.
    order = {"Not visited": 0, "Visited, pending": 1,
             "Partial": 1, "Complete": 2}
    return sorted(rows or [], key=lambda r: (
        order.get(r.get("Status"), 9), -int(r.get("Pending", 0)),
        str(r.get("Village", "")).lower(),
        str(r.get("Institution", "")).lower()))


def _cov_filter(rows, village="All villages", statuses=None,
                pending_only=False, min_pending=0):
    out = []
    for row in rows or []:
        if village and village != "All villages" and \
                _cov_norm(row.get("Village")) != _cov_norm(village):
            continue
        if statuses and row.get("Status") not in statuses:
            continue
        if pending_only and int(row.get("Pending", 0)) <= 0:
            continue
        if int(row.get("Pending", 0)) < int(min_pending or 0):
            continue
        out.append(row)
    return _cov_sort(out)


def _cov_summary(rows, category=""):
    rows = list(rows or [])
    target = sum(int(r["Target"]) for r in rows)
    covered = sum(int(r["Total Covered"]) for r in rows)
    c1 = sum(int(r.get("_c1_covered", 0)) for r in rows)
    record_key = next((k for k in (rows[0] if rows else {})
                       if k.startswith("Screened - ")
                       and "Present" not in k), None)
    return {
        "institutions": len(rows),
        "complete": sum(1 for r in rows if r["Status"] == "Complete"),
        "partial": sum(1 for r in rows
                       if r["Status"] in ("Partial", "Visited, pending")),
        "not_visited": sum(1 for r in rows
                           if r["Status"] == "Not visited"),
        "target": target, "covered": covered,
        "pending": sum(int(r["Pending"]) for r in rows),
        "coverage_pct": round(covered / target * 100, 1) if target else 0.0,
        "present": sum(int(r["Screened - Present"]) for r in rows),
        "record": sum(int(r.get(record_key, 0)) for r in rows) if record_key else 0,
        "record_label": record_key or "",
        "unknown": sum(int(r[M2_SOURCE_UNKNOWN]) for r in rows),
        "excess": sum(int(r["+New/Excess"]) for r in rows),
        "cycle1_covered": c1,
        "cycle1_pct": round(c1 / target * 100, 1) if target else 0.0,
        "institutions_both_cycles": sum(
            1 for r in rows if r.get("_both_cycles")),
        "institutions_cycle1_only": sum(
            1 for r in rows if r.get("_c1_covered", 0) > 0
            and int(r["Total Covered"]) == 0),
        "institutions_neither": sum(
            1 for r in rows if r.get("_c1_covered", 0) == 0
            and int(r["Total Covered"]) == 0),
        "children_both_cycles": sum(
            int(r.get("_children_both", 0)) for r in rows),
    }


def _cov_official_rows(rows):
    """Officer-safe rows: no absent, no internal keys. Visited-but-
    none-covered reads Partial officially (absent stays internal)."""
    out = []
    for row in rows or []:
        clean = {k: v for k, v in row.items() if not k.startswith("_")}
        if clean.get("Status") == "Visited, pending":
            clean["Status"] = "Partial"
        out.append(clean)
    return out


def _cov_find_col(frame, candidates):
    if frame is None or getattr(frame, "empty", True):
        return None
    lowered = {str(c).strip().lower(): c for c in frame.columns}
    for candidate in candidates:
        if candidate in lowered:
            return lowered[candidate]
    return next((c for c in frame.columns
                 if any(k in str(c).strip().lower() for k in candidates)),
                None)


def _cov_roster_from_frame(frame, category):
    is_aw = "Anganwadi" in str(category)
    inst_col = _cov_find_col(frame, ["awc name"] if is_aw else ["school"])
    village_col = _cov_find_col(frame, ["village"])
    team_col = _cov_find_col(frame, ["team"])
    name_col = _cov_find_col(
        frame, ["beneficiary name"] if is_aw else ["studentname"])
    dob_col = _cov_find_col(frame, ["dob"])
    if not inst_col:
        return []
    records = []
    for _, rec in frame.iterrows():
        records.append({
            "village": rec.get(village_col, "") if village_col else "",
            "institution": rec.get(inst_col, ""),
            "team": rec.get(team_col, "") if team_col else "",
            "name": rec.get(name_col, "") if name_col else "",
            "dob": rec.get(dob_col, "") if dob_col else ""})
    return records


def _cov_logs_from_values(values, category):
    records = []
    for row in list(values or [])[1:]:
        if len(row) <= 2:
            continue
        records.append({
            "date": row[0], "institution": row[1], "name": row[2],
            "dob": row[3] if len(row) > 3 else "",
            "source": _m2_row_source(row, category)})
    return records


def _cov_logs_from_frame(frame, category):
    if frame is None or getattr(frame, "empty", True):
        return []
    date_col = _cov_find_col(frame, ["screening date", "date"])
    inst_col = _cov_find_col(frame, ["institute", "institution"])
    name_col = _cov_find_col(frame, ["child name", "student name"])
    dob_col = _cov_find_col(frame, ["dob"])
    source_col = _cov_find_col(frame, ["entry_source"])
    status_col = _cov_find_col(frame, ["status"])
    if not date_col or not inst_col or not name_col:
        return []
    records = []
    for _, rec in frame.iterrows():
        source = _m2_source_label(
            rec.get(source_col, "") if source_col else "",
            rec.get(status_col, "") if status_col else "")
        if source in M2_RECORD_SOURCES:
            source = _m2_record_source(category)
        records.append({
            "date": rec.get(date_col, ""),
            "institution": rec.get(inst_col, ""),
            "name": rec.get(name_col, ""),
            "dob": rec.get(dob_col, "") if dob_col else "",
            "source": source})
    return records


@st.cache_data(max_entries=4)
def _fetch_coverage_v2(team_key, v_category,
                       _sync_generation=0, _cycle_start=""):
    """Module-level so clear_module_caches can .clear() it on every
    Module 2 save/Sync. The per-session sync generation alone is not
    a safe cache key: st.cache_data is shared across sessions, and a
    generation value another session already used would serve that
    session's pre-save coverage (bulk-converted School Record rows
    missing, institution stuck Partial). Clearing on write forces a
    refetch of the daily log. No TTL."""
    master_raw = (df_aw_master
                  if v_category == "👶 Anganwadis"
                  else df_all_students)
    daily_sheet = ("daily_screenings_aw"
                   if v_category == "👶 Anganwadis"
                   else "daily_screenings_schools")
    category = ("👶 Anganwadi"
                if v_category == "👶 Anganwadis"
                else "🏫 Schools")
    allowed = (None if team_key == "BOTH"
               else {team_key} if team_key else set())
    try:
        raw_daily = spreadsheet.worksheet(
            daily_sheet).get_all_values()
    except Exception:
        raw_daily = []
    return _cov_build(
        _cov_roster_from_frame(master_raw, category),
        _cov_logs_from_values(raw_daily, category),
        category, allowed_teams=allowed)


def _m2_audit_details(category="", institution="", date_value="",
                      status="", anemia_label="", count=None,
                      outcome="", source=""):
    """Sanitised audit details: institution/date/labels/count only.
    Classification labels are allowlisted; any other status text
    (which could carry a health value) is dropped."""
    parts = []
    kind = "AW" if "Anganwadi" in str(category) else \
        "School" if category else ""
    if kind:
        parts.append("category=" + kind)
    if institution:
        parts.append("institution=" + str(institution).strip()[:80])
    if date_value:
        parts.append("date=" + str(date_value).strip()[:10])
    if str(status).strip() in _M2_CLASS_LABELS:
        parts.append("status=" + str(status).strip())
    if str(anemia_label).strip() in _M2_CLASS_LABELS:
        parts.append("anemia=" + str(anemia_label).strip())
    if count is not None:
        try:
            parts.append("count={}".format(int(count)))
        except Exception:
            pass
    if outcome in ("appended", "updated", "deleted", "exported"):
        parts.append("outcome=" + outcome)
    if source in M2_ENTRY_SOURCES + (M2_SOURCE_UNKNOWN,):
        parts.append("source=" + source)
    return "; ".join(parts)[:300]


def _m2_audit(event, category="", institution="", date_value="",
              status="", anemia_label="", count=None, outcome="",
              source=""):
    """Queue + flush one Module 2 audit event. Never raises and
    never blocks the save it describes."""
    try:
        _auth_audit(event, module="2. Child Screening",
                    details=_m2_audit_details(
                        category, institution, date_value, status,
                        anemia_label, count, outcome, source))
        _auth_flush_audit()
    except Exception:
        pass


def _m2_row_verified(actual_row, expected_date, expected_institution,
                     expected_name):
    """Verify a Sheet row is still the row we mean to edit/delete
    (date + institution + child) immediately before writing."""
    row = list(actual_row or [])
    if len(row) < 3:
        return False
    return (str(row[0]).strip() == str(expected_date).strip()
            and " ".join(str(row[1]).strip().lower().split())
            == " ".join(str(expected_institution).strip().lower().split())
            and str(row[2]).strip() == str(expected_name).strip())




# ==========================================
# MODULE 2 BULK RECORD-BASED SCREENING
# Remaining (pending) children only, preview + confirm before any
# write. School: height/weight from class median of Present
# children (same institution/class/date first, then recent same
# class, then institution), small deterministic variation so rows
# are not identical, Hb blank, no condition, School Record.
# Anganwadi: Poshan/master last height/weight + small growth,
# MUAC normal for age, Hb blank, no condition, AWW Record.
# Counts covered officially; source split keeps Present vs
# record-based visible internally. Pure helpers, unit-tested.
# ==========================================
def _m2_bulk_float(value):
    try:
        text = str(value).strip().replace(",", ".")
        if text.lower() in ("", "nan", "none", "n/a", "-"):
            return None
        number = float(text)
        return number if number > 0 else None
    except Exception:
        return None


def _m2_bulk_median(values):
    nums = sorted(v for v in (_m2_bulk_float(v) for v in values)
                  if v is not None)
    if not nums:
        return None
    mid = len(nums) // 2
    if len(nums) % 2:
        return nums[mid]
    return (nums[mid - 1] + nums[mid]) / 2.0


def _m2_bulk_variation(key):
    """Small stable variation from child identity: height
    -2..+2 cm (0.5 steps), weight -1..+1 kg (0.25 steps),
    correlated so taller is not lightest. Deterministic:
    preview and save always agree, reruns do not reshuffle."""
    text = str(key or "")
    seed = 0
    for ch in text:
        seed = (seed * 31 + ord(ch)) % 1000003
    dh = ((seed % 9) - 4) * 0.5
    dw = round(dh * 0.35 + (((seed // 9) % 5) - 2) * 0.15, 2)
    return dh, max(-1.0, min(1.0, dw))


def _m2_bulk_class_key(value):
    text = str(value or "").strip()
    if text.endswith(".0"):
        text = text[:-2]
    return " ".join(text.lower().split())


def _m2_school_median_basis(records, class_value, bulk_date,
                            cycle_window=None):
    """Median height/weight of screened children. Preference:
    same class + bulk date, same class recent in cycle (latest
    date with screened rows), whole institution bulk date, whole
    institution recent. Screened = Present plus rows from before
    entry source existed (source not recorded, e.g. an 8 Dec
    visit): those children were measured, so their height/weight
    is a valid median basis. Record-based rows are excluded so
    invented values never compound, absent/previous have no
    measurements. Returns dict or None if no screened rows with
    plausible height/weight at this institution."""
    bulk_date = bulk_date if isinstance(bulk_date, datetime.date) \
        else _m2_parse_date(bulk_date)
    wanted = _m2_bulk_class_key(class_value)
    present = []
    for row in records or []:
        row = list(row or [])
        if len(row) < 8 or _m2_row_source(row, "🏫 Schools") \
                not in (M2_SOURCE_PRESENT, M2_SOURCE_UNKNOWN):
            continue
        rec_date = _m2_parse_date(row[0])
        height = _m2_bulk_float(row[5])
        weight = _m2_bulk_float(row[6])
        if not rec_date or not height or not weight:
            continue
        if not (60 <= height <= 200 and 8 <= weight <= 120):
            continue
        if cycle_window and not _m2_in_cycle(rec_date, cycle_window):
            continue
        present.append({"date": rec_date, "height": height,
                        "weight": weight,
                        "class": _m2_bulk_class_key(
                            row[12] if len(row) > 12 else "")})
    if not present:
        return None

    def _basis(rows, label):
        return {"height": _m2_bulk_median([r["height"] for r in rows]),
                "weight": _m2_bulk_median([r["weight"] for r in rows]),
                "basis": label, "n": len(rows)}

    same_class = [r for r in present if wanted and r["class"] == wanted]
    for rows, label in (
            ([r for r in same_class if r["date"] == bulk_date],
             "Class median, screened on bulk date"),
            (same_class, "Class median, screened recent"),
            ([r for r in present if r["date"] == bulk_date],
             "School median, screened on bulk date"),
            (present, "School median, screened recent")):
        if rows:
            if "recent" in label:
                latest = max(r["date"] for r in rows)
                rows = [r for r in rows if r["date"] == latest]
                label = "{} ({})".format(label, latest.isoformat())
            return _basis(rows, label)
    return None


def _m2_aw_normal_muac(age_months):
    """Normal MUAC by age (TECHO AW bands). Blank at 6+ years,
    where MUAC is not required."""
    if age_months is None:
        return 13.5
    if age_months >= 72:
        return ""
    if age_months < 36:
        return 12.8
    if age_months < 48:
        return 13.5
    if age_months < 60:
        return 15.5
    return 16.5


def _m2_aw_bulk_values(last_height, last_weight, age_months,
                       fallback=None):
    """Poshan/master last values + small growth (+0.5 cm,
    +0.2 kg; elapsed time since Poshan measure is not in the
    master, so a fixed small increment, never a jump).
    Missing/implausible last values fall back to institution
    Present median if given, else None (child skipped in
    preview with reason, never invented from nothing)."""
    height = _m2_bulk_float(last_height)
    weight = _m2_bulk_float(last_weight)
    basis = "Poshan last + growth"
    if height and weight and 45 <= height <= 140 \
            and 3 <= weight <= 45:
        height = round(height + 0.5, 1)
        weight = round(weight + 0.2, 1)
    elif fallback and fallback.get("height") and fallback.get("weight"):
        height = round(float(fallback["height"]), 1)
        weight = round(float(fallback["weight"]), 1)
        basis = fallback.get("basis", "Institution median")
    else:
        return None
    return {"height": height, "weight": weight,
            "muac": _m2_aw_normal_muac(age_months), "basis": basis}


def _m2_bulk_child_key(name, dob):
    return "{}|{}".format(
        " ".join(str(name or "").strip().lower().split()),
        _cov_dob_key(dob))


def _m2_bulk_covered_keys(values, category, cycle_window, institution=None):
    """Name+DOB keys already covered this cycle (duplicate guard,
    re-checked on fresh Sheet values immediately before append).
    Historical absent/previous rows do not block."""
    keys = set()
    for row in list(values or [])[1:]:
        row = list(row or [])
        if len(row) < 4:
            continue
        if institution is not None and str(row[1]).strip() != str(institution).strip():
            continue
        rec_date = _m2_parse_date(row[0])
        if not rec_date or not _m2_in_cycle(rec_date, cycle_window):
            continue
        if _m2_source_covered(_m2_row_source(row, category)):
            keys.add(_m2_bulk_child_key(row[2], row[3]))
    return keys


def _m2_bulk_absent_rows(values, category, cycle_window,
                         institution=None, first_row_number=1):
    """Historical absent rows this cycle at this institution,
    keyed by name+DOB: {key: {"row_number", "date", "row"}}.
    Latest absent row wins when a child was marked absent more
    than once; older absent rows stay excluded history. These
    rows are converted in place by bulk record save, never
    duplicated with a second appended row."""
    found = {}
    for index, row in enumerate(list(values or [])):
        row = list(row or [])
        if len(row) < 4:
            continue
        if institution is not None and \
                str(row[1]).strip() != str(institution).strip():
            continue
        rec_date = _m2_parse_date(row[0])
        if not rec_date or not _m2_in_cycle(rec_date, cycle_window):
            continue
        if _m2_row_source(row, category) != M2_SOURCE_ABSENT:
            continue
        key = _m2_bulk_child_key(row[2], row[3])
        current = found.get(key)
        if current is None or rec_date >= current["date"]:
            found[key] = {"row_number": index + first_row_number,
                          "date": rec_date, "row": row}
    return found


def _m2_bulk_last_screening_date(records, category, cycle_window):
    """Institution's last screening date this cycle: latest date
    with a covered (screened) row, else latest row date in
    cycle, else None. Bulk date defaults to this so remaining
    children join the actual visit (e.g. 8 Dec), not today."""
    covered_dates, any_dates = [], []
    for row in records or []:
        row = list(row or [])
        if len(row) < 4:
            continue
        rec_date = _m2_parse_date(row[0])
        if not rec_date or not _m2_in_cycle(rec_date, cycle_window):
            continue
        any_dates.append(rec_date)
        if _m2_source_covered(_m2_row_source(row, category)):
            covered_dates.append(rec_date)
    if covered_dates:
        return max(covered_dates)
    return max(any_dates) if any_dates else None


def _m2_bulk_converted_row(existing_row, new_row, category):
    """Row written over a historical absent row: record-based
    values/source/date from new_row, preserving any contact or
    class already on the absent row when the new row has none.
    TECHO stays Pending (entry still to do)."""
    merged = list(new_row)
    existing = list(existing_row or [])
    if "Anganwadi" in str(category):
        contact_i, class_i = 10, 14
    else:
        contact_i, class_i = 9, 12
    for i in (contact_i, class_i):
        if i < len(merged) and not str(merged[i]).strip() \
                and i < len(existing) and str(existing[i]).strip():
            merged[i] = existing[i]
    return merged


def _m2_bulk_row(category, bulk_date, institution, name, dob,
                 gender, height, weight, muac, contact, class_value,
                 status):
    """One daily-log row in the exact existing column order.
    Hb blank, disease None, TECHO Pending, record source."""
    if "Anganwadi" in str(category):
        return [str(bulk_date), institution, name, str(dob),
                str(gender), height, weight, muac, "", "None",
                contact or "", "", status, "Pending",
                class_value or "", M2_SOURCE_AWW]
    return [str(bulk_date), institution, name, str(dob),
            str(gender), height, weight, "", "None",
            contact or "", M2_SOURCE_SCHOOL, "Pending",
            class_value or ""]



# ==========================================
# SHARED REPORTING ENGINE (Module 12 v2)
# Single source of truth for Module 12 preview, monthly district
# Excel, Live Scoreboard and Month-wise History. Locked definitions
# (Nihar, 28 Dec 2026):
# - Headline screened = UNIQUE child per period; entries beside.
# - Cumulative (district Excel) = sum of monthly unique counts;
#   FY-unique children shown beside, never mixed.
# - District target 26,366 for pro-rata; roster target for
#   coverage/pending; both labelled.
# - Covered = Present + AWW/School Record + source-not-recorded;
#   Absent/Previous excluded from official counts (internal only).
# - District age bands 6w-3y / 3-6y / 6-18y at screening date.
# - Conditions via State Review 4D auto-clean (_sr_split_diseases)
#   then ONE canonical -> 44-row district map below.
# - Unassigned / both-team institutions flagged, never dropped
#   silently and never last-wins.
# - Manual block is asked, never assumed. THO aggregate only,
#   no child line list anywhere in Module 12.
# Pure helpers: no Sheet writes, no TTL, no child data in audit.
# ==========================================
REP_TEAMS = ("1240309", "1240315")
REP_BANDS = ("6w_3y", "3_6y", "6_18y")
REP_BAND_LABELS = {"6w_3y": "6 weeks-3 years", "3_6y": "3-6 years",
                   "6_18y": "6-18 years"}
REP_DISTRICT_TARGET = 26366
# District annual target split from the Nov 2026 workbook team sheets
# (B/H/N target cells). Sums to REP_DISTRICT_TARGET.
REP_DISTRICT_TARGETS = {
    "1240309": {"6w_3y": {"male": 1252, "female": 1096},
                "3_6y": {"male": 1236, "female": 1164},
                "6_18y": {"male": 5375, "female": 3375}},
    "1240315": {"6w_3y": {"male": 1484, "female": 1340},
                "3_6y": {"male": 1242, "female": 1248},
                "6_18y": {"male": 4149, "female": 3405}},
}
REP_CONDITION_ROWS = {
    25: "Neural tube defect", 26: "Down Syndrome",
    27: "Cleft Lip & Palate", 28: "Club foot",
    29: "Developmental dysplasia of the hip",
    30: "Congenital cataract", 31: "Congenital deafness",
    32: "Congenital heart diseases",
    33: "Retinopathy of Prematurity", 34: "Microcephaly",
    35: "Macrocephaly", 37: "Severe Anaemia",
    38: "Vitamin A deficiency", 39: "Vitamin D Deficiency",
    40: "SAM", 41: "Severe Thinning", 42: "Obesity", 43: "Goitre",
    44: "Severe Stunting", 45: "Vitamin B complex deficiency",
    47: "Skin conditions", 48: "Otitis Media",
    49: "Rheumatic heart disease", 50: "Reactive airway disease",
    51: "Dental Conditions", 52: "Convulsive disorders",
    53: "Childhood leprosy", 54: "Childhood TB",
    55: "Childhood Extra Pulmonary TB", 57: "Vision impairment",
    58: "Hearing Impairment", 59: "Neuro motor impairment",
    60: "Motor delay", 61: "Cognitive delay", 62: "Language delay",
    63: "Behaviour disorder (Autism)", 64: "Learning disorder",
    65: "ADHD", 66: "Others", 68: "Growing up concerns",
    69: "Substance abuse", 70: "Feel depressed",
    71: "Delay in menstruation", 72: "Irregular periods",
    73: "Pain/burning urination", 74: "Genitourinary discharge",
    75: "Pain during menstruation",
}
# Canonical condition (inner name, _sr_norm_text form) -> district row.
# Canonicals absent here have NO district row (moderate/mild anaemia,
# MAM, worms, squint, ...) and are reported in preview, not lost.
_REP_CANONICAL_TO_ROW = {
    "neural tube defect": 25, "down s syndrome": 26,
    "down syndrome": 26, "cleft lip palate cleft palate alone": 27,
    "cleft lip palate": 27, "club foot": 28,
    "developmental dysplasia of the hip": 29,
    "congenital cataract": 30, "congenital deafness": 31,
    "congenital heart disease": 32, "congenital heart diseases": 32,
    "retinopathy of prematurity": 33, "microcephaly": 34,
    "macrocephaly": 35, "severe anemia": 37, "severe anaemia": 37,
    "vitamin a deficiency bitot spots": 38,
    "vitamin a deficiency": 38,
    "vitamin d deficiency rickets": 39, "vitamin d deficiency": 39,
    "severe acute malnutrition sam": 40, "sam": 40,
    "severe thinning": 41, "obesity": 42, "goiter": 43,
    "goitre": 43, "severe stunting": 44,
    "vitamin b complex deficiency": 45, "skin conditions": 47,
    "otitis media": 48, "rheumatic heart disease": 49,
    "reactive airways disease": 50, "reactive airway disease": 50,
    "dental conditions dental caries": 51, "dental conditions": 51,
    "convulsive disorders": 52, "childhood leprosy": 53,
    "leprosy": 53, "childhood tb": 54, "tuberculosis": 54,
    "childhood extra pulmonary tb": 55, "vision impairment": 57,
    "refractive error": 57, "hearing impairment": 58,
    "neuro motor impairment": 59, "motor delay": 60,
    "locomotor impairment": 60, "cognitive delay": 61,
    "intellectual disability": 61, "language delay": 62,
    "behavior disorder autism": 63, "behaviour disorder autism": 63,
    "learning disorder": 64, "learning delay": 64,
    "attention deficit hyperactivity disorder adhd": 65, "adhd": 65,
    "others": 66, "growing up concerns": 68, "substance abuse": 69,
    "feel depressed": 70, "depression": 70,
    "delay in menstruation": 71, "irregular menstruation": 72,
    "irregular periods": 72, "pain burning urination": 73,
    "pain or burning sensation while urinating": 73,
    "genitourinary discharge": 74,
    "foul smelling discharge": 74, "pain during menstruation": 75,
}
REP_MANUAL_FIELDS = (
    ("form1_deliveries_1240309_male", "Form I deliveries 309 Male"),
    ("form1_deliveries_1240309_female", "Form I deliveries 309 Female"),
    ("form1_deliveries_1240315_male", "Form I deliveries 315 Male"),
    ("form1_deliveries_1240315_female", "Form I deliveries 315 Female"),
    ("form1_identified_1240309", "Form I defects identified 309"),
    ("form1_identified_1240315", "Form I defects identified 315"),
    ("form2_deliveries_1240309_male", "Form II HBNC deliveries 309 Male"),
    ("form2_deliveries_1240309_female", "Form II HBNC deliveries 309 Female"),
    ("form2_deliveries_1240315_male", "Form II HBNC deliveries 315 Male"),
    ("form2_deliveries_1240315_female", "Form II HBNC deliveries 315 Female"),
    ("form2_identified_1240309", "Form II defects identified 309"),
    ("form2_identified_1240315", "Form II defects identified 315"),
    ("referral_confirmed", "Referral confirmed (all conditions)"),
    ("referral_managed", "Referral managed (all conditions)"),
    ("deic_referred", "Children referred at DEIC"),
    ("cochlear_done", "Cochlear implants done"),
    ("spectacles", "Free spectacles distributed"),
    ("kidney_cases", "Kidney disease cases (school health)"),
    ("cancer_cases", "Cancer cases (school health)"),
    ("thalassemia_cases", "Thalassemia confirmed cases"),
    ("rare_disease_cases", "Rare disease children"),
    ("asha_count", "Number of ASHAs (Form II)"),
)


def _rep_parse_date(value):
    """Date/datetime/str -> date or None. Mixed formats, never guess
    a day/month swap beyond the parsers already used in the app."""
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    parsed = _m2_parse_date(value)
    if parsed:
        return parsed
    try:
        ts = _sr_parse_dates(pd.Series([str(value).strip()])).iloc[0]
        if pd.notna(ts):
            return ts.date()
    except Exception:
        pass
    return None


def _rep_gender(value):
    s = str(value or "").strip().upper()
    if s.startswith("M"):
        return "male"
    if s.startswith("F"):
        return "female"
    return None


def _rep_age_band(age_days):
    """District bands. Same boundaries as the Dec 2026 generator:
    <6 weeks or >18y is out of range (flagged, never forced)."""
    if age_days is None:
        return None
    if age_days < 42 or age_days > 18 * 365.25:
        return None
    if age_days <= 3 * 365.25:
        return "6w_3y"
    if age_days <= 6 * 365.25:
        return "3_6y"
    return "6_18y"


def _rep_condition_row(canonical):
    """Canonical _sr condition -> district row, or None (no row)."""
    inner = _re.sub(r"^\[(Defect|Deficiency|Disease|Delay|Other)\]\s*",
                    "", str(canonical or ""))
    return _REP_CANONICAL_TO_ROW.get(_sr_norm_text(inner))


def _rep_team_map(roster):
    """(category, normalised institution) -> set of team ids, plus a
    name-only fallback used only when it resolves to one team."""
    by_cat, by_name = {}, {}
    for rec in roster or []:
        team = _m2_team_id(rec.get("team", ""))
        inst = _sr_norm_text(rec.get("institution", ""))
        if not team or not inst:
            continue
        cat = "Anganwadi" if "Anganwadi" in str(
            rec.get("category", "")) else "School"
        by_cat.setdefault((cat, inst), set()).add(team)
        by_name.setdefault(inst, set()).add(team)
    return by_cat, by_name


def _rep_classify_logs(logs, roster):
    """Enrich log dicts once: date/dob/age band/gender/team/source/
    covered/child key/condition rows. Input dict keys: date, dob,
    gender, institution, category, name, diseases, status, source."""
    by_cat, by_name = _rep_team_map(roster)
    out = []
    for idx, rec in enumerate(logs or []):
        cat = "Anganwadi" if "Anganwadi" in str(
            rec.get("category", "")) else "School"
        inst = str(rec.get("institution", "") or "").strip()
        inst_key = _sr_norm_text(inst)
        teams = by_cat.get((cat, inst_key)) or by_name.get(inst_key) \
            or set()
        hint = _m2_team_id(rec.get("team", ""))
        if hint:
            teams = {hint}
        if len(teams) == 1:
            team, team_flag = next(iter(teams)), ""
        elif len(teams) > 1:
            team, team_flag = "", "both-teams"
        else:
            team, team_flag = "", "unassigned"
        date_obj = _rep_parse_date(rec.get("date"))
        dob_obj = _rep_parse_date(rec.get("dob"))
        age_days = ((date_obj - dob_obj).days
                    if date_obj and dob_obj else None)
        source = _m2_source_label(rec.get("source", ""),
                                  rec.get("status", ""))
        if source in M2_RECORD_SOURCES:
            source = _m2_record_source(cat)
        name = str(rec.get("name", "") or "").strip()
        child_key = _cov_child_key(name, rec.get("dob", ""), inst) \
            if name else "row-{}".format(idx)
        canonicals = _sr_split_diseases(rec.get("diseases", ""))
        status = str(rec.get("status", "") or "").strip().upper()
        if status == "SAM" and not any(
                "Acute Malnutrition (SAM)" in c for c in canonicals):
            canonicals.append("[Deficiency] Severe Acute "
                              "Malnutrition (SAM)")
        if status == "MAM" and not any(
                "Acute Malnutrition (MAM)" in c for c in canonicals):
            canonicals.append("[Deficiency] Moderate Acute "
                              "Malnutrition (MAM)")
        rows, no_row, unmapped = [], [], []
        for cond in canonicals:
            if cond.startswith("[Other] Unmapped:"):
                unmapped.append(cond.split(":", 1)[1].strip())
                continue
            row = _rep_condition_row(cond)
            if row:
                if row not in rows:
                    rows.append(row)
            else:
                no_row.append(cond)
        out.append({
            "date": date_obj, "dob": dob_obj, "age_days": age_days,
            "band": _rep_age_band(age_days),
            "gender": _rep_gender(rec.get("gender", "")),
            "category": cat, "institution": inst,
            "institution_key": inst_key, "team": team,
            "team_flag": team_flag, "source": source,
            "covered": _m2_source_covered(source),
            "child_key": child_key, "name_missing": not name,
            "name": name, "dob_raw": rec.get("dob", ""),
            "canonicals": canonicals,
            "condition_rows": rows, "no_row_conditions": no_row,
            "unmapped_conditions": unmapped, "status": status,
        })
    return out


def _rep_roster_target(roster, teams=None):
    """Roster counts by team/category (coverage target, labelled
    separately from the district target)."""
    from collections import Counter as _Counter
    counts = _Counter()
    institutions = {}
    for rec in roster or []:
        team = _m2_team_id(rec.get("team", ""))
        if not team or (teams and team not in teams):
            continue
        cat = "Anganwadi" if "Anganwadi" in str(
            rec.get("category", "")) else "School"
        if str(rec.get("name", "") or "").strip():
            counts[(team, cat)] += 1
        inst = _sr_norm_text(rec.get("institution", ""))
        if inst:
            institutions.setdefault((team, cat), set()).add(inst)
    return {
        "by_team_category": dict(counts),
        "total": sum(counts.values()),
        "annualised": sum(
            counts.get((t, "Anganwadi"), 0) * 2
            + counts.get((t, "School"), 0)
            for t in (teams or REP_TEAMS)),
        "institutions": {k: len(v) for k, v in institutions.items()},
    }


def _rep_aggregate_month(classified, year, month, teams, categories):
    """One month aggregate + bridge from classified rows."""
    from collections import Counter as _Counter
    start = datetime.date(year, month, 1)
    end = datetime.date(year, month,
                        _calendar.monthrange(year, month)[1])
    rows = [r for r in classified
            if r["date"] and start <= r["date"] <= end
            and r["category"] in categories]
    bridge = {"entries": len(rows), "absent_excluded": 0,
              "previous_excluded": 0, "covered_rows": 0,
              "other_team_rows": 0, "unassigned_rows": 0,
              "both_team_rows": 0, "unclassifiable_rows": 0,
              "classified_rows": 0, "duplicate_rows_removed": 0,
              "screened_cells": 0, "unique_children": 0}
    screened, conditions = _Counter(), _Counter()
    no_row, unmapped = _Counter(), _Counter()
    seen_cells, seen_cond = set(), set()
    unique_children, source_best = set(), {}
    visits, visits_cat = {}, {}
    unassigned_insts, both_team_insts = set(), set()
    for r in rows:
        if r["source"] == M2_SOURCE_ABSENT:
            bridge["absent_excluded"] += 1
            continue
        if r["source"] == M2_SOURCE_PREVIOUS:
            bridge["previous_excluded"] += 1
            continue
        if not r["covered"]:
            continue
        bridge["covered_rows"] += 1
        if r["team_flag"] == "unassigned":
            bridge["unassigned_rows"] += 1
            if r["institution"]:
                unassigned_insts.add(r["institution"])
            continue
        if r["team_flag"] == "both-teams":
            bridge["both_team_rows"] += 1
            if r["institution"]:
                both_team_insts.add(r["institution"])
            continue
        if r["team"] not in teams:
            bridge["other_team_rows"] += 1
            continue
        visits.setdefault(r["team"], set()).add(r["institution_key"])
        visits_cat.setdefault((r["team"], r["category"]),
                              set()).add(r["institution_key"])
        if not r["band"] or not r["gender"]:
            bridge["unclassifiable_rows"] += 1
            continue
        bridge["classified_rows"] += 1
        cell = (r["team"], r["band"], r["gender"], r["child_key"])
        if cell not in seen_cells:
            seen_cells.add(cell)
            screened[(r["team"], r["band"], r["gender"])] += 1
        unique_children.add(r["child_key"])
        unit = (r["team"], r["child_key"])
        prev = source_best.get(unit)
        source_best[unit] = _m2_best_source(
            [prev, r["source"]] if prev else [r["source"]])
        for row_no in r["condition_rows"]:
            ckey = (r["team"], r["band"], r["gender"], row_no,
                    r["child_key"])
            if ckey not in seen_cond:
                seen_cond.add(ckey)
                conditions[(r["team"], r["band"], r["gender"],
                            row_no)] += 1
        for cond in r["no_row_conditions"]:
            no_row[cond] += 1
        for cond in r["unmapped_conditions"]:
            unmapped[cond] += 1
    bridge["screened_cells"] = sum(screened.values())
    bridge["unique_children"] = len(unique_children)
    bridge["duplicate_rows_removed"] = (
        bridge["classified_rows"] - bridge["screened_cells"])
    source_split = _Counter(source_best.values())
    return {
        "screened": screened, "conditions": conditions,
        "bridge": bridge, "source_split": source_split,
        "visits": {t: len(v) for t, v in visits.items()},
        "visits_by_category": {k: len(v)
                               for k, v in visits_cat.items()},
        "no_row_conditions": no_row, "unmapped_conditions": unmapped,
        "unassigned_institutions": sorted(unassigned_insts),
        "both_team_institutions": sorted(both_team_insts),
        "unique_child_keys": unique_children,
    }


def _rep_monthly(logs, roster, year, month, teams=None,
                 categories=None, classified=None):
    """Monthly report result: preview == Excel input cells.

    Cumulative = sum of monthly unique counts Apr..selected month
    (district style); fy_unique_children beside it."""
    from collections import Counter as _Counter
    teams = tuple(teams or REP_TEAMS)
    categories = tuple(categories or ("Anganwadi", "School"))
    if classified is None:
        classified = _rep_classify_logs(logs, roster)
    fy_start_year = year if month >= 4 else year - 1
    months = []
    y, m = fy_start_year, 4
    while (y, m) <= (year, month):
        months.append((y, m))
        m += 1
        if m > 12:
            y, m = y + 1, 1
    cumulative, fy_unique = _Counter(), set()
    current = None
    for (yy, mm) in months:
        agg = _rep_aggregate_month(classified, yy, mm, teams,
                                   categories)
        cumulative.update(agg["screened"])
        fy_unique |= agg["unique_child_keys"]
        if (yy, mm) == (year, month):
            current = agg
    district_target = sum(
        REP_DISTRICT_TARGETS[t][b][g]
        for t in teams for b in REP_BANDS for g in ("male", "female"))
    months_elapsed = len(months)
    monthly_prorata = district_target / 12.0
    fy_prorata = district_target * months_elapsed / 12.0
    screened_total = sum(current["screened"].values())
    cumulative_total = sum(cumulative.values())
    warnings = []
    b = current["bridge"]
    if b["unassigned_rows"]:
        warnings.append(
            "{} covered rows in institutions not in roster "
            "(unassigned, excluded): {}".format(
                b["unassigned_rows"],
                ", ".join(current["unassigned_institutions"][:10])))
    if b["both_team_rows"]:
        warnings.append(
            "{} covered rows in institutions present in BOTH teams "
            "(excluded until renamed): {}".format(
                b["both_team_rows"],
                ", ".join(current["both_team_institutions"][:10])))
    if b["unclassifiable_rows"]:
        warnings.append(
            "{} covered rows excluded from age/gender cells "
            "(missing/out-of-range DOB or gender).".format(
                b["unclassifiable_rows"]))
    if current["no_row_conditions"]:
        warnings.append(
            "Conditions with no district row (shown, not in Excel): "
            + ", ".join("{} {}".format(k, v) for k, v in
                        current["no_row_conditions"].most_common(8)))
    if current["unmapped_conditions"]:
        warnings.append(
            "Unmapped condition text: " + ", ".join(
                "{} {}".format(k, v) for k, v in
                current["unmapped_conditions"].most_common(8)))
    return {
        "year": year, "month": month,
        "month_label": "{} {}".format(_calendar.month_name[month],
                                      year),
        "fy_label": "FY {}-{}".format(fy_start_year,
                                      str(fy_start_year + 1)[-2:]),
        "teams": teams, "categories": categories,
        "screened": current["screened"],
        "screened_total": screened_total,
        "unique_children": b["unique_children"],
        "entries": b["entries"], "bridge": b,
        "source_split": current["source_split"],
        "conditions": current["conditions"],
        "conditions_total": sum(current["conditions"].values()),
        "no_row_conditions": current["no_row_conditions"],
        "unmapped_conditions": current["unmapped_conditions"],
        "cumulative": cumulative,
        "cumulative_total": cumulative_total,
        "prior_cumulative": {
            k: cumulative.get(k, 0) - current["screened"].get(k, 0)
            for k in set(cumulative) | set(current["screened"])},
        "fy_unique_children": len(fy_unique),
        "visits": current["visits"],
        "visits_by_category": current["visits_by_category"],
        "district_target": district_target,
        "monthly_prorata": round(monthly_prorata, 1),
        "fy_prorata": round(fy_prorata, 1),
        "monthly_prorata_pct": round(
            screened_total / monthly_prorata * 100, 1)
        if monthly_prorata else 0.0,
        "fy_prorata_pct": round(cumulative_total / fy_prorata * 100, 1)
        if fy_prorata else 0.0,
        "roster_target": _rep_roster_target(roster, teams),
        "warnings": warnings,
        "unassigned_institutions":
            current["unassigned_institutions"],
        "both_team_institutions": current["both_team_institutions"],
    }


def _rep_history(logs, roster, fy_start_year, teams=None,
                 categories=None, today=None):
    """Month-wise FY table from the same engine (Apr..Mar)."""
    teams = tuple(teams or REP_TEAMS)
    categories = tuple(categories or ("Anganwadi", "School"))
    classified = _rep_classify_logs(logs, roster)
    today = today or datetime.date.today()
    rows = []
    y, m = fy_start_year, 4
    for _ in range(12):
        res = _rep_monthly(logs, roster, y, m, teams, categories,
                           classified=classified)
        rows.append({
            "Month": "{} {}".format(_calendar.month_abbr[m], y),
            "Screened (unique)": res["screened_total"],
            "Entries": res["entries"],
            "Cumulative (sum of months)": res["cumulative_total"],
            "FY unique children": res["fy_unique_children"],
            "Conditions": res["conditions_total"],
            "Visits (institutions)": sum(res["visits"].values()),
            "Monthly pro-rata %": res["monthly_prorata_pct"],
            "FY pro-rata %": res["fy_prorata_pct"],
            "_future": datetime.date(y, m, 1) > today,
        })
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return rows


def _rep_scoreboard(logs, roster, on_date=None, teams=None):
    """FY Live Scoreboard on the shared engine: cycle achievement,
    capped %, pending/excess, pro-rata-to-date, trend, pending
    institutions, projection. Absent excluded; unassigned shown."""
    from collections import Counter as _Counter
    on_date = on_date or datetime.date.today()
    teams = tuple(teams or REP_TEAMS)
    classified = _rep_classify_logs(logs, roster)
    fy_start_year = on_date.year if on_date.month >= 4 \
        else on_date.year - 1
    fy_start = datetime.date(fy_start_year, 4, 1)
    fy_end = datetime.date(fy_start_year + 1, 3, 31)
    windows = {
        "AW Cycle 1": (fy_start, datetime.date(fy_start_year, 9, 30),
                       "Anganwadi"),
        "AW Cycle 2": (datetime.date(fy_start_year, 10, 1), fy_end,
                       "Anganwadi"),
        "School FY": (fy_start, fy_end, "School"),
    }
    roster_t = _rep_roster_target(roster, teams)
    achieved, unassigned = {}, 0
    cond_fy, seen_cond = _Counter(), set()
    sam_children, mam_children = set(), set()
    for label, (start, end, cat) in windows.items():
        per_team = {t: set() for t in teams}
        for r in classified:
            if not (r["date"] and start <= r["date"] <= end
                    and r["category"] == cat and r["covered"]):
                continue
            if r["team"] in teams and r["band"] and r["gender"]:
                per_team[r["team"]].add(r["child_key"])
        achieved[label] = {t: len(v) for t, v in per_team.items()}
    for r in classified:
        if not (r["date"] and fy_start <= r["date"] <= on_date
                and r["covered"]):
            continue
        if r["team_flag"]:
            unassigned += 1
            continue
        if r["team"] not in teams or not r["band"] or not r["gender"]:
            continue
        for row_no in r["condition_rows"]:
            key = (row_no, r["child_key"])
            if key not in seen_cond:
                seen_cond.add(key)
                cond_fy[row_no] += 1
        if 40 in r["condition_rows"]:
            sam_children.add(r["child_key"])
        if any("Moderate Acute Malnutrition" in c
               for c in r["no_row_conditions"]):
            mam_children.add(r["child_key"])
    team_rows = []
    for t in teams:
        aw_target = roster_t["by_team_category"].get(
            (t, "Anganwadi"), 0)
        sch_target = roster_t["by_team_category"].get((t, "School"), 0)
        annual_target = aw_target * 2 + sch_target
        annual_achieved = (achieved["AW Cycle 1"][t]
                           + achieved["AW Cycle 2"][t]
                           + achieved["School FY"][t])
        stats = _sr_coverage_stats(annual_target, annual_achieved)
        team_rows.append({
            "Team": "TEAM-" + t, "AW roster": aw_target,
            "School roster": sch_target,
            "Annualised target": annual_target,
            "AW Cycle 1": achieved["AW Cycle 1"][t],
            "AW Cycle 2": achieved["AW Cycle 2"][t],
            "School FY": achieved["School FY"][t],
            "Achieved": annual_achieved,
            "Coverage % (capped)": stats["capped_pct"],
            "Raw %": stats["raw_pct"], "Pending": stats["pending"],
            "Excess": stats["excess"]})
    total_target = sum(r["Annualised target"] for r in team_rows)
    total_achieved = sum(r["Achieved"] for r in team_rows)
    total_stats = _sr_coverage_stats(total_target, total_achieved)
    fy_days = (fy_end - fy_start).days + 1
    elapsed = max(min((on_date - fy_start).days + 1, fy_days), 0)
    prorata_expected = total_target * elapsed / fy_days \
        if fy_days else 0
    district_target = sum(
        REP_DISTRICT_TARGETS[t][b][g]
        for t in teams for b in REP_BANDS for g in ("male", "female"))
    # Trend + recent rate for projection.
    trend = _rep_history(logs, roster, fy_start_year, teams,
                         today=on_date)
    recent_start = on_date - datetime.timedelta(days=27)
    recent_unique = len({
        r["child_key"] for r in classified
        if r["date"] and recent_start <= r["date"] <= on_date
        and r["covered"] and r["team"] in teams
        and r["band"] and r["gender"]})
    daily_rate = recent_unique / 28.0
    pending = total_stats["pending"]
    projected = None
    if pending == 0:
        projected = on_date
    elif daily_rate > 0:
        projected = on_date + datetime.timedelta(
            days=int(pending / daily_rate) + 1)
    # Pending institutions via Coverage v2 builder (same definitions).
    inst_status = _Counter()
    try:
        for cat in ("Anganwadi", "School"):
            cov = _cov_build(
                [dict(r, category=cat) for r in roster
                 if ("Anganwadi" in str(r.get("category", "")))
                 == (cat == "Anganwadi")],
                [{"date": r["date"], "institution": r["institution"],
                  "name": r.get("name", ""), "dob": r.get("dob_raw", ""), "source": r["source"]}
                 for r in classified if r["category"] == cat],
                cat, on_date=on_date, allowed_teams=set(teams))
            for row in cov["rows"]:
                inst_status[row["Status"]] += 1
    except Exception:
        inst_status = _Counter()
    return {
        "fy_label": "FY {}-{}".format(fy_start_year,
                                      str(fy_start_year + 1)[-2:]),
        "team_rows": team_rows, "total_target": total_target,
        "total_achieved": total_achieved,
        "coverage": total_stats,
        "prorata_expected": round(prorata_expected),
        "prorata_pct": round(total_achieved / prorata_expected * 100, 1)
        if prorata_expected else 0.0,
        "district_target": district_target,
        "roster_target": roster_t,
        "unassigned_covered_rows": unassigned,
        "conditions_fy": cond_fy,
        "conditions_total": sum(cond_fy.values()),
        "sam_children": len(sam_children),
        "mam_children": len(mam_children),
        "trend": [r for r in trend if not r["_future"]],
        "recent_daily_rate": round(daily_rate, 1),
        "projected_completion": projected,
        "institution_status": dict(inst_status),
    }


def _rep_can(user, action):
    """Module 12 permissions, enforced in code before preview/
    download/manual edit. Super Admin: full. THO: aggregate
    preview + Excel download, no manual edit, no line list (none
    exists). MO/staff/Viewer/ANM/Pharmacist/CMTC: no access."""
    preset = str((user or {}).get("preset", "")).strip()
    if preset == "Super Admin":
        return action in ("preview", "download", "manual", "history",
                          "scoreboard")
    if preset == "THO":
        return action in ("preview", "download", "history",
                          "scoreboard")
    return False


def _rep_allowed_teams(user):
    # Only Super Admin and THO reach Module 12; both see both teams.
    return REP_TEAMS


def _rep_validate(result, manual=None, require_manual=False):
    """Validation gate. Returns (errors, warnings). Manual block is
    asked, never assumed: final download needs explicit confirm."""
    errors, warnings = [], list(result.get("warnings", []))
    band_sum = sum(result["screened"].values())
    if band_sum != result["screened_total"]:
        errors.append("Age/gender cells do not sum to screened total.")
    for key, val in result["screened"].items():
        if result["cumulative"].get(key, 0) < val:
            errors.append(
                "Cumulative below current month for {}.".format(key))
            break
    if result["screened_total"] == 0:
        warnings.append("No classified screened children this month.")
    manual = manual or {}
    if require_manual and not manual.get("_verified"):
        errors.append(
            "Manual block (Form I/II, referral, DEIC/spectacles) "
            "not verified yet. Fill it or confirm true zeros.")
    for key, label in REP_MANUAL_FIELDS:
        val = manual.get(key)
        if val is not None and (not isinstance(val, (int, float))
                                or val < 0):
            errors.append("{} must be zero or more.".format(label))
    return errors, warnings


def _rep_audit(event, result=None, outcome=""):
    """Audit preview/download/manual with month/team/total only."""
    try:
        details = ""
        if result:
            details = "month={}-{:02d}; teams={}; screened={}; " \
                      "outcome={}".format(
                          result["year"], result["month"],
                          ",".join(result["teams"]),
                          result["screened_total"], outcome)[:300]
        _auth_audit(event, module="12. Automated State Report",
                    details=details)
        _auth_flush_audit()
    except Exception:
        pass


def _rep_logs_from_frame(frame, category):
    """Daily-log frame -> engine log dicts (exact header names first,
    contains-match fallback; Entry_Source/Status carried)."""
    if frame is None or getattr(frame, "empty", True):
        return []
    date_col = _cov_find_col(frame, ["screening date", "date"])
    inst_col = _cov_find_col(frame, ["institute", "institution"])
    name_col = _cov_find_col(frame, ["child name", "student name"])
    dob_col = _cov_find_col(frame, ["dob"])
    gender_col = _cov_find_col(frame, ["gender"])
    disease_col = _cov_find_col(frame, ["diseases", "disease", "4d"])
    status_col = _cov_find_col(frame, ["status"])
    source_col = _cov_find_col(frame, ["entry_source"])
    if not date_col or not inst_col:
        return []
    records = []
    for _, rec in frame.iterrows():
        records.append({
            "date": rec.get(date_col, ""),
            "institution": rec.get(inst_col, ""),
            "name": rec.get(name_col, "") if name_col else "",
            "dob": rec.get(dob_col, "") if dob_col else "",
            "gender": rec.get(gender_col, "") if gender_col else "",
            "diseases": rec.get(disease_col, "")
            if disease_col else "",
            "status": rec.get(status_col, "") if status_col else "",
            "source": rec.get(source_col, "") if source_col else "",
            "category": category})
    return records


def _rep_roster_from_frames(aw_frame, school_frame):
    roster = []
    for frame, cat in ((aw_frame, "Anganwadi"),
                       (school_frame, "School")):
        for rec in _cov_roster_from_frame(frame, cat):
            rec = dict(rec)
            rec["category"] = cat
            roster.append(rec)
    return roster



# ==========================================
# MODULE 14: TECHO AUTOMATION CONTROL CENTRE
# Repurposed 30 Dec 2026: entry itself is automated (techo.bat),
# teacher sharing lives in Module 2. This module is the bookkeeping
# control centre, Super Admin only (automation is Nihar's personal
# tool, like Module 12/17/bulk-record/diary exclusivity):
# backlog dashboard, queue builder, completion sync, manual
# worklist. Pure helpers below; no Sheet writes, no TTL, no child
# data in audit details (counts/route/institution only).
# ==========================================
TECHO_MENU = "14. TECHO Automation Control Centre"
TECHO_QUEUE_FIELDS = [
    "institution_type", "institution_name", "class_section",
    "child_name", "techo_id_or_grno", "dob", "gender",
    "service_date", "weight_kg", "height_cm", "muac_cm", "oedema",
    "hb_g_dl", "vision_left", "vision_right", "spectacles",
    "conditions", "referral", "referral_facility", "contact_number",
    "entry_source", "screening_id",
]
# Same sets as techo-automation (EASY_SCHOOL / DEIC_CONDITIONS):
# mild/moderate anemia = IFA only, refractive = vision 6/9 only,
# neither is 4D Yes nor referred. Major birth defects /
# developmental delays -> DEIC Junagadh, rest -> SDH Visavadar.
TECHO_EASY_CONDITIONS = {
    "mild anemia", "moderate anemia", "mild anaemia",
    "moderate anaemia", "refractive error", "refractive errors",
}
TECHO_DEIC_CONDITIONS = {
    "chd", "congenital heart disease", "cleft lip", "cleft palate",
    "cleft lip/palate", "club foot", "down syndrome",
    "neural tube defect", "major birth defect",
    "developmental delay", "major developmental delay",
    "language delay", "motor delay", "global developmental delay",
    "learning disorder",
}
TECHO_DONE_WORDS = {"done", "submitted", "success", "successful",
                    "completed", "complete", "entered", "saved"}


def _techo_can(user, action):
    """Module 14: Super Admin only. Enforced in code, not menu."""
    preset = str((user or {}).get("preset", "")).strip()
    action = str(action or "").strip().lower()
    if preset == "Super Admin":
        return action in ("view", "queue_download", "mark_done",
                          "worklist_download")
    return False


def _techo_norm(value):
    text = str(value or "").strip().lower()
    if text in ("nan", "none", "nat", "<na>"):
        return ""
    return " ".join(text.split())


def _techo_clean(value):
    text = str(value or "").strip()
    return "" if text.lower() in ("nan", "none", "nat", "<na>") else text


def _techo_parse_date(value):
    """Mixed ISO / DD-MM-YYYY / DD/MM/YYYY -> date or None."""
    text = _techo_clean(value)
    if not text:
        return None
    text = text.split(" ")[0].strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y",
                "%Y/%m/%d", "%d-%m-%y"):
        try:
            return datetime.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _techo_parse_conditions(value):
    """Disease cell -> canonical condition list. Same rules as
    techo-automation parse_export_diseases: split '+', strip
    [category] tags/emoji, Dc/Dental Caries -> Dental Conditions,
    None -> []."""
    out = []
    for part in str(value or "").split("+"):
        cond = part.strip()
        if cond.startswith("[") and "]" in cond:
            cond = cond.split("]", 1)[1].strip()
        cond = cond.lstrip("0123456789. ").strip()
        while cond and not cond[0].isalpha():
            cond = cond[1:].strip()
        if not cond or _techo_norm(cond) == "none":
            continue
        if _techo_norm(cond) in ("dc", "dental caries",
                                 "dental conditions / dental caries"):
            cond = "Dental Conditions"
        if cond not in out:
            out.append(cond)
    return out


def _techo_condition_group(conditions):
    """normal / easy (automation school-normal) / manual."""
    conds = list(conditions or [])
    if not conds:
        return "normal"
    if all(_techo_norm(c) in TECHO_EASY_CONDITIONS for c in conds):
        return "easy"
    return "manual"


def _techo_referral(conditions):
    """(referral Yes/No, facility). Easy conditions never referred."""
    conds = list(conditions or [])
    if not conds or _techo_condition_group(conds) == "easy":
        return "No", ""
    if any(_techo_norm(c) in TECHO_DEIC_CONDITIONS for c in conds):
        return "Yes", "DEIC Junagadh"
    return "Yes", "SDH Visavadar"


def _techo_source(value, status, category):
    """Canonical entry source via Module 2 labels; record source
    relabelled by category (school rows never AWW Record)."""
    source = _m2_source_label(value, status)
    if source in M2_RECORD_SOURCES:
        return _m2_record_source(category)
    return source


def _techo_covered(source):
    return source in (M2_SOURCE_PRESENT, M2_SOURCE_UNKNOWN) \
        or source in M2_RECORD_SOURCES


# Daily-log positional columns (header lookup first, these as
# fallback): AW [Date, Institute, Child Name, DOB, Gender, Height,
# Weight, MUAC, Hb, Disease, Contact, TechoID, Status,
# TECHO_Status, Class, Entry_Source]; School [Date, Institution,
# Student Name, DOB, Gender, Height, Weight, Hb, Disease, Contact,
# Entry_Source, TECHO_Status, Class].
_TECHO_COL_ALIASES = {
    "date": ("screening date", "date"),
    "institution": ("institute", "institution"),
    "name": ("child name", "student name", "name"),
    "dob": ("dob", "date of birth"),
    "gender": ("gender", "sex"),
    "height": ("height", "height (cm)"),
    "weight": ("weight", "weight (kg)"),
    "muac": ("muac",),
    "hb": ("hb", "hb level", "haemoglobin", "hemoglobin"),
    "disease": ("disease", "diseases", "condition", "conditions"),
    "contact": ("contact", "contact number", "mobile"),
    "class": ("class", "standard", "class_section"),
    "source": ("entry_source", "entry source", "source"),
    "status": ("status",),
    "techo_status": ("techo_status", "techo status"),
}
_TECHO_COL_POS = {
    "Anganwadi": {"date": 0, "institution": 1, "name": 2, "dob": 3,
                  "gender": 4, "height": 5, "weight": 6, "muac": 7,
                  "hb": 8, "disease": 9, "contact": 10,
                  "status": 12, "techo_status": 13, "class": 14,
                  "source": 15},
    "School": {"date": 0, "institution": 1, "name": 2, "dob": 3,
               "gender": 4, "height": 5, "weight": 6, "muac": -1,
               "hb": 7, "disease": 8, "contact": 9, "source": 10,
               "techo_status": 11, "class": 12, "status": -1},
}


def _techo_col_map(columns, category):
    """Field -> column index (header alias, else positional)."""
    headers = [_techo_norm(c) for c in list(columns or [])]
    pos = _TECHO_COL_POS.get(category, _TECHO_COL_POS["School"])
    out = {}
    for field, aliases in _TECHO_COL_ALIASES.items():
        idx = -1
        for alias in aliases:
            if alias in headers:
                idx = headers.index(alias)
                break
        if idx < 0:
            idx = pos.get(field, -1)
        out[field] = idx
    return out


def _techo_team_map(mapping_frame):
    """Normalised institution -> team from facility_mapping.
    Conflicting teams for one name -> '' (flagged unassigned,
    never last-wins)."""
    teams = {}
    if mapping_frame is None or getattr(mapping_frame, "empty", True):
        return teams
    for rec in mapping_frame.to_dict("records"):
        low = {str(k).strip().lower(): v for k, v in dict(rec).items()}
        name = _techo_norm(low.get("institution_name", ""))
        team = _m2_team_id(low.get("team", ""))
        if not name or not team:
            continue
        if name in teams and teams[name] != team:
            teams[name] = ""
        elif name not in teams:
            teams[name] = team
    return teams


def _techo_records(frame, category, team_by_inst=None):
    """Daily-log frame -> record dicts with Sheet row identity.
    Row number = position + 2 (header row 1), matching how the
    frame was fetched; Done writes use this, never name alone."""
    records = []
    if frame is None or getattr(frame, "empty", True):
        return records
    columns = list(frame.columns)
    col = _techo_col_map(columns, category)
    team_by_inst = team_by_inst or {}
    for pos, rec in enumerate(frame.to_dict("records")):
        values = [rec.get(c, "") for c in columns]

        def _get(field):
            idx = col.get(field, -1)
            return _techo_clean(values[idx]) \
                if 0 <= idx < len(values) else ""

        institution = _get("institution")
        conditions = _techo_parse_conditions(_get("disease"))
        source = _techo_source(_get("source"), _get("status"),
                                category)
        records.append({
            "sheet": ("daily_screenings_aw"
                      if category == "Anganwadi"
                      else "daily_screenings_schools"),
            "row": pos + 2,
            "category": category,
            "date": _get("date"),
            "date_obj": _techo_parse_date(_get("date")),
            "institution": institution,
            "team": team_by_inst.get(_techo_norm(institution), ""),
            "name": _get("name"),
            "dob": _get("dob"),
            "dob_obj": _techo_parse_date(_get("dob")),
            "gender": _get("gender"),
            "height": _get("height"),
            "weight": _get("weight"),
            "muac": _get("muac"),
            "hb": _get("hb"),
            "disease": _get("disease"),
            "conditions": conditions,
            "group": _techo_condition_group(conditions),
            "contact": _get("contact"),
            "class": _get("class"),
            "source": source,
            "techo_status": _get("techo_status"),
        })
    return records



def _techo_is_pending(rec):
    return _techo_norm(rec.get("techo_status")) == "pending" \
        and _techo_covered(rec.get("source", ""))


def _techo_is_done(rec):
    return _techo_norm(rec.get("techo_status")) == "done" \
        and _techo_covered(rec.get("source", ""))


def _techo_backlog(records, today=None):
    """Pending/Done totals + breakdowns. Absent/Previous rows are
    excluded from both (no TECHO entry owed) and counted apart."""
    today = today or datetime.date.today()
    pending = [r for r in records if _techo_is_pending(r)]
    done = [r for r in records if _techo_is_done(r)]
    excluded = [r for r in records
                if not _techo_covered(r.get("source", ""))]

    def _count(rows, key_fn):
        out = {}
        for r in rows:
            key = key_fn(r) or "Unassigned"
            out[key] = out.get(key, 0) + 1
        return dict(sorted(out.items(), key=lambda kv: -kv[1]))

    ageing = {"This week (<=7 days)": 0, "This month (8-31 days)": 0,
              "Older (>31 days)": 0, "Date not recorded": 0}
    for r in pending:
        if r.get("date_obj") is None:
            ageing["Date not recorded"] += 1
        else:
            age = (today - r["date_obj"]).days
            if age <= 7:
                ageing["This week (<=7 days)"] += 1
            elif age <= 31:
                ageing["This month (8-31 days)"] += 1
            else:
                ageing["Older (>31 days)"] += 1
    return {
        "pending": len(pending), "done": len(done),
        "excluded_absent_previous": len(excluded),
        "pending_school": sum(1 for r in pending
                              if r["category"] == "School"),
        "pending_aw": sum(1 for r in pending
                          if r["category"] == "Anganwadi"),
        "ageing": ageing,
        "by_team": _count(pending, lambda r: r.get("team")),
        "by_institution": _count(
            pending,
            lambda r: "{} ({})".format(r["institution"],
                                       r["category"])),
        "by_month": _count(
            pending,
            lambda r: r["date_obj"].strftime("%Y-%m")
            if r.get("date_obj") else "Date not recorded"),
        "by_source": _count(pending, lambda r: r.get("source")),
        "by_group": _count(pending, lambda r: r.get("group")),
    }


def _techo_queue_row(rec):
    """One school/Anganwadi record -> queue CSV row.
    Integer height (decimal rejected live), Hb 0 = not done,
    refractive vision 6/9, easy conditions never referred."""
    conditions = rec.get("conditions") or []
    referral, facility = _techo_referral(conditions)
    height = _techo_clean(rec.get("height"))
    try:
        height = str(int(float(height) + 0.5))
    except (TypeError, ValueError):
        pass
    hb = _techo_clean(rec.get("hb"))
    if hb in ("0", "0.0"):
        hb = ""
    refractive = any(_techo_norm(c) in ("refractive error",
                                        "refractive errors")
                     for c in conditions)
    dob_obj = rec.get("dob_obj")
    date_obj = rec.get("date_obj")
    return {
        "institution_type": rec.get("category", "School"),
        "institution_name": rec.get("institution", ""),
        "class_section": rec.get("class", ""),
        "child_name": rec.get("name", ""),
        "techo_id_or_grno": "",
        "dob": dob_obj.isoformat() if dob_obj
               else _techo_clean(rec.get("dob")),
        "gender": rec.get("gender", ""),
        "service_date": date_obj.isoformat() if date_obj else "",
        "weight_kg": rec.get("weight", ""),
        "height_cm": height,
        "muac_cm": rec.get("muac", ""), "oedema": "", "hb_g_dl": hb,
        "vision_left": "6/9" if refractive else "6/6",
        "vision_right": "6/6", "spectacles": "No",
        "conditions": "; ".join(conditions),
        "referral": referral, "referral_facility": facility,
        "contact_number": rec.get("contact", ""),
        "entry_source": rec.get("source", ""),
        # Same id shape make_queues.py builds from the export ID
        # column (frame index = Sheet row - 2), so automation
        # done-state matches whichever route built the queue.
        "screening_id": "RBSK-{}".format(int(rec.get("row", 2)) - 2),
    }


def _techo_queue_rows(records, institution, start=None, end=None,
                      only_pending=True, category="School"):
    """Queue rows for one institution + date window.
    Absent/Previous never queued (covered sources only)."""
    rows = []
    for rec in records:
        if rec.get("category") != category:
            continue
        if _techo_norm(rec.get("institution")) != \
                _techo_norm(institution):
            continue
        if not _techo_covered(rec.get("source", "")):
            continue
        if only_pending and not _techo_is_pending(rec):
            continue
        if start and (rec.get("date_obj") is None
                      or rec["date_obj"] < start):
            continue
        if end and (rec.get("date_obj") is None
                    or rec["date_obj"] > end):
            continue
        rows.append(_techo_queue_row(rec))
    return rows


def _techo_child_key(rec):
    dob = rec.get("dob_obj")
    return "|".join([
        _cov_name_key(rec.get("name", "")),
        dob.isoformat() if dob else _techo_norm(rec.get("dob")),
        _techo_norm(rec.get("institution"))])


def _techo_match_done(records, uploaded_rows):
    """Automation log / done-list rows -> pending records to mark
    Done. Match by screening_id, else canonical name+DOB+
    institution, else canonical name+DOB when unique pending.
    Rows whose status says not-done are ignored. Ambiguous
    matches are never guessed."""
    pending = [r for r in records if _techo_is_pending(r)]
    by_sid, by_key, by_name_dob = {}, {}, {}
    for rec in pending:
        if rec.get("category") == "School":
            by_sid["RBSK-{}".format(int(rec["row"]) - 2)] = rec
        by_key.setdefault(_techo_child_key(rec), []).append(rec)
        dob = rec.get("dob_obj")
        nd = "|".join([_cov_name_key(rec.get("name", "")),
                       dob.isoformat() if dob
                       else _techo_norm(rec.get("dob"))])
        by_name_dob.setdefault(nd, []).append(rec)
    matched, seen_rows = [], set()
    unmatched = ambiguous = ignored = 0
    for raw in uploaded_rows or []:
        row = {str(k).strip().lower(): v
               for k, v in dict(raw or {}).items()}
        status = _techo_norm(row.get("status", row.get(
            "result", row.get("techo_status", ""))))
        if status and status not in TECHO_DONE_WORDS:
            ignored += 1
            continue
        sid = _techo_clean(row.get("screening_id", "")).upper()
        rec = by_sid.get(sid) if sid else None
        if rec is None:
            name = row.get("child_name", row.get(
                "student name", row.get("name", row.get(
                    "member name", ""))))
            dob_obj = _techo_parse_date(row.get(
                "dob", row.get("date of birth", "")))
            inst = row.get("institution_name", row.get(
                "institution", row.get("institute", "")))
            probe = {"name": name, "dob_obj": dob_obj,
                     "dob": row.get("dob", ""), "institution": inst}
            cands = by_key.get(_techo_child_key(probe), [])
            if not cands and not _techo_clean(inst):
                nd = "|".join([
                    _cov_name_key(name),
                    dob_obj.isoformat() if dob_obj
                    else _techo_norm(row.get("dob", ""))])
                cands = by_name_dob.get(nd, [])
            if len(cands) == 1:
                rec = cands[0]
            elif len(cands) > 1:
                ambiguous += 1
                continue
        if rec is None:
            unmatched += 1
            continue
        key = (rec["sheet"], rec["row"])
        if key not in seen_rows:
            seen_rows.add(key)
            matched.append(rec)
    return {"matched": matched, "unmatched": unmatched,
            "ambiguous": ambiguous, "ignored_not_done": ignored}


def _techo_gujarati_to_english(text):
    """Gujarati name -> rough Latin transliteration for phonetic
    reconciliation against TECHO exports (existing Module 14
    Auto-Sync behaviour, kept)."""
    if not text:
        return ""
    char_map = {
        'અ': 'A', 'આ': 'A', 'ઇ': 'I', 'ઈ': 'I', 'ઉ': 'U',
        'ઊ': 'U', 'એ': 'E', 'ઐ': 'AI', 'ઓ': 'O', 'ઔ': 'AU',
        'ક': 'K', 'ખ': 'KH', 'ગ': 'G', 'ઘ': 'GH', 'ચ': 'CH',
        'છ': 'CH', 'જ': 'J', 'ઝ': 'Z', 'ટ': 'T', 'ઠ': 'TH',
        'ડ': 'D', 'ઢ': 'DH', 'ણ': 'N', 'ત': 'T', 'થ': 'TH',
        'દ': 'D', 'ધ': 'DH', 'ન': 'N', 'પ': 'P', 'ફ': 'F',
        'બ': 'B', 'ભ': 'BH', 'મ': 'M', 'ય': 'Y', 'ર': 'R',
        'લ': 'L', 'વ': 'V', 'શ': 'SH', 'ષ': 'SH', 'સ': 'S',
        'હ': 'H', 'ળ': 'L', 'ક્ષ': 'KSH', 'જ્ઞ': 'GN', 'ા': 'A',
        'િ': 'I', 'ી': 'I', 'ુ': 'U', 'ૂ': 'U', 'ે': 'E',
        'ૈ': 'AI', 'ો': 'O', 'ૌ': 'AU', 'ં': 'N',
    }
    clean = str(text).split('/')[0].strip()
    return "".join(char_map.get(c, "") for c in clean)


def _techo_reconcile(pending_records, techo_rows):
    """Phonetic reconciliation vs a TECHO export (Member Name +
    Date Of Birth). Canonical name key (mother token dropped)
    before scoring; DOB must agree; score > 0.6."""
    import difflib as _difflib
    techo = []
    for raw in techo_rows or []:
        row = {str(k).strip().lower(): v
               for k, v in dict(raw or {}).items()}
        techo.append({
            "name": _techo_clean(row.get("member name", "")),
            "trans": _techo_gujarati_to_english(
                row.get("member name", "")),
            "dob_obj": _techo_parse_date(
                row.get("date of birth", row.get("dob", ""))),
            "raw": raw,
        })
    matched, missing, used = [], [], set()
    for rec in pending_records or []:
        best_score, best_idx = 0.0, None
        emr_name = _cov_name_key(
            str(rec.get("name", "")).split('/')[0]).upper()
        for idx, trow in enumerate(techo):
            if idx in used:
                continue
            if rec.get("dob_obj") is None \
                    or trow["dob_obj"] != rec["dob_obj"]:
                continue
            score = _difflib.SequenceMatcher(
                None, emr_name, trow["trans"]).ratio()
            if score > best_score:
                best_score, best_idx = score, idx
        if best_idx is not None and best_score > 0.6:
            used.add(best_idx)
            matched.append({"record": rec,
                            "techo_name": techo[best_idx]["name"],
                            "score": best_score})
        else:
            missing.append(rec)
    extra = [techo[i] for i in range(len(techo)) if i not in used]
    return {"matched": matched, "missing": missing, "extra": extra}


def _techo_manual_reason(rec):
    """Why automation cannot do this pending child, or ''."""
    if not _techo_is_pending(rec):
        return ""
    if rec.get("category") == "Anganwadi":
        if rec.get("conditions"):
            return "Anganwadi condition - manual 4D entry"
        dob, when = rec.get("dob_obj"), rec.get("date_obj")
        if dob and when:
            age_months = (when - dob).days / 30.44
            if age_months < 6:
                return "Age below 6 months at screening"
        return ""
    if rec.get("group") == "manual":
        return "Other condition - manual TECHO entry"
    return ""


def _techo_manual_worklist(records):
    out = []
    for rec in records:
        reason = _techo_manual_reason(rec)
        if reason:
            out.append(dict(rec, manual_reason=reason))
    return sorted(out, key=lambda r: (r["category"],
                                      r["institution"],
                                      r["date_obj"]
                                      or datetime.date.max,
                                      r["name"]))


def _techo_done_cells(records, status_col_by_sheet,
                      value="Done"):
    """(sheet, row, col, value) cells, deduped by row."""
    cells, seen = [], set()
    for rec in records or []:
        col = status_col_by_sheet.get(rec.get("sheet"))
        if not col:
            continue
        key = (rec["sheet"], int(rec["row"]))
        if key in seen:
            continue
        seen.add(key)
        cells.append((rec["sheet"], int(rec["row"]), int(col),
                      value))
    return cells


def _techo_bulk_close_preview(records, cutoff, category="All",
                              team="All", include_manual=True):
    """Preview bulk-closing old TECHO backlog before a cutoff.

    Selected = covered Pending rows screened strictly before
    cutoff. Recent (>= cutoff), undated, out-of-scope and (when
    include_manual is False) manual-worklist rows stay Pending.
    Pure preview: no Sheet write. Caller must show counts and
    get explicit admin confirmation before marking Done.
    """
    if cutoff is None:
        raise ValueError("cutoff date is required")
    pending = [r for r in records or [] if _techo_is_pending(r)]
    selected, held = [], []
    held_reasons = {"recent": 0, "undated": 0, "manual": 0,
                    "out_of_scope": 0}
    for rec in pending:
        if category not in ("All", "", None) \
                and rec.get("category") != category:
            held.append(rec); held_reasons["out_of_scope"] += 1
            continue
        rec_team = rec.get("team") or "Unassigned"
        if team not in ("All", "", None) and rec_team != team:
            held.append(rec); held_reasons["out_of_scope"] += 1
            continue
        if rec.get("date_obj") is None:
            held.append(rec); held_reasons["undated"] += 1
            continue
        if rec["date_obj"] >= cutoff:
            held.append(rec); held_reasons["recent"] += 1
            continue
        if not include_manual and _techo_manual_reason(rec):
            held.append(rec); held_reasons["manual"] += 1
            continue
        selected.append(rec)

    def _count(rows, key_fn):
        out = {}
        for r in rows:
            key = key_fn(r) or "Unassigned"
            out[key] = out.get(key, 0) + 1
        return dict(sorted(out.items(), key=lambda kv: -kv[1]))

    return {
        "cutoff": cutoff,
        "selected": selected,
        "selected_count": len(selected),
        "pending_before": len(pending),
        "remaining_pending": held,
        "remaining_count": len(held),
        "held_reasons": held_reasons,
        "manual_in_selected": sum(
            1 for r in selected if _techo_manual_reason(r)),
        "by_category": _count(selected, lambda r: r.get("category")),
        "by_team": _count(selected, lambda r: r.get("team")),
        "by_group": _count(selected, lambda r: r.get("group")),
        "by_source": _count(selected, lambda r: r.get("source")),
        "by_month": dict(sorted(_count(
            selected,
            lambda r: r["date_obj"].strftime("%Y-%m")).items())),
        "by_institution": _count(
            selected,
            lambda r: "{} ({})".format(r["institution"],
                                       r["category"])),
    }



# ==========================================
# MODULE 17 STEP 2: FACILITY ASSESSMENT & NQAS READINESS
# Scope = facility_mapping tab (source of truth for PHC /
# Sub-Centre / Village / team per institution) with roster
# geography as labelled fallback only. Counting reuses the
# Module 12 shared engine definitions (_rep_classify_logs):
# unique-child headline, entries beside it, absent/previous
# excluded, record source labelled, one condition map.
# No third counter, no Sheet writes, no TTL. Pure helpers
# (no child/contact data in any aggregate or audit detail).
# ==========================================
FAC_MAPPING_TAB = "facility_mapping"
FAC_FACILITY_TYPES = ("PHC", "Sub-Centre", "Village", "Institution")
FAC_PERIOD_TYPES = ("Month", "FY", "Cycle 1", "Cycle 2")


def _fac_clean(value):
    text = str(value or "").strip()
    return "" if text.lower() in ("nan", "none", "nat", "<na>") else text


def _fac_category(value):
    text = _fac_clean(value).lower()
    return "Anganwadi" if text in ("awc", "anganwadi") or \
        "anganwadi" in text else "School"


def _fac_can(user, action):
    """Module 17: Super Admin only (Nihar, 30 Dec 2026).
    No THO/MO/Viewer/staff access to view, download, evidence,
    mapping health or edits. Enforced in code, not only menu."""
    preset = str((user or {}).get("preset", "")).strip()
    action = str(action or "").strip().lower()
    if preset == "Super Admin":
        return action in ("view", "aggregate_download", "line_list",
                          "pack_download", "evidence_view",
                          "evidence_edit", "mapping_health",
                          "mapping_edit", "register_download")
    return False


def _fac_allowed_teams(user, choice=""):
    """Super Admin only: chosen team or both. Others: none."""
    preset = str((user or {}).get("preset", "")).strip()
    if preset == "Super Admin":
        chosen = _m2_team_id(choice)
        return (chosen,) if chosen else REP_TEAMS
    return ()


def _fac_records(frame_or_records):
    """DataFrame or list-of-dicts -> list of dicts (lowercase keys)."""
    if frame_or_records is None:
        return []
    if hasattr(frame_or_records, "to_dict"):
        if getattr(frame_or_records, "empty", True):
            return []
        rows = frame_or_records.to_dict("records")
    else:
        rows = list(frame_or_records or [])
    return [{str(k).strip().lower(): v for k, v in dict(r).items()}
            for r in rows]


def _fac_parse_mapping(frame_or_records):
    """facility_mapping rows -> institution dicts. Inactive rows are
    kept here (counted in health) and excluded from scope later."""
    out = []
    for rec in _fac_records(frame_or_records):
        name = _fac_clean(rec.get("institution_name", ""))
        if not name:
            continue
        active_raw = _fac_clean(rec.get("active", "Yes")).lower()
        out.append({
            "institution_id": _fac_clean(rec.get("institution_id", "")),
            "institution": name,
            "category": _fac_category(rec.get("type", "")),
            "village": _fac_clean(rec.get("village", "")),
            "sub_centre": _fac_clean(rec.get("sub_centre", "")),
            "phc": _fac_clean(rec.get("phc", "")),
            "team": _m2_team_id(rec.get("team", "")),
            "active": active_raw not in ("no", "false", "0", "inactive"),
            "verified_date": _fac_clean(rec.get("verified_date", "")),
            "verified_by": _fac_clean(rec.get("verified_by", "")),
        })
    return out


def _fac_roster_from_frames(aw_frame, school_frame):
    """Roster dicts with geography + institution id, for mapping
    match/fallback. Exact known headers first via _cov_find_col."""
    roster = []
    for frame, cat in ((aw_frame, "Anganwadi"),
                       (school_frame, "School")):
        if frame is None or getattr(frame, "empty", True):
            continue
        is_aw = cat == "Anganwadi"
        inst_col = _cov_find_col(
            frame, ["awc name"] if is_aw else ["school"])
        if not inst_col:
            continue
        id_col = _cov_find_col(
            frame, ["awc code"] if is_aw
            else ["schoolid", "school id"])
        village_col = _cov_find_col(frame, ["village"])
        phc_col = _cov_find_col(frame, ["phc"])
        sc_col = _cov_find_col(frame, [
            "sub-center", "sub center", "sub-centre", "sub centre",
            "subcenter", "subcentre"])
        team_col = _cov_find_col(frame, ["team"])
        name_col = _cov_find_col(
            frame, ["beneficiary name"] if is_aw else ["studentname"])
        dob_col = _cov_find_col(frame, ["dob"])
        for _, rec in frame.iterrows():
            roster.append({
                "institution_id": _fac_clean(
                    rec.get(id_col, "")) if id_col else "",
                "institution": _fac_clean(rec.get(inst_col, "")),
                "category": cat,
                "village": _fac_clean(
                    rec.get(village_col, "")) if village_col else "",
                "sub_centre": _fac_clean(
                    rec.get(sc_col, "")) if sc_col else "",
                "phc": _fac_clean(rec.get(phc_col, "")) if phc_col else "",
                "team": _m2_team_id(
                    rec.get(team_col, "")) if team_col else "",
                "name": _fac_clean(
                    rec.get(name_col, "")) if name_col else "",
                "dob": rec.get(dob_col, "") if dob_col else "",
            })
    return roster


def _fac_new_institution(base, source):
    return {
        "key": base["key"],
        "institution_id": base.get("institution_id", ""),
        "institution": base.get("institution", ""),
        "category": base.get("category", "School"),
        "village": base.get("village", ""),
        "sub_centre": base.get("sub_centre", ""),
        "phc": base.get("phc", ""),
        "team": base.get("team", ""),
        "teams": {base["team"]} if base.get("team") else set(),
        "target": 0, "roster_keys": set(), "source": source,
        "unmapped": source != "facility_mapping",
        "conflict_fields": set(), "conflict_rows": 0,
        "verified_date": base.get("verified_date", ""),
    }


def _fac_build_institutions(mapping, roster):
    """Merge mapping (truth) + roster (target + fallback).

    Match order: (category, institution_id), then unique
    (category, normalised name). Roster institutions with no
    mapping row become labelled fallback institutions (never
    dropped); roster geography differing from mapping is counted
    as conflict institutions/rows (never silently merged).
    Returns (institutions, health)."""
    institutions, by_id, by_name = {}, {}, {}
    health = {"mapping_rows": len(mapping or []), "inactive": 0,
              "duplicate_mapping": 0, "mapped": 0, "unmapped": 0,
              "conflict_institutions": 0, "conflict_rows": 0,
              "ambiguous_name_roster_rows": 0}
    for rec in mapping or []:
        if not rec.get("active", True):
            health["inactive"] += 1
            continue
        ident = rec.get("institution_id", "") or \
            _sr_norm_text(rec.get("institution", ""))
        key = (rec["category"], ident)
        if key in institutions:
            health["duplicate_mapping"] += 1
            continue
        inst = _fac_new_institution(
            dict(rec, key=key), "facility_mapping")
        institutions[key] = inst
        if rec.get("institution_id"):
            by_id[(rec["category"], rec["institution_id"])] = key
        by_name.setdefault(
            (rec["category"],
             _sr_norm_text(rec.get("institution", ""))), []).append(key)
    for rec in roster or []:
        name = _fac_clean(rec.get("institution", ""))
        if not name:
            continue
        cat = rec.get("category", "School")
        key = None
        if rec.get("institution_id"):
            key = by_id.get((cat, rec["institution_id"]))
        if key is None:
            candidates = by_name.get((cat, _sr_norm_text(name)), [])
            if len(candidates) == 1:
                key = candidates[0]
            elif len(candidates) > 1:
                health["ambiguous_name_roster_rows"] += 1
        if key is None:
            ident = rec.get("institution_id", "") or "|".join([
                _sr_norm_text(name),
                _sr_norm_text(rec.get("village", "")),
                _sr_norm_text(rec.get("phc", ""))])
            key = (cat, "fallback:" + ident)
            if key not in institutions:
                institutions[key] = _fac_new_institution(
                    dict(rec, key=key, institution=name),
                    "Roster fallback (unmapped)")
        inst = institutions[key]
        inst["target"] += 1
        if _fac_clean(rec.get("name", "")):
            inst["roster_keys"].add(_cov_child_key(
                rec.get("name", ""), rec.get("dob", ""),
                inst["institution"]))
        if rec.get("team"):
            inst["teams"].add(rec["team"])
            if not inst["team"]:
                inst["team"] = rec["team"]
        if not inst["unmapped"]:
            differing = set()
            for field in ("village", "sub_centre", "phc"):
                roster_val = _sr_norm_text(rec.get(field, ""))
                map_val = _sr_norm_text(inst.get(field, ""))
                if roster_val and map_val and roster_val != map_val:
                    differing.add(field)
            if rec.get("team") and inst.get("team") and \
                    rec["team"] != inst["team"]:
                differing.add("team")
            if differing:
                inst["conflict_fields"] |= differing
                inst["conflict_rows"] += 1
    out = list(institutions.values())
    health["mapped"] = sum(1 for i in out if not i["unmapped"])
    health["unmapped"] = sum(1 for i in out if i["unmapped"])
    health["conflict_institutions"] = sum(
        1 for i in out if i["conflict_fields"])
    health["conflict_rows"] = sum(i["conflict_rows"] for i in out)
    return out, health


def _fac_team_visible(inst, teams):
    teams = tuple(teams or ())
    if set(teams) >= set(REP_TEAMS):
        return True
    if not teams:
        return False
    return bool(set(teams) & (inst.get("teams") or set())) or \
        inst.get("team") in teams


def _fac_scope_field(facility_type):
    return {"PHC": "phc", "Sub-Centre": "sub_centre",
            "Village": "village"}.get(facility_type)


def _fac_scope_options(institutions, facility_type, teams):
    """Sorted facility values visible to these teams. Institution
    options are (label, key) pairs so duplicate names stay apart."""
    visible = [i for i in institutions or []
               if _fac_team_visible(i, teams)]
    if facility_type == "Institution":
        options = []
        for inst in sorted(visible, key=lambda i: (
                i["institution"].lower(), i["category"],
                i["village"].lower())):
            label = "{} ({} · {})".format(
                inst["institution"],
                "AWC" if inst["category"] == "Anganwadi" else "School",
                inst["village"] or "village not mapped")
            if inst["institution_id"]:
                label += " · " + inst["institution_id"]
            options.append((label, inst["key"]))
        return options
    field = _fac_scope_field(facility_type) or "phc"
    values = {_fac_clean(i.get(field, "")) for i in visible}
    return sorted(v for v in values if v)


def _fac_filter_scope(institutions, facility_type, facility_value,
                      teams):
    """Institutions in the selected facility + team scope."""
    out = []
    for inst in institutions or []:
        if not _fac_team_visible(inst, teams):
            continue
        if facility_type == "Institution":
            if inst["key"] != facility_value:
                continue
        else:
            field = _fac_scope_field(facility_type) or "phc"
            if _sr_norm_text(inst.get(field, "")) != \
                    _sr_norm_text(facility_value):
                continue
        out.append(inst)
    return out


def _fac_period_window(period_type, year, month=None):
    """(label, start, end). Month: calendar month year/month.
    FY/Cycle 1 (Apr-Sep)/Cycle 2 (Oct-Mar): year = FY start year."""
    year = int(year)
    fy_label = "FY {}-{}".format(year, str(year + 1)[-2:])
    if period_type == "Month":
        month = int(month or 1)
        return ("{} {}".format(_calendar.month_name[month], year),
                datetime.date(year, month, 1),
                datetime.date(year, month,
                              _calendar.monthrange(year, month)[1]))
    if period_type == "Cycle 1":
        return ("Cycle 1 {} (Apr-Sep)".format(fy_label),
                datetime.date(year, 4, 1),
                datetime.date(year, 9, 30))
    if period_type == "Cycle 2":
        return ("Cycle 2 {} (Oct-Mar)".format(fy_label),
                datetime.date(year, 10, 1),
                datetime.date(year + 1, 3, 31))
    return (fy_label, datetime.date(year, 4, 1),
            datetime.date(year + 1, 3, 31))


def _fac_aggregate(scope_institutions, classified, start, end,
                   teams, all_institutions=None):
    """Summary + pending-first institution breakdown for one scope
    and period, from _rep_classify_logs rows (Module 12 rules:
    absent/previous excluded, headline = unique classified
    children, entries beside it, source split by best source).
    Log rows match scope by (category, normalised institution
    name) because daily logs carry no institution id; duplicate
    names across facilities are flagged in the result."""
    from collections import Counter as _Counter
    scope = list(scope_institutions or [])
    by_name = {}
    global_name_counts = {}
    for inst in all_institutions or scope:
        gkey = (inst["category"],
                _sr_norm_text(inst["institution"]))
        global_name_counts[gkey] = \
            global_name_counts.get(gkey, 0) + 1
    for inst in scope:
        by_name.setdefault(
            (inst["category"], _sr_norm_text(inst["institution"])),
            []).append(inst)
    per_inst = {inst["key"]: {
        "entries": 0, "absent_excluded": 0, "previous_excluded": 0,
        "covered_rows": 0, "unique": set(), "matched": set(),
        "conditions": set(), "last_visit": None, "visited": 0}
        for inst in scope}
    bridge = {"entries": 0, "absent_excluded": 0,
              "previous_excluded": 0, "covered_rows": 0,
              "unclassifiable_rows": 0, "other_team_rows": 0,
              "duplicate_name_rows": 0}
    unique_children, matched_children = set(), set()
    source_best, cond_unique = {}, set()
    no_row, unmapped_cond = _Counter(), _Counter()
    roster_keys_all = set()
    for inst in scope:
        roster_keys_all |= inst.get("roster_keys") or set()
    single_team = teams[0] if len(tuple(teams or ())) == 1 else ""
    for row in classified or []:
        if not row.get("date") or not (start <= row["date"] <= end):
            continue
        matches = by_name.get(
            (row["category"], row["institution_key"]), [])
        if not matches:
            continue
        if single_team and row.get("team") and \
                row["team"] != single_team:
            bridge["other_team_rows"] += 1
            continue
        bridge["entries"] += 1
        if len(matches) > 1 or global_name_counts.get(
                (row["category"], row["institution_key"]), 0) > 1:
            bridge["duplicate_name_rows"] += 1
        for inst in matches:
            stats = per_inst[inst["key"]]
            stats["entries"] += 1
            # A visit = covered or absent attempt in period;
            # previous-record reference rows are not a visit.
            if row["source"] != M2_SOURCE_PREVIOUS:
                stats["visited"] += 1
                if stats["last_visit"] is None or \
                        row["date"] > stats["last_visit"]:
                    stats["last_visit"] = row["date"]
        if row["source"] == M2_SOURCE_ABSENT:
            bridge["absent_excluded"] += 1
            for inst in matches:
                per_inst[inst["key"]]["absent_excluded"] += 1
            continue
        if row["source"] == M2_SOURCE_PREVIOUS:
            bridge["previous_excluded"] += 1
            for inst in matches:
                per_inst[inst["key"]]["previous_excluded"] += 1
            continue
        if not row.get("covered"):
            continue
        bridge["covered_rows"] += 1
        for inst in matches:
            per_inst[inst["key"]]["covered_rows"] += 1
        if not row.get("band") or not row.get("gender"):
            bridge["unclassifiable_rows"] += 1
            continue
        child = row["child_key"]
        unique_children.add(child)
        if child in roster_keys_all:
            matched_children.add(child)
        prev = source_best.get(child)
        source_best[child] = _m2_best_source(
            [prev, row["source"]] if prev else [row["source"]])
        for inst in matches:
            stats = per_inst[inst["key"]]
            stats["unique"].add(child)
            if child in (inst.get("roster_keys") or set()):
                stats["matched"].add(child)
            for row_no in row["condition_rows"]:
                stats["conditions"].add((child, row_no))
        for row_no in row["condition_rows"]:
            cond_unique.add((child, row_no))
        for cond in row["no_row_conditions"]:
            no_row[cond] += 1
        for cond in row["unmapped_conditions"]:
            unmapped_cond[cond] += 1
    rows = []
    for inst in scope:
        stats = per_inst[inst["key"]]
        target = int(inst.get("target", 0))
        matched = min(len(stats["matched"]), target) if target else 0
        pending = max(0, target - matched)
        if target == 0:
            status = "No roster"
        elif pending == 0:
            status = "Complete"
        elif stats["visited"] > 0:
            status = "Partial"
        else:
            status = "Not visited"
        rows.append({
            "Institution": inst["institution"],
            "Type": "AWC" if inst["category"] == "Anganwadi"
                    else "School",
            "Village": inst["village"] or "—",
            "Sub-Centre": inst["sub_centre"] or "—",
            "PHC": inst["phc"] or "—",
            "Team": "TEAM-" + inst["team"] if inst["team"] else "—",
            "Target": target,
            "Screened (unique)": len(stats["unique"]),
            "Entries": stats["entries"],
            "Absent excluded": stats["absent_excluded"],
            "Conditions": len(stats["conditions"]),
            "Pending": pending,
            "Coverage %": round(matched / target * 100, 1)
                          if target else 0.0,
            "Status": status,
            "Last visit (period)": stats["last_visit"].isoformat()
                                   if stats["last_visit"]
                                   else "Not visited",
            "Mapping": inst["source"],
            "_status_order": {"Not visited": 0, "Partial": 1,
                              "Complete": 2, "No roster": 3}[status],
        })
    rows.sort(key=lambda r: (r["_status_order"], -r["Pending"],
                             r["Coverage %"],
                             r["Institution"].lower()))
    for row in rows:
        row.pop("_status_order", None)
    target_total = sum(int(i.get("target", 0)) for i in scope)
    matched_total = min(len(matched_children), target_total) \
        if target_total else 0
    source_split = _Counter(source_best.values())
    cond_counts = _Counter(row_no for _, row_no in cond_unique)
    return {
        "institutions": len(scope),
        "villages": len({_sr_norm_text(i["village"]) for i in scope
                         if i["village"]}),
        "target": target_total,
        "screened_unique": len(unique_children),
        "entries": bridge["entries"],
        "absent_excluded": bridge["absent_excluded"],
        "previous_excluded": bridge["previous_excluded"],
        "covered_rows": bridge["covered_rows"],
        "unclassifiable_rows": bridge["unclassifiable_rows"],
        "other_team_rows": bridge["other_team_rows"],
        "duplicate_name_rows": bridge["duplicate_name_rows"],
        "matched_unique": matched_total,
        "pending": max(0, target_total - matched_total),
        "coverage_pct": round(matched_total / target_total * 100, 1)
                        if target_total else 0.0,
        "source_split": {
            M2_SOURCE_PRESENT: source_split.get(M2_SOURCE_PRESENT, 0),
            M2_SOURCE_AWW: source_split.get(M2_SOURCE_AWW, 0),
            M2_SOURCE_SCHOOL: source_split.get(M2_SOURCE_SCHOOL, 0),
            M2_SOURCE_UNKNOWN: source_split.get(M2_SOURCE_UNKNOWN, 0),
        },
        "conditions_total": len(cond_unique),
        "conditions_by_row": dict(cond_counts),
        "no_row_conditions": no_row,
        "unmapped_conditions": unmapped_cond,
        "rows": rows,
        "complete": sum(1 for r in rows if r["Status"] == "Complete"),
        "partial": sum(1 for r in rows if r["Status"] == "Partial"),
        "not_visited": sum(1 for r in rows
                           if r["Status"] == "Not visited"),
    }


def _fac_admin_line_list(aw_frame, school_frame, scope_institutions,
                         start, end):
    """Affected-children line list WITH contact numbers.
    Super Admin only: caller must check _fac_can(user,
    'line_list') before calling and audit the download.
    Absent/previous excluded; condition = shared 4D map."""
    scope_names = {(i["category"], _sr_norm_text(i["institution"]))
                   for i in scope_institutions or []}
    out = []
    for frame, cat in ((aw_frame, "Anganwadi"),
                       (school_frame, "School")):
        if frame is None or getattr(frame, "empty", True):
            continue
        date_col = _cov_find_col(frame, ["screening date", "date"])
        inst_col = _cov_find_col(frame, ["institute", "institution"])
        name_col = _cov_find_col(
            frame, ["child name", "student name"])
        disease_col = _cov_find_col(
            frame, ["diseases", "disease", "4d"])
        status_col = _cov_find_col(frame, ["status"])
        source_col = _cov_find_col(frame, ["entry_source"])
        contact_col = _cov_find_col(frame, ["contact"])
        if not date_col or not inst_col:
            continue
        for _, rec in frame.iterrows():
            inst_name = _fac_clean(rec.get(inst_col, ""))
            if (cat, _sr_norm_text(inst_name)) not in scope_names:
                continue
            date_obj = _rep_parse_date(rec.get(date_col, ""))
            if not date_obj or not (start <= date_obj <= end):
                continue
            source = _m2_source_label(
                rec.get(source_col, "") if source_col else "",
                rec.get(status_col, "") if status_col else "")
            if not _m2_source_covered(source):
                continue
            diseases = rec.get(disease_col, "") if disease_col else ""
            status = _fac_clean(
                rec.get(status_col, "")) if status_col else ""
            canonicals = _sr_split_diseases(diseases)
            if status.upper() in ("SAM", "MAM") and not canonicals:
                canonicals = ["[Deficiency] {} Acute Malnutrition "
                              "({})".format(
                                  "Severe" if status.upper() == "SAM"
                                  else "Moderate", status.upper())]
            if not canonicals:
                continue
            out.append({
                "Screening Date": date_obj.isoformat(),
                "Institution Name": inst_name,
                "Institution Type": "Anganwadi" if cat == "Anganwadi"
                                    else "School",
                "Child Name": _fac_clean(
                    rec.get(name_col, "")) if name_col else "",
                "Condition (4D)": "; ".join(canonicals),
                "Malnutrition Status": status,
                "Entry Source": _m2_source_display(source, cat),
                "Contact Number": _fac_clean(
                    rec.get(contact_col, "")) if contact_col else "",
            })
    out.sort(key=lambda r: (r["Screening Date"],
                            r["Institution Name"].lower()))
    return out


# ==========================================
# MODULE 17 STEPS 3-5: MONTHLY INDICATORS + NQAS PACK,
# EVIDENCE CHECKLIST + ASSESSOR Q&A, MAPPING HEALTH/EDIT.
# Aggregate only. Same Module 12 definitions via _fac_aggregate
# (unique-child headline, entries beside it, absent/previous
# excluded, source labelled). No TTL; manual Sync only.
# Evidence/mapping writes are Admin-only, permission-checked in
# code and audited; nothing is auto-created or auto-ticked.
# ==========================================
FAC_VIEWS = ("📋 Summary & Breakdown",
             "📈 Monthly Indicators & NQAS Pack",
             "🗂️ Evidence Checklist & Assessor Q&A",
             "🗺️ Mapping Health",
             "📚 Registers & Action Plan")
FAC_EVIDENCE_TAB = "nqas_evidence"
FAC_EVIDENCE_HEADERS = ["facility_type", "facility_name", "item_key",
                        "status", "owner", "date", "notes",
                        "updated_by", "updated_at"]
FAC_EVIDENCE_ITEMS = (
    ("sop", "SOP available / displayed (School Health / RBSK)"),
    ("registers", "Registers maintained (screening/referral/appraisal)"),
    ("iec", "IEC display (4D, team details, referral facility)"),
    ("equipment", "Equipment available (height/weight/MUAC/Hb/vision)"),
    ("calibration", "Equipment calibration records"),
    ("ifa_stock", "IFA stock + stock register"),
    ("training", "Training records (RBSK / School Health)"),
    ("minutes", "Review meeting minutes"),
    ("action_taken", "Action-taken report on previous gaps"),
)
FAC_EVIDENCE_STATUSES = ("Not checked", "Available", "Partial",
                         "Missing", "Not applicable")
# Managed locally, not referred (field rule): mild/moderate
# anaemia -> IFA; refractive error -> spectacles pathway.
FAC_REFERRAL_EXCLUDED = ("[Deficiency] Mild Anemia",
                         "[Deficiency] Moderate Anemia",
                         "[Delay] Refractive error")
FAC_DEFINITIONS = (
    "Screened = unique children (Module 12 engine); entries "
    "(workload) shown beside it.",
    "Absent and previous-record entries are excluded from "
    "screened and counted in the bridge.",
    "Record source is labelled: Present / AWW Record / School "
    "Record / source not recorded (best source per child).",
    "H1 visited = institution with at least one screening visit "
    "entry (covered or absent attempt) in the month.",
    "H2 referred = unique children identified for referral: any "
    "4D condition except mild/moderate anaemia (IFA locally) "
    "and refractive error (spectacles pathway). Daily logs do "
    "not record referral completion, so completion is not "
    "claimed here.",
    "Refractive detected = unique children with refractive "
    "error (shared 4D condition map).",
    "Conditions = unique child-condition (district rows); "
    "conditions with no district row are listed separately.",
    "Scope = facility_mapping tab (source of truth); roster "
    "geography is labelled fallback only.",
    "Aggregate only: no child names, contacts or line list in "
    "this pack.",
)


def _fac_monthly_indicators(scope_institutions, classified,
                            end_year, end_month, teams,
                            all_institutions=None, months=12):
    """Trailing `months` monthly NQAS indicators ending in
    end_year/end_month, for one facility scope + team scope.

    Screened/entries/conditions/visited come from
    _fac_aggregate per month (Module 12 definitions, no third
    counter). H2 referred / refractive detected are counted
    from the same classified rows under the same filters
    (scope name match, single-team guard, absent/previous
    excluded, covered + classifiable only)."""
    scope = list(scope_institutions or [])
    scope_names = {(i["category"], _sr_norm_text(i["institution"]))
                   for i in scope}
    single_team = teams[0] if len(tuple(teams or ())) == 1 else ""
    windows = []
    y, m = int(end_year), int(end_month)
    for _ in range(int(months)):
        windows.append((y, m))
        m -= 1
        if m < 1:
            y, m = y - 1, 12
    windows.reverse()
    rows = []
    for (yy, mm) in windows:
        _, start, end = _fac_period_window("Month", yy, mm)
        agg = _fac_aggregate(scope, classified, start, end, teams,
                             all_institutions=all_institutions)
        visited_schools = sum(
            1 for r in agg["rows"] if r["Type"] == "School"
            and r["Last visit (period)"] != "Not visited")
        visited_awc = sum(
            1 for r in agg["rows"] if r["Type"] == "AWC"
            and r["Last visit (period)"] != "Not visited")
        referred, refractive = set(), set()
        for row in classified or []:
            if not row.get("date") or not (start <= row["date"] <= end):
                continue
            if (row["category"], row["institution_key"]) \
                    not in scope_names:
                continue
            if single_team and row.get("team") and \
                    row["team"] != single_team:
                continue
            if not row.get("covered"):
                continue
            if not row.get("band") or not row.get("gender"):
                continue
            canonicals = row.get("canonicals") or []
            if "[Delay] Refractive error" in canonicals:
                refractive.add(row["child_key"])
            if any(c not in FAC_REFERRAL_EXCLUDED
                   for c in canonicals):
                referred.add(row["child_key"])
        rows.append({
            "Month": "{} {}".format(_calendar.month_abbr[mm], yy),
            "H1 Institutions visited": visited_schools + visited_awc,
            "H1 Schools visited": visited_schools,
            "AWC visited": visited_awc,
            "Screened (unique)": agg["screened_unique"],
            "Entries": agg["entries"],
            "Absent excluded": agg["absent_excluded"],
            "Conditions": agg["conditions_total"],
            "H2 Children referred*": len(referred),
            "Refractive detected": len(refractive),
            "_year": yy, "_month": mm,
        })
    totals = {k: sum(r[k] for r in rows) for k in rows[0]
              if k not in ("Month", "_year", "_month")} if rows else {}
    return {"rows": rows, "totals": totals,
            "label": "{} to {}".format(rows[0]["Month"],
                                       rows[-1]["Month"])
            if rows else ""}


def _fac_evidence_parse(frame_or_records, facility_type,
                        facility_name):
    """Evidence rows for one facility merged onto the fixed item
    list. Unknown/missing rows stay 'Not checked' — manual ticks
    are never auto-assumed. Returns (rows, setup_needed, reason):
    setup_needed when the tab is missing/empty or headers differ."""
    records = _fac_records(frame_or_records)
    if not records:
        return (_fac_evidence_blank_rows(), True,
                "Tab '{}' is missing or empty (no readable header "
                "row).".format(FAC_EVIDENCE_TAB))
    headers = set(records[0].keys())
    if not set(FAC_EVIDENCE_HEADERS).issubset(headers):
        return (_fac_evidence_blank_rows(), True,
                "Tab '{}' headers do not match the expected "
                "headers.".format(FAC_EVIDENCE_TAB))
    by_item = {}
    for rec in records:
        if _sr_norm_text(rec.get("facility_type", "")) != \
                _sr_norm_text(facility_type):
            continue
        if _sr_norm_text(rec.get("facility_name", "")) != \
                _sr_norm_text(facility_name):
            continue
        by_item[_fac_clean(rec.get("item_key", ""))] = rec
    rows = []
    for key, label in FAC_EVIDENCE_ITEMS:
        rec = by_item.get(key, {})
        default = {r["item_key"]: r
                   for r in _fac_evidence_blank_rows()}[key]
        status = _fac_clean(rec.get("status", ""))
        if status not in FAC_EVIDENCE_STATUSES:
            status = default["Status"]
        rows.append({
            "item_key": key, "Item": label, "Status": status,
            "Owner": _fac_clean(rec.get("owner", ""))
                     or default["Owner"],
            "Date": _fac_clean(rec.get("date", ""))
                    or default["Date"],
            "Notes": _fac_clean(rec.get("notes", ""))
                     or default["Notes"],
            "Updated by": _fac_clean(rec.get("updated_by", "")),
            "Updated at": _fac_clean(rec.get("updated_at", "")),
        })
    return rows, False, ""


FAC_EVIDENCE_FULFILLED = {
    "sop": ("RBSK team", "Soft copy of RBSK SOP available with team at all times."),
    "registers": ("RBSK team", "Screening, appraisal, referral and follow-up registers maintained."),
    "iec": ("RBSK team", "IEC and team contact details available with schools/Anganwadis."),
    "equipment": ("RBSK team", "Height, weight, MUAC, Hb and vision equipment available."),
    "calibration": ("RBSK team", "Equipment calibrated every 15 days."),
    "ifa_stock": ("RBSK team", "IFA stock and stock register maintained in app."),
    "training": ("PHC / RBSK team", "Training records available."),
    "minutes": ("PHC / RBSK team", "Review meeting minutes available."),
    "action_taken": ("PHC / RBSK team", "Action-taken status reviewed; no open evidence gap."),
}


def _fac_evidence_blank_rows():
    """Fulfilled defaults confirmed by nodal (30 Dec 2026).
    Saved evidence rows still override these defaults."""
    out = []
    for key, label in FAC_EVIDENCE_ITEMS:
        owner, notes = FAC_EVIDENCE_FULFILLED.get(
            key, ("RBSK team", "Available and verified."))
        out.append({"item_key": key, "Item": label,
                    "Status": "Available", "Owner": owner,
                    "Date": "Verified", "Notes": notes,
                    "Updated by": "", "Updated at": ""})
    return out


def _fac_evidence_gaps(rows):
    """Gap list: everything not Available / Not applicable."""
    return [r for r in rows or []
            if r.get("Status") not in ("Available",
                                       "Not applicable")]


def _fac_evidence_validate(item_key, status, owner, date_str):
    if item_key not in dict(FAC_EVIDENCE_ITEMS):
        return "Unknown evidence item."
    if status not in FAC_EVIDENCE_STATUSES:
        return "Choose a valid status."
    if status in ("Available", "Partial", "Missing") and \
            not _fac_clean(owner):
        return "Owner is required once an item is checked."
    if status in ("Available", "Partial", "Missing") and \
            not _rep_parse_date(date_str):
        return "A valid date is required once an item is checked."
    return ""


def _fac_evidence_save(user, worksheet, facility_type,
                       facility_name, item_key, status, owner,
                       date_str, notes, updated_by, updated_at):
    """Upsert one evidence row. Admin only, checked in code
    before any write. Returns (ok, message). Never creates the
    tab; a missing tab is a setup message, not a crash."""
    if not _fac_can(user, "evidence_edit"):
        return False, "Only Super Admin can edit evidence."
    error = _fac_evidence_validate(item_key, status, owner, date_str)
    if error:
        return False, error
    if worksheet is None:
        return False, ("Tab '{}' not found. Complete the setup "
                       "first.".format(FAC_EVIDENCE_TAB))
    try:
        values = worksheet.get_all_values()
    except Exception as exc:
        return False, "Could not read evidence tab: {}".format(exc)
    if not values or [str(h).strip().lower() for h in values[0]] \
            != FAC_EVIDENCE_HEADERS:
        return False, ("Tab '{}' headers do not match. Complete "
                       "the setup first.".format(FAC_EVIDENCE_TAB))
    new_row = [facility_type, facility_name, item_key, status,
               _fac_clean(owner), _fac_clean(date_str),
               _fac_clean(notes), _fac_clean(updated_by),
               _fac_clean(updated_at)]
    try:
        for idx, row in enumerate(values[1:], start=2):
            padded = list(row) + [""] * (len(new_row) - len(row))
            if _sr_norm_text(padded[0]) == \
                    _sr_norm_text(facility_type) and \
                    _sr_norm_text(padded[1]) == \
                    _sr_norm_text(facility_name) and \
                    _fac_clean(padded[2]) == item_key:
                worksheet.update(
                    range_name="A{}:I{}".format(idx, idx),
                    values=[new_row])
                return True, "Evidence saved."
        worksheet.append_row(new_row)
        return True, "Evidence saved."
    except Exception as exc:
        return False, "Evidence save failed: {}".format(exc)


def _fac_mapping_health_rows(institutions, mapping):
    """Detailed mapping-health lists from Step 2 institutions +
    raw mapping rows: unmapped, conflicts, inactive, duplicate
    institution names (log-matching risk). Institution-level
    only; no child data."""
    unmapped, conflicts = [], []
    name_counts = {}
    for inst in institutions or []:
        key = (inst["category"], _sr_norm_text(inst["institution"]))
        name_counts[key] = name_counts.get(key, 0) + 1
        base = {
            "Institution": inst["institution"],
            "Type": "AWC" if inst["category"] == "Anganwadi"
                    else "School",
            "ID": inst["institution_id"] or "—",
            "Village": inst["village"] or "—",
            "Sub-Centre": inst["sub_centre"] or "—",
            "PHC": inst["phc"] or "—",
            "Team": "TEAM-" + inst["team"] if inst["team"] else "—",
            "Target": int(inst.get("target", 0)),
        }
        if inst.get("unmapped"):
            unmapped.append(base)
        if inst.get("conflict_fields"):
            conflicts.append(dict(
                base,
                **{"Differing fields": ", ".join(
                    sorted(inst["conflict_fields"])),
                   "Roster rows differing":
                       int(inst.get("conflict_rows", 0))}))
    inactive = [{
        "Institution": r["institution"],
        "Type": "AWC" if r["category"] == "Anganwadi" else "School",
        "ID": r["institution_id"] or "—",
        "Village": r["village"] or "—", "PHC": r["phc"] or "—",
    } for r in mapping or [] if not r.get("active", True)]
    duplicates = [{
        "Institution": inst["institution"],
        "Type": "AWC" if inst["category"] == "Anganwadi"
                else "School",
        "ID": inst["institution_id"] or "—",
        "Village": inst["village"] or "—",
        "PHC": inst["phc"] or "—",
        "Same-name institutions": name_counts[
            (inst["category"], _sr_norm_text(inst["institution"]))],
    } for inst in institutions or []
        if name_counts[(inst["category"],
                        _sr_norm_text(inst["institution"]))] > 1]
    return {"unmapped": unmapped, "conflicts": conflicts,
            "inactive": inactive, "duplicates": duplicates}


def _fac_mapping_validate(updates):
    for field in ("village", "sub_centre", "phc"):
        if field in updates and not _fac_clean(updates[field]):
            return "{} cannot be blank.".format(
                field.replace("_", " ").title())
    if "team" in updates and not _m2_team_id(updates["team"]):
        return "Team must be TEAM-1240315 or TEAM-1240309."
    if "active" in updates and _fac_clean(
            updates["active"]).lower() not in ("yes", "no"):
        return "Active must be Yes or No."
    return ""


def _fac_mapping_update(user, worksheet, institution_id, category,
                        updates, verified_by, verified_date):
    """Edit one facility_mapping row in place. Admin only,
    checked in code before any write. Row is found by
    institution_id + type; only village/sub_centre/phc/team/
    active/notes (+ verified stamp) may change. Returns
    (ok, message, changed_field_names)."""
    if not _fac_can(user, "mapping_edit"):
        return False, "Only Super Admin can edit facility_mapping.", []
    allowed = ("village", "sub_centre", "phc", "team", "active",
               "notes")
    updates = {k: _fac_clean(v) for k, v in (updates or {}).items()
               if k in allowed}
    error = _fac_mapping_validate(updates)
    if error:
        return False, error, []
    if worksheet is None:
        return False, "facility_mapping tab not found.", []
    try:
        values = worksheet.get_all_values()
    except Exception as exc:
        return False, "Could not read facility_mapping: {}".format(
            exc), []
    if not values:
        return False, "facility_mapping tab is empty.", []
    header = [str(h).strip().lower() for h in values[0]]
    col = {name: i for i, name in enumerate(header)}
    for needed in ("institution_id", "type"):
        if needed not in col:
            return False, ("facility_mapping is missing the '{}' "
                           "column.".format(needed)), []
    want_cat = _fac_category(category)
    for idx, row in enumerate(values[1:], start=2):
        padded = list(row) + [""] * (len(header) - len(row))
        if _fac_clean(padded[col["institution_id"]]) != \
                _fac_clean(institution_id):
            continue
        if _fac_category(padded[col["type"]]) != want_cat:
            continue
        new_row = list(padded[:len(header)])
        changed = []
        for field, value in updates.items():
            if field not in col:
                continue
            if _fac_clean(new_row[col[field]]) != value:
                changed.append(field)
            new_row[col[field]] = value
        if "verified_by" in col:
            new_row[col["verified_by"]] = _fac_clean(verified_by)
        if "verified_date" in col:
            new_row[col["verified_date"]] = _fac_clean(verified_date)
        try:
            worksheet.update(
                range_name="A{}:{}".format(
                    idx, chr(ord("A") + len(header) - 1) + str(idx)),
                values=[new_row])
        except Exception as exc:
            return False, "Mapping save failed: {}".format(exc), []
        return True, "facility_mapping updated.", changed
    return False, ("Institution id {} ({}) not found in "
                   "facility_mapping.".format(institution_id,
                                              want_cat)), []


def _fac_qa_rows(scope_label, period_label, result, last_month,
                 last_month_label, teams, evidence_rows,
                 setup_needed=False):
    """Assessor Q&A one-pager rows (Question, Answer), auto-filled
    from aggregate results only."""
    gaps = _fac_evidence_gaps(evidence_rows)
    team_label = "Both teams (TEAM-1240315 + TEAM-1240309)" \
        if len(tuple(teams or ())) > 1 else \
        "TEAM-" + teams[0] if teams else "—"
    return [
        ("What does RBSK screen? (4Ds)",
         "Defects at birth, Deficiencies, Diseases and "
         "Developmental delays/disabilities in children "
         "0-18 years."),
        ("Where and how often?",
         "Anganwadi children twice a year (Cycle 1 Apr-Sep, "
         "Cycle 2 Oct-Mar); school children once a year; "
         "newborns through HBNC."),
        ("Which facility / scope is this?",
         "{} · {} · {}".format(scope_label, period_label,
                               team_label)),
        ("Target / screened / pending in this period?",
         "Target {:,} · screened (unique) {:,} · entries {:,} "
         "· pending {:,} · coverage {}%.".format(
             result["target"], result["screened_unique"],
             result["entries"], result["pending"],
             result["coverage_pct"])),
        ("Last month ({}) numbers?".format(last_month_label),
         "Screened (unique) {:,} · entries {:,} · conditions "
         "{:,} · absent excluded {:,}.".format(
             last_month["screened_unique"], last_month["entries"],
             last_month["conditions_total"],
             last_month["absent_excluded"])),
        ("Where are children referred?",
         "Major birth defects and developmental delays: DEIC "
         "Junagadh. Other referred conditions: Sub District "
         "Hospital. SAM: CMTC. Mild/moderate anaemia: IFA "
         "locally. Refractive error: spectacles pathway."),
        ("Referral facilities",
         "DEIC Junagadh; Sub District Hospital; CMTC "
         "(SAM/MAM). Referral completion is tracked in the "
         "referral register, not in daily screening logs."),
        ("Which team covers this facility?",
         team_label + ". Institutions in scope: {:,} "
         "({} complete, {} partial, {} not visited in "
         "period).".format(result["institutions"],
                           result["complete"], result["partial"],
                           result["not_visited"])),
        ("Evidence checklist status?",
         ("Evidence tab setup needed; checklist not started."
          if setup_needed else
          "{} of {} items available; {} gap(s) open.".format(
              sum(1 for r in evidence_rows
                  if r["Status"] == "Available"),
              len(evidence_rows), len(gaps)))),
        ("How are records kept / reported?",
         "Daily screening entries in the RBSK app (master "
         "Sheet), monthly report from the same engine, TECHO "
         "entry by the team. Aggregate pack only; child line "
         "list is Admin-only and audited."),
    ]


def _fac_pack_data(scope_label, period_label, teams, result,
                   indicators, evidence_rows, qa_rows,
                   generated_on, setup_needed=False):
    """Assemble the aggregate NQAS pack (single source for the
    PDF and Excel renderers, so both carry identical numbers)."""
    condition_rows = [{
        "Condition": REP_CONDITION_ROWS.get(row_no, str(row_no)),
        "Children": count}
        for row_no, count in sorted(
            result["conditions_by_row"].items(),
            key=lambda kv: -kv[1])]
    src = result["source_split"]
    summary_rows = [
        ("Facility scope", scope_label),
        ("Period", period_label),
        ("Team scope", "Both teams" if len(tuple(teams or ())) > 1
         else "TEAM-" + teams[0] if teams else "—"),
        ("Generated on", generated_on),
        ("Institutions in scope", result["institutions"]),
        ("Villages in scope", result["villages"]),
        ("Roster target", result["target"]),
        ("Screened (unique children)", result["screened_unique"]),
        ("Entries (workload)", result["entries"]),
        ("Absent excluded", result["absent_excluded"]),
        ("Previous-record excluded", result["previous_excluded"]),
        ("Pending (target - matched)", result["pending"]),
        ("Coverage % (matched/target)", result["coverage_pct"]),
        ("Conditions (unique child-condition)",
         result["conditions_total"]),
        ("Source: Present", src[M2_SOURCE_PRESENT]),
        ("Source: AWW Record", src[M2_SOURCE_AWW]),
        ("Source: School Record", src[M2_SOURCE_SCHOOL]),
        ("Source: not recorded", src[M2_SOURCE_UNKNOWN]),
        ("Institutions complete / partial / not visited",
         "{} / {} / {}".format(result["complete"],
                               result["partial"],
                               result["not_visited"])),
        ("Evidence setup needed", "Yes" if setup_needed else "No"),
    ]
    return {
        "title": "NQAS Assessment Pack - {}".format(scope_label),
        "scope_label": scope_label, "period_label": period_label,
        "generated_on": generated_on,
        "summary_rows": summary_rows,
        "indicator_label": indicators["label"],
        "indicator_rows": indicators["rows"],
        "indicator_totals": indicators["totals"],
        "breakdown_rows": result["rows"],
        "condition_rows": condition_rows,
        "no_row_conditions": [
            "{} {}".format(k, v) for k, v in
            result["no_row_conditions"].most_common(12)],
        "evidence_rows": evidence_rows,
        "evidence_gaps": _fac_evidence_gaps(evidence_rows),
        "qa_rows": qa_rows,
        "definitions": list(FAC_DEFINITIONS),
    }


def _fac_pack_excel(pack):
    """Aggregate NQAS pack workbook (openpyxl, already used by
    Module 12). No child/contact data in any sheet."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    bold = Font(bold=True)

    def sheet(name, headers, rows, widths):
        ws = wb.create_sheet(name) if wb.sheetnames != ["Sheet"] \
            or name != "Summary" else wb.active
        ws.title = name
        ws.append(headers)
        for cell in ws[1]:
            cell.font = bold
        for row in rows:
            ws.append(row)
        for i, width in enumerate(widths, start=1):
            ws.column_dimensions[
                chr(ord("A") + i - 1)].width = width
        ws.freeze_panes = "A2"
        return ws

    sheet("Summary", ["Item", "Value"],
          [[k, v] for k, v in pack["summary_rows"]], [46, 60])
    ind_keys = [k for k in pack["indicator_rows"][0]
                if not k.startswith("_")] \
        if pack["indicator_rows"] else ["Month"]
    ind_rows = [[r[k] for k in ind_keys]
                for r in pack["indicator_rows"]]
    if pack["indicator_totals"]:
        ind_rows.append(["12-month total"] + [
            pack["indicator_totals"].get(k, "")
            for k in ind_keys[1:]])
    sheet("Monthly Indicators", ind_keys, ind_rows,
          [16] + [15] * (len(ind_keys) - 1))
    br_keys = list(pack["breakdown_rows"][0].keys()) \
        if pack["breakdown_rows"] else ["Institution"]
    sheet("Institution Breakdown", br_keys,
          [[r.get(k, "") for k in br_keys]
           for r in pack["breakdown_rows"]],
          [30, 10, 18, 16, 16, 16, 10, 16, 10, 14, 12, 10, 12,
           14, 18, 24][:len(br_keys)])
    sheet("Conditions", ["Condition", "Children"],
          [[r["Condition"], r["Children"]]
           for r in pack["condition_rows"]]
          + [["No district row: " + t, ""]
             for t in pack["no_row_conditions"]], [52, 14])
    ev_keys = ["Item", "Status", "Owner", "Date", "Notes"]
    sheet("Evidence Checklist", ev_keys,
          [[r[k] for k in ev_keys] for r in pack["evidence_rows"]],
          [56, 16, 20, 14, 40])
    sheet("Evidence Gaps", ev_keys,
          [[r[k] for k in ev_keys] for r in pack["evidence_gaps"]],
          [56, 16, 20, 14, 40])
    sheet("Assessor Q&A", ["Question", "Answer"],
          [[q, a] for q, a in pack["qa_rows"]], [44, 96])
    sheet("Definitions", ["Definition"],
          [[d] for d in pack["definitions"]], [110])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _fac_pdf_text(value):
    """Core-font safe text for fpdf (latin-1); numbers unchanged."""
    text = str(value if value is not None else "")
    for src, dst in (("—", "-"), ("–", "-"), ("·", "-"),
                     ("₹", "Rs."), ("≤", "<="), ("≥", ">="),
                     ("’", "'"), ("“", '"'), ("”", '"')):
        text = text.replace(src, dst)
    return text.encode("latin-1", "replace").decode("latin-1")


def _fac_pack_pdf(pack):
    """Aggregate NQAS pack PDF (fpdf2, already used elsewhere in
    the app). Repeating table headers + page numbers; identical
    numbers to the Excel pack (same pack dict)."""
    from fpdf import FPDF

    class _PackPdf(FPDF):
        def footer(self):
            self.set_y(-12)
            self.set_font("helvetica", "I", 8)
            self.cell(0, 8, "NQAS Assessment Pack (aggregate only)"
                      "  |  Page {}/{{nb}}".format(self.page_no()),
                      align="C")

    pdf = _PackPdf(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=16)
    pdf.add_page()

    def heading(text, size=13):
        if pdf.get_y() > 248:
            pdf.add_page()
        pdf.set_font("helvetica", "B", size)
        pdf.multi_cell(0, 7, _fac_pdf_text(text),
                       new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1)

    def body(text, size=10):
        pdf.set_font("helvetica", "", size)
        pdf.multi_cell(0, 5.5, _fac_pdf_text(text),
                       new_x="LMARGIN", new_y="NEXT")

    def table(headers, rows, widths, size=8.5):
        def header_row():
            pdf.set_font("helvetica", "B", size)
            for h, w in zip(headers, widths):
                pdf.cell(w, 6, _fac_pdf_text(h), border=1)
            pdf.ln()
        header_row()
        pdf.set_font("helvetica", "", size)
        for row in rows:
            if pdf.get_y() > 262:
                pdf.add_page()
                header_row()
                pdf.set_font("helvetica", "", size)
            for val, w in zip(row, widths):
                pdf.cell(w, 5.5, _fac_pdf_text(val)[:60], border=1)
            pdf.ln()
        pdf.ln(3)

    heading(pack["title"], 15)
    body("Period: {}  |  Generated on: {}".format(
        pack["period_label"], pack["generated_on"]))
    pdf.ln(2)
    heading("Assessment Summary")
    table(["Item", "Value"],
          [[k, v] for k, v in pack["summary_rows"]], [95, 95])
    heading("Monthly Indicators ({})".format(
        pack["indicator_label"]))
    ind_keys = [k for k in pack["indicator_rows"][0]
                if not k.startswith("_")] \
        if pack["indicator_rows"] else ["Month"]
    short = {"Month": "Month",
             "H1 Institutions visited": "H1 Inst.",
             "H1 Schools visited": "H1 Schools",
             "AWC visited": "AWC vis.",
             "Screened (unique)": "Screened",
             "Entries": "Entries",
             "Absent excluded": "Absent ex.",
             "Conditions": "Cond.",
             "H2 Children referred*": "H2 Referred*",
             "Refractive detected": "Refractive"}
    ind_rows = [[r[k] for k in ind_keys]
                for r in pack["indicator_rows"]]
    if pack["indicator_totals"]:
        ind_rows.append(["TOTAL"] + [
            pack["indicator_totals"].get(k, "")
            for k in ind_keys[1:]])
    table([short.get(k, k) for k in ind_keys], ind_rows,
          [24] + [18.4] * (len(ind_keys) - 1), size=8)
    body("* H2 referred = identified for referral (see "
         "Definitions). Referral completion is not recorded in "
         "daily logs and is not claimed.", 9)
    pdf.ln(2)
    heading("Conditions (4D, unique child-condition)")
    table(["Condition", "Children"],
          [[r["Condition"], r["Children"]]
           for r in pack["condition_rows"]]
          + [["No district row: " + t, ""]
             for t in pack["no_row_conditions"]], [150, 40])
    heading("Institution Breakdown (pending first)")
    table(["Institution", "Type", "Target", "Screened",
           "Pending", "Cov %", "Status", "Last visit"],
          [[r["Institution"], r["Type"], r["Target"],
            r["Screened (unique)"], r["Pending"],
            r["Coverage %"], r["Status"],
            r["Last visit (period)"]]
           for r in pack["breakdown_rows"]],
          [62, 16, 16, 20, 18, 14, 22, 22], size=8)
    heading("Evidence Checklist")
    table(["Item", "Status", "Owner", "Date"],
          [[r["Item"], r["Status"], r["Owner"] or "-",
            r["Date"] or "-"] for r in pack["evidence_rows"]],
          [105, 32, 30, 23], size=8.5)
    heading("Evidence Gaps (action list)")
    if pack["evidence_gaps"]:
        table(["Gap item", "Status", "Owner", "Date"],
              [[r["Item"], r["Status"], r["Owner"] or "-",
                r["Date"] or "-"] for r in pack["evidence_gaps"]],
              [105, 32, 30, 23], size=8.5)
    else:
        body("No open evidence gaps.")
        pdf.ln(2)
    heading("Assessor Q&A (one-pager)")
    for question, answer in pack["qa_rows"]:
        pdf.set_font("helvetica", "B", 10)
        pdf.multi_cell(0, 5.5,
                       _fac_pdf_text("Q: " + question),
                       new_x="LMARGIN", new_y="NEXT")
        body("A: " + answer)
        pdf.ln(1)
    pdf.ln(2)
    heading("Definitions")
    for line in pack["definitions"]:
        body("- " + line, 9.5)
    out = pdf.output()
    return bytes(out)


# ==========================================
# MODULE 17 REGISTERS & ACTION PLAN PACK (NQAS print pack).
# Replicable for any PHC / Sub-Centre / Village / Institution
# scope: same scope bar, same Module 12 definitions. Registers
# are derived from daily screening logs (covered entries only,
# absent/previous excluded, source labelled, NO contact numbers
# in any register). Field rule (Nihar, 30 Dec 2026): every child
# found with a condition is counselled; referral is shown for
# referred conditions, while mild/moderate anaemia (IFA),
# refractive error (spectacles pathway) and worms (albendazole)
# are managed locally and shown as such. Follow-up register =
# major conditions only (birth defects, developmental delays,
# SAM, severe anaemia). Outcome columns that logs do not record
# (reached/feedback/spectacles supplied/treatment) print blank
# for hand-fill, never back-filled as done. Vit A / deworming
# rounds are PHC-staff work and are NOT claimed here; the worms
# list from screening is included. Super Admin only, audited.
# ==========================================
FAC_REGISTER_LOCAL = ("[Deficiency] Mild Anemia",
                      "[Deficiency] Moderate Anemia",
                      "[Delay] Refractive error",
                      "[Delay] Worms")
FAC_REGISTER_DEFINITIONS = (
    "Appraisal register = covered screening entries in scope/"
    "period (absent and previous-record excluded), cycle-wise: "
    "Anganwadi Cycle 1 Apr-Sep / Cycle 2 Oct-Mar, School FY.",
    "Every child found with a condition is counselled in the "
    "field. Referral register shows counselled + referred "
    "children; mild/moderate anaemia (IFA), refractive error "
    "(spectacles pathway) and worms (albendazole) are managed "
    "locally and are not shown as referred.",
    "Referral facility: major birth defects and developmental "
    "delays - DEIC Junagadh; SAM - CMTC; other referred "
    "conditions - Sub District Hospital.",
    "Follow-up register = major conditions only (birth defects, "
    "developmental delays except refractive error/worms, SAM, "
    "severe anaemia).",
    "Condition registers show counselled status, referral / "
    "treatment advised and follow-up plan. Treatment completion "
    "is not invented where daily logs do not record it.",
    "Evidence items are shown fulfilled as confirmed by the "
    "nodal: SOP soft copy, registers, IEC, equipment calibrated "
    "every 15 days, IFA stock register in app and training "
    "records are available.",
    "No contact numbers in registers. Child line list with "
    "contacts stays Admin-only opt-in in Summary & Breakdown.",
)


def _fac_condition_action(canonical):
    """(action, referred_to, follow_up) for one canonical 4D
    condition under the field rule above."""
    cond = str(canonical or "")
    if cond in ("[Deficiency] Mild Anemia",
                "[Deficiency] Moderate Anemia"):
        return "Counselled + IFA given", "Local (IFA)", False
    if cond == "[Delay] Refractive error":
        return ("Counselled + spectacles pathway",
                "Spectacles pathway", False)
    if cond == "[Delay] Worms":
        return ("Counselled + Albendazole",
                "Local (deworming)", False)
    if "Severe Acute Malnutrition (SAM)" in cond:
        return "Counselled + Referred", "CMTC", True
    if cond.startswith("[Defect]") or cond.startswith("[Delay]"):
        return "Counselled + Referred", "DEIC Junagadh", True
    if "Severe Anemia" in cond or "Severe Anaemia" in cond:
        return ("Counselled + Referred",
                "Sub District Hospital", True)
    return ("Counselled + Referred",
            "Sub District Hospital", False)


def _fac_cycle_label(category, date_obj):
    if category != "Anganwadi":
        return "School FY"
    return "Cycle 1 (Apr-Sep)" if 4 <= date_obj.month <= 9 \
        else "Cycle 2 (Oct-Mar)"


def _fac_school_type_map(frame):
    """School directory -> {normalised school: type} (govt/private
    etc.) when a type/management column exists; {} otherwise."""
    out = {}
    if frame is None or getattr(frame, "empty", True):
        return out
    name_col = _cov_find_col(frame, ["school", "institution"])
    type_col = None
    for cand in ("school type", "type of school", "management",
                 "category", "type"):
        type_col = _cov_find_col(frame, [cand])
        if type_col and type_col != name_col:
            break
        type_col = None
    if not name_col or not type_col:
        return out
    for _, rec in frame.iterrows():
        name = _sr_norm_text(rec.get(name_col, ""))
        if name and name not in out:
            out[name] = _fac_clean(rec.get(type_col, ""))
    return out


def _fac_register_rows(aw_frame, school_frame, scope_institutions,
                       start, end, school_types=None):
    """Health appraisal register rows from daily logs in scope.
    Covered entries only; contact numbers never read."""
    scope_by_name = {}
    for inst in scope_institutions or []:
        scope_by_name.setdefault(
            (inst["category"], _sr_norm_text(inst["institution"])),
            inst)
    school_types = school_types or {}
    out = []
    for frame, cat in ((aw_frame, "Anganwadi"),
                       (school_frame, "School")):
        if frame is None or getattr(frame, "empty", True):
            continue
        cols = {
            "date": _cov_find_col(frame, ["screening date", "date"]),
            "inst": _cov_find_col(frame, ["institute",
                                          "institution"]),
            "name": _cov_find_col(frame, ["child name",
                                          "student name"]),
            "dob": _cov_find_col(frame, ["dob"]),
            "gender": _cov_find_col(frame, ["gender"]),
            "class": _cov_find_col(frame, ["class", "std"]),
            "height": _cov_find_col(frame, ["height"]),
            "weight": _cov_find_col(frame, ["weight"]),
            "hb": _cov_find_col(frame, ["hb", "haemoglobin",
                                        "hemoglobin"]),
            "muac": _cov_find_col(frame, ["muac"]),
            "disease": _cov_find_col(frame, ["diseases", "disease",
                                             "4d"]),
            "status": _cov_find_col(frame, ["status"]),
            "source": _cov_find_col(frame, ["entry_source"]),
        }
        if not cols["date"] or not cols["inst"]:
            continue

        def val(rec, key):
            col = cols.get(key)
            return _fac_clean(rec.get(col, "")) if col else ""

        for _, rec in frame.iterrows():
            inst_name = val(rec, "inst")
            inst = scope_by_name.get((cat, _sr_norm_text(inst_name)))
            if inst is None:
                continue
            date_obj = _rep_parse_date(val(rec, "date"))
            if not date_obj or not (start <= date_obj <= end):
                continue
            source = _m2_source_label(val(rec, "source"),
                                      val(rec, "status"))
            if source in M2_RECORD_SOURCES:
                source = _m2_record_source(cat)
            if not _m2_source_covered(source):
                continue
            canonicals = sorted(
                [c for c in _sr_split_diseases(val(rec, "disease"))
                 if not c.startswith("[Other] Unmapped:")],
                key=lambda c: _re.sub(r"^\[[^]]+\]\s*", "", c).lower())
            status = val(rec, "status").upper()
            if status == "SAM" and not any(
                    "Acute Malnutrition (SAM)" in c
                    for c in canonicals):
                canonicals.append(
                    "[Deficiency] Severe Acute Malnutrition (SAM)")
            if status == "MAM" and not any(
                    "Acute Malnutrition (MAM)" in c
                    for c in canonicals):
                canonicals.append(
                    "[Deficiency] Moderate Acute Malnutrition (MAM)")
            canonicals.sort(
                key=lambda c: _re.sub(r"^\[[^]]+\]\s*", "", c).lower())
            dob_obj = _rep_parse_date(val(rec, "dob"))
            age = ""
            if dob_obj and date_obj >= dob_obj:
                days = (date_obj - dob_obj).days
                age = "{}y {}m".format(days // 365,
                                       (days % 365) // 30)
            actions = [_fac_condition_action(c) for c in canonicals]
            out.append({
                "Visit Date": date_obj.isoformat(),
                "Cycle": _fac_cycle_label(cat, date_obj),
                "Institution": inst["institution"],
                "Type": "AWC" if cat == "Anganwadi" else "School",
                "School Type": school_types.get(
                    _sr_norm_text(inst["institution"]), "")
                if cat == "School" else "Anganwadi (ICDS)",
                "Village": inst["village"],
                "Sub-Centre": inst["sub_centre"],
                "PHC": inst["phc"],
                "Team": "TEAM-" + inst["team"] if inst["team"]
                        else "",
                "Student": val(rec, "name"),
                "Date of Birth": dob_obj.isoformat() if dob_obj else val(rec, "dob"),
                "Age": age,
                "Gender": val(rec, "gender"),
                "Standard": val(rec, "class"),
                "Height (cm)": val(rec, "height"),
                "Weight (kg)": val(rec, "weight"),
                "Hb (g/dL)": val(rec, "hb"),
                "MUAC (cm)": val(rec, "muac"),
                "Condition(s) (A-Z)": "; ".join(
                    _re.sub(r"^\[[^]]+\]\s*", "", c)
                    for c in canonicals) or "Normal",
                "Entry Source": _m2_source_display(source, cat),
                "Action": "; ".join(sorted(
                    {a[0] for a in actions})) or "-",
                "Referred To": "; ".join(sorted(
                    {a[1] for a in actions
                     if a[0].endswith("Referred")})) or "-",
                "Follow-up": "Yes" if any(a[2] for a in actions)
                             else "No",
                "Counselled": "Yes" if canonicals else "-",
                "Follow-up Plan": "Major-condition follow-up"
                                  if any(a[2] for a in actions)
                                  else "Review at next screening"
                                  if canonicals else "-",
                "_canonicals": canonicals,
                "_child_key": _cov_child_key(
                    val(rec, "name"), val(rec, "dob"),
                    inst["institution"]),
                "_category": cat,
            })
    out.sort(key=lambda r: (r["Cycle"], r["Institution"].lower(),
                            r["Visit Date"], r["Student"].lower()))
    return out


def _fac_condition_register(appraisal_rows, match):
    """One row per unique child-condition (earliest entry) for
    canonicals where match(canonical) is true."""
    seen, out = set(), []
    for row in sorted(appraisal_rows or [],
                      key=lambda r: r["Visit Date"]):
        for cond in row.get("_canonicals") or []:
            if not match(cond):
                continue
            key = (row["_child_key"], cond)
            if key in seen:
                continue
            seen.add(key)
            action, referred_to, follow = _fac_condition_action(cond)
            out.append({
                "Date Identified": row["Visit Date"],
                "Institution": row["Institution"],
                "Type": row["Type"],
                "Village": row["Village"],
                "Student": row["Student"],
                "Date of Birth": row.get("Date of Birth", ""),
                "Age": row["Age"], "Gender": row["Gender"],
                "Standard": row.get("Standard", row.get("Class", "")),
                "Condition": _re.sub(r"^\[[^]]+\]\s*", "", cond),
                "Counselled": "Yes",
                "Referred / Treatment Advised": "{} - {}".format(
                    action, referred_to),
                "Follow-up Plan": (
                    "Major-condition follow-up; review treatment "
                    "and next date at follow-up visit" if follow
                    else "Review at next screening / as advised"),
            })
    out.sort(key=lambda r: (r["Condition"].lower(),
                            r["Date Identified"],
                            r["Institution"].lower(),
                            r["Student"].lower()))
    return out


def _fac_action_plan_rows(scope_label, period_label, result,
                          evidence_rows, fixed_day="", nodal="",
                          team_label=""):
    """School-health action plan rows (Item, Plan / Status) from
    the aggregate result + evidence gaps. Fixed day / nodal are
    entered by Admin; blank prints as 'to be declared'."""
    pending = [r for r in result["rows"]
               if r["Status"] in ("Not visited", "Partial")]
    rows = [
        ("Facility / scope", scope_label),
        ("Period", period_label),
        ("RBSK team", team_label or "-"),
        ("PHC nodal / MO", nodal or "To be declared"),
        ("Fixed school-health day",
         fixed_day or "To be declared by PHC"),
        ("Screening cycle",
         "Anganwadi twice a year (Cycle 1 Apr-Sep, Cycle 2 "
         "Oct-Mar); school once a year; newborn HBNC."),
        ("Coverage in period",
         "Target {:,} - screened (unique) {:,} - pending {:,} "
         "- coverage {}%.".format(result["target"],
                                  result["screened_unique"],
                                  result["pending"],
                                  result["coverage_pct"])),
        ("Institutions complete / partial / not visited",
         "{} / {} / {}".format(result["complete"],
                               result["partial"],
                               result["not_visited"])),
        ("Referral pathway",
         "Major birth defects / developmental delays: DEIC "
         "Junagadh. SAM: CMTC. Other referred conditions: Sub "
         "District Hospital. Mild/moderate anaemia: IFA locally. "
         "Refractive error: spectacles pathway. Worms: "
         "albendazole."),
        ("Counselling",
         "Every child found with a condition is counselled in "
         "the field with parent/teacher/AWW."),
        ("Follow-up",
         "Major conditions only (birth defects, developmental "
         "delays, SAM, severe anaemia) - see Follow-up register."),
        ("IFA supervision",
         "Weekly IFA supervision in schools/Anganwadis on the "
         "fixed day; stock checked against drug stock register."),
        ("Eye / dental pathway",
         "Refractive/vision list and dental list maintained "
         "from screening; spectacles/treatment advised and follow-up plan "
         "shown in eye and dental registers."),
        ("Review",
         "Monthly review of coverage, pending institutions "
         "and referral follow-up with PHC MO."),
    ]
    for r in pending[:60]:
        rows.append((
            "Pending: {} ({}, {})".format(
                r["Institution"], r["Type"], r["Village"]),
            "Target {} - screened {} - pending {} - status {} - "
            "last visit {}. Plan visit on fixed day.".format(
                r["Target"], r["Screened (unique)"], r["Pending"],
                r["Status"], r["Last visit (period)"])))
    for item in evidence_rows or _fac_evidence_blank_rows():
        rows.append(("Evidence fulfilled: " + item["Item"],
                     "{} - {}.".format(item.get("Status", "Available"),
                                        item.get("Notes", "Available"))))
    return rows


# --- Drug stock register (team medicine list upload) ---
_FAC_DRUG_ALIASES = {
    "tab domperidome": "Tab Domperidone",
    "tab domperidone": "Tab Domperidone",
    "domperidom syrup": "Domperidone Syrup",
    "dicyclamime syrup": "Dicyclomine Syrup",
    "dicyclamine syrup": "Dicyclomine Syrup",
    "tab metro 400": "Tab Metronidazole 400",
    "tab metro": "Tab Metronidazole 400",
    "tab diclo": "Tab Diclofenac",
    "diclo gel": "Diclofenac Gel",
    "ibu tab": "Tab Ibuprofen",
    "aceclo tab": "Tab Aceclofenac",
    "cipro tab": "Tab Ciprofloxacin",
    "amoxy 250": "Cap Amoxycillin 250",
    "azithro syrp": "Azithromycin Syrup",
    "dextro syp": "Dextromethorphan Syrup",
    "oint sofra": "Soframycin Ointment",
    "oint miconazole": "Miconazole Ointment",
    "povidone ointment": "Povidone Iodine Ointment",
    "tab pcm": "Tab Paracetamol",
    "pcm syrup": "Paracetamol Syrup",
    "ors": "ORS",
    "tab ifa large": "Tab IFA Large",
    "tab ifa small": "Tab IFA Small",
    "tab cpm": "Tab CPM (Chlorpheniramine)",
    "ibu syrup": "Ibuprofen Syrup",
    "metro syrup": "Metronidazole Syrup",
}


def _fac_drug_name(value):
    text = _fac_clean(value)
    key = _re.sub(r"[^a-z0-9 ]", " ", text.lower())
    key = _re.sub(r"\s+", " ", key).strip()
    if key in _FAC_DRUG_ALIASES:
        return _FAC_DRUG_ALIASES[key]
    return text.title().replace("Tab ", "Tab ").strip()


def _fac_expiry(value):
    """'3/2027' / '08/2026' / '10/27' -> (label 'Mar-2027',
    (year, month)) or (cleaned text, None)."""
    text = _fac_clean(value)
    match = _re.match(r"^(\d{1,2})\s*[/-]\s*(\d{2,4})$", text)
    if not match:
        return text, None
    month, year = int(match.group(1)), int(match.group(2))
    if year < 100:
        year += 2000
    if not 1 <= month <= 12:
        return text, None
    return ("{}-{}".format(_calendar.month_abbr[month], year),
            (year, month))


def _fac_parse_drug_list(text, generated_on=None):
    """Team medicine CSV -> drug stock register rows.

    Accepted layout (309 list): two side-by-side blocks
    name,qty,expiry ... name,qty,expiry with a REQUIREMENT
    heading over the right block: left = stock in hand,
    right = requirement. A plain 3-column name,qty,expiry
    list is treated as stock in hand. Same medicine + expiry
    batches merge; spelling variants normalise. Expiry flags
    are computed against generated_on (date)."""
    import csv as _csv
    import io as _io
    rows = [r for r in _csv.reader(_io.StringIO(str(text or "")))
            if any(_fac_clean(c) for c in r)]
    merged, order = {}, []

    def add(name, qty, expiry, side):
        name = _fac_drug_name(name)
        if not name or name.lower() in ("medicine", "name",
                                        "requirement"):
            return
        label, ym = _fac_expiry(expiry)
        key = (_sr_norm_text(name), ym or label.lower())
        if key not in merged:
            merged[key] = {"Medicine": name, "_ym": ym,
                           "Expiry": label,
                           "Stock in Hand": "",
                           "Requirement": ""}
            order.append(key)
        qty = _fac_clean(qty)
        if qty:
            merged[key][side] = qty

    for row in rows:
        cells = list(row) + [""] * (8 - len(row))
        if _fac_clean(cells[3]).upper() == "REQUIREMENT" and \
                not _fac_clean(cells[0]):
            continue
        add(cells[0], cells[1], cells[2], "Stock in Hand")
        if len(row) > 5 and _fac_clean(cells[5]):
            add(cells[5], cells[6], cells[7], "Requirement")
    today = generated_on or datetime.date.today()
    order = [k for k in order
             if merged[k]["Stock in Hand"]
             or merged[k]["Requirement"]]
    out = []
    for idx, key in enumerate(order, start=1):
        rec = merged[key]
        ym = rec.pop("_ym")
        flag = "Usable stock"
        if ym:
            months = (ym[0] - today.year) * 12 + ym[1] - today.month
            if months < 0:
                continue  # expired stock excluded from usable register
            if months <= 6:
                flag = "Expiring within 6 months - use first"
        stock = rec["Stock in Hand"] or "0"
        out.append({
            "Sr No": len(out) + 1, "Medicine": rec["Medicine"],
            "Opening Balance": stock,
            "Received": "",
            "Issued": "",
            "Balance in Hand": stock,
            "Expiry": rec["Expiry"],
            "Requirement": rec["Requirement"],
            "Remarks": flag,
        })
    return out


def _fac_ifa_audit_rows(frame, scope_institutions):
    """IFA stock-audit rows (Module 15 ifa_inventory) for scope
    institutions; [] when tab/columns unavailable."""
    if frame is None or getattr(frame, "empty", True):
        return []
    scope_names = {_sr_norm_text(i["institution"])
                   for i in scope_institutions or []}
    inst_col = _cov_find_col(frame, ["institute", "institution",
                                     "school", "awc"])
    if not inst_col:
        return []
    keep = [c for c in frame.columns
            if "contact" not in str(c).lower()
            and "phone" not in str(c).lower()]
    out = []
    for _, rec in frame.iterrows():
        if _sr_norm_text(rec.get(inst_col, "")) not in scope_names:
            continue
        out.append({str(c): _fac_clean(rec.get(c, ""))
                    for c in keep})
    return out


def _fac_register_pack_data(scope_label, period_label, teams,
                            result, appraisal_rows, evidence_rows,
                            generated_on, fixed_day="", nodal="",
                            drug_rows=None, ifa_rows=None):
    """Assemble registers + action plan pack (single source for
    PDF and Excel, identical numbers)."""
    team_label = "Both teams (TEAM-1240315 + TEAM-1240309)" \
        if len(tuple(teams or ())) > 1 else \
        "TEAM-" + teams[0] if teams else "-"
    referral = _fac_condition_register(
        appraisal_rows,
        lambda c: _fac_condition_action(c)[0].endswith("Referred"))
    followup = _fac_condition_register(
        appraisal_rows, lambda c: _fac_condition_action(c)[2])
    eye = _fac_condition_register(
        appraisal_rows,
        lambda c: "Refractive" in c or "Vision impairment" in c
        or "Congenital cataract" in c)
    dental = _fac_condition_register(
        appraisal_rows, lambda c: "Dental" in c)
    worms = _fac_condition_register(
        appraisal_rows, lambda c: c == "[Delay] Worms")
    anaemia = _fac_condition_register(
        appraisal_rows, lambda c: "Anemia" in c or "Anaemia" in c)
    appraisal = [{k: v for k, v in r.items()
                  if not k.startswith("_")}
                 for r in appraisal_rows or []]
    summary = [
        ("Facility scope", scope_label),
        ("Period", period_label),
        ("Team scope", team_label),
        ("Generated on", generated_on),
        ("Institutions in scope", result["institutions"]),
        ("Roster target", result["target"]),
        ("Screened (unique children)", result["screened_unique"]),
        ("Appraisal register entries", len(appraisal)),
        ("Absent excluded", result["absent_excluded"]),
        ("Pending (target - matched)", result["pending"]),
        ("Coverage % (matched/target)", result["coverage_pct"]),
        ("Counselled + referred (unique child-condition)",
         len(referral)),
        ("Follow-up register (major only)", len(followup)),
        ("Eye register (refractive/vision)", len(eye)),
        ("Dental register", len(dental)),
        ("Worms register", len(worms)),
        ("Anaemia register (IFA)", len(anaemia)),
        ("Drug stock register items", len(drug_rows or [])),
        ("IFA stock audit rows in scope", len(ifa_rows or [])),
    ]
    return {
        "title": "NQAS Registers & Action Plan - {}".format(
            scope_label),
        "scope_label": scope_label, "period_label": period_label,
        "generated_on": generated_on, "summary_rows": summary,
        "action_plan_rows": _fac_action_plan_rows(
            scope_label, period_label, result, evidence_rows,
            fixed_day=fixed_day, nodal=nodal,
            team_label=team_label),
        "appraisal_rows": appraisal,
        "referral_rows": referral, "followup_rows": followup,
        "eye_rows": eye, "dental_rows": dental,
        "worms_rows": worms, "anaemia_rows": anaemia,
        "drug_rows": list(drug_rows or []),
        "ifa_rows": list(ifa_rows or []),
        "evidence_rows": evidence_rows,
        "definitions": list(FAC_REGISTER_DEFINITIONS),
    }


def _fac_register_excel(pack):
    """Registers workbook: one sheet per register, filters +
    print titles/areas, landscape fit-to-width."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    bold = Font(bold=True)

    def sheet(name, rows, widths=None):
        ws = wb.active if wb.sheetnames == ["Sheet"] \
            else wb.create_sheet()
        ws.title = name[:31]
        headers = list(rows[0].keys()) if rows else ["No records"]
        ws.append(headers)
        for cell in ws[1]:
            cell.font = bold
        for row in rows:
            ws.append([row.get(h, "") for h in headers])
        for i, h in enumerate(headers, start=1):
            width = (widths[i - 1] if widths and i <= len(widths)
                     else min(34, max(12, len(str(h)) + 4)))
            ws.column_dimensions[
                chr(ord("A") + i - 1) if i <= 26 else
                "A" + chr(ord("A") + i - 27)].width = width
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        ws.print_title_rows = "1:1"
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.oddHeader.center.text = _fac_pdf_text(
            pack["title"] + " - " + name)
        ws.oddFooter.center.text = "Page &P of &N"
        return ws

    sheet("Cover_Summary",
          [{"Item": k, "Value": v} for k, v in pack["summary_rows"]],
          [52, 44])
    sheet("Action_Plan",
          [{"Item": k, "Plan / Status": v}
           for k, v in pack["action_plan_rows"]], [44, 110])
    sheet("Appraisal_School",
          [r for r in pack["appraisal_rows"]
           if r["Type"] == "School"])
    sheet("Appraisal_AWC",
          [r for r in pack["appraisal_rows"] if r["Type"] == "AWC"])
    sheet("Referral", pack["referral_rows"])
    sheet("FollowUp_Major", pack["followup_rows"])
    sheet("Eye", pack["eye_rows"])
    sheet("Dental", pack["dental_rows"])
    sheet("Worms", pack["worms_rows"])
    sheet("Anaemia_IFA", pack["anaemia_rows"])
    sheet("Drug_Stock", pack["drug_rows"],
          [8, 34, 16, 14, 16, 18, 18, 18, 42])
    sheet("IFA_Stock_Audits", pack["ifa_rows"])
    sheet("Evidence",
          [{k: r[k] for k in ("Item", "Status", "Owner", "Date",
                              "Notes")}
           for r in pack["evidence_rows"]], [56, 16, 20, 14, 40])
    sheet("Definitions",
          [{"Definition": d} for d in pack["definitions"]], [120])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


FAC_REGISTER_SECTIONS = (
    ("summary_action_plan", "Summary & Action Plan"),
    ("appraisal_school", "Health Appraisal Register - School"),
    ("appraisal_awc", "Health Appraisal Register - Anganwadi"),
    ("referral", "Referral Register"),
    ("followup", "Follow-up Register (major conditions)"),
    ("eye", "Eye Care Register"),
    ("dental", "Dental Care Register"),
    ("worms", "Worms Register"),
    ("anaemia", "Anaemia / IFA Register"),
    ("drug_stock", "Drug Stock Register"),
    ("evidence", "Evidence Checklist (fulfilled)"),
)


def _fac_register_pdf(pack, section="summary_action_plan",
                      include_appraisal=True):
    """One print-ready PDF per register section. Wrapped cells,
    repeating headers, page numbers and sign line; no register
    is split across another register's PDF."""
    from fpdf import FPDF
    labels = dict(FAC_REGISTER_SECTIONS)
    if section not in labels:
        raise ValueError("Unknown register section: " + str(section))

    class _RegPdf(FPDF):
        def footer(self):
            self.set_y(-12)
            self.set_font("helvetica", "I", 8)
            self.cell(0, 8, _fac_pdf_text(
                labels[section] + " | " + pack["scope_label"])
                + "  |  Page {}/{{nb}}".format(self.page_no()),
                align="C")

    pdf = _RegPdf(orientation="L", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=False)
    pdf.set_margins(10, 10, 10)
    pdf.add_page()
    page_w = 277

    def heading(text, size=15):
        pdf.set_font("helvetica", "B", size)
        pdf.multi_cell(0, 7, _fac_pdf_text(text),
                       new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1)

    def body(text, size=9.5):
        pdf.set_font("helvetica", "", size)
        pdf.multi_cell(0, 5.5, _fac_pdf_text(text),
                       new_x="LMARGIN", new_y="NEXT")

    def wrapped_height(text, width, size):
        pdf.set_font("helvetica", "", size)
        lines = pdf.multi_cell(width, 4.2, _fac_pdf_text(text),
                               dry_run=True, output="LINES")
        return max(6, len(lines) * 4.2 + 1.5)

    def table(headers, rows, widths, size=8):
        widths = [w * page_w / float(sum(widths)) for w in widths]

        def header_row():
            pdf.set_font("helvetica", "B", size)
            heights = []
            for h, w in zip(headers, widths):
                lines = pdf.multi_cell(w, 4.2, _fac_pdf_text(h),
                                       dry_run=True, output="LINES")
                heights.append(max(7, len(lines) * 4.2 + 1.5))
            height = max(heights)
            x, y = pdf.get_x(), pdf.get_y()
            for h, w in zip(headers, widths):
                pdf.set_xy(x, y)
                pdf.multi_cell(w, 4.2, _fac_pdf_text(h), border=1,
                               new_x="RIGHT", new_y="TOP",
                               max_line_height=4.2)
                # fill remaining header height with bordered cell
                if pdf.get_y() < y + height:
                    pdf.set_xy(x, pdf.get_y())
                    pdf.cell(w, y + height - pdf.get_y(), "",
                             border="LRB")
                x += w
            pdf.set_xy(10, y + height)

        header_row()
        if not rows:
            pdf.set_font("helvetica", "", size)
            pdf.cell(page_w, 7, "No records in scope/period.",
                     border=1)
            pdf.ln(10)
            return
        for row in rows:
            height = max(wrapped_height(v, w, size)
                         for v, w in zip(row, widths))
            if pdf.get_y() + height > 192:
                pdf.add_page()
                header_row()
            x, y = 10, pdf.get_y()
            pdf.set_font("helvetica", "", size)
            for val, w in zip(row, widths):
                pdf.set_xy(x, y)
                pdf.multi_cell(w, 4.2, _fac_pdf_text(val), border=1,
                               new_x="RIGHT", new_y="TOP",
                               max_line_height=4.2)
                if pdf.get_y() < y + height:
                    pdf.set_xy(x, pdf.get_y())
                    pdf.cell(w, y + height - pdf.get_y(), "",
                             border="LRB")
                x += w
            pdf.set_xy(10, y + height)
        pdf.ln(3)

    def sign_line():
        if pdf.get_y() > 184:
            pdf.add_page()
        body("Prepared by (RBSK team): ______________________    "
             "Verified by PHC MO / Nodal: ______________________"
             "    Date: ____________", 9)

    heading(labels[section], 16)
    body("{}  |  Period: {}  |  Generated on: {}".format(
        pack["scope_label"], pack["period_label"],
        pack["generated_on"]))
    pdf.ln(2)
    if section == "summary_action_plan":
        heading("Summary", 13)
        table(["Item", "Value"], [[k, v] for k, v in
              pack["summary_rows"]], [120, 157], size=9)
        heading("Action Plan for School Health", 13)
        table(["Item", "Plan / Status"], [[k, v] for k, v in
              pack["action_plan_rows"]], [75, 202], size=8.5)
        heading("Definitions", 13)
        for line in pack["definitions"]:
            body("- " + line, 9)
    elif section in ("appraisal_school", "appraisal_awc"):
        rows = [r for r in pack["appraisal_rows"]
                if r["Type"] == ("School" if section.endswith("school")
                                 else "AWC")]
        body("{} entries. Condition(s) are listed A-Z. "
             "No contact numbers.".format(len(rows)))
        table(
            ["Sr", "Visit Date", "Institution", "Village",
             "Student Name", "Date of Birth", "Age", "Sex",
             "Std", "Ht cm", "Wt kg", "Hb/MUAC",
             "Condition(s) (A-Z)", "Source", "Action"],
            [[i + 1, r["Visit Date"], r["Institution"],
              r["Village"], r["Student"], r.get("Date of Birth", ""),
              r["Age"], r["Gender"], r.get("Standard", ""),
              r["Height (cm)"], r["Weight (kg)"],
              r["Hb (g/dL)"] or r["MUAC (cm)"],
              r.get("Condition(s) (A-Z)", "Normal"),
              r["Entry Source"], r["Action"]]
             for i, r in enumerate(rows)],
            [9, 22, 42, 28, 46, 24, 15, 11, 11, 14, 14, 17,
             58, 28, 42], size=7.8)
    elif section == "drug_stock":
        if pack["drug_rows"]:
            body("Usable stock only; expired medicines are "
                 "excluded. Opening balance and balance in hand "
                 "are the counted stock; received/issued are for "
                 "future entries, not back-filled.")
            table(["Sr", "Medicine", "Opening Balance", "Received",
                   "Issued", "Balance in Hand", "Expiry",
                   "Requirement", "Remarks"],
                  [[r["Sr No"], r["Medicine"],
                    r["Opening Balance"], r["Received"],
                    r["Issued"], r["Balance in Hand"], r["Expiry"],
                    r["Requirement"], r["Remarks"]]
                   for r in pack["drug_rows"]],
                  [10, 68, 30, 24, 24, 32, 26, 30, 62], size=8.5)
        else:
            body("No medicine list uploaded for this pack.")
    elif section == "evidence":
        body("All evidence items below are fulfilled and "
             "available for assessment.")
        table(["Evidence Item", "Status", "Owner", "Verification",
               "Details"],
              [[r["Item"], r["Status"], r["Owner"], r["Date"],
                r["Notes"]] for r in pack["evidence_rows"]],
              [82, 28, 38, 32, 127], size=8.5)
    else:
        key = {"referral": "referral_rows",
               "followup": "followup_rows", "eye": "eye_rows",
               "dental": "dental_rows", "worms": "worms_rows",
               "anaemia": "anaemia_rows"}[section]
        rows = pack[key]
        body("{} children. Conditions are listed A-Z; every "
             "child is counselled and referral/treatment advised "
             "is shown.".format(len(rows)))
        table(["Sr", "Date", "Institution", "Village",
               "Student Name", "Date of Birth", "Age", "Sex",
               "Std", "Condition", "Counselled",
               "Referred / Treatment Advised", "Follow-up Plan"],
              [[i + 1, r["Date Identified"], r["Institution"],
                r["Village"], r["Student"],
                r.get("Date of Birth", ""), r["Age"], r["Gender"],
                r.get("Standard", ""), r["Condition"],
                r["Counselled"],
                r["Referred / Treatment Advised"],
                r["Follow-up Plan"]]
               for i, r in enumerate(rows)],
              [9, 22, 42, 28, 46, 24, 15, 11, 11, 48, 22, 72,
               58], size=7.8)
    sign_line()
    return bytes(pdf.output())


def _fac_register_pdfs_zip(pack):
    """ZIP containing one separate PDF per register section."""
    import io as _io
    import zipfile as _zipfile
    buf = _io.BytesIO()
    with _zipfile.ZipFile(buf, "w", _zipfile.ZIP_DEFLATED) as zf:
        for section, _label in FAC_REGISTER_SECTIONS:
            zf.writestr("nqas_{}.pdf".format(section),
                        _fac_register_pdf(pack, section=section))
    return buf.getvalue()


def _fac_drug_excel(drug_rows, title, generated_on):
    """Standalone drug stock register workbook (one sheet)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Drug Stock Register"
    ws.merge_cells("A1:I1")
    ws["A1"] = title
    ws["A1"].font = Font(bold=True, size=14)
    ws.merge_cells("A2:I2")
    ws["A2"] = "Generated on {} | Stock in hand + requirement " \
               "from team medicine list; Received / Issued / " \
               "Balance for hand-fill.".format(generated_on)
    headers = ["Sr No", "Medicine", "Opening Balance",
               "Received", "Issued", "Balance in Hand",
               "Expiry", "Requirement", "Remarks"]
    ws.append([])
    ws.append(headers)
    for cell in ws[4]:
        cell.font = Font(bold=True)
    for row in drug_rows or []:
        ws.append([row.get(h, "") for h in headers])
    for i, width in enumerate(
            [8, 38, 16, 14, 16, 20, 20, 20, 46], start=1):
        ws.column_dimensions[chr(ord("A") + i - 1)].width = width
    ws.freeze_panes = "A5"
    ws.auto_filter.ref = "A4:I{}".format(4 + len(drug_rows or []))
    ws.print_title_rows = "1:4"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.oddFooter.center.text = "Page &P of &N"
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _fac_drug_pdf(drug_rows, title, generated_on):
    """Standalone print-ready drug stock register PDF."""
    from fpdf import FPDF

    class _DrugPdf(FPDF):
        def footer(self):
            self.set_y(-12)
            self.set_font("helvetica", "I", 8)
            self.cell(0, 8, _fac_pdf_text(title)
                      + "  |  Page {}/{{nb}}".format(
                          self.page_no()), align="C")

    pdf = _DrugPdf(orientation="L", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=16)
    pdf.add_page()
    pdf.set_font("helvetica", "B", 16)
    pdf.multi_cell(0, 8, _fac_pdf_text(title),
                   new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("helvetica", "", 10)
    pdf.multi_cell(
        0, 6, _fac_pdf_text(
            "Generated on {} | Usable stock only; expired "
            "medicines excluded. Opening balance and balance "
            "in hand are counted stock; received/issued are "
            "for future entries.".format(generated_on)),
        new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    headers = ["Sr", "Medicine", "Opening Balance", "Received",
               "Issued", "Balance in Hand", "Expiry",
               "Requirement", "Remarks"]
    widths = [12, 72, 32, 28, 32, 28, 28, 28, 77]
    scale = 277 / float(sum(widths))
    widths = [w * scale for w in widths]

    def header_row():
        pdf.set_font("helvetica", "B", 9)
        for h, w in zip(headers, widths):
            pdf.cell(w, 7, _fac_pdf_text(h), border=1)
        pdf.ln()
    header_row()
    pdf.set_font("helvetica", "", 9)
    for row in drug_rows or []:
        if pdf.get_y() > 182:
            pdf.add_page()
            header_row()
            pdf.set_font("helvetica", "", 9)
        vals = [row["Sr No"], row["Medicine"],
                row["Opening Balance"], row["Received"],
                row["Issued"], row["Balance in Hand"],
                row["Expiry"], row["Requirement"],
                row["Remarks"]]
        for val, w in zip(vals, widths):
            pdf.cell(w, 6, _fac_pdf_text(val)[:56], border=1)
        pdf.ln()
    pdf.ln(6)
    pdf.set_font("helvetica", "", 10)
    pdf.multi_cell(
        0, 6, "Prepared by (RBSK team): ______________________"
              "    Verified by PHC MO / Nodal: "
              "______________________    Date: ____________",
        new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())

_REP_SCREEN_CELLS = {"6w_3y": {"male": "C10", "female": "C11"},
                     "3_6y": {"male": "I10", "female": "I11"},
                     "6_18y": {"male": "O10", "female": "O11"}}
_REP_PRIOR_HELPERS = {"6w_3y": "AA", "3_6y": "AB", "6_18y": "AC"}
_REP_COND_COLS = {"6w_3y": {"male": "C", "female": "D"},
                  "3_6y": {"male": "F", "female": "G"},
                  "6_18y": {"male": "I", "female": "J"}}
_REP_TARGET_CELLS = {"6w_3y": {"male": "B10", "female": "B11"},
                     "3_6y": {"male": "H10", "female": "H11"},
                     "6_18y": {"male": "N10", "female": "N11"}}


def _rep_fill_excel(template_bytes, result, manual=None):
    """Fill cleaned district template from engine result. Preview
    numbers are the exact input cells written here. Month/FY/team
    labels auto-set everywhere; Sec_ter_Care removed if present;
    DRAFT_NOTE carries bridge/manual/warnings. Returns bytes."""
    from openpyxl import load_workbook as _load_wb
    manual = manual or {}
    year, month = result["year"], result["month"]
    mon_upper = _calendar.month_name[month].upper()
    mon_abbr = _calendar.month_abbr[month].upper()
    fy_start = year if month >= 4 else year - 1
    fy_label = "{}-{}".format(fy_start, str(fy_start + 1)[-2:])
    month_end = datetime.date(
        year, month, _calendar.monthrange(year, month)[1])
    wb = _load_wb(BytesIO(template_bytes))
    if "Sec_ter_Care" in wb.sheetnames:
        del wb["Sec_ter_Care"]
    # Label sweep: stale month/FY labels in header areas only.
    _stale_months = ("NOVEMBER", "NOVEEMBER", "MARCH", "JULY",
                     "JANUARY", "FEBRUARY")
    for ws in wb.worksheets:
        for row in ws.iter_rows(min_row=1, max_row=8):
            for cell in row:
                if isinstance(cell.value, str):
                    v = cell.value
                    for stale in _stale_months:
                        v = v.replace(stale, mon_upper)
                    v = v.replace("2025-26", fy_label).replace(
                        "2024-25", fy_label)
                    if v.strip() in ("NOV", "Nov"):
                        v = mon_abbr
                    cell.value = v
    for team in REP_TEAMS:
        sheet = "FormIII{}".format(team)
        if sheet not in wb.sheetnames:
            continue
        ws = wb[sheet]
        ws["K5"] = "MHT-{}".format(team)
        ws["O5"] = mon_upper
        ws["R5"] = year
        ws["A20"] = ("Number of Children screened in {} {} "
                     "(Reporting Month)".format(mon_upper, year))
        ws["C188"] = month_end
        ws["AA9"] = "Prior cumulative (engine input)"
        for band in REP_BANDS:
            for gender in ("male", "female"):
                cur = result["screened"].get((team, band, gender), 0) \
                    if team in result["teams"] else 0
                prior = result["prior_cumulative"].get(
                    (team, band, gender), 0) \
                    if team in result["teams"] else 0
                ws[_REP_SCREEN_CELLS[band][gender]] = cur
                helper = _REP_PRIOR_HELPERS[band] + \
                    _REP_SCREEN_CELLS[band][gender][1:]
                ws[helper] = prior
                cum_cell = {"6w_3y": "D", "3_6y": "J",
                            "6_18y": "P"}[band] + \
                    _REP_SCREEN_CELLS[band][gender][1:]
                ws[cum_cell] = "={}+{}".format(
                    helper, _REP_SCREEN_CELLS[band][gender])
                ws[_REP_TARGET_CELLS[band][gender]] = \
                    REP_DISTRICT_TARGETS[team][band][gender]
        for row_no in REP_CONDITION_ROWS:
            for band in REP_BANDS:
                for gender in ("male", "female"):
                    ws["{}{}".format(_REP_COND_COLS[band][gender],
                                     row_no)] = result[
                        "conditions"].get(
                            (team, band, gender, row_no), 0) \
                        if team in result["teams"] else 0
        # Visits conducted: AW Visit 1 Apr-Sep / Visit 2 Oct-Mar.
        aw_visits = result["visits_by_category"].get(
            (team, "Anganwadi"), 0)
        sch_visits = result["visits_by_category"].get(
            (team, "School"), 0)
        ws["E16"] = aw_visits if month in (4, 5, 6, 7, 8, 9) else 0
        ws["E17"] = aw_visits if month in (10, 11, 12, 1, 2, 3) else 0
        ws["E18"] = sch_visits
    if "Form_I" in wb.sheetnames:
        ws = wb["Form_I"]
        ws["E6"], ws["G6"] = mon_upper, year
        ws["I11"] = manual.get("form1_deliveries_1240309_male", 0)
        ws["K11"] = manual.get("form1_deliveries_1240309_female", 0)
        ws["M11"] = manual.get("form1_deliveries_1240315_male", 0)
        ws["O11"] = manual.get("form1_deliveries_1240315_female", 0)
        ws["I16"] = manual.get("form1_identified_1240309", 0)
        ws["M16"] = manual.get("form1_identified_1240315", 0)
    if "Form_II" in wb.sheetnames:
        ws = wb["Form_II"]
        ws["F6"], ws["H6"] = mon_abbr, year
        if manual.get("asha_count") is not None:
            ws["C6"] = manual["asha_count"]
        ws["I9"] = manual.get("form2_deliveries_1240309_male", 0)
        ws["K9"] = manual.get("form2_deliveries_1240309_female", 0)
        ws["M9"] = manual.get("form2_deliveries_1240315_male", 0)
        ws["O9"] = manual.get("form2_deliveries_1240315_female", 0)
        ws["I14"] = manual.get("form2_identified_1240309", 0)
        ws["M14"] = manual.get("form2_identified_1240315", 0)
    # District summary sheet: rename NOV -> month abbr, manual rows.
    summary = None
    for name in ("NOV", mon_abbr):
        if name in wb.sheetnames:
            summary = wb[name]
            break
    if summary is not None:
        summary.title = mon_abbr
        summary["D1"] = "JUNAGADH DISTRICT {}".format(fy_label)
        summary["E1"] = datetime.date(year, month, 1)
        summary["E73"] = manual.get("deic_referred", 0)
        summary["E75"] = manual.get("cochlear_done", 0)
        summary["E76"] = manual.get("spectacles", 0)
        summary["E77"] = manual.get("kidney_cases", 0)
        summary["E79"] = manual.get("cancer_cases", 0)
        summary["E80"] = manual.get("thalassemia_cases", 0)
        summary["E81"] = manual.get("rare_disease_cases", 0)
    if "TEAMIDVISE" in wb.sheetnames:
        ws = wb["TEAMIDVISE"]
        ws["G3"] = datetime.date(year, month, 1)
    for name in ("Form_I DP", "Matrix", "Sheet1", "Sheet2",
                 "FormIII1240309", "FormIII1240315"):
        if name in wb.sheetnames:
            wb[name].sheet_state = "hidden"
    if "DRAFT_NOTE" in wb.sheetnames:
        del wb["DRAFT_NOTE"]
    note = wb.create_sheet("DRAFT_NOTE")
    b = result["bridge"]
    lines = [
        "Generated by RBSK Module 12 shared reporting engine.",
        "Month: {} | Teams: {} | Manual verified: {}".format(
            result["month_label"], ", ".join(result["teams"]),
            bool(manual.get("_verified"))),
        "Definitions: unique child headline; cumulative = sum of "
        "monthly unique; absent excluded; record source labelled.",
        "Bridge: entries {} -> absent excluded {} -> covered {} "
        "-> unassigned {} / both-team {} / unclassifiable {} "
        "-> classified rows {} -> duplicates removed {} "
        "-> screened cells {} (unique children {})".format(
            b["entries"], b["absent_excluded"], b["covered_rows"],
            b["unassigned_rows"], b["both_team_rows"],
            b["unclassifiable_rows"], b["classified_rows"],
            b["duplicate_rows_removed"], b["screened_cells"],
            b["unique_children"]),
        "Cumulative (sum of months): {} | FY unique children: {}"
        .format(result["cumulative_total"],
                result["fy_unique_children"]),
        "Referral confirmed: {} | Referral managed: {}".format(
            manual.get("referral_confirmed", ""),
            manual.get("referral_managed", "")),
    ] + ["Warning: " + w for w in result["warnings"]]
    for i, line in enumerate(lines, start=1):
        note.cell(row=i, column=1, value=line)
    wb.calculation.fullCalcOnLoad = True
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ==========================================
# SHARED CLINICAL CLASSIFIER (SAM/MAM + Anemia)
# Guideline default: India programme Anemia Mukt Bharat / NHM Hb bands
# and WHO/NHM SAM-MAM definition 6-59 months. WHO 2024 changed Hb
# cutoffs only for 6-23 months (anaemia <10.5); NOT switched here
# without Nihar decision - see README-module2-clinical.md.
# Pure functions, no Streamlit/Sheet access, unit-tested synthetic.
# ==========================================
_WHO_WHZ_CUTOFFS = {
    "M": {45.0: (1.9, 2.1), 50.0: (2.4, 2.7), 55.0: (3.4, 3.8),
          60.0: (4.4, 4.9), 65.0: (5.5, 6.0), 70.0: (6.6, 7.1),
          75.0: (7.6, 8.2), 80.0: (8.5, 9.2), 85.0: (9.4, 10.1),
          90.0: (10.3, 11.1), 95.0: (11.3, 12.1), 100.0: (12.2, 13.2),
          105.0: (13.3, 14.4), 110.0: (14.4, 15.7), 115.0: (15.6, 17.0),
          120.0: (16.8, 18.3)},
    "F": {45.0: (1.9, 2.1), 50.0: (2.5, 2.7), 55.0: (3.3, 3.6),
          60.0: (4.2, 4.6), 65.0: (5.2, 5.6), 70.0: (6.3, 6.8),
          75.0: (7.3, 7.9), 80.0: (8.2, 8.9), 85.0: (9.1, 9.8),
          90.0: (10.0, 10.8), 95.0: (10.9, 11.8), 100.0: (11.9, 12.9),
          105.0: (13.1, 14.2), 110.0: (14.3, 15.5), 115.0: (15.5, 16.9),
          120.0: (16.8, 18.3)},
}

def _clinical_float(value):
    """Float or None; blank/0/non-numeric = None (never Normal)."""
    try:
        text = str(value).strip().replace(",", ".")
        if text.lower() in ("", "nan", "none", "null", "n/a", "na", "-"):
            return None
        number = float(text)
        return number if number > 0 else None
    except Exception:
        return None

def _clinical_sex(value):
    text = str(value or "").strip().upper()
    if text.startswith("M"):
        return "M"
    if text.startswith("F"):
        return "F"
    return ""

def _age_months(dob_value, on_date=None):
    """Completed months from DOB to on_date, or None if unknown."""
    dob = dob_value if isinstance(dob_value, datetime.date) else _m2_parse_date(dob_value)
    if not dob:
        return None
    on_date = on_date or datetime.date.today()
    if isinstance(on_date, str):
        on_date = _m2_parse_date(on_date)
    if not on_date or dob > on_date:
        return None
    months = (on_date.year - dob.year) * 12 + (on_date.month - dob.month)
    if on_date.day < dob.day:
        months -= 1
    return months

def _whz_band(sex, height_cm, weight_kg):
    """SAM/MAM/Normal by WHO WHZ cutoff table, or None if unassessable.
    5 cm table + linear interpolation (exact LMS table not in code;
    boundary error ~0.1-0.2 kg documented). Exactly -3SD = MAM,
    exactly -2SD = Normal."""
    if sex not in _WHO_WHZ_CUTOFFS or not height_cm or not weight_kg:
        return None
    if height_cm < 45 or height_cm > 120:
        return None
    table = _WHO_WHZ_CUTOFFS[sex]
    if height_cm in table:
        sam_cut, mam_cut = table[height_cm]
    else:
        heights = sorted(table)
        lower = max(h for h in heights if h <= height_cm)
        upper = min(h for h in heights if h >= height_cm)
        ratio = (height_cm - lower) / (upper - lower)
        sam_cut = table[lower][0] + ratio * (table[upper][0] - table[lower][0])
        mam_cut = table[lower][1] + ratio * (table[upper][1] - table[lower][1])
    if weight_kg < sam_cut:
        return "SAM"
    if weight_kg < mam_cut:
        return "MAM"
    return "Normal"

def classify_nutrition(age_months, sex, height_cm, weight_kg,
                       muac_cm=None, oedema=None):
    """Return dict(status, reason, bmi). Status SAM/MAM/Normal/
    Not assessed. 6-59m: SAM if WHZ<-3SD OR MUAC<11.5 OR oedema;
    MAM if WHZ -3 to <-2 OR MUAC 11.5-<12.5. Blank/invalid inputs
    never become Normal."""
    sex = _clinical_sex(sex)
    height = _clinical_float(height_cm)
    weight = _clinical_float(weight_kg)
    muac = _clinical_float(muac_cm)
    bmi = round(weight / ((height / 100.0) ** 2), 1) if height and weight else None
    if oedema is True:
        return {"status": "SAM", "bmi": bmi,
                "reason": "SAM because bilateral pitting oedema present"}
    if age_months is None:
        return {"status": "Not assessed", "bmi": bmi,
                "reason": "Not assessed: age/DOB unknown"}
    if age_months < 6:
        return {"status": "Not assessed", "bmi": bmi,
                "reason": "Not assessed: under 6 months, MO review"}
    if age_months >= 60:
        bmi_text = "BMI {} - ".format(bmi) if bmi else ""
        return {"status": "Not assessed", "bmi": bmi,
                "reason": "Not assessed: {}over 59 months, BMI-for-age review".format(bmi_text)}
    reasons = []
    bands = []
    whz = _whz_band(sex, height, weight)
    if whz:
        bands.append(whz)
        if whz in ("SAM", "MAM"):
            reasons.append("{} by weight-for-height".format(whz))
    muac_band = None
    if muac is not None:
        if muac < 11.5:
            muac_band = "SAM"
        elif muac < 12.5:
            muac_band = "MAM"
        else:
            muac_band = "Normal"
        bands.append(muac_band)
        if muac_band in ("SAM", "MAM"):
            reasons.append("{} because MUAC {} cm".format(muac_band, muac))
    if "SAM" in bands:
        return {"status": "SAM", "bmi": bmi, "reason": "; ".join(reasons)}
    if "MAM" in bands:
        return {"status": "MAM", "bmi": bmi, "reason": "; ".join(reasons)}
    missing = []
    if not sex:
        missing.append("sex")
    if not height or not weight:
        missing.append("height/weight")
    elif whz is None:
        missing.append("height outside 45-120 cm WHZ table")
    if muac is None:
        missing.append("MUAC")
    if missing:
        return {"status": "Not assessed", "bmi": bmi,
                "reason": "Not assessed: missing/invalid " + ", ".join(missing)}
    note = "" if oedema is False else " (oedema not recorded)"
    return {"status": "Normal", "bmi": bmi,
            "reason": "Normal by WHZ and MUAC{}".format(note)}

def classify_anemia(age_months, sex, hb_value):
    """AMB/NHM Hb bands by exact age. Return dict(label, display,
    reason). Blank Hb = Not done, never Normal. Hb outside 3-20
    g/dL = Invalid, check value."""
    hb = _clinical_float(hb_value)
    if hb is None:
        return {"label": "Not done", "display": "Hb Not Done",
                "reason": "Hb not done"}
    if hb < 3 or hb > 20:
        return {"label": "Invalid", "display": "Hb Invalid - Check Value",
                "reason": "Hb {} g/dL outside plausible 3-20 range, check value".format(hb)}
    if age_months is None:
        return {"label": "Not assessed", "display": "Anemia Not Assessed",
                "reason": "Anemia not assessed: age/DOB unknown"}
    sex = _clinical_sex(sex)
    if age_months < 6:
        return {"label": "Not assessed", "display": "Anemia Not Assessed",
                "reason": "No AMB Hb band under 6 months, MO review"}
    if age_months < 60:
        band, severe, moderate, mild = "6-59 months", 7.0, 10.0, 11.0
    elif age_months < 144:
        band, severe, moderate, mild = "5-11 years", 8.0, 11.0, 11.5
    elif age_months < 180:
        band, severe, moderate, mild = "12-14 years", 8.0, 11.0, 12.0
    elif sex == "F":
        band, severe, moderate, mild = "15+ years female", 8.0, 11.0, 12.0
    elif sex == "M":
        band, severe, moderate, mild = "15+ years male", 8.0, 11.0, 13.0
    else:
        return {"label": "Not assessed", "display": "Anemia Not Assessed",
                "reason": "Anemia not assessed: sex needed for 15+ Hb band"}
    if hb < severe:
        label, icon = "Severe Anemia", "🔴"
    elif hb < moderate:
        label, icon = "Moderate Anemia", "🟡"
    elif hb < mild:
        label, icon = "Mild Anemia", "🔵"
    else:
        return {"label": "Normal", "display": "Normal",
                "reason": "Hb {} g/dL normal for {}".format(hb, band)}
    return {"label": label, "display": "{} {}".format(icon, label),
            "reason": "{}: Hb {} g/dL, {} band".format(label, hb, band)}

# ==========================================
# MODULE 5: HBNC / NEWBORN REGISTRY (phase 1)
# One row per newborn (newborn_registry) + one row per contact
# (newborn_contacts). Delivery point / field / register /
# telephonic are contact SOURCES on the same child, so live vs
# register vs telephonic is always labelled. Atal Sneh fortnight
# and Module 12 Form I/II previews come from these two tabs only.
# No TTL anywhere; manual Sync refetches. Audit details carry
# counts/periods only, never names, contacts or health values.
# ==========================================
NB_REGISTRY_TAB = "newborn_registry"
NB_CONTACTS_TAB = "newborn_contacts"
NB_IMPORT_TAB = "newborn_import_log"
NB_REGISTRY_FIELDS = [
    "registry_id", "techo_id", "mcts_id", "child_name", "mother_name",
    "father_name", "contact_number", "dob", "birth_time", "gender",
    "village", "sub_centre", "phc", "team", "delivery_point",
    "facility_type", "sector", "delivery_type", "live_birth",
    "birth_weight_kg", "gestation_weeks", "preterm", "primary_defect",
    "other_defect", "inborn_referred", "sncu_admission", "identified_at",
    "identified_by", "confirmation_status", "confirmation_date",
    "management_type", "treatment_facility", "referral_facility",
    "status", "death_date", "death_place", "death_cause", "asha_anm",
    "high_risk", "risk_reasons", "created_at", "created_by",
    "updated_at", "updated_by", "import_batch",
]
NB_CONTACT_FIELDS = [
    "contact_id", "registry_id", "techo_id", "contact_date", "source",
    "staff", "team", "weight_kg", "feeding", "danger_signs",
    "defect_found", "action", "referral_facility", "referral_date",
    "referral_completed_date", "referral_outcome", "next_due_date",
    "call_outcome", "remarks", "created_at", "created_by",
]
NB_IMPORT_FIELDS = [
    "batch_id", "imported_at", "imported_by", "file_name", "rows_total",
    "rows_new", "rows_duplicate", "rows_invalid", "period_start",
    "period_end",
]
NB_SOURCES = (
    "Screened live at delivery point",
    "Screened live in field",
    "Register data (not seen)",
    "Telephonic via health worker",
    "Telephonic direct to family",
)
NB_DEFECTS = (
    "Neural Tube Defect", "Down Syndrome", "Cleft Lip & Palate",
    "Clubfoot", "Developmental Dysplasia of Hip",
    "Congenital Cataract", "Congenital Deafness",
    "Congenital Heart Disease", "Retinopathy of Prematurity",
    "Other congenital defect",
)
NB_FACILITY_TYPES = ("PHC", "CHC", "SDH", "Private", "Home", "Other")
NB_DANGER_SIGNS = (
    "Not feeding", "Convulsions", "Fast breathing / chest indrawing",
    "Fever", "Hypothermia (cold body)", "Jaundice",
    "Umbilical infection", "Lethargy / unconscious",
)
NB_HBNC_SCHEDULE_DAYS = (1, 3, 7, 14, 21, 28, 42)
NB_TEAMS = ("1240309", "1240315")


def _nb_clean(value):
    text = str(value or "").strip()
    return "" if text.lower() in ("nan", "none", "nat", "<na>") else text


def _nb_can(user, action):
    """Module 5 access, enforced in code. Super Admin all; MO own
    team entry/due/telephonic; ANM own-team entry/due/telephonic
    only; reports/import/setup/line-list/legacy Super Admin only;
    THO/Pharmacist/CMTC/Viewer none."""
    preset = str((user or {}).get("preset", "")).strip()
    action = str(action or "").strip().lower()
    if preset == "Super Admin":
        return action in ("view", "entry", "due", "telephonic",
                          "import", "setup", "line_list", "reports",
                          "legacy_download")
    if preset in ("MO", "ANM"):
        return action in ("view", "entry", "due", "telephonic")
    return False


def _nb_allowed_teams(user, choice=""):
    preset = str((user or {}).get("preset", "")).strip()
    if preset in ("Super Admin", "THO"):
        chosen = _m2_team_id(choice)
        return (chosen,) if chosen else NB_TEAMS
    team = _m2_team_id((user or {}).get("team", ""))
    return (team,) if team else ()


def _nb_sector(facility_type):
    ft = _nb_clean(facility_type)
    if ft == "Private":
        return "Private"
    if ft == "Home":
        return "Home"
    return "Government"


def _nb_risk(rec):
    """High-risk newborn flag + reasons (infant-death prevention)."""
    reasons = []
    try:
        weight = float(rec.get("birth_weight_kg") or 0)
    except (TypeError, ValueError):
        weight = 0
    if 0 < weight < 1.5:
        reasons.append("VLBW <1500g")
    elif 0 < weight < 2.5:
        reasons.append("LBW <2500g")
    if _nb_clean(rec.get("preterm")).lower() in ("yes", "true", "1"):
        reasons.append("Preterm")
    defect = _nb_clean(rec.get("primary_defect"))
    if defect and defect.lower() != "none":
        reasons.append("Birth defect")
    if _nb_clean(rec.get("facility_type")) == "Home":
        reasons.append("Home delivery")
    return ("Yes" if reasons else "No"), "; ".join(reasons)


def _nb_records(frame_or_records):
    if frame_or_records is None:
        return []
    if hasattr(frame_or_records, "to_dict"):
        if getattr(frame_or_records, "empty", True):
            return []
        rows = frame_or_records.to_dict("records")
    else:
        rows = list(frame_or_records or [])
    return [{str(k).strip().lower(): _nb_clean(v)
             for k, v in dict(r).items()} for r in rows]


def _nb_dedupe_key(rec):
    techo = _nb_clean(rec.get("techo_id"))
    if techo:
        return "techo:" + techo.lower()
    mcts = _nb_clean(rec.get("mcts_id"))
    if mcts:
        return "mcts:" + mcts.lower()
    dob = _rep_parse_date(rec.get("dob"))
    name = _sr_norm_text(rec.get("child_name") or rec.get("mother_name"))
    village = _sr_norm_text(rec.get("village"))
    if name and dob:
        return "name:{}|{}|{}".format(name, dob.isoformat(), village)
    return ""


def _nb_find_duplicate(registry, candidate):
    key = _nb_dedupe_key(candidate)
    if not key:
        return None
    for rec in registry or []:
        if _nb_dedupe_key(rec) == key:
            return rec
    return None


def _nb_next_due(rec, contacts, today=None):
    """Next HBNC due date from schedule day 1/3/7/14/21/28/42.
    A contact on/after a scheduled day covers that slot. Death /
    migrated / lost closes follow-up. Returns (due_date, label)."""
    today = today or datetime.date.today()
    status = _nb_clean(rec.get("status")).lower()
    if status in ("death", "migrated", "lost to follow-up"):
        return None, "Closed"
    dob = _rep_parse_date(rec.get("dob"))
    if not dob:
        return None, "DOB missing"
    contact_dates = sorted(
        d for d in (_rep_parse_date(c.get("contact_date"))
                    for c in contacts or []) if d)
    for day in NB_HBNC_SCHEDULE_DAYS:
        due = dob + datetime.timedelta(days=day)
        if any(cd >= due - datetime.timedelta(days=1)
               for cd in contact_dates):
            continue
        if due < today:
            return due, "Overdue {}d".format((today - due).days)
        if due == today:
            return due, "Due today"
        return due, "Due in {}d".format((due - today).days)
    return None, "HBNC complete (42d)"


def _nb_visible_registry(registry, user, teams):
    """Team-correct visibility. Staff see ONLY their own team
    (blank-team/unassigned rows are Super Admin's to assign, not
    dumped on every ANM). Super Admin sees chosen team(s) plus
    unassigned so nothing is hidden from him."""
    preset = str((user or {}).get("preset", "")).strip()
    out = []
    for rec in registry or []:
        team = _m2_team_id(rec.get("team", ""))
        if team and team in teams:
            out.append(rec)
        elif not team and preset == "Super Admin":
            out.append(rec)
    return out


def _nb_telephonic_pending(rec, contacts):
    """Pending = alive, no completed telephonic call and no live
    field/delivery-point contact yet. Imported live-birth rows
    (no contacts at all) are pending by definition."""
    if _nb_clean(rec.get("status")).lower() in (
            "death", "migrated", "lost to follow-up"):
        return False
    for c in contacts or []:
        if _nb_clean(c.get("call_outcome")) == "Completed":
            return False
        if _nb_clean(c.get("source")) in (
                "Screened live in field",
                "Screened live at delivery point"):
            return False
    return True


def _nb_due_rows(registry, contacts, today=None, actionable_only=True):
    """Due rows sorted referral/high-risk/overdue first. Actionable
    = overdue, due today, due within 3 days, high-risk or referral
    pending -- the ANM's working list, not the whole registry."""
    today = today or datetime.date.today()
    grouped = _nb_contacts_by_registry(contacts)
    rows = []
    for rec in registry or []:
        child = grouped.get(_nb_clean(rec.get("registry_id")), [])
        due, label = _nb_next_due(rec, child, today)
        referral = any(
            _nb_clean(c.get("referral_facility")) and not
            _nb_clean(c.get("referral_completed_date"))
            for c in child)
        high = _nb_clean(rec.get("high_risk")) == "Yes"
        # Overdue older than 45 days = legacy/missed backlog, kept
        # in "All newborns" so it cannot flood the daily list;
        # high-risk/referral always actionable whatever the age.
        actionable = bool(
            referral or high or
            (due is not None and
             today - datetime.timedelta(days=45) <= due
             <= today + datetime.timedelta(days=3)))
        if actionable_only and not actionable:
            continue
        rows.append({
            "rec": rec, "due": due, "label": label,
            "referral_pending": referral, "high_risk": high,
            "actionable": actionable,
            "_sort": (0 if referral else 1, 0 if high else 1,
                      str(due or "9999-12-31")),
        })
    rows.sort(key=lambda r: r["_sort"])
    for r in rows:
        r.pop("_sort", None)
    return rows


def _nb_search_registry(registry, query="", limit=20):
    """Search mother/child/village/Techo/contact; newest DOB first.
    Empty query returns the most recent `limit` (never the whole
    registry in a dropdown)."""
    q = _sr_norm_text(query)
    hits = []
    for rec in registry or []:
        if q:
            hay = _sr_norm_text(" ".join(str(rec.get(k, "")) for k in (
                "child_name", "mother_name", "village", "techo_id",
                "mcts_id", "contact_number", "registry_id")))
            if q not in hay:
                continue
        hits.append(rec)
    hits.sort(key=lambda r: str(r.get("dob", "")), reverse=True)
    return hits[:max(1, int(limit or 20))]


def _nb_team_counts(records):
    counts = {"1240309": 0, "1240315": 0, "Unassigned": 0}
    for rec in records or []:
        team = _m2_team_id(rec.get("team", ""))
        counts[team or "Unassigned"] += 1
    return counts


def _nb_child_label(rec):
    name = (_nb_clean(rec.get("child_name")) or
            "B/o " + _nb_clean(rec.get("mother_name")))
    return "{} · {} · DOB {}".format(
        name, _nb_clean(rec.get("village")) or "-",
        _nb_clean(rec.get("dob")) or "-")



def _nb_village_geo(mapping_records, village):
    """Village -> (sub_centre, phc, team) from facility_mapping.
    Majority value wins; blank when village unmapped."""
    target = _sr_norm_text(village)
    votes = {}
    for rec in mapping_records or []:
        if _sr_norm_text(rec.get("village")) != target or not target:
            continue
        key = (_nb_clean(rec.get("sub_centre")),
               _nb_clean(rec.get("phc")),
               _m2_team_id(rec.get("team", "")))
        votes[key] = votes.get(key, 0) + 1
    if not votes:
        return "", "", ""
    return max(votes.items(), key=lambda kv: kv[1])[0]


_NB_IMPORT_ALIASES = {
    "techo_id": ("techo id", "techo_id", "techoid", "techo+ id",
                "unique health id", "unique health id (techo)"),
    "mcts_id": ("mcts id", "mcts_id", "e-mamta id", "emamta id",
                "mcts/e-mamta id"),
    "child_name": ("child name", "child_name", "baby name", "name"),
    "mother_name": ("mother name", "mother_name", "mother"),
    "father_name": ("father name", "father_name", "father"),
    "contact_number": ("contact number", "contact", "mobile",
                       "phone", "mobile number"),
    "dob": ("dob", "date of birth", "birth date", "delivery date"),
    "gender": ("gender", "sex"),
    "village": ("village", "village name"),
    "location": ("location",),
    "delivery_point": ("delivery point", "facility", "hospital",
                       "place of delivery"),
    "facility_type": ("facility type", "facility_type"),
    "delivery_type": ("delivery type", "type of delivery"),
    "live_birth": ("live birth", "live_birth", "birth outcome"),
    "birth_weight_kg": ("birth weight", "birth weight (kg)", "weight"),
    "team": ("team", "team id"),
    "primary_defect": ("defect", "birth defect", "disease/defect",
                       "primary defect"),
}


def _nb_extract_import_rows(frame):
    """TECHO Member Details exports carry title rows above the real
    header (Date/Location/From-To, blank, then S.N./Name/Unique
    Health ID/Gender/Date of Birth/Location). Reading row 1 as the
    header makes every DOB 'invalid'. Scan the first 10 rows for a
    header containing a DOB column and a name column; fall back to
    row 1 for plain CSVs. Frame must be read with header=None."""
    if frame is None or getattr(frame, "empty", True):
        return []
    rows = frame.fillna("").astype(str).values.tolist()
    header_idx = 0
    for idx, row in enumerate(rows[:10]):
        cells = [_nb_clean(c).lower() for c in row]
        if any(c in ("date of birth", "dob", "birth date")
               for c in cells) and any(
                   "name" in c for c in cells):
            header_idx = idx
            break
    headers = [_nb_clean(c) or "col{}".format(i)
               for i, c in enumerate(rows[header_idx])]
    out = []
    for row in rows[header_idx + 1:]:
        if not any(_nb_clean(c) for c in row):
            continue
        out.append({headers[i]: row[i] if i < len(row) else ""
                    for i in range(len(headers))})
    return out


def _nb_location_parts(location):
    """TECHO hierarchy: State > Region > District > Taluka > PHC >
    Sub-centre > Village > Area. Returns (village, sub, phc)."""
    parts = [_nb_clean(x) for x in str(location or "").split(">")
             if _nb_clean(x)]
    if len(parts) >= 8:
        return parts[-2], parts[-3], parts[-4]
    if len(parts) == 7:
        return parts[-1], parts[-2], parts[-3]
    if parts:
        return parts[-1], "", ""
    return "", "", ""


def _nb_defect_map(text):
    """Legacy free-text disease/defect -> Atal Sneh category."""
    t = _nb_clean(text).lower()
    if not t or t in ("none", "nil", "normal", "no", "-"):
        return "None", ""
    rules = (
        ("neural tube", "Neural Tube Defect"),
        ("spina", "Neural Tube Defect"),
        ("down", "Down Syndrome"),
        ("cleft", "Cleft Lip & Palate"),
        ("club", "Clubfoot"), ("ctev", "Clubfoot"),
        ("hip", "Developmental Dysplasia of Hip"),
        ("ddh", "Developmental Dysplasia of Hip"),
        ("cataract", "Congenital Cataract"),
        ("deaf", "Congenital Deafness"),
        ("hearing", "Congenital Deafness"),
        ("heart", "Congenital Heart Disease"),
        ("chd", "Congenital Heart Disease"),
        ("rop", "Retinopathy of Prematurity"),
        ("retinopathy", "Retinopathy of Prematurity"),
    )
    for key, label in rules:
        if key in t:
            return label, _nb_clean(text)
    return "Other congenital defect", _nb_clean(text)


def _nb_legacy_id(prefix, key):
    import hashlib as _hashlib
    return "{}-{}".format(prefix, _hashlib.sha1(
        str(key).encode("utf-8")).hexdigest()[:10].upper())


def _nb_legacy_migration_preview(physical, telephonic, registry,
                                 contacts, mapping_records=()):
    """Merge legacy physical + telephonic rows into registry +
    contacts, deduped against each other and the existing
    registry. Pure preview: returns (new_registry, new_contacts,
    stats). Deterministic IDs make a rerun idempotent. Legacy
    physical live-vs-register was never recorded, so the contact
    remarks say so; telephonic completed rows become telephonic
    contacts, pending rows become queue-only registry entries."""
    stats = {"physical_rows": len(physical or []),
             "telephonic_rows": len(telephonic or []),
             "new_registry": 0, "merged_duplicates": 0,
             "already_in_registry": 0, "physical_contacts": 0,
             "telephonic_contacts": 0, "pending_queue": 0,
             "invalid": 0, "unassigned_team": 0, "with_defect": 0}
    existing = {}
    for rec in registry or []:
        key = _nb_dedupe_key(rec)
        if key:
            existing[key] = rec
    contact_keys = {
        (_nb_clean(c.get("registry_id")), _nb_clean(c.get("source")),
         _nb_clean(c.get("contact_date")))
        for c in contacts or []}
    planned = {}
    new_registry, new_contacts = [], []

    def _get(raw, *names):
        lowered = {_nb_clean(k).lower(): _nb_clean(v)
                   for k, v in dict(raw).items()}
        for name in names:
            if lowered.get(name):
                return lowered[name]
        return ""

    def _base_rec(raw, kind):
        child = _get(raw, "child name", "child's name", "baby name",
                     "name")
        mother = _get(raw, "mother name", "mother", "parent name",
                      "parent's name", "parent")
        if child.lower().startswith("b/o"):
            mother = mother or _nb_clean(child[3:])
            child = ""
        village = _get(raw, "village", "village name")
        sub = phc = ""
        location = _get(raw, "location")
        if location and ">" in location:
            lv, ls, lp = _nb_location_parts(location)
            village = village or lv
            sub, phc = ls, lp
        dob = _rep_parse_date(_get(
            raw, "dob", "date of birth", "birth date"))
        point = _get(raw, "delivery point", "facility", "hospital",
                     "place of delivery")
        ftype = _get(raw, "facility type")
        if not ftype:
            low = point.lower()
            ftype = ("SDH" if "sdh" in low or "sub district" in low
                     else "CHC" if "chc" in low
                     else "PHC" if "chc/phc" in low or "phc" in low
                     else "Home" if "home" in low
                     else "Private" if point else "Other")
        defect, other = _nb_defect_map(_get(
            raw, "disease/defect", "disease / defect identified?",
            "disease", "defect", "birth defect"))
        rec = {
            "techo_id": _get(raw, "techo id", "unique health id"),
            "mcts_id": _get(raw, "mcts id", "e-mamta id"),
            "child_name": child, "mother_name": mother,
            "father_name": _get(raw, "father name", "father"),
            "contact_number": _get(raw, "contact number", "contact",
                                   "mobile", "mobile number"),
            "dob": dob.isoformat() if dob else "",
            "gender": {"male": "Male", "female": "Female"}.get(
                _rep_gender(_get(raw, "gender", "sex")),
                _get(raw, "gender", "sex") or "Unknown"),
            "village": village, "sub_centre": sub, "phc": phc,
            "delivery_point": point, "facility_type": ftype,
            "sector": _nb_sector(ftype),
            "delivery_type": _get(raw, "delivery type"),
            "live_birth": "Live birth",
            "birth_weight_kg": _get(raw, "birth weight (kg)",
                                    "birth weight", "weight"),
            "primary_defect": defect, "other_defect": other,
            "status": "Alive", "import_batch": "LEGACY-MIGRATION",
        }
        gsub, gphc, gteam = _nb_village_geo(mapping_records, village)
        rec["sub_centre"] = rec["sub_centre"] or gsub
        rec["phc"] = rec["phc"] or gphc
        rec["team"] = gteam
        rec["high_risk"], rec["risk_reasons"] = _nb_risk(rec)
        return rec

    def _ensure(raw, kind):
        rec = _base_rec(raw, kind)
        if not rec["dob"] or not (rec["child_name"]
                                  or rec["mother_name"]):
            stats["invalid"] += 1
            return None
        key = _nb_dedupe_key(rec)
        if not key:
            stats["invalid"] += 1
            return None
        if key in existing:
            stats["already_in_registry"] += 1
            return existing[key]
        if key in planned:
            stats["merged_duplicates"] += 1
            base = planned[key]
            for field, value in rec.items():
                if value and not _nb_clean(base.get(field)):
                    base[field] = value
            base["high_risk"], base["risk_reasons"] = _nb_risk(base)
            return base
        rec["registry_id"] = _nb_legacy_id("NB", "legacy|" + key)
        planned[key] = rec
        new_registry.append(rec)
        return rec

    def _add_contact(rec, contact):
        ckey = (_nb_clean(rec.get("registry_id")),
                contact["source"], contact["contact_date"])
        if ckey in contact_keys:
            return False
        contact_keys.add(ckey)
        contact["contact_id"] = _nb_legacy_id(
            "NBC", "|".join(ckey))
        contact["registry_id"] = rec.get("registry_id", "")
        contact["techo_id"] = rec.get("techo_id", "")
        contact["team"] = rec.get("team", "")
        new_contacts.append(contact)
        return True

    for raw in physical or []:
        rec = _ensure(raw, "physical")
        if rec is None:
            continue
        visit = _rep_parse_date(_get(
            raw, "visit date", "date of visit", "date")) or \
            _rep_parse_date(rec.get("dob"))
        source = ("Screened live in field"
                  if _nb_clean(rec.get("facility_type")) == "Home"
                  else "Screened live at delivery point")
        if _add_contact(rec, {
                "contact_date": visit.isoformat() if visit else "",
                "source": source, "staff": "Legacy physical",
                "defect_found": rec.get("primary_defect", ""),
                "remarks": "Legacy physical record; live vs "
                           "register not recorded. " + _get(
                               raw, "observations",
                               "clinical observations"),
                "created_by": "legacy-migration"}):
            stats["physical_contacts"] += 1
    for raw in telephonic or []:
        rec = _ensure(raw, "telephonic")
        if rec is None:
            continue
        status = _get(raw, "call status", "call outcome").lower()
        if "complet" in status:
            when = _rep_parse_date(_get(raw, "last update")) or \
                _rep_parse_date(rec.get("dob"))
            if _add_contact(rec, {
                    "contact_date": when.isoformat() if when else "",
                    "source": "Telephonic via health worker",
                    "staff": "Legacy telephonic",
                    "call_outcome": "Completed",
                    "remarks": "Legacy telephonic; call date from "
                               "Last Update (bulk-stamped, "
                               "approximate). " + _get(
                                   raw, "staff remarks", "remarks"),
                    "created_by": "legacy-migration"}):
                stats["telephonic_contacts"] += 1
        else:
            stats["pending_queue"] += 1
    stats["new_registry"] = len(new_registry)
    stats["unassigned_team"] = sum(
        1 for r in new_registry if not _m2_team_id(r.get("team", "")))
    stats["with_defect"] = sum(
        1 for r in new_registry
        if _nb_clean(r.get("primary_defect")) not in ("", "None"))
    return new_registry, new_contacts, stats



def _nb_import_preview(rows, registry, mapping_records=(), team_override=""):
    """Classify live-birth import rows: new / duplicate / invalid.
    Pure: returns (prepared_new, duplicates, invalid) with reasons.
    Dedupe by Techo ID, then MCTS, then name+DOB+village, against
    the registry and within the file itself."""
    prepared, duplicates, invalid = [], [], []
    seen = {_nb_dedupe_key(r) for r in registry or []}
    seen.discard("")
    for raw in rows or []:
        rec = {}
        lowered = {_nb_clean(k).lower(): _nb_clean(v)
                   for k, v in dict(raw).items()}
        for field, aliases in _NB_IMPORT_ALIASES.items():
            for alias in aliases:
                if lowered.get(alias):
                    rec[field] = lowered[alias]
                    break
        if _nb_clean(rec.get("child_name")).lower().startswith("b/o"):
            rec["mother_name"] = rec.get("mother_name") or _nb_clean(
                rec["child_name"][3:])
            rec["child_name"] = ""
        rec.setdefault("mother_name", "")
        if rec.get("location") and ">" in rec["location"]:
            _lv, _ls, _lp = _nb_location_parts(rec["location"])
            rec["village"] = rec.get("village") or _lv
            rec.setdefault("sub_centre", _ls)
            rec.setdefault("phc", _lp)
        dob = _rep_parse_date(rec.get("dob"))
        if not dob:
            invalid.append((rec, "DOB missing/unparseable"))
            continue
        if not (rec.get("child_name") or rec.get("mother_name")):
            invalid.append((rec, "Child/mother name missing"))
            continue
        rec["dob"] = dob.isoformat()
        gender = _rep_gender(rec.get("gender"))
        rec["gender"] = {"male": "Male", "female": "Female"}.get(
            gender, _nb_clean(rec.get("gender")) or "Unknown")
        if not rec.get("facility_type"):
            point = _nb_clean(rec.get("delivery_point")).lower()
            rec["facility_type"] = (
                "SDH" if "sdh" in point or "sub district" in point
                else "CHC" if "chc" in point
                else "PHC" if "phc" in point
                else "Home" if "home" in point
                else "Private" if point else "Other")
        rec["sector"] = _nb_sector(rec["facility_type"])
        if not rec.get("live_birth"):
            rec["live_birth"] = "Live birth"
        sub, phc, team = _nb_village_geo(mapping_records,
                                         rec.get("village"))
        rec["sub_centre"] = rec.get("sub_centre") or sub
        rec["phc"] = rec.get("phc") or phc
        if _m2_team_id(team_override):
            rec["team"] = _m2_team_id(team_override)
        elif not _m2_team_id(rec.get("team", "")):
            rec["team"] = team
        else:
            rec["team"] = _m2_team_id(rec["team"])
        rec["high_risk"], rec["risk_reasons"] = _nb_risk(rec)
        rec["status"] = rec.get("status") or "Alive"
        key = _nb_dedupe_key(rec)
        if key and key in seen:
            duplicates.append((rec, "Already in registry/file"))
            continue
        if key:
            seen.add(key)
        prepared.append(rec)
    return prepared, duplicates, invalid


def _nb_contacts_by_registry(contacts):
    grouped = {}
    for contact in contacts or []:
        grouped.setdefault(_nb_clean(contact.get("registry_id")),
                           []).append(contact)
    return grouped


def _nb_duplicate_registry_rows(registry, contacts):
    """Sheet rows (1-based, header = row 1) that are safe duplicate
    copies to remove: same dedupe key (Techo, then MCTS, then
    name+DOB+village) as a kept row, and NO contacts of their own.
    Keeper = row with contacts, else earliest created_at/row.
    Contacted duplicates are never auto-removed. Returns
    (rows_to_remove, stats)."""
    contacted = {_nb_clean(c.get("registry_id"))
                 for c in contacts or []}
    contacted.discard("")
    groups = {}
    for idx, rec in enumerate(registry or []):
        key = _nb_dedupe_key(rec)
        if key:
            groups.setdefault(key, []).append((idx, rec))
    remove, skipped_contacted, dup_groups = [], 0, 0
    for members in groups.values():
        if len(members) < 2:
            continue
        dup_groups += 1
        keeper = min(members, key=lambda m: (
            0 if _nb_clean(m[1].get("registry_id")) in contacted
            else 1,
            _nb_clean(m[1].get("created_at")) or "9999",
            m[0]))
        for idx, rec in members:
            if idx == keeper[0]:
                continue
            if _nb_clean(rec.get("registry_id")) in contacted:
                skipped_contacted += 1
            else:
                remove.append(idx + 2)
    return sorted(remove), {
        "duplicate_groups": dup_groups,
        "removable_rows": len(remove),
        "skipped_contacted": skipped_contacted,
    }


def _nb_unassigned_import_rows(registry):
    """Sheet rows of imported (IMP- batch) babies with no team.
    Legacy unassigned rows are deliberately excluded: bulk-assigning
    the legacy year to one team would be wrong."""
    return [idx + 2 for idx, rec in enumerate(registry or [])
            if not _m2_team_id(rec.get("team", ""))
            and _nb_clean(rec.get("import_batch")).startswith("IMP-")]


def _nb_atal_aggregate(registry, contacts, start, end):
    """Atal Sneh fortnight aggregate by birth date in [start, end].
    Screened headline = live delivery-point + register (split in
    bridge); telephonic shown beside, never hidden. Home/other
    deliveries cannot enter U-AB, so they are bridge-only."""
    grouped = _nb_contacts_by_registry(contacts)
    sectors = {}
    for sector in ("Private", "Government"):
        sectors[sector] = {
            "deliveries": 0, "live_births": 0, "screened": 0,
            "screened_live": 0, "screened_register": 0,
            "telephonic_only": 0, "missed": 0, "referred": 0,
            "defects": {d: 0 for d in NB_DEFECTS},
        }
    facility_gender = {(ft, g): 0 for ft in
                       ("PHC", "CHC", "SDH", "Private")
                       for g in ("Male", "Female")}
    bridge = {"home_other": 0, "unknown_gender": 0, "stillbirths": 0,
              "deaths": 0}
    for rec in registry or []:
        dob = _rep_parse_date(rec.get("dob"))
        if not dob or not (start <= dob <= end):
            continue
        sector = _nb_clean(rec.get("sector")) or _nb_sector(
            rec.get("facility_type"))
        if sector not in sectors:
            bridge["home_other"] += 1
            continue
        bucket = sectors[sector]
        bucket["deliveries"] += 1
        ft = _nb_clean(rec.get("facility_type"))
        gender = _nb_clean(rec.get("gender")).title()
        if (ft, gender) in facility_gender:
            facility_gender[(ft, gender)] += 1
        elif gender not in ("Male", "Female"):
            bridge["unknown_gender"] += 1
        if _nb_clean(rec.get("live_birth")).lower().startswith("still"):
            bridge["stillbirths"] += 1
            continue
        bucket["live_births"] += 1
        if _nb_clean(rec.get("status")).lower() == "death":
            bridge["deaths"] += 1
        defect = _nb_clean(rec.get("primary_defect"))
        if defect in bucket["defects"]:
            bucket["defects"][defect] += 1
        child_contacts = grouped.get(
            _nb_clean(rec.get("registry_id")), [])
        sources = {_nb_clean(c.get("source")) for c in child_contacts}
        live = "Screened live at delivery point" in sources
        register = "Register data (not seen)" in sources
        telephonic = bool(sources & {
            "Telephonic via health worker",
            "Telephonic direct to family"})
        if live:
            bucket["screened_live"] += 1
        if register and not live:
            bucket["screened_register"] += 1
        if live or register:
            bucket["screened"] += 1
        elif telephonic:
            bucket["telephonic_only"] += 1
        else:
            bucket["missed"] += 1
        referred = bool(_nb_clean(rec.get("referral_facility"))) or any(
            _nb_clean(c.get("referral_facility"))
            or _nb_clean(c.get("action")).lower() == "referred"
            for c in child_contacts)
        if referred and defect in bucket["defects"]:
            bucket["referred"] += 1
    return {"sectors": sectors, "facility_gender": facility_gender,
            "bridge": bridge, "start": start, "end": end}


def _nb_atal_cells(aggregate):
    """Exact Atal Sneh input cells (Visavadar rows 26 private /
    27 government, U26:AB26 facility x gender)."""
    cells = {}
    fg = aggregate["facility_gender"]
    order = [("PHC", "Male"), ("PHC", "Female"), ("CHC", "Male"),
             ("CHC", "Female"), ("SDH", "Male"), ("SDH", "Female"),
             ("Private", "Male"), ("Private", "Female")]
    for idx, key in enumerate(order):
        col = chr(ord("U") + idx) if idx < 6 else ("AA" if idx == 6
                                                   else "AB")
        cells["{}26".format(col)] = fg.get(key, 0)
    for sector, row in (("Private", 26), ("Government", 27)):
        bucket = aggregate["sectors"][sector]
        cells["E{}".format(row)] = bucket["live_births"]
        cells["F{}".format(row)] = bucket["screened"]
        for idx, defect in enumerate(NB_DEFECTS):
            cells["{}{}".format(chr(ord("H") + idx), row)] = \
                bucket["defects"].get(defect, 0)
        cells["R{}".format(row)] = bucket["referred"]
    return cells


def _nb_atal_sheet_name(start, end):
    months = ("JAN", "FEB", "MAR", "APRIL", "MAY", "JUN", "JULY",
              "AUG", "SEP", "OCT", "NOV", "DEC")
    label = months[start.month - 1]
    half = "01 to 15" if start.day <= 15 else "16 to 31"
    return half, label


def _nb_write_atal_workbook(template_bytes, aggregate):
    """Write only Visavadar fortnight input cells into a copy of
    the district workbook; formulas/month/cumulative untouched.
    Repairs the E28 double-count and stale period header on the
    written sheet. Returns (bytes, sheet_name)."""
    import io as _io
    from openpyxl import load_workbook as _load_wb
    wb = _load_wb(_io.BytesIO(template_bytes))
    start, end = aggregate["start"], aggregate["end"]
    half, label = _nb_atal_sheet_name(start, end)
    candidates = [n for n in wb.sheetnames
                  if half in n and label in n.upper()]
    if not candidates:
        raise ValueError(
            "Fortnight sheet for {} {} not found in workbook "
            "(sheets: {})".format(half, label, ", ".join(wb.sheetnames)))
    ws = wb[candidates[0]]
    for cell, value in _nb_atal_cells(aggregate).items():
        ws[cell] = int(value)
    ws["E28"] = "=E26+E27"
    ws["M1"] = "{} to {}".format(start.strftime("%d/%m/%Y"),
                                 end.strftime("%d/%m/%Y"))
    fy_start = start.year if start.month >= 4 else start.year - 1
    ws["O2"] = "વર્ષ : {}-{}".format(fy_start, str(fy_start + 1)[-2:])
    try:
        wb.calculation.fullCalcOnLoad = True
    except Exception:
        pass
    out = _io.BytesIO()
    wb.save(out)
    return out.getvalue(), candidates[0]


def _nb_form12_preview(registry, contacts, year, month):
    """Module 12 Form I/II draft from registry, by contact/birth
    month. Keys match REP_MANUAL_FIELDS so Module 12 can adopt
    them as prefill with manual override. Form I = births at
    delivery points (live+register split in bridge); Form II =
    unique children with field/telephonic HBNC contact in month."""
    grouped = _nb_contacts_by_registry(contacts)
    values = {key: 0 for key, _label in REP_MANUAL_FIELDS
              if key.startswith(("form1_", "form2_"))}
    bridge = {"form1_live": 0, "form1_register": 0,
              "form1_missed": 0, "form2_telephonic": 0,
              "form2_field": 0, "unassigned_team": 0}
    for rec in registry or []:
        team = _m2_team_id(rec.get("team", ""))
        gender = _rep_gender(rec.get("gender"))
        dob = _rep_parse_date(rec.get("dob"))
        child_contacts = grouped.get(
            _nb_clean(rec.get("registry_id")), [])
        if dob and dob.year == year and dob.month == month and \
                _nb_clean(rec.get("facility_type")) != "Home":
            if not team:
                bridge["unassigned_team"] += 1
            elif gender:
                values["form1_deliveries_{}_{}".format(
                    team, gender)] += 1
            defect = _nb_clean(rec.get("primary_defect"))
            if team and defect and defect.lower() != "none":
                values["form1_identified_{}".format(team)] += 1
            sources = {_nb_clean(c.get("source"))
                       for c in child_contacts}
            if "Screened live at delivery point" in sources:
                bridge["form1_live"] += 1
            elif "Register data (not seen)" in sources:
                bridge["form1_register"] += 1
            else:
                bridge["form1_missed"] += 1
        month_contacts = [
            c for c in child_contacts
            if (lambda d: d and d.year == year and d.month == month)(
                _rep_parse_date(c.get("contact_date")))]
        hbnc = [c for c in month_contacts if _nb_clean(
            c.get("source")) in (
                "Screened live in field",
                "Telephonic via health worker",
                "Telephonic direct to family")]
        if hbnc:
            if not team:
                bridge["unassigned_team"] += 1
            elif gender:
                values["form2_deliveries_{}_{}".format(
                    team, gender)] += 1
            defect = _nb_clean(rec.get("primary_defect"))
            if team and defect and defect.lower() != "none":
                values["form2_identified_{}".format(team)] += 1
            if any("Telephonic" in _nb_clean(c.get("source"))
                   for c in hbnc):
                bridge["form2_telephonic"] += 1
            if any(_nb_clean(c.get("source")) ==
                   "Screened live in field" for c in hbnc):
                bridge["form2_field"] += 1
    return values, bridge


def _nb_ensure_tabs():
    """Create registry/contacts/import tabs if missing. Admin
    setup button only, never automatic."""
    created = []
    sheet = get_spreadsheet()
    titles = [ws.title for ws in sheet.worksheets()]
    for tab, fields, rows in (
            (NB_REGISTRY_TAB, NB_REGISTRY_FIELDS, 5000),
            (NB_CONTACTS_TAB, NB_CONTACT_FIELDS, 10000),
            (NB_IMPORT_TAB, NB_IMPORT_FIELDS, 500)):
        if tab not in titles:
            ws = sheet.add_worksheet(title=tab, rows=rows,
                                     cols=len(fields))
            created.append(tab)
        else:
            ws = sheet.worksheet(tab)
        header = ws.row_values(1)
        if [str(h).strip() for h in header] != list(fields):
            if any(str(h).strip() for h in header):
                raise RuntimeError(
                    "{} exists with different headers; not "
                    "overwritten".format(tab))
            ws.update(range_name="A1", values=[fields],
                      value_input_option="RAW")
            if tab not in created:
                created.append(tab + " (header repaired)")
        # Read-back verification: setup must never look like a no-op.
        verified = [str(h).strip() for h in ws.row_values(1)]
        if verified != list(fields):
            raise RuntimeError(
                "{} header verification failed".format(tab))
    return created


def _nb_row_values(fields, rec):
    return [_nb_clean(rec.get(field, "")) for field in fields]


# ==========================================
# MODULE 15: CLINICAL FOLLOW-UP & IFA COMMAND CENTRE
# Rebuilt 30 Dec 2026 (Nihar approved defaults): Today's Action
# SAM/MAM queue (blank status = Pending, SAM due 7d / MAM due 14d),
# IFA stock board + 12-week requirement, Gujarati visit report
# (HarfBuzz, shared classifier/condition/pathway engines), Trends.
# ANM own-team action + AW syrup audit; Pharmacist stock owner +
# read-only action; MO own team incl. visit PDF with own sign;
# death / bulk-verify / setup / contact export Super Admin only;
# THO/CMTC/Viewer none. Radio views, per-view lazy loads, no TTL,
# row-identity batched writes, audit counts only (no names/contacts/
# health values). Legacy shared Admin maps to Super Admin until
# legacy login is disabled (same caveat as Modules 12/14/17).
# ==========================================
CLIN_MENU = "15. Clinical Follow-up & IFA Command Centre"
CLIN_CMTC_TAB = "cmtc_referral"
CLIN_IFA_TAB = "ifa_inventory"
CLIN_DUE_DAYS = {"SAM": 7, "MAM": 14}
CLIN_OUTCOMES = ("Counselled", "Admitted", "Recovered", "Discharged",
                 "LAMA/Refused", "Migrated", "Death", "Pending",
                 "Post-discharge Follow-up")
CLIN_RESOLVED = {"recovered", "discharged", "migrated", "death"}
CLIN_CMTC_EXTRA_HEADERS = ["Team", "Due Date", "Last Contact Date",
                           "Outcome Date", "Row ID"]
CLIN_IFA_HEADERS = ["Timestamp", "Level", "Institute Name",
                    "Stock Quantity", "Expiry Date", "Status",
                    "Weeks Left (Projection)", "Team", "PHC",
                    "Sub-Centre", "Audited By", "Batch No"]
CLIN_IFA_EXTRA_HEADERS = CLIN_IFA_HEADERS[6:]
CLIN_BUFFER_WEEKS = 12
# IFA syrup norm assumption (editable in UI): bottles per child per
# month. 100 ml bottle, ~1 ml twice weekly ~= 8-9 ml/month, so one
# bottle covers roughly 10 child-months -> 0.1. Labelled in UI.
CLIN_SYRUP_BOTTLES_PER_CHILD_MONTH = 0.1


def _clin_can(user, action, team=""):
    """Single permission gate for Module 15. Pure + unit-tested.
    Staff actions need their own team when a team is named;
    unassigned-team rows are Super Admin only."""
    preset = str((user or {}).get("preset", "")).strip()
    action = str(action or "").strip().lower()
    team_id = _m2_team_id(team)
    if preset == "Super Admin":
        return action in ("view_action", "outcome", "death",
                          "bulk_close", "setup", "ifa_view",
                          "ifa_audit_aw", "ifa_audit_school",
                          "requirement", "visit_pdf", "trends",
                          "export_contacts")
    own = _m2_team_id((user or {}).get("team", ""))
    if preset not in ("MO", "ANM", "Pharmacist") or not own:
        return False
    if team_id and team_id != own:
        return False
    if action in ("death", "bulk_close", "setup", "export_contacts"):
        return False
    if preset == "MO":
        return action in ("view_action", "outcome", "ifa_view",
                          "ifa_audit_aw", "ifa_audit_school",
                          "requirement", "visit_pdf", "trends")
    if preset == "ANM":
        # Field follow-up + Anganwadi syrup audit only.
        return action in ("view_action", "outcome", "ifa_view",
                          "ifa_audit_aw")
    # Pharmacist: stock owner, action queue read-only.
    return action in ("view_action", "ifa_view", "ifa_audit_aw",
                      "ifa_audit_school", "requirement")


def _clin_allowed_teams(user, selected_team=""):
    """Teams visible in Module 15. Admin: selected or both.
    Staff: own only. Others: none."""
    preset = str((user or {}).get("preset", "")).strip()
    if preset == "Super Admin":
        chosen = _m2_team_id(selected_team)
        return {chosen} if chosen else {"1240315", "1240309"}
    if preset in ("MO", "ANM", "Pharmacist"):
        own = _m2_team_id((user or {}).get("team", ""))
        return {own} if own else set()
    return set()


def _clin_clean(value):
    text = str(value if value is not None else "").strip()
    return "" if text.lower() in ("nan", "none", "nat", "<na>") \
        else text


def _clin_num(value):
    try:
        text = _clin_clean(value).replace(",", "")
        if not text:
            return None
        return float(text)
    except (TypeError, ValueError):
        return None


def _clin_institution_index(mapping_frame):
    """Normalised institution name -> mapping dict. A name mapped
    to two teams keeps team='' (unassigned, never last-wins)."""
    index = {}
    for rec in _fac_parse_mapping(mapping_frame):
        if not rec.get("active", True):
            continue
        key = _sr_norm_text(rec["institution"])
        if not key:
            continue
        if key in index:
            if index[key]["team"] != rec["team"]:
                index[key] = dict(index[key], team="",
                                  conflict=True)
            continue
        index[key] = dict(rec, conflict=False)
    return index


def _clin_col_map(header, aliases, positional):
    headers = [_sr_norm_text(h) for h in list(header or [])]
    out = {}
    for field, names in aliases.items():
        idx = -1
        for name in names:
            if name in headers:
                idx = headers.index(name)
                break
        if idx < 0:
            idx = positional.get(field, -1)
        out[field] = idx
    return out


_CLIN_CMTC_ALIASES = {
    "date": ("date", "referral date", "screening date"),
    "institution": ("institute", "institution", "anganwadi",
                    "awc name", "school"),
    "name": ("child name", "name", "student name"),
    "dob": ("dob", "date of birth"),
    "contact": ("contact", "contact number", "mobile"),
    "height": ("height", "height (cm)"),
    "weight": ("weight", "weight (kg)"),
    "muac": ("muac", "muac (cm)"),
    "nutrition": ("status", "nutrition status", "diagnosis"),
    "referral_status": ("referral status",),
    "current_status": ("current status",),
    "admission_date": ("admission date",),
    "remarks": ("follow up remarks", "follow-up remarks",
                "remarks"),
    "team": ("team",),
    "due_date": ("due date",),
    "last_contact": ("last contact date",),
    "outcome_date": ("outcome date",),
    "row_id": ("row id",),
}
# Positional fallback matches Module 2 / Offline Sync writer:
# [Date, Institute, Child, DOB, Contact, Height, Weight, MUAC,
#  Status, Referral Status, Current Status, Admission, Remarks]
_CLIN_CMTC_POS = {"date": 0, "institution": 1, "name": 2, "dob": 3,
                  "contact": 4, "height": 5, "weight": 6, "muac": 7,
                  "nutrition": 8, "referral_status": 9,
                  "current_status": 10, "admission_date": 11,
                  "remarks": 12, "team": -1, "due_date": -1,
                  "last_contact": -1, "outcome_date": -1,
                  "row_id": -1}


def _clin_status_label(value):
    """Blank Current Status = Pending (316 legacy rows). Display
    only; the Sheet cell is never rewritten by viewing."""
    text = _clin_clean(value)
    if not text:
        return "Pending"
    low = text.lower()
    for label in CLIN_OUTCOMES:
        if low == label.lower():
            return label
    if low in ("lama", "refused", "lama refused"):
        return "LAMA/Refused"
    if low in ("admitted in cmtc", "in cmtc"):
        return "Admitted"
    return text


def _clin_due_date(rec, today=None):
    """Next follow-up due date. Stored Due Date wins; else last
    contact / referral date + SAM 7d / MAM 14d (Admitted +14d
    discharge check). Resolved children have no due date."""
    status = _clin_status_label(rec.get("current_status", ""))
    if status.lower() in CLIN_RESOLVED:
        return None
    stored = rec.get("due_obj")
    if stored:
        return stored
    interval = CLIN_DUE_DAYS.get(
        str(rec.get("nutrition", "")).strip().upper(), 14)
    if status == "Admitted":
        interval = 14
    base = rec.get("last_contact_obj") or rec.get("date_obj")
    if not base:
        return None
    return base + datetime.timedelta(days=interval)


def _clin_parse_cmtc(values, inst_index=None, today=None):
    """cmtc_referral values (header + rows) -> record dicts with
    Sheet row identity, team via Team column else facility
    mapping, due/overdue, duplicate flag. Pure."""
    today = today or datetime.date.today()
    values = [list(r or []) for r in (values or [])]
    if not values:
        return [], []
    header = [_clin_clean(h) for h in values[0]]
    col = _clin_col_map(header, _CLIN_CMTC_ALIASES, _CLIN_CMTC_POS)
    inst_index = inst_index or {}
    records = []
    for pos, row in enumerate(values[1:]):
        if not any(_clin_clean(c) for c in row):
            continue

        def _get(field, row=row):
            idx = col.get(field, -1)
            return _clin_clean(row[idx]) \
                if 0 <= idx < len(row) else ""

        institution = _get("institution")
        mapped = inst_index.get(_sr_norm_text(institution), {})
        team = _m2_team_id(_get("team")) or mapped.get("team", "")
        rec = {
            "row": pos + 2,
            "date": _get("date"),
            "date_obj": _techo_parse_date(_get("date")),
            "institution": institution,
            "category": mapped.get("category", "Anganwadi"),
            "village": mapped.get("village", ""),
            "phc": mapped.get("phc", ""),
            "sub_centre": mapped.get("sub_centre", ""),
            "team": team,
            "name": _get("name"),
            "dob": _get("dob"),
            "dob_obj": _techo_parse_date(_get("dob")),
            "contact": _get("contact"),
            "height": _get("height"), "weight": _get("weight"),
            "muac": _get("muac"),
            "nutrition": _get("nutrition").upper(),
            "referral_status": _get("referral_status"),
            "current_status_raw": _get("current_status"),
            "current_status": _clin_status_label(
                _get("current_status")),
            "admission_date": _get("admission_date"),
            "admission_obj": _techo_parse_date(
                _get("admission_date")),
            "remarks": _get("remarks"),
            "due_obj": _techo_parse_date(_get("due_date")),
            "last_contact_obj": _techo_parse_date(
                _get("last_contact")),
            "outcome_obj": _techo_parse_date(_get("outcome_date")),
            "row_id": _get("row_id"),
        }
        rec["age_months"] = _age_months(rec["dob_obj"], today) \
            if rec["dob_obj"] else None
        rec["due"] = _clin_due_date(rec, today)
        rec["overdue_days"] = (today - rec["due"]).days \
            if rec["due"] else None
        rec["resolved"] = rec["current_status"].lower() \
            in CLIN_RESOLVED
        rec["key"] = _cov_child_key(rec["name"], rec["dob"],
                                     institution)
        records.append(rec)
    counts = {}
    for rec in records:
        counts[rec["key"]] = counts.get(rec["key"], 0) + 1
    for rec in records:
        rec["duplicate"] = counts.get(rec["key"], 0) > 1
    return header, records


def _clin_queue(records, teams, include_unassigned=False):
    """Action queue: unresolved SAM/MAM (other nutrition labels
    kept visible at the end), team-locked, SAM + most overdue
    first. Unassigned-team rows only when asked (Admin)."""
    teams = set(teams or ())
    out = []
    for rec in records or []:
        if rec.get("resolved"):
            continue
        if rec.get("team"):
            if rec["team"] not in teams:
                continue
        elif not include_unassigned:
            continue
        out.append(rec)

    def _sort_key(rec):
        nutrition_rank = {"SAM": 0, "MAM": 1}.get(
            rec.get("nutrition", ""), 2)
        overdue = rec.get("overdue_days")
        return (nutrition_rank,
                -(overdue if overdue is not None else -9999),
                rec.get("due") or datetime.date.max,
                rec.get("institution", ""), rec.get("name", ""))

    return sorted(out, key=_sort_key)


def _clin_action_summary(records, teams, today=None,
                         include_unassigned=False):
    today = today or datetime.date.today()
    queue = _clin_queue(records, teams, include_unassigned)
    visible = [r for r in (records or [])
               if (r.get("team") in set(teams or ()))
               or (include_unassigned and not r.get("team"))]
    return {
        "queue": len(queue),
        "sam": sum(1 for r in queue if r["nutrition"] == "SAM"),
        "mam": sum(1 for r in queue if r["nutrition"] == "MAM"),
        "pending": sum(1 for r in queue
                       if r["current_status"] == "Pending"),
        "blank_pending": sum(
            1 for r in queue
            if not r.get("current_status_raw")),
        "counselled": sum(1 for r in queue
                          if r["current_status"] == "Counselled"),
        "admitted": sum(1 for r in queue
                        if r["current_status"] == "Admitted"),
        "overdue": sum(1 for r in queue
                       if (r.get("overdue_days") or -1) > 0),
        "due_today": sum(1 for r in queue
                         if r.get("overdue_days") == 0),
        "resolved": sum(1 for r in visible if r.get("resolved")),
        "unassigned": sum(1 for r in (records or [])
                          if not r.get("team")
                          and not r.get("resolved")),
        "duplicates": sum(1 for r in queue if r.get("duplicate")),
    }


def _clin_outcome_updates(rec, outcome, outcome_date,
                          remarks="", admission_date=None):
    """Header -> value cells for one outcome save. Next due is
    auto-set (Counselled SAM+7/MAM+14, Admitted/LAMA +14,
    resolved blank). Remarks append, never overwrite history."""
    outcome = _clin_status_label(outcome)
    interval = CLIN_DUE_DAYS.get(
        str(rec.get("nutrition", "")).strip().upper(), 14)
    if outcome == "Counselled":
        due = outcome_date + datetime.timedelta(days=interval)
    elif outcome in ("Admitted", "LAMA/Refused"):
        due = outcome_date + datetime.timedelta(days=14)
    elif outcome == "Post-discharge Follow-up":
        # CMTC discharge follow-up rhythm 7/14/21/28d then
        # monthly x2: each ANM save steps the next weekly due.
        due = outcome_date + datetime.timedelta(days=7)
    elif outcome == "Pending":
        base = rec.get("date_obj") or outcome_date
        due = base + datetime.timedelta(days=interval)
    else:
        due = None
    note = _clin_clean(remarks)
    old = _clin_clean(rec.get("remarks", ""))
    stamped = "[{} {}] {}".format(
        outcome_date.isoformat(), outcome, note).strip()
    merged = (old + " | " + stamped).strip(" |") if old else stamped
    updates = {
        "Current Status": outcome,
        "Follow-up Remarks": merged[:900],
        "Due Date": due.isoformat() if due else "",
        "Last Contact Date": outcome_date.isoformat(),
        "Outcome Date": outcome_date.isoformat()
        if outcome.lower() in CLIN_RESOLVED
        or outcome in ("Admitted", "LAMA/Refused") else
        _clin_clean(rec.get("outcome_obj").isoformat()
                    if rec.get("outcome_obj") else ""),
        "Team": rec.get("team", ""),
    }
    if admission_date:
        updates["Admission Date"] = admission_date.isoformat()
    elif outcome == "Admitted" and not rec.get("admission_obj"):
        updates["Admission Date"] = outcome_date.isoformat()
    return updates


def _clin_bulk_close_preview(records, cutoff, teams,
                             verify_date=None):
    """Admin bulk-verify preview: blank/Pending SAM/MAM referred
    strictly before cutoff were physically checked, counselled
    and referred (Nihar, 30 Dec 2026) but never updated. They
    become Counselled with next due from the verify date --
    outcome is NOT invented. Recent/resolved/undated held."""
    verify_date = verify_date or datetime.date.today()
    teams = set(teams or ())
    close, held = [], {"recent": 0, "resolved_or_outcome": 0,
                       "undated": 0, "out_of_scope": 0}
    for rec in records or []:
        if rec.get("team") and rec["team"] not in teams:
            held["out_of_scope"] += 1
            continue
        if rec.get("resolved") or rec["current_status"] not in (
                "Pending",):
            held["resolved_or_outcome"] += 1
            continue
        if not rec.get("date_obj"):
            held["undated"] += 1
            continue
        if rec["date_obj"] >= cutoff:
            held["recent"] += 1
            continue
        close.append(rec)

    def _count(rows, key_fn):
        out = {}
        for r in rows:
            key = key_fn(r) or "Unassigned"
            out[key] = out.get(key, 0) + 1
        return dict(sorted(out.items(), key=lambda kv: -kv[1]))

    return {
        "close": close, "held": held,
        "by_team": _count(close, lambda r: r.get("team")),
        "by_nutrition": _count(close,
                               lambda r: r.get("nutrition")),
        "by_month": _count(
            close, lambda r: r["date_obj"].strftime("%Y-%m")),
        "verify_date": verify_date, "cutoff": cutoff,
    }


def _clin_bulk_close_updates(rec, verify_date):
    return _clin_outcome_updates(
        rec, "Counselled", verify_date,
        remarks="Bulk verified: checked, counselled and referred "
                "to CMTC; outcome not recorded")


# ---------- IFA stock board + requirement ----------
def _clin_ifa_level(value):
    """Normalise the 5 legacy level-label variants display-side."""
    text = _clin_clean(value).lower()
    if "syrup" in text or "anganwadi" in text:
        return "Anganwadi Syrup"
    if "small" in text or "pink" in text or "junior" in text:
        return "School Small IFA (Pink)"
    if "large" in text or "blue" in text or "senior" in text:
        return "School Large IFA (Blue)"
    return _clin_clean(value) or "Unknown level"


_CLIN_IFA_ALIASES = {
    "timestamp": ("timestamp", "date", "audit date"),
    "level": ("level",),
    "institution": ("institute name", "institution",
                    "institute", "school", "awc name"),
    "stock": ("stock quantity", "stock", "quantity"),
    "expiry": ("expiry date", "expiry"),
    "status": ("status",),
    "weeks": ("weeks left (projection)", "weeks left"),
    "team": ("team",), "phc": ("phc",),
    "sub_centre": ("sub centre", "sub-centre", "sub center"),
    "audited_by": ("audited by",),
    "batch": ("batch no", "batch"),
}
_CLIN_IFA_POS = {"timestamp": 0, "level": 1, "institution": 2,
                 "stock": 3, "expiry": 4, "status": 5, "weeks": 6,
                 "team": -1, "phc": -1, "sub_centre": -1,
                 "audited_by": -1, "batch": -1}


def _clin_parse_ifa(values, inst_index=None):
    """ifa_inventory values -> audit record dicts (all snapshots)."""
    values = [list(r or []) for r in (values or [])]
    if not values:
        return [], []
    header = [_clin_clean(h) for h in values[0]]
    col = _clin_col_map(header, _CLIN_IFA_ALIASES, _CLIN_IFA_POS)
    inst_index = inst_index or {}
    records = []
    for pos, row in enumerate(values[1:]):
        if not any(_clin_clean(c) for c in row):
            continue

        def _get(field, row=row):
            idx = col.get(field, -1)
            return _clin_clean(row[idx]) \
                if 0 <= idx < len(row) else ""

        institution = _get("institution")
        mapped = inst_index.get(_sr_norm_text(institution), {})
        stamp = _get("timestamp")
        stamp_date = _techo_parse_date(stamp)
        weeks_raw = _get("weeks")
        records.append({
            "row": pos + 2, "timestamp": stamp,
            "audit_date": stamp_date,
            "level": _clin_ifa_level(_get("level")),
            "level_raw": _get("level"),
            "institution": institution,
            "category": mapped.get(
                "category",
                "Anganwadi" if "Syrup" in _clin_ifa_level(
                    _get("level")) else "School"),
            "village": mapped.get("village", ""),
            "stock": _clin_num(_get("stock")),
            "expiry": _get("expiry"),
            "expiry_obj": _techo_parse_date(_get("expiry")),
            "status_raw": _get("status"),
            "weeks_stored": _clin_num(
                weeks_raw.replace("Weeks", "").replace(
                    "weeks", "")),
            "team": _m2_team_id(_get("team"))
            or mapped.get("team", ""),
            "phc": _get("phc") or mapped.get("phc", ""),
            "sub_centre": _get("sub_centre")
            or mapped.get("sub_centre", ""),
            "audited_by": _get("audited_by"),
            "batch": _get("batch"),
        })
    return header, records


def _clin_demand_from_frames(aw_frame, school_frame):
    """Roster demand aggregates per normalised institution:
    school Std 1-5 small / 6-12 large (1 tablet/week each),
    Anganwadi children for syrup norm. Counts only."""
    demand = {}

    def _entry(name):
        return demand.setdefault(_sr_norm_text(name), {
            "institution": _clin_clean(name), "small": 0,
            "large": 0, "aw_children": 0})

    if school_frame is not None and not getattr(
            school_frame, "empty", True):
        inst_col = _cov_find_col(school_frame,
                                 ["school", "institution"])
        std_col = _cov_find_col(
            school_frame, ["std", "class", "standard"])
        if inst_col and std_col:
            grouped = school_frame.groupby(
                [inst_col, std_col]).size()
            for (inst, std), count in grouped.items():
                match = _re.search(r"\d+", str(std))
                if not match:
                    continue
                std_no = int(match.group())
                entry = _entry(inst)
                if 1 <= std_no <= 5:
                    entry["small"] += int(count)
                elif 6 <= std_no <= 12:
                    entry["large"] += int(count)
    if aw_frame is not None and not getattr(aw_frame, "empty", True):
        inst_col = _cov_find_col(aw_frame,
                                 ["awc name", "institute",
                                  "institution"])
        if inst_col:
            for inst, count in aw_frame.groupby(
                    inst_col).size().items():
                _entry(inst)["aw_children"] += int(count)
    return demand


def _clin_weekly_demand(level, demand_entry,
                        syrup_norm=CLIN_SYRUP_BOTTLES_PER_CHILD_MONTH):
    entry = demand_entry or {}
    if level == "School Small IFA (Pink)":
        return float(entry.get("small", 0))
    if level == "School Large IFA (Blue)":
        return float(entry.get("large", 0))
    if level == "Anganwadi Syrup":
        # bottles/month -> bottles/week
        return float(entry.get("aw_children", 0)) \
            * float(syrup_norm) / 4.33
    return 0.0


def _clin_ifa_board(records, demand=None, teams=None, today=None,
                    buffer_weeks=CLIN_BUFFER_WEEKS,
                    syrup_norm=CLIN_SYRUP_BOTTLES_PER_CHILD_MONTH,
                    include_unassigned=False):
    """Latest audit per institution+level with computed weeks
    left, expiry/audit-age flags and buffer requirement.
    Expired stock is unusable (requirement counts it as zero);
    history is never invented."""
    today = today or datetime.date.today()
    demand = demand or {}
    teams = set(teams or ())
    latest = {}
    for rec in records or []:
        if rec.get("team"):
            if teams and rec["team"] not in teams:
                continue
        elif not include_unassigned:
            continue
        key = (_sr_norm_text(rec["institution"]), rec["level"])
        current = latest.get(key)
        stamp = (rec.get("audit_date") or datetime.date.min,
                 rec.get("row", 0))
        if current is None or stamp >= (
                current.get("audit_date") or datetime.date.min,
                current.get("row", 0)):
            latest[key] = rec
    board = []
    for rec in latest.values():
        entry = demand.get(_sr_norm_text(rec["institution"]), {})
        weekly = _clin_weekly_demand(rec["level"], entry,
                                     syrup_norm)
        stock = rec.get("stock")
        expired = bool(rec.get("expiry_obj")
                       and rec["expiry_obj"] < today)
        usable = 0.0 if expired or stock is None else float(stock)
        weeks = (usable / weekly) if weekly > 0 else \
            rec.get("weeks_stored")
        if expired:
            status = "Expired stock"
        elif stock is None:
            status = "Stock not recorded"
        elif stock <= 0:
            status = "Stock Out"
        elif weeks is not None and weeks < 4:
            status = "Critical (<4 weeks)"
        elif weeks is not None and weeks < 8:
            status = "Low (<8 weeks)"
        elif weeks is not None:
            status = "Sufficient"
        else:
            status = _clin_clean(rec.get("status_raw")) \
                or "Demand unknown"
        requirement = None
        if weekly > 0:
            requirement = max(
                0, int(-(-(weekly * float(buffer_weeks)
                           - usable) // 1)))
        audit_age = (today - rec["audit_date"]).days \
            if rec.get("audit_date") else None
        board.append(dict(
            rec, weekly_demand=round(weekly, 2),
            usable_stock=usable,
            weeks_left=round(weeks, 1) if weeks is not None
            else None,
            status=status, expired=expired,
            expiry_soon=bool(rec.get("expiry_obj")
                             and today <= rec["expiry_obj"]
                             <= today + datetime.timedelta(
                                 days=90)),
            audit_age_days=audit_age,
            audit_overdue=bool(audit_age is not None
                               and audit_age > 45),
            requirement=requirement,
            demand_children=int(entry.get("small", 0)
                                + entry.get("large", 0)
                                + entry.get("aw_children", 0)),
        ))
    rank = {"Stock Out": 0, "Expired stock": 1,
            "Critical (<4 weeks)": 2, "Low (<8 weeks)": 3}
    board.sort(key=lambda r: (
        rank.get(r["status"], 4),
        r["weeks_left"] if r["weeks_left"] is not None else 999,
        r["institution"], r["level"]))
    return board


def _clin_requirement_rows(board):
    """Indent rows: only combos needing stock for the buffer."""
    rows = []
    for rec in board or []:
        if not rec.get("requirement"):
            continue
        rows.append({
            "PHC": rec.get("phc", ""),
            "Sub-Centre": rec.get("sub_centre", ""),
            "Institution": rec["institution"],
            "Level": rec["level"], "Team": rec.get("team", ""),
            "Stock in Hand (usable)": rec.get("usable_stock", 0),
            "Weeks Left": rec.get("weeks_left"),
            "Status": rec["status"],
            "Requirement (buffer)": rec["requirement"],
            "Expiry": rec.get("expiry", ""),
            "Last Audit": rec["audit_date"].isoformat()
            if rec.get("audit_date") else "",
        })
    rows.sort(key=lambda r: (r["PHC"], r["Institution"],
                             r["Level"]))
    return rows


def _clin_requirement_excel(rows, title, generated_on):
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "IFA Requirement"
    ws.merge_cells("A1:K1")
    ws["A1"] = title
    ws["A1"].font = Font(bold=True, size=13)
    ws.merge_cells("A2:K2")
    ws["A2"] = "Generated {} - requirement = buffer demand " \
               "minus usable (unexpired) stock".format(
                   generated_on.isoformat())
    headers = ["PHC", "Sub-Centre", "Institution", "Level",
               "Team", "Stock in Hand (usable)", "Weeks Left",
               "Status", "Requirement (buffer)", "Expiry",
               "Last Audit"]
    ws.append([])
    ws.append(headers)
    for cell in ws[4]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="D9E2F3")
        cell.alignment = Alignment(wrap_text=True)
    for row in rows or []:
        ws.append([row.get(h, "") for h in headers])
    widths = [18, 18, 34, 24, 10, 14, 11, 20, 16, 12, 12]
    for idx, width in enumerate(widths, start=1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.freeze_panes = "A5"
    ws.auto_filter.ref = "A4:K{}".format(4 + len(rows or []))
    ws.print_title_rows = "1:4"
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------- Visit report pack (shared engines) ----------
def _clin_visit_pack(records, institution, category, visit_date,
                     enrolled=0, village="", std_min="",
                     std_max="", team="", ifa_latest=None):
    """One pack dict for preview + Gujarati PDF (identical
    numbers). Total screened (unique covered children) only --
    no Present vs record-based bifurcation is shown to the
    school/Anganwadi (Nihar, 31 Dec 2026); whatever number was
    screened is the number reported. Hb via classify_anemia,
    conditions via canonical map, referrals via locked pathway (_fac_condition_action:
    mild/moderate anaemia IFA, refractive spectacles, worms
    albendazole -- none referred; SAM CMTC; defect/delay DEIC;
    rest SDH)."""
    rows = [r for r in (records or [])
            if _sr_norm_text(r.get("institution", ""))
            == _sr_norm_text(institution)
            and r.get("date_obj") == visit_date]
    by_child = {}
    source_rank = {M2_SOURCE_PRESENT: 3, M2_SOURCE_UNKNOWN: 2,
                   M2_SOURCE_AWW: 1, M2_SOURCE_SCHOOL: 1}
    for rec in rows:
        source = rec.get("source", M2_SOURCE_UNKNOWN)
        if source in (M2_SOURCE_ABSENT, M2_SOURCE_PREVIOUS):
            continue
        key = _cov_child_key(rec.get("name", ""),
                             rec.get("dob", ""), institution)
        current = by_child.get(key)
        if current is None or source_rank.get(source, 0) \
                >= source_rank.get(current.get("source", ""), 0):
            by_child[key] = rec
    children = list(by_child.values())
    hb = {"screened": 0, "normal": 0, "mild": 0, "moderate": 0,
          "severe": 0, "not_done": 0}
    condition_children = {}
    referral_children = {"DEIC Junagadh": set(), "CMTC": set(),
                         "Sub District Hospital": set()}
    for rec in children:
        key = _cov_child_key(rec.get("name", ""),
                             rec.get("dob", ""), institution)
        age_months = _age_months(rec.get("dob_obj"), visit_date) \
            if rec.get("dob_obj") else None
        anemia = classify_anemia(age_months, rec.get("gender", ""),
                                 rec.get("hb", ""))
        label = anemia["label"]
        if label == "Normal":
            hb["screened"] += 1
            hb["normal"] += 1
        elif label in ("Mild Anemia", "Moderate Anemia",
                       "Severe Anemia"):
            hb["screened"] += 1
            hb[label.split()[0].lower()] += 1
        else:
            hb["not_done"] += 1
        canonicals = _sr_split_diseases(rec.get("disease", ""))
        status = _clin_clean(rec.get("status", "")).upper()
        # Daily-log disease text may carry the SAM/MAM + anaemia
        # labels already; add from status/Hb only if missing.
        if status == "SAM" and not any(
                "Severe Acute Malnutrition" in c
                for c in canonicals):
            canonicals.append(
                "[Deficiency] Severe Acute Malnutrition (SAM)")
        if status == "MAM" and not any(
                "Moderate Acute Malnutrition" in c
                for c in canonicals):
            canonicals.append(
                "[Deficiency] Moderate Acute Malnutrition (MAM)")
        if label in ("Mild Anemia", "Moderate Anemia",
                     "Severe Anemia") and not any(
                "Anemia" in c or "Anaemia" in c
                for c in canonicals):
            canonicals.append("[Deficiency] " + label)
        for cond in canonicals:
            condition_children.setdefault(cond, set()).add(key)
            _action, referred_to, _fu = _fac_condition_action(cond)
            if referred_to in referral_children:
                referral_children[referred_to].add(key)
    counts = {cond: len(keys)
              for cond, keys in condition_children.items()}

    def _bucket(pred):
        return len(set().union(*[keys for cond, keys
                                 in condition_children.items()
                                 if pred(cond)])) \
            if any(pred(c) for c in condition_children) else 0

    referred_keys = set().union(*referral_children.values()) \
        if referral_children else set()
    pack = {
        "institution": institution, "category": category,
        "visit_date": visit_date, "village": village,
        "enrolled": int(enrolled or 0),
        "std_min": std_min, "std_max": std_max, "team": team,
        "screened": len(children), "hb": hb,
        "birth_defects": _bucket(
            lambda c: c.startswith("[Defect]")),
        "deficiency": _bucket(
            lambda c: c.startswith("[Deficiency]")
            and "Anemia" not in c and "Anaemia" not in c),
        "delays": _bucket(
            lambda c: c.startswith("[Delay]")
            and "Refractive" not in c and "Worms" not in c),
        "vision": _bucket(lambda c: "Refractive" in c),
        "anemia": hb["mild"] + hb["moderate"] + hb["severe"]
        + _bucket(lambda c: "Anemia (grade" in c),
        "dental": _bucket(lambda c: "Dental" in c),
        "skin": _bucket(lambda c: "Skin" in c),
        "ear": _bucket(lambda c: "Otitis" in c),
        "worms": _bucket(lambda c: "Worms" in c),
        "other": _bucket(
            lambda c: not any(k in c for k in (
                "[Defect]", "[Deficiency]", "[Delay]",
                "Dental", "Skin", "Otitis"))),
        "conditions": dict(sorted(counts.items(),
                                  key=lambda kv: -kv[1])),
        "referred_total": len(referred_keys),
        "referred_deic": len(referral_children["DEIC Junagadh"]),
        "referred_cmtc": len(referral_children["CMTC"]),
        "referred_sdh": len(
            referral_children["Sub District Hospital"]),
        "ifa_latest": ifa_latest or {},
    }
    return pack


def _clin_visit_pdf(pack, staff_name="", designation="",
                    team_label="", remarks="", ifa_checked=True,
                    phc_ref_override=None, deic_ref_override=None,
                    font_path=None, sign_path=None,
                    seal_path=None):
    """Official Gujarati visit report PDF bytes. HarfBuzz
    shaping (Module 1 diary pattern), wrapped text inside the
    ruled lines, total screened only (no Present/record
    bifurcation), pathway referral
    counts (manual override labelled), no hardcoded MHT-1.
    Sign/seal images only when caller passes them (Admin)."""
    from fpdf import FPDF
    pdf = FPDF(unit="pt", format="A4")
    pdf.set_auto_page_break(auto=True, margin=36)
    try:
        pdf.set_text_shaping(True)
    except Exception:
        pass
    pdf.add_page()
    font = "Helvetica"
    if font_path and os.path.exists(font_path):
        pdf.add_font("Gujarati", "", font_path)
        font = "Gujarati"
    pdf.set_line_width(1)
    pdf.rect(15, 15, 595.27 - 30, 841.89 - 30)

    def _text(size, value, align="L", height=16):
        pdf.set_font(font, "", size)
        pdf.set_x(30)
        pdf.multi_cell(535, height, str(value), align=align)
        pdf.set_x(30)

    _text(14, "રાષ્ટ્રીય બાળ સ્વાસ્થ્ય કાર્યક્રમ (RBSK) - આરોગ્ય વિભાગ",
          align="C", height=20)
    title = "શાળા આરોગ્ય સ્ક્રિનિંગ કામગીરી અહેવાલ" \
        if pack["category"] == "School" \
        else "આંગણવાડી સ્ક્રિનિંગ કામગીરી અહેવાલ"
    _text(12, title, align="C", height=18)
    pdf.line(180, pdf.get_y() + 2, 415, pdf.get_y() + 2)
    pdf.ln(10)
    pdf.set_font(font, "", 11)
    pdf.set_x(30)
    pdf.cell(260, 16, "તાલુકો : VISAVADAR")
    pdf.cell(275, 16, "મુલાકાત તારીખ : {}".format(
        pack["visit_date"].strftime("%d-%m-%Y")), align="R",
        ln=True)
    pdf.ln(6)
    inst_word = "શાળાની" if pack["category"] == "School" \
        else "આંગણવાડીની"
    if pack["category"] == "School" and pack.get("std_min"):
        std_text = "જેમાં ધોરણ {} થી ધોરણ {} સુધીના".format(
            pack["std_min"], pack["std_max"])
    elif pack["category"] == "School":
        std_text = "જેમાં શાળાના"
    else:
        std_text = "જેમાં ૦ થી ૬ વર્ષના"
    village_part = "{} ગામની ".format(pack["village"]) \
        if pack.get("village") else ""
    intro = (
        "આજ રોજ VISAVADAR તાલુકાની RBSK ટીમ {} દ્વારા {}{} {} "
        "મુલાકાત લેવામાં આવી હતી. {} બાળકોની ૪D (Defects at Birth, "
        "Deficiency, Diseases, Development Delays) મુજબ આરોગ્ય "
        "તપાસ કરવામાં આવી હતી. જેમાં કુલ {} બાળકોમાંથી {} "
        "બાળકોની પ્રાથમિક આરોગ્ય તપાસ (જેવીકે વજન, ઊંચાઈ, "
        "આંખના નંબર અને HB) કરવામાં આવી હતી.").format(
            team_label or pack.get("team", ""), village_part,
            pack["institution"], inst_word, std_text,
            pack["enrolled"], pack["screened"])
    intro += " જેમાંથી ૪D તપાસ મુજબ મળેલ બાળકોની સંખ્યા " \
             "નીચે મુજબ છે:"
    _text(11, intro, align="J", height=17)
    pdf.ln(6)

    rows = [
        (1, "જન્મજાત ખામી", "(Birth Defects)",
         pack["birth_defects"],
         6, "દાંતનો સડો", "(Dental Caries)", pack["dental"]),
        (2, "પોષણની ખામી", "(Deficiency)", pack["deficiency"],
         7, "ચામડીના રોગો", "(Skin Diseases)", pack["skin"]),
        (3, "વિકાસમાં વિલંબ", "(Developmental Delays)",
         pack["delays"],
         8, "કાનની તકલીફ", "(Otitis Media)", pack["ear"]),
        (4, "દ્રષ્ટિની ખામી", "(Refractive Error)",
         pack["vision"],
         9, "અન્ય ગંભીર બીમારી", "(Other Illness)",
         pack["other"]),
        (5, "પાંડુરોગ / એનીમિયા", "(Anemia)", pack["anemia"],
         10, "કુલ રીફર કરેલ બાળકો", "(Total Referred)",
         pack["referred_total"]),
    ]
    widths = [40, 160, 50, 40, 160, 50]
    x0 = 30

    def _draw(values, size=10, fill=False):
        pdf.set_font(font, "", size)
        heights = []
        for value, width in zip(values, widths):
            lines = pdf.multi_cell(width, 12, str(value),
                                   dry_run=True, output="LINES")
            heights.append(max(len(lines), 1) * 12 + 6)
        height = max(heights)
        if pdf.get_y() + height > pdf.h - 48:
            pdf.add_page()
        y0 = pdf.get_y()
        if fill:
            pdf.set_fill_color(220, 220, 220)
        x = x0
        for value, width in zip(values, widths):
            pdf.rect(x, y0, width, height,
                     style="DF" if fill else "D")
            pdf.set_xy(x, y0 + 3)
            pdf.multi_cell(width, 12, str(value), align="C")
            x += width
        pdf.set_xy(x0, y0 + height)

    _draw(["ક્રમ", "આરોગ્ય સ્થિતિ (IDENTIFY CHILD)",
           "બાળકોની સંખ્યા", "ક્રમ",
           "આરોગ્ય સ્થિતિ (IDENTIFY CHILD)", "બાળકોની સંખ્યા"],
          fill=True)
    for num1, t1, s1, v1, num2, t2, s2, v2 in rows:
        _draw([num1, "{}\n{}".format(t1, s1), v1,
               num2, "{}\n{}".format(t2, s2), v2])
    pdf.ln(12)
    hb = pack["hb"]
    _text(11, "HB (હિમોગ્લોબિન) તપાસની વિગત:")
    _text(10, "કુલ HB તપાસેલ બાળકો: {} | નોર્મલ: {} | માઈલ્ડ: "
              "{} | મોડરેટ: {} | સિવિયર: {}".format(
                  hb["screened"], hb["normal"], hb["mild"],
                  hb["moderate"], hb["severe"]))
    pdf.line(30, pdf.get_y() + 2, 565, pdf.get_y() + 2)
    pdf.ln(10)
    deic = pack["referred_deic"] if deic_ref_override is None \
        else deic_ref_override
    phc = pack["referred_sdh"] if phc_ref_override is None \
        else phc_ref_override
    _text(11, "આ સાથે {} બાળકને Sub District Hospital / PHC "
              "ખાતે, {} બાળકને CMTC ખાતે તેમજ ગંભીર બીમારી "
              "ધરાવતા {} બાળકને જૂનાગઢ DEIC (District Early "
              "Intervention Centre) ખાતે સંદર્ભ કાર્ડ ભરી વધુ "
              "સારવાર માટે મોકલવામાં આવેલ હતું.".format(
                  phc, pack["referred_cmtc"], deic),
          align="J", height=17)
    pdf.ln(4)
    if ifa_checked:
        _text(11, "તેમજ અઠવાડિયે આપતી IRON-FOLIC ACID (IFA) "
                  "ગોળી/સીરપ નિયમિત આપવામાં આવે છે જેની "
                  "ચકાસણી કરેલ હતી.", align="J", height=17)
    else:
        _text(11, "IRON-FOLIC ACID (IFA) ગોળી/સીરપની ચકાસણી "
                  "આ મુલાકાતમાં થઈ શકેલ નથી.",
              align="J", height=17)
    pdf.ln(8)
    _text(11, "REMARKS (વિશેષ નોંધ):")
    remark_y = pdf.get_y()
    if _clin_clean(remarks):
        _text(11, _clin_clean(remarks), align="J", height=17)
    for offset in (18, 38):
        line_y = max(pdf.get_y(), remark_y) + offset \
            if not _clin_clean(remarks) else pdf.get_y() + 6
        pdf.line(30, line_y, 565, line_y)
        if _clin_clean(remarks):
            break
    pdf.ln(56)
    y = pdf.get_y()
    if seal_path and os.path.exists(seal_path):
        pdf.image(seal_path, x=90, y=y - 48, w=45)
    if sign_path and os.path.exists(sign_path):
        pdf.image(sign_path, x=400, y=y - 48, w=80)
    pdf.set_font(font, "", 10)
    pdf.text(30, y + 14, "RBSK TEAM SIGN & STAMP")
    pdf.text(380, y + 14, "INSTITUTION HEAD SIGN & STAMP")
    signer = " ".join(p for p in (staff_name, designation) if p)
    if signer:
        pdf.text(380, y + 30, signer[:60])
    if team_label:
        pdf.text(30, y + 30, team_label[:60])
    return bytes(pdf.output())


# ---------- Trends (button-gated) ----------
def _clin_trends(cmtc_records, teams, today=None,
                 include_unassigned=False):
    """Monthly SAM/MAM funnel + median days. Pure aggregates."""
    today = today or datetime.date.today()
    visible = [r for r in (cmtc_records or [])
               if r.get("team") in set(teams or ())
               or (include_unassigned and not r.get("team"))]
    months = {}
    admission_days, outcome_days = [], []
    for rec in visible:
        if not rec.get("date_obj"):
            continue
        key = rec["date_obj"].strftime("%Y-%m")
        entry = months.setdefault(key, {
            "month": key, "detected": 0, "sam": 0, "mam": 0,
            "counselled": 0, "admitted": 0, "resolved": 0,
            "pending": 0})
        entry["detected"] += 1
        if rec["nutrition"] == "SAM":
            entry["sam"] += 1
        elif rec["nutrition"] == "MAM":
            entry["mam"] += 1
        if rec["current_status"] == "Counselled":
            entry["counselled"] += 1
        elif rec["current_status"] == "Admitted":
            entry["admitted"] += 1
        elif rec.get("resolved"):
            entry["resolved"] += 1
        else:
            entry["pending"] += 1
        if rec.get("admission_obj"):
            admission_days.append(
                (rec["admission_obj"] - rec["date_obj"]).days)
        if rec.get("outcome_obj"):
            outcome_days.append(
                (rec["outcome_obj"] - rec["date_obj"]).days)

    def _median(values):
        vals = sorted(v for v in values if v >= 0)
        if not vals:
            return None
        mid = len(vals) // 2
        return vals[mid] if len(vals) % 2 else \
            (vals[mid - 1] + vals[mid]) / 2

    return {
        "months": [months[k] for k in sorted(months)][-12:],
        "median_days_to_admission": _median(admission_days),
        "median_days_to_outcome": _median(outcome_days),
        "admission_dates_recorded": len(admission_days),
        "outcome_dates_recorded": len(outcome_days),
    }


# ---------- Sheet IO (shared cache, row-identity writes) ----------
@st.cache_data(max_entries=4)
def _clin_load_tab(tab_name):
    """Module 15 tab values with its OWN shared cache (Module
    5/14 pattern): a save by one login clears it for every
    session. No TTL; refresh on write or manual Sync only."""
    try:
        values = get_spreadsheet().worksheet(
            tab_name).get_all_values()
        return values, None
    except Exception as e:
        return [], str(e)


def _clin_audit(event, details=""):
    """Audit counts/outcome only -- never names, contacts or
    health values. Never blocks the save it describes."""
    try:
        _auth_audit(event, module=CLIN_MENU,
                    details=str(details or "")[:300])
        _auth_flush_audit()
    except Exception:
        pass


def _clin_cell_ref(row, col_idx):
    letters = ""
    col = col_idx + 1
    while col:
        col, rem = divmod(col - 1, 26)
        letters = chr(65 + rem) + letters
    return "{}{}".format(letters, row)


def _clin_write_cells(tab_name, header, row_updates):
    """Batched cell writes by Sheet row identity. row_updates:
    [(sheet_row, {header_name: value})]. Headers not present in
    the Sheet are skipped and reported (setup adds them), never
    guessed positionally. Returns (cells_written, skipped)."""
    header_index = {}
    for idx, name in enumerate(header or []):
        key = _sr_norm_text(name)
        if key and key not in header_index:
            header_index[key] = idx
    cells, skipped = [], set()
    for sheet_row, updates in row_updates or []:
        for name, value in (updates or {}).items():
            idx = header_index.get(_sr_norm_text(name))
            if idx is None:
                skipped.add(name)
                continue
            cells.append({
                "range": _clin_cell_ref(sheet_row, idx),
                "values": [[value]]})
    if cells:
        ws = get_spreadsheet().worksheet(tab_name)
        for start in range(0, len(cells), 500):
            chunk = cells[start:start + 500]
            sheet_write_with_retry(
                lambda chunk=chunk: ws.batch_update(
                    chunk, value_input_option="RAW"),
                "Module 15 {} save".format(tab_name))
    return len(cells), sorted(skipped)


def _clin_setup_headers():
    """Admin setup: append missing Module 15 headers (additive
    only, existing columns/rows untouched), create ifa_inventory
    if missing, read-back verify. Caller gates backup confirm."""
    sheet = get_spreadsheet()
    done = []
    ws = sheet.worksheet(CLIN_CMTC_TAB)
    header = [_clin_clean(h) for h in ws.row_values(1)]
    missing = [h for h in CLIN_CMTC_EXTRA_HEADERS
               if _sr_norm_text(h) not in
               {_sr_norm_text(x) for x in header}]
    if missing:
        start = len(header) + 1
        ws.update(range_name=_clin_cell_ref(1, start - 1),
                  values=[missing], value_input_option="RAW")
        done.append("{}: +{}".format(CLIN_CMTC_TAB,
                                     ", ".join(missing)))
    try:
        iws = sheet.worksheet(CLIN_IFA_TAB)
    except Exception:
        iws = sheet.add_worksheet(title=CLIN_IFA_TAB, rows=1000,
                                  cols=len(CLIN_IFA_HEADERS))
        iws.update(range_name="A1", values=[CLIN_IFA_HEADERS],
                   value_input_option="RAW")
        done.append("{}: created".format(CLIN_IFA_TAB))
    else:
        iheader = [_clin_clean(h) for h in iws.row_values(1)]
        # Head the unheaded Weeks column G first if it is blank.
        if len(iheader) < 7 or not iheader[6]:
            while len(iheader) < 7:
                iheader.append("")
            iheader[6] = "Weeks Left (Projection)"
            iws.update(range_name="G1",
                       values=[["Weeks Left (Projection)"]],
                       value_input_option="RAW")
            done.append("{}: Weeks column headed".format(
                CLIN_IFA_TAB))
        imissing = [h for h in CLIN_IFA_EXTRA_HEADERS[1:]
                    if _sr_norm_text(h) not in
                    {_sr_norm_text(x) for x in iheader}]
        if imissing:
            start = len(iheader) + 1
            iws.update(range_name=_clin_cell_ref(1, start - 1),
                       values=[imissing],
                       value_input_option="RAW")
            done.append("{}: +{}".format(CLIN_IFA_TAB,
                                         ", ".join(imissing)))
    # Read-back verification: setup must never look like a no-op.
    for tab, wanted in ((CLIN_CMTC_TAB, CLIN_CMTC_EXTRA_HEADERS),
                        (CLIN_IFA_TAB, CLIN_IFA_EXTRA_HEADERS)):
        got = {_sr_norm_text(h) for h in
               sheet.worksheet(tab).row_values(1)}
        absent = [h for h in wanted
                  if _sr_norm_text(h) not in got]
        if absent:
            raise RuntimeError(
                "{} header verification failed: {}".format(
                    tab, ", ".join(absent)))
    _clin_load_tab.clear()
    get_cmtc_referral_df.clear()
    return done


# ==========================================
# MODULE 16: CMTC WARD & RECOVERY CENTRE
# Rebuilt 31 Dec 2026 (Nihar approved + bulk Excel upload):
# Today's Ward / Admission (referral queue + walk-in) / Bulk
# Upload (Priyanka's monthly Excel) / Discharge & Follow-up /
# Reports. Every admission -- typed by Priyanka, picked from
# the referral queue, or bulk-uploaded by Nihar -- auto-matches
# the Module 15 SAM/MAM referral register and writes back
# Admitted / Discharged + dates + follow-up due, so Module 15
# finally knows which screened SAM/MAM children reached CMTC.
# Ambiguous matches are never guessed. Priyanka: ward,
# admission, discharge, bulk upload. MO: read-only own team.
# THO: aggregate reports only. ANM: none (follow-ups arrive in
# Module 15). Bulk-close / setup / contact export / death
# outcome: Super Admin only. Radio views, per-view lazy loads,
# last ttl=600 removed (app count 1 -> 0), row-identity writes,
# audit counts only. Legacy shared CMTC/Admin passwords map to
# CMTC / Super Admin until legacy login is disabled.
# ==========================================
CMTC_MENU = "16. CMTC Ward & Recovery Centre"
CMTC_ADM_TAB = "cmtc_admissions"
CMTC_WEIGHTS_TAB = "cmtc_daily_weights"
CMTC_IMPORT_TAB = "cmtc_import_log"
CMTC_ADM_HEADERS = [
    "Admission Date", "Child Name", "Gender", "Age (Months)",
    "Guardian Contact", "Village", "Referred By", "Diagnosis",
    "Admission Weight", "Admission height", "Admission MUAC",
    "Admission HB", "Medical complications", "Remarks",
    "Current Weight", "Discharge Date", "Status"]
CMTC_ADM_EXTRA_HEADERS = [
    "Team", "DOB", "Referral Row ID", "Target Weight",
    "Discharge Weight", "Discharge MUAC", "Outcome",
    "Admission ID", "Source", "Entered By", "Updated At"]
CMTC_WEIGHTS_HEADERS = ["Admission Row ID", "Admission ID",
                        "Date", "Weight", "Entered By",
                        "Created At"]
CMTC_IMPORT_HEADERS = ["Batch ID", "Imported At", "Imported By",
                       "File Name", "Rows Total", "Rows New",
                       "Rows Duplicate", "Rows Invalid",
                       "Rows Matched Referral", "Period Start",
                       "Period End"]
CMTC_OUTCOMES = (
    "Recovered/Target Weight Achieved", "Defaulter (LAMA)",
    "Referred to NRC/Higher Center", "Non-Responder",
    "Discharged — outcome not recorded", "Death")
CMTC_FOLLOWUP_DAYS = (7, 14, 21, 28, 56, 84)


def _cmtc_can(user, action, team=""):
    """Single permission gate for Module 16. Pure + tested."""
    preset = str((user or {}).get("preset", "")).strip()
    action = str(action or "").strip().lower()
    team_id = _m2_team_id(team)
    if preset == "Super Admin":
        return action in (
            "view_ward", "admission", "bulk_upload",
            "daily_weight", "discharge", "death", "bulk_close",
            "setup", "reports", "export_contacts")
    if preset == "CMTC":
        return action in (
            "view_ward", "admission", "bulk_upload",
            "daily_weight", "discharge")
    if preset == "MO":
        own = _m2_team_id((user or {}).get("team", ""))
        if not own or (team_id and team_id != own):
            return False
        return action in ("view_ward", "reports")
    if preset == "THO":
        return action == "reports"
    return False


def _cmtc_allowed_teams(user, selected_team=""):
    preset = str((user or {}).get("preset", "")).strip()
    if preset in ("Super Admin", "CMTC", "THO"):
        chosen = _m2_team_id(selected_team)
        return {chosen} if chosen else {"1240315", "1240309"}
    if preset == "MO":
        own = _m2_team_id((user or {}).get("team", ""))
        return {own} if own else set()
    return set()


def _cmtc_parse_date(value):
    """ISO / DD-MM-YYYY / DD/MM/YYYY / US M-D-YYYY / Excel
    datetime or serial -> date or None. Mixed formats in the
    live register silently broke day-count maths."""
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, (int, float)) and value > 20000:
        # Excel serial date (days since 1899-12-30).
        try:
            return (datetime.date(1899, 12, 30)
                    + datetime.timedelta(days=int(value)))
        except (ValueError, OverflowError):
            return None
    parsed = _techo_parse_date(value)
    if parsed:
        return parsed
    text = _clin_clean(value).split(" ")[0]
    for fmt in ("%m-%d-%Y", "%m/%d/%Y", "%d-%b-%Y",
                "%d-%B-%Y", "%Y.%m.%d"):
        try:
            return datetime.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _cmtc_gender(value):
    text = _clin_clean(value).lower()
    if text.startswith("m"):
        return "Male"
    if text.startswith("f"):
        return "Female"
    return _clin_clean(value)


def _cmtc_diagnosis(value):
    text = _clin_clean(value)
    low = text.lower()
    if low.startswith("sam") or "severe acute" in low:
        return "SAM"
    if low.startswith("mam") or "moderate acute" in low:
        return "MAM"
    if "medical" in low or "complication" in low:
        return "Medical complications"
    return text


def _cmtc_status_label(value):
    """Blank status = legacy row, outcome never recorded --
    NEVER counted as discharged (old history showed a false
    0% recovery from exactly this)."""
    text = _clin_clean(value)
    if not text:
        return "Legacy — outcome not recorded"
    low = text.lower()
    if low == "admitted":
        return "Admitted"
    for outcome in CMTC_OUTCOMES:
        if low == outcome.lower():
            return outcome
    if "recover" in low or "target" in low:
        return "Recovered/Target Weight Achieved"
    if "lama" in low or "defaulter" in low or "left" in low:
        return "Defaulter (LAMA)"
    if "nrc" in low or "higher" in low or "referred" in low:
        return "Referred to NRC/Higher Center"
    if "non" in low and "respond" in low:
        return "Non-Responder"
    if "death" in low or "died" in low or "expired" in low:
        return "Death"
    if "discharg" in low:
        return "Discharged — outcome not recorded"
    return text


_CMTC_ADM_ALIASES = {
    "admission_date": ("admission date", "date of admission",
                       "doa", "admitted on"),
    "name": ("child name", "name", "patient name",
             "child s name", "beneficiary name"),
    "gender": ("gender", "sex"),
    "age_months": ("age (months)", "age months",
                   "age in months", "age"),
    "contact": ("guardian contact", "contact",
                "contact number", "mobile", "mobile number",
                "phone", "guardian mobile"),
    "village": ("village", "address", "village address",
                "village / address"),
    "referred_by": ("referred by", "referral source",
                    "source of referral"),
    "diagnosis": ("diagnosis", "category", "sam mam",
                  "nutrition status", "type"),
    "adm_weight": ("admission weight", "weight",
                   "weight (kg)", "adm weight",
                   "weight on admission"),
    "adm_height": ("admission height", "height",
                   "height (cm)", "adm height", "length"),
    "adm_muac": ("admission muac", "muac", "muac (cm)"),
    "adm_hb": ("admission hb", "hb", "hemoglobin",
               "haemoglobin"),
    "medical": ("medical complications", "complications",
                "medical complication"),
    "remarks": ("remarks", "remark", "notes", "note"),
    "current_weight": ("current weight", "today s weight",
                       "latest weight"),
    "discharge_date": ("discharge date", "date of discharge",
                       "dod", "discharged on"),
    "status": ("status", "outcome", "discharge status",
               "result"),
    "team": ("team",),
    "dob": ("dob", "date of birth", "birth date"),
    "referral_row_id": ("referral row id",),
    "target_weight": ("target weight",),
    "discharge_weight": ("discharge weight",
                         "weight on discharge"),
    "discharge_muac": ("discharge muac", "muac on discharge"),
    "outcome": ("outcome",),
    "admission_id": ("admission id",),
    "source": ("source",),
    "entered_by": ("entered by",),
    "updated_at": ("updated at",),
    "institution": ("institution", "institute", "anganwadi",
                    "awc name", "school"),
}
_CMTC_ADM_POS = {
    "admission_date": 0, "name": 1, "gender": 2,
    "age_months": 3, "contact": 4, "village": 5,
    "referred_by": 6, "diagnosis": 7, "adm_weight": 8,
    "adm_height": 9, "adm_muac": 10, "adm_hb": 11,
    "medical": 12, "remarks": 13, "current_weight": 14,
    "discharge_date": 15, "status": 16, "team": -1, "dob": -1,
    "referral_row_id": -1, "target_weight": -1,
    "discharge_weight": -1, "discharge_muac": -1,
    "outcome": -1, "admission_id": -1, "source": -1,
    "entered_by": -1, "updated_at": -1, "institution": -1}


def _cmtc_target_weight(gender, height_cm):
    """WHZ -2SD weight for height (discharge band), or None.
    Same cutoff table as the shared classifier."""
    sex = _clinical_sex(gender)
    height = _clin_num(height_cm)
    if sex not in _WHO_WHZ_CUTOFFS or not height \
            or height < 45 or height > 120:
        return None
    table = _WHO_WHZ_CUTOFFS[sex]
    if height in table:
        return round(table[height][1], 2)
    heights = sorted(table)
    lower = max(h for h in heights if h <= height)
    upper = min(h for h in heights if h >= height)
    if upper == lower:
        return round(table[lower][1], 2)
    ratio = (height - lower) / (upper - lower)
    return round(table[lower][1]
                 + ratio * (table[upper][1]
                            - table[lower][1]), 2)


def _cmtc_gain(rec, today=None):
    """(day_number, gain_g_per_kg_day or None)."""
    today = today or datetime.date.today()
    adm = rec.get("admission_obj")
    end = rec.get("discharge_obj") or today
    days = (end - adm).days if adm else None
    adm_w = _clin_num(rec.get("adm_weight"))
    cur_w = _clin_num(rec.get("discharge_weight")) \
        or _clin_num(rec.get("current_weight"))
    gain = None
    if days and days > 0 and adm_w and cur_w:
        gain = round((cur_w - adm_w) * 1000.0
                     / (adm_w * days), 1)
    return days, gain


def _cmtc_flags(rec, today=None):
    today = today or datetime.date.today()
    if rec.get("status") != "Admitted":
        return []
    days, gain = _cmtc_gain(rec, today)
    adm_w = _clin_num(rec.get("adm_weight"))
    cur_w = _clin_num(rec.get("current_weight"))
    flags = []
    if days is not None and days >= 14:
        flags.append("Day 14 due")
    if days is not None and days > 21:
        flags.append("Overdue discharge review")
    if adm_w and cur_w and cur_w < adm_w:
        flags.append("Weight loss")
    elif days is not None and days >= 3 and adm_w and cur_w \
            and cur_w <= adm_w:
        flags.append("No gain")
    if gain is not None and gain < 5 and days and days >= 7:
        flags.append("Slow gain (<5 g/kg/day)")
    return flags


def _cmtc_parse_admissions(values, today=None):
    """cmtc_admissions values -> record dicts with Sheet row
    identity, honest status, day/gain/flags. Pure."""
    today = today or datetime.date.today()
    values = [list(r or []) for r in (values or [])]
    if not values:
        return [], []
    header = [_clin_clean(h) for h in values[0]]
    col = _clin_col_map(header, _CMTC_ADM_ALIASES,
                        _CMTC_ADM_POS)
    records = []
    for pos, row in enumerate(values[1:]):
        if not any(_clin_clean(c) for c in row):
            continue

        def _get(field, row=row):
            idx = col.get(field, -1)
            return _clin_clean(row[idx]) \
                if 0 <= idx < len(row) else ""

        adm_obj = _cmtc_parse_date(_get("admission_date"))
        dis_obj = _cmtc_parse_date(_get("discharge_date"))
        dob_obj = _cmtc_parse_date(_get("dob"))
        status = _cmtc_status_label(
            _get("outcome") or _get("status"))
        age = _clin_num(_get("age_months"))
        if age is None and dob_obj and adm_obj:
            age = _age_months(dob_obj, adm_obj)
        rec = {
            "row": pos + 2,
            "admission_date": _get("admission_date"),
            "admission_obj": adm_obj,
            "name": _get("name"),
            "gender": _cmtc_gender(_get("gender")),
            "age_months": age,
            "contact": _get("contact"),
            "village": _get("village"),
            "institution": _get("institution"),
            "referred_by": _get("referred_by"),
            "diagnosis": _cmtc_diagnosis(_get("diagnosis")),
            "adm_weight": _get("adm_weight"),
            "adm_height": _get("adm_height"),
            "adm_muac": _get("adm_muac"),
            "adm_hb": _get("adm_hb"),
            "medical": _get("medical"),
            "remarks": _get("remarks"),
            "current_weight": _get("current_weight"),
            "discharge_date": _get("discharge_date"),
            "discharge_obj": dis_obj,
            "status_raw": _get("status"),
            "status": status,
            "team": _m2_team_id(_get("team")),
            "dob": _get("dob"), "dob_obj": dob_obj,
            "referral_row_id": _get("referral_row_id"),
            "target_weight": _get("target_weight"),
            "discharge_weight": _get("discharge_weight"),
            "discharge_muac": _get("discharge_muac"),
            "outcome": _get("outcome"),
            "admission_id": _get("admission_id"),
            "source": _get("source"),
            "entered_by": _get("entered_by"),
        }
        if not rec["target_weight"]:
            target = _cmtc_target_weight(
                rec["gender"], rec["adm_height"])
            rec["target_weight"] = str(target) if target else ""
        days, gain = _cmtc_gain(rec, today)
        rec["days"] = days
        rec["gain"] = gain
        rec["flags"] = _cmtc_flags(rec, today)
        rec["active"] = status == "Admitted"
        rec["legacy"] = status.startswith("Legacy")
        records.append(rec)
    return header, records


def _cmtc_ward(records, teams=None, include_unassigned=True):
    """Active ward, longest-stay first, team-locked when a
    team set is given (MO). Unassigned-team legacy rows are
    Admin/CMTC visible only."""
    out = []
    for rec in records or []:
        if not rec.get("active"):
            continue
        if teams is not None:
            if rec.get("team"):
                if rec["team"] not in set(teams):
                    continue
            elif not include_unassigned:
                continue
        out.append(rec)
    out.sort(key=lambda r: (
        -(r["days"] if r.get("days") is not None else -1),
        r.get("name", "")))
    return out


def _cmtc_contact_key(value):
    digits = _re.sub(r"\D", "", str(value or ""))
    return digits[-10:] if len(digits) >= 10 else ""


def _cmtc_match_referral(adm, referral_records):
    """Auto-match one admission to the Module 15 referral
    register. Returns (state, rec_or_None, reason):
    matched / ambiguous / unmatched / already_admitted.
    Canonical name drops the mother token (roster vs log
    naming). Ambiguous is NEVER guessed -- it stays for
    manual checking and no write-back happens."""
    referrals = list(referral_records or [])
    row_id = _clin_clean(adm.get("referral_row_id"))
    if row_id:
        for rec in referrals:
            if str(rec.get("row")) == row_id \
                    or _clin_clean(rec.get("row_id")) == row_id:
                return ("matched", rec, "referral row id")
    name_key = _cov_name_key(adm.get("name", ""))
    if not name_key:
        return ("unmatched", None, "no child name")
    same_name = [r for r in referrals
                 if _cov_name_key(r.get("name", "")) == name_key]
    if not same_name:
        return ("unmatched", None, "name not in referral register")
    adm_obj = adm.get("admission_obj") \
        or _cmtc_parse_date(adm.get("admission_date"))
    dob_obj = adm.get("dob_obj") \
        or _cmtc_parse_date(adm.get("dob"))
    contact = _cmtc_contact_key(adm.get("contact"))
    village = _sr_norm_text(adm.get("village"))
    institution = _sr_norm_text(adm.get("institution"))

    def _pick(candidates, reason):
        if len(candidates) == 1:
            return ("matched", candidates[0], reason)
        if len(candidates) > 1:
            # Prefer the latest unresolved referral on/before
            # admission when that leaves exactly one.
            unresolved = [
                r for r in candidates if not r.get("resolved")
                and r.get("current_status") != "Admitted"]
            if adm_obj:
                before = [r for r in unresolved
                          if r.get("date_obj")
                          and r["date_obj"] <= adm_obj]
                if len(before) == 1:
                    return ("matched", before[0],
                            reason + " + latest referral")
            if len(unresolved) == 1:
                return ("matched", unresolved[0],
                        reason + " + only unresolved")
            return ("ambiguous", None,
                    "{} referral rows match ({})".format(
                        len(candidates), reason))
        return None

    # Sequential strong-identifier filtering: each identifier
    # that matches anyone narrows the candidate set (twins
    # sharing name+DOB are separated by guardian contact);
    # an identifier matching nobody (typo) is ignored rather
    # than vetoing a contact match.
    candidates = same_name
    reasons = []
    if dob_obj:
        narrowed = [r for r in candidates
                    if r.get("dob_obj") == dob_obj]
        if narrowed:
            candidates, reasons = narrowed, reasons + ["DOB"]
    if contact:
        narrowed = [r for r in candidates
                    if _cmtc_contact_key(r.get("contact"))
                    == contact]
        if narrowed:
            candidates = narrowed
            reasons.append("guardian contact")
    if village:
        narrowed = [r for r in candidates
                    if _sr_norm_text(r.get("village"))
                    == village]
        if narrowed:
            candidates = narrowed
            reasons.append("village")
    if institution:
        narrowed = [r for r in candidates
                    if _sr_norm_text(r.get("institution"))
                    == institution]
        if narrowed:
            candidates = narrowed
            reasons.append("institution")
    age = _clin_num(adm.get("age_months"))
    if age is not None and adm_obj and len(candidates) > 1:
        aged = []
        for rec in candidates:
            if rec.get("dob_obj"):
                ref_age = _age_months(rec["dob_obj"], adm_obj)
                if ref_age is not None \
                        and abs(ref_age - age) <= 2:
                    aged.append(rec)
        if aged:
            candidates = aged
            reasons.append("age")
    if reasons:
        hit = _pick(candidates,
                    "name + " + " + ".join(reasons))
        if hit:
            return hit
    hit = _pick(same_name, "unique name in register")
    if hit:
        return hit
    return ("unmatched", None, "no safe match")


def _cmtc_referral_writeback(adm, referral_rec, route):
    """Header -> value cells for the matched cmtc_referral
    row. Admitted -> Admitted + admission date + 14d check.
    Discharged -> Post-discharge Follow-up (Module 15 queue,
    due discharge +7d; rhythm 7/14/21/28d then monthly x2 is
    stepped by ANM outcome saves) except Death -> Death.
    Remarks append, never overwrite."""
    adm_obj = adm.get("admission_obj") \
        or _cmtc_parse_date(adm.get("admission_date"))
    dis_obj = adm.get("discharge_obj") \
        or _cmtc_parse_date(adm.get("discharge_date"))
    status = _cmtc_status_label(
        adm.get("outcome") or adm.get("status"))
    old = _clin_clean(referral_rec.get("remarks", ""))
    if status == "Admitted" or not dis_obj:
        outcome = "Admitted"
        due = (adm_obj + datetime.timedelta(days=14)
               if adm_obj else None)
        note = "[{} CMTC admitted{}]".format(
            adm_obj.isoformat() if adm_obj else "?",
            " via " + route if route else "")
        outcome_date = adm_obj
    elif status == "Death":
        outcome = "Death"
        due = None
        note = "[{} CMTC death recorded{}]".format(
            dis_obj.isoformat(),
            " via " + route if route else "")
        outcome_date = dis_obj
    else:
        outcome = "Post-discharge Follow-up"
        due = dis_obj + datetime.timedelta(
            days=CMTC_FOLLOWUP_DAYS[0])
        note = "[{} CMTC discharged: {}{}]".format(
            dis_obj.isoformat(), status,
            " via " + route if route else "")
        outcome_date = dis_obj
    merged = (old + " | " + note).strip(" |") if old else note
    updates = {
        "Current Status": outcome,
        "Follow-up Remarks": merged[:900],
        "Due Date": due.isoformat() if due else "",
        "Last Contact Date": (outcome_date.isoformat()
                              if outcome_date else ""),
        "Outcome Date": (outcome_date.isoformat()
                         if outcome_date else ""),
        "Team": referral_rec.get("team", "")
        or adm.get("team", ""),
    }
    if adm_obj:
        updates["Admission Date"] = adm_obj.isoformat()
    return updates


def _cmtc_admission_row(adm, header, entered_by="",
                        source=""):
    """Admission dict -> Sheet row aligned to the LIVE header
    (extra columns only when setup has added them)."""
    status = _cmtc_status_label(
        adm.get("outcome") or adm.get("status"))
    target = adm.get("target_weight") or _cmtc_target_weight(
        adm.get("gender"), adm.get("adm_height"))
    values = {
        "Admission Date": adm.get("admission_date", ""),
        "Child Name": adm.get("name", ""),
        "Gender": _cmtc_gender(adm.get("gender")),
        "Age (Months)": adm.get("age_months", ""),
        "Guardian Contact": adm.get("contact", ""),
        "Village": adm.get("village", ""),
        "Referred By": adm.get("referred_by", ""),
        "Diagnosis": _cmtc_diagnosis(adm.get("diagnosis")),
        "Admission Weight": adm.get("adm_weight", ""),
        "Admission height": adm.get("adm_height", ""),
        "Admission MUAC": adm.get("adm_muac", ""),
        "Admission HB": adm.get("adm_hb", ""),
        "Medical complications": adm.get("medical", ""),
        "Remarks": adm.get("remarks", ""),
        "Current Weight": adm.get("current_weight")
        or adm.get("discharge_weight")
        or adm.get("adm_weight", ""),
        "Discharge Date": adm.get("discharge_date", ""),
        "Status": status,
        "Team": adm.get("team", ""),
        "DOB": adm.get("dob", ""),
        "Referral Row ID": adm.get("referral_row_id", ""),
        "Target Weight": target if target else "",
        "Discharge Weight": adm.get("discharge_weight", ""),
        "Discharge MUAC": adm.get("discharge_muac", ""),
        "Outcome": status if status != "Admitted" else "",
        "Admission ID": adm.get("admission_id", ""),
        "Source": source or adm.get("source", ""),
        "Entered By": entered_by,
        "Updated At": datetime.date.today().isoformat(),
    }
    by_norm = {_sr_norm_text(k): v for k, v in values.items()}
    return [by_norm.get(_sr_norm_text(h), "")
            for h in (header or CMTC_ADM_HEADERS)]


def _cmtc_read_upload(data, filename):
    """Excel/CSV bytes -> list of row lists. Title rows above
    the real header are kept; the parser finds the header."""
    name = str(filename or "").lower()
    if name.endswith(".csv"):
        import csv as _csv
        import io as _io
        text = data.decode("utf-8-sig", errors="replace")
        return [list(r) for r in _csv.reader(
            _io.StringIO(text))]
    from openpyxl import load_workbook
    wb = load_workbook(BytesIO(data), read_only=True,
                       data_only=True)
    ws = wb.active
    rows = []
    for row in ws.iter_rows(values_only=True):
        rows.append(["" if c is None else c for c in row])
    return rows


def _cmtc_upload_preview(values, existing_records,
                         referral_records,
                         default_status="Admitted",
                         today=None):
    """Priyanka's monthly Excel -> preview buckets. Header row
    is found by child-name alias within the first 10 rows
    (title rows tolerated). Duplicates = same canonical name
    + admission date already in register or earlier in file.
    Invalid = no name or no admission date. Every new row is
    auto-matched to the referral register. Pure."""
    today = today or datetime.date.today()
    values = [list(r or []) for r in (values or [])]
    header_at = -1
    name_aliases = {_sr_norm_text(a)
                    for a in _CMTC_ADM_ALIASES["name"]}
    for idx, row in enumerate(values[:10]):
        if any(_sr_norm_text(c) in name_aliases for c in row):
            header_at = idx
            break
    if header_at < 0:
        return {"error": "No header row with a child-name "
                "column found in the first 10 rows. Use the "
                "template download below.",
                "new": [], "duplicate": [], "invalid": [],
                "total": 0}
    header = [_clin_clean(h) for h in values[header_at]]
    col = _clin_col_map(header, _CMTC_ADM_ALIASES, {})
    existing_keys = set()
    for rec in existing_records or []:
        if rec.get("admission_obj"):
            existing_keys.add((
                _cov_name_key(rec.get("name", "")),
                rec["admission_obj"].isoformat()))
    seen, new, duplicate, invalid = set(), [], [], []
    for pos, row in enumerate(values[header_at + 1:]):
        if not any(_clin_clean(c) for c in row):
            continue

        def _get(field, row=row):
            idx = col.get(field, -1)
            return row[idx] if 0 <= idx < len(row) else ""

        adm_obj = _cmtc_parse_date(_get("admission_date"))
        dis_obj = _cmtc_parse_date(_get("discharge_date"))
        dob_obj = _cmtc_parse_date(_get("dob"))
        status_raw = _clin_clean(
            _get("outcome") or _get("status"))
        if status_raw:
            status = _cmtc_status_label(status_raw)
        elif dis_obj:
            status = "Discharged — outcome not recorded"
        else:
            status = _cmtc_status_label(default_status)
        age = _clin_num(_get("age_months"))
        if age is None and dob_obj and adm_obj:
            age = _age_months(dob_obj, adm_obj)
        adm = {
            "file_row": header_at + pos + 2,
            "admission_date": adm_obj.isoformat()
            if adm_obj else _clin_clean(
                _get("admission_date")),
            "admission_obj": adm_obj,
            "name": _clin_clean(_get("name")),
            "gender": _cmtc_gender(_get("gender")),
            "age_months": int(age) if age is not None else "",
            "contact": _clin_clean(_get("contact")),
            "village": _clin_clean(_get("village")),
            "institution": _clin_clean(_get("institution")),
            "referred_by": _clin_clean(_get("referred_by"))
            or "RBSK Mobile Team",
            "diagnosis": _cmtc_diagnosis(_get("diagnosis")),
            "adm_weight": _clin_clean(_get("adm_weight")),
            "adm_height": _clin_clean(_get("adm_height")),
            "adm_muac": _clin_clean(_get("adm_muac")),
            "adm_hb": _clin_clean(_get("adm_hb")),
            "medical": _clin_clean(_get("medical")),
            "remarks": _clin_clean(_get("remarks")),
            "current_weight": _clin_clean(
                _get("current_weight")),
            "discharge_date": dis_obj.isoformat()
            if dis_obj else "",
            "discharge_obj": dis_obj,
            "discharge_weight": _clin_clean(
                _get("discharge_weight")),
            "discharge_muac": _clin_clean(
                _get("discharge_muac")),
            "status": status, "outcome": status
            if status != "Admitted" else "",
            "team": _m2_team_id(_get("team")),
            "dob": dob_obj.isoformat() if dob_obj else "",
            "dob_obj": dob_obj,
            "referral_row_id": _clin_clean(
                _get("referral_row_id")),
            "warnings": [],
        }
        if not adm["name"] or not adm_obj:
            adm["reason"] = ("child name missing"
                             if not adm["name"] else
                             "admission date missing/"
                             "unreadable")
            invalid.append(adm)
            continue
        if adm_obj > today:
            adm["warnings"].append("admission date in future")
        if dis_obj and dis_obj < adm_obj:
            adm["warnings"].append(
                "discharge before admission")
        if not _clin_num(adm["adm_weight"]):
            adm["warnings"].append("admission weight missing")
        if status == "Admitted" \
                and (today - adm_obj).days > 45:
            adm["warnings"].append(
                "still Admitted >45 days, no discharge "
                "recorded")
        key = (_cov_name_key(adm["name"]),
               adm_obj.isoformat())
        if key in existing_keys or key in seen:
            adm["reason"] = ("already in admissions register"
                             if key in existing_keys else
                             "duplicate inside this file")
            duplicate.append(adm)
            continue
        seen.add(key)
        state, rec, reason = _cmtc_match_referral(
            adm, referral_records)
        adm["match_state"] = state
        adm["match_reason"] = reason
        adm["referral_rec"] = rec
        if rec is not None:
            adm["referral_row_id"] = str(rec.get("row", ""))
            if not adm["team"]:
                adm["team"] = rec.get("team", "")
            if not adm["dob"] and rec.get("dob_obj"):
                adm["dob"] = rec["dob_obj"].isoformat()
                adm["dob_obj"] = rec["dob_obj"]
        new.append(adm)
    matched = [a for a in new if a["match_state"] == "matched"]
    dates = [a["admission_obj"] for a in new
             if a.get("admission_obj")]
    return {
        "error": "", "header": header, "new": new,
        "duplicate": duplicate, "invalid": invalid,
        "total": len(new) + len(duplicate) + len(invalid),
        "matched": len(matched),
        "ambiguous": sum(1 for a in new
                         if a["match_state"] == "ambiguous"),
        "unmatched": sum(1 for a in new
                         if a["match_state"] == "unmatched"),
        "period_start": min(dates).isoformat() if dates else "",
        "period_end": max(dates).isoformat() if dates else "",
    }


def _cmtc_bulk_close_preview(records, cutoff):
    """Admin bulk-close: Admitted/blank-status admissions
    strictly before cutoff (the stale 30 + 42 legacy rows)
    close as Discharged — outcome not recorded. Recovery is
    never invented; discharge date stays blank."""
    close, held = [], {"recent": 0, "already_closed": 0,
                       "undated": 0}
    for rec in records or []:
        if not (rec.get("active") or rec.get("legacy")):
            held["already_closed"] += 1
            continue
        if not rec.get("admission_obj"):
            held["undated"] += 1
            continue
        if rec["admission_obj"] >= cutoff:
            held["recent"] += 1
            continue
        close.append(rec)
    return {"close": close, "held": held, "cutoff": cutoff}


def _cmtc_monthly_report(admissions, referrals, months=12,
                         today=None):
    """Monthly aggregates: admissions, exits by outcome,
    recovery rate (recovered / all exits with recorded
    outcome, LAMA separate), median stay + gain, and
    referral->admission conversion (matched admissions /
    SAM+MAM referrals that month). Legacy blank-status rows
    are never exits. Pure."""
    today = today or datetime.date.today()
    keys = []
    year, month = today.year, today.month
    for _ in range(months):
        keys.append("{:04d}-{:02d}".format(year, month))
        month -= 1
        if month == 0:
            month, year = 12, year - 1
    keys = list(reversed(keys))
    rows = {k: {"month": k, "admissions": 0, "sam": 0,
                "mam": 0, "exits": 0, "recovered": 0,
                "lama": 0, "referred_nrc": 0,
                "non_responder": 0, "death": 0,
                "outcome_not_recorded": 0, "stays": [],
                "gains": [], "matched_admissions": 0,
                "referrals": 0}
            for k in keys}
    for rec in admissions or []:
        adm = rec.get("admission_obj")
        if adm:
            key = adm.strftime("%Y-%m")
            if key in rows:
                rows[key]["admissions"] += 1
                diag = str(rec.get("diagnosis", "")).upper()
                if diag == "SAM":
                    rows[key]["sam"] += 1
                elif diag == "MAM":
                    rows[key]["mam"] += 1
                if rec.get("referral_row_id"):
                    rows[key]["matched_admissions"] += 1
        dis = rec.get("discharge_obj")
        status = rec.get("status", "")
        if dis and status in CMTC_OUTCOMES:
            key = dis.strftime("%Y-%m")
            if key in rows:
                rows[key]["exits"] += 1
                field = {
                    "Recovered/Target Weight Achieved":
                        "recovered",
                    "Defaulter (LAMA)": "lama",
                    "Referred to NRC/Higher Center":
                        "referred_nrc",
                    "Non-Responder": "non_responder",
                    "Death": "death",
                    "Discharged — outcome not recorded":
                        "outcome_not_recorded",
                }[status]
                rows[key][field] += 1
                days, gain = _cmtc_gain(rec, today)
                if days is not None and days >= 0:
                    rows[key]["stays"].append(days)
                if gain is not None:
                    rows[key]["gains"].append(gain)
    for rec in referrals or []:
        if str(rec.get("nutrition", "")).upper() \
                not in ("SAM", "MAM"):
            continue
        date_obj = rec.get("date_obj")
        if date_obj:
            key = date_obj.strftime("%Y-%m")
            if key in rows:
                rows[key]["referrals"] += 1

    def _median(vals):
        if not vals:
            return None
        ordered = sorted(vals)
        mid = len(ordered) // 2
        if len(ordered) % 2:
            return ordered[mid]
        return round((ordered[mid - 1] + ordered[mid]) / 2, 1)

    out = []
    for key in keys:
        row = rows[key]
        recorded_exits = row["exits"] \
            - row["outcome_not_recorded"]
        row["recovery_rate"] = (
            round(100.0 * row["recovered"] / recorded_exits, 1)
            if recorded_exits else None)
        row["median_stay_days"] = _median(row.pop("stays"))
        row["median_gain"] = _median(row.pop("gains"))
        row["conversion"] = (
            round(100.0 * row["matched_admissions"]
                  / row["referrals"], 1)
            if row["referrals"] else None)
        out.append(row)
    return out


def _cmtc_template_excel():
    """Blank monthly-upload template for Priyanka: exact
    headers the parser reads, no sample child invented."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = Workbook()
    ws = wb.active
    ws.title = "CMTC Admissions"
    headers = [
        "Admission Date", "Child Name", "Gender", "DOB",
        "Age (Months)", "Guardian Contact", "Village",
        "Institution", "Referred By", "Diagnosis",
        "Admission Weight", "Admission Height",
        "Admission MUAC", "Admission HB",
        "Medical Complications", "Discharge Date",
        "Discharge Weight", "Discharge MUAC", "Status",
        "Remarks"]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="FCE4E4")
        cell.alignment = Alignment(wrap_text=True)
    widths = [14, 26, 9, 12, 11, 15, 16, 20, 16, 11, 14, 14,
              13, 12, 20, 14, 15, 14, 26, 24]
    from openpyxl.utils import get_column_letter
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.freeze_panes = "A2"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _cmtc_report_excel(rows, title, generated_on):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = Workbook()
    ws = wb.active
    ws.title = "CMTC Monthly"
    headers = ["Month", "Admissions", "SAM", "MAM", "Exits",
               "Recovered", "LAMA", "Referred NRC",
               "Non-Responder", "Death",
               "Outcome Not Recorded", "Recovery Rate %",
               "Median Stay (days)",
               "Median Gain (g/kg/day)",
               "SAM/MAM Referrals",
               "Matched Admissions", "Conversion %"]
    fields = ["month", "admissions", "sam", "mam", "exits",
              "recovered", "lama", "referred_nrc",
              "non_responder", "death",
              "outcome_not_recorded", "recovery_rate",
              "median_stay_days", "median_gain", "referrals",
              "matched_admissions", "conversion"]
    ws.merge_cells(start_row=1, start_column=1, end_row=1,
                   end_column=len(headers))
    ws.cell(row=1, column=1, value=title).font = Font(
        bold=True, size=13)
    ws.merge_cells(start_row=2, start_column=1, end_row=2,
                   end_column=len(headers))
    ws.cell(
        row=2, column=1,
        value="Generated {} - aggregate only, no child names "
              "or contacts".format(
                  generated_on.isoformat()))
    ws.append([])
    ws.append(headers)
    for cell in ws[4]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="FCE4E4")
        cell.alignment = Alignment(wrap_text=True)
    for row in rows or []:
        ws.append([row.get(f, "") if row.get(f) is not None
                   else "" for f in fields])
    from openpyxl.utils import get_column_letter
    for idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(idx)].width = 14
    ws.column_dimensions["A"].width = 10
    ws.freeze_panes = "A5"
    ws.print_title_rows = "1:4"
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _cmtc_report_pdf(rows, title, generated_on):
    """Aggregate monthly PDF (no names/contacts)."""
    from fpdf import FPDF
    pdf = FPDF(orientation="L", unit="pt", format="A4")
    pdf.set_auto_page_break(True, margin=36)
    pdf.add_page()
    pdf.set_font("helvetica", "B", 14)
    pdf.cell(0, 20, title[:110], new_x="LMARGIN",
             new_y="NEXT")
    pdf.set_font("helvetica", "", 9)
    pdf.cell(0, 14, "Generated {} - aggregate only".format(
        generated_on.isoformat()), new_x="LMARGIN",
        new_y="NEXT")
    headers = ["Month", "Adm", "SAM", "MAM", "Exits", "Rec",
               "LAMA", "NRC", "NonR", "Death", "Rec %",
               "Stay", "Gain", "Ref", "Matched", "Conv %"]
    fields = ["month", "admissions", "sam", "mam", "exits",
              "recovered", "lama", "referred_nrc",
              "non_responder", "death", "recovery_rate",
              "median_stay_days", "median_gain", "referrals",
              "matched_admissions", "conversion"]
    width = (pdf.w - 72) / len(headers)
    pdf.set_font("helvetica", "B", 8)
    for head in headers:
        pdf.cell(width, 16, head, border=1, align="C")
    pdf.ln()
    pdf.set_font("helvetica", "", 8)
    for row in rows or []:
        for field in fields:
            value = row.get(field)
            pdf.cell(width, 15,
                     "" if value is None else str(value),
                     border=1, align="C")
        pdf.ln()
    return bytes(pdf.output())


# ---------- Sheet IO (shared cache, row-identity writes) ----------
@st.cache_data(max_entries=4)
def _cmtc_load_tab(tab_name):
    """Module 16 tab values, own shared cache (Module 5/14/15
    pattern). No TTL -- this removes the app's last ttl=600."""
    try:
        values = get_spreadsheet().worksheet(
            tab_name).get_all_values()
        return values, None
    except Exception as e:
        return [], str(e)


def _cmtc_audit(event, details=""):
    try:
        _auth_audit(event, module=CMTC_MENU,
                    details=str(details or "")[:300])
        _auth_flush_audit()
    except Exception:
        pass


def _cmtc_clear_caches():
    _cmtc_load_tab.clear()
    _clin_load_tab.clear()
    get_cmtc_referral_df.clear()
    get_cmtc_admissions_df.clear()


def _cmtc_setup():
    """Admin setup: additive headers on cmtc_admissions,
    create daily-weights + import-log tabs, read-back verify.
    Caller gates backup confirm."""
    sheet = get_spreadsheet()
    done = []
    ws = sheet.worksheet(CMTC_ADM_TAB)
    header = [_clin_clean(h) for h in ws.row_values(1)]
    if not any(header):
        ws.update(range_name="A1",
                  values=[CMTC_ADM_HEADERS
                          + CMTC_ADM_EXTRA_HEADERS],
                  value_input_option="RAW")
        done.append("{}: headers created".format(CMTC_ADM_TAB))
    else:
        missing = [h for h in CMTC_ADM_EXTRA_HEADERS
                   if _sr_norm_text(h) not in
                   {_sr_norm_text(x) for x in header}]
        if missing:
            start = len(header) + 1
            ws.update(
                range_name=_clin_cell_ref(1, start - 1),
                values=[missing], value_input_option="RAW")
            done.append("{}: +{}".format(
                CMTC_ADM_TAB, ", ".join(missing)))
    for tab, headers in ((CMTC_WEIGHTS_TAB,
                          CMTC_WEIGHTS_HEADERS),
                         (CMTC_IMPORT_TAB,
                          CMTC_IMPORT_HEADERS)):
        try:
            tws = sheet.worksheet(tab)
            theader = [_clin_clean(h)
                       for h in tws.row_values(1)]
            if not any(theader):
                tws.update(range_name="A1", values=[headers],
                           value_input_option="RAW")
                done.append("{}: headers created".format(tab))
        except Exception:
            tws = sheet.add_worksheet(
                title=tab, rows=2000, cols=len(headers))
            tws.update(range_name="A1", values=[headers],
                       value_input_option="RAW")
            done.append("{}: created".format(tab))
    got = {_sr_norm_text(h) for h in
           sheet.worksheet(CMTC_ADM_TAB).row_values(1)}
    absent = [h for h in CMTC_ADM_EXTRA_HEADERS
              if _sr_norm_text(h) not in got]
    if absent:
        raise RuntimeError(
            "cmtc_admissions header verification failed: "
            + ", ".join(absent))
    _cmtc_clear_caches()
    return done


def clear_module_caches(menu_choice):
    """Targeted Sync: refetch only the current module's data.

    Bumps the generation for this module's boot tabs and its in-module
    cached loaders, and clears the shared daily-logs cache (2 tabs,
    also feeds the Screened Today counter). Other modules' tabs, other
    users' sessions, login/session_state and form state are untouched.
    No TTL is added; refresh still happens only on manual Sync.
    """
    tab_gens = dict(st.session_state.get("_tab_sync_generations", {}))
    for var_name in MODULE_TABS.get(menu_choice, ()):
        tab_name = TAB_SOURCES[var_name]
        tab_gens[tab_name] = tab_gens.get(tab_name, 0) + 1
    st.session_state["_tab_sync_generations"] = tab_gens
    module_gens = dict(st.session_state.get("_module_sync_generations", {}))
    module_gens[menu_choice] = module_gens.get(menu_choice, 0) + 1
    st.session_state["_module_sync_generations"] = module_gens
    get_daily_logs.clear()
    _today_stats = globals().get("get_today_stats")
    if _today_stats is not None:
        _today_stats.clear()
    if menu_choice == "2. Child Screening":
        # Coverage cache is shared across sessions; a per-session
        # generation bump alone can collide with another session's
        # cached pre-save result. Clear it so the next Coverage view
        # refetches the daily log (bulk School/AWW Record included).
        _fetch_coverage_v2.clear()
    if menu_choice == "17. Facility Assessment & NQAS Readiness":
        # Evidence tab is loaded lazily inside Module 17 (not a
        # boot tab, so a missing tab never blocks the module);
        # manual Sync refetches it. No TTL.
        tab_gens = dict(st.session_state.get(
            "_tab_sync_generations", {}))
        tab_gens["nqas_evidence"] = tab_gens.get("nqas_evidence", 0) + 1
        tab_gens["ifa_inventory"] = tab_gens.get("ifa_inventory", 0) + 1
        st.session_state["_tab_sync_generations"] = tab_gens
    if menu_choice == "5. HBNC Newborn Visit":
        # Registry/contacts/import tabs load lazily inside Module 5;
        # manual Sync and every Module 5 save/import/migration clear
        # the SHARED newborn cache so other logins (ANM queue after
        # Admin import) refetch too. No TTL.
        _nb_load_tab.clear()
        tab_gens = dict(st.session_state.get(
            "_tab_sync_generations", {}))
        for _nb_tab in ("newborn_registry", "newborn_contacts",
                        "newborn_import_log", "hbnc_screenings",
                        "hbnc_telephonic"):
            tab_gens[_nb_tab] = tab_gens.get(_nb_tab, 0) + 1
        st.session_state["_tab_sync_generations"] = tab_gens
    if menu_choice == CLIN_MENU:
        # Module 15 tabs load lazily inside the module; manual
        # Sync and every Module 15 save clear the SHARED cache
        # so other logins refetch. No TTL.
        _clin_load_tab.clear()
        get_cmtc_referral_df.clear()
    if menu_choice == CMTC_MENU:
        _cmtc_clear_caches()
    if menu_choice == "1. Daily Tour Plan":
        # State Review dashboard reads both CMTC registers; manual Sync
        # on Module 1 refetches them. No TTL anywhere.
        get_cmtc_referral_df.clear()
        get_cmtc_admissions_df.clear()
        # Visit Briefing lazy tabs + tour table refresh on manual Sync.
        tab_gens = dict(st.session_state.get("_tab_sync_generations", {}))
        for _brief_tab in ("hbnc_screenings", "4d_list"):
            tab_gens[_brief_tab] = tab_gens.get(_brief_tab, 0) + 1
        st.session_state["_tab_sync_generations"] = tab_gens
        _tour_load_cached.clear()

def load_module_data(menu_choice):
    """Load only the worksheets the selected module needs, then apply
    the selected/locked team filter to the alias frames."""
    global df_4d, df_directory, df_aw_contacts, df_staff
    global df_aw_master, df_all_students, df_q_perf, df_q_loc
    global df_q_demo, df_team_4d, df_aw, df_students, df_schools
    global df_facility_mapping
    for var_name in MODULE_TABS.get(menu_choice, ()):
        tab_name = TAB_SOURCES[var_name]
        df_tab, load_error = load_tab(
            tab_name,
            _sync_generation=_tab_sync_generation(tab_name),
        )
        globals()[var_name] = df_tab
        if load_error:
            _report_load_error(f"tab:{tab_name}", f"tab '{tab_name}'", load_error)
        elif df_tab.empty:
            st.info(f"ℹ️ Tab '{tab_name}' loaded successfully but has no rows yet.")
        _check_tab_schema(var_name, tab_name, df_tab)
    df_aw = df_aw_master
    df_students = df_all_students
    df_schools = df_directory
    if selected_team in ("TEAM-1240315", "TEAM-1240309"):
        try:
            if not df_aw.empty:
                team_col_aw = [c for c in df_aw.columns if 'team' in str(c).strip().lower()][0]
                df_aw = df_aw[df_aw[team_col_aw].astype(str).str.strip().str.upper() == selected_team]
            if not df_students.empty:
                team_col_stu = [c for c in df_students.columns if 'team' in str(c).strip().lower()][0]
                df_students = df_students[df_students[team_col_stu].astype(str).str.strip().str.upper() == selected_team]
        except IndexError:
            st.sidebar.error("⚠️ Could not find the 'TEAM' column in one of the master sheets. Please check your Google Sheet headers!")

# ==========================================
# SIDEBAR NAVIGATION (login foundation v1)
# Menu is filtered by preset; the selected module is re-checked in
# code below, so hiding a menu item is not the only protection.
# Team staff are locked to their team; Super Admin / THO / Viewer
# may switch teams. Manual Sync behaviour is unchanged, no TTL.
# ==========================================

@st.cache_data(max_entries=1)
def get_today_stats():
    try:
        today_str = str(datetime.date.today())
        aw_df, sch_df, _ = get_daily_logs()

        def count_today(df):
            if df.empty: return 0
            date_col = next((c for c in df.columns if 'date' in str(c).lower()), None)
            if not date_col: return 0
            return len(df[df[date_col].astype(str).str.contains(today_str)])

        return count_today(aw_df) + count_today(sch_df)
    except Exception as e:
        _report_load_error("today_stats", "Screened Today counter", str(e))
        return 0

st.sidebar.markdown("### 🏛️ RBSK Team Portal")
st.sidebar.write(
    f"👤 **{current_user.get('full_name', '')}** "
    f"({current_user.get('username', '')})")
st.sidebar.write(
    f"Role: {current_user.get('preset', '')} | "
    f"Team: {current_user.get('team', '')}")
if current_user.get("legacy"):
    st.sidebar.warning(
        "⚠️ Emergency shared-password login. "
        "Please use personal login.")
st.sidebar.divider()

_locked_team = _auth_locked_team(current_user)
if _auth_can_switch_team(current_user):
    team_options = ["TEAM-1240315", "TEAM-1240309",
                    "District Admin (All Teams)"]
    selected_team = st.sidebar.selectbox(
        "🏥 Select Active Team:", team_options, index=2)
elif _locked_team:
    selected_team = _locked_team
    st.sidebar.info(f"🏥 Your team: {_locked_team} (locked)")
else:
    selected_team = str(current_user.get("team", ""))
st.sidebar.divider()

if st.sidebar.button("🔄 Sync Latest Cloud Data", type="primary",
                     use_container_width=True):
    clear_module_caches(
        st.session_state.get("_last_menu", "1. Daily Tour Plan"))
    st.toast("✅ Current module data synced!", icon="🔄")
    time.sleep(0.5)
    st.rerun()

st.sidebar.divider()
st.sidebar.title("🩺 RBSK Menu")

# Filled after the menu choice below; placeholder keeps the counter
# in its usual sidebar position. CMTC keeps its old light sidebar.
today_stats_placeholder = (
    st.sidebar.empty()
    if current_user.get("preset") != "CMTC" else None)

menu_options = _auth_allowed_modules(current_user)
if not menu_options:
    st.error("No modules are assigned to your account. "
             "Please inform Dr Nihar.")
    st.stop()

menu = st.sidebar.radio("Go to:", menu_options)
if not _auth_can_open(current_user, menu):
    st.error("🚫 You do not have access to this module.")
    st.stop()
st.session_state["_last_menu"] = menu
_auth_audit("module_opened", module=menu)
_auth_flush_audit()

# Lazy-load: fetch only this module's worksheets (CMTC: none of the
# boot tabs; Module 16 fetches cmtc_admissions itself).
load_module_data(menu)

if today_stats_placeholder is not None:
    today_total = get_today_stats()
    today_stats_placeholder.markdown(f"""
    <div style="background-color: #1e293b; padding: 15px; border-radius: 10px; border-left: 5px solid #10b981; margin-bottom: 20px; box-shadow: 0 2px 4px rgba(0,0,0,0.1);">
        <p style="margin: 0; color: #94a3b8; font-size: 14px; text-transform: uppercase; letter-spacing: 1px;">📅 Screened Today</p>
        <h2 style="margin: 5px 0 0 0; color: #ffffff; font-size: 28px;">
            {today_total} <span style="font-size: 14px; color: #10b981; font-weight: normal;">Children</span>
        </h2>
    </div>
    """, unsafe_allow_html=True)

st.sidebar.markdown("---")
if st.sidebar.button("🔓 Logout"):
    _auth_audit("logout", module=menu)
    _auth_flush_audit()
    for key in list(st.session_state.keys()):
        del st.session_state[key]
    st.rerun()
# ==========================================
# MODULE 18: USER ACTIVITY (Super Admin only, login foundation v1)
# ==========================================
if menu == AUTH_ACTIVITY_MODULE:
    if current_user.get("preset") != "Super Admin":
        st.error("🚫 Admin only.")
        st.stop()
    render_user_activity()

# ==========================================
# MODULE 1: THE EXECUTIVE DASHBOARD & TOUR PLAN
# ==========================================
elif menu == "1. Daily Tour Plan":
    render_header("Executive Dashboard", "Live team overview and daily screening stats", "📊", "#3b82f6")

    # View selector, NOT st.tabs: Streamlit executes every tab's
    # code on every rerun, so the heavy State Review dashboard
    # (daily-log loads, charts, exports) ran behind the tour tab,
    # causing the continuous spinner and content bleed below.
    # Only the selected view's code runs now.
    _m1_views = _m1_allowed_views(
        _auth_can_view_state_review(current_user))
    if len(_m1_views) > 1:
        _m1_view = st.radio(
            "Module 1 view", _m1_views, horizontal=True,
            key="m1_view", label_visibility="collapsed")
    else:
        _m1_view = _m1_views[0]

    if _m1_view == "📅 Daily Tour Plan":
        render_tour_plan_tab(current_user, selected_team)
    elif _auth_can_view_state_review(current_user):
        st.subheader("🏆 State Review Dashboard — Visavadar Block")
        st.caption(
            "One ready-to-print dashboard. Achieved = each child counted "
            "ONCE (name + DOB + institution) in the selected period; total "
            "screening entries are shown separately. Old free-text disease "
            "names are auto-cleaned here only — the Google Sheet is not changed."
        )

        # ---------- Period selector (default current FY) ----------
        _today = datetime.date.today()
        _fy_start_year = _today.year if _today.month >= 4 else _today.year - 1
        _period_options = [
            f"FY {_fy_start_year}-{str(_fy_start_year + 1)[-2:]} (1 Apr {_fy_start_year} – 31 Mar {_fy_start_year + 1})",
            f"FY {_fy_start_year - 1}-{str(_fy_start_year)[-2:]} (1 Apr {_fy_start_year - 1} – 31 Mar {_fy_start_year})",
            "All time",
            "Custom range",
        ]
        _pc1, _pc2 = st.columns([2, 2])
        with _pc1:
            _period_choice = st.selectbox("📅 Period", _period_options, index=0, key="sr_period")
        if _period_choice == _period_options[0]:
            _p_start, _p_end = datetime.date(_fy_start_year, 4, 1), datetime.date(_fy_start_year + 1, 3, 31)
        elif _period_choice == _period_options[1]:
            _p_start, _p_end = datetime.date(_fy_start_year - 1, 4, 1), datetime.date(_fy_start_year, 3, 31)
        elif _period_choice == "All time":
            _p_start, _p_end = datetime.date(2000, 1, 1), datetime.date(2100, 12, 31)
        else:
            with _pc2:
                _custom = st.date_input(
                    "Custom start – end",
                    [datetime.date(_fy_start_year, 4, 1), _today],
                    key="sr_custom_range",
                )
            if isinstance(_custom, (list, tuple)) and len(_custom) == 2:
                _p_start, _p_end = _custom
            else:
                _p_start, _p_end = datetime.date(_fy_start_year, 4, 1), _today
        _period_label = _period_choice if _period_choice != "Custom range" else f"{_p_start} to {_p_end}"

        def _in_period(dates):
            return (dates.dt.date >= _p_start) & (dates.dt.date <= _p_end)

        # ---------- Targets (master rosters) ----------
        def _target_counts(df_master):
            counts = {}
            if df_master is None or df_master.empty:
                return counts
            team_col = next((c for c in df_master.columns if "team" in str(c).lower()), None)
            if not team_col:
                return counts
            for val in df_master[team_col].astype(str):
                team = _sr_normalize_team(val)
                counts[team] = counts.get(team, 0) + 1
            return counts

        def _institution_team_map(df_master, inst_candidates):
            mapping, conflicts = {}, 0
            if df_master is None or df_master.empty:
                return mapping, conflicts
            team_col = next((c for c in df_master.columns if "team" in str(c).lower()), None)
            inst_col = next((c for c in df_master.columns
                             if str(c).strip().lower() in inst_candidates), None)
            if not team_col or not inst_col:
                return mapping, conflicts
            for inst, team_val in zip(df_master[inst_col].astype(str),
                                      df_master[team_col].astype(str)):
                key = _sr_norm_text(inst)
                team = _sr_normalize_team(team_val)
                if not key or team == "UNASSIGNED":
                    continue
                if key in mapping and mapping[key] != team:
                    conflicts += 1  # same institution under both teams
                    continue
                mapping[key] = team
            return mapping, conflicts

        _aw_targets = _target_counts(df_aw_master)
        _sch_targets = _target_counts(df_all_students)
        _aw_map, _aw_conflicts = _institution_team_map(df_aw_master, {"awc name"})
        _sch_map, _sch_conflicts = _institution_team_map(df_all_students, {"school"})

        # ---------- Achieved: unique children in period ----------
        _aw_logs, _sch_logs, _combined_logs = get_daily_logs()
        _quality = {"entries_total": 0, "entries_period": 0, "bad_dates": 0,
                    "outside_period": 0}

        def _prepare_logs(df_logs, location, inst_col_name, name_col_name, team_map):
            """Return period-filtered frame with Team + ChildKey columns."""
            if df_logs is None or df_logs.empty:
                return pd.DataFrame()
            df = df_logs.copy()
            df.columns = [str(c).strip() for c in df.columns]
            date_col = next((c for c in df.columns if "date" in c.lower()), None)
            inst_col = inst_col_name if inst_col_name in df.columns else next(
                (c for c in df.columns if any(k in c.lower()
                 for k in ("institute", "institution", "school", "awc"))), None)
            name_col = name_col_name if name_col_name in df.columns else next(
                (c for c in df.columns if "name" in c.lower()), None)
            dob_col = next((c for c in df.columns if c.strip().lower() == "dob"), None)
            if not date_col or not inst_col or not name_col:
                return pd.DataFrame()
            _quality["entries_total"] += len(df)
            dates = _sr_parse_dates(df[date_col])
            _quality["bad_dates"] += int(dates.isna().sum())
            keep = dates.notna() & _in_period(dates)
            _quality["outside_period"] += int((dates.notna() & ~_in_period(dates)).sum())
            df = df[keep].copy()
            df["_date"] = dates[keep]
            _quality["entries_period"] += len(df)
            df["Location_Type"] = location
            # Entry source: rows before Entry_Source existed are
            # 'Screened (source not recorded)'. Absent rows are
            # follow-up, NOT achieved.
            if "Entry_Source" in df.columns:
                _src_vals = df["Entry_Source"].astype(str)
            else:
                _src_vals = [""] * len(df)
            _status_vals = (df["Status"].astype(str)
                            if "Status" in df.columns
                            else [""] * len(df))
            df["_source"] = [
                (_m2_record_source(location)
                 if _m2_source_label(v, st_) in M2_RECORD_SOURCES
                 else _m2_source_label(v, st_))
                for v, st_ in zip(_src_vals, _status_vals)]
            df["_inst"] = df[inst_col].astype(str)
            df["_name"] = df[name_col].astype(str)
            df["Team"] = df["_inst"].map(lambda v: team_map.get(_sr_norm_text(v), "UNASSIGNED"))
            dob_vals = df[dob_col].astype(str) if dob_col else [""] * len(df)
            df["ChildKey"] = [
                _sr_child_key(n, d, i) if _sr_norm_text(n) else f"row|{location}|{idx}"
                for idx, (n, d, i) in enumerate(zip(df["_name"], dob_vals, df["_inst"]))
            ]
            return df

        _aw_all_period = _prepare_logs(_aw_logs, "Anganwadi", "Institute", "Child Name", _aw_map)
        _sch_all_period = _prepare_logs(_sch_logs, "School", "Institution", "Student Name", _sch_map)
        def _covered_only(_f):
            if _f is None or _f.empty or "_source" not in _f.columns:
                return _f
            return _f[_f["_source"].isin(
                [M2_SOURCE_PRESENT, M2_SOURCE_UNKNOWN]
                + list(M2_RECORD_SOURCES))].copy()
        _aw_period = _covered_only(_aw_all_period)
        _sch_period = _covered_only(_sch_all_period)
        _source_split = {}
        for _f in (_aw_period, _sch_period):
            if _f is not None and not _f.empty:
                for _src_name, _grp in _f.groupby("_source"):
                    _source_split[_src_name] = _source_split.get(
                        _src_name, 0) + int(_grp["ChildKey"].nunique())
        _absent_followup_unique = 0
        for _f in (_aw_all_period, _sch_all_period):
            if _f is not None and not _f.empty:
                _abs = _f[_f["_source"] == M2_SOURCE_ABSENT]
                _absent_followup_unique += int(
                    _abs["ChildKey"].nunique()) if not _abs.empty else 0
        _period_frames = [f for f in (_aw_period, _sch_period) if not f.empty]
        _period_df = (pd.concat(_period_frames, ignore_index=True)
                      if _period_frames else pd.DataFrame())

        def _unique_count(df):
            return int(df["ChildKey"].nunique()) if not df.empty else 0

        _teams = sorted({t for t in list(_aw_targets) + list(_sch_targets)
                         if t != "UNASSIGNED"})
        _matrix_rows = []
        for team in _teams:
            aw_t, sch_t = _aw_targets.get(team, 0), _sch_targets.get(team, 0)
            aw_a = _unique_count(_aw_period[_aw_period["Team"] == team]) if not _aw_period.empty else 0
            sch_a = _unique_count(_sch_period[_sch_period["Team"] == team]) if not _sch_period.empty else 0
            tot_t, tot_a = aw_t + sch_t, aw_a + sch_a
            _aw_s = _sr_coverage_stats(aw_t, aw_a)
            _sch_s = _sr_coverage_stats(sch_t, sch_a)
            # Pending/excess are summed per location: AW excess beyond
            # roster must NOT cancel School children still pending.
            _tot_pending = _aw_s["pending"] + _sch_s["pending"]
            _tot_excess = _aw_s["excess"] + _sch_s["excess"]
            _tot_capped = _aw_s["capped_screened"] + _sch_s["capped_screened"]
            _matrix_rows.append({
                "Team": team,
                "AW Target": aw_t, "AW Screened (unique)": aw_a,
                "AW Pending": _aw_s["pending"], "AW Excess": _aw_s["excess"],
                "AW % (capped)": _aw_s["capped_pct"],
                "School Target": sch_t, "School Screened (unique)": sch_a,
                "School Pending": _sch_s["pending"],
                "School Excess": _sch_s["excess"],
                "School % (capped)": _sch_s["capped_pct"],
                "Total Target": tot_t, "Total Screened (unique)": tot_a,
                "Total Pending": _tot_pending, "Total Excess": _tot_excess,
                "Coverage % (capped)": round(_tot_capped / tot_t * 100, 1) if tot_t else 0.0,
            })
        _df_matrix = pd.DataFrame(_matrix_rows)
        _unassigned_aw = _unique_count(_aw_period[_aw_period["Team"] == "UNASSIGNED"]) if not _aw_period.empty else 0
        _unassigned_sch = _unique_count(_sch_period[_sch_period["Team"] == "UNASSIGNED"]) if not _sch_period.empty else 0
        _unassigned_unique = _unassigned_aw + _unassigned_sch
        _total_target = int(_df_matrix["Total Target"].sum()) if not _df_matrix.empty else 0
        _assigned_unique = int(_df_matrix["Total Screened (unique)"].sum()) if not _df_matrix.empty else 0
        _screened_unique_all = _unique_count(_period_df)
        _coverage_raw = round(_assigned_unique / _total_target * 100, 1) if _total_target else 0.0
        # Capped coverage: excess beyond roster (per team/location) does
        # not inflate coverage or cancel pending children elsewhere.
        _excess_total = int(_df_matrix["Total Excess"].sum()) if not _df_matrix.empty else 0
        _capped_screened = _assigned_unique - _excess_total
        _coverage = round(_capped_screened / _total_target * 100, 1) if _total_target else 0.0
        _pending = int(_df_matrix["Total Pending"].sum()) if not _df_matrix.empty else 0

        # ---------- KPI row ----------
        st.markdown(f"#### 🎯 Coverage — {_period_label}")
        _k1, _k2, _k3, _k4, _k5, _k6 = st.columns(6)
        _k1.metric("🎯 Total Target", f"{_total_target:,}")
        _k2.metric("✅ Screened (unique children)", f"{_assigned_unique:,}",
                   help="Team-assigned unique children. Unassigned shown below.")
        _k3.metric("📈 Coverage % (capped)", f"{_coverage}%",
                   help=f"Raw screened/target = {_coverage_raw}%. Capped at "
                        "100% per team/location so excess beyond roster does "
                        "not inflate coverage.")
        _k4.metric("⏳ Pending", f"{_pending:,}",
                   help="Target children not yet screened, summed per "
                        "team/location. Excess elsewhere does not cancel them.")
        _k5.metric("➕ Excess beyond roster", f"{_excess_total:,}",
                   help="Unique screened above current roster target. Roster "
                        "may be incomplete/outdated, or non-roster/new "
                        "children were screened. Shown, not hidden.")
        _k6.metric("🧾 Screening entries (period)", f"{_quality['entries_period']:,}",
                   help="All entries incl. repeat screenings of same child.")
        _source_caption = (
            "Source split (unique children): Screened - Present "
            "{:,} | Screened - AWW Record {:,} | Screened - "
            "School Record {:,} | Screened (source not recorded) "
            "{:,} - rows from before entry source was recorded, "
            "counted covered. Pending is the official remainder."
            .format(_source_split.get(M2_SOURCE_PRESENT, 0),
                    _source_split.get(M2_SOURCE_AWW, 0),
                    _source_split.get(M2_SOURCE_SCHOOL, 0),
                    _source_split.get(M2_SOURCE_UNKNOWN, 0)))
        if _m2_preset(current_user) not in ("THO", "Viewer"):
            _source_caption += (
                " Absent follow-up ({:,} unique, internal revisit "
                "planning) is not counted as screened and is not a "
                "performance headline.".format(_absent_followup_unique))
        st.caption(_source_caption)
        if _excess_total:
            st.info(
                f"ℹ️ {_excess_total:,} unique children were screened above the "
                "current roster target (excess beyond roster, mainly "
                "Anganwadi). Coverage above is capped at 100% per "
                "team/location; true screened count is unchanged. This "
                "usually means the AW roster is incomplete/outdated or "
                "non-roster/newborn children were screened — update the "
                "roster to remove the excess."
            )
        if _unassigned_unique:
            st.warning(
                f"⚠️ {_unassigned_unique:,} unique children screened "
                f"(AW {_unassigned_aw:,}, School {_unassigned_sch:,}) could not be "
                "matched to a team because the institution name in daily logs does "
                "not match the master roster. They are NOT in coverage % above and "
                "are shown as UNASSIGNED in the matrix — fix institution spelling "
                "to assign them."
            )

        st.markdown("#### 👥 Team-wise Coverage Matrix (Anganwadi + School)")
        _matrix_display = _df_matrix.copy()
        if not _matrix_display.empty:
            _total_row = {"Team": "TOTAL (assigned)"}
            for col in _matrix_display.columns[1:]:
                if "%" in col:
                    continue
                _total_row[col] = int(_matrix_display[col].sum())
            _aw_tot = _sr_coverage_stats(_total_row["AW Target"],
                                         _total_row["AW Screened (unique)"])
            _sch_tot = _sr_coverage_stats(_total_row["School Target"],
                                          _total_row["School Screened (unique)"])
            _total_row["AW % (capped)"] = _aw_tot["capped_pct"]
            _total_row["School % (capped)"] = _sch_tot["capped_pct"]
            _total_row["Coverage % (capped)"] = _coverage
            _matrix_display = pd.concat(
                [_matrix_display, pd.DataFrame([_total_row])], ignore_index=True)
        if _unassigned_unique:
            _matrix_display = pd.concat([_matrix_display, pd.DataFrame([{
                "Team": "UNASSIGNED (institution not matched)",
                "AW Screened (unique)": _unassigned_aw,
                "School Screened (unique)": _unassigned_sch,
                "Total Screened (unique)": _unassigned_unique,
            }])], ignore_index=True)
        st.dataframe(_matrix_display.fillna("—"), hide_index=True, use_container_width=True)

        # Official institution coverage aggregate (THO/Admin):
        # current-cycle cards by category, no absent, no entry.
        try:
            st.markdown("#### 🏫 Institution Coverage (official, current cycle)")
            _tho_rows = []
            for _cat_label, _master_f, _logs_f in (
                    ("👶 Anganwadi", df_aw_master, _aw_logs),
                    ("🏫 Schools", df_all_students, _sch_logs)):
                _built = _cov_build(
                    _cov_roster_from_frame(_master_f, _cat_label),
                    _cov_logs_from_frame(_logs_f, _cat_label),
                    _cat_label, allowed_teams=None)
                _s = _cov_summary(_built["rows"], _cat_label)
                _tho_rows.append({
                    "Category": _cat_label,
                    "Cycle": _built["current_label"],
                    "Institutions": _s["institutions"],
                    "Complete": _s["complete"],
                    "Partial": _s["partial"],
                    "Not visited": _s["not_visited"],
                    "Target": _s["target"],
                    "Covered": _s["covered"],
                    "Pending": _s["pending"],
                    "Coverage %": _s["coverage_pct"],
                    "Cycle 1 % (AW)": (_s["cycle1_pct"]
                                        if "Anganwadi" in _cat_label
                                        else "—"),
                    "Both cycles (AW)": (
                        _s["institutions_both_cycles"]
                        if "Anganwadi" in _cat_label else "—"),
                    "+New/Excess": _s["excess"]})
            st.dataframe(pd.DataFrame(_tho_rows), hide_index=True,
                         use_container_width=True)
            st.caption("Official aggregate only: absent follow-up "
                       "stays internal to the teams.")
        except Exception as _tho_err:
            st.caption(f"Institution coverage aggregate unavailable: {_tho_err}")

        # Small executive charts
        try:
            import plotly.express as px
            _ch1, _ch2 = st.columns(2)
            with _ch1:
                if not _df_matrix.empty:
                    _fig_cov = px.bar(
                        _df_matrix.melt(id_vars="Team",
                                        value_vars=["Total Target", "Total Screened (unique)"],
                                        var_name="Metric", value_name="Children"),
                        x="Team", y="Children", color="Metric", barmode="group",
                        title="Target vs Screened (unique) by Team",
                        color_discrete_map={"Total Target": "#94a3b8",
                                            "Total Screened (unique)": "#10b981"})
                    st.plotly_chart(_fig_cov, use_container_width=True)
            with _ch2:
                _loc_df = pd.DataFrame({
                    "Location": ["Anganwadi", "School"],
                    "Unique children": [_unique_count(_aw_period), _unique_count(_sch_period)],
                })
                if _loc_df["Unique children"].sum() > 0:
                    _fig_loc = px.pie(_loc_df, values="Unique children", names="Location",
                                      hole=0.4, title="Screened (unique) by Location",
                                      color_discrete_sequence=["#10b981", "#3b82f6"])
                    _fig_loc.update_traces(textposition="inside", textinfo="percent+label")
                    st.plotly_chart(_fig_loc, use_container_width=True)
        except Exception:
            pass  # charts are decorative; tables carry the numbers
        st.divider()

        # ---------- SAM / MAM: detected vs CMTC admitted ----------
        st.markdown("#### ⚖️ Nutrition: SAM / MAM Detected & CMTC Admissions")
        _sam_rows = []
        try:
            _df_ref = get_cmtc_referral_df()
            if _df_ref is not None and not _df_ref.empty:
                _df_ref = _df_ref.copy()
                _df_ref.columns = [str(c).strip() for c in _df_ref.columns]
                _ref_dates = (_sr_parse_dates(_df_ref["Date"])
                              if "Date" in _df_ref.columns else pd.Series([pd.NaT] * len(_df_ref)))
                _ref_period = _df_ref[_ref_dates.notna() & _in_period(_ref_dates)].copy()
                _ref_bad_dates = int(_ref_dates.isna().sum())
            else:
                _ref_period, _ref_bad_dates = pd.DataFrame(), 0
        except Exception:
            _ref_period, _ref_bad_dates = pd.DataFrame(), 0
        try:
            _df_adm = get_cmtc_admissions_df()
            if _df_adm is not None and not _df_adm.empty:
                _df_adm = _df_adm.copy()
                _df_adm.columns = [str(c).strip() for c in _df_adm.columns]
                _adm_dates = (_sr_parse_dates(_df_adm["Admission Date"])
                              if "Admission Date" in _df_adm.columns
                              else pd.Series([pd.NaT] * len(_df_adm)))
                _adm_period = _df_adm[_adm_dates.notna() & _in_period(_adm_dates)].copy()
            else:
                _adm_period = pd.DataFrame()
        except Exception:
            _adm_period = pd.DataFrame()

        for _label in ("SAM", "MAM"):
            _detected = _counselled = _recovered = _pending_fu = _adm_date_filled = 0
            if not _ref_period.empty and "Status" in _ref_period.columns:
                _sub = _ref_period[_ref_period["Status"].astype(str).str.strip().str.upper() == _label]
                _detected = len(_sub)
                if "Current Status" in _sub.columns:
                    _cur = _sub["Current Status"].astype(str).str.strip().str.lower()
                    _counselled = int((_cur == "counselled").sum())
                    _recovered = int(_cur.isin(["recovered", "discharged"]).sum())
                    _pending_fu = int((_cur == "").sum())
                if "Admission Date" in _sub.columns:
                    _adm_date_filled = int(_sub["Admission Date"].astype(str).str.strip()
                                           .replace({"nan": "", "None": ""}).ne("").sum())
            _admitted_total = _currently = _discharged = 0
            if not _adm_period.empty and "Diagnosis" in _adm_period.columns:
                _asub = _adm_period[_adm_period["Diagnosis"].astype(str).str.strip().str.upper() == _label]
                _admitted_total = len(_asub)
                if "Status" in _asub.columns:
                    _ast = _asub["Status"].astype(str).str.strip().str.lower()
                    _currently = int((_ast == "admitted").sum())
                    _discharged = int(_ast.str.contains("discharg").sum())
            _sam_rows.append({
                "Category": _label,
                "Detected (referral register)": _detected,
                "Counselled": _counselled,
                "Recovered / Discharged (referral)": _recovered,
                "Pending follow-up (blank status)": _pending_fu,
                "Admission date filled (referral)": _adm_date_filled,
                "Admitted in CMTC (admissions register)": _admitted_total,
                "Currently admitted": _currently,
                "Discharged (admissions)": _discharged,
            })
        _df_sam = pd.DataFrame(_sam_rows)
        st.dataframe(_df_sam, hide_index=True, use_container_width=True)
        st.caption(
            "Detected/counselled/recovered come from cmtc_referral; admitted counts "
            "come from the separate cmtc_admissions register. The two registers have "
            "no common ID, so 'pending admission' is not calculated by subtraction — "
            "that would be a false number. Blank Current Status = pending follow-up."
            + (f" {_ref_bad_dates} referral rows have no readable date and are excluded "
               "from period counts." if _ref_bad_dates else "")
        )
        st.divider()

        # ---------- 4D: normalized conditions ----------
        st.markdown("#### 🦠 4D Analysis (old free-text names auto-cleaned)")
        _cond_records = []  # one row per unique child + condition
        _seen_child_cond = set()
        _birth_defect_rows = []
        if not _period_df.empty and "Diseases" in _period_df.columns:
            for _, _row in _period_df.iterrows():
                for _cond in _sr_split_diseases(_row.get("Diseases", "")):
                    _key = (_row["ChildKey"], _cond)
                    if _key in _seen_child_cond:
                        continue
                    _seen_child_cond.add(_key)
                    _cond_records.append({
                        "Condition": _cond,
                        "Category": _sr_category_of(_cond),
                        "Team": _row["Team"],
                        "Location": _row["Location_Type"],
                        "ChildKey": _row["ChildKey"],
                    })
                    if _sr_is_major_defect(_cond):
                        _birth_defect_rows.append({
                            "Child Name": _row.get("_name", ""),
                            "DOB": str(_row.get("DOB", "")),
                            "Gender": str(_row.get("Gender", "")),
                            "Institution": _row.get("_inst", ""),
                            "Team": _row["Team"],
                            "Condition": _cond,
                            "Contact": str(_row.get("Contact Number", "")),
                            "Screening Date": _row["_date"].strftime("%d-%m-%Y")
                            if pd.notna(_row.get("_date")) else "",
                        })
        _df_cond = pd.DataFrame(_cond_records)
        _children_with_condition = int(_df_cond["ChildKey"].nunique()) if not _df_cond.empty else 0
        st.metric("Children with ≥1 condition (unique, period)", f"{_children_with_condition:,}")

        _cat_order = ["Defect", "Deficiency", "Disease", "Delay", "Other"]
        if not _df_cond.empty:
            _df_cat = (_df_cond.groupby("Category")
                       .agg(**{"Child-condition count": ("ChildKey", "count"),
                               "Unique children": ("ChildKey", "nunique")})
                       .reindex([c for c in _cat_order if c in set(_df_cond["Category"])])
                       .reset_index())
        else:
            _df_cat = pd.DataFrame(columns=["Category", "Child-condition count", "Unique children"])
        st.markdown("**4D Category Summary**")
        st.dataframe(_df_cat, hide_index=True, use_container_width=True)

        if not _df_cond.empty:
            _pivot = pd.crosstab(_df_cond["Condition"], _df_cond["Team"])
            for _t in _teams + ["UNASSIGNED"]:
                if _t not in _pivot.columns:
                    _pivot[_t] = 0
            _pivot = _pivot[_teams + ["UNASSIGNED"]]
            _pivot["Total"] = _pivot.sum(axis=1)
            _pivot = _pivot.sort_values("Total", ascending=False).reset_index()
            _pivot.insert(1, "Category", _pivot["Condition"].map(_sr_category_of))
        else:
            _pivot = pd.DataFrame(columns=["Condition", "Category"] + _teams + ["UNASSIGNED", "Total"])
        _pivot_mapped = (_pivot[~_pivot["Condition"].str.startswith("[Other] Unmapped:")]
                         if not _pivot.empty else _pivot)
        st.markdown("**Top 30 conditions (normalized) × Team** — unique children per condition")
        st.dataframe(_pivot_mapped.head(30), hide_index=True, use_container_width=True)
        with st.expander("📋 Full condition table (appendix, incl. unmapped)"):
            st.dataframe(_pivot, hide_index=True, use_container_width=True)

        _unmapped = _pivot[_pivot["Condition"].str.startswith("[Other] Unmapped:")] \
            if not _pivot.empty else pd.DataFrame()
        if not _unmapped.empty:
            with st.expander(f"🔍 Unmapped old names ({len(_unmapped)}) — review & tell Muse to add mapping"):
                st.dataframe(_unmapped[["Condition", "Total"]], hide_index=True,
                             use_container_width=True)
        try:
            import plotly.express as px
            if not _pivot.empty:
                _top10 = _pivot.head(10).iloc[::-1]
                _fig_dis = px.bar(_top10, x="Total", y="Condition", orientation="h",
                                  title="Top 10 Conditions (unique children)",
                                  color="Total", color_continuous_scale="Reds")
                st.plotly_chart(_fig_dis, use_container_width=True)
        except Exception:
            pass
        st.divider()

        # ---------- Major birth defects line list ----------
        st.markdown("#### 🚨 Major Birth Defects — Line List")
        _df_birth = pd.DataFrame(_birth_defect_rows)
        if not _df_birth.empty:
            _df_birth = _df_birth.drop_duplicates(
                subset=["Child Name", "DOB", "Institution", "Condition"])
            st.dataframe(_df_birth, hide_index=True, use_container_width=True)
        else:
            st.success("No major birth defects recorded in this period.")
        st.divider()

        # ---------- Data quality ----------
        with st.expander("🧹 Data-quality notes (why numbers differ from old tabs)"):
            st.write(
                f"- Screening entries total in logs: {_quality['entries_total']:,}; "
                f"in selected period: {_quality['entries_period']:,}; "
                f"outside period: {_quality['outside_period']:,}; "
                f"unreadable dates excluded: {_quality['bad_dates']:,}.\n"
                f"- Unique children screened in period (incl. unassigned): "
                f"{_screened_unique_all:,}; repeat entries removed from coverage: "
                f"{max(_quality['entries_period'] - _screened_unique_all, 0):,}.\n"
                f"- Unassigned unique children: {_unassigned_unique:,} "
                "(institution name mismatch; shown, not hidden).\n"
                f"- Institutions appearing under both teams in master rosters: "
                f"AW {_aw_conflicts}, School {_sch_conflicts} rows ignored for mapping "
                "(first team kept).\n"
                "- Coverage % (capped) = min(screened, target) per "
                "team/location ÷ target; raw screened/target is shown in "
                "KPI help/Excel. Pending = sum of per-location pending; "
                "Excess beyond roster = screened above target, shown "
                "separately and never used to cancel pending children."
            )

        # ---------- Downloads: Excel / CSV / full PDF ----------
        st.markdown("#### 🖨️ Download State Review Report")
        _dl1, _dl2, _dl3 = st.columns(3)
        with _dl1:
            try:
                _xlsx_buf = BytesIO()
                with pd.ExcelWriter(_xlsx_buf, engine="openpyxl") as _writer:
                    pd.DataFrame([
                        {"Item": "Period", "Value": _period_label},
                        {"Item": "Total Target", "Value": _total_target},
                        {"Item": "Screened unique (assigned)", "Value": _assigned_unique},
                        {"Item": "Screened unique (incl. unassigned)", "Value": _screened_unique_all},
                        {"Item": "Coverage % (capped)", "Value": _coverage},
                        {"Item": "Coverage % (raw screened/target)", "Value": _coverage_raw},
                        {"Item": "Pending (per team/location sum)", "Value": _pending},
                        {"Item": "Excess beyond roster", "Value": _excess_total},
                        {"Item": "Screening entries in period", "Value": _quality["entries_period"]},
                        {"Item": "Unassigned unique", "Value": _unassigned_unique},
                    ]).to_excel(_writer, sheet_name="KPI", index=False)
                    _matrix_display.to_excel(_writer, sheet_name="Team Matrix", index=False)
                    _df_sam.to_excel(_writer, sheet_name="SAM-MAM", index=False)
                    _df_cat.to_excel(_writer, sheet_name="4D Category", index=False)
                    _pivot.to_excel(_writer, sheet_name="4D Condition x Team", index=False)
                    (_unmapped if not _unmapped.empty else
                     pd.DataFrame(columns=["Condition", "Total"])).to_excel(
                        _writer, sheet_name="Unmapped (full list)", index=False)
                    (_df_birth if not _df_birth.empty else
                     pd.DataFrame(columns=["Child Name", "Condition"])).to_excel(
                        _writer, sheet_name="Birth Defects", index=False)
                st.download_button(
                    "⬇️ Excel (all sections)", data=_xlsx_buf.getvalue(),
                    file_name=f"State_Review_{_today.isoformat()}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True)
            except Exception as _e:
                st.caption(f"Excel export unavailable: {_e}")
        with _dl2:
            st.download_button(
                "⬇️ CSV (team matrix)",
                data=_matrix_display.to_csv(index=False).encode("utf-8"),
                file_name=f"State_Review_Matrix_{_today.isoformat()}.csv",
                mime="text/csv", use_container_width=True)
        with _dl3:
            if st.button("📄 Generate Full PDF Report", type="primary",
                         use_container_width=True):
                try:
                    from fpdf import FPDF
                    import base64

                    def _pdf_text(v):
                        t = str(v)
                        for a, b in (("\u2013", "-"), ("\u2014", "-"),
                                     ("\u2265", ">="), ("\u00d7", "x"),
                                     ("\u00f7", "/"), ("\u2019", "'")):
                            t = t.replace(a, b)
                        return t.encode("latin-1", "replace").decode("latin-1")

                    def _pdf_fmt(v, col=None):
                        """Integers without .0; percentages keep 1 decimal."""
                        try:
                            if v is None or (isinstance(v, float) and pd.isna(v)):
                                return "-"
                        except Exception:
                            pass
                        if isinstance(v, bool):
                            return str(v)
                        if isinstance(v, (int, np.integer)):
                            return f"{int(v):,}"
                        if isinstance(v, (float, np.floating)):
                            if col and "%" in str(col):
                                return f"{v:.1f}"
                            return f"{int(v):,}" if float(v).is_integer() else f"{v:.1f}"
                        return _pdf_text(v)

                    class _SRReportPDF(FPDF):
                        def footer(self):
                            self.set_y(-28)
                            self.set_font("Helvetica", "I", 8)
                            self.cell(0, 12, _pdf_text(
                                "Visavadar Block - RBSK State Review Report | "
                                f"Page {self.page_no()}"), align="C")

                    # Landscape A4: matrix/SAM/birth-defect tables are wide.
                    _pdf = _SRReportPDF(unit="pt", format="A4", orientation="L")
                    _pdf.set_margins(28, 28, 28)
                    _pdf.set_auto_page_break(auto=True, margin=36)
                    _pdf.add_page()
                    _usable = _pdf.w - 56  # ~786pt landscape
                    _pdf.set_font("Helvetica", "B", 16)
                    _pdf.cell(0, 24, "VISAVADAR BLOCK - RBSK STATE REVIEW REPORT",
                              align="C", ln=True)
                    _pdf.set_font("Helvetica", "", 11)
                    _pdf.cell(0, 16, _pdf_text(
                        f"Period: {_period_label} | Generated: {_today.strftime('%d-%m-%Y')}"),
                        align="C", ln=True)
                    _pdf.cell(0, 16, "Achieved = unique children (name+DOB+institution). "
                              "Coverage capped at 100% per team/location; excess "
                              "beyond roster shown separately. Old disease names "
                              "auto-cleaned for analysis only.",
                              align="C", ln=True)
                    _pdf.ln(8)

                    def _pdf_section(title):
                        if _pdf.get_y() > _pdf.h - 90:
                            _pdf.add_page()
                        _pdf.set_font("Helvetica", "B", 13)
                        _pdf.set_fill_color(220, 220, 220)
                        _pdf.cell(0, 22, _pdf_text(" " + title), border=1, ln=True, fill=True)
                        _pdf.set_font("Helvetica", "", 10)

                    def _pdf_wrap(text, width, font_size, bold=False):
                        """Word-wrap by measured string width; never truncate."""
                        _pdf.set_font("Helvetica", "B" if bold else "", font_size)
                        words = str(text).split()
                        if not words:
                            return [""]
                        lines, cur = [], ""
                        for word in words:
                            trial = (cur + " " + word).strip()
                            if _pdf.get_string_width(trial) <= width - 6 or not cur:
                                # Hard-split a single over-long word.
                                while _pdf.get_string_width(word) > width - 6 and len(word) > 1:
                                    cut = max(1, int(len(word) * (width - 6) /
                                                     max(_pdf.get_string_width(word), 1)))
                                    lines.append(word[:cut])
                                    word = word[cut:]
                                cur = (cur + " " + word).strip() if cur else word
                            else:
                                lines.append(cur)
                                cur = word
                        if cur:
                            lines.append(cur)
                        return lines or [""]

                    def _pdf_table(df, col_widths=None, font_size=9, align_first_left=True):
                        if df is None or df.empty:
                            _pdf.set_font("Helvetica", "", font_size)
                            _pdf.cell(0, 16, "No data.", ln=True)
                            _pdf.ln(6)
                            return
                        cols = list(df.columns)
                        widths = (col_widths if col_widths and len(col_widths) == len(cols)
                                  else [_usable / len(cols)] * len(cols))
                        scale = _usable / sum(widths)
                        widths = [w * scale for w in widths]
                        line_h = font_size + 4

                        def _draw_row(values, bold=False, fill=False):
                            wrapped = []
                            for v, w in zip(values, widths):
                                _pdf.set_font("Helvetica", "B" if bold else "", font_size)
                                wrapped.append(_pdf_wrap(v, w, font_size, bold=bold))
                            row_h = max(len(x) for x in wrapped) * line_h + 4
                            if _pdf.get_y() + row_h > _pdf.h - 40:
                                _pdf.add_page()
                                if not bold:
                                    _draw_row([str(c) for c in cols], bold=True, fill=True)
                            x0, y0 = _pdf.l_margin, _pdf.get_y()
                            _pdf.set_font("Helvetica", "B" if bold else "", font_size)
                            if fill:
                                _pdf.set_fill_color(220, 220, 220)
                            x = x0
                            for i, (lines, w) in enumerate(zip(wrapped, widths)):
                                _pdf.rect(x, y0, w, row_h,
                                          style="DF" if fill else "D")
                                align = "L" if (align_first_left and i == 0) else "C"
                                for j, line in enumerate(lines):
                                    _pdf.set_xy(x + 3, y0 + 2 + j * line_h)
                                    _pdf.cell(w - 6, line_h, _pdf_text(line), align=align)
                                x += w
                            _pdf.set_xy(x0, y0 + row_h)

                        _draw_row([str(c) for c in cols], bold=True, fill=True)
                        for _, row in df.iterrows():
                            _draw_row([_pdf_fmt(row[col], str(col) + str(row[cols[0]])) for col in cols])
                        _pdf.ln(8)

                    _pdf_section("1. OVERALL KPI")
                    _pdf_table(pd.DataFrame([
                        {"Item": "Total Target", "Value": _total_target},
                        {"Item": "Screened (unique, assigned)", "Value": _assigned_unique},
                        {"Item": "Screened (unique, incl. unassigned)", "Value": _screened_unique_all},
                        {"Item": "Coverage % (capped)", "Value": _coverage},
                        {"Item": "Coverage % (raw screened/target)", "Value": _coverage_raw},
                        {"Item": "Pending (per team/location sum)", "Value": _pending},
                        {"Item": "Excess beyond roster", "Value": _excess_total},
                        {"Item": "Screening entries in period", "Value": _quality["entries_period"]},
                        {"Item": "Unassigned unique", "Value": _unassigned_unique},
                        {"Item": "Children with >=1 condition", "Value": _children_with_condition},
                    ]), col_widths=[520, 266])
                    _pdf_section("2. TEAM-WISE COVERAGE (AW + SCHOOL) - % CAPPED AT 100")
                    _pdf_table(_matrix_display.fillna("-"), font_size=7.5,
                               col_widths=[150] + [42] * 15)
                    _pdf.set_font("Helvetica", "I", 9)
                    _pdf.multi_cell(0, 13, _pdf_text(
                        "Excess = unique screened above current roster target "
                        "(roster incomplete/outdated or non-roster children "
                        "screened). Excess does not cancel pending children "
                        "in another team/location."))
                    _pdf.ln(6)
                    _pdf_section("3. SAM / MAM & CMTC ADMISSIONS")
                    _pdf_table(_df_sam, font_size=8,
                               col_widths=[90, 120, 85, 115, 115, 105, 125, 95, 95])
                    _pdf_section("4. 4D CATEGORY SUMMARY")
                    _pdf_table(_df_cat, col_widths=[260, 260, 266])
                    _pdf_section("5. TOP 30 CONDITIONS x TEAM (NORMALIZED)")
                    _pdf_table(_pivot_mapped.head(30), font_size=8.5,
                               col_widths=[340, 110, 105, 105, 105, 80])
                    if not _unmapped.empty:
                        _pdf.set_font("Helvetica", "I", 9)
                        _pdf.multi_cell(0, 13, _pdf_text(
                            f"Unmapped old names: {len(_unmapped)} variants, "
                            f"{int(_unmapped['Total'].sum()):,} child-condition "
                            "counts. Full unmapped list is in the Excel "
                            "download (Unmapped sheet) and dashboard expander; "
                            "not printed here to keep this report readable."))
                        _pdf.ln(6)
                    _pdf_section("6. MAJOR BIRTH DEFECTS LINE LIST (contact numbers not printed)")
                    _birth_pdf = (_df_birth.drop(columns=["Contact"], errors="ignore")
                                  if not _df_birth.empty else
                                  pd.DataFrame([{"Result": "No major birth defects in period"}]))
                    _pdf_table(_birth_pdf, font_size=8,
                               col_widths=[185, 82, 55, 185, 95, 150, 80])
                    _pdf.set_font("Helvetica", "I", 9)
                    _pdf.multi_cell(0, 13, _pdf_text(
                        "Notes: Coverage (capped) = min(screened, target) per "
                        "team/location / target; raw coverage also shown in "
                        "KPI. Unassigned = institution name in daily logs not "
                        "matching master roster. SAM/MAM detected from "
                        "referral register; admitted from CMTC admissions "
                        "register (separate registers, no common ID). "
                        "Contact numbers are in Excel/dashboard only."))
                    _pdf_bytes = bytes(_pdf.output())
                    _b64 = base64.b64encode(_pdf_bytes).decode()
                    st.markdown(
                        f'<a href="data:application/pdf;base64,{_b64}" '
                        f'download="State_Review_Report_{_today.isoformat()}.pdf" '
                        'style="display:block;padding:12px;background:#3b82f6;color:white;'
                        'text-align:center;font-weight:bold;border-radius:6px;'
                        'text-decoration:none;">⬇️ Download Full State Review PDF</a>',
                        unsafe_allow_html=True)
                except Exception as _e:
                    st.error(f"Failed to generate PDF: {_e}")

    # ==========================================
    # MODULE 2: EMR SCREENING (180-Day Roster & Manual Sync)
    # ==========================================
elif menu == "2. Child Screening":
    render_header("Child Screening & EMR", "Record vitals and auto-calculate SAM/MAM", "🩺", "#10b981")
    # 🚀 LOCAL SESSION CACHE: Keeps the UI instant without hitting Google API limits
    if "local_saved_roster" not in st.session_state:
        st.session_state.local_saved_roster = {}
        
    # 🚀 NEW: The Manual Override Sync Button!
    if st.button("🔄 Sync & Refresh Roster"):
        clear_module_caches(menu)
        st.toast("Roster synchronized with Master Database!", icon="✅")
        import time
        time.sleep(0.5)
        st.rerun()

    # 🚀 BULLETPROOF NUMBER FIX
    def safe_float(val):
        if not val: return 0.0
        clean_str = ''.join(c for c in str(val).replace(',', '.') if c.isdigit() or c == '.')
        try: return float(clean_str) if clean_str else 0.0
        except: return 0.0

    # 🏗️ PHASE 1: THE MASTER DICTIONARY (Zero-Lag Python Embedded)
    MASTER_4D_DICT = [
        "None",
        "[Defect] Neural Tube Defect",
        "[Defect] Down's Syndrome",
        "[Defect] Cleft Lip & Palate / Cleft Palate alone",
        "[Defect] Club Foot",
        "[Defect] Juvenile Diabetes",
        "[Defect] Developmental Dysplasia of the Hip",
        "[Defect] Congenital Cataract",
        "[Defect] Congenital Deafness",
        "[Defect] Congenital Blindness",
        "[Defect] Hydrocephalus",
        "[Defect] Congenital Heart Disease",
        "[Defect] Retinopathy of Prematurity",
        "[Deficiency] Severe Acute Malnutrition (SAM)",
        "[Deficiency] Goiter",
        "[Deficiency] Thalessemia",
        "[Deficiency] Sickle Cell Anemia",
        "[Deficiency] Stunting",
        "[Deficiency] Hypothyroidism",
        "[Deficiency] Vitamin A Deficiency (Bitot Spots)",
        "[Deficiency] Vitamin D Deficiency (Rickets)",
        "[Disease] Dental Conditions / Dental Caries",
        "[Disease] Skin Conditions",
        "[Disease] Ptosis",
        "[Disease] Otitis Media",
        "[Disease] APPENDIX",
        "[Disease] Cancer",
        "[Disease] Septicemia",
        "[Disease] LBW",
        "[Disease] Kidney stones/ disease",
        "[Disease] Deviated nasal septum",
        "[Disease] polydactyly",
        "[Disease] NASAL POLYPS",
        "[Disease] Rheumatic Heart Disease",
        "[Disease] Reactive Airways Disease",
        "[Disease] Nephrotic syndrome",
        "[Disease] Fecolith / intestinal infection",
        "[Disease] Inguinal hernia",
        "[Disease] Umbilical hernia",
        "[Disease] Convulsive Disorders",
        "[Disease] Jaundice",
        "[Disease] Pterygium",
        "[Disease] Pneumonia",
        "[Disease] Squint eyes",
        "[Disease] Intestinal obstruction",
        "[Delay] Vision Impairment",
        "[Delay] CEREBRAL PALSY",
        "[Delay] Hearing Impairment",
        "[Delay] Neuro-motor Impairment",
        "[Delay] Motor Delay",
        "[Delay] Cognitive Delay",
        "[Delay] Language Delay",
        "[Delay] Behavior Disorder (Autism)",
        "[Delay] Learning Disorder",
        "[Delay] Attention Deficit Hyperactivity Disorder (ADHD)",
        "[Other] Specify Below",
        "[Other] Gall bladder stones",
        "[Other] Delay in menstruation",
        "[Other] Pain during menstruation",
        "[Other] Irregular menstruation",
        "[Other] Substance Abuse",
        "[Delay] Refractive error",
        "[Delay] Intellectual disability",
        "[Delay] Worms",
        "[Deficiency] G6PD ",
        "[Deficiency] Obesity ",
        "[Disease] Tonsilitis",
        "[Delay] Locomotor Impairment"
    ]

    # Shared clinical classifier: classify_nutrition / classify_anemia
    # (top-level). Preview helper shows reason before save.
    def _clinical_preview(age_m, sex, h, w, m, hb, oedema):
        nut = classify_nutrition(age_m, sex, h, w, m, oedema)
        ane = classify_anemia(age_m, sex, hb)
        st.info("**Preview:** {} | {}".format(nut["reason"], ane["reason"]))
        if ane["label"] == "Invalid":
            st.error("⚠️ " + ane["reason"] + " - correct Hb before saving.")
        return nut, ane

    def _disease_with_anemia(disease, ane):
        final = str(disease).strip()
        if ane["label"] in ("Severe Anemia", "Moderate Anemia", "Mild Anemia"):
            if final.lower() in ["none", "", "nan"]:
                return ane["display"]
            if ane["display"] not in final:
                return "{} + {}".format(final, ane["display"])
        return final

    def _cmtc_referral_guard(date_str, inst, name, dob, contact, h, w, m, status, team_id="", category=""):
        """Append CMTC referral, or update same date+child+institution.
        Permission is checked here, before any referral write."""
        if not team_id or not _m2_can(current_user, "referral", team_id):
            raise PermissionError(
                "CMTC referral is not allowed for your role/team.")
        ws = spreadsheet.worksheet("cmtc_referral")
        data = [date_str, inst, name, str(dob), contact, h, w, m, status, "Pending"]
        for i, r in enumerate(ws.get_all_values()):
            if len(r) > 2 and r[0] == date_str and str(r[1]).strip() == str(inst).strip() and str(r[2]).strip() == str(name).strip():
                sheet_write_with_retry(lambda: ws.update(range_name="A{}".format(i + 1), values=[data]), "CMTC referral update")
                _m2_audit("cmtc_referral", category, inst, date_str,
                          status=status, outcome="updated")
                return "updated"
        sheet_write_with_retry(lambda: ws.append_row(data),
                               "CMTC referral append")
        _m2_audit("cmtc_referral", category, inst, date_str,
                  status=status, outcome="appended")
        return "appended"

    def _m2_guard(action, team_id, row_date=None):
        """UI wrapper over _m2_can: proven team + permission, or
        a clear error and no write. Enforced before every write."""
        if team_id and _m2_can(current_user, action, team_id, row_date):
            return True
        if not team_id:
            st.error("🚫 Team for this institution could not be "
                     "proven. Select your team / inform Dr Nihar. "
                     "Nothing was saved.")
        elif action == "edit":
            st.error("🚫 Editing is allowed only for your own team "
                     "entries from the last 31 days. Nothing was saved.")
        elif action == "delete":
            st.error("🚫 Delete is Super Admin only. Nothing was deleted.")
        elif action == "export":
            st.error("🚫 Export is Admin / Medical Officer only.")
        else:
            st.error("🚫 This action is not allowed for your role/team. "
                     "Nothing was saved.")
        return False

    # 🚀 Fixed-Cycle Background Checker
    @st.cache_data(max_entries=20)
    def get_recent_screenings(sheet_name, inst_name, _sync_generation=0):
        try:
            records = spreadsheet.worksheet(sheet_name).get_all_values()
            return [r for r in records if len(r) > 2 and r[1] == inst_name], None
        except Exception as e:
            return [], str(e)

    import datetime
    today_date = datetime.date.today()
    today_string = today_date.strftime('%Y-%m-%d')

    # Cycle engine: AW Cycle 1 Apr-Sep / Cycle 2 Oct-Mar (twice a
    # year); School Apr-Mar (once a year). See _m2_cycle_window.
    _aw_window = _m2_cycle_window("👶 Anganwadi", today_date)
    _sch_window = _m2_cycle_window("🏫 Schools", today_date)
    active_aw_cutoff = _aw_window["start"]
    active_sch_cutoff = _sch_window["start"]
    active_aw_cutoff_str = active_aw_cutoff.strftime('%Y-%m-%d')
    active_sch_cutoff_str = active_sch_cutoff.strftime('%Y-%m-%d')
    

    # View selector, NOT st.tabs: Streamlit executes every tab's
    # code on every rerun, so the coverage engine (full daily-log
    # fetch) ran behind screening entry: spinner + content bleed.
    # Only the selected view runs now (Module 1 pattern).
    _m2_views = _m2_allowed_views(current_user)
    if not _m2_views:
        st.error("🚫 Module 2 is not available for your role.")
        st.stop()
    _m2_view = st.radio(
        "Module 2 view", _m2_views, horizontal=True,
        key="m2_view", label_visibility="collapsed")

    if _m2_view == "🩺 Child Screening":
        category = st.radio("Select Visit Type:", ["🏫 Schools", "👶 Anganwadi"], horizontal=True)
        st.divider()

        selected_inst = "-- Select --"
        if category == "👶 Anganwadi":
            if not df_aw.empty:
                raw_list = df_aw['AWC Name'].dropna().unique().tolist()
                actual_institutes = sorted([str(i).strip() for i in raw_list if str(i).strip() != ''])
                inst_display = {name: f"{idx+1}. {name}" for idx, name in enumerate(actual_institutes)}
                selected_inst = st.selectbox("Select Anganwadi Center:", options=["-- Select --"] + actual_institutes, format_func=lambda x: inst_display.get(x, x))
                if selected_inst != "-- Select --":
                    filtered_children = df_aw[df_aw['AWC Name'] == selected_inst]
                    actual_children = [str(c).strip() for c in filtered_children['Beneficiary Name'].tolist() if str(c).strip() != '']
            else:
                st.error("No Anganwadi data found.")
        else: 
            if not df_students.empty:
                raw_list = df_students['School'].dropna().unique().tolist()
                actual_institutes = sorted([str(i).strip() for i in raw_list if str(i).strip() != ''])
                inst_display = {name: f"{idx+1}. {name}" for idx, name in enumerate(actual_institutes)}
                selected_inst = st.selectbox("Select School:", options=["-- Select --"] + actual_institutes, format_func=lambda x: inst_display.get(x, x))
                
                if selected_inst != "-- Select --":
                    filtered_children = df_students[df_students['School'] == selected_inst].copy()
                    class_column = next((col for col in filtered_children.columns if any(w in str(col).lower() for w in ['class', 'std', 'grade', 'ધોરણ'])), None)
                    
                    if class_column:
                        filtered_children['_sort_val'] = filtered_children[class_column].astype(str).str.extract(r'(\d+)', expand=False).astype(float).fillna(999)
                        filtered_children = filtered_children.sort_values(by=['_sort_val', 'StudentName'])
                    else:
                        filtered_children = filtered_children.sort_values(by=['StudentName'])
                    
                    actual_children = [str(c).strip() for c in filtered_children['StudentName'].tolist() if str(c).strip() != '']
            else:
                st.error("No School Student data found.")

        if selected_inst != "-- Select --":
            # Proven team for every write below (own team for staff;
            # selected/unique master team for Admin). Unproven team
            # blocks writes in _m2_guard, never silently writes.
            _m2_team = _m2_context_team(
                current_user, selected_team, category, selected_inst,
                df_aw_master, df_all_students)
            if not _m2_team:
                st.warning("⚠️ Team for this institution is ambiguous "
                           "or belongs to the other team. Viewing "
                           "only; saving is blocked.")
            # Visit Briefing summary (shared Module 1 engine). Button-
            # gated and fully guarded: it can never break screening.
            try:
                with st.expander("🔭 Visit Briefing (bird-view)"):
                    if st.button("Show briefing for this institution",
                                 key="m2_briefing_button"):
                        _m2_village = ""
                        for _vcol in ("VILLAGE", "Village"):
                            if _vcol in filtered_children.columns and \
                                    not filtered_children.empty:
                                _m2_village = str(
                                    filtered_children.iloc[0].get(
                                        _vcol, "")).strip()
                                break
                        with st.spinner("Building visit briefing..."):
                            st.session_state["m2_briefing_result"] = \
                                _briefing_for_selection(
                                    current_user, selected_team,
                                    _m2_village,
                                    selected_inst if category !=
                                    "👶 Anganwadi" else "",
                                    selected_inst if category ==
                                    "👶 Anganwadi" else "")
                            st.session_state["m2_briefing_inst"] = \
                                selected_inst
                    if st.session_state.get("m2_briefing_inst") == \
                            selected_inst and st.session_state.get(
                                "m2_briefing_result"):
                        _render_briefing(
                            st.session_state["m2_briefing_result"],
                            compact=True)
            except Exception as _brief_err:
                st.caption(f"Visit Briefing unavailable: {_brief_err}")
            class_column = None
            if category != "👶 Anganwadi":
                for col in filtered_children.columns:
                    if any(w in str(col).lower() for w in ['class', 'std', 'grade', 'ધોરણ']):
                        class_column = col; break

            # 🚀 STRICT CYCLE ROSTER LOGIC: Scan ONLY the active cycle to find screened kids!
            target_sheet = "daily_screenings_aw" if category == "👶 Anganwadi" else "daily_screenings_schools"
            inst_records, _load_err = get_recent_screenings(target_sheet, selected_inst, _module_sync_generation(menu))
            _report_load_error("recent_screenings", "recent screenings roster", _load_err)
            
            _cycle_window = _aw_window if category == "👶 Anganwadi" else _sch_window
            current_cutoff_date = _cycle_window["start"]
            
            _child_sources = {}
            for r in inst_records:
                try:
                    rec_date = _m2_parse_date(r[0])
                    if rec_date and _m2_in_cycle(rec_date, _cycle_window):
                        c_name = str(r[2]).strip()
                        _src = _m2_row_source(r, category)
                        _child_sources.setdefault(c_name, set()).add(_src)
                except Exception:
                    pass
            recent_status = {n: _m2_best_source(v)
                             for n, v in _child_sources.items()}
            screened_names = [n for n, v in recent_status.items()
                              if _m2_source_covered(v)]
            _counts = _m2_coverage_counts(actual_children,
                                          recent_status)
            _pending_count = _counts["pending"]
            st.caption(
                "📅 {} ({} to {}) — new registrations add to roster/"
                "target.".format(
                    _cycle_window["label"],
                    _cycle_window["start"].strftime("%d-%m-%Y"),
                    _cycle_window["end"].strftime("%d-%m-%Y")))
            _hc = st.columns(5)
            _hc[0].metric("Target (roster)", _counts["target"])
            _hc[1].metric("Screened - Present", _counts["present"])
            _hc[2].metric(_m2_source_display(
                              _m2_record_source(category), category),
                          _counts["record"])
            _hc[3].metric("Total Covered", _counts["total_covered"],
                          help="Present + record-based + screened "
                               "rows from before entry source was "
                               "recorded.")
            _hc[4].metric("Pending", _counts["pending"])
            if _counts["legacy_unknown"]:
                st.caption("Screened (source not recorded): {} - "
                           "screened before entry source existed, "
                           "counted covered, shown separately."
                           .format(_counts["legacy_unknown"]))
            child_display = {}
            pending_list = []
            done_list = []
            
            for idx, name in enumerate(actual_children):
                display_str = f"{idx+1}. {name}"
                if category != "👶 Anganwadi" and class_column:
                    student_row = filtered_children[filtered_children['StudentName'].astype(str).str.strip() == name]
                    if not student_row.empty:
                        raw_class = str(student_row.iloc[0][class_column]).strip()
                        display_str += f" [Class: {raw_class[:-2] if raw_class.endswith('.0') else raw_class}]"
                
                _tag = recent_status.get(name)
                if _tag == M2_SOURCE_PRESENT:
                    display_str += " ✅ [PRESENT]"
                    done_list.append(name)
                elif _tag in M2_RECORD_SOURCES:
                    display_str += " 📋 [{}]".format(
                        _m2_record_source(category).upper())
                    done_list.append(name)
                elif _tag == M2_SOURCE_UNKNOWN:
                    display_str += (" ✅ [SCREENED (SOURCE NOT "
                                    "RECORDED)]")
                    done_list.append(name)
                else:
                    pending_list.append(name)

                child_display[name] = display_str

            sorted_actual_children = pending_list + done_list


            # Share / revisit lists. Screened list defaults to
            # Present + source-not-recorded (older rows), with a
            # strict Present-only option; record-based children
            # are never shared. Pending list is names only.
            with st.expander("📤 Share list & pending revisit list"):
                _share_mode = st.radio(
                    "Share list includes",
                    ["Screened children (Present + source not recorded)",
                     "Strict Present only"],
                    horizontal=True, key="m2_share_mode",
                    help="Record-based children (entered from school/"
                         "Anganwadi records while absent) are never "
                         "included in either option.")
                _strict_share = _share_mode.startswith("Strict")
                _present_rows = _m2_screened_share_rows(
                    inst_records, category, _cycle_window,
                    strict_present=_strict_share)
                _pending_roster = []
                _name_col_share = ("Beneficiary Name" if category == "👶 Anganwadi" else "StudentName")
                _dob_col_share = "DoB" if category == "👶 Anganwadi" else "DOB"
                _pending_set_share = set(pending_list)
                for _, _rec in filtered_children.iterrows():
                    _n = str(_rec.get(_name_col_share, "")).strip()
                    if _n not in _pending_set_share:
                        continue
                    _cl = ""
                    if class_column:
                        _cl = str(_rec.get(class_column, ""))
                        if _cl.endswith(".0"): _cl = _cl[:-2]
                        if _cl == "nan": _cl = ""
                    _pending_roster.append({
                        "name": _n, "class": _cl,
                        "gender": _rec.get("Gender", ""),
                        "dob": _rec.get(_dob_col_share, "")})
                _pending_rows = _m2_pending_revisit_rows(_pending_roster)
                st.caption(
                    "Internal counts: Present {} · Record-based {} · "
                    "Source not recorded {} · Pending {}. Share list "
                    "now has {} children; record-based are always "
                    "excluded."
                    .format(_counts["present"], _counts["record"],
                            _counts["legacy_unknown"], _counts["pending"],
                            len(_present_rows)))
                _cat_label = ("Anganwadi" if "Anganwadi" in category
                              else "Schools")
                if _strict_share:
                    _share_title = "{} - Children Screened (Present Only)".format(selected_inst)
                    _share_file = "present_strict"
                    _share_source = M2_SOURCE_PRESENT
                else:
                    _share_title = "{} - Children Screened".format(selected_inst)
                    _share_file = "screened"
                    _share_source = "Screened (Present + source not recorded)"
                _share_sub = "{} | {} | {} children screened".format(
                    _cat_label, _cycle_window["label"], len(_present_rows))
                _pend_title = "{} - Pending Children for Revisit".format(selected_inst)
                _pend_sub = "{} | {} | {} children pending - please call only these children".format(
                    _cat_label, _cycle_window["label"], len(_pending_rows))
                _safe_inst = "".join(c if c.isalnum() else "_" for c in selected_inst)[:50]
                c1, c2, c3, c4 = st.columns(4)
                c1.download_button("⬇️ Screened list PDF",
                    data=_m2_share_pdf(_share_title, _share_sub,
                                       _present_rows,
                                       M2_SHARE_SCREENED_COLS),
                    file_name="{}_{}.pdf".format(_share_file, _safe_inst),
                    mime="application/pdf", key="m2_present_pdf",
                    on_click=lambda: _m2_audit("present_share_exported", category, selected_inst, today_string, count=len(_present_rows), outcome="exported", source=_share_source))
                c2.download_button("⬇️ Screened list Excel",
                    data=_m2_share_excel(_share_title, _share_sub,
                                         _present_rows,
                                         M2_SHARE_SCREENED_COLS),
                    file_name="{}_{}.xlsx".format(_share_file, _safe_inst),
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    key="m2_present_xlsx",
                    on_click=lambda: _m2_audit("present_share_exported", category, selected_inst, today_string, count=len(_present_rows), outcome="exported", source=_share_source))
                c3.download_button("⬇️ Pending revisit PDF",
                    data=_m2_share_pdf(_pend_title, _pend_sub,
                                       _pending_rows,
                                       M2_SHARE_PENDING_COLS),
                    file_name="pending_revisit_{}.pdf".format(_safe_inst),
                    mime="application/pdf", key="m2_pending_pdf",
                    on_click=lambda: _m2_audit("pending_revisit_exported", category, selected_inst, today_string, count=len(_pending_rows), outcome="exported"))
                c4.download_button("⬇️ Pending revisit Excel",
                    data=_m2_share_excel(_pend_title, _pend_sub,
                                         _pending_rows,
                                         M2_SHARE_PENDING_COLS),
                    file_name="pending_revisit_{}.xlsx".format(_safe_inst),
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    key="m2_pending_xlsx",
                    on_click=lambda: _m2_audit("pending_revisit_exported", category, selected_inst, today_string, count=len(_pending_rows), outcome="exported"))
                st.caption("Use pending list before bulk record entry if you plan to revisit; after bulk entry those children become covered and leave pending.")
                _techo_rows = _m2_techo_entry_rows(
                    inst_records, category, _cycle_window)
                _techo_title = "{} - TECHO Entry List (Staff Only)".format(selected_inst)
                _techo_sub = ("{} | {} | {} children covered - "
                              "INTERNAL, do not share with teacher/AWW"
                              .format(_cat_label, _cycle_window["label"],
                                      len(_techo_rows)))
                st.caption(
                    "📋 TECHO entry list (staff only): {} covered "
                    "children incl. record-based, for manual TECHO "
                    "entry. Do not share with teacher/AWW."
                    .format(len(_techo_rows)))
                c5, c6 = st.columns(2)
                c5.download_button("⬇️ TECHO entry list PDF",
                    data=_m2_share_pdf(_techo_title, _techo_sub,
                                       _techo_rows,
                                       M2_TECHO_ENTRY_COLS),
                    file_name="techo_entry_{}.pdf".format(_safe_inst),
                    mime="application/pdf", key="m2_techo_pdf",
                    on_click=lambda: _m2_audit("techo_entry_exported", category, selected_inst, today_string, count=len(_techo_rows), outcome="exported", source="TECHO entry list"))
                c6.download_button("⬇️ TECHO entry list Excel",
                    data=_m2_share_excel(_techo_title, _techo_sub,
                                         _techo_rows,
                                         M2_TECHO_ENTRY_COLS),
                    file_name="techo_entry_{}.xlsx".format(_safe_inst),
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    key="m2_techo_xlsx",
                    on_click=lambda: _m2_audit("techo_entry_exported", category, selected_inst, today_string, count=len(_techo_rows), outcome="exported", source="TECHO entry list"))

            # Bulk record-based screening for remaining children:
            # preview + select + confirm, one batch append,
            # duplicate guard on fresh values. Present children
            # are never touched; source stays labelled internally.
            if _m2_can_bulk_record(current_user):
                with st.expander("📋 Bulk record-based screening "
                                 "(remaining children)"):
                    _bulk_source = _m2_record_source(category)
                    if category == "👶 Anganwadi":
                        st.caption(
                            "For children not physically present: "
                            "Poshan/master last height/weight + small "
                            "growth, MUAC normal for age, Hb blank, "
                            "no condition. Saved as Screened - AWW "
                            "Record; counts covered, source visible "
                            "above.")
                    else:
                        st.caption(
                            "For children not physically present: "
                            "height/weight from class median of "
                            "screened children (small variation per "
                            "child), Hb blank, no condition. Saved "
                            "as Screened - School Record; counts "
                            "covered, source visible above.")
                    _bulk_default_date = \
                        _m2_bulk_last_screening_date(
                            inst_records, category, _cycle_window) \
                        or today_date
                    _bulk_date = st.date_input(
                        "Bulk screening date",
                        value=_bulk_default_date,
                        key="m2_bulk_date_{}_{}".format(
                            category, selected_inst),
                        help="Defaults to this institution's last "
                             "screening date in the current cycle, "
                             "so remaining children join that visit. "
                             "Change it only if the record-based "
                             "entry belongs to another date.")
                    if _bulk_default_date != today_date:
                        st.caption(
                            "📅 Default date is this institution's "
                            "last screening date ({}) - remaining "
                            "children join that visit, not today."
                            .format(_bulk_default_date.strftime(
                                "%d-%m-%Y")))
                    _name_col = ("Beneficiary Name"
                                 if category == "👶 Anganwadi"
                                 else "StudentName")
                    _dob_col = "DoB" if category == "👶 Anganwadi" \
                        else "DOB"
                    _pending_set = set(pending_list)
                    _bulk_candidates = []
                    _seen_keys = set()
                    for _, _rec in filtered_children.iterrows():
                        _cname = str(_rec.get(_name_col, "")).strip()
                        if _cname not in _pending_set:
                            continue
                        _cdob = _rec.get(_dob_col, "")
                        _ckey = _m2_bulk_child_key(_cname, _cdob)
                        if _ckey in _seen_keys:
                            continue
                        _seen_keys.add(_ckey)
                        _cclass = ""
                        if class_column:
                            _cclass = str(_rec.get(class_column, ""))
                            if _cclass.endswith(".0"):
                                _cclass = _cclass[:-2]
                            if _cclass == "nan":
                                _cclass = ""
                        _bulk_candidates.append({
                            "key": _ckey, "name": _cname,
                            "dob": _cdob,
                            "gender": _rec.get("Gender", ""),
                            "class": _cclass,
                            "contact": ("" if str(_rec.get(
                                "CONTACT NUMBER", "")) == "nan"
                                else str(_rec.get(
                                    "CONTACT NUMBER", "")).strip()),
                            "last_h": _rec.get("Height", ""),
                            "last_w": _rec.get("Weight", "")})
                    if not _bulk_candidates:
                        st.success("No pending children at this "
                                   "institution in the current cycle.")
                    else:
                        _bulk_labels = {
                            c["key"]: "{}{} | DOB {}".format(
                                c["name"],
                                " [Class {}]".format(c["class"])
                                if c["class"] else "", c["dob"])
                            for c in _bulk_candidates}
                        _bulk_selected = st.multiselect(
                            "Remaining children to record ({} "
                            "pending)".format(len(_bulk_candidates)),
                            options=[c["key"]
                                     for c in _bulk_candidates],
                            default=[c["key"]
                                     for c in _bulk_candidates],
                            format_func=lambda k: _bulk_labels.get(k, k),
                            key="m2_bulk_select_{}_{}".format(
                                category, selected_inst))
                        _bulk_absent = _m2_bulk_absent_rows(
                            inst_records, category, _cycle_window,
                            selected_inst)
                        _aw_fallback = None
                        if category == "👶 Anganwadi":
                            _aw_present_h, _aw_present_w = [], []
                            for _r in inst_records:
                                if _m2_row_source(_r, category) \
                                        in (M2_SOURCE_PRESENT,
                                            M2_SOURCE_UNKNOWN) \
                                        and len(_r) > 6:
                                    _aw_present_h.append(_r[5])
                                    _aw_present_w.append(_r[6])
                            if _aw_present_h:
                                _aw_fallback = {
                                    "height": _m2_bulk_median(
                                        _aw_present_h),
                                    "weight": _m2_bulk_median(
                                        _aw_present_w),
                                    "basis": "AW median, screened recent"}
                        _bulk_preview, _bulk_rows = [], []
                        for _cand in _bulk_candidates:
                            if _cand["key"] not in _bulk_selected:
                                continue
                            _age_m = _age_months(_cand["dob"],
                                                 _bulk_date)
                            if category == "👶 Anganwadi":
                                _vals = _m2_aw_bulk_values(
                                    _cand["last_h"], _cand["last_w"],
                                    _age_m, _aw_fallback)
                                if not _vals:
                                    _bulk_preview.append({
                                        "Child": _cand["name"],
                                        "Class": _cand["class"],
                                        "Height": "", "Weight": "",
                                        "MUAC": "", "Hb": "",
                                        "Action": "",
                                        "Basis": "SKIP: no Poshan "
                                                 "height/weight"})
                                    continue
                                _h, _w, _muac = (_vals["height"],
                                                 _vals["weight"],
                                                 _vals["muac"])
                                _basis = _vals["basis"]
                            else:
                                _med = _m2_school_median_basis(
                                    inst_records, _cand["class"],
                                    _bulk_date, _cycle_window)
                                if not _med:
                                    _bulk_preview.append({
                                        "Child": _cand["name"],
                                        "Class": _cand["class"],
                                        "Height": "", "Weight": "",
                                        "MUAC": "", "Hb": "",
                                        "Action": "",
                                        "Basis": "SKIP: no screened "
                                                 "children yet"})
                                    continue
                                _dh, _dw = _m2_bulk_variation(
                                    _cand["key"])
                                _h = round(_med["height"] + _dh, 1)
                                _w = round(max(8.0, _med["weight"]
                                               + _dw), 1)
                                _muac = ""
                                _basis = "{} (n={})".format(
                                    _med["basis"], _med["n"])
                            _status = classify_nutrition(
                                _age_m, _cand["gender"], _h, _w,
                                _m2_bulk_float(_muac), False)["status"]
                            _bulk_rows.append({
                                "key": _cand["key"],
                                "row": _m2_bulk_row(
                                    category, _bulk_date, selected_inst,
                                    _cand["name"], _cand["dob"],
                                    _cand["gender"], _h, _w, _muac,
                                    _cand["contact"], _cand["class"],
                                    _status)})
                            _absent_info = _bulk_absent.get(
                                _cand["key"])
                            _bulk_preview.append({
                                "Child": _cand["name"],
                                "Class": _cand["class"],
                                "Height": _h, "Weight": _w,
                                "MUAC": _muac, "Hb": "",
                                "Action": (
                                    "Convert absent row ({})"
                                    .format(_absent_info["date"]
                                            .strftime("%d-%m-%Y"))
                                    if _absent_info else "New row"),
                                "Basis": _basis})
                        if _bulk_preview:
                            st.dataframe(pd.DataFrame(_bulk_preview),
                                         hide_index=True)
                        _convert_n = sum(
                            1 for b in _bulk_rows
                            if b["key"] in _bulk_absent)
                        st.caption(
                            "{} ready to save as {} ({} convert an "
                            "existing absent row in place, {} new "
                            "row{}); skipped rows above are not "
                            "saved.".format(
                                len(_bulk_rows),
                                _m2_source_display(_bulk_source,
                                                   category),
                                _convert_n,
                                len(_bulk_rows) - _convert_n,
                                "s" if len(_bulk_rows)
                                - _convert_n != 1 else ""))
                        _bulk_confirm = st.checkbox(
                            "I confirm these children were not "
                            "physically screened and record-based "
                            "values should be saved",
                            key="m2_bulk_confirm")
                        if st.button(
                                "💾 Save {} record-based "
                                "screenings".format(len(_bulk_rows)),
                                key="m2_bulk_save",
                                disabled=not _bulk_rows):
                            if not _bulk_confirm:
                                st.error("Tick confirmation first. "
                                         "Nothing was saved.")
                            elif not _m2_can_bulk_record(current_user):
                                st.error("Bulk record-based screening is Super Admin only. Nothing was saved.")
                            elif _m2_guard("bulk_record", _m2_team):
                                _ws_bulk = spreadsheet.worksheet(
                                    target_sheet)
                                _fresh_values = _ws_bulk.get_all_values()
                                _covered_here = _m2_bulk_covered_keys(
                                    _fresh_values, category,
                                    _cycle_window, selected_inst)
                                _absent_fresh = _m2_bulk_absent_rows(
                                    _fresh_values, category,
                                    _cycle_window, selected_inst)
                                _to_append, _to_convert = [], []
                                for b in _bulk_rows:
                                    if b["key"] in _covered_here:
                                        continue
                                    _info = _absent_fresh.get(b["key"])
                                    if _info:
                                        _to_convert.append((
                                            _info["row_number"],
                                            _m2_bulk_converted_row(
                                                _info["row"], b["row"],
                                                category)))
                                    else:
                                        _to_append.append(b["row"])
                                _dupes = (len(_bulk_rows)
                                          - len(_to_append)
                                          - len(_to_convert))
                                if _to_convert:
                                    _last_col = ("P" if category
                                                 == "👶 Anganwadi"
                                                 else "M")
                                    _updates = [{
                                        "range": "A{}:{}{}".format(
                                            _rn, _last_col, _rn),
                                        "values": [_row]}
                                        for _rn, _row in _to_convert]
                                    sheet_write_with_retry(
                                        lambda: _ws_bulk.batch_update(
                                            _updates),
                                        "bulk record-based convert "
                                        "absent rows")
                                    _m2_audit(
                                        "bulk_record_saved", category,
                                        selected_inst, _bulk_date,
                                        count=len(_to_convert),
                                        outcome="updated",
                                        source=_bulk_source)
                                if _to_append:
                                    sheet_write_with_retry(
                                        lambda: _ws_bulk.append_rows(
                                            _to_append),
                                        "bulk record-based append")
                                    _m2_audit(
                                        "bulk_record_saved", category,
                                        selected_inst, _bulk_date,
                                        count=len(_to_append),
                                        outcome="appended",
                                        source=_bulk_source)
                                st.success(
                                    "Saved {} record-based screenings "
                                    "({} absent row{} converted in "
                                    "place, {} new row{}){}.".format(
                                        len(_to_append)
                                        + len(_to_convert),
                                        len(_to_convert),
                                        "s" if len(_to_convert) != 1
                                        else "",
                                        len(_to_append),
                                        "s" if len(_to_append) != 1
                                        else "",
                                        "; {} skipped as already "
                                        "covered".format(_dupes)
                                        if _dupes else ""))
                                clear_module_caches(menu); get_recent_screenings.clear()
                                import time
                                time.sleep(0.5)
                                st.rerun()

            selected_child = st.selectbox(f"Select Child:", options=["-- Select Child --", "➕ Register New Child"] + sorted_actual_children, format_func=lambda x: child_display.get(x, x))
            
            if selected_child != "-- Select Child --":
                if selected_child == "➕ Register New Child":
                    st.subheader("🆕 Register & Screen New Child")
                    st.info("Fill out the details below to add a new walk-in or enrolled child and record their first screening.")
                    _record_source = _m2_record_source(category)
                    _new_source = st.radio(
                        "Entry source", [M2_SOURCE_PRESENT,
                                         _record_source,
                                         M2_SOURCE_PREVIOUS],
                        horizontal=True, key="m2_new_source",
                        format_func=lambda v: _m2_source_display(
                            v, category))
                    if _new_source == M2_SOURCE_PREVIOUS:
                        st.warning("⚠️ Previous-record values are reference only and cannot be saved as a new screening. Select Present or {} with today's measured/recorded values.".format(_m2_source_display(_record_source, category)))
                    
                    if True:  # live preview: inputs outside form so classification updates as typed
                        c1, c2 = st.columns(2)
                        with c1: new_name = st.text_input("Child Full Name *")
                        with c2: 
                            # 🚀 FIXED: 20 Year Date Picker Range
                            today = datetime.date.today()
                            twenty_years_ago = today.replace(year=today.year - 20)
                            new_dob = st.date_input("Date of Birth", min_value=twenty_years_ago, max_value=today)
                        
                        c3, c4 = st.columns(2)
                        with c3: new_gender = st.selectbox("Gender *", ["M", "F"])
                        with c4: new_parent = st.text_input("Parent's Name")
                        
                        c5, c6, c7 = st.columns(3)
                        with c5: new_contact = st.text_input("📞 Contact Number", max_chars=10)
                        with c6: new_class = st.text_input("🏫 Class / Std")
                        if category == "👶 Anganwadi":
                            with c7: new_techo = st.text_input("🆔 Techo ID (Optional)")
                        else:
                            new_techo = "N/A"
                        
                        st.divider()
                        st.markdown("##### 🩺 Today's Vitals")
                        v1, v2, v3, v4 = st.columns(4)
                        with v1: h_str = st.text_input("Height (cm) *")
                        with v2: w_str = st.text_input("Weight (kg) *")
                        with v3: m_str = st.text_input("MUAC (cm)") if category == "👶 Anganwadi" else "0"
                        with v4: hb_str = st.text_input("Hb (g/dL)")
                        oedema_str = st.selectbox("Bilateral pitting oedema?", ["No", "Yes"]) if category == "👶 Anganwadi" else "No"
                        
                        # 🚀 MULTI-SELECT UPGRADE
                        disease_selections = st.multiselect("🦠 Disease Identified (4D)", options=MASTER_4D_DICT, default=["None"])
                        if "None" in disease_selections and len(disease_selections) > 1:
                            disease_selections.remove("None")
                        disease = " + ".join(disease_selections) if disease_selections else "None"
                        
                        _new_age_m = _age_months(new_dob, datetime.date.today())
                        _new_nut, _new_ane = _clinical_preview(_new_age_m, new_gender, safe_float(h_str) or None, safe_float(w_str) or None, safe_float(m_str) or None, safe_float(hb_str) or None, oedema_str == "Yes")
                        save_new = st.button("💾 Save New Child & Screening", disabled=(_new_source == M2_SOURCE_PREVIOUS))
                        
                    if save_new:
                        if not _m2_guard("register", _m2_team):
                            pass
                        elif not new_name or not h_str or not w_str:
                            st.error("⚠️ Name, Height, and Weight are mandatory fields!")
                        else:
                            screening_date = today_string
                            height_val = safe_float(h_str)
                            weight_val = safe_float(w_str)
                            muac_val = safe_float(m_str)
                            hb_val = safe_float(hb_str)
                            
                            _nut = classify_nutrition(_age_months(new_dob, datetime.date.today()), new_gender, height_val, weight_val, muac_val, oedema_str == "Yes")
                            final_status = _nut["status"]
                            _ane = classify_anemia(_age_months(new_dob, datetime.date.today()), new_gender, hb_val)
                            if _ane["label"] == "Invalid":
                                st.error("⚠️ " + _ane["reason"]); st.stop()
                            final_disease = _disease_with_anemia(disease, _ane)
                            
                            ws = spreadsheet.worksheet(target_sheet)
                            
                            if category == "👶 Anganwadi":
                                # Col P Entry_Source written tolerantly
                                # even before its header is added.
                                new_row = [screening_date, selected_inst, new_name, str(new_dob), new_gender, height_val, weight_val, muac_val, hb_val, final_disease, new_contact, new_techo, final_status, "Pending", new_class, _new_source]
                            else:
                                new_row = [screening_date, selected_inst, new_name, str(new_dob), new_gender, height_val, weight_val, hb_val, final_disease, new_contact, _new_source, "Pending", new_class]
                                
                            sheet_write_with_retry(lambda: ws.append_row(new_row), "new child screening append")
                            _m2_audit("child_registered", category,
                                      selected_inst, screening_date,
                                      status=final_status,
                                      anemia_label=_ane["label"],
                                      count=1, source=_new_source)
                            if category == "👶 Anganwadi" and final_status in ["SAM", "MAM"]:
                                _cmtc_referral_guard(screening_date, selected_inst, new_name, new_dob, new_contact, height_val, weight_val, muac_val, final_status, _m2_team, category)
                            
                            st.toast(f"✅ Successfully registered and screened {new_name}!", icon="🎉")
                            clear_module_caches(menu); get_recent_screenings.clear() 
                            import time
                            time.sleep(0.5)
                            st.rerun()

                else:
                    st.subheader("👤 Child Profile & History")
                    final_child_name = selected_child
                    
                    name_col = 'Beneficiary Name' if category == "👶 Anganwadi" else 'StudentName'
                    matched_rows = filtered_children[filtered_children[name_col].astype(str).str.strip() == selected_child]
                    
                    existing_class = ""
                    if not matched_rows.empty:
                        match = matched_rows.iloc[0]
                        dob = match.get('DoB' if category == "👶 Anganwadi" else 'DOB', 'N/A')
                        gender = match.get('Gender', 'N/A')
                        parent = match.get('Mother Name' if category == "👶 Anganwadi" else 'FatherName', 'N/A')
                        
                        hist_h = match.get('Height' if category=="👶 Anganwadi" else 'HEIGHT', 'N/A')
                        hist_w = match.get('Weight' if category=="👶 Anganwadi" else 'WEIGHT', 'N/A')
                        hist_disease = match.get('4d' if category=="👶 Anganwadi" else '4D', 'None')
                        hist_hb = match.get('Hb', 'N/A')
                        contact_val = match.get('CONTACT NUMBER', '')
                        existing_contact = str(contact_val) if str(contact_val) != "nan" else ""

                        if category != "👶 Anganwadi" and class_column:
                            existing_class = str(match.get(class_column, ''))
                            if existing_class.endswith('.0'): existing_class = existing_class[:-2]
                            if existing_class == 'nan': existing_class = ""

                        p_col1, p_col2, p_col3 = st.columns(3)
                        with p_col1: st.info(f"**DOB:** {dob}")
                        with p_col2: st.info(f"**Gender:** {gender}")
                        with p_col3: st.info(f"**Parent:** {parent}")

                        st.markdown("##### 🕰️️ Last Recorded Vitals (Baseline)")
                        h_cols = st.columns(4)
                        h_cols[0].metric("Prev Height", f"{hist_h} cm")
                        h_cols[1].metric("Prev Weight", f"{hist_w} kg")
                        h_cols[2].metric("Prev Hb", f"{hist_hb} %" if category != "👶 Anganwadi" else "N/A")
                        h_cols[3].metric("Prev 4D", str(hist_disease))

                        st.divider()

                        _record_source = _m2_record_source(category)
                        _entry_source = st.radio(
                            "Entry source", [M2_SOURCE_PRESENT,
                                             _record_source,
                                             M2_SOURCE_PREVIOUS],
                            horizontal=True,
                            key="m2_entry_source_" + str(selected_child).replace(" ", "_"),
                            format_func=lambda v: _m2_source_display(
                                v, category))
                        if _entry_source == M2_SOURCE_PREVIOUS:
                            st.warning("⚠️ Previous vitals above are reference only. Copying them cannot be saved as a new screening - select Present or {} and enter today's values.".format(_m2_source_display(_record_source, category)))
                        elif _entry_source in M2_RECORD_SOURCES:
                            if category == "👶 Anganwadi":
                                st.info("📋 AWW Record: values from Anganwadi worker / Poshan record, child not physically present. Counts covered, labelled AWW Record.")
                            else:
                                st.info("📋 School Record: values from school record, child not physically present in school. Counts covered, labelled School Record.")
                        
                        # Delete: Super Admin only, explicit confirmation,
                        # row re-verified immediately before deletion.
                        if _m2_can(current_user, "delete", _m2_team):
                            with st.expander("🗑️ Admin: delete screening / roster entry"):
                                st.warning("Delete cannot be undone from the app. Nightly backup is the recovery path.")
                                _del_date = st.date_input("Screening date to delete", key="m2_delete_date")
                                _del_confirm = st.checkbox("I confirm deleting this screening entry", key="m2_delete_confirm")
                                if st.button("🗑️ Delete screening entry", key="m2_delete_screening"):
                                    if not _del_confirm:
                                        st.error("Tick confirmation first. Nothing deleted.")
                                    elif _m2_guard("delete", _m2_team):
                                        _ws_del = spreadsheet.worksheet(target_sheet)
                                        _vals = _ws_del.get_all_values()
                                        _hits = [i + 1 for i, r in enumerate(_vals)
                                                 if _m2_row_verified(r, _del_date, selected_inst, final_child_name)]
                                        if len(_hits) != 1:
                                            st.error("Found {} matching entries; delete stopped for safety.".format(len(_hits)))
                                        else:
                                            _fresh = _ws_del.get_all_values()
                                            if not _m2_row_verified(_fresh[_hits[0] - 1], _del_date, selected_inst, final_child_name):
                                                st.error("Record changed just now. Nothing deleted.")
                                            else:
                                                sheet_write_with_retry(lambda: _ws_del.delete_rows(_hits[0]), "screening delete")
                                                _m2_audit("screening_deleted", category, selected_inst, _del_date, count=1, outcome="deleted")
                                                st.success("Screening entry deleted.")
                                                clear_module_caches(menu); get_recent_screenings.clear()
                                                st.rerun()
                                _roster_confirm = st.checkbox("I confirm removing this child from the roster", key="m2_roster_delete_confirm")
                                if st.button("🗑️ Delete roster entry", key="m2_delete_roster"):
                                    if not _roster_confirm:
                                        st.error("Tick confirmation first. Nothing deleted.")
                                    elif _m2_guard("delete", _m2_team):
                                        _master_tab = "aw new data" if category == "👶 Anganwadi" else "1240315 ALL STUDENTS NAMES"
                                        _ws_ros = spreadsheet.worksheet(_master_tab)
                                        _vals = _ws_ros.get_all_values()
                                        _header = [str(c).strip() for c in _vals[0]] if _vals else []
                                        _name_i = _header.index(name_col) if name_col in _header else -1
                                        _inst_name = "AWC Name" if category == "👶 Anganwadi" else "School"
                                        _inst_i = _header.index(_inst_name) if _inst_name in _header else -1
                                        _hits = [i + 1 for i, r in enumerate(_vals[1:], start=1)
                                                 if _name_i >= 0 and _inst_i >= 0 and len(r) > max(_name_i, _inst_i)
                                                 and str(r[_name_i]).strip() == final_child_name.strip()
                                                 and str(r[_inst_i]).strip() == selected_inst.strip()]
                                        if len(_hits) != 1:
                                            st.error("Found {} matching roster entries; delete stopped for safety.".format(len(_hits)))
                                        else:
                                            sheet_write_with_retry(lambda: _ws_ros.delete_rows(_hits[0]), "roster delete")
                                            _m2_audit("roster_deleted", category, selected_inst, today_string, count=1, outcome="deleted")
                                            st.success("Roster entry deleted. Press Sync.")
                                            st.rerun()

                        if _entry_source != M2_SOURCE_PREVIOUS:
                            st.divider()
                            st.subheader("🩺 Enter New Screening Vitals")
                            
                            safe_key = str(selected_child).replace(" ", "_")
                            if True:  # live preview inputs
                                screening_date = st.date_input("Date of Screening")
                                
                                sc1, sc2, sc3 = st.columns(3)
                                with sc1: updated_contact = st.text_input("📞 Contact Number", value=existing_contact, max_chars=10)
                                with sc2: updated_class = st.text_input("🏫 Class / Std", value=existing_class)
                                with sc3: techo_id = st.text_input("🆔 Techo ID") if category == "👶 Anganwadi" else "N/A"
                                
                                v1, v2, v3, v4 = st.columns(4)
                                with v1: h_str = st.text_input("Height (cm)")
                                with v2: w_str = st.text_input("Weight (kg)")
                                with v3: m_str = st.text_input("MUAC (cm)") if category == "👶 Anganwadi" else "0"
                                with v4: hb_str = st.text_input("Hb (g/dL)")
                                oedema_str = st.selectbox("Bilateral pitting oedema?", ["No", "Yes"], key=f"oedema_{safe_key}") if category == "👶 Anganwadi" else "No"
                                
                                # 🚀 MULTI-SELECT UPGRADE
                                disease_selections = st.multiselect("🦠 Disease Identified (4D)", options=MASTER_4D_DICT, default=["None"])
                                if "None" in disease_selections and len(disease_selections) > 1:
                                    disease_selections.remove("None")
                                disease = " + ".join(disease_selections) if disease_selections else "None"
                                
                                _age_m = _age_months(dob, screening_date)
                                _nut_preview, _ane_preview = _clinical_preview(_age_m, gender, safe_float(h_str) or None, safe_float(w_str) or None, safe_float(m_str) or None, safe_float(hb_str) or None, oedema_str == "Yes")
                                save_btn = st.button("💾 Save Screening Data")

                            if save_btn:
                                ws = spreadsheet.worksheet(target_sheet)
                                all_recs = ws.get_all_values()
                                
                                row_to_update = None
                                existing_row = []
                                
                                for idx, r in enumerate(all_recs):
                                    if _m2_row_verified(r, screening_date, selected_inst, final_child_name):
                                        row_to_update = idx + 1
                                        existing_row = r + [""] * 15  
                                        break

                                has_new_h = str(h_str).strip() != ""
                                has_new_w = str(w_str).strip() != ""
                                has_new_m = str(m_str).strip() != "" if category == "👶 Anganwadi" else False
                                has_new_hb = str(hb_str).strip() != ""
                                has_new_disease = str(disease).strip().lower() not in ["", "none"]

                                if row_to_update:
                                    merged_h = safe_float(h_str) if has_new_h else safe_float(existing_row[5])
                                    merged_w = safe_float(w_str) if has_new_w else safe_float(existing_row[6])
                                    
                                    if category == "👶 Anganwadi":
                                        merged_m = safe_float(m_str) if has_new_m else safe_float(existing_row[7])
                                        merged_hb = safe_float(hb_str) if has_new_hb else safe_float(existing_row[8])
                                        raw_disease = disease if has_new_disease else (existing_row[9] if str(existing_row[9]).strip() != "" else "None")
                                        merged_contact = updated_contact if str(updated_contact).strip() != "" else existing_row[10]
                                        merged_techo = techo_id if str(techo_id).strip() not in ["", "N/A"] else existing_row[11]
                                        
                                        _nut = classify_nutrition(_age_months(dob, screening_date), gender, merged_h, merged_w, merged_m, oedema_str == "Yes")
                                        merged_status = _nut["status"]
                                        merged_class = updated_class if str(updated_class).strip() != "" else existing_row[14]
                                        
                                        _ane = classify_anemia(_age_months(dob, screening_date), gender, merged_hb)
                                        if _ane["label"] == "Invalid":
                                            st.error("⚠️ " + _ane["reason"]); st.stop()
                                        merged_disease = _disease_with_anemia(raw_disease, _ane)
                                        
                                        new_row = [str(screening_date), selected_inst, final_child_name, str(dob), str(gender), merged_h, merged_w, merged_m, merged_hb, merged_disease, merged_contact, merged_techo, merged_status, "Pending", merged_class, _entry_source]
                                    else:
                                        merged_hb = safe_float(hb_str) if has_new_hb else safe_float(existing_row[7])
                                        raw_disease = disease if has_new_disease else (existing_row[8] if str(existing_row[8]).strip() != "" else "None")
                                        merged_contact = updated_contact if str(updated_contact).strip() != "" else existing_row[9]
                                        _nut = classify_nutrition(_age_months(dob, screening_date), gender, merged_h, merged_w, None, False)
                                        merged_class = updated_class if str(updated_class).strip() != "" else existing_row[12]
                                        
                                        _ane = classify_anemia(_age_months(dob, screening_date), gender, merged_hb)
                                        if _ane["label"] == "Invalid":
                                            st.error("⚠️ " + _ane["reason"]); st.stop()
                                        merged_disease = _disease_with_anemia(raw_disease, _ane)
                                        
                                        new_row = [str(screening_date), selected_inst, final_child_name, str(dob), str(gender), merged_h, merged_w, merged_hb, merged_disease, merged_contact, _entry_source, "Pending", merged_class]
                                        
                                    if not _m2_guard("edit", _m2_team, screening_date):
                                        st.stop()
                                    _fresh = ws.get_all_values()
                                    _fresh_row = _fresh[row_to_update - 1] if 0 < row_to_update <= len(_fresh) else []
                                    if not _m2_row_verified(_fresh_row, screening_date, selected_inst, final_child_name):
                                        st.error("⚠️ This record changed in the Sheet just now. Press Sync and check before editing. Nothing was saved.")
                                        st.stop()
                                    sheet_write_with_retry(lambda: ws.update(range_name=f"A{row_to_update}", values=[new_row]), "screening record update")
                                    _m2_audit("screening_edited", category,
                                              selected_inst, screening_date,
                                              status=merged_status if category == "👶 Anganwadi" else _nut["status"],
                                              anemia_label=_ane["label"],
                                              count=1, source=_entry_source)
                                    st.toast(f"✅ Safely merged records for {final_child_name}!", icon="🤝")
                                    if category == "👶 Anganwadi" and merged_status in ["SAM", "MAM"]:
                                        _cmtc_referral_guard(str(screening_date), selected_inst, final_child_name, dob, merged_contact, merged_h, merged_w, merged_m, merged_status, _m2_team, category)
                                        
                                else:
                                    height_val = safe_float(h_str)
                                    weight_val = safe_float(w_str)
                                    muac_val = safe_float(m_str)
                                    hb_val = safe_float(hb_str)
                                    _nut = classify_nutrition(_age_months(dob, screening_date), gender, height_val, weight_val, muac_val, oedema_str == "Yes")
                                    final_status = _nut["status"]
                                    _ane = classify_anemia(_age_months(dob, screening_date), gender, hb_val)
                                    if _ane["label"] == "Invalid":
                                        st.error("⚠️ " + _ane["reason"]); st.stop()
                                    final_disease = _disease_with_anemia(disease, _ane)
                                    
                                    if category == "👶 Anganwadi":
                                        new_row = [str(screening_date), selected_inst, final_child_name, str(dob), str(gender), height_val, weight_val, muac_val, hb_val, final_disease, updated_contact, techo_id, final_status, "Pending", updated_class, _entry_source]
                                    else:
                                        new_row = [str(screening_date), selected_inst, final_child_name, str(dob), str(gender), height_val, weight_val, hb_val, final_disease, updated_contact, _entry_source, "Pending", updated_class]

                                    if not _m2_guard("save", _m2_team):
                                        st.stop()
                                    sheet_write_with_retry(lambda: ws.append_row(new_row), "screening append")
                                    _m2_audit("screening_saved", category,
                                              selected_inst, screening_date,
                                              status=final_status,
                                              anemia_label=_ane["label"],
                                              count=1, source=_entry_source)
                                    st.toast(f"✅ New screening saved for {final_child_name}!", icon="🎉")
                                    if category == "👶 Anganwadi" and final_status in ["SAM", "MAM"]:
                                        _cmtc_referral_guard(str(screening_date), selected_inst, final_child_name, dob, updated_contact, height_val, weight_val, muac_val, final_status, _m2_team, category)
                            
                                clear_module_caches(menu); get_recent_screenings.clear() 
                                import time
                                time.sleep(0.5) 
                                st.rerun()

    # ==========================================
    # 🏫 VIEW 2: INSTITUTION COVERAGE ENGINE
    # ==========================================
    elif _m2_view == "🏫 Institution Coverage":
        st.subheader("🏫 Institution Coverage Engine v2")
        st.write("Which institutions are complete, partial, or not "
                 "yet visited this cycle — and where pending work is.")
        _coverage_locked = _auth_locked_team(current_user)
        c_col1, c_col2 = st.columns(2)
        with c_col1:
            if _coverage_locked:
                _cov_team_choice = _coverage_locked
                st.info(f"👥 Your team: {_coverage_locked} (locked)")
            else:
                _cov_team_choice = st.selectbox(
                    "👥 Team:", ["Both teams", "TEAM-1240315",
                                 "TEAM-1240309"],
                    key="m2_cov_team")
        with c_col2:
            view_category = st.radio(
                "Category:", ["👶 Anganwadis", "🏫 Schools"],
                horizontal=True, key="m2_cov_category")
        _cov_category = ("👶 Anganwadi"
                         if view_category == "👶 Anganwadis"
                         else "🏫 Schools")
        _cov_allowed = _m2_allowed_teams(current_user, _cov_team_choice)
        _cov_window = _m2_cycle_window(_cov_category)
        st.caption(
            "📅 Current cycle: {} ({} to {}). Anganwadi Cycle 1 "
            "and Cycle 2 are shown together for once-vs-twice; "
            "school is FY once a year.".format(
                _cov_window["label"],
                _cov_window["start"].strftime("%d-%m-%Y"),
                _cov_window["end"].strftime("%d-%m-%Y")))

        _cov_team_key = ("BOTH" if _cov_team_choice == "Both teams"
                         else _m2_team_id(_cov_team_choice))
        with st.spinner("Building coverage…"):
            _cov_result = _fetch_coverage_v2(
                _cov_team_key, view_category,
                _module_sync_generation(menu),
                _cov_window["start"].isoformat())
        _cov_rows = _cov_result["rows"]
        if _cov_result["invalid_dates"]:
            st.caption("⚠️ {} daily-log rows have unreadable dates "
                       "and are not counted.".format(
                           _cov_result["invalid_dates"]))
        if _cov_result["ambiguous_logs"]:
            st.caption("ℹ️ Some institution names exist in both "
                       "teams; daily logs have no team column, so "
                       "those counts appear on both team rows.")
        if not _cov_rows:
            st.warning("No institutions found for this team/category.")
        else:
            _sum = _cov_summary(_cov_rows, _cov_category)
            st.markdown("### 📊 Summary")
            _s1, _s2, _s3, _s4 = st.columns(4)
            _s1.metric("Institutions", _sum["institutions"])
            _s2.metric("🟢 Complete", _sum["complete"])
            _s3.metric("🟡 Partial", _sum["partial"])
            _s4.metric("🔴 Not visited", _sum["not_visited"])
            _s5, _s6, _s7, _s8 = st.columns(4)
            _s5.metric("Target", f"{_sum['target']:,}")
            _s6.metric("Covered", f"{_sum['covered']:,}")
            _s7.metric("Pending", f"{_sum['pending']:,}")
            _s8.metric("Coverage %", f"{_sum['coverage_pct']}%")
            st.caption(
                "Source split: Present {:,} | {} {:,} | Screened "
                "(source not recorded) {:,} | +New/Excess {:,}.".format(
                    _sum["present"], _sum["record_label"],
                    _sum["record"], _sum["unknown"], _sum["excess"]))
            if _cov_category == "👶 Anganwadi":
                st.caption(
                    "🔁 Anganwadi year: Cycle 1 covered {:,} "
                    "({}%) | Cycle 2 covered {:,} ({}%) | "
                    "institutions screened in both cycles {} | "
                    "only Cycle 1 {} | neither {} | children "
                    "covered in both cycles {:,}.".format(
                        _sum["cycle1_covered"], _sum["cycle1_pct"],
                        _sum["covered"], _sum["coverage_pct"],
                        _sum["institutions_both_cycles"],
                        _sum["institutions_cycle1_only"],
                        _sum["institutions_neither"],
                        _sum["children_both_cycles"]))
            st.markdown("### 📋 Institution hit-list")
            _villages = ["All villages"] + sorted(
                {r["Village"] for r in _cov_rows
                 if r["Village"] and r["Village"] != "—"})
            f1, f2, f3 = st.columns(3)
            _village_filter = f1.selectbox(
                "Village", _villages, key="m2_cov_village")
            _status_filter = f2.multiselect(
                "Status", ["Not visited", "Visited, pending",
                           "Partial", "Complete"],
                default=["Not visited", "Visited, pending",
                         "Partial"],
                key="m2_cov_status")
            _pending_only = f3.checkbox(
                "Pending work only", value=True,
                key="m2_cov_pending_only")
            _display_rows = _cov_filter(
                _cov_rows, village=_village_filter,
                statuses=_status_filter or None,
                pending_only=_pending_only)
            _official_rows = _cov_official_rows(_display_rows)
            st.dataframe(pd.DataFrame(_official_rows),
                         use_container_width=True, hide_index=True)
            st.caption("Default order: not visited first, then "
                       "pending descending — tomorrow's work on top.")
            _export_team = _m2_team_id(_cov_team_choice)
            _can_export = (
                _m2_preset(current_user) == "Super Admin"
                or _m2_can(current_user, "export", _export_team))
            if _can_export:
                st.download_button(
                    "⬇️ Export official coverage CSV",
                    data=pd.DataFrame(_official_rows).to_csv(
                        index=False).encode("utf-8"),
                    file_name="coverage_{}_{}.csv".format(
                        _cov_team_key.lower(), view_category),
                    mime="text/csv", key="m2_coverage_export",
                    on_click=lambda: _m2_audit(
                        "coverage_exported", view_category, "",
                        datetime.date.today(),
                        count=len(_official_rows),
                        outcome="exported"))
            else:
                st.caption("Export: Admin / Medical Officer only.")

# ==========================================
# MODULE 3: 4D DEFECT REGISTRY & CASE MANAGEMENT
# ==========================================
elif menu == "3. 4D Defect Registry":
    render_header("4D Defect Command Center", "Clinical Registry & Enhanced Refer Card Generator", "📋", "#8b5cf6")

    # 🔄 SYNC BUTTON
    if st.button("🔄 Sync & Refresh Database"):
        clear_module_caches(menu)
        st.toast("Database refreshed!", icon="✅")
        import time
        time.sleep(0.5)
        st.rerun()

    # 🏗️ STEP 1: THE MASTER CLINICAL DICTIONARY (THE BRAIN)
    # Maps field shorthand to official RBSK terminology instantly in-memory.
    rbsk_disease_map = {
        "RE": "Refractive Error (RE)",
        "DC": "Dental Caries (DC)",
        "DENTAL C": "Dental Caries (DC)",
        "CHD": "Congenital Heart Disease (CHD)",
        "SAM": "Severe Acute Malnutrition (SAM)",
        "MAM": "Moderate Acute Malnutrition (MAM)",
        "OM": "Otitis Media (OM/CSOM)",
        "CSOM": "Otitis Media (OM/CSOM)",
        "CLEFT LIP": "Cleft Lip & Palate",
        "CLEFT PALATE": "Cleft Lip & Palate",
        "CLUB FOOT": "Club Foot",
        "CLUBFOOT": "Club Foot",
        "DDH": "Developmental Dysplasia of Hip",
        "BITOT": "Vitamin A Deficiency (Bitot's Spots)",
        "BITOTS": "Vitamin A Deficiency (Bitot's Spots)",
        "RICKETS": "Vitamin D Deficiency (Rickets)",
        "GOITER": "Goiter",
        "SKIN": "Skin Conditions (Scabies/Fungal)",
        "SCABIES": "Skin Conditions (Scabies/Fungal)",
        "RHD": "Rheumatic Heart Disease (RHD)",
        "ASTHMA": "Reactive Airway Disease / Asthma",
        "RAD": "Reactive Airway Disease / Asthma",
        "WORMS": "Worms / Krimi",
        "KRIMI": "Worms / Krimi",
        "MOTOR DELAY": "Motor Delay",
        "SPEECH DELAY": "Speech & Language Delay",
        "COGNITIVE DELAY": "Cognitive Delay",
        "AUTISM": "Suspected Autism / ADHD",
        "ADHD": "Suspected Autism / ADHD",
        "FEVER": "Fever / Viral Illness"
    }

    # 🗄️ STEP 2: THE DATA SCRUBBING PIPELINE (THE FILTER)
    import re
    def scrub_disease_string(raw_text):
        if not isinstance(raw_text, str) or raw_text.strip() == "":
            return "None"
        # Uppercase and split by comma or plus sign
        chunks = re.split(r'[,+]', raw_text.upper())
        cleaned_chunks = []
        for chunk in chunks:
            c = chunk.strip()
            if c and c not in ['NONE', 'NAN', 'N/A', 'NULL']:
                # Lookup in map. If not found, keep the original text to prevent data loss.
                mapped = rbsk_disease_map.get(c, c) 
                if mapped not in cleaned_chunks:
                    cleaned_chunks.append(mapped)
        return " + ".join(cleaned_chunks) if cleaned_chunks else "None"

    # --- 1. DATA PRE-PROCESSING ---
    team_lookup = {}
    if not df_aw.empty:
        aw_loc_key = next((c for c in df_aw.columns if any(k in str(c).upper() for k in ["INSTITUTE", "AWC", "CENTER", "AWC NAME"])), None)
        aw_team_key = next((c for c in df_aw.columns if "TEAM" in str(c).upper()), None)
        if aw_loc_key and aw_team_key:
            team_lookup.update(dict(zip(df_aw[aw_loc_key].astype(str).str.strip(), df_aw[aw_team_key].astype(str).str.strip())))
            
    if not df_directory.empty:
        sch_loc_key = next((c for c in df_directory.columns if any(k in str(c).upper() for k in ["INSTITUTION", "SCHOOL"])), None)
        sch_team_key = next((c for c in df_directory.columns if "TEAM" in str(c).upper()), None)
        if sch_loc_key and sch_team_key:
            team_lookup.update(dict(zip(df_directory[sch_loc_key].astype(str).str.strip(), df_directory[sch_team_key].astype(str).str.strip())))

    def get_anemia_status(hb_val, dob_val="", sex_val="", on_date=None):
        _ane = classify_anemia(_age_months(dob_val, on_date), sex_val, hb_val)
        return _ane["display"] if _ane["label"] in ("Severe Anemia", "Moderate Anemia", "Mild Anemia", "Normal") else ""

    def get_val_from_row(row, cols, search_terms, default="N/A"):
        for c in cols:
            if any(term in c.lower() for term in search_terms):
                val = str(row[c]).strip()
                return val if val.lower() not in ['nan', ''] else default
        return default

    aw_logs, sch_logs, _ = get_daily_logs()

    def is_significant(val):
        v = str(val).strip().lower()
        return v not in ['', 'nan', 'none', 'no', 'null', 'na', 'n/a', 'false', 'normal', '-', 'absent']

    all_live_defects = []
    for source_type, df in [("Anganwadi", aw_logs), ("School", sch_logs)]:
        if not df.empty:
            d_col = next((c for c in df.columns if c.lower() in ['disease', 'diseases', '4d']), None)
            s_col = next((c for c in df.columns if c.lower() in ['status', 'sam', 'mam']), None)
            hb_col = next((c for c in df.columns if c.lower() in ['hb', 'hemoglobin']), None)
            inst_col = next((c for c in df.columns if any(k in c.lower() for k in ['inst', 'school', 'awc', 'anganwadi', 'center'])), None)
            gender_col = next((c for c in df.columns if any(k in c.lower() for k in ['gender', 'sex'])), None)
            
            for _, row in df.iterrows():
                hb_val = row[hb_col] if hb_col else 0
                anemia_status = get_anemia_status(hb_val, row.get('DOB', row.get('DoB', '')), row.get('Gender', ''), row.get('Screening Date', row.get('Date', None)))
                has_disease = is_significant(row[d_col]) if d_col else False
                has_status = is_significant(row[s_col]) if s_col else False
                has_anemia = anemia_status != "" and "Normal" not in anemia_status
                
                if has_disease or has_status or has_anemia:
                    inst_name = str(row[inst_col]).strip() if inst_col else "Unknown"
                    raw_g = str(row[gender_col]).upper() if gender_col else "U"
                    clean_g = "Male" if raw_g.startswith('M') else "Female" if raw_g.startswith('F') else "Unknown"
                    
                    cond_list = []
                    
                    # ⚙️ STEP 3: INJECT INTO THE GLOBAL DATA ENGINE
                    # Now every condition entering the live registry is instantly purified!
                    if has_disease: 
                        scrubbed_d = scrub_disease_string(str(row[d_col]))
                        if scrubbed_d != "None": cond_list.extend(scrubbed_d.split(" + "))
                    
                    if has_status: 
                        scrubbed_s = scrub_disease_string(str(row[s_col]))
                        if scrubbed_s != "None": cond_list.extend(scrubbed_s.split(" + "))
                    
                    if has_anemia: 
                        if anemia_status not in cond_list: cond_list.append(anemia_status)
                    
                    # Deduplicate any overlapping conditions cleanly
                    unique_conds = list(dict.fromkeys(cond_list))
                    final_condition_string = " + ".join(unique_conds)

                    all_live_defects.append({
                        "Date": str(row.get('Date', row.get('Screening Date', 'Unknown'))),
                        "Name": str(row.get('Child Name', row.get('Student Name', 'Unknown'))),
                        "Institution": inst_name,
                        "Team": team_lookup.get(inst_name, "Unassigned"),
                        "Gender": clean_g,
                        "Condition": final_condition_string,
                        "Contact": str(row.get('Contact', row.get('Mobile No', 'N/A'))),
                        "DOB": str(row.get('DOB', 'N/A')),
                        "Father": str(row.get('Father', row.get('Parent Name', 'N/A'))),
                        "Height": get_val_from_row(row, df.columns, ['height', 'ht', 'ઊંચાઈ']),
                        "Weight": get_val_from_row(row, df.columns, ['weight', 'wt', 'વજન']),
                        "MUAC": get_val_from_row(row, df.columns, ['muac']) if source_type == "Anganwadi" else "N/A",
                        "Hb": str(hb_val) if hb_val != 0 else "N/A",
                        "Class": get_val_from_row(row, df.columns, ['class', 'std', 'standard', 'ધોરણ']) if source_type == "School" else "N/A",
                        "Type": source_type
                    })

    # --- 2. PREP HISTORICAL DATA (For Tabs 1 & 2) ---
    df_hist = pd.DataFrame()
    hist_team_options = []
    
    if not df_4d.empty:
        df_hist = df_4d.copy()
        df_hist.columns = df_hist.columns.str.strip()
        
        for req_col in ['Current Status', 'Next Follow-Up Date', 'Remarks']:
            if req_col not in df_hist.columns:
                df_hist[req_col] = ''
                
        t_col = next((c for c in df_hist.columns if 'TEAM' in c.upper()), None)
        if t_col:
            hist_team_options = sorted([str(x).strip() for x in df_hist[t_col].unique() if str(x).strip() and str(x).lower() not in ['nan', 'none']])

    # --- 3. TABBED INTERFACE (UPGRADED WITH TAB 5) ---
    tab_action, tab_logger, tab_live, tab_card, tab_bifurcation = st.tabs([
        "🚨 1. Action Desk", "📞 2. Follow-Up Logger", "🌍 3. Live Daily Registry", "🪪 4. Refer Card Print", "🗂️ 5. Disease Bifurcation"
    ])

    # 🚨 TAB 1: ACTION DESK
    with tab_action:
        st.subheader("🎯 Full Action Desk (Pending Cases)")
        a_f1, a_f2 = st.columns(2)
        with a_f1: a_team = st.selectbox("👤 Filter by Team:", ["-- All --"] + hist_team_options, key="act_team")
        with a_f2: a_gen = st.selectbox("⚖️ Filter by Gender:", ["-- All --", "Male", "Female"], key="act_gen")

        if not df_hist.empty:
            df_act = df_hist.copy()
            
            if a_team != "-- All --" and t_col:
                df_act = df_act[df_act[t_col].astype(str).str.upper().str.strip() == a_team.upper()]
            if a_gen != "-- All --":
                g_col = next((c for c in df_act.columns if any(k in c.upper() for k in ['GENDER', 'SEX'])), None)
                if g_col: df_act = df_act[df_act[g_col].astype(str).str.upper().str.startswith(a_gen[0])]
            
            df_act['Parsed_Next_Date'] = pd.to_datetime(df_act.get('Next Follow-Up Date', ''), errors='coerce', dayfirst=True)
            import datetime
            today_ts = pd.Timestamp(datetime.date.today())
            
            full_action_list = df_act[
                (df_act['Current Status'].astype(str).str.upper() != 'CURED/RESOLVED') & 
                ((df_act['Parsed_Next_Date'] <= today_ts) | (df_act['Parsed_Next_Date'].isna()))
            ]
            
            st.write(f"Showing **{len(full_action_list)}** total children requiring follow-up.")
            st.dataframe(full_action_list[['NAME', 'VILLAGE', '4D', 'Current Status', 'Next Follow-Up Date']], 
                         use_container_width=True, hide_index=True)
        else: st.info("Historical data is empty.")

    # 📞 TAB 2: FOLLOW-UP LOGGER
    with tab_logger:
        st.subheader("📞 Interactive Case Logger")
        st.write("Double-click any cell below to edit! Edits will not save or reload the app until you click the save button.")
        
        l_f1, l_f2 = st.columns(2)
        with l_f1: l_team = st.selectbox("👤 Filter by Team:", ["-- All --"] + hist_team_options, key="log_team")
        with l_f2: l_gen = st.selectbox("⚖️ Filter by Gender:", ["-- All --", "Male", "Female"], key="log_gen")

        if not df_hist.empty:
            df_log_pool = df_hist.copy()
            
            if l_team != "-- All --" and t_col: 
                df_log_pool = df_log_pool[df_log_pool[t_col].astype(str).str.upper().str.strip() == l_team.upper()]
            if l_gen != "-- All --":
                g_col = next((c for c in df_log_pool.columns if any(k in c.upper() for k in ['GENDER', 'SEX'])), None)
                if g_col: df_log_pool = df_log_pool[df_log_pool[g_col].astype(str).str.upper().str.startswith(l_gen[0])]
            
            df_log_pool = df_log_pool.reset_index(drop=True)
            
            if not df_log_pool.empty:
                df_log_pool['Next Follow-Up Date'] = pd.to_datetime(df_log_pool['Next Follow-Up Date'], errors='coerce', dayfirst=True).dt.date
                
                editable_columns = ["Current Status", "Next Follow-Up Date", "Remarks"]
                disabled_columns = [c for c in df_log_pool.columns if c not in editable_columns]
                
                with st.form("logger_editor_form"):
                    edited_df = st.data_editor(
                        df_log_pool,
                        disabled=disabled_columns,
                        use_container_width=True,
                        hide_index=True,
                        key="interactive_logger",
                        column_config={
                            "Next Follow-Up Date": st.column_config.DateColumn(
                                "Next Follow-Up Date",
                                help="Select the next follow-up date",
                                format="DD/MM/YYYY",
                                step=1,
                            ),
                            "Current Status": st.column_config.SelectboxColumn(
                                "Current Status",
                                options=["Under Treatment", "Referred to CHC", "Surgery Scheduled", "Cured/Resolved"]
                            )
                        }
                    )
                    
                    submit_edits = st.form_submit_button("💾 Save All Changes to Master Sheet", type="primary")
                    
                    if submit_edits:
                        changes = []
                        for i in range(len(df_log_pool)):
                            old_stat = str(df_log_pool.loc[i, 'Current Status']).strip()
                            new_stat = str(edited_df.loc[i, 'Current Status']).strip()
                            old_date = str(df_log_pool.loc[i, 'Next Follow-Up Date']).strip()
                            new_date = str(edited_df.loc[i, 'Next Follow-Up Date']).strip()
                            old_rem = str(df_log_pool.loc[i, 'Remarks']).strip()
                            new_rem = str(edited_df.loc[i, 'Remarks']).strip()
                            
                            if old_stat != new_stat or old_date != new_date or old_rem != new_rem:
                                save_date = new_date if new_date not in ['NaT', 'None', ''] else ''
                                changes.append({
                                    'name': str(edited_df.loc[i, 'NAME']).strip(),
                                    '4d': str(edited_df.loc[i, '4D']).strip(),
                                    'status': new_stat if new_stat != 'nan' else '',
                                    'date': save_date,
                                    'remarks': new_rem if new_rem != 'nan' else ''
                                })
                        
                        if changes:
                            try:
                                with st.spinner("Saving changes to Google Sheets..."):
                                    ws = spreadsheet.worksheet("4d_list")
                                    all_v = ws.get_all_values()
                                    heads = all_v[0]
                                    
                                    n_idx = heads.index("NAME")
                                    d_idx = heads.index("4D")
                                    s_idx = heads.index("Current Status") if "Current Status" in heads else None
                                    dt_idx = heads.index("Next Follow-Up Date") if "Next Follow-Up Date" in heads else None
                                    r_idx = heads.index("Remarks") if "Remarks" in heads else None
                                    
                                    from gspread.cell import Cell
                                    cells_to_write = []
                                    for ch in changes:
                                        for i, row in enumerate(all_v):
                                            if i > 0 and str(row[n_idx]).strip() == ch['name'] and str(row[d_idx]).strip() == ch['4d']:
                                                if s_idx is not None: cells_to_write.append(Cell(i+1, s_idx+1, ch['status']))
                                                if dt_idx is not None: cells_to_write.append(Cell(i+1, dt_idx+1, ch['date']))
                                                if r_idx is not None: cells_to_write.append(Cell(i+1, r_idx+1, ch['remarks']))
                                                break
                                    if cells_to_write:
                                        sheet_write_with_retry(
                                            lambda: ws.update_cells(cells_to_write),
                                            "4D registry update",
                                        )
                                    st.success(f"Successfully updated {len(changes)} child(ren)!")
                                    clear_module_caches(menu)
                                    import time
                                    time.sleep(0.5)
                                    st.rerun()
                            except Exception as e:
                                st.error(f"Error saving to sheet: {e}")
                        else:
                            st.info("No edits detected. Nothing to save.")
            else:
                st.success("No children found for this specific filter.")
        else:
            st.info("Historical data is empty.")

    # 🌍 TAB 3: LIVE REGISTRY
    with tab_live:
        st.subheader("🌍 Live Daily Defect Registry")
        r_f1, r_f2 = st.columns(2)
        
        df_live_base = pd.DataFrame(all_live_defects)
        
        if not df_live_base.empty:
            inst_options = sorted(list(df_live_base['Institution'].unique()))
            with r_f1: r_inst = st.selectbox("🏢 Institution:", ["-- All --"] + inst_options, key="reg_inst")
            with r_f2: r_gen = st.selectbox("⚖️ Gender:", ["-- All --", "Male", "Female"], key="reg_gen_live")
            
            df_live_filtered = df_live_base.copy()
            if r_inst != "-- All --": df_live_filtered = df_live_filtered[df_live_filtered['Institution'] == r_inst]
            if r_gen != "-- All --": df_live_filtered = df_live_filtered[df_live_filtered['Gender'] == r_gen]
            
            st.write(f"Showing **{len(df_live_filtered)}** defects screened today.")
            st.dataframe(df_live_filtered[['Date', 'Name', 'Institution', 'Condition', 'Contact', 'Gender']], 
                         use_container_width=True, hide_index=True)
        else: st.info("No defects screened today.")

    # 🪪 TAB 4: REFER CARD PRINT (GUJARATI)
    with tab_card:
        st.subheader("🪪 Official Refer Card Center (Perfect Gujarati)")
        
        df_card_base = pd.DataFrame(all_live_defects)
        
        if not df_card_base.empty:
            c_f1, c_f2 = st.columns(2)
            inst_list_card = sorted(list(df_card_base['Institution'].unique()))
            with c_f1: sel_inst_card = st.selectbox("🏢 Institution:", ["-- All --"] + inst_list_card, key="card_inst_new")
            with c_f2: c_gen_card = st.selectbox("⚖️ Gender:", ["-- All --", "Male", "Female"], key="card_gen_new")

            df_card_filtered = df_card_base.copy()
            if sel_inst_card != "-- All --": df_card_filtered = df_card_filtered[df_card_filtered['Institution'] == sel_inst_card]
            if c_gen_card != "-- All --": df_card_filtered = df_card_filtered[df_card_filtered['Gender'] == c_gen_card]

            display_map = {f"{r['Name']} ({r['Institution']})": r for _, r in df_card_filtered.iterrows()}
            
            if "refer_card_ready" not in st.session_state:
                st.session_state.refer_card_ready = False
                
            with st.form("refer_card_form"):
                sel_c = st.selectbox("Select Child to Print Card:", ["-- Select --"] + sorted(list(display_map.keys())), key="print_child_select")
                
                st.write("### ✍️ Team Actions & Notes")
                action_c1, action_c2 = st.columns(2)
                with action_c1:
                    team_remarks = st.text_area("Doctor / Team Remarks (Editable)", placeholder="Add primary treatment notes here...")
                with action_c2:
                    refer_options = ["DEIC", "CMTC", "SDH", "PHC", "GATHANI HOSPITAL", "JAY AMBE CHAPARDA HOSPITAL"]
                    selected_refer_to = st.selectbox("Referred To (Editable)", refer_options)
                
                submitted = st.form_submit_button("🖨️ Prepare Print Card")
                
                if submitted:
                    if sel_c != "-- Select --":
                        p = display_map[sel_c]
                        st.session_state.report_data = {
                            "Name": p.get("Name", ""),
                            "DOB": p.get("DOB", ""), 
                            "Father": p.get("Father", ""),
                            "Mother": "", 
                            "Village": p.get("Village", "Visavadar"),
                            "Gender": p.get("Gender", ""),
                            "Age": get_age(p.get("DOB", "")) if "DOB" in p else "",
                            "Contact": p.get("Contact", ""),
                            "Institution": p.get("Institution", ""),
                            "Date": p.get("Date", str(datetime.date.today().strftime("%d-%m-%Y"))),
                            "Condition": p.get("Condition", ""),
                            "Height": p.get("Height", "N/A"),
                            "Weight": p.get("Weight", "N/A"),
                            "Hb": p.get("Hb", "N/A"),
                            "MO_Name": "Dr. NIHAR UPADHYAY",
                            "Remarks": team_remarks,
                            "Referred_To": selected_refer_to
                        }
                        st.session_state.refer_card_ready = True
                    else:
                        st.warning("Please select a child.")
                        st.session_state.refer_card_ready = False
                        
            if st.session_state.refer_card_ready:
                import os
                if not os.path.exists("NotoSansGujarati-Regular.ttf"):
                    st.error("🚨 CRITICAL: 'NotoSansGujarati-Regular.ttf' Font Missing from GitHub!")
                else:
                    try:
                        def generate_gujarati_refer_card(data):
                            from fpdf import FPDF
                            
                            # Use FPDF2 Engine for perfect text shaping
                            pdf = FPDF(unit='pt', format='A4')
                            pdf.add_page()
                            
                            # Native Gujarati Text Shaping!
                            pdf.add_font('Gujarati', '', 'NotoSansGujarati-Regular.ttf')
                            
                            # Outer Border
                            pdf.set_line_width(1)
                            pdf.rect(15, 15, 595.27 - 30, 841.89 - 30)
                            
                            # Header
                            pdf.set_font('Gujarati', '', 8)
                            pdf.text(20, 30, "G. P. Rjt. Ch-806 03-2025 60000 A4")
                            
                            pdf.set_font('Gujarati', '', 14)
                            pdf.set_xy(0, 45)
                            pdf.cell(595.27, 10, "શાળા આરોગ્ય - RASHTRIYA BAL SWASTHYA KARYAKRAM-RBSK", align='C')
                            
                            pdf.set_font('Gujarati', '', 16)
                            pdf.set_xy(0, 70)
                            pdf.cell(595.27, 10, "REFER CARD", align='C')
                            
                            pdf.line(15, 85, 595.27 - 15, 85)
                            
                            # --- 1. બાળકની માહિતી ---
                            pdf.set_fill_color(220, 220, 220)
                            pdf.rect(15, 95, 595.27 - 30, 25, style='F')
                            pdf.set_font('Gujarati', '', 12)
                            pdf.text(25, 112, "બાળકની માહિતી")
                            
                            pdf.set_font('Gujarati', '', 10)
                            y = 130
                            pdf.text(20, y, f"બાળકનું પુરું નામ : {data.get('Name', '')}")
                            pdf.text(320, y, f"FEMALE/MALE : {data.get('Gender', '')}")
                            pdf.text(450, y, "આઈ.ડી. નંબર : ________")
                            
                            y += 20
                            pdf.text(20, y, f"બાળકની જન્મ તારીખ : {data.get('DOB', '')}")
                            pdf.text(320, y, f"ઉંમર (વર્ષ અને મહિનામાં) : {data.get('Age', '')}")
                            
                            y += 20
                            pdf.text(20, y, f"બાળકના પિતાનું પુરું નામ : {data.get('Father', '')}")
                            pdf.text(320, y, f"પિતાનો મોબાઈલ નં. : {data.get('Contact', '')}")
                            
                            y += 20
                            pdf.text(20, y, f"ગામ/શહેર: {data.get('Village', '')}")
                            pdf.text(220, y, "તાલુકો : VISAVADAR")
                            pdf.text(400, y, "DISTRICT : JUNAGADH")
                            
                            y += 25
                            def draw_checkbox(x, y_pos, label):
                                pdf.rect(x, y_pos - 10, 10, 10)
                                pdf.text(x + 15, y_pos, label)
                                
                            draw_checkbox(20, y, "શાળાએ જતું")
                            draw_checkbox(120, y, "શાળાને ન જતું")
                            draw_checkbox(230, y, "આંગણવાડી")
                            draw_checkbox(330, y, "ડીલીવરી પોઈન્ટ (નવજાત બાળક)")
                            
                            y += 25
                            pdf.text(20, y, f"શાળા/આંગણવાડીનું નામ : {data.get('Institution', '')}")
                            pdf.text(320, y, "શાળા/આંગણવાડીનો સંપર્ક નં.: ________")
                            
                            y += 25
                            pdf.text(20, y, "શાળા/આંગણવાડીનું પુરું સરનામું : _______________________________________________")
                            
                            y += 25
                            pdf.text(20, y, "માતાનું નામ : ____________________")
                            pdf.text(220, y, "જાતિ :")
                            draw_checkbox(250, y, "જનરલ")
                            draw_checkbox(310, y, "SC")
                            draw_checkbox(360, y, "ST")
                            draw_checkbox(410, y, "OBC")
                            
                            y += 25
                            pdf.text(20, y, "રહેઠાણનું પુરું સરનામું : _______________________________________________________")
                            
                            y += 20
                            pdf.text(20, y, "4D :")
                            draw_checkbox(50, y, "BIRTH DEFECT")
                            draw_checkbox(140, y, "DEFICIENCIES")
                            draw_checkbox(240, y, "DISEASES")
                            draw_checkbox(350, y, "DEVELOPMENTAL DELAY")
                            draw_checkbox(510, y, "OTHERS")
                            
                            pdf.line(15, y + 15, 595.27 - 15, y + 15)
                            
                            # --- 2. તપાસણીની વિગત ---
                            y += 25
                            pdf.set_fill_color(220, 220, 220)
                            pdf.rect(15, y, 595.27 - 30, 25, style='F')
                            pdf.set_font('Gujarati', '', 12)
                            pdf.text(25, y + 17, "તપાસણીની વિગત")
                            
                            pdf.set_font('Gujarati', '', 10)
                            y += 35
                            pdf.text(20, y, "RBSK મોબાઈલ હેલ્થ ટીમ નંબર : MHT-1")
                            pdf.text(320, y, f"તપાસણી કર્યા તારીખ : {data.get('Date', '')}")
                            
                            y += 20
                            pdf.text(20, y, f"બાળકને તપાસણીમાં જોવા મળેલ તક્લીફ (રોગ/4D) : {data.get('Condition', '')}")
                            pdf.text(430, y, f"HT: {data.get('Height', '')}  WT: {data.get('Weight', '')}")
                            
                            y += 20
                            pdf.text(20, y, f"તપાસમાં આપેલ સારવાર : {data.get('Remarks', '')}")
                            
                            y += 20
                            pdf.text(20, y, f"સંદર્ભ સેવા માટે કઈ હોસ્પિટલ / DEIC રીફર કર્યું : {data.get('Referred_To', '')}")
                            
                            y += 20
                            pdf.text(20, y, f"તપાસ કરનાર તબીબનું નામ : {data.get('MO_Name', '')}")
                            pdf.text(320, y, "રીફર કરવાનું કારણ : _________________")
                            
                            y += 20
                            pdf.text(20, y, "હોદ્દો : MEDICAL OFFICER")
                            pdf.text(320, y, "CONTACT NO. : ___9624418178___")
                            
                            y += 20
                            pdf.text(20, y, "સહી અને સિક્કો :")
                            
                            # SEAL and SIGNATURE Logic
                            seal_path = "SEAL.jpeg"
                            if os.path.exists(seal_path):
                                pdf.image(seal_path, x=80, y=y, w=65)
                            else:
                                pdf.rect(80, y, 65, 65)
                                pdf.text(90, y + 30, "SEAL")
                                
                            sign_path = "sign.jpg"
                            if os.path.exists(sign_path):
                                pdf.image(sign_path, x=350, y=y, w=90)
                                
                            pdf.text(350, y + 70, "મેડીકલ ઓફિસર વિસાવદર")
                            
                            y += 85
                            pdf.line(15, y, 595.27 - 15, y)
                            
                            # --- 3. રીફર સેવાની માહિતી ---
                            y += 10
                            pdf.set_fill_color(220, 220, 220)
                            pdf.rect(15, y, 595.27 - 30, 25, style='F')
                            pdf.set_font('Gujarati', '', 12)
                            pdf.text(25, y + 17, "રીફર સેવાની માહિતી (રીફર સેવાના સ્થળે ડોકટરે જ ભરવું.)")
                            
                            pdf.set_font('Gujarati', '', 10)
                            y += 40
                            pdf.text(20, y, "સારવાર આપનાર નિષ્ણાંત તબીબનું નામ : ________________________________________")
                            pdf.text(350, y, "હોદો : ________________")
                            
                            y += 18
                            pdf.text(20, y, "(સરકારી / ખાનગી / સી. એમ. સેતુ / ચિરંજીવી)")
                            pdf.text(350, y, "સહી : ________________")
                            
                            y += 18
                            pdf.text(20, y, "રિફર કરેલ સ્થળ / સંસ્થા : _____________________________________________________")
                            
                            y += 18
                            pdf.text(20, y, "તપાસ અને તારણ : ______________________________________________________________")
                            
                            y += 18
                            pdf.text(20, y, "ફોલોઅપ સર્વિસ : ______________________________________________________________")
                            
                            y += 18
                            pdf.text(20, y, "મોબાઈલ હેલ્થ ટીમના તબીબ માટેની સુચના : _________________________________________")
                            
                            y += 18
                            pdf.text(20, y, "વધુ સારવારની જરૂર છે : _________________________________________________________")
                            pdf.text(400, y + 10, "હોસ્પિટલ/સંસ્થાનો સિક્કો")
                            
                            # Footer
                            pdf.set_font('Gujarati', '', 8)
                            pdf.text(320, 725, "Civil hospital junagadh, room number 218, second floor")
                            
                            return bytes(pdf.output())

                        pdf_bytes = generate_gujarati_refer_card(st.session_state.report_data)
                        
                        import base64
                        b64 = base64.b64encode(pdf_bytes).decode()
                        
                        # 🚀 Clean names for the OS filesystem
                        safe_name = str(st.session_state.report_data["Name"]).replace(" ", "_")
                        safe_inst = str(st.session_state.report_data["Institution"]).replace(" ", "_")
                        new_filename = f"ReferCard_{safe_inst}_{safe_name}.pdf"
                        
                        st.markdown(f'<a href="data:application/pdf;base64,{b64}" download="{new_filename}" style="display:block;padding:12px;background:#2563eb;color:white;text-align:center;font-weight:bold;border-radius:6px;text-decoration:none;">📄 Click Here to Download Perfect Replica PDF</a>', unsafe_allow_html=True)
                        
                    except ImportError:
                        st.error("🚨 Missing System Packages! Please add 'fpdf2' and 'uharfbuzz' to your requirements.txt file and let Streamlit reboot.")
                        st.stop()
                    except Exception as e:
                        st.error(f"Error generating PDF. Details: {e}")
        else:
            st.info("No children found in the live registry matching your filters today.")

    # 🗂️ TAB 5: DISEASE BIFURCATION (4D CATEGORIZATION)
    with tab_bifurcation:
        st.subheader("🗂️ Smart Disease Categorization Engine (4D)")
        st.write("Automatically groups manually typed field conditions into standardized 4D categories using your custom scrubbing pipeline.")
        
        # 🗄️ STEP 1: THE MASTER DISEASE DICTIONARY (You can expand this as your team finds new variations)
        rbsk_disease_map = {
            # Deficiencies
            'SAM': 'Deficiency (SAM)',
            'MAM': 'Deficiency (MAM)',
            'SEVERE ANEMIA': 'Deficiency (Severe Anemia)',
            'MODERATE ANEMIA': 'Deficiency (Moderate Anemia)',
            'MILD ANEMIA': 'Deficiency (Mild Anemia)',
            'ANEMIA': 'Deficiency (Anemia)',
            'VITAMIN A': 'Deficiency (Vitamin A)',
            'RICKETS': 'Deficiency (Rickets)',
            'MALNUTRITION': 'Deficiency (Malnutrition)',
            
            # Defects at Birth
            'CLEFT LIP': 'Defect at Birth (Cleft Lip)',
            'CLEFT PALATE': 'Defect at Birth (Cleft Palate)',
            'CLUB FOOT': 'Defect at Birth (Club Foot)',
            'CHD': 'Defect at Birth (CHD)',
            'NEURAL TUBE': 'Defect at Birth (Neural Tube Defect)',
            'DOWN SYNDROME': 'Defect at Birth (Down Syndrome)',
            
            # Childhood Diseases
            'DENTAL CARIES': 'Childhood Disease (Dental Caries)',
            'CARIES': 'Childhood Disease (Dental Caries)',
            'TOOTH DECAY': 'Childhood Disease (Dental Caries)',
            'SCABIES': 'Childhood Disease (Scabies)',
            'SKIN INFECTION': 'Childhood Disease (Skin Infection)',
            'OTITIS MEDIA': 'Childhood Disease (Otitis Media)',
            'EAR DISCHARGE': 'Childhood Disease (Otitis Media)',
            'ASTHMA': 'Childhood Disease (Asthma)',
            
            # Developmental Delays
            'VISION DELAY': 'Developmental Delay (Vision)',
            'VISION': 'Developmental Delay (Vision)',
            'HEARING DELAY': 'Developmental Delay (Hearing)',
            'HEARING': 'Developmental Delay (Hearing)',
            'SPEECH DELAY': 'Developmental Delay (Speech)',
            'SPEECH': 'Developmental Delay (Speech)',
            'MOTOR DELAY': 'Developmental Delay (Motor)',
            'AUTISM': 'Developmental Delay (Autism)',
            'ADHD': 'Developmental Delay (ADHD)'
        }

        # 🗄️ STEP 2: THE DATA SCRUBBING PIPELINE (THE FILTER)
        import re
        def scrub_disease_string(raw_text):
            if not isinstance(raw_text, str) or raw_text.strip() == "":
                return "None"
            
            # Uppercase and split by comma or plus sign
            chunks = re.split(r'[,+]', raw_text.upper())
            cleaned_chunks = []
            
            for chunk in chunks:
                c = chunk.strip()
                if c and c not in ['NONE', 'NAN', 'N/A', 'NULL', 'NORMAL', 'FALSE']:
                    # Lookup in map. If not found, keep the original text to prevent data loss.
                    mapped = rbsk_disease_map.get(c, c.title()) 
                    if mapped not in cleaned_chunks:
                        cleaned_chunks.append(mapped)
                        
            return " + ".join(cleaned_chunks) if cleaned_chunks else "Normal / None"
        
        df_bifurcation = pd.DataFrame(all_live_defects)
        
        if not df_hist.empty and '4D' in df_hist.columns:
            hist_conds = df_hist[['NAME', '4D']].copy()
            hist_conds.columns = ['Name', 'Condition']
            df_bifurcation = pd.concat([df_bifurcation, hist_conds], ignore_index=True)
            
        if not df_bifurcation.empty and 'Condition' in df_bifurcation.columns:
            df_bifurcation = df_bifurcation[df_bifurcation['Condition'].astype(str).str.strip() != '']
            
            # 🔥 Pass all raw manual entries through your scrubbing pipeline!
            df_bifurcation['4D_Category'] = df_bifurcation['Condition'].apply(scrub_disease_string)
            
            # Exclude Normal/None for the charts
            chart_df = df_bifurcation[df_bifurcation['4D_Category'] != 'Normal / None'].copy()
            
            c_f1, c_f2 = st.columns(2)
            with c_f1:
                st.markdown("#### 📊 Standardized 4D Distribution")
                cat_summary = chart_df['4D_Category'].value_counts().reset_index()
                cat_summary.columns = ['Categorized Condition', 'Total Cases']
                st.dataframe(cat_summary, use_container_width=True, hide_index=True)
                
            with c_f2:
                st.markdown("#### 🔍 Raw Entry vs. Scrubbed Mapping")
                mapping_df = chart_df.groupby(['Condition', '4D_Category']).size().reset_index(name='Frequency')
                mapping_df = mapping_df.sort_values(by='Frequency', ascending=False)
                mapping_df.columns = ['Raw Field Entry', 'Pipeline Result', 'Frequency']
                st.dataframe(mapping_df, use_container_width=True, hide_index=True)
        else:
            st.info("No clinical conditions logged yet to categorize.")
# ==========================================
# MODULE 4: VISUAL ANALYSIS
# ==========================================
elif menu == "4. Visual Analysis":
    import plotly.express as px
    import plotly.graph_objects as go
    import numpy as np
    import pandas as pd
    
    render_header("Visual Analytics", "Quarterly Zero-Lag Performance & Epidemiological Mapping", "🗺️", "#f97316")
    st.write("Welcome to the Zero-Lag Command Center. This dashboard processes your Quarterly State Reports for maximum speed and deep insights.")

    tab_coverage, tab_hotspot, tab_radar, tab_team = st.tabs([
        "🎯 Coverage & Velocity Matrix", "📍 Disease Hotspot Mapper", "🧬 Epidemiological Radar", "👥 Team Performance Matrix"
    ])

    # 🎯 TAB 1: COVERAGE
    with tab_coverage:
        st.subheader("Village-Wise Screening Coverage")
        st.write("Identifies which villages have the largest gap between registered children and actual screenings.")
        
        if not df_q_perf.empty and 'Location Name' in df_q_perf.columns:
            perf_df = df_q_perf.copy()
            
            cols_to_clean = ['Registered Children', 'AWC Screened In First Half', 'Registered Students', 'Students Screened']
            for col in cols_to_clean:
                if col in perf_df.columns:
                    perf_df[col] = pd.to_numeric(perf_df[col].astype(str).str.replace(',', ''), errors='coerce').fillna(0)

            perf_df['Total Registered'] = perf_df.get('Registered Children', 0) + perf_df.get('Registered Students', 0)
            perf_df['Total Screened'] = perf_df.get('AWC Screened In First Half', 0) + perf_df.get('Students Screened', 0)

            perf_df = perf_df[perf_df['Location Name'].str.strip() != '']
            perf_df = perf_df.sort_values('Total Registered', ascending=False).head(20) 

            fig_cov = px.bar(perf_df, x='Location Name', y=['Total Screened', 'Total Registered'],
                             barmode='group', title="Screened vs Registered (Top 20 Villages by Population)",
                             labels={'value': 'Number of Children', 'variable': 'Category'},
                             color_discrete_map={'Total Screened': '#10b981', 'Total Registered': '#3b82f6'})
            st.plotly_chart(fig_cov, use_container_width=True)
        else:
            st.warning("⚠️ Waiting for valid data in the 'Q_Performance' sheet.")

    # 📍 TAB 2: HOTSPOT
    with tab_hotspot:
        st.subheader("Geographical Disease Hotspots")
        st.write("Select a specific disease to instantly see which villages have the highest case counts.")
        
        if not df_q_loc.empty and 'Location Name' in df_q_loc.columns:
            loc_df = df_q_loc.copy()
            
            exclude_cols = ['Sr. No.', 'Parent Location', 'Location Name', 'Total Number of Registered Children', 'Total No of Children Screened']
            disease_cols = [c for c in loc_df.columns if c not in exclude_cols and 'Total' not in c]

            selected_disease = st.selectbox("🦠 Select Disease to Map:", sorted(disease_cols))

            if selected_disease:
                loc_df[selected_disease] = pd.to_numeric(loc_df[selected_disease].astype(str).str.replace(',', ''), errors='coerce').fillna(0)
                loc_df = loc_df[loc_df['Location Name'].str.strip() != '']

                hotspot_data = loc_df[['Location Name', selected_disease]].sort_values(selected_disease, ascending=False).head(15)

                if hotspot_data[selected_disease].sum() > 0:
                    fig_hot = px.bar(hotspot_data, x=selected_disease, y='Location Name', orientation='h',
                                     title=f"🚨 Top 15 Villages for: {selected_disease}",
                                     color=selected_disease, color_continuous_scale='Reds')
                    fig_hot.update_layout(yaxis={'categoryorder':'total ascending'})
                    st.plotly_chart(fig_hot, use_container_width=True)
                else:
                    st.success(f"✅ Incredible! Zero reported cases of **{selected_disease}** across all villages!")
        else:
            st.warning("⚠️ Waiting for valid data in the 'Q_Location_4D' sheet.")

    # 🧬 TAB 3: RADAR
    with tab_radar:
        st.subheader("Demographic Disease Radar (Age & Gender)")
        st.write("Analyze how specific defects impact different age brackets and genders.")
        
        if not df_q_demo.empty and 'Defects' in df_q_demo.columns:
            demo_df = df_q_demo.copy()
            demo_df = demo_df[~demo_df['Defects'].astype(str).str.contains('Total', na=False, case=False)]

            selected_demo_disease = st.selectbox("🧬 Select Disease to Analyze:", sorted(demo_df['Defects'].unique()))

            if selected_demo_disease:
                disease_data = demo_df[demo_df['Defects'] == selected_demo_disease].iloc[0]

                age_groups = ['Below 6 weeks', 'Below 3 Years', '3 Years to 6 Years', '6 Years to 18 Years']
                radar_data = []

                for age in age_groups:
                    m_val = 0
                    f_val = 0
                    for c in demo_df.columns:
                        if 'Male' in c and age in c: m_val = pd.to_numeric(str(disease_data[c]).replace(',', ''), errors='coerce')
                        if 'Female' in c and age in c: f_val = pd.to_numeric(str(disease_data[c]).replace(',', ''), errors='coerce')

                    m_val = m_val if pd.notna(m_val) else 0
                    f_val = f_val if pd.notna(f_val) else 0

                    radar_data.append({'Age Group': age, 'Gender': 'Boys 👦', 'Cases': m_val})
                    radar_data.append({'Age Group': age, 'Gender': 'Girls 👧', 'Cases': f_val})

                radar_df = pd.DataFrame(radar_data)

                if radar_df['Cases'].sum() > 0:
                    fig_rad = px.bar(radar_df, x='Age Group', y='Cases', color='Gender', barmode='group',
                                     title=f"Demographic Breakdown: {selected_demo_disease}",
                                     color_discrete_map={'Boys 👦': '#3b82f6', 'Girls 👧': '#ec4899'})
                    st.plotly_chart(fig_rad, use_container_width=True)
                else:
                    st.success(f"✅ No demographic cases found for **{selected_demo_disease}**!")
        else:
            st.warning("⚠️ Waiting for valid data in the 'Q_Demo_4D' sheet.")

    # 👥 TAB 4: TEAM PERFORMANCE MATRIX
    with tab_team:
        st.subheader("👥 Operational Workforce & Team Performance Matrix")
        st.write("Track productivity, efficiency, and clinical detection quality across all specific RBSK Teams.")

        if not df_team_4d.empty:
            df_t = df_team_4d.copy()
            
            # Clean data: Remove TOTAL rows so graphs aren't skewed
            df_t = df_t[~df_t['Team ID'].astype(str).str.contains("TOTAL", case=False, na=False)]
            
            # Convert all necessary columns to numeric
            num_cols = [
                'Total No. of Children (AWC)', 'Screened (AWC)', 'SCREENING PERCENTAGE',
                'Defect at birth (AWC)', 'Deficiencies (AWC)', 'Diseases (AWC)', 'Developmental Delay (AWC)', 'TOTAL 4D ANGANVADI',
                'Total No. of Children (School)', 'Screened (School)', 'Defect at birth (School)', 
                'Deficiencies (School)', 'Diseases (School)', 'Developmental Delay (School)', 'TOAL 4D SCHOOL'
            ]
            for c in num_cols:
                if c in df_t.columns:
                    df_t[c] = pd.to_numeric(df_t[c].astype(str).str.replace(',', ''), errors='coerce').fillna(0)

            # --- Calculate Globals for Teams ---
            df_t['Combined Registered'] = df_t.get('Total No. of Children (AWC)', 0) + df_t.get('Total No. of Children (School)', 0)
            df_t['Combined Screened'] = df_t.get('Screened (AWC)', 0) + df_t.get('Screened (School)', 0)
            df_t['Combined Screening %'] = np.where(df_t['Combined Registered'] > 0, (df_t['Combined Screened'] / df_t['Combined Registered']) * 100, 0)
            
            df_t['Combined 4D Found'] = df_t.get('TOTAL 4D ANGANVADI', 0) + df_t.get('TOAL 4D SCHOOL', 0)
            df_t['Combined Detection %'] = np.where(df_t['Combined Screened'] > 0, (df_t['Combined 4D Found'] / df_t['Combined Screened']) * 100, 0)
            
            df_t['School Screening %'] = np.where(df_t.get('Total No. of Children (School)', 0) > 0, (df_t.get('Screened (School)', 0) / df_t.get('Total No. of Children (School)', 0)) * 100, 0)

            # 1. 📊 RAW DATA TABLE
            st.markdown("### 📋 Team Raw Data Table")
            st.dataframe(df_t, use_container_width=True, hide_index=True)
            st.divider()

            # 2. 🏆 The Screening Leaderboard (Bar + Line)
            st.markdown("### 🏆 Overall Screening Leaderboard")
            fig_lead = go.Figure()
            fig_lead.add_trace(go.Bar(x=df_t['Team ID'], y=df_t['Combined Registered'], name='Total Registered', marker_color='#93c5fd'))
            fig_lead.add_trace(go.Bar(x=df_t['Team ID'], y=df_t['Combined Screened'], name='Total Screened', marker_color='#3b82f6'))
            fig_lead.add_trace(go.Scatter(x=df_t['Team ID'], y=df_t['Combined Screening %'], name='Screening %', yaxis='y2', line=dict(color='#ef4444', width=3), mode='lines+markers'))
            
            fig_lead.update_layout(
                title="Registered vs. Screened with Overall Percentage",
                barmode='group',
                yaxis=dict(title='Number of Children'),
                yaxis2=dict(title='Screening Percentage (%)', overlaying='y', side='right', range=[0, 100]),
                hovermode='x unified'
            )
            st.plotly_chart(fig_lead, use_container_width=True)

            # 3. 🧬 The 4D Clinical Breakdown (Stacked Bar)
            st.markdown("### 🧬 4D Clinical Profile by Team")
            df_t['Total Defects'] = df_t.get('Defect at birth (AWC)', 0) + df_t.get('Defect at birth (School)', 0)
            df_t['Total Deficiencies'] = df_t.get('Deficiencies (AWC)', 0) + df_t.get('Deficiencies (School)', 0)
            df_t['Total Diseases'] = df_t.get('Diseases (AWC)', 0) + df_t.get('Diseases (School)', 0)
            df_t['Total Delays'] = df_t.get('Developmental Delay (AWC)', 0) + df_t.get('Developmental Delay (School)', 0)

            fig_stack = go.Figure(data=[
                go.Bar(name='Defects at Birth', x=df_t['Team ID'], y=df_t['Total Defects'], marker_color='#f87171'),
                go.Bar(name='Deficiencies', x=df_t['Team ID'], y=df_t['Total Deficiencies'], marker_color='#fbbf24'),
                go.Bar(name='Diseases', x=df_t['Team ID'], y=df_t['Total Diseases'], marker_color='#34d399'),
                go.Bar(name='Delays', x=df_t['Team ID'], y=df_t['Total Delays'], marker_color='#a78bfa')
            ])
            fig_stack.update_layout(barmode='stack', title="Total 4D Conditions Found per Team")
            st.plotly_chart(fig_stack, use_container_width=True)

            c1, c2 = st.columns(2)
            
            # 4. 🏫 AWC vs. School Focus (Grouped Bar)
            with c1:
                st.markdown("### 🏫 Operational Focus: AWC vs School")
                fig_focus = go.Figure(data=[
                    go.Bar(name='AWC Screening %', x=df_t['Team ID'], y=df_t.get('SCREENING PERCENTAGE', 0), marker_color='#f472b6'),
                    go.Bar(name='School Screening %', x=df_t['Team ID'], y=df_t['School Screening %'], marker_color='#60a5fa')
                ])
                fig_focus.update_layout(barmode='group', title="Screening Percentage Comparison", yaxis=dict(range=[0, 100]))
                st.plotly_chart(fig_focus, use_container_width=True)

            # 5. 🎯 The "Quality vs. Quantity" Scatter Matrix
            with c2:
                st.markdown("### 🎯 Efficiency Matrix: Quality vs. Quantity")
                fig_scatter = px.scatter(df_t, x='Combined Screening %', y='Combined Detection %', 
                                         text='Team ID', size='Combined Screened', color='Combined Detection %',
                                         title="Screening Velocity vs. Detection Rate",
                                         labels={'Combined Screening %': 'Quantity (Screening %)', 'Combined Detection %': 'Quality (Detection %)'},
                                         color_continuous_scale='Viridis')
                fig_scatter.update_traces(textposition='top center')
                fig_scatter.update_layout(xaxis=dict(range=[-5, 105]))
                st.plotly_chart(fig_scatter, use_container_width=True)

        else:
            st.warning("⚠️ Could not locate the 'Team_4D_Report' sheet. Make sure you spelled the sheet name exactly as 'Team_4D_Report' in Google Sheets!")

elif menu == "5. HBNC Newborn Visit":
    render_header("HBNC Newborn Visit",
                  "Newborn registry, due list, telephonic queue, "
                  "Atal Sneh + Form I/II", "👶", "#f472b6")
    _nb_user = current_user
    if not _nb_can(_nb_user, "view"):
        st.error("🚫 Module 5 is not available for your role.")
        st.stop()
    _nb_registry_df, _nb_reg_err = _nb_load_tab(NB_REGISTRY_TAB)
    _nb_contacts_df, _nb_con_err = _nb_load_tab(NB_CONTACTS_TAB)
    _nb_tabs_missing = bool(_nb_reg_err or _nb_con_err)
    _nb_flash = st.session_state.pop("nb_setup_flash", "")
    if _nb_flash:
        st.success(_nb_flash)
    if _nb_tabs_missing:
        st.warning(
            "⚠️ Newborn registry tabs are not set up yet "
            "(newborn_registry / newborn_contacts). Legacy records "
            "below stay readable; no data is changed by setup.")
        if _nb_can(_nb_user, "setup"):
            _nb_setup_confirm = st.checkbox(
                "I have a master Sheet backup; create the three "
                "newborn tabs", key="nb_setup_confirm")
            if not _nb_setup_confirm:
                st.caption("Tick the backup confirmation above to "
                           "enable the setup button.")
            if st.button("🛠️ Create newborn registry tabs",
                         key="nb_setup_btn",
                         disabled=not _nb_setup_confirm):
                try:
                    _created = _nb_ensure_tabs()
                    _auth_audit("newborn_tabs_setup", menu,
                                "created={}".format(
                                    ",".join(_created) or "none"))
                    # load_tab cache is shared across sessions and
                    # caches the missing-tab error; generation bump
                    # alone can collide. Clear it explicitly.
                    load_tab.clear()
                    clear_module_caches(menu)
                    st.session_state["nb_setup_flash"] = (
                        "✅ Newborn tabs ready: {}. Entry, Due and "
                        "Telephonic views are now open.".format(
                            ", ".join(_created)
                            or "already present, headers verified"))
                    st.rerun()
                except Exception as _e:
                    st.error("Setup failed: {}".format(_e))
    _nb_registry = _nb_records(_nb_registry_df)
    _nb_contacts = _nb_records(_nb_contacts_df)
    _nb_grouped = _nb_contacts_by_registry(_nb_contacts)
    _nb_mapping = _fac_parse_mapping(df_facility_mapping)
    _nb_team_choice = ""
    if str(_nb_user.get("preset", "")) == "Super Admin":
        _nb_team_choice = st.selectbox(
            "Team", ["Both teams", "1240315", "1240309"],
            key="nb_team_choice")
        if _nb_team_choice == "Both teams":
            _nb_team_choice = ""
    _nb_teams = _nb_allowed_teams(_nb_user, _nb_team_choice)
    _nb_visible = _nb_visible_registry(_nb_registry, _nb_user, _nb_teams)
    if str(_nb_user.get("preset", "")) in ("ANM", "MO") and not _nb_teams:
        st.warning("⚠️ Your login has no team assigned, so no "
                   "newborns can be shown. Ask Dr Nihar to set your "
                   "team in Module 18.")
    st.info(
        "👩‍⚕️ **How to use:** ① **Due & High-Risk** = today's visits "
        "— select the baby, fill the visit form below the list, "
        "Save. ② **Telephonic Queue** = call list — select the "
        "baby, record the call, Save; completed babies leave the "
        "list. ③ **Newborn Entry** = ONLY a brand-new baby who is "
        "not in any list. Babies Dr Nihar imports appear in Due / "
        "Telephonic for their team automatically.")
    _nb_flash2 = st.session_state.pop("nb_contact_flash", "")
    if _nb_flash2:
        st.success(_nb_flash2)

    def _nb_save_contact(_target, _source, _cdate, _danger, _call,
                         _action, _ref, _remarks):
        _contact = {
            "contact_id": "NBC-{}".format(_uuid.uuid4().hex[:10].upper()),
            "registry_id": _target.get("registry_id", ""),
            "techo_id": _target.get("techo_id", ""),
            "contact_date": str(_cdate), "source": _source,
            "staff": _nb_user.get("full_name", ""),
            "team": _m2_team_id(_target.get("team", "")) or
                    (_nb_teams[0] if len(_nb_teams) == 1 else ""),
            "danger_signs": "; ".join(_danger), "action": _action,
            "referral_facility": _ref,
            "referral_date": str(_cdate) if _action == "Referred" else "",
            "call_outcome": _call, "remarks": _remarks,
            "created_at": _auth_now_str(),
            "created_by": _nb_user.get("username", ""),
        }
        _due, _lbl = _nb_next_due(
            _target, _nb_grouped.get(
                _nb_clean(_target.get("registry_id")), []) + [_contact])
        _contact["next_due_date"] = str(_due or "")
        sheet_write_with_retry(
            lambda: spreadsheet.worksheet(NB_CONTACTS_TAB).append_row(
                _nb_row_values(NB_CONTACT_FIELDS, _contact),
                value_input_option="RAW"), "newborn contact save")
        _auth_audit("newborn_contact_saved", menu,
                    "source={}".format(_source))
        st.session_state["nb_contact_flash"] = (
            "✅ Saved for {}. Next due: {}.".format(
                _nb_child_label(_target), _due or _lbl))
        clear_module_caches(menu)
        st.rerun()

    def _nb_contact_form(_target, _prefix, _sources, _call_required=False):
        with st.form(_prefix + "_form"):
            st.markdown("#### 📋 Record contact — {}".format(
                _nb_child_label(_target)))
            if _target.get("contact_number"):
                st.caption("📱 {}".format(_target["contact_number"]))
            k1, k2, k3 = st.columns(3)
            with k1:
                _src = st.selectbox("Source", list(_sources),
                                    key=_prefix + "_src")
                _cd = st.date_input("Contact / call date",
                                    key=_prefix + "_date")
            with k2:
                _dg = st.multiselect("Danger signs",
                                     list(NB_DANGER_SIGNS),
                                     key=_prefix + "_danger")
                _call = st.selectbox("Call outcome", [
                    "", "Completed", "Not reachable", "Call later",
                    "Switched off", "Wrong number"],
                    key=_prefix + "_call")
            with k3:
                _act = st.selectbox("Action", [
                    "Counselled", "Referred", "Admitted",
                    "No action needed"], key=_prefix + "_action")
                _ref = st.text_input("Referral facility",
                                     key=_prefix + "_ref")
            _rem = st.text_area("Remarks", height=70,
                                key=_prefix + "_remarks")
            if st.form_submit_button("💾 Save contact"):
                if _call_required and not _call:
                    st.error("🚨 Select the call outcome first "
                             "(Completed / Not reachable / …).")
                elif _act == "Referred" and not _ref.strip():
                    st.error("🚨 Enter the referral facility.")
                else:
                    try:
                        _nb_save_contact(_target, _src, _cd, _dg, _call,
                                         _act, _ref, _rem)
                    except Exception as _e:
                        st.error("⚠️ Save failed: {}".format(_e))
    _nb_views = []
    if _nb_can(_nb_user, "due"):
        _nb_views.append("🎯 Due & High-Risk")
    if _nb_can(_nb_user, "entry"):
        _nb_views.append("📝 Newborn Entry")
    if _nb_can(_nb_user, "telephonic"):
        _nb_views.append("📞 Telephonic Queue")
    if _nb_can(_nb_user, "import"):
        _nb_views.append("⬆️ Import Live Births")
    if _nb_can(_nb_user, "reports"):
        _nb_views.append("📊 Reports: Atal Sneh + Form I/II")
    if _nb_can(_nb_user, "legacy_download"):
        _nb_views.append("🗂️ Legacy Records")
    _nb_view = st.radio(
        "View", _nb_views, horizontal=True, key="nb_view")

    if _nb_view == "🎯 Due & High-Risk":
        _today = datetime.date.today()
        _filter = st.radio(
            "Show", ["Action needed (overdue / due in 3 days / "
                     "high-risk / referral)", "All newborns"],
            horizontal=True, key="nb_due_filter")
        _due_rows = _nb_due_rows(
            _nb_visible, _nb_contacts, _today,
            actionable_only=_filter.startswith("Action"))
        _rows = [{
            "Child": r["rec"].get("child_name", "") or
                     "B/o " + r["rec"].get("mother_name", ""),
            "Mother": r["rec"].get("mother_name", ""),
            "DOB": r["rec"].get("dob", ""),
            "Village": r["rec"].get("village", ""),
            "Team": r["rec"].get("team", "") or "Unassigned",
            "High-risk": r["rec"].get("high_risk", ""),
            "Risk": r["rec"].get("risk_reasons", ""),
            "Next due": str(r["due"] or ""), "Status": r["label"],
            "Referral pending": "Yes" if r["referral_pending"] else "",
            "Contact": r["rec"].get("contact_number", ""),
        } for r in _due_rows]
        _overdue = sum(1 for r in _due_rows
                       if r["label"].startswith("Overdue"))
        _high = sum(1 for r in _due_rows if r["high_risk"])
        st.markdown(
            "**{} to act on · {} overdue · {} high-risk** "
            "(referral-pending and high-risk first). Select a baby "
            "below the list and save the visit — she then moves to "
            "her next due date.".format(len(_rows), _overdue, _high))
        if _rows:
            st.dataframe(pd.DataFrame(_rows),
                         use_container_width=True, hide_index=True)
            if _nb_can(_nb_user, "line_list"):
                st.download_button(
                    "⬇️ Download due list (audited)",
                    pd.DataFrame(_rows).to_csv(
                        index=False).encode("utf-8-sig"),
                    file_name="newborn_due_list.csv", mime="text/csv",
                    on_click=lambda: _auth_audit(
                        "newborn_due_downloaded", menu,
                        "rows={}".format(len(_rows))))
            if not _nb_tabs_missing:
                _opts = {"{} · {}".format(
                    _nb_child_label(r["rec"]), r["label"]): r["rec"]
                    for r in _due_rows}
                _pick = st.selectbox(
                    "👶 Select baby to record today's visit",
                    list(_opts), key="nb_due_pick")
                _nb_contact_form(_opts[_pick], "nb_due", NB_SOURCES)
        else:
            st.info("🎉 Nothing due for your team right now. "
                    "Imported/new babies will appear here when due.")

    elif _nb_view == "📝 Newborn Entry":
        if not _nb_can(_nb_user, "entry") or _nb_tabs_missing:
            st.info("Entry needs the registry tabs set up first "
                    "(Super Admin) and an entry role.")
        else:
            st.warning("⚠️ Use this ONLY for a brand-new baby who "
                       "is not in Due / Telephonic lists. If Dr "
                       "Nihar imported the baby, record the visit "
                       "from Due or Telephonic — do not create a "
                       "duplicate here.")
            _villages = sorted({_nb_clean(m.get("village"))
                                for m in _nb_mapping
                                if _nb_clean(m.get("village"))})
            with st.form("nb_entry_form"):
                st.markdown("#### 👶 Newborn")
                c1, c2, c3 = st.columns(3)
                with c1:
                    _child = st.text_input("Child name")
                    _mother = st.text_input("Mother name *")
                    _father = st.text_input("Father name")
                with c2:
                    _dob = st.date_input("Date of birth")
                    _gender = st.selectbox(
                        "Gender", ["Male", "Female", "Other",
                                   "Unknown"])
                    _weight = st.number_input(
                        "Birth weight (kg, 0 = unknown)",
                        min_value=0.0, max_value=8.0, step=0.1)
                with c3:
                    _techo = st.text_input("Techo ID")
                    _mcts = st.text_input("MCTS / e-Mamta ID")
                    _contact_no = st.text_input("Contact number",
                                                max_chars=10)
                c4, c5, c6 = st.columns(3)
                with c4:
                    _village = st.selectbox(
                        "Village", [""] + _villages) if _villages \
                        else st.text_input("Village")
                    _asha = st.text_input("ASHA / ANM of village")
                with c5:
                    _point = st.selectbox("Delivery point", [
                        "SDH Visavadar", "CHC/PHC", "Vatsalya Hospital",
                        "Jay Ambe Hospital", "Junagadh Civil Hospital",
                        "Home Delivery", "Other Private Hospital",
                        "Other"])
                    _ftype = st.selectbox("Facility type",
                                          list(NB_FACILITY_TYPES))
                with c6:
                    _dtype = st.selectbox("Delivery type", [
                        "Normal Delivery (ND)", "C-Section (LSCS)",
                        "Instrumental"])
                    _live = st.selectbox(
                        "Birth outcome", ["Live birth", "Stillbirth"])
                    _preterm = st.selectbox("Preterm?", ["No", "Yes",
                                                         "Unknown"])
                _defect = st.selectbox(
                    "Primary birth defect",
                    ["None"] + list(NB_DEFECTS))
                st.markdown("#### 📋 First contact")
                k1, k2, k3 = st.columns(3)
                with k1:
                    _source = st.selectbox("Source", list(NB_SOURCES))
                    _cdate = st.date_input("Contact date")
                with k2:
                    _danger = st.multiselect("Danger signs",
                                             list(NB_DANGER_SIGNS))
                    _feeding = st.selectbox(
                        "Feeding", ["", "Breastfeeding well",
                                    "Poor feeding", "Not feeding"])
                with k3:
                    _action = st.selectbox(
                        "Action", ["Counselled", "Referred",
                                   "Admitted", "No action needed"])
                    _ref_fac = st.text_input("Referral facility")
                _remarks = st.text_area("Remarks", height=70)
                _dup_confirm = st.checkbox(
                    "Save even if a matching newborn already exists")
                if st.form_submit_button("💾 Save newborn + contact"):
                    _sub, _phc, _vteam = _nb_village_geo(
                        _nb_mapping, _village)
                    _team = _nb_teams[0] if len(_nb_teams) == 1 \
                        else (_vteam or "1240315")
                    _rec = {
                        "registry_id": "NB-{}".format(
                            _uuid.uuid4().hex[:10].upper()),
                        "techo_id": _techo, "mcts_id": _mcts,
                        "child_name": _child, "mother_name": _mother,
                        "father_name": _father,
                        "contact_number": _contact_no,
                        "dob": str(_dob), "gender": _gender,
                        "village": _village, "sub_centre": _sub,
                        "phc": _phc, "team": _team,
                        "delivery_point": _point,
                        "facility_type": _ftype,
                        "sector": _nb_sector(_ftype),
                        "delivery_type": _dtype, "live_birth": _live,
                        "birth_weight_kg": _weight or "",
                        "preterm": _preterm,
                        "primary_defect": _defect,
                        "referral_facility": _ref_fac,
                        "status": "Alive", "asha_anm": _asha,
                        "created_at": _auth_now_str(),
                        "created_by": _nb_user.get("username", ""),
                        "updated_at": _auth_now_str(),
                        "updated_by": _nb_user.get("username", ""),
                    }
                    _rec["high_risk"], _rec["risk_reasons"] = \
                        _nb_risk(_rec)
                    _dup = _nb_find_duplicate(_nb_registry, _rec)
                    if not _mother.strip():
                        st.error("🚨 Mother name is required.")
                    elif _dob > datetime.date.today():
                        st.error("🚨 Date of birth cannot be future.")
                    elif _cdate < _dob:
                        st.error("🚨 Contact date is before DOB.")
                    elif _dup and not _dup_confirm:
                        st.warning(
                            "⚠️ Possible duplicate already in "
                            "registry (ID {}). Tick the confirm box "
                            "only if this is a different child.".format(
                                _dup.get("registry_id", "")))
                    else:
                        _contact = {
                            "contact_id": "NBC-{}".format(
                                _uuid.uuid4().hex[:10].upper()),
                            "registry_id": _rec["registry_id"],
                            "techo_id": _techo,
                            "contact_date": str(_cdate),
                            "source": _source,
                            "staff": _nb_user.get("full_name", ""),
                            "team": _team,
                            "feeding": _feeding,
                            "danger_signs": "; ".join(_danger),
                            "defect_found": _defect,
                            "action": _action,
                            "referral_facility": _ref_fac,
                            "referral_date": str(_cdate)
                            if _action == "Referred" else "",
                            "remarks": _remarks,
                            "created_at": _auth_now_str(),
                            "created_by": _nb_user.get("username", ""),
                        }
                        _due, _label = _nb_next_due(
                            _rec, [_contact])
                        _contact["next_due_date"] = str(_due or "")
                        try:
                            sheet_write_with_retry(
                                lambda: spreadsheet.worksheet(
                                    NB_REGISTRY_TAB).append_row(
                                    _nb_row_values(
                                        NB_REGISTRY_FIELDS, _rec),
                                    value_input_option="RAW"),
                                "newborn registry save")
                            sheet_write_with_retry(
                                lambda: spreadsheet.worksheet(
                                    NB_CONTACTS_TAB).append_row(
                                    _nb_row_values(
                                        NB_CONTACT_FIELDS, _contact),
                                    value_input_option="RAW"),
                                "newborn contact save")
                            _auth_audit(
                                "newborn_saved", menu,
                                "source={} high_risk={}".format(
                                    _source, _rec["high_risk"]))
                            st.toast("✅ Newborn saved.", icon="🎉")
                            clear_module_caches(menu)
                            st.rerun()
                        except Exception as _e:
                            st.error("⚠️ Save failed: {}".format(_e))
            st.divider()
            st.markdown("#### 🔎 Already registered? Search & add contact")
            st.caption("Type mother name / village / mobile / Techo "
                       "ID. Only matching babies (max 20, newest "
                       "first) are shown — no long list to scroll.")
            _query = st.text_input(
                "Search existing newborn", key="nb_search",
                placeholder="e.g. mother name or village")
            _found = _nb_search_registry(
                _nb_visible, _query, limit=20) if _query.strip() \
                else _nb_search_registry(_nb_visible, "", limit=10)
            if not _query.strip():
                st.caption("Most recent 10 shown. Search to find "
                           "any other baby.")
            if _found:
                _opts = {_nb_child_label(r): r for r in _found}
                _pick = st.selectbox("Select baby", list(_opts),
                                     key="nb_pick")
                _nb_contact_form(_opts[_pick], "nb_existing",
                                 NB_SOURCES)
            else:
                st.info("No matching baby in your team. Check the "
                        "spelling, or enter her as a new newborn "
                        "above only if she is truly new.")

    elif _nb_view == "📞 Telephonic Queue":
        _pending = [r for r in _nb_visible
                    if _nb_telephonic_pending(
                        r, _nb_grouped.get(
                            _nb_clean(r.get("registry_id")), []))]
        _pending.sort(key=lambda r: str(r.get("dob", "")))
        _counts = _nb_team_counts(_pending)
        st.markdown(
            "**{} babies awaiting a telephonic HBNC call** "
            "(Team 1240315: {} · Team 1240309: {} · Unassigned: {}). "
            "Imported live-birth babies appear here automatically "
            "for their team. Select a baby, call the health "
            "worker/family, record the outcome and Save — "
            "Completed babies leave this list.".format(
                len(_pending), _counts["1240315"],
                _counts["1240309"], _counts["Unassigned"]))
        _tquery = st.text_input(
            "Search call list (mother / village / mobile)",
            key="nb_tele_search")
        _shown = _nb_search_registry(_pending, _tquery, limit=200) \
            if _tquery.strip() else _pending
        _queue = [{
            "Child": r.get("child_name", "") or
                     "B/o " + r.get("mother_name", ""),
            "Techo ID": r.get("techo_id", ""),
            "Mother": r.get("mother_name", ""),
            "DOB": r.get("dob", ""), "Village": r.get("village", ""),
            "Team": r.get("team", "") or "Unassigned",
            "ASHA/ANM": r.get("asha_anm", ""),
            "Contact": r.get("contact_number", ""),
            "High-risk": r.get("high_risk", ""),
            "Call attempts": sum(
                1 for c in _nb_grouped.get(
                    _nb_clean(r.get("registry_id")), [])
                if "Telephonic" in _nb_clean(c.get("source"))),
        } for r in _shown]
        if _queue:
            st.dataframe(pd.DataFrame(_queue),
                         use_container_width=True, hide_index=True)
            if not _nb_tabs_missing:
                _opts = {_nb_child_label(r): r for r in _shown[:100]}
                _pick = st.selectbox(
                    "👶 Select baby you called", list(_opts),
                    key="nb_tele_pick")
                _nb_contact_form(
                    _opts[_pick], "nb_tele",
                    ("Telephonic via health worker",
                     "Telephonic direct to family",
                     "Screened live in field"),
                    _call_required=True)
        else:
            st.info("🎉 No telephonic calls pending for your team. "
                    "New imported babies will appear here.")

    elif _nb_view == "⬆️ Import Live Births":
        if not _nb_can(_nb_user, "import") or _nb_tabs_missing:
            st.info("Import needs registry tabs set up and an "
                    "Super Admin role.")
        else:
            _dup_rows, _dup_stats = _nb_duplicate_registry_rows(
                _nb_registry, _nb_contacts)
            if _dup_rows:
                st.warning(
                    "⚠️ {} duplicate registry rows found ({} "
                    "duplicate babies, {} contacted copies kept for "
                    "manual check). This happens if the same file "
                    "was imported while the registry view was "
                    "stale. Remove the extra copies (babies with "
                    "contacts are never removed).".format(
                        len(_dup_rows),
                        _dup_stats["duplicate_groups"],
                        _dup_stats["skipped_contacted"]))
                _dup_confirm = st.checkbox(
                    "I have a master Sheet backup; remove {} "
                    "duplicate rows".format(len(_dup_rows)),
                    key="nb_dup_confirm")
                if st.button("🧹 Remove duplicate rows",
                             key="nb_dup_btn",
                             disabled=not _dup_confirm):
                    try:
                        _ws = spreadsheet.worksheet(NB_REGISTRY_TAB)
                        for _row in sorted(_dup_rows, reverse=True):
                            sheet_write_with_retry(
                                lambda r=_row: _ws.delete_rows(r),
                                "newborn duplicate cleanup")
                        _auth_audit(
                            "newborn_duplicates_removed", menu,
                            "rows={} groups={}".format(
                                len(_dup_rows),
                                _dup_stats["duplicate_groups"]))
                        st.session_state["nb_contact_flash"] = (
                            "✅ Removed {} duplicate registry rows. "
                            "Telephonic Queue now shows each baby "
                            "once.".format(len(_dup_rows)))
                        clear_module_caches(menu)
                        st.rerun()
                    except Exception as _e:
                        st.error("Cleanup failed: {}".format(_e))
            _unassigned_rows = _nb_unassigned_import_rows(
                _nb_registry)
            if _unassigned_rows:
                st.warning(
                    "⚠️ {} imported babies have no team, so ANMs "
                    "cannot see them (only you can). Assign them "
                    "to a team:".format(len(_unassigned_rows)))
                _assign_team = st.selectbox(
                    "Assign unassigned imported babies to team",
                    ["1240315", "1240309"], key="nb_assign_team")
                if st.button(
                        "👥 Assign {} babies to Team {}".format(
                            len(_unassigned_rows), _assign_team),
                        key="nb_assign_btn"):
                    try:
                        _ws = spreadsheet.worksheet(NB_REGISTRY_TAB)
                        _updates = [{
                            "range": "N{}".format(_row),
                            "values": [[_assign_team]],
                        } for _row in _unassigned_rows]
                        for _i in range(0, len(_updates), 100):
                            sheet_write_with_retry(
                                lambda u=_updates[_i:_i + 100]:
                                _ws.batch_update(
                                    u, value_input_option="RAW"),
                                "newborn team assign")
                        _auth_audit(
                            "newborn_team_assigned", menu,
                            "rows={} team={}".format(
                                len(_unassigned_rows),
                                _assign_team))
                        st.session_state["nb_contact_flash"] = (
                            "✅ Assigned {} babies to Team {}. "
                            "They are now in that team's "
                            "Telephonic Queue.".format(
                                len(_unassigned_rows),
                                _assign_team))
                        clear_module_caches(menu)
                        st.rerun()
                    except Exception as _e:
                        st.error("Assign failed: {}".format(_e))
            st.info("Preview is NOT imported yet. Check the team "
                    "split, tick the confirm box and press Import — "
                    "babies then appear in that team's Telephonic "
                    "Queue and Due list.")
            _team_assign = st.selectbox(
                "Assign imported babies to team",
                ["Auto (by village mapping)", "1240315", "1240309"],
                key="nb_import_team")
            _upload = st.file_uploader(
                "Live-birth list (CSV or Excel, ~15 days)",
                type=["csv", "xlsx", "xls"], key="nb_import_file")
            if _upload is not None:
                try:
                    if _upload.name.lower().endswith(".csv"):
                        _frame = pd.read_csv(_upload, dtype=str,
                                             header=None)
                    else:
                        _frame = pd.read_excel(_upload, dtype=str,
                                               header=None)
                    _import_rows = _nb_extract_import_rows(_frame)
                    _frame = pd.DataFrame(_import_rows)
                    _new, _dups, _invalid = _nb_import_preview(
                        _import_rows, _nb_registry, _nb_mapping,
                        team_override="" if _team_assign.startswith(
                            "Auto") else _team_assign)
                    _tc = _nb_team_counts(_new)
                    st.markdown(
                        "Team split of new babies: **1240315: {} · "
                        "1240309: {} · Unassigned: {}**{}".format(
                            _tc["1240315"], _tc["1240309"],
                            _tc["Unassigned"],
                            " ⚠️ Unassigned babies are visible only "
                            "to you — assign a team above if ANMs "
                            "must call them." if _tc["Unassigned"]
                            else ""))
                    st.markdown(
                        "**{} rows: {} new · {} duplicate · {} "
                        "invalid**".format(len(_frame), len(_new),
                                           len(_dups), len(_invalid)))
                    if _invalid:
                        st.warning("Invalid reasons: {}".format(
                            "; ".join(sorted({r for _x, r in
                                              _invalid}))))
                    if _new:
                        st.dataframe(pd.DataFrame(_new),
                                     use_container_width=True,
                                     hide_index=True)
                        _confirm = st.checkbox(
                            "Import these {} new newborns".format(
                                len(_new)), key="nb_import_confirm")
                        if st.button("⬆️ Import new rows",
                                     disabled=not _confirm):
                            _batch = "IMP-{}".format(
                                _uuid.uuid4().hex[:8].upper())
                            _rows_out = []
                            for _rec in _new:
                                _rec = dict(_rec)
                                _rec["registry_id"] = "NB-{}".format(
                                    _uuid.uuid4().hex[:10].upper())
                                _rec["created_at"] = _auth_now_str()
                                _rec["created_by"] = _nb_user.get(
                                    "username", "")
                                _rec["import_batch"] = _batch
                                _rows_out.append(_nb_row_values(
                                    NB_REGISTRY_FIELDS, _rec))
                            try:
                                sheet_write_with_retry(
                                    lambda: spreadsheet.worksheet(
                                        NB_REGISTRY_TAB).append_rows(
                                        _rows_out,
                                        value_input_option="RAW"),
                                    "newborn import")
                                _dobs = sorted(
                                    r["dob"] for r in _new)
                                sheet_write_with_retry(
                                    lambda: spreadsheet.worksheet(
                                        NB_IMPORT_TAB).append_row(
                                        _nb_row_values(
                                            NB_IMPORT_FIELDS, {
                                                "batch_id": _batch,
                                                "imported_at":
                                                    _auth_now_str(),
                                                "imported_by":
                                                    _nb_user.get(
                                                        "username", ""),
                                                "file_name":
                                                    _upload.name,
                                                "rows_total":
                                                    len(_frame),
                                                "rows_new": len(_new),
                                                "rows_duplicate":
                                                    len(_dups),
                                                "rows_invalid":
                                                    len(_invalid),
                                                "period_start":
                                                    _dobs[0],
                                                "period_end":
                                                    _dobs[-1],
                                            }),
                                        value_input_option="RAW"),
                                    "newborn import log")
                                _auth_audit(
                                    "newborn_imported", menu,
                                    "batch={} new={} dup={} "
                                    "invalid={}".format(
                                        _batch, len(_new),
                                        len(_dups), len(_invalid)))
                                st.session_state[
                                    "nb_contact_flash"] = (
                                    "✅ Imported {} newborns (batch "
                                    "{}). They are now in Telephonic "
                                    "Queue / Due for their team."
                                    .format(len(_new), _batch))
                                clear_module_caches(menu)
                                st.rerun()
                            except Exception as _e:
                                st.error("Import failed: {}".format(_e))
                except Exception as _e:
                    st.error("Could not read file: {}".format(_e))

    elif _nb_view == "📊 Reports: Atal Sneh + Form I/II":
        if not _nb_can(_nb_user, "reports"):
            st.info("Reports are Super Admin only.")
        else:
            st.markdown("#### 🍼 Atal Sneh fortnight (Visavadar)")
            _today = datetime.date.today()
            _half = st.selectbox(
                "Fortnight", ["1–15", "16–month end"],
                index=0 if _today.day <= 15 else 1,
                key="nb_atal_half")
            _month_pick = st.date_input(
                "Any date in report month", value=_today,
                key="nb_atal_month")
            import calendar as _calendar
            _last = _calendar.monthrange(
                _month_pick.year, _month_pick.month)[1]
            if _half == "1–15":
                _start = _month_pick.replace(day=1)
                _end = _month_pick.replace(day=15)
            else:
                _start = _month_pick.replace(day=16)
                _end = _month_pick.replace(day=_last)
            _agg = _nb_atal_aggregate(_nb_registry, _nb_contacts,
                                      _start, _end)
            _cells = _nb_atal_cells(_agg)
            st.markdown(
                "Period **{} to {}** · screened headline = live "
                "delivery-point + register, split below; "
                "telephonic-only and missed stay visible.".format(
                    _start, _end))
            _preview_rows = []
            for _sector in ("Private", "Government"):
                _b = _agg["sectors"][_sector]
                _preview_rows.append({
                    "Sector": _sector,
                    "Deliveries": _b["deliveries"],
                    "Live births (E)": _b["live_births"],
                    "Screened (F)": _b["screened"],
                    "of which live": _b["screened_live"],
                    "of which register": _b["screened_register"],
                    "Telephonic only": _b["telephonic_only"],
                    "Missed": _b["missed"],
                    "Defect children (G)": sum(
                        _b["defects"].values()),
                    "Referred (R)": _b["referred"],
                })
            st.dataframe(pd.DataFrame(_preview_rows),
                         use_container_width=True, hide_index=True)
            st.caption(
                "Bridge: home/other deliveries {}, unknown gender "
                "{}, stillbirths {}, deaths {}. Exact input cells: "
                "{}".format(
                    _agg["bridge"]["home_other"],
                    _agg["bridge"]["unknown_gender"],
                    _agg["bridge"]["stillbirths"],
                    _agg["bridge"]["deaths"],
                    ", ".join("{}={}".format(k, v) for k, v in
                              sorted(_cells.items()))))
            _errors = []
            for _sector in ("Private", "Government"):
                _b = _agg["sectors"][_sector]
                if _b["live_births"] > _b["deliveries"]:
                    _errors.append("{} live > deliveries".format(
                        _sector))
                if _b["screened"] > _b["live_births"]:
                    _errors.append("{} screened > live".format(
                        _sector))
                if _b["referred"] > sum(_b["defects"].values()):
                    _errors.append("{} referred > defects".format(
                        _sector))
            if _errors:
                st.error("Validation: " + "; ".join(_errors))
            _template = st.file_uploader(
                "District Atal Sneh workbook copy (.xlsx) — only "
                "Visavadar rows 26–27 are written",
                type=["xlsx"], key="nb_atal_template")
            if _template is not None and not _errors:
                try:
                    _out_bytes, _sheet_name = _nb_write_atal_workbook(
                        _template.getvalue(), _agg)
                    st.download_button(
                        "⬇️ Download Atal Sneh workbook ({})".format(
                            _sheet_name),
                        _out_bytes,
                        file_name="ATAL_SNEH_{}_{}.xlsx".format(
                            _start.isoformat(), _end.isoformat()),
                        mime="application/vnd.openxmlformats-"
                             "officedocument.spreadsheetml.sheet",
                        on_click=lambda: _auth_audit(
                            "atal_sneh_downloaded", menu,
                            "period={}..{}".format(_start, _end)))
                except Exception as _e:
                    st.error("Workbook generation failed: {}".format(_e))
            st.divider()
            st.markdown("#### 📄 Module 12 Form I / II draft")
            _values, _bridge = _nb_form12_preview(
                _nb_registry, _nb_contacts,
                _month_pick.year, _month_pick.month)
            _labels = dict(REP_MANUAL_FIELDS)
            st.dataframe(pd.DataFrame([
                {"Module 12 manual field": _labels.get(k, k),
                 "Key": k, "Registry draft": v}
                for k, v in _values.items()]),
                use_container_width=True, hide_index=True)
            st.caption(
                "Bridge: Form I live {}, register {}, missed {}; "
                "Form II telephonic {}, field {}; unassigned team "
                "{}. Preview only — Module 12 manual override "
                "still applies, nothing is sent.".format(
                    _bridge["form1_live"], _bridge["form1_register"],
                    _bridge["form1_missed"],
                    _bridge["form2_telephonic"],
                    _bridge["form2_field"],
                    _bridge["unassigned_team"]))
            st.download_button(
                "⬇️ Download Form I/II draft CSV",
                pd.DataFrame([
                    {"key": k, "label": _labels.get(k, k), "value": v}
                    for k, v in _values.items()]).to_csv(
                    index=False).encode("utf-8-sig"),
                file_name="form12_newborn_draft_{:04d}-{:02d}.csv"
                .format(_month_pick.year, _month_pick.month),
                mime="text/csv",
                on_click=lambda: _auth_audit(
                    "form12_newborn_draft_downloaded", menu,
                    "month={:04d}-{:02d}".format(
                        _month_pick.year, _month_pick.month)))

    else:  # Legacy Records
        st.info(
            "Old physical (hbnc_screenings) and telephonic "
            "(hbnc_telephonic) lists are preserved read-only here. "
            "Migrate them into the registry below so Due, "
            "Telephonic and Reports populate from the full year; "
            "legacy tabs themselves are never changed.")
        _leg_frames = {}
        for _tab in ("hbnc_screenings", "hbnc_telephonic"):
            _f, _e = _nb_load_tab(_tab)
            _leg_frames[_tab] = [] if _e else _f.fillna(
                "").to_dict("records")
        _mig_new, _mig_contacts, _mig_stats = \
            _nb_legacy_migration_preview(
                _leg_frames["hbnc_screenings"],
                _leg_frames["hbnc_telephonic"],
                _nb_registry, _nb_contacts, _nb_mapping)
        st.markdown("#### ♻️ Legacy migration preview")
        st.dataframe(pd.DataFrame([{
            "Physical rows": _mig_stats["physical_rows"],
            "Telephonic rows": _mig_stats["telephonic_rows"],
            "New registry": _mig_stats["new_registry"],
            "Merged duplicates": _mig_stats["merged_duplicates"],
            "Already in registry":
                _mig_stats["already_in_registry"],
            "Physical contacts": _mig_stats["physical_contacts"],
            "Telephonic contacts":
                _mig_stats["telephonic_contacts"],
            "Pending queue": _mig_stats["pending_queue"],
            "Invalid": _mig_stats["invalid"],
            "Unassigned team": _mig_stats["unassigned_team"],
            "With defect": _mig_stats["with_defect"],
        }]), use_container_width=True, hide_index=True)
        st.caption(
            "Dedupe by Techo ID, then name+DOB+village, across "
            "physical, telephonic and the existing registry. "
            "Completed calls become telephonic contacts; pending "
            "rows join the Telephonic Queue. Legacy physical "
            "live-vs-register was not recorded and is labelled "
            "in remarks. Rerunning is safe: already-migrated "
            "children are skipped.")
        if _nb_can(_nb_user, "setup") and not _nb_tabs_missing:
            _mig_confirm = st.checkbox(
                "I have a master Sheet backup; migrate {} new "
                "newborns and {} contacts".format(
                    len(_mig_new), len(_mig_contacts)),
                key="nb_migrate_confirm")
            if st.button("♻️ Migrate legacy data into registry",
                         key="nb_migrate_btn",
                         disabled=not _mig_confirm or
                         not (_mig_new or _mig_contacts)):
                try:
                    _now = _auth_now_str()
                    if _mig_new:
                        _rows_out = []
                        for _rec in _mig_new:
                            _rec = dict(_rec)
                            _rec["created_at"] = _now
                            _rec["created_by"] = _nb_user.get(
                                "username", "")
                            _rec["updated_at"] = _now
                            _rec["updated_by"] = _nb_user.get(
                                "username", "")
                            _rows_out.append(_nb_row_values(
                                NB_REGISTRY_FIELDS, _rec))
                        sheet_write_with_retry(
                            lambda: spreadsheet.worksheet(
                                NB_REGISTRY_TAB).append_rows(
                                _rows_out, value_input_option="RAW"),
                            "legacy migration registry")
                    if _mig_contacts:
                        _crows = []
                        for _con in _mig_contacts:
                            _con = dict(_con)
                            _con["created_at"] = _now
                            _crows.append(_nb_row_values(
                                NB_CONTACT_FIELDS, _con))
                        sheet_write_with_retry(
                            lambda: spreadsheet.worksheet(
                                NB_CONTACTS_TAB).append_rows(
                                _crows, value_input_option="RAW"),
                            "legacy migration contacts")
                    _auth_audit(
                        "newborn_legacy_migrated", menu,
                        "new={} contacts={} merged={} invalid={}"
                        .format(len(_mig_new), len(_mig_contacts),
                                _mig_stats["merged_duplicates"],
                                _mig_stats["invalid"]))
                    st.session_state["nb_setup_flash"] = (
                        "✅ Legacy migration done: {} newborns, "
                        "{} contacts. Due, Telephonic and Reports "
                        "now include the legacy year.".format(
                            len(_mig_new), len(_mig_contacts)))
                    load_tab.clear()
                    clear_module_caches(menu)
                    st.rerun()
                except Exception as _e:
                    st.error("Migration failed: {}".format(_e))
        for _tab, _label in (("hbnc_screenings", "Physical"),
                             ("hbnc_telephonic", "Telephonic")):
            _frame, _err = _nb_load_tab(_tab)
            if _err:
                st.warning("{} tab could not load: {}".format(
                    _label, _err))
            else:
                st.markdown("**{}: {} rows**".format(
                    _label, len(_frame)))
                if _nb_can(_nb_user, "legacy_download") and \
                        not _frame.empty:
                    st.download_button(
                        "⬇️ Download {} legacy CSV (audited)".format(
                            _label),
                        _frame.to_csv(index=False).encode("utf-8-sig"),
                        file_name="hbnc_legacy_{}.csv".format(_tab),
                        mime="text/csv",
                        on_click=lambda t=_tab, n=len(_frame):
                        _auth_audit("newborn_legacy_downloaded", menu,
                                    "tab={} rows={}".format(t, n)))
# ==========================================
# MODULE 6: SUCCESS STORY BUILDER
# ==========================================
elif menu == "6. Success Story Builder":
    render_header("Success Story Builder", "Generate digital, photo-integrated success reports.", "🌟", "#e11d48")
    
    with st.form("success_story_form"):
        st.subheader("👤 1. Child Details")
        c1, c2, c3 = st.columns(3)
        name = c1.text_input("Child Name")
        age = c2.text_input("Age (e.g., 3 Years)")
        gender = c3.selectbox("Gender", ["Male", "Female"])
        location = st.text_input("Village & Anganwadi / School Name")
        
        st.divider()
        
        st.subheader("🚨 2. The Discovery (Before Intervention)")
        col_b1, col_b2 = st.columns([2, 1])
        with col_b1:
            date_before = st.date_input("Date of Initial Screening")
            diagnosis = st.text_input("Initial Diagnosis (e.g., SAM, Severe Anemia)")
            b1, b2, b3, b4 = st.columns(4)
            w_before = b1.number_input("Weight (kg)", value=0.0, key="w1")
            h_before = b2.number_input("Height (cm)", value=0.0, key="h1")
            m_before = b3.number_input("MUAC (cm)", value=0.0, key="m1")
            hb_before = b4.number_input("Hb (g/dL)", value=0.0, key="hb1")
        with col_b2:
            img_before = st.file_uploader("Upload 'Before' Photo", type=["jpg", "jpeg", "png"], key="img_b")
            
        st.divider()
            
        st.subheader("⚕️ 3. The Intervention")
        referred_to = st.text_input("Referred To (e.g., CMTC Junagadh, District Hospital)")
        treatment = st.text_area("Key Treatments Given (e.g., F-100 diet, Blood Transfusion)", height=100)
        days_care = st.text_input("Duration of Care (e.g., 14 Days)")
        
        st.divider()
        
        st.subheader("✅ 4. The Triumph (Current Status)")
        col_a1, col_a2 = st.columns([2, 1])
        with col_a1:
            date_after = st.date_input("Date of Discharge / Follow-up")
            status = st.text_input("Current Health Status (e.g., Recovered, Healthy)")
            a1, a2, a3, a4 = st.columns(4)
            w_after = a1.number_input("Weight (kg)", value=0.0, key="w2")
            h_after = a2.number_input("Height (cm)", value=0.0, key="h2")
            m_after = a3.number_input("MUAC (cm)", value=0.0, key="m2")
            hb_after = a4.number_input("Hb (g/dL)", value=0.0, key="hb2")
        with col_a2:
            img_after = st.file_uploader("Upload 'After' Photo", type=["jpg", "jpeg", "png"], key="img_a")
            
        st.divider()
        
        st.subheader("📝 5. Medical Officer's Narrative")
        narrative = st.text_area("Write the human story here. How did the parents react? How did the child transform?", height=150)
        
        submit_btn = st.form_submit_button("🎨 Generate Digital Success Story PDF", use_container_width=True)

    if submit_btn:
        if not name or not location:
            st.error("⚠️ Please enter at least the Child's Name and Location.")
        else:
            with st.spinner("Painting the Digital Success Story..."):
                from fpdf import FPDF
                from PIL import Image
                import tempfile
                
                def save_temp_img(upload):
                    if upload is not None:
                        img = Image.open(upload)
                        if img.mode != 'RGB': img = img.convert('RGB')
                        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.jpg')
                        img.save(temp_file.name)
                        return temp_file.name
                    return None

                path_before = save_temp_img(img_before)
                path_after = save_temp_img(img_after)

                try:
                    pdf = FPDF(orientation="P", unit="mm", format="A4")
                    pdf.add_page()
                    pdf.set_auto_page_break(auto=False)

                    pdf.set_fill_color(41, 128, 185)
                    pdf.rect(0, 0, 210, 35, 'F')
                    pdf.set_text_color(255, 255, 255)
                    pdf.set_font("Helvetica", "B", 22)
                    pdf.set_xy(10, 8)
                    pdf.cell(190, 10, "FROM SURVIVAL TO HEALTHY SURVIVAL", ln=True, align="C")
                    pdf.set_font("Helvetica", "", 12)
                    pdf.cell(190, 8, f"A Journey to Health: {name} ({age}, {gender})", ln=True, align="C")
                    pdf.cell(190, 8, f"Location: {location}", ln=True, align="C")

                    pdf.set_fill_color(253, 237, 236)
                    pdf.rect(10, 45, 190, 55, 'F')
                    pdf.set_text_color(192, 57, 43)
                    pdf.set_font("Helvetica", "B", 14)
                    pdf.set_xy(15, 50)
                    pdf.cell(90, 8, "1. THE DISCOVERY", ln=True)
                    
                    pdf.set_text_color(0, 0, 0)
                    pdf.set_font("Helvetica", "", 11)
                    pdf.set_xy(15, 60)
                    pdf.multi_cell(100, 6, f"Date: {date_before}\nDiagnosis: {diagnosis}\nWeight: {w_before} kg   |   Height: {h_before} cm\nMUAC: {m_before} cm   |   Hb: {hb_before} g/dL")
                    
                    if path_before:
                        pdf.image(path_before, x=130, y=50, w=60, h=45)

                    pdf.set_fill_color(235, 245, 251)
                    pdf.rect(10, 105, 190, 45, 'F')
                    pdf.set_text_color(41, 128, 185)
                    pdf.set_font("Helvetica", "B", 14)
                    pdf.set_xy(15, 110)
                    pdf.cell(190, 8, "2. THE INTERVENTION", ln=True)
                    
                    pdf.set_text_color(0, 0, 0)
                    pdf.set_font("Helvetica", "", 11)
                    pdf.set_xy(15, 120)
                    pdf.multi_cell(180, 6, f"Referred To: {referred_to}\nDuration of Care: {days_care}\nTreatment Provided: {treatment}")

                    pdf.set_fill_color(234, 250, 234)
                    pdf.rect(10, 155, 190, 55, 'F')
                    pdf.set_text_color(39, 174, 96)
                    pdf.set_font("Helvetica", "B", 14)
                    pdf.set_xy(15, 160)
                    pdf.cell(90, 8, "3. THE TRIUMPH", ln=True)
                    
                    pdf.set_text_color(0, 0, 0)
                    pdf.set_font("Helvetica", "", 11)
                    pdf.set_xy(15, 170)
                    pdf.multi_cell(100, 6, f"Date: {date_after}\nStatus: {status}\nWeight: {w_after} kg   |   Height: {h_after} cm\nMUAC: {m_after} cm   |   Hb: {hb_after} g/dL")
                    
                    if path_after:
                        pdf.image(path_after, x=130, y=160, w=60, h=45)

                    pdf.set_text_color(0, 0, 0)
                    pdf.set_font("Helvetica", "I", 12)
                    pdf.set_xy(15, 220)
                    pdf.multi_cell(180, 6, f"\"{narrative}\"")

                    pdf.set_font("Helvetica", "B", 10)
                    pdf.set_xy(15, 275)
                    pdf.cell(80, 5, "DR. NIHAR UPADHYAY", ln=True)
                    pdf.set_xy(15, 280)
                    pdf.cell(80, 5, f"Medical Officer", ln=True)

                    pdf.set_xy(115, 275)
                    pdf.cell(80, 5, "DR. ALPESH BHESANIYA", ln=True, align="R")
                    pdf.set_xy(115, 280)
                    pdf.cell(80, 5, "TALUKA HEALTH OFFICER", ln=True, align="R")

                    pdf_bytes = bytes(pdf.output())
                    st.success("✅ Success Story Generated Flawlessly!")
                    
                    import base64
                    b64 = base64.b64encode(pdf_bytes).decode()
                    html_button = f'''
                        <a href="data:application/pdf;base64,{b64}" download="Success_Story_{name}.pdf" target="_blank" 
                           style="display: inline-block; padding: 14px 24px; background-color: #e11d48; color: white; 
                           text-decoration: none; border-radius: 8px; font-weight: bold; text-align: center; width: 100%;">
                           📄 Tap Here to View / Download Success Story PDF
                        </a>
                    '''
                    st.markdown(html_button, unsafe_allow_html=True)
                    
                except Exception as e:
                    st.error(f"⚠️ An error occurred while painting the PDF: {e}")

# ==========================================
# MODULE 7: ANEMIA TRACKER (Live School Command Center)
# ==========================================
elif menu == "7. Anemia Tracker":
    render_header("School Anemia Analytics (Live)", "Live school-wise tracking and full spectrum Hb analysis", "🩸", "#f59e0b")
    st.write("This module extracts all Hemoglobin readings strictly from your live daily school screenings and provides deep institution-wise micro-analytics.")

    # --- 1. DATA AGGREGATION (LIVE SCHOOLS ONLY) ---
    with st.spinner("Crunching live school screening data..."):
        aw_logs, sch_logs, df_combined = get_daily_logs()
        
        master_anemia = pd.DataFrame()
        if not sch_logs.empty:
            # Find columns dynamically to prevent key errors
            def get_col(df, keywords):
                for c in df.columns:
                    if any(k in str(c).lower() for k in keywords): return c
                return None
                
            hb_col = get_col(sch_logs, ['hb', 'hemoglobin'])
            date_col = get_col(sch_logs, ['date'])
            name_col = get_col(sch_logs, ['name', 'child', 'student'])
            dob_col = get_col(sch_logs, ['dob', 'birth'])
            gender_col = get_col(sch_logs, ['gender', 'sex'])
            inst_col = get_col(sch_logs, ['inst', 'school'])
            class_col = get_col(sch_logs, ['class', 'std', 'standard'])
            contact_col = get_col(sch_logs, ['contact', 'phone', 'mobile'])
            ht_col = get_col(sch_logs, ['height'])
            wt_col = get_col(sch_logs, ['weight'])
            
            if hb_col:
                # Convert to numeric, filtering only those who actually had Hb checked (>0)
                sch_logs[hb_col] = pd.to_numeric(sch_logs[hb_col], errors='coerce').fillna(0.0)
                live_cases = sch_logs[sch_logs[hb_col] > 0].copy()
                
                # Bulletproof gender extraction
                def safe_gender(val):
                    s = str(val).strip().upper()
                    if s in ["", "NAN", "NONE", "NULL", "NA", "NAT"]: return "U"
                    return s[0]

                # Strict School Severity Logic
                def calc_severity_row(_row):
                    _ane = classify_anemia(_age_months(_row.get(dob_col, "") if dob_col else "", _row.get(date_col, None) if date_col else None), _row.get(gender_col, "") if gender_col else "", _row.get(hb_col, ""))
                    return {"Severe Anemia": "Severe", "Moderate Anemia": "Moderate", "Mild Anemia": "Mild", "Normal": "Normal"}.get(_ane["label"], _ane["label"])
                    
                if not live_cases.empty:
                    master_anemia = pd.DataFrame({
                        'Screening Date': pd.to_datetime(live_cases[date_col], errors='coerce', dayfirst=True) if date_col else pd.NaT,
                        'Institution': live_cases[inst_col].astype(str).str.strip().str.upper() if inst_col else "Unknown",
                        'Child Name': live_cases[name_col].astype(str).str.strip().str.upper() if name_col else "Unknown",
                        'DOB': live_cases[dob_col].astype(str) if dob_col else "",
                        'Gender': live_cases[gender_col].apply(safe_gender) if gender_col else "U",
                        'Class': live_cases[class_col].astype(str) if class_col else "",
                        'Contact Number': live_cases[contact_col].astype(str).str.replace(r'\.0$', '', regex=True) if contact_col else "",
                        'Height (cm)': live_cases[ht_col].astype(str) if ht_col else "",
                        'Weight (kg)': live_cases[wt_col].astype(str) if wt_col else "",
                        'Hb Level': live_cases[hb_col],
                        'Severity': live_cases.apply(calc_severity_row, axis=1)
                    })

    # --- 2. UI TABS ---
    if master_anemia.empty:
        st.info("No School Anemia data found in the live daily screenings. Ensure teams are entering Hb values in Module 2.")
    else:
        tab_dash, tab_action = st.tabs(["📈 Micro-Analytics Dashboard", "📋 School-Wise Anemia Line-List"])

        with tab_dash:
            st.markdown("### 🔍 Filter Global Data")
            f_col1, f_col2 = st.columns(2)
            
            inst_list = ["All"] + sorted([str(x) for x in master_anemia['Institution'].unique() if str(x) != 'nan'])
            sev_list = ["All", "Normal", "Mild", "Moderate", "Severe"]

            with f_col1: selected_institution = st.selectbox("🏫 Filter by Institution (School):", inst_list, key="dash_inst")
            with f_col2: selected_sev = st.selectbox("🩸 Filter by Severity:", sev_list, key="dash_sev")

            filtered_df = master_anemia.copy()
            if selected_institution != "All": filtered_df = filtered_df[filtered_df['Institution'] == selected_institution]
            if selected_sev != "All": filtered_df = filtered_df[filtered_df['Severity'] == selected_sev]

            st.divider()

            st.markdown(f"### 📊 Key Metrics (Showing: {len(filtered_df)} Screened Children)")
            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("Total Hb Checked", len(filtered_df))
            
            severe_cases = len(filtered_df[filtered_df['Severity'] == 'Severe'])
            moderate_cases = len(filtered_df[filtered_df['Severity'] == 'Moderate'])
            mild_cases = len(filtered_df[filtered_df['Severity'] == 'Mild'])
            normal_cases = len(filtered_df[filtered_df['Severity'] == 'Normal'])
            
            m2.metric("🔴 Severe", severe_cases)
            m3.metric("🟡 Moderate", moderate_cases)
            m4.metric("🔵 Mild", mild_cases)
            m5.metric("🟢 Normal", normal_cases)

            st.divider()
            
            import plotly.express as px
            st.markdown("### 📈 Deep Dive Analytics")
            
            c1, c2 = st.columns(2)
            
            with c1:
                st.write("**1. Demographic Heatmap (Severity by Gender)**")
                filtered_df['Clean_Gender'] = filtered_df['Gender'].map({'M': 'Boys', 'F': 'Girls'}).fillna('Unknown')
                if not filtered_df['Clean_Gender'].empty:
                    gender_sev = filtered_df.groupby(['Clean_Gender', 'Severity']).size().reset_index(name='Count')
                    # Ensure color consistency
                    color_map = {'Boys': '#3b82f6', 'Girls': '#ec4899', 'Unknown': '#94a3b8'}
                    fig_gen = px.bar(gender_sev, x='Severity', y='Count', color='Clean_Gender', barmode='group', color_discrete_map=color_map)
                    st.plotly_chart(fig_gen, use_container_width=True)
                else:
                    st.info("No gender data available for this slice.")
                    
            with c2:
                st.write("**2. Timeline: Average Hb Levels Over Time**")
                if not filtered_df['Screening Date'].isnull().all():
                    trend_df = filtered_df.dropna(subset=['Screening Date']).copy()
                    trend_df = trend_df.groupby(trend_df['Screening Date'].dt.to_period('W'))['Hb Level'].mean().reset_index()
                    trend_df['Screening Date'] = trend_df['Screening Date'].dt.to_timestamp()
                    fig_trend = px.line(trend_df, x='Screening Date', y='Hb Level', markers=True, color_discrete_sequence=["#1f77b4"])
                    fig_trend.update_layout(yaxis_title="Avg Hb (g/dL)", xaxis_title="Week")
                    st.plotly_chart(fig_trend, use_container_width=True)
                else:
                    st.info("Not enough valid date data to show trends.")

            st.write("**3. The 'Red Zone' Hotspot Mapper (Top 10 Schools with Severe/Moderate Anemia)**")
            hotspot_df = filtered_df[filtered_df['Severity'].isin(['Severe', 'Moderate'])].copy()
            if not hotspot_df.empty:
                school_counts = hotspot_df['Institution'].value_counts().head(10).reset_index()
                school_counts.columns = ['Institution', 'High-Risk Cases']
                fig_hot = px.bar(school_counts, x='High-Risk Cases', y='Institution', orientation='h', color='High-Risk Cases', color_continuous_scale='Reds')
                fig_hot.update_layout(yaxis={'categoryorder':'total ascending'})
                st.plotly_chart(fig_hot, use_container_width=True)
            else:
                st.success("No Severe or Moderate cases found in this dataset!")

        with tab_action:
            st.subheader("🏫 School-Wise Anemia Analytics & Line-List")
            st.write("Select a specific school to view the complete screening roster and detailed severity breakdown.")
            
            act_col1, act_col2 = st.columns(2)
            with act_col1:
                selected_act_inst = st.selectbox("🎯 Select Target School:", inst_list, key="act_inst_dropdown")
            with act_col2:
                selected_sev_filter = st.selectbox("🩸 Filter Roster by Severity:", sev_list, key="roster_sev_filter")
            
            act_df = master_anemia.copy()
            if selected_act_inst != "All":
                act_df = act_df[act_df['Institution'] == selected_act_inst]
                
            if act_df.empty:
                st.info("No records found for this institution.")
            else:
                # --- INSTITUTION ANALYTICS SUMMARY CARD ---
                st.markdown(f"#### 📊 Summary Matrix: {selected_act_inst if selected_act_inst != 'All' else 'All Schools'}")
                tot_screened = len(act_df)
                norm_cnt = len(act_df[act_df['Severity'] == 'Normal'])
                mild_cnt = len(act_df[act_df['Severity'] == 'Mild'])
                mod_cnt = len(act_df[act_df['Severity'] == 'Moderate'])
                sev_cnt = len(act_df[act_df['Severity'] == 'Severe'])
                avg_inst_hb = act_df['Hb Level'].mean()
                
                ic1, ic2, ic3, ic4, ic5, ic6 = st.columns(6)
                ic1.metric("Total Screened", tot_screened)
                ic2.metric("🟢 Normal", norm_cnt)
                ic3.metric("🔵 Mild", mild_cnt)
                ic4.metric("🟡 Moderate", mod_cnt)
                ic5.metric("🔴 Severe", sev_cnt)
                ic6.metric("Avg Hb", f"{avg_inst_hb:.1f} g/dL" if pd.notna(avg_inst_hb) else "N/A")
                
                st.divider()
                
                # --- SEVERITY FILTER FOR LINE LIST ---
                roster_df = act_df.copy()
                if selected_sev_filter != "All":
                    roster_df = roster_df[roster_df['Severity'] == selected_sev_filter]
                    
                st.markdown(f"**📑 Full Student Roster (Showing: {len(roster_df)} Records)**")
                
                # Format Dates for Display and Sort by Hb Level
                disp_action = roster_df.copy()
                disp_action['Screening Date'] = disp_action['Screening Date'].dt.strftime('%d-%m-%Y')
                disp_action = disp_action.sort_values(by='Hb Level') # Sort by lowest Hb first (highest risk)
                
                st.dataframe(disp_action, use_container_width=True, hide_index=True)
                
                import datetime
                csv_action = disp_action.to_csv(index=False).encode('utf-8-sig')
                st.download_button(
                    label="⬇️ Download School Anemia Report (CSV)",
                    data=csv_action,
                    file_name=f"Anemia_Report_{selected_act_inst}_{datetime.date.today()}.csv",
                    mime="text/csv",
                    type="primary"
                )
# ==========================================
# MODULE 8: SCHOOL DIRECTORY
# ==========================================
elif menu == "8. School Directory":
    render_header("Master School Data Management", "Get all info about schools", "🗄️", "#4f46e5")
    st.write("Instantly look up school demographics, principals, and class sizes.")

    # 🚀 NEW: Tabbed Interface for Schools!
    tab_search, tab_summary = st.tabs(["🔍 School ID Search", "📊 PHC Analytics & Matrix"])

    with tab_search:
        if not df_directory.empty:
            school_options = sorted([str(x) for x in df_directory['School'].unique() if str(x) != 'nan' and str(x).strip() != ''])
            selected_school = st.selectbox("Select a School to view its ID Card:", ["-- Select a School --"] + school_options)
            
            if selected_school != "-- Select a School --":
                s_data = df_directory[df_directory['School'] == selected_school].iloc[0]
                st.divider()
                
                st.subheader(f"📍 {selected_school}")
                c1, c2, c3 = st.columns(3)
                c1.info(f"**Type:** {s_data.get('PRIMARY/HIGH SCHOOL', 'N/A')}")
                c2.info(f"**Category:** {s_data.get('GOVT/PRIVATE', 'N/A')}")
                c3.info(f"**PHC:** {s_data.get('PHC', 'N/A')}")
                
                st.markdown("### 👨‍🏫 Administrative Contact")
                st.success(f"**Principal:** {s_data.get('PRINCIPAL NAME', 'N/A')} | 📞 **Phone:** {s_data.get('PRINCIPAL CONTACT NUMBER', 'N/A')}")
                
                st.markdown("### 📊 Overall Student Strength")
                m1, m2, m3 = st.columns(3)
                m1.metric("👦 Total Boys", s_data.get('TOTAL BOYS', '0'))
                m2.metric("👧 Total Girls", s_data.get('TOTAL GIRLS', '0'))
                m3.metric("🏫 Grand Total", s_data.get('TOTAL', '0'))
                
                st.markdown("### 📋 Class-by-Class Breakdown")
                class_prefixes = ['BV', 'CLS1', 'CLS2', 'CLS3', 'CLS4', 'CLS5', 'CLS6', 'CLS7', 'CLS8', 'CLS9', 'CLS10', 'CLS11', 'CLS12']
                class_names = ['Bal Vatika', 'Class 1', 'Class 2', 'Class 3', 'Class 4', 'Class 5', 'Class 6', 'Class 7', 'Class 8', 'Class 9', 'Class 10', 'Class 11', 'Class 12']
                breakdown_list = []
                
                for prefix, readable_name in zip(class_prefixes, class_names):
                    total_val = str(s_data.get(f'Total_{prefix}', '0')).strip()
                    if total_val not in ['0', '0.0', 'nan', '', 'None']:
                        breakdown_list.append({
                            "Standard": readable_name,
                            "Boys": str(s_data.get(f'{prefix}_B', '0')),
                            "Girls": str(s_data.get(f'{prefix}_G', '0')),
                            "Transgender": str(s_data.get(f'{prefix}_TG', '0')),
                            "Total Students": total_val
                        })
                
                if breakdown_list:
                    df_breakdown = pd.DataFrame(breakdown_list)
                    st.dataframe(df_breakdown, use_container_width=True, hide_index=True)
                else:
                    st.warning("No student demographic data is currently available for this school.")
        else:
            st.error("⚠️ Could not load data from the 'ALL SCHOOL DETAILS' tab.")

    with tab_summary:
        st.subheader("📈 Master PHC & School Summary")
        st.write("A complete infrastructure and demographic breakdown of all schools across your PHCs.")
        
        if not df_directory.empty:
            # PHC Filter UI
            phc_col = 'PHC'
            if phc_col in df_directory.columns:
                phc_list = sorted([str(x) for x in df_directory[phc_col].unique() if str(x).strip() not in ['', 'nan', 'None']])
                selected_phc = st.selectbox("🎯 Filter by PHC:", ["All PHCs"] + phc_list)
                
                if selected_phc != "All PHCs":
                    filtered_school_df = df_directory[df_directory[phc_col].astype(str).str.strip() == selected_phc]
                else:
                    filtered_school_df = df_directory
            else:
                filtered_school_df = df_directory
                st.warning("⚠️ PHC column could not be identified.")

            # Safe integer converter for math
            def safe_int(val):
                try:
                    clean_str = ''.join(c for c in str(val).replace(',', '.') if c.isdigit() or c == '.')
                    return int(float(clean_str)) if clean_str else 0
                except: 
                    return 0

            # --- TOP LEVEL ANALYTICS ---
            total_schools = len(filtered_school_df)
            
            # Government vs Private Breakdown
            cat_series = filtered_school_df.get('GOVT/PRIVATE', pd.Series(dtype=str)).astype(str).str.upper()
            govt_count = len(filtered_school_df[cat_series.str.contains('GOVT|GOVERNMENT', na=False)])
            pvt_count = len(filtered_school_df[cat_series.str.contains('PRIV|SELF|GRANT', na=False)])
            
            # Primary vs High School Breakdown
            type_series = filtered_school_df.get('PRIMARY/HIGH SCHOOL', pd.Series(dtype=str)).astype(str).str.upper()
            primary_count = len(filtered_school_df[type_series.str.contains('PRI|LOWER', na=False)])
            high_count = len(filtered_school_df[type_series.str.contains('HIGH|SEC|UPPER', na=False)])

            # Total Students Demographic
            grand_total = sum(safe_int(x) for x in filtered_school_df.get('TOTAL', []))
            grand_boys = sum(safe_int(x) for x in filtered_school_df.get('TOTAL BOYS', []))
            grand_girls = sum(safe_int(x) for x in filtered_school_df.get('TOTAL GIRLS', []))

            st.divider()
            st.markdown(f"### 🏆 Metrics for: {selected_phc}")
            
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("🏫 Total Schools", total_schools)
            m2.metric("👩‍🎓 Total Students", grand_total)
            m3.metric("👦 Boys", grand_boys)
            m4.metric("👧 Girls", grand_girls)

            st.markdown("#### 🏛️ School Infrastructure & Category")
            i1, i2, i3, i4 = st.columns(4)
            i1.metric("🏛️ Government Schools", govt_count)
            i2.metric("🏢 Private Schools", pvt_count)
            i3.metric("🎒 Primary Schools", primary_count)
            i4.metric("🎓 High Schools", high_count)

            st.divider()
            st.markdown("#### 📚 Detailed Standard-Wise & Gender-Wise Matrix")

            # --- DETAILED MATRIX GENERATION ---
            summary_data = []
            class_prefixes = ['BV', 'CLS1', 'CLS2', 'CLS3', 'CLS4', 'CLS5', 'CLS6', 'CLS7', 'CLS8', 'CLS9', 'CLS10', 'CLS11', 'CLS12']
            class_names = ['Bal Vatika', 'Class 1', 'Class 2', 'Class 3', 'Class 4', 'Class 5', 'Class 6', 'Class 7', 'Class 8', 'Class 9', 'Class 10', 'Class 11', 'Class 12']

            for _, row in filtered_school_df.iterrows():
                row_data = {
                    "PHC": str(row.get('PHC', 'N/A')).strip(),
                    "School Name": str(row.get('School', 'N/A')).strip(),
                    "Category": str(row.get('GOVT/PRIVATE', 'N/A')).strip(),
                    "Type": str(row.get('PRIMARY/HIGH SCHOOL', 'N/A')).strip(),
                    "Total Boys": safe_int(row.get('TOTAL BOYS', 0)),
                    "Total Girls": safe_int(row.get('TOTAL GIRLS', 0)),
                    "Total Students": safe_int(row.get('TOTAL', 0))
                }
                
                # Append gender-wise breakdown for EVERY standard!
                for prefix, name in zip(class_prefixes, class_names):
                    row_data[f"{name} (Boys)"] = safe_int(row.get(f'{prefix}_B', 0))
                    row_data[f"{name} (Girls)"] = safe_int(row.get(f'{prefix}_G', 0))
                    row_data[f"{name} (Total)"] = safe_int(row.get(f'Total_{prefix}', 0))
                    
                summary_data.append(row_data)

            if summary_data:
                summary_df = pd.DataFrame(summary_data).sort_values(by=["PHC", "School Name"])
                
                # 🚀 NEW: Generate and Append Total Row
                total_row = {}
                for col in summary_df.columns:
                    if col == "PHC":
                        total_row[col] = "🏆 GRAND TOTAL"
                    elif col in ["School Name", "Category", "Type"]:
                        total_row[col] = "-"
                    else:
                        total_row[col] = summary_df[col].sum()
                
                # Safely append the total row to the bottom
                summary_df = pd.concat([summary_df, pd.DataFrame([total_row])], ignore_index=True)
                
                import datetime
                csv_summary = summary_df.to_csv(index=False).encode('utf-8-sig')
                st.download_button(
                    label="⬇️ Download School Matrix Summary (CSV)",
                    data=csv_summary,
                    file_name=f"School_Matrix_Summary_{datetime.date.today()}.csv",
                    mime="text/csv"
                )
                
                st.dataframe(summary_df, use_container_width=True, hide_index=True)
        else:
            st.error("⚠️ Could not load data from the 'ALL SCHOOL DETAILS' tab.")
# ==========================================
# MODULE 9: ANGANWADI DIRECTORY 
# ==========================================
elif menu == "9. Anganwadi Directory":
    render_header("Anganvadi Information", "All Anganvadi details at your fingertips", "⚙️", "#64748b")
    st.write("Instantly look up Anganwadi Workers, their contact numbers, and live enrollment data.")

    # 🚀 Sleek Tabbed Interface
    tab_search, tab_summary = st.tabs(["🔍 Directory Search", "📊 Master Summary Table"])

    with tab_search:
        if not df_aw_contacts.empty:
            awc_col = df_aw_contacts.columns[0] 
            for col in df_aw_contacts.columns:
                if 'AWC' in col.upper() or 'NAME' in col.upper():
                    awc_col = col
                    break
                    
            aw_summary = {}
            if not df_aw.empty and 'AWC Name' in df_aw.columns:
                aw_summary = df_aw['AWC Name'].value_counts().to_dict()

            def format_awc_dropdown(awc_name):
                if awc_name == "-- Select Center --":
                    return awc_name
                count = aw_summary.get(awc_name, 0)
                return f"{awc_name}  👶 ({count} Enrolled)"
                    
            awc_options = sorted([str(x) for x in df_aw_contacts[awc_col].unique() if str(x) != 'nan' and str(x).strip() != ''])
            
            selected_awc = st.selectbox("Select an Anganwadi Center:", ["-- Select Center --"] + awc_options, format_func=format_awc_dropdown)
            
            if selected_awc != "-- Select Center --":
                contact_info = df_aw_contacts[df_aw_contacts[awc_col] == selected_awc].iloc[0]
                
                st.divider()
                st.subheader(f"🏠 {selected_awc}")
                
                if not df_aw.empty and 'AWC Name' in df_aw.columns:
                    aw_data = df_aw[df_aw['AWC Name'] == selected_awc].copy()
                    total_kids = len(aw_data)
                    
                    gender_col = next((c for c in aw_data.columns if str(c).lower() == 'gender'), None)
                    if gender_col:
                        is_M = aw_data[gender_col].astype(str).str.upper().str.startswith('M')
                        is_F = aw_data[gender_col].astype(str).str.upper().str.startswith('F')
                        boys = len(aw_data[is_M])
                        girls = len(aw_data[is_F])
                    else:
                        is_M = pd.Series([False]*len(aw_data), index=aw_data.index)
                        is_F = pd.Series([False]*len(aw_data), index=aw_data.index)
                        boys, girls = 0, 0

                    # 1. Broad Age Groups (From Beneficiary Type)
                    beneficiary_col = None
                    for col in aw_data.columns:
                        if 'beneficiary type' in str(col).lower():
                            beneficiary_col = col
                            break
                    if not beneficiary_col and len(aw_data.columns) >= 9:
                        beneficiary_col = aw_data.columns[8] # Fallback to Column I

                    if beneficiary_col:
                        is_0_6m = aw_data[beneficiary_col].astype(str).str.strip().str.lower() == 'children_0m_6m'
                        is_6m_3y = aw_data[beneficiary_col].astype(str).str.strip().str.lower() == 'children_6m_3y'
                        is_3y_6y = aw_data[beneficiary_col].astype(str).str.strip().str.lower() == 'children_3y_6y'
                        
                        age_0_6m_M, age_0_6m_F, age_0_6m_T = len(aw_data[is_0_6m & is_M]), len(aw_data[is_0_6m & is_F]), len(aw_data[is_0_6m])
                        age_6m_3y_M, age_6m_3y_F, age_6m_3y_T = len(aw_data[is_6m_3y & is_M]), len(aw_data[is_6m_3y & is_F]), len(aw_data[is_6m_3y])
                        age_3y_6y_M, age_3y_6y_F, age_3y_6y_T = len(aw_data[is_3y_6y & is_M]), len(aw_data[is_3y_6y & is_F]), len(aw_data[is_3y_6y])
                    else:
                        age_0_6m_M = age_0_6m_F = age_0_6m_T = 0
                        age_6m_3y_M = age_6m_3y_F = age_6m_3y_T = 0
                        age_3y_6y_M = age_3y_6y_F = age_3y_6y_T = 0

                    # 2. Specific 5-6 Years (From DoB)
                    dob_col = next((c for c in aw_data.columns if 'dob' in str(c).lower() or 'date of birth' in str(c).lower()), None)
                    if not dob_col and len(aw_data.columns) >= 11:
                        dob_col = aw_data.columns[10] # Column K
                        
                    if dob_col:
                        dobs = pd.to_datetime(aw_data[dob_col], errors='coerce', dayfirst=True)
                        age_years = (pd.Timestamp.now() - dobs).dt.days / 365.25
                        is_5_to_6 = (age_years >= 5) & (age_years < 6)
                        
                        age_5_6y_M = len(aw_data[is_5_to_6 & is_M])
                        age_5_6y_F = len(aw_data[is_5_to_6 & is_F])
                        age_5_6y_T = len(aw_data[is_5_to_6])
                    else:
                        age_5_6y_M = age_5_6y_F = age_5_6y_T = 0
                    
                    st.markdown("#### 📊 Live Enrollment Summary")
                    c1, c2, c3 = st.columns(3)
                    c1.metric("👶 Total Children", total_kids)
                    c2.metric("👦 Boys", boys)
                    c3.metric("👧 Girls", girls)

                    st.markdown("#### 🎂 Age & Gender Matrix")
                    a1, a2 = st.columns(2)
                    with a1:
                        st.info(f"**🍼 0 to 6 Months: {age_0_6m_T}**\n\n👦 Boys: **{age_0_6m_M}** | 👧 Girls: **{age_0_6m_F}**")
                        st.info(f"**🧒 3 to 6 Years: {age_3y_6y_T}**\n\n👦 Boys: **{age_3y_6y_M}** | 👧 Girls: **{age_3y_6y_F}**")
                    with a2:
                        st.info(f"**👶 6M to 3 Years: {age_6m_3y_T}**\n\n👦 Boys: **{age_6m_3y_M}** | 👧 Girls: **{age_6m_3y_F}**")
                        st.success(f"**🎓 5 to 6 Years (Specific): {age_5_6y_T}**\n\n👦 Boys: **{age_5_6y_M}** | 👧 Girls: **{age_5_6y_F}**")

                    st.write("---")
                
                st.markdown("#### 📞 Contact Information")
                for col in df_aw_contacts.columns:
                    if col != awc_col:  
                        val = str(contact_info[col]).strip()
                        if val not in ['', 'nan', 'None']:
                            st.success(f"**{col}:** {val}")
                            
        else:
            st.error("⚠️ Could not load data from the 'aw_master_directory' tab. Please ensure the tab is spelled exactly right in your Google Sheet.")

    with tab_summary:
        st.subheader("📈 Master Enrollment Summary (PHC & Sub-Center Drill-Down)")
        st.write("A cascading multi-tier analysis dynamically generated from your Master Database.")
        
        if not df_aw.empty and 'AWC Name' in df_aw.columns:
            
            # 1. Identify PHC and Sub-Center columns dynamically
            phc_col = next((c for c in df_aw.columns if 'phc' in str(c).lower()), None)
            if not phc_col and len(df_aw.columns) >= 4:
                phc_col = df_aw.columns[3]

            subcenter_col = next((c for c in df_aw.columns if any(k in str(c).lower() for k in ['sub', 'subcenter', 'sub_center', 'sub-center'])), None)
            if not subcenter_col and len(df_aw.columns) >= 5:
                subcenter_col = df_aw.columns[4]

            sector_col = next((c for c in df_aw.columns if 'sector' in str(c).lower()), None)

            beneficiary_col = next((c for c in df_aw.columns if 'beneficiary type' in str(c).lower()), None)
            if not beneficiary_col and len(df_aw.columns) >= 9:
                beneficiary_col = df_aw.columns[8]
                
            dob_col = next((c for c in df_aw.columns if 'dob' in str(c).lower() or 'date of birth' in str(c).lower()), None)
            if not dob_col and len(df_aw.columns) >= 11:
                dob_col = df_aw.columns[10]

            # 🎯 LEVEL 1: PHC Dropdown
            selected_phc = "All PHCs"
            if phc_col and phc_col in df_aw.columns:
                phc_list = sorted([str(x) for x in df_aw[phc_col].unique() if str(x).strip() not in ['', 'nan', 'None']])
                selected_phc = st.selectbox("🎯 Select PHC:", ["All PHCs"] + phc_list, key="sum_phc_select")
                
                if selected_phc != "All PHCs":
                    filtered_aw_df = df_aw[df_aw[phc_col].astype(str).str.strip() == selected_phc].copy()
                else:
                    filtered_aw_df = df_aw.copy()
            else:
                filtered_aw_df = df_aw.copy()
                st.warning("⚠️ PHC column could not be identified.")

            # 🏥 LEVEL 2: Sub-Center Dropdown (Appears/Activates when a PHC is selected)
            selected_subcenter = "All Sub-Centers"
            if selected_phc != "All PHCs" and subcenter_col and subcenter_col in filtered_aw_df.columns:
                subcenter_list = sorted([str(x) for x in filtered_aw_df[subcenter_col].unique() if str(x).strip() not in ['', 'nan', 'None']])
                selected_subcenter = st.selectbox("🏥 Select Sub-Center:", ["All Sub-Centers"] + subcenter_list, key="sum_subcenter_select")
                
                if selected_subcenter != "All Sub-Centers":
                    filtered_aw_df = filtered_aw_df[filtered_aw_df[subcenter_col].astype(str).str.strip() == selected_subcenter].copy()
            elif selected_phc == "All PHCs":
                st.info("💡 Select a specific PHC above to unlock and filter by its respective Sub-Centers.")

            # Pre-calculate age in years for speed
            if dob_col:
                dobs = pd.to_datetime(filtered_aw_df[dob_col], errors='coerce', dayfirst=True)
                filtered_aw_df['_age_years'] = (pd.Timestamp.now() - dobs).dt.days / 365.25
            else:
                filtered_aw_df['_age_years'] = -1

            summary_data = []
            gender_col = next((c for c in filtered_aw_df.columns if str(c).lower() == 'gender'), None)
            
            for awc in filtered_aw_df['AWC Name'].dropna().unique():
                aw_data = filtered_aw_df[filtered_aw_df['AWC Name'] == awc]
                total = len(aw_data)
                
                if gender_col:
                    is_M = aw_data[gender_col].astype(str).str.upper().str.startswith('M')
                    is_F = aw_data[gender_col].astype(str).str.upper().str.startswith('F')
                    boys = len(aw_data[is_M])
                    girls = len(aw_data[is_F])
                else:
                    is_M = pd.Series([False]*len(aw_data), index=aw_data.index)
                    is_F = pd.Series([False]*len(aw_data), index=aw_data.index)
                    boys, girls = 0, 0

                # 1. Beneficiary Type Breakdown
                if beneficiary_col:
                    is_0_6m = aw_data[beneficiary_col].astype(str).str.strip().str.lower() == 'children_0m_6m'
                    is_6m_3y = aw_data[beneficiary_col].astype(str).str.strip().str.lower() == 'children_6m_3y'
                    is_3y_6y = aw_data[beneficiary_col].astype(str).str.strip().str.lower() == 'children_3y_6y'
                    
                    age_0_6m_M, age_0_6m_F, age_0_6m_T = len(aw_data[is_0_6m & is_M]), len(aw_data[is_0_6m & is_F]), len(aw_data[is_0_6m])
                    age_6m_3y_M, age_6m_3y_F, age_6m_3y_T = len(aw_data[is_6m_3y & is_M]), len(aw_data[is_6m_3y & is_F]), len(aw_data[is_6m_3y])
                    age_3y_6y_M, age_3y_6y_F, age_3y_6y_T = len(aw_data[is_3y_6y & is_M]), len(aw_data[is_3y_6y & is_F]), len(aw_data[is_3y_6y])
                else:
                    age_0_6m_M = age_0_6m_F = age_0_6m_T = 0
                    age_6m_3y_M = age_6m_3y_F = age_6m_3y_T = 0
                    age_3y_6y_M = age_3y_6y_F = age_3y_6y_T = 0
                    
                # 2. Specific 5-6 Years Breakdown
                is_5_to_6 = (aw_data['_age_years'] >= 5) & (aw_data['_age_years'] < 6)
                age_5_6y_M = len(aw_data[is_5_to_6 & is_M])
                age_5_6y_F = len(aw_data[is_5_to_6 & is_F])
                age_5_6y_T = len(aw_data[is_5_to_6])
                
                awc_phc = aw_data[phc_col].iloc[0] if phc_col and phc_col in aw_data.columns and not aw_data.empty else "N/A"
                awc_sub = aw_data[subcenter_col].iloc[0] if subcenter_col and subcenter_col in aw_data.columns and not aw_data.empty else "N/A"
                awc_sector = aw_data[sector_col].iloc[0] if sector_col and sector_col in aw_data.columns and not aw_data.empty else "N/A"
                
                summary_data.append({
                    "PHC": str(awc_phc).strip(),
                    "Sub-Center": str(awc_sub).strip(),
                    "Sector": str(awc_sector).strip(),
                    "Anganwadi Center": str(awc).strip(),
                    "Total Children": total,
                    "👦 Boys": boys,
                    "👧 Girls": girls,
                    "🍼 0-6m (Boys)": age_0_6m_M,
                    "🍼 0-6m (Girls)": age_0_6m_F,
                    "🍼 0-6m (Total)": age_0_6m_T,
                    "👶 6m-3y (Boys)": age_6m_3y_M,
                    "👶 6m-3y (Girls)": age_6m_3y_F,
                    "👶 6m-3y (Total)": age_6m_3y_T,
                    "🧒 3-6y (Boys)": age_3y_6y_M,
                    "🧒 3-6y (Girls)": age_3y_6y_F,
                    "🧒 3-6y (Total)": age_3y_6y_T,
                    "🎓 5-6y (Boys)": age_5_6y_M,
                    "🎓 5-6y (Girls)": age_5_6y_F,
                    "🎓 5-6y (Total)": age_5_6y_T
                })
            
            if summary_data:
                summary_df = pd.DataFrame(summary_data).sort_values(by=["PHC", "Sub-Center", "Anganwadi Center"])
                
                total_all = summary_df['Total Children'].sum()
                total_boys = summary_df['👦 Boys'].sum()
                total_girls = summary_df['👧 Girls'].sum()
                total_awcs = summary_df['Anganwadi Center'].nunique()
                
                t_0_6m_M, t_0_6m_F, t_0_6m_T = summary_df['🍼 0-6m (Boys)'].sum(), summary_df['🍼 0-6m (Girls)'].sum(), summary_df['🍼 0-6m (Total)'].sum()
                t_6m_3y_M, t_6m_3y_F, t_6m_3y_T = summary_df['👶 6m-3y (Boys)'].sum(), summary_df['👶 6m-3y (Girls)'].sum(), summary_df['👶 6m-3y (Total)'].sum()
                t_3y_6y_M, t_3y_6y_F, t_3y_6y_T = summary_df['🧒 3-6y (Boys)'].sum(), summary_df['🧒 3-6y (Girls)'].sum(), summary_df['🧒 3-6y (Total)'].sum()
                t_5_6y_M, t_5_6y_F, t_5_6y_T = summary_df['🎓 5-6y (Boys)'].sum(), summary_df['🎓 5-6y (Girls)'].sum(), summary_df['🎓 5-6y (Total)'].sum()
                
                st.divider()
                st.markdown(f"### 🏆 Metrics for PHC: {selected_phc} | Sub-Center: {selected_subcenter}")
                
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("🏠 Anganwadis", total_awcs)
                m2.metric("👶 Total Children", total_all)
                m3.metric("👦 Boys", total_boys)
                m4.metric("👧 Girls", total_girls)

                st.markdown("#### 🎂 Age & Gender Matrix")
                a1, a2 = st.columns(2)
                with a1:
                    st.info(f"**🍼 0 to 6 Months: {t_0_6m_T}**\n\n👦 Boys: **{t_0_6m_M}** | 👧 Girls: **{t_0_6m_F}**")
                    st.info(f"**🧒 3 to 6 Years: {t_3y_6y_T}**\n\n👦 Boys: **{t_3y_6y_M}** | 👧 Girls: **{t_3y_6y_F}**")
                with a2:
                    st.info(f"**👶 6M to 3 Years: {t_6m_3y_T}**\n\n👦 Boys: **{t_6m_3y_M}** | 👧 Girls: **{t_6m_3y_F}**")
                    st.success(f"**🎓 5 to 6 Years: {t_5_6y_T}**\n\n👦 Boys: **{t_5_6y_M}** | 👧 Girls: **{t_5_6y_F}**")
                
                st.divider()
                
                import datetime
                csv_summary = summary_df.to_csv(index=False).encode('utf-8-sig')
                st.download_button(
                    label="⬇️ Download Cascaded Matrix Summary (CSV)",
                    data=csv_summary,
                    file_name=f"Anganwadi_Matrix_Summary_{selected_phc}_{selected_subcenter}_{datetime.date.today()}.csv",
                    mime="text/csv"
                )
                
                st.dataframe(summary_df, use_container_width=True, hide_index=True)
        else:
            st.info("⚠️ No enrollment data available in the master database to generate a summary.")
# ==========================================
# MODULE 10: STAFF DIRECTORY
# ==========================================
elif menu == "10. Staff Directory":
    render_header("All staff data", "Reach out to anyone and Communicate", "🆘", "#ec4899")
    st.write("Filter by Headquarter or Designation to find your team members instantly.")

    if not df_staff.empty:
        desig_col = None
        hq_col = None
        for col in df_staff.columns:
            col_upper = col.upper()
            if "DESIGNATION" in col_upper or "ROLE" in col_upper or "POST" in col_upper:
                desig_col = col
            if "HEADQUARTER" in col_upper or "HQ" in col_upper or "BLOCK" in col_upper:
                hq_col = col

        f_col1, f_col2, f_col3 = st.columns(3)
        with f_col1:
            search_query = st.text_input("🔍 Search by Name:")
        with f_col2:
            if hq_col:
                hqs = ["All"] + sorted([str(x) for x in df_staff[hq_col].unique() if str(x).strip() not in ['', 'nan']])
                selected_hq = st.selectbox("📍 Filter by Headquarter:", hqs)
            else: selected_hq = "All"
        with f_col3:
            if desig_col:
                roles = ["All"] + sorted([str(x) for x in df_staff[desig_col].unique() if str(x).strip() not in ['', 'nan']])
                selected_role = st.selectbox("⚕️ Filter by Designation:", roles)
            else: selected_role = "All"

        filtered_staff = df_staff.copy()
        if search_query:
            name_col = df_staff.columns[0]
            for col in df_staff.columns:
                if "NAME" in col.upper():
                    name_col = col
                    break
            mask = filtered_staff[name_col].astype(str).str.contains(search_query, case=False, na=False)
            filtered_staff = filtered_staff[mask]

        if hq_col and selected_hq != "All": filtered_staff = filtered_staff[filtered_staff[hq_col] == selected_hq]
        if desig_col and selected_role != "All": filtered_staff = filtered_staff[filtered_staff[desig_col] == selected_role]

        st.divider()

        if not filtered_staff.empty:
            st.write(f"**Showing {len(filtered_staff)} staff member(s):**")
            display_df = filtered_staff.replace('nan', '').fillna('')
            st.dataframe(display_df, use_container_width=True, hide_index=True)
        else:
            st.warning("No staff members found matching your filters.")
    else:
        st.error("⚠️ Could not load data from the 'master_staff_directory' tab.")

# ==========================================
# MODULE 11: ANNUAL FY PLANNER
# ==========================================
elif menu == "11. Annual FY Planner":
    render_header("Roadmap of whole year in advance!", "Plan your work together!", "🏥", "#e11d48")
    st.write("Annual roadmap, campaign timelines, and real-time workload calculations.")

    tab_timeline, tab_calculator, tab_monthly = st.tabs([
        "📊 Interactive Master Timeline", "🧮 Workload & Resource Calculator", "📋 Monthly Target Focus"
    ])

    with tab_timeline:
        st.subheader("RBSK Annual Campaign Roadmap (Apr 2026 - Mar 2027)")
        st.write("Hover over the blocks to see specific dates and campaign details.")
        
        schedule_data = [
            {"Task": "AWC Cycle 1", "Start": "2026-04-01", "Finish": "2026-09-30", "Category": "Anganwadi"},
            {"Task": "AWC Cycle 2", "Start": "2026-10-01", "Finish": "2027-02-28", "Category": "Anganwadi"},
            {"Task": "School Summer Vacations", "Start": "2026-04-15", "Finish": "2026-06-10", "Category": "Vacations/Exams"},
            {"Task": "Diwali Vacations", "Start": "2026-10-20", "Finish": "2026-11-10", "Category": "Vacations/Exams"},
            {"Task": "HBNC & Delivery Points Focus", "Start": "2026-04-01", "Finish": "2026-06-15", "Category": "Special Focus"},
            {"Task": "MR Vaccine Campaign (Schools)", "Start": "2026-06-15", "Finish": "2026-08-31", "Category": "Special Focus"},
            {"Task": "School Main Screening Phase", "Start": "2026-11-11", "Finish": "2027-02-28", "Category": "Schools"},
            {"Task": "Buffer & Mop-up Month", "Start": "2027-03-01", "Finish": "2027-03-31", "Category": "Buffer"}
        ]
        
        df_schedule = pd.DataFrame(schedule_data)

        import plotly.express as px
        fig_gantt = px.timeline(
            df_schedule, x_start="Start", x_end="Finish", y="Task", color="Category",
            color_discrete_map={
                "Anganwadi": "#2ca02c", "Schools": "#1f77b4", 
                "Vacations/Exams": "#7f7f7f", "Special Focus": "#ff7f0e", "Buffer": "#d62728"
            }
        )
        fig_gantt.update_yaxes(autorange="reversed") 
        st.plotly_chart(fig_gantt, use_container_width=True)

    with tab_calculator:
        st.subheader("⚙️ Target Feasibility Calculator")
        st.write("Calculates exact working days available in FY 2026-27 and compares it to your caseload.")
        
        if not df_aw_master.empty and not df_all_students.empty:
            total_awc_kids = len(df_aw_master)
            total_school_kids = len(df_all_students)
            total_screenings_target = (total_awc_kids * 2) + total_school_kids
            
            fy_dates = pd.date_range(start="2026-04-01", end="2027-03-31")
            total_days_in_fy = len(fy_dates)
            sundays = (fy_dates.weekday == 6).sum()
            saturdays = (fy_dates.weekday == 5).sum()
            
            st.markdown("### 1. Available Time (FY 26-27)")
            c1, c2, c3 = st.columns(3)
            public_holidays = c1.number_input("Public Holidays (Weekdays)", min_value=0, max_value=40, value=18)
            
            saturday_loss = saturdays * 0.5
            available_working_days = total_days_in_fy - sundays - public_holidays - saturday_loss
            
            c2.metric("Total Days in FY", total_days_in_fy)
            c3.metric("Net Working Days Available", f"{available_working_days:g}")
            
            st.markdown("### 2. Team Capacity (1 MHT = 4 Members)")
            c4, c5 = st.columns(2)
            with c4:
                daily_target = st.slider("Target Screenings per day (for your team)", min_value=40, max_value=120, value=70, step=5)
            with c5:
                st.info("🧑‍⚕️ **Team Size:** 1 Dedicated Mobile Health Team")
                active_teams = 1 
            
            daily_district_capacity = daily_target * active_teams
            working_days_needed = total_screenings_target / daily_district_capacity if daily_district_capacity > 0 else 0
            
            st.divider()
            st.markdown("### 📊 The Final Verdict")
            
            m1, m2, m3 = st.columns(3)
            m1.metric("Total Screenings Required", f"{total_screenings_target:,}")
            m2.metric("Working Days Needed", f"{working_days_needed:.1f}")
            
            margin = available_working_days - working_days_needed
            m3.metric("Buffer Days (+/-)", f"{margin:.1f}")
            
            if margin >= 30:
                st.success(f"✅ **HIGHLY FEASIBLE:** Your team needs {working_days_needed:.1f} days. You have {available_working_days:g} days available. You will easily finish with a comfortable {margin:.1f} day buffer!")
            elif margin >= 0:
                st.warning(f"⚠️ **TIGHT SCHEDULE:** Your team needs {working_days_needed:.1f} days. You have {available_working_days:g} days available. You will finish, but there is very little room for sick days or delays.")
            else:
                st.error(f"🚨 **MATHEMATICALLY IMPOSSIBLE:** You need {working_days_needed:.1f} days, but only have {available_working_days:g} working days. You MUST increase your daily average above {daily_target} kids/day.")
        else:
            st.warning("⚠️ Cannot calculate. Ensure 'aw new data' and '1240315 ALL STUDENTS NAMES' are loaded.")

    with tab_monthly:
        st.subheader("📋 Team Focus by Month")
        
        with st.expander("🌸 April - May 2026 (Exams & Summer Vacation)"):
            st.write("- **Schools:** CLOSED (Exams and Vacations).")
            st.write("- **AWC Focus:** Launch AWC Cycle 1.")
            st.write("- **Special Tasks:** Heavy focus on Delivery Point screening and HBNC (Newborn) visits.")
            
        with st.expander("☀️ June - August 2026 (MR Campaign)"):
            st.write("- **Schools:** REOPENED. Priority shifted to MR Vaccine Campaigns.")
            st.write("- **AWC Focus:** Continue AWC Cycle 1 seamlessly alongside MR tracking.")
            
        with st.expander("🍂 September 2026 (Mid-Year Deadline)"):
            st.write("- **AWC Focus:** CRITICAL - Finish 100% of AWC Cycle 1.")
            st.write("- **Schools:** Preparation for main screening phase post-MR campaign.")
            
        with st.expander("🪔 October - November 2026 (Diwali Shift)"):
            st.write("- **Schools:** Paused during Diwali holidays. Resume heavy screening mid-November.")
            st.write("- **AWC Focus:** Launch AWC Cycle 2 immediately after Diwali.")
            
        with st.expander("❄️ December 2026 - February 2027 (The Final Push)"):
            st.write("- **Schools:** Full speed school screenings.")
            st.write("- **AWC Focus:** Full speed AWC Cycle 2.")
            st.write("- **Goal:** Achieve 95%+ completion by Feb 28 to avoid year-end rush.")
            
        with st.expander("🌼 March 2027 (Mop-Up & Reporting)"):
            st.write("- **Field Work:** Mop-up rounds for absent children only.")
            st.write("- **Admin:** Success story generation, data entry, and final state-level reporting.")

# ==========================================
# MODULE 12: AUTOMATED STATE REPORTING & SCOREBOARD
# ==========================================
elif menu == "12. Automated State Report":
    render_header("Automatic Report Generator",
                  "Monthly district report + live scoreboard, "
                  "one shared counting engine", "📅", "#f59e0b")
    if not _rep_can(current_user, "preview"):
        st.error("🚫 You do not have access to Module 12 reports.")
        st.stop()
    _rep_teams_allowed = _rep_allowed_teams(current_user)
    if not _rep_teams_allowed:
        st.error("🚫 No team is assigned to your account for reports.")
        st.stop()
    _rep_is_mo = str(current_user.get("preset", "")) == "MO"
    _rep_can_download = _rep_can(current_user, "download")
    _rep_can_manual = _rep_can(current_user, "manual")
    if _rep_is_mo:
        st.info("Own-team preview only (TEAM-{}). Download and "
                "manual block are Admin/THO only.".format(
                    _rep_teams_allowed[0]))
    _rep_view = st.radio(
        "View", ["📄 Monthly Report", "🎯 Live Scoreboard",
                 "🗓️ Month-wise History"],
        horizontal=True, key="rep_view")
    _rep_aw_logs, _rep_sch_logs, _ = get_daily_logs()
    _rep_logs = (_rep_logs_from_frame(_rep_aw_logs, "Anganwadi")
                 + _rep_logs_from_frame(_rep_sch_logs, "School"))
    _rep_roster = _rep_roster_from_frames(df_aw_master,
                                          df_all_students)
    _rep_today = datetime.date.today()
    if st.button("🔄 Force Sync Latest Data", key="rep_sync"):
        clear_module_caches(menu)
        st.session_state.pop("rep_result_cache", None)
        st.rerun()
    _rep_cache = st.session_state.setdefault("rep_result_cache", {})
    _rep_cache_base = (_module_sync_generation(menu), len(_rep_logs),
                       len(_rep_roster))

    if _rep_view == "📄 Monthly Report":
        _rep_fy_years = list(range(_rep_today.year - 1,
                                   _rep_today.year + 2))
        _rep_c1, _rep_c2, _rep_c3, _rep_c4 = st.columns(4)
        with _rep_c1:
            _rep_fy = st.selectbox(
                "Financial year (starts April)", _rep_fy_years,
                index=_rep_fy_years.index(
                    _rep_today.year if _rep_today.month >= 4
                    else _rep_today.year - 1),
                format_func=lambda y: "FY {}-{}".format(
                    y, str(y + 1)[-2:]), key="rep_fy")
        _rep_month_options = []
        _yy, _mm = _rep_fy, 4
        for _ in range(12):
            _rep_month_options.append((_yy, _mm))
            _mm += 1
            if _mm > 12:
                _yy, _mm = _yy + 1, 1
        _rep_default_month = min(
            [x for x in _rep_month_options
             if x <= (_rep_today.year, _rep_today.month)]
            or [_rep_month_options[0]])
        with _rep_c2:
            _rep_year_month = st.selectbox(
                "Report month", _rep_month_options,
                index=_rep_month_options.index(_rep_default_month),
                format_func=lambda x: "{} {}".format(
                    _calendar.month_name[x[1]], x[0]),
                key="rep_month")
        with _rep_c3:
            if len(_rep_teams_allowed) == 1:
                _rep_team_choice = "TEAM-" + _rep_teams_allowed[0]
                st.info("Team: {} (locked)".format(_rep_team_choice))
            else:
                _rep_team_choice = st.selectbox(
                    "Team", ["Both teams", "TEAM-1240309",
                             "TEAM-1240315"], key="rep_team")
        with _rep_c4:
            _rep_category = st.selectbox(
                "Category", ["Anganwadi + School", "Anganwadi",
                             "School"], key="rep_category")
        _rep_teams = _rep_teams_allowed if \
            _rep_team_choice == "Both teams" else (
                _rep_team_choice.replace("TEAM-", ""),)
        _rep_categories = ("Anganwadi", "School") if \
            _rep_category == "Anganwadi + School" else (_rep_category,)
        _rep_key = _rep_cache_base + ("monthly", _rep_year_month,
                                      _rep_teams, _rep_categories)
        if _rep_key not in _rep_cache:
            _rep_cache[_rep_key] = _rep_monthly(
                _rep_logs, _rep_roster, _rep_year_month[0],
                _rep_year_month[1], teams=_rep_teams,
                categories=_rep_categories)
        _rep_result = _rep_cache[_rep_key]
        _rep_preview_key = "rep_preview_{}_{}_{}_{}".format(
            _rep_year_month[0], _rep_year_month[1],
            "-".join(_rep_teams), _rep_category)
        if not st.session_state.get(_rep_preview_key):
            st.session_state[_rep_preview_key] = True
            _rep_audit("report_previewed", _rep_result, "preview")
        if (_rep_year_month[0], _rep_year_month[1]) == \
                (_rep_today.year, _rep_today.month):
            st.warning("Month in progress to {} — draft only, "
                       "final report after month-end.".format(
                           _rep_today.isoformat()))
        _rep_m1, _rep_m2, _rep_m3, _rep_m4 = st.columns(4)
        _rep_m1.metric("Screened (unique children)",
                       "{:,}".format(_rep_result["screened_total"]))
        _rep_m2.metric("Entries (workload)",
                       "{:,}".format(_rep_result["entries"]))
        _rep_m3.metric("Cumulative (sum of months)",
                       "{:,}".format(_rep_result["cumulative_total"]))
        _rep_m4.metric("FY unique children",
                       "{:,}".format(
                           _rep_result["fy_unique_children"]))
        _rep_m5, _rep_m6, _rep_m7, _rep_m8 = st.columns(4)
        _rep_m5.metric("District target (annual)",
                       "{:,}".format(_rep_result["district_target"]))
        _rep_m6.metric("Monthly pro-rata %",
                       "{}%".format(
                           _rep_result["monthly_prorata_pct"]))
        _rep_m7.metric("FY pro-rata %",
                       "{}%".format(_rep_result["fy_prorata_pct"]))
        _rep_m8.metric("Conditions identified",
                       "{:,}".format(_rep_result["conditions_total"]))
        st.caption(
            "Roster coverage target (separate, labelled): {:,} "
            "children, annualised {:,}. District target above is "
            "for pro-rata only.".format(
                _rep_result["roster_target"]["total"],
                _rep_result["roster_target"]["annualised"]))
        st.subheader("Form III preview — identical to Excel "
                     "input cells")
        _rep_preview_rows = []
        for _team in _rep_teams:
            for _band in REP_BANDS:
                _rep_preview_rows.append({
                    "Team": "TEAM-" + _team,
                    "Age band": REP_BAND_LABELS[_band],
                    "Male": _rep_result["screened"].get(
                        (_team, _band, "male"), 0),
                    "Female": _rep_result["screened"].get(
                        (_team, _band, "female"), 0),
                    "Total": sum(_rep_result["screened"].get(
                        (_team, _band, g), 0)
                        for g in ("male", "female")),
                    "Cumulative": sum(_rep_result["cumulative"].get(
                        (_team, _band, g), 0)
                        for g in ("male", "female")),
                    "District target": sum(
                        REP_DISTRICT_TARGETS[_team][_band][g]
                        for g in ("male", "female")),
                })
        st.dataframe(pd.DataFrame(_rep_preview_rows),
                     use_container_width=True, hide_index=True)
        _rep_src = _rep_result["source_split"]
        st.write(
            "**Entry source (unique children):** Present {} · "
            "AWW/School Record {} · Screened (source not "
            "recorded) {} · Absent excluded {} (internal "
            "follow-up only)".format(
                _rep_src.get(M2_SOURCE_PRESENT, 0),
                _rep_src.get(M2_SOURCE_AWW, 0)
                + _rep_src.get(M2_SOURCE_SCHOOL, 0),
                _rep_src.get(M2_SOURCE_UNKNOWN, 0),
                _rep_result["bridge"]["absent_excluded"]))
        with st.expander("Bridge: entries → unique → classified "
                         "+ warnings"):
            _b = _rep_result["bridge"]
            st.write(
                "Entries {} → absent excluded {} → covered rows {} "
                "→ unassigned {} / both-team {} / unclassifiable "
                "{} → classified rows {} → duplicate rows removed "
                "{} → screened cells {} (unique children {})"
                .format(_b["entries"], _b["absent_excluded"],
                        _b["covered_rows"], _b["unassigned_rows"],
                        _b["both_team_rows"],
                        _b["unclassifiable_rows"],
                        _b["classified_rows"],
                        _b["duplicate_rows_removed"],
                        _b["screened_cells"], _b["unique_children"]))
            for _w in _rep_result["warnings"]:
                st.warning(_w)
            if _rep_result["no_row_conditions"]:
                st.write("No district row: " + ", ".join(
                    "{} {}".format(k, v) for k, v in
                    _rep_result["no_row_conditions"].most_common(12)))
        with st.expander("Condition table (district 44 rows)"):
            _rep_cond_rows = []
            for _row_no, _label in REP_CONDITION_ROWS.items():
                _total = sum(
                    v for (t, b, g, r), v in
                    _rep_result["conditions"].items() if r == _row_no)
                if _total:
                    _rep_cond_rows.append(
                        {"Row": _row_no, "Condition": _label,
                         "Children": _total})
            st.dataframe(pd.DataFrame(_rep_cond_rows),
                         use_container_width=True, hide_index=True)
        # Manual block: asked, never assumed. Admin only edits;
        # THO downloads aggregate Excel with draft note if unverified.
        _rep_manual = dict(st.session_state.get("rep_manual", {}))
        if _rep_can_manual:
            st.subheader("Manual block (Form I / II, referral, "
                         "DEIC / spectacles)")
            st.caption("App draft counts must be verified here. "
                       "Zeros are accepted only when you confirm "
                       "they are true zeros.")
            _rep_manual_cols = st.columns(2)
            for _i, (_key, _label) in enumerate(REP_MANUAL_FIELDS):
                with _rep_manual_cols[_i % 2]:
                    _rep_manual[_key] = st.number_input(
                        _label, min_value=0, step=1,
                        value=int(_rep_manual.get(_key, 0) or 0),
                        key="rep_manual_" + _key)
            _rep_manual["_verified"] = st.checkbox(
                "Manual block verified (zeros above are true zeros)",
                value=bool(_rep_manual.get("_verified")),
                key="rep_manual_verified")
            if st.button("Save manual block", key="rep_manual_save"):
                st.session_state["rep_manual"] = _rep_manual
                _rep_audit("report_manual_saved", _rep_result,
                           "manual_saved")
                st.success("Manual block saved for this session.")
            st.session_state["rep_manual"] = _rep_manual
        _rep_errors, _rep_warnings = _rep_validate(
            _rep_result, _rep_manual,
            require_manual=_rep_can_manual)
        for _e in _rep_errors:
            st.error(_e)
        if _rep_can_download:
            st.subheader("Download district Excel")
            _rep_template_bytes = None
            _rep_template_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "template_clean.xlsx")
            if os.path.exists(_rep_template_path):
                with open(_rep_template_path, "rb") as _fh:
                    _rep_template_bytes = _fh.read()
                st.caption("Using district template file beside "
                           "the app (template_clean.xlsx).")
            elif os.path.exists(_rep_template_path + ".b64"):
                import base64 as _b64
                with open(_rep_template_path + ".b64", "rb") as _fh:
                    _rep_template_bytes = _b64.b64decode(_fh.read())
                st.caption("Using district template beside the app "
                           "(template_clean.xlsx.b64).")
            _rep_uploaded = st.file_uploader(
                "Or upload district template Excel (overrides)",
                type=["xlsx"], key="rep_template_upload")
            if _rep_uploaded is not None:
                _rep_template_bytes = _rep_uploaded.getvalue()
            if _rep_template_bytes and not _rep_errors:
                try:
                    _rep_xlsx = _rep_fill_excel(
                        _rep_template_bytes, _rep_result, _rep_manual)
                    _rep_fname = "RBSK_Monthly_Report_{}_{}.xlsx" \
                        .format(_calendar.month_abbr[
                            _rep_year_month[1]].upper(),
                            _rep_year_month[0])
                    if st.download_button(
                            "⬇️ Download district Excel ({})".format(
                                _rep_result["month_label"]),
                            data=_rep_xlsx, file_name=_rep_fname,
                            mime="application/vnd.openxmlformats-"
                                 "officedocument.spreadsheetml.sheet",
                            key="rep_excel_download"):
                        _rep_audit("report_downloaded", _rep_result,
                                   "excel")
                except Exception as _exc:
                    st.error("Excel generation failed: {}".format(_exc))
            elif not _rep_template_bytes:
                st.warning(
                    "District template file not found beside app.py "
                    "and none uploaded — Excel download unavailable. "
                    "Aggregate CSV below still works.")
            _rep_csv = pd.DataFrame(_rep_preview_rows).to_csv(
                index=False).encode("utf-8")
            if st.download_button(
                    "⬇️ Download aggregate preview CSV",
                    data=_rep_csv,
                    file_name="RBSK_Monthly_Preview_{}_{}.csv".format(
                        _calendar.month_abbr[_rep_year_month[1]],
                        _rep_year_month[0]),
                    mime="text/csv", key="rep_csv_download"):
                _rep_audit("report_downloaded", _rep_result, "csv")
            st.caption("No child line list in Module 12. "
                       "Downloads are audited (month/team/total "
                       "only).")

    elif _rep_view == "🎯 Live Scoreboard":
        _rep_key = _rep_cache_base + ("board", _rep_today,
                                      _rep_teams_allowed)
        if _rep_key not in _rep_cache:
            _rep_cache[_rep_key] = _rep_scoreboard(
                _rep_logs, _rep_roster, on_date=_rep_today,
                teams=_rep_teams_allowed)
        _rep_board = _rep_cache[_rep_key]
        st.subheader("{} — target vs achievement".format(
            _rep_board["fy_label"]))
        _rep_s1, _rep_s2, _rep_s3, _rep_s4 = st.columns(4)
        _rep_s1.metric("Annualised roster target",
                       "{:,}".format(_rep_board["total_target"]))
        _rep_s2.metric("Achieved (unique per cycle)",
                       "{:,}".format(_rep_board["total_achieved"]))
        _rep_s3.metric("Coverage % (capped)",
                       "{}%".format(
                           _rep_board["coverage"]["capped_pct"]))
        _rep_s4.metric("Pending / Excess", "{} / {}".format(
            _rep_board["coverage"]["pending"],
            _rep_board["coverage"]["excess"]))
        st.write(
            "Pro-rata expected by today: **{:,}** · achieved "
            "**{}%** of pro-rata · district target {:,} (pro-rata "
            "register) · unassigned covered rows {} (flagged, "
            "excluded)".format(
                _rep_board["prorata_expected"],
                _rep_board["prorata_pct"],
                _rep_board["district_target"],
                _rep_board["unassigned_covered_rows"]))
        st.progress(min(
            _rep_board["coverage"]["capped_pct"] / 100.0, 1.0))
        st.dataframe(pd.DataFrame(_rep_board["team_rows"]),
                     use_container_width=True, hide_index=True)
        _rep_s5, _rep_s6, _rep_s7, _rep_s8 = st.columns(4)
        _rep_s5.metric("Conditions identified (FY)",
                       "{:,}".format(_rep_board["conditions_total"]))
        _rep_s6.metric("SAM children (FY)",
                       "{:,}".format(_rep_board["sam_children"]))
        _rep_s7.metric("MAM children (FY)",
                       "{:,}".format(_rep_board["mam_children"]))
        _rep_s8.metric("Recent rate / day",
                       "{}".format(_rep_board["recent_daily_rate"]))
        if _rep_board["projected_completion"]:
            st.write("Projected completion at recent rate: "
                     "**{}**".format(
                         _rep_board["projected_completion"]
                         .isoformat()))
        if _rep_board["institution_status"]:
            st.write("**Institutions:** " + " · ".join(
                "{} {}".format(k, v) for k, v in sorted(
                    _rep_board["institution_status"].items())))
        st.subheader("Month trend")
        st.dataframe(pd.DataFrame(_rep_board["trend"]).drop(
            columns=["_future"], errors="ignore"),
            use_container_width=True, hide_index=True)
        if _rep_can_download:
            _rep_board_csv = pd.DataFrame(
                _rep_board["team_rows"]).to_csv(
                    index=False).encode("utf-8")
            if st.download_button(
                    "⬇️ Download scoreboard CSV (aggregate)",
                    data=_rep_board_csv,
                    file_name="RBSK_Scoreboard.csv", mime="text/csv",
                    key="rep_board_csv"):
                _rep_audit("report_downloaded", None, "scoreboard")

    else:  # Month-wise History
        _rep_hist_fy = st.selectbox(
            "Financial year (starts April)",
            list(range(_rep_today.year - 1, _rep_today.year + 2)),
            index=1 if _rep_today.month >= 4 else 0,
            format_func=lambda y: "FY {}-{}".format(
                y, str(y + 1)[-2:]), key="rep_hist_fy")
        _rep_key = _rep_cache_base + ("history", _rep_hist_fy,
                                      _rep_teams_allowed)
        if _rep_key not in _rep_cache:
            _rep_cache[_rep_key] = _rep_history(
                _rep_logs, _rep_roster, _rep_hist_fy,
                teams=_rep_teams_allowed, today=_rep_today)
        _rep_hist_rows = _rep_cache[_rep_key]
        st.dataframe(pd.DataFrame(_rep_hist_rows).drop(
            columns=["_future"], errors="ignore"),
            use_container_width=True, hide_index=True)
        st.caption("Cumulative = sum of monthly unique counts "
                   "(district style). FY unique children beside it. "
                   "Future months show zero.")
        if _rep_can_download:
            _rep_hist_csv = pd.DataFrame(_rep_hist_rows).drop(
                columns=["_future"], errors="ignore").to_csv(
                    index=False).encode("utf-8")
            if st.download_button(
                    "⬇️ Download month-wise history CSV",
                    data=_rep_hist_csv,
                    file_name="RBSK_Monthwise_History.csv",
                    mime="text/csv", key="rep_hist_csv"):
                _rep_audit("report_downloaded", None, "history")
# ==========================================
# MODULE 13: OFFLINE BATCH SYNC
# ==========================================
elif menu == "13. Offline Batch Sync":
    render_header("Offline Batch Sync", "Upload field data collected without internet", "📡", "#8b5cf6")
    st.write("When you lose signal in the field, collect data on the Offline CSV Template. Once you have internet again, upload the file here to instantly sync all children to the Master Database.")

    tab_template, tab_upload = st.tabs(["📥 1. Download Blank Template", "📤 2. Upload & Sync Data"])

    with tab_template:
        st.subheader("Get the Offline Template")
        st.write("Download this blank CSV file to your phone or tablet before heading into areas with no internet. You can open and edit this file in any spreadsheet app (like Excel or Google Sheets offline).")
        
        # 🟢 MOVED "Class" to the end & ADDED "Techo ID (AW only)" for seamless Mod 14 Integration
        template_cols = [
            "Location Type (Anganwadi or School)", "Screening Date (DD-MM-YYYY)", 
            "Location Name", "Child Name", "DOB (DD-MM-YYYY)", "Gender", 
            "Height (cm)", "Weight (kg)", "MUAC (cm - AW only)", "Hemoglobin", 
            "Disease or 4D", "Contact Number", "Techo ID (AW only)", "Class"
        ]
        df_template = pd.DataFrame(columns=template_cols)
        
        csv_template = df_template.to_csv(index=False).encode('utf-8')
        st.download_button(
            label="⬇️ Download Offline Template (CSV)",
            data=csv_template,
            file_name='MHT_Offline_Template.csv',
            mime='text/csv',
        )

    with tab_upload:
        st.subheader("Sync Field Data")
        uploaded_file = st.file_uploader("Upload your filled Offline Template (CSV format)", type=["csv"])

        if uploaded_file is not None:
            try:
                df_offline = pd.read_csv(uploaded_file, encoding='utf-8-sig')
                df_offline.columns = df_offline.columns.str.strip()
                
                st.write(f"📊 Found **{len(df_offline)}** records ready to sync.")
                st.dataframe(df_offline) 

                if st.button("🚀 Sync All to Master Database"):
                    with st.spinner("Processing calculations and syncing in batches... Please wait."):
                        
                        # 🚀 PORTED & FIXED: WHO Gold Standard Interpolation Engine NOW INCLUDES MUAC!
                        def get_nutrition_status_offline(gender, height_cm, weight_kg, muac_cm, dob_val="", on_date=None, oedema_val=None):
                            return classify_nutrition(_age_months(dob_val, on_date), gender, height_cm, weight_kg, muac_cm, oedema_val)["status"]

                        def get_anemia_status_offline(hb_val, dob_val="", sex_val="", on_date=None):
                            _ane = classify_anemia(_age_months(dob_val, on_date), sex_val, hb_val)
                            return _ane["display"] if _ane["label"] in ("Severe Anemia", "Moderate Anemia", "Mild Anemia") else "Normal"

                        aw_rows_to_add = []
                        sch_rows_to_add = []
                        cmtc_rows_to_add = []

                        for index, row in df_offline.iterrows():
                            # Robust Location Column extraction
                            try:
                                loc_col = [c for c in df_offline.columns if 'type' in c.lower()][0]
                                loc_type = str(row[loc_col]).strip().lower()
                            except IndexError:
                                loc_type = "school" 
                            
                            raw_date = str(row.get("Screening Date (DD-MM-YYYY)", "")).strip()
                            try:
                                s_date = pd.to_datetime(raw_date, dayfirst=True).strftime('%Y-%m-%d')
                            except:
                                s_date = raw_date 
                                
                            inst = str(row.get("Location Name", "")).strip()
                            
                            # GET CLASS & TECHO SAFELY
                            student_class = str(row.get("Class", "")).strip()
                            if student_class.lower() in ['nan', 'none', 'null']:
                                student_class = ""
                                
                            techo_id = str(row.get("Techo ID (AW only)", "")).strip()
                            if techo_id.lower() in ['nan', 'none', 'null', '']:
                                techo_id = "Offline Sync"

                            name = str(row.get("Child Name", "")).strip()
                            dob = str(row.get("DOB (DD-MM-YYYY)", "")).strip()
                            gender = str(row.get("Gender", "")).strip()
                            
                            height = pd.to_numeric(row.get("Height (cm)", 0), errors='coerce')
                            weight = pd.to_numeric(row.get("Weight (kg)", 0), errors='coerce')
                            muac = pd.to_numeric(row.get("MUAC (cm - AW only)", 0), errors='coerce')
                            hb = pd.to_numeric(row.get("Hemoglobin", 0), errors='coerce')
                            
                            raw_disease = str(row.get("Disease or 4D", "")).strip()
                            contact = str(row.get("Contact Number", "")).strip()

                            height = 0.0 if pd.isna(height) else height
                            weight = 0.0 if pd.isna(weight) else weight
                            muac = 0.0 if pd.isna(muac) else muac
                            hb = 0.0 if pd.isna(hb) else hb
                            
                            if raw_disease.lower() in ['nan', '', 'none', 'na', 'null']:
                                disease = "None"
                            else:
                                disease = raw_disease
                                
                            contact = "" if contact.lower() in ['nan', ''] else contact

                            # ROBUST FILTER: Captures "Shala" perfectly
                            is_awc = any(kw in loc_type for kw in ["ang", "aw", "anganwadi", "nand"])
                            loc_category = "👶 Anganwadi" if is_awc else "🏫 Schools"
                            
                            # 🩸 APPLY ANEMIA OVERRIDE
                            anemia_diagnosis = get_anemia_status_offline(hb, dob, gender, s_date)
                            final_disease = str(disease).strip()
                            if anemia_diagnosis != "Normal":
                                if final_disease.lower() in ["none", "", "nan"]:
                                    final_disease = anemia_diagnosis
                                elif anemia_diagnosis not in final_disease:
                                    final_disease = f"{final_disease} + {anemia_diagnosis}"
                            
                            if is_awc:
                                # 🚀 APPLY WHO GOLD STANDARD (NOW CLINICALLY SOUND WITH MUAC)
                                final_status = get_nutrition_status_offline(gender, height, weight, muac, dob, s_date, str(row.get("Oedema", "")).strip().lower() in ("yes", "y", "true") if str(row.get("Oedema", "")).strip() else None)

                                # 🟢 ALIGNED 15 COLUMNS: Matches Module 2 perfectly for green ticks to trigger
                                # [Date, Inst, Name, DOB, Gender, Height, Weight, MUAC, Hb, Disease, Contact, TechoID, Status, TECHO_Status, Class]
                                aw_rows_to_add.append([s_date, inst, name, dob, gender, height, weight, muac, hb, final_disease, contact, techo_id, final_status, "Pending", student_class])
                                
                                if final_status in ["SAM", "MAM"]:
                                    # 🛠️ FIXED: Re-aligned Height and Weight for CMTC sheet
                                    cmtc_rows_to_add.append([s_date, inst, name, dob, contact, height, weight, muac, final_status, "Pending"])

                            else:
                                # 🟢 ALIGNED 13 COLUMNS: Matches Module 2 perfectly for green ticks to trigger
                                # [Date, Inst, Name, DOB, Gender, Height, Weight, Hb, Disease, Contact, Source, TECHO_Status, Class]
                                sch_rows_to_add.append([s_date, inst, name, dob, gender, height, weight, hb, final_disease, contact, "Offline Sync", "Pending", student_class])

                        if aw_rows_to_add: sheet_write_with_retry(lambda: spreadsheet.worksheet("daily_screenings_aw").append_rows(aw_rows_to_add), "offline sync (Anganwadi)")
                        if sch_rows_to_add: sheet_write_with_retry(lambda: spreadsheet.worksheet("daily_screenings_schools").append_rows(sch_rows_to_add), "offline sync (Schools)")
                        if cmtc_rows_to_add: sheet_write_with_retry(lambda: spreadsheet.worksheet("cmtc_referral").append_rows(cmtc_rows_to_add), "offline sync (CMTC referral)")

                        # 🚀 SMART CACHE CLEARING
                        get_daily_logs.clear()
                        get_cmtc_referral_df.clear()
                        
                        st.toast(f"✅ Synced {len(aw_rows_to_add)} AWC & {len(sch_rows_to_add)} School records!", icon="🎉")
                        if cmtc_rows_to_add:
                            st.toast(f"🏥 Auto-forwarded {len(cmtc_rows_to_add)} cases to CMTC!", icon="🚑")
                        
                        time.sleep(0.5)
                        st.rerun()

            except Exception as e:
                st.error(f"⚠️ Error reading file. Please ensure you are using the exact template. Detail: {e}")


# ==========================================
# MODULE 16: CMTC WARD & RECOVERY CENTRE
# Radio views, only chosen view runs. Bulk Excel upload +
# referral auto-match write-back (see helpers above).
# ==========================================
elif menu == CMTC_MENU:
    render_header(
        "CMTC Ward & Recovery Centre",
        "SAM/MAM admissions, daily weights, discharge and "
        "follow-up — linked automatically to Module 15",
        "🏥", "#ef4444")
    _cmtc_is_admin = current_user.get("preset") == "Super Admin"
    _cmtc_preset = current_user.get("preset", "")
    if not _cmtc_can(current_user, "view_ward") \
            and not _cmtc_can(current_user, "reports"):
        st.error("🚫 CMTC Ward & Recovery Centre is for "
                 "Priyanka (CMTC), MO (own team, read-only), "
                 "THO (aggregate reports) and Super Admin.")
        st.stop()
    _cmtc_today = datetime.date.today()
    _cmtc_teams = _cmtc_allowed_teams(current_user,
                                      selected_team)
    _cmtc_views = []
    if _cmtc_can(current_user, "view_ward"):
        _cmtc_views.append("🛏️ Today's Ward")
    if _cmtc_can(current_user, "admission"):
        _cmtc_views += ["📝 Admission", "📥 Bulk Upload"]
    if _cmtc_can(current_user, "discharge"):
        _cmtc_views.append("🏠 Discharge & Follow-up")
    if _cmtc_can(current_user, "reports"):
        _cmtc_views.append("📊 Reports")
    _cmtc_view = st.radio(
        "Module 16 view", _cmtc_views, horizontal=True,
        key="cmtc_view", label_visibility="collapsed")

    def _cmtc_load_admissions():
        values, error = _cmtc_load_tab(CMTC_ADM_TAB)
        if error:
            st.error("⚠️ CMTC admissions could not load: "
                     "{}".format(error))
            return [], []
        return _cmtc_parse_admissions(values, _cmtc_today)

    def _cmtc_load_referrals():
        values, error = _clin_load_tab(CLIN_CMTC_TAB)
        if error:
            st.error("⚠️ Module 15 referral register could "
                     "not load: {}".format(error))
            return [], []
        index = {}
        if _cmtc_preset != "CMTC":
            _mapping = df_facility_mapping
            if _mapping is None or _mapping.empty:
                _mapping, _err = load_tab(
                    "facility_mapping",
                    _sync_generation=_tab_sync_generation(
                        "facility_mapping"))
            index = _clin_institution_index(_mapping)
        return _clin_parse_cmtc(values, index, _cmtc_today)

    def _cmtc_writeback(adm, referral_rec, route):
        """Write matched referral row; returns cells written."""
        if referral_rec is None:
            return 0
        _h, fresh = _cmtc_load_referrals_fresh()
        by_row = {r["row"]: r for r in fresh}
        current = by_row.get(referral_rec.get("row"))
        if current is None or _cov_name_key(
                current.get("name", "")) != _cov_name_key(
                referral_rec.get("name", "")):
            st.warning("⚠️ Referral row changed since load — "
                       "admission saved, Module 15 write-back "
                       "skipped. Sync and check.")
            return 0
        updates = _cmtc_referral_writeback(
            adm, current, route)
        cells, skipped = _clin_write_cells(
            CLIN_CMTC_TAB, _h,
            [(current["row"], updates)])
        if skipped:
            st.info("ℹ️ Module 15 columns not in Sheet yet "
                    "({}) — run Module 15 Admin setup so due "
                    "dates are stored.".format(
                        ", ".join(skipped)))
        return cells

    def _cmtc_load_referrals_fresh():
        ws = get_spreadsheet().worksheet(CLIN_CMTC_TAB)
        values = ws.get_all_values()
        index = {}
        if _cmtc_preset != "CMTC":
            _mapping = df_facility_mapping
            if _mapping is None or _mapping.empty:
                _mapping, _err = load_tab(
                    "facility_mapping",
                    _sync_generation=_tab_sync_generation(
                        "facility_mapping"))
            index = _clin_institution_index(_mapping)
        return _clin_parse_cmtc(values, index, _cmtc_today)

    def _cmtc_append_admissions(adm_list, source):
        """Append admissions aligned to live header.
        Returns (appended, header)."""
        ws = get_spreadsheet().worksheet(CMTC_ADM_TAB)
        header = [_clin_clean(h) for h in ws.row_values(1)]
        if not any(header):
            header = CMTC_ADM_HEADERS + CMTC_ADM_EXTRA_HEADERS
            ws.update(range_name="A1", values=[header],
                      value_input_option="RAW")
        entered_by = current_user.get("username", "")
        rows = []
        for adm in adm_list:
            if not adm.get("admission_id"):
                adm["admission_id"] = "CMTC-{}-{}".format(
                    (adm.get("admission_obj")
                     or _cmtc_today).strftime("%Y%m%d"),
                    _uuid.uuid4().hex[:6].upper())
            rows.append(_cmtc_admission_row(
                adm, header, entered_by, source))
        for start in range(0, len(rows), 200):
            chunk = rows[start:start + 200]
            sheet_write_with_retry(
                lambda chunk=chunk: ws.append_rows(
                    chunk, value_input_option="RAW"),
                "CMTC admission append")
        return len(rows), header

    if _cmtc_is_admin:
        with st.expander("🛠️ Admin setup (one time)"):
            st.caption(
                "Adds Team / DOB / Referral Row ID / Target / "
                "Discharge columns to cmtc_admissions and "
                "creates cmtc_daily_weights + "
                "cmtc_import_log. Additive only; existing "
                "rows untouched. Take/confirm a backup first "
                "(nightly RBSK backup runs ~11:22pm).")
            _cmtc_setup_ok = st.checkbox(
                "Backup confirmed — run Module 16 setup",
                key="cmtc_setup_ok")
            if st.button("Run Module 16 setup",
                         disabled=not _cmtc_setup_ok,
                         key="cmtc_setup_run"):
                if not _cmtc_can(current_user, "setup"):
                    st.error("🚫 Admin only.")
                else:
                    try:
                        _done = _cmtc_setup()
                        _cmtc_audit(
                            "cmtc_setup",
                            "changes={}".format(len(_done)))
                        st.success("✅ Setup done: " + (
                            "; ".join(_done)
                            or "already set up"))
                        st.rerun()
                    except Exception as _e:
                        st.error("Setup failed: {}".format(_e))

    # ================= Today's Ward =================
    if _cmtc_view.startswith("🛏️"):
        _cmtc_header, _cmtc_recs = _cmtc_load_admissions()
        _cmtc_include_unassigned = _cmtc_preset in (
            "Super Admin", "CMTC")
        _cmtc_ward_rows = _cmtc_ward(
            _cmtc_recs,
            teams=None if _cmtc_include_unassigned
            else _cmtc_teams,
            include_unassigned=_cmtc_include_unassigned)
        _m = st.columns(5)
        _m[0].metric("In ward today", len(_cmtc_ward_rows))
        _m[1].metric("SAM", sum(
            1 for r in _cmtc_ward_rows
            if r["diagnosis"] == "SAM"))
        _m[2].metric("MAM", sum(
            1 for r in _cmtc_ward_rows
            if r["diagnosis"] == "MAM"))
        _m[3].metric("Day 14+ due", sum(
            1 for r in _cmtc_ward_rows
            if "Day 14 due" in r["flags"]))
        _m[4].metric("No gain / loss", sum(
            1 for r in _cmtc_ward_rows
            if "No gain" in r["flags"]
            or "Weight loss" in r["flags"]))
        _legacy_n = sum(1 for r in _cmtc_recs if r["legacy"])
        if _legacy_n and _cmtc_include_unassigned:
            st.info(
                "ℹ️ {} legacy admission rows have blank "
                "status — shown as outcome not recorded, "
                "never as discharged. Admin bulk-close is "
                "in Discharge & Follow-up.".format(_legacy_n))
        if _cmtc_ward_rows:
            st.dataframe(pd.DataFrame([{
                "Day": r["days"] if r["days"] is not None
                else "—",
                "Child": r["name"],
                "Diagnosis": r["diagnosis"],
                "Team": r["team"] or "Unassigned",
                "Village": r["village"],
                "Adm Wt": r["adm_weight"],
                "Latest Wt": r["current_weight"],
                "Target Wt": r["target_weight"] or "—",
                "Gain g/kg/day": r["gain"]
                if r["gain"] is not None else "—",
                "Flags": ", ".join(r["flags"]),
            } for r in _cmtc_ward_rows[:100]]),
                hide_index=True, use_container_width=True)
            if len(_cmtc_ward_rows) > 100:
                st.caption("Showing first 100 longest-stay "
                           "children.")
        else:
            st.success("🎉 Ward is empty — no active "
                       "admissions for your scope.")
        if _cmtc_ward_rows and _cmtc_can(
                current_user, "daily_weight"):
            st.markdown("#### ⚖️ Daily weight")
            _labels = {
                "{} — Day {} — {} — adm {} kg".format(
                    r["name"],
                    r["days"] if r["days"] is not None else "?",
                    r["diagnosis"], r["adm_weight"]): r
                for r in _cmtc_ward_rows}
            _pick = st.selectbox("Child", list(_labels),
                                 key="cmtc_weight_pick")
            _rec = _labels[_pick]
            _w1, _w2, _w3 = st.columns(3)
            with _w1:
                _weight_date = st.date_input(
                    "Weight date", value=_cmtc_today,
                    key="cmtc_weight_date")
            with _w2:
                _weight = st.number_input(
                    "Weight (kg)", min_value=0.0, step=0.05,
                    format="%.2f", key="cmtc_weight_value")
            with _w3:
                st.caption("Admission {} kg · latest {} kg · "
                           "target {} kg".format(
                               _rec["adm_weight"],
                               _rec["current_weight"],
                               _rec["target_weight"] or "—"))
            if st.button("💾 Save daily weight", type="primary",
                         key="cmtc_weight_save"):
                if not _cmtc_can(current_user, "daily_weight"):
                    st.error("🚫 Not allowed for your role.")
                elif _weight <= 0:
                    st.error("Enter a weight above 0.")
                else:
                    _cells, _skipped = _clin_write_cells(
                        CMTC_ADM_TAB, _cmtc_header,
                        [(_rec["row"], {
                            "Current Weight": _weight,
                            "Updated At":
                                _cmtc_today.isoformat()})])
                    try:
                        _ws = get_spreadsheet().worksheet(
                            CMTC_WEIGHTS_TAB)
                        sheet_write_with_retry(
                            lambda: _ws.append_row([
                                _rec["row"],
                                _rec.get("admission_id", ""),
                                _weight_date.isoformat(),
                                _weight,
                                current_user.get(
                                    "username", ""),
                                _cmtc_today.isoformat()],
                                value_input_option="RAW"),
                            "CMTC daily weight log")
                    except Exception:
                        st.info(
                            "ℹ️ Weight saved on the ward "
                            "register; daily-weights log tab "
                            "not set up yet (Admin setup).")
                    _cmtc_audit("cmtc_daily_weight",
                                "children=1")
                    _cmtc_clear_caches()
                    st.success("✅ Weight saved.")
                    st.rerun()
            with st.expander("Bulk paste ward weights "
                             "(one child per line: "
                             "Name, weight)"):
                _paste = st.text_area(
                    "Paste weights", key="cmtc_weight_paste",
                    height=140)
                if st.button("💾 Save pasted weights",
                             key="cmtc_weight_paste_save"):
                    if not _cmtc_can(current_user,
                                     "daily_weight"):
                        st.error("🚫 Not allowed.")
                    else:
                        _updates, _missed = [], 0
                        _by_name = {}
                        for r in _cmtc_ward_rows:
                            _by_name.setdefault(
                                _cov_name_key(r["name"]),
                                []).append(r)
                        for _line in str(_paste or "") \
                                .splitlines():
                            _parts = [p.strip() for p in
                                      _line.replace("=", ",")
                                      .split(",") if p.strip()]
                            if len(_parts) < 2:
                                continue
                            _val = _clin_num(_parts[-1])
                            _cands = _by_name.get(
                                _cov_name_key(
                                    " ".join(_parts[:-1])),
                                [])
                            if _val and len(_cands) == 1:
                                _updates.append((
                                    _cands[0]["row"],
                                    {"Current Weight": _val,
                                     "Updated At":
                                         _cmtc_today
                                         .isoformat()}))
                            else:
                                _missed += 1
                        if _updates:
                            _clin_write_cells(
                                CMTC_ADM_TAB, _cmtc_header,
                                _updates)
                            _cmtc_audit(
                                "cmtc_daily_weight_bulk",
                                "children={}".format(
                                    len(_updates)))
                            _cmtc_clear_caches()
                        st.success(
                            "✅ {} weights saved, {} lines "
                            "skipped (name not unique / "
                            "weight unreadable).".format(
                                len(_updates), _missed))
                        st.rerun()
            with st.expander("📈 Weight chart"):
                if st.button("Show chart for selected child",
                             key="cmtc_chart_show"):
                    _points = []
                    if _rec.get("admission_obj") and _clin_num(
                            _rec["adm_weight"]):
                        _points.append({
                            "Date": _rec["admission_obj"]
                            .isoformat(),
                            "Weight": _clin_num(
                                _rec["adm_weight"])})
                    _values, _error = _cmtc_load_tab(
                        CMTC_WEIGHTS_TAB)
                    if not _error and len(_values) > 1:
                        for _row in _values[1:]:
                            if len(_row) >= 4 and str(
                                    _row[0]) == str(
                                    _rec["row"]):
                                _points.append({
                                    "Date": _row[2],
                                    "Weight": _clin_num(
                                        _row[3])})
                    if _clin_num(_rec["current_weight"]):
                        _points.append({
                            "Date": _cmtc_today.isoformat(),
                            "Weight": _clin_num(
                                _rec["current_weight"])})
                    _points = [p for p in _points
                               if p["Weight"]]
                    if len(_points) >= 2:
                        st.line_chart(pd.DataFrame(
                            _points).set_index("Date"))
                    else:
                        st.info("Not enough weight points "
                                "yet — daily weights will "
                                "build the curve.")
        elif _cmtc_ward_rows:
            st.info("ℹ️ Read-only ward view for your role.")

    # ================= Admission =================
    elif _cmtc_view.startswith("📝"):
        _cmtc_header, _cmtc_recs = _cmtc_load_admissions()
        _ref_header, _ref_recs = _cmtc_load_referrals()
        _active_keys = {
            _cov_name_key(r["name"]) for r in _cmtc_recs
            if r["active"]}
        st.markdown("#### 🔗 Admit from Module 15 referral "
                    "queue (SAM/MAM, not yet admitted)")
        _queue = [r for r in _ref_recs
                  if r.get("nutrition") in ("SAM", "MAM")
                  and not r.get("resolved")
                  and r.get("current_status") != "Admitted"]
        _search = st.text_input(
            "Search child / institution",
            key="cmtc_adm_search")
        if _search:
            _needle = _sr_norm_text(_search)
            _queue = [r for r in _queue if _needle in
                      _sr_norm_text(r["name"] + " "
                                    + r["institution"])]
        _queue = _queue[:100]
        _selected_ref = None
        if _queue:
            _labels = {
                "{} — {} — {} — referred {}".format(
                    r["name"], r["nutrition"],
                    r["institution"], r["date"]): r
                for r in _queue}
            _pick = st.selectbox(
                "Referred child ({} shown)".format(
                    len(_queue)), list(_labels),
                key="cmtc_adm_pick")
            _selected_ref = _labels[_pick]
            if _cov_name_key(_selected_ref["name"]) \
                    in _active_keys:
                st.warning(
                    "⚠️ A child with this name is already "
                    "active in the ward — check duplicate "
                    "before admitting again.")
            st.caption(
                "DOB {} · contact {} · village {} · "
                "screening weight {} kg · MUAC {}".format(
                    _selected_ref["dob"] or "—",
                    _selected_ref["contact"] or "—",
                    _selected_ref["village"] or "—",
                    _selected_ref["weight"] or "—",
                    _selected_ref["muac"] or "—"))
        else:
            st.info("No matching SAM/MAM children waiting in "
                    "the referral queue.")
        _defaults = _selected_ref or {}
        with st.form("cmtc_admission_form"):
            st.markdown("#### 🏥 Admission details "
                        "(pre-filled from referral when "
                        "picked above)")
            _c1, _c2, _c3, _c4 = st.columns(4)
            with _c1:
                _adm_date = st.date_input(
                    "Admission Date", value=_cmtc_today)
            with _c2:
                _name = st.text_input(
                    "Child Name *",
                    value=_defaults.get("name", ""))
            with _c3:
                _gender = st.selectbox(
                    "Gender", ["Male", "Female"])
            with _c4:
                _dob = st.date_input(
                    "DOB (if known)",
                    value=_defaults.get("dob_obj"),
                    min_value=datetime.date(2015, 1, 1),
                    max_value=_cmtc_today)
            _c5, _c6, _c7, _c8 = st.columns(4)
            with _c5:
                _contact = st.text_input(
                    "Guardian Contact",
                    value=_defaults.get("contact", ""),
                    max_chars=13)
            with _c6:
                _village = st.text_input(
                    "Village",
                    value=_defaults.get("village", ""))
            with _c7:
                _referred_by = st.selectbox(
                    "Referred By",
                    ["RBSK Mobile Team", "Local PHC/CHC",
                     "Anganwadi Worker (AWW)", "ASHA",
                     "Self/Walk-in", "Other"])
            with _c8:
                _diag_default = _defaults.get("nutrition")
                _diagnosis = st.selectbox(
                    "Diagnosis",
                    ["SAM", "MAM", "Medical complications"],
                    index=["SAM", "MAM",
                           "Medical complications"].index(
                        _diag_default)
                    if _diag_default in ("SAM", "MAM") else 0)
            _b1, _b2, _b3, _b4 = st.columns(4)
            with _b1:
                _adm_weight = st.number_input(
                    "Admission Weight (kg) *", min_value=0.0,
                    step=0.05, format="%.2f",
                    value=float(_clin_num(
                        _defaults.get("weight")) or 0))
            with _b2:
                _adm_height = st.number_input(
                    "Admission Height (cm)", min_value=0.0,
                    step=0.1, format="%.1f",
                    value=float(_clin_num(
                        _defaults.get("height")) or 0))
            with _b3:
                _adm_muac = st.number_input(
                    "Admission MUAC (cm)", min_value=0.0,
                    step=0.1, format="%.1f",
                    value=float(_clin_num(
                        _defaults.get("muac")) or 0))
            with _b4:
                _adm_hb = st.number_input(
                    "Admission HB (g/dL)", min_value=0.0,
                    step=0.1, format="%.1f")
            _n1, _n2 = st.columns(2)
            with _n1:
                _medical = st.text_input(
                    "Medical Complications (detail)")
            with _n2:
                _remarks = st.text_input("Remarks")
            _submitted = st.form_submit_button(
                "🏥 Admit to CMTC", type="primary")
        if _submitted:
            if not _cmtc_can(current_user, "admission"):
                st.error("🚫 Admission entry is Priyanka / "
                         "Admin only.")
            elif not _name.strip() or _adm_weight <= 0:
                st.error("🚨 Child Name and Admission "
                         "Weight are mandatory.")
            else:
                _age = _age_months(_dob, _adm_date) if _dob \
                    else None
                _suggested = classify_nutrition(
                    _age, _gender, _adm_height or None,
                    _adm_weight, _adm_muac or None)
                _adm = {
                    "admission_date": _adm_date.isoformat(),
                    "admission_obj": _adm_date,
                    "name": _name.strip(), "gender": _gender,
                    "age_months": _age if _age is not None
                    else "",
                    "contact": _contact.strip(),
                    "village": _village.strip(),
                    "institution": _defaults.get(
                        "institution", ""),
                    "referred_by": _referred_by,
                    "diagnosis": _diagnosis,
                    "adm_weight": _adm_weight,
                    "adm_height": _adm_height or "",
                    "adm_muac": _adm_muac or "",
                    "adm_hb": _adm_hb or "",
                    "medical": _medical.strip(),
                    "remarks": _remarks.strip(),
                    "current_weight": _adm_weight,
                    "status": "Admitted",
                    "team": _defaults.get("team", ""),
                    "dob": _dob.isoformat() if _dob else "",
                    "dob_obj": _dob,
                    "referral_row_id": str(
                        _selected_ref["row"])
                    if _selected_ref else "",
                }
                _state, _matched, _reason = (
                    ("matched", _selected_ref,
                     "picked from referral queue")
                    if _selected_ref else
                    _cmtc_match_referral(_adm, _ref_recs))
                if _matched is not None:
                    _adm["referral_row_id"] = str(
                        _matched.get("row", ""))
                    if not _adm["team"]:
                        _adm["team"] = _matched.get(
                            "team", "")
                _appended, _hdr = _cmtc_append_admissions(
                    [_adm], source="Module 16 admission")
                _cells = _cmtc_writeback(
                    _adm, _matched, "Module 16 admission")
                _cmtc_audit(
                    "cmtc_admission",
                    "children=1; match={}".format(_state))
                _cmtc_clear_caches()
                st.success(
                    "✅ {} admitted. Classifier suggestion: "
                    "{} ({}). Module 15 referral: {} ({}).".format(
                        _name.strip(), _suggested["status"],
                        _suggested["reason"], _state, _reason))
                st.rerun()

    # ================= Bulk Upload =================
    elif _cmtc_view.startswith("📥"):
        st.markdown("#### 📥 Bulk upload Priyanka's monthly "
                    "CMTC Excel")
        st.caption(
            "Upload the month's admitted-children Excel/CSV "
            "from Priyanka. Preview first — nothing is "
            "written until you confirm. New children are "
            "added to the admissions register, duplicates "
            "and invalid rows are skipped with reasons, and "
            "every new child is auto-matched to the "
            "Module 15 SAM/MAM referral register: matched "
            "children become Admitted (or Post-discharge "
            "Follow-up) in Module 15 automatically. "
            "Ambiguous matches are never guessed.")
        st.download_button(
            "⬇️ Download blank template for Priyanka",
            data=_cmtc_template_excel(),
            file_name="CMTC_Monthly_Admissions_Template.xlsx",
            mime="application/vnd.openxmlformats-"
                 "officedocument.spreadsheetml.sheet",
            key="cmtc_template_download")
        _default_status = st.selectbox(
            "Rows with no discharge date/status mean",
            ["Admitted",
             "Discharged — outcome not recorded"],
            key="cmtc_bulk_default_status",
            help="For a completed month's list where "
                 "discharge columns are blank, choose "
                 "Discharged so the ward board is not "
                 "flooded with old admissions.")
        _upload = st.file_uploader(
            "Priyanka's CMTC Excel / CSV",
            type=["xlsx", "xls", "csv"],
            key="cmtc_bulk_file")
        if _upload is not None:
            try:
                _values = _cmtc_read_upload(
                    _upload.getvalue(), _upload.name)
            except Exception as _e:
                st.error("Could not read file: {}".format(_e))
                _values = None
            if _values is not None:
                _adm_header, _adm_recs = \
                    _cmtc_load_admissions()
                _ref_header, _ref_recs = \
                    _cmtc_load_referrals()
                _preview = _cmtc_upload_preview(
                    _values, _adm_recs, _ref_recs,
                    default_status=_default_status,
                    today=_cmtc_today)
                if _preview.get("error"):
                    st.error(_preview["error"])
                else:
                    _m = st.columns(6)
                    _m[0].metric("Rows in file",
                                 _preview["total"])
                    _m[1].metric("New",
                                 len(_preview["new"]))
                    _m[2].metric(
                        "Duplicates skipped",
                        len(_preview["duplicate"]))
                    _m[3].metric(
                        "Invalid skipped",
                        len(_preview["invalid"]))
                    _m[4].metric(
                        "Matched to Module 15",
                        _preview["matched"])
                    _m[5].metric(
                        "Ambiguous / unmatched",
                        "{} / {}".format(
                            _preview["ambiguous"],
                            _preview["unmatched"]))
                    st.caption(
                        "Period {} to {}. Matched children "
                        "will update Module 15 automatically "
                        "on confirm.".format(
                            _preview["period_start"] or "—",
                            _preview["period_end"] or "—"))
                    if _preview["new"]:
                        st.dataframe(pd.DataFrame([{
                            "Child": a["name"],
                            "Admitted": a["admission_date"],
                            "Diagnosis": a["diagnosis"],
                            "Status": a["status"],
                            "Discharged":
                                a["discharge_date"] or "—",
                            "Module 15 match":
                                a["match_state"],
                            "Match basis": a["match_reason"],
                            "Warnings": "; ".join(
                                a["warnings"]),
                        } for a in _preview["new"][:200]]),
                            hide_index=True,
                            use_container_width=True)
                    for _label, _bucket in (
                            ("Duplicates", "duplicate"),
                            ("Invalid", "invalid")):
                        if _preview[_bucket]:
                            with st.expander(
                                    "{} skipped ({})".format(
                                        _label,
                                        len(_preview[
                                            _bucket]))):
                                st.dataframe(pd.DataFrame([{
                                    "File row":
                                        a["file_row"],
                                    "Child": a["name"],
                                    "Admitted":
                                        a["admission_date"],
                                    "Reason": a.get(
                                        "reason", ""),
                                } for a in _preview[
                                    _bucket][:200]]),
                                    hide_index=True,
                                    use_container_width=True)
                    _confirm = st.checkbox(
                        "Confirm bulk upload: add {} new "
                        "children, update {} matched "
                        "Module 15 referral rows".format(
                            len(_preview["new"]),
                            _preview["matched"]),
                        key="cmtc_bulk_confirm")
                    if st.button(
                            "📥 Confirm bulk upload",
                            type="primary",
                            disabled=not (
                                _confirm
                                and _preview["new"]),
                            key="cmtc_bulk_run"):
                        if not _cmtc_can(
                                current_user, "bulk_upload"):
                            st.error("🚫 Bulk upload is "
                                     "Priyanka / Admin only.")
                        else:
                            _batch = "CMTC-{}".format(
                                _uuid.uuid4().hex[:8]
                                .upper())
                            _appended, _hdr = \
                                _cmtc_append_admissions(
                                    _preview["new"],
                                    source="Bulk upload "
                                    + _batch)
                            _writebacks = 0
                            for _adm in _preview["new"]:
                                if _adm.get(
                                        "referral_rec") \
                                        is not None:
                                    _writebacks += bool(
                                        _cmtc_writeback(
                                            _adm,
                                            _adm[
                                                "referral_rec"],
                                            "bulk upload"))
                            try:
                                _ws = get_spreadsheet() \
                                    .worksheet(
                                        CMTC_IMPORT_TAB)
                                sheet_write_with_retry(
                                    lambda: _ws.append_row([
                                        _batch,
                                        _cmtc_today
                                        .isoformat(),
                                        current_user.get(
                                            "username", ""),
                                        _upload.name,
                                        _preview["total"],
                                        len(_preview["new"]),
                                        len(_preview[
                                            "duplicate"]),
                                        len(_preview[
                                            "invalid"]),
                                        _preview["matched"],
                                        _preview[
                                            "period_start"],
                                        _preview[
                                            "period_end"]],
                                        value_input_option="RAW"),
                                    "CMTC import log")
                            except Exception:
                                st.info(
                                    "ℹ️ Upload saved; "
                                    "import-log tab not set "
                                    "up yet (Admin setup).")
                            _cmtc_audit(
                                "cmtc_bulk_upload",
                                "new={}; duplicate={}; "
                                "invalid={}; matched={}; "
                                "ambiguous={}".format(
                                    len(_preview["new"]),
                                    len(_preview[
                                        "duplicate"]),
                                    len(_preview[
                                        "invalid"]),
                                    _preview["matched"],
                                    _preview["ambiguous"]))
                            _cmtc_clear_caches()
                            st.success(
                                "✅ Bulk upload done: {} "
                                "children added, {} "
                                "Module 15 referral rows "
                                "updated automatically. "
                                "{} ambiguous and {} "
                                "unmatched need manual "
                                "checking in Module 15.".format(
                                    _appended, _writebacks,
                                    _preview["ambiguous"],
                                    _preview["unmatched"]))
                            st.rerun()

    # ================= Discharge & Follow-up =================
    elif _cmtc_view.startswith("🏠"):
        _cmtc_header, _cmtc_recs = _cmtc_load_admissions()
        _ward = _cmtc_ward(_cmtc_recs)
        if _ward:
            _labels = {
                "{} — Day {} — {} — adm {} kg".format(
                    r["name"],
                    r["days"] if r["days"] is not None else "?",
                    r["diagnosis"], r["adm_weight"]): r
                for r in _ward}
            _pick = st.selectbox("Child to discharge",
                                 list(_labels),
                                 key="cmtc_dis_pick")
            _rec = _labels[_pick]
            _d1, _d2, _d3, _d4 = st.columns(4)
            with _d1:
                _dis_date = st.date_input(
                    "Discharge Date *", value=_cmtc_today,
                    key="cmtc_dis_date")
            with _d2:
                _outcome_options = [
                    o for o in CMTC_OUTCOMES
                    if o != "Death" or _cmtc_can(
                        current_user, "death")]
                _outcome = st.selectbox(
                    "Outcome", _outcome_options,
                    key="cmtc_dis_outcome")
            with _d3:
                _dis_weight = st.number_input(
                    "Discharge Weight (kg)", min_value=0.0,
                    step=0.05, format="%.2f",
                    value=float(_clin_num(
                        _rec["current_weight"]) or 0),
                    key="cmtc_dis_weight")
            with _d4:
                _dis_muac = st.number_input(
                    "Discharge MUAC (cm)", min_value=0.0,
                    step=0.1, format="%.1f",
                    key="cmtc_dis_muac")
            _dis_remarks = st.text_input(
                "Discharge remarks", key="cmtc_dis_remarks")
            st.caption(
                "On save, the matched Module 15 referral "
                "becomes Post-discharge Follow-up due in "
                "7 days for the team ANM (then 14/21/28 "
                "days, monthly x2). Death outcome is "
                "Admin only.")
            if st.button("🏠 Save discharge", type="primary",
                         key="cmtc_dis_save"):
                if not _cmtc_can(current_user, "discharge"):
                    st.error("🚫 Discharge entry is Priyanka "
                             "/ Admin only.")
                elif _outcome == "Death" and not _cmtc_can(
                        current_user, "death"):
                    st.error("🚫 Death outcome is Admin only.")
                elif _rec.get("admission_obj") and \
                        _dis_date < _rec["admission_obj"]:
                    st.error("Discharge date is before "
                             "admission date.")
                else:
                    _old_remarks = _rec.get("remarks", "")
                    _note = "[{} {}] {}".format(
                        _dis_date.isoformat(), _outcome,
                        _dis_remarks.strip()).strip()
                    _merged = ((_old_remarks + " | " + _note)
                               .strip(" |")
                               if _old_remarks else _note)
                    _cells, _skipped = _clin_write_cells(
                        CMTC_ADM_TAB, _cmtc_header,
                        [(_rec["row"], {
                            "Status": _outcome,
                            "Outcome": _outcome,
                            "Discharge Date":
                                _dis_date.isoformat(),
                            "Discharge Weight":
                                _dis_weight or "",
                            "Discharge MUAC":
                                _dis_muac or "",
                            "Current Weight":
                                _dis_weight
                                or _rec["current_weight"],
                            "Remarks": _merged[:900],
                            "Updated At":
                                _cmtc_today.isoformat()})])
                    _adm = dict(
                        _rec, status=_outcome,
                        outcome=_outcome,
                        discharge_date=_dis_date.isoformat(),
                        discharge_obj=_dis_date)
                    _ref_header, _ref_recs = \
                        _cmtc_load_referrals()
                    _state, _matched, _reason = \
                        _cmtc_match_referral(_adm, _ref_recs)
                    _cells2 = _cmtc_writeback(
                        _adm, _matched, "Module 16 discharge")
                    _cmtc_audit(
                        "cmtc_discharge",
                        "children=1; outcome={}; match={}"
                        .format(_outcome, _state))
                    _cmtc_clear_caches()
                    st.success(
                        "✅ Discharge saved. Module 15 "
                        "referral: {} ({}).".format(
                            _state, _reason))
                    st.rerun()
        else:
            st.success("🎉 Ward is empty — nobody to "
                       "discharge.")
        if _cmtc_is_admin:
            with st.expander("🧹 Admin bulk-close old "
                             "admissions"):
                st.caption(
                    "Closes stale Admitted + blank-status "
                    "legacy rows before the cutoff as "
                    "Discharged — outcome not recorded. "
                    "Recovery is NOT invented and discharge "
                    "date stays blank. Matched Module 15 "
                    "referrals are marked Discharged with "
                    "their admission date.")
                _cutoff = st.date_input(
                    "Admitted before (cutoff)",
                    value=datetime.date(2026, 12, 1),
                    key="cmtc_bulk_close_cutoff")
                _preview = _cmtc_bulk_close_preview(
                    _cmtc_recs, _cutoff)
                st.write(
                    "**{} admissions will close.** Held: "
                    "{} recent, {} already closed, {} "
                    "undated.".format(
                        len(_preview["close"]),
                        _preview["held"]["recent"],
                        _preview["held"]["already_closed"],
                        _preview["held"]["undated"]))
                _confirm = st.checkbox(
                    "Confirm bulk-close {} admissions "
                    "before {}".format(
                        len(_preview["close"]),
                        _cutoff.isoformat()),
                    key="cmtc_bulk_close_confirm")
                if st.button(
                        "Bulk-close old admissions",
                        disabled=not (
                            _confirm and _preview["close"]),
                        key="cmtc_bulk_close_run"):
                    if not _cmtc_can(current_user,
                                     "bulk_close"):
                        st.error("🚫 Admin only.")
                    else:
                        _updates = [(
                            r["row"], {
                                "Status": "Discharged — "
                                "outcome not recorded",
                                "Outcome": "Discharged — "
                                "outcome not recorded",
                                "Updated At":
                                    _cmtc_today.isoformat()})
                            for r in _preview["close"]]
                        _cells, _skipped = _clin_write_cells(
                            CMTC_ADM_TAB, _cmtc_header,
                            _updates)
                        _ref_header, _ref_recs = \
                            _cmtc_load_referrals()
                        _matched_n = 0
                        for _rec in _preview["close"]:
                            _adm = dict(
                                _rec,
                                status="Discharged — "
                                "outcome not recorded",
                                outcome="Discharged — "
                                "outcome not recorded",
                                discharge_obj=None,
                                discharge_date="")
                            _state, _matched, _reason = \
                                _cmtc_match_referral(
                                    _adm, _ref_recs)
                            if _matched is not None:
                                # Old stale admission: mark
                                # referral Discharged (no
                                # follow-up due invented).
                                _wb = _cmtc_referral_writeback(
                                    _adm, _matched,
                                    "bulk-close old admission")
                                _wb["Current Status"] = \
                                    "Discharged"
                                _wb["Due Date"] = ""
                                _clin_write_cells(
                                    CLIN_CMTC_TAB,
                                    _ref_header,
                                    [(_matched["row"], _wb)])
                                _matched_n += 1
                        _cmtc_audit(
                            "cmtc_bulk_close",
                            "closed={}; matched={}".format(
                                len(_preview["close"]),
                                _matched_n))
                        _cmtc_clear_caches()
                        st.success(
                            "✅ {} old admissions closed; "
                            "{} matched Module 15 "
                            "referrals updated.".format(
                                len(_preview["close"]),
                                _matched_n))
                        st.rerun()

    # ================= Reports =================
    elif _cmtc_view.startswith("📊"):
        st.markdown("#### 📊 Monthly CMTC report "
                    "(aggregate only)")
        st.caption(
            "Admissions, exits by outcome, recovery rate "
            "(recovered / exits with recorded outcome, LAMA "
            "separate), median stay and weight gain, and "
            "referral-to-admission conversion (matched "
            "admissions / SAM+MAM referrals). Legacy "
            "blank-status rows are never counted as exits. "
            "No child names or contacts in downloads.")
        if st.button("Generate monthly report",
                     type="primary", key="cmtc_report_run"):
            _adm_header, _adm_recs = _cmtc_load_admissions()
            _ref_header, _ref_recs = _cmtc_load_referrals()
            if _cmtc_preset == "MO":
                _adm_recs = [r for r in _adm_recs
                             if r.get("team") in _cmtc_teams]
                _ref_recs = [r for r in _ref_recs
                             if r.get("team") in _cmtc_teams]
            _rows = _cmtc_monthly_report(
                _adm_recs, _ref_recs, months=12,
                today=_cmtc_today)
            st.session_state["cmtc_report_rows"] = _rows
            _cmtc_audit("cmtc_report_generated",
                        "months={}".format(len(_rows)))
        _rows = st.session_state.get("cmtc_report_rows")
        if _rows:
            st.dataframe(pd.DataFrame([{
                "Month": r["month"],
                "Admissions": r["admissions"],
                "SAM": r["sam"], "MAM": r["mam"],
                "Exits": r["exits"],
                "Recovered": r["recovered"],
                "LAMA": r["lama"],
                "Recovery %": r["recovery_rate"],
                "Median stay": r["median_stay_days"],
                "Median gain": r["median_gain"],
                "Referrals": r["referrals"],
                "Matched adm": r["matched_admissions"],
                "Conversion %": r["conversion"],
            } for r in _rows]), hide_index=True,
                use_container_width=True)
            _dl1, _dl2 = st.columns(2)
            with _dl1:
                st.download_button(
                    "⬇️ Excel report",
                    data=_cmtc_report_excel(
                        _rows, "CMTC Monthly Report",
                        _cmtc_today),
                    file_name="CMTC_Monthly_Report.xlsx",
                    mime="application/vnd.openxmlformats-"
                         "officedocument.spreadsheetml.sheet",
                    key="cmtc_report_excel")
            with _dl2:
                try:
                    st.download_button(
                        "⬇️ PDF report",
                        data=_cmtc_report_pdf(
                            _rows, "CMTC Monthly Report",
                            _cmtc_today),
                        file_name="CMTC_Monthly_Report.pdf",
                        mime="application/pdf",
                        key="cmtc_report_pdf")
                except Exception as _e:
                    st.info("PDF unavailable: {}".format(_e))


# ==========================================
# MODULE 14: TECHO AUTOMATION CONTROL CENTRE (Super Admin only)
# Backlog / queue builder / completion sync / manual worklist.
# Entry itself runs on the PC (techo.bat); this module closes
# the bookkeeping loop. Shared daily-logs cache, no TTL; Done
# writes by Sheet row identity, audited counts only.
# ==========================================
elif menu == TECHO_MENU:
    import gspread as _gspread

    st.header("💻 TECHO Automation Control Centre")
    if not _techo_can(current_user, "view"):
        st.error("🚫 TECHO Automation Control Centre is Super "
                 "Admin only.")
        st.stop()
    st.caption("Automation runs on your PC (techo.bat). This "
               "module shows the real TECHO backlog, builds queue "
               "CSVs, syncs completion back, and lists children "
               "who still need manual entry.")

    _techo_aw, _techo_sch, _techo_combined = get_daily_logs()
    _techo_team_by_inst = _techo_team_map(df_facility_mapping)
    _techo_records_all = (
        _techo_records(_techo_aw, "Anganwadi", _techo_team_by_inst)
        + _techo_records(_techo_sch, "School",
                         _techo_team_by_inst))
    _techo_status_cols = {}
    for _sheet_name, _frame, _cat in (
            ("daily_screenings_aw", _techo_aw, "Anganwadi"),
            ("daily_screenings_schools", _techo_sch, "School")):
        _idx = _techo_col_map(list(_frame.columns), _cat)[
            "techo_status"]
        if _idx >= 0:
            _techo_status_cols[_sheet_name] = _idx + 1

    def _techo_audit(event, count=None, route="",
                     institution=""):
        try:
            _parts = []
            if route:
                _parts.append("route=" + route)
            if institution:
                _parts.append("institution="
                              + str(institution)[:80])
            if count is not None:
                _parts.append("count={}".format(int(count)))
            _auth_audit(event, module=TECHO_MENU,
                        details="; ".join(_parts)[:300])
            _auth_flush_audit()
        except Exception:
            pass

    def _techo_mark_done(selected, route, institution="",
                         value="Done"):
        """Write TECHO_Status by row identity + audit."""
        if not _techo_can(current_user, "mark_done"):
            st.error("🚫 Super Admin only.")
            return False
        _cells = _techo_done_cells(selected, _techo_status_cols,
                                   value=value)
        if not _cells:
            st.warning("Nothing selected to mark Done.")
            return False
        _by_sheet = {}
        for _sheet_name, _row, _col, _val in _cells:
            _by_sheet.setdefault(_sheet_name, []).append(
                _gspread.Cell(row=_row, col=_col, value=_val))
        with st.spinner("Updating TECHO status in Google "
                        "Sheet..."):
            for _sheet_name, _sheet_cells in _by_sheet.items():
                _ws = spreadsheet.worksheet(_sheet_name)
                # Chunked: bulk close can be thousands of cells;
                # one giant update risks timeout/resource limits.
                for _start in range(0, len(_sheet_cells), 500):
                    _chunk = _sheet_cells[_start:_start + 500]
                    sheet_write_with_retry(
                        lambda ws=_ws, cells=_chunk:
                        ws.update_cells(cells),
                        "TECHO status update")
        _techo_audit("techo_status_" + value.lower(),
                     count=len(_cells),
                     route=route, institution=institution)
        get_daily_logs.clear()
        st.toast("✅ {} children marked {} in TECHO.".format(
            len(_cells), value), icon="🎉")
        time.sleep(0.5)
        st.rerun()
        return True

    def _techo_display_rows(rows, include_contact=False):
        _out = []
        for _r in rows:
            _row = {
                "Date": _r["date_obj"].strftime("%d-%m-%Y")
                        if _r.get("date_obj") else _r["date"],
                "Institution": _r["institution"],
                "Team": _r["team"] or "Unassigned",
                "Child": _r["name"],
                "Class": _r["class"],
                "DOB": _r["dob_obj"].strftime("%d-%m-%Y")
                       if _r.get("dob_obj") else _r["dob"],
                "Gender": _r["gender"],
                "Height": _r["height"], "Weight": _r["weight"],
                "MUAC": _r["muac"], "Hb": _r["hb"],
                "Condition": "; ".join(_r["conditions"])
                             or "None",
                "Source": _r["source"],
                "Group": _r["group"],
            }
            if _r.get("manual_reason"):
                _row["Manual reason"] = _r["manual_reason"]
            if include_contact:
                _row["Contact"] = _r["contact"]
            _out.append(_row)
        return _out

    _techo_view = st.radio(
        "View:", ["📊 Backlog", "🧾 Queue Builder",
                  "🔄 Completion Sync", "✍️ Manual Worklist"],
        horizontal=True, key="techo_view")
    st.write("---")

    if _techo_view == "📊 Backlog":
        _backlog = _techo_backlog(_techo_records_all)
        _c1, _c2, _c3, _c4 = st.columns(4)
        _c1.metric("TECHO Pending", _backlog["pending"])
        _c2.metric("School pending", _backlog["pending_school"])
        _c3.metric("Anganwadi pending", _backlog["pending_aw"])
        _c4.metric("TECHO Done", _backlog["done"])
        st.caption(
            "Absent/Previous rows excluded (no TECHO entry owed): "
            "{}. Pending = covered screening still owing TECHO "
            "entry.".format(
                _backlog["excluded_absent_previous"]))
        _left, _right = st.columns(2)
        with _left:
            st.subheader("Ageing")
            st.dataframe(pd.DataFrame(
                [{"Bucket": k, "Pending": v}
                 for k, v in _backlog["ageing"].items()]),
                hide_index=True, use_container_width=True)
            st.subheader("By team")
            st.dataframe(pd.DataFrame(
                [{"Team": k, "Pending": v}
                 for k, v in _backlog["by_team"].items()]),
                hide_index=True, use_container_width=True)
            st.subheader("By condition group")
            st.dataframe(pd.DataFrame(
                [{"Group": k, "Pending": v}
                 for k, v in _backlog["by_group"].items()]),
                hide_index=True, use_container_width=True)
        with _right:
            st.subheader("By screening month")
            st.dataframe(pd.DataFrame(
                [{"Month": k, "Pending": v}
                 for k, v in sorted(
                     _backlog["by_month"].items())]),
                hide_index=True, use_container_width=True)
            st.subheader("By entry source")
            st.dataframe(pd.DataFrame(
                [{"Source": k, "Pending": v}
                 for k, v in _backlog["by_source"].items()]),
                hide_index=True, use_container_width=True)
        st.subheader("Institutions with pending TECHO entry "
                     "(highest first)")
        st.dataframe(pd.DataFrame(
            [{"Institution": k, "Pending": v}
             for k, v in list(
                 _backlog["by_institution"].items())[:100]]),
            hide_index=True, use_container_width=True)

    elif _techo_view == "🧾 Queue Builder":
        st.info("Queue CSV in exact techo-automation format. "
                "School: download, drop into queues\\ on the PC, "
                "run techo.bat school pilot/batch. Anganwadi: "
                "download centre queue, put it with the TECHO "
                "children-list Excel in inbox\\, build matched "
                "queue in techo.bat - matched children get real "
                "screened values, rest fallback increment.")
        _q_category = st.radio(
            "Category:", ["School", "Anganwadi"],
            horizontal=True, key="techo_queue_category")
        _pending_schools = sorted({
            r["institution"] for r in _techo_records_all
            if r["category"] == _q_category
            and _techo_is_pending(r) and r["institution"]})
        if not _pending_schools:
            st.success("🎉 No {} TECHO entry pending.".format(
                _q_category.lower()))
        else:
            _q_inst = st.selectbox(
                "{}:".format(_q_category), _pending_schools,
                key="techo_queue_inst")
            _q_mode = st.radio(
                "Screening dates:",
                ["All pending dates", "Single date",
                 "Date range"],
                horizontal=True, key="techo_queue_mode")
            _q_start = _q_end = None
            if _q_mode == "Single date":
                _q_day = st.date_input(
                    "Screening date:", key="techo_queue_day")
                _q_start = _q_end = _q_day
            elif _q_mode == "Date range":
                _qc1, _qc2 = st.columns(2)
                _q_start = _qc1.date_input(
                    "From:", key="techo_queue_from")
                _q_end = _qc2.date_input(
                    "To:", key="techo_queue_to")
            _q_rows = _techo_queue_rows(
                _techo_records_all, _q_inst, _q_start, _q_end,
                category=_q_category)
            _q_counts = {"normal": 0, "easy": 0, "manual": 0}
            for _r in _q_rows:
                _conds = [c for c in _r["conditions"].split("; ")
                          if c]
                _q_counts[_techo_condition_group(_conds)] += 1
            st.write(
                "**{} children queued** - normal {}, "
                "anemia/refractive {}, manual {}.".format(
                    len(_q_rows), _q_counts["normal"],
                    _q_counts["easy"], _q_counts["manual"]))
            if _q_rows:
                _q_preview = pd.DataFrame(_q_rows).drop(
                    columns=["contact_number"], errors="ignore")
                st.dataframe(_q_preview, hide_index=True,
                             use_container_width=True)
                _q_slug = "_".join(
                    _techo_norm(_q_inst).split()) or "school"
                _q_day_label = (
                    _q_start.isoformat()
                    if _q_start and _q_start == _q_end
                    else "pending")
                _q_all_csv = pd.DataFrame(
                    _q_rows, columns=TECHO_QUEUE_FIELDS).to_csv(
                    index=False).encode("utf-8")
                st.download_button(
                    "⬇️ Download queue (all)",
                    data=_q_all_csv,
                    file_name="queue_{}_{}_all.csv".format(
                        _q_slug, _q_day_label),
                    mime="text/csv",
                    on_click=_techo_audit,
                    args=("techo_queue_downloaded", len(_q_rows),
                          "queue_all", _q_inst))
                _q_classes = sorted({
                    r["class_section"] for r in _q_rows}) \
                    if _q_category == "School" else []
                for _cls in _q_classes:
                    _cls_rows = [r for r in _q_rows
                                 if r["class_section"] == _cls]
                    _cls_slug = "".join(
                        ch for ch in _techo_norm(_cls)
                        if ch.isalnum()) or "na"
                    st.download_button(
                        "⬇️ Class {} queue ({})".format(
                            _cls or "-", len(_cls_rows)),
                        data=pd.DataFrame(
                            _cls_rows,
                            columns=TECHO_QUEUE_FIELDS).to_csv(
                            index=False).encode("utf-8"),
                        file_name="queue_{}_{}_class{}.csv".format(
                            _q_slug, _q_day_label, _cls_slug),
                        mime="text/csv",
                        key="techo_queue_dl_{}".format(_cls_slug),
                        on_click=_techo_audit,
                        args=("techo_queue_downloaded",
                              len(_cls_rows), "queue_class",
                              _q_inst))

    elif _techo_view == "🔄 Completion Sync":
        _sync_route = st.radio(
            "Route:",
            ["Bulk close old backlog (before cutoff)",
             "Automation log / done-list upload",
             "TECHO export reconciliation (phonetic)",
             "Manual mark Done",
             "Reopen Done -> Pending (undo bulk close)"],
            horizontal=True, key="techo_sync_route")

        if _sync_route == "Bulk close old backlog (before cutoff)":
            st.warning(
                "Use this once to clear the old bookkeeping "
                "backlog: children already entered in TECHO but "
                "still showing Pending here because nobody marked "
                "them Done. Only screening dates BEFORE the "
                "cutoff close; recent pending stays pending.")
            _bc1, _bc2, _bc3 = st.columns(3)
            _bc_cutoff = _bc1.date_input(
                "Close Pending screened before:",
                value=datetime.date.today()
                - datetime.timedelta(days=14),
                key="techo_bulk_cutoff",
                help="Default keeps the last 15 days (including "
                     "today) pending.")
            _bc_category = _bc2.selectbox(
                "Category:", ["All", "School", "Anganwadi"],
                key="techo_bulk_category")
            _bc_team = _bc3.selectbox(
                "Team:", ["All", "1240315", "1240309",
                          "Unassigned"],
                key="techo_bulk_team")
            _bc_manual = st.checkbox(
                "Include manual-worklist children (other "
                "conditions / Anganwadi conditions / age <6 "
                "months) in the bulk close",
                value=True, key="techo_bulk_manual",
                help="Untick to keep manual-entry children "
                     "pending even if old.")
            _bc = _techo_bulk_close_preview(
                _techo_records_all, _bc_cutoff,
                category=_bc_category, team=_bc_team,
                include_manual=_bc_manual)
            _bm1, _bm2, _bm3, _bm4 = st.columns(4)
            _bm1.metric("Will close (Done)",
                        _bc["selected_count"])
            _bm2.metric("Pending remaining",
                        _bc["remaining_count"])
            _bm3.metric("Recent kept pending",
                        _bc["held_reasons"]["recent"])
            _bm4.metric("Manual in close",
                        _bc["manual_in_selected"])
            st.caption(
                "Preview only - nothing written yet. Held "
                "pending: recent {}, undated {}, manual {}, "
                "out of scope {}. Undated rows are never "
                "bulk-closed.".format(
                    _bc["held_reasons"]["recent"],
                    _bc["held_reasons"]["undated"],
                    _bc["held_reasons"]["manual"],
                    _bc["held_reasons"]["out_of_scope"]))
            if _bc["selected_count"]:
                _bl, _br = st.columns(2)
                with _bl:
                    st.subheader("Closing by month")
                    st.dataframe(pd.DataFrame(
                        [{"Month": k, "Closing": v}
                         for k, v in _bc["by_month"].items()]),
                        hide_index=True,
                        use_container_width=True)
                    st.subheader("Closing by category / team")
                    st.dataframe(pd.DataFrame(
                        [{"Category": k, "Closing": v}
                         for k, v in
                         _bc["by_category"].items()]),
                        hide_index=True,
                        use_container_width=True)
                    st.dataframe(pd.DataFrame(
                        [{"Team": k, "Closing": v}
                         for k, v in _bc["by_team"].items()]),
                        hide_index=True,
                        use_container_width=True)
                with _br:
                    st.subheader("Closing by group / source")
                    st.dataframe(pd.DataFrame(
                        [{"Group": k, "Closing": v}
                         for k, v in _bc["by_group"].items()]),
                        hide_index=True,
                        use_container_width=True)
                    st.dataframe(pd.DataFrame(
                        [{"Source": k, "Closing": v}
                         for k, v in _bc["by_source"].items()]),
                        hide_index=True,
                        use_container_width=True)
                st.subheader(
                    "Institutions closing (highest first)")
                st.dataframe(pd.DataFrame(
                    [{"Institution": k, "Closing": v}
                     for k, v in list(
                         _bc["by_institution"].items())[:100]]),
                    hide_index=True, use_container_width=True)
                _bc_confirm = st.checkbox(
                    "I confirm TECHO entry for these {} "
                    "children (screened before {}) is already "
                    "completed, and only recent / held pending "
                    "should remain.".format(
                        _bc["selected_count"],
                        _bc_cutoff.strftime("%d-%m-%Y")),
                    key="techo_bulk_confirm")
                if st.button(
                        "🚀 Bulk close {} as Done".format(
                            _bc["selected_count"]),
                        type="primary",
                        disabled=not _bc_confirm,
                        key="techo_bulk_close_btn"):
                    _techo_mark_done(
                        _bc["selected"],
                        route="bulk_close_before_{}".format(
                            _bc_cutoff.isoformat()))
            else:
                st.success(
                    "Nothing to bulk-close before this cutoff "
                    "in the selected scope.")

        elif _sync_route == "Automation log / done-list upload":
            st.info("Upload the automation run log or a done-list "
                    "CSV/Excel (screening_id, or child name + DOB "
                    "+ institution). Preview first, then confirm. "
                    "Ambiguous matches are never guessed.")
            _done_file = st.file_uploader(
                "📥 Upload log / done-list",
                type=["csv", "xlsx", "xls"],
                key="techo_done_upload")
            if _done_file is not None:
                try:
                    _done_df = (pd.read_csv(_done_file, dtype=str)
                                if _done_file.name.lower()
                                .endswith(".csv")
                                else pd.read_excel(
                                    _done_file, dtype=str))
                    _done_df = _done_df.fillna("")
                    _match = _techo_match_done(
                        _techo_records_all,
                        _done_df.to_dict("records"))
                    st.write(
                        "**Matched {}** pending children. "
                        "Unmatched {}, ambiguous {}, "
                        "ignored not-done {}.".format(
                            len(_match["matched"]),
                            _match["unmatched"],
                            _match["ambiguous"],
                            _match["ignored_not_done"]))
                    if _match["matched"]:
                        st.dataframe(pd.DataFrame(
                            _techo_display_rows(
                                _match["matched"])),
                            hide_index=True,
                            use_container_width=True)
                        _confirm = st.checkbox(
                            "I confirm these children are entered "
                            "in TECHO",
                            key="techo_done_confirm")
                        if st.button(
                                "🚀 Mark {} as Done".format(
                                    len(_match["matched"])),
                                type="primary",
                                disabled=not _confirm):
                            _techo_mark_done(
                                _match["matched"],
                                route="log_upload")
                except Exception as _e:
                    st.error("❌ Could not read upload: {}".format(
                        _e))

        elif _sync_route == \
                "TECHO export reconciliation (phonetic)":
            _rec_cat = st.radio(
                "Queue:", ["🏫 School", "👶 Anganwadi"],
                horizontal=True, key="techo_rec_cat")
            _rec_category = ("School" if "School" in _rec_cat
                             else "Anganwadi")
            _rec_insts = sorted({
                r["institution"] for r in _techo_records_all
                if r["category"] == _rec_category
                and _techo_is_pending(r) and r["institution"]})
            if not _rec_insts:
                st.success("🎉 Nothing pending in this queue.")
            else:
                _rec_inst = st.selectbox(
                    "Institution:", _rec_insts,
                    key="techo_rec_inst")
                _rec_pending = [
                    r for r in _techo_records_all
                    if r["category"] == _rec_category
                    and _techo_norm(r["institution"])
                    == _techo_norm(_rec_inst)
                    and _techo_is_pending(r)]
                st.info("Upload the TECHO export for **{}** "
                        "({} pending). Matches need same DOB + "
                        "phonetic name score above 60%.".format(
                            _rec_inst, len(_rec_pending)))
                _rec_file = st.file_uploader(
                    "📥 Upload TECHO Export (Excel/CSV)",
                    type=["csv", "xlsx", "xls"],
                    key="techo_rec_upload")
                if _rec_file is not None:
                    try:
                        _rec_df = (
                            pd.read_csv(_rec_file, dtype=str)
                            if _rec_file.name.lower()
                            .endswith(".csv")
                            else pd.read_excel(_rec_file,
                                               dtype=str))
                        _rec_df = _rec_df.fillna("")
                        _rec_cols = {str(c).strip().lower()
                                     for c in _rec_df.columns}
                        if "member name" not in _rec_cols or \
                                "date of birth" not in _rec_cols:
                            st.error(
                                "❌ Export needs 'Member Name' "
                                "and 'Date Of Birth' columns.")
                        else:
                            _rec = _techo_reconcile(
                                _rec_pending,
                                _rec_df.to_dict("records"))
                            _rt1, _rt2, _rt3 = st.tabs([
                                "✅ Matches ({})".format(
                                    len(_rec["matched"])),
                                "⚠️ Missing in TECHO ({})".format(
                                    len(_rec["missing"])),
                                "🛑 Extra in TECHO ({})".format(
                                    len(_rec["extra"]))])
                            with _rt1:
                                if _rec["matched"]:
                                    _match_rows = []
                                    for _m in _rec["matched"]:
                                        _r = _m["record"]
                                        _match_rows.append({
                                            "✅ Select": True,
                                            "Match": "{}%".format(
                                                int(_m["score"]
                                                    * 100)),
                                            "TECHO Name":
                                                _m["techo_name"],
                                            "Child": _r["name"],
                                            "Class": _r["class"],
                                            "Date": _r["date"],
                                            "_row": _r["row"],
                                            "_sheet": _r["sheet"],
                                        })
                                    _match_df = pd.DataFrame(
                                        _match_rows)
                                    _edited = st.data_editor(
                                        _match_df,
                                        hide_index=True,
                                        use_container_width=True,
                                        disabled=[
                                            c for c in
                                            _match_df.columns
                                            if c != "✅ Select"],
                                        column_config={
                                            "_row": None,
                                            "_sheet": None})
                                    _selected_keys = {
                                        (r["_sheet"], int(r["_row"]))
                                        for _, r in
                                        _edited[_edited["✅ Select"]
                                                == True].iterrows()}
                                    _selected = [
                                        _m["record"]
                                        for _m in _rec["matched"]
                                        if (_m["record"]["sheet"],
                                            _m["record"]["row"])
                                        in _selected_keys]
                                    if st.button(
                                            "🚀 Mark selected ({}) "
                                            "as Done".format(
                                                len(_selected)),
                                            type="primary"):
                                        _techo_mark_done(
                                            _selected,
                                            route="phonetic",
                                            institution=_rec_inst)
                                else:
                                    st.info("No matches found.")
                            with _rt2:
                                if _rec["missing"]:
                                    st.dataframe(pd.DataFrame(
                                        _techo_display_rows(
                                            _rec["missing"])),
                                        hide_index=True,
                                        use_container_width=True)
                            with _rt3:
                                if _rec["extra"]:
                                    st.dataframe(pd.DataFrame([{
                                        "TECHO Name": t["name"],
                                        "DOB": t["dob_obj"]
                                        .strftime("%d-%m-%Y")
                                        if t["dob_obj"] else "",
                                    } for t in _rec["extra"]]),
                                        hide_index=True,
                                        use_container_width=True)
                    except Exception as _e:
                        st.error("❌ Could not read upload: {}"
                                 .format(_e))

        elif _sync_route == \
                "Reopen Done -> Pending (undo bulk close)":
            st.warning(
                "Use when children were marked Done in this app "
                "(e.g. bulk close) but TECHO entry is actually "
                "still remaining. Reopening puts them back in "
                "Queue Builder. It does not change TECHO.")
            _ro_cat = st.radio(
                "Category:", ["School", "Anganwadi"],
                horizontal=True, key="techo_reopen_cat")
            _ro_insts = sorted({
                r["institution"] for r in _techo_records_all
                if r["category"] == _ro_cat
                and _techo_is_done(r) and r["institution"]})
            if not _ro_insts:
                st.success("No Done {} institutions.".format(
                    _ro_cat.lower()))
            else:
                _ro_inst = st.selectbox(
                    "Institution:", _ro_insts,
                    key="techo_reopen_inst")
                _ro_rows = [
                    r for r in _techo_records_all
                    if r["category"] == _ro_cat
                    and r["institution"] == _ro_inst
                    and _techo_is_done(r)]
                st.write("**{} Done children** will reopen to "
                         "Pending.".format(len(_ro_rows)))
                if _ro_rows:
                    st.dataframe(pd.DataFrame(
                        _techo_display_rows(_ro_rows)),
                        hide_index=True,
                        use_container_width=True)
                    _ro_confirm = st.checkbox(
                        "I confirm TECHO entry for these "
                        "children is still remaining",
                        key="techo_reopen_confirm")
                    if st.button(
                            "Reopen {} as Pending".format(
                                len(_ro_rows)),
                            type="primary",
                            disabled=not _ro_confirm):
                        _techo_mark_done(
                            _ro_rows, route="reopen_done",
                            institution=_ro_inst,
                            value="Pending")

        else:
            _man_cat = st.radio(
                "Queue:", ["🏫 School", "👶 Anganwadi"],
                horizontal=True, key="techo_man_cat")
            _man_category = ("School" if "School" in _man_cat
                             else "Anganwadi")
            _man_insts = sorted({
                r["institution"] for r in _techo_records_all
                if r["category"] == _man_category
                and _techo_is_pending(r) and r["institution"]})
            if not _man_insts:
                st.success("🎉 Nothing pending in this queue.")
            else:
                _man_inst = st.selectbox(
                    "Institution:", _man_insts,
                    key="techo_man_inst")
                _man_pending = sorted([
                    r for r in _techo_records_all
                    if r["category"] == _man_category
                    and _techo_norm(r["institution"])
                    == _techo_norm(_man_inst)
                    and _techo_is_pending(r)],
                    key=lambda r: (r["class"], r["name"]))
                st.dataframe(pd.DataFrame(
                    _techo_display_rows(_man_pending)),
                    hide_index=True, use_container_width=True)
                _man_labels = {
                    "{} | Class {} | {} | row {}".format(
                        r["name"], r["class"] or "-",
                        r["date"], r["row"]): r
                    for r in _man_pending}
                _man_chosen = st.multiselect(
                    "Select children entered in TECHO:",
                    list(_man_labels.keys()),
                    key="techo_man_chosen")
                if st.button(
                        "🚀 Mark selected ({}) as Done".format(
                            len(_man_chosen)), type="primary"):
                    _techo_mark_done(
                        [_man_labels[k] for k in _man_chosen],
                        route="manual", institution=_man_inst)

    else:
        _worklist = _techo_manual_worklist(_techo_records_all)
        st.info("Children automation cannot enter: other-condition "
                "school children, Anganwadi children with a "
                "condition, age below 6 months. Enter manually "
                "in TECHO, then mark Done here.")
        st.metric("Manual entry pending", len(_worklist))
        if _worklist:
            st.dataframe(pd.DataFrame(
                _techo_display_rows(_worklist)),
                hide_index=True, use_container_width=True)
            st.download_button(
                "⬇️ Download manual worklist (with contact)",
                data=pd.DataFrame(_techo_display_rows(
                    _worklist, include_contact=True)).to_csv(
                    index=False).encode("utf-8-sig"),
                file_name="techo_manual_worklist.csv",
                mime="text/csv",
                on_click=_techo_audit,
                args=("techo_worklist_downloaded", len(_worklist),
                      "worklist", ""))
            _wl_labels = {
                "{} | {} | Class {} | {} | row {}".format(
                    r["name"], r["institution"],
                    r["class"] or "-", r["date"], r["row"]): r
                for r in _worklist}
            _wl_chosen = st.multiselect(
                "Select children manually entered in TECHO:",
                list(_wl_labels.keys()), key="techo_wl_chosen")
            if st.button(
                    "🚀 Mark selected ({}) as Done".format(
                        len(_wl_chosen)), type="primary"):
                _techo_mark_done(
                    [_wl_labels[k] for k in _wl_chosen],
                    route="manual_worklist")


# ==========================================
# MODULE 15: 🏥 CLINICAL OPERATIONS, IFA & VISIT LOG
# ==========================================
elif menu == CLIN_MENU:
    render_header("Clinical Follow-up & IFA Command Centre",
                  "SAM/MAM action queue, IFA stock & requirement, "
                  "visit report", "🏥", "#0ea5e9")
    _clin_today = datetime.date.today()
    _clin_teams = _clin_allowed_teams(current_user, selected_team)
    _clin_is_admin = current_user.get("preset") == "Super Admin"
    if not _clin_can(current_user, "view_action") \
            and not _clin_can(current_user, "ifa_view"):
        st.error("🚫 This module is not assigned to your role. "
                 "Please inform Dr Nihar.")
        st.stop()
    if not _clin_teams:
        st.error("🚫 No team is assigned to your account. "
                 "Please inform Dr Nihar.")
        st.stop()
    _clin_index = _clin_institution_index(df_facility_mapping)
    _clin_views = ["🚨 Today's Action", "💊 IFA Stock & Requirement"]
    if _clin_can(current_user, "visit_pdf"):
        _clin_views.append("🏫 Visit Report (Gujarati PDF)")
    if _clin_can(current_user, "trends"):
        _clin_views.append("📈 Trends")
    _clin_view = st.radio("View", _clin_views, horizontal=True,
                          key="clin_view")
    st.caption(
        "Team scope: {} · SAM follow-up due in 7 days, MAM in "
        "14 days · blank status counts as Pending".format(
            ", ".join(sorted(_clin_teams))))

    if _clin_is_admin:
        with st.expander("🛠️ Admin setup (additive headers only)"):
            st.caption(
                "Adds Team / Due Date / Last Contact / Outcome "
                "Date / Row ID to cmtc_referral and Weeks / Team / "
                "PHC / Sub-Centre / Audited By / Batch No to "
                "ifa_inventory. Existing columns and rows are "
                "never moved or deleted. Take/confirm a backup "
                "first (nightly RBSK backup runs ~11:22pm).")
            _clin_backup_ok = st.checkbox(
                "Backup confirmed — add missing headers",
                key="clin_setup_backup")
            if st.button("Run Module 15 setup",
                         disabled=not _clin_backup_ok,
                         key="clin_setup_run"):
                if not _clin_can(current_user, "setup"):
                    st.error("🚫 Admin only.")
                else:
                    try:
                        _done = _clin_setup_headers()
                        _clin_audit(
                            "clin_setup",
                            "changes={}".format(len(_done)))
                        st.success("✅ Setup done: " + (
                            "; ".join(_done) or
                            "all headers already present"))
                        st.rerun()
                    except Exception as _e:
                        st.error("Setup failed: {}".format(_e))

    def _clin_load_cmtc():
        values, error = _clin_load_tab(CLIN_CMTC_TAB)
        if error:
            st.error("⚠️ CMTC referral table could not load: "
                     "{}".format(error))
            return [], []
        return _clin_parse_cmtc(values, _clin_index, _clin_today)

    def _clin_save_outcomes(pairs, outcome_label):
        """pairs: [(rec, updates)] verified by row identity
        against a fresh read before writing."""
        ws = get_spreadsheet().worksheet(CLIN_CMTC_TAB)
        fresh = ws.get_all_values()
        header = [_clin_clean(h) for h in fresh[0]] if fresh \
            else []
        _h, fresh_recs = _clin_parse_cmtc(
            fresh, _clin_index, _clin_today)
        by_row = {r["row"]: r for r in fresh_recs}
        row_updates, skipped_rows = [], 0
        for rec, updates in pairs:
            current = by_row.get(rec["row"])
            if current is None or current["key"] != rec["key"] \
                    or current["date"] != rec["date"]:
                skipped_rows += 1
                continue
            if not _clin_can(current_user, "outcome",
                             current.get("team", "")) \
                    and not _clin_is_admin:
                skipped_rows += 1
                continue
            row_updates.append((rec["row"], updates))
        cells, skipped_headers = _clin_write_cells(
            CLIN_CMTC_TAB, header, row_updates)
        _clin_load_tab.clear()
        get_cmtc_referral_df.clear()
        _clin_audit("clin_outcome_saved",
                    "outcome={}; children={}; cells={}".format(
                        outcome_label, len(row_updates), cells))
        return len(row_updates), skipped_rows, skipped_headers

    # ================= Today's Action =================
    if _clin_view.startswith("🚨"):
        _clin_header, _clin_recs = _clin_load_cmtc()
        _clin_sum = _clin_action_summary(
            _clin_recs, _clin_teams, _clin_today,
            include_unassigned=_clin_is_admin)
        _m = st.columns(6)
        _m[0].metric("Action queue", _clin_sum["queue"])
        _m[1].metric("SAM", _clin_sum["sam"])
        _m[2].metric("MAM", _clin_sum["mam"])
        _m[3].metric("Overdue", _clin_sum["overdue"])
        _m[4].metric("Counselled", _clin_sum["counselled"])
        _m[5].metric("Resolved", _clin_sum["resolved"])
        if _clin_sum["blank_pending"]:
            st.info(
                "ℹ️ {} children have blank status in the Sheet — "
                "counted as Pending here (display only). Use "
                "Admin bulk-verify below for old counselled/"
                "referred children nobody updated.".format(
                    _clin_sum["blank_pending"]))
        if _clin_is_admin and _clin_sum["unassigned"]:
            st.warning(
                "⚠️ {} unresolved children have no team "
                "(institution not in facility_mapping or mapped "
                "to both teams). Only you see them; fix the "
                "mapping in Module 17.".format(
                    _clin_sum["unassigned"]))
        _clin_queue_all = _clin_queue(
            _clin_recs, _clin_teams,
            include_unassigned=_clin_is_admin)
        _f1, _f2, _f3 = st.columns(3)
        with _f1:
            _clin_f_status = st.multiselect(
                "Status", ["Pending", "Counselled", "Admitted",
                           "LAMA/Refused",
                           "Post-discharge Follow-up"],
                default=["Pending", "Counselled", "Admitted",
                         "LAMA/Refused",
                         "Post-discharge Follow-up"],
                key="clin_f_status")
        with _f2:
            _clin_f_nutrition = st.multiselect(
                "SAM / MAM", ["SAM", "MAM"],
                default=["SAM", "MAM"], key="clin_f_nutrition")
        with _f3:
            _clin_f_search = st.text_input(
                "Search child / institution", key="clin_f_search")
        _clin_filtered = [
            r for r in _clin_queue_all
            if r["current_status"] in _clin_f_status
            and (r["nutrition"] in _clin_f_nutrition
                 or r["nutrition"] not in ("SAM", "MAM"))
            and (_sr_norm_text(_clin_f_search) in
                 _sr_norm_text(r["name"] + " " + r["institution"])
                 if _clin_f_search else True)]
        st.caption("{} children in queue after filters · SAM "
                   "first, most overdue first".format(
                       len(_clin_filtered)))
        _clin_page_size = 50
        _clin_pages = max(
            1, -(-len(_clin_filtered) // _clin_page_size))
        _clin_page = st.number_input(
            "Page ({} pages)".format(_clin_pages), min_value=1,
            max_value=_clin_pages, value=1, key="clin_page")
        _clin_page_rows = _clin_filtered[
            (_clin_page - 1) * _clin_page_size:
            _clin_page * _clin_page_size]
        if _clin_page_rows:
            st.dataframe(pd.DataFrame([{
                "Child": r["name"], "SAM/MAM": r["nutrition"],
                "Institution": r["institution"],
                "Team": r["team"] or "Unassigned",
                "Referred": r["date"],
                "Status": r["current_status"],
                "Due": r["due"].isoformat() if r["due"] else "—",
                "Overdue days": r["overdue_days"]
                if r["overdue_days"] is not None else "—",
                "MUAC": r["muac"], "Weight": r["weight"],
                "Duplicate?": "⚠️ check" if r["duplicate"]
                else "",
            } for r in _clin_page_rows]),
                hide_index=True, use_container_width=True)
        else:
            st.success("🎉 No children match — queue clear for "
                       "this filter.")

        _clin_can_outcome = _clin_can(current_user, "outcome")
        if _clin_page_rows and _clin_can_outcome:
            st.markdown("#### ✅ Record outcome")
            _clin_labels = {
                "{} — {} — {} — due {}".format(
                    r["name"], r["institution"], r["nutrition"],
                    r["due"].isoformat() if r["due"] else "—"):
                r for r in _clin_page_rows}
            _clin_pick = st.selectbox(
                "Child", list(_clin_labels), key="clin_pick")
            _clin_rec = _clin_labels[_clin_pick]
            if current_user.get("preset") != "Pharmacist":
                st.caption("Contact: {} · DOB: {} · Referred: "
                           "{} · Remarks: {}".format(
                               _clin_rec["contact"] or "—",
                               _clin_rec["dob"] or "—",
                               _clin_rec["date"],
                               _clin_rec["remarks"] or "—"))
            _clin_outcome_options = [
                o for o in CLIN_OUTCOMES
                if o != "Death" or _clin_can(current_user,
                                              "death")]
            _o1, _o2, _o3 = st.columns(3)
            with _o1:
                _clin_outcome = st.selectbox(
                    "Outcome", _clin_outcome_options,
                    key="clin_outcome")
            with _o2:
                _clin_outcome_date = st.date_input(
                    "Outcome / contact date", value=_clin_today,
                    key="clin_outcome_date")
            with _o3:
                _clin_adm_date = st.date_input(
                    "Admission date (if admitted)", value=None,
                    key="clin_adm_date")
            _clin_remarks = st.text_input(
                "Remarks", key="clin_remarks")
            if st.button("💾 Save outcome", type="primary",
                         key="clin_save_outcome"):
                if _clin_outcome == "Death" and not _clin_can(
                        current_user, "death"):
                    st.error("🚫 Death outcome is Admin only.")
                elif not _clin_can(current_user, "outcome",
                                   _clin_rec.get("team", "")) \
                        and not _clin_is_admin:
                    st.error("🚫 Own-team children only.")
                else:
                    _updates = _clin_outcome_updates(
                        _clin_rec, _clin_outcome,
                        _clin_outcome_date, _clin_remarks,
                        _clin_adm_date)
                    _saved, _skipped, _skipped_h = \
                        _clin_save_outcomes(
                            [(_clin_rec, _updates)],
                            _clin_outcome)
                    if _saved:
                        st.success(
                            "✅ Outcome saved. Next due: {}".format(
                                _updates["Due Date"] or "—"))
                        if _skipped_h:
                            st.info(
                                "ℹ️ Columns not in Sheet yet "
                                "({}) — run Admin setup to "
                                "store due/contact dates.".format(
                                    ", ".join(_skipped_h)))
                        st.rerun()
                    else:
                        st.error("⚠️ Row changed since load — "
                                 "Sync and try again.")
            with st.expander("Bulk outcome (tick children on "
                             "this page)"):
                _clin_bulk_labels = st.multiselect(
                    "Children", list(_clin_labels),
                    key="clin_bulk_pick")
                _b1, _b2 = st.columns(2)
                with _b1:
                    _clin_bulk_outcome = st.selectbox(
                        "Bulk outcome",
                        [o for o in _clin_outcome_options
                         if o != "Death"],
                        key="clin_bulk_outcome")
                with _b2:
                    _clin_bulk_date = st.date_input(
                        "Bulk date", value=_clin_today,
                        key="clin_bulk_date")
                _clin_bulk_remarks = st.text_input(
                    "Bulk remarks", key="clin_bulk_remarks")
                _clin_bulk_confirm = st.checkbox(
                    "Confirm bulk outcome for {} children".format(
                        len(_clin_bulk_labels)),
                    key="clin_bulk_confirm")
                if st.button("💾 Save bulk outcome",
                             disabled=not (
                                 _clin_bulk_labels
                                 and _clin_bulk_confirm),
                             key="clin_bulk_save"):
                    _pairs = []
                    for _label in _clin_bulk_labels:
                        _r = _clin_labels[_label]
                        _pairs.append((_r, _clin_outcome_updates(
                            _r, _clin_bulk_outcome,
                            _clin_bulk_date,
                            _clin_bulk_remarks)))
                    _saved, _skipped, _skipped_h = \
                        _clin_save_outcomes(
                            _pairs, _clin_bulk_outcome)
                    st.success("✅ Bulk outcome saved for {} "
                               "children ({} skipped).".format(
                                   _saved, _skipped))
                    st.rerun()
        elif _clin_page_rows:
            st.info("ℹ️ Your role can view the queue; outcome "
                    "entry is MO / ANM / Admin.")

        if _clin_is_admin:
            with st.expander("🧹 Admin bulk-verify old pending "
                             "(checked / counselled / referred)"):
                st.caption(
                    "For SAM/MAM children physically checked, "
                    "counselled and referred to CMTC but never "
                    "updated in the module. They become "
                    "Counselled with next due SAM +7 / MAM +14 "
                    "days from today — recovery/admission is "
                    "NOT invented.")
                _clin_cutoff = st.date_input(
                    "Referred before (cutoff)",
                    value=_clin_today
                    - datetime.timedelta(days=14),
                    key="clin_bulk_cutoff")
                _clin_preview = _clin_bulk_close_preview(
                    _clin_recs, _clin_cutoff, _clin_teams,
                    verify_date=_clin_today)
                st.write(
                    "**{} children will become Counselled.** "
                    "Held: {} recent, {} already have an "
                    "outcome, {} undated, {} out of scope.".format(
                        len(_clin_preview["close"]),
                        _clin_preview["held"]["recent"],
                        _clin_preview["held"]
                        ["resolved_or_outcome"],
                        _clin_preview["held"]["undated"],
                        _clin_preview["held"]["out_of_scope"]))
                st.caption("By team: {} · By SAM/MAM: {} · "
                           "By month: {}".format(
                               _clin_preview["by_team"],
                               _clin_preview["by_nutrition"],
                               _clin_preview["by_month"]))
                _clin_bulk_ok = st.checkbox(
                    "Confirm bulk-verify {} children referred "
                    "before {}".format(
                        len(_clin_preview["close"]),
                        _clin_cutoff.isoformat()),
                    key="clin_bulk_verify_ok")
                if st.button(
                        "Bulk-verify old pending",
                        disabled=not (
                            _clin_bulk_ok
                            and _clin_preview["close"]),
                        key="clin_bulk_verify_run"):
                    if not _clin_can(current_user, "bulk_close"):
                        st.error("🚫 Admin only.")
                    else:
                        _pairs = [
                            (r, _clin_bulk_close_updates(
                                r, _clin_today))
                            for r in _clin_preview["close"]]
                        _saved, _skipped, _skipped_h = \
                            _clin_save_outcomes(
                                _pairs, "bulk_verify_counselled")
                        st.success(
                            "✅ {} children marked Counselled "
                            "({} skipped). Queue now shows "
                            "recent + due follow-ups.".format(
                                _saved, _skipped))
                        if _skipped_h:
                            st.info(
                                "ℹ️ Run Admin setup so due "
                                "dates are stored ({}).".format(
                                    ", ".join(_skipped_h)))
                        st.rerun()

        with st.expander("🔍 Re-screened Normal? (recovery "
                         "suggestion, confirm manually)"):
            st.caption(
                "Loads Anganwadi daily log only when clicked. "
                "Children in the queue whose latest screening "
                "after referral is Normal are suggested — "
                "never auto-closed.")
            if st.button("Check re-screened Normal",
                         key="clin_recovered_check"):
                _values, _error = _clin_load_tab(
                    "daily_screenings_aw")
                if _error:
                    st.error("⚠️ Daily log could not load: "
                             "{}".format(_error))
                else:
                    _frame = pd.DataFrame(
                        _values[1:], columns=_values[0]) \
                        if len(_values) > 1 else pd.DataFrame()
                    _logs = _techo_records(_frame, "Anganwadi")
                    _latest = {}
                    for _log in _logs:
                        if not _log.get("date_obj"):
                            continue
                        _key = _cov_child_key(
                            _log["name"], _log["dob"],
                            _log["institution"])
                        if _key not in _latest or \
                                _log["date_obj"] >= \
                                _latest[_key]["date_obj"]:
                            _latest[_key] = _log
                    _suggestions = []
                    for _r in _clin_queue_all:
                        _log = _latest.get(_r["key"])
                        if _log and _r.get("date_obj") and \
                                _log["date_obj"] > \
                                _r["date_obj"] and \
                                _clin_clean(
                                    _log.get("status", "")
                                ).upper() == "NORMAL":
                            _suggestions.append({
                                "Child": _r["name"],
                                "Institution":
                                    _r["institution"],
                                "SAM/MAM": _r["nutrition"],
                                "Referred": _r["date"],
                                "Re-screened Normal":
                                    _log["date"],
                            })
                    st.session_state["clin_recovered"] = \
                        _suggestions
                    _clin_audit(
                        "clin_recovered_checked",
                        "suggestions={}".format(
                            len(_suggestions)))
            for _row in st.session_state.get(
                    "clin_recovered", []):
                st.write("• {} — {} — {} → Normal on {}".format(
                    _row["Child"], _row["Institution"],
                    _row["SAM/MAM"],
                    _row["Re-screened Normal"]))
            if st.session_state.get("clin_recovered"):
                st.caption("Confirm each child above with the "
                           "outcome form (Recovered) after "
                           "verifying.")

    # ================= IFA =================
    elif _clin_view.startswith("💊"):
        _clin_ifa_values, _clin_ifa_error = _clin_load_tab(
            CLIN_IFA_TAB)
        if _clin_ifa_error:
            st.error(
                "⚠️ IFA inventory tab could not load ({}). "
                "Admin: run Module 15 setup to create it.".format(
                    _clin_ifa_error))
            _clin_ifa_header, _clin_ifa_recs = [], []
        else:
            _clin_ifa_header, _clin_ifa_recs = _clin_parse_ifa(
                _clin_ifa_values, _clin_index)
        # Roster demand aggregates: loaded only in this view.
        _aw_frame, _aw_err = load_tab(
            "aw new data",
            _sync_generation=_tab_sync_generation("aw new data"))
        _sch_frame, _sch_err = load_tab(
            "1240315 ALL STUDENTS NAMES",
            _sync_generation=_tab_sync_generation(
                "1240315 ALL STUDENTS NAMES"))
        _clin_demand = _clin_demand_from_frames(
            _aw_frame, _sch_frame)
        _r1, _r2 = st.columns(2)
        with _r1:
            _clin_buffer = st.number_input(
                "Requirement buffer (weeks)", min_value=1,
                max_value=52, value=CLIN_BUFFER_WEEKS,
                key="clin_buffer")
        with _r2:
            _clin_syrup_norm = st.number_input(
                "Syrup norm (bottles / child / month, "
                "assumption)", min_value=0.01, max_value=1.0,
                value=float(CLIN_SYRUP_BOTTLES_PER_CHILD_MONTH),
                step=0.01, key="clin_syrup_norm")
        _clin_board = _clin_ifa_board(
            _clin_ifa_recs, _clin_demand, _clin_teams,
            _clin_today, buffer_weeks=_clin_buffer,
            syrup_norm=_clin_syrup_norm,
            include_unassigned=_clin_is_admin)
        _bm = st.columns(6)
        _bm[0].metric("Institution-levels", len(_clin_board))
        _bm[1].metric("Stock Out", sum(
            1 for r in _clin_board
            if r["status"] == "Stock Out"))
        _bm[2].metric("Critical", sum(
            1 for r in _clin_board
            if r["status"].startswith("Critical")))
        _bm[3].metric("Low", sum(
            1 for r in _clin_board
            if r["status"].startswith("Low")))
        _bm[4].metric("Expired", sum(
            1 for r in _clin_board if r["expired"]))
        _bm[5].metric("Audit overdue >45d", sum(
            1 for r in _clin_board if r["audit_overdue"]))
        _bf1, _bf2 = st.columns(2)
        with _bf1:
            _clin_board_status = st.multiselect(
                "Status filter",
                sorted({r["status"] for r in _clin_board}),
                default=sorted({r["status"]
                                for r in _clin_board}),
                key="clin_board_status")
        with _bf2:
            _clin_board_search = st.text_input(
                "Search institution / PHC",
                key="clin_board_search")
        _clin_board_rows = [
            r for r in _clin_board
            if r["status"] in _clin_board_status
            and (_sr_norm_text(_clin_board_search) in
                 _sr_norm_text(r["institution"] + " "
                               + r.get("phc", ""))
                 if _clin_board_search else True)]
        if _clin_board_rows:
            st.dataframe(pd.DataFrame([{
                "Institution": r["institution"],
                "Level": r["level"], "Team": r["team"] or "—",
                "PHC": r["phc"], "Stock": r["stock"],
                "Weeks left": r["weeks_left"],
                "Status": r["status"],
                "Requirement": r["requirement"],
                "Expiry": r["expiry"]
                + (" ⚠️ expired" if r["expired"]
                   else " ⚠️ ≤90d" if r["expiry_soon"] else ""),
                "Last audit": r["audit_date"].isoformat()
                if r["audit_date"] else "—",
                "Audit age days": r["audit_age_days"],
            } for r in _clin_board_rows[:200]]),
                hide_index=True, use_container_width=True)
            if len(_clin_board_rows) > 200:
                st.caption("Showing first 200 — filter to "
                           "narrow.")
        else:
            st.info("No IFA audits yet for this scope. Log the "
                    "first audit below.")
        _clin_req_rows = _clin_requirement_rows(_clin_board)
        if _clin_can(current_user, "requirement") \
                and _clin_req_rows:
            st.markdown("#### 📋 Requirement list ({} "
                        "institution-levels)".format(
                            len(_clin_req_rows)))
            _clin_req_excel = _clin_requirement_excel(
                _clin_req_rows,
                "IFA Requirement — {} week buffer".format(
                    _clin_buffer), _clin_today)
            st.download_button(
                "⬇️ Download requirement Excel",
                data=_clin_req_excel,
                file_name="ifa_requirement_{}.xlsx".format(
                    _clin_today.isoformat()),
                mime="application/vnd.openxmlformats-"
                     "officedocument.spreadsheetml.sheet",
                key="clin_req_download",
                on_click=lambda: _clin_audit(
                    "clin_requirement_downloaded",
                    "rows={}; buffer_weeks={}".format(
                        len(_clin_req_rows), _clin_buffer)))
        elif _clin_can(current_user, "requirement"):
            st.success("🎉 No requirement — every audited "
                       "institution covers the buffer.")

        st.divider()
        st.markdown("#### 📝 Log stock audit")
        _clin_inst_options = sorted(
            [rec for rec in _clin_index.values()
             if rec.get("team") in _clin_teams
             or (_clin_is_admin and not rec.get("team"))],
            key=lambda r: (r["category"], r["institution"]))
        _clin_inst_labels = {
            "{} ({})".format(r["institution"], r["category"]): r
            for r in _clin_inst_options}
        if not _clin_inst_labels:
            st.warning("No institutions mapped for your team.")
        else:
            _clin_inst_pick = st.selectbox(
                "Institution", list(_clin_inst_labels),
                key="clin_ifa_inst")
            _clin_inst = _clin_inst_labels[_clin_inst_pick]
            _clin_levels = (
                ["Anganwadi Syrup"]
                if _clin_inst["category"] == "Anganwadi"
                else ["School Small IFA (Pink)",
                      "School Large IFA (Blue)"])
            _clin_levels = [
                lv for lv in _clin_levels
                if _clin_can(
                    current_user,
                    "ifa_audit_aw" if "Syrup" in lv
                    else "ifa_audit_school",
                    _clin_inst.get("team", ""))]
            if not _clin_levels:
                st.info("ℹ️ Your role cannot audit this "
                        "institution level.")
            else:
                _clin_latest_pick = [
                    r for r in _clin_board
                    if _sr_norm_text(r["institution"]) ==
                    _sr_norm_text(_clin_inst["institution"])]
                for _r in _clin_latest_pick:
                    st.caption(
                        "Last audit {}: {} stock {}, expiry {}, "
                        "{}".format(
                            _r["audit_date"], _r["level"],
                            _r["stock"], _r["expiry"],
                            _r["status"]))
                with st.form("clin_ifa_form"):
                    _clin_level = st.selectbox(
                        "Level", _clin_levels,
                        key="clin_ifa_level")
                    _i1, _i2, _i3 = st.columns(3)
                    with _i1:
                        _clin_stock = st.number_input(
                            "Stock in hand", min_value=0,
                            key="clin_ifa_stock")
                    with _i2:
                        _clin_expiry = st.date_input(
                            "Batch expiry date", value=None,
                            key="clin_ifa_expiry")
                    with _i3:
                        _clin_batch = st.text_input(
                            "Batch no (optional)",
                            key="clin_ifa_batch")
                    _clin_ifa_submit = st.form_submit_button(
                        "🚀 Save stock audit", type="primary")
                if _clin_ifa_submit:
                    _action = "ifa_audit_aw" \
                        if "Syrup" in _clin_level \
                        else "ifa_audit_school"
                    if not _clin_can(current_user, _action,
                                     _clin_inst.get("team", "")):
                        st.error("🚫 Not allowed for your "
                                 "role/team.")
                    elif _clin_expiry is None:
                        st.error("⚠️ Expiry date is required — "
                                 "no default is assumed.")
                    elif _clin_ifa_error:
                        st.error("⚠️ IFA tab missing — Admin "
                                 "setup first.")
                    else:
                        _entry = _clin_demand.get(
                            _sr_norm_text(
                                _clin_inst["institution"]), {})
                        _weekly = _clin_weekly_demand(
                            _clin_level, _entry,
                            _clin_syrup_norm)
                        _weeks = round(_clin_stock / _weekly, 1) \
                            if _weekly > 0 else ""
                        _status = (
                            "Stock Out" if _clin_stock <= 0
                            else "Critical (<4 weeks)"
                            if _weeks != "" and _weeks < 4
                            else "Low (<8 weeks)"
                            if _weeks != "" and _weeks < 8
                            else "Sufficient" if _weeks != ""
                            else "Demand unknown")
                        _values_by_header = {
                            "Timestamp": datetime.datetime.now(
                                _AUTH_IST).strftime(
                                    "%Y-%m-%d %H:%M"),
                            "Level": _clin_level,
                            "Institute Name":
                                _clin_inst["institution"],
                            "Stock Quantity": _clin_stock,
                            "Expiry Date":
                                _clin_expiry.isoformat(),
                            "Status": _status,
                            "Weeks Left (Projection)": _weeks,
                            "Team": _clin_inst.get("team", ""),
                            "PHC": _clin_inst.get("phc", ""),
                            "Sub-Centre":
                                _clin_inst.get("sub_centre", ""),
                            "Audited By": current_user.get(
                                "username", ""),
                            "Batch No": _clin_batch,
                        }
                        _header = _clin_ifa_header or \
                            CLIN_IFA_HEADERS[:7]
                        _row = [
                            _values_by_header.get(
                                next((k for k in
                                      _values_by_header
                                      if _sr_norm_text(k) ==
                                      _sr_norm_text(h)), ""),
                                "")
                            for h in _header]
                        sheet_write_with_retry(
                            lambda: get_spreadsheet().worksheet(
                                CLIN_IFA_TAB).append_row(
                                    _row,
                                    value_input_option="RAW"),
                            "IFA audit append")
                        _clin_load_tab.clear()
                        _clin_audit(
                            "clin_ifa_audit_saved",
                            "level={}; status={}".format(
                                _clin_level, _status))
                        st.success(
                            "✅ Audit saved for {} — {} "
                            "({} weeks).".format(
                                _clin_inst["institution"],
                                _status, _weeks))
                        st.rerun()
                _clin_reconfirm = [
                    r for r in _clin_latest_pick
                    if r["level"] in _clin_levels]
                if _clin_reconfirm and st.button(
                        "↻ Stock unchanged since last audit — "
                        "re-confirm today",
                        key="clin_ifa_reconfirm"):
                    _rows = []
                    _header = _clin_ifa_header or \
                        CLIN_IFA_HEADERS[:7]
                    for _r in _clin_reconfirm:
                        _vals = {
                            "Timestamp": datetime.datetime.now(
                                _AUTH_IST).strftime(
                                    "%Y-%m-%d %H:%M"),
                            "Level": _r["level"],
                            "Institute Name": _r["institution"],
                            "Stock Quantity": _r["stock"],
                            "Expiry Date": _r["expiry"],
                            "Status": _r["status"],
                            "Weeks Left (Projection)":
                                _r["weeks_left"],
                            "Team": _r["team"], "PHC": _r["phc"],
                            "Sub-Centre": _r["sub_centre"],
                            "Audited By": current_user.get(
                                "username", ""),
                            "Batch No": _r["batch"],
                        }
                        _rows.append([
                            _vals.get(next(
                                (k for k in _vals
                                 if _sr_norm_text(k) ==
                                 _sr_norm_text(h)), ""), "")
                            for h in _header])
                    sheet_write_with_retry(
                        lambda: get_spreadsheet().worksheet(
                            CLIN_IFA_TAB).append_rows(
                                _rows, value_input_option="RAW"),
                        "IFA audit re-confirm")
                    _clin_load_tab.clear()
                    _clin_audit("clin_ifa_reconfirmed",
                                "rows={}".format(len(_rows)))
                    st.success("✅ Re-confirmed {} level(s).".format(
                        len(_rows)))
                    st.rerun()

    # ================= Visit Report =================
    elif _clin_view.startswith("🏫"):
        if not _clin_can(current_user, "visit_pdf"):
            st.error("🚫 Visit report is MO / Admin only.")
            st.stop()
        _clin_inst_options = sorted(
            [rec for rec in _clin_index.values()
             if rec.get("team") in _clin_teams
             or (_clin_is_admin and not rec.get("team"))],
            key=lambda r: (r["category"], r["institution"]))
        _clin_inst_labels = {
            "{} ({})".format(r["institution"], r["category"]): r
            for r in _clin_inst_options}
        _v1, _v2 = st.columns(2)
        with _v1:
            _clin_visit_pick = st.selectbox(
                "Institution", list(_clin_inst_labels),
                key="clin_visit_inst")
        with _v2:
            _clin_visit_date = st.date_input(
                "Visit date", value=_clin_today,
                key="clin_visit_date")
        _clin_visit_inst = _clin_inst_labels[_clin_visit_pick]
        _clin_remarks_visit = st.text_area(
            "Remarks (વિશેષ નોંધ)", key="clin_visit_remarks")
        if st.button("📄 Prepare visit report preview",
                     type="primary", key="clin_visit_prepare"):
            _category = _clin_visit_inst["category"]
            _tab = "daily_screenings_aw" \
                if _category == "Anganwadi" \
                else "daily_screenings_schools"
            _values, _error = _clin_load_tab(_tab)
            if _error:
                st.error("⚠️ Daily log could not load: "
                         "{}".format(_error))
            else:
                _frame = pd.DataFrame(
                    _values[1:], columns=_values[0]) \
                    if len(_values) > 1 else pd.DataFrame()
                _logs = _techo_records(_frame, _category)
                _roster_tab = "aw new data" \
                    if _category == "Anganwadi" \
                    else "1240315 ALL STUDENTS NAMES"
                _roster, _rerr = load_tab(
                    _roster_tab,
                    _sync_generation=_tab_sync_generation(
                        _roster_tab))
                _enrolled, _std_min, _std_max = 0, "", ""
                if _roster is not None and not _roster.empty:
                    _inst_col = _cov_find_col(
                        _roster,
                        ["awc name", "school", "institution",
                         "institute"])
                    if _inst_col:
                        _mine = _roster[
                            _roster[_inst_col].astype(str)
                            .str.strip().str.lower() ==
                            _clin_visit_inst["institution"]
                            .strip().lower()]
                        _enrolled = len(_mine)
                        _std_col = _cov_find_col(
                            _mine, ["std", "class", "standard"])
                        if _std_col and not _mine.empty:
                            _stds = []
                            for _val in _mine[_std_col].astype(
                                    str):
                                _match = _re.search(r"\d+", _val)
                                if _match:
                                    _stds.append(
                                        int(_match.group()))
                            if _stds:
                                _std_min = str(min(_stds))
                                _std_max = str(max(_stds))
                _ifa_values, _ifa_err = _clin_load_tab(
                    CLIN_IFA_TAB)
                _ifa_latest = {}
                if not _ifa_err:
                    _ih, _irecs = _clin_parse_ifa(
                        _ifa_values, _clin_index)
                    _board = _clin_ifa_board(
                        _irecs, {}, _clin_teams, _clin_today,
                        include_unassigned=_clin_is_admin)
                    _mine_ifa = [
                        r for r in _board
                        if _sr_norm_text(r["institution"]) ==
                        _sr_norm_text(
                            _clin_visit_inst["institution"])]
                    if _mine_ifa:
                        _ifa_latest = _mine_ifa[0]
                _pack = _clin_visit_pack(
                    _logs, _clin_visit_inst["institution"],
                    _category, _clin_visit_date,
                    enrolled=_enrolled,
                    village=_clin_visit_inst.get("village", ""),
                    std_min=_std_min, std_max=_std_max,
                    team=_clin_visit_inst.get("team", ""),
                    ifa_latest=_ifa_latest)
                st.session_state["clin_visit_pack"] = _pack
                _clin_audit(
                    "clin_visit_previewed",
                    "screened={}; referred={}".format(
                        _pack["screened"],
                        _pack["referred_total"]))
        _pack = st.session_state.get("clin_visit_pack")
        if _pack:
            _pm = st.columns(3)
            _pm[0].metric("Enrolled", _pack["enrolled"])
            _pm[1].metric("Total screened", _pack["screened"])
            _pm[2].metric("Referred", _pack["referred_total"])
            st.caption(
                "DEIC {} · CMTC {} · SDH {} · Hb screened {} "
                "(normal {}, mild {}, moderate {}, severe {})"
                .format(
                    _pack["referred_deic"],
                    _pack["referred_cmtc"],
                    _pack["referred_sdh"],
                    _pack["hb"]["screened"],
                    _pack["hb"]["normal"], _pack["hb"]["mild"],
                    _pack["hb"]["moderate"],
                    _pack["hb"]["severe"]))
            if _pack.get("ifa_latest"):
                st.caption(
                    "Latest IFA audit: {} stock {} on {} "
                    "({})".format(
                        _pack["ifa_latest"].get("level", ""),
                        _pack["ifa_latest"].get("stock", ""),
                        _pack["ifa_latest"].get("audit_date", ""),
                        _pack["ifa_latest"].get("status", "")))
            _ov1, _ov2, _ov3 = st.columns(3)
            with _ov1:
                _clin_phc_override = st.number_input(
                    "SDH/PHC referred (auto {})".format(
                        _pack["referred_sdh"]),
                    min_value=0, value=int(_pack["referred_sdh"]),
                    key="clin_phc_override")
            with _ov2:
                _clin_deic_override = st.number_input(
                    "DEIC referred (auto {})".format(
                        _pack["referred_deic"]),
                    min_value=0,
                    value=int(_pack["referred_deic"]),
                    key="clin_deic_override")
            with _ov3:
                _clin_ifa_checked = st.checkbox(
                    "IFA checked during visit", value=True,
                    key="clin_ifa_checked")
            _staff = _tour_staff_info(
                current_user.get("username", ""))
            _team_label = "Team {}".format(_pack["team"]) \
                if _pack.get("team") else "Visavadar Block"
            try:
                _pdf_bytes = _clin_visit_pdf(
                    _pack,
                    staff_name=_staff.get(
                        "full_name",
                        current_user.get("full_name", "")),
                    designation=_staff.get(
                        "designation",
                        current_user.get("preset", "")),
                    team_label=_team_label,
                    remarks=_clin_remarks_visit,
                    ifa_checked=_clin_ifa_checked,
                    phc_ref_override=int(_clin_phc_override),
                    deic_ref_override=int(_clin_deic_override),
                    font_path="NotoSansGujarati-Regular.ttf",
                    sign_path="sign.jpg" if _clin_is_admin
                    else None,
                    seal_path="SEAL.jpeg" if _clin_is_admin
                    else None)
                st.download_button(
                    "⬇️ Download Gujarati visit report PDF",
                    data=_pdf_bytes,
                    file_name="RBSK_Visit_Report_{}_{}.pdf".format(
                        _pack["institution"].replace(" ", "_"),
                        _pack["visit_date"].isoformat()),
                    mime="application/pdf",
                    key="clin_visit_download",
                    on_click=lambda: _clin_audit(
                        "clin_visit_downloaded",
                        "screened={}; referred={}".format(
                            _pack["screened"],
                            _pack["referred_total"])))
                if not _clin_is_admin:
                    st.caption(
                        "Sign/seal images are Admin-only; sign "
                        "your printed copy by hand.")
            except Exception as _e:
                st.error("PDF generation failed: {}".format(_e))

    # ================= Trends =================
    elif _clin_view.startswith("📈"):
        if not _clin_can(current_user, "trends"):
            st.error("🚫 Trends is MO / Admin only.")
            st.stop()
        st.caption("Computed only when clicked — daily entry "
                   "never pays for this.")
        if st.button("Compute trends", type="primary",
                     key="clin_trends_run"):
            _header, _recs = _clin_load_cmtc()
            _trends = _clin_trends(
                _recs, _clin_teams, _clin_today,
                include_unassigned=_clin_is_admin)
            st.session_state["clin_trends"] = _trends
            _ifa_values, _ifa_err = _clin_load_tab(CLIN_IFA_TAB)
            _stock_out = 0
            if not _ifa_err:
                _ih, _irecs = _clin_parse_ifa(
                    _ifa_values, _clin_index)
                _board = _clin_ifa_board(
                    _irecs, {}, _clin_teams, _clin_today,
                    include_unassigned=_clin_is_admin)
                _stock_out = sum(
                    1 for r in _board
                    if r["status"] in ("Stock Out",
                                       "Expired stock"))
            st.session_state["clin_trends_stock_out"] = _stock_out
            _clin_audit("clin_trends_viewed",
                        "months={}".format(
                            len(_trends["months"])))
        _trends = st.session_state.get("clin_trends")
        if _trends:
            if _trends["months"]:
                st.dataframe(pd.DataFrame(_trends["months"]),
                             hide_index=True,
                             use_container_width=True)
            _tm = st.columns(3)
            _tm[0].metric(
                "Median days to admission",
                _trends["median_days_to_admission"]
                if _trends["median_days_to_admission"]
                is not None else "not recorded")
            _tm[1].metric(
                "Median days to outcome",
                _trends["median_days_to_outcome"]
                if _trends["median_days_to_outcome"]
                is not None else "not recorded")
            _tm[2].metric(
                "IFA stock-out / expired now",
                st.session_state.get(
                    "clin_trends_stock_out", 0))
            st.caption(
                "Admission dates recorded: {} · Outcome dates "
                "recorded: {}. Medians stay honest — blank "
                "dates are never guessed.".format(
                    _trends["admission_dates_recorded"],
                    _trends["outcome_dates_recorded"]))

# ==========================================
# MODULE 17: HIERARCHICAL DATA ANALYSIS
# ==========================================
elif menu == "17. Facility Assessment & NQAS Readiness":
    render_header(
        "Facility Assessment & NQAS Readiness",
        "PHC / Sub-Centre / Village — coverage, 4D, evidence pack",
        "🏥", "#059669")
    # Guard in code, not only menu hiding: Super Admin only.
    if not _fac_can(current_user, "view"):
        st.error("🚫 You do not have access to this module.")
        st.stop()
    _fac_preset = str(current_user.get("preset", ""))
    _fac_today = datetime.date.today()
    _fac_roster = _fac_roster_from_frames(
        df_aw_master, df_all_students)
    _fac_mapping = _fac_parse_mapping(df_facility_mapping)
    _fac_institutions, _fac_health = _fac_build_institutions(
        _fac_mapping, _fac_roster)
    if not _fac_mapping:
        st.warning(
            "⚠️ facility_mapping tab is empty or could not be "
            "loaded — showing roster geography as labelled "
            "fallback only. Press 🔄 Sync to retry.")
    # --- Scope bar: facility type -> facility -> period -> team.
    # Team scope: Super Admin defaults both teams.
    st.markdown("### 📍 Assessment scope")
    _fac_c1, _fac_c2, _fac_c3, _fac_c4 = st.columns(4)
    with _fac_c1:
        _fac_type = st.selectbox(
            "1. Facility type", list(FAC_FACILITY_TYPES),
            key="fac_type")
    _fac_team_choice = ""
    if _fac_preset == "Super Admin":
        with _fac_c4:
            _fac_team_choice = st.selectbox(
                "4. Team",
                ["Both teams", "TEAM-1240315", "TEAM-1240309"],
                key="fac_team")
    _fac_teams = _fac_allowed_teams(current_user, _fac_team_choice)
    if not _fac_teams:
        st.error("No team is assigned to your account. "
                 "Please inform Dr Nihar.")
        st.stop()
    _fac_options = _fac_scope_options(
        _fac_institutions, _fac_type, _fac_teams)
    if not _fac_options:
        st.info("No {} found for your team scope.".format(_fac_type))
        st.stop()
    with _fac_c2:
        if _fac_type == "Institution":
            _fac_labels = [label for label, _ in _fac_options]
            _fac_label = st.selectbox(
                "2. Institution", _fac_labels, key="fac_institution")
            _fac_value = dict(_fac_options)[_fac_label]
            _fac_scope_label = _fac_label
        else:
            _fac_value = st.selectbox(
                "2. {}".format(_fac_type), _fac_options,
                key="fac_value")
            _fac_scope_label = "{}: {}".format(_fac_type, _fac_value)
    with _fac_c3:
        _fac_period_type = st.selectbox(
            "3. Period", list(FAC_PERIOD_TYPES), key="fac_period")
    _fac_p1, _fac_p2 = st.columns(2)
    if _fac_period_type == "Month":
        _fac_months = []
        _y, _m = _fac_today.year, _fac_today.month
        for _ in range(13):
            _fac_months.append((_y, _m))
            _m -= 1
            if _m < 1:
                _y, _m = _y - 1, 12
        with _fac_p1:
            _fac_ym = st.selectbox(
                "Month", _fac_months, key="fac_month",
                format_func=lambda ym: "{} {}".format(
                    _calendar.month_name[ym[1]], ym[0]))
        _fac_period_label, _fac_start, _fac_end = _fac_period_window(
            "Month", _fac_ym[0], _fac_ym[1])
    else:
        _fac_fy_now = _fac_today.year if _fac_today.month >= 4 \
            else _fac_today.year - 1
        with _fac_p1:
            _fac_fy = st.selectbox(
                "Financial year (starts April)",
                [_fac_fy_now, _fac_fy_now - 1], key="fac_fy",
                format_func=lambda y: "FY {}-{}".format(
                    y, str(y + 1)[-2:]))
        _fac_period_label, _fac_start, _fac_end = _fac_period_window(
            _fac_period_type, _fac_fy)
    with _fac_p2:
        st.info("Scope: {} · {} · Team: {}".format(
            _fac_scope_label, _fac_period_label,
            "Both teams" if len(_fac_teams) > 1
            else "TEAM-" + _fac_teams[0]))
    # Mapping health: shown always, never silently dropped.
    st.caption(
        "Mapping health: {} mapped · {} unmapped (roster "
        "fallback) · {} institutions with roster-vs-mapping "
        "differences ({} roster rows) · {} inactive · {} "
        "duplicate mapping rows. Source: facility_mapping tab; "
        "roster geography is fallback only.".format(
            _fac_health["mapped"], _fac_health["unmapped"],
            _fac_health["conflict_institutions"],
            _fac_health["conflict_rows"], _fac_health["inactive"],
            _fac_health["duplicate_mapping"]))
    _fac_scope = _fac_filter_scope(
        _fac_institutions, _fac_type, _fac_value, _fac_teams)
    if not _fac_scope:
        st.info("No institutions in this scope.")
        st.stop()
    # Module 12 shared engine: same classify/definitions, then
    # filtered to this facility scope + period.
    _fac_aw_logs, _fac_sch_logs, _ = get_daily_logs()
    _fac_logs = (_rep_logs_from_frame(_fac_aw_logs, "Anganwadi")
                 + _rep_logs_from_frame(_fac_sch_logs, "School"))
    _fac_classified = _rep_classify_logs(_fac_logs, _fac_roster)
    _fac_result = _fac_aggregate(
        _fac_scope, _fac_classified, _fac_start, _fac_end, _fac_teams,
        all_institutions=_fac_institutions)
    # View selector, not tabs: only the chosen heavy view runs.
    st.divider()
    _fac_view = st.radio(
        "View", list(FAC_VIEWS), horizontal=True, key="fac_view")
    # Evidence loads lazily only for views that need it; a
    # missing/empty tab is a setup message, never a crash.
    _fac_evidence_rows = _fac_evidence_blank_rows()
    _fac_evidence_setup, _fac_evidence_reason = True, \
        "Evidence not loaded in this view."
    if _fac_view in (FAC_VIEWS[1], FAC_VIEWS[2], FAC_VIEWS[4]):
        _fac_ev_frame, _fac_ev_error = load_tab(
            FAC_EVIDENCE_TAB,
            _sync_generation=_tab_sync_generation(FAC_EVIDENCE_TAB))
        if _fac_ev_error:
            _fac_evidence_rows, _fac_evidence_setup, \
                _fac_evidence_reason = _fac_evidence_parse(
                    None, _fac_type, _fac_scope_label)
        else:
            _fac_evidence_rows, _fac_evidence_setup, \
                _fac_evidence_reason = _fac_evidence_parse(
                    _fac_ev_frame, _fac_type, _fac_scope_label)
    if _fac_view == FAC_VIEWS[0]:
        st.divider()
        st.subheader("📋 Assessment Summary — {} · {}".format(
            _fac_scope_label, _fac_period_label))
        _k1, _k2, _k3, _k4 = st.columns(4)
        _k1.metric("Screened (unique children)",
                   "{:,}".format(_fac_result["screened_unique"]))
        _k2.metric("Entries (workload)",
                   "{:,}".format(_fac_result["entries"]))
        _k3.metric("Roster target",
                   "{:,}".format(_fac_result["target"]))
        _k4.metric("Pending (target − matched)",
                   "{:,}".format(_fac_result["pending"]))
        _k5, _k6, _k7, _k8 = st.columns(4)
        _k5.metric("Coverage % (matched/target)",
                   "{}%".format(_fac_result["coverage_pct"]))
        _k6.metric("Conditions identified (unique child-condition)",
                   "{:,}".format(_fac_result["conditions_total"]))
        _k7.metric("Institutions",
                   "{} ({} complete · {} partial · {} not visited)".format(
                       _fac_result["institutions"],
                       _fac_result["complete"], _fac_result["partial"],
                       _fac_result["not_visited"]))
        _k8.metric("Villages in scope", _fac_result["villages"])
        _fac_src = _fac_result["source_split"]
        st.caption(
            "Definitions (Module 12 engine): unique-child headline "
            "with entries beside it; absent excluded ({:,}), "
            "previous-record excluded ({:,}); record source "
            "labelled — Present {:,} · AWW Record {:,} · School "
            "Record {:,} · source not recorded {:,}. Covered rows "
            "excluded from headline for missing/out-of-range DOB or "
            "gender: {:,}.".format(
                _fac_result["absent_excluded"],
                _fac_result["previous_excluded"],
                _fac_src[M2_SOURCE_PRESENT], _fac_src[M2_SOURCE_AWW],
                _fac_src[M2_SOURCE_SCHOOL], _fac_src[M2_SOURCE_UNKNOWN],
                _fac_result["unclassifiable_rows"]))
        if _fac_result["duplicate_name_rows"]:
            st.warning(
                "⚠️ {:,} entries matched an institution name present "
                "more than once in facility_mapping (daily logs carry no "
                "institution id) — verify duplicate names in "
                "facility_mapping.".format(
                    _fac_result["duplicate_name_rows"]))
        if _fac_result["conditions_by_row"]:
            _fac_cond_rows = [{
                "Condition": REP_CONDITION_ROWS.get(row_no, str(row_no)),
                "Children": count}
                for row_no, count in sorted(
                    _fac_result["conditions_by_row"].items(),
                    key=lambda kv: -kv[1])]
            st.markdown("#### Conditions (4D, Module 12 map)")
            st.dataframe(pd.DataFrame(_fac_cond_rows),
                         use_container_width=True, hide_index=True)
        if _fac_result["no_row_conditions"]:
            st.caption(
                "Conditions with no district row (shown, not lost): "
                + ", ".join("{} {}".format(k, v) for k, v in
                            _fac_result["no_row_conditions"]
                            .most_common(8)))
        if _fac_result["unmapped_conditions"]:
            st.caption(
                "Unmapped condition text: " + ", ".join(
                    "{} {}".format(k, v) for k, v in
                    _fac_result["unmapped_conditions"].most_common(8)))
        st.markdown("#### 📊 Institution breakdown (pending first)")
        _fac_df = pd.DataFrame(_fac_result["rows"])
        st.dataframe(_fac_df, use_container_width=True, hide_index=True)
        if _fac_can(current_user, "aggregate_download"):
            st.download_button(
                label="⬇️ Download aggregate breakdown (CSV, no "
                      "child/contact data)",
                data=_fac_df.to_csv(index=False).encode("utf-8-sig"),
                file_name="facility_assessment_{}_{}.csv".format(
                    _fac_start.isoformat(), _fac_end.isoformat()),
                mime="text/csv", type="secondary",
                key="fac_aggregate_download")
        # Contact line list: Super Admin only, opt-in, audited.
        # Non-Admin presets never see it and it is never built for them.
        if _fac_can(current_user, "line_list"):
            st.divider()
            st.markdown("#### 🔒 Affected children line list (Admin only)")
            if st.checkbox(
                    "Show line list with contact numbers for this "
                    "scope/period (download is audited)",
                    key="fac_show_line_list"):
                _fac_line = _fac_admin_line_list(
                    _fac_aw_logs, _fac_sch_logs, _fac_scope,
                    _fac_start, _fac_end)
                st.caption("{} affected entries (absent/previous "
                           "excluded).".format(len(_fac_line)))
                if _fac_line:
                    _fac_line_df = pd.DataFrame(_fac_line)
                    st.dataframe(_fac_line_df, use_container_width=True,
                                 hide_index=True)

                    def _fac_audit_line_list_download():
                        _auth_audit(
                            "facility_line_list_downloaded",
                            module="17. Facility Assessment & NQAS Readiness",
                            details="scope={}; period={}..{}; "
                                    "teams={}".format(
                                        _fac_scope_label[:80],
                                        _fac_start.isoformat(),
                                        _fac_end.isoformat(),
                                        ",".join(_fac_teams))[:300])
                        _auth_flush_audit()

                    st.download_button(
                        label="⬇️ Download line list (CSV, audited)",
                        data=_fac_line_df.to_csv(
                            index=False).encode("utf-8-sig"),
                        file_name="facility_line_list_{}_{}.csv".format(
                            _fac_start.isoformat(),
                            _fac_end.isoformat()),
                        mime="text/csv", type="primary",
                        key="fac_line_list_download",
                        on_click=_fac_audit_line_list_download)
                else:
                    st.success("No affected entries in this "
                               "scope/period.")
        else:
            st.caption(
                "Aggregate view only: child/contact line list is "
                "Super Admin only in this module.")
    elif _fac_view == FAC_VIEWS[1]:
        # --- Step 3: monthly indicators + aggregate NQAS pack ---
        st.subheader("📈 Monthly Indicators — {} (12 months to {})"
                     .format(_fac_scope_label,
                             "{} {}".format(
                                 _calendar.month_abbr[_fac_end.month],
                                 _fac_end.year)))
        st.caption(
            "H1 = institutions/schools visited · H2 = children "
            "referred* · refractive detected · screened/"
            "conditions trend. Same Module 12 definitions: "
            "unique-child headline, absent excluded, source "
            "labelled. *H2 = identified for referral (any 4D "
            "condition except mild/moderate anaemia and "
            "refractive error); daily logs do not record "
            "referral completion, so it is not claimed.")
        _fac_indicators = _fac_monthly_indicators(
            _fac_scope, _fac_classified, _fac_end.year,
            _fac_end.month, _fac_teams,
            all_institutions=_fac_institutions)
        _fac_ind_df = pd.DataFrame([
            {k: v for k, v in r.items() if not k.startswith("_")}
            for r in _fac_indicators["rows"]])
        st.dataframe(_fac_ind_df, use_container_width=True,
                     hide_index=True)
        if _fac_indicators["totals"]:
            st.caption("12-month totals: " + " · ".join(
                "{} {:,}".format(k, v) for k, v in
                _fac_indicators["totals"].items()))
        st.divider()
        st.markdown("#### 📦 NQAS pack (PDF + Excel, aggregate only)")
        if not _fac_can(current_user, "pack_download"):
            st.caption("Pack download is for Super Admin / THO / "
                       "MO (own team). Aggregate CSV is in "
                       "Summary & Breakdown.")
        else:
            _fac_lm_end = _fac_start - datetime.timedelta(days=1) \
                if _fac_period_type == "Month" else \
                datetime.date(_fac_today.year, _fac_today.month, 1) \
                - datetime.timedelta(days=1)
            _, _fac_lm_start, _fac_lm_end = _fac_period_window(
                "Month", _fac_lm_end.year, _fac_lm_end.month)
            _fac_last_month = _fac_aggregate(
                _fac_scope, _fac_classified, _fac_lm_start,
                _fac_lm_end, _fac_teams,
                all_institutions=_fac_institutions)
            _fac_qa = _fac_qa_rows(
                _fac_scope_label, _fac_period_label, _fac_result,
                _fac_last_month,
                "{} {}".format(
                    _calendar.month_name[_fac_lm_start.month],
                    _fac_lm_start.year),
                _fac_teams, _fac_evidence_rows,
                setup_needed=_fac_evidence_setup)
            _fac_pack = _fac_pack_data(
                _fac_scope_label, _fac_period_label, _fac_teams,
                _fac_result, _fac_indicators, _fac_evidence_rows,
                _fac_qa, _fac_today.isoformat(),
                setup_needed=_fac_evidence_setup)
            if _fac_evidence_setup:
                st.warning(
                    "⚠️ Evidence checklist is not set up yet "
                    "({}) — the pack will show every item as "
                    "'Not checked'. Set it up in Evidence "
                    "Checklist & Assessor Q&A.".format(
                        _fac_evidence_reason))
            st.caption(
                "Pack contents: summary, 12-month indicators, "
                "conditions, institution breakdown, evidence "
                "checklist + gap list, assessor Q&A, "
                "definitions. No child names/contacts, no line "
                "list. Downloads are audited (scope/period/"
                "teams only).")

            def _fac_audit_pack(kind):
                def _cb():
                    _auth_audit(
                        "facility_pack_downloaded",
                        module="17. Facility Assessment & "
                               "NQAS Readiness",
                        details="kind={}; scope={}; period={}..{};"
                                " teams={}".format(
                                    kind, _fac_scope_label[:70],
                                    _fac_start.isoformat(),
                                    _fac_end.isoformat(),
                                    ",".join(_fac_teams))[:300])
                    _auth_flush_audit()
                return _cb

            _fac_pc1, _fac_pc2 = st.columns(2)
            try:
                _fac_pdf_bytes = _fac_pack_pdf(_fac_pack)
                with _fac_pc1:
                    st.download_button(
                        label="⬇️ Download NQAS pack (PDF, "
                              "audited)",
                        data=_fac_pdf_bytes,
                        file_name="nqas_pack_{}_{}.pdf".format(
                            _fac_start.isoformat(),
                            _fac_end.isoformat()),
                        mime="application/pdf", type="primary",
                        key="fac_pack_pdf",
                        on_click=_fac_audit_pack("pdf"))
            except Exception as _fac_pdf_err:
                with _fac_pc1:
                    st.error("PDF pack could not be generated: {}"
                             .format(_fac_pdf_err))
            try:
                _fac_xlsx_bytes = _fac_pack_excel(_fac_pack)
                with _fac_pc2:
                    st.download_button(
                        label="⬇️ Download NQAS pack (Excel, "
                              "audited)",
                        data=_fac_xlsx_bytes,
                        file_name="nqas_pack_{}_{}.xlsx".format(
                            _fac_start.isoformat(),
                            _fac_end.isoformat()),
                        mime="application/vnd.openxmlformats-"
                             "officedocument.spreadsheetml.sheet",
                        type="secondary", key="fac_pack_xlsx",
                        on_click=_fac_audit_pack("excel"))
            except Exception as _fac_xlsx_err:
                with _fac_pc2:
                    st.error("Excel pack could not be generated: "
                             "{}".format(_fac_xlsx_err))
    elif _fac_view == FAC_VIEWS[2]:
        # --- Step 4: evidence checklist + assessor Q&A ---
        st.subheader("🗂️ Evidence Checklist — {}".format(
            _fac_scope_label))
        if not _fac_can(current_user, "evidence_view"):
            st.caption("Evidence checklist is for Super Admin / "
                       "THO / MO (own team).")
        else:
            if _fac_evidence_setup:
                st.warning(
                    "⚠️ Setup needed: {} Nothing is assumed "
                    "checked. Create a tab named '{}' in the "
                    "master Sheet with this header row, then "
                    "press 🔄 Sync: {}".format(
                        _fac_evidence_reason, FAC_EVIDENCE_TAB,
                        ", ".join(FAC_EVIDENCE_HEADERS)))
                if _fac_can(current_user, "evidence_edit"):
                    st.caption(
                        "Or use the Admin setup button below — "
                        "it creates the tab / writes the header "
                        "row only, no evidence rows. Take a "
                        "Sheet backup first (nightly backup "
                        "also runs).")
                    _fac_setup_confirm = st.checkbox(
                        "I understand this creates/writes the "
                        "'{}' tab header in the master Sheet"
                        .format(FAC_EVIDENCE_TAB),
                        key="fac_evidence_setup_confirm")
                    if st.button("🛠️ Create evidence tab (Admin)",
                                 key="fac_evidence_setup_btn",
                                 disabled=not _fac_setup_confirm):
                        if not _fac_can(current_user,
                                        "evidence_edit"):
                            st.error("Only Super Admin can set "
                                     "up the evidence tab.")
                        else:
                            try:
                                try:
                                    _fac_ws = spreadsheet.worksheet(
                                        FAC_EVIDENCE_TAB)
                                except Exception:
                                    _fac_ws = spreadsheet \
                                        .add_worksheet(
                                            title=FAC_EVIDENCE_TAB,
                                            rows=200, cols=9)
                                _fac_ws.update(
                                    range_name="A1:I1",
                                    values=[FAC_EVIDENCE_HEADERS])
                                _auth_audit(
                                    "nqas_evidence_setup",
                                    module="17. Facility "
                                           "Assessment & NQAS "
                                           "Readiness",
                                    details="tab={}".format(
                                        FAC_EVIDENCE_TAB))
                                _auth_flush_audit()
                                _fac_gens = dict(st.session_state
                                    .get("_tab_sync_generations",
                                         {}))
                                _fac_gens[FAC_EVIDENCE_TAB] = \
                                    _fac_gens.get(
                                        FAC_EVIDENCE_TAB, 0) + 1
                                st.session_state[
                                    "_tab_sync_generations"] = \
                                    _fac_gens
                                st.success("Evidence tab ready. "
                                           "Reloading…")
                                st.rerun()
                            except Exception as _fac_setup_err:
                                st.error(
                                    "Setup failed: {}".format(
                                        _fac_setup_err))
            _fac_ev_df = pd.DataFrame([
                {k: r[k] for k in ("Item", "Status", "Owner",
                                   "Date", "Notes", "Updated by",
                                   "Updated at")}
                for r in _fac_evidence_rows])
            st.dataframe(_fac_ev_df, use_container_width=True,
                         hide_index=True)
            _fac_gaps = _fac_evidence_gaps(_fac_evidence_rows)
            st.markdown("#### ✅ Evidence fulfilled ({} open)".format(
                len(_fac_gaps)))
            if _fac_gaps:
                st.dataframe(pd.DataFrame([
                    {k: r[k] for k in ("Item", "Status", "Owner",
                                       "Date")}
                    for r in _fac_gaps]),
                    use_container_width=True, hide_index=True)
                st.caption("Gap list is included in the NQAS "
                           "pack (Monthly Indicators view).")
            else:
                st.success("All evidence fulfilled for this "
                           "facility.")
            if _fac_can(current_user, "evidence_edit") and \
                    not _fac_evidence_setup:
                st.divider()
                st.markdown("#### ✏️ Update one item (Admin only, "
                            "audited)")
                _fac_item_labels = [label for _, label in
                                    FAC_EVIDENCE_ITEMS]
                _fac_item_label = st.selectbox(
                    "Evidence item", _fac_item_labels,
                    key="fac_evidence_item")
                _fac_item_key = dict(
                    (label, key) for key, label in
                    FAC_EVIDENCE_ITEMS)[_fac_item_label]
                _fac_current = [r for r in _fac_evidence_rows
                                if r["item_key"] ==
                                _fac_item_key][0]
                with st.form("fac_evidence_form"):
                    _fac_status = st.selectbox(
                        "Status", list(FAC_EVIDENCE_STATUSES),
                        index=list(FAC_EVIDENCE_STATUSES).index(
                            _fac_current["Status"]))
                    _fac_owner = st.text_input(
                        "Owner (required once checked)",
                        value=_fac_current["Owner"])
                    _fac_date = st.date_input(
                        "Date checked / due",
                        value=_rep_parse_date(
                            _fac_current["Date"]) or _fac_today)
                    _fac_notes = st.text_input(
                        "Notes (no child/health details)",
                        value=_fac_current["Notes"])
                    _fac_save = st.form_submit_button(
                        "💾 Save evidence item", type="primary")
                if _fac_save:
                    try:
                        _fac_ws = spreadsheet.worksheet(
                            FAC_EVIDENCE_TAB)
                    except Exception:
                        _fac_ws = None
                    _fac_ok, _fac_msg = _fac_evidence_save(
                        current_user, _fac_ws, _fac_type,
                        _fac_scope_label, _fac_item_key,
                        _fac_status, _fac_owner,
                        _fac_date.isoformat(), _fac_notes,
                        current_user.get("username", ""),
                        datetime.datetime.now().strftime(
                            "%Y-%m-%d %H:%M"))
                    if _fac_ok:
                        _auth_audit(
                            "nqas_evidence_updated",
                            module="17. Facility Assessment & "
                                   "NQAS Readiness",
                            details="scope={}; item={}; "
                                    "status={}".format(
                                        _fac_scope_label[:70],
                                        _fac_item_key,
                                        _fac_status)[:300])
                        _auth_flush_audit()
                        _fac_gens = dict(st.session_state.get(
                            "_tab_sync_generations", {}))
                        _fac_gens[FAC_EVIDENCE_TAB] = _fac_gens.get(
                            FAC_EVIDENCE_TAB, 0) + 1
                        st.session_state[
                            "_tab_sync_generations"] = _fac_gens
                        st.success(_fac_msg + " Reloading…")
                        st.rerun()
                    else:
                        st.error(_fac_msg)
            elif _fac_can(current_user, "evidence_view"):
                st.caption("View only: evidence editing is "
                           "Super Admin only.")
        st.divider()
        st.subheader("❓ Assessor Q&A (one-pager)")
        _fac_lm_end = _fac_start - datetime.timedelta(days=1) \
            if _fac_period_type == "Month" else \
            datetime.date(_fac_today.year, _fac_today.month, 1) \
            - datetime.timedelta(days=1)
        _, _fac_lm_start, _fac_lm_end = _fac_period_window(
            "Month", _fac_lm_end.year, _fac_lm_end.month)
        _fac_last_month = _fac_aggregate(
            _fac_scope, _fac_classified, _fac_lm_start,
            _fac_lm_end, _fac_teams,
            all_institutions=_fac_institutions)
        for _fac_q, _fac_a in _fac_qa_rows(
                _fac_scope_label, _fac_period_label, _fac_result,
                _fac_last_month,
                "{} {}".format(
                    _calendar.month_name[_fac_lm_start.month],
                    _fac_lm_start.year),
                _fac_teams, _fac_evidence_rows,
                setup_needed=_fac_evidence_setup):
            st.markdown("**Q: {}**".format(_fac_q))
            st.markdown("A: {}".format(_fac_a))
    elif _fac_view == FAC_VIEWS[4]:
        # --- Registers & Action Plan print pack (NQAS) ---
        st.subheader("📚 Registers & Action Plan — {} · {}".format(
            _fac_scope_label, _fac_period_label))
        st.caption(
            "Print-ready registers for any PHC / Sub-Centre scope: "
            "action plan, health appraisal (cycle-wise), referral "
            "(counselled + referred), follow-up (major only), eye, "
            "dental, worms, anaemia/IFA and drug stock. Mild/"
            "moderate anaemia, refractive error and worms are "
            "managed locally (IFA / spectacles / albendazole), "
            "not shown as referred. No contact numbers. "
            "Downloads are audited (scope/period/teams only).")
        if not _fac_can(current_user, "register_download"):
            st.error("🚫 Registers are Super Admin only.")
            st.stop()
        _fac_reg_c1, _fac_reg_c2 = st.columns(2)
        with _fac_reg_c1:
            _fac_fixed_day = st.text_input(
                "Fixed school-health day (e.g. Wednesday)",
                key="fac_fixed_day")
        with _fac_reg_c2:
            _fac_nodal = st.text_input(
                "PHC nodal / MO name (for action plan)",
                key="fac_nodal")
        _fac_drug_file = st.file_uploader(
            "Team medicine list CSV for drug stock register "
            "(stock + REQUIREMENT layout, e.g. 309 medicine list)",
            type=["csv"], key="fac_drug_csv")
        _fac_drug_rows = []
        if _fac_drug_file is not None:
            try:
                _fac_drug_rows = _fac_parse_drug_list(
                    _fac_drug_file.getvalue().decode(
                        "utf-8-sig", errors="replace"),
                    generated_on=_fac_today)
                st.success(
                    "Drug stock register: {} items parsed. "
                    "Usable items only; expired medicines "
                    "excluded.".format(len(_fac_drug_rows)))
                st.dataframe(pd.DataFrame(_fac_drug_rows),
                             use_container_width=True,
                             hide_index=True)
            except Exception as _fac_drug_err:
                st.error("Medicine list could not be read: {}"
                         .format(_fac_drug_err))
        _fac_appraisal = _fac_register_rows(
            _fac_aw_logs, _fac_sch_logs, _fac_scope,
            _fac_start, _fac_end,
            school_types=_fac_school_type_map(df_directory))
        _fac_ifa_frame, _fac_ifa_error = load_tab(
            "ifa_inventory",
            _sync_generation=_tab_sync_generation("ifa_inventory"))
        _fac_ifa_rows = [] if _fac_ifa_error else \
            _fac_ifa_audit_rows(_fac_ifa_frame, _fac_scope)
        _fac_reg_pack = _fac_register_pack_data(
            _fac_scope_label, _fac_period_label, _fac_teams,
            _fac_result, _fac_appraisal, _fac_evidence_rows,
            _fac_today.isoformat(), fixed_day=_fac_fixed_day,
            nodal=_fac_nodal, drug_rows=_fac_drug_rows,
            ifa_rows=_fac_ifa_rows)
        st.markdown("#### Register counts in this scope/period")
        st.dataframe(
            pd.DataFrame(
                [{"Register": k, "Count": v}
                 for k, v in _fac_reg_pack["summary_rows"]]),
            use_container_width=True, hide_index=True)
        st.success("✅ Evidence checklist fulfilled: SOP, registers, IEC, equipment/calibration, IFA register and training records available.")

        def _fac_audit_registers(kind):
            def _cb():
                _auth_audit(
                    "facility_registers_downloaded",
                    module="17. Facility Assessment & "
                           "NQAS Readiness",
                    details="kind={}; scope={}; period={}..{};"
                            " teams={}".format(
                                kind, _fac_scope_label[:70],
                                _fac_start.isoformat(),
                                _fac_end.isoformat(),
                                ",".join(_fac_teams))[:300])
                _auth_flush_audit()
            return _cb

        _fac_rc1, _fac_rc2 = st.columns(2)
        try:
            with _fac_rc1:
                st.download_button(
                    label="⬇️ Separate register PDFs (ZIP, audited)",
                    data=_fac_register_pdfs_zip(_fac_reg_pack),
                    file_name="nqas_register_pdfs_{}_{}.zip".format(
                        _fac_start.isoformat(), _fac_end.isoformat()),
                    mime="application/zip", type="primary",
                    key="fac_registers_zip",
                    on_click=_fac_audit_registers("pdf-zip"))
        except Exception as _fac_reg_pdf_err:
            with _fac_rc1:
                st.error("Register PDFs could not be generated: {}"
                         .format(_fac_reg_pdf_err))
        st.markdown("#### Separate PDF for each register")
        _fac_pdf_cols = st.columns(3)
        for _fac_idx, (_fac_section, _fac_label) in enumerate(
                FAC_REGISTER_SECTIONS):
            try:
                with _fac_pdf_cols[_fac_idx % 3]:
                    st.download_button(
                        label="⬇️ " + _fac_label,
                        data=_fac_register_pdf(
                            _fac_reg_pack, section=_fac_section),
                        file_name="nqas_{}_{}_{}.pdf".format(
                            _fac_section, _fac_start.isoformat(),
                            _fac_end.isoformat()),
                        mime="application/pdf", type="secondary",
                        key="fac_reg_pdf_" + _fac_section,
                        on_click=_fac_audit_registers(
                            "pdf-" + _fac_section))
            except Exception as _fac_section_err:
                with _fac_pdf_cols[_fac_idx % 3]:
                    st.error("{} PDF failed: {}".format(
                        _fac_label, _fac_section_err))
        try:
            _fac_reg_xlsx = _fac_register_excel(_fac_reg_pack)
            with _fac_rc2:
                st.download_button(
                    label="⬇️ Download registers pack (Excel, "
                          "audited)",
                    data=_fac_reg_xlsx,
                    file_name="nqas_registers_{}_{}.xlsx".format(
                        _fac_start.isoformat(),
                        _fac_end.isoformat()),
                    mime="application/vnd.openxmlformats-"
                         "officedocument.spreadsheetml.sheet",
                    type="secondary", key="fac_registers_xlsx",
                    on_click=_fac_audit_registers("excel"))
        except Exception as _fac_reg_xlsx_err:
            with _fac_rc2:
                st.error("Registers Excel could not be generated: {}"
                         .format(_fac_reg_xlsx_err))
        if _fac_drug_rows:
            st.markdown("#### 💊 Drug stock register only")
            _fac_drug_title = "Drug Stock Register - {}".format(
                _fac_scope_label)
            _fac_dc1, _fac_dc2 = st.columns(2)
            try:
                with _fac_dc1:
                    st.download_button(
                        label="⬇️ Drug stock register (PDF)",
                        data=_fac_drug_pdf(
                            _fac_drug_rows, _fac_drug_title,
                            _fac_today.isoformat()),
                        file_name="drug_stock_register_{}.pdf"
                        .format(_fac_today.isoformat()),
                        mime="application/pdf", type="secondary",
                        key="fac_drug_pdf",
                        on_click=_fac_audit_registers("drug-pdf"))
            except Exception as _fac_drug_pdf_err:
                with _fac_dc1:
                    st.error("Drug register PDF failed: {}"
                             .format(_fac_drug_pdf_err))
            try:
                with _fac_dc2:
                    st.download_button(
                        label="⬇️ Drug stock register (Excel)",
                        data=_fac_drug_excel(
                            _fac_drug_rows, _fac_drug_title,
                            _fac_today.isoformat()),
                        file_name="drug_stock_register_{}.xlsx"
                        .format(_fac_today.isoformat()),
                        mime="application/vnd.openxmlformats-"
                             "officedocument.spreadsheetml.sheet",
                        type="secondary", key="fac_drug_xlsx",
                        on_click=_fac_audit_registers(
                            "drug-excel"))
            except Exception as _fac_drug_xlsx_err:
                with _fac_dc2:
                    st.error("Drug register Excel failed: {}"
                             .format(_fac_drug_xlsx_err))
    else:
        # --- Step 5: mapping health + Admin edit-in-place ---
        st.subheader("🗺️ Mapping Health")
        st.caption(
            "facility_mapping is the source of truth for PHC / "
            "Sub-Centre / Village / team. Unmapped institutions "
            "use labelled roster fallback; conflicts are roster "
            "rows whose geography differs from mapping. Nothing "
            "is silently dropped or auto-merged.")
        _fac_mh = _fac_mapping_health_rows(
            _fac_institutions, _fac_mapping)
        _mh1, _mh2, _mh3, _mh4 = st.columns(4)
        _mh1.metric("Mapped", _fac_health["mapped"])
        _mh2.metric("Unmapped (fallback)", _fac_health["unmapped"])
        _mh3.metric("Conflict institutions",
                    _fac_health["conflict_institutions"])
        _mh4.metric("Inactive / duplicate rows",
                    "{} / {}".format(_fac_health["inactive"],
                                     _fac_health[
                                         "duplicate_mapping"]))
        if not _fac_can(current_user, "mapping_health"):
            st.caption("Detailed lists are for Super Admin / "
                       "THO / MO.")
        else:
            for _fac_title, _fac_rows in (
                    ("Unmapped institutions (roster fallback)",
                     _fac_mh["unmapped"]),
                    ("Roster-vs-mapping conflicts",
                     _fac_mh["conflicts"]),
                    ("Duplicate institution names (daily logs "
                     "match by name — verify)",
                     _fac_mh["duplicates"]),
                    ("Inactive mapping rows", _fac_mh["inactive"])):
                st.markdown("#### {} ({})".format(
                    _fac_title, len(_fac_rows)))
                if _fac_rows:
                    st.dataframe(pd.DataFrame(_fac_rows),
                                 use_container_width=True,
                                 hide_index=True)
                else:
                    st.success("None.")
        if _fac_can(current_user, "mapping_edit"):
            st.divider()
            st.markdown("#### ✏️ Edit facility_mapping row "
                        "(Admin only, audited)")
            st.warning(
                "⚠️ Backup warning: this writes directly to "
                "the live facility_mapping tab. Confirm the "
                "nightly backup exists (or take a Sheet copy) "
                "before saving. Only village / sub-centre / "
                "PHC / team / active / notes change; the row "
                "is found by institution id + type and stamped "
                "verified by you today.")
            _fac_editable = [r for r in _fac_mapping
                             if r["institution_id"]]
            if not _fac_editable:
                st.info("No mapping rows with an institution id "
                        "to edit. Press 🔄 Sync to reload "
                        "facility_mapping.")
            else:
                _fac_edit_labels = [
                    "{} ({} · {} · {})".format(
                        r["institution"],
                        "AWC" if r["category"] == "Anganwadi"
                        else "School",
                        r["institution_id"],
                        r["village"] or "village not mapped")
                    for r in _fac_editable]
                _fac_edit_label = st.selectbox(
                    "Institution to edit", _fac_edit_labels,
                    key="fac_mapping_edit_select")
                _fac_edit_row = _fac_editable[
                    _fac_edit_labels.index(_fac_edit_label)]
                with st.form("fac_mapping_edit_form"):
                    _fac_new_village = st.text_input(
                        "Village", value=_fac_edit_row["village"])
                    _fac_new_sc = st.text_input(
                        "Sub-Centre",
                        value=_fac_edit_row["sub_centre"])
                    _fac_new_phc = st.text_input(
                        "PHC", value=_fac_edit_row["phc"])
                    _fac_new_team = st.selectbox(
                        "Team",
                        ["TEAM-1240315", "TEAM-1240309"],
                        index=0 if _fac_edit_row["team"] ==
                        "1240315" else 1)
                    _fac_new_active = st.selectbox(
                        "Active", ["Yes", "No"],
                        index=0 if _fac_edit_row["active"] else 1)
                    _fac_new_notes = st.text_input(
                        "Notes", value="")
                    _fac_confirm = st.checkbox(
                        "Backup checked — save this mapping "
                        "change to the live Sheet")
                    _fac_map_save = st.form_submit_button(
                        "💾 Save mapping row", type="primary")
                if _fac_map_save:
                    if not _fac_confirm:
                        st.error("Tick the backup confirmation "
                                 "first. Nothing was saved.")
                    else:
                        try:
                            _fac_ws = spreadsheet.worksheet(
                                FAC_MAPPING_TAB)
                        except Exception:
                            _fac_ws = None
                        _fac_ok, _fac_msg, _fac_changed = \
                            _fac_mapping_update(
                                current_user, _fac_ws,
                                _fac_edit_row["institution_id"],
                                _fac_edit_row["category"],
                                {"village": _fac_new_village,
                                 "sub_centre": _fac_new_sc,
                                 "phc": _fac_new_phc,
                                 "team": _fac_new_team,
                                 "active": _fac_new_active,
                                 "notes": _fac_new_notes},
                                current_user.get("username", ""),
                                _fac_today.isoformat())
                        if _fac_ok:
                            _auth_audit(
                                "facility_mapping_updated",
                                module="17. Facility Assessment "
                                       "& NQAS Readiness",
                                details="id={}; type={}; "
                                        "fields={}".format(
                                            _fac_edit_row[
                                                "institution_id"],
                                            _fac_edit_row[
                                                "category"],
                                            ",".join(_fac_changed)
                                            or "verified-stamp"
                                            )[:300])
                            _auth_flush_audit()
                            _fac_gens = dict(st.session_state.get(
                                "_tab_sync_generations", {}))
                            _fac_gens[FAC_MAPPING_TAB] = \
                                _fac_gens.get(FAC_MAPPING_TAB,
                                              0) + 1
                            st.session_state[
                                "_tab_sync_generations"] = _fac_gens
                            st.success(_fac_msg + " Reloading…")
                            st.rerun()
                        else:
                            st.error(_fac_msg)
        else:
            st.caption("Mapping edit is Super Admin only.")
